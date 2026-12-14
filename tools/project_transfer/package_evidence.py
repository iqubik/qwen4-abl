#!/usr/bin/env python3
"""Create a bounded evidence ZIP with conservative path and credential filtering.

Credential scanning is heuristic and does not guarantee that every secret is found.
Review the packaged file list and artifacts before sharing an archive.
"""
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

from transfer_common import is_nested_archive, is_secret_path, known_secret_values, publish_new_file, sha256_file, verify_zip


def _raise_walk_error(error):
    # Непрочитанный каталог — неполный отчёт, а не повод тихо его упаковать.
    raise error


def _evidence_paths(source):
    for directory, dirs, files in os.walk(source, onerror=_raise_walk_error, followlinks=False):
        root=Path(directory)
        dirs[:] = sorted((name for name in dirs if name.casefold() != '.git'), key=str.casefold)
        for name in dirs + sorted((name for name in files if name.casefold() != '.git'), key=str.casefold):
            yield root / name


def create_evidence_zip(source: Path, output: Path, project_root: Path) -> dict:
    source = source.resolve()
    output = output.resolve()
    project_root = project_root.resolve()
    if not source.is_dir():
        raise ValueError(f"Evidence source directory does not exist: {source}")
    if output.is_relative_to(source):
        raise ValueError("Evidence ZIP must be outside the source directory")
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite existing evidence ZIP: {output}")

    entries: list[tuple[Path, str, int]] = []
    total = 0
    for path in _evidence_paths(source):
        relative = PurePosixPath(path.relative_to(source).as_posix())
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Symlink in evidence source: {relative.as_posix()}")
        if not path.is_file() or is_secret_path(relative):
            continue
        with path.open("rb") as handle:
            prefix = handle.read(512)
        if is_nested_archive(relative, prefix):
            continue
        size = path.stat().st_size
        total += size
        if size > 128*1024*1024 or total > 1024*1024*1024 or len(entries) >= 49000:
            raise ValueError(f"Evidence source exceeds export limits: {relative}")
        entries.append((path, relative.as_posix(), size))
    if not any(size and PurePosixPath(name).name.casefold() != '.gitkeep' for _,name,size in entries):
        raise ValueError("Evidence source contains no non-empty evidence files")

    manifest = {
        "schema": "qwen4-evidence-bundle-v1",
        "created_local": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": source.name,
        "files": [
            {"path": name, "size_bytes": size, "sha256": sha256_file(path)}
            for path, name, size in entries
        ],
    }
    manifest_name = "EVIDENCE_MANIFEST.json"
    expected = [name for _, name, _ in entries] + [manifest_name]
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.stem}.{uuid.uuid4().hex}.tmp")
    try:
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6, allowZip64=True) as archive:
            for path, name, _ in entries:
                archive.write(path, arcname=name)
            archive.writestr(manifest_name, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        verify_zip(temporary, expected, allow_run_files=True,
                   forbidden_values=known_secret_values(project_root))
        with zipfile.ZipFile(temporary, "r") as archive:
            if archive.testzip() is not None:
                raise ValueError("Evidence ZIP CRC verification failed")
            for item in manifest["files"]:
                if archive.getinfo(item["path"]).file_size != item["size_bytes"]:
                    raise ValueError(f"Evidence size changed during packaging: {item['path']}")
                with archive.open(item["path"]) as handle:
                    if hashlib.file_digest(handle, "sha256").hexdigest() != item["sha256"]:
                        raise ValueError(f"Evidence file changed during packaging: {item['path']}")
        publish_new_file(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return {"archive": str(output), "files": len(entries), "sha256": sha256_file(output)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = create_evidence_zip(args.source, args.output, args.project_root)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print_console(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print_console(f"[PASS] Evidence ZIP created and verified: {result['archive']}")
    print(f"Files: {result['files']} | SHA256: {result['sha256']}")
    print("Credential scans are heuristic, not a guarantee; review the archive contents before sharing.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
