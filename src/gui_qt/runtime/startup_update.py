"""App update check answered before the main window loads a profile (GH#894)."""

from __future__ import annotations

import threading

from PySide6.QtCore import QEventLoop, QTimer

# Offline or on a stalled network the app must still open. The window repeats
# the check itself when no answer came in time.
_MAX_WAIT_MS = 5000


class StartupUpdateCheck:
    def __init__(self):
        self._started = False
        self._done = threading.Event()
        self._offer = None
        self.answered = False
        self.failure: tuple[str, str] | None = None     # (mode, status)
        self._status = "failed"

    def start(self) -> None:
        """Begin checking in the background, unless update prompts are muted."""
        from Utils.ui.config import load_update_notifications
        if not load_update_notifications():
            return
        self._started = True
        threading.Thread(target=self._run, daemon=True, name="startup-update").start()

    def _run(self) -> None:
        from Utils.github.app_updates import (
            check_for_app_update, is_flatpak, polish_flatpak_origin)
        try:
            from Utils.github.cache import clear_if_version_changed
            from version import __version__
            clear_if_version_changed(__version__)
            self._status, self._offer = check_for_app_update()
        except Exception:
            pass
        finally:
            self._done.set()
        if is_flatpak():
            polish_flatpak_origin()

    def wait(self) -> None:
        """Wait for the answer, up to the limit."""
        if not self._started:
            return
        if not self._done.is_set():
            loop = QEventLoop()
            poll = QTimer(loop)
            poll.timeout.connect(lambda: loop.quit() if self._done.is_set() else None)
            poll.start(20)
            QTimer.singleShot(_MAX_WAIT_MS, loop, loop.quit)
            loop.exec()
            poll.stop()
        self.answered = self._done.is_set() and self._status != "failed"

    def prompt(self, splash=None) -> bool:
        """Ask about a found update; False means exit instead of loading."""
        if not self.answered or self._offer is None:
            return True
        from Utils.github.app_updates import start_app_update
        from gui_qt.runtime.instance_check import _show_warning
        from gui_qt.support.update import StartupUpdateDialog
        dialog = StartupUpdateDialog(self._offer)
        _show_warning(dialog, splash)
        if dialog.quit_requested:
            return False
        if not dialog.update_requested:
            return True
        _current, latest, mode, _pre, _downgrade, url = self._offer
        status = start_app_update(mode, latest, url)
        if status == "launched":
            return False
        self.failure = (mode, status)
        return True
