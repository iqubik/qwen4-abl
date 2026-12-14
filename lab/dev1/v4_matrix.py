"""Adaptive Qwen4 128K optimization matrix v4.

Planning and reporting are offline. Live execution is delegated to the existing
v3 runner, preserving its ownership, telemetry, provenance and quality gates.
"""
from __future__ import annotations

import re
from pathlib import Path

from v3_core import CONTEXT, COMMIT, Profile, case, plan, digest, text_sha, read_json, atomic_json
from v3_host import Host, inspect_backend
from v3_planner import estimate
from v3_report import good, screen_report

SCHEMA = "qwen4-128k-v4-adaptive"
WORKING_PROFILE = Profile(k="q8_0", v="q8_0", batch=512, ubatch=256, threads=6)


def _has_flag(help_text: str, flag: str) -> bool:
    return re.search(r"(?<![\w-])" + re.escape(flag) + r"(?![\w-])", help_text) is not None


def probe_capabilities(host: Host) -> dict:
    """Inspect the pinned local backend only; does not start inference or load weights."""
    version, help_text = inspect_backend(host)
    flags = {
        name: _has_flag(help_text, name)
        for name in (
            "--batch-size", "--ubatch-size", "--threads", "--threads-batch",
            "--fit", "--fit-target", "--load-mode", "--lazy-mode",
            "--cache-type-k", "--cache-type-v", "--flash-attn",
            "--spec-type", "--spec-draft-n-max", "--metrics", "--moe-cache-mib",
        )
    }
    required = ("--batch-size", "--ubatch-size", "--threads", "--fit", "--fit-target",
                "--load-mode", "--lazy-mode", "--cache-type-k", "--cache-type-v", "--flash-attn")
    missing = [flag for flag in required if not flags[flag]]
    if missing:
        raise RuntimeError("Pinned backend help is missing required profile flags: " + ", ".join(missing))
    obj = {
        "schema": SCHEMA + ".capabilities",
        "expected_commit": host.expected_commit.lower(),
        "backend_version": version.strip(),
        "backend_help_sha256": text_sha(help_text),
        "host_server": str(Path(host.server).resolve()),
        "flags": flags,
        "features": {
            "mtp_depth_1": flags["--spec-type"] and flags["--spec-draft-n-max"],
            "mtp_depth_3": flags["--spec-type"] and flags["--spec-draft-n-max"] and host.expected_commit.lower() == COMMIT,
            "moe_cache": flags["--moe-cache-mib"],
        },
        "limitations": [
            "Help presence proves CLI recognition, not performance or correct runtime behavior.",
            "MTP depth 2 remains excluded by the existing backend safety gate.",
            "Manual CPU MoE placement remains excluded; it conflicts with the validated auto-fit path.",
        ],
    }
    obj["capabilities_sha256"] = digest(obj)
    return obj


def validate_capabilities(obj: dict) -> dict:
    if not isinstance(obj, dict) or obj.get("schema") != SCHEMA + ".capabilities":
        raise ValueError("missing/incompatible v4 backend capability record")
    if obj.get("capabilities_sha256") != digest({k: v for k, v in obj.items() if k != "capabilities_sha256"}):
        raise ValueError("backend capability record hash mismatch")
    if obj.get("expected_commit", "").lower() != COMMIT:
        raise ValueError("v4 requires the pinned llama.cpp commit; use a separate backend-validation branch")
    if not isinstance(obj.get("flags"), dict) or not isinstance(obj.get("features"), dict):
        raise ValueError("invalid capability flags")
    flags, features = obj["flags"], obj["features"]
    required = ("--batch-size", "--ubatch-size", "--threads", "--fit", "--fit-target",
                "--load-mode", "--lazy-mode", "--cache-type-k", "--cache-type-v", "--flash-attn")
    if any(flags.get(name) is not True for name in required):
        raise ValueError("capability record lacks required base-profile flags")
    mtp_supported = flags.get("--spec-type") is True and flags.get("--spec-draft-n-max") is True
    if features.get("mtp_depth_1") is not mtp_supported:
        raise ValueError("MTP depth-1 capability disagrees with backend flags")
    if features.get("mtp_depth_3") is not (mtp_supported and obj["expected_commit"].lower() == COMMIT):
        raise ValueError("MTP depth-3 capability disagrees with backend flags/commit")
    if features.get("moe_cache") is not (flags.get("--moe-cache-mib") is True):
        raise ValueError("MoE cache capability disagrees with backend flags")
    return obj


