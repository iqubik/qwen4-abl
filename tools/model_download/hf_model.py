#!/usr/bin/env python3
"""Project-local Hugging Face environment and LM Studio model downloader.

All project scripts are launched by core/python313/python.exe with -B.
The HF environment is a real, isolated Windows environment derived from that
embedded runtime and lives only under .venv/hf. No machine-wide Python or HF
installation is inspected, modified, or used.
"""
from __future__ import annotations
from core.hf_venv_guard import HfEnvironmentBusy, hf_venv_guard, pending_venv_repair
from core.runtime_contract import RUNTIME_REQUIRED
from core.qwen_console import print_console

import argparse
import base64
from contextlib import contextmanager
import hashlib
from fnmatch import fnmatchcase
from dataclasses import dataclass
import json
import os
import re
import shutil
import subprocess
import struct
import sys
import tempfile
import time
from pathlib import Path

def _strip_windows_extended_prefix(value: str) -> str:
    """Return a normal Win32 path when it fits MAX_PATH.

    pathlib.resolve() can return ``\\\\?\\`` paths on Windows. Those are valid
    filesystem paths, but passing one as argv[0] makes CreateProcess parse it
    as a command-line module name instead of lpApplicationName. For ordinary
    repository paths (< MAX_PATH), use the equivalent DOS/UNC spelling.
    """
    if os.name != "nt":
        return value
    if value.startswith("\\\\?\\UNC\\"):
        plain = "\\\\" + value[8:]
        return plain if len(plain) < 260 else value
    if value.startswith("\\\\?\\"):
        plain = value[4:]
        return plain if len(plain) < 260 else value
    return value


def _resolved_local_path(path: str | Path) -> Path:
    return Path(_strip_windows_extended_prefix(str(Path(path).resolve())))


def _path_key(path: str | Path | None) -> str:
    if not path:
        return ""
    return _strip_windows_extended_prefix(str(Path(path).resolve())).casefold()


ROOT = _resolved_local_path(Path(__file__).resolve().parents[2])
CONFIG = ROOT / "config" / "qwen4.psd1"
RUNTIME_DIR = ROOT / "core" / "python313"
BASE_PYTHON = RUNTIME_DIR / "python.exe"
HF_VENV = ROOT / ".venv" / "hf"
HF_CLI_SCRIPT = ROOT / "tools" / "model_download" / "hf_cli.py"
PROJECT_TEMP = _resolved_local_path(os.environ.get("QWEN_PROJECT_TEMP", ROOT / "tmp" / "runtime"))
if not PROJECT_TEMP.is_relative_to(_resolved_local_path(ROOT / "tmp")):
    raise RuntimeError("QWEN_PROJECT_TEMP must stay inside the repository tmp directory")
PROJECT_TEMP.mkdir(parents=True, exist_ok=True)
os.environ["QWEN_PROJECT_TEMP"] = str(PROJECT_TEMP)
for _temp_name in ("TEMP", "TMP", "TMPDIR"):
    os.environ[_temp_name] = str(PROJECT_TEMP)
tempfile.tempdir = str(PROJECT_TEMP)
GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py"
VENV_MARKER = "qwen4-managed = hf-embedded-v1"
SITE_CUSTOMIZE_MARKER = "# qwen4-managed-hf-prefix-v1"

REPO_ID = "SC117/Qwen4-35B-A3B-abliterated-UD-GGUF"
SOURCE_SUBDIR = "UD-IQ4_XS"
# Publisher SHA256SUMS.txt at this revision locks the exact model and vision files.
MODEL_REVISION = "adc42b50ad912f36717a5c8836bd1922a18caac7"
EXPECTED_SHA256 = {
    "shard1": "7cfc30e5159a67346061c2084cf4e65f068b2b0ad17c12f255903767acdf317f",
    "shard2": "419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4",
}
EXPECTED_SIZES = {
    "shard1": 20_516_282_464,
    "shard2": 11_520_258_240,
}


class DownloadError(RuntimeError):
    pass


def configured_value(name: str, config_path: Path | None = None, *, default=None) -> str:
    config_path = config_path or CONFIG
    text = config_path.read_text(encoding="utf-8-sig")
    match = re.search(r"^\s*" + re.escape(name) + r"\s*=\s*\"([^\"]*)\"", text, re.M)
    if not match:
        if default is not None and not re.search(r"^\s*" + re.escape(name) + r"\s*=", text, re.M):
            return default
        raise DownloadError(f"Не найден параметр {name} в {config_path}")
    value = match.group(1)
    value = re.sub(r"%([^%]+)%", lambda m: os.environ.get(m.group(1), m.group(0)), value)
    if re.search(r"%[^%]+%", value):
        raise DownloadError(f"Не удалось раскрыть переменную окружения в {name}: {value}")
    return value


def model_paths(config_path: Path | None = None) -> tuple[Path, str, str]:
    config_path = config_path or CONFIG
    target = Path(configured_value("ModelDirectory", config_path)).expanduser()
    if not target.is_absolute():
        target = (ROOT / target).resolve()
    shard1 = configured_value("Shard1", config_path)
    shard2 = configured_value("Shard2", config_path)
    if Path(shard1).name != shard1 or Path(shard2).name != shard2 or shard1 == shard2:
        raise DownloadError("Некорректные имена GGUF shard в конфигурации")
    return target, shard1, shard2


EXTRAS = {
    "VisionProjector": (REPO_ID, "mmproj-BF16.gguf", 902822144,
                        "db3ccef727493272bd338ca87a3e186caaf5fe442118de1c561f7e07ac15a70e"),
    "UpstreamLora": ("LPFchan/Qwen4-35B-A3B-Multilingual-Fix-LoRA",
                     "qwen4-35b-a3b-multilingual-fix.gguf", 18527744,
                     "b126f7b39ce909caab34ba9ab9eb5eb5d69d360bbd56f5367326f49e48979554"),
}


@dataclass(frozen=True)
class ModelFile:
    key: str
    repo: str
    remote: str
    path: Path
    size: int
    sha256: str = ""

    def valid(self, path: Path, *, check_sha256: bool = True) -> bool:
        if not path.is_file() or path.stat().st_size != self.size:
            return False
        if not self.sha256 or not check_sha256:
            return True
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == self.sha256


def current_files():
    target, first, second = model_paths()
    files = [ModelFile(key, REPO_ID, f"{SOURCE_SUBDIR}/{name}", target / name, EXPECTED_SIZES[key], EXPECTED_SHA256[key])
             for key, name in (("shard1", first), ("shard2", second))]
    for key, (repo, name, size, digest) in EXTRAS.items():
        if key == "UpstreamLora" and configured_value("ActiveBackend", default="lmstudio").lower() != "upstream":
            continue
        value = configured_value(key, default="")
        if not value:
            continue
        path = ROOT / value
        if path != target / name:
            raise DownloadError(f"{key}: автоматическая установка поддерживает только {target / name}")
        files.append(ModelFile(key, repo, name, path, size, digest))
    if len({item.path for item in files}) != len(files):
        raise DownloadError("Пути компонентов GGUF совпадают")
    return target, files


def embedded_python() -> Path:
    return BASE_PYTHON


def hf_venv() -> Path:
    """The only HF environment managed by this repository."""
    return HF_VENV


