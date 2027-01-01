"""Failure reporting for synchronous Windows dependency setup."""

from __future__ import annotations

import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from inspect import signature
from pathlib import Path

from Utils.diagnostics.crash_reports import (
    Failure, built_in_component, failure_reporting_enabled, mark_reporting_stage,
    report_failure, reporting_log, reporting_operation, reporting_snapshot,
)
from Utils.diagnostics.report_logs import (
    MAX_LOG_LINES, automatic_warning_lines, process_failure_codes, process_failure_kind,
)
from Utils.operations import OperationBusy, OperationCancelled

_active = ContextVar("dependency_installation", default=None)
_TOKEN = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,63}")
_RUNNER_BUILD = re.compile(
    r"(?i)(?:(?:GE-Proton|Proton(?:-GE)?|wine(?:-ge|-staging|-lutris)?|lutris|soda|caffe|vaniglia)"
    r"[- ]?\d[0-9.-]{0,36}[a-z]?(?:[-_]x86_64)?(?: \(Beta\))?|"
    r"Proton (?:- )?(?:Experimental|Hotfix)|Proton-GE Latest)"
)
_PROTON_VERSION = re.compile(
    r"(?i)\d{1,20}\s+((?:proton|ge-proton|experimental|hotfix)"
    r"[- ]?\d[0-9.-]{0,36}[a-z]?(?:-x86_64)?)"
)
_CANCELLED = (InterruptedError, OperationBusy, OperationCancelled)


def _token(value):
    value = str(value)
    if value in {"fontsmooth=rgb", "fontsmooth=bgr", "fontsmooth=gray", "fontsmooth=disable"}:
        value = value.replace("=", "_")
    return value.lower() if _TOKEN.fullmatch(value) else "unknown"


class DependencyReport:
    def __init__(self, dependency, game, wizard, source):
        self.dependency = dependency
        self.game = game
        self.started = time.monotonic()
        self.stage = "preflight"
        self.reason = ""
        self.error = None
        self.success = False
        self.output = ()
        self.process_context = {}
        self.fields = {"dependency": dependency, "verification": "not_run"}
        self.set_context(game, wizard, source)

    def set_context(self, game=None, wizard=None, source=""):
        if game is None and wizard is not None:
            game = getattr(wizard, "_game", None)
        if game is not None:
            self.game = getattr(game, "reporting_game", game)
            if hasattr(game, "reporting_game") and not source:
                source = "prefix_tools"
        component = built_in_component(wizard, "wizards_qt") if wizard is not None else ""
        if component:
            self.fields.update(wizard=component, source="wizard")
        elif source:
            self.fields.setdefault("source", source)

    def set_runner(self, script):
        if script is None:
            return
        path = Path(script)
        self.fields["runner_type"] = "wine" if path.name in ("wine", "wine64") else "proton"
        self.fields["runner_source"] = "resolved"
        self.fields.pop("runner", None)
        self.fields.pop("runner_version", None)
        for parent in (path.parent, path.parent.parent, path.parent.parent.parent):
            if _RUNNER_BUILD.fullmatch(parent.name):
                self.fields["runner"] = parent.name
                break
        if path.name == "proton":
            try:
                with (path.parent / "version").open("r", encoding="utf-8", errors="replace") as stream:
                    match = _PROTON_VERSION.fullmatch(stream.readline(160).strip())
                if match:
                    self.fields["runner_version"] = match[1]
            except OSError:
                pass

    def checkpoint(self, stage, *, method="", version=""):
        self.stage = stage
        self.reason = ""
        self.error = None
        if method:
            self.fields["method"] = method
            if method == "protontricks":
                self.fields.pop("runner", None)
                self.fields.pop("runner_version", None)
                self.fields.pop("runner_source", None)
                self.fields["runner_type"] = "proton"
            for key in ("exit_status", "timed_out", "timeout_seconds", "output", "output_reason"):
                self.fields.pop(key, None)
            self.output = ()
            self.process_context = {}
            self.fields["verification"] = "not_run"
        if version and re.fullmatch(r"\d+(?:\.\d+){0,3}", version):
            self.fields["version"] = version
        mark_reporting_stage(stage)

    def process(self, status, output, timeout):
        self.fields.update(timeout_seconds=timeout, timed_out=int(status is None))
        self.fields.pop("exit_status", None)
        if status is not None:
            self.fields["exit_status"] = status
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        lines = list(automatic_warning_lines((output or "")[-16000:], process_output=True))
        self.output = tuple(dict.fromkeys((*lines[:6], *lines[-12:])))
        self.fields.pop("output_reason", None)
        if output_reason := process_failure_kind(process_failure_codes(output or "")):
            self.fields["output_reason"] = output_reason
        self.fields["output"] = ("warnings_attached" if self.output else
                                 "no_warning_lines" if output else "empty")
        if status is None:
            self.reason = "timeout"

    def failure(self, reason, error=None):
        if reason:
            self.reason = reason
        self.error = error

    def verification(self, detected):
        self.fields["verification"] = ("passed" if detected is True else
                                       "failed" if detected is False else "unavailable")

    def capture_log(self, log_fn):
        if getattr(log_fn, "_dependency_report", None) is self:
            return log_fn
        from Utils.app_log import safe_log
        log = reporting_log(safe_log(log_fn))
        log._dependency_report = self
        return log

    def send(self):
        self.fields["elapsed_ms"] = round((time.monotonic() - self.started) * 1000)
        self.fields.setdefault("source", "manual")
        self.fields.setdefault("output", "unavailable")
        warnings = list(reporting_snapshot().get("warnings", ()))
        if self.output:
            warnings.extend(("Captured installer warnings and errors:", *self.output))
        report_failure(
            Failure.WINDOWS_DEPENDENCY_INSTALL, component=self.fields.get("wizard", ""),
            game=self.game, stage=self.stage, reason=self.reason or f"{self.stage}_failed",
            status=self.fields.get("exit_status"), error=self.error,
            dependency={**self.fields, **self.process_context}, warnings=tuple(warnings[-MAX_LOG_LINES:]),
        )


