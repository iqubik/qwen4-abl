#!/usr/bin/env python3
"""Shared, conservative file-selection and ZIP helpers for Qwen4 project exports."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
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
BACKUP_SUFFIXES = frozenset({".bak", ".backup", ".old", ".orig", ".save", ".swp"})
ARCHIVE_SUFFIXES = frozenset({".zip", ".7z", ".rar", ".tar", ".tgz", ".gz", ".xz", ".zst", ".bz2"})
SECRET_TOKEN_RE = re.compile(r"(?:^|[._-])(?:private|credentials?|secret|secrets|token|password|passwd)(?:[._-]|$)", re.I)
SECRET_CONTENT_PATTERNS = (
    re.compile(rb"(?i)\b(?:hf_|github_pat_|gh[pousr]_|xox[baprs]-|sk-)[A-Za-z0-9_-]{20,}\b"),
    re.compile(rb"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{20,}"),
    re.compile(rb"(?i)(?:api[_-]?key|access[_-]?token|password)\s*[:=]\s*['\"]?[A-Za-z0-9._~+/-]{20,}"),
)
SECRET_CONTENT_TEXT_PATTERNS = tuple(
    re.compile(pattern.pattern.decode("ascii")) for pattern in SECRET_CONTENT_PATTERNS
)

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
EMBEDDED_RUNTIME_REVIEW_FILES = ("python313._pth", "README_RUNTIME.md")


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
    if name.endswith("~") or any(name.endswith(suffix) for suffix in BACKUP_SUFFIXES):
        return True
    if name in SECRET_NAMES or rel.suffix.casefold() in SECRET_SUFFIXES:
        return True
    if (name.startswith(".env") and name not in SAFE_ENV_NAMES) or name == ".envrc":
        return True
    if name.startswith("~$"):
        return True
    return any(SECRET_TOKEN_RE.search(part) for part in parts)


def is_nested_archive(relative: PurePosixPath | str, prefix: bytes = b"") -> bool:
    """Return true for named archives or common archive signatures, without extraction."""
    name = PurePosixPath(relative).name.casefold()
    if any(name.endswith(suffix) for suffix in ARCHIVE_SUFFIXES):
        return True
    head = prefix[:512]
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"Rar!", b"7z\xbc\xaf\x27\x1c",
                        b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00", b"\x28\xb5\x2f\xfd")):
        return True
    return len(head) >= 262 and head[257:262] == b"ustar"


def _decoded_text_candidates(payload: bytes) -> list[str]:
    candidates: list[str] = []
    encodings = ["utf-8-sig"]
    if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ["utf-16", "utf-8-sig"]
    elif payload and payload.count(b"\x00") * 10 >= len(payload):
        encodings = ["utf-16-le", "utf-16-be", "utf-8-sig"]
    for encoding in encodings:
        try:
            value = payload.decode(encoding, errors="strict").replace("\ufeff", "")
        except (UnicodeDecodeError, LookupError):
            continue
        if value not in candidates:
            candidates.append(value)
    return candidates


def contains_secret_content(payload: bytes, forbidden_values: Iterable[bytes] = ()) -> bool:
    if any(pattern.search(payload) for pattern in SECRET_CONTENT_PATTERNS):
        return True
    texts = _decoded_text_candidates(payload)
    for value in forbidden_values:
        if len(value) < 8:
            continue
        if value in payload:
            return True
        try:
            decoded = value.decode("utf-8", errors="strict").strip()
        except UnicodeDecodeError:
            decoded = ""
        if decoded and any(decoded in text for text in texts):
            return True
    return any(pattern.search(text) for pattern in SECRET_CONTENT_TEXT_PATTERNS for text in texts)


def is_runtime_data_path(relative: PurePosixPath | str) -> bool:
    rel = PurePosixPath(relative)
    parts = [part.casefold() for part in rel.parts]
    return len(parts) >= 2 and parts[0] == "data" and parts[1] in RUNTIME_DATA_DIRS


def is_runtime_placeholder(relative: PurePosixPath | str) -> bool:
    rel = PurePosixPath(relative)
    return (len(rel.parts) == 3 and rel.parts[0].casefold() == "data"
            and rel.parts[1].casefold() in RUNTIME_DATA_DIRS and rel.name == ".gitkeep")


def is_embedded_python_path(relative: PurePosixPath | str) -> bool:
    """Identify the repository-owned interpreter subtree, not project source."""
    rel = PurePosixPath(relative)
    return len(rel.parts) >= 2 and rel.parts[0].casefold() == "core" and rel.parts[1].casefold() == "python313"


def is_embedded_python_payload(relative: PurePosixPath | str) -> bool:
    """Export only the two project-maintained runtime metadata files."""
    rel = PurePosixPath(relative)
    return (is_embedded_python_path(rel) and len(rel.parts) > 2
            and not (len(rel.parts) == 3 and rel.name.casefold() in
                     {name.casefold() for name in EMBEDDED_RUNTIME_REVIEW_FILES}))


def is_environment_path(relative: PurePosixPath | str) -> bool:
    return any(part.casefold() in {".venv", "venv", "site-packages"}
               for part in PurePosixPath(relative).parts)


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
    if tuple(part.casefold() for part in rel.parts[:2]) == ("backends", "upstream"):
        return True
    if rel.parts and rel.parts[0].casefold() == "tmp":
        return True
    # One-off handoff archive created to send core/python313 to an auditor.
    # It is not a project source file and must not appear even in tree metadata.
    if rel.as_posix().casefold() == "python313-runtime.zip":
        return True
    return False


def is_excluded_directory(relative: PurePosixPath | str) -> bool:
    rel = PurePosixPath(relative)
    parts = [part.casefold() for part in rel.parts]
    if not parts:
        return False
    # Everything under tmp/ is generated output; never traverse it.
    if parts[0] == "tmp" or parts[:2] == ["backends", "upstream"]:
        return True
    # Keep the runtime root visible, but never traverse vendor subtrees.
    if is_embedded_python_path(rel) and len(parts) > 2:
        return True
    if any(part in GENERAL_EXCLUDED_DIRS for part in parts):
        return True
    if len(parts) == 2 and parts[0] == "data" and parts[1] in RUNTIME_DATA_DIRS:
        return False  # traverse only to retain safe .gitkeep placeholders; payloads are filtered
    if len(parts) >= 2 and parts[0] == "data" and parts[1] in RUNTIME_DATA_DIRS:
        return True
    return is_secret_path(rel)


def source_skip_reason(relative: PurePosixPath | str, size: int, max_bytes: int) -> str | None:
    rel = PurePosixPath(relative)
    if rel.name.casefold() == ".git":
        return "git_metadata"
    if is_runtime_placeholder(rel):
        return None
    if is_secret_path(rel):
        return "secret"
    if is_runtime_data_path(rel) and not is_runtime_placeholder(rel):
        return "runtime_data"
    if is_generated_path(rel):
        return "generated"
    if is_embedded_python_payload(rel) or is_environment_path(rel):
        return "vendored_runtime"
    if rel.suffix.casefold() in SOURCE_ARTIFACT_SUFFIXES:
        return "binary_artifact"
    if size > max_bytes:
        return "large"
    return None


def publish_new_file(temporary: Path, output: Path) -> None:
    """Publish a new artifact atomically, without replacing an earlier result."""
    if os.name == "nt":
        os.rename(temporary, output)  # Windows rename refuses an existing destination.
    else:
        os.link(temporary, output)
        temporary.unlink()



def _walk_run_files(root: Path):
    # Ошибка scandir, ссылка или junction делают архив непроверяемым, а не «частично успешным».
    stack = [root]
    while stack:
        directory = stack.pop()
        with os.scandir(directory) as scan:
            entries = sorted(scan, key=lambda entry: (entry.name.casefold(), entry.name))
        for entry in entries:
            path = Path(entry.path)
            relative = path.relative_to(root).as_posix()
            if entry.is_symlink() or path.is_junction():
                raise ValueError(f"Link in run output: {relative}")
            if is_secret_path(relative):
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(path)
            elif entry.is_file(follow_symlinks=False):
                yield path, relative
            else:
                raise ValueError(f"Unexpected run output entry: {relative}")


def package_lab_run(root: Path, output: Path, project_root: Path) -> Path:
    root = Path(root)
    if root.is_symlink() or root.is_junction():
        raise ValueError("Lab run directory is a link")
    root = root.resolve(strict=True)
    output = Path(output)
    target = output.parent.resolve() / output.name
    if target.is_relative_to(root):
        raise ValueError("Bundle output must be outside run directory")
    if os.path.lexists(target):
        raise FileExistsError(target)
    files = sorted(_walk_run_files(root), key=lambda item: (item[1].casefold(), item[1]))
    if not files:
        raise ValueError("Lab run has no exportable evidence files")
    if len(files) > 50_000:
        raise ValueError("Lab run exceeds ZIP member limit")
    entries = []
    total = 0
    for path, relative in files:
        if path.is_symlink() or path.is_junction() or not path.resolve(strict=True).is_relative_to(root):
            raise ValueError(f"Run file moved outside its evidence folder: {relative}")
        size = path.stat().st_size
        total += size
        if size > 128 * 1024 * 1024 or total > 1024 * 1024 * 1024:
            raise ValueError(f"Lab run exceeds archive size limit: {relative}")
        entries.append((path, f"{root.name}/{relative}", size, sha256_file(path)))

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".lab-bundle-", suffix=".zip", dir=target.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for path, member, _, _ in entries:
                archive.write(path, arcname=member)
        verify_zip(temporary, [member for _, member, _, _ in entries], allow_run_files=True,
                   forbidden_values=known_secret_values(project_root))
        with zipfile.ZipFile(temporary, "r") as archive:
            for _, member, size, expected_hash in entries:
                if archive.getinfo(member).file_size != size:
                    raise ValueError(f"Evidence size changed during packaging: {member}")
                with archive.open(member) as handle:
                    if hashlib.file_digest(handle, "sha256").hexdigest() != expected_hash:
                        raise ValueError(f"Evidence changed during packaging: {member}")
        if {rel for _, rel in _walk_run_files(root)} != {rel for _, rel in files}:
            raise ValueError("Lab run evidence list changed during packaging")
        publish_new_file(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target

def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def known_secret_values(root: Path) -> tuple[bytes, ...]:
    """Return secret values from known secret files and credential env vars for in-memory checks."""
    values: set[bytes] = set()
    secret_root = Path(root) / "data" / "secrets"
    if secret_root.is_dir():
        for path in secret_root.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                value = path.read_bytes().strip()
            except OSError:
                continue
            if 8 <= len(value) <= 1024 * 1024:
                values.add(value)
                for encoding in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be"):
                    try:
                        decoded = value.decode(encoding, errors="strict").strip().encode("utf-8")
                    except (UnicodeDecodeError, LookupError):
                        continue
                    if len(decoded) >= 8:
                        values.add(decoded)
    for name, value in os.environ.items():
        if re.search(r"(?i)(?:token|api[_-]?key|secret|password|credential)", name) and len(value) >= 8:
            values.add(value.encode("utf-8", errors="ignore"))
    return tuple(sorted(values, key=len, reverse=True))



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
    yield "# Embedded runtime payload and environment contents omitted; only python313._pth and README_RUNTIME.md are review sources.\n"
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
            listed = relative.as_posix()
            if is_runtime_data_path(relative) and len(relative.parts) > 2 and listed not in included:
                continue
            if is_embedded_python_payload(relative) and not entry.is_dir(follow_symlinks=False):
                continue
            count += 1
            if count > max_entries:
                raise ValueError(f"Tree inventory exceeds max_entries={max_entries}")
            escaped = json.dumps(relative.as_posix(), ensure_ascii=False)
            try:
                if entry.is_symlink() or path.is_junction():
                    yield f"LINK\t{escaped}\n"
                elif entry.is_dir(follow_symlinks=False):
                    if is_excluded_directory(relative):
                        reason = ("generated project temp omitted" if relative.parts and relative.parts[0].casefold() == "tmp"
                                  else "runtime contents omitted" if is_runtime_data_path(relative) or is_embedded_python_path(relative)
                                  else "excluded environment")
                        yield f"DIR\t{escaped}\t[{reason}]\n"
                    else:
                        yield f"DIR\t{escaped}\n"
                        children.append(path)
                elif entry.is_file(follow_symlinks=False):
                    if is_generated_path(relative) or (is_runtime_data_path(relative) and listed not in included):
                        continue
                    kind = "FILE+" if relative.as_posix() in included else "FILE-"
                    yield f"{kind}\t{escaped}\n"
            except OSError as exc:
                raise OSError(f"Cannot inspect {relative}: {exc}") from exc
        stack.extend(reversed(children))


def verify_zip(path: Path, expected_names: list[str], *, allow_run_files: bool = False,
               forbidden_values: Iterable[bytes] = ()) -> None:
    max_entries = 50_000
    max_member_bytes = 128 * 1024 * 1024
    max_total_bytes = 1024 * 1024 * 1024
    with zipfile.ZipFile(path, "r") as archive:
        bad = archive.testzip()
        if bad:
            raise ValueError(f"ZIP CRC failed for {bad}")
        actual = [info.filename for info in archive.infolist()]
        if len(actual) > max_entries:
            raise ValueError(f"ZIP exceeds the {max_entries}-member safety limit")
        if actual != expected_names:
            raise ValueError("ZIP member list differs from expected list")
        folded = [name.casefold() for name in actual]
        if len(set(folded)) != len(folded):
            raise ValueError("ZIP contains duplicate/case-colliding paths")
        total_size = 0
        for info in archive.infolist():
            name = info.filename
            rel = PurePosixPath(name)
            if rel.is_absolute() or ".." in rel.parts or "\\" in name:
                raise ValueError(f"Unsafe ZIP member: {name!r}")
            if (any(part.casefold()=='.git' for part in rel.parts) or is_secret_path(rel) or (not allow_run_files and
                    (is_generated_path(rel) or is_embedded_python_payload(rel) or is_environment_path(rel)
                     or (is_runtime_data_path(rel) and not is_runtime_placeholder(rel))))):
                raise ValueError(f"Blocked ZIP member: {name!r}")
            if info.file_size > max_member_bytes:
                raise ValueError(f"ZIP member exceeds the {max_member_bytes}-byte safety limit: {name!r}")
            total_size += info.file_size
            if total_size > max_total_bytes:
                raise ValueError(f"ZIP exceeds the {max_total_bytes}-byte uncompressed safety limit")
            if info.file_size > 0 and info.file_size / max(1, info.compress_size) > 1000:
                raise ValueError(f"ZIP member has an unsafe compression ratio: {name!r}")
            with archive.open(info, "r") as handle:
                payload = handle.read(max_member_bytes + 1)
                if len(payload) > max_member_bytes:
                    raise ValueError(f"ZIP member exceeds the {max_member_bytes}-byte safety limit: {name!r}")
            if is_nested_archive(rel, payload[:512]):
                raise ValueError(f"Nested archive is not allowed in ZIP member: {name!r}")
            if contains_secret_content(payload, forbidden_values):
                raise ValueError(f"Secret-like credential content detected in ZIP member: {name!r}")
