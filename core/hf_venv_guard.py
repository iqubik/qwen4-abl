"""Mutual exclusion and crash detection for project Hugging Face environments."""

import os
from contextlib import contextmanager
from pathlib import Path


class HfEnvironmentBusy(RuntimeError):
    pass


def is_plain(path: Path) -> bool:
    return path.resolve() == path.absolute() and not path.is_symlink() and not path.is_junction()


def pending_venv_repair(root: Path) -> Path:
    return root / ".venv/.hf-relocation-pending"


@contextmanager
def hf_venv_guard(root: Path):
    # A kernel lock is released on process death. Leave the file in place:
    # unlinking it would let other processes lock a different file.
    parent = root / ".venv"
    lock = parent / ".hf-environment.guard"
    if not is_plain(parent) or not is_plain(lock):
        raise HfEnvironmentBusy("Окружение HF или его блокировка находится по ссылке.")
    parent.mkdir(exist_ok=True)
    with lock.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise HfEnvironmentBusy("Другое действие уже использует окружение HF.") from exc
        yield

