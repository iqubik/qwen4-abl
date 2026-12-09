from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from capture_worktree_diff import capture_diff
from package_source_zip import create_source_zip


class ProjectTransferTest(unittest.TestCase):
    def test_source_export_excludes_runtime_secrets_and_generated_artifacts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "qwen4-abl"
            (root / "config").mkdir(parents=True)
            (root / "data" / "state").mkdir(parents=True)
            (root / "data" / "logs").mkdir(parents=True)
            (root / "data" / "dev1").mkdir(parents=True)
            (root / "data" / "secrets").mkdir(parents=True)
            (root / ".git").mkdir()
            (root / "config" / "qwen4.psd1").write_text("UBatchSize = 256\n", encoding="utf-8")
            (root / "README.md").write_text("source docs\n", encoding="utf-8")
            (root / "data" / "state" / ".gitkeep").write_text("", encoding="utf-8")
            (root / "data" / "state" / "latest-log.txt").write_text("PRIVATE LOG BODY", encoding="utf-8")
            (root / "data" / "logs" / "server.log").write_text("LOCAL LOG BODY", encoding="utf-8")
            (root / "data" / "dev1" / "host.json").write_text('{"local":"host"}', encoding="utf-8")
            (root / "data" / "secrets" / "api-key.txt").write_text("SECRET API KEY", encoding="utf-8")
            (root / "diff.zip").write_bytes(b"not source")
            (root / ".git" / "config").write_text("git internals", encoding="utf-8")

            output = root / "source_test.zip"
            result = create_source_zip(root, output)
            self.assertTrue(output.is_file())
            self.assertEqual(result["files"], 3)  # README, config and state placeholder
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                self.assertIn("README.md", names)
                self.assertIn("config/qwen4.psd1", names)
                self.assertIn("data/state/.gitkeep", names)
                self.assertIn("SOURCE_TREE_INDEX.txt", names)
                self.assertIn("SOURCE_MANIFEST.json", names)
                joined = "\n".join(names)
                for forbidden in ("latest-log.txt", "server.log", "host.json", "api-key.txt", "diff.zip", ".git/config"):
                    self.assertNotIn(forbidden, joined)
                manifest = json.loads(archive.read("SOURCE_MANIFEST.json"))
                self.assertEqual(manifest["files_count"], 3)
                self.assertTrue(all(len(item["sha256"]) == 64 for item in manifest["files"]))

    def test_diff_export_contains_tracked_untracked_and_binary_changes_but_not_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()

            def git(*args: str) -> None:
                subprocess.run(["git", *args], cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            git("init", "-q")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Transfer Test")
            (root / ".gitignore").write_text("data/state/latest-log.txt\ndata/logs/\n", encoding="utf-8")
            (root / "tracked.txt").write_text("before\n", encoding="utf-8")
            git("add", ".gitignore", "tracked.txt")
            git("commit", "-qm", "baseline")

            (root / "tracked.txt").write_text("after\n", encoding="utf-8")
            (root / "new source.py").write_text("print('new')\n", encoding="utf-8")
            (root / "new binary.dat").write_bytes(bytes(range(256)) * 4)
            (root / "data" / "state").mkdir(parents=True)
            (root / "data" / "logs").mkdir(parents=True)
            (root / "previous.zip").write_bytes(b"DO NOT EXPORT ZIP")
            (root / "data" / "state" / "latest-log.txt").write_text("DO NOT EXPORT", encoding="utf-8")
            (root / "data" / "logs" / "private.log").write_text("DO NOT EXPORT LOG", encoding="utf-8")

            output = root / "diff.zip"
            result = capture_diff(root, output)
            self.assertEqual(result["changed_records"], 3)
            self.assertEqual(result["untracked_patched"], 2)
            with zipfile.ZipFile(output) as archive:
                patch = archive.read("diff.patch")
                self.assertIn(b"tracked.txt", patch)
                self.assertIn(b"new source.py", patch)
                self.assertIn(b"new binary.dat", patch)
                self.assertIn(b"GIT binary patch", patch)
                for forbidden in (b"DO NOT EXPORT", b"PRIVATE LOG BODY", b"previous.zip", b"latest-log.txt"):
                    self.assertNotIn(forbidden, patch)
                status = archive.read("status.txt").decode("utf-8")
                self.assertIn("tracked.txt", status)
                self.assertIn("new source.py", status)
                self.assertNotIn("latest-log.txt", status)
                self.assertNotIn("previous.zip", status)
                tree = archive.read("WORKTREE_TREE.md").decode("utf-8")
                self.assertIn('"data/logs"', tree)
                self.assertNotIn("private.log", tree)
                self.assertNotIn("latest-log.txt", tree)

    def test_transfer_exports_default_to_project_root(self):
        transfer = Path(__file__).resolve().parents[2] / "tools" / "project_transfer"
        for name in ("capture_worktree_diff.py", "package_source_zip.py", "transfer_common.py"):
            script = (transfer / name).read_text(encoding="utf-8")
            self.assertNotIn("artifacts", script, name)
        diff_script = (transfer / "capture_worktree_diff.py").read_text(encoding="utf-8")
        self.assertIn('root / "diff.zip"', diff_script)

    def test_project_export_menu_entries_and_testgate_are_registered(self):
        menu = (Path(__file__).resolve().parents[2] / "management" / "qwen4-menu.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("Id='capture-diff'", menu)
        self.assertIn("Id='package-source'", menu)
        self.assertIn("'ProjectTransfer' { Invoke-ProjectTransferEntry", menu)
        self.assertIn("if ($failures.Count -gt 0) { exit 1 } else { exit 0 }", menu)
        root = Path(__file__).resolve().parents[2]
        gate = (root / "testgate.bat").read_text(encoding="utf-8-sig")
        self.assertIn("py -3 -B testing/run_tests.py", gate)
        self.assertIn("powershell -NoProfile -ExecutionPolicy Bypass -File .\\management\\qwen4-menu.ps1 -SelfTest", gate)


if __name__ == "__main__":
    unittest.main()
