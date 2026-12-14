#!/usr/bin/env python3
"""Run repository tests with per-test timing, progress and category summaries."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from time import perf_counter

def _strip_windows_extended_prefix(value: str) -> str:
    """Keep short project temp paths in ordinary Win32 DOS/UNC form.

    pathlib.resolve() can return a ``\\\\?\\`` namespace path. These are valid
    for filesystem APIs but should not become subprocess argv[0].
    """
    if os.name != "nt":
        return value
    if value.startswith("\\\\?\\UNC\\"):
        plain = "\\\\" + value[8:]
        return plain if len(plain) < 260 else value
    if value.startswith("\\\\?\\"):
        plain = value[4:]
        return plain if len(plain) < 260 else value
    return value


def _resolved_project_path(path: str | Path) -> Path:
    return Path(_strip_windows_extended_prefix(str(Path(path).resolve())))


ROOT = _resolved_project_path(Path(__file__).resolve().parents[1])
PROJECT_TEMP_ROOT = _resolved_project_path(ROOT / "tmp")
PROJECT_TEMP = _resolved_project_path(os.environ.get("QWEN_PROJECT_TEMP", PROJECT_TEMP_ROOT / "tests"))
if not PROJECT_TEMP.is_relative_to(PROJECT_TEMP_ROOT):
    raise RuntimeError(f"QWEN_PROJECT_TEMP must be inside repository tmp/: {PROJECT_TEMP}")
PROJECT_TEMP.mkdir(parents=True, exist_ok=True)
os.environ["QWEN_PROJECT_TEMP"] = str(PROJECT_TEMP)
for _name in ("TEMP", "TMP", "TMPDIR"):
    os.environ[_name] = str(PROJECT_TEMP)
tempfile.tempdir = str(PROJECT_TEMP)

# Keep the embedded runtime's import behavior reproducible on every platform.
IMPORT_PATHS = (
    ROOT / "testing",
    ROOT / "lab" / "dev1",
    ROOT / "optimization",
    ROOT / "integrations" / "opencode",
    ROOT / "testing" / "harness",
    ROOT / "tools" / "project_transfer",
    ROOT / "tools" / "model_download",
)
for path in reversed(IMPORT_PATHS):
    sys.path.insert(0, str(path))

# Every test module must be deliberately classified. Add new test modules here
# instead of silently assigning them to a misleading default category.
CATEGORY_BY_MODULE = {
    "test_analyze_matrix": "unit",
    "test_entrypoint_smoke": "entrypoint",
    "test_hf_model_download": "integration",
    "test_mock_server": "integration",
    "test_opencode_provider": "integration",
    "test_project_transfer": "integration",
    "test_powershell_contracts": "integration",
    "test_quality_lab": "unit",
    "test_repository_layout": "integration",
    "test_startup_check": "integration",
    "test_testgate": "integration",
    "test_test_timing": "unit",
    "test_v3_api": "unit",
    "test_v3_core": "unit",
    "test_v3_final": "unit",
    "test_v3_fixture": "unit",
    "test_v3_host_default": "unit",
    "test_v3_report": "unit",
    "test_v3_runner": "integration",
    "test_v3_telemetry": "unit",
    "test_v4_matrix": "unit",
}
CATEGORIES = ("unit", "integration", "entrypoint")
HEARTBEAT_CATEGORIES = frozenset({"integration", "entrypoint"})


def category_for_test(test) -> str:
    explicit = getattr(test, "TEST_CATEGORY", None)
    if explicit is not None:
        if explicit not in CATEGORIES:
            raise ValueError(f"invalid TEST_CATEGORY={explicit!r} on {test!r}")
        return explicit
    module = test.__class__.__module__.rsplit(".", 1)[-1]
    # unittest creates synthetic holders for import and class-fixture errors.
    if test.__class__.__name__ in {"_FailedTest", "_ErrorHolder"}:
        identity = str(test)
        for known_module, known_category in CATEGORY_BY_MODULE.items():
            if known_module in identity:
                return known_category
        return "unit"
    try:
        return CATEGORY_BY_MODULE[module]
    except KeyError as exc:
        raise ValueError(
            f"test module {module!r} has no explicit category in CATEGORY_BY_MODULE"
        ) from exc


class TimedTextTestResult(unittest.TextTestResult):
    """TextTestResult that reports starts, elapsed times and long-test heartbeats."""

    def __init__(self, stream, descriptions, verbosity, *,
                 heartbeat_initial: float = 5.0,
                 heartbeat_interval: float = 10.0):
        super().__init__(stream, descriptions, verbosity)
        self.heartbeat_initial = max(0.05, float(heartbeat_initial))
        self.heartbeat_interval = max(0.05, float(heartbeat_interval))
        self.records: list[dict[str, object]] = []
        self._active: dict[int, dict[str, object]] = {}
        self._statuses: dict[int, str] = {}
        self._output_lock = threading.RLock()

    def _emit(self, line: str) -> None:
        with self._output_lock:
            self.stream.writeln(line)
            self.stream.flush()

    @staticmethod
    def _test_name(test) -> str:
        try:
            return test.id()
        except Exception:
            return str(test)

    def _heartbeat(self, name: str, category: str, started: float,
                   stop_event: threading.Event) -> None:
        if stop_event.wait(self.heartbeat_initial):
            return
        while not stop_event.is_set():
            elapsed = perf_counter() - started
            self._emit(
                f"[HEARTBEAT] category={category} elapsed={elapsed:.1f}s "
                f"test={name} state=still-running"
            )
            if stop_event.wait(self.heartbeat_interval):
                return

    def startTest(self, test) -> None:
        super().startTest(test)
        key = id(test)
        started = perf_counter()
        name = self._test_name(test)
        category = category_for_test(test)
        stop_event = threading.Event()
        active: dict[str, object] = {
            "started": started, "name": name, "category": category,
            "stop_event": stop_event, "thread": None,
        }
        self._active[key] = active
        self._statuses[key] = "RUNNING"
        # This line is flushed before unittest enters setUp() or the test body.
        self._emit(f"[TEST START] category={category} test={name}")
        if category in HEARTBEAT_CATEGORIES:
            thread = threading.Thread(
                target=self._heartbeat,
                args=(name, category, started, stop_event),
                name=f"test-heartbeat-{key}", daemon=True,
            )
            active["thread"] = thread
            thread.start()

    def _mark(self, test, status: str) -> None:
        # Cleanup или подтест с пропуском не должны затирать уже найденный сбой.
        priority = {"RUNNING": 0, "PASS": 1, "XFAIL": 1, "SKIP": 2,
                    "FAIL": 3, "UNEXPECTED_SUCCESS": 3, "ERROR": 4}
        key = id(test)
        if priority[status] >= priority[self._statuses.get(key, "RUNNING")]:
            self._statuses[key] = status

    def addSuccess(self, test) -> None:
        self._mark(test, "PASS")
        super().addSuccess(test)

    def addFailure(self, test, err) -> None:
        self._mark(test, "FAIL")
        super().addFailure(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self._mark(test, "FAIL" if issubclass(err[0], test.failureException) else "ERROR")
        super().addSubTest(test, subtest, err)

    def _record_fixture(self, test, status: str) -> None:
        name, category = self._test_name(test), category_for_test(test)
        self.records.append({"test": name, "category": category, "status": status,
                             "duration_seconds": 0.0, "kind": "fixture"})
        self._emit(f"[TEST DONE] category={category} status={status} elapsed=0.000s test={name}")

    def addError(self, test, err) -> None:
        if id(test) in self._active:
            self._mark(test, "ERROR")
        else:
            self._record_fixture(test, "ERROR")
        super().addError(test, err)

    def addSkip(self, test, reason) -> None:
        owner = getattr(test, "test_case", test)
        if id(owner) in self._active:
            self._mark(owner, "SKIP")
        else:
            self._record_fixture(test, "SKIP")
        super().addSkip(test, reason)

    def addExpectedFailure(self, test, err) -> None:
        self._mark(test, "XFAIL")
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test) -> None:
        self._mark(test, "UNEXPECTED_SUCCESS")
        super().addUnexpectedSuccess(test)

    def stopTest(self, test) -> None:
        key = id(test)
        active = self._active.pop(key, None)
        if active is not None:
            stop_event = active["stop_event"]
            assert isinstance(stop_event, threading.Event)
            stop_event.set()
            thread = active["thread"]
            if isinstance(thread, threading.Thread):
                thread.join()
            elapsed = perf_counter() - float(active["started"])
            status = self._statuses.pop(key, "PASS")
            record = {
                "test": str(active["name"]),
                "category": str(active["category"]),
                "status": status,
                "duration_seconds": round(elapsed, 6),
            }
            self.records.append(record)
            self._emit(
                f"[TEST DONE] category={record['category']} status={status} "
                f"elapsed={elapsed:.3f}s test={record['test']}"
            )
        super().stopTest(test)


class GateSuite(unittest.TestSuite):
    """Only opt-in, independent subprocess tests may overlap."""

    def run(self, result, debug=False):
        if (debug or result.failfast or result.buffer or not isinstance(result, TimedTextTestResult)
                or not all(getattr(t, "PARALLEL_TESTS", False) for t in self)):
            return super().run(result, debug)

        def run_one(test):
            local = TimedTextTestResult(result.stream, result.descriptions, 0,
                                        heartbeat_initial=result.heartbeat_initial,
                                        heartbeat_interval=result.heartbeat_interval)
            local._output_lock = result._output_lock
            unittest.TestSuite([test]).run(local)
            return local

        with ThreadPoolExecutor(max_workers=3) as pool:
            for local in pool.map(run_one, self):
                result.testsRun += local.testsRun
                for field in ("records", "failures", "errors", "skipped",
                              "expectedFailures", "unexpectedSuccesses"):
                    getattr(result, field).extend(getattr(local, field))
        return result


class TimedTextTestRunner(unittest.TextTestRunner):
    def __init__(self, *args, heartbeat_initial: float = 5.0,
                 heartbeat_interval: float = 10.0, **kwargs):
        kwargs.setdefault("stream", sys.stdout)
        kwargs.setdefault("verbosity", 0)
        super().__init__(*args, **kwargs)
        self.heartbeat_initial = heartbeat_initial
        self.heartbeat_interval = heartbeat_interval

    def _makeResult(self):
        return TimedTextTestResult(
            self.stream, self.descriptions, self.verbosity,
            heartbeat_initial=self.heartbeat_initial,
            heartbeat_interval=self.heartbeat_interval,
        )


def summarize_records(records: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    summary: dict[str, dict[str, object]] = {
        category: {
            "tests": 0, "pass": 0, "fail": 0, "error": 0,
            "skip": 0, "xfail": 0, "unexpected_success": 0,
            "total_seconds": 0.0,
        }
        for category in CATEGORIES
    }
    status_key = {
        "PASS": "pass", "FAIL": "fail", "ERROR": "error", "SKIP": "skip",
        "XFAIL": "xfail", "UNEXPECTED_SUCCESS": "unexpected_success",
    }
    for record in records:
        category = str(record["category"])
        if category not in summary:
            raise ValueError(f"unknown test category in timing record: {category}")
        item = summary[category]
        if record.get("kind") != "fixture":
            item["tests"] = int(item["tests"]) + 1
        status = str(record["status"])
        if status in status_key:
            key = status_key[status]
            item[key] = int(item[key]) + 1
        item["total_seconds"] = float(item["total_seconds"]) + float(record["duration_seconds"])
    for item in summary.values():
        item["total_seconds"] = round(float(item["total_seconds"]), 6)
    return summary


def format_timing_summary(records: list[dict[str, object]], suite_seconds: float) -> str:
    categories = summarize_records(records)
    executed = [record for record in records if record.get("kind") != "fixture"]
    fixtures = [record for record in records if record.get("kind") == "fixture"]
    lines = [
        "", "========== TEST TIMING SUMMARY ==========",
        "Category totals sum test durations. ALL TESTS shows wall time including overlap.",
        "CATEGORY       TESTS  PASS  FAIL  ERROR  SKIP    TOTAL",
    ]
    for category in CATEGORIES:
        item = categories[category]
        lines.append(
            f"{category:<13} {int(item['tests']):>5} {int(item['pass']):>5} "
            f"{int(item['fail']):>5} {int(item['error']):>6} {int(item['skip']):>5} "
            f"{float(item['total_seconds']):>8.3f}s"
        )
    lines.append(
        f"{'ALL TESTS':<13} {len(executed):>5} {'':>5} {'':>5} {'':>6} {'':>5} {suite_seconds:>8.3f}s"
    )
    if fixtures:
        lines.append(f"Fixture outcomes (included in ERROR/SKIP, not TESTS): {len(fixtures)}")
    lines.extend(["", "TOP 10 SLOWEST TESTS"])
    if not executed:
        lines.append("(no tests executed)")
    else:
        slowest = sorted(executed, key=lambda item: float(item["duration_seconds"]), reverse=True)[:10]
        for index, record in enumerate(slowest, 1):
            lines.append(
                f"{index:>2}. {float(record['duration_seconds']):>8.3f}s "
                f"[{record['category']}/{record['status']}] {record['test']}"
            )
    return "\n".join(lines)


def timing_report_path() -> Path:
    configured = os.environ.get("QWEN_TEST_TIMINGS_JSON")
    path = Path(configured).resolve() if configured else (PROJECT_TEMP / "test-timings.json").resolve()
    allowed_root = (ROOT / "tmp").resolve()
    if not path.is_relative_to(allowed_root):
        raise ValueError(f"timing report must stay inside repository tmp/: {path}")
    return path


def write_timing_report(path: Path, records: list[dict[str, object]],
                         suite_seconds: float, started_at: str,
                         finished_at: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    categories = summarize_records(records)
    executed = [record for record in records if record.get("kind") != "fixture"]
    fixtures = [record for record in records if record.get("kind") == "fixture"]
    slowest = sorted(executed, key=lambda item: float(item["duration_seconds"]), reverse=True)[:10]
    payload = {
        "schema": "qwen4-test-timings-v1",
        "started_at": started_at,
        "finished_at": finished_at,
        "suite_seconds": round(suite_seconds, 6),
        "tests_run": len(executed),
        "fixture_outcomes": fixtures,
        "categories": categories,
        "slowest_tests": slowest,
        "tests": executed,
    }
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def validate_category_coverage(test_dir: Path) -> list[str]:
    discovered = {path.stem for path in test_dir.glob("test_*.py")}
    mapped = set(CATEGORY_BY_MODULE)
    errors = []
    missing = sorted(discovered - mapped)
    stale = sorted(mapped - discovered)
    if missing:
        errors.append("unclassified test modules: " + ", ".join(missing))
    nested = sorted(path.relative_to(test_dir).as_posix() for path in test_dir.rglob("test_*.py")
                    if path.parent != test_dir)
    if nested:
        errors.append("nested test modules require explicit discovery: " + ", ".join(nested))
    if stale:
        errors.append("category map references missing test modules: " + ", ".join(stale))
    return errors



def discovered_test_modules(suite):
    if isinstance(suite, unittest.TestSuite):
        return {module for child in suite for module in discovered_test_modules(child)}
    module=type(suite).__module__.rsplit('.',1)[-1]
    return {module} if module in CATEGORY_BY_MODULE else set()


def missing_passed_categories(records):
    passed={row['category'] for row in records if row.get('kind')!='fixture' and row['status']=='PASS'}
    return sorted(set(CATEGORIES)-passed)

def main() -> int:
    test_dir = ROOT / "testing" / "tests"
    coverage_errors = validate_category_coverage(test_dir)
    if coverage_errors:
        for error in coverage_errors:
            print(f"[FAIL] Test category configuration: {error}", flush=True)
        return 2

    loader = unittest.TestLoader()
    loader.suiteClass = GateSuite
    suite = loader.discover(str(test_dir), pattern="test_*.py")
    if suite.countTestCases() == 0:
        print("[FAIL] Test discovery collected no tests.", flush=True)
        return 2
    empty_modules=sorted(set(CATEGORY_BY_MODULE)-discovered_test_modules(suite))
    if empty_modules:
        print("[FAIL] Test modules collected no tests: " + ", ".join(empty_modules), flush=True)
        return 2
    started_at = datetime.now().astimezone().isoformat()
    started = perf_counter()
    result = TimedTextTestRunner().run(suite)
    suite_seconds = perf_counter() - started
    finished_at = datetime.now().astimezone().isoformat()

    print(format_timing_summary(result.records, suite_seconds), flush=True)
    try:
        report_path = timing_report_path()
        write_timing_report(report_path, result.records, suite_seconds, started_at, finished_at)
        print(f"[TEST TIMINGS JSON] {report_path}", flush=True)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] Could not write test timing report: {type(exc).__name__}: {exc}", flush=True)
        return 2

    if not result.wasSuccessful():
        return 1
    empty_categories=missing_passed_categories(result.records)
    if empty_categories:
        print("[FAIL] No passing tests in required categories: " + ", ".join(empty_categories), flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
