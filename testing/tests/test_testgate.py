from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import qwen_console

from testgate import _enable_ansi, _highlights, _isolated_test_environment, _run_step, _source_snapshot, _source_verdict, _styled


class TestGateLoggingTests(unittest.TestCase):
    TEST_CATEGORY = "integration"

    def test_discovered_modules_ignore_test_method_names(self):
        from run_tests import discovered_test_modules
        class Sample(unittest.TestCase):
            __module__='fixtures.test_v3_api'
            def test_project_transfer(self): raise AssertionError('not executed')
        suite=unittest.defaultTestLoader.loadTestsFromTestCase(Sample)
        self.assertEqual(discovered_test_modules(suite),{'test_v3_api'})

    def test_receipt_rejects_empty_failed_and_entirely_skipped_suites(self):
        from testgate import validate_python_receipt, validate_menu_receipt
        from run_tests import write_timing_report
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'receipt.json'
            with self.assertRaises(FileNotFoundError):
                validate_python_receipt(path)
            def row(category,status,name):
                return {"test":name, "category":category, "status":status, "duration_seconds":0.1}
            good=[row(category,"PASS",category+".check") for category in ("unit","integration","entrypoint")]
            for index in ("empty","skip","failed","duplicate","good"):
                records={"empty":[], "skip":good[:-1]+[row("entrypoint","SKIP","entry.skip")],
                         "failed":good+[row("unit","ERROR","unit.error")],
                         "duplicate":good+[good[0]], "good":good}[index]
                with self.subTest(index=index):
                    write_timing_report(path,records,1,"start","end")
                    if index=="good": validate_python_receipt(path)
                    else:
                        with self.assertRaises(ValueError):
                            validate_python_receipt(path)
            for record in ("", "Entries: 23; PowerShell AST checks: 14; failures: 1",
                           "Entries: 23; PowerShell AST checks: 0; failures: 0"):
                path.write_text(record,encoding="utf-8")
                with self.assertRaises(ValueError):
                    validate_menu_receipt(path)
            path.write_text("Entries: 23; PowerShell AST checks: 14; failures: 0\n",encoding="utf-8")
            validate_menu_receipt(path)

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

    def test_step_fails_if_child_exits_without_closing_stdout(self):
        import threading
        release=threading.Event()
        class DeferredOutput:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def __iter__(self):
                release.wait(5)
                return iter(())
        child=mock.Mock(stdout=DeferredOutput())
        child.poll.return_value=0
        child.wait.return_value=0
        self.addCleanup(release.set)
        with tempfile.TemporaryDirectory() as temp, \
             mock.patch('testgate.subprocess.Popen',return_value=child), \
             mock.patch('testgate._CHILD_OUTPUT_GRACE_SECONDS',0.01), \
             contextlib.redirect_stdout(io.StringIO()):
            root=Path(temp)
            self.assertEqual(_run_step("stale output",["test-child"],os.environ.copy(),
                                       root/"step",root/"all"),124)
            self.assertIn('EXIT_CODE=124',(root/"step").read_text(encoding="utf-8"))
            child.kill.assert_not_called()

    def test_palette_colors_only_progress_tags(self):
        heading = "===== QWEN4 LOCAL LAB - TEST GATE ====="
        normal = "[TEST DONE] category=unit status=PASS elapsed=0.1s"
        failure = "[TEST DONE] category=unit status=ERROR elapsed=0.1s"
        self.assertIn("\x1b[36m", _styled(heading, True))
        self.assertIn("\x1b[32m", _styled("[PASS] TEST GATE: ok", True))
        self.assertEqual("\x1b[32m[TEST DONE]\x1b[0m" + normal[len("[TEST DONE]"):], _styled(normal, True))
        self.assertEqual("\x1b[36m[TEST START]\x1b[0m test=sample", _styled("[TEST START] test=sample", True))
        skipped = normal.replace("PASS", "SKIP")
        self.assertEqual("\x1b[33m[TEST DONE]\x1b[0m" + skipped[len("[TEST DONE]"):], _styled(skipped, True))
        self.assertEqual("\x1b[32m[PASS]\x1b[0m menu check", _styled("[PASS] menu check", True))
        self.assertEqual("\x1b[31m[TEST DONE]\x1b[0m" + failure[len("[TEST DONE]"):], _styled(failure, True))
        self.assertEqual(failure, _styled(failure, False))

    def test_summary_highlights_only_meaningful_fields_and_keeps_layout(self):
        cases = {
            "CATEGORY       TESTS  PASS  FAIL  ERROR  SKIP    TOTAL":
                [("CATEGORY       TESTS  PASS  FAIL  ERROR  SKIP    TOTAL", "Cyan")],
            "integration     128   120     1      2     5    48.592s":
                [("120", "Green"), ("1", "Red"), ("2", "Red"), ("5", "Yellow")],
            "unit            131   131     0      0     0    4.866s": [("131", "Green")],
            "entrypoint        0     0     0      0     0    0.000s": [],
            "ALL TESTS       263                            42.317s":
                [("ALL TESTS", "Cyan"), ("263", "Cyan"), ("42.317s", "Cyan")],
            "TOP 10 SLOWEST TESTS": [("TOP 10 SLOWEST TESTS", "Cyan")],
            " 1.    5.489s [integration/PASS] test_name":
                [("5.489s", "Cyan"), ("PASS", "Green")],
            "10.    2.281s [unit/ERROR] test_name": [("2.281s", "Cyan"), ("ERROR", "Red")],
            " 2.    2.000s [unit/XFAIL] test_name": [("2.000s", "Cyan"), ("XFAIL", "Yellow")],
            "[PASS] management/server/start-qwen4-abliterated.ps1": [("[PASS]", "Green")],
            "[TEST TIMINGS JSON] C:/test.json": [("[TEST TIMINGS JSON]", "Cyan")],
            "Entries: 23; PowerShell AST checks: 14; failures: 1":
                [("Entries:", "Cyan"), ("PowerShell AST checks:", "Cyan"), ("1", "Red")],
            "[TESTGATE SOURCE] UNVERIFIED": [("[TESTGATE SOURCE]", "Cyan"), ("UNVERIFIED", "Yellow")],
            "  ЗАБЛОКИРОВАНО: sample": [("ЗАБЛОКИРОВАНО:", "Yellow")],
            "  Каталог: C:/repo/tmp": [],
        }
        for row, expected in cases.items():
            with self.subTest(row=row):
                self.assertEqual([(row[a:b], c) for a,b,c in _highlights(row)], expected)
                styled = _styled(row + "\n", True)
                import re
                self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", styled), row + "\n")

    @unittest.skipUnless(shutil.which("powershell.exe") or shutil.which("pwsh"), "PowerShell required")
    def test_menu_and_direct_summary_share_color_spans(self):
        shell = shutil.which("powershell.exe") or shutil.which("pwsh")
        samples = [
            "===== section =====", "CATEGORY       TESTS  PASS  FAIL  ERROR  SKIP    TOTAL",
            "unit            131   131     0      0     0    4.866s",
            "integration     128   120     1      2     5    48.592s",
            "entrypoint        0     0     0      0     0    0.000s",
            "ALL TESTS       263                            42.317s", "TOP 10 SLOWEST TESTS",
            " 1.    5.489s [integration/PASS] test_name", "10.    2.281s [unit/ERROR] test_name",
            " 2.    2.000s [unit/XFAIL] test_name", "  something without a tag",
            "[TEST START] category=unit test=sample", "[TEST DONE] category=unit status=SKIP elapsed=0.1s",
            "[PASS] management/server/start-qwen4-abliterated.ps1", "[TEST TIMINGS JSON] C:/test.json",
            "Entries: 23; PowerShell AST checks: 14; failures: 1",
            "[TESTGATE SOURCE] UNCHANGED", "[TESTGATE SOURCE] CHANGED", "[TESTGATE SOURCE] UNVERIFIED",
            "  ЗАБЛОКИРОВАНО: sample",
        ]
        driver = """
param($Menu, $Samples)
$ErrorActionPreference = 'Stop'
$t=$null; $e=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($Menu,[ref]$t,[ref]$e)
if ($e) { throw ($e -join '; ') }
$fn=$ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-QwenTestGateHighlights'},$true)
. ([scriptblock]::Create($fn.Extent.Text))
$result = foreach ($line in (Get-Content -LiteralPath $Samples -Raw | ConvertFrom-Json)) {
    [pscustomobject]@{Spans=@(Get-QwenTestGateHighlights $line)}
}
ConvertTo-Json -InputObject @($result) -Depth 6 -Compress
"""
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            ps, sample = path / "colors.ps1", path / "samples.json"
            ps.write_text(driver, encoding="utf-8-sig")
            sample.write_text(json.dumps(samples), encoding="ascii")
            result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                     "-File", str(ps), str(root / "management" / "qwen4-menu.ps1"), str(sample)],
                                    capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        spans = [[(s["Start"],s["End"],s["Color"]) for s in row["Spans"]]
                 for row in json.loads(result.stdout)]
        self.assertEqual(spans, [_highlights(sample) for sample in samples])

    def test_color_respects_redirected_console_and_no_color(self):
        with mock.patch.dict(os.environ, {"NO_COLOR": ""}), mock.patch("testgate.sys.stdout") as console:
            console.isatty.return_value = True
            self.assertFalse(_enable_ansi())
        with mock.patch("testgate.sys.stdout") as console:
            console.isatty.return_value = False
            self.assertFalse(_enable_ansi())

    def test_general_cli_color_is_terminal_only(self):
        line = "[PASS] ready"
        out = io.StringIO()
        qwen_console.print_console(line, file=out)
        self.assertEqual(out.getvalue(), line + "\n")
        with mock.patch.object(qwen_console, "console_color", return_value=True):
            colored = io.StringIO()
            qwen_console.print_console(line, file=colored)
            qwen_console.print_console('{"status":"PASS"}', file=colored)
        self.assertEqual(colored.getvalue(), '\x1b[32m[PASS]\x1b[0m ready\n{"status":"PASS"}\n')
        with mock.patch.dict(os.environ, {"NO_COLOR": ""}):
            terminal = mock.Mock()
            terminal.isatty.return_value = True
            self.assertFalse(qwen_console.console_color(terminal))

    @unittest.skipUnless(shutil.which("powershell.exe") or shutil.which("pwsh"), "PowerShell required")
    def test_powershell_and_python_cli_share_key_color_semantics(self):
        samples = {
            "[PASS] ready": ("[PASS]", 32, "Green"),
            "[WARN] low RAM": ("[WARN]", 33, "Yellow"),
            "[2026-12-14 03:15:00] [ERROR] failed": ("[ERROR]", 31, "Red"),
            "[changed (check mode, not written)] C:/repo/file": ("[changed (check mode, not written)]", 36, "Cyan"),
            "Decision: INCOMPLETE": ("INCOMPLETE", 33, "Yellow"),
            "DRY RUN ONLY. No changes.": ("DRY RUN ONLY", 36, "Cyan"),
            "  context: 131072": ("131072", 36, "Cyan"),
            "  C:/tmp/seed-1: 2000 characters; 20 answers; tokens unmeasured":
                ("tokens unmeasured", 33, "Yellow"),
            '{"status":"FAIL","reason":"[ERROR]"}': None,
            "The path contains [PASS] but is not a verdict": None,
        }
        driver = r"""
param($Common, $Samples)
$ErrorActionPreference = 'Stop'
. $Common
$result = foreach ($line in (Get-Content -LiteralPath $Samples -Raw | ConvertFrom-Json)) {
    $span = Get-QwenConsoleHighlight $line
    if ($span) { [pscustomobject]@{text=$line.Substring($span.Start,$span.Length);color=$span.Color} }
    else { [pscustomobject]@{text=$null;color=$null} }
}
if ((Test-QwenConsoleColor -OutputRedirected $true -NoColor $false) -or
    (Test-QwenConsoleColor -OutputRedirected $false -NoColor $true)) {
    throw 'Console color must respect redirection and NO_COLOR.'
}
ConvertTo-Json -InputObject @($result) -Compress
"""
        root = Path(__file__).resolve().parents[2]
        shell = shutil.which("powershell.exe") or shutil.which("pwsh")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            ps, sample = path / "palette.ps1", path / "samples.json"
            ps.write_text(driver, encoding="utf-8-sig")
            sample.write_text(json.dumps(list(samples)), encoding="ascii")
            result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                     "-File", str(ps), str(root / "core" / "common.ps1"), str(sample)],
                                    capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        for (row, expected), ps_span in zip(samples.items(), json.loads(result.stdout), strict=True):
            with self.subTest(row=row):
                span = qwen_console.highlight_span(row)
                if expected is None:
                    self.assertIsNone(span)
                    self.assertEqual(ps_span, {"text": None, "color": None})
                else:
                    self.assertIsNotNone(span)
                    start, end, color = span
                    self.assertEqual((row[start:end], color), expected[:2])
                    self.assertEqual(ps_span, {"text": expected[0], "color": expected[2]})

    def test_children_get_eof_and_escape_codes_never_enter_logs(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            step, combined = folder / "child.log", folder / "combined.log"
            code = ("import sys; assert sys.stdin.read() == ''; "
                    "print('\\x1b[92m[PASS] quiet child\\x1b[0m'); "
                    "print('[WARN] example')")
            terminal = io.StringIO()
            with contextlib.redirect_stdout(terminal):
                self.assertEqual(_run_step("isolation", [sys.executable, "-B", "-c", code],
                                           os.environ.copy(), step, combined, ansi=True), 0)
            for log in (step, combined):
                lines = log.read_text(encoding="utf-8")
                self.assertIn("[PASS] quiet child\n", lines)
                self.assertNotIn(chr(27), lines)
            self.assertNotIn("\x1b[92m", terminal.getvalue())
            self.assertIn("\x1b[33m[WARN]\x1b[0m", terminal.getvalue())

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

    def test_git_capture_failure_is_not_an_archive(self):
        from testgate import _both_source_snapshots_are_archive
        absent = {"status":"NOT_AVAILABLE","reason":"not a Git checkout"}
        failed = {"status":"NOT_AVAILABLE","reason":"CalledProcessError"}
        self.assertTrue(_both_source_snapshots_are_archive(absent, absent))
        self.assertFalse(_both_source_snapshots_are_archive(absent, failed))
        self.assertFalse(_both_source_snapshots_are_archive(failed, failed))

    def test_source_receipt_detects_staging_deletion_and_new_file_edits(self):
        env=_isolated_test_environment(os.environ)
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve()
            def git(*args):
                subprocess.run(['git','-c',f'safe.directory={root.as_posix()}','-C',str(root),*args],
                               env=env,check=True,capture_output=True,timeout=10)
            self.assertEqual(_source_snapshot(root,env)['status'],'NOT_AVAILABLE')
            git('init','-q')
            (root/'tracked.py').write_bytes(b'original')
            (root/'.gitignore').write_bytes(b'ignored.txt\n')
            git('add','--','tracked.py','.gitignore')
            git('-c','user.name=TestGate Fixture','-c','user.email=fixture@example.invalid',
                '-c','commit.gpgsign=false','-c','core.hooksPath=./.git/nohooks','commit','-qm','fixture')
            clean=_source_snapshot(root,env)
            self.assertEqual(clean['status'],'CAPTURED')
            (root/'ignored.txt').write_bytes(b'not source')
            self.assertEqual(_source_verdict(clean,_source_snapshot(root,env)),'UNCHANGED')
            (root/'new.py').write_bytes(b'first')
            first=_source_snapshot(root,env)
            self.assertEqual(_source_verdict(clean,first),'CHANGED')
            (root/'new.py').write_bytes(b'other')
            second=_source_snapshot(root,env)
            self.assertEqual(_source_verdict(first,second),'CHANGED')
            git('add','--','new.py')
            staged=_source_snapshot(root,env)
            self.assertEqual(second['worktree_sha256'],staged['worktree_sha256'])
            self.assertNotEqual(second['index_sha256'],staged['index_sha256'])
            (root/'tracked.py').unlink()
            self.assertEqual(_source_verdict(staged,_source_snapshot(root,env)),'CHANGED')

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
