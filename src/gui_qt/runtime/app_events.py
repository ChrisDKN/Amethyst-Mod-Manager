"""One application-wide event filter shared by all permanent app-level handlers.

Qt runs an application filter for every event of every widget, and each Python
filter has to win the GIL back first. With busy workers that wait dominates, so
one filter looks the event type up once and only calls the handlers that want it.
"""

from __future__ import annotations

import weakref
from contextlib import contextmanager

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from gui_qt.runtime.callback_guard import _report


class _AppEvents(QObject):
    def __init__(self, app):
        super().__init__(app)
        self._handlers = []     # (weak handler, event types), newest first like Qt
        self._by_type = {}

    def _rebuild(self):
        self._handlers = [entry for entry in self._handlers
                          if (handler := entry[0]()) is not None and isValid(handler)]
        by_type = {}
        for reference, types in self._handlers:
            for kind in types:
                by_type.setdefault(kind, []).append(reference)
        self._by_type = {kind: tuple(entries) for kind, entries in by_type.items()}

    def add(self, handler, types):
        self._handlers.insert(0, (weakref.ref(handler), frozenset(types)))
        self._rebuild()

    def remove(self, handler):
        self._handlers = [entry for entry in self._handlers if entry[0]() is not handler]
        self._rebuild()

    def eventFilter(self, watched, event):      # noqa: N802 (Qt name)
        kind = event.type()
        for reference in self._by_type.get(kind, ()):
            handler = reference()
            if handler is None or not isValid(handler):
                continue
            # A handler before this one may have removed it.
            if reference not in self._by_type.get(kind, ()):
                continue
            try:
                if handler.eventFilter(watched, event):
                    return True
            except Exception:
                cls = type(handler)
                _report(f"{cls.__module__}.{cls.__qualname__}.eventFilter")
        return False


def watch_app_events(handler: QObject, *types) -> None:
    """Call *handler*'s eventFilter for application events of the given types."""
    app = QApplication.instance()
    hub = getattr(app, "_amethyst_app_events", None)
    if hub is None:
        hub = app._amethyst_app_events = _AppEvents(app)
        app.installEventFilter(hub)
    hub.add(handler, types)


@contextmanager
def app_events_paused():
    """Skip the shared filter while restyling, which sends thousands of events but no input."""
    app = QApplication.instance()
    hub = getattr(app, "_amethyst_app_events", None)
    if hub is not None:
        app.removeEventFilter(hub)
    try:
        yield
    finally:
        if hub is not None:
            app.installEventFilter(hub)


def unwatch_app_events(handler: QObject) -> None:
    hub = getattr(QApplication.instance(), "_amethyst_app_events", None)
    if hub is not None:
        hub.remove(handler)
