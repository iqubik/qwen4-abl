#!/usr/bin/env python3
"""Run the huggingface_hub `hf` console entry point inside the project HF venv."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from importlib.metadata import distribution

ROOT = Path(__file__).resolve().parents[2]
HF_VENV = ROOT / '.venv' / 'hf'
PROJECT_TEMP = Path(os.environ.get("QWEN_PROJECT_TEMP", ROOT / "tmp" / "runtime")).resolve()
if not PROJECT_TEMP.is_relative_to((ROOT / "tmp").resolve()):
    print("[ERROR] QWEN_PROJECT_TEMP must stay inside repository tmp.", file=sys.stderr)
    raise SystemExit(2)
PROJECT_TEMP.mkdir(parents=True, exist_ok=True)
os.environ["QWEN_PROJECT_TEMP"] = str(PROJECT_TEMP)
for _temp_name in ("TEMP", "TMP", "TMPDIR"):
    os.environ[_temp_name] = str(PROJECT_TEMP)
tempfile.tempdir = str(PROJECT_TEMP)


def _model_index(repo_id: str) -> dict:
    # Базовый Python не видит пакетов HF. Их API доступно только здесь,
    # в проектном окружении. Из служебных данных не выводим токены и URL.
    from huggingface_hub import HfApi

    info = HfApi().model_info(repo_id, files_metadata=True, timeout=30)
    files = []
    for item in info.siblings or []:
        # blob_id LFS указывает на текстовый указатель, не на содержимое файла.
        kind, digest = (("sha256", item.lfs.sha256) if item.lfs is not None
                        else ("git-sha1", item.blob_id))
        files.append({"name": item.rfilename, "size": item.size,
                      "kind": kind, "digest": digest})
    return {"revision": info.sha, "files": files}


def main() -> int:
    if os.name == "nt":
        expected_python = (HF_VENV / "Scripts" / "python.exe").resolve()
        if Path(sys.executable).resolve() != expected_python:
            print("[ERROR] HF CLI must run from the repository .venv/hf Python.", file=sys.stderr)
            return 2
        if sys.version_info[:3] != (3, 13, 3):
            print("[ERROR] HF CLI requires embedded CPython 3.13.3.", file=sys.stderr)
            return 2
        if not sys.flags.dont_write_bytecode or not sys.flags.isolated or not sys.flags.no_user_site:
            print("[ERROR] HF CLI requires -I -B, isolated mode and user-site disabled.", file=sys.stderr)
            return 2
    if len(sys.argv) == 3 and sys.argv[1] == "--qwen-model-index":
        try:
            print(json.dumps(_model_index(sys.argv[2]), ensure_ascii=True, separators=(",", ":")))
            return 0
        except Exception as exc:
            print(f"[ERROR] HF model index: {type(exc).__name__}", file=sys.stderr)
            return 1
    try:
        dist = distribution("huggingface_hub")
    except Exception as exc:
        print(f"[ERROR] huggingface_hub is not installed in this HF venv: {exc}", file=sys.stderr)
        return 2
    matches = [
        entry for entry in dist.entry_points
        if entry.group == "console_scripts" and entry.name == "hf"
    ]
    if len(matches) != 1:
        print(
            f"[ERROR] Expected exactly one `hf` console entry point; found {len(matches)}.",
            file=sys.stderr,
        )
        return 2
    try:
        result = matches[0].load()()
    except SystemExit as exc:
        return int(exc.code or 0) if isinstance(exc.code, (int, type(None))) else 1
    except Exception as exc:
        print(f"[ERROR] HF CLI failed: {exc}", file=sys.stderr)
        return 1
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    raise SystemExit(main())
