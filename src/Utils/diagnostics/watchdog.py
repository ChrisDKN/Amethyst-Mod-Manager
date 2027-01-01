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


def _pressure() -> dict:
    """How much of the last 10 s programs waited for memory, disk or CPU (percent)."""
    fields = {}
    for name in ("memory", "io", "cpu"):
        try:
            with open(f"/proc/pressure/{name}", encoding="ascii") as stream:
                some = stream.readline().split()
            fields[f"{name}_pressure"] = float(some[1].removeprefix("avg10="))
        except (OSError, ValueError, IndexError):
            pass
    return fields


def _cpu_times() -> tuple[float, float]:
    """CPU seconds used by the main thread and by the whole process."""
    clock = time.pthread_getcpuclockid(threading.main_thread().ident)
    return time.clock_gettime(clock), time.process_time()


def _stall_details(before: tuple[float, float]) -> dict:
    """Tells a busy app (CPU used) from a stalled system (no CPU, high pressure)."""
    try:
        main, process = (int((now - then) * 1000) for now, then in zip(_cpu_times(), before))
        return {"main_cpu_ms": main, "process_cpu_ms": process, **_pressure()}
    except Exception:
        return _pressure()


def start(app, record, *, timeout=15):
    from PySide6.QtCore import QTimer

    stopped = threading.Event()
    last_beat = time.monotonic()
    last_cpu = _cpu_times()

    def heartbeat():
        nonlocal last_beat, last_cpu
        last_beat = time.monotonic()
        last_cpu = _cpu_times()

    def watch():
        from Utils.diagnostics.crash_reports import _health_count, _origin

        seen = set()
        pending = None
        interval = min(1, timeout / 4)
        late = 0.0
        while True:
            asleep = time.monotonic()
            if stopped.wait(interval):
                return
            # Waking late means every thread was held up, not just the UI.
            woke_late = time.monotonic() - asleep - interval
            beat = last_beat
            elapsed = time.monotonic() - beat
            late = max(late, woke_late) if elapsed > interval * 2 else 0.0
            try:
                if pending is not None:
                    started, report_id, event = pending
                    if beat != started:
                        pending = None
                        record(report_id, beat - started, recovered=event)
                    continue
                if elapsed < timeout or len(seen) >= 2:
                    continue
                details = {**_stall_details(last_cpu), "watchdog_late_ms": int(late * 1000)}
                main, workers = _snapshot()
                key = _origin(main)
                if not key or key in seen or beat != last_beat or stopped.is_set():
                    continue
                seen.add(key)
                report_id = uuid4().hex
                event = record(report_id, elapsed, main=main, workers=workers, details=details)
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
