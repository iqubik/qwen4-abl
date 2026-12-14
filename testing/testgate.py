#!/usr/bin/env python3
"""Run the complete Qwen4 TestGate and keep all logs/temp inside the repository."""
from __future__ import annotations

import hashlib
import json
import os
import queue
import threading
import time
import re
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_PYTHON = ROOT / "core" / "python313" / "python.exe"

GIT_ISOLATION_NAMES = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
    "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
})


def _isolated_test_environment(source: dict[str, str]) -> dict[str, str]:
    """Keep caller Git configuration/repository overrides out of TestGate children."""
    env = dict(source)
    for name in tuple(env):
        upper = name.upper()
        if upper.startswith("GIT_CONFIG_") or upper in GIT_ISOLATION_NAMES:
            env.pop(name, None)
    return env


def _source_snapshot(root: Path, env: dict[str, str]) -> dict:
    """Fingerprint HEAD, staged entries and raw tracked/nonignored worktree bytes."""
    if not os.path.lexists(root / ".git"):
        return {"status": "NOT_AVAILABLE", "reason": "not a Git checkout"}

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", f"safe.directory={root.resolve().as_posix()}", "-C", str(root), *args],
            env=env, stderr=subprocess.PIPE, timeout=15)

    def state():
        head = git("rev-parse", "--verify", "HEAD").decode("ascii").strip()
        index = git("ls-files", "--stage", "-z")
        names = git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
        return head, index, names

    try:
        start = state()
        head, index, names = start
        gitlinks = {record.split(b"\t", 1)[1] for record in index.split(b"\0") if record.startswith(b"160000 ")}
        digest = hashlib.sha256()
        paths = sorted(set(names.split(b"\0")) - {b""})

        def add(*parts):
            for part in parts:
                digest.update(len(part).to_bytes(8, "big"))
                digest.update(part)

        for name in paths:
            candidate = root / os.fsdecode(name)
            if name in gitlinks:
                add(name, b"gitlink-index-only")
                continue
            if (not candidate.is_relative_to(root) or ".." in candidate.parts
                    or any(parent.is_symlink() or parent.is_junction()
                           for parent in candidate.parents if parent.is_relative_to(root) and parent != root)):
                return {"status": "NOT_AVAILABLE", "reason": "unsafe worktree path"}
            try:
                before = candidate.lstat()
            except FileNotFoundError:
                add(name, b"missing")
                continue
            if stat.S_ISLNK(before.st_mode):
                add(name, b"symlink", os.fsencode(os.readlink(candidate)))
            elif stat.S_ISREG(before.st_mode):
                with candidate.open("rb") as handle:
                    file_digest = hashlib.file_digest(handle, "sha256").digest()
                add(name, b"regular", str(before.st_mode).encode(), file_digest)
            else:
                return {"status": "NOT_AVAILABLE", "reason": "unsupported worktree entry"}
            after = candidate.lstat()
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_ino) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_ino):
                return {"status": "CHANGED_DURING_CAPTURE"}
        if start != state():
            return {"status": "CHANGED_DURING_CAPTURE"}
        return {"status": "CAPTURED", "head": head, "index_sha256": hashlib.sha256(index).hexdigest(),
                "worktree_sha256": digest.hexdigest(), "files": len(paths), "gitlinks_index_only": len(gitlinks)}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"status": "NOT_AVAILABLE", "reason": type(exc).__name__}


def _source_verdict(before, after):
    statuses = {before["status"], after["status"]}
    if "CHANGED_DURING_CAPTURE" in statuses:
        return "CHANGED"
    if statuses != {"CAPTURED"}:
        return "UNVERIFIED"
    return "UNCHANGED" if before == after else "CHANGED"


def _both_source_snapshots_are_archive(before, after):
    # Для распакованного ZIP Git не нужен. Если Git был виден хотя бы на одном
    # конце (или не смог прочитать дерево), успешный прогон не выдаём.
    missing = {"status": "NOT_AVAILABLE", "reason": "not a Git checkout"}
    return before == after == missing


_SGR = re.compile(r"\x1b\[[0-9;:]*m")
_STATUS = re.compile(r"(?<= )status=(PASS|FAIL|ERROR|UNEXPECTED_SUCCESS|SKIP|XFAIL)(?= )")

_PALETTE = {"Cyan": 36, "Green": 32, "Red": 31, "Yellow": 33}
_STATUS_COLORS = {"PASS": "Green", "FAIL": "Red", "ERROR": "Red", "UNEXPECTED_SUCCESS": "Red",
                  "SKIP": "Yellow", "XFAIL": "Yellow"}
