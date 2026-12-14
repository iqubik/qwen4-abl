from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from run_tests import (
    CATEGORY_BY_MODULE,
    GateSuite,
    TimedTextTestRunner,
    format_timing_summary,
    timing_report_path,
    validate_category_coverage,
    write_timing_report,
)

ROOT = Path(__file__).resolve().parents[2]


class TimingInstrumentationTests(unittest.TestCase):
    TEST_CATEGORY = "unit"

    def test_subtest_skip_and_cleanup_cannot_hide_a_failure(self):
        class Fixture(unittest.TestCase):
            TEST_CATEGORY = "unit"
            def test_reports_subtest_skip(self):
                with self.subTest(case="unsupported"):
                    self.skipTest("fixture")
            def test_preserves_failure(self):
                self.addCleanup(self.skipTest, "cleanup")
                self.fail("main failure")
        result = TimedTextTestRunner(stream=io.StringIO()).run(unittest.defaultTestLoader.loadTestsFromTestCase(Fixture))
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(len(result.errors), 0)
        by_name = {r["test"].rsplit(".", 1)[-1]: r["status"] for r in result.records}
        self.assertEqual(by_name, {"test_reports_subtest_skip": "SKIP", "test_preserves_failure": "FAIL"})

    def test_class_fixture_errors_are_reported_but_not_counted_as_executed_tests(self):
        class FixtureFails(unittest.TestCase):
            PARALLEL_TESTS = True
            @classmethod
            def setUpClass(cls):
                raise RuntimeError("fixture failed")
            def test_not_executed(self):
                self.fail("unreachable")
        suite = GateSuite(unittest.defaultTestLoader.loadTestsFromTestCase(FixtureFails))
        result = TimedTextTestRunner(stream=io.StringIO()).run(suite)
        self.assertEqual(result.testsRun, 0)
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(len(result.records), 1)
        self.assertEqual((result.records[0]["kind"], result.records[0]["status"]), ("fixture", "ERROR"))
        self.assertIn("Fixture outcomes", format_timing_summary(result.records, 0.1))
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "timings.json"
            write_timing_report(out, result.records, 0.1, "start", "end")
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(report["tests_run"], 0)
            self.assertEqual(report["categories"]["unit"]["error"], 1)
            self.assertEqual(len(report["fixture_outcomes"]), 1)

    def test_parallel_gate_keeps_failures_errors_skips_and_timings(self):
        rendezvous = threading.Barrier(2, timeout=5)

        class Cases(unittest.TestCase):
            TEST_CATEGORY = "integration"
            PARALLEL_TESTS = True

            def test_pass(self):
                rendezvous.wait()

            def test_failure(self):
                rendezvous.wait()
                with self.subTest(case="invalid"):
                    self.fail("expected failure marker")

            def test_error(self):
                raise RuntimeError("expected error marker")

            def test_skip(self):
                self.skipTest("expected skip marker")

        suite = GateSuite(unittest.defaultTestLoader.loadTestsFromTestCase(Cases))
        output = io.StringIO()
        result = TimedTextTestRunner(stream=output).run(suite)
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(result.testsRun, 4)
        self.assertEqual((len(result.failures), len(result.errors), len(result.skipped)), (1, 1, 1))
        self.assertCountEqual([r["status"] for r in result.records], ["PASS", "FAIL", "ERROR", "SKIP"])
        self.assertIn("expected failure marker", output.getvalue())
        self.assertIn("expected error marker", output.getvalue())

    def test_every_test_module_has_an_explicit_category(self):
        self.assertEqual(validate_category_coverage(ROOT / "testing" / "tests"), [])
        self.assertEqual(set(CATEGORY_BY_MODULE.values()), {"unit", "integration", "entrypoint"})

    def test_integration_test_emits_start_heartbeat_done_and_elapsed(self):
        class SlowIntegrationCase(unittest.TestCase):
            TEST_CATEGORY = "integration"

            def test_slow_operation(self):
                time.sleep(0.09)

        output = io.StringIO()
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(SlowIntegrationCase)
        runner = TimedTextTestRunner(stream=output, heartbeat_initial=0.02, heartbeat_interval=0.02)
        result = runner.run(suite)
        rendered = output.getvalue()

        self.assertTrue(result.wasSuccessful())
        self.assertIn("[TEST START] category=integration", rendered)
        self.assertIn("[HEARTBEAT] category=integration", rendered)
        self.assertIn("[TEST DONE] category=integration status=PASS", rendered)
        self.assertLess(rendered.index("[TEST START]"), rendered.index("[HEARTBEAT]"))
        self.assertLess(rendered.index("[HEARTBEAT]"), rendered.index("[TEST DONE]"))
        self.assertGreaterEqual(result.records[0]["duration_seconds"], 0.08)

    def test_summary_splits_categories_and_ranks_top_ten(self):
        records = [
            {"test": f"unit.test_{i}", "category": "unit", "status": "PASS", "duration_seconds": float(i)}
            for i in range(1, 13)
        ] + [
            {"test": "integration.test_process", "category": "integration", "status": "PASS", "duration_seconds": 14.0},
            {"test": "entrypoint.test_cli", "category": "entrypoint", "status": "PASS", "duration_seconds": 0.5},
        ]
        rendered = format_timing_summary(records, 92.5)
        self.assertIn("unit", rendered)
        self.assertIn("integration", rendered)
        self.assertIn("entrypoint", rendered)
        self.assertIn("TOP 10 SLOWEST TESTS", rendered)
        self.assertIn("integration.test_process", rendered)
        self.assertNotIn("unit.test_1\n", rendered)

    def test_timing_json_is_written_atomically_under_project_tmp(self):
        records = [
            {"test": "test_example", "category": "unit", "status": "PASS", "duration_seconds": 0.125}
        ]
        with tempfile.TemporaryDirectory(prefix="timing-report-") as temp:
            path = Path(temp) / "python-test-timings.json"
            write_timing_report(path, records, 0.2, "start", "finish")
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], "qwen4-test-timings-v1")
            self.assertEqual(payload["categories"]["unit"]["tests"], 1)
            self.assertEqual(payload["slowest_tests"][0]["test"], "test_example")
            self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_timing_report_path_rejects_locations_outside_repository_tmp(self):
        with patch.dict(os.environ, {"QWEN_TEST_TIMINGS_JSON": str(ROOT / "outside" / "report.json")}):
            with self.assertRaises(ValueError):
                timing_report_path()


if __name__ == "__main__":
    unittest.main()
