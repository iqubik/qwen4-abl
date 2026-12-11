#!/usr/bin/env python3
"""Run the complete Qwen4 TestGate and keep all logs/temp inside the repository."""
from __future__ import annotations

import os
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


def _enable_ansi() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _run_step(label: str, command: list[str], env: dict[str, str],
              step_log: Path, combined_log: Path) -> int:
    print(f"\n===== {label} =====", flush=True)
    with step_log.open("w", encoding="utf-8", newline="\n") as own, \
         combined_log.open("a", encoding="utf-8", newline="\n") as combined:
        own.write(f"COMMAND: {command!r}\nCWD: {ROOT}\n\n")
        combined.write(f"\n===== {label} =====\nCOMMAND: {command!r}\n")
        try:
            process = subprocess.Popen(
                command, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", bufsize=1,
            )
        except OSError as exc:
            message = f"[LAUNCH ERROR] {type(exc).__name__}: {exc}\n"
            sys.stdout.write(message)
            own.write(message)
            combined.write(message)
            own.write("\nEXIT_CODE=127\n")
            combined.write("\nEXIT_CODE=127\n")
            return 127
        assert process.stdout is not None
        for line in process.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            own.write(line)
            combined.write(line)
        code = process.wait()
        own.write(f"\nEXIT_CODE={code}\n")
        combined.write(f"\nEXIT_CODE={code}\n")
    print(f"[{ 'PASS' if code == 0 else 'FAIL' }] {label}: exit {code}", flush=True)
    return code


def _finish(status: int, run_dir: Path, python_log: Path,
            powershell_log: Path, combined_log: Path,
            timings_json: Path) -> int:
    with combined_log.open("a", encoding="utf-8") as handle:
        handle.write(f"\nFINAL_EXIT_CODE={status}\nFinished: {datetime.now().astimezone().isoformat()}\n")
        if timings_json.is_file():
            handle.write(f"TEST_TIMINGS_JSON: {timings_json.resolve()}\n")
    _enable_ansi()
    log_path = str(combined_log.resolve())
    if sys.stdout.isatty():
        print(f"\x1b[1;96m[TESTGATE LOG] {log_path}\x1b[0m", flush=True)
    else:
        print(f"[TESTGATE LOG] {log_path}", flush=True)
    print(f"[TESTGATE LOG DIR] {run_dir.resolve()}", flush=True)
    print(f"[TESTGATE PYTHON LOG] {python_log.resolve()}", flush=True)
    print(f"[TESTGATE POWERSHELL LOG] {powershell_log.resolve()}", flush=True)
    if timings_json.is_file():
        if sys.stdout.isatty():
            print(f"\x1b[1;96m[TESTGATE TIMINGS] {timings_json.resolve()}\x1b[0m", flush=True)
        else:
            print(f"[TESTGATE TIMINGS] {timings_json.resolve()}", flush=True)
    return status


def main() -> int:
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
    print(f"[TESTGATE] Project temp: {temp_dir}", flush=True)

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
            print(message, end="", flush=True)
            with combined_log.open("a", encoding="utf-8") as handle:
                handle.write(message)
            python_log.write_text("NOT RUN: Embedded Python preflight failed.\n" + message, encoding="utf-8")
            powershell_log.write_text("NOT RUN: Embedded Python preflight failed.\n", encoding="utf-8")
            return _finish(3, run_dir, python_log, powershell_log, combined_log, timings_json)

    python_command = [sys.executable, "-B", str(ROOT / "testing" / "run_tests.py")]
    py_rc = _run_step("Embedded Python offline/unit/integration tests", python_command,
                      env, python_log, combined_log)
    if py_rc != 0:
        ps_rc = None
        powershell_log.write_text("SKIPPED: Python test suite failed; PowerShell self-test not started.\n", encoding="utf-8")
    elif os.name == "nt":
        powershell = os.environ.get("QWEN_POWERSHELL", "powershell.exe")
        ps_command = [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
                      "-File", str(ROOT / "management" / "qwen4-menu.ps1"), "-SelfTest"]
        ps_rc = _run_step("PowerShell menu self-test", ps_command,
                          env, powershell_log, combined_log)
    else:
        ps_rc = None
        powershell_log.write_text("SKIPPED: PowerShell menu self-test is Windows-only.\n", encoding="utf-8")

    if py_rc == 0 and (ps_rc == 0 or ps_rc is None and os.name != "nt"):
        status = 0
        print("\n[PASS] TEST GATE: all applicable checks passed.", flush=True)
    else:
        status = py_rc or ps_rc or 1
        print("\n[FAIL] TEST GATE: one or more checks failed.", flush=True)
    return _finish(status, run_dir, python_log, powershell_log, combined_log, timings_json)


if __name__ == "__main__":
    raise SystemExit(main())
