"""Collection install progress overlay (Qt).

A borderless in-window overlay (NOT a top-level QDialog - gaming-mode opens
top-levels behind the app), shown while an automatic collection install runs.
Layout mirrors the user's sketch:

  * TOP  - aggregate download bar + "X / Y GB (nn%) - S MB/s".
  * RED  - "Downloading" list: one aggregated small-mod batch row plus a FIXED
           POOL of rows (name + thin bar) for larger active downloads.
  * GREEN- "Installing / Extracting" list: one aggregated small-mod batch row,
           a FIXED POOL of rows for larger active installs, and one text label
           for overflow-active and queued names. Completed batch rows disappear.
  * BLUE - Pause + Cancel buttons.

IMPORTANT - why no per-mod widget creation: creating a QWidget/QLabel and only
parenting it afterwards makes it briefly a TOP-LEVEL WINDOW (Qt realises a native
handle on show/polish). Under a collection install that flashed a blank window
per mod AND made kwin balloon to GBs of surface cache (freezing the desktop). So
this overlay builds ALL its widgets ONCE and only updates their text/values in
place - zero widgets are created after ``_build``.

Slots only record state and queue a redraw through ``_later``; drawing in the slots
let a burst of worker events keep the event loop from ever reaching its timers.

The overlay ONLY renders. The app owns the worker + control Events and connects
its Signals to these slots; every slot runs on the UI thread. Pause/Cancel invoke
the callbacks the app passed in (``on_pause`` / ``on_cancel``).
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QEvent, QTimer
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QFrame,
    QProgressBar, QSizePolicy, QSpinBox,
)

from gui_qt.appearance.theme import active_palette, bind_theme, _c
from gui_qt.dialogs.base import CardMover

# Fixed number of visible download rows (matches the Tk overlay's 8 slots).
_DL_SLOTS = 8

# Fixed number of extraction rows with a progress bar; extras overflow into the
# text label.
_EX_SLOTS = 4

# Queued names listed in the text label; the rest are only counted.
_QUEUED_NAMES = 12

_RENDER_MS = 100

_SMALL_MOD_THRESHOLD = 100 * 1024 * 1024

# Fixed width of each of the two side panels. Card is CARD_W (720) wide, with
# 16px outer margins each side and 10px spacing between the panels, so each
# panel gets (720 - 32 - 10) / 2 = 339px. Pinned so a long mod name can never
# grow/shrink either panel.
_PANEL_W = 339


def _fmt_gb(n: int) -> str:
    gb = (n or 0) / (1024 ** 3)
    if gb >= 0.1:
        return f"{gb:.1f} GB"
    mb = (n or 0) / (1024 ** 2)
    return f"{mb:.0f} MB"


class _DownloadRow(QWidget):
    """A single active-download slot: mod name + a thin determinate bar. Created
    ONCE (with a parent) into the pool; reused by assigning/clearing a file_id.
    Setters only store values; *changed* is told to call ``draw`` later."""

    def __init__(self, parent, changed):
        super().__init__(parent)
        self._changed = changed
        self.active = False
        self._values = ("", "", 0, 0)   # name, detail, current, total
        p = active_palette()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 3, 6, 3)
        lay.setSpacing(2)
        self._name = QLabel("", self)
        self._name.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-size:12px;")
        # Never let a long mod name demand horizontal space (which would grow the
        # fixed-width panel's minimum). Elide long names to a single line instead.
        self._name.setMinimumWidth(0)
        self._name.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        lay.addWidget(self._name)
        self._detail = QLabel("", self)
        self._detail.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:10px;")
        self._detail.setMinimumWidth(0)
        self._detail.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._detail.hide()
        lay.addWidget(self._detail)
        self._bar = QProgressBar(self)
        self._bar.setTextVisible(False)
        self._bar.setFixedHeight(6)
        self._bar.setRange(0, 1000)
        self._bar.setValue(0)
        lay.addWidget(self._bar)
        self.hide()

    def _set(self, name=None, detail=None, progress=None):
        old = self._values
        self._values = (old[0] if name is None else name,
                        old[1] if detail is None else detail,
                        *(old[2:] if progress is None else progress))
        self._changed(self, self.draw)

    def assign(self, name: str):
        self.active = True
        self._set(name=name, progress=(0, 1))

    def set_name(self, name: str):
        self._set(name=name)

    def set_detail(self, detail: str):
        self._set(detail=detail or "")

    def set_progress(self, cur: int, tot: int):
        self._set(progress=(cur, tot))

    def clear(self):
        self.active = False
        self._set(name="", detail="", progress=(0, 1))

    def draw(self):
        name, detail, cur, tot = self._values
        self._name.setText(self._name.fontMetrics().elidedText(
            name, Qt.ElideRight, _PANEL_W - 28))
        self._detail.setText(self._detail.fontMetrics().elidedText(
            detail, Qt.ElideRight, _PANEL_W - 28))
        self._detail.setToolTip(detail)
        self._detail.setVisible(bool(detail))
        _set_bar(self._bar, cur, tot)
        self.setVisible(self.active)


def _set_bar(bar: QProgressBar, cur: int, tot: int):
    """Show cur/tot, or busy without a total; setValue alone repaints at once."""
    bar.setUpdatesEnabled(False)
    if tot > 0:
        bar.setRange(0, 1000)
        bar.setValue(max(0, min(1000, int(cur * 1000 / tot))))
    else:
        bar.setRange(0, 0)
    bar.setUpdatesEnabled(True)


class CollectionInstallOverlay(QWidget):
    CARD_W = 720
    CARD_H = 540

    def __init__(self, host: QWidget, title: str, on_pause=None, on_cancel=None,
                 limit_mbps: float = 0.0, on_limit_change=None,
                 extract_workers: int = 1, max_extract_workers: int = 8,
                 on_extract_workers_change=None,
                 install_heading: str | None = None):
        super().__init__(host)
        self._host = host
        self._on_pause = on_pause
        self._on_cancel = on_cancel
        self._limit_mbps = limit_mbps
        self._on_limit_change = on_limit_change
        self._extract_workers = extract_workers
        self._max_extract_workers = max_extract_workers
        self._on_extract_workers_change = on_extract_workers_change
        self._p = active_palette()
        # file_id → pool-slot index (RED and GREEN; -1 = overflow, no bar row).
        self._dl_slot_of: dict[int, int] = {}
        self._download_waiting: dict[int, str] = {}
        self._download_waiting_space = (0, 0)
        self._ex_slot_of: dict[int, int] = {}
        self._extract_active: dict[int, str] = {}
        self._extract_queued: dict[int, str] = {}
        self._extract_waiting: set[int] = set()
        self._extract_progress: dict[int, tuple[int, int]] = {}
        self._extract_details: dict[int, str] = {}
        self._small_mod_ids: set[int] = set()
        self._small_dl_current: dict[int, int] = {}
        self._small_dl_total: dict[int, int] = {}
        self._small_dl_done: set[int] = set()
        self._small_extract_done: set[int] = set()
        self._small_extract_visible = False
        self._finished = False
        self._pending: dict = {}
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(_RENDER_MS)
        self._render_timer.timeout.connect(self._draw_pending)
        # True collection size (installed/uncompressed) for the aggregate label;
        # the progress bar itself still tracks compressed download bytes.
        self._display_total = 0

        self.setObjectName("OverlayBackdrop")
        self.setStyleSheet("#OverlayBackdrop { background: rgba(0,0,0,150); }")
        self.setGeometry(host.rect())
        self._build(title, install_heading)
        bind_theme(self, roles={"TEXT_MAIN", "STATUS_QUEUED"})
        host.installEventFilter(self)
        self._reposition()
        self.show()
        self.raise_()

    @classmethod
    def show_over(cls, host, title, on_pause=None, on_cancel=None,
                  limit_mbps: float = 0.0, on_limit_change=None,
                  extract_workers: int = 1, max_extract_workers: int = 8,
                  on_extract_workers_change=None,
                  install_heading: str | None = None):
        top = host.window() if host is not None else None
        return cls(top or host, title, on_pause=on_pause, on_cancel=on_cancel,
                   limit_mbps=limit_mbps, on_limit_change=on_limit_change,
                   extract_workers=extract_workers,
                   max_extract_workers=max_extract_workers,
                   on_extract_workers_change=on_extract_workers_change,
                   install_heading=install_heading)

    # ---- build ------------------------------------------------------------
    def _c(self, k):
        return _c(self._p, k)

    def _panel(self, label: str, accent_key: str):
        """A titled bordered panel. Returns (frame, content_vbox) so the caller
        adds its (pre-built, parented) content widgets."""
        frame = QFrame(self._card)
        frame.setObjectName("_SecFrame")
        frame.setFixedWidth(_PANEL_W)
        frame.setStyleSheet(
            f"#_SecFrame {{ background:{self._c('BG_PANEL')};"
            f" border:1px solid {self._c('BORDER')}; border-radius:6px; }}")
        v = QVBoxLayout(frame)
        v.setContentsMargins(8, 6, 8, 8)
        v.setSpacing(4)
        hdr = QLabel(label, frame)
        hdr.setStyleSheet(
            f"color:{self._c(accent_key)}; font-weight:600; font-size:12px;")
        v.addWidget(hdr)
        return frame, v

    def _build(self, title: str, install_heading: str | None):
        self._card = QFrame(self)
        self._mover = CardMover(self._card)
        self._card.setObjectName("_InstallCard")
        self._card.setStyleSheet(
            f"#_InstallCard {{ background:{self._c('BG_HEADER')};"
            f" border:1px solid {self._c('BORDER')}; border-radius:8px; }}")
        outer = QVBoxLayout(self._card)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)

        title_lbl = QLabel(title, self._card)
        title_lbl.setStyleSheet(
            f"color:{self._c('TEXT_MAIN')}; font-weight:600; font-size:15px;")
        outer.addWidget(title_lbl)

        self._agg_lbl = QLabel(self.tr("Preparing…"), self._card)
        self._agg_lbl.setStyleSheet(f"color:{self._c('TEXT_DIM')}; font-size:12px;")
        outer.addWidget(self._agg_lbl)
        self._agg_bar = QProgressBar(self._card)
        self._agg_bar.setTextVisible(False)
        self._agg_bar.setFixedHeight(10)
        self._agg_bar.setRange(0, 1000)
        self._agg_bar.setValue(0)
        outer.addWidget(self._agg_bar)

        self._status_lbl = QLabel("", self._card)
        self._status_lbl.setStyleSheet(f"color:{self._c('TEXT_DIM')}; font-size:12px;")
        outer.addWidget(self._status_lbl)

        self._system_stats_lbl = QLabel("", self._card)
        self._system_stats_lbl.setStyleSheet(
            f"color:{self._c('TEXT_DIM')}; font-size:11px;")
        self._system_stats_lbl.setToolTip(self.tr(
            "System-wide values refreshed every second. Disk R/W is block-device "
            "traffic on the install storage devices. I/O pressure is the share of the "
            "last 10 seconds in which at least one task was stalled on I/O; a high "
            "value can make the desktop lag even when CPU and RAM are not full."))
        self._system_stats_lbl.hide()
        outer.addWidget(self._system_stats_lbl)

        lists = QHBoxLayout()
        lists.setSpacing(10)

        # RED - a FIXED pool of download-row widgets (built once, parented now).
        dl_frame, dl_v = self._panel(self.tr("Downloading"), "TONE_RED")
        self._small_dl_row = _DownloadRow(dl_frame, self._later)
        dl_v.addWidget(self._small_dl_row)
        self._dl_rows: list[_DownloadRow] = []
        for _ in range(_DL_SLOTS):
            row = _DownloadRow(dl_frame, self._later)
            self._dl_rows.append(row)
            dl_v.addWidget(row)
        self._dl_overflow = QLabel("", dl_frame)
        self._dl_overflow.setWordWrap(True)
        self._dl_overflow.setStyleSheet(
            f"color:{self._c('STATUS_QUEUED')}; font-size:11px;")
        dl_v.addWidget(self._dl_overflow)
        dl_v.addStretch(1)

        # GREEN - a FIXED pool of bar rows for active extractions (same widget as
        # the download rows) + ONE text label for overflow-active/queued names.
        ex_frame, ex_v = self._panel(
            install_heading or self.tr("Installing / Extracting"), "TONE_GREEN")
        self._small_ex_row = _DownloadRow(ex_frame, self._later)
        ex_v.addWidget(self._small_ex_row)
        self._ex_rows: list[_DownloadRow] = []
        for _ in range(_EX_SLOTS):
            row = _DownloadRow(ex_frame, self._later)
            self._ex_rows.append(row)
            ex_v.addWidget(row)
        self._ex_label = QLabel("", ex_frame)
        self._ex_label.setTextFormat(Qt.RichText)
        self._ex_label.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self._ex_label.setWordWrap(True)
        self._ex_label.setStyleSheet("font-size:12px;")
        ex_v.addWidget(self._ex_label)
        ex_v.addStretch(1)

        lists.addWidget(dl_frame, 1)
        lists.addWidget(ex_frame, 1)
        outer.addLayout(lists, 1)

        self._extract_state_lbl = QLabel(
            self.tr("0 active · 1 allowed · Starting"), self._card)
        self._extract_state_lbl.setAlignment(Qt.AlignRight)
        self._extract_state_lbl.setStyleSheet(
            f"color:{self._c('TEXT_DIM')}; font-size:11px;")
        outer.addWidget(self._extract_state_lbl)

        bar = QHBoxLayout()
        limit_lbl = QLabel(self.tr("Speed limit:"), self._card)
        limit_lbl.setStyleSheet(f"color:{self._c('TEXT_DIM')}; font-size:12px;")
        bar.addWidget(limit_lbl)
        self._limit_spin = QSpinBox(self._card)
        self._limit_spin.setRange(0, 250)
        self._limit_spin.setSuffix(self.tr(" MB/s"))
        self._limit_spin.setSpecialValueText(self.tr("Unlimited"))
        self._limit_spin.setValue(int(self._limit_mbps or 0))
        self._limit_spin.setToolTip(self.tr(
            "Cap the combined download speed of this install. "
            "0 = use the full connection. Applies immediately."))
        self._limit_spin.valueChanged.connect(self._limit_changed)
        bar.addWidget(self._limit_spin)
        extract_lbl = QLabel(self.tr("Extractions:"), self._card)
        extract_lbl.setStyleSheet(f"color:{self._c('TEXT_DIM')}; font-size:12px;")
        bar.addWidget(extract_lbl)
        self._extract_spin = QSpinBox(self._card)
        self._extract_spin.setRange(1, max(1, int(self._max_extract_workers)))
        self._extract_spin.setValue(max(1, int(self._extract_workers)))
        self._extract_spin.setToolTip(self.tr(
            "Maximum concurrent extractions. The live allowed count adapts to "
            "download, memory and storage conditions."))
        self._extract_spin.valueChanged.connect(self._extract_workers_changed)
        bar.addWidget(self._extract_spin)
        extract_visible = self._on_extract_workers_change is not None
        extract_lbl.setVisible(extract_visible)
        self._extract_spin.setVisible(extract_visible)
        self._extract_state_lbl.hide()
        bar.addStretch(1)
        self._pause_btn = QPushButton(self.tr("Pause"), self._card)
        self._pause_btn.setObjectName("FormButton")
        self._pause_btn.setCursor(Qt.PointingHandCursor)
        self._pause_btn.clicked.connect(self._pause_clicked)
        # No on_pause → the run can't be resumed (download-only has no profile to
        # record a resume point in), so don't offer a button that only stops.
        self._pause_btn.setVisible(self._on_pause is not None)
        bar.addWidget(self._pause_btn)
        self._cancel_btn = QPushButton(self.tr("Cancel"), self._card)
        self._cancel_btn.setObjectName("DangerButton")
        self._cancel_btn.setCursor(Qt.PointingHandCursor)
        self._cancel_btn.clicked.connect(self._cancel_clicked)
        bar.addWidget(self._cancel_btn)
        outer.addLayout(bar)

    # ---- button handlers --------------------------------------------------
    def _limit_changed(self, value: int):
        if self._on_limit_change is not None:
            self._on_limit_change(float(value))

    def _extract_workers_changed(self, value: int):
        if self._on_extract_workers_change is not None:
            self._on_extract_workers_change(int(value))

    def _pause_clicked(self):
        self._pause_btn.setEnabled(False)
        self._pause_btn.setText(self.tr("Pausing…"))
        if self._on_pause is not None:
            self._on_pause()

    def _cancel_clicked(self):
        if self._on_cancel is not None:
            self._on_cancel()

    # ---- progress slots (UI thread only) - NO widget creation -------------
    def _later(self, key, draw):
        """Queue *draw* for the next redraw, replacing an earlier one for *key*."""
        self._pending.pop(key, None)
        self._pending[key] = draw
        if not self._render_timer.isActive():
            self._render_timer.start()

    def _draw_pending(self):
        # Drawing may queue row updates in turn; those belong to this redraw too.
        while self._pending:
            pending, self._pending = self._pending, {}
            for draw in pending.values():
                draw()
        self._render_timer.stop()

    def set_status(self, text: str):
        def draw():
            self._status_lbl.setText(text or "")
            self._status_lbl.setToolTip(text or "")

        self._later("status", draw)

    def set_phase(self, name: str, current: int, total: int, detail: str):
        def draw():
            self._agg_lbl.setText(
                self.tr("{0}: {1} / {2}").format(
                    name, f"{current:,}", f"{total:,}") if total else name)
            _set_bar(self._agg_bar, current, total)
            self._status_lbl.setText(self._status_lbl.fontMetrics().elidedText(
                detail, Qt.ElideMiddle, self.CARD_W - 32))
            self._status_lbl.setToolTip(detail)

        self._later("phase", draw)

    def refresh_theme(self, palette):
        self._p = palette
        self._render_extract()

    def set_display_total(self, n: int):
        """The true collection size (installed/uncompressed bytes). Shown as the
        '/ Y GB' figure in the aggregate label so it matches the detail header;
        the bar's fill % still comes from compressed download bytes."""
        self._display_total = max(0, int(n or 0))

    def set_agg(self, cur: int, tot: int, mbps: float):
        self._later("agg", lambda: self._draw_agg(cur, tot, mbps))

    def _draw_agg(self, cur: int, tot: int, mbps: float):
        if tot > 0:
            # Total download bytes can be under- or over-estimated (a mod's
            # size is often unknown → 0, yet its real bytes still accumulate),
            # so clamp the reported fraction to [0, 1] to keep the bar, the
            # percentage and the "X / Y GB" figures sane.
            frac = max(0.0, min(1.0, cur / tot))
            _set_bar(self._agg_bar, frac, 1)
            pct = int(frac * 100)
            # Show the true collection size as the total when known; keep the
            # label internally consistent by scaling the "current" figure to the
            # same download fraction the bar shows (compressed cur/tot).
            shown_tot = self._display_total or tot
            shown_cur = int(frac * shown_tot)
            self._agg_lbl.setText(
                f"{_fmt_gb(shown_cur)} / {_fmt_gb(shown_tot)}  ({pct}%)"
                + (f"  -  {mbps:.1f} MB/s" if mbps > 0 else ""))
        else:
            _set_bar(self._agg_bar, 0, 0)
            self._agg_lbl.setText(self.tr("Downloading…"))

    def set_mod_plan(self, mods):
        for file_id, size in mods or ():
            try:
                file_id = int(file_id)
                size = int(size or 0)
            except (TypeError, ValueError):
                continue
            if 0 < size < _SMALL_MOD_THRESHOLD:
                self._add_small_mod(file_id, size)
        self._render_small_downloads()

    def _add_small_mod(self, file_id: int, size: int):
        self._small_mod_ids.add(file_id)
        self._small_dl_current.setdefault(file_id, 0)
        self._small_dl_total[file_id] = max(
            self._small_dl_total.get(file_id, 0), int(size or 0))

    def _small_mod_label(self, done: int) -> str:
        name = self.tr("Small mods (under 100 MB)")
        return f"{done:,} / {len(self._small_mod_ids):,} — {name}"

    def _render_small_downloads(self):
        self._later("small-downloads", self._draw_small_downloads)

    def _draw_small_downloads(self):
        if not self._small_mod_ids:
            return
        if self._small_mod_ids <= self._small_dl_done:
            self._small_dl_row.clear()
            return
        label = self._small_mod_label(len(self._small_dl_done))
        if not self._small_dl_row.active:
            self._small_dl_row.assign(label)
        else:
            self._small_dl_row.set_name(label)
        total = sum(self._small_dl_total.values())
        current = sum(min(self._small_dl_current.get(fid, 0),
                          self._small_dl_total.get(fid, 0))
                      for fid in self._small_mod_ids)
        self._small_dl_row.set_progress(current, total)

    def _show_small_extractions(self):
        self._small_extract_visible = True
        self._render_small_extractions()

    def _render_small_extractions(self):
        self._later("small-extractions", self._draw_small_extractions)

    def _draw_small_extractions(self):
        if not self._small_extract_visible or not self._small_mod_ids:
            return
        if self._small_mod_ids <= self._small_extract_done:
            self._small_ex_row.clear()
            self._small_extract_visible = False
            return
        label = self._small_mod_label(len(self._small_extract_done))
        if not self._small_ex_row.active:
            self._small_ex_row.assign(label)
        else:
            self._small_ex_row.set_name(label)
        detail = next((self._extract_details[fid]
                       for fid in reversed(self._extract_details)
                       if fid in self._small_mod_ids), "")
        self._small_ex_row.set_detail(detail)
        self._small_ex_row.set_progress(
            len(self._small_extract_done), len(self._small_mod_ids))

    # RED - small downloads share one row; larger downloads use the pool.
    def dl_wait(self, file_id: int, name: str, used: int, limit: int):
        self._download_waiting[file_id] = name
        self._download_waiting_space = (used, limit)
        self._update_dl_overflow()

    def dl_start(self, file_id: int, name: str, size: int):
        self._download_waiting.pop(file_id, None)
        self._update_dl_overflow()
        if file_id in self._small_mod_ids or 0 < size < _SMALL_MOD_THRESHOLD:
            self._small_dl_done.discard(file_id)
            self._small_dl_current[file_id] = 0
            self._add_small_mod(file_id, size)
            self._render_small_downloads()
            return
        if file_id in self._dl_slot_of:
            return
        free = next((i for i in range(_DL_SLOTS) if i not in self._dl_slot_of.values()),
                    None)
        if free is None:
            # All slots busy - track as overflow (count only).
            self._dl_slot_of[file_id] = -1
            self._update_dl_overflow()
            return
        self._dl_slot_of[file_id] = free
        self._dl_rows[free].assign(name)

    def dl_update(self, file_id: int, cur: int, tot: int):
        if file_id in self._small_mod_ids:
            self._small_dl_current[file_id] = max(
                self._small_dl_current.get(file_id, 0), int(cur or 0))
            self._small_dl_total[file_id] = max(
                self._small_dl_total.get(file_id, 0), int(tot or 0), int(cur or 0))
            self._render_small_downloads()
            return
        slot = self._dl_slot_of.get(file_id)
        if slot is not None and slot >= 0:
            self._dl_rows[slot].set_progress(cur, tot)

    def dl_finish(self, file_id: int):
        self._download_waiting.pop(file_id, None)
        if file_id in self._small_mod_ids:
            total = max(self._small_dl_total.get(file_id, 0),
                        self._small_dl_current.get(file_id, 0))
            self._small_dl_total[file_id] = total
            self._small_dl_current[file_id] = total
            self._small_dl_done.add(file_id)
            self._render_small_downloads()
            return
        slot = self._dl_slot_of.pop(file_id, None)
        if slot is not None and slot >= 0:
            self._dl_rows[slot].clear()
            # Promote a waiting overflow download into the freed slot (best-effort:
            # overflow rows have no name/progress, so just clear the counter).
        self._update_dl_overflow()

    def _update_dl_overflow(self):
        self._later("download-overflow", self._draw_dl_overflow)

    def _draw_dl_overflow(self):
        extra = sum(1 for v in self._dl_slot_of.values() if v == -1)
        waiting = len(self._download_waiting)
        lines = []
        if extra:
            lines.append(self.tr("+ {0} more downloading…").format(extra))
        if waiting:
            lines.append(self.tr(
                "{0} queued — archive cleanup limit reached").format(waiting))
            lines.append(self.tr("Downloads resume as installs finish"))
            used, limit = self._download_waiting_space
            self._dl_overflow.setToolTip(self.tr(
                "Clear archive after install is limiting temporary archive storage "
                "({0} / {1} used). Downloads resume automatically as installed "
                "archives are cleared.").format(_fmt_gb(used), _fmt_gb(limit)))
        else:
            self._dl_overflow.setToolTip("")
        self._dl_overflow.setText("\n".join(lines))

    # GREEN - assign a pool slot per active extraction; overflow-active and
    # queued names go in the text label (no widget creation).
    def extract_queue(self, file_id: int, name: str):
        if file_id in self._small_mod_ids:
            self._show_small_extractions()
            return
        self._extract_queued[file_id] = name
        self._render_extract()

    def extract_add(self, file_id: int, name: str):
        self._extract_waiting.discard(file_id)
        if file_id in self._small_mod_ids:
            self._show_small_extractions()
            return
        self._extract_queued.pop(file_id, None)
        self._extract_active[file_id] = name
        if file_id not in self._ex_slot_of:
            free = next((i for i in range(_EX_SLOTS)
                         if i not in self._ex_slot_of.values()), None)
            self._ex_slot_of[file_id] = -1 if free is None else free
            if free is not None:
                self._ex_rows[free].assign(name)
                self._ex_rows[free].set_detail(
                    self._extract_details.get(file_id, ""))
                # Busy until the first real percent (fallback extractors and the
                # copy/index phases report no numbers).
                self._ex_rows[free].set_progress(0, 0)
        self._render_extract()

    def extract_wait(self, file_id: int, name: str):
        self.extract_remove(file_id)
        self._extract_waiting.add(file_id)
        self.extract_queue(file_id, name)

    def extract_update(self, file_id: int, cur: int, tot: int):
        if file_id in self._small_mod_ids:
            return
        if file_id not in self._extract_active:
            return
        self._extract_progress[file_id] = (cur, tot)
        slot = self._ex_slot_of.get(file_id)
        if slot is not None and slot >= 0:
            self._ex_rows[slot].set_progress(cur, tot)

    def extract_detail(self, file_id: int, phase: str, current: int,
                       total: int, detail: str):
        label = {
            "planning": self.tr("Planning reconstruction"),
            "extracting": self.tr("Extracting source files"),
            "installing": self.tr("Installing files"),
            "patching": self.tr("Applying binary patches"),
            "textures": self.tr("Converting textures"),
            "finalising": self.tr("Finalising files"),
        }.get(str(phase), str(phase))
        if total:
            label = self.tr("{0}: {1} / {2}").format(
                label, f"{int(current):,}", f"{int(total):,}")
        if detail:
            label += " · " + str(detail)
        self._extract_details[file_id] = label
        if file_id in self._small_mod_ids:
            self._show_small_extractions()
            return
        slot = self._ex_slot_of.get(file_id)
        if slot is not None and slot >= 0:
            self._ex_rows[slot].set_detail(label)
        self._render_extract()

    def extract_state(self, effective: int, active: int, configured: int,
                      reason: str):
        self._later("extract-state", lambda: self._draw_extract_state(
            effective, active, configured, reason))

    def _draw_extract_state(self, effective: int, active: int, configured: int,
                            reason: str):
        effective = max(0, int(effective))
        active = max(0, int(active))
        configured = max(1, int(configured))
        reason = {
            "Starting": self.tr("Starting"),
            "Low memory": self.tr("Low memory"),
            "Downloads complete": self.tr("Downloads complete"),
            "Memory pressure": self.tr("Memory pressure"),
            "Storage pressure": self.tr("Storage pressure"),
            "Protecting downloads": self.tr("Protecting downloads"),
            "Clearing install backlog": self.tr("Clearing install backlog"),
            "Monitoring unavailable": self.tr("Monitoring unavailable"),
            "Balancing downloads": self.tr("Balancing downloads"),
        }.get(str(reason), str(reason or self.tr("Adaptive")))
        text = self.tr("{0} active · {1} allowed · {2}").format(
            active, effective, reason)
        self._extract_state_lbl.setText(text)
        self._extract_state_lbl.setVisible(
            self._on_extract_workers_change is not None)
        self._extract_state_lbl.setToolTip(self.tr(
            "{0} extraction jobs are active. The scheduler currently allows "
            "{1} of your configured maximum of {2}. Reason: {3}").format(
                active, effective, configured, reason))

    def system_stats(self, stats: dict):
        parts = []
        cpu = stats.get("cpu_percent")
        if cpu is not None:
            parts.append(self.tr("CPU {0}%").format(f"{float(cpu):.0f}"))
        total = int(stats.get("total_memory") or 0)
        available = int(stats.get("available_memory") or 0)
        if total > 0:
            used = max(0, min(total, total - available))
            parts.append(self.tr("RAM {0}/{1} GB").format(
                f"{used / 1024 ** 3:.1f}", f"{total / 1024 ** 3:.1f}"))
        read_rate = stats.get("disk_read_bytes_per_second")
        write_rate = stats.get("disk_write_bytes_per_second")
        if read_rate is not None and write_rate is not None:
            parts.append(self.tr("Disk R {0} · W {1} MB/s").format(
                f"{float(read_rate) / 1024 ** 2:.1f}",
                f"{float(write_rate) / 1024 ** 2:.1f}"))
        io_wait = stats.get("io_some")
        if io_wait is not None:
            parts.append(self.tr("I/O pressure {0}%").format(f"{float(io_wait):.0f}"))
        self._system_stats_lbl.setText("  ·  ".join(parts))
        self._system_stats_lbl.setVisible(bool(parts))

    def extract_remove(self, file_id: int):
        self._extract_waiting.discard(file_id)
        self._extract_details.pop(file_id, None)
        if file_id in self._small_mod_ids:
            self._render_small_extractions()
            return
        self._extract_active.pop(file_id, None)
        self._extract_queued.pop(file_id, None)
        self._extract_progress.pop(file_id, None)
        slot = self._ex_slot_of.pop(file_id, None)
        if slot is not None and slot >= 0:
            self._ex_rows[slot].clear()
            # Promote an overflow-active extraction into the freed slot - unlike
            # the download pool we still know its name, so it gains a bar.
            promo = next((f for f, s in self._ex_slot_of.items() if s == -1), None)
            if promo is not None:
                self._ex_slot_of[promo] = slot
                self._ex_rows[slot].assign(self._extract_active.get(promo, ""))
                self._ex_rows[slot].set_detail(
                    self._extract_details.get(promo, ""))
                self._ex_rows[slot].set_progress(*self._extract_progress.get(promo, (0, 0)))
        self._render_extract()

    def row_installed(self, file_id: int):
        if file_id in self._small_mod_ids:
            self._small_extract_done.add(file_id)
            self._render_small_extractions()

    def _render_extract(self):
        self._later("extractions", self._draw_extract)

    def _draw_extract(self):
        from html import escape
        from itertools import islice
        lines = []
        for fid, name in self._extract_active.items():
            if self._ex_slot_of.get(fid, -1) == -1:   # no bar row - text line
                lines.append(
                    f"<div style='color:{self._c('TEXT_MAIN')}'>{escape(name)}</div>")
                detail = self._extract_details.get(fid, "")
                if detail:
                    lines.append(
                        f"<div style='color:{self._c('TEXT_DIM')}; font-size:10px'>"
                        f"{escape(detail)}</div>")
        for fid, name in islice(self._extract_queued.items(), _QUEUED_NAMES):
            status = (self.tr("- Waiting for extraction capacity") if fid in self._extract_waiting
                      else self.tr("- Queued"))
            lines.append(
                f"<div style='color:{self._c('STATUS_QUEUED')}'>{escape(name)} "
                f"{escape(status)}</div>")
        more = len(self._extract_queued) - _QUEUED_NAMES
        if more > 0:
            lines.append(
                f"<div style='color:{self._c('STATUS_QUEUED')}'>"
                f"{escape(self.tr('+ {0} more queued').format(more))}</div>")
        self._ex_label.setText("".join(lines))

    # ---- lifecycle --------------------------------------------------------
    def finish(self, message: str = ""):
        self._finished = True
        self._draw_pending()
        if message:
            self._status_lbl.setText(message)
        self._pause_btn.setEnabled(False)
        self._cancel_btn.setEnabled(False)
        self._limit_spin.setEnabled(False)
        self._extract_spin.setEnabled(False)

    def dismiss(self):
        try:
            self._host.removeEventFilter(self)
        except Exception:
            pass
        self._pending.clear()
        self._render_timer.stop()
        self.hide()
        self.deleteLater()

    # ---- geometry ---------------------------------------------------------
    def _reposition(self):
        self.setGeometry(self._host.rect())
        w = min(self.CARD_W, self._host.width() - 40)
        h = min(self.CARD_H, self._host.height() - 40)
        self._card.setFixedSize(max(420, w), max(360, h))
        self._mover.place()

    def eventFilter(self, obj, event):
        if obj is self._host and event.type() == QEvent.Resize:
            self._reposition()
        return super().eventFilter(obj, event)
