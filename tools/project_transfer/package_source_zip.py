#!/usr/bin/env python3
"""Create a clean, timestamped source snapshot of Qwen4 Local Lab."""
from __future__ import annotations
from core.qwen_console import print_console

import argparse
import hashlib
import json
import os
import sys
import uuid
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

from transfer_common import (
    publish_new_file,
    is_excluded_directory,
    known_secret_values,
    sha256_file,
    source_skip_reason,
    tree_inventory_lines,
    verify_zip,
)

DEFAULT_MAX_FILE_MIB = 8
TREE_NAME = "SOURCE_TREE_INDEX.txt"
MANIFEST_NAME = "SOURCE_MANIFEST.json"


class PackagingError(RuntimeError):
    pass


def collect_source_files(root: Path, max_file_mib: int = DEFAULT_MAX_FILE_MIB) -> tuple[list[Path], dict[str, int]]:
    if max_file_mib < 1:
        raise PackagingError("--max-file-mib must be >= 1")
    max_bytes = max_file_mib * 1024 * 1024
    files: list[Path] = []
    skipped: dict[str, int] = {}
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as scan:
                entries = sorted(scan, key=lambda e: (e.name.casefold(), e.name))
        except OSError as exc:
            raise PackagingError(f"Не удалось прочитать каталог {directory}: {exc}") from exc
        children: list[Path] = []
        for entry in entries:
            path = Path(entry.path)
            relative = PurePosixPath(path.relative_to(root).as_posix())
            try:
                if entry.is_symlink() or path.is_junction():
                    skipped["symlink"] = skipped.get("symlink", 0) + 1
                    continue
                if entry.is_dir(follow_symlinks=False):
                    # Do not recurse into .git, virtualenvs, caches or runtime data.
                    if is_excluded_directory(relative):
                        skipped["directory"] = skipped.get("directory", 0) + 1
                    else:
                        children.append(path)
                elif entry.is_file(follow_symlinks=False):
                    size = entry.stat(follow_symlinks=False).st_size
                    reason = source_skip_reason(relative, size, max_bytes)
                    if reason:
                        skipped[reason] = skipped.get(reason, 0) + 1
                    else:
                        files.append(path)
            except OSError as exc:
                raise PackagingError(f"Не удалось проверить {relative}: {exc}") from exc
        stack.extend(reversed(children))
    files.sort(key=lambda p: (p.relative_to(root).as_posix().casefold(), p.relative_to(root).as_posix()))
    names = [p.relative_to(root).as_posix() for p in files]
    folded = [name.casefold() for name in names]
    if len(set(folded)) != len(folded):
        raise PackagingError("Обнаружены совпадающие пути с разным регистром")
    reserved = {TREE_NAME.casefold(), MANIFEST_NAME.casefold()}
    if reserved.intersection(folded):
        raise PackagingError("Имена SOURCE_TREE_INDEX.txt и SOURCE_MANIFEST.json зарезервированы")
    return files, skipped


def unique_output(root: Path) -> Path:
    directory = root
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    candidate = directory / f"source_{stamp}.zip"
    suffix = 1
    while candidate.exists():
        candidate = directory / f"source_{stamp}_{suffix:02d}.zip"
        suffix += 1
    return candidate


