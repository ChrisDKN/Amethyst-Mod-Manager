"""safe_emit - emit a Signal that may have lost its C++ owner.

Wizard views hand their bound Signals to daemon workers (and to portal
file-picker callbacks, which fire on a worker thread).  If the user closes
the tab while the worker is still running, the view is deleteLater()'d and a
later ``sig.emit(...)`` raises ``RuntimeError: Signal source has been
deleted`` - which, raised inside a worker's except handler, kills the whole
thread.  The views' ``_closing`` guards only protect the slot side; this
protects the emit side.  Late emits are simply dropped: the object they
would update no longer exists.

A worker must not even try the emit itself: if the UI thread is deleting the
view at that moment, PySide reads freed memory (a TypeError when lucky, a
segfault otherwise).  So workers hand the emit to a permanent object on the UI
thread, where it cannot overlap with a deletion.
"""

from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Signal

_stopping = threading.Event()
_delivery: _Delivery | None = None


class _Delivery(QObject):
    """Emits other objects' signals on the UI thread, which it belongs to."""

    requested = Signal(object)

    def __init__(self):
        super().__init__()
        self.requested.connect(self._deliver)

    def _deliver(self, request) -> None:
        sig, args = request
        _emit(sig, args)


def start_signal_delivery() -> None:
    """Call on the UI thread, once the QApplication exists."""
    global _delivery
    if _delivery is None:
        _delivery = _Delivery()


def stop_signal_delivery() -> None:
    _stopping.set()


def safe_emit(sig, *args) -> None:
    """Emit *sig* with *args*, dropping the emit if the owning QObject has
    already been deleted. Use for every emit that can fire after the view
    might have closed (worker threads, picker callbacks)."""
    if _delivery is None or threading.current_thread() is threading.main_thread():
        _emit(sig, args)
    elif not _stopping.is_set():
        _delivery.requested.emit((sig, args))


def _emit(sig, args) -> None:
    if _stopping.is_set():
        return
    try:
        sig.emit(*args)
    except RuntimeError:
        pass
    except TypeError as exc:
        if not _stopping.is_set():
            from Utils.diagnostics.crash_reports import annotate_signal_error
            annotate_signal_error(exc, sig, args)
            raise
