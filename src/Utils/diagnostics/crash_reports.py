from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from enum import Enum
import errno
import fcntl
from functools import wraps
from hashlib import sha256
from itertools import count
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from traceback import walk_tb
from uuid import uuid4

from Utils.atomic_write import write_atomic_text
from Utils.config_paths import LOG_RETENTION_DAYS, get_config_dir, get_logs_dir
from Utils.diagnostics import stderr
from Utils.diagnostics.privacy import redact_paths
from Utils.diagnostics.report_logs import (
    LOG_FILENAME, MAX_BREADCRUMBS, MAX_LOG_BYTES, MAX_LOG_LINES, automatic_warning_lines,
    format_report_log, redact_automatic_text, redact_report_text, report_system_info,
)
from Utils.diagnostics.system import app_version, run_mode
from Utils.filegraph.models import is_filegraph_lock_contention
from Utils.ui.config import load_crash_reporting_consent, load_failure_reporting_consent

_DEFAULT_DSN = (
    "https://866fd73711d1b93bd1624c34ef17a9d2@"
    "o4512570458308608.ingest.de.sentry.io/4512570474430544"
)
_SOURCE_ROOT = Path(__file__).resolve().parents[2]
_REDACTED_SOURCE_ROOT = Path(redact_paths(str(_SOURCE_ROOT)))
_APP_MODULES = {"Utils", "gui_qt", "Games", "amethyst_backend", "amethyst_plugins", "wizards_qt",
                "LOOT", "Nexus", "Thunderstore", "Workshop"}
_FAULT_HEADER = re.compile(r"^Fatal Python error: (.+)$", re.MULTILINE)
_FAULT_STACK = re.compile(
    r"^(Current thread .*|Thread .*|Stack \(most recent call first\):)\n((?: +File .*\n?)+)",
    re.MULTILINE,
)
_FAULT_FRAME = re.compile(r'^ +File "(.+)", line (\d+) in (.+)$', re.MULTILINE)
_NATIVE_FRAME = re.compile(
    r'^ +Binary file "([^"\n]+)", at ([\w.$@]*\+0x[0-9a-fA-F]+) \[',
    re.MULTILINE,
)
_UNWIND_FRAME = re.compile(r'^Native frame: ([a-zA-Z0-9_.+-]{1,128}) (\+0x[0-9a-f]+)$', re.MULTILINE)
_NATIVE_ERRORS = {"Aborted", "Bus error", "Floating point exception", "Illegal instruction",
                  "Segmentation fault"}
_MAX_FRAMES = 25
_REPORTS_PER_LAUNCH = 5
_FAILURE_INTERVAL = 86400
_DELIVERY_RETRY_DELAY = 10
_SENTRY_CATEGORIES = {"", "error", "attachment", "feedback"}
_EVENT_KEYS = {"event_id", "timestamp", "level", "platform", "release", "environment",
               "tags", "exception", "extra", "fingerprint", "breadcrumbs", "sdk"}
_SYSTEM_CONTEXT = "amethyst_system"
_COLLECTION_CONTEXT = "amethyst_collection"
_LAUNCH_CONTEXT = "amethyst_launch"
_PLUGIN_CONTEXT = "amethyst_plugin"
_ERROR_CONTEXT = "amethyst_error"
_DEPLOYMENT_CONTEXT = "amethyst_deployment"
_GAME_FIELDS = ("game_name", "game_id", "game_source", "deploy_mode",
                "deployment_state", "active_deploy_mode")
_CONTEXT_FIELDS = {
    _COLLECTION_CONTEXT: ("name", "game_name", "slug", "domain", "revision", "source", "mode",
                          "selected_mods", "required_folders", "missing_files", "missing_modlist_rows",
                          "case_mismatches", "missing_nexus_file_ids"),
    _LAUNCH_CONTEXT: (*_GAME_FIELDS, "target", "route", "failure_step",
                      "runner", "exit_status", "exit_after_ms", "error_code", "exception_type",
                      "output"),
    _DEPLOYMENT_CONTEXT: _GAME_FIELDS,
}
_REPORT_CONTEXTS = {_SYSTEM_CONTEXT, _PLUGIN_CONTEXT, _ERROR_CONTEXT, *_CONTEXT_FIELDS}
_DEPLOY_MODES = {"hardlink", "symlink", "copy", "vfs"}
_SYSTEM_TAGS = {"distribution": "distro", "architecture": "architecture", "session_type": "session_type"}
_CODE = re.compile(r"[a-zA-Z0-9_]{1,64}")
_TAG_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_GL_FIELDS = ("renderer", "vendor", "version", "glsl", "surface", "qt_platform", "probe_step")
_NIF_GL_CALLBACKS = {"initializeGL", "paintGL", "resizeGL", "resizeEvent", "showEvent", "event",
                     "_on_context_lost", "release_gl", "_render_offscreen", "_grab"}
_failure_sink = None
_native_context_sink = None
_crash_breadcrumbs: deque[dict] | None = None
_diagnostics_lock = threading.Lock()
_nif_viewports: dict[int, dict] = {}


