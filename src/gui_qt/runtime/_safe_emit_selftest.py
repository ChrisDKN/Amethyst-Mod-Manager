"""Run with: QT_QPA_PLATFORM=offscreen python -m gui_qt.runtime._safe_emit_selftest"""

from __future__ import annotations

import threading
import unittest

import shiboken6
from PySide6.QtCore import QCoreApplication, QObject, Signal

from gui_qt.runtime import safe_emit as module
from gui_qt.runtime.safe_emit import safe_emit, start_signal_delivery


class _View(QObject):
    got = Signal(int)


def _on_worker(fn) -> None:
    thread = threading.Thread(target=fn)
    thread.start()
    thread.join()


class SafeEmitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])
        start_signal_delivery()

    def setUp(self):
        self.addCleanup(module._stopping.clear)
        self.view = _View()
        self.seen = []
        self.view.got.connect(
            lambda n: self.seen.append((n, threading.current_thread())))

    def values(self):
        return [n for n, _thread in self.seen]

    def test_worker_emit_waits_for_the_ui_thread(self):
        _on_worker(lambda: safe_emit(self.view.got, 1))
        self.assertEqual(self.seen, [])
        self.app.processEvents()
        self.assertEqual(self.seen, [(1, threading.main_thread())])

    def test_ui_thread_emit_is_immediate(self):
        safe_emit(self.view.got, 1)
        self.assertEqual(self.values(), [1])

    def test_worker_emits_keep_their_order(self):
        _on_worker(lambda: [safe_emit(self.view.got, n) for n in range(500)])
        self.app.processEvents()
        self.assertEqual(self.values(), list(range(500)))

    def test_emit_for_a_deleted_view_is_dropped(self):
        signal = self.view.got
        _on_worker(lambda: safe_emit(signal, 1))
        shiboken6.delete(self.view)
        _on_worker(lambda: safe_emit(signal, 2))
        self.app.processEvents()
        self.assertEqual(self.seen, [])

    def test_nothing_is_delivered_once_stopped(self):
        _on_worker(lambda: safe_emit(self.view.got, 1))
        module.stop_signal_delivery()
        _on_worker(lambda: safe_emit(self.view.got, 2))
        self.app.processEvents()
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
