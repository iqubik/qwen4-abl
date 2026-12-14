from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from v3_core import Profile, SCHEMA as V3_SCHEMA, atomic_json, digest, validate_plan
from v4_matrix import (
    SCHEMA, WORKING_PROFILE, build_screen_plan, build_validation_plan,
    validate_capabilities, _candidate_profiles, build_screen_report,
    build_combination_plan, _validate_completed_screen_results,
)
from v3_core import digest, REFERENCE_PROMPT

ROOT = Path(__file__).resolve().parents[2]


def caps(*, moe=True, mtp=True, mtp3=True):
    obj = {
        "schema": SCHEMA + ".capabilities",
        "expected_commit": "59b7165",
        "backend_version": "mock llama.cpp 59b7165",
        "backend_help_sha256": "a" * 64,
        "host_server": "mock-server.exe",
        "flags": {"--moe-cache-mib": moe, "--spec-type": mtp, "--spec-draft-n-max": mtp,
                  "--batch-size": True, "--ubatch-size": True, "--threads": True,
                  "--threads-batch": True, "--fit": True, "--fit-target": True,
                  "--load-mode": True, "--lazy-mode": True, "--cache-type-k": True,
                  "--cache-type-v": True, "--flash-attn": True, "--metrics": True},
        "features": {"mtp_depth_1": mtp, "mtp_depth_3": mtp3, "moe_cache": moe},
        "limitations": [],
    }
    obj["capabilities_sha256"] = digest(obj)
    return obj