def create_source_zip(root: Path, output: Path, *, max_file_mib: int = DEFAULT_MAX_FILE_MIB,
                      max_tree_entries: int = 200_000) -> dict[str, object]:
    root = root.resolve()
    if not root.is_dir():
        raise PackagingError(f"Корень проекта не найден: {root}")
    files, skipped = collect_source_files(root, max_file_mib)
    if not files:
        raise PackagingError("Не найдено ни одного исходного файла")

    names = [p.relative_to(root).as_posix() for p in files]
    included = set(names)
    manifest_files = []
    for path, name in zip(files, names):
        manifest_files.append({
            "path": name,
            "size_bytes": path.stat().st_size,
            "sha256": sha256_file(path),
        })
    if not any(item["size_bytes"] and PurePosixPath(item["path"]).name.casefold()!=".gitkeep"
               for item in manifest_files):
        raise PackagingError("Не найдено ни одного непустого исходного файла")
    manifest = {
        "schema": "qwen4-source-export-v1",
        "created_local": datetime.now().astimezone().isoformat(timespec="seconds"),
        "project": root.name,
        "files_count": len(files),
        "total_source_bytes": sum(item["size_bytes"] for item in manifest_files),
        "exclusions": {
            "secrets": "excluded",
            "data/state including latest-log.txt": "excluded except .gitkeep placeholders",
            "data/logs, data/benchmarks, data/dev1 runtime payloads": "excluded except .gitkeep placeholders",
            "git metadata": "excluded",
            "embedded Python": "only core/python313/python313._pth and README_RUNTIME.md included",
            "virtual environments and site-packages": "excluded",
            "symlinks": "not followed",
            "large_files": f"files larger than {max_file_mib} MiB excluded",
        },
        "skipped_counts": dict(sorted(skipped.items())),
        "files": manifest_files,
    }

    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    # A .tmp suffix keeps the in-flight archive invisible to the tree inventory.
    temporary = output.with_name(f".{output.stem}.{uuid.uuid4().hex}.tmp")
    expected = names + [TREE_NAME, MANIFEST_NAME]
    tree_before = "".join(tree_inventory_lines(root, included, label="Qwen4 source tree", max_entries=max_tree_entries))
    try:
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6, allowZip64=True) as archive:
            for path, name in zip(files, names):
                archive.write(path, arcname=name)
            archive.writestr(TREE_NAME, tree_before.encode("utf-8"))
            archive.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        verify_zip(temporary, expected, forbidden_values=known_secret_values(root))
        # Verify the bytes actually stored in the ZIP against the precomputed SHA256 manifest.
        with zipfile.ZipFile(temporary, "r") as check:
            stored_manifest = json.loads(check.read(MANIFEST_NAME))
            for item in stored_manifest["files"]:
                if check.getinfo(item["path"]).file_size != item["size_bytes"]:
                    raise PackagingError(f"Файл изменил размер во время упаковки: {item['path']}")
                digest = hashlib.sha256()
                with check.open(item["path"], "r") as source:
                    while True:
                        block = source.read(1024 * 1024)
                        if not block:
                            break
                        digest.update(block)
                if digest.hexdigest() != item["sha256"]:
                    raise PackagingError(f"Файл изменился во время упаковки: {item['path']}")
        files_after, _ = collect_source_files(root, max_file_mib)
        if files_after != files:
            raise PackagingError("Состав исходников изменился во время упаковки; повторите экспорт")
        tree_after = "".join(tree_inventory_lines(root, included, label="Qwen4 source tree", max_entries=max_tree_entries))
        if tree_after != tree_before:
            raise PackagingError("Дерево проекта изменилось во время упаковки; повторите экспорт")
        publish_new_file(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise

    return {
        "archive": str(output),
        "files": len(files),
        "source_bytes": manifest["total_source_bytes"],
        "archive_bytes": output.stat().st_size,
        "sha256": sha256_file(output),
        "skipped": dict(sorted(skipped.items())),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Создать чистый source ZIP проекта Qwen4 Local Lab")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--output", type=Path, help="Путь к ZIP; по умолчанию source_дата-время.zip в корне проекта")
    parser.add_argument("--max-file-mib", type=int, default=DEFAULT_MAX_FILE_MIB)
    parser.add_argument("--max-tree-entries", type=int, default=200_000)
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve()
        output = args.output if args.output else unique_output(root)
        result = create_source_zip(root, output, max_file_mib=args.max_file_mib,
                                   max_tree_entries=args.max_tree_entries)
    except (OSError, ValueError, PackagingError, zipfile.BadZipFile) as exc:
        print_console(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print_console("[PASS] Source ZIP создан и проверен")
    print(f"Файл: {result['archive']}")
    print(f"Исходников: {result['files']} | размер исходников: {result['source_bytes']} bytes")
    print(f"Размер ZIP: {result['archive_bytes']} bytes")
    print(f"SHA256: {result['sha256']}")
    print(f"Исключено: {json.dumps(result['skipped'], ensure_ascii=False, sort_keys=True)}")
    print("Проверьте SOURCE_TREE_INDEX.txt и SOURCE_MANIFEST.json перед передачей архива.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
