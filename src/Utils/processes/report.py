"""Track whether a Play click actually got a process running.

A launch can fail in a dozen places - no Proton found, no
Steam/Heroic/Lutris/Faugus route matched, the xdg-open handler chain
exhausted, the spawned process dying
instantly - and several of them only find out from a watcher thread long after
the launch call returned. Rather than thread a callback through every one of
those paths, the Play handler opens a report for the duration of the launch:
the spawn helpers record into the report bound to the calling thread, and late
failures reach the same object through the reference their watcher captured.

Nothing here is Play-specific except who opens the report - with no report
bound (tool launches, wizards, CLI) every call is a no-op.
"""

from __future__ import annotations

import errno
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from os import SEEK_END
from pathlib import Path
from typing import Callable, Optional

from Utils.diagnostics.report_logs import automatic_warning_lines, process_failure_codes, process_failure_kind

# A non-zero exit this soon after spawning means the launch never got off the
# ground. Later exits are the user quitting (or a mid-session crash), which is
# not something to raise a "couldn't launch" popup for.
EARLY_EXIT_SECONDS = 30.0
_PROTON_BUILD = re.compile(
    r"(?i)(?:GE-Proton|Proton(?:-GE)?)[- ]?\d[0-9.-]*(?:-[ab])?|Proton (?:- )?(?:Experimental|Hotfix)")
_local = threading.local()


def windows_process_context(cmd, env, *, game=None, proton_script=None):
    from Utils.diagnostics.crash_reports import _path_status

    program_names = {Path(part).name for part in map(str, cmd) if not part.startswith("-")}
    route = "direct"
    if env.get("_AMM_BOTTLES_PREFIX") or "com.usebottles.bottles" in cmd:
        route = "bottles"
    elif "com.valvesoftware.Steam" in cmd:
        route = "steam_flatpak"
    elif "umu-run" in program_names:
        route = "umu"
    elif "_v2-entry-point" in program_names or "pressure-vessel-wrap" in program_names:
        route = "steam_runtime"
    facts = {"runtime_route": route, "host_forwarded": int("flatpak-spawn" in program_names),
             "display_x11": int(bool(env.get("DISPLAY"))),
             "display_wayland": int(bool(env.get("WAYLAND_DISPLAY"))),
             "dll_overrides": int(bool(env.get("WINEDLLOVERRIDES")))}
    compat = env.get("STEAM_COMPAT_DATA_PATH")
    wine = env.get("WINEPREFIX")
    if proton_script is not None:
        facts["runner_file_status"] = _path_status(proton_script)
    if wine and (route in {"umu", "bottles"} or not compat
                 or proton_script is not None and Path(proton_script).name in {"wine", "wine64"}):
        prefix = Path(wine)
        if not (prefix / "drive_c").is_dir() and (prefix / "pfx").is_dir():
            prefix = prefix / "pfx"
    elif compat:
        prefix = Path(compat) / "pfx"
    else:
        return facts
    facts["prefix_status"] = _path_status(prefix)
    facts["prefix_drive_c_status"] = _path_status(prefix / "drive_c")
    facts["prefix_registry_status"] = _path_status(prefix / "system.reg")
    facts["prefix_kernel32_status"] = _path_status(prefix / "drive_c/windows/system32/kernel32.dll")
    facts["prefix_wow64_kernel32_status"] = _path_status(prefix / "drive_c/windows/syswow64/kernel32.dll")
    if compat:
        try:
            with (Path(compat) / "version").open("r", encoding="ascii", errors="replace") as stream:
                version = stream.readline(64).strip()
            if re.fullmatch(r"(?:GE-Proton)?\d[0-9.-]{0,36}", version):
                facts["prefix_version"] = version
        except OSError:
            pass
    try:
        configured = game.get_prefix_path() if game is not None else None
        if configured is not None:
            facts["prefix_matches_game"] = int(prefix.resolve() == Path(configured).resolve())
    except (OSError, RuntimeError, AttributeError):
        pass
    return facts


