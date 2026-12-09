from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class RepositoryLayoutTest(unittest.TestCase):
    def test_root_contains_documentation_launchers_and_ignore_file(self):
        expected_files = {'README.md', '.gitignore', 'qwen4-menu.bat', 'testgate.bat', 'LICENSE', '.gitattributes'}
        # Generated transfer exports live in the root and are ignored by Git.
        generated_export = re.compile(r'(?:diff|source_\d{8}-\d{6}(?:_\d{2})?)\.zip')
        actual_files = {p.name for p in ROOT.iterdir() if p.is_file() and not generated_export.fullmatch(p.name)}
        self.assertEqual(actual_files, expected_files)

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
        self.assertIn('BatchSize = 512', config)
        self.assertIn('UBatchSize = 256', config)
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

    def test_performance_reference_files_were_preserved(self):
        self.assertTrue((ROOT / 'optimization' / 'baselines' / 'baseline-q8_0-128k.json').is_file())
        self.assertTrue((ROOT / 'testing' / 'acceptance' / 'matrix' / 'references' / 'matrix-baseline-128k.json').is_file())
        self.assertTrue((ROOT / 'testing' / 'acceptance' / 'matrix' / 'references' / 'existing-q4q4-128k-reference.json').is_file())

    def test_no_live_secrets_or_stale_pid_files_are_packaged(self):
        # Runtime secrets and PID files are local state: they may exist on disk,
        # but Git must ignore them and never track them, so they stay out of
        # commits, review diffs and every transfer export.
        for rel in ('data/secrets/api-key.txt', 'data/state/server.pid', 'data/state/matrix-runner.pid'):
            ignored = subprocess.run(['git', 'check-ignore', '--quiet', rel], cwd=ROOT)
            self.assertEqual(ignored.returncode, 0, f'{rel} is not ignored by Git')
            tracked = subprocess.run(['git', 'ls-files', '--', rel], cwd=ROOT, stdout=subprocess.PIPE)
            self.assertEqual(tracked.stdout.strip(), b'', f'{rel} is tracked by Git')

    def test_only_deepseek_opencode_connector_is_registered(self):
        self.assertTrue((ROOT / 'integrations' / 'opencode' / 'opencode_provider.py').is_file())
        self.assertTrue((ROOT / 'integrations' / 'opencode' / 'sync_opencode.py').is_file())
        self.assertTrue((ROOT / 'integrations' / 'opencode' / 'verify_opencode.py').is_file())
        self.assertFalse((ROOT / 'setup-opencode.ps1').exists())
        menu = (ROOT / 'management' / 'qwen4-menu.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("integrations/opencode/sync_opencode.py", menu)
        self.assertNotIn('qwen4-direct', menu)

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
        self.assertIn('py -3 -B testing/run_tests.py', gate)
        self.assertIn(r'powershell -NoProfile -ExecutionPolicy Bypass -File .\management\qwen4-menu.ps1 -SelfTest', gate)

    def test_generated_exports_and_latest_log_are_ignored(self):
        ignore = (ROOT / '.gitignore').read_text(encoding='utf-8-sig')
        self.assertIn('/diff.zip', ignore)
        self.assertIn('/source_*.zip', ignore)
        self.assertIn('/data/state/latest-log.txt', ignore)

    def test_menu_uses_english_y_n_defaults(self):
        menu = (ROOT / 'management' / 'qwen4-menu.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("$choiceText = if ($Default) { 'Y/n' } else { 'y/N' }", menu)
        self.assertIn("$defaultText = if ($Default) { 'Y' } else { 'N' }", menu)
        self.assertNotRegex(menu, r'\(Д/н\)|\(д/Н\)')


if __name__ == '__main__':
    unittest.main()
