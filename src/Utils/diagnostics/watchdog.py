from __future__ import annotations

import sys
import threading
import time
from traceback import walk_stack
from uuid import uuid4


def _snapshot():
    from Utils.diagnostics.crash_reports import _frame, _format_frame

    main, workers = [], []
    for ident, current in sys._current_frames().items():
        if ident == threading.get_ident():
            continue
        frames = []
        for frame, line in walk_stack(current):
            entry = _frame(frame.f_code.co_filename, line, frame.f_code.co_name)
            if entry["in_app"]:
                frames.append(entry)
                if len(frames) == 25:
                    break
        if ident == threading.main_thread().ident:
            main = frames[::-1]
        elif frames and len(workers) < 6:
            workers.append("\n".join(map(_format_frame, reversed(frames[:6]))))
    return main, "\n\n".join(workers)


def start(app, record, *, timeout=15):
    from PySide6.QtCore import QTimer

    stopped = threading.Event()
    last_beat = time.monotonic()

    def heartbeat():
        nonlocal last_beat
        last_beat = time.monotonic()

    def watch():
        from Utils.diagnostics.crash_reports import _health_count, _origin

        seen = set()
        pending = None
        while not stopped.wait(min(1, timeout / 4)):
            beat = last_beat
            elapsed = time.monotonic() - beat
            try:
                if pending is not None:
                    started, report_id, event = pending
                    if beat != started:
                        pending = None
                        record(report_id, beat - started, recovered=event)
                    continue
                if elapsed < timeout or len(seen) >= 2:
                    continue
                main, workers = _snapshot()
                key = _origin(main)
                if not key or key in seen or beat != last_beat or stopped.is_set():
                    continue
                seen.add(key)
                report_id = uuid4().hex
                event = record(report_id, elapsed, main=main, workers=workers)
                if event is not None:
                    pending = beat, report_id, event
            except Exception:
                _health_count("freeze capture failed")

    timer = QTimer(app)
    timer.setInterval(min(1000, max(10, int(timeout * 200))))
    timer.timeout.connect(heartbeat)
    app.aboutToQuit.connect(stopped.set)
    timer.start()
    threading.Thread(target=watch, name="ui-watchdog", daemon=True).start()
