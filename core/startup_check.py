"""Offline startup diagnostics and narrowly scoped, explicitly requested repairs."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
import time
from pathlib import Path, PureWindowsPath

from core.hf_venv_guard import hf_venv_guard, pending_venv_repair
from core.runtime_contract import RUNTIME_IMPORT_PROBE, RUNTIME_REQUIRED

ROOT = Path(__file__).resolve().parents[1]
HF_MARKER = "qwen4-managed = hf-embedded-v1"


def plain(path: Path) -> bool:
    return path.resolve() == path.absolute() and not path.is_symlink() and not path.is_junction()


def check_runtime(root: Path) -> list[str]:
    runtime = root / "core/python313"
    missing = [n for n in RUNTIME_REQUIRED if not (runtime / n).is_file() or (runtime / n).stat().st_size == 0]
    if not (runtime / "Lib/site-packages").is_dir():
        missing.append("Lib/site-packages")
    if missing:
        return missing
    if tuple(sys.version_info[:3]) != (3, 13, 3) or not sys.flags.isolated or not sys.flags.dont_write_bytecode or "site" in sys.modules:
        return ["ожидается изолированный CPython 3.13.3 с -B"]
    for name in RUNTIME_IMPORT_PROBE.removeprefix("import ").split(", "):
        try:
            importlib.import_module(name)
        except (ImportError, OSError):
            missing.append(f"импорт {name}")
    return missing


def host_plan(root: Path):
    path = root / "data/dev1/host.json"
    if not os.path.lexists(path):
        return None
    if not plain(path):
        raise ValueError("host.json не является обычным файлом проекта")
    raw = path.read_bytes()
    def unique_fields(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("в host.json есть повторяющиеся поля")
            obj[key] = value
        return obj

    obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_fields)
    old = obj.get("v2_root") if isinstance(obj, dict) else None
    if not isinstance(old, str) or not Path(old).is_absolute():
        raise ValueError("в host.json нет абсолютного корня")
    old_root = Path(old).resolve()
    if old_root == root:
        return None
    updated = dict(obj, v2_root=str(root))
    for field in ("server", "shard1", "shard2", "vendor", "nvidia_smi"):
        value = obj.get(field)
        if isinstance(value, str) and Path(value).is_absolute():
            candidate = Path(os.path.normpath(value))
            if candidate.is_relative_to(old_root):
                updated[field] = str(root / candidate.relative_to(old_root))
    return path, raw, json.dumps(updated, ensure_ascii=False, indent=2) + "\n"


def _inspect_moved_hf(path: Path) -> Path:
    from hf_model import _managed_venv_home, _sitecustomize_source, DownloadError

    site = path / "Lib/site-packages/sitecustomize.py"
    required = (path / "pyvenv.cfg", path / "Scripts/python.exe",
                path / "Scripts/python313.dll", path / "Scripts/python313._pth", site)
    if not plain(path) or not path.is_dir() or any(
            not plain(file) or not file.is_file() or file.stat().st_size == 0 for file in required):
        raise ValueError("окружение HF не распознано, повреждено или находится по ссылке")
    try:
        runtime = _managed_venv_home(path)
    except DownloadError as exc:
        raise ValueError("окружение HF не прошло проверку принадлежности") from exc
    if tuple(p.casefold() for p in runtime.parts[-2:]) != ("core", "python313"):
        raise ValueError("базовый Python HF не похож на runtime проекта")
    if site.read_text(encoding="utf-8-sig") != _sitecustomize_source(runtime):
        raise ValueError("sitecustomize среды HF не совпадает с проектным шаблоном")
    return runtime


def venv_plan(root: Path):
    path = root / ".venv/hf"
    if not os.path.lexists(path):
        return None
    if _inspect_moved_hf(path) == (root / "core/python313").resolve():
        return None
    return path


def opencode_plan(root: Path, expected_key: Path | None):
    from opencode_provider import PACKAGE, _parse_config, _config_bytes, default_config_path, key_reference
    if expected_key is None:
        return None  # Authentication is disabled or no trusted key path was supplied.
    if not expected_key.is_absolute():
        raise ValueError("путь ключа из конфигурации не абсолютный")
    path = default_config_path().absolute()
    if not os.path.lexists(path):
        return None
    if not plain(path) or not path.is_file():
        raise ValueError("конфигурация OpenCode находится по ссылке или недоступна")
    raw = _config_bytes(path)
    config, _ = _parse_config(path, raw)
    provider = config.get("providers", {})
    provider = provider.get("qwen4-abl") if isinstance(provider, dict) else None
    if not isinstance(provider, dict) or provider.get("package") != PACKAGE:
        return None
    settings = provider.get("settings")
    if not isinstance(settings, dict) or not re.fullmatch(r"http://(?:localhost|127\.0\.0\.1):[0-9]+/v1", str(settings.get("baseURL"))):
        return None
    prev = settings.get("apiKey")
    if not isinstance(prev, str) or not prev.startswith("{file:") or not prev.endswith("}"):
        return None
    previous_path = Path(prev[6:-1]).expanduser()
    if not previous_path.is_absolute():
        return None
    expected = expected_key
    if previous_path.resolve() == expected.resolve():
        return None
    old_parts = tuple(part.casefold() for part in PureWindowsPath(previous_path).parts)
    relative = expected.relative_to(root) if expected.is_relative_to(root) else None
    suffixes = [("data", "secrets", "api-key.txt")]  # Older managed provider references.
    if relative is not None and len(relative.parts) > 1:
        suffixes.append(tuple(part.casefold() for part in relative.parts))
    if not any(old_parts[-len(suffix):] == suffix for suffix in suffixes):
        return None  # An unrelated user-defined key reference must not be rewritten.
    if not expected.is_file() or not plain(expected):
        return path, raw, None
    new_ref = key_reference(expected)
    # Exact local edit; preserve comments, trailing commas and all other data.
    new_json = json.dumps(new_ref, ensure_ascii=False)
    text = raw.decode("utf-8")  # Keep a potential existing UTF-8 BOM.
    pattern = re.compile(r'("apiKey"\s*:\s*)("(?:[^"\\\r\n]|\\.)*")')
    count = 0

    def replace_ref(match):
        nonlocal count
        try:
            if json.loads(match[2]) == prev:
                count += 1
                return match[1] + new_json
        except ValueError:
            pass  # May be literal text inside a JSONC comment.
        return match[0]

    edited = pattern.sub(replace_ref, text)
    settings["apiKey"] = new_ref
    if count != 1 or _parse_config(path, edited.encode("utf-8"))[0] != config:
        raise ValueError("нельзя однозначно заменить только ссылку на ключ OpenCode")
    return path, raw, edited


def issue(code, message, action=None):
    return {"code": code, "message": message, "action": action}


def audit(root, *, expected_key=None):
    missing = check_runtime(root)
    if missing:
        return {"issues": [issue("runtime", "Embedded Python неполный: " + ", ".join(missing)
                                 + ". Распакуйте полный ZIP репозитория заново. Архив исходников для ревью не содержит runtime.")]}
    issues = []
    pending = os.path.lexists(pending_venv_repair(root))
    if pending:
        issues.append(issue("hf-interrupted", "Переустановка HF не завершена. Если она уже не выполняется, можно вернуть старое окружение без скачивания.", "hf-recover"))
    checks = [
        ("hf", venv_plan, "HF-окружение привязано к старой папке. Можно сохранить его копию и переустановить пакеты."),
        ("host", host_plan, "Dev1 host.json привязан к старому корню. Можно перенести его пути, сохранив параметры."),
        ("opencode", lambda p: opencode_plan(p, expected_key), "OpenCode ссылается на ключ в старой папке. Можно исправить только ссылку."),
    ]
    for kind, probe, message in checks:
        if kind == "hf" and pending:
            continue
        try:
            plan = probe(root)
            if plan is not None:
                if kind == "opencode" and plan[2] is None:
                    issues.append(issue("opencode-key", "OpenCode ссылается на старый ключ; нового в проекте нет. Настройте ключ и повторите синхронизацию."))
                else:
                    issues.append(issue(kind, message, kind))
        except (OSError, ValueError, RuntimeError) as exc:
            issues.append(issue(kind + "-manual", f"{kind}: нужна ручная проверка ({type(exc).__name__})."))
    return {"issues": issues}


def backup_dir(root):
    folder = root / "tmp/startup-backups"
    if not plain(folder):
        raise ValueError("каталог резервных копий находится по ссылке")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def apply_file_plan(root, plan):
    from opencode_provider import atomic_text, _require_unchanged
    if plan is None or plan[2] is None:
        raise ValueError("исправление больше неприменимо")
    path, raw, text = plan
    if not plain(path):
        raise ValueError("файл подменён ссылкой")
    _require_unchanged(path, raw)
    saved = backup_dir(root) / f"{path.name}-{time.time_ns()}.bak"
    with saved.open("xb") as backup:
        backup.write(raw)
    atomic_text(path, text, before_replace=lambda: _require_unchanged(path, raw))
    return saved


def _finish_hf_transaction(pending: Path, folder: Path, label: str):
    # Rename the journal and its contents together; a process dying here
    # leaves either a recoverable transaction or an archived backup, never neither.
    archive = folder / f"hf-{label}-{time.time_ns()}"
    pending.rename(archive)
    return archive


def _recover_hf_locked(root: Path, pending: Path, folder: Path):
    path = root / ".venv/hf"
    original = pending / "original"
    interrupted = pending / "interrupted"
    if not plain(pending) or not pending.is_dir():
        raise ValueError("небезопасный путь незавершённой операции HF")
    if set(p.name for p in pending.iterdir()) - {"original", "interrupted"}:
        raise ValueError("неизвестное содержимое незавершённой операции HF")
    if os.path.lexists(original):
        # До первого переименования проверяем весь обязательный набор original.
        _inspect_moved_hf(original)
        if os.path.lexists(path):
            if not plain(path) or not path.is_dir() or os.path.lexists(interrupted):
                raise ValueError("конфликт путей восстановления HF; ничего не удалено")
            path.rename(interrupted)
        original.rename(path)
    elif venv_plan(root) is None:
        # An interrupted in-place reinstall (before moving the old venv or just
        # after restoring it) may have a valid environment at the current path.
        from hf_model import _assert_managed_venv, DownloadError
        try:
            _assert_managed_venv(path)
        except DownloadError as exc:
            raise ValueError("в незавершённой операции не найдено старое окружение HF") from exc
    return _finish_hf_transaction(pending, folder, "recovered")


def recover_hf(root: Path):
    with hf_venv_guard(root):
        return _recover_hf_locked(root, pending_venv_repair(root), backup_dir(root))


def repair_hf(root, prepare=None, finish=None):
    """Replace the moved interpreter offline before any package subprocess writes."""
    from hf_model import create_embedded_venv, _validate_venv_runtime
    with hf_venv_guard(root):
        pending = pending_venv_repair(root)
        if os.path.lexists(pending):
            raise ValueError("сначала восстановите незавершённое окружение HF")
        path = venv_plan(root)
        if path is None:
            raise ValueError("перенесённое окружение HF не найдено")
        folder = backup_dir(root)
        pending.mkdir()
        # The directory name itself is the durable journal, with no mutable
        # manifest to corrupt. All moves stay inside the project filesystem.
        try:
            path.rename(pending / "original")
            if prepare is None:
                create_embedded_venv(path)
                _validate_venv_runtime(path)
            else:
                prepare()
        except BaseException:
            _recover_hf_locked(root, pending, folder)
            raise
        saved = _finish_hf_transaction(pending, folder, "before-move") / "original"
        if finish is not None:
            finish(saved)
        return saved


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("check", "host", "hf", "hf-recover", "opencode"))
    cli.add_argument("--api-key-file", type=Path)
    args = cli.parse_args(argv)
    if args.action == "check":
        print(json.dumps(audit(ROOT, expected_key=args.api_key_file), ensure_ascii=True))
        return 0
    try:
        if check_runtime(ROOT):
            raise ValueError("сначала восстановите embedded Python")
        if args.action == "hf":
            from hf_model import setup_venv
            def install_packages(saved):
                # Archive the original before pip can write. The same lock is
                # held through setup, but an interrupted pip cannot strand it.
                print(f"[OK] Старое окружение сохранено: {saved}", flush=True)
                setup_venv()

            saved = repair_hf(ROOT, finish=install_packages)
        elif args.action == "hf-recover":
            saved = recover_hf(ROOT)
        else:
            plan = host_plan(ROOT) if args.action == "host" else opencode_plan(ROOT, args.api_key_file)
            saved = apply_file_plan(ROOT, plan)
        print(f"[PASS] Исправлено. Резервная копия: {saved}")
        return 0
    except Exception as exc:
        # Never echo third-party config contents or raw credentials.
        print(f"[ERROR] Не удалось применить исправление ({type(exc).__name__}). "
              "Проверьте журнал и сохранённые резервные копии.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

