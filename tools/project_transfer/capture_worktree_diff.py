#!/usr/bin/env python3
"""Capture tracked, staged, unstaged and untracked Qwen4 repository changes."""
from __future__ import annotations
from core.qwen_console import print_console

import argparse
import hashlib
import json
import os
import subprocess
import sys
import uuid
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

from transfer_common import (
    EMBEDDED_RUNTIME_REVIEW_FILES,
    SOURCE_ARTIFACT_SUFFIXES,
    is_embedded_python_payload,
    is_environment_path,
    is_generated_path,
    is_runtime_data_path,
    is_secret_path,
    known_secret_values,
    sha256_file,
    tree_inventory_lines,
    verify_zip,
)


class DiffCaptureError(RuntimeError):
    pass


def run_git(root: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    command = ["git", "-c", "core.quotepath=false", *args]
    result = subprocess.run(command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise DiffCaptureError(f"Git command failed ({result.returncode}): {' '.join(command)}\n{detail}")
    return result


def decode_path(raw: bytes) -> str:
    return os.fsdecode(raw).replace("\\", "/")


def excluded_path(value: str) -> bool:
    rel = PurePosixPath(value)
    parts = [part.casefold() for part in rel.parts]
    if not parts:
        return True
    if (is_secret_path(rel) or is_runtime_data_path(rel) or is_generated_path(rel)
            or is_embedded_python_payload(rel) or is_environment_path(rel)):
        return True
    if any(part in {".git", "__pycache__", ".venv", "venv", "node_modules"} for part in parts):
        return True
    if rel.suffix.casefold() in SOURCE_ARTIFACT_SUFFIXES | {".pyc", ".tmp"}:
        return True
    return False


def parse_status_z(raw: bytes) -> list[dict[str, str]]:
    tokens = raw.split(b"\0")
    rows: list[dict[str, str]] = []
    index = 0
    while index < len(tokens):
        record = tokens[index]
        index += 1
        if not record:
            continue
        if len(record) < 4 or record[2:3] != b" ":
            # Preserve a malformed record as a warning rather than guessing a path.
            rows.append({"status": "??", "path": "<unparsed-status-record>"})
            continue
        status = record[:2].decode("ascii", errors="replace")
        path = decode_path(record[3:])
        row = {"status": status, "path": path}
        if "R" in status or "C" in status:
            if index < len(tokens) and tokens[index]:
                row["original_path"] = decode_path(tokens[index])
                index += 1
        if not excluded_path(path) and not (row.get("original_path") and excluded_path(row["original_path"])):
            rows.append(row)
    return rows


def git_diff_pathspecs() -> list[str]:
    # Runtime output and secrets must never enter a review patch, even if force-added.
    return [
        ".",
        ":(exclude,icase,glob)tmp/**",
        ":(exclude,icase,glob)core/python313/**",
        ":(exclude,icase,glob)**/.venv/**",
        ":(exclude,icase,glob)**/venv/**",
        ":(exclude,icase,glob)**/site-packages/**",
        ":(exclude)data/state/**",
        ":(exclude)data/logs/**",
        ":(exclude)data/benchmarks/**",
        ":(exclude)data/dev1/**",
        ":(exclude)data/secrets/**",
        ":(exclude)**/secrets/**",
        ":(exclude)**/secret/**",
        ":(exclude)**/keys/**",
        ":(exclude)**/credentials/**",
        ":(exclude)**/*.log",
        ":(exclude)**/*.pid",
        ":(exclude)**/api-key.txt",
        ":(exclude)**/mock-api-key.txt",
        ":(exclude)**/.env",
        ":(exclude)**/*.pem",
        ":(exclude)**/*.p12",
        ":(exclude)**/*.pfx",
        ":(exclude)**/*.kdbx",
        ":(exclude)**/*.token",
        ":(exclude)**/*.secret",
        ":(exclude)**/*.credentials",
        ":(exclude)**/*.password",
        ":(exclude)**/.envrc",
        ":(exclude)**/id_rsa",
        ":(exclude)**/id_ed25519",
        ":(exclude)**/id_ecdsa",
        ":(exclude)**/id_dsa",
        ":(exclude)**/token.txt",
        ":(exclude)**/access-token.txt",
        ":(exclude)**/refresh-token.txt",
        ":(exclude)**/password.txt",
        ":(exclude)**/credentials.json",
        ":(exclude)**/credentials.toml",
        ":(exclude)**/secrets.json",
        ":(exclude)**/auth.json",
        ":(exclude)**/secrets.*",
        ":(exclude)**/secret.*",
        ":(exclude)**/credentials.*",
        ":(exclude)**/token.*",
        ":(exclude)**/password.*",
        ":(exclude)**/.ssh/**",
        ":(exclude)**/.gnupg/**",
        ":(exclude)**/.aws/**",
        ":(exclude)**/.azure/**",
        ":(exclude)**/.kube/**",
        ":(exclude)**/__pycache__/**",
        ":(exclude)**/*.pyc",
        ":(exclude)**/*.gguf",
        ":(exclude)**/*.zip",
        ":(exclude)**/*.7z",
        ":(exclude)**/*.rar",
        ":(exclude)**/*.tar",
        ":(exclude)**/*.tgz",
        ":(exclude)**/*.gz",
        ":(exclude)**/*.xz",
        ":(exclude)**/*.zst",
        ":(exclude)**/*.bz2",
    ]


def review_git_diff(root: Path, args: list[str], *, check: bool = True) -> bytes:
    """Use separate scopes because Git exclusion pathspecs always win.

    Never pass vendored runtime payload to a patch-producing Git invocation.
    Review metadata is captured separately, including staged changes/deletions.
    """
    metadata = [f":(top,icase,glob)core/python313/{name}"
                for name in EMBEDDED_RUNTIME_REVIEW_FILES]
    metadata += [f":(exclude,icase,glob)core/python313/{name}/**"
                 for name in EMBEDDED_RUNTIME_REVIEW_FILES]
    result = []
    for scope in (git_diff_pathspecs(), metadata):
        part = run_git(root, [*args, "--", *scope], check=check)
        result.append(part.stdout + (part.stderr if not check else b""))
    return b"".join(result)


def make_status_text(rows: list[dict[str, str]]) -> str:
    if not rows:
        return "Рабочее дерево Git чистое (с учётом исключённых локальных данных).\n"
    lines = []
    for row in rows:
        suffix = f" <- {json.dumps(row['original_path'], ensure_ascii=False)}" if row.get("original_path") else ""
        lines.append(f"{row['status']} {json.dumps(row['path'], ensure_ascii=False)}{suffix}")
    return "\n".join(lines) + "\n"


def capture_diff(root: Path, output: Path, *, max_untracked_mib: int = 8) -> dict[str, object]:
    root = root.resolve()
    if max_untracked_mib < 1:
        raise DiffCaptureError("--max-untracked-mib must be >= 1")
    if not root.is_dir():
        raise DiffCaptureError(f"Корень проекта не найден: {root}")
    output = output.resolve()

    top = run_git(root, ["rev-parse", "--show-toplevel"]).stdout.decode("utf-8", errors="replace").strip()
    if Path(top).resolve() != root:
        raise DiffCaptureError(f"Указанный каталог не является корнем Git-репозитория: {top}")
    output.parent.mkdir(parents=True, exist_ok=True)
    head = run_git(root, ["rev-parse", "HEAD"]).stdout.decode("ascii", errors="replace").strip()
    branch_result = run_git(root, ["branch", "--show-current"], check=False)
    branch = branch_result.stdout.decode("utf-8", errors="replace").strip() or "(detached HEAD)"

    status_raw = run_git(root, ["status", "--porcelain=v1", "-z", "--untracked-files=all"]).stdout
    rows = parse_status_z(status_raw)
    tracked = review_git_diff(root, ["diff", "--binary", "--full-index", "--find-renames", "--no-ext-diff", "HEAD"])
    patch_parts = [tracked]
    tracked_patch_digest = hashlib.sha256(tracked).hexdigest()
    untracked_paths: list[str] = []
    untracked_digests: dict[str, str] = {}
    omitted: list[dict[str, str]] = []
    max_bytes = max_untracked_mib * 1024 * 1024
    ls = run_git(root, ["ls-files", "--others", "--exclude-standard", "-z"]).stdout
    for raw_path in ls.split(b"\0"):
        if not raw_path:
            continue
        relative = decode_path(raw_path)
        if excluded_path(relative):
            continue
        path = root.joinpath(*PurePosixPath(relative).parts)
        try:
            if path.is_symlink() or not path.is_file():
                omitted.append({"path": relative, "reason": "symlink_or_non_regular_file"})
                continue
            size = path.stat().st_size
        except OSError as exc:
            omitted.append({"path": relative, "reason": f"stat_failed: {exc}"})
            continue
        if size > max_bytes:
            omitted.append({"path": relative, "reason": f"larger_than_{max_untracked_mib}_MiB"})
            continue
        untracked_paths.append(relative)
        untracked_digests[relative] = sha256_file(path)
        result = run_git(root, [
            "diff", "--no-index", "--binary", "--full-index", "--no-ext-diff", "--", "/dev/null", relative
        ], check=False)
        if result.returncode not in (0, 1):
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise DiffCaptureError(f"Не удалось сформировать diff для {relative}: {detail}")
        if result.stdout:
            patch_parts.append(f"\n# --- UNTRACKED FILE: {json.dumps(relative, ensure_ascii=False)} ---\n".encode("utf-8"))
            patch_parts.append(result.stdout)

    patch = b"".join(patch_parts)
    stat_text = review_git_diff(root, ["diff", "--stat", "--find-renames", "HEAD"]).decode("utf-8", errors="replace")
    if untracked_paths:
        stat_text += "\nUntracked files:\n" + "\n".join(
            f"  {p} ({(root / Path(*PurePosixPath(p).parts)).stat().st_size} bytes)" for p in untracked_paths
        ) + "\n"
    check_text = review_git_diff(root, [
        "-c", "core.whitespace=blank-at-eol,blank-at-eof,space-before-tab,cr-at-eol",
        "diff", "--check", "HEAD",
    ], check=False).decode("utf-8", errors="replace")
    if not check_text:
        check_text = "git diff --check: no change.\n"
    for relative in untracked_paths:
        untracked_check = run_git(root, ["diff", "--no-index", "--check", "--", "/dev/null", relative], check=False)
        details = untracked_check.stdout.decode("utf-8", errors="replace") + untracked_check.stderr.decode("utf-8", errors="replace")
        if details.strip():
            check_text += f"\n# Untracked: {relative}\n" + details

    stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
    # This is a path-only inventory, not a second source export. FILE- is intentional.
    # The walker prunes runtime/log/artifact trees instead of reading their contents.
    tree_text = "".join(tree_inventory_lines(root, set(), label="Qwen4 worktree tree"))

    # Refuse to publish a mixed snapshot if Git-visible content changed while capture ran.
    status_after = run_git(root, ["status", "--porcelain=v1", "-z", "--untracked-files=all"]).stdout
    tracked_after = review_git_diff(root, ["diff", "--binary", "--full-index", "--find-renames", "--no-ext-diff", "HEAD"])
    if status_after != status_raw or hashlib.sha256(tracked_after).hexdigest() != tracked_patch_digest:
        raise DiffCaptureError("Git-visible worktree changed during capture; previous diff.zip was left untouched. Run capture again.")
    for relative, expected_digest in untracked_digests.items():
        current = root.joinpath(*PurePosixPath(relative).parts)
        if not current.is_file() or current.is_symlink() or sha256_file(current) != expected_digest:
            raise DiffCaptureError(f"Untracked file changed during capture: {relative}; previous diff.zip was left untouched.")
    tree_after = "".join(tree_inventory_lines(root, set(), label="Qwen4 worktree tree"))
    if tree_after != tree_text:
        raise DiffCaptureError("Project path tree changed during capture; previous diff.zip was left untouched. Run capture again.")

    readme = """Qwen4 Local Lab — worktree diff bundle\n\n""" \
        + f"Created: {stamp}\nHEAD: {head}\nBranch: {branch}\n" \
        + f"Visible Git status records: {len(rows)}\nUntracked files patched: {len(untracked_paths)}\n" \
        + "\nIncluded: tracked changes relative to HEAD (staged + unstaged), safe untracked files, binary patches, Git status, stat, whitespace diagnostics, and path-only worktree tree.\n" \
        + "\nExcluded: .git, API keys, secret paths, data/state (including latest-log.txt), data/logs, data/benchmarks, data/dev1 runtime payloads, caches, model weights, archives, large untracked files, embedded Python vendor payload (even if tracked), and virtual environments. Only core/python313/python313._pth and README_RUNTIME.md are reviewed. Runtime directory names may appear in the tree, but vendor subtrees are not expanded.\n" \
        + "\nThis is not an atomic filesystem snapshot. Do not share without reviewing diff.patch, WORKTREE_TREE.md, and embedded source/config values. Git LFS objects and nested submodule contents are not embedded.\n"

    # A .tmp suffix keeps the in-flight archive invisible to the tree inventory.
    temporary = output.with_name(f".{output.stem}.{uuid.uuid4().hex}.tmp")
    files: dict[str, bytes] = {
        "README.txt": readme.encode("utf-8"),
        "HEAD.txt": (head + "\n").encode("utf-8"),
        "branch.txt": (branch + "\n").encode("utf-8"),
        "status.txt": make_status_text(rows).encode("utf-8"),
        "status.json": (json.dumps(rows, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        "stat.txt": stat_text.encode("utf-8"),
        "diff.patch": patch,
        "diff-check.txt": check_text.encode("utf-8"),
        "untracked-paths.txt": ("\n".join(untracked_paths) + ("\n" if untracked_paths else "")).encode("utf-8"),
        "omitted-files.json": (json.dumps(omitted, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        "WORKTREE_TREE.md": tree_text.encode("utf-8"),
    }
    manifest = {
        "schema": "qwen4-worktree-diff-v1",
        "created_local": stamp,
        "project": root.name,
        "head": head,
        "branch": branch,
        "visible_status_records": len(rows),
        "untracked_files_patched": len(untracked_paths),
        "omitted_untracked_files": len(omitted),
        "members": [{"path": name, "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()} for name, data in files.items()],
    }
    files["MANIFEST.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    expected = list(files)
    try:
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6, allowZip64=True) as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        verify_zip(temporary, expected, forbidden_values=known_secret_values(root))
        os.replace(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise

    return {
        "archive": str(output),
        "head": head,
        "branch": branch,
        "changed_records": len(rows),
        "untracked_patched": len(untracked_paths),
        "omitted_untracked": len(omitted),
        "patch_bytes": len(patch),
        "archive_bytes": output.stat().st_size,
        "sha256": sha256_file(output),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Собрать diff.zip текущего рабочего дерева Qwen4")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--output", type=Path, help="Путь к diff.zip; по умолчанию diff.zip в корне проекта")
    parser.add_argument("--max-untracked-mib", type=int, default=8)
    parser.add_argument("--yes", action="store_true", help="Перезаписать существующий diff.zip без дополнительного вопроса")
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve()
        output = (args.output if args.output else root / "diff.zip").resolve()
        if output.exists() and not args.yes:
            answer = input(f"[WARN] {output} уже существует. Перезаписать? [Y/n] ").strip().casefold()
            if answer not in {"", "y", "yes", "д", "да"}:
                print_console("[INFO] Отменено; предыдущий архив сохранён.")
                return 0
        result = capture_diff(root, output, max_untracked_mib=args.max_untracked_mib)
    except (OSError, ValueError, DiffCaptureError, zipfile.BadZipFile) as exc:
        print_console(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print_console("[PASS] Diff ZIP создан и CRC проверен")
    print(f"Файл: {result['archive']}")
    print(f"HEAD: {result['head']} | branch: {result['branch']}")
    print(f"Изменённых записей Git: {result['changed_records']} | новых файлов в patch: {result['untracked_patched']}")
    print(f"Пропущено крупных/необычных новых файлов: {result['omitted_untracked']}")
    print(f"Размер patch: {result['patch_bytes']} bytes | ZIP: {result['archive_bytes']} bytes")
    print(f"SHA256: {result['sha256']}")
    print("Проверьте README.txt, diff.patch и WORKTREE_TREE.md перед отправкой.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