class Failure(Enum):
    GAME_LAUNCH = "Game launch failed"
    WIZARD_LAUNCH = "Wizard tool launch failed"
    DEPLOY = "Deployment failed"
    DEPLOY_RECOVERY = "Deployment needs recovery"
    RESTORE = "Game restore failed"
    PROFILE_READ = "Profile state could not be read"
    PROFILE_WRITE = "Profile state could not be saved"
    BACKUP_RESTORE = "Profile backup restore failed"
    WABBAJACK_INSTALL = "Wabbajack installation failed"
    COLLECTION_INSTALL = "Collection installation failed"
    MOD_INSTALL_STATE = "Mod installation state could not be saved or restored"
    FILEGRAPH_PROFILE_LOAD = "Profile file graph could not be loaded"
    NEXUS_RESPONSE = "Nexus returned an unexpected response"
    NEXUS_AUTH = "Nexus authentication failed"
    NEXUS_REQUIREMENTS = "Nexus requirements check failed"
    WIZARD_INSTALL = "Wizard tool installation failed"
    PLUGIN_CLOSE = "Qt plugin close failed"
    LOOT_SORT = "LOOT plugin sorting failed"
    NIF_OPENGL = "NIF viewer OpenGL failed"


@dataclass
class _Workflow:
    name: str
    stages: deque[dict] = field(default_factory=lambda: deque(maxlen=MAX_BREADCRUMBS))
    warnings: deque[str] = field(default_factory=lambda: deque(maxlen=MAX_LOG_LINES))


_workflow: ContextVar[_Workflow | None] = ContextVar("reporting_workflow", default=None)


def failure_reporting_enabled() -> bool:
    try:
        return _failure_sink is not None and bool(load_failure_reporting_consent())
    except OSError:
        return False


@contextmanager
def reporting_operation(name: str):
    if not failure_reporting_enabled():
        yield
        return
    token = _workflow.set(_Workflow(name))
    try:
        mark_reporting_stage("started")
        yield
    finally:
        _workflow.reset(token)


def _record_warning(scope: _Workflow, message: str) -> None:
    try:
        timestamp = time.strftime("%H:%M:%S UTC", time.gmtime())
        scope.warnings.extend([f"[{timestamp}] {line}" for line in automatic_warning_lines(message)])
    except Exception:
        pass


def record_reporting_warning(message: str, error: BaseException | None = None) -> None:
    scope = _workflow.get()
    if scope is not None:
        if error is not None:
            try:
                message = f"{message}: {error}"
            except Exception:
                pass
        _record_warning(scope, message)


def reporting_log(log_fn):
    scope = _workflow.get()
    if scope is None:
        return log_fn

    def log(message):
        _record_warning(scope, message)
        log_fn(message)

    return log


def reporting_workflow(name: str):
    def decorate(function):
        @wraps(function)
        def run(*args, **kwargs):
            scope = _workflow.get()
            if scope is not None and scope.name == name:
                return function(*args, **kwargs)
            with reporting_operation(name):
                if _workflow.get() is not scope:
                    kwargs["log_fn"] = reporting_log(kwargs["log_fn"])
                return function(*args, **kwargs)
        return run
    return decorate


def _breadcrumb(message: str, data: dict, *, level="info", timestamp=None) -> dict:
    return {"category": "amethyst.workflow", "message": message, "data": data, "level": level,
            "timestamp": time.time() if timestamp is None else timestamp}


def reporting_breadcrumb(operation: str, stage: str, *, component: str = "") -> dict | None:
    if _failure_sink is None and _crash_breadcrumbs is None:
        return None
    if not (_CODE.fullmatch(operation) and _CODE.fullmatch(stage)):
        return None
    data = {"operation": operation, "thread": _thread_role()}
    if _CODE.fullmatch(component):
        data["component"] = component
    entry = _breadcrumb(stage, data)
    with _diagnostics_lock:
        if _crash_breadcrumbs is not None:
            _crash_breadcrumbs.append(entry)
        _save_native_context()
    return entry


def mark_reporting_stage(stage: str) -> None:
    scope = _workflow.get()
    if scope is not None:
        entry = reporting_breadcrumb(scope.name, stage)
        if entry is not None:
            scope.stages.append(entry)


def _breadcrumb_history(stages, outcome: dict) -> dict:
    return {"values": [*stages, outcome][-MAX_BREADCRUMBS:]}


def reporting_snapshot() -> dict:
    scope = _workflow.get()
    if scope is None:
        return {}
    return {"breadcrumbs": tuple(scope.stages.copy()), "warnings": tuple(scope.warnings.copy())}


def _error_code(error: BaseException | None) -> str:
    if isinstance(error, OSError):
        return errno.errorcode.get(error.errno, "io_error")
    if isinstance(error, (ValueError, TypeError, KeyError)):
        return "invalid_data"
    return "unexpected_error" if error is not None else ""


def _thread_role() -> str:
    return "main" if threading.current_thread() is threading.main_thread() else "worker"


