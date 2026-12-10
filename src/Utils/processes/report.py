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

import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import Callable, Optional

from Utils.diagnostics.report_logs import MAX_BREADCRUMBS, MAX_LOG_LINES, automatic_warning_lines

# A non-zero exit this soon after spawning means the launch never got off the
# ground. Later exits are the user quitting (or a mid-session crash), which is
# not something to raise a "couldn't launch" popup for.
EARLY_EXIT_SECONDS = 30.0

_local = threading.local()


class LaunchReport:
    """Outcome of one launch attempt. Fires ``on_fail(detail)`` at most once."""

    def __init__(self, on_fail: Callable[[str], None], *, game=None, workflow: str = ""):
        self._on_fail = on_fail
        self._lock = threading.Lock()
        self._spawned = False
        self._fired = False
        self._cancelled = False
        self._last_note = ""
        self._game = game
        self._workflow = workflow
        self._route = ""
        self._handoff_status: int | None = None
        self._handoff_error: OSError | None = None
        self._warnings: deque[str] | None = None
        self._breadcrumbs: deque[dict] = deque(maxlen=MAX_BREADCRUMBS)
        if game is not None:
            from Utils.diagnostics.crash_reports import failure_reporting_enabled, reporting_breadcrumb
            if failure_reporting_enabled():
                self._warnings = deque(maxlen=MAX_LOG_LINES)
                entry = reporting_breadcrumb(workflow or "game_launch", "started")
                if entry is not None:
                    self._breadcrumbs.append(entry)

    @property
    def spawned(self) -> bool:
        return self._spawned

    def note(self, message: str) -> None:
        """Remember the newest log line: launch paths that give up do so with a
        log message and a bare ``return``, so the last line is the reason."""
        if not message:
            return
        text = str(message).strip()
        with self._lock:
            self._last_note = text
            if self._warnings is not None and not self._fired and not self._cancelled:
                self._warnings.extend(automatic_warning_lines(text.partition("\n")[0]))

    def mark_spawned(self) -> None:
        self._spawned = True

    def set_route(self, route: str) -> None:
        with self._lock:
            if route != self._route and self._warnings is not None and not self._fired and not self._cancelled:
                from Utils.diagnostics.crash_reports import reporting_breadcrumb
                entry = reporting_breadcrumb(self._workflow or "game_launch", route)
                if entry is not None:
                    self._breadcrumbs.append(entry)
            self._route = route
            self._handoff_status = None
            self._handoff_error = None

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
                    step: str = "", error: BaseException | None = None) -> None:
        with self._lock:
            if self._fired or self._cancelled:
                return
            self._fired = True
            cb, note, route = self._on_fail, self._last_note, self._route
            warnings = tuple(self._warnings or ())
            breadcrumbs = tuple(self._breadcrumbs)
            early_exit = status is not None
            if early_exit and self._warnings is not None:
                warnings += (f"Game process exited with code {status} during launch.",)
            if step == "launcher_handoff_failed":
                status, error = self._handoff_status, self._handoff_error
        if self._game is not None:
            from Utils.diagnostics.crash_reports import Failure, built_in_component, report_failure
            report_failure(Failure.GAME_LAUNCH, component=built_in_component(self._game, "Games"),
                           reason="early_exit" if early_exit else "launch_failed",
                           status=status, error=error, workflow=self._workflow,
                           stage=route, step=step or ("process_exit" if early_exit else "start_process"),
                           warnings=warnings or None, breadcrumbs=breadcrumbs)
        try:
            cb(detail or note)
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
def report(on_fail: Callable[[str], None], *, game=None, workflow: str = ""):
    """Open a report for a launch attempt; yields it so the caller can
    ``finish()`` once the (synchronous part of the) launch has returned."""
    rep = LaunchReport(on_fail, game=game, workflow=workflow)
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
              label: str, stderr_tail: str = "") -> None:
    """Report a watched process's exit: only an immediate non-zero one counts
    as a failed launch (see EARLY_EXIT_SECONDS)."""
    if rep is None or rc == 0:
        return
    if time.monotonic() - started > EARLY_EXIT_SECONDS:
        return
    advice = explain_stderr(stderr_tail)
    if advice:
        rep.mark_failed(advice, status=rc, step="loader_proton_missing")
        return
    rep.mark_failed(f"{label} exited immediately with code {rc}.", status=rc)


def wizard_failure(owner, runner: str, *, started: float | None = None,
                   status: int | None = None, error: BaseException | None = None) -> None:
    if owner is None or (started is not None and (
            not status or status in (-15, -9, -2, 130, 137, 143)
            or time.monotonic() - started > EARLY_EXIT_SECONDS)):
        return
    from Utils.diagnostics.crash_reports import Failure, built_in_component, report_failure
    component = built_in_component(owner, "wizards_qt")
    if component:
        outcome = "early_exit" if started is not None else "launch_failed"
        report_failure(Failure.WIZARD_LAUNCH, component=component, reason=f"{runner}_{outcome}",
                       stage=runner, step="process_exit" if started is not None else "start_process",
                       status=error.errno if isinstance(error, OSError) else status)