class V4MatrixTests(unittest.TestCase):
    def measured_results(self, plan, *, control=(100.0, 10.0), special=None):
        special = special or {}
        results = []
        for case_obj in plan["cases"]:
            profile = Profile(**case_obj["profile"])
            rates = special.get(profile.key, control)
            payload = {"passed": True, "performance_comparable": True, "wall_seconds": 800.0,
                       "steps": [{"valid": True, "prompt_tokens": REFERENCE_PROMPT, "output_tokens": 192,
                                  "cache_tokens": 0, "prefill_tps": rates[0], "decode_tps": rates[1]}]}
            if profile.mtp:
                payload["mtp_evidence"] = {"verified": True, "draft_tokens": 100, "accepted_tokens": 60, "acceptance_rate": 0.6}
            results.append({"case": case_obj, "status": "PASS", "workload_result": payload,
                            "memory": {"memory_safe": True, "min_ram_gib": 6.0, "min_vram_mib": 600},
                            "log_evidence": {"no_reported_hard_error": True}})
        return results

    def test_working_reference_is_q8_u256_and_fixed_128k(self):
        self.assertEqual(WORKING_PROFILE, Profile(k="q8_0", v="q8_0", batch=512, ubatch=256, threads=6))
        self.assertEqual(WORKING_PROFILE.context, 131072)

    def test_full_screen_plan_has_reference_and_all_supported_dimensions(self):
        plan = build_screen_plan(caps(), 23)
        validate_plan(plan)
        self.assertEqual(plan["stage"], "v4-screen")
        self.assertEqual(len(plan["cases"]), 23)
        profiles = [Profile(**c["profile"]) for c in plan["cases"]]
        self.assertEqual(profiles[0], WORKING_PROFILE)
        self.assertIn(384, [p.ubatch for p in profiles])
        self.assertIn(768, [p.ubatch for p in profiles])
        self.assertIn(1024, [p.ubatch for p in profiles])
        self.assertIn(3, [p.mtp for p in profiles])
        self.assertIn(1024, [p.moe_cache for p in profiles])
        self.assertTrue(plan["evidence"]["allow_mtp3"])
        self.assertTrue(all(c["profile"]["context"] == 131072 for c in plan["cases"]))

    def test_moe_and_mtp_candidates_are_capability_gated(self):
        plan = build_screen_plan(caps(moe=False, mtp=False, mtp3=False), 23)
        profiles = [Profile(**c["profile"]) for c in plan["cases"]]
        self.assertFalse(any(p.moe_cache for p in profiles))
        self.assertFalse(any(p.mtp for p in profiles))
        self.assertFalse(plan["evidence"]["allow_mtp3"])

    def test_capability_record_tampering_is_rejected(self):
        obj = caps()
        obj["features"]["moe_cache"] = False
        with self.assertRaises(ValueError):
            validate_capabilities(obj)

    def test_budget_keeps_reference_first_and_is_bounded(self):
        plan = build_screen_plan(caps(), 6)
        self.assertEqual(len(plan["cases"]), 6)
        self.assertEqual(Profile(**plan["cases"][0]["profile"]), WORKING_PROFILE)
        with self.assertRaises(ValueError):
            build_screen_plan(caps(), 25)

    def test_small_budget_interleaves_supported_dimensions(self):
        plan = build_screen_plan(caps(), 8)
        profiles = [Profile(**item["profile"]) for item in plan["cases"]]
        self.assertEqual(len(profiles), 8)
        self.assertEqual(profiles[0], WORKING_PROFILE)
        self.assertTrue(any(p.mtp for p in profiles))
        self.assertTrue(any(p.moe_cache for p in profiles))
        self.assertTrue(any(p.fit_target != WORKING_PROFILE.fit_target for p in profiles))
        self.assertTrue(any(p.threads != WORKING_PROFILE.threads for p in profiles))
        self.assertTrue(any(p.threads_batch != WORKING_PROFILE.threads_batch for p in profiles))

    def test_validation_is_abba_against_q8_u256_and_all_three_workloads(self):
        candidate = WORKING_PROFILE.change(ubatch=384)
        plan = build_validation_plan(candidate)
        validate_plan(plan)
        self.assertEqual(len(plan["cases"]), 12)
        self.assertEqual(plan["evidence"]["baseline"], WORKING_PROFILE.as_dict())
        self.assertEqual([Profile(**plan["cases"][i]["profile"]).ubatch for i in (0, 3, 6, 9)], [256, 384, 384, 256])
        self.assertEqual({c["workload"] for c in plan["cases"]}, {"warm", "quality", "tools"})

    def test_mtp3_validation_requires_explicit_plan_evidence(self):
        candidate = WORKING_PROFILE.change(mtp=3)
        plan = build_validation_plan(candidate)
        self.assertTrue(plan["evidence"]["allow_mtp3"])
        self.assertEqual(len(plan["cases"]), 12)
        with self.assertRaises(ValueError):
            build_validation_plan(WORKING_PROFILE.change(mtp=2))

    def test_no_candidate_equal_to_working_reference(self):
        with self.assertRaises(ValueError):
            build_validation_plan(WORKING_PROFILE)

    def test_screen_report_ranks_only_passing_candidates_and_keeps_reference_labelled(self):
        plan = build_screen_plan(caps(), 3)
        results = []
        for case_obj, prefill, decode in zip(plan["cases"], (150.0, 170.0, 155.0), (17.0, 16.0, 22.0)):
            profile = Profile(**case_obj["profile"])
            payload = {"passed": True, "performance_comparable": True, "wall_seconds": 800.0,
                       "steps": [{"valid": True, "prompt_tokens": REFERENCE_PROMPT, "output_tokens": 192,
                                  "cache_tokens": 0, "prefill_tps": prefill, "decode_tps": decode}]}
            if profile.mtp:
                payload["mtp_evidence"] = {"verified": True, "draft_tokens": 100, "accepted_tokens": 60, "acceptance_rate": 0.6}
            results.append({"case": case_obj, "status": "PASS", "workload_result": payload,
                            "memory": {"memory_safe": True, "min_ram_gib": 6.0, "min_vram_mib": 600},
                            "log_evidence": {"no_reported_hard_error": True}})
        report = build_screen_report(plan, results)
        self.assertEqual(len(report["rows"]), 3)
        self.assertTrue(any(row["is_working_reference"] for row in report["rows"]))
        self.assertEqual(len(report["next_candidates"]), 2)
        self.assertTrue(all(not row["is_working_reference"] for row in report["next_candidates"]))
        self.assertTrue(all("normalized_estimate_seconds" in row for row in report["candidate_ranking"]))
        self.assertTrue(all(row["comparable_to_current_run"] for row in report["candidate_ranking"]))
        partial = build_screen_report(plan, results[:-1])
        self.assertIn("NOT_RUN", {item["status"] for item in partial["statuses"]})

    def test_combination_screen_uses_measured_one_factor_winners(self):
        screen = build_screen_plan(caps(), 23)
        results = self.measured_results(screen)
        combination = build_combination_plan(screen, results, budget=8,
                                             source_provenance_sha256="b" * 64)
        validate_plan(combination)
        self.assertEqual(combination["stage"], "v4-combination-screen")
        self.assertEqual(len(combination["cases"]), 8)
        self.assertEqual(set(combination["evidence"]["one_factor_winners"]),
                         {"batch_ubatch", "mtp", "moe_cache", "fit_target", "threads", "threads_batch"})
        self.assertEqual(combination["evidence"]["source_provenance_sha256"], "b" * 64)
        for candidate in combination["cases"][1:]:
            profile = Profile(**candidate["profile"])
            changed = sum(any(getattr(profile, field) != getattr(WORKING_PROFILE, field) for field in fields)
                          for fields in (("batch", "ubatch"), ("mtp",), ("moe_cache",),
                                         ("fit_target",), ("threads",), ("threads_batch",)))
            self.assertEqual(changed, 2, candidate["id"])

    def test_screen_budget_cannot_exceed_actual_maximum(self):
        with self.assertRaises(ValueError):
            build_screen_plan(caps(), 24)

    def test_quality_fail_and_supported_skips_do_not_block_combination_planning(self):
        screen = build_screen_plan(caps(), 23)
        results = self.measured_results(screen)
        results[1]["status"] = "QUALITY_FAIL"
        results[2]["status"] = "SKIPPED_UNSUPPORTED"
        results[3]["status"] = "SKIPPED_UNSAFE_MEMORY"
        combination = build_combination_plan(screen, results, budget=6,
                                             source_provenance_sha256="c" * 64)
        self.assertEqual(len(combination["cases"]), 6)
        self.assertNotIn(results[1]["case"]["id"], combination["evidence"]["one_factor_winners"].values())

    def test_technical_failure_incomplete_screen_and_failed_control_are_blockers(self):
        screen = build_screen_plan(caps(), 23)
        results = self.measured_results(screen)
        failed = [dict(result) for result in results]
        failed[1]["status"] = "FAILED"
        with self.assertRaisesRegex(ValueError, "technical failure"):
            build_combination_plan(screen, failed, source_provenance_sha256="d" * 64)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            build_combination_plan(screen, results[:-1], source_provenance_sha256="d" * 64)
        control_failed = [dict(result) for result in results]
        control_failed[0]["status"] = "QUALITY_FAIL"
        with self.assertRaisesRegex(ValueError, "control did not pass"):
            build_combination_plan(screen, control_failed, source_provenance_sha256="d" * 64)

    def test_batch_ubatch_winner_accepts_a_batch_only_change(self):
        screen = build_screen_plan(caps(), 23)
        batch_only = WORKING_PROFILE.change(batch=1024)
        special = {batch_only.key: (300.0, 30.0)}
        results = self.measured_results(screen, special=special)
        combo = build_combination_plan(screen, results, budget=6,
                                       source_provenance_sha256="e" * 64)
        selected_id = combo["evidence"]["one_factor_winners"]["batch_ubatch"]
        selected_case = next(case_obj for case_obj in screen["cases"] if case_obj["id"] == selected_id)
        self.assertEqual(Profile(**selected_case["profile"]), batch_only)

    def test_refinement_compares_singles_and_combinations_and_falls_back_to_single(self):
        screen = build_screen_plan(caps(), 23)
        batch_only = WORKING_PROFILE.change(batch=1024)
        source_results = self.measured_results(screen, special={batch_only.key: (300.0, 30.0)})
        source_hash = "f" * 64
        combination = build_combination_plan(screen, source_results, budget=6,
                                             source_provenance_sha256=source_hash)
        combo_results = self.measured_results(combination, control=(80.0, 8.0))
        report = build_screen_report(combination, combo_results,
                                     run_provenance_sha256=source_hash)
        self.assertTrue(report["one_factor_comparison_available"])
        self.assertEqual(report["next_candidates"][0]["profile_key"], batch_only.key)
        self.assertEqual(report["next_candidates"][0]["candidate_source"], "measured-in-one-factor-screen")
        self.assertEqual(len(build_validation_plan(Profile(**report["next_candidates"][0]["profile"]))["cases"]), 12)

        incompatible = build_screen_report(combination, combo_results,
                                           run_provenance_sha256="0" * 64)
        self.assertFalse(incompatible["one_factor_comparison_available"])
        self.assertTrue(all(row["candidate_source"] == "measured-in-this-run"
                            for row in incompatible["next_candidates"]))
        self.assertTrue(incompatible["incomparable_one_factor_measurements"])

    def test_one_factor_screen_can_fall_back_directly_to_validation(self):
        screen = build_screen_plan(caps(), 23)
        batch_only = WORKING_PROFILE.change(batch=1024)
        results = self.measured_results(screen, special={batch_only.key: (300.0, 30.0)})
        report = build_screen_report(screen, results)
        self.assertEqual(report["next_candidates"][0]["profile_key"], batch_only.key)
        validation = build_validation_plan(Profile(**report["next_candidates"][0]["profile"]))
        self.assertEqual(validation["stage"], "validate")