def _error_context(error: BaseException) -> dict:
    context = {"thread": _thread_role()}
    seen = set()
    for prefix in ("", "cause_", "underlying_cause_"):
        if error is None or id(error) in seen:
            break
        seen.add(id(error))
        name = type(error).__name__
        context[prefix + "exception_type"] = name if _CODE.fullmatch(name) else "PythonException"
        context[prefix + "error_code"] = _error_code(error)
        if isinstance(error, json.JSONDecodeError):
            context[prefix + "json_line"] = error.lineno
            context[prefix + "json_column"] = error.colno
        elif type(error) is AttributeError:
            tb = error.__traceback__
            while tb is not None and tb.tb_next is not None:
                tb = tb.tb_next
            if (isinstance(error.name, str) and _CODE.fullmatch(error.name) and tb is not None
                    and error.name in tb.tb_frame.f_code.co_names):
                context[prefix + "attribute"] = error.name
            target_type = type(error.obj)
            if (target_type.__module__.partition(".")[0] in _APP_MODULES | {"builtins", "PySide6"}
                    and _CODE.fullmatch(target_type.__name__)):
                context[prefix + "target_type"] = target_type.__name__
        elif type(error) is RuntimeError and error.args and isinstance(error.args[0], str):
            if error.args[0].startswith(("Internal C++ object (", "libshiboken: Internal C++ object (")):
                if error.args[0].endswith("already deleted."):
                    context[prefix + "reason"] = "qt_object_deleted"
        cause = error.__cause__
        error = error.__context__ if cause is None and not error.__suppress_context__ else cause
    return context


def built_in_component(owner, package: str) -> str:
    module = sys.modules.get(type(owner).__module__)
    filename = getattr(module, "__file__", None)
    try:
        if filename:
            path = Path(filename).resolve()
            if path.is_relative_to(_SOURCE_ROOT / package):
                return path.stem
    except (OSError, RuntimeError, ValueError):
        pass
    return ""


def _deploy_mode_name(mode) -> str:
    name = getattr(mode, "name", mode)
    return name.lower() if isinstance(name, str) and name.lower() in _DEPLOY_MODES else ""


def game_reporting_context(game, component: str) -> dict:
    context = {}
    try:
        if getattr(game, "manager_plugin_id", None):
            context["game_source"] = "plugin"
        elif component == "custom_game":
            context["game_source"] = "custom"
        elif component:
            context.update(game_name=game.handler_name, game_id=game.game_id)
    except Exception:
        pass

    try:
        if getattr(game, "vfs_deploy_active", False) or getattr(game, "vfs_launch_enabled", False):
            context["deploy_mode"] = "vfs"
        elif callable(getattr(game, "deploy", None)):
            get_mode = getattr(game, "get_deploy_mode", None)
            context["deploy_mode"] = _deploy_mode_name(get_mode()) if callable(get_mode) else "hardlink"
    except Exception:
        pass

    try:
        state = game._read_deploy_state()
    except FileNotFoundError:
        state = {}
    except Exception:
        state = None
    active = state.get("deploy_active", False) if isinstance(state, dict) else None
    context["deployment_state"] = "active" if active is True else "inactive" if active is False else "unknown"
    if active is True:
        context["active_deploy_mode"] = _deploy_mode_name(state.get("last_deploy_mode"))
    return context


def _operation_context(name: str, fields: dict) -> dict:
    context = {}
    for key in _CONTEXT_FIELDS[name]:
        value = fields.get(key)
        if type(value) is int and (-255 if key == "exit_status" else 0) <= value <= 2**31 - 1:
            context[key] = value
        elif isinstance(value, str) and value.strip():
            context[key] = " ".join(redact_automatic_text(value).split())[:160]
    return context


