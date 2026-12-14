from __future__ import annotations

import hashlib
import json
import os
import subprocess
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import hf_model

ROOT = Path(__file__).resolve().parents[2]


def _write_minimal_amd64_pe(path: Path) -> None:
    """Create a tiny PE-header fixture; never use arbitrary text as an .exe/.dll."""
    data = bytearray(70)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 64)
    data[64:68] = b"PE\0\0"
    struct.pack_into("<H", data, 68, 0x8664)
    path.write_bytes(data)


class HFModelDownloadTests(unittest.TestCase):
    def setUp(self):
        # Keep the real embedded runtime: the live Windows test must never use
        # the synthetic fixture runtime created below.
        self.actual_runtime = hf_model.RUNTIME_DIR
        self.actual_base_python = hf_model.BASE_PYTHON
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.venv = self.root / ".venv" / "hf"
        self.runtime = self.root / "core" / "python313"
        self.runtime.mkdir(parents=True)
        for name in hf_model.RUNTIME_REQUIRED:
            path = self.runtime / name
            if path.suffix.casefold() in {".exe", ".dll"}:
                _write_minimal_amd64_pe(path)
            else:
                path.write_bytes(b"runtime")
        (self.runtime / "Lib" / "site-packages").mkdir(parents=True)
        (self.runtime / "python313._pth").write_text(
            "python313.zip\n.\n..\\..\nLib\\site-packages\n", encoding="ascii"
        )
        self.tools = self.root / "tools" / "model_download"
        self.tools.mkdir(parents=True)
        self.cli_script = self.tools / "hf_cli.py"
        self.cli_script.write_text("pass\n", encoding="utf-8")
        self.target = self.root / "models" / "SC117" / "Qwen4"
        self.config = self.root / "qwen4.psd1"
        self.config.write_text(
            f'@{{\n ModelDirectory = "{self.target}"\n'
            ' Shard1 = "qwen-shard-00001-of-00002.gguf"\n'
            ' Shard2 = "qwen-shard-00002-of-00002.gguf"\n}\n', encoding="utf-8"
        )
        patches = [
            patch.object(hf_model, "ROOT", self.root),
            patch.object(hf_model, "RUNTIME_DIR", self.runtime),
            patch.object(hf_model, "BASE_PYTHON", self.runtime / "python.exe"),
            patch.object(hf_model, "HF_CLI_SCRIPT", self.cli_script),
            patch.object(hf_model, "CONFIG", self.config),
            patch.object(hf_model, "HF_VENV", self.venv),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def make_managed_venv(self):
        scripts = self.venv / "Scripts"
        site = self.venv / "Lib" / "site-packages"
        scripts.mkdir(parents=True, exist_ok=True)
        site.mkdir(parents=True, exist_ok=True)
        (scripts / "python.exe").write_text("embedded launcher", encoding="utf-8")
        (scripts / "python313.dll").write_bytes(b"embedded runtime dll")
        (scripts / "python313._pth").write_text("stdlib\nimport site\n", encoding="ascii")
        (site / "sitecustomize.py").write_text(
            hf_model._sitecustomize_source(self.runtime), encoding="utf-8"
        )
        (self.venv / "pyvenv.cfg").write_text(
            f"home = {self.runtime}\ninclude-system-site-packages = false\n"
            "version = 3.13.3\nqwen4-managed = hf-embedded-v1\n",
            encoding="utf-8",
        )
        return scripts / "python.exe"

    def test_current_rejects_changed_plan_before_fetch(self):
        target, files = hf_model.current_files()
        target.mkdir(parents=True, exist_ok=True)
        fingerprint = hf_model._model_fingerprint(files)
        existing = files[0].path
        existing.write_bytes(b"manual update")
        for execute in (False, True):
            with self.subTest(execute=execute), patch.object(hf_model, "_run_hf") as download:
                with self.assertRaisesRegex(hf_model.DownloadError, "после предпросмотра"):
                    hf_model.download_current(execute=execute, overwrite=True, planned_fingerprint=fingerprint)
                download.assert_not_called()
        self.assertEqual(existing.read_bytes(), b"manual update")

    def test_custom_refuses_managed_target_before_network(self):
        target = hf_model.model_paths()[0]
        with patch.object(hf_model, "validate_hf_for_network") as network:
            for path in (target, target / "subdir", target.parent):
                with self.subTest(path=path), self.assertRaisesRegex(hf_model.DownloadError, "пересекается"):
                    hf_model.download_custom("owner/model", ["*.gguf"], path, execute=True, ensure_network=network)
            network.assert_not_called()

    def test_test_runner_normalizes_extended_temp_paths(self):
        import run_tests
        with patch.object(run_tests.os, "name", "nt"):
            self.assertEqual(
                run_tests._strip_windows_extended_prefix(r"\\?\C:\repo\tmp"),
                r"C:\repo\tmp",
            )

    def test_windows_extended_process_paths_are_normalized(self):
        drive = r"\\?\C:\repo\tmp\venv\Scripts\python.exe"
        unc = r"\\?\UNC\server\share\repo\python.exe"
        with patch.object(hf_model.os, "name", "nt"):
            self.assertEqual(
                hf_model._strip_windows_extended_prefix(drive),
                r"C:\repo\tmp\venv\Scripts\python.exe",
            )
            self.assertEqual(
                hf_model._strip_windows_extended_prefix(unc),
                r"\\server\share\repo\python.exe",
            )
            long_path = r"\\?\C:" + "\\" + ("x" * 260) + r"\python.exe"
            self.assertEqual(hf_model._strip_windows_extended_prefix(long_path), long_path)

    def test_run_probe_normalizes_extended_executable_before_createprocess(self):
        calls = []
        def fake(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, stdout="ok")
        with patch.object(hf_model.os, "name", "nt"):
            result = hf_model._run_probe(
                [r"\\?\C:\repo\tmp\venv\Scripts\python.exe", "-I", "-B"],
                runner=fake,
            )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            calls[0][0][0],
            r"C:\repo\tmp\venv\Scripts\python.exe",
        )

    def test_project_venv_is_inside_repository(self):
        self.assertEqual(hf_model.hf_venv(), self.root / ".venv" / "hf")
        expected_python = (
            self.venv / "Scripts" / "python.exe"
            if os.name == "nt"
            else self.venv / "bin" / "python"
        )
        self.assertEqual(hf_model.venv_python(self.venv), expected_python)

    def test_venv_python_uses_windows_scripts_layout_on_windows(self):
        with patch.object(hf_model.os, "name", "nt"):
            self.assertEqual(
                hf_model.venv_python(self.venv),
                self.venv / "Scripts" / "python.exe",
            )

    def test_configured_model_paths_are_exact(self):
        target, shard1, shard2 = hf_model.model_paths()
        self.assertEqual(target, self.target)
        self.assertEqual(shard1, "qwen-shard-00001-of-00002.gguf")
        self.assertEqual(shard2, "qwen-shard-00002-of-00002.gguf")

    def test_runtime_status_rejects_placeholder_executable_before_venv_creation(self):
        (self.runtime / "python.exe").write_bytes(b"runtime")
        status = hf_model.runtime_status()
        self.assertFalse(status["valid"])
        self.assertTrue(any("python.exe" in item and "not a valid PE image" in item
                            for item in status["invalid"]))
        with self.assertRaises(hf_model.DownloadError):
            hf_model.create_embedded_venv(self.venv, runtime_dir=self.runtime, windows=True)
        self.assertFalse(self.venv.exists())

    def test_runtime_status_rejects_wrong_pe_architecture(self):
        data = bytearray(70)
        data[:2] = b"MZ"
        struct.pack_into("<I", data, 0x3C, 64)
        data[64:68] = b"PE\0\0"
        struct.pack_into("<H", data, 68, 0x014C)  # IMAGE_FILE_MACHINE_I386
        (self.runtime / "python.exe").write_bytes(data)
        status = hf_model.runtime_status()
        self.assertFalse(status["valid"])
        self.assertTrue(any("python.exe" in item and "0x014C" in item
                            for item in status["invalid"]))

    def test_runtime_status_requires_embedded_files_and_isolated_base_pth(self):
        status = hf_model.runtime_status()
        self.assertTrue(status["valid"])
        self.assertTrue(status["isolated_pth"])
        (self.runtime / "python313.zip").unlink()
        status = hf_model.runtime_status()
        self.assertFalse(status["valid"])
        self.assertIn("python313.zip", status["missing"])

    def test_create_embedded_venv_copies_only_required_launch_runtime(self):
        hf_model.create_embedded_venv(self.venv, runtime_dir=self.runtime, windows=True)
        scripts = self.venv / "Scripts"
        self.assertTrue((scripts / "python.exe").is_file())
        self.assertTrue((scripts / "python313.dll").is_file())
        self.assertTrue((scripts / "python313._pth").is_file())
        self.assertTrue((self.venv / "Lib" / "site-packages").is_dir())
        sitecustomize = self.venv / "Lib" / "site-packages" / "sitecustomize.py"
        self.assertEqual(sitecustomize.read_text(encoding="utf-8"),
                         hf_model._sitecustomize_source(self.runtime))
        pth = (scripts / "python313._pth").read_text(encoding="ascii")
        self.assertIn("python313.zip", pth)
        self.assertIn("import site", pth)
        self.assertNotIn("core\\python313\\Lib\\site-packages", pth)
        runtime_entry = Path(pth.splitlines()[1])
        self.assertEqual((scripts / runtime_entry).resolve(), self.runtime.resolve())
        stdlib_entry = Path(pth.splitlines()[0])
        self.assertEqual((scripts / stdlib_entry).resolve(), (self.runtime / "python313.zip").resolve())
        cfg = (self.venv / "pyvenv.cfg").read_text(encoding="utf-8")
        self.assertIn("include-system-site-packages = false", cfg)
        self.assertIn("qwen4-managed = hf-embedded-v1", cfg)

    def test_sitecustomize_normalizes_base_prefix_only_after_validating_home(self):
        self.make_managed_venv()
        sitecustomize = self.venv / "Lib" / "site-packages" / "sitecustomize.py"
        script = (
            "import runpy,sys; "
            f"sys.prefix={str(self.venv)!r}; sys.exec_prefix={str(self.venv)!r}; "
            f"sys._home={str(self.runtime)!r}; "
            f"sys.base_prefix={str(self.venv / 'Scripts')!r}; "
            f"sys.base_exec_prefix={str(self.venv / 'Scripts')!r}; "
            f"runpy.run_path({str(sitecustomize)!r}); "
            f"assert sys.base_prefix == {str(self.runtime)!r}; "
            f"assert sys.base_exec_prefix == {str(self.runtime)!r}"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-S", "-c", script],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_live_windows_embedded_hf_venv_prefix_contract(self):
        if os.name != "nt":
            self.skipTest("live embedded HF venv contract requires Windows")

        # setUp() deliberately patches hf_model.RUNTIME_DIR to a synthetic
        # fixture. Restore the actual project runtime for this one live test;
        # otherwise the test copies b"runtime" into Scripts/python.exe and
        # Windows reports the misleading "Unsupported 16-bit application".
        with patch.object(hf_model, "RUNTIME_DIR", self.actual_runtime), \
             patch.object(hf_model, "BASE_PYTHON", self.actual_base_python):
            status = hf_model.runtime_status()
            if not status["valid"]:
                self.skipTest(
                    "real embedded Python runtime is unavailable or invalid: "
                    + "; ".join([*status.get("missing", []), *status.get("invalid", [])])
                )
            with tempfile.TemporaryDirectory(dir=ROOT / "tmp", prefix="hf-embedded-venv-") as directory:
                self.assertFalse(str(directory).startswith("\\\\?\\"))
                venv = Path(directory) / ".venv" / "hf"
                hf_model.create_embedded_venv(
                    venv, runtime_dir=self.actual_runtime, windows=True
                )
                hf_model._assert_managed_venv(venv)
                probe = hf_model._validate_venv_runtime(venv)
                import_result = subprocess.run(
                    [str(hf_model.venv_python(venv)), "-I", "-B", "-c",
                     "import pathlib,venv; p=pathlib.Path(venv.__file__).resolve(); print(p); "
                     f"assert p.is_relative_to(pathlib.Path({str(self.actual_runtime / 'venv')!r}).resolve())"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
                )
                self.assertEqual(import_result.returncode, 0, import_result.stdout)
                self.assertIn(str(self.actual_runtime / "venv"), import_result.stdout)

        self.assertEqual(Path(probe["prefix"]).resolve(), venv.resolve())
        self.assertEqual(
            Path(probe["base_prefix"]).resolve(), self.actual_runtime.resolve()
        )
        self.assertEqual(Path(probe["home"]).resolve(), self.actual_runtime.resolve())
        self.assertEqual(
            Path(probe["base_executable"]).resolve(), self.actual_base_python.resolve()
        )

    def test_create_embedded_venv_fails_closed_when_runtime_incomplete(self):
        (self.runtime / "python313.dll").unlink()
        with self.assertRaises(hf_model.DownloadError):
            hf_model.create_embedded_venv(self.venv, runtime_dir=self.runtime, windows=True)
        self.assertFalse(self.venv.exists())

    def test_venv_probe_requires_isolated_prefix_and_no_bytecode(self):
        self.make_managed_venv()
        valid = {
            "executable": str(hf_model.venv_python(self.venv)),
            "version": [3, 13, 3],
            "prefix": str(self.venv),
            "base_prefix": str(self.runtime),
            "base_executable": str(self.runtime / "python.exe"),
            "home": str(self.runtime),
            "isolated": 1,
            "no_user_site": 1,
            "dont_write_bytecode": 1,
            "path": [str(self.runtime / "python313.zip"), str(self.runtime),
                     str(self.venv / "Lib" / "site-packages")],
        }
        with patch.object(hf_model, "_venv_probe", return_value=valid):
            result = hf_model._validate_venv_runtime(self.venv)
        self.assertEqual(result["isolated"], 1)
        for key, value in (
            ("isolated", 0), ("no_user_site", 0), ("dont_write_bytecode", 0),
            ("home", str(self.root / "foreign-runtime")),
            ("base_prefix", str(self.root / "foreign-base-prefix")),
            ("base_executable", str(self.root / "foreign-python.exe")),
        ):
            bad = dict(valid)
            bad[key] = value
            with patch.object(hf_model, "_venv_probe", return_value=bad):
                with self.assertRaises(hf_model.DownloadError):
                    hf_model._validate_venv_runtime(self.venv)

    def test_hf_venv_probe_uses_isolated_and_no_bytecode_flags(self):
        self.make_managed_venv()
        payload = {
            "executable": str(hf_model.venv_python(self.venv)),
            "version": [3, 13, 3], "prefix": str(self.venv),
            "base_prefix": str(self.runtime),
            "base_executable": str(self.runtime / "python.exe"),
            "home": str(self.runtime), "isolated": 1,
            "no_user_site": 1, "dont_write_bytecode": 1,
            "path": [str(self.runtime / "python313.zip"), str(self.runtime),
                     str(self.venv / "Lib" / "site-packages")],
        }
        calls = []
        def fake(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload))
        self.assertIsNotNone(hf_model._venv_probe(self.venv, runner=fake))
        self.assertEqual(calls[0][1:3], ["-I", "-B"])

    def test_current_dry_run_never_creates_target_or_download_directory(self):
        self.make_managed_venv()
        calls = []
        def fake(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="dry run ok")
        result = hf_model.download_current(execute=False, runner=fake)
        self.assertEqual(result["status"], "dry_run")
        self.assertFalse(self.target.exists())
        expected_patterns = [
            "UD-IQ4_XS/qwen-shard-00001-of-00002.gguf",
            "UD-IQ4_XS/qwen-shard-00002-of-00002.gguf",
        ]
        self.assertEqual(calls[0].count("--include"), 2)
        include_args = [
            calls[0][index + 1]
            for index, value in enumerate(calls[0][:-1])
            if value == "--include"
        ]
        self.assertEqual(include_args, expected_patterns)
        self.assertIn("--dry-run", calls[0])
        self.assertEqual(calls[0][calls[0].index("--revision") + 1], hf_model.MODEL_REVISION)
        self.assertNotIn("--local-dir", calls[0])
        self.assertEqual(calls[0][1:3], ["-I", "-B"])
        self.assertEqual(Path(calls[0][3]), self.cli_script)

    def test_current_installs_enabled_extras_and_repairs_only_missing_files(self):
        import hashlib
        self.make_managed_venv()
        config = self.config.read_text(encoding="utf-8").split("}")[0]
        extras = {key: (repo, name, 4, hashlib.sha256(b"good").hexdigest())
                  for key, (repo, name, _, _) in hf_model.EXTRAS.items()}
        for key, (_, name, _, _) in extras.items():
            config += f' {key} = "{self.target / name}"\n'
        self.config.write_text(config + ' ActiveBackend = "upstream"\n}', encoding="utf-8")
        calls = []
        def fake(repo, patterns, *, local_dir, **kwargs):
            calls.append((repo, patterns))
            for pattern in patterns:
                dest = local_dir / pattern
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"good")
            return subprocess.CompletedProcess([], 0, stdout="")
        with patch.object(hf_model, "EXTRAS", extras), patch.object(
                hf_model, "EXPECTED_SIZES", {"shard1":4, "shard2":4}), patch.object(
                hf_model, "EXPECTED_SHA256", {key: hashlib.sha256(b"good").hexdigest()
                                             for key in ("shard1", "shard2")}), patch.object(
                hf_model, "_run_hf", side_effect=fake):
            result = hf_model.download_current(execute=True)
            self.assertEqual(len(result["extras"]), 2)
            self.assertEqual(len(calls), 2)
            self.assertEqual(hf_model.download_current(execute=True)["status"], "already_present")
            self.assertEqual(len(calls), 2)
            with patch.object(hf_model, "hf_venv", return_value=self.root / "absent"):
                self.assertEqual(hf_model.inspect_installation()["model"]["state"], "installed")
            adapter = Path(result["extras"][1])
            adapter.unlink()
            with patch.object(hf_model, "hf_venv", return_value=self.root / "absent"):
                self.assertEqual(hf_model.inspect_installation()["model"]["state"], "partial_or_invalid")
            hf_model.download_current(execute=True)
            self.assertEqual(calls[2:], [(extras["UpstreamLora"][0], [adapter.name])])
            adapter.write_bytes(b"oops")
            with self.assertRaises(hf_model.DownloadError): hf_model.download_current(execute=True)
            self.config.write_text(config + ' ActiveBackend = "lmstudio"\n}', encoding="utf-8")
            self.assertEqual(hf_model.download_current(execute=True)["status"], "already_present")

    def test_current_download_stages_then_flattens_exact_pair(self):
        self.make_managed_venv()
        def fake(args, **kwargs):
            stage = Path(args[args.index("--local-dir") + 1])
            source = stage / hf_model.SOURCE_SUBDIR
            source.mkdir(parents=True)
            for key, name in (("shard1", "qwen-shard-00001-of-00002.gguf"), ("shard2", "qwen-shard-00002-of-00002.gguf")):
                fixture_size = hf_model.EXPECTED_SIZES[key]
                if fixture_size > 1024 * 1024:
                    raise AssertionError(
                        f"test fixture must stay below 1 MiB; refusing to create {fixture_size}-byte fake model shard"
                    )
                with (source / name).open("wb") as handle:
                    handle.truncate(fixture_size)
            return subprocess.CompletedProcess(args, 0, stdout="downloaded")
        # The real GGUF shards are ~32 GiB combined. This test verifies only
        # staging, exact-pair flattening and size checks, so tiny fixtures are
        # sufficient and avoid allocating/writing tens of GiB on Windows.
        fixture_sizes = {"shard1": 1024, "shard2": 2048}
        fixture_hashes = {key: hashlib.sha256(bytes(size)).hexdigest() for key, size in fixture_sizes.items()}
        with patch.object(hf_model, "EXPECTED_SIZES", fixture_sizes), patch.object(hf_model, "EXPECTED_SHA256", fixture_hashes):
            result = hf_model.download_current(execute=True, runner=fake)
            self.assertEqual(result["status"], "downloaded")
            self.assertEqual((self.target / "qwen-shard-00001-of-00002.gguf").stat().st_size, fixture_sizes["shard1"])
            self.assertEqual((self.target / "qwen-shard-00002-of-00002.gguf").stat().st_size, fixture_sizes["shard2"])
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), [".hf-qwen4-download.guard", "qwen-shard-00001-of-00002.gguf", "qwen-shard-00002-of-00002.gguf"])

    def test_equal_size_corruption_fails_full_check_and_never_replaces_existing_file(self):
        target, shard1, shard2 = hf_model.model_paths()
        target.mkdir(parents=True)
        (target / shard1).write_bytes(b"old!")
        (target / shard2).write_bytes(b"good")
        calls = []
        def fake(repo, patterns, *, local_dir, **kwargs):
            calls.extend(patterns)
            self.assertEqual(kwargs["revision"], hf_model.MODEL_REVISION)
            for pattern in patterns:
                dest = local_dir / pattern
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"bad!")
            return subprocess.CompletedProcess([], 0, stdout="")
        sizes = {"shard1": 4, "shard2": 4}
        hashes = {key: hashlib.sha256(b"good").hexdigest() for key in sizes}
        with patch.object(hf_model, "EXPECTED_SIZES", sizes), patch.object(hf_model, "EXPECTED_SHA256", hashes), \
             patch.object(hf_model, "_run_hf", side_effect=fake):
            cheap = hf_model.inspect_installation()["model"]
            full = hf_model.inspect_installation(verify_hashes=True)["model"]
            self.assertEqual(cheap["state"], "installed")
            self.assertEqual(cheap["files"][0]["verification"], "size")
            self.assertEqual(full["state"], "partial_or_invalid")
            self.assertEqual(full["files"][0]["verification"], "sha256")
            self.assertFalse(full["files"][0]["valid"])
            self.assertTrue(full["files"][1]["valid"])
            with self.assertRaises(hf_model.DownloadError):
                hf_model.download_current(execute=True, overwrite=True, verify_hashes=True)
        self.assertEqual(calls, [f"{hf_model.SOURCE_SUBDIR}/{shard1}"])
        self.assertEqual((target / shard1).read_bytes(), b"old!")
        self.assertEqual((target / shard2).read_bytes(), b"good")
        self.assertFalse((target / ".hf-qwen4-download.lock").exists())

    def test_downloader_refuses_concurrent_replacements_before_publication(self):
        target, shard1, shard2 = hf_model.model_paths()
        target.mkdir(parents=True)
        sizes = {"shard1": 4, "shard2": 4}
        hashes = {key: hashlib.sha256(b"good").hexdigest() for key in sizes}

        for change in (shard1, shard2):
            with self.subTest(change=change):
                (target / shard1).write_bytes(b"good")
                (target / shard2).write_bytes(b"bad!")
                def fake(repo, patterns, local_dir, **kwargs):
                    updated = target / "fixture-new"
                    updated.write_bytes(b"EDIT")
                    os.replace(updated, target / change)
                    for name in patterns:
                        file = local_dir / name
                        file.parent.mkdir(parents=True, exist_ok=True)
                        file.write_bytes(b"good")
                    return subprocess.CompletedProcess([], 0, stdout="")
                with patch.object(hf_model, "EXPECTED_SIZES", sizes), patch.object(hf_model, "EXPECTED_SHA256", hashes), \
                     patch.object(hf_model, "_run_hf", side_effect=fake):
                    with self.assertRaisesRegex(hf_model.DownloadError, "Файл изменился"):
                        hf_model.download_current(execute=True, verify_hashes=True, overwrite=True)
                self.assertEqual((target / change).read_bytes(), b"EDIT")

    def test_hf_repair_never_expands_beyond_the_preview(self):
        target, shard1, shard2 = hf_model.model_paths()
        target.mkdir(parents=True)
        for name in (shard1, shard2):
            (target / name).write_bytes(b"good")
        sizes = {"shard1": 4, "shard2": 4}
        hashes = {key: hashlib.sha256(b"good").hexdigest() for key in sizes}
        with patch.object(hf_model, "EXPECTED_SIZES", sizes), patch.object(hf_model, "EXPECTED_SHA256", hashes), \
             patch.object(hf_model, "_run_hf") as download:
            result = hf_model.download_current(execute=True, overwrite=True, verify_hashes=True,
                                               planned_keys=["shard1"])
            self.assertEqual(result["status"], "already_present")
            (target / shard2).write_bytes(b"bad!")
            with self.assertRaisesRegex(hf_model.DownloadError, "Состав загрузки изменился"):
                hf_model.download_current(execute=True, overwrite=True, verify_hashes=True,
                                          planned_keys=["shard1"])
            download.assert_not_called()

    def test_reinstall_recovers_after_interruption(self):
        from core.startup_check import recover_hf
        from core.hf_venv_guard import pending_venv_repair
        self.make_managed_venv()
        (self.venv / "old.txt").write_text("old", encoding="utf-8")
        pending = pending_venv_repair(self.root)
        pending.mkdir()
        self.venv.rename(pending / "original")
        self.make_managed_venv()
        archived = recover_hf(self.root)
        self.assertTrue((self.venv / "old.txt").is_file())
        self.assertTrue((archived / "interrupted").is_dir())
        self.assertFalse(pending.exists())

    def test_hf_publication_recovers_a_pinned_optional_file_after_disabling_it(self):
        target = self.target
        name = "fixture-adapter.gguf"
        stage = target / ".hf-qwen4-download"
        previous = stage / "previous"
        previous.mkdir(parents=True)
        dst, saved = target / name, previous / name
        dst.write_bytes(b"new")
        saved.write_bytes(b"old")
        state = {"schema":1, "phase":"publishing", "entries":{
            name: {"old":hf_model._identity(saved), "new":hf_model._identity(dst)}}}
        hf_model._save_publication(stage / "publication.json", state)
        with patch.object(hf_model, "EXTRAS", {"UpstreamLora":("owner/repo", name, 3, "unused")}):
            self.assertEqual(hf_model._recover_publication(stage, target, []), "publishing")
        self.assertEqual(dst.read_bytes(), b"old")
        self.assertEqual((stage/name).read_bytes(), b"new")
        self.assertFalse((stage/"publication.json").exists())

    def test_failed_download_keeps_staging_directory_for_resume(self):
        self.make_managed_venv()
        def failed(args, **kwargs):
            stage = Path(args[args.index("--local-dir") + 1])
            partial = stage / hf_model.SOURCE_SUBDIR / "partial.incomplete"
            partial.parent.mkdir(parents=True, exist_ok=True)
            partial.write_bytes(b"resume marker")
            return subprocess.CompletedProcess(args, 1, stdout="interrupted")
        with self.assertRaises(hf_model.DownloadError):
            hf_model.download_current(execute=True, runner=failed)
        stage = self.target / ".hf-qwen4-download"
        self.assertTrue((stage / hf_model.SOURCE_SUBDIR / "partial.incomplete").is_file())
        self.assertFalse((self.target / ".hf-qwen4-download.lock").exists())

    def test_process_death_cannot_strand_published_or_previous_shards(self):
        test_driver = r"""
import hashlib, os, subprocess, sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import hf_model as h
h.CONFIG=Path(sys.argv[2])
h.EXPECTED_SIZES={'shard1':4,'shard2':4}
h.EXPECTED_SHA256=dict.fromkeys(h.EXPECTED_SIZES,hashlib.sha256(b'new!').hexdigest())
cut=sys.argv[3]
def fake(repo,patterns,local_dir,**kwargs):
    for pattern in patterns:
        p=local_dir/pattern
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_bytes(b'new!')
    return subprocess.CompletedProcess([],0,stdout='ok')
h._run_hf=fake
replace=os.replace
def stop(source,destination):
    replace(source,destination)
    a,b=Path(source),Path(destination)
    if (cut=='backup' and b.parent.name=='previous'
        or cut=='install' and a.parent.name==h.SOURCE_SUBDIR and b.suffix=='.gguf'
        or cut=='commit' and b.name=='publication.json' and '"committed"' in b.read_text()):
        os._exit(47)
os.replace=stop
h.download_current(execute=True,overwrite=True,verify_hashes=True)
"""
        for cut in ('backup','install','commit'):
            with self.subTest(cut=cut):
                target=self.target / cut
                target.mkdir(parents=True)
                config=self.config.read_text(encoding='utf-8').replace(str(self.target),str(target))
                config_path=self.root / f'case-{cut}.psd1'
                config_path.write_text(config,encoding='utf-8')
                names=('qwen-shard-00001-of-00002.gguf','qwen-shard-00002-of-00002.gguf')
                for name in names:
                    (target/name).write_bytes(b'old!')
                child=subprocess.run([sys.executable,'-I','-B','-c',test_driver,
                                      str(ROOT/'tools'/'model_download'),str(config_path),cut],
                                     capture_output=True,text=True,timeout=12)
                self.assertEqual(child.returncode,47,child.stderr)
                self.assertTrue((target/'.hf-qwen4-download'/'publication.json').exists())
                observed = []
                def fake(repo, patterns, local_dir, **kwargs):
                    observed.append([(target/name).read_bytes() for name in names])
                    for item in patterns:
                        path=local_dir/item
                        path.parent.mkdir(parents=True,exist_ok=True)
                        path.write_bytes(b'new!')
                    return subprocess.CompletedProcess([],0,stdout='')
                sizes=dict.fromkeys(('shard1','shard2'),4)
                hashes=dict.fromkeys(sizes,hashlib.sha256(b'new!').hexdigest())
                with patch.object(hf_model,'CONFIG',config_path), patch.object(hf_model,'EXPECTED_SIZES',sizes), \
                     patch.object(hf_model,'EXPECTED_SHA256',hashes), patch.object(hf_model,'_run_hf',side_effect=fake):
                    outcome=hf_model.download_current(execute=True,overwrite=True,verify_hashes=True)
                self.assertEqual(observed,[] if cut=='commit' else [[b'old!',b'old!']])
                self.assertEqual(outcome['publication_recovered'],'committed' if cut=='commit' else 'publishing')
                self.assertEqual([(target/name).read_bytes() for name in names],[b'new!',b'new!'])
                self.assertFalse((target/'.hf-qwen4-download').exists())

    def test_live_kernel_lock_and_abandoned_fetch_fail_closed(self):
        self.target.mkdir(parents=True)
        with hf_model._publication_guard(self.target):
            with self.assertRaises(hf_model.DownloadError):
                hf_model.download_current(execute=True,runner=lambda *a, **k: self.fail('must not fetch'))
        stage=self.target/'.hf-qwen4-download'
        stage.mkdir()
        (stage/'fetching.json').write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(hf_model.DownloadError,'fetching.json'):
            hf_model.download_current(execute=True,runner=lambda *a, **k: self.fail('must not fetch'))

    def test_stale_download_lock_fails_closed(self):
        self.make_managed_venv()
        self.target.mkdir(parents=True)
        lock = self.target / ".hf-qwen4-download.lock"
        lock.write_text("1234", encoding="ascii")
        with self.assertRaises(hf_model.DownloadError):
            hf_model.download_current(execute=True, runner=lambda *a, **k: self.fail("must not run"))

    def test_partial_existing_pair_fails_closed_without_overwrite(self):
        self.make_managed_venv()
        self.target.mkdir(parents=True)
        (self.target / "qwen-shard-00001-of-00002.gguf").write_bytes(b"partial")
        with self.assertRaises(hf_model.DownloadError):
            hf_model.download_current(execute=True, runner=lambda *a, **k: self.fail("must not download"))

    def test_hf_cli_receives_one_include_option_per_pattern(self):
        self.make_managed_venv()
        patterns = ["UD-IQ4_XS/shard-00001.gguf", "UD-IQ4_XS/shard-00002.gguf"]
        calls = []

        def fake(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="dry run ok")

        result = hf_model._run_hf(
            hf_model.REPO_ID, patterns, local_dir=None, dry_run=True,
            max_workers=2, venv=self.venv, runner=fake,
        )
        self.assertEqual(result.returncode, 0)
        command = calls[0]
        include_args = [
            command[index + 1]
            for index, value in enumerate(command[:-1])
            if value == "--include"
        ]
        self.assertEqual(include_args, patterns)
        self.assertEqual(command.count("--include"), len(patterns))
        self.assertEqual(command.count("--max-workers"), 1)
        download_index = command.index("download")
        repo_index = download_index + 1
        self.assertEqual(
            command[repo_index + 1:],
            ["--include", patterns[0], "--include", patterns[1],
             "--max-workers", "2", "--dry-run"],
        )

    def test_custom_download_requires_safe_relative_patterns(self):
        with self.assertRaises(hf_model.DownloadError):
            hf_model._run_hf("owner/repo", ["../secret.gguf"], local_dir=None, dry_run=True,
                             max_workers=2, venv=self.venv)

    def test_custom_download_cli_contract_requires_explicit_mode(self):
        with self.assertRaises(SystemExit):
            hf_model.main(["download-custom", "--repo-id", "owner/repo",
                           "--include", "*.gguf", "--target", str(self.root)])

    def test_status_reports_only_embedded_runtime_project_venv_and_model(self):
        self.make_managed_venv()
        valid_probe = {
            "executable": str(hf_model.venv_python(self.venv)),
            "version": [3, 13, 3],
            "prefix": str(self.venv), "base_prefix": str(self.runtime),
            "base_executable": str(self.runtime / "python.exe"), "home": str(self.runtime),
            "isolated": 1, "no_user_site": 1, "dont_write_bytecode": 1,
            "path": [str(self.runtime / "python313.zip"), str(self.runtime),
                     str(self.venv / "Lib" / "site-packages")],
        }
        with patch.object(hf_model, "_validate_venv_runtime", return_value=valid_probe), \
             patch.object(hf_model, "_python_package_version", return_value="1.0.0"), \
             patch.object(hf_model, "_cli_probe", return_value={"usable": True, "path": str(self.cli_script), "returncode": 0}):
            status = hf_model.inspect_installation()
        self.assertEqual(status["project_venv"]["state"], "ready")
        self.assertEqual(status["project_venv"]["package_version"], "1.0.0")
        self.assertEqual(status["model"]["state"], "missing")
        self.assertIn("embedded_runtime", status)
        self.assertNotIn("system_installation", status)

    def test_uninstall_removes_only_managed_venv_and_keeps_model(self):
        self.make_managed_venv()
        self.target.mkdir(parents=True)
        shard = self.target / "qwen-shard-00001-of-00002.gguf"
        shard.write_bytes(b"model marker")
        result = hf_model.uninstall_venv()
        self.assertEqual(result["status"], "removed")
        self.assertFalse(self.venv.exists())
        self.assertTrue(shard.is_file())
        self.assertTrue((self.runtime / "python.exe").is_file())

    def test_managed_venv_rejects_modified_sitecustomize(self):
        self.make_managed_venv()
        sitecustomize = self.venv / "Lib" / "site-packages" / "sitecustomize.py"
        sitecustomize.write_text("# altered\n", encoding="utf-8")
        with self.assertRaises(hf_model.DownloadError):
            hf_model._assert_managed_venv(self.venv)
        self.assertTrue(self.venv.exists())

    def test_uninstall_refuses_arbitrary_directory(self):
        self.make_managed_venv()
        (self.venv / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
        with self.assertRaises(hf_model.DownloadError):
            hf_model.uninstall_venv()
        self.assertTrue(self.venv.exists())

    def test_managed_venv_rejects_commented_marker_and_duplicate_home(self):
        self.make_managed_venv()
        cfg = self.venv / "pyvenv.cfg"
        original = cfg.read_text(encoding="utf-8")
        for invalid in (original.replace("qwen4-managed"," # qwen4-managed"),
                        original + f"home = {self.runtime}\n"):
            with self.subTest(invalid=invalid):
                cfg.write_text(invalid, encoding="utf-8")
                with self.assertRaises(hf_model.DownloadError):
                    hf_model._assert_managed_venv(self.venv)
                self.assertTrue(self.venv.is_dir())

    def test_uninstall_refuses_venv_that_enables_system_site_packages(self):
        self.make_managed_venv()
        cfg = self.venv / "pyvenv.cfg"
        cfg.write_text(
            f"home = {self.runtime}\\ninclude-system-site-packages = true\\n"
            "version = 3.13.3\\nqwen4-managed = hf-embedded-v1\\n",
            encoding="utf-8",
        )
        with self.assertRaises(hf_model.DownloadError):
            hf_model.uninstall_venv()
        self.assertTrue(self.venv.exists())

    def test_reinstall_restores_previous_venv_if_install_fails(self):
        self.make_managed_venv()
        marker = self.venv / "keep-me.txt"
        marker.write_text("previous installation", encoding="utf-8")
        with patch.object(hf_model, "setup_venv", side_effect=hf_model.DownloadError("pip failed")):
            with self.assertRaises(hf_model.DownloadError):
                hf_model.reinstall_venv()
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.read_text(encoding="utf-8"), "previous installation")
        self.assertFalse(list(self.venv.parent.glob("hf.qwen4-backup-*")))

    def test_reinstall_success_replaces_previous_venv(self):
        self.make_managed_venv()
        marker = self.venv / "old.txt"
        marker.write_text("old", encoding="utf-8")
        def fake_setup(**kwargs):
            self.make_managed_venv()
            return self.cli_script
        with patch.object(hf_model, "setup_venv", side_effect=fake_setup):
            result = hf_model.reinstall_venv()
        self.assertEqual(result["status"], "reinstalled")
        self.assertFalse((self.venv / "old.txt").exists())
        self.assertTrue(hf_model.venv_python(self.venv).is_file())
        self.assertFalse(list(self.venv.parent.glob("hf.qwen4-backup-*")))

    def test_setup_venv_uses_only_embedded_launcher_and_isolated_no_bytecode_flags(self):
        calls = []
        def fake_probe(command, runner=subprocess.run, timeout=30, env=None):
            self.assertEqual(env["PIP_CONFIG_FILE"], os.devnull)
            self.assertNotIn("PIP_TARGET", env)
            self.assertNotIn("PIP_PREFIX", env)
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="ok")
        with patch.dict(os.environ, {"PIP_TARGET": "outside", "PIP_PREFIX": "outside"}), \
             patch.object(hf_model, "create_embedded_venv",
                          side_effect=lambda path, windows: self.make_managed_venv()), \
             patch.object(hf_model, "_validate_venv_runtime", return_value={"isolated": 1}), \
             patch.object(hf_model, "_ensure_pip"), \
             patch.object(hf_model, "_run_probe", side_effect=fake_probe), \
             patch.object(hf_model, "_python_package_version", return_value="1.0.0"), \
             patch.object(hf_model, "_cli_probe", return_value={"usable": True, "path": str(self.cli_script)}):
            result = hf_model.setup_venv(windows=True)
        self.assertEqual(result, self.cli_script)
        self.assertEqual(len(calls), 1)
        self.assertEqual(Path(calls[0][0]), hf_model.venv_python(self.venv))
        self.assertEqual(calls[0][1:5], ["-I", "-B", "-m", "pip"])

    def test_download_never_uses_system_cli_or_system_python(self):
        self.make_managed_venv()
        calls = []
        def fake(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="dry run ok")
        result = hf_model.download_current(execute=False, runner=fake)
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(Path(calls[0][0]), hf_model.venv_python(self.venv))
        self.assertEqual(calls[0][1:3], ["-I", "-B"])
        self.assertEqual(Path(calls[0][3]), self.cli_script)
        self.assertFalse(any("system" in str(arg).lower() for arg in calls[0]))


if __name__ == "__main__":
    unittest.main()
