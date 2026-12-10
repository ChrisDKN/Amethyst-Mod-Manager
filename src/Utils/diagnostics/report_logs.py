from __future__ import annotations

import platform
import re
import sys
from collections import deque

from Utils.diagnostics import system
from Utils.processes.watch import redact_text

MAX_LOG_BYTES = 32 * 1024
MAX_LOG_LINES = 40
LOG_FILENAME = "amethyst-diagnostics.log"
_STEAM_RUNTIME_LEVEL = re.compile(r"(?:pressure-vessel|pv|srt|steam-runtime)-[\w.-]+\[\d+\]: ([EW]): ")
_SYSTEM_VALUE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9 ._+,()/-]{0,119}")
_URL_PARAMETERS = re.compile(
    r"""((?:[a-z][a-z0-9+.-]*://|(?<![\w/\\])/)(?:<user>|<redacted>|[^\s"'<>?#])*[?#])"""
    r"""(?:<redacted>|[^\s"'<>])+""",
    re.IGNORECASE,
)
_COOKIE_HEADER = re.compile(r"(\b(?:set-)?cookie\s*:[ \t]*)[^\r\n]+", re.IGNORECASE)


def classify_log_line(line: str) -> str:
    tag = _STEAM_RUNTIME_LEVEL.search(line)
    if tag:
        return "error" if tag.group(1) == "E" else "warning"
    lower = line.lower()
    if any(word in lower for word in ("error", "failed", "failure", "fatal", "exception",
                                      "traceback", "[err]", "could not", "cannot ", "can't")):
        return "error"
    if any(word in lower for word in ("warn", "deprecat")):
        return "warning"
    return ""


def redact_report_text(text: str) -> str:
    text = _URL_PARAMETERS.sub(r"\1<redacted>", redact_text(text))
    return _COOKIE_HEADER.sub(r"\1<redacted>", text)


def warning_lines(message: str):
    for line in message.splitlines():
        if classify_log_line(line):
            yield redact_report_text(line)[:512]


def report_system_info() -> dict[str, str]:
    session = system.session_type().casefold()
    facts = {
        "app_version": system.app_version(),
        "package_type": system.run_mode(),
        "distribution": system.distribution(),
        "kernel": platform.release(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
    }
    qt_core = sys.modules.get("PySide6.QtCore")
    if qt_core is not None and hasattr(qt_core, "qVersion"):
        facts["qt_version"] = qt_core.qVersion()
        facts["pyside_version"] = getattr(sys.modules.get("PySide6"), "__version__", "")
    if session in {"wayland", "x11", "tty"}:
        facts["session_type"] = session
    return {
        key: value for key, raw in facts.items()
        if isinstance(raw, str) and (value := " ".join(raw.split())) != "Unknown"
        and _SYSTEM_VALUE.fullmatch(value)
        and "/" not in value.replace("GNU/Linux", "")
    }


def format_report_log(lines) -> bytes:
    recent = deque(lines, maxlen=MAX_LOG_LINES)
    header = "System information\n" + "".join(
        f"{key.replace('_', ' ').capitalize()}: {value}\n" for key, value in report_system_info().items())
    heading = (header + "\nRecent warnings and errors\n").encode("utf-8", "replace")
    encoded = deque(line.encode("utf-8", "replace") + b"\n" for line in recent)
    size = len(heading) + sum(map(len, encoded))
    while size > MAX_LOG_BYTES and encoded:
        size -= len(encoded.popleft())
    return heading + b"".join(encoded)
