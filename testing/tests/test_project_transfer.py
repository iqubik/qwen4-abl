from __future__ import annotations

import json
import io
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import capture_worktree_diff as worktree_diff
from capture_worktree_diff import capture_diff
from package_source_zip import create_source_zip
from package_evidence import create_evidence_zip
from v3_final import bundle_final
from transfer_common import verify_zip


class ProjectTransferTest(unittest.TestCase):
    def test_diff_overwrite_prompt_retries_and_eof_preserves_archive(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            output = root / "diff.zip"
            output.write_bytes(b"existing archive")
            args = ["--root", str(root), "--output", str(output)]
            for last_answer in ("n", EOFError(), KeyboardInterrupt()):
                with self.subTest(last_answer=type(last_answer).__name__):
                    with patch("builtins.input", side_effect=["maybe", last_answer]) as ask, patch.object(
                        worktree_diff, "capture_diff"
                    ) as capture:
                        self.assertEqual(worktree_diff.main(args), 0)
                    self.assertEqual(ask.call_count, 2)
                    capture.assert_not_called()
                    self.assertEqual(output.read_bytes(), b"existing archive")

    def test_evidence_publish_refuses_a_competing_archive(self):
        import package_evidence
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root/"run"
            source.mkdir()
            (source/"result.json").write_text("{}", encoding="utf-8")
            output = root/"evidence.zip"
            real = package_evidence.verify_zip
            def race(*args, **kwargs):
                real(*args, **kwargs)
                output.write_bytes(b"other writer")
            with patch.object(package_evidence, "verify_zip", side_effect=race):
                with self.assertRaises(FileExistsError):
                    create_evidence_zip(source, output, root)
            self.assertEqual(output.read_bytes(), b"other writer")

    def test_evidence_excludes_git_metadata_and_refuses_empty_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); source=root/'run'; source.mkdir()
            (source/'child').mkdir()
            (source/'child'/'.git').write_text('local fixture pointer',encoding='utf-8')
            (source/'.git').mkdir()
            (source/'.git'/'config').write_text('local fixture metadata',encoding='utf-8')
            (source/'result.json').touch()
            output=root/'proof.zip'
            with self.assertRaisesRegex(ValueError,'no non-empty evidence'):
                create_evidence_zip(source,output,root)
            self.assertFalse(output.exists())
            (source/'result.json').write_text('{}',encoding='utf-8')
            create_evidence_zip(source,output,root)
            with zipfile.ZipFile(output) as ar:
                self.assertEqual(ar.namelist(),['result.json','EVIDENCE_MANIFEST.json'])

    def test_evidence_does_not_publish_when_directory_walk_fails(self):
        import package_evidence
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "run"
            source.mkdir()
            (source / "result.json").write_text("{}", encoding="utf-8")
            output = root / "evidence.zip"
            def failing_walk(path, *, onerror, followlinks):
                yield (path, [], ["result.json"])
                onerror(PermissionError("fixture denies reading next directory"))
            with patch.object(package_evidence.os, "walk", side_effect=failing_walk):
                with self.assertRaises(PermissionError):
                    create_evidence_zip(source, output, root)
            self.assertFalse(output.exists())

    def test_evidence_bundle_excludes_secret_paths_and_refuses_token_content(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "run"
            (source / "secrets").mkdir(parents=True)
            (source / "report.md").write_text("safe result\n", encoding="utf-8")
            (source / "secrets" / "token.txt").write_text("ignored secret path", encoding="utf-8")
            fake = "Bearer " + ("nested-fake-token-" + "x" * 32)
            (source / "opencode.json.pre-acceptance.bak").write_text(fake, encoding="utf-8")
            nested_bytes = io.BytesIO()
            with zipfile.ZipFile(nested_bytes, "w") as nested:
                nested.writestr("inner.txt", fake)
            (source / "nested.zip").write_bytes(nested_bytes.getvalue())
            output = root / "safe-results.zip"
            result = create_evidence_zip(source, output, root)
            self.assertEqual(result["files"], 1)
            with zipfile.ZipFile(output) as archive:
                self.assertEqual(set(archive.namelist()), {"report.md", "EVIDENCE_MANIFEST.json"})

            forged = root / "forged-nested.zip"
            with zipfile.ZipFile(forged, "w") as archive:
                archive.writestr("nested.data", nested_bytes.getvalue())
            with self.assertRaisesRegex(ValueError, "Nested archive"):
                verify_zip(forged, ["nested.data"], allow_run_files=True)

            utf16_source = root / "utf16-run"
            utf16_source.mkdir()
            utf16_source.joinpath("report.txt").write_bytes(("Authorization: " + fake).encode("utf-16"))
            with self.assertRaisesRegex(ValueError, "Secret-like credential content"):
                create_evidence_zip(utf16_source, root / "utf16-unsafe.zip", root)
            self.assertFalse((root / "utf16-unsafe.zip").exists())

            source2 = root / "unsafe-run"
            source2.mkdir()
            source2.joinpath("stdout.log").write_text("Authorization: Bearer " + ("b" * 32), encoding="ascii")
            with self.assertRaisesRegex(ValueError, "Secret-like credential content"):
                create_evidence_zip(source2, root / "unsafe.zip", root)
            self.assertFalse((root / "unsafe.zip").exists())

    def test_v3_final_bundle_excludes_secret_paths_and_checks_content(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "run"
            (root / "secrets").mkdir(parents=True)
            (root / "report.md").write_text("finished evidence\n", encoding="utf-8")
            (root / "secrets" / "token.txt").write_text("local only", encoding="ascii")
            output = Path(temp) / "run.zip"
            bundle_final(root, output)
            with zipfile.ZipFile(output) as archive:
                self.assertEqual(archive.namelist(), ["run/report.md"])

            root.joinpath("report.md").write_text("Bearer " + ("C" * 32), encoding="ascii")
            with self.assertRaisesRegex(ValueError, "Secret-like credential content"):
                bundle_final(root, Path(temp) / "unsafe.zip")

    def test_final_bundle_refuses_incomplete_file_walk_and_concurrent_output(self):
        import transfer_common
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp)
            source = parent / "run"
            source.mkdir()
            (source / "report.md").write_text("finished evidence", encoding="utf-8")
            output = parent / "result.zip"

            def incomplete(root):
                yield root / "report.md", "report.md"
                raise PermissionError("fixture cannot read nested evidence")
            with patch.object(transfer_common, "_walk_run_files", side_effect=incomplete):
                with self.assertRaises(PermissionError):
                    bundle_final(source, output)
            self.assertFalse(output.exists())

            real = transfer_common.verify_zip
            def race(*args, **kwargs):
                real(*args, **kwargs)
                output.write_bytes(b"other writer")
            with patch.object(transfer_common, "verify_zip", side_effect=race):
                with self.assertRaises(FileExistsError):
                    bundle_final(source, output)
            self.assertEqual(output.read_bytes(), b"other writer")

    def test_finished_final_bundle_demands_screen_and_selected_confirmation(self):
        from lab import verify_final_bundle_evidence
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder/"final-report.json").write_text(
                json.dumps({"screen": {"next_candidate": {"role": "candidate"}}}), encoding="utf-8")
            plan = {"cases": [{"id": "base"}]}
            result = {"case": {"id": "base"}, "status": "PASS"}
            with patch("lab.audit_final") as audit:
                verify_final_bundle_evidence(folder, {"status": "FINISHED"})
                audit.assert_called_once_with(folder)
            with patch("lab.audit_final", side_effect=ValueError("incomplete evidence")):
                with self.assertRaisesRegex(ValueError, "incomplete evidence"):
                    verify_final_bundle_evidence(folder, {"status": "FINISHED"})
            with patch("lab.read_run", return_value=(plan, {}, {}, [])):
                with self.assertRaisesRegex(ValueError, "incomplete evidence"):
                    verify_final_bundle_evidence(folder, {"status":"STOPPED","phase":"confirm"})


    def test_source_export_refuses_credential_values_in_safe_named_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "README.md").write_text("Authorization: Bearer " + ("A" * 32), encoding="utf-8")
            output = root / "source_test.zip"
            with self.assertRaisesRegex(ValueError, "Secret-like credential content"):
                create_source_zip(root, output)
            self.assertFalse(output.exists())

    def test_source_export_checks_known_secret_files_without_printing_values(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "data" / "secrets").mkdir(parents=True)
            secret = "third-party-token-value-" + ("x" * 20)
            (root / "data" / "secrets" / "external.txt").write_text(secret, encoding="ascii")
            (root / "README.md").write_text("diagnostic=" + secret, encoding="ascii")
            with self.assertRaisesRegex(ValueError, "Secret-like credential content") as caught:
                create_source_zip(root, root / "source_test.zip")
            self.assertNotIn(secret, str(caught.exception))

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
            (root / "python313-runtime.zip").write_bytes(b"EMBEDDED RUNTIME HANDOFF - MUST NOT EXPORT")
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


    def test_project_tmp_is_ignored_from_exports(self):
        from transfer_common import is_excluded_directory, is_generated_path, tree_inventory_lines
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "README.md").write_text("source", encoding="utf-8")
            (root / "tmp" / "testgate" / "run-1").mkdir(parents=True)
            (root / "tmp" / "testgate" / "run-1" / "testgate.log").write_text("test output", encoding="utf-8")
            (root / "tmp" / "runtime").mkdir(parents=True)
            (root / "tmp" / "runtime" / "private.tmp").write_text("temporary", encoding="utf-8")
            (root / "tmp" / "AGENTS.md").write_text("maintainer guidance", encoding="utf-8")
            self.assertTrue(is_generated_path("tmp/testgate/run-1/testgate.log"))
            self.assertTrue(is_generated_path("tmp/AGENTS.md"))
            self.assertTrue(is_excluded_directory("tmp"))
            self.assertTrue(is_excluded_directory("tmp/testgate"))
            tree = "".join(tree_inventory_lines(root))
            self.assertNotIn("AGENTS.md", tree)
            self.assertNotIn("testgate.log", tree)
            self.assertNotIn("private.tmp", tree)
            output = root / "source_test.zip"
            create_source_zip(root, output)
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                self.assertNotIn("tmp/AGENTS.md", names)
                self.assertNotIn("tmp/testgate/run-1/testgate.log", names)

    def test_python313_handoff_archive_is_not_in_source_or_tree_inventory(self):
        from transfer_common import is_generated_path, tree_inventory_lines
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "README.md").write_text("source", encoding="utf-8")
            (root / "python313-runtime.zip").write_bytes(b"runtime payload")
            tree = "".join(tree_inventory_lines(root))
            self.assertTrue(is_generated_path("python313-runtime.zip"))
            self.assertNotIn("python313-runtime.zip", tree)
            output = root / "source_test.zip"
            create_source_zip(root, output)
            with zipfile.ZipFile(output) as archive:
                self.assertNotIn("python313-runtime.zip", archive.namelist())
                self.assertNotIn("python313-runtime.zip", archive.read("SOURCE_TREE_INDEX.txt").decode("utf-8"))

    def test_source_export_excludes_embedded_runtime_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "qwen4-abl"
            runtime = root / "core" / "python313"
            (runtime / "Lib" / "site-packages" / "sample_pkg").mkdir(parents=True)
            (runtime / "python313._pth").write_text("python313.zip\n", encoding="utf-8")
            (runtime / "README_RUNTIME.md").write_text("runtime docs", encoding="utf-8")
            (runtime / "python.cat").write_bytes(b"catalog")
            (runtime / "python.exe").write_bytes(b"embedded exe")
            (runtime / "python313.dll").write_bytes(b"embedded dll")
            (runtime / "python313.zip").write_bytes(b"embedded stdlib")
            (runtime / "_ssl.pyd").write_bytes(b"embedded extension")
            (runtime / "unexpected.whl").write_bytes(b"not runtime payload")
            (runtime / "model.gguf").write_bytes(b"not a runtime component")
            (runtime / "Lib" / "site-packages" / "sample_pkg" / "__init__.py").write_text("VALUE=1\\n", encoding="utf-8")
            (root / ".venv" / "hf" / "Lib" / "site-packages").mkdir(parents=True)
            (root / ".venv" / "hf" / "Lib" / "site-packages" / "huggingface_hub.py").write_text("private env", encoding="utf-8")
            (root / "other").mkdir()
            (root / "other" / "python.exe").write_bytes(b"not runtime")
            (root / "README.md").write_text("docs", encoding="utf-8")

            output = root / "source_test.zip"
            create_source_zip(root, output)
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                tree = archive.read("SOURCE_TREE_INDEX.txt").decode("utf-8")
            self.assertEqual({name for name in names if name.startswith("core/python313/")},
                             {"core/python313/python313._pth", "core/python313/README_RUNTIME.md"})
            self.assertIn('DIR\t"core/python313/Lib"\t[runtime contents omitted]', tree)
            self.assertNotIn("sample_pkg", tree)
            self.assertNotIn("huggingface_hub.py", tree)
            self.assertNotIn("core/python313/unexpected.whl", names)
            self.assertNotIn("core/python313/model.gguf", names)
            self.assertNotIn(".venv/hf/Lib/site-packages/huggingface_hub.py", names)
            self.assertNotIn("other/python.exe", names)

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
            (root / "python313-runtime.zip").write_bytes(b"EMBEDDED RUNTIME HANDOFF - MUST NOT EXPORT")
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
                for forbidden in (b"DO NOT EXPORT", b"PRIVATE LOG BODY", b"previous.zip", b"latest-log.txt", b"python313-runtime.zip", b"EMBEDDED RUNTIME HANDOFF"):
                    self.assertNotIn(forbidden, patch)
                status = archive.read("status.txt").decode("utf-8")
                self.assertIn("tracked.txt", status)
                self.assertIn("new source.py", status)
                self.assertNotIn("latest-log.txt", status)
                self.assertNotIn("previous.zip", status)
                self.assertNotIn("python313-runtime.zip", status)
                tree = archive.read("WORKTREE_TREE.md").decode("utf-8")
                self.assertIn('"data/logs"', tree)
                self.assertNotIn("private.log", tree)
                self.assertNotIn("latest-log.txt", tree)
                self.assertNotIn("python313-runtime.zip", tree)

    def test_diff_uses_one_path_policy_for_tracked_patch_and_status(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.PIPE)
            git("init", "-q")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Transfer Test")
            for name in (".env.local", "local.key", "generated.cfg.bak", "tracked.txt"):
                (root / name).write_text("initial", encoding="utf-8")
            git("add", "-f", ".")
            git("commit", "-qm", "baseline")
            for name in (".env.local", "local.key", "generated.cfg.bak", "tracked.txt"):
                (root / name).write_text("changed", encoding="utf-8")
            output = root / "diff.zip"
            capture_diff(root, output)
            with zipfile.ZipFile(output) as archive:
                for member in ("diff.patch", "status.txt", "stat.txt", "WORKTREE_TREE.md"):
                    data = archive.read(member)
                    self.assertIn(b"tracked.txt", data, member)
                    for name in (b".env.local", b"local.key", b"generated.cfg.bak"):
                        self.assertNotIn(name, data, member)

    def test_review_paths_reject_mixed_file_directory_transition_and_dedupe_allowed(self):
        from capture_worktree_diff import tracked_review_paths, DiffCaptureError
        safe=b'report\0report/item.txt\0unrelated.txt\0'
        with patch.object(worktree_diff,'run_git',return_value=subprocess.CompletedProcess([],0,safe)):
            self.assertEqual(tracked_review_paths(Path('.'),'head'),['report','unrelated.txt'])
        mixed=b'report\0report/item.txt\0report/generated.log\0'
        with patch.object(worktree_diff,'run_git',return_value=subprocess.CompletedProcess([],0,mixed)):
            with self.assertRaisesRegex(DiffCaptureError,'crosses the review export filter'):
                tracked_review_paths(Path('.'),'head')

    def test_project_export_applies_with_user_diff_context_and_git_index_override(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def git(*args,cwd=root):
                return subprocess.check_output(["git", *args], cwd=cwd, stderr=subprocess.PIPE)
            git("init","-q")
            git("config","user.email","test@example.invalid")
            git("config","user.name","Transfer Test")
            path=root/"data.txt"
            path.write_bytes(b"before\nafter\n")
            git("add","data.txt")
            git("commit","-qm","base")
            git("config","diff.context","0")
            git("config","core.autocrlf","false")
            alternative=root/"external.index"
            alternative.write_bytes((root/".git"/"index").read_bytes())
            with patch.dict(os.environ, {"GIT_INDEX_FILE":str(alternative)}):
                git("update-index","--assume-unchanged","data.txt")
                path.write_bytes(b"before\ninserted\nafter\n")
                with patch.dict(os.environ, {"GIT_DIFF_OPTS":"--unified=0"}):
                    capture_diff(root,root/"diff.zip")
            same_base=root/"application"
            git("worktree","add","--detach",str(same_base),"HEAD")
            patch_file=root/"verified.patch"
            with zipfile.ZipFile(root/"diff.zip") as archive:
                patch_file.write_bytes(archive.read("diff.patch"))
            git("apply","--index","--check",str(patch_file),cwd=same_base)
            git("apply","--index",str(patch_file),cwd=same_base)
            self.assertEqual((same_base/"data.txt").read_bytes(),path.read_bytes())

    def test_project_export_normalizes_git_patch_and_omits_worktree_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.PIPE)
            git("init", "-q")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Transfer Test")
            (root/"kept.txt").write_text("baseline", encoding="utf-8")
            git("add", "kept.txt")
            git("commit", "-qm", "base")
            git("config", "color.ui", "always")
            git("config", "diff.noprefix", "true")
            (root/"kept.txt").write_text("updated", encoding="utf-8")
            (root/"new_source.py").write_text("print(1)", encoding="utf-8")
            archive = root/"diff.zip"
            with patch.dict(os.environ, {'GIT_LITERAL_PATHSPECS': '1'}):
                capture_diff(root, archive)
            patch_path = root/"test.patch"
            with zipfile.ZipFile(archive) as ar:
                data = ar.read("diff.patch")
                self.assertNotIn(b"\x1b", data)
                patch_path.write_bytes(data)
            self.assertIn(b"kept.txt", git("apply", "--numstat", str(patch_path)))
            linked = root/"fixture"
            linked.mkdir()
            (linked/".git").write_text("gitdir: fixture", encoding="utf-8")
            (linked/"main.py").write_text("print(1)", encoding="utf-8")
            backend = linked/"backends"/"upstream"
            backend.mkdir(parents=True)
            (backend/"BUILD_INFO.txt").write_text("generated", encoding="utf-8")
            output = root/"source.zip"
            create_source_zip(linked, output)
            with zipfile.ZipFile(output) as ar:
                self.assertIn("main.py", ar.namelist())
                self.assertFalse(any(name == ".git" or name.startswith("backends/upstream") for name in ar.namelist()))

    def test_diff_rejects_moved_head_without_replacing_previous_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.PIPE)
            git("init", "-q")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Transfer Test")
            git("commit", "--allow-empty", "-qm", "baseline")
            output = root / "diff.zip"
            output.write_bytes(b"previous")
            real = worktree_diff.verify_zip
            def change_head(*args, **kwargs):
                real(*args, **kwargs)
                git("commit", "--allow-empty", "-qm", "second")
            with patch.object(worktree_diff, "verify_zip", side_effect=change_head):
                with self.assertRaisesRegex(worktree_diff.DiffCaptureError, "HEAD or branch changed"):
                    capture_diff(root, output)
            self.assertEqual(output.read_bytes(), b"previous")

    def test_diff_does_not_publish_when_verified_archive_outlives_worktree_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            def git(*args):
                return subprocess.check_output(["git",*args],cwd=root,stderr=subprocess.PIPE)
            git("init","-q")
            git("config","user.email","test@example.invalid")
            git("config","user.name","Transfer Test")
            tracked=root/"tracked.py"; tracked.write_text("before",encoding="utf-8")
            git("add",tracked.name); git("commit","-qm","baseline")
            tracked.write_text("edit",encoding="utf-8")
            output=root/"diff.zip"; output.write_bytes(b"prior archive")
            real=worktree_diff.verify_zip
            def race(*args,**kwargs):
                real(*args,**kwargs)
                tracked.write_text("later edit",encoding="utf-8")
            with patch.object(worktree_diff,"verify_zip",side_effect=race), self.assertRaisesRegex(
                    worktree_diff.DiffCaptureError,"worktree changed during capture"):
                capture_diff(root,output)
            self.assertEqual(output.read_bytes(),b"prior archive")

    def test_diff_excludes_project_temp_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def git(*args: str) -> None:
                subprocess.run(["git", *args], cwd=root, check=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            (root / "README.md").write_text("readme\n", encoding="utf-8")
            (root / "tmp").mkdir()
            (root / "tmp" / "AGENTS.md").write_text("guidance before\n", encoding="utf-8")
            (root / "tmp" / "testgate").mkdir()
            (root / "tmp" / "testgate" / "old.log").write_text("old log\n", encoding="utf-8")
            git("init", "-q")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Transfer Test")
            git("add", "README.md", "tmp/AGENTS.md")
            git("add", "-f", "tmp/testgate/old.log")
            git("commit", "-qm", "baseline")
            (root / "tmp" / "AGENTS.md").write_text("guidance after\n", encoding="utf-8")
            (root / "tmp" / "testgate" / "old.log").write_text("changed log\n", encoding="utf-8")
            (root / "tmp" / "testgate" / "new.log").write_text("new log\n", encoding="utf-8")
            output = root / "diff.zip"
            capture_diff(root, output)
            with zipfile.ZipFile(output) as archive:
                patch = archive.read("diff.patch")
                status = archive.read("status.txt").decode("utf-8")
                tree = archive.read("WORKTREE_TREE.md").decode("utf-8")
            self.assertNotIn(b"tmp/AGENTS.md", patch)
            self.assertNotIn(b"old log", patch)
            self.assertNotIn(b"changed log", patch)
            self.assertNotIn(b"new log", patch)
            self.assertNotIn("tmp/AGENTS.md", status)
            self.assertNotIn("testgate/old.log", status)
            self.assertNotIn("old.log", tree)

    def test_diff_excludes_tracked_staged_and_untracked_embedded_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def git(*args: str) -> None:
                subprocess.run(["git", *args], cwd=root, check=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            def put(name: str, data: bytes) -> None:
                p = root / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)

            git("init", "-q")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Transfer Test")
            put("core/python313/python313._pth", b"old config\n")
            put("core/python313/README_RUNTIME.md", b"old docs\n")
            payloads = ["core/python313/python.exe", "core/python313/python313.dll",
                        "core/python313/python313.zip", "core/python313/_ssl.pyd",
                        "core/python313/python.cat", "core/python313/Lib/site-packages/pkg/tracked.py",
                        ".venv/hf/Lib/site-packages/pkg/tracked.py"]
            for name in payloads:
                put(name, b"VENDOR_OLD_MARKER\n")
            git("add", "-f", ".")
            git("commit", "-qm", "baseline")
            for name in payloads:
                put(name, b"VENDOR_NEW_MARKER\n")
            git("add", "-f", "core/python313/python.exe", ".venv/hf/Lib/site-packages/pkg/tracked.py")
            (root / "core/python313/_ssl.pyd").unlink()
            put("core/python313/Lib/site-packages/pkg/new.py", b"VENDOR_UNTRACKED_MARKER\n")
            put("core/python313/new_extension.pyd", b"VENDOR_UNTRACKED_MARKER\n")
            put(".venv/hf/Lib/site-packages/pkg/new.py", b"VENDOR_UNTRACKED_MARKER\n")
            put("core/python313/python313._pth", b"new config\n")
            git("add", "core/python313/python313._pth")
            put("core/python313/README_RUNTIME.md", b"new docs\n")
            put("new_source.py", b"print('new')\n")
            output = root / "diff.zip"
            result = capture_diff(root, output)
            self.assertEqual(result["changed_records"], 3)
            self.assertEqual(result["untracked_patched"], 1)
            with zipfile.ZipFile(output) as archive:
                patch = archive.read("diff.patch")
                self.assertIn(b"+new config", patch)
                self.assertIn(b"+new docs", patch)
                self.assertIn(b"new_source.py", patch)
                for member in ("diff.patch", "status.txt", "status.json", "stat.txt", "diff-check.txt", "untracked-paths.txt"):
                    data = archive.read(member)
                    self.assertNotIn(b"VENDOR_", data, member)
                    for name in payloads:
                        self.assertNotIn(name.encode(), data, member)
                    self.assertNotIn(b"new_extension.pyd", data, member)
                    self.assertNotIn(b"site-packages", data, member)
                tree = archive.read("WORKTREE_TREE.md").decode("utf-8")
                self.assertIn('"core/python313/Lib"', tree)
                self.assertNotIn("pkg/tracked.py", tree)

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
        self.assertIn("Id='testgate'", menu)
        self.assertIn("'TestGate' { Invoke-TestGateEntry", menu)
        root = Path(__file__).resolve().parents[2]
        gate = (root / "testgate.bat").read_text(encoding="utf-8-sig")
        self.assertIn('set "QWEN_PY=%~dp0core\\python313\\python.exe"', gate)
        self.assertIn('set "QWEN_BOOT_TEMP=%~dp0tmp\\testgate\\bootstrap"', gate)
        self.assertIn('set "TEMP=%QWEN_BOOT_TEMP%"', gate)
        self.assertIn('"%QWEN_PY%" -B testing\\testgate.py', gate)
        self.assertNotIn('testing\\run_tests.py', gate)
        runner = (root / "testing" / "testgate.py").read_text(encoding="utf-8")
        self.assertIn("sys.version_info[:3] != (3, 13, 3)", runner)
        self.assertIn("python-tests.log", runner)
        self.assertIn("powershell-selftest.log", runner)
        self.assertIn("[TESTGATE LOG]", runner)


if __name__ == "__main__":
    unittest.main()