_TIMING_COLUMNS = re.compile(
    r"^(?:unit|integration|entrypoint)\s+\d+\s+(?P<pass>\d+)\s+(?P<fail>\d+)"
    r"\s+(?P<error>\d+)\s+(?P<skip>\d+)\s+\d+\.\d+s$")
_TIMING_ALL = re.compile(r"^(?P<label>ALL TESTS)\s+(?P<count>\d+)\s+(?P<seconds>\d+\.\d+s)$")
_SLOW_TEST = re.compile(
    r"^\s*\d+\.\s+(?P<seconds>\d+\.\d+s)\s+\[(?:unit|integration|entrypoint)/"
    r"(?P<status>PASS|FAIL|ERROR|UNEXPECTED_SUCCESS|SKIP|XFAIL)\] ")
_SOURCE_VERDICT = re.compile(r"^(?P<label>\[TESTGATE SOURCE\]) (?P<status>UNCHANGED|CHANGED|UNVERIFIED)$")
_MENU_TOTAL = re.compile(
    r"^(?P<label>Entries:)\s+\d+;\s+(?P<ast>PowerShell AST checks:)\s+\d+;\s+failures:\s+(?P<fail>\d+)$")


def _enable_ansi() -> bool:
    if "NO_COLOR" in os.environ or not sys.stdout.isatty():
        return False
    if os.name != "nt":
        return os.environ.get("TERM") != "dumb"
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        handle = kernel32.GetStdHandle(wintypes.DWORD(-11))
        mode = wintypes.DWORD()
        return bool(kernel32.GetConsoleMode(handle, ctypes.byref(mode))
                    and (mode.value & 4 or kernel32.SetConsoleMode(handle, mode.value | 4)))
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _highlights(line: str):
    """Return non-overlapping label spans; this policy is mirrored by the menu."""
    x = line.rstrip("\r\n")

    def mark(match, group, color):
        return (*match.span(group), color)

    if x.startswith(("====", "CATEGORY ", "TOP 10 SLOWEST TESTS")):
        return [(0, len(x), "Cyan")]
    for tag, color in (("[PASS]", "Green"), ("[FAIL]", "Red"), ("[ERROR]", "Red"),
                       ("[LAUNCH ERROR]", "Red"), ("[WARN]", "Yellow"), ("[HEARTBEAT]", "Yellow"),
                       ("[TESTGATE]", "Cyan"), ("[TESTGATE LOG]", "Cyan"), ("[TESTGATE TIMINGS]", "Cyan"),
                       ("[TEST TIMINGS JSON]", "Cyan"), ("[TEST START]", "Cyan")):
        if x.startswith(tag):
            return [(0, len(tag), color)]
    if x.startswith("[TEST DONE]"):
        status = _STATUS.search(x)
        return [(0, len("[TEST DONE]"), _STATUS_COLORS[status[1]] if status else "Cyan")]
    if m := _TIMING_COLUMNS.fullmatch(x):
        return [mark(m, group, color) for group, color in
                (("pass", "Green"), ("fail", "Red"), ("error", "Red"), ("skip", "Yellow"))
                if int(m[group])]
    if m := _TIMING_ALL.fullmatch(x):
        return [mark(m, group, "Cyan") for group in ("label", "count", "seconds")]
    if m := _SLOW_TEST.match(x):
        return [mark(m, "seconds", "Cyan"), mark(m, "status", _STATUS_COLORS[m["status"]])]
    if m := _SOURCE_VERDICT.fullmatch(x):
        color = {"UNCHANGED": "Green", "CHANGED": "Red", "UNVERIFIED": "Yellow"}[m["status"]]
        return [mark(m, "label", "Cyan"), mark(m, "status", color)]
    if m := _MENU_TOTAL.fullmatch(x):
        spans = [mark(m, "label", "Cyan"), mark(m, "ast", "Cyan")]
        if int(m["fail"]):
            spans.append(mark(m, "fail", "Red"))
        return spans
    if x.lstrip().startswith("ЗАБЛОКИРОВАНО:"):
        start = len(x) - len(x.lstrip())
        return [(start, start + len("ЗАБЛОКИРОВАНО:"), "Yellow")]
    return []


def _styled(line: str, enabled: bool) -> str:
    if not enabled:
        return line
    parts = []
    pos = 0
    for start, end, color in _highlights(line):
        parts.extend((line[pos:start], f"\x1b[{_PALETTE[color]}m{line[start:end]}\x1b[0m"))
        pos = end
    return "".join(parts) + line[pos:]


