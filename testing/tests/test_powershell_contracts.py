from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


class PowerShellContractTests(unittest.TestCase):
    TEST_CATEGORY = "integration"

    @unittest.skipUnless(POWERSHELL, "PowerShell is required for these contract tests")
    def run_powershell(self, script: Path, *arguments: str) -> str:
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *arguments],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        return result.stdout

    def test_api_smoke_accepts_null_and_empty_tool_calls_but_rejects_calls(self):
        output = self.run_powershell(
            ROOT / "testing" / "smoke" / "test-qwen4-api.ps1", "-ContractSelfTest"
        )
        self.assertIn("Text API contract self-test PASS.", output)

    def test_benchmark_timing_pairs_by_slot_and_task_and_reads_appends(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "benchmark_timing_selftest.ps1")
        self.assertIn("Benchmark timing contract self-test PASS.", output)

    def test_backend_preflight_captures_native_streams_and_contract(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "backend_preflight_selftest.ps1")
        self.assertIn("Backend preflight contract self-test PASS (9 scenarios).", output)

    def test_server_launch_profile_reads_process_arguments_without_secrets(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "server_profile_selftest.ps1")
        self.assertIn("Server launch profile contract self-test PASS.", output)

    def test_menu_registers_benchmark_entry_but_not_its_helper(self):
        output = self.run_powershell(ROOT / "management" / "qwen4-menu.ps1", "-ListOnly")
        entries = [line.split() for line in output.splitlines() if line.strip()]
        files = {parts[1] for parts in entries if len(parts) >= 2 and "/" in parts[1]}
        self.assertIn("optimization/benchmark-qwen4.ps1", files)
        self.assertNotIn("optimization/benchmark-timing.ps1", files)

    @unittest.skipUnless(__import__("os").name == "nt", "menu stdin interaction is Windows-specific")
    def test_bad_menu_parameter_returns_to_main_menu(self):
        result = subprocess.run(
            [shutil.which("powershell") or POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(ROOT / "management" / "qwen4-menu.ps1"), "-Filter", "diagnose"],
            cwd=ROOT, input="\ny\nq\n", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout[-3000:])
        self.assertIn("Параметр Tail должен быть целым числом", result.stdout)
        self.assertIn("Исправьте ввод и выберите пункт ещё раз", result.stdout)
        self.assertGreaterEqual(result.stdout.count("QWEN4 LOCAL LAB"), 2)
        self.assertNotIn("ScriptStackTrace", result.stdout)

    @unittest.skipUnless(__import__("os").name == "nt", "menu child logging is Windows-specific")
    def test_logged_child_persists_stdout_stderr_and_exit_code(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "child_process_logging_selftest.ps1")
        self.assertIn("Child-process logging contract self-test PASS.", output)


if __name__ == "__main__":
    unittest.main()