def _candidate_profiles(capabilities: dict) -> list[tuple[str, Profile]]:
    base = WORKING_PROFILE
    out: list[tuple[str, Profile]] = []

    # Batch/ubatch response surface. Keep changes orthogonal where possible;
    # batch is raised only when ubatch would otherwise exceed its floor.
    for batch, ubatch, label in (
        (512, 384, "batch512-ubatch384"),
        (512, 512, "batch512-ubatch512"),
        (1024, 256, "batch1024-ubatch256"),
        (1024, 512, "batch1024-ubatch512"),
        (1024, 768, "batch1024-ubatch768"),
        (1024, 1024, "batch1024-ubatch1024"),
        (2048, 512, "batch2048-ubatch512"),
        (2048, 1024, "batch2048-ubatch1024"),
    ):
        p = base.change(batch=batch, ubatch=ubatch)
        if p != base:
            out.append((label, p))

    features = capabilities["features"]
    if features.get("mtp_depth_1"):
        out.append(("mtp1", base.change(mtp=1)))
    if features.get("mtp_depth_3"):
        out.append(("mtp3-supervised", base.change(mtp=3)))

    if features.get("moe_cache"):
        for size in (256, 512, 1024):
            out.append((f"moe-cache-{size}", base.change(moe_cache=size)))

    for target in (768, 1280, 1536, 2048):
        if target != base.fit_target:
            out.append((f"fit-target-{target}", base.change(fit_target=target)))

    for threads in (4, 8, 12):
        out.append((f"threads-{threads}", base.change(threads=threads)))
    if capabilities['flags'].get('--threads-batch') is True:
        for threads_batch in (6, 12):
            out.append((f"threads-batch-{threads_batch}", base.change(threads_batch=threads_batch)))
    return out


_SCREEN_DIMENSIONS = ("batch_ubatch", "mtp", "moe_cache", "fit_target", "threads", "threads_batch")


def _candidate_dimension(label: str) -> str:
    if label.startswith("batch"):
        return "batch_ubatch"
    if label.startswith("mtp"):
        return "mtp"
    if label.startswith("moe-cache-"):
        return "moe_cache"
    if label.startswith("fit-target-"):
        return "fit_target"
    if label.startswith("threads-batch-"):
        return "threads_batch"
    if label.startswith("threads-"):
        return "threads"
    raise ValueError(f"unknown one-factor screening dimension for {label!r}")


def _stratified_candidates(candidates: list[tuple[str, Profile]]) -> list[tuple[str, Profile]]:
    """Interleave dimensions so a small budget does not become batch-only."""
    groups = {dimension: [] for dimension in _SCREEN_DIMENSIONS}
    for candidate in candidates:
        groups[_candidate_dimension(candidate[0])].append(candidate)
    ordered = []
    depth = 0
    while True:
        added = False
        for dimension in _SCREEN_DIMENSIONS:
            if depth < len(groups[dimension]):
                ordered.append(groups[dimension][depth])
                added = True
        if not added:
            return ordered
        depth += 1