def _say(line: str, ansi: bool, *, end: str = "\n") -> None:
    print(_styled(line, ansi), end=end, flush=True)


class ChildOutputTimeout(TimeoutError):
    pass


_CHILD_OUTPUT_GRACE_SECONDS = 2.0


def _run_step(label: str, command: list[str], env: dict[str, str],
              step_log: Path, combined_log: Path, *, ansi: bool = False) -> int:
    print(flush=True)
    _say(f"===== {label} =====", ansi)
    child_env = dict(env, NO_COLOR="1", PYTHON_COLORS="0")
    with step_log.open("w", encoding="utf-8", newline="\n", buffering=1) as own, \
         combined_log.open("a", encoding="utf-8", newline="\n", buffering=1) as combined:
        own.write(f"COMMAND: {command!r}\nCWD: {ROOT}\n\n")
        combined.write(f"\n===== {label} =====\nCOMMAND: {command!r}\n")
        try:
            process = subprocess.Popen(
                command, cwd=ROOT, env=child_env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8",
                errors="replace", bufsize=1,
            )
        except OSError as exc:
            message = f"[LAUNCH ERROR] {type(exc).__name__}: {exc}\n"
            _say(message, ansi, end="")
            own.write(message)
            combined.write(message)
            own.write("\nEXIT_CODE=127\n")
            combined.write("\nEXIT_CODE=127\n")
            return 127
        assert process.stdout is not None
        # Ctrl+C доставляется главному потоку: не блокируем его на readline.
        lines = queue.Queue(maxsize=256)
        stop_reader = threading.Event()
        def offer(item):
            while not stop_reader.is_set():
                try:
                    lines.put(item,timeout=.1)
                    return True
                except queue.Full:
                    continue
            return False

        def read_output():
            try:
                with process.stdout:
                    for raw in process.stdout:
                        if not offer(raw): break
            except Exception as exc:
                offer(exc)
            finally:
                offer(None)

        def drain(deadline=None):
            exit_at = None
            while deadline is None or time.monotonic() < deadline:
                if process.poll() is not None:
                    exit_at = exit_at or time.monotonic()
                    if time.monotonic() - exit_at > _CHILD_OUTPUT_GRACE_SECONDS:
                        raise ChildOutputTimeout("child exited without closing its output")
                try:
                    row = lines.get(timeout=.1)
                except queue.Empty:
                    continue
                if row is None:
                    return
                if isinstance(row, Exception):
                    raise row
                line = _SGR.sub("", row)
                own.write(line)
                combined.write(line)
                if deadline is None:
                    _say(line, ansi, end="")
        try:
            threading.Thread(target=read_output, daemon=True).start()
            drain()
            code = process.wait()
        except BaseException as exc:
            interrupted = isinstance(exc, KeyboardInterrupt)
            deadline = time.monotonic() + (3 if interrupted else 0)
            if interrupted:
                try:
                    drain(deadline)
                except (OSError, ValueError, KeyboardInterrupt):
                    pass
            try:
                code = process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                try: code = process.wait(timeout=2)
                except subprocess.TimeoutExpired: code = None
            for handle in (own, combined):
                handle.write(f"\nABORTED: {type(exc).__name__}; child exit={code!r}\n")
            if isinstance(exc,ChildOutputTimeout):
                code=124
            elif interrupted:
                code=130
            else:
                raise
        finally:
            stop_reader.set()
        own.write(f"\nEXIT_CODE={code}\n")
        combined.write(f"\nEXIT_CODE={code}\n")
    _say(f"[{ 'PASS' if code == 0 else 'FAIL' }] {label}: exit {code}", ansi)
    return code


def _finish(status: int, run_dir: Path, python_log: Path,
            powershell_log: Path, combined_log: Path,
            timings_json: Path, *, ansi: bool) -> int:
    with combined_log.open("a", encoding="utf-8") as handle:
        handle.write(f"\nFINAL_EXIT_CODE={status}\nFinished: {datetime.now().astimezone().isoformat()}\n")
        if timings_json.is_file():
            handle.write(f"TEST_TIMINGS_JSON: {timings_json.resolve()}\n")
    _say(f"[TESTGATE LOG] {combined_log.resolve()}", ansi)
    print(f"[TESTGATE LOG DIR] {run_dir.resolve()}", flush=True)
    print(f"[TESTGATE PYTHON LOG] {python_log.resolve()}", flush=True)
    print(f"[TESTGATE POWERSHELL LOG] {powershell_log.resolve()}", flush=True)
    if timings_json.is_file():
        _say(f"[TESTGATE TIMINGS] {timings_json.resolve()}", ansi)
    return status



