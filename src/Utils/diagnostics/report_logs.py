from __future__ import annotations

import platform
import re
import sys
from collections import deque

from Utils.diagnostics import system
from Utils.processes.watch import redact_text

MAX_LOG_BYTES = 32 * 1024
MAX_LOG_LINES = 40
MAX_BREADCRUMBS = 40
LOG_FILENAME = "amethyst-diagnostics.log"
_STEAM_RUNTIME_LEVEL = re.compile(r"(?:pressure-vessel|pv|srt|steam-runtime)-[\w.-]+\[\d+\]: ([EW]): ")
_PROCESS_DIAGNOSTIC = re.compile(
    r"\b(?:err:|panic(?:ked)?\b|permission denied\b|segmentation fault\b|not found\b)",
    re.IGNORECASE,
)
_PROCESS_FAILURE_PATTERNS = {
    "kernel32_missing": r"could not load kernel32\.dll",
    "dll_not_found": r"status c0000135",
    "window_driver_missing": r"nodrv_CreateWindow|no driver could be loaded",
    "unimplemented_function": r"unimplemented function",
    "missing_library": r"could not load (?:library|dll)|cannot open shared object file|unable to load dll",
    "access_violation": r"unhandled exception code c0000005|page fault on (?:read|write|execute) access",
    "managed_exception": r"unhandled exception|ReportEventW.*(?:Exception|exception)",
    "permission_denied": r"permission denied|access is denied",
}
_SYSTEM_VALUE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9 ._+,()/-]{0,119}")
_URL_PARAMETERS = re.compile(
    r"""((?:[a-z][a-z0-9+.-]*://|(?<![\w/\\])/)(?:<user>|<redacted>|[^\s"'<>?#])*[?#])"""
    r"""(?:<redacted>|[^\s"'<>])+""",
    re.IGNORECASE,
)
_SENSITIVE_HEADER = re.compile(
    r"""(\b(?:(?:set-)?cookie|(?:proxy-)?authorization)["']?[ \t]*[:=][ \t]*)[^\r\n]+""", re.I,
)
_AUTOMATIC_URL = re.compile(r"\b(?:https?|nxm|ftp)://[^\s\"'<>]+", re.IGNORECASE)
_SECRET_KEY = r"(?:(?:refresh[-_]?|access[-_]?|id[-_]?)?token|(?:client[-_]?)?secret|(?:x-)?api[-_]?key|password|passwd|cookie|authorization)"
_PRIVATE_VALUE = re.compile(
    rf"""(\b{_SECRET_KEY}["']?\s*[:=]\s*|--{_SECRET_KEY}[ \t]+)"""
    r"""(?:"(?:\\.|[^"\\\r\n])*(?:"|$)|'(?:\\.|[^'\\\r\n])*(?:'|$)|[^\s,&;]+)""", re.I | re.M,
)
_LOCAL_LOG_DETAILS = re.compile(
    r"(?:^|:\s*)(?:[^:\n]*\b(?:cmd|command|env):|adding default launch args:|"
    r"forwarding launch args through [^:]+:|launching natively:|"
    r"using Steam's launch options for app |note - the .* route can't pass launch args;)|"
    r": {3}|\b(?:CalledProcessError|TimeoutExpired)\b|\bCommand ['\[]",
    re.IGNORECASE,
)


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
    text = _SENSITIVE_HEADER.sub(r"\1<redacted>", text)
    text = _PRIVATE_VALUE.sub(r"\1<redacted>", text)
    return _URL_PARAMETERS.sub(r"\1<redacted>", redact_text(text))


def warning_lines(message: str):
    for line in message.splitlines():
        if classify_log_line(line):
            yield redact_report_text(line)[:512]


def redact_automatic_text(text: str) -> str:
    return redact_report_text(_AUTOMATIC_URL.sub("<url>", text))


def automatic_warning_lines(message: str, *, process_output: bool = False):
    for line in message.splitlines():
        if line.startswith("diag ") or _LOCAL_LOG_DETAILS.search(line):
            continue
        if classify_log_line(line) or (process_output and _PROCESS_DIAGNOSTIC.search(line)):
            yield redact_automatic_text(line)[:512]


def process_failure_codes(message: str) -> tuple[str, ...]:
    return tuple(code for code, pattern in _PROCESS_FAILURE_PATTERNS.items()
                 if re.search(pattern, message, re.IGNORECASE))


def process_failure_kind(codes) -> str:
    return next((code for code in _PROCESS_FAILURE_PATTERNS if code in codes), "")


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


def format_report_log(lines, *, system_info: dict | None = None, sections=()) -> bytes:
    recent = deque(lines, maxlen=MAX_LOG_LINES)
    if system_info is None:
        system_info = report_system_info()
    header = "System information\n" + "".join(
        f"{key.replace('_', ' ').capitalize()}: {value}\n" for key, value in system_info.items())
    for title, entries in sections:
        entries = tuple(entries)
        if entries:
            header += f"\n{title}\n" + "\n".join(entries) + "\n"
    header += "\nRecent warnings and errors\n"
    if not recent and sections:
        header += "No warning or error lines captured.\n"
    heading = header.encode("utf-8", "replace")
    encoded = deque(line.encode("utf-8", "replace") + b"\n" for line in recent)
    size = len(heading) + sum(map(len, encoded))
    while size > MAX_LOG_BYTES and encoded:
        size -= len(encoded.popleft())
    return heading + b"".join(encoded)
