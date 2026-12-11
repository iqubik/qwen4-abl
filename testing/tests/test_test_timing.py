from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from run_tests import (
    CATEGORY_BY_MODULE,
    TimedTextTestRunner,
    format_timing_summary,
    timing_report_path,
    validate_category_coverage,
    write_timing_report,
)

ROOT = Path(__file__).resolve().parents[2]


class TimingInstrumentationTests(unittest.TestCase):
    TEST_CATEGORY = "unit"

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