def validate_python_receipt(path: Path) -> None:
    receipt = json.loads(path.read_text(encoding="utf-8-sig"))
    categories = {"unit", "integration", "entrypoint"}
    if not isinstance(receipt, dict) or receipt.get("schema") != "qwen4-test-timings-v1":
        raise ValueError("unexpected Python test receipt schema")
    tests, fixtures = receipt.get("tests"), receipt.get("fixture_outcomes")
    count = receipt.get("tests_run")
    if type(count) is not int or count < 1 or not isinstance(tests, list) or len(tests) != count:
        raise ValueError("Python test receipt is empty or internally inconsistent")
    if not isinstance(fixtures, list) or not isinstance(receipt.get("categories"), dict):
        raise ValueError("Python receipt is missing category or fixture outcomes")
    keys = {"PASS":"pass", "SKIP":"skip", "XFAIL":"xfail"}
    seen = set()
    observed = {category:{key:0 for key in ("tests","pass","skip","xfail","fail","error","unexpected_success")}
                for category in categories}
    for rows, fixture in ((tests, False), (fixtures, True)):
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Python receipt contains an invalid outcome")
            category, status, name = (row.get(k) for k in ("category","status","test"))
            if not isinstance(category,str) or category not in categories or not isinstance(status,str) or status not in keys:
                raise ValueError("Python receipt contains an unknown or failing outcome")
            if not isinstance(name,str) or not name.strip() or (not fixture and name in seen):
                raise ValueError("Python receipt contains an empty or duplicate test ID")
            if fixture and status != "SKIP":
                raise ValueError("fixture receipt contains an invalid successful outcome")
            if not fixture:
                observed[category]["tests"] += 1
                seen.add(name)
            observed[category][keys[status]] += 1
    manifest = receipt["categories"]
    if set(manifest) != categories:
        raise ValueError("Python receipt categories do not match the test contract")
    for category, expected in observed.items():
        actual = manifest[category]
        if (not expected["pass"] or not isinstance(actual,dict) or
                any(type(actual.get(key)) is not int or actual[key] != value for key,value in expected.items())):
            raise ValueError(f"Python receipt does not verify category: {category}")


def validate_menu_receipt(path: Path) -> None:
    pattern = r"^Entries: (\d+); PowerShell AST checks: (\d+); failures: (\d+)\s*$"
    summaries = re.findall(pattern, path.read_text(encoding="utf-8-sig"), re.M)
    if len(summaries) != 1:
        raise ValueError("PowerShell self-test produced no unique summary")
    entries, checked, failures = map(int,summaries[0])
    if not 0 < checked <= entries or failures:
        raise ValueError("PowerShell self-test reported incomplete or failed checks")