@contextmanager
def dependency_report(dependency, *, game=None, wizard=None, source="", runner=None, cancel=None):
    if not failure_reporting_enabled():
        yield None
        return
    dependency = _token(dependency)
    current = _active.get()
    if current is not None and current.dependency == dependency:
        current.set_context(game, wizard, source)
        current.set_runner(runner)
        yield current
        return
    report = DependencyReport(dependency, game, wizard, source)
    report.set_runner(runner)
    with reporting_operation("windows_dependency_install"):
        token = _active.set(report)
        cancelled = False
        raised_error = None
        try:
            mark_reporting_stage(report.stage)
            yield report
        except _CANCELLED:
            cancelled = True
            raise
        except Exception as exc:
            raised_error = exc
            if report.error is None:
                report.error = exc
            raise
        except BaseException:
            cancelled = True
            raise
        finally:
            try:
                if (not report.success and not cancelled
                        and not (cancel is not None and cancel.is_set())
                        and report.reason not in {"prefix_in_use", "prefix_busy"}
                        and not isinstance(report.error, _CANCELLED)):
                    try:
                        report.send()
                        if raised_error is not None:
                            raised_error._amethyst_dependency_reported = True
                    except Exception:
                        pass
            finally:
                _active.reset(token)


def report_dependency(dependency):
    def decorate(function):
        parameters = signature(function)

        @wraps(function)
        def run(*args, **kwargs):
            if not failure_reporting_enabled():
                return function(*args, **kwargs)
            bound = parameters.bind(*args, **kwargs)
            bound.apply_defaults()
            fields = bound.arguments
            name = dependency(fields) if callable(dependency) else dependency
            with dependency_report(
                name, game=fields.get("report_game") or fields.get("game"), wizard=fields.get("wizard"),
                source=fields.get("source", ""), runner=fields.get("proton_script", fields.get("proton")),
            ) as report:
                if report is not None and "log_fn" in fields:
                    fields["log_fn"] = report.capture_log(fields["log_fn"])
                try:
                    result = function(*bound.args, **bound.kwargs)
                except Exception:
                    if report is not None:
                        report.success = False
                    raise
                if report is not None:
                    report.success = bool(result)
                return result
        return run
    return decorate


def dependency_stage(stage, *, method="", version="", runner=None):
    if report := _active.get():
        report.set_runner(runner)
        report.checkpoint(stage, method=method, version=version)


def dependency_steam_runner(steam_id):
    if report := _active.get():
        from Utils.launchers.steam import find_proton_for_game
        try:
            runner = find_proton_for_game(steam_id)
            if runner is not None:
                report.set_runner(runner)
                report.fields["runner_source"] = "steam_configuration"
        except Exception:
            pass


def dependency_process(status, output, timeout):
    if report := _active.get():
        report.process(status, output, timeout)


def dependency_process_context(cmd, env, proton_script):
    if report := _active.get():
        try:
            from Utils.processes.report import windows_process_context
            report.process_context = windows_process_context(
                cmd, env, game=report.game, proton_script=proton_script)
        except Exception:
            pass


def dependency_failure(reason, error=None):
    if report := _active.get():
        report.failure(reason, error)


def dependency_verification(detected):
    if report := _active.get():
        report.verification(detected)
