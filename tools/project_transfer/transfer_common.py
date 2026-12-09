#!/usr/bin/env python3
"""Shared, conservative file-selection and ZIP helpers for Qwen4 project exports."""
from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from pathlib import Path, PurePosixPath
from typing import Iterable

SECRET_DIRS = frozenset({"secrets", "secret", "keys", ".ssh", ".gnupg", ".aws", ".azure", ".kube"})
SECRET_NAMES = frozenset({
    "api-key.txt", "mock-api-key.txt", "access-token.txt", "refresh-token.txt",
    "token.txt", "password.txt", "credentials.json", "credentials.toml",
    "secrets.json", "auth.json", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
})
SAFE_ENV_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})
SECRET_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx", ".token", ".secret", ".credentials", ".password"})
SECRET_TOKEN_RE = re.compile(r"(?:^|[._-])(?:private|credentials?|secret|secrets|token|password|passwd)(?:[._-]|$)", re.I)

GENERAL_EXCLUDED_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache", ".idea",
    ".vscode", "node_modules", "coverage", "dist", "build", "site-packages",
})
RUNTIME_DATA_DIRS = frozenset({"state", "logs", "benchmarks", "secrets", "dev1"})
RUNTIME_FILE_SUFFIXES = frozenset({".log", ".pid", ".pyc", ".pyo", ".tmp", ".swp", ".bak"})
SOURCE_ARTIFACT_SUFFIXES = frozenset({
    ".zip", ".7z", ".rar", ".tar", ".tgz", ".gz", ".xz", ".zst", ".bz2",
    ".iso", ".img", ".vhdx", ".qcow2", ".gguf", ".bin", ".exe", ".dll",
    ".so", ".dylib", ".pyd", ".whl",
})


def posix_relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def is_secret_path(relative: PurePosixPath | str) -> bool:
    rel = PurePosixPath(relative)
    if is_runtime_placeholder(rel):
        return False
    parts = [part.casefold() for part in rel.parts]
    if any(part in SECRET_DIRS for part in parts[:-1]):
        return True
    name = rel.name.casefold()
    if name in SECRET_NAMES or rel.suffix.casefold() in SECRET_SUFFIXES:
        return True
    if (name.startswith(".env") and name not in SAFE_ENV_NAMES) or name == ".envrc":
        return True
    if name.startswith("~$"):
        return True
    return any(SECRET_TOKEN_RE.search(part) for part in parts)


def is_runtime_data_path(relative: PurePosixPath | str) -> bool:
    rel = PurePosixPath(relative)
    parts = [part.casefold() for part in rel.parts]
    return len(parts) >= 2 and parts[0] == "data" and parts[1] in RUNTIME_DATA_DIRS


def is_runtime_placeholder(relative: PurePosixPath | str) -> bool:
    rel = PurePosixPath(relative)
    return (len(rel.parts) == 3 and rel.parts[0].casefold() == "data"
            and rel.parts[1].casefold() in RUNTIME_DATA_DIRS and rel.name == ".gitkeep")


def is_generated_path(relative: PurePosixPath | str) -> bool:
    rel = PurePosixPath(relative)
    name = rel.name.casefold()
    if rel.suffix.casefold() in RUNTIME_FILE_SUFFIXES:
        return True
    if name == "latest-log.txt" and rel.as_posix().casefold() == "data/state/latest-log.txt":
        return True
    if name in {"thumbs.db", "desktop.ini", ".ds_store"}:
        return True
    if name.startswith("tester_tmp_") or name.startswith("tester_log_"):
        return True
    return False


def is_excluded_directory(relative: PurePosixPath | str) -> bool:
    rel = PurePosixPath(relative)
    parts = [part.casefold() for part in rel.parts]
    if not parts:
        return False
    if any(part in GENERAL_EXCLUDED_DIRS for part in parts):
        return True
    if len(parts) == 2 and parts[0] == "data" and parts[1] in RUNTIME_DATA_DIRS:
        return False  # traverse only to retain safe .gitkeep placeholders; payloads are filtered
    if len(parts) >= 2 and parts[0] == "data" and parts[1] in RUNTIME_DATA_DIRS:
        return True
    return is_secret_path(rel)


