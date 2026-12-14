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
    SOURCE_ARTIFACT_SUFFIXES,
    is_embedded_python_payload,
    is_environment_path,
    is_excluded_directory,
    is_generated_path,
    is_runtime_data_path,
    is_secret_path,
    known_secret_values,
    sha256_file,
    tree_inventory_lines,
    verify_zip,
)


# Применимый патч не должен зависеть от цвета и префиксов Git пользователя.
PATCH_FORMAT = ["--no-color", "--no-textconv", "--no-ext-diff",
                "--src-prefix=a/", "--dst-prefix=b/"]


class DiffCaptureError(RuntimeError):
    pass


def run_git(root: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    command = ["git", "-c", "core.quotepath=false", *args]
    env = {k: v for k, v in os.environ.items() if k.upper() not in {
        'GIT_LITERAL_PATHSPECS', 'GIT_GLOB_PATHSPECS', 'GIT_NOGLOB_PATHSPECS', 'GIT_ICASE_PATHSPECS',
        'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR', 'GIT_PREFIX',
        'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_DIFF_OPTS',
    }}
    result = subprocess.run(command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=60)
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
    if any(is_excluded_directory(parent) for parent in rel.parents if parent.parts):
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
        original = row.get("original_path")
        if original and excluded_path(original):
            if not excluded_path(path):
                rows.append({"status": status.replace("R", "A").replace("C", "A"), "path": path})
        elif excluded_path(path):
            if original and "R" in status:
                rows.append({"status": status.replace("R", "D"), "path": original})
        else:
            rows.append(row)
    return rows


def review_git_diff(root: Path, args: list[str], paths: list[str], *, check: bool = True) -> bytes:
    """Only ask Git to materialize paths approved by the shared export policy."""
    result = []
    batch: list[str] = []
    size = 0
    for path in paths:
        entry = ":(top,literal)" + path
        # Leave headroom for Win32's command-line limit and Windows quoting.
        cost = len(entry.encode("utf-16-le")) + 8
        if batch and size + cost > 20000:
            part = run_git(root, [*args, "--", *batch], check=check)
            result.append(part.stdout + (part.stderr if not check else b""))
            batch, size = [], 0
        batch.append(entry)
        size += cost
    if batch:
        part = run_git(root, [*args, "--", *batch], check=check)
        result.append(part.stdout + (part.stderr if not check else b""))
    return b"".join(result)


def tracked_review_paths(root: Path, head: str) -> list[str]:
    # Separate rename endpoints before filtering so a rename cannot reintroduce
    # either excluded side through an otherwise safe path.
    changed = run_git(root, ["diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", head, "--"]).stdout
    names = [decode_path(raw) for raw in changed.split(b"\0") if raw]
    by_name = {path: not excluded_path(path) for path in names}
    result = []
    for path in names:
        ancestors = [parent.as_posix() for parent in PurePosixPath(path).parents
                     if parent.as_posix() in by_name]
        # Git pathspec для бывшего файла захватывает и новых потомков.
        if any(by_name[parent] != by_name[path] for parent in ancestors):
            raise DiffCaptureError("File/directory transition crosses the review export filter; split the changes before exporting.")
        if by_name[path] and not ancestors:
            result.append(path)
    return result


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
    paths = tracked_review_paths(root, head)
    patch_args = ["diff", *PATCH_FORMAT, "--unified=3", "--binary", "--full-index", "--find-renames", head]
    tracked = review_git_diff(root, patch_args, paths)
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
            "diff", "--no-index", *PATCH_FORMAT, "--unified=3", "--binary", "--full-index", "--", "/dev/null", relative
        ], check=False)
        if result.returncode not in (0, 1):
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise DiffCaptureError(f"Не удалось сформировать diff для {relative}: {detail}")
        if result.stdout:
            patch_parts.append(f"\n# --- UNTRACKED FILE: {json.dumps(relative, ensure_ascii=False)} ---\n".encode("utf-8"))
            patch_parts.append(result.stdout)

    patch = b"".join(patch_parts)
    stat_text = review_git_diff(root, ["diff", *PATCH_FORMAT, "--stat", "--find-renames", head], paths).decode("utf-8", errors="replace")
    if untracked_paths:
        stat_text += "\nUntracked files:\n" + "\n".join(
            f"  {p} ({(root / Path(*PurePosixPath(p).parts)).stat().st_size} bytes)" for p in untracked_paths
        ) + "\n"
    check_text = review_git_diff(root, [
        "-c", "core.whitespace=blank-at-eol,blank-at-eof,space-before-tab,cr-at-eol",
        "diff", *PATCH_FORMAT, "--check", head,
    ], paths, check=False).decode("utf-8", errors="replace")
    if not check_text:
        check_text = "git diff --check: no change.\n"
    for relative in untracked_paths:
        untracked_check = run_git(root, ["diff", "--no-index", *PATCH_FORMAT, "--check", "--", "/dev/null", relative], check=False)
        details = untracked_check.stdout.decode("utf-8", errors="replace") + untracked_check.stderr.decode("utf-8", errors="replace")
        if details.strip():
            check_text += f"\n# Untracked: {relative}\n" + details

    stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
    # This is a path-only inventory, not a second source export. FILE- is intentional.
    # The walker prunes runtime/log/artifact trees instead of reading their contents.
    tree_text = "".join(tree_inventory_lines(root, set(), label="Qwen4 worktree tree"))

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
        # Refuse to publish a mixed snapshot if Git-visible content changed while capture ran.
        status_after = run_git(root, ["status", "--porcelain=v1", "-z", "--untracked-files=all"]).stdout
        paths_after = tracked_review_paths(root, head)
        tracked_after = review_git_diff(root, patch_args, paths_after)
        if (parse_status_z(status_after) != rows or paths_after != paths or
                hashlib.sha256(tracked_after).hexdigest() != tracked_patch_digest):
            raise DiffCaptureError("Git-visible worktree changed during capture; previous diff.zip was left untouched. Run capture again.")
        for relative, expected_digest in untracked_digests.items():
            current = root.joinpath(*PurePosixPath(relative).parts)
            if not current.is_file() or current.is_symlink() or sha256_file(current) != expected_digest:
                raise DiffCaptureError(f"Untracked file changed during capture: {relative}; previous diff.zip was left untouched.")
        tree_after = "".join(tree_inventory_lines(root, set(), label="Qwen4 worktree tree"))
        if tree_after != tree_text:
            raise DiffCaptureError("Project path tree changed during capture; previous diff.zip was left untouched. Run capture again.")

        if (run_git(root, ["rev-parse", "HEAD"]).stdout.strip() != head.encode("ascii") or
                run_git(root, ["branch", "--show-current"], check=False).stdout != branch_result.stdout):
            raise DiffCaptureError("HEAD or branch changed during capture; previous diff.zip was left untouched.")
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
            while True:
                try:
                    answer = input(f"[WARN] {output} уже существует. Перезаписать? [Y/n] ").strip().casefold()
                except (EOFError, KeyboardInterrupt):
                    answer = "n"
                if answer in {"", "y", "yes", "д", "да"}:
                    break
                if answer in {"n", "no", "н", "нет"}:
                    print_console("[INFO] Отменено; предыдущий архив сохранён.")
                    return 0
                print_console("Введите Y или N.")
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
