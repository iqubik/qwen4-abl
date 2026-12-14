"""Console-only accents for human output. Machine data continues to use print."""
from __future__ import annotations

import builtins
import os
import re
import sys
from functools import lru_cache

_STATES = {
    "PASS": 32, "OK": 32, "READY": 32, "VERIFIED": 32, "DOWNLOADED": 32,
    "UPDATED": 32, "MATCH": 32, "IN_SYNC": 32, "UNINSTALLED": 32, "UP TO DATE": 32,
    "FAIL": 31, "ERROR": 31, "FAILED": 31, "FATAL": 31,
    "WARN": 33, "WARNING": 33, "SKIP": 33, "UNVERIFIED": 33, "INCOMPLETE": 33,
    "BLOCKED": 33, "TIMEOUT": 33, "DIFFERENT": 33, "DRIFT": 33,
    "INFO": 36, "DRY_RUN": 36, "CHANGED": 36,
}
_TIME = r"(?:\[\d{4}-\d{2}-\d{2}[T ][0-9:.+Z-]+\]\s+)?"
_TAG = re.compile(
    r"^\s*" + _TIME
    + r"(?P<tag>\[(?:(?P<bracket>[a-zA-Z_ ]+?)(?: \(check mode(?:, not written)?\))?)\]"
      r"|(?P<bare>ERROR|FAIL|WARNING):)"
)
_STATUS = re.compile(r"^\s*(?:Decision:|chat:)\s*(?P<value>[A-Z_]+)(?=\s|$)")
_STAGE = re.compile(
    r"^\s*" + _TIME
    + r"(?P<stage>\[\d+/\d+\]|DRY RUN ONLY|(?:Final plan|Stage|Cases|Run directory|"
      r"V4 screening cases|V4 combination-screen cases|Matched ABBA validation cases|Results ZIP):)"
)
_VALUE = re.compile(r"^\s*(?:context|model|provider)\s*:\s*(?P<value>[^\r\n]+)$")
_RESULT = re.compile(r"^\s*" + _TIME + r"[A-Za-z0-9_.-]+:\s+(?P<state>PASS|FAIL|ERROR|INCOMPLETE|BLOCKED)(?=\s|$)")


def highlight_span(line: str) -> tuple[int, int, int] | None:
    """Return one span, leaving unknown lines (including JSON) byte-for-byte plain."""
    if match := _TAG.match(line):
        key = (match["bracket"] or match["bare"]).upper()
        if color := _STATES.get(key):
            return (*match.span("tag"), color)
    if match := _STATUS.match(line):
        if color := _STATES.get(match["value"]):
            return (*match.span("value"), color)
    if match := _RESULT.match(line):
        return (*match.span("state"), _STATES[match["state"]])
    if line.startswith("PASS — "):
        return (0, 4, 32)
    if match := re.search(r": \d+ characters; \d+ answers; (?P<label>tokens unmeasured)$", line):
        return (*match.span("label"), 33)
    if line.startswith("Interrupted."):
        return (0, len("Interrupted."), 33)
    if match := _STAGE.match(line):
        return (*match.span("stage"), 36)
    if match := _VALUE.match(line):
        return (*match.span("value"), 36)
    return None


@lru_cache(maxsize=2)
def _enable_windows_vt(descriptor: int) -> bool:
    # Preserve the existing console mode. Unsupported hosts stay plain.
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        api = ctypes.windll.kernel32
        api.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        api.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        handle = msvcrt.get_osfhandle(descriptor)
        mode = wintypes.DWORD()
        return bool(api.GetConsoleMode(handle, ctypes.byref(mode))
                    and (mode.value & 4 or api.SetConsoleMode(handle, mode.value | 4)))
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def console_color(stream) -> bool:
    if "NO_COLOR" in os.environ or stream is None or not stream.isatty():
        return False
    if os.name == "nt":
        try:
            return _enable_windows_vt(stream.fileno())
        except (OSError, ValueError):
            return False
    return os.environ.get("TERM") != "dumb"


def print_console(*values, sep=" ", end="\n", file=None, flush=False) -> None:
    stream = sys.stdout if file is None else file
    if not console_color(stream):
        builtins.print(*values, sep=sep, end=end, file=stream, flush=flush)
        return
    line = sep.join(str(value) for value in values)
    if span := highlight_span(line):
        start, stop, color = span
        line = f"{line[:start]}\x1b[{color}m{line[start:stop]}\x1b[0m{line[stop:]}"
    builtins.print(line, end=end, file=stream, flush=flush)