def source_skip_reason(relative: PurePosixPath | str, size: int, max_bytes: int) -> str | None:
    rel = PurePosixPath(relative)
    if is_runtime_placeholder(rel):
        return None
    if is_secret_path(rel):
        return "secret"
    if is_runtime_data_path(rel) and not is_runtime_placeholder(rel):
        return "runtime_data"
    if is_generated_path(rel):
        return "generated"
    if rel.suffix.casefold() in SOURCE_ARTIFACT_SUFFIXES:
        return "binary_artifact"
    if size > max_bytes:
        return "large"
    return None


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()



def tree_inventory_lines(
    root: Path,
    included: set[str] | None = None,
    *,
    label: str = "Qwen4 project tree",
    max_entries: int = 200_000,
) -> Iterable[str]:
    """Yield a path-only tree; never descend into secrets or runtime data."""
    included = included or set()
    yield f"# {label} (relative paths, UTF-8; file contents are not embedded here)\n"
    yield "# DIR=directory; FILE+=included source; FILE-=metadata only/not packaged; LINK=symlink not followed\n"
    yield "# .git, secrets, data runtime payloads and local logs are omitted.\n"
    yield "# Runtime directory names are shown, but their contents are deliberately not listed.\n"
    count = 0
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as scan:
                entries = sorted(scan, key=lambda e: (e.name.casefold(), e.name))
        except OSError as exc:
            raise OSError(f"Cannot inventory {directory.relative_to(root)}: {exc}") from exc
        children: list[Path] = []
        for entry in entries:
            if entry.name.casefold() == ".git":
                continue
            path = Path(entry.path)
            relative = PurePosixPath(posix_relative(path, root))
            if is_secret_path(relative):
                continue
            if relative.as_posix().casefold() == "data/state/latest-log.txt":
                continue
            count += 1
            if count > max_entries:
                raise ValueError(f"Tree inventory exceeds max_entries={max_entries}")
            escaped = json.dumps(relative.as_posix(), ensure_ascii=False)
            try:
                if entry.is_symlink():
                    yield f"LINK\t{escaped}\n"
                elif entry.is_dir(follow_symlinks=False):
                    if is_excluded_directory(relative):
                        reason = "runtime contents omitted" if is_runtime_data_path(relative) else "excluded environment"
                        yield f"DIR\t{escaped}\t[{reason}]\n"
                    else:
                        yield f"DIR\t{escaped}\n"
                        children.append(path)
                elif entry.is_file(follow_symlinks=False):
                    if is_generated_path(relative) or is_runtime_data_path(relative):
                        continue
                    kind = "FILE+" if relative.as_posix() in included else "FILE-"
                    yield f"{kind}\t{escaped}\n"
            except OSError as exc:
                raise OSError(f"Cannot inspect {relative}: {exc}") from exc
        stack.extend(reversed(children))


def verify_zip(path: Path, expected_names: list[str]) -> None:
    with zipfile.ZipFile(path, "r") as archive:
        bad = archive.testzip()
        if bad:
            raise ValueError(f"ZIP CRC failed for {bad}")
        actual = [info.filename for info in archive.infolist()]
        if actual != expected_names:
            raise ValueError("ZIP member list differs from expected list")
        folded = [name.casefold() for name in actual]
        if len(set(folded)) != len(folded):
            raise ValueError("ZIP contains duplicate/case-colliding paths")
        for name in actual:
            rel = PurePosixPath(name)
            if rel.is_absolute() or ".." in rel.parts or "\\" in name:
                raise ValueError(f"Unsafe ZIP member: {name!r}")
            if (is_secret_path(rel) or is_generated_path(rel)
                    or (is_runtime_data_path(rel) and not is_runtime_placeholder(rel))):
                raise ValueError(f"Blocked ZIP member: {name!r}")
