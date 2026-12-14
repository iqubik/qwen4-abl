from __future__ import annotations

import re
import shutil
import tempfile
from contextlib import contextmanager
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def git_policy_root():
    if not shutil.which("git"):
        raise unittest.SkipTest("Git required for repository policy tests")
    if (ROOT / ".git").exists():
        yield ROOT
        return
    # GitHub Download ZIP has no metadata; do not accidentally query a parent
    # checkout. Exercise the exact shipped ignore rules in an isolated repo.
    with tempfile.TemporaryDirectory() as temp:
        sandbox = Path(temp).resolve()
        shutil.copyfile(ROOT / ".gitignore", sandbox / ".gitignore")
        subprocess.run(["git", "-C", str(sandbox), "init", "--template="],
                       check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        yield sandbox


class RepositoryLayoutTest(unittest.TestCase):
    def test_root_contains_documentation_launchers_and_ignore_file(self):
        expected_files = {'README.md', '.gitignore', 'qwen4-menu.bat', 'testgate.bat', 'LICENSE',
                          '.gitattributes', '.editorconfig'}
        # Generated transfer exports live in the root and are ignored by Git.
        generated_export = re.compile(r'(?:diff|source_\d{8}-\d{6}(?:_\d{2})?)\.zip')
        export_metadata = {'SOURCE_MANIFEST.json', 'SOURCE_TREE_INDEX.txt'}
        actual_files = {
            p.name for p in ROOT.iterdir()
            if p.is_file()
            and p.name != '.git'
            and p.name not in export_metadata
            and not generated_export.fullmatch(p.name)
        }
        # Local agent guidance is optional in a source-only checkout.
        self.assertEqual(actual_files - {'AGENTS.md'}, expected_files)

    def test_embedded_python_runtime_is_committed_and_system_python_is_not_resolved(self):
        from core.runtime_contract import RUNTIME_REQUIRED
        from core.startup_check import check_runtime
        self.assertEqual(check_runtime(ROOT), [])
        for name in RUNTIME_REQUIRED:
            with self.subTest(runtime_file=name):
                path = ROOT/'core'/'python313'/name
                self.assertTrue(path.is_file() and path.stat().st_size > 0)
        if (ROOT/'.git').exists():
            expected = [f'core/python313/{name}' for name in RUNTIME_REQUIRED]
            indexed = subprocess.run(
                ["git","-c",f"safe.directory={ROOT.resolve().as_posix()}","-C",str(ROOT),"ls-files","--error-unmatch","--",*expected],
                capture_output=True,text=True,timeout=15,check=False,
            )
            self.assertEqual(indexed.returncode,0,indexed.stderr)
            self.assertEqual(set(indexed.stdout.splitlines()),set(expected))
        self.assertTrue((ROOT / 'core' / 'python313' / 'python.exe').is_file())
        self.assertTrue((ROOT / 'core' / 'python313' / 'python313.dll').is_file())
        self.assertTrue((ROOT / 'core' / 'python313' / 'python313.zip').is_file())
        menu = (ROOT / 'management' / 'qwen4-menu.ps1').read_text(encoding='utf-8-sig')
        self.assertIn(r"core\python313\python.exe", menu)
        self.assertNotIn("Get-Command 'py.exe'", menu)
        self.assertNotIn("Get-Command 'python.exe'", menu)
        self.assertIn("int('site' in sys.modules)", menu)
        self.assertIn("site-startup-disabled", menu)
        for relative in ('testgate.bat',
                         'tools/project_transfer/capture_worktree_diff.bat',
                         'tools/project_transfer/package_source_zip.bat'):
            content = (ROOT / relative).read_text(encoding='utf-8-sig')
            self.assertIn('python.exe', content)
            self.assertIn('-B', content)
            self.assertNotIn('py -3', content)

    def test_testgate_owns_per_run_logs_and_repository_temp(self):
        bat = (ROOT / 'testgate.bat').read_text(encoding='utf-8-sig')
        runner = (ROOT / 'testing' / 'testgate.py').read_text(encoding='utf-8-sig')
        self.assertIn(r'tmp\testgate\bootstrap', bat)
        self.assertIn('testing\\testgate.py', bat)
        self.assertIn('testgate.log', runner)
        self.assertIn('python-tests.log', runner)
        self.assertIn('powershell-selftest.log', runner)
        self.assertIn('[TESTGATE LOG]', runner)
        self.assertIn('QWEN_PROJECT_TEMP', runner)
        runner = (ROOT / 'testing' / 'run_tests.py').read_text(encoding='utf-8-sig')
        self.assertIn('def _strip_windows_extended_prefix', runner)
        self.assertIn('PROJECT_TEMP_ROOT = _resolved_project_path(ROOT / "tmp")', runner)
        self.assertIn('PROJECT_TEMP = _resolved_project_path(', runner)

    def test_runtime_temporary_directories_are_project_local(self):
        host = (ROOT / 'lab' / 'dev1' / 'v3_host.py').read_text(encoding='utf-8-sig')
        menu = (ROOT / 'management' / 'qwen4-menu.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('dir=project_temp_dir()', host)
        self.assertIn("$env:TEMP = $script:ProjectTemp", menu)
        self.assertIn("$env:TMP = $script:ProjectTemp", menu)
        self.assertIn('/tmp/*', (ROOT / '.gitignore').read_text(encoding='utf-8-sig'))

    def test_root_launcher_targets_existing_menu(self):
        bat = (ROOT / 'qwen4-menu.bat').read_text(encoding='utf-8-sig')
        self.assertIn(r'management\qwen4-menu.ps1', bat)
        self.assertTrue((ROOT / 'management' / 'qwen4-menu.ps1').is_file())

    def test_every_explicit_menu_file_reference_exists(self):
        menu = (ROOT / 'management' / 'qwen4-menu.ps1').read_text(encoding='utf-8-sig')
        refs = set(re.findall(r"(?:-File\s+|File\s*=\s*)'([^']+)'", menu, flags=re.IGNORECASE))
        # Also capture positional -File arguments in entry definitions.
        for relative in refs:
            self.assertTrue((ROOT / relative).is_file(), relative)

    def test_shared_runtime_paths_are_outside_source_tree(self):
        config = (ROOT / 'config' / 'qwen4.psd1').read_text(encoding='utf-8-sig')
        self.assertIn('data/secrets/api-key.txt', config)
        self.assertIn('ContextSize = 131072', config)
        batch_match = re.search(r'^\s*BatchSize\s*=\s*(\d+)\s*$', config, re.M)
        ubatch_match = re.search(r'^\s*UBatchSize\s*=\s*(\d+)\s*$', config, re.M)
        self.assertIsNotNone(batch_match)
        self.assertIsNotNone(ubatch_match)
        batch, ubatch = int(batch_match.group(1)), int(ubatch_match.group(1))
        self.assertGreaterEqual(ubatch, 1)
        self.assertGreaterEqual(batch, ubatch)
        self.assertLessEqual(batch, 2048)
        self.assertIn('CacheTypeK = "q8_0"', config)
        self.assertIn('CacheTypeV = "q8_0"', config)
        self.assertTrue((ROOT / 'data' / 'state').is_dir())
        self.assertTrue((ROOT / 'data' / 'logs').is_dir())
        self.assertTrue((ROOT / 'data' / 'benchmarks').is_dir())
        self.assertTrue((ROOT / 'optimization' / 'baselines' / 'working-profile-q8_0-128k-u256.json').is_file())

    def test_opencode_and_dev1_default_runtime_paths_match_layout(self):
        from opencode_provider import default_key_path
        from lab import ROOT as DEV1_DATA_ROOT
        self.assertEqual(default_key_path(), ROOT / 'data' / 'secrets' / 'api-key.txt')
        self.assertEqual(DEV1_DATA_ROOT, ROOT / 'data' / 'dev1')

    def test_v4_defaults_and_host_template_use_project_runtime_and_config(self):
        lab = (ROOT / 'lab' / 'dev1' / 'lab.py').read_text(encoding='utf-8-sig')
        host = (ROOT / 'lab' / 'dev1' / 'v3_host.py').read_text(encoding='utf-8-sig')
        self.assertIn("ROOT=PROJECT_ROOT/'data'/'dev1'", lab)
        self.assertIn("Host.default()", lab)
        self.assertIn("root / 'config' / 'qwen4.psd1'", host)
        self.assertIn("v4-wizard", (ROOT / 'management' / 'qwen4-menu.ps1').read_text(encoding='utf-8-sig'))

    def test_performance_reference_files_were_preserved(self):
        self.assertTrue((ROOT / 'optimization' / 'baselines' / 'baseline-q8_0-128k.json').is_file())
        self.assertTrue((ROOT / 'testing' / 'acceptance' / 'matrix' / 'references' / 'matrix-baseline-128k.json').is_file())
        self.assertTrue((ROOT / 'testing' / 'acceptance' / 'matrix' / 'references' / 'existing-q4q4-128k-reference.json').is_file())

    def test_local_secrets_and_runtime_state_are_ignored(self):
        # Local secrets and runtime PID files must stay out of version control.
        # One-off transfer archives are not repository runtime artifacts and
        # are deliberately not part of this contract.
        with git_policy_root() as git_root:
            for rel in ('data/secrets/api-key.txt', 'data/state/server.pid', 'data/state/matrix-runner.pid'):
                ignored = subprocess.run(['git', '-c', f'safe.directory={git_root.as_posix()}', 'check-ignore', '--quiet', rel], cwd=git_root)
                self.assertEqual(ignored.returncode, 0, f'{rel} is not ignored by Git')
                tracked = subprocess.run(['git', '-c', f'safe.directory={git_root.as_posix()}', 'ls-files', '--', rel], cwd=git_root, stdout=subprocess.PIPE)
                self.assertEqual(tracked.returncode, 0)
                self.assertEqual(tracked.stdout.strip(), b'', f'{rel} is tracked by Git')

    def test_only_deepseek_opencode_connector_is_registered(self):
        self.assertTrue((ROOT / 'integrations' / 'opencode' / 'opencode_provider.py').is_file())
        self.assertTrue((ROOT / 'integrations' / 'opencode' / 'sync_opencode.py').is_file())
        self.assertTrue((ROOT / 'integrations' / 'opencode' / 'verify_opencode.py').is_file())
        self.assertFalse((ROOT / 'setup-opencode.ps1').exists())
        menu = (ROOT / 'management' / 'qwen4-menu.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("integrations/opencode/sync_opencode.py", menu)
        self.assertNotIn('qwen4-direct', menu)

    def test_user_facing_hf_downloader_testgate_and_v4_matrix_are_registered(self):
        root = Path(__file__).resolve().parents[2]
        menu = (root / 'management' / 'qwen4-menu.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("Id='hf-model-download'", menu)
        self.assertIn("'HFDownload' { Invoke-HFDownloadMenu", menu)
        self.assertIn("Id='testgate'", menu)
        self.assertIn("'TestGate' { Invoke-TestGateEntry", menu)
        self.assertIn('$env:QWEN_MENU_NONINTERACTIVE = \'1\'', menu)
        gate = (root / 'testgate.bat').read_text(encoding='utf-8-sig')
        self.assertEqual(gate.count('if not defined QWEN_MENU_NONINTERACTIVE pause'), 3)
        for command in ('v4-wizard','v4-probe','v4-plan','v4-refine-plan','v4-report'):
            self.assertIn("Id='" + command + "'", menu)
        for action in ("'status'", "'install'", "'reinstall'", "'uninstall'", "'download-current'", "'download-custom'"):
            self.assertIn(action, menu)
        self.assertNotIn("install-system", menu)
        self.assertNotIn("uninstall-system", menu)
        self.assertIn(r"core\python313\python.exe", menu)
        self.assertNotIn("Get-Command 'py.exe'", menu)
        self.assertNotIn("Get-Command 'python.exe'", menu)
        self.assertNotRegex(menu, r'(?im)^\s*\$host\s*=')  # $Host is a read-only automatic variable.
        self.assertTrue((root / 'tools' / 'model_download' / 'hf_model.py').is_file())
        self.assertTrue((root / 'tools' / 'model_download' / 'hf_cli.py').is_file())
        hf_source = (root / 'tools' / 'model_download' / 'hf_model.py').read_text(encoding='utf-8-sig')
        self.assertIn('ROOT / ".venv" / "hf"', hf_source)
        self.assertNotIn('install-system', hf_source)
        self.assertNotIn('uninstall-system', hf_source)
        self.assertNotIn('use_system_cli', hf_source)
        self.assertTrue((root / 'lab' / 'dev1' / 'v4_matrix.py').is_file())
        readme = (root / 'README.md').read_text(encoding='utf-8-sig')
        self.assertIn('https://lmstudio.ai/download', readme)
        self.assertIn('core/python313/python.exe -B', readme)
        self.assertIn('`.venv/hf`', readme)
        hf_cli = (root / 'tools' / 'model_download' / 'hf_cli.py').read_text(encoding='utf-8-sig')
        self.assertIn("HF_VENV = ROOT / '.venv' / 'hf'", hf_cli)
        self.assertIn('sys.flags.dont_write_bytecode', hf_cli)
        self.assertIn('https://opencode.ai/', readme)
        self.assertIn('https://lmstudio.ai/docs/bionic', readme)
        self.assertIn('Adaptive Optimization Matrix v4', readme)
        self.assertNotIn('capture-diff', readme)
        self.assertNotIn('package-source', readme)
        self.assertNotIn('tools/project_transfer', readme)

    def test_project_transfer_tools_and_testgate_are_present(self):
        expected = (
            'capture_worktree_diff.bat', 'capture_worktree_diff.py',
            'package_source_zip.bat', 'package_source_zip.py', 'transfer_common.py',
        )
        transfer = ROOT / 'tools' / 'project_transfer'
        for name in expected:
            self.assertTrue((transfer / name).is_file(), name)
        menu = (ROOT / 'management' / 'qwen4-menu.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("Id='capture-diff'", menu)
        self.assertIn("Id='package-source'", menu)
        self.assertIn("'ProjectTransfer' { Invoke-ProjectTransferEntry", menu)
        gate = (ROOT / 'testgate.bat').read_text(encoding='utf-8-sig')
        self.assertIn(r'set "QWEN_PY=%~dp0core\python313\python.exe"', gate)
        self.assertIn(r'"%QWEN_PY%" -B testing\testgate.py', gate)
        self.assertIn(r'set "QWEN_BOOT_TEMP=%~dp0tmp\testgate\bootstrap"', gate)
        runner = (ROOT / 'testing' / 'testgate.py').read_text(encoding='utf-8')
        self.assertIn('python-tests.log', runner)
        self.assertIn('powershell-selftest.log', runner)
        self.assertIn('[TESTGATE LOG]', runner)

    def test_generated_exports_and_latest_log_are_ignored(self):
        ignore = (ROOT / '.gitignore').read_text(encoding='utf-8-sig')
        self.assertIn('/diff.zip', ignore)
        self.assertIn('/source_*.zip', ignore)
        self.assertIn('/data/state/latest-log.txt', ignore)
        self.assertIn('/tmp/*', ignore)
        with git_policy_root() as git_root:
            ignored = subprocess.run(['git', '-c', f'safe.directory={git_root.as_posix()}', 'check-ignore', '--quiet', 'tmp/testgate/run/testgate.log'], cwd=git_root)
            self.assertEqual(ignored.returncode, 0, 'project-local temp/log output must be ignored')

    def test_menu_uses_english_y_n_defaults(self):
        menu = (ROOT / 'management' / 'qwen4-menu.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("$choiceText = if ($Default) { 'Y/n' } else { 'y/N' }", menu)
        self.assertIn("$defaultText = if ($Default) { 'Y' } else { 'N' }", menu)
        self.assertNotRegex(menu, r'\(Д/н\)|\(д/Н\)')


if __name__ == '__main__':
    unittest.main()
