from __future__ import annotations

import shutil
import subprocess
import unittest
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


class PowerShellContractTests(unittest.TestCase):
    # Each script has its own process and temporary files. No shared patches.
    PARALLEL_TESTS = True
    TEST_CATEGORY = "integration"

    def test_windows_launcher_source_encodings(self):
        bom = b"\xef\xbb\xbf"
        self.assertTrue((ROOT / "qwen4-menu.bat").read_bytes().startswith(b"@echo off"))
        batch = {".bat", ".cmd"}
        windows = batch | {".ps1", ".psm1", ".psd1"}
        for folder, dirs, names in os.walk(ROOT):
            directory = Path(folder)
            if directory == ROOT:
                dirs[:] = [d for d in dirs if d in {
                    "config", "core", "integrations", "lab", "management", "optimization", "testing", "tools"
                }]
            if directory == ROOT / "core" and "python313" in dirs:
                dirs.remove("python313")
            for name in names:
                path = directory / name
                suffix = path.suffix.lower()
                if suffix not in windows:
                    continue
                with self.subTest(path=path.relative_to(ROOT)):
                    source = path.read_bytes()
                    if suffix in batch:
                        self.assertTrue(source.isascii(), "cmd.exe needs ASCII without BOM")
                    else:
                        self.assertTrue(source.startswith(bom), "Windows PowerShell 5.1 needs UTF-8 BOM")
                        self.assertFalse(source.decode("utf-8-sig").startswith("\ufeff"), "Duplicate BOM")
                    remaining = source.replace(b"\r\n", b"")
                    self.assertFalse(b"\r" in remaining, "Unexpected bare CR")
                    if os.name == "nt":
                        self.assertFalse(b"\n" in remaining, "Expected CRLF on Windows")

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
        self.assertIn("Backend preflight contract self-test PASS (13 scenarios).", output)

    def test_backend_lifecycle_uses_both_installations_and_preserves_ownership_guards(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "backend_lifecycle_selftest.ps1")
        self.assertIn("Backend lifecycle self-test PASS (40 scenarios).", output)

    def test_backend_switch_keeps_profile_and_isolates_dll_paths(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "backend_switch_selftest.ps1")
        self.assertIn("Backend config and selection self-test PASS", output)

    def test_backend_switch_rolls_back_failures_and_does_not_wait_for_owned_child(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "backend_switch_recovery_selftest.ps1")
        self.assertIn("Backend switch recovery self-test PASS", output)

    def test_upstream_install_verifies_hashes_and_skips_valid_install(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "upstream_install_selftest.ps1")
        self.assertIn("Upstream installer self-test PASS", output)

    def test_server_launch_profile_reads_process_arguments_without_secrets(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "server_profile_selftest.ps1")
        self.assertIn("Server launch profile contract self-test PASS.", output)

    def test_menu_registers_benchmark_entry_but_not_its_helper(self):
        output = self.run_powershell(ROOT / "management" / "qwen4-menu.ps1", "-ListOnly")
        entries = [line.split() for line in output.splitlines() if line.strip()]
        files = {parts[1] for parts in entries if len(parts) >= 2 and "/" in parts[1]}
        self.assertIn("optimization/benchmark-qwen4.ps1", files)
        self.assertNotIn("optimization/benchmark-timing.ps1", files)
        self.assertIn("management/server/switch-qwen-backend.ps1", files)
        self.assertIn("management/server/install-upstream.ps1", files)

    @unittest.skipUnless(__import__("os").name == "nt", "menu stdin interaction is Windows-specific")
    def test_bad_menu_parameter_returns_to_main_menu(self):
        powershell_exe = shutil.which("powershell") or POWERSHELL
        env = os.environ.copy()
        if powershell_exe and Path(powershell_exe).name.casefold() == "powershell.exe":
            # A PS7 module directory can precede Windows PowerShell's built-ins
            # in inherited PSModulePath and shadow Import-PowerShellDataFile.
            env["PSModulePath"] = str(Path(os.environ["WINDIR"]) / "System32" / "WindowsPowerShell" / "v1.0" / "Modules")
        result = subprocess.run(
            [powershell_exe, "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(ROOT / "management" / "qwen4-menu.ps1"), "-Filter", "diagnose"],
            cwd=ROOT, input="\ny\nq\n", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=env, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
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

    @unittest.skipUnless(POWERSHELL, "PowerShell is required for these contract tests")
    def test_logged_child_streams_output_before_exit(self):
        temp_root = ROOT / "tmp" / "tests"
        temp_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temp_root) as temp_dir:
            temp = Path(temp_dir)
            child = temp / "child.ps1"
            runner = temp / "runner.ps1"
            child.write_text(
                "Write-Output 'LIVE-CHILD-OUTPUT'\n"
                "$ack = Join-Path $PSScriptRoot 'received'\n"
                "$timer = [Diagnostics.Stopwatch]::StartNew()\n"
                "while (-not [IO.File]::Exists($ack)) {\n"
                "    if ($timer.Elapsed.TotalSeconds -ge 5) { exit 9 }\n"
                "    Start-Sleep -Milliseconds 10\n"
                "}\n"
                "1..50 | ForEach-Object { Write-Output ('CHILD-LINE-' + $_) }\n"
                "Write-Output 'ACK-RECEIVED'\n",
                encoding="utf-8",
            )
            runner.write_text(
                ". (Join-Path $args[0] 'core\\child_process.ps1')\n"
                "$shell = (Get-Process -Id $PID).Path\n"
                "$child = Join-Path $PSScriptRoot 'child.ps1'\n"
                "Invoke-LoggedNativeCommand -Executable $shell -Arguments @('-NoProfile','-File',$child) "
                "-LogPath (Join-Path $PSScriptRoot 'child.log')\n",
                encoding="utf-8",
            )
            process = subprocess.Popen(
                [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner), str(ROOT)],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            )
            try:
                started = time.perf_counter()
                first_line = process.stdout.readline()
                self.assertIn("LIVE-CHILD-OUTPUT", first_line)
                self.assertIsNone(process.poll(), "the child had already exited before its output appeared")
                (temp / "received").touch()
                output, _ = process.communicate(timeout=10)
                self.assertIn("ACK-RECEIVED", output)
                self.assertEqual([line for line in output.splitlines() if line.startswith("CHILD-LINE-")],
                                 [f"CHILD-LINE-{i}" for i in range(1, 51)])
                elapsed = time.perf_counter() - started
                self.assertEqual(process.returncode, 0, first_line + output)
                self.assertLess(elapsed, 4.0, f"streamed child output was drained too slowly ({elapsed:.2f}s)")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
