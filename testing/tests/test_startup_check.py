from __future__ import annotations

import json
import sys
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import hf_model
import opencode_provider
from core import startup_check
from core.runtime_contract import RUNTIME_EXTENSIONS


class StartupCheckTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.old = self.root / "Старый Qwen"
        self.new = self.root / "New Qwen"
        self.new.mkdir()

    def test_missing_extension_is_visible(self):
        runtime = self.new / "core/python313"
        (runtime / 'Lib/site-packages').mkdir(parents=True)
        for name in startup_check.RUNTIME_REQUIRED:
            if name != "_socket.pyd":
                (runtime / name).write_bytes(b"fixture")
        self.assertEqual(startup_check.check_runtime(self.new), ["_socket.pyd"])

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_runtime_files_are_included_and_zip_is_not_lfs(self):
        project = Path(__file__).resolve().parents[2]
        runtime = project / "core/python313"
        for name in RUNTIME_EXTENSIONS:
            self.assertTrue((runtime / name).is_file(), name)
        archive = runtime / "python313.zip"
        self.assertTrue(zipfile.is_zipfile(archive))
        # Test the shipped rules even when the project was unpacked from a ZIP.
        for name in (".gitignore", ".gitattributes"):
            shutil.copyfile(project / name, self.new / name)
        def git(*args):
            return subprocess.run(["git", "-C", str(self.new), *args], capture_output=True, timeout=10)
        self.assertEqual(git("init", "--template=").returncode, 0)
        checked = git("check-ignore", "--no-index",
                      *["core/python313/" + name for name in RUNTIME_EXTENSIONS])
        self.assertEqual(checked.returncode, 1, (checked.stdout, checked.stderr))
        attr = git("check-attr", "filter", "--", "core/python313/python313.zip")
        self.assertEqual(attr.returncode, 0)
        self.assertIn(b"filter: unset", attr.stdout)
        # Compare with no filters, so an LFS pointer cannot pass this contract.
        canonical = git("hash-object", "--no-filters", str(archive))
        packaged = git("hash-object", "--path=core/python313/python313.zip", str(archive))
        self.assertEqual((canonical.returncode, packaged.returncode), (0, 0))
        self.assertEqual(packaged.stdout, canonical.stdout)

    def test_host_repair_preserves_external_paths_and_settings(self):
        path = self.new / "data/dev1/host.json"
        path.parent.mkdir(parents=True)
        other = self.root / "shared models/shard1.gguf"
        source = {
            "v2_root": str(self.old), "server": str(self.old / "backend/llama-server.exe"),
            "shard1": str(other), "port": 18093, "pressure_free_ram_mib": 7000,
        }
        original = json.dumps(source).encode()
        path.write_bytes(original)
        backup = startup_check.apply_file_plan(self.new, startup_check.host_plan(self.new))
        updated = json.loads(path.read_bytes())
        self.assertEqual(updated["v2_root"], str(self.new))
        self.assertEqual(updated["server"], str(self.new / "backend/llama-server.exe"))
        self.assertEqual(updated["shard1"], str(other))
        self.assertEqual(updated["port"], 18093)
        self.assertEqual(updated["pressure_free_ram_mib"], 7000)
        self.assertEqual(backup.read_bytes(), original)
        self.assertIsNone(startup_check.host_plan(self.new))

    def _moved_venv(self):
        venv = self.new / ".venv/hf"
        site = venv / "Lib/site-packages/sitecustomize.py"
        site.parent.mkdir(parents=True)
        old_runtime = self.old / "core/python313"
        cfg = venv / "pyvenv.cfg"
        original = f"home = {old_runtime}\ninclude-system-site-packages = false\n{startup_check.HF_MARKER}\n"
        cfg.write_text(original, encoding="utf-8")
        scripts = venv / "Scripts"
        scripts.mkdir()
        for filename in ("python.exe", "python313.dll", "python313._pth"):
            (scripts / filename).write_bytes(b"fixture")
        site.write_text(hf_model._sitecustomize_source(old_runtime), encoding="utf-8")
        return venv, original

    def test_moved_hf_backup_and_rollback(self):
        venv, original = self._moved_venv()
        cfg = venv / "pyvenv.cfg"
        self.assertEqual(startup_check.venv_plan(self.new), venv)

        def fail():
            venv.mkdir()
            (venv / "failed-marker").touch()
            raise RuntimeError("fixture failure")

        with self.assertRaises(RuntimeError):
            startup_check.repair_hf(self.new, prepare=fail)
        self.assertEqual(cfg.read_text(encoding="utf-8"), original)
        self.assertFalse((venv / "failed-marker").exists())

        def ready():
            venv.mkdir()
            (venv / "new-marker").touch()

        backup = startup_check.repair_hf(self.new, prepare=ready)
        self.assertTrue((venv / "new-marker").exists())
        self.assertEqual((backup / "pyvenv.cfg").read_text(encoding="utf-8"), original)

    def test_hf_package_failure_keeps_new_base_and_archived_old_environment(self):
        venv, original = self._moved_venv()
        def create_base():
            venv.mkdir()
            (venv / "new-base").touch()
        def failing_packages(saved):
            self.assertEqual((saved / "pyvenv.cfg").read_text(encoding="utf-8"), original)
            self.assertFalse(startup_check.pending_venv_repair(self.new).exists())
            raise RuntimeError("offline package failure")
        with self.assertRaises(RuntimeError):
            startup_check.repair_hf(self.new, prepare=create_base, finish=failing_packages)
        self.assertTrue((venv / "new-base").is_file())
        self.assertFalse(startup_check.pending_venv_repair(self.new).exists())

    def test_hf_hard_exit_is_reported_and_old_environment_is_recoverable(self):
        venv, original = self._moved_venv()
        cmd = ("import os,sys; from pathlib import Path; from core.startup_check import repair_hf; "
               "root=Path(sys.argv[1]); "
               "repair_hf(root, prepare=lambda: ((root/'.venv/hf').mkdir(), "
               "(root/'.venv/hf/partial').touch(), os._exit(73)))")
        p = subprocess.run([sys.executable, "-B", "-c", cmd, str(self.new)], timeout=15, check=False)
        self.assertEqual(p.returncode, 73)
        pending = startup_check.pending_venv_repair(self.new)
        self.assertTrue((pending / "original/pyvenv.cfg").is_file())
        with mock.patch.object(startup_check, "check_runtime", return_value=[]):
            report = startup_check.audit(self.new)
        self.assertIn("hf-recover", [i["action"] for i in report["issues"]])
        saved = startup_check.recover_hf(self.new)
        self.assertEqual((venv / "pyvenv.cfg").read_text(encoding="utf-8"), original)
        self.assertTrue((saved / "interrupted/partial").is_file())
        self.assertFalse(pending.exists())
        self.assertEqual(startup_check.venv_plan(self.new), venv)

    def test_hf_recovery_keeps_live_venv_if_backup_is_incomplete(self):
        venv, original = self._moved_venv()
        pending = startup_check.pending_venv_repair(self.new)
        damaged = pending / "original"
        damaged.mkdir(parents=True)
        (damaged / "partial.txt").write_text("incomplete", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "повреждено"):
            startup_check.recover_hf(self.new)
        self.assertEqual((venv / "pyvenv.cfg").read_text(encoding="utf-8"), original)
        self.assertTrue((damaged / "partial.txt").is_file())
        self.assertFalse((pending / "interrupted").exists())

    def test_hf_recovery_refuses_active_transaction(self):
        from core.hf_venv_guard import HfEnvironmentBusy, hf_venv_guard
        venv, original = self._moved_venv()
        pending = startup_check.pending_venv_repair(self.new)
        pending.mkdir()
        with hf_venv_guard(self.new):
            with self.assertRaises(HfEnvironmentBusy):
                startup_check.recover_hf(self.new)
        self.assertEqual((venv / "pyvenv.cfg").read_text(encoding="utf-8"), original)
        startup_check.recover_hf(self.new)
        self.assertFalse(pending.exists())

    def test_opencode_only_changes_key_reference_and_refuses_race(self):
        old_key = self.old / "data/secrets/api-key.txt"
        key = self.new / "data/secrets/configured-key.txt"
        key.parent.mkdir(parents=True)
        key.write_text("fixture secret must not appear", encoding="utf-8")
        (key.parent / "api-key.txt").write_text("stale default fixture", encoding="utf-8")
        path = self.root / "opencode.jsonc"
        config = {
            "providers": {"qwen4-abl": {
                "package": opencode_provider.PACKAGE,
                "settings": {"baseURL": "http://127.0.0.1:18082/v1", "apiKey": "{file:" + old_key.as_posix() + "}"},
                "models": {"custom": {"options": {"temperature": 0.1}}},
            }}, "theme": "fixture",
        }
        original = ("// retained comment\n" + json.dumps(config, indent=2) + "\n").encode()
        path.write_bytes(original)
        with mock.patch.object(opencode_provider, "default_config_path", return_value=path):
            self.assertIsNone(startup_check.opencode_plan(self.new, None))
            plan = startup_check.opencode_plan(self.new, key)
            path.write_bytes(original + b"\n")
            with self.assertRaises(opencode_provider.SyncError):
                startup_check.apply_file_plan(self.new, plan)
            self.assertEqual(path.read_bytes(), original + b"\n")
            backup = startup_check.apply_file_plan(self.new, startup_check.opencode_plan(self.new, key))
            self.assertIsNone(startup_check.opencode_plan(self.new, key))
        self.assertEqual(backup.read_bytes(), original + b"\n")
        updated = path.read_text(encoding="utf-8")
        self.assertNotIn("fixture secret must not appear", updated)
        old_literal = json.dumps("{file:" + old_key.as_posix() + "}")
        new_literal = json.dumps(opencode_provider.key_reference(key), ensure_ascii=False)
        self.assertEqual(updated, (original + b"\n").decode().replace(old_literal, new_literal))