def venv_python(venv: Path | None = None) -> Path:
    venv = venv or hf_venv()
    windows_path = venv / "Scripts" / "python.exe"
    if os.name == "nt" or windows_path.is_file():
        return windows_path
    return venv / "bin" / "python"


def _venv_scripts(venv: Path) -> Path:
    if os.name == "nt" or (venv / "Scripts").is_dir():
        return venv / "Scripts"
    return venv / "bin"


def _pe_machine(path: Path) -> int | None:
    """Read the PE COFF machine field without executing an untrusted binary."""
    try:
        with path.open("rb") as stream:
            dos = stream.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return None
            pe_offset = struct.unpack_from("<I", dos, 0x3C)[0]
            if pe_offset < 64 or pe_offset > 16 * 1024 * 1024:
                return None
            stream.seek(pe_offset)
            header = stream.read(6)
            if len(header) != 6 or header[:4] != b"PE\0\0":
                return None
            return struct.unpack_from("<H", header, 4)[0]
    except (OSError, struct.error):
        return None


def _runtime_pe_problems(runtime_dir: Path) -> list[str]:
    """The shipped runtime is Windows AMD64; reject placeholders/corrupt PE files."""
    problems = []
    for name in ("python.exe", "pythonw.exe", "python3.dll", "python313.dll",
                 "vcruntime140.dll", "vcruntime140_1.dll"):
        path = runtime_dir / name
        if not path.is_file():
            continue
        machine = _pe_machine(path)
        if machine != 0x8664:
            actual = "not a valid PE image" if machine is None else f"PE machine 0x{machine:04X}"
            problems.append(f"{name} ({actual}; expected AMD64 0x8664)")
    return problems


def runtime_status() -> dict:
    missing = [name for name in RUNTIME_REQUIRED if not (RUNTIME_DIR / name).is_file()]
    site_packages = RUNTIME_DIR / "Lib" / "site-packages"
    if not site_packages.is_dir():
        missing.append("Lib/site-packages")
    invalid = _runtime_pe_problems(RUNTIME_DIR)
    invalid.extend(name for name in RUNTIME_REQUIRED if name not in missing and (RUNTIME_DIR/name).stat().st_size == 0)
    pth = RUNTIME_DIR / "python313._pth"
    pth_text = pth.read_text(encoding="utf-8-sig") if pth.is_file() else ""
    normalized_pth = pth_text.replace("\\", "/").casefold()
    isolated = (
        pth.is_file() and "python313.zip" in normalized_pth
        and "lib/site-packages" in normalized_pth
        and "import site" not in normalized_pth
    )
    return {
        "path": str(BASE_PYTHON),
        "version": "3.13.3",
        "exists": BASE_PYTHON.is_file(),
        "valid": not missing and not invalid and isolated,
        "missing": missing,
        "invalid": invalid,
        "isolated_pth": isolated,
    }


def _stdout(result) -> str:
    value = getattr(result, "stdout", "")
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")


def _pip_environment() -> dict[str, str]:
    # Настройки pip пользователя могут вывести установку за пределы .venv/hf.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PIP_")}
    env["PIP_CONFIG_FILE"] = os.devnull
    return env


def _run_probe(command: list[str], runner=subprocess.run, *, timeout: int = 30, env=None):
    # subprocess on Windows places argv[0] in CreateProcess' command line when
    # executable= is omitted. A short ``\\?\`` path is not a valid DOS module
    # token there and can trigger the misleading "16-bit application" dialog.
    # Normalize only the executable token; script/data arguments remain intact.
    command = [os.fspath(item) for item in command]
    if command and os.name == "nt":
        command[0] = _strip_windows_extended_prefix(command[0])
    try:
        return runner(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                      text=True, check=False, timeout=timeout, **({"env": env} if env is not None else {}))
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(command, 127, stdout=str(exc))


def _python_package_version(python: Path, runner=subprocess.run) -> str | None:
    result = _run_probe([
        str(python), "-I", "-B", "-c",
        "import importlib.metadata as m; print(m.version('huggingface_hub'))",
    ], runner)
    if result.returncode != 0:
        return None
    values = _stdout(result).strip().splitlines()
    return values[-1] if values else None


