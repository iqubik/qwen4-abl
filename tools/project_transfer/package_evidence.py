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

from transfer_common import is_nested_archive, is_secret_path, known_secret_values, verify_zip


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

    entries: list[tuple[Path, str]] = []
    for path in sorted(source.rglob("*"), key=lambda p: p.relative_to(source).as_posix().casefold()):
        relative = PurePosixPath(path.relative_to(source).as_posix())
        if path.is_symlink():
            raise ValueError(f"Symlink in evidence source: {relative.as_posix()}")
        if not path.is_file() or is_secret_path(relative):
            continue
        with path.open("rb") as handle:
            prefix = handle.read(512)
        if is_nested_archive(relative, prefix):
            continue
        entries.append((path, relative.as_posix()))
    if not entries:
        raise ValueError("Evidence source contains no safe files")

    manifest = {
        "schema": "qwen4-evidence-bundle-v1",
        "created_local": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": source.name,
        "files": [
            {"path": name, "size_bytes": path.stat().st_size,
             "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path, name in entries
        ],
    }
    manifest_name = "EVIDENCE_MANIFEST.json"
    expected = [name for _, name in entries] + [manifest_name]
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.stem}.{uuid.uuid4().hex}.tmp")
    try:
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6, allowZip64=True) as archive:
            for path, name in entries:
                archive.write(path, arcname=name)
            archive.writestr(manifest_name, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        verify_zip(temporary, expected, allow_run_files=True,
                   forbidden_values=known_secret_values(project_root))
        with zipfile.ZipFile(temporary, "r") as archive:
            if archive.testzip() is not None:
                raise ValueError("Evidence ZIP CRC verification failed")
            for item in manifest["files"]:
                if hashlib.sha256(archive.read(item["path"])).hexdigest() != item["sha256"]:
                    raise ValueError(f"Evidence file changed during packaging: {item['path']}")
        os.replace(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return {"archive": str(output), "files": len(entries), "sha256": hashlib.sha256(output.read_bytes()).hexdigest()}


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