def report_failure(kind: Failure, *, component: str = "", reason: str = "",
                   status: int | None = None, error: BaseException | None = None,
                   graphics: dict | None = None, workflow: str = "", stage: str = "",
                   step: str = "", warnings: tuple[str, ...] | None = None,
                   breadcrumbs: tuple[dict, ...] = (), collection: dict | None = None,
                   launch: dict | None = None, plugin: dict | None = None, game=None) -> None:
    sink = _failure_sink
    if sink is None:
        return
    try:
        if is_filegraph_lock_contention(error):
            return
        if game is not None:
            component = component or built_in_component(game, "Games")
        tags = {"operation": kind.name.lower()}
        for key, value in (("component", component), ("reason", reason), ("error", _error_code(error))):
            if _CODE.fullmatch(value):
                tags[key] = value
        if type(status) is int and -255 <= status <= 65535:
            tags["status"] = str(status)
        fingerprint = ["critical_failure", *(f"{k}:{v}" for k, v in tags.items())]
        scope = _workflow.get()
        if scope is not None:
            workflow = workflow or scope.name
            if scope.stages and scope.stages[-1]["message"] != "started":
                stage = stage or scope.stages[-1]["message"]
        for key, value in (("workflow", workflow), ("stage", stage), ("step", step)):
            if _CODE.fullmatch(value):
                tags[key] = value
                if ((kind is Failure.GAME_LAUNCH and key in ("stage", "step"))
                        or (kind is Failure.COLLECTION_INSTALL and key == "stage")):
                    fingerprint.append(f"{key}:{value}")
        event = {
            "level": "error",
            "tags": tags,
            "fingerprint": fingerprint,
            "exception": {"values": [{"type": "AmethystOperationError", "value": kind.value,
                                      "mechanism": {"type": "generic", "handled": True}}]},
        }
        game_context = {}
        if kind is Failure.COLLECTION_INSTALL and collection:
            context = _operation_context(_COLLECTION_CONTEXT, collection)
            event["contexts"] = {_COLLECTION_CONTEXT: context}
            for key, field in (("collection_slug", "slug"), ("game_domain", "domain")):
                value = context.get(field, "")
                if isinstance(value, str) and _TAG_ID.fullmatch(value):
                    tags[key] = value
        elif kind in (Failure.GAME_LAUNCH, Failure.WIZARD_LAUNCH) and launch:
            if kind is Failure.GAME_LAUNCH:
                launch = {**launch, "route": tags.get("stage"), "failure_step": tags.get("step"),
                          "exit_status": status, "error_code": tags.get("error")}
                if error is not None and _CODE.fullmatch(type(error).__name__):
                    launch["exception_type"] = type(error).__name__
            context = _operation_context(_LAUNCH_CONTEXT, launch)
            event["contexts"] = {_LAUNCH_CONTEXT: context}
            if kind is Failure.GAME_LAUNCH:
                game_context = context
        elif kind is Failure.PLUGIN_CLOSE and plugin:
            context = {}
            plugin_id = plugin.get("id", "")
            if isinstance(plugin_id, str) and re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,99}", plugin_id):
                context["id"] = tags["plugin_id"] = plugin_id
                fingerprint.append(f"plugin_id:{plugin_id}")
            version = plugin.get("version", "")
            if isinstance(version, str) and re.fullmatch(r"v?[0-9][a-zA-Z0-9.+_-]{0,47}", version):
                context["version"] = version
            if error is not None and _CODE.fullmatch(type(error).__name__):
                context["exception_type"] = type(error).__name__
            event["contexts"] = {_PLUGIN_CONTEXT: context}
        if game is not None:
            game_context = _operation_context(_DEPLOYMENT_CONTEXT, game_reporting_context(game, component))
            event.setdefault("contexts", {})[_DEPLOYMENT_CONTEXT] = game_context
        for key in _GAME_FIELDS[1:]:
            value = game_context.get(key, "")
            if isinstance(value, str) and _TAG_ID.fullmatch(value):
                tags[key] = value
        stages = breadcrumbs or (scope.stages.copy() if scope is not None else ())
        if not stages and (checkpoint := tags.get("stage")):
            stages = (_breadcrumb(checkpoint, {"operation": tags.get("workflow", tags["operation"])}),)
        event["breadcrumbs"] = _breadcrumb_history(stages, _breadcrumb(
            "operation_failed", {**tags, "thread": _thread_role()}, level="error"))
        if error is not None:
            event.setdefault("contexts", {})[_ERROR_CONTEXT] = _error_context(error)
            frames = (_frame(frame.f_code.co_filename, line, frame.f_code.co_name)
                      for frame, line in walk_tb(error.__traceback__))
            app_frames = deque((frame for frame in frames if frame["in_app"]), maxlen=_MAX_FRAMES)
            if app_frames:
                event["exception"]["values"][0]["stacktrace"] = {"frames": list(app_frames)}
        if kind is Failure.NIF_OPENGL and graphics is not None:
            event["extra"] = {"opengl": _graphics_fields(graphics)}
        sink(fingerprint, event, warnings=warnings)
    except Exception:
        pass


def _graphics_fields(info: dict) -> dict:
    fields = {}
    for key in _GL_FIELDS:
        value = info.get(key)
        if isinstance(value, str):
            value = " ".join(value.split())[:256]
            if (re.fullmatch(r"[a-zA-Z0-9 _.,()+:/&-]+", value)
                    and not re.search(r"(?:^|[ :(])/|//", value)):
                fields[key] = value
    for key in ("gles", "validated"):
        if type(info.get(key)) is bool:
            fields[key] = info[key]
    return fields


def _save_native_context() -> None:
    if _native_context_sink is not None:
        try:
            _native_context_sink()
        except OSError:
            pass


def track_nif_viewport(key: int, graphics: dict | None = None) -> None:
    with _diagnostics_lock:
        _nif_viewports.pop(key, None)
        if graphics is not None:
            _nif_viewports[key] = _graphics_fields(graphics)
        _save_native_context()


def _frame(filename: str, lineno: int, function: str) -> dict:
    path = Path(filename)
    relative = None
    for root in (_SOURCE_ROOT, _REDACTED_SOURCE_ROOT):
        if path.is_relative_to(root):
            relative = path.relative_to(root)
            break
    in_app = bool(relative and relative.parts
                  and (relative.parts[0] in _APP_MODULES or relative.name == "run_qt.py"))
    return {"filename": relative.as_posix() if in_app else path.name,
            "lineno": lineno, "function": function[:128], "in_app": in_app}