class LaunchReport:
    """Outcome of one launch attempt. Fires ``on_fail(detail)`` at most once."""

    def __init__(self, on_fail: Callable[[str], None], *, log_fn=None):
        self._on_fail = on_fail
        self._log = log_fn
        self._lock = threading.Lock()
        self._spawned = False
        self._fired = False
        self._cancelled = False
        self._last_note = ""
        self._route = ""
        self._stage = ""
        self._runner = ""
        self._handoff_status: int | None = None
        self._handoff_error: OSError | None = None

    @property
    def spawned(self) -> bool:
        return self._spawned

    def note(self, message: str) -> None:
        """Remember the newest log line: launch paths that give up do so with a
        log message and a bare ``return``, so the last line is the reason."""
        if not message:
            return
        with self._lock:
            self._last_note = str(message).strip()

    def mark_spawned(self) -> None:
        with self._lock:
            self._spawned = True

    def set_route(self, route: str) -> None:
        with self._lock:
            if route != self._route:
                self._stage = ""
                self._runner = ""
            self._route = route
            self._handoff_status = None
            self._handoff_error = None

    def mark_stage(self, stage: str) -> None:
        with self._lock:
            self._stage = stage

    def set_runner(self, name: str) -> None:
        with self._lock:
            if _PROTON_BUILD.fullmatch(name):
                self._runner = name

    def note_handoff_failure(self, *, status: int | None = None, error: OSError | None = None) -> None:
        with self._lock:
            self._handoff_status = status
            self._handoff_error = error

    def mark_cancelled(self) -> None:
        """Suppress failure reporting after a user intentionally stops it.

        Stop sends SIGTERM and may follow with SIGKILL, so the watched process
        exits non-zero inside the normal early-failure window. That exit is an
        expected result of the user's action, not evidence that launch failed.
        """
        with self._lock:
            self._cancelled = True

    def mark_failed(self, detail: str = "", *, status: int | None = None,
                    step: str = "", error: BaseException | None = None,
                    elapsed: float | None = None) -> None:
        with self._lock:
            if self._fired or self._cancelled:
                return
            self._fired = True
            note = self._last_note
            route, stage, runner = self._route, self._stage, self._runner
            if step == "launcher_handoff_failed":
                status, error = self._handoff_status, self._handoff_error
        if self._log is not None:
            fields = [step or "start_process"]
            if route:
                fields.append(f"route={route}")
            if stage:
                fields.append(f"stage={stage}")
            if runner:
                fields.append(f"runner={runner}")
            if status is not None:
                fields.append(f"exit={status}")
            if elapsed is not None:
                fields.append(f"elapsed={elapsed:.2f}s")
            if error is not None:
                fields.append(f"exception={type(error).__name__}")
            try:
                self._log(f"Play failed ({', '.join(fields)}): {strip_marker(detail or note)}".rstrip())
            except Exception:
                pass
        try:
            self._on_fail(detail or note)
        except Exception:
            pass

    def finish(self) -> None:
        """Call once the launch call returns: reaching no spawn at all means
        the launch failed, and the last log line says why."""
        if not self._spawned:
            self.mark_failed(step="spawn_not_recorded")


def current() -> Optional[LaunchReport]:
    """The report bound to this thread, or None outside a launch."""
    return getattr(_local, "report", None)


@contextmanager
def bind(rep: Optional[LaunchReport]):
    """Bind *rep* to the calling thread for the duration of the block.

    Watcher threads use this to re-enter the report before running a fallback
    chain, so the chain's own spawns are still recorded.
    """
    prev = getattr(_local, "report", None)
    _local.report = rep
    try:
        yield rep
    finally:
        _local.report = prev


@contextmanager
def report(on_fail: Callable[[str], None], *, log_fn=None):
    """Open a report for a launch attempt; yields it so the caller can
    ``finish()`` once the (synchronous part of the) launch has returned."""
    rep = LaunchReport(on_fail, log_fn=log_fn)
    with bind(rep):
        yield rep