def build_screen_plan(capabilities: dict, budget: int = 23) -> dict:
    caps = validate_capabilities(capabilities)
    if type(budget) is not int or not 1 <= budget <= 23:
        raise ValueError("v4 screening budget must be 1..23 (including the working control)")
    candidates = _candidate_profiles(caps)
    # The working profile is measured in the same run and same cold workload;
    # historical numbers are context only, never silently mixed into ranking.
    stratified = _stratified_candidates(candidates)
    queue = [("working-control", WORKING_PROFILE, "operator-selected Q8/Q8 U256 control")]
    queue.extend((label, p, "one-factor screening candidate around Q8/Q8 U256") for label, p in stratified)
    selected = queue[:budget]
    cases = [
        case(profile, "cold", f"v4-{index:02d}-{label}", target=110000,
             reason=reason + "; fixed 128K context; cold 109421-token reference prompt")
        for index, (label, profile, reason) in enumerate(selected, 1)
    ]
    allow_mtp3 = any(p.mtp == 3 for _, p, _ in selected)
    return plan("v4-screen", cases, {
        "matrix_version": SCHEMA,
        "working_reference": WORKING_PROFILE.as_dict(),
        "capabilities_sha256": caps["capabilities_sha256"],
        "capabilities": caps,
        "allow_mtp3": allow_mtp3,
        "budget": budget,
        "candidate_count": len(candidates),
        "scheduled_count": len(selected),
        "deferred": [label for label, _, _ in queue[budget:]],
        "dimensions": ["batch/ubatch", "MTP depth 1/3 when supported", "MoE expert cache when supported", "fit target", "CPU threads"],
        "screening_note": "Single cold performance run per profile. Limited budgets are interleaved across supported dimensions before adding more values from any one dimension. No candidate is production-approved. MTP decode is short-screen evidence only; finalist validation includes warm, quality and tool workloads.",
        "safety_note": "Runner enforces exclusive ports, backend/model/code provenance, memory telemetry and exact quality checks. UBatch 768/1024 and MoE cache may be stopped by memory guards.",
    })


def build_validation_plan(candidate: Profile, *, seed: int = 593, target: int = 123000) -> dict:
    base = WORKING_PROFILE
    if candidate == base:
        raise ValueError("candidate is identical to current working reference")
    if candidate.context != CONTEXT:
        raise ValueError("candidate context must remain 131072")
    if candidate.mtp == 2:
        raise ValueError("MTP depth 2 is excluded by the existing backend safety gate")
    if seed == 281:
        raise ValueError("holdout seed must differ from development seed 281")
    cases = []
    # Two matched seeds, ABBA profile order; each profile gets identical corpus
    # for warm, exact-retrieval quality and sandboxed code-repair/tool workload.
    sequence = [(base, 281, 0), (candidate, 281, 0), (candidate, seed, 1), (base, seed, 1)]
    for index, (profile, current_seed, repeat) in enumerate(sequence, 1):
        role = "A" if profile == base else "B"
        for workload, case_target in (("warm", 110000), ("quality", target), ("tools", 110000)):
            cases.append(case(profile, workload, f"v4-val-{index}-{role}-{workload}",
                              seed=current_seed, target=case_target, repeat=repeat,
                              reason="matched ABBA validation against operator-selected Q8/Q8 U256 reference"))
    return plan("validate", cases, {
        "matrix_version": SCHEMA,
        "baseline": base.as_dict(),
        "candidate": candidate.as_dict(),
        "sequence": "A B B A; matched seeds 281 and holdout",
        "allow_mtp3": candidate.mtp == 3,
        "note": "Two matched seeds are limited evidence, not statistical equivalence or production approval. Actual OpenCode CLI and sustained restart gates remain separate.",
    })


def _validate_completed_screen_results(plan_obj: dict, results: list[dict]) -> None:
    expected_cases = {item["id"]: item for item in plan_obj.get("cases", [])}
    observed = {}
    for result in results:
        case_obj = result.get("case") or {}
        case_id = case_obj.get("id")
        if case_id not in expected_cases or case_id in observed:
            raise ValueError("screen results contain an unknown or duplicate case")
        if case_obj != expected_cases[case_id]:
            raise ValueError("screen result case does not match its plan")
        if result.get("status") not in ("PASS", "QUALITY_FAIL", "SKIPPED_UNSUPPORTED", "SKIPPED_UNSAFE_MEMORY"):
            raise ValueError("screen contains a technical failure or non-terminal result")
        observed[case_id] = result
    if set(observed) != set(expected_cases):
        raise ValueError("screen run is incomplete")