def _exception(kind: str, message: str, frames: list[dict]) -> dict:
    return {"values": [{"type": kind, "value": message, "stacktrace": {"frames": frames},
                        "mechanism": {"type": "generic", "handled": False}}]}


def _in_nif_viewport(frames: list[dict]) -> bool:
    return any(frame["filename"] == "gui_qt/previews/nif.py"
               and frame["function"] in _NIF_GL_CALLBACKS for frame in frames)


def _format_frame(frame: dict) -> str:
    return f"{frame['filename']}:{frame['lineno']} in {frame['function']}"


def _fault_path(report_id: str, pid: int) -> Path:
    return get_logs_dir() / f"amethyst-fault-{pid}-{report_id}.log"


def _read_native_crash(report_id: str, pid: int, cutoff: float) -> dict | None:
    with _fault_path(report_id, pid).open("rb") as stream:
        # The redacting subprocess holds the file open and locked until it drains the crash pipe.
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        stamp = os.fstat(stream.fileno()).st_mtime
        if stamp < cutoff:
            return None
        text = stream.read(64 * 1024).decode("utf-8", "replace")

    header = _FAULT_HEADER.search(text)
    if not header:
        return None
    reason = header[1] if header[1] in _NATIVE_ERRORS else "Fatal Python error"
    frames = []
    other_threads = []
    for label, stack in _FAULT_STACK.findall(text):
        matches = _FAULT_FRAME.findall(stack)[:_MAX_FRAMES]
        trace = [_frame(filename, int(line), function) for filename, line, function in reversed(matches)]
        if not label.startswith("Thread "):
            frames = trace
        elif len(other_threads) < 6:
            app_frames = [_format_frame(frame) for frame in trace if frame["in_app"]]
            if app_frames:
                other_threads.append("\n".join(app_frames[-6:]))
    event = {"timestamp": stamp, "exception": _exception("NativeCrash", reason, frames)}
    if other_threads:
        event["extra"] = {"other_python_threads": "\n\n".join(other_threads)}
    if _in_nif_viewport(frames):
        event["tags"] = {"operation": Failure.NIF_OPENGL.name.lower()}
    native_frames = (_NATIVE_FRAME.findall(text) or _UNWIND_FRAME.findall(text))[:_MAX_FRAMES]
    if native_frames:
        # The Sentry SDK trims lists in event extras to ten entries.
        event.setdefault("extra", {})["native_frames"] = "\n".join(
            f"{Path(library).name} {location}" for library, location in native_frames
        )
    return event


class _RejectedReport(OSError):
    pass


class _RateLimited(OSError):
    def __init__(self, retry_at: float):
        super().__init__("Sentry rate limit reached")
        self.retry_at = retry_at


def _read_rate_limits(path: Path, now: float) -> dict[str, float]:
    try:
        limits = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(limits, dict):
        return {}
    return {category: until for category, until in limits.items()
            if category in _SENTRY_CATEGORIES and type(until) in (int, float)
            and now < until < float("inf")}


def _response_rate_limits(response, now: float) -> dict[str, float]:
    header = response.headers.get("X-Sentry-Rate-Limits")
    if header:
        limits = {}
        for entry in header.split(","):
            try:
                delay, categories = entry.strip().split(":")[:2]
                seconds = float(delay)
            except ValueError:
                continue
            if 0 < seconds < float("inf"):
                names = set(filter(None, categories.split(";"))) if categories else {""}
                for category in _SENTRY_CATEGORIES & names:
                    limits[category] = max(limits.get(category, 0), now + seconds)
        return limits
    if response.status_code != 429:
        return {}
    retry_after = response.headers.get("Retry-After", "")
    try:
        seconds = float(retry_after)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(retry_after).timestamp() - now
        except (ValueError, TypeError, OSError, OverflowError):
            seconds = 60
    return {"": now + (seconds if 0 <= seconds < float("inf") else 60)}


def _store_rate_limits(path: Path, updates: dict[str, float], now: float) -> dict[str, float]:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            limits = _read_rate_limits(path, now)
            for category, until in updates.items():
                limits[category] = max(limits.get(category, 0), until)
            write_atomic_text(path, json.dumps(limits))
            return limits
    except OSError:
        return updates


def _post_envelope(auth, envelope) -> None:
    import requests

    url = auth.get_api_url()
    key = sha256(f"{url} {auth.public_key}".encode()).hexdigest()
    rate_path = _report_directory() / f"sentry-rate-limits-{key}.json"
    categories = {""} | {"feedback" if item.type == "feedback" else item.data_category
                         for item in envelope.items}
    now = time.time()
    limits = _read_rate_limits(rate_path, now)
    retry_at = max(limits.get(category, 0) for category in categories)
    if retry_at > now:
        raise _RateLimited(retry_at)

    with requests.post(
        url, data=envelope.serialize(),
        headers={"Content-Type": "application/x-sentry-envelope",
                 "X-Sentry-Auth": auth.to_header()},
        timeout=(3, 5), allow_redirects=False,
    ) as response:
        now = time.time()
        updates = _response_rate_limits(response, now)
        if updates:
            limits = _store_rate_limits(rate_path, updates, now)
        if response.status_code == 429:
            raise _RateLimited(max((limits[category] for category in categories if category in limits),
                                   default=now + 60))
        if not 200 <= response.status_code < 300:
            error = _RejectedReport if response.status_code in (400, 413, 422) else OSError
            raise error(f"Sentry rejected the report (HTTP {response.status_code})")