def note(message: str) -> None:
    rep = current()
    if rep is not None:
        rep.note(message)


def mark_spawned() -> None:
    rep = current()
    if rep is not None:
        rep.mark_spawned()


def set_route(route: str) -> None:
    rep = current()
    if rep is not None:
        rep.set_route(route)


def mark_stage(stage: str) -> None:
    rep = current()
    if rep is not None:
        rep.mark_stage(stage)


def set_runner(name: str) -> None:
    rep = current()
    if rep is not None:
        rep.set_runner(name)


def mark_failed(detail: str = "", *, step: str = "", error: BaseException | None = None) -> None:
    rep = current()
    if rep is not None:
        rep.mark_failed(detail, step=step, error=error)


# Prefix stamped on a diagnosed failure so the popup can tell "here is the fix"
# apart from "it exited with code 1" without re-parsing the text.
_ACTIONABLE = "✓ "


def actionable(detail: str) -> str:
    """Mark *detail* as a diagnosed failure that already states its own fix."""
    return detail if is_actionable(detail) else _ACTIONABLE + detail


def is_actionable(detail: str) -> bool:
    """Whether *detail* is a diagnosed failure carrying its own fix."""
    return detail.startswith(_ACTIONABLE)


def strip_marker(detail: str) -> str:
    """Return *detail* without the actionable marker."""
    return detail[len(_ACTIONABLE):] if is_actionable(detail) else detail


def explain_stderr(tail: str) -> str:
    """Turn a known launcher error in *tail* into advice, or return ''.

    A launcher that refuses to start prints a precise reason and exits, but the
    raw text is developer-facing ("unable to find installation of Proton
    runtime proton_8"). Where the fix is a specific user action, say that
    instead - a popup that only shows an exit code sends people to the logs.
    """
    if not tail:
        return ""
    low = tail.lower()

    # me3 (FROMSOFTWARE games) picks the Proton build Steam has mapped for the
    # app, falling back to a hardcoded "verified on Deck" version that is often
    # not installed. Setting the app's compatibility tool in Steam wins over it.
    marker = "unable to find installation of proton runtime"
    if marker in low:
        wanted = tail[low.index(marker) + len(marker):].strip().split()
        version = wanted[0].strip("\"'.,") if wanted else ""
        named = f" ({version})" if version else ""
        return (
            _ACTIONABLE
            + "The mod loader asked for a Proton version that is not installed"
            f"{named}.\n\n"
            "In Steam, right-click the game → Properties → Compatibility → "
            "tick \"Force the use of a specific Steam Play compatibility "
            "tool\" and pick an installed Proton (Proton 10 or a GE-Proton "
            "build). That setting overrides the loader's default."
        )
    return ""


def mark_exit(rep: Optional[LaunchReport], started: float, rc: int,
              label: str, stderr_tail: str | None = None) -> None:
    """Report a watched process's exit: only an immediate non-zero one counts
    as a failed launch (see EARLY_EXIT_SECONDS)."""
    if rep is None or rc == 0:
        return
    elapsed = time.monotonic() - started
    if elapsed > EARLY_EXIT_SECONDS:
        return
    advice = explain_stderr(stderr_tail or "")
    rep.mark_failed(advice or f"{label} exited immediately with code {rc}.", status=rc,
                    step="loader_proton_missing" if advice else "process_exit", elapsed=elapsed)


class WizardOutput:
    def __init__(self):
        self.lines: deque[str] = deque(maxlen=12)
        self.first_lines: list[str] = []
        self.codes = set()
        self.context = {}
        self.has_output = False
        self.has_traceback = False

    def add(self, text: str) -> None:
        if text.strip():
            self.has_output = True
            self.codes.update(process_failure_codes(text))
            self.has_traceback |= "Traceback (most recent call last)" in text
            for line in automatic_warning_lines(text, process_output=True):
                if len(self.first_lines) < 6:
                    self.first_lines.append(line)
                self.lines.append(line)

    def read_tail(self, path: Path) -> None:
        try:
            with path.open("rb") as stream:
                size = stream.seek(0, SEEK_END)
                offset = max(0, size - 8192)
                stream.seek(offset)
                tail = stream.read(8192)
            self.has_output |= bool(tail)
            if offset:
                tail = tail.partition(b"\n")[2]
            self.add(tail.decode("utf-8", "replace"))
        except OSError:
            pass


