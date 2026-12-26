"""Writes the session log on its own thread, so a busy disk never stalls the UI."""

from __future__ import annotations

import threading
from collections import deque
from pathlib import Path

from Utils.diagnostics.privacy import redact_paths


class SessionLogWriter:
    def __init__(self, path: Path):
        self.path = path
        self.error = ""
        self._changed = threading.Condition()
        self._pending: deque[tuple[str, list]] = deque()
        self._writing = False
        self._thread = None

    def write(self, records) -> None:
        """Queue ``(line, timestamp)`` records for appending."""
        self._queue("a", records)

    def replace(self, records) -> None:
        """Queue ``(line, timestamp)`` records as the file's whole new content."""
        self._queue("w", records)

    def flush(self, timeout: float) -> bool:
        """Wait until everything queued is written; False when that takes too long."""
        with self._changed:
            return self._changed.wait_for(
                lambda: not self._pending and not self._writing, timeout)

    def _queue(self, mode, records):
        with self._changed:
            if self.error:
                return
            if mode == "w":
                self._pending.clear()
            self._pending.append((mode, list(records)))
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True, name="session-log")
                self._thread.start()
            self._changed.notify_all()

    def _run(self):
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._pending)
                mode, records = self._pending.popleft()
                while self._pending and self._pending[0][0] == "a":
                    records.extend(self._pending.popleft()[1])
                self._writing = True
            error = ""
            try:
                with open(self.path, mode, encoding="utf-8", errors="replace") as stream:
                    stream.write("".join(
                        f"[{timestamp}]  {redact_paths(line)}\n" for line, timestamp in records))
            except Exception as exc:
                error = f"could not write {self.path}: {exc}"
            with self._changed:
                self._writing = False
                if error:
                    self.error = error
                    self._pending.clear()
                self._changed.notify_all()
                if error:
                    return