def _rank_across_controlled_runs(rows: list[dict], control: dict, anchor_control: dict,
                                 source: str) -> list[dict]:
    ranked = []
    for row in rows:
        if row.get("is_working_reference") or row.get("evidence") != "v3 verified cold request":
            continue
        rebased = {
            "prefill": anchor_control["prefill"] * row["prefill"] / control["prefill"],
            "decode": anchor_control["decode"] * row["decode"] / control["decode"],
        }
        item = dict(row)
        item["candidate_source"] = source
        item["normalized_prefill_tps"] = rebased["prefill"]
        item["normalized_decode_tps"] = rebased["decode"]
        item["normalized_estimate_seconds"] = round(estimate(rebased), 3)
        item["control_normalized_estimate_seconds"] = item["normalized_estimate_seconds"]
        item["comparable_to_current_run"] = True
        ranked.append(item)
    return ranked


def build_screen_report(plan_obj: dict, results: list[dict], *,
                        run_provenance_sha256: str | None = None) -> dict:
    stage = plan_obj.get("stage")
    if stage not in ("v4-screen", "v4-combination-screen") or plan_obj.get("evidence", {}).get("matrix_version") != SCHEMA:
        raise ValueError("not a v4 adaptive screening run")
    base = screen_report(plan_obj, results)
    by_id = {r["case"]["id"]: r for r in results}
    rows = []
    for item in base["rows"]:
        run = by_id.get(item["id"], {})
        mem = run.get("memory") or {}
        payload = run.get("workload_result") or {}
        mtp = payload.get("mtp_evidence") or {}
        row = dict(item)
        row.update({
            "min_free_ram_gib": mem.get("min_ram_gib"),
            "min_free_vram_mib": mem.get("min_vram_mib"),
            "mtp_draft_tokens": mtp.get("draft_tokens"),
            "mtp_accepted_tokens": mtp.get("accepted_tokens"),
            "mtp_acceptance_rate": mtp.get("acceptance_rate"),
            "is_working_reference": Profile(**item["profile"]) == WORKING_PROFILE,
        })
        rows.append(row)
    candidates = [r for r in rows if not r["is_working_reference"]]
    base_row = next((row for row in rows if row.get("is_working_reference")), None)
    candidates = _rank_across_controlled_runs(candidates, base_row, base_row, "measured-in-this-run") if base_row else []
    merged_across_runs = False
    incomparable_one_factor = []
    source_statuses = []
    if stage == "v4-combination-screen":
        evidence = plan_obj.get("evidence", {})
        source_control = evidence.get("one_factor_control")
        source_rows = evidence.get("one_factor_measurements")
        source_statuses = [dict(item, source="one-factor-screen")
                           for item in evidence.get("one_factor_statuses", [])]
        same_provenance = (run_provenance_sha256 is not None and
                           run_provenance_sha256 == evidence.get("source_provenance_sha256"))
        if same_provenance and isinstance(source_control, dict) and isinstance(source_rows, list) and base_row:
            candidates.extend(_rank_across_controlled_runs(
                source_rows, source_control, base_row, "measured-in-one-factor-screen"))
            merged_across_runs = True
        elif isinstance(source_control, dict) and isinstance(source_rows, list):
            incomparable_one_factor = _rank_across_controlled_runs(
                source_rows, source_control, source_control, "measured-in-one-factor-screen")
            for row in incomparable_one_factor:
                row["comparable_to_current_run"] = False
    deduped = {}
    for row in candidates:
        key = row["profile_key"]
        current = deduped.get(key)
        if current is None or row["normalized_estimate_seconds"] < current["normalized_estimate_seconds"]:
            deduped[key] = row
    candidates = sorted(deduped.values(), key=lambda r: (
        r["normalized_estimate_seconds"], -r["normalized_decode_tps"], -r["normalized_prefill_tps"]))
    frontier = [a for a in candidates if not any(
        b["normalized_prefill_tps"] >= a["normalized_prefill_tps"] and
        b["normalized_decode_tps"] >= a["normalized_decode_tps"] and
        (b["normalized_prefill_tps"] > a["normalized_prefill_tps"] or
         b["normalized_decode_tps"] > a["normalized_decode_tps"])
        for b in candidates
    )]
    observed_ids = {result["case"]["id"] for result in results}
    statuses = [
        {"id": result["case"]["id"], "status": result.get("status"),
         "error": result.get("error"), "profile": result["case"].get("profile"),
         "source": "current-run"}
        for result in results if result.get("status") != "PASS"
    ] + [
        {"id": case_obj["id"], "status": "NOT_RUN",
         "error": "case has no completed result", "profile": case_obj.get("profile"),
         "source": "current-run"}
        for case_obj in plan_obj.get("cases", []) if case_obj["id"] not in observed_ids
    ] + source_statuses
    return {
        "schema": SCHEMA,
        "stage": stage,
        "plan_sha256": plan_obj["plan_sha256"],
        "cases_total": len(plan_obj["cases"]),
        "cases_recorded": len(results),
        "cases_measured": sum(bool((result.get("workload_result") or {}).get("steps")) for result in results),
        "cases_rankable": len(rows),
        "statuses": statuses,
        "working_reference": WORKING_PROFILE.as_dict(),
        "rows": rows,
        "candidate_ranking": candidates,
        "incomparable_one_factor_measurements": incomparable_one_factor,
        "frontier": [r["id"] for r in frontier],
        "next_candidates": candidates[:3],
        "one_factor_comparison_available": merged_across_runs,
        "note": ("Combination screening observations are direct measurements. One-factor and combination candidates are compared only when run provenance hashes match and each run has its own measured working control. " if stage == "v4-combination-screen" else "") + "Screening estimates only. Cold 109421-token prompt, 192 output tokens. estimated_mixed_seconds extrapolates decode to 4096 tokens; this is a ranking heuristic, not measured agent wall time. Non-PASS terminal cases are excluded.",
    }