def main() -> int:
    ansi = _enable_ansi()
    _say("===== QWEN4 LOCAL LAB - TEST GATE =====", ansi)
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    run_dir = ROOT / "tmp" / "testgate" / stamp
    temp_dir = run_dir / "temp"
    run_dir.mkdir(parents=True, exist_ok=False)
    temp_dir.mkdir(parents=True, exist_ok=False)
    python_log = run_dir / "python-tests.log"
    powershell_log = run_dir / "powershell-selftest.log"
    combined_log = run_dir / "testgate.log"
    timings_json = run_dir / "python-test-timings.json"

    env = _isolated_test_environment(os.environ)
    env["QWEN_PROJECT_TEMP"] = str(temp_dir)
    for name in ("TEMP", "TMP", "TMPDIR"):
        env[name] = str(temp_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["QWEN_TEST_TIMINGS_JSON"] = str(timings_json)

    combined_log.write_text(
        f"QWEN4 TESTGATE\nStarted: {datetime.now().astimezone().isoformat()}\n"
        f"Project: {ROOT}\nRun directory: {run_dir}\nTemp directory: {temp_dir}\n",
        encoding="utf-8",
    )
    _say(f"[TESTGATE] Project temp: {temp_dir}", ansi)

    if os.name == "nt":
        preflight_errors = []
        if Path(sys.executable).resolve() != EXPECTED_PYTHON.resolve():
            preflight_errors.append(f"wrong interpreter: {sys.executable}; expected: {EXPECTED_PYTHON}")
        if sys.version_info[:3] != (3, 13, 3):
            preflight_errors.append(f"wrong version: {sys.version_info[:3]}")
        if not sys.flags.isolated:
            preflight_errors.append("isolated flag is not active")
        if not sys.flags.dont_write_bytecode:
            preflight_errors.append("-B/dont_write_bytecode is not active")
        if "site" in sys.modules:
            preflight_errors.append("site startup must remain disabled in base embedded runtime")
        if preflight_errors:
            message = "[FAIL] Embedded Python preflight: " + "; ".join(preflight_errors) + "\n"
            _say(message, ansi, end="")
            with combined_log.open("a", encoding="utf-8") as handle:
                handle.write(message)
            python_log.write_text("NOT RUN: Embedded Python preflight failed.\n" + message, encoding="utf-8")
            powershell_log.write_text("NOT RUN: Embedded Python preflight failed.\n", encoding="utf-8")
            return _finish(3, run_dir, python_log, powershell_log, combined_log, timings_json, ansi=ansi)

    fixture_template = temp_dir / "empty-git-template"
    fixture_template.mkdir()
    child_env = dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                     GIT_TERMINAL_PROMPT="0", GIT_TEMPLATE_DIR=str(fixture_template))
    # Временные Git-фикстуры не читают подпись, исключения и hooks пользователя;
    # идентичность настоящего checkout считаем с его правилами игнорирования.
    before = _source_snapshot(ROOT, env)
    with combined_log.open("a", encoding="utf-8") as handle:
        handle.write(f"SOURCE_START: {json.dumps(before, sort_keys=True)}\n")
    python_command = [sys.executable, "-B", str(ROOT / "testing" / "run_tests.py")]
    py_rc = _run_step("Embedded Python offline/unit/integration tests", python_command,
                      child_env, python_log, combined_log, ansi=ansi)
    def require_receipt(label, validator, artifact):
        try:
            validator(artifact)
            return 0
        except (OSError,ValueError) as exc:
            message=f"[FAIL] {label} evidence: {exc}"
            _say(message,ansi)
            with combined_log.open("a",encoding="utf-8") as handle:
                handle.write(message+"\n")
            return 5

    if py_rc==0:
        py_rc=require_receipt("Python",validate_python_receipt,timings_json)
    if py_rc != 0:
        ps_rc = None
        powershell_log.write_text("SKIPPED: Python test suite failed; PowerShell self-test not started.\n", encoding="utf-8")
    elif os.name == "nt":
        powershell = os.environ.get("QWEN_POWERSHELL", "powershell.exe")
        ps_command = [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                      "-File", str(ROOT / "management" / "qwen4-menu.ps1"), "-SelfTest"]
        ps_rc = _run_step("PowerShell menu self-test", ps_command,
                          child_env, powershell_log, combined_log, ansi=ansi)
        if ps_rc==0:
            ps_rc=require_receipt("PowerShell",validate_menu_receipt,powershell_log)
    else:
        ps_rc = None
        powershell_log.write_text("SKIPPED: PowerShell menu self-test is Windows-only.\n", encoding="utf-8")

    after = _source_snapshot(ROOT, env)
    source_verdict = _source_verdict(before, after)
    with combined_log.open("a", encoding="utf-8") as handle:
        handle.write(f"SOURCE_END: {json.dumps(after, sort_keys=True)}\nSOURCE_VERDICT: {source_verdict}\n")
    _say(f"[TESTGATE SOURCE] {source_verdict}", ansi)

    applicable_passed = py_rc == 0 and (ps_rc == 0 or ps_rc is None and os.name != "nt")
    status = 0 if applicable_passed else py_rc or ps_rc or 1
    if source_verdict == "CHANGED":
        _say("[FAIL] TEST GATE: source changed during validation; rerun against a stable checkout.", ansi)
        status = status or 4
    elif source_verdict == "UNVERIFIED" and not _both_source_snapshots_are_archive(before, after):
        _say("[FAIL] TEST GATE: could not certify Git checkout identity.", ansi)
        status = status or 4
    elif status:
        _say("[FAIL] TEST GATE: one or more checks failed.", ansi)
    else:
        suffix = " (source identity unverified)" if source_verdict == "UNVERIFIED" else ""
        _say(f"[PASS] TEST GATE: all applicable checks passed{suffix}.", ansi)
    return _finish(status, run_dir, python_log, powershell_log, combined_log, timings_json, ansi=ansi)


if __name__ == "__main__":
    raise SystemExit(main())