def capture_wizard_output(owner, *, cmd=None, env=None, game=None,
                          proton_script=None) -> WizardOutput | None:
    if owner is None:
        return None
    from Utils.diagnostics.crash_reports import failure_reporting_enabled

    if not failure_reporting_enabled():
        return None
    output = WizardOutput()
    if cmd is not None and env is not None:
        try:
            output.context = windows_process_context(cmd, env, game=game or getattr(owner, "_game", None),
                                                     proton_script=proton_script)
        except Exception:
            pass
    return output


def wizard_failure(owner, runner: str, *, started: float | None = None, finished: float | None = None,
                   status: int | None = None, error: BaseException | None = None,
                   output: WizardOutput | None = None, game=None, runner_build: str = "",
                   step: str = "", cancel_codes: tuple[int, ...] = ()) -> None:
    # A code the tool uses for "user cancelled" is only a failure when the
    # output shows a crash (the proton script also exits 1 on a traceback).
    if status in cancel_codes and not (output is not None and (output.has_traceback or output.codes)):
        return
    elapsed = None
    if started is not None:
        elapsed = (time.monotonic() if finished is None else finished) - started
    if owner is None or (elapsed is not None and (
            not status or status in (-15, -9, -2, 130, 137, 143)
            or elapsed > EARLY_EXIT_SECONDS)):
        return
    from Utils.diagnostics.crash_reports import (
        Failure, built_in_component, failure_reporting_enabled, report_failure,
    )
    if not failure_reporting_enabled():
        return
    component = built_in_component(owner, "wizards_qt")
    if component:
        outcome = "early_exit" if started is not None else "launch_failed"
        step = step or ("process_exit" if started is not None else "start_process")
        if game is None:
            game = getattr(owner, "_game", None)
        launch = {"route": runner, "failure_step": step, "exit_status": status}
        if (prefix_mode := getattr(owner, "_prefix_mode", "")) in {"isolated", "shared", "game"}:
            launch["prefix_mode"] = prefix_mode
        if output is not None:
            launch.update(output.context)
            if output_reason := process_failure_kind(output.codes):
                launch["output_reason"] = output_reason
        notes = [f"Wizard: {component}", f"Launch route: {runner}", f"Failure step: {step}"]
        if _PROTON_BUILD.fullmatch(runner_build):
            launch["runner"] = runner_build
            notes.append(f"Runner build: {runner_build}")
        if elapsed is not None:
            launch["exit_after_ms"] = round(elapsed * 1000)
            notes.append(f"Process exited with code {status} after {elapsed:.2f} seconds.")
        if error is not None:
            notes.append(f"Launch exception: {type(error).__name__}.")
            if isinstance(error, OSError) and error.errno in errno.errorcode:
                notes.append(f"OS error: {errno.errorcode[error.errno]} ({error.errno}).")
        if output is not None and output.lines:
            launch["output"] = "warnings_attached"
            notes.append("Captured process warnings and errors:")
            notes.extend(dict.fromkeys((*output.first_lines, *output.lines)))
        elif output is not None and output.has_output:
            launch["output"] = "no_warning_lines"
            notes.append("The process produced output without recognized diagnostic lines.")
        else:
            launch["output"] = "empty" if output is not None else "unavailable"
            notes.append("No process output was captured.")
        report_failure(Failure.WIZARD_LAUNCH, component=component, reason=f"{runner}_{outcome}",
                       stage=runner, step=step,
                       status=error.errno if isinstance(error, OSError) else status,
                       warnings=tuple(notes), launch=launch, game=game, error=error)