def v4_report_markdown(report_obj: dict) -> str:
    lines = [
        "# Qwen4 Adaptive Optimization v4", "",
        f"Cases: {report_obj['cases_measured']}/{report_obj['cases_total']}.", "",
        report_obj["note"], "", "## Comparable candidate ranking", "",
        "| Rank | Candidate | Measurement source | Prefill tok/s | Decode tok/s | Normalized prefill | Normalized decode | Normalized mixed s |",
        "|---:|---|---|---:|---:|---:|---:|---:|",
    ]
    for index, row in enumerate(report_obj.get("candidate_ranking", []), 1):
        lines.append(
            f"| {index} | {row['id']} | {row['candidate_source']} | {row['prefill']:.2f} | {row['decode']:.2f} | "
            f"{row['normalized_prefill_tps']:.2f} | {row['normalized_decode_tps']:.2f} | {row['normalized_estimate_seconds']:.2f} |"
        )
    lines += ["", "Pareto frontier: " + (", ".join(report_obj.get("frontier", [])) or "none")]
    incomparable = report_obj.get("incomparable_one_factor_measurements", [])
    if incomparable:
        lines += ["", "## One-factor measurements excluded from cross-run ranking", "",
                  "These rows are not comparable with the current run's backend/code provenance.", "",
                  "| Candidate | Measurement source | Prefill tok/s | Decode tok/s | Own-control normalized mixed s |",
                  "|---|---|---:|---:|---:|"]
        for row in incomparable:
            lines.append(
                f"| {row['id']} | {row['candidate_source']} | {row['prefill']:.2f} | {row['decode']:.2f} | "
                f"{row['normalized_estimate_seconds']:.2f} |"
            )
    failed = report_obj.get("statuses", [])
    if failed:
        lines += ["", "## Non-passing cases", "", "| Case | Status | Source | Details |", "|---|---|---|---|"]
        for item in failed:
            detail = (item.get("error") or "").replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {item['id']} | {item['status']} | {item.get('source', '')} | {detail} |")
    return "\n".join(lines) + "\n"