class V4CliTests(unittest.TestCase):
    TEST_CATEGORY = "integration"

    def measured_results(self, plan, *, control=(100.0, 10.0), special=None,
                         nonpassing=None):
        special = special or {}
        nonpassing = nonpassing or {}
        results = []
        for case_obj in plan["cases"]:
            profile = Profile(**case_obj["profile"])
            prefill, decode = special.get(profile.key, control)
            status = nonpassing.get(case_obj["id"], "PASS")
            payload = {"passed": status == "PASS", "performance_comparable": True,
                       "wall_seconds": 800.0,
                       "steps": [{"valid": True, "prompt_tokens": REFERENCE_PROMPT,
                                  "output_tokens": 192, "cache_tokens": 0,
                                  "prefill_tps": prefill, "decode_tps": decode}]}
            if profile.mtp:
                payload["mtp_evidence"] = {"verified": True, "draft_tokens": 100, "accepted_tokens": 60, "acceptance_rate": 0.6}
            results.append({"case": case_obj, "status": status,
                            "error": "synthetic rejected case" if status != "PASS" else None,
                            "workload_result": payload,
                            "memory": {"memory_safe": True, "min_ram_gib": 6.0,
                                       "min_vram_mib": 600},
                            "log_evidence": {"no_reported_hard_error": True}})
        return results

    def write_run(self, folder, plan_obj, results, provenance_sha256):
        atomic_json(folder / "plan.json", plan_obj)
        atomic_json(folder / "run.json", {"plan_sha256": plan_obj["plan_sha256"],
                                          "provenance_sha256": provenance_sha256})
        provenance = {"fixture": "synthetic-v4-cli", "provenance_sha256": provenance_sha256}
        self.assertEqual(digest({k: v for k, v in provenance.items() if k != "provenance_sha256"}),
                         provenance_sha256)
        atomic_json(folder / "provenance.json", provenance)
        atomic_json(folder / "state.json", {"status": "FINISHED", "pid": 0})
        for result in results:
            attempt = folder / "cases" / result["case"]["id"] / "attempt-0001"
            attempt.mkdir(parents=True)
            stored = {"schema": V3_SCHEMA, **result,
                      "provenance_sha256": provenance_sha256, "elapsed_seconds": 1.0,
                      "started": "synthetic", "ended": "synthetic", "artifacts": {}}
            stored["result_sha256"] = digest(stored)
            atomic_json(attempt / "result.json", stored)

    def test_v4_report_and_report_cli_share_provenance_aware_ranking(self):
        temp_root = ROOT / "tmp"
        temp_root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temp_root, prefix="v4-cli-report-") as temp:
            work = Path(temp)
            provenance_sha256 = digest({"fixture": "synthetic-v4-cli"})
            source_plan = build_screen_plan(caps(), 23)
            batch_only = WORKING_PROFILE.change(batch=1024)
            source_results = self.measured_results(
                source_plan, special={batch_only.key: (300.0, 30.0)},
                nonpassing={source_plan["cases"][1]["id"]: "QUALITY_FAIL",
                            source_plan["cases"][2]["id"]: "SKIPPED_UNSUPPORTED"})
            combination_plan = build_combination_plan(
                source_plan, source_results, budget=8,
                source_provenance_sha256=provenance_sha256)
            combination_results = self.measured_results(
                combination_plan, control=(80.0, 8.0),
                nonpassing={combination_plan["cases"][1]["id"]: "SKIPPED_UNSUPPORTED"})
            run_dir = work / "combo-run"
            run_dir.mkdir()
            self.write_run(run_dir, combination_plan, combination_results, provenance_sha256)

            attempt = next((run_dir / "cases").glob("*/attempt-0001"))
            unsafe = attempt / "new-report.json"
            for command in ('v4-report','report'):
                result = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "lab" / "dev1" / "lab.py"),
                                         command, str(run_dir), "--out", str(unsafe)], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(unsafe.exists())
                self.assertFalse(unsafe.with_suffix(".md").exists())

            v4_json = work / "v4-report.json"
            standard_json = work / "report.json"
            commands = (
                [sys.executable, "-I", "-B", str(ROOT / "lab" / "dev1" / "lab.py"),
                 "v4-report", str(run_dir), "--out", str(v4_json)],
                [sys.executable, "-I", "-B", str(ROOT / "lab" / "dev1" / "lab.py"),
                 "report", str(run_dir), "--out", str(standard_json)],
            )
            outputs = []
            for command in commands:
                completed = subprocess.run(command, cwd=ROOT, stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, text=True, timeout=30,
                                           check=False)
                self.assertEqual(completed.returncode, 0, completed.stdout)
                outputs.append(completed.stdout)

            v4_obj = json.loads(v4_json.read_text(encoding="utf-8"))
            standard_obj = json.loads(standard_json.read_text(encoding="utf-8"))
            self.assertEqual(v4_obj, standard_obj)
            self.assertEqual(v4_obj["next_candidates"][0]["profile_key"], batch_only.key)
            self.assertEqual(v4_obj["next_candidates"][0]["candidate_source"],
                             "measured-in-one-factor-screen")
            sources = {row["candidate_source"] for row in v4_obj["candidate_ranking"]}
            self.assertEqual(sources, {"measured-in-this-run", "measured-in-one-factor-screen"})
            self.assertTrue(v4_obj["incomparable_one_factor_measurements"] == [])
            v4_md = v4_json.with_suffix(".md").read_text(encoding="utf-8")
            standard_md = standard_json.with_suffix(".md").read_text(encoding="utf-8")
            self.assertEqual(v4_md, standard_md)
            self.assertIn("measured-in-one-factor-screen", v4_md)
            self.assertIn("SKIPPED_UNSUPPORTED", v4_md)
            self.assertIn("QUALITY_FAIL", v4_md)



if __name__ == "__main__":
    unittest.main()