def _venv_probe(venv: Path, runner=subprocess.run) -> dict | None:
    script = (
        "import json,sys; "
        "print(json.dumps({'executable':sys.executable,'version':list(sys.version_info[:3]),"
        "'prefix':sys.prefix,'base_prefix':sys.base_prefix,"
        "'base_executable':getattr(sys,'_base_executable',None),"
        "'home':getattr(sys,'_home',None),"
        "'isolated':sys.flags.isolated,'no_user_site':sys.flags.no_user_site,"
        "'dont_write_bytecode':sys.flags.dont_write_bytecode,"
        "'path':sys.path}))"
    )
    result = _run_probe([str(venv_python(venv)), "-I", "-B", "-c", script], runner)
    if result.returncode != 0:
        return None
    try:
        return json.loads(_stdout(result).strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None


def _cli_probe(venv: Path, runner=subprocess.run) -> dict:
    command = [str(venv_python(venv)), "-I", "-B", str(HF_CLI_SCRIPT), "--help"]
    result = _run_probe(command, runner)
    output = _stdout(result)
    usable = result.returncode == 0 and re.search(r"\bdownload\b", output, re.I) is not None
    return {
        "path": str(HF_CLI_SCRIPT),
        "python": str(venv_python(venv)),
        "usable": usable,
        "returncode": result.returncode,
        "summary": output.splitlines()[0][:240] if output.splitlines() else "",
    }


def _sitecustomize_source(runtime_dir: Path) -> str:
    """Correct CPython 3.13's base prefix after its venv and _pth initialization.

    In this embedded layout, python313._pth sits beside the copied DLL and takes
    precedence over pyvenv.cfg's home for initial path configuration. site.py
    still reads pyvenv.cfg, sets sys._home and sys.prefix, and then imports this
    file. We verify those values before restoring the semantically correct base
    prefixes for sysconfig/pip; no sys.path entries or package visibility change.
    """
    expected_home = repr(str(_resolved_local_path(runtime_dir)))
    return (
        f"{SITE_CUSTOMIZE_MARKER}\n"
        "from pathlib import Path as _Path\n"
        "import sys as _sys\n"
        "def _qwen_path_key(value):\n"
        "    result = str(_Path(value).resolve())\n"
        "    if result.startswith('\\\\\\\\?\\\\UNC\\\\'):\n"
        "        result = '\\\\\\\\' + result[8:]\n"
        "    elif result.startswith('\\\\\\\\?\\\\'):\n"
        "        result = result[4:]\n"
        "    return result.casefold()\n"
        f"_expected_home = {expected_home}\n"
        "_actual_home = getattr(_sys, '_home', None)\n"
        "if not _actual_home or _qwen_path_key(_actual_home) != _qwen_path_key(_expected_home):\n"
        "    raise RuntimeError('Qwen4 HF venv: pyvenv.cfg home mismatch')\n"
        "_expected_venv = _Path(__file__).resolve().parents[2]\n"
        "if _qwen_path_key(_sys.prefix) != _qwen_path_key(_expected_venv) or _qwen_path_key(_sys.exec_prefix) != _qwen_path_key(_expected_venv):\n"
        "    raise RuntimeError('Qwen4 HF venv: sys.prefix mismatch')\n"
        "_sys.base_prefix = str(_expected_home)\n"
        "_sys.base_exec_prefix = str(_expected_home)\n"
    )


def _managed_venv_home(venv: Path) -> Path:
    # Владелец и назначение должны подтверждаться однозначными строками, не подстрокой.
    cfg = venv / "pyvenv.cfg"
    config = {}
    identity_keys = {"qwen4-managed", "home", "include-system-site-packages"}
    for line in cfg.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")) or "=" not in stripped:
            continue
        name, value = (part.strip() for part in stripped.split("=", 1))
        key = name.casefold()
        if key in identity_keys:
            if key in config:
                raise DownloadError(f"Отказ: повторяющееся поле {name} в pyvenv.cfg: {venv}")
            config[key] = value
    if config.get("qwen4-managed") != "hf-embedded-v1":
        raise DownloadError(f"Отказ: отсутствует маркер управления HF venv: {venv}")
    if config.get("include-system-site-packages") != "false":
        raise DownloadError(f"Отказ: HF venv не изолирован от системных site-packages: {venv}")
    home = Path(config.get("home", ""))
    if not home.is_absolute():
        raise DownloadError(f"Отказ: HF venv не содержит абсолютный путь к runtime: {venv}")
    return home.resolve()


def _assert_managed_venv(venv: Path) -> None:
    if venv.is_symlink() or bool(getattr(venv, "is_junction", lambda: False)()):
        raise DownloadError(f"Отказ: путь HF venv является symlink/junction и не будет удалён: {venv}")
    if venv.name.casefold() != "hf" or venv.parent.name.casefold() != ".venv":
        raise DownloadError(f"Отказ: неожиданный путь HF venv: {venv}")
    cfg = venv / "pyvenv.cfg"
    py = venv_python(venv)
    pth = _venv_scripts(venv) / "python313._pth"
    sitecustomize = venv / "Lib" / "site-packages" / "sitecustomize.py"
    if not cfg.is_file() or not py.is_file() or not pth.is_file() or not sitecustomize.is_file():
        raise DownloadError(f"Отказ: {venv} не распознан как HF embedded venv. Ничего не удалено.")
    if sitecustomize.is_symlink() or sitecustomize.read_text(encoding="utf-8-sig") != _sitecustomize_source(RUNTIME_DIR):
        raise DownloadError(f"Отказ: sitecustomize HF venv изменён или не соответствует embedded runtime: {venv}")
    if _managed_venv_home(venv) != Path(_resolved_local_path(RUNTIME_DIR)).resolve():
        raise DownloadError(f"Отказ: HF venv использует неизвестный базовый runtime: {venv}")
    resolved = venv.resolve()
    if resolved in (Path(resolved.anchor), Path.home().resolve(), ROOT.resolve()):
        raise DownloadError(f"Отказ: небезопасный путь для удаления: {resolved}")


def create_embedded_venv(venv: Path, *, runtime_dir: Path | None = None,
                        windows: bool | None = None, copy_file=shutil.copy2) -> Path:
    """Create an isolated venv around the embedded runtime without system Python.

    The embeddable distribution intentionally omits venv/ensurepip. We create
    the standard Windows venv layout ourselves, copy its launcher and DLL,
    and give that launcher a venv-specific _pth file. The base runtime's
    python313._pth remains untouched and never imports site.
    """
    runtime_dir = _resolved_local_path(runtime_dir or RUNTIME_DIR)
    windows = (os.name == "nt") if windows is None else windows
    if not windows:
        raise DownloadError("Создание HF embedded venv поддерживается в Windows.")
    missing = [name for name in RUNTIME_REQUIRED if not (runtime_dir / name).is_file()]
    if missing:
        raise DownloadError("Embedded Python неполный; отсутствуют: " + ", ".join(missing))
    invalid = _runtime_pe_problems(runtime_dir)
    if invalid:
        raise DownloadError("Embedded Python содержит недопустимые бинарники: " + ", ".join(invalid))
    if venv.exists():
        raise DownloadError(f"Отказ: каталог HF venv уже существует: {venv}")

    temporary = venv.with_name(f".{venv.name}.creating-{os.getpid()}-{time.time_ns()}")
    scripts = temporary / "Scripts"
    site_packages = temporary / "Lib" / "site-packages"
    try:
        scripts.mkdir(parents=True, exist_ok=False)
        site_packages.mkdir(parents=True, exist_ok=False)
        (site_packages / "sitecustomize.py").write_text(
            _sitecustomize_source(runtime_dir), encoding="utf-8"
        )

        for name in ("python.exe", "pythonw.exe", "python3.dll", "python313.dll",
                     "vcruntime140.dll", "vcruntime140_1.dll"):
            copy_file(runtime_dir / name, scripts / name)

        relative_runtime = Path(os.path.relpath(runtime_dir, scripts))
        pth_lines = [
            str(relative_runtime / "python313.zip"),
            str(relative_runtime),
            "import site",
        ]
        (scripts / "python313._pth").write_text("\n".join(pth_lines) + "\n", encoding="ascii")

        cfg = (
            f"home = {_resolved_local_path(runtime_dir)}\n"
            "include-system-site-packages = false\n"
            "version = 3.13.3\n"
            f"executable = {_resolved_local_path(runtime_dir / 'python.exe')}\n"
            f"{VENV_MARKER}\n"
        )
        (temporary / "pyvenv.cfg").write_text(cfg, encoding="utf-8")
        venv.parent.mkdir(parents=True, exist_ok=True)
        os.replace(temporary, venv)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return venv


def _validate_venv_runtime(venv: Path, runner=subprocess.run) -> dict:
    probe = _venv_probe(venv, runner)
    if not probe:
        raise DownloadError("HF venv не запускается через встроенный Python.")
    expected_python = _path_key(venv_python(venv))
    expected_prefix = _path_key(venv)
    expected_base = _path_key(RUNTIME_DIR)
    actual_python = _path_key(probe.get("executable"))
    actual_prefix = _path_key(probe.get("prefix"))
    actual_base = _path_key(probe.get("base_prefix"))
    actual_home = _path_key(probe.get("home"))
    actual_base_executable = _path_key(probe.get("base_executable"))
    expected_base_executable = _path_key(BASE_PYTHON)
    site_path = _path_key(venv / "Lib" / "site-packages")
    paths = [_path_key(item) for item in probe.get("path", [])]
    if actual_python != expected_python:
        raise DownloadError("HF venv запустил не собственный python.exe.")
    if probe.get("version") != [3, 13, 3]:
        raise DownloadError("HF venv запущен не на точной версии embedded CPython 3.13.3.")
    if actual_prefix != expected_prefix:
        raise DownloadError(
            "Embedded HF Python не распознал pyvenv.cfg: sys.prefix не указывает на .venv/hf. "
            "Пакеты не устанавливались."
        )
    if actual_home != expected_base:
        raise DownloadError(
            "HF venv не подтвердил home из pyvenv.cfg: "
            f"actual={probe.get('home')!r}; expected={str(RUNTIME_DIR.resolve())!r}."
        )
    if actual_base_executable != expected_base_executable:
        raise DownloadError(
            "HF venv использует неожиданный базовый executable: "
            f"actual={probe.get('base_executable')!r}; expected={str(BASE_PYTHON.resolve())!r}."
        )
    if actual_base != expected_base:
        raise DownloadError(
            "HF venv не нормализовал base_prefix после site initialization: "
            f"actual={probe.get('base_prefix')!r}; expected={str(RUNTIME_DIR.resolve())!r}; "
            f"home={probe.get('home')!r}; base_executable={probe.get('base_executable')!r}."
        )
    if not any(item == site_path for item in paths):
        raise DownloadError("HF venv не добавил собственный Lib/site-packages в sys.path.")
    if any("site-packages" in item and item != site_path for item in paths):
        raise DownloadError("HF venv видит посторонний site-packages; установка остановлена.")
    if probe.get("isolated") != 1 or probe.get("no_user_site") != 1 or probe.get("dont_write_bytecode") != 1:
        raise DownloadError("HF venv не подтвердил isolated/no-user-site/-B режим.")
    return probe


def _powershell_executable() -> str:
    for name in ("powershell.exe", "pwsh.exe", "powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    raise DownloadError("Для безопасной загрузки bootstrap pip требуется Windows PowerShell или PowerShell 7.")


def _download_get_pip(destination: Path, *, runner=subprocess.run) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    powershell = _powershell_executable()
    escaped = str(destination.resolve()).replace("'", "''")
    command = (
        "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; "
        "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; "
        f"Invoke-WebRequest -UseBasicParsing -Uri '{GET_PIP_URL}' -OutFile '{escaped}'"
    )
    encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    result = _run_probe([powershell, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass",
                         "-EncodedCommand", encoded], runner, timeout=180)
    if result.returncode != 0 or not destination.is_file() or destination.stat().st_size < 100_000:
        destination.unlink(missing_ok=True)
        raise DownloadError(
            "Не удалось получить официальный bootstrap pip с bootstrap.pypa.io: "
            + _stdout(result)[-1200:]
        )
    return destination


def _ensure_pip(venv: Path, *, runner=subprocess.run) -> None:
    py = venv_python(venv)
    probe = _run_probe([str(py), "-I", "-B", "-m", "pip", "--version"], runner)
    if probe.returncode == 0:
        return
    bootstrap_dir = hf_venv().parent / "bootstrap"
    get_pip = bootstrap_dir / "get-pip.py"
    try:
        _download_get_pip(get_pip, runner=runner)
        result = _run_probe([str(py), "-I", "-B", str(get_pip)], runner, timeout=600, env=_pip_environment())
        if result.returncode != 0:
            raise DownloadError("Bootstrap pip завершился ошибкой: " + _stdout(result)[-2000:])
    finally:
        get_pip.unlink(missing_ok=True)
        try:
            bootstrap_dir.rmdir()
        except OSError:
            pass
    check = _run_probe([str(py), "-I", "-B", "-m", "pip", "--version"], runner)
    if check.returncode != 0:
        raise DownloadError("pip не появился в изолированном HF venv.")


def inspect_installation(*, runner=subprocess.run, verify_hashes: bool = False) -> dict:
    """Inspect only the embedded runtime, project HF venv and configured model."""
    venv = hf_venv()
    py = venv_python(venv)
    project = {
        "path": str(venv), "exists": venv.exists(), "valid_venv": False,
        "python": str(py), "python_exists": py.is_file(),
        "package_version": None, "cli": None, "state": "absent",
    }
    if os.path.lexists(pending_venv_repair(ROOT)):
        project["state"] = "repair_pending"
        project["error"] = "Незавершённое восстановление HF: откройте R в главном меню."
    elif venv.exists():
        is_link = venv.is_symlink() or bool(getattr(venv, "is_junction", lambda: False)())
        if is_link:
            project["state"] = "unsafe_symlink"
        elif not (venv / "pyvenv.cfg").is_file() or not py.is_file():
            project["state"] = "invalid_directory"
        else:
            try:
                _assert_managed_venv(venv)
                _validate_venv_runtime(venv, runner)
            except (DownloadError,OSError,UnicodeError) as exc:
                project["state"] = "invalid_runtime"
                project["error"] = str(exc)
            else:
                project["valid_venv"] = True
                project["python_version"] = "3.13.3"
                project["package_version"] = _python_package_version(py, runner)
                project["cli"] = _cli_probe(venv, runner)
                if project["package_version"] and project["cli"]["usable"]:
                    project["state"] = "ready"
                elif project["package_version"] or project["cli"]["returncode"] == 0:
                    project["state"] = "incomplete"
                else:
                    project["state"] = "venv_without_hf"

    try:
        target, components = current_files()
        stage = target / ".hf-qwen4-download"
        pending = ("fetching" if os.path.lexists(stage / "fetching.json") else
                   "publication" if os.path.lexists(stage / "publication.json") else None)
        first_plan = _model_fingerprint(components) if verify_hashes else None
        files = [{"key": item.key, "name": item.path.name, "path": str(item.path),
                  "exists": item.path.is_file(), "repo": item.repo,
                  "actual_bytes": item.path.stat().st_size if item.path.is_file() else None,
                  "expected_bytes": item.size,
                  "verification": "sha256" if verify_hashes or item.key not in EXPECTED_SIZES else "size",
                  "valid": item.valid(item.path, check_sha256=verify_hashes or item.key not in EXPECTED_SIZES)}
                 for item in components]
        if first_plan is not None and _model_fingerprint(components) != first_plan:
            raise DownloadError("Файлы модели изменились во время сверки SHA-256. Повторите проверку.")
        model_state = "installed" if all(f["valid"] for f in files) else (
            "partial_or_invalid" if any(f["exists"] for f in files) else "missing")
        if pending == "publication":
            model_state = "publication_pending"
        model = {"target": str(target), "publication_pending": pending, "plan_fingerprint": first_plan, "state": model_state, "files": files,
                 "total_expected_bytes": sum(item.size for item in components)}
    except (OSError, DownloadError) as exc:
        model = {"target": None, "state": "config_error", "error": str(exc), "files": []}

    return {
        "schema": "qwen4-hf-manager-v2",
        "embedded_runtime": runtime_status(),
        "project_venv": project,
        "model": model,
    }


def uninstall_venv() -> dict:
    """Remove only .venv/hf; never touch system Python, HF cache or model files."""
    venv = hf_venv()
    if not venv.exists():
        return {"status": "already_absent", "path": str(venv)}
    _assert_managed_venv(venv)
    shutil.rmtree(venv)
    return {"status": "removed", "path": str(venv)}


def setup_venv(*, runner=subprocess.run, windows: bool | None = None) -> Path:
    windows = (os.name == "nt") if windows is None else windows
    if not windows:
        raise DownloadError("HF embedded venv предназначен для Windows.")
    runtime = runtime_status()
    if not runtime["valid"]:
        details = [*runtime.get("missing", []), *runtime.get("invalid", [])]
        if not runtime.get("isolated_pth", False):
            details.append("python313._pth isolation contract")
        raise DownloadError("Embedded Python не прошёл проверку: " + ", ".join(details))
    venv = hf_venv()
    venv.parent.mkdir(parents=True, exist_ok=True)
    created = not venv.exists()
    if created:
        create_embedded_venv(venv, windows=windows)
    else:
        _assert_managed_venv(venv)
    try:
        _validate_venv_runtime(venv, runner)
        _ensure_pip(venv, runner=runner)
        py = venv_python(venv)
        result = _run_probe([str(py), "-I", "-B", "-m", "pip", "install",
                             "--disable-pip-version-check", "--upgrade",
                             "huggingface_hub", "hf_xet"], runner, timeout=1800, env=_pip_environment())
        if result.returncode != 0:
            raise DownloadError(
                "Установка huggingface_hub / hf_xet завершилась с ошибкой: "
                + _stdout(result)[-2500:]
            )
        if not _python_package_version(py, runner):
            raise DownloadError("huggingface_hub не обнаружен после установки.")
        cli = _cli_probe(venv, runner)
        if not cli["usable"]:
            raise DownloadError("HF CLI не прошёл проверку через embedded HF venv: " + cli["summary"])
        return HF_CLI_SCRIPT
    except BaseException:
        if created and venv.exists():
            shutil.rmtree(venv, ignore_errors=True)
        raise


def reinstall_venv(*, runner=subprocess.run) -> dict:
    """Replace only the managed embedded HF venv; restore it if reinstall fails."""
    venv = hf_venv()
    if not os.path.lexists(venv):
        hf = setup_venv(runner=runner)
        return {"status": "reinstalled", "path": str(venv), "hf": str(hf)}
    from core.startup_check import backup_dir, plain, _inspect_moved_hf, _recover_hf_locked, _finish_hf_transaction
    _assert_managed_venv(venv)
    try:
        # Не убирать активный venv, если исходник не сможет пройти тот же
        # контракт, которым пользуется rollback.
        _inspect_moved_hf(venv)
    except (OSError,ValueError) as exc:
        raise DownloadError(f"Действующее окружение нельзя безопасно перенести для отката: {exc}") from exc
    pending = pending_venv_repair(ROOT)
    if not plain(pending) or os.path.lexists(pending):
        raise DownloadError("Сначала завершите восстановление HF через R в главном меню.")
    archive = backup_dir(ROOT)
    pending.mkdir()
    try:
        venv.rename(pending / "original")
        hf = setup_venv(runner=runner)
    except BaseException:
        _recover_hf_locked(ROOT, pending, archive)
        raise
    saved = _finish_hf_transaction(pending, archive, "before-reinstall") / "original"
    return {"status": "reinstalled", "path": str(venv), "hf": str(hf), "backup": str(saved)}


def _validate_hf_request(repo_id: str, patterns: list[str], max_workers: int):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*", repo_id):
        raise DownloadError("repo-id должен иметь формат owner/repository")
    if not patterns or any(not p or p.startswith(("/", "\\")) or "\\" in p or ":" in p or ".." in Path(p).parts for p in patterns):
        raise DownloadError("Нужны безопасные относительные --include patterns")
    if not 1 <= max_workers <= 8:
        raise DownloadError("max-workers должен быть от 1 до 8")


def _run_hf(repo_id: str, patterns: list[str], *, local_dir: Path | None,
            dry_run: bool, max_workers: int, venv: Path | None = None,
            revision: str | None = None, force: bool = False, runner=subprocess.run) -> subprocess.CompletedProcess:
    _validate_hf_request(repo_id, patterns, max_workers)
    venv = venv or hf_venv()
    # huggingface_hub's `hf download --include` accepts one pattern per
    # option occurrence. Passing `--include pattern1 pattern2` makes the
    # second pattern a positional filename; the CLI then ignores --include
    # entirely and downloads only that one explicitly named file. Repeat the
    # option so every requested pattern remains a filter, never a filename.
    command = [str(venv_python(venv)), "-I", "-B", str(HF_CLI_SCRIPT),
               "download", repo_id]
    if revision:
        command.extend(["--revision", revision])
    for pattern in patterns:
        command.extend(["--include", pattern])
    command.extend(["--max-workers", str(max_workers)])
    if force:
        command.append("--force-download")
    if dry_run:
        command.append("--dry-run")
    elif local_dir is not None:
        command += ["--local-dir", str(local_dir)]
    return runner(command, check=False)


@contextmanager
def _publication_guard(target: Path):
    # The kernel releases this lock if the process dies. Never unlink the guard:
    # another process may already hold a handle to the same file.
    guard = target / ".hf-qwen4-download.guard"
    _check_plain(guard, directory=False)
    with guard.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                # Windows supports locking a byte beyond EOF.
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise DownloadError(f"Другая загрузка держит блокировку: {guard}") from exc
        legacy = target / ".hf-qwen4-download.lock"
        if os.path.lexists(legacy):
            raise DownloadError(f"Остался lock предыдущей версии: {legacy}. Сначала проверьте процесс и резервные копии вручную.")
        yield


def _check_plain(path: Path, *, directory: bool):
    if not os.path.lexists(path):
        return
    if path.is_symlink() or path.is_junction() or not (path.is_dir() if directory else path.is_file()):
        raise DownloadError(f"Небезопасный путь публикации: {path}")


def _identity(path: Path):
    _check_plain(path, directory=False)
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    if not st.st_ino:
        raise DownloadError(f"Файловая система не сообщила идентификатор: {path}")
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def _model_fingerprint(components, snapshot=None):
    rows = [(f.key, str(f.path), f.repo, f.remote, f.size, f.sha256,
             _identity(f.path) if snapshot is None else snapshot[f.key]) for f in components]
    data = json.dumps([MODEL_REVISION, rows], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _publication_paths(stage, target, item):
    if item.path.parent != target:
        raise DownloadError(f"Файл не в каталоге публикации: {item.path}")
    incoming = stage / item.remote
    for parent in incoming.parents:
        if parent == stage:
            break
        _check_plain(parent, directory=True)
    return incoming, item.path, stage / "previous" / item.path.name


def _save_publication(journal, state):
    fd, temp = tempfile.mkstemp(prefix=".publish-", dir=journal.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, journal)
    finally:
        Path(temp).unlink(missing_ok=True)


def _recover_publication(stage, target, components):
    """Recover every completed rename, even if killed during recovery itself."""
    journal = stage / "publication.json"
    backup_dir = stage / "previous"
    _check_plain(journal, directory=False)
    _check_plain(backup_dir, directory=True)
    if not journal.exists():
        if backup_dir.exists() and any(backup_dir.iterdir()):
            raise DownloadError(f"Резервная копия без журнала: {backup_dir}. Файлы оставлены для ручного восстановления.")
        return None
    try:
        state = json.loads(journal.read_text(encoding="utf-8"))
        entries = state["entries"]
        phase = state["phase"]
        # Recover old transactions even if a pinned optional component was
        # subsequently disabled. Only known filenames and repository paths
        # are allowed; never derive paths from the journal.
        by_name = {item.path.name: item for item in components}
        for key, (repo, name, size, digest) in EXTRAS.items():
            by_name.setdefault(name, ModelFile(key, repo, name, target / name, size, digest))
        if (state["schema"] != 1 or phase not in ("publishing", "committed")
                or not isinstance(entries, dict) or not entries or not entries.keys() <= by_name.keys()):
            raise ValueError("invalid publication schema/manifest")
        paths = []
        for name, entry in entries.items():
            src, dst, saved = _publication_paths(stage, target, by_name[name])
            old, new = entry["old"], entry["new"]
            for ident in (new,) if old is None else (new, old):
                if not isinstance(ident, list) or len(ident) != 4 or any(type(n) is not int for n in ident):
                    raise ValueError("invalid file identity")
            if new[2] != by_name[name].size or old == new:
                raise ValueError("inconsistent file identity")
            current = (_identity(src), _identity(dst), _identity(saved))
            allowed = ([(None, new, old), (None, new, None)] if phase == "committed" else
                       [(new, old, None), (new, None, old), (None, new, old)])
            if current not in allowed:
                raise ValueError(f"{name}: file identity changed outside the transaction")
            paths.append((src, dst, saved, old, new, current))
        if backup_dir.exists() and any(path.name not in entries for path in backup_dir.iterdir()):
            raise ValueError("unexpected files in previous")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DownloadError(f"Не удалось подтвердить журнал публикации {journal}: {exc}. Файлы оставлены без изменений.") from exc

    for src, dst, saved, old, new, current in reversed(paths):
        if (_identity(src), _identity(dst), _identity(saved)) != current:
            raise DownloadError(f"Файлы изменились во время восстановления: {dst}. Журнал сохранён.")
        if phase == "committed":
            saved.unlink(missing_ok=True)
        else:
            if current[1] == new:
                os.replace(dst, src)
            if old is not None and current[2] == old:
                os.replace(saved, dst)
    journal.unlink()
    return phase


def recover_current_publication() -> dict:
    """Finish the interrupted publication before a new download is planned."""
    target, components = current_files()
    stage = target / ".hf-qwen4-download"
    if not target.is_dir():
        return {"status": "nothing_pending"}
    with _publication_guard(target):
        _check_plain(stage, directory=True)
        if os.path.lexists(stage / "fetching.json"):
            raise DownloadError("Есть незавершённое скачивание; сначала проверьте, что процесс HF завершён.")
        recovered = _recover_publication(stage, target, components)
    return {"status": recovered or "nothing_pending"}


def validate_hf_for_network():
    venv = hf_venv()
    _assert_managed_venv(venv)
    _validate_venv_runtime(venv)


def download_current(*, execute: bool, overwrite: bool = False, max_workers: int = 2,
                     venv: Path | None = None, verify_hashes: bool = False,
                     replace_all: bool = False, planned_keys: list[str] | None = None,
                     planned_target: Path | None = None, planned_fingerprint: str | None = None, ensure_network=None,
                     runner=subprocess.run) -> dict:
    target, components = current_files()
    if planned_target is not None and planned_target.resolve() != target.resolve():
        raise DownloadError("Целевой каталог изменился: повторите предварительную проверку.")
    overwrite = overwrite or replace_all
    paths = {"target": str(target), "shards": [str(f.path) for f in components[:2]],
             "extras": [str(f.path) for f in components[2:]]}
    def needed_files():
        needed = [f for f in components
                  if not f.valid(f.path, check_sha256=verify_hashes or f.key not in EXPECTED_SIZES)]
        selected = components if replace_all else needed
        if planned_keys is not None and not {f.key for f in selected} <= set(planned_keys):
            raise DownloadError("Состав загрузки изменился после проверки. Откройте пункт заново и проверьте новый план.")
        return selected

    def already_present():
        return {"status": "already_present",
                "existing_shards_verified_by": "sha256" if verify_hashes else "size", **paths}

    def check_plan(snapshot=None):
        if planned_fingerprint is not None and _model_fingerprint(components, snapshot) != planned_fingerprint:
            raise DownloadError("Файлы или план загрузки изменились после предпросмотра; повторите сверку SHA-256.")

    def fetch(directory):
        if ensure_network is not None: ensure_network()
        outputs = []
        groups = {}
        for file in needed:
            force = False
            if directory is not None:
                staged,_,_ = _publication_paths(directory,target,file)
                if _identity(staged) is not None:
                    # Оставляем .incomplete и исправные шарды; force только для
                    # завершённого staged-файла, который уже не прошёл контроль.
                    force = not file.valid(staged)
            groups.setdefault((file.repo,force),[]).append(file.remote)
        for (repo,force),patterns in groups.items():
            marker=directory/"fetching.json" if directory is not None else None
            if marker is not None:
                _save_publication(marker,{"pid":os.getpid()})
            interrupted=False
            try:
                result = _run_hf(repo,patterns,local_dir=directory,dry_run=directory is None,
                                 max_workers=max_workers,venv=venv,force=force,
                                 revision=MODEL_REVISION if repo==REPO_ID else None,runner=runner)
            except KeyboardInterrupt:
                # Только живой запуск HF может ещё записывать в staging после Ctrl+C.
                interrupted=True
                raise
            finally:
                if marker is not None and not interrupted:
                    marker.unlink(missing_ok=True)
            if result.returncode:
                raise DownloadError(f"hf download {repo}: exit {result.returncode}: {_stdout(result)[-2000:]}")
            outputs.append(_stdout(result))
        return "\n".join(outputs)

    if not execute:
        check_plan()
        # The menu already hashed the complete set when building its plan.
        # Dry-run only previews those patterns; execute revalidates the files
        # and refuses to exceed the confirmed set.
        needed = ([f for f in components if f.key in planned_keys]
                  if planned_keys is not None else needed_files())
        if not needed:
            return already_present()
        return {"status": "dry_run", **paths, "patterns": [f.remote for f in needed], "stdout": fetch(None)}

    target.mkdir(parents=True, exist_ok=True)
    stage = target / ".hf-qwen4-download"
    with _publication_guard(target):
        _check_plain(stage, directory=True)
        fetching = stage / "fetching.json"
        if os.path.lexists(fetching):
            raise DownloadError(f"Предыдущий процесс мог оставить работающий hf download: {fetching}. Проверьте, что процесс завершён, прежде чем убирать маркер.")
        if planned_fingerprint is not None and os.path.lexists(stage / "publication.json"):
            raise DownloadError("Сначала восстановите незавершённую публикацию и создайте новый план.")
        recovered = _recover_publication(stage, target, components)
        if recovered == "committed":
            # The previous invocation committed but was interrupted during cleanup.
            shutil.rmtree(stage, ignore_errors=True)
        # За время загрузки уже установленный файл мог заменить другой процесс.
        # Принимать новый файл за прежний нельзя: это потеря чужого изменения.
        original = {f.key: _identity(f.path) for f in components}
        check_plan(original)
        def verify_original():
            for f in components:
                if _identity(f.path) != original[f.key]:
                    raise DownloadError(f"Файл изменился после проверки скачивания: {f.path}")
        needed = needed_files()
        verify_original()
        if not needed:
            return {**already_present(), **({"publication_recovered": recovered} if recovered else {})}
        if not overwrite and any(original[f.key] is not None for f in needed):
            raise DownloadError("Неверный файл GGUF уже существует. Проверьте файлы; для замены используйте --overwrite.")
        stage.mkdir(exist_ok=True)
        output = fetch(stage)
        verify_original()
        backup_dir = stage / "previous"
        backup_dir.mkdir(exist_ok=True)
        entries = {}
        for item in needed:
            source, dst, saved = _publication_paths(stage, target, item)
            new = _identity(source)
            if new is None or not item.valid(source) or new != _identity(source):
                raise DownloadError(f"Проверка размера или SHA-256 не пройдена: {item.remote}")
            old = original[item.key]
            if _identity(saved) is not None:
                raise DownloadError(f"Резервная копия уже существует: {saved}")
            entries[dst.name] = {"old": old, "new": new}

        journal = stage / "publication.json"
        state = {"schema": 1, "phase": "publishing", "entries": entries}
        verify_original()
        _save_publication(journal, state)
        try:
            for item in needed:
                source, dst, saved = _publication_paths(stage, target, item)
                entry = entries[dst.name]
                if (_identity(source), _identity(dst), _identity(saved)) != (entry["new"], entry["old"], None):
                    raise DownloadError(f"Файлы изменились во время публикации: {dst}")
                if entry["old"] is not None:
                    os.replace(dst, saved)
                if _identity(dst) is not None:
                    raise DownloadError(f"Файл появился во время публикации: {dst}")
                os.replace(source, dst)
            for item in components:
                actual = _identity(item.path)
                entry = entries.get(item.path.name)
                if actual is None or actual[2] != item.size or actual != (entry["new"] if entry else original[item.key]):
                    raise DownloadError(f"Установленный {item.key} изменился после перемещения")
            _save_publication(journal, {**state, "phase": "committed"})
        except BaseException:
            _recover_publication(stage, target, components)
            raise
        _recover_publication(stage, target, components)
        shutil.rmtree(stage, ignore_errors=True)
        return {"status": "downloaded", **paths, "bytes": sum(f.size for f in components), "hf_output": output,
                **({"publication_recovered": recovered} if recovered else {})}


def _custom_plan(repo_id: str, patterns: list[str], target: Path, venv: Path, runner) -> dict:
    """Фиксируем ответ API, а не человекочитаемую таблицу CLI и не число скачиваний."""
    command = [str(venv_python(venv)), "-I", "-B", str(HF_CLI_SCRIPT), "--qwen-model-index", repo_id]
    result = runner(command, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=75)
    if result.returncode:
        raise DownloadError(f"Не удалось получить список файлов {repo_id}. Проверьте сеть и доступ к репозиторию.")
    try:
        index = json.loads(_stdout(result))
        revision, rows = index["revision"], index["files"]
        if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision) or not isinstance(rows, list):
            raise ValueError
        if not all(isinstance(row, dict) and isinstance(row.get("name"), str) for row in rows):
            raise ValueError
    except (ValueError, KeyError, TypeError) as exc:
        raise DownloadError("HF не вернул корректный список файлов и ревизию.") from exc

    # Как в huggingface_hub: чувствительно к регистру даже на Windows; папка/ означает папка/*.
    selected = set()
    for pattern in patterns:
        glob = pattern + "*" if pattern.endswith("/") else pattern
        matches = {i for i, row in enumerate(rows) if fnmatchcase(row["name"], glob)}
        if not matches:
            raise DownloadError(f"В {repo_id} нет совпадений для маски: {pattern}")
        selected.update(matches)

    paths = {rows[i]["name"].casefold() for i in selected}
    files = []
    for i in sorted(selected, key=lambda n: rows[n]["name"]):
        row = rows[i]
        name = row["name"]
        size, kind, digest = row.get("size"), row.get("kind"), row.get("digest")
        parts = name.split("/")
        if ("\\" in name or any(part in ("", ".", "..") or os.path.isreserved(part) for part in parts)
                or parts[0].casefold() in {".cache", ".git"} or parts[0].casefold().startswith(".hf-qwen4-")
                or len(paths) != len(selected)
                or any("/".join(parts[:k]).casefold() in paths for k in range(1, len(parts)))):
            raise DownloadError("Выбранные пути HF неоднозначны или не поддерживаются в Windows.")
        if (type(size) is not int or size < 0 or kind not in ("sha256", "git-sha1")
                or not isinstance(digest, str)
                or not re.fullmatch(r"[a-f0-9]{64}" if kind == "sha256" else r"[a-f0-9]{40}", digest)):
            raise DownloadError(f"Нет точного размера или хеша: {name}")
        files.append({"name": name, "size": size, "kind": kind, "digest": digest})

    plan = {"target": str(target), "repo": repo_id, "patterns": patterns, "revision": revision, "files": files}
    data = json.dumps(plan, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return {**plan, "plan_fingerprint": hashlib.sha256(data.encode("ascii")).hexdigest()}


class CustomFileMismatch(DownloadError):
    pass


def _custom_file_ok(target: Path, row: dict) -> bool:
    path = target / row["name"]
    for parent in path.parents:
        if parent == target:
            break
        _check_plain(parent, directory=True)
    identity = _identity(path)
    if identity is None:
        return False
    if identity[2] == row["size"]:
        with path.open("rb") as stream:
            if row["kind"] == "git-sha1":
                # Git считает SHA-1 объекта с заголовком, а не сырого файла.
                prefix = f"blob {row['size']}\0".encode("ascii")
                digest = hashlib.file_digest(stream, lambda: hashlib.sha1(prefix, usedforsecurity=False))
            else:
                digest = hashlib.file_digest(stream, "sha256")
        if digest.hexdigest() == row["digest"] and _identity(path) == identity:
            return True
    raise CustomFileMismatch(f"Данные не совпадают с ревизией HF: {path}. Выберите отдельную папку.")


def download_custom(repo_id: str, patterns: list[str], target: Path, *, execute: bool,
                    max_workers: int = 2, venv: Path | None = None, ensure_network=None,
                    planned_fingerprint: str | None = None, runner=subprocess.run) -> dict:
    target = target.expanduser().resolve()
    managed = model_paths()[0].resolve()
    if target.is_relative_to(managed) or managed.is_relative_to(target):
        raise DownloadError("Целевой каталог пересекается с управляемым комплектом GGUF; выберите отдельную папку.")
    _validate_hf_request(repo_id, patterns, max_workers)
    _check_plain(target, directory=True)
    if ensure_network is not None:
        ensure_network()
    plan = _custom_plan(repo_id, patterns, target, venv or hf_venv(), runner)
    if planned_fingerprint is not None and planned_fingerprint != plan["plan_fingerprint"]:
        raise DownloadError("Ревизия или план HF изменились. Повторите предпросмотр.")
    if not execute:
        return {"status": "dry_run", **plan}

    # Скачиваем отдельно: ошибочный или неполный ответ не трогает комплект пользователя.
    target.mkdir(parents=True, exist_ok=True)
    with _publication_guard(target):
        pending = [row for row in plan["files"] if not _custom_file_ok(target,row)]
        if not pending:
            return {"status": "already_present", **plan}
        staging = target / (".hf-qwen4-custom-" + plan["plan_fingerprint"])
        _check_plain(staging,directory=True)
        staging.mkdir(exist_ok=True)
        def fetch(group,*,force=False):
            # HF CLI интерпретирует --include как glob. Экранируем '[' и
            # скачиваем только недостающие пути, не весь исходный шаблон.
            batch=[]
            budget=0
            for row in group:
                literal=row["name"].replace("[","[[]")
                unit=len(literal.encode("utf-16-le"))//2+64
                if unit>12000:
                    raise DownloadError("Имя файла превышает безопасный предел запуска Windows.")
                if batch and budget+unit>12000:
                    yield _run_hf(repo_id,batch,local_dir=staging,dry_run=False,revision=plan["revision"],
                                  max_workers=max_workers,venv=venv,force=force,runner=runner)
                    batch=[]; budget=0
                batch.append(literal); budget+=unit
            if batch:
                yield _run_hf(repo_id,batch,local_dir=staging,dry_run=False,revision=plan["revision"],
                              max_workers=max_workers,venv=venv,force=force,runner=runner)

        missing=[]; damaged=[]
        for row in pending:
            try:
                if not _custom_file_ok(staging,row): missing.append(row)
            except CustomFileMismatch:
                damaged.append(row)
        for group,force in ((missing,False),(damaged,True)):
            for result in fetch(group,force=force):
                if result.returncode:
                    raise DownloadError(f"hf download завершился с кодом {result.returncode}: {_stdout(result)[-2000:]}")
        for row in pending:
            if not _custom_file_ok(staging,row):
                raise DownloadError(f"HF завершился без файла: {row['name']}")
        for row in pending:
            if _custom_file_ok(target,row):
                continue
            dst=target/row["name"]; dst.parent.mkdir(parents=True,exist_ok=True)
            src=staging/row["name"]
            if os.name=="nt":
                src.rename(dst)  # Не замещаем файл, появившийся во время скачивания.
            else:
                os.link(src,dst); src.unlink()
        for row in plan["files"]:
            if not _custom_file_ok(target,row):
                raise DownloadError(f"Не удалось подтвердить опубликованный файл: {row['name']}")
    return {"status": "downloaded", **plan}


def _require_embedded_main() -> None:
    if os.name != "nt":
        return
    expected = BASE_PYTHON.resolve()
    actual = Path(sys.executable).resolve()
    if actual != expected:
        raise DownloadError(
            f"Запустите менеджер встроенным Python проекта: {expected}. "
            "Системный Python намеренно не используется."
        )
    if sys.version_info[:3] != (3, 13, 3):
        raise DownloadError("Ожидается embedded CPython 3.13.3.")
    if not sys.flags.dont_write_bytecode:
        raise DownloadError("Менеджер должен запускаться с флагом -B.")
    if not sys.flags.isolated or "site" in sys.modules:
        raise DownloadError("Базовый Embedded Python должен работать изолированно, без автозапуска site.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проектный Hugging Face venv и загрузка моделей в LM Studio")
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="проверить embedded runtime, HF venv и файлы модели")
    status.add_argument("--verify-hashes", action="store_true", help="полностью прочитать оба GGUF shard и проверить SHA-256")
    sub.add_parser("install", aliases=["setup"], help="создать или обновить .venv/hf на основе embedded Python")
    reinstall = sub.add_parser("reinstall", help="переустановить только .venv/hf")
    reinstall.add_argument("--yes", action="store_true", help="подтвердить замену project HF venv")
    uninstall = sub.add_parser("uninstall", help="удалить только .venv/hf")
    uninstall.add_argument("--yes", action="store_true", help="подтвердить удаление project HF venv")
    sub.add_parser("recover-current", help="восстановить публикацию GGUF без сети")
    current = sub.add_parser("download-current", help="скачать IQ4_XS и включённые компоненты vision/LoRA")
    mode = current.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--execute", action="store_true")
    current.add_argument("--overwrite", action="store_true", help="разрешить замену повреждённых файлов")
    current.add_argument("--replace-all", action="store_true", help="скачать и заменить весь комплект")
    current.add_argument("--planned-key", action="append", help=argparse.SUPPRESS)
    current.add_argument("--planned-target", type=Path, help=argparse.SUPPRESS)
    current.add_argument("--planned-fingerprint", help=argparse.SUPPRESS)
    current.add_argument("--verify-hashes", action="store_true", help="проверить SHA-256 уже установленных шардов перед выбором файлов для загрузки")
    current.add_argument("--max-workers", type=int, default=2)
    custom = sub.add_parser("download-custom", help="скачать выбранные файлы произвольного HF repo")
    custom.add_argument("--repo-id", required=True)
    custom.add_argument("--include", action="append", required=True)
    custom.add_argument("--target", type=Path, required=True)
    mode2 = custom.add_mutually_exclusive_group(required=True)
    mode2.add_argument("--dry-run", action="store_true")
    mode2.add_argument("--execute", action="store_true")
    custom.add_argument("--max-workers", type=int, default=2)
    custom.add_argument("--planned-fingerprint", help="отказ при изменении подтверждённого плана")
    custom.add_argument("--plan-json", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.command=="download-custom" and args.plan_json and not args.dry_run:
        custom.error("--plan-json requires --dry-run")
    try:
        _require_embedded_main()
        if args.command == "status":
            result = inspect_installation(verify_hashes=args.verify_hashes)
            # JSON читает PowerShell как UTF-8 даже на Windows с локальной кодовой страницей.
            print(json.dumps(result, ensure_ascii=True, indent=2))
            return 3 if args.verify_hashes and result["model"]["state"] != "installed" else 0
        with hf_venv_guard(ROOT):
            if args.command == 'recover-current':
                result = recover_current_publication()
                print_console(f"[OK] Восстановление публикации GGUF: {result['status']}")
                return 0
            if os.path.lexists(pending_venv_repair(ROOT)):
                raise DownloadError("Сначала завершите восстановление HF через R в главном меню.")
            if args.command in ("install", "setup"):
                hf = setup_venv()
                print_console(f"[PASS] Проектный HF CLI готов: {hf}")
                print(f"Все HF-пакеты находятся только в {hf_venv()}")
            elif args.command == "uninstall":
                if not args.yes:
                    raise DownloadError("Для удаления project HF venv требуется --yes")
                result = uninstall_venv()
                print_console(f"[{result['status'].upper()}] {result['path']}")
                print("Системный Python, HF cache и файлы моделей не затронуты.")
            elif args.command == "reinstall":
                if not args.yes:
                    raise DownloadError("Для переустановки project HF venv требуется --yes")
                result = reinstall_venv()
                print_console(f"[PASS] {result['status']}: {result['hf']}")
                if result.get("backup"):
                    print(f"Предыдущее окружение: {result['backup']}")
            elif args.command == "download-current":
                result = download_current(execute=args.execute, overwrite=args.overwrite,
                                          max_workers=args.max_workers, verify_hashes=args.verify_hashes,
                                          replace_all=args.replace_all, planned_keys=args.planned_key,
                                          planned_target=args.planned_target, planned_fingerprint=args.planned_fingerprint,
                                          ensure_network=validate_hf_for_network)
                print_console(f"[{result['status'].upper()}] Target: {result['target']}")
                for item in result["shards"] + result["extras"]:
                    print(item)
                if result.get("stdout"):
                    print(result["stdout"])
            else:
                result = download_custom(args.repo_id, args.include, args.target, execute=args.execute,
                                         max_workers=args.max_workers, ensure_network=validate_hf_for_network,
                                         planned_fingerprint=args.planned_fingerprint)
                if args.plan_json:
                    print(json.dumps(result, ensure_ascii=True))
                    return 0
                print_console(f"[{result['status'].upper()}] {result['repo']} @ {result['revision']}")
                print(f"Target: {result['target']}")
                for item in result["files"]:
                    print(f"  {item['size']} B  {item['name']}")
                if not args.execute:
                    print(f"--planned-fingerprint {result['plan_fingerprint']}")
        return 0
    except (OSError, ValueError, DownloadError, HfEnvironmentBusy, subprocess.SubprocessError) as exc:
        if args.command == "download-custom" and args.plan_json:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=True))
        else:
            print_console(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print_console("Прервано. Перед повтором проверьте, что процесс HF завершён, и заново откройте план загрузки.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