def build_combination_plan(screen_plan: dict, results: list[dict], budget: int = 8, *,
                           source_provenance_sha256: str | None = None) -> dict:
    if screen_plan.get("stage") != "v4-screen" or screen_plan.get("evidence", {}).get("matrix_version") != SCHEMA:
        raise ValueError("combination screening requires a v4-screen plan")
    if type(budget) is not int or not 2 <= budget <= 23:
        raise ValueError("combination screening budget must be 2..23, including its working control")
    if not isinstance(source_provenance_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", source_provenance_sha256):
        raise ValueError("combination screening requires the source run's SHA256 provenance")
    _validate_completed_screen_results(screen_plan, results)
    report_obj = build_screen_report(screen_plan, results)
    rows = report_obj["rows"]
    base_row = next((row for row in rows if row.get("is_working_reference")), None)
    if base_row is None:
        raise ValueError("working Q8/Q8 U256 control did not pass; combination ranking is inconclusive")

    fieldsets = {
        "batch_ubatch": ("batch", "ubatch"), "mtp": ("mtp",),
        "moe_cache": ("moe_cache",), "fit_target": ("fit_target",),
        "threads": ("threads",), "threads_batch": ("threads_batch",),
    }
    winners = {}
    for dimension, fields in fieldsets.items():
        eligible = []
        for row in rows:
            if row.get("is_working_reference") or row.get("evidence") != "v3 verified cold request":
                continue
            profile = Profile(**row["profile"])
            changed = {name for names in fieldsets.values() for name in names
                       if getattr(profile, name) != getattr(WORKING_PROFILE, name)}
            permitted = set(fields)
            if changed and changed <= permitted:
                eligible.append(row)
        if eligible:
            winners[dimension] = min(eligible, key=lambda row: (row["estimated_mixed_seconds"], -row["decode"], -row["prefill"]))
    if len(winners) < 2:
        raise ValueError("at least two supported one-factor dimensions must have passing measured candidates")

    combinations = []
    dimensions = list(_SCREEN_DIMENSIONS)
    for left_index, left_dim in enumerate(dimensions):
        if left_dim not in winners:
            continue
        for right_dim in dimensions[left_index + 1:]:
            if right_dim not in winners:
                continue
            left = Profile(**winners[left_dim]["profile"])
            right = Profile(**winners[right_dim]["profile"])
            values = WORKING_PROFILE.as_dict()
            for name in fieldsets[left_dim]:
                values[name] = getattr(left, name)
            for name in fieldsets[right_dim]:
                values[name] = getattr(right, name)
            profile = Profile(**values)
            predicted = {
                "prefill": base_row["prefill"] * winners[left_dim]["prefill"] / base_row["prefill"] * winners[right_dim]["prefill"] / base_row["prefill"],
                "decode": base_row["decode"] * winners[left_dim]["decode"] / base_row["decode"] * winners[right_dim]["decode"] / base_row["decode"],
            }
            combinations.append({
                "profile": profile,
                "dimensions": (left_dim, right_dim),
                "proxy_seconds": estimate(predicted),
                "predicted": predicted,
            })
    combinations.sort(key=lambda item: (item["proxy_seconds"], item["dimensions"]))
    selected = combinations[:budget - 1]
    if not selected:
        raise ValueError("no distinct-dimension combinations are available")

    selected_profiles = [("working-control", WORKING_PROFILE,
                          "operator-selected Q8/Q8 U256 control for the interaction screen")]
    for index, item in enumerate(selected, 1):
        left, right = item["dimensions"]
        selected_profiles.append((
            f"combo-{index:02d}-{left}-{right}", item["profile"],
            f"measured one-factor winners combined ({left}, {right}); estimated only for prioritization",
        ))
    cases = [case(profile, "cold", f"v4-combo-{index:02d}-{label}", target=110000,
                  reason=reason + "; fixed 128K context; cold 109421-token reference prompt")
             for index, (label, profile, reason) in enumerate(selected_profiles, 1)]
    return plan("v4-combination-screen", cases, {
        "matrix_version": SCHEMA,
        "working_reference": WORKING_PROFILE.as_dict(),
        "capabilities_sha256": screen_plan["evidence"]["capabilities_sha256"],
        "capabilities": screen_plan["evidence"]["capabilities"],
        "allow_mtp3": any(Profile(**item["profile"]).mtp == 3 for item in cases),
        "source_plan_sha256": screen_plan["plan_sha256"],
        "source_provenance_sha256": source_provenance_sha256,
        "one_factor_control": {key: base_row[key] for key in ("id", "profile", "profile_key", "prefill", "decode", "evidence")},
        "one_factor_measurements": [
            {key: row[key] for key in ("id", "profile", "profile_key", "prefill", "decode", "evidence", "estimated_mixed_seconds")}
            for row in rows if not row.get("is_working_reference") and row.get("evidence") == "v3 verified cold request"
        ],
        "one_factor_statuses": [
            {"id": result["case"]["id"], "status": result.get("status"),
             "error": result.get("error"), "profile": result["case"].get("profile")}
            for result in results if result.get("status") != "PASS"
        ],
        "budget": budget,
        "scheduled_count": len(cases),
        "one_factor_winners": {name: row["id"] for name, row in winners.items()},
        "dimensions": list(winners),
        "selection_rule": "Best measured one-factor profile per supported dimension; pairwise combinations are prioritized by multiplicative speedup proxy, then measured directly.",
        "note": "The interaction proxy is only a scheduling heuristic. It is not a predicted or measured combined result. Each combination requires its own live cold measurement.",
    })


def build_combination_plan_from_run(run_dir: Path, budget: int = 8) -> dict:
    from v3_runner import read_run
    from v3_core import read_json
    from v3_host import pid_alive

    run_dir = Path(run_dir)
    state = read_json(run_dir / "state.json")
    if state.get("status") != "FINISHED" or pid_alive(state.get("pid")):
        raise ValueError("one-factor screen must be FINISHED and its runner process must be stopped")
    plan_obj, _, provenance, results = read_run(run_dir)
    return build_combination_plan(plan_obj, results, budget,
                                  source_provenance_sha256=provenance["provenance_sha256"])


def build_refinement_from_run(run_dir: Path, candidate_index: int = 1) -> dict:
    from v3_runner import read_run
    from v3_core import read_json
    from v3_host import pid_alive

    state = read_json(Path(run_dir) / "state.json")
    if state.get("status") != "FINISHED" or pid_alive(state.get("pid")):
        raise ValueError("screen run must be FINISHED and its runner process must be stopped")
    plan_obj, _, provenance, results = read_run(run_dir)
    stage = plan_obj.get("stage")
    if stage not in ("v4-screen", "v4-combination-screen"):
        raise ValueError("refinement requires a completed v4-screen or v4-combination-screen run")
    _validate_completed_screen_results(plan_obj, results)
    if stage == "v4-combination-screen":
        source_hash = plan_obj.get("evidence", {}).get("source_provenance_sha256")
        if not source_hash or source_hash != provenance.get("provenance_sha256"):
            raise ValueError("one-factor and combination measurements have different backend/code provenance; do not compare them")
    report_obj = build_screen_report(plan_obj, results,
                                     run_provenance_sha256=provenance["provenance_sha256"])
    if not any(row.get("is_working_reference") for row in report_obj["rows"]):
        raise ValueError("working Q8/Q8 U256 control did not pass; candidate comparison is inconclusive")
    if stage == "v4-combination-screen" and not report_obj.get("one_factor_comparison_available"):
        raise ValueError("one-factor candidates cannot be compared to this combination run; rebuild with matching provenance")
    candidates = report_obj["next_candidates"]
    if type(candidate_index) is not int or not 1 <= candidate_index <= min(3, len(candidates)):
        raise ValueError("candidate index must select an available top-3 passing candidate")
    candidate = Profile(**candidates[candidate_index - 1]["profile"])
    validation = build_validation_plan(candidate)
    # Фиксируем происхождение выбора, не подменяя следующий прогон старыми цифрами.
    evidence = {**validation["evidence"], "refinement_source": {
        "plan_sha256": plan_obj["plan_sha256"], "stage": stage,
        "provenance_sha256": provenance["provenance_sha256"], "candidate_rank": candidate_index,
        "candidate_id": candidates[candidate_index-1]["id"],
    }}
    return plan("validate", validation["cases"], evidence)
