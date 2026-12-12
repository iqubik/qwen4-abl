from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from v3_core import COMMIT
from v3_host import Host


class HostDefaultTests(unittest.TestCase):
    @staticmethod
    def write_config(root: Path, text: str) -> Path:
        (root / "config").mkdir(exist_ok=True)
        path = root / "config" / "qwen4.psd1"
        path.write_text(text, encoding="utf-8")
        return path

    def test_legacy_config_uses_legacy_backend_and_expands_windows_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_config(
                root,
                '@{\n BackendDirectory = "%USERPROFILE%\\.lmstudio\\extensions\\backend-test"\n'
                ' CudaVendorDirectory = "%USERPROFILE%\\.lmstudio\\extensions\\vendor-test"\n'
                ' ModelDirectory = "%USERPROFILE%\\.lmstudio\\models\\qwen4-test"\n'
                ' Shard1 = "model-00001-of-00002.gguf"\n'
                ' Shard2 = "model-00002-of-00002.gguf"\n}\n',
            )
            with patch.dict(os.environ, {"USERPROFILE": r"C:\Users\tester"}, clear=False):
                host = Host.default(root)
            self.assertEqual(host.server, r"C:\Users\tester\.lmstudio\extensions\backend-test\llama-server.exe")
            self.assertEqual(host.vendor, r"C:\Users\tester\.lmstudio\extensions\vendor-test")
            self.assertEqual(host.shard1, r"C:\Users\tester\.lmstudio\models\qwen4-test\model-00001-of-00002.gguf")
            self.assertEqual(host.shard2, r"C:\Users\tester\.lmstudio\models\qwen4-test\model-00002-of-00002.gguf")
            self.assertEqual(host.expected_commit, COMMIT)
            self.assertEqual(host.v2_root, str(root.resolve()))

    def test_new_config_uses_historical_lmstudio_backend_for_either_active_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self.write_config(
                root,
                '@{\n LMStudioBackendDirectory = "backend files\\lmstudio"\n'
                ' LMStudioCudaVendorDirectory = "backend files\\lmstudio\\vendor"\n'
                ' UpstreamBackendDirectory = "backends\\upstream\\b13145-efa8709"\n'
                ' UpstreamCudaVendorDirectory = "backends\\upstream\\b13145-efa8709\\cudart"\n'
                ' ModelDirectory = "model files\\Qwen4"\n'
                ' Shard1 = "model-00001-of-00002.gguf"\n'
                ' Shard2 = "model-00002-of-00002.gguf"\n}\n',
            )
            original = path.read_text(encoding="utf-8")
            for active in ("lmstudio", "upstream"):
                path.write_text(original.replace("@{\n", f'@{{\n ActiveBackend = "{active}"\n', 1), encoding="utf-8")
                host = Host.default(root)
                self.assertEqual(host.server, str(root / "backend files" / "lmstudio" / "llama-server.exe"))
                self.assertEqual(host.vendor, str(root / "backend files" / "lmstudio" / "vendor"))
                self.assertEqual(host.expected_commit, COMMIT)
                self.assertTrue(Path(host.server).is_absolute())
                self.assertEqual(Path(host.shard1), root / "model files" / "Qwen4" / "model-00001-of-00002.gguf")

    def test_incomplete_new_backend_config_does_not_fall_back_to_legacy_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_config(
                root,
                '@{\n LMStudioBackendDirectory = "backend-new"\n'
                ' BackendDirectory = "legacy-backend"\n CudaVendorDirectory = "legacy-vendor"\n'
                ' ModelDirectory = "models"\n Shard1 = "one.gguf"\n Shard2 = "two.gguf"\n}\n',
            )
            with self.assertRaisesRegex(ValueError, "LM Studio backend configuration is incomplete"):
                Host.default(root)

    def test_relative_paths_resolve_from_project_root_not_cwd(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other:
            root = Path(tmp)
            self.write_config(
                root,
                '@{\n LMStudioBackendDirectory = "backends\\lmstudio"\n'
                ' LMStudioCudaVendorDirectory = "backends\\lmstudio\\vendor"\n'
                ' ModelDirectory = "models\\qwen4"\n'
                ' Shard1 = "one.gguf"\n Shard2 = "two.gguf"\n}\n',
            )
            old_cwd = Path.cwd()
            try:
                os.chdir(other)
                host = Host.default(root)
            finally:
                os.chdir(old_cwd)
            self.assertEqual(host.server, str(root / "backends" / "lmstudio" / "llama-server.exe"))
            self.assertEqual(host.vendor, str(root / "backends" / "lmstudio" / "vendor"))

    def test_historical_environment_excludes_other_backend_dll_paths(self):
        host = Host(r"C:\lab\backend\llama-server.exe", "one.gguf", "two.gguf",
                    r"C:\lab\backend\vendor", r"C:\lab")
        upstream = r"C:\lab\backends\upstream\b13145\cudart"
        lmstudio = r"C:\Users\tester\.lmstudio\extensions\backends\vendor"
        system = r"C:\Windows\System32"
        with patch.dict(os.environ, {"PATH": os.pathsep.join((upstream, lmstudio, system))}, clear=False):
            path = host.env()["PATH"].casefold()
        self.assertNotIn(upstream.casefold(), path)
        self.assertNotIn(lmstudio.casefold(), path)
        self.assertIn(system.casefold(), path)

    def test_unresolved_environment_variables_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_config(
                root,
                '@{\n LMStudioBackendDirectory = "%MISSING_BACKEND_ROOT%\\backend"\n'
                ' LMStudioCudaVendorDirectory = "C:\\vendor"\n ModelDirectory = "C:\\models"\n'
                ' Shard1 = "one.gguf"\n Shard2 = "two.gguf"\n}\n',
            )
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MISSING_BACKEND_ROOT", None)
                with self.assertRaisesRegex(ValueError, "unresolved environment variable"):
                    Host.default(root)

    def test_memory_guard_policy_is_validated_and_reportable(self):
        host = Host("server", "one.gguf", "two.gguf", "vendor", "root",
                    min_free_ram_mib=512, min_free_vram_mib=28,
                    pressure_free_ram_mib=3072, pressure_free_vram_mib=192,
                    pressure_commit_available_mib=2048, memory_critical_samples=2)
        self.assertEqual(host.memory_guard_config(), {
            "min_free_ram_mib": 512, "min_free_vram_mib": 28,
            "pressure_free_ram_mib": 3072, "pressure_free_vram_mib": 192,
            "pressure_commit_available_mib": 2048, "memory_critical_samples": 2,
        })
        with self.assertRaisesRegex(ValueError, "at least 2"):
            Host("server", "one.gguf", "two.gguf", "vendor", "root", memory_critical_samples=1)
        with self.assertRaisesRegex(ValueError, "pressure_free_vram_mib"):
            Host("server", "one.gguf", "two.gguf", "vendor", "root", pressure_free_vram_mib=27)


if __name__ == "__main__":
    unittest.main()