def _prepare_sentry_event(event: dict, _hint) -> dict:
    payload = {key: event[key] for key in _EVENT_KEYS & event.keys()}
    contexts = {key: info for key, info in (event.get("contexts") or {}).items()
                if key in _REPORT_CONTEXTS
                and isinstance(info, dict) and info}
    if contexts:
        payload["contexts"] = contexts
    return payload


def _client(dsn: str):
    from sentry_sdk import Client
    from sentry_sdk.transport import Transport

    class CrashTransport(Transport):
        def capture_envelope(self, envelope):
            _post_envelope(self.parsed_dsn.to_auth(), envelope)

    return Client(dsn=dsn, transport=CrashTransport, default_integrations=False,
                  auto_enabling_integrations=False, auto_session_tracking=False,
                  attach_stacktrace=False, enable_backpressure_handling=False, spotlight=False,
                  before_send=_prepare_sentry_event)


def _report_metadata() -> dict:
    version = app_version()
    package = run_mode()
    environment = "testing" if "-" in version else "production"
    if package == "Source":
        environment = "development"
    return {
        "release": f"amethyst@{version}",
        "environment": os.environ.get("SENTRY_ENVIRONMENT") or environment,
        "tags": {"package_type": package},
    }


def _report_directory() -> Path:
    return get_config_dir(create=False) / "logs" / "crash-reports"


def submit_bug_report(report_id: str, message: str, log: bytes = b"") -> None:
    from sentry_sdk.envelope import Envelope, Item, PayloadRef
    from sentry_sdk.utils import Dsn

    dsn = os.environ.get("SENTRY_DSN", _DEFAULT_DSN)
    if not dsn:
        raise OSError("Sentry is unavailable")
    event = {
        **_report_metadata(),
        "event_id": report_id,
        "timestamp": time.time(),
        "type": "feedback",
        "platform": "python",
        "level": "info",
        "contexts": {"feedback": {"message": message}},
    }
    envelope = Envelope(headers={"event_id": report_id})
    envelope.add_item(Item(payload=PayloadRef(json=event), type="feedback"))
    if log:
        envelope.add_item(Item(payload=log, type="attachment", filename=LOG_FILENAME,
                               content_type="text/plain"))
    _post_envelope(Dsn(dsn).to_auth(), envelope)


