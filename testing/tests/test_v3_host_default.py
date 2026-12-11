from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from v3_host import Host


class HostDefaultTests(unittest.TestCase):
    def test_make_host_template_uses_project_psd1_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            config = root / "config" / "qwen4.psd1"
            config.write_text(
                '@{\n'
                ' BackendDirectory = "%USERPROFILE%\\.lmstudio\\extensions\\backend-test"\n'
                ' CudaVendorDirectory = "%USERPROFILE%\\.lmstudio\\extensions\\vendor-test"\n'
                ' ModelDirectory = "%USERPROFILE%\\.lmstudio\\models\\qwen4-test"\n'
                ' Shard1 = "model-00001-of-00002.gguf"\n'
                ' Shard2 = "model-00002-of-00002.gguf"\n'
                '}\n', encoding="utf-8"
            )
            with patch.dict(os.environ, {"USERPROFILE": r"C:\Users\tester"}, clear=False):
                host = Host.default(root)
            self.assertEqual(host.server, r"C:\Users\tester\.lmstudio\extensions\backend-test\llama-server.exe")
            self.assertEqual(host.vendor, r"C:\Users\tester\.lmstudio\extensions\vendor-test")
            self.assertEqual(host.shard1, r"C:\Users\tester\.lmstudio\models\qwen4-test\model-00001-of-00002.gguf")
            self.assertEqual(host.shard2, r"C:\Users\tester\.lmstudio\models\qwen4-test\model-00002-of-00002.gguf")
            self.assertEqual(host.v2_root, str(root.resolve()))
            self.assertEqual(host.port, 18083)
            self.assertEqual(host.guard_port, 18082)

    def test_make_host_refuses_unresolved_environment_variables(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "qwen4.psd1").write_text(
                '@{\n BackendDirectory = "%UNKNOWN_USERPROFILE%\\backend"\n'
                'CudaVendorDirectory = "C:\\vendor"\n'
                'ModelDirectory = "C:\\models"\n'
                'Shard1 = "one.gguf"\n Shard2 = "two.gguf" }\n', encoding="utf-8"
            )
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("UNKNOWN_USERPROFILE", None)
                with self.assertRaisesRegex(ValueError, "unresolved environment variable"):
                    Host.default(root)


if __name__ == "__main__":
    unittest.main()
