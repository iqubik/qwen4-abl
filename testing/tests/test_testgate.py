from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from testgate import _isolated_test_environment, _run_step


class TestGateLoggingTests(unittest.TestCase):
    TEST_CATEGORY = "integration"

    def test_step_output_is_streamed_and_saved_to_step_and_combined_logs(self):
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory(prefix="qwen-testgate-log-") as temp:
            folder = Path(temp)
            step_log = folder / "python-tests.log"
            combined_log = folder / "testgate.log"
            combined_log.write_text("TESTGATE HEADER\n", encoding="utf-8")
            console = io.StringIO()
            with contextlib.redirect_stdout(console):
                code = _run_step(
                    "logging regression",
                    [sys.executable, "-B", "-c", "print('TESTGATE_LOG_MARKER')"],
                    os.environ.copy(), step_log, combined_log,
                )
            self.assertEqual(code, 0)
            self.assertIn("TESTGATE_LOG_MARKER", console.getvalue())
            self.assertIn("TESTGATE_LOG_MARKER", step_log.read_text(encoding="utf-8"))
            self.assertIn("TESTGATE_LOG_MARKER", combined_log.read_text(encoding="utf-8"))

    def test_unittest_temporary_directory_uses_repository_tmp(self):
        root = Path(__file__).resolve().parents[2]
        temp_root = Path(tempfile.gettempdir()).resolve()
        self.assertTrue(temp_root.is_relative_to((root / "tmp").resolve()), str(temp_root))
        for name in ("TEMP", "TMP", "TMPDIR"):
            self.assertEqual(Path(os.environ[name]).resolve(), temp_root)

    def test_test_runner_rejects_temp_outside_repository(self):
        root = Path(__file__).resolve().parents[2]
        outside = root.parent / f"qwen4-outside-temp-probe-{os.getpid()}"
        self.assertFalse(outside.exists(), str(outside))
        env = os.environ.copy()
        env["QWEN_PROJECT_TEMP"] = str(outside)
        result = subprocess.run(
            [sys.executable, "-B", str(root / "testing" / "run_tests.py")],
            cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("must be inside repository tmp", result.stdout)
        self.assertFalse(outside.exists(), "rejected external temp path must not be created")

    def test_testgate_log_layout_is_under_repository_tmp(self):
        root = Path(__file__).resolve().parents[2]
        source = (root / "testing" / "testgate.py").read_text(encoding="utf-8")
        self.assertIn('ROOT / "tmp" / "testgate"', source)
        self.assertIn('run_dir / "temp"', source)
        self.assertIn('run_dir / "testgate.log"', source)
        self.assertIn('python-test-timings.json', source)
        self.assertIn('QWEN_TEST_TIMINGS_JSON', source)
        self.assertIn('[TESTGATE TIMINGS]', source)

    def test_testgate_removes_inherited_git_config_and_repository_overrides(self):
        env = _isolated_test_environment({
            "PATH": "keep",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.quotepath",
            "GIT_CONFIG_VALUE_0": "false",
            "GIT_CONFIG_PARAMETERS": "'core.autocrlf=false'",
            "GIT_DIR": "C:/external/.git",
            "GIT_WORK_TREE": "C:/external",
            "GIT_TERMINAL_PROMPT": "0",
        })
        self.assertEqual(env, {"PATH": "keep", "GIT_TERMINAL_PROMPT": "0"})


if __name__ == "__main__":
    unittest.main()