def _send_pending(directory: Path, dsn: str, session: str) -> None:
    from Utils.app_log import app_log

    try:
        with (directory / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deferred = _drain_pending(directory, dsn, session)
        while deferred:
            time.sleep(max(0, min(deferred.values()) - time.time()))
            now = time.time()
            ready = [path for path, retry_at in deferred.items() if retry_at <= now]
            if ready:
                with (directory / ".lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    remaining = _drain_pending(directory, dsn, session, paths=ready)
                if remaining:
                    app_log("[crash reporting] Delivery deferred until the next launch.")
                for path in ready:
                    del deferred[path]
    except BlockingIOError:
        pass
    except Exception as exc:
        app_log(f"[crash reporting] Delivery deferred ({type(exc).__name__}).")


def _drain_pending(directory: Path, dsn: str, session: str, *,
                   paths: list[Path] | None = None) -> dict[Path, float]:
    retention = LOG_RETENTION_DAYS * 86400
    cutoff = time.time() - retention
    client = None
    attempted = 0
    deferred = {}
    for path in sorted(directory.glob("*.json") if paths is None else paths):
        if not re.fullmatch(r"(?:handled-)?[0-9a-f]{32}", path.stem):
            continue
        load_consent = (load_failure_reporting_consent if path.stem.startswith("handled-")
                        else load_crash_reporting_consent)
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            if report["session"] == session:
                continue
            consent = load_consent()
            if not consent or report["consent"] != consent:
                path.unlink(missing_ok=True)
                continue
            event = report["event"]
            if not isinstance(event, dict):
                raise ValueError("Invalid report event")
            if "native_pid" in report:
                native = _read_native_crash(
                    path.stem, int(report["native_pid"]), cutoff)
                if native is None:
                    path.unlink(missing_ok=True)
                    continue
                for key in ("extra", "tags"):
                    if key in native:
                        event.setdefault(key, {}).update(native.pop(key))
                event.update(native)
                event["breadcrumbs"] = _breadcrumb_history(
                    event.get("breadcrumbs", {}).get("values", []), _breadcrumb(
                        "native_crash", {"signal": event["exception"]["values"][0]["value"]},
                        level="fatal", timestamp=event["timestamp"]))
            timestamp = float(event["timestamp"])
            exception = event["exception"]
            tags = event.get("tags")
            if not event.get("breadcrumbs", {}).get("values"):
                operation = tags.get("operation", "application") if isinstance(tags, dict) else "application"
                event["breadcrumbs"] = _breadcrumb_history((), _breadcrumb(
                    "operation_failed" if path.stem.startswith("handled-") else "uncaught_python_exception",
                    {"operation": operation}, level=event.get("level", "error"), timestamp=timestamp))
        except (FileNotFoundError, AttributeError, KeyError, TypeError, ValueError):
            path.unlink(missing_ok=True)
            continue
        except OSError:
            continue

        if (timestamp < cutoff or not exception
                or (isinstance(tags, dict) and tags.get("operation") == "nexus_server")):
            path.unlink(missing_ok=True)
        elif dsn and attempted < _REPORTS_PER_LAUNCH:
            if client is None:
                client = _client(dsn)
            if load_consent() != consent:
                continue
            attempted += 1
            try:
                if _send_event(client, event, report) is None:
                    continue
            except _RejectedReport:
                pass
            except OSError as exc:
                now = time.time()
                retry_at = exc.retry_at if isinstance(exc, _RateLimited) else now + _DELIVERY_RETRY_DELAY
                if retry_at < min(timestamp, now) + retention:
                    deferred[path] = retry_at
                continue
            path.unlink(missing_ok=True)
    return deferred


def _field_lines(fields: dict):
    return (f"{key.replace('_', ' ').capitalize()}: {value}" for key, value in fields.items())


def _format_checkpoint(crumb: dict) -> str:
    clock = time.strftime("%H:%M:%S", time.gmtime(crumb["timestamp"]))
    data = crumb.get("data", {})
    operation = data.get("operation", "application")
    qualifiers = ", ".join(data[key] for key in ("component", "thread") if data.get(key))
    suffix = f" ({qualifiers})" if qualifiers else ""
    return f"[{clock} UTC] {operation}: {crumb['message']}{suffix}"


def _automatic_attachment(event: dict, report: dict) -> bytes:
    legacy_log = report.get("log")
    if isinstance(legacy_log, str) and legacy_log:
        data = redact_report_text(legacy_log).encode("utf-8", "replace")
        if len(data) <= MAX_LOG_BYTES:
            return data

    contexts = event.get("contexts", {})
    summary = {**event.get("tags", {}), "release": event.get("release", ""),
               "time_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(event["timestamp"]))}
    exception = event["exception"]["values"][-1]
    summary["failure"] = f"{exception['type']}: {exception['value']}"
    sections = [("Report", _field_lines(summary))]
    for key, info in contexts.items():
        if key in _REPORT_CONTEXTS and key != _SYSTEM_CONTEXT:
            sections.append((key.removeprefix("amethyst_").capitalize() + " information", _field_lines(info)))
    sections.append(("Workflow checkpoints",
                     map(_format_checkpoint, event.get("breadcrumbs", {}).get("values", []))))
    sections.append(("Python stack (most recent call last)", (
        _format_frame(frame) for frame in exception.get("stacktrace", {}).get("frames", [])
    )))
    extra = event.get("extra", {})
    sections.append(("OpenGL information", _field_lines(extra.get("opengl", {}))))
    for key, title in (("native_frames", "Native stack (most recent call first)"),
                       ("other_python_threads", "Other Python threads (most recent call last)")):
        if extra.get(key):
            sections.append((title, (extra[key],)))
    return format_report_log(report.get("warnings") or (), system_info=contexts.get(_SYSTEM_CONTEXT, {}),
                             sections=sections)


def _send_event(client, event, report):
    from sentry_sdk import Scope

    try:
        data = redact_automatic_text(_automatic_attachment(event, report).decode("utf-8")).encode("utf-8")
        if len(data) > MAX_LOG_BYTES:
            notice = b"\n[Diagnostics truncated]\n"
            data = data[:MAX_LOG_BYTES - len(notice)].rsplit(b"\n", 1)[0] + notice
    except (KeyError, OverflowError, TypeError, ValueError):
        status = "unavailable"
    else:
        scope = Scope()
        scope.add_attachment(bytes=data, filename=LOG_FILENAME, content_type="text/plain")
        try:
            return client.capture_event(event, scope=scope)
        except _RejectedReport:
            status = "rejected"
    return client.capture_event({**event, "tags": {**event.get("tags", {}), "diagnostics_attachment": status}})


def _failure_recorder(directory, consent, release, queue_report):
    sent = 0
    limits_path = directory / "failure-limits.json"

    def record(fingerprint, event, *, warnings=None):
        nonlocal sent
        if sent >= _REPORTS_PER_LAUNCH or load_failure_reporting_consent() != consent:
            return
        signature = sha256(json.dumps([consent, release, fingerprint]).encode()).hexdigest()
        with (directory / ".failure-lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if sent >= _REPORTS_PER_LAUNCH:
                return
            now = time.time()
            try:
                previous = json.loads(limits_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                previous = {}
            if not isinstance(previous, dict):
                previous = {}
            recent = {key: stamp for key, stamp in previous.items()
                      if isinstance(stamp, (int, float)) and 0 <= now - stamp < _FAILURE_INTERVAL}
            if signature in recent:
                return
            event_id = uuid4().hex
            scope = _workflow.get()
            if warnings is None and scope is not None:
                warnings = scope.warnings.copy()
            fields = {"warnings": [redact_automatic_text(line)[:512]
                                   for line in deque(warnings, maxlen=MAX_LOG_LINES)]} if warnings else {}
            if queue_report(event_id, {"timestamp": now, **event}, handled=True, **fields):
                sent += 1
                recent[signature] = now
                write_atomic_text(limits_path, json.dumps(recent))

    return record


def start() -> None:
    global _failure_sink, _native_context_sink, _crash_breadcrumbs
    consent = load_crash_reporting_consent()
    failure_consent = load_failure_reporting_consent()
    dsn = os.environ.get("SENTRY_DSN", _DEFAULT_DSN)
    directory = _report_directory()
    session = uuid4().hex
    if (consent or failure_consent) and dsn:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        metadata = {**_report_metadata(), "level": "fatal"}

        def queue_report(report_id, event, *, handled=False, **fields):
            token = failure_consent if handled else consent
            load_consent = load_failure_reporting_consent if handled else load_crash_reporting_consent
            if load_consent() != token:
                return False
            prefix = "handled-" if handled else ""
            tags = {**metadata["tags"], **event.get("tags", {})}
            event = {**metadata, **event, "event_id": report_id, "tags": tags}
            try:
                system_info = report_system_info()
            except Exception:
                system_info = {}
            if system_info:
                event.setdefault("contexts", {})[_SYSTEM_CONTEXT] = system_info
                tags.update({tag: system_info[key] for key, tag in _SYSTEM_TAGS.items()
                             if key in system_info})
            report = {
                "consent": token, "session": session,
                "event": event,
                **fields,
            }
            write_atomic_text(directory / f"{prefix}{report_id}.json", json.dumps(report))
            return True

        if failure_consent:
            _failure_sink = _failure_recorder(directory, failure_consent, metadata["release"], queue_report)

    if consent and dsn:
        crash_breadcrumbs = deque([_breadcrumb("reporting_started", {"operation": "application"})],
                                  maxlen=MAX_BREADCRUMBS)
        _crash_breadcrumbs = crash_breadcrumbs
        event_id = uuid4().hex
        fault = _fault_path(event_id, os.getpid())
        if stderr.install_faulthandler(report_path=fault) and stderr.fault_log_path() == fault:
            last_context = None

            def save_native_context():
                nonlocal last_context
                event = {"breadcrumbs": {"values": list(crash_breadcrumbs)}}
                graphics = next(reversed(_nif_viewports.values()), None)
                if graphics is not None:
                    event.update(tags={"nif_viewer_active": "true"}, extra={"opengl": graphics})
                if event == last_context:
                    return
                if queue_report(event_id, event, native_pid=os.getpid()):
                    last_context = event

            with _diagnostics_lock:
                _native_context_sink = save_native_context
                _save_native_context()

        attempts = count()

        def capture(exc_type, error, tb):
            try:
                if (issubclass(exc_type, (SystemExit, KeyboardInterrupt, GeneratorExit))
                        or next(attempts) >= _REPORTS_PER_LAUNCH):
                    return
                traceback = deque(walk_tb(tb), maxlen=_MAX_FRAMES)
                frames = [_frame(frame.f_code.co_filename, line, frame.f_code.co_name)
                          for frame, line in traceback]
                name = exc_type.__name__
                event = {
                    "timestamp": time.time(),
                    "exception": _exception(name if name.isidentifier() else "PythonException",
                                            "Uncaught Python exception", frames),
                    "contexts": {_ERROR_CONTEXT: _error_context(error)},
                }
                with _diagnostics_lock:
                    event["breadcrumbs"] = _breadcrumb_history(crash_breadcrumbs, _breadcrumb(
                        "uncaught_python_exception", {"exception": event["exception"]["values"][0]["type"],
                                                      "thread": _thread_role()},
                        level="fatal", timestamp=event["timestamp"]))
                    graphics = next(reversed(_nif_viewports.values()), None)
                if _in_nif_viewport(frames):
                    event["tags"] = {"operation": Failure.NIF_OPENGL.name.lower()}
                    if graphics is not None:
                        event["extra"] = {"opengl": graphics}
                queue_report(uuid4().hex, event)
            except Exception:
                pass

        previous_main_hook = sys.excepthook
        previous_thread_hook = threading.excepthook

        def main_hook(exc_type, exc, tb):
            capture(exc_type, exc, tb)
            previous_main_hook(exc_type, exc, tb)

        def thread_hook(args):
            capture(args.exc_type, args.exc_value, args.exc_traceback)
            previous_thread_hook(args)

        sys.excepthook = main_hook
        threading.excepthook = thread_hook

    if directory.is_dir():
        threading.Thread(target=_send_pending, args=(directory, dsn, session),
                         name="crash-reports", daemon=True).start()
