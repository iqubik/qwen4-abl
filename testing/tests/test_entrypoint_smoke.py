from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def registered_python_entrypoints():
    menu = (ROOT / "management" / "qwen4-menu.ps1").read_text(encoding="utf-8-sig")
    registered = re.findall(r"File\s*=\s*'([^']+\.py)'", menu, flags=re.IGNORECASE)
    # verify_opencode.py is launched by the OpenCode workflow but is not a
    # separate menu item, so it must be covered as well.
    registered.append("integrations/opencode/verify_opencode.py")
    registered.append("tools/project_transfer/package_evidence.py")
    registered.append("core/startup_check.py")
    return tuple(dict.fromkeys((path, ("--help",)) for path in registered))


ENTRYPOINTS = registered_python_entrypoints()


class EntrypointSmokeTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows BAT entrypoint")
    def test_menu_bat_lists_fixed_ids_and_fails_for_empty_package(self):
        with tempfile.TemporaryDirectory(prefix="qwen menu [fixture]-") as temp:
            root = Path(temp)
            for relative in (
                "qwen4-menu.bat", "management/qwen4-menu.ps1", "core/common.ps1",
                "core/server_profile.ps1", "core/child_process.ps1", "core/lifecycle.ps1",
                "core/console.ps1",
            ):
                source = ROOT / relative
                if source.is_file():
                    dst = root / relative
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, dst)

            def menu(*flags):
                return subprocess.run(
                    ["cmd.exe", "/d", "/c", "qwen4-menu.bat", *flags],
                    cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
                    text=True, encoding="utf-8", errors="replace", timeout=12, check=False,
                )

            failed = menu("-ListOnly")
            self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
            self.assertIn("не найдено", failed.stdout.lower())
            stop = root / "management/server/stop-qwen4-abliterated.ps1"
            stop.parent.mkdir()
            stop.write_text("throw 'inventory-only fixture must not run'", encoding="utf-8-sig")
            good = menu("-ListOnly")
            self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
            self.assertRegex(good.stdout, r"stop\s+management/server/stop-qwen4-abliterated\.ps1 \[ 2\]")
            self.assertNotRegex(good.stdout, r"stop\s+management/server/stop-qwen4-abliterated\.ps1 \[ 1\]")

    def test_registered_python_entrypoints_start_and_parse_help(self):
        self.assertGreaterEqual(
            len(ENTRYPOINTS), 9,
            "smoke test must cover all menu Python entrypoints plus OpenCode verify",
        )
        env = os.environ.copy()
        project_temp = Path(env.get("QWEN_PROJECT_TEMP", ROOT / "tmp" / "entrypoint-smoke")).resolve()
        if not project_temp.is_relative_to((ROOT / "tmp").resolve()):
            self.fail(f"test environment points outside repository tmp/: {project_temp}")
        project_temp.mkdir(parents=True, exist_ok=True)
        for name in ("TEMP", "TMP", "TMPDIR"):
            env[name] = str(project_temp)
        env["QWEN_PROJECT_TEMP"] = str(project_temp)
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        failures = []
        for relative, arguments in ENTRYPOINTS:
            script = ROOT / relative
            with self.subTest(entrypoint=relative):
                self.assertTrue(script.is_file(), f"missing entrypoint: {relative}")
                try:
                    result = subprocess.run(
                        [sys.executable, "-B", str(script), *arguments],
                        cwd=ROOT, env=env, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                        errors="replace", timeout=20, check=False,
                    )
                except subprocess.TimeoutExpired as exc:
                    failures.append(f"{relative}: timed out after 20s; output={exc.stdout!r}")
                    continue
                if result.returncode != 0:
                    failures.append(f"{relative}: exit={result.returncode}; output={result.stdout[-3000:]}")
        self.assertFalse(failures, "Python entrypoint smoke failures:\n" + "\n".join(failures))

    def test_project_transfer_cli_commands_create_valid_archives(self):
        with tempfile.TemporaryDirectory(prefix="qwen-transfer-cli-") as temp:
            temp_root = Path(temp)
            source_root = temp_root / "source-repo"
            source_root.mkdir()
            (source_root / "README.md").write_text("CLI source smoke\n", encoding="utf-8")
            source_zip = source_root / "source_cli.zip"
            source_script = ROOT / "tools" / "project_transfer" / "package_source_zip.py"
            source_result = subprocess.run(
                [sys.executable, "-B", str(source_script), "--root", str(source_root), "--output", str(source_zip)],
                cwd=ROOT, env=os.environ.copy(), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", timeout=30, check=False,
            )
            self.assertEqual(source_result.returncode, 0, source_result.stdout)
            with zipfile.ZipFile(source_zip) as archive:
                self.assertIsNone(archive.testzip())
                self.assertIn("README.md", archive.namelist())

            git = shutil.which("git")
            self.assertIsNotNone(git, "Git is required by the registered diff maker; install Git or repair PATH")
            diff_root = temp_root / "diff-repo"
            diff_root.mkdir()

            def git_run(*args):
                result = subprocess.run(
                    [git, *args], cwd=diff_root, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                    errors="replace", check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout)

            git_run("init", "-q")
            git_run("config", "user.email", "test@example.invalid")
            git_run("config", "user.name", "Qwen4 TestGate")
            (diff_root / "tracked.txt").write_text("before\n", encoding="utf-8")
            git_run("add", "tracked.txt")
            git_run("commit", "-qm", "test baseline")
            (diff_root / "tracked.txt").write_text("after\n", encoding="utf-8")
            (diff_root / "new.py").write_text("print('new')\n", encoding="utf-8")
            diff_zip = diff_root / "diff.zip"
            diff_script = ROOT / "tools" / "project_transfer" / "capture_worktree_diff.py"
            diff_result = subprocess.run(
                [sys.executable, "-B", str(diff_script), "--root", str(diff_root),
                 "--output", str(diff_zip), "--yes"],
                cwd=ROOT, env=os.environ.copy(), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", timeout=30, check=False,
            )
            self.assertEqual(diff_result.returncode, 0, diff_result.stdout)
            with zipfile.ZipFile(diff_zip) as archive:
                self.assertIsNone(archive.testzip())
                patch_text = archive.read("diff.patch").decode("utf-8", errors="replace")
                self.assertIn("tracked.txt", patch_text)
                self.assertIn("new.py", patch_text)

    def test_dev1_make_host_cli_creates_host_template(self):
        with tempfile.TemporaryDirectory(prefix="qwen-host-cli-") as temp:
            output = Path(temp) / "host.json"
            script = ROOT / "lab" / "dev1" / "lab.py"
            env = os.environ.copy()
            env["USERPROFILE"] = r"C:\Users\qwen4-test"
            result = subprocess.run(
                [sys.executable, "-B", str(script), "make-host", "--out", str(output)],
                cwd=ROOT, env=env, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", timeout=20, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            data = json.loads(output.read_text(encoding="utf-8"))
            self.assertTrue(data["server"])
            self.assertTrue(data["shard1"].endswith("00001-of-00002.gguf"))
            self.assertTrue(data["shard2"].endswith("00002-of-00002.gguf"))
            self.assertNotIn("%USERPROFILE%", data["server"])

    def test_embedded_pth_exposes_all_first_party_import_directories(self):
        pth = (ROOT / "core" / "python313" / "python313._pth").read_text(encoding="utf-8-sig")
        entries = {
            line.strip().replace("/", "\\").casefold()
            for line in pth.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        required = {
            r"..\..\lab\dev1",
            r"..\..\optimization",
            r"..\..\integrations\opencode",
            r"..\..\testing",
            r"..\..\testing\harness",
            r"..\..\tools\model_download",
            r"..\..\tools\project_transfer",
        }
        missing = required - entries
        self.assertFalse(missing, f"python313._pth is missing project import paths: {sorted(missing)}")

        menu = (ROOT / "management" / "qwen4-menu.ps1").read_text(encoding="utf-8-sig")
        registered = re.findall(r"File\s*=\s*'([^']+\.py)'", menu, flags=re.IGNORECASE)
        registered.append("integrations/opencode/verify_opencode.py")
        for script in registered:
            parent = Path(script).parent.as_posix().replace("/", "\\")
            expected = ("..\\..\\" + parent).casefold()
            self.assertIn(expected, entries, f"menu entrypoint directory missing from python313._pth: {script}")

        for relative in (
            "lab/dev1", "optimization", "integrations/opencode", "testing",
            "testing/harness", "tools/model_download", "tools/project_transfer",
        ):
            self.assertTrue((ROOT / relative).is_dir(), relative)


if __name__ == "__main__":
    unittest.main()
