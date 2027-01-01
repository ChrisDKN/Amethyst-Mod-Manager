"""Notification history and download progress menus."""

from __future__ import annotations

from collections import deque
from datetime import datetime
from weakref import ref, WeakSet

from PySide6.QtCore import Qt, QEvent, QObject, QPoint, QSize, Signal, QTimer
from PySide6.QtGui import QAction, QColor, QPainter
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMenu, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QTabWidget, QToolButton, QVBoxLayout, QWidget,
    QWidgetAction,
)

from gui_qt.appearance.icons import icon
from gui_qt.appearance.theme import active_palette, bind_theme, _c

MAX_ENTRIES = 100

# Per-state severity colours - same palette keys as the toast dot QSS.
_STATE_COLOR_KEYS = {
    "info": "ACCENT",
    "success": "TEXT_OK_BRIGHT",
    "warning": "TEXT_WARN_BRIGHT",
    "error": "STATUS_ERR_BRIGHT",
}

_MENU_W = 400          # dropdown content width
_MENU_MAX_H = 520
_PROGRESS_MAX_H = 300
_UNCHANGED = object()


class _ProgressRow(QFrame):
    """Live progress item pinned above the notification-history scroller."""

    def __init__(self, owner: "NotificationButton", key: str):
        super().__init__()
        self._owner = owner
        self._key = key
        self.setObjectName("NotificationProgressRow")
        pal = active_palette()
        self.setStyleSheet(
            f"#NotificationProgressRow {{ background:{_c(pal, 'BG_PANEL')};"
            f" border:1px solid {_c(pal, 'BORDER')}; border-radius:6px; }}")

        v = QVBoxLayout(self)
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(6)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self._title = QLabel()
        self._title.setStyleSheet("font-size:14px; font-weight:600;")
        title_row.addWidget(self._title, 1)
        self._pause = QPushButton(self.tr("Pause"))
        self._pause.setCursor(Qt.PointingHandCursor)
        self._pause.clicked.connect(
            lambda: self._owner._toggle_pause_progress(self._key))
        title_row.addWidget(self._pause)
        self._cancel = QPushButton(self.tr("Cancel"))
        self._cancel.setObjectName("DangerButton")
        self._cancel.setCursor(Qt.PointingHandCursor)
        self._cancel.clicked.connect(
            lambda: self._owner._cancel_progress(self._key))
        title_row.addWidget(self._cancel)
        v.addLayout(title_row)

        self._phase = QLabel()
        self._phase.setWordWrap(True)
        self._phase.setStyleSheet(
            f"font-size:12px; color:{_c(pal, 'TEXT_DIM')};")
        v.addWidget(self._phase)
        self._bar = QProgressBar()
        self._bar.setTextVisible(False)
        self._bar.setFixedHeight(10)
        v.addWidget(self._bar)
        self._count = QLabel()
        self._count.setAlignment(Qt.AlignRight)
        self._count.setStyleSheet(
            f"font-size:12px; color:{_c(pal, 'TEXT_DIM')};")
        v.addWidget(self._count)

    def update_progress(self, entry: dict) -> None:
        self._title.setText(entry.get("title") or self.tr("Working"))
        self._phase.setText(entry.get("phase") or self.tr("Working…"))
        done = max(0, int(entry.get("done") or 0))
        total = max(0, int(entry.get("total") or 0))
        if total > 0:
            bar_done, bar_total = min(done, total), total
            while bar_total > 0x7FFFFFFF:
                bar_done >>= 10
                bar_total >>= 10
            self._bar.setRange(0, bar_total)
            self._bar.setValue(bar_done)
            if entry.get("bytes_mode"):
                from Utils.downloads.cache import format_size
                self._count.setText(self.tr("{0} / {1}").format(
                    format_size(min(done, total)), format_size(total)))
            else:
                self._count.setText(self.tr("{0} / {1}").format(
                    min(done, total), total))
        else:
            self._bar.setRange(0, 0)
            self._count.clear()

        cancelling = bool(entry.get("cancelling"))
        paused = bool(entry.get("paused"))
        pause_callback = entry.get("resume" if paused else "pause")
        self._pause.setVisible(callable(pause_callback))
        self._pause.setEnabled(callable(pause_callback) and not cancelling)
        self._pause.setText(self.tr("Resume") if paused else self.tr("Pause"))
        callback = entry.get("cancel")
        self._cancel.setVisible(callable(callback) or cancelling)
        self._cancel.setEnabled(callable(callback) and not cancelling)
        self._cancel.setText(
            self.tr("Cancelling…") if cancelling
            else entry.get("cancel_label") or self.tr("Cancel"))


class NotificationHistory(QObject):
    """Session-only ring buffer of toast texts. UI-thread only, like the
    NotificationManager that feeds it."""

    entry_added = Signal()
    changed = Signal()
    popups_suppressed = Signal()    # user just turned toasts off

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._entries: deque = deque(maxlen=MAX_ENTRIES)
        self._metadata = {}

    def add(self, text: str, state: str = "info", *, key=None, details="", actions=()) -> None:
        if state not in _STATE_COLOR_KEYS:
            state = "info"
        if key is not None:
            self._entries = deque((entry for entry in self._entries
                                   if self._metadata.get(entry[2], {}).get("key") != key), maxlen=MAX_ENTRIES)
        when = datetime.now()
        self._entries.append((text, state, when))
        self._metadata[when] = {"key": key, "details": details, "actions": tuple(actions)}
        self._prune_metadata()
        self.entry_added.emit()
        self.changed.emit()

    def _prune_metadata(self):
        times = {entry[2] for entry in self._entries}
        self._metadata = {when: data for when, data in self._metadata.items() if when in times}

    def metadata(self, when):
        return dict(self._metadata.get(when, {}))

    def remove(self, key):
        count = len(self._entries)
        self._entries = deque((entry for entry in self._entries
                               if self._metadata.get(entry[2], {}).get("key") != key), maxlen=MAX_ENTRIES)
        self._prune_metadata()
        if len(self._entries) != count:
            self.changed.emit()

    def entries(self) -> list:
        """Newest-first (text, state, when) tuples."""
        return list(reversed(self._entries))

    def clear(self) -> None:
        self._entries.clear()
        self._metadata.clear()
        self.changed.emit()


class _NotificationMirrorButton(QToolButton):
    """Secondary entry point sharing a NotificationButton's state and menu."""

    def __init__(self, source: "NotificationButton", btn_h: int, icon_px: int,
                 parent: QWidget | None = None):
        super().__init__(parent)
        self._source = source
        self._icon_px = icon_px
        self._icon_ratio = icon_px / btn_h
        self.setIconSize(QSize(icon_px, icon_px))
        self.setToolButtonStyle(Qt.ToolButtonIconOnly)
        # Same tile as the header button (see the global #IconButton QSS) - the
        # strip behind it supplies the tab-bar background the header has.
        self.setObjectName("IconButton")
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(btn_h, btn_h)
        self.setToolTip(self.tr("Notifications"))
        # Routed through self._source (not the ctor arg) so rebind() re-aims
        # the click without having to reconnect the signal.
        self.clicked.connect(lambda: self._source._toggle_menu(self))
        self.refresh_theme(active_palette())

    def rebind(self, source: "NotificationButton") -> None:
        """Back this mirror with a different button (the old one was replaced)."""
        self._source = source
        self.update()

    def sizeHint(self) -> QSize:
        # setFixedSize() clamps resizes but leaves sizeHint() at the style's
        # value.  A QTabWidget corner is laid out from the hint ALONE, so a
        # smaller hint places the widget as if it were small and the fixed size
        # then overflows the corner rect - the button hangs off the window edge
        # and gets clipped.  Report what we are actually going to be.
        return self.minimumSize()

    def set_tile_size(self, px: int) -> None:
        """Resize the tile, keeping the glyph's share of it."""
        if px == self.height():
            return
        self._icon_px = max(12, round(px * self._icon_ratio))
        self.setFixedSize(px, px)
        self.setIconSize(QSize(self._icon_px, self._icon_px))
        self.refresh_theme(active_palette())

    def refresh_theme(self, pal: dict) -> None:
        self.setIcon(icon("notification.png", self._icon_px,
                          color=_c(pal, "TEXT_MAIN")))
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        self._source._paint_badge(self)


class _TabNotificationStrip(QWidget):
    """Tab-bar-coloured host for a mirror button used as a QTabWidget corner."""

    # QTabWidget paints nothing behind a corner widget, so a bare button there
    # hangs over the window background - a dark hole beside the tab strip. This
    # fills the corner with the tab bar's own colour and insets the button from
    # the window edge.
    _PAD_L, _PAD_R = 8, 10
    _PAD_V = 3       # matches the tab tiles' top margin, so the two line up
    _MAX_TILE = 42   # never outgrow the header button

    def __init__(self, button: _NotificationMirrorButton,
                 parent: QWidget | None = None):
        super().__init__(parent)
        self._button = button
        self.setObjectName("TabCornerStrip")
        # A plain QWidget ignores a stylesheet background without this.
        self.setAttribute(Qt.WA_StyledBackground, True)
        h = QHBoxLayout(self)
        h.setContentsMargins(self._PAD_L, 0, self._PAD_R, 0)
        h.setSpacing(0)
        h.addWidget(button, 0, Qt.AlignVCenter)
        bind_theme(self, roles={"BG_HEADER"})

    def refresh_theme(self, pal: dict) -> None:
        self.setStyleSheet(
            f"#TabCornerStrip {{ background: {_c(pal, 'BG_HEADER')}; }}")

    def sizeHint(self) -> QSize:
        # The corner is laid out at exactly this size, so it must cover the
        # button: a smaller hint would leave the (fixed-size) button overflowing
        # the corner rect and clipped against the window edge.
        return QSize(self._button.width() + self._PAD_L + self._PAD_R,
                     max(self._button.height(), self._row_height()))

    def _row_height(self) -> int:
        tabs = self.parent()
        if isinstance(tabs, QTabWidget) and tabs.tabBar() is not None:
            return max(tabs.tabBar().height(), tabs.tabBar().sizeHint().height())
        return 0

    def moveEvent(self, event):
        super().moveEvent(event)
        self._fill_row()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fill_row()

    def _fill_row(self) -> None:
        """Snap to the tab-bar row and grow the button to fill it."""
        row_h = self._row_height()
        if not row_h:
            return
        # The row's real height is only known once the bar is laid out (it grows
        # with the theme's font/padding), so the tile is fitted here rather than
        # hardcoded. updateGeometry() re-runs the corner layout for the new width.
        tile = max(24, min(self._MAX_TILE, row_h - 2 * self._PAD_V))
        if tile != self._button.height():
            self._button.set_tile_size(tile)
            self.updateGeometry()
        # Qt bottom-aligns a corner widget in the row and shaves the style's tab
        # base overlap off its top, leaving an unpainted sliver of window
        # background above the strip.
        if self.y() != 0 or self.height() != row_h:
            self.setGeometry(self.x(), 0, self.width(), row_h)


class NotificationButton(QToolButton):
    """Square header button (matches the Settings button) popping the
    notification history as a menu; shows an accent dot while unread."""

    def __init__(self, history: NotificationHistory, btn_h: int = 42,
                 icon_px: int = 24, parent: QWidget | None = None):
        super().__init__(parent)
        self._history = history
        self._unread = False
        self._busy = False          # tracks _progress for badge repaints
        self._progress: dict[str, dict] = {}
        self._active_menu: QMenu | None = None
        self._menu_anchor = None
        self._progress_action = None
        self._progress_separator = None
        self._progress_box = None
        self._progress_scroll = None
        self._progress_layout = None
        self._progress_rows: dict[str, _ProgressRow] = {}
        self._history_scroll = None
        self._history_action = None
        self._menu_filter_installed = False
        self._mirrors: WeakSet = WeakSet()
        pal = active_palette()
        self.setIcon(icon("notification.png", icon_px,
                          color=_c(pal, "TEXT_MAIN")))
        self.setIconSize(QSize(icon_px, icon_px))
        self.setToolButtonStyle(Qt.ToolButtonIconOnly)
        self.setObjectName("IconButton")
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(btn_h, btn_h)
        self.setToolTip(self.tr("Notifications"))
        history.entry_added.connect(self._on_entry_added)
        self.clicked.connect(self._show_menu)
        self._icon_px = icon_px
        bind_theme(self, roles={"TEXT_MAIN"})

    def refresh_theme(self, pal: dict) -> None:
        self.setIcon(icon("notification.png", self._icon_px,
                          color=_c(pal, "TEXT_MAIN")))
        self.update()
        for mirror in list(self._mirrors):
            mirror.refresh_theme(pal)

    def create_mirror(self, btn_h: int = 34, icon_px: int = 20,
                      parent: QWidget | None = None) -> QWidget:
        """Create another button backed by this button's live menu state.
        Returns the strip hosting it - that is the widget to place."""
        mirror = _NotificationMirrorButton(self, btn_h, icon_px)
        self._mirrors.add(mirror)
        return _TabNotificationStrip(mirror, parent)

    def adopt_mirrors(self, previous: "NotificationButton") -> None:
        """Re-point *previous*'s mirrors at this button."""
        # The toolbar can be rebuilt in place (moved to a side bar), which
        # replaces this button while the tab-row mirror outlives it. Left
        # attached to the discarded button the mirror stops getting badge
        # updates and its menu is backed by a dead widget.
        for mirror in list(previous._mirrors):
            mirror.rebind(self)
            self._mirrors.add(mirror)
        previous._mirrors.clear()

    # -- badge ---------------------------------------------------------------
    def _on_entry_added(self):
        self._unread = True
        self._refresh_badges()

    def _mark_read(self):
        self._unread = False
        self._refresh_badges()

    def _refresh_badges(self) -> None:
        self.update()
        for mirror in list(self._mirrors):
            mirror.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        self._paint_badge(self)

    def _paint_badge(self, target: QWidget) -> None:
        """Dot over the bell: work in progress outranks the unread marker."""
        if self._progress:
            key = "STATUS_DL_GREEN"
        elif self._unread:
            key = "ACCENT"
        else:
            return
        pal = active_palette()
        p = QPainter(target)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        edge = 12 if target.width() >= 40 else 9
        center = QPoint(target.width() - edge, edge)
        # Background-coloured halo so the dot separates from the glyph.
        p.setBrush(QColor(_c(pal, "BG_ROW")))
        p.drawEllipse(center, 6, 6)
        p.setBrush(QColor(_c(pal, key)))
        p.drawEllipse(center, 4, 4)

    # -- menu ----------------------------------------------------------------
    def _show_menu(self):
        self._toggle_menu(self)

    def _toggle_menu(self, anchor: QWidget):
        if self._active_menu is not None and self._active_menu.isVisible():
            self._active_menu.close()
            return
        self.open_menu(anchor)

    def eventFilter(self, obj, event):
        menu = self._active_menu
        if menu is not None and menu.isVisible():
            event_type = event.type()
            if event_type == QEvent.MouseButtonPress:
                global_pos = event.globalPosition().toPoint()
                target = QApplication.widgetAt(global_pos)
                inside_submenu = target is not None and menu.isAncestorOf(target)
                if not menu.rect().contains(menu.mapFromGlobal(global_pos)) and not inside_submenu:
                    menu.close()
                    if self._notification_button_at(global_pos):
                        return True
            elif event_type == QEvent.KeyPress and event.key() == Qt.Key_Escape:
                menu.close()
                return True
            elif event_type in (QEvent.WindowDeactivate,
                                 QEvent.ApplicationDeactivate):
                popup = QApplication.activePopupWidget()
                if event_type == QEvent.ApplicationDeactivate or popup is None or not menu.isAncestorOf(popup):
                    menu.close()
            elif event_type == QEvent.Resize and obj is menu.parentWidget():
                QTimer.singleShot(0, self._place_menu)
        return super().eventFilter(obj, event)

    def _notification_button_at(self, global_pos: QPoint) -> bool:
        for button in (self, *list(self._mirrors)):
            if button.isVisible() and button.rect().contains(
                    button.mapFromGlobal(global_pos)):
                return True
        return False

    def _set_menu_filter(self, enabled: bool) -> None:
        app = QApplication.instance()
        if app is None or enabled == self._menu_filter_installed:
            return
        if enabled:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)
        self._menu_filter_installed = enabled

    @staticmethod
    def _menu_origin(anchor: QWidget, size: QSize) -> QPoint:
        """Top-left for the menu: below-left of *anchor*, flipped to stay on
        screen (a left-hand side bar has no room to its left)."""
        rect = anchor.rect()
        below_left = anchor.mapToGlobal(rect.bottomRight())
        screen = anchor.screen()
        if screen is None:
            return QPoint(max(below_left.x() - size.width(), 0), below_left.y())
        area = screen.availableGeometry()
        x = below_left.x() - size.width()
        if x < area.left():
            # Not enough room to the left - hang it off the anchor's right edge
            # instead, and only then clamp (a menu wider than the screen).
            x = anchor.mapToGlobal(rect.topLeft()).x()
            x = min(x, area.right() - size.width())
            x = max(x, area.left())
        y = below_left.y()
        if y + size.height() > area.bottom():
            # Drop the menu above the button rather than run off the bottom.
            above = anchor.mapToGlobal(rect.topLeft()).y() - size.height()
            y = above if above >= area.top() else max(area.bottom() - size.height(),
                                                      area.top())
        return QPoint(x, y)

    def open_menu(self, anchor: QWidget | None = None):
        """Open the live notification menu without blocking the caller."""
        if self._active_menu is not None:
            return
        window = (anchor or self).window()
        if (window is None or not window.isVisible() or window.isMinimized()
                or not window.isActiveWindow()):
            return
        if anchor is None or not anchor.isVisible():
            if self.isVisible():
                anchor = self
            else:
                anchor = next(
                    (m for m in list(self._mirrors) if m.isVisible()), self)
        menu = self._build_menu(window)
        # A normal QMenu is a mouse-grabbing popup, so Qt consumes the outside
        # click that dismisses it. As an in-window menu, the application filter
        # can close it while the same event continues to the intended widget.
        menu.setWindowFlags(Qt.Widget)
        menu.adjustSize()
        self._active_menu = menu
        self._menu_anchor = ref(anchor)
        self._set_menu_filter(True)

        def _closed(m=menu):
            if self._active_menu is m:
                self._active_menu = None
                self._menu_anchor = None
                self._progress_action = None
                self._progress_separator = None
                self._progress_box = None
                self._progress_scroll = None
                self._progress_layout = None
                self._progress_rows = {}
                self._history_scroll = None
                self._history_action = None
                self._set_menu_filter(False)
            m.deleteLater()

        menu.aboutToHide.connect(_closed)
        menu.show()
        menu.raise_()
        # Re-anchor off the laid-out width now that the menu has been shown, so the
        # initial placement can't disagree with later re-anchoring.
        self._place_menu()

    def _place_menu(self) -> None:
        """Keep the open menu anchored to the button as its size changes."""
        menu = self._active_menu
        anchor = self._menu_anchor() if self._menu_anchor is not None else None
        if menu is None or not menu.isVisible() or anchor is None \
                or not anchor.isVisible():
            return
        # Same rule as the initial popup - re-anchoring must not undo the flip
        # that keeps the menu on screen beside a side bar.
        parent = menu.parentWidget()
        if parent is None:
            return
        pos = parent.mapFromGlobal(self._menu_origin(anchor, menu.size()))
        pos.setX(max(0, min(pos.x(), parent.width() - menu.width())))
        pos.setY(max(0, min(pos.y(), parent.height() - menu.height())))
        menu.move(pos)
        menu.raise_()

    def set_progress(self, key: str, done: int, total: int,
                     phase: str | None = None, title: str | None = None,
                     bytes_mode: bool = False, cancel_callback=_UNCHANGED,
                     cancel_label: str | None = None,
                     pause_callback=_UNCHANGED,
                     resume_callback=_UNCHANGED,
                     paused: bool = False,
                     cancelling=_UNCHANGED,
                     auto_open: bool = False) -> None:
        """Add or update a live progress item pinned above notifications.

        ``auto_open`` only opens for a newly-created item, so progress updates
        never reopen a menu that the user deliberately closed.
        """
        is_new = key not in self._progress
        entry = self._progress.setdefault(key, {
            "cancel": None, "cancelling": False,
            "pause": None, "resume": None, "paused": False,
        })
        entry.update({
            "done": int(done), "total": int(total),
            "phase": phase or "", "title": title or self.tr("Working"),
            "bytes_mode": bool(bytes_mode),
            "cancel_label": cancel_label or self.tr("Cancel"),
            "paused": bool(paused),
        })
        if cancelling is not _UNCHANGED:
            entry["cancelling"] = bool(cancelling)
        if cancel_callback is not _UNCHANGED:
            if callable(cancel_callback):
                entry["cancel"] = cancel_callback
                entry["cancelling"] = False
            elif not entry.get("cancelling"):
                entry["cancel"] = None
        if pause_callback is not _UNCHANGED:
            entry["pause"] = pause_callback if callable(pause_callback) else None
        if resume_callback is not _UNCHANGED:
            entry["resume"] = resume_callback if callable(resume_callback) else None
        self._sync_progress_widget()
        if auto_open and is_new:
            QTimer.singleShot(0, self.open_menu)

    def clear_progress(self, key: str) -> None:
        self._progress.pop(key, None)
        self._sync_progress_widget()

    def _cancel_progress(self, key: str) -> None:
        entry = self._progress.get(key)
        callback = entry.get("cancel") if entry is not None else None
        if not callable(callback):
            return
        entry["cancel"] = None
        entry["cancelling"] = True
        self._sync_progress_widget()
        try:
            callback()
        except Exception:
            # A cancellation callback is best-effort UI plumbing. Its worker
            # owns error reporting and completion cleanup.
            pass

    def _toggle_pause_progress(self, key: str) -> None:
        entry = self._progress.get(key)
        if entry is None or entry.get("cancelling"):
            return
        callback = entry.get("resume" if entry.get("paused") else "pause")
        if not callable(callback):
            return
        try:
            callback()
        except Exception:
            pass

    def _progress_widget(self) -> QWidget:
        box = QWidget()
        box.setFixedWidth(_MENU_W)
        layout = QVBoxLayout(box)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)
        self._progress_box = box
        self._progress_layout = layout
        self._progress_rows = {}
        scroll = QScrollArea()
        scroll.setWidget(box)
        scroll.setWidgetResizable(False)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setStyleSheet(
            "QScrollArea, QScrollArea > QWidget > QWidget"
            " { background: transparent; }")
        sbar_w = scroll.verticalScrollBar().sizeHint().width()
        scroll.setFixedWidth(_MENU_W + sbar_w + 2)
        self._progress_scroll = scroll
        self._sync_progress_widget()
        return scroll

    def _progress_scroll_limit(self) -> int:
        return _PROGRESS_MAX_H

    def _sync_progress_widget(self) -> None:
        layout = self._progress_layout
        progress_height_changed = False
        if layout is not None:
            for key in list(self._progress_rows):
                if key in self._progress:
                    continue
                row = self._progress_rows.pop(key)
                # deleteLater() leaves the widget alive until control returns to
                # Qt.  Hide it now so a download row cannot keep painting over
                # the extraction row that replaces it in the same event turn.
                row.hide()
                layout.removeWidget(row)
                row.deleteLater()
            for key, entry in self._progress.items():
                row = self._progress_rows.get(key)
                if row is None:
                    row = _ProgressRow(self, key)
                    self._progress_rows[key] = row
                    layout.addWidget(row)
                row.update_progress(entry)
                # A child added to an already-visible QWidgetAction remains
                # explicitly hidden until the next event-loop pass.  Showing it
                # here makes QLayout include it in the size calculation below.
                row.show()
            if self._progress_box is not None:
                layout.invalidate()
                width = self._progress_box.width() or _MENU_W
                height = layout.heightForWidth(width) \
                    if layout.hasHeightForWidth() else -1
                if height < 0:
                    height = layout.sizeHint().height()
                height = max(0, height)
                progress_height_changed = \
                    height != self._progress_box.height()
                self._progress_box.setFixedHeight(height)
                self._progress_box.updateGeometry()
                if self._progress_scroll is not None:
                    scroll_height = min(height, self._progress_scroll_limit())
                    progress_height_changed = (
                        progress_height_changed
                        or scroll_height != self._progress_scroll.height())
                    self._progress_scroll.setFixedHeight(scroll_height)
                    self._progress_scroll.updateGeometry()
        visible = bool(self._progress)
        if self._progress_action is not None:
            # QMenu caches QWidgetAction geometry while it is open.  Merely
            # resizing the default widget (or calling menu.adjustSize()) does
            # not invalidate that cache, so a newly concurrent download and
            # extraction get compressed into the old one-row slot.  A
            # synchronous visibility flip invalidates the action geometry
            # without a visible flash because painting happens later.
            if visible and progress_height_changed \
                    and self._progress_action.isVisible():
                self._progress_action.setVisible(False)
            self._progress_action.setVisible(visible)
        if self._progress_separator is not None:
            self._progress_separator.setVisible(visible)
        self._resize_history_scroll()
        if self._active_menu is not None and self._active_menu.isVisible():
            # Progress rows appearing/finishing change the menu's width, so it
            # has to be re-anchored or it drifts away from the button.
            self._active_menu.adjustSize()
            self._place_menu()
        # Repaint on the busy flip only - this runs on every progress tick.
        became_idle = self._busy and not visible
        if visible != self._busy:
            self._busy = visible
            self._refresh_badges()
        if became_idle and self._active_menu is not None \
                and self._active_menu.isVisible():
            # Download completion commonly hands the archive straight to the
            # installer.  Defer the close by one event turn so the extraction
            # row can replace it without a close/reopen flicker.  The callback
            # closes only this menu instance and only if no live work appeared.
            menu = self._active_menu
            QTimer.singleShot(0, lambda m=menu: self._close_menu_if_idle(m))

    def _close_menu_if_idle(self, menu: QMenu) -> None:
        if not self._progress and self._active_menu is menu \
                and menu.isVisible():
            menu.close()

    def _resize_history_scroll(self) -> None:
        scroll = self._history_scroll
        if scroll is None or scroll.widget() is None:
            return
        progress_h = (self._progress_scroll.height()
                      if self._progress_scroll is not None else 0)
        max_h = max(120, _MENU_MAX_H - progress_h)
        height = min(scroll.widget().sizeHint().height(), max_h)
        height_changed = height != scroll.height()
        scroll.setFixedHeight(height)
        scroll.updateGeometry()
        # Like the live-progress QWidgetAction above, QMenu caches the history
        # action's height while open.  Invalidate it when the scroller grows or
        # shrinks; otherwise its viewport can paint over the Clear-all footer.
        if height_changed and self._history_action is not None \
                and self._history_action.isVisible():
            self._history_action.setVisible(False)
            self._history_action.setVisible(True)

    def _build_menu(self, parent: QWidget) -> QMenu:
        """Fresh right-aligned menu: newest-first rows + a Clear-all action.
        Also clears the unread dot (built = seen)."""
        self._mark_read()
        self._history_scroll = None
        self._history_action = None
        from gui_qt.widgets.menus import _StayOpenMenu
        menu = _StayOpenMenu(parent)
        progress = QWidgetAction(menu)
        progress.setDefaultWidget(self._progress_widget())
        menu.addAction(progress)
        progress_sep = menu.addSeparator()
        self._progress_action = progress
        self._progress_separator = progress_sep
        progress.setVisible(bool(self._progress))
        progress_sep.setVisible(bool(self._progress))
        entries = self._history.entries()
        if not entries:
            empty = menu.addAction(self.tr("No notifications"))
            empty.setEnabled(False)
        else:
            wa = QWidgetAction(menu)
            wa.setDefaultWidget(self._entries_widget(entries))
            menu.addAction(wa)
            self._history_action = wa
        menu.addSeparator()
        from Utils.ui.config import load_suppress_notification_popups
        suppress = QAction(self.tr("Suppress pop-up notifications"), menu)
        suppress.setCheckable(True)
        suppress.setChecked(load_suppress_notification_popups())
        suppress.toggled.connect(self._set_popups_suppressed)
        menu.addAction(suppress)
        clear = QAction(self.tr("Clear all"), menu)
        clear.setEnabled(bool(entries))
        clear.triggered.connect(self._history.clear)
        clear.triggered.connect(menu.close)
        menu.addAction(clear)
        from gui_qt.runtime.plugin_menus import add_plugin_actions, menu_item
        add_plugin_actions(menu, self, "notifications", menu_item(
            "notification", self.tr("Notifications"), count=len(entries)), utility="history")
        return menu

    def _set_popups_suppressed(self, on: bool) -> None:
        from Utils.ui.config import save_suppress_notification_popups
        save_suppress_notification_popups(on)
        if on:
            self._history.popups_suppressed.emit()

    def _entries_widget(self, entries) -> QScrollArea:
        """Scrollable column of notification rows, capped at ~10 visible."""
        pal = active_palette()
        col = QWidget()
        col.setFixedWidth(_MENU_W)
        v = QVBoxLayout(col)
        v.setContentsMargins(6, 4, 6, 4)
        v.setSpacing(6)
        for text, state, when in entries:
            v.addWidget(self._entry_row(pal, text, state, when))
        scroll = QScrollArea()
        scroll.setWidget(col)
        scroll.setWidgetResizable(False)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setStyleSheet(
            "QScrollArea, QScrollArea > QWidget > QWidget"
            " { background: transparent; }")
        col.adjustSize()
        sbar_w = scroll.verticalScrollBar().sizeHint().width()
        scroll.setFixedWidth(_MENU_W + sbar_w + 2)
        self._history_scroll = scroll
        self._resize_history_scroll()
        return scroll

    def _entry_row(self, pal, text: str, state: str, when) -> QFrame:
        row = QFrame()
        h = QHBoxLayout(row)
        h.setContentsMargins(6, 2, 6, 2)
        h.setSpacing(10)
        dot = QLabel("●")
        dot.setStyleSheet(
            f"font-size:14px; color: {_c(pal, _STATE_COLOR_KEYS[state])};")
        dot.setAlignment(Qt.AlignTop)
        h.addWidget(dot, 0, Qt.AlignTop)
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setStyleSheet("font-size:13px;")
        label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        content = QVBoxLayout()
        content.setContentsMargins(0, 0, 0, 0)
        content.addWidget(label)
        metadata = self._history.metadata(when)
        if metadata.get("details"):
            label.setToolTip(metadata["details"][:4000])
        if metadata.get("actions"):
            actions = QVBoxLayout()
            for title, callback in metadata["actions"]:
                button = QPushButton(title, row)
                def activate(_checked=False, fn=callback):
                    menu = self._active_menu
                    if menu is not None:
                        menu.close()
                    QTimer.singleShot(0, self, fn)
                button.clicked.connect(activate)
                actions.addWidget(button)
            content.addLayout(actions)
        h.addLayout(content, 1)
        ts = QLabel(when.strftime("%H:%M"))
        ts.setStyleSheet(f"font-size:12px; color: {_c(pal, 'TEXT_DIM')};")
        h.addWidget(ts, 0, Qt.AlignTop)
        return row


class _DownloadMenuButton(NotificationButton):
    def __init__(self, parent: QWidget):
        super().__init__(NotificationHistory(parent), parent=parent)
        self.setObjectName("FooterButton")
        self.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.setMinimumWidth(0)
        self.setMaximumWidth(16777215)
        self.setFixedHeight(28)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._summary_title = ""
        self._bar = QProgressBar(self)
        self._bar.setTextVisible(False)
        self._bar.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._label = QLabel(self._bar)
        self._label.setAlignment(Qt.AlignCenter)
        self._label.setTextFormat(Qt.PlainText)
        self._label.setStyleSheet("background: transparent; border: none; padding: 0;")
        self._place_bar()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_bar()
        self._update_label()

    def _place_bar(self) -> None:
        bar = getattr(self, "_bar", None)
        if bar is not None:
            bar.setGeometry(self.rect().adjusted(1, 1, -1, -1))
            self._label.setGeometry(bar.rect())

    def set_summary(self, title: str) -> None:
        self._summary_title = title
        self.setToolTip(title)
        self._update_label()

    def _update_label(self) -> None:
        title = getattr(self, "_summary_title", "")
        suffix = "  ▾"
        metrics = self.fontMetrics()
        width = max(0, self.width() - metrics.horizontalAdvance(suffix) - 28)
        label = metrics.elidedText(title, Qt.ElideRight, width)
        self.setText(f"{label}{suffix}")
        if hasattr(self, "_label"):
            self._label.setText(self.text())

    def _paint_badge(self, target: QWidget) -> None:
        pass

    def _progress_scroll_limit(self) -> int:
        layout = self._progress_layout
        visible_rows = 5 + int("extraction" in self._progress)
        rows = list(self._progress_rows.values())[:visible_rows]
        if layout is None or not rows:
            return 0
        margins = layout.contentsMargins()
        row_width = _MENU_W - margins.left() - margins.right()
        height = margins.top() + margins.bottom()
        height += sum(row.heightForWidth(row_width)
                      if row.hasHeightForWidth() else row.sizeHint().height()
                      for row in rows)
        height += (len(rows) - 1) * layout.spacing()
        available = self.mapTo(self.window(), QPoint(0, 0)).y() - 8
        return min(height, max(120, available))

    @staticmethod
    def _menu_origin(anchor: QWidget, size: QSize) -> QPoint:
        top_left = anchor.mapToGlobal(anchor.rect().topLeft())
        screen = anchor.screen()
        if screen is None:
            return QPoint(top_left.x(), top_left.y() - size.height())
        area = screen.availableGeometry()
        x = max(area.left(), min(top_left.x(), area.right() - size.width()))
        y = top_left.y() - size.height()
        if y < area.top():
            y = min(anchor.mapToGlobal(anchor.rect().bottomLeft()).y(),
                    area.bottom() - size.height())
        return QPoint(x, y)

    def _build_menu(self, parent: QWidget) -> QMenu:
        menu = QMenu(parent)
        progress = QWidgetAction(menu)
        progress.setDefaultWidget(self._progress_widget())
        menu.addAction(progress)
        self._progress_action = progress
        from gui_qt.runtime.plugin_menus import add_plugin_actions, menu_item
        add_plugin_actions(menu, self, "notifications", menu_item(
            "notification", self.tr("Downloads"), count=len(self._progress)), utility="downloads")
        return menu


class DownloadStatusWidget(QWidget):
    """Bottom-bar summary and menu for ongoing tasks."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        self._button = _DownloadMenuButton(self)
        h.addWidget(self._button)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._button.hide()

    def set_progress(self, key: str, done: int, total: int,
                     phase: str | None = None, **kwargs) -> None:
        kwargs["auto_open"] = False
        self._button.set_progress(key, done, total, phase, **kwargs)
        self._refresh()

    def clear_progress(self, key: str) -> None:
        self._button.clear_progress(key)
        self._refresh()

    def _refresh(self) -> None:
        progress = self._button._progress
        entries = list(progress.values())
        if not entries:
            self._button.hide()
            return
        filegraph = progress.get("filegraph")
        if filegraph is not None:
            entries = [filegraph]
        extracting = filegraph is None and "extraction" in progress
        download_keys = {key for key in progress
                         if key.startswith("download:")
                         or key in ("reinstall-dl", "qu-dl")}
        download_install_only = bool(
            extracting and download_keys
            and len(entries) == len(download_keys) + 1)
        if download_install_only:
            title = (self.tr("Downloading + installing")
                     if len(download_keys) == 1 else
                     self.tr("{0} downloading + installing").format(
                         len(download_keys)))
        elif len(entries) == 1:
            title = entries[0]["title"]
        elif len(entries) == len(download_keys):
            title = self.tr("{0} downloading").format(len(download_keys))
        else:
            title = self.tr("{0} tasks in progress").format(len(entries))
        self._button.set_summary(title)
        bar = self._button._bar
        if not download_install_only and all(
                int(e["total"]) > 0 for e in entries):
            done = sum(min(max(0, int(e["done"])), int(e["total"]))
                       for e in entries)
            total = sum(int(e["total"]) for e in entries)
            while total > 0x7FFFFFFF:
                done >>= 10
                total >>= 10
            bar.setRange(0, total)
            bar.setValue(done)
        else:
            bar.setRange(0, 0)
        self._button.show()


class StatusProgressStack:
    """Route keyed operation progress through the bottom status control."""

    def __init__(self, status: DownloadStatusWidget):
        self._status = status
        self._keys: set[str] = set()

    def set_progress(self, done: int, total: int, phase: str | None = None,
                     title: str | None = None, bytes_mode: bool = False,
                     key: str = "op", cancel_callback=None):
        status_key = f"operation:{key}"
        self._keys.add(status_key)
        self._status.set_progress(
            status_key, done, total, phase, title=title,
            bytes_mode=bytes_mode, cancel_callback=cancel_callback)

    def clear(self, key: str = "op"):
        status_key = f"operation:{key}"
        self._keys.discard(status_key)
        self._status.clear_progress(status_key)

    def clear_all(self):
        for status_key in tuple(self._keys):
            self._status.clear_progress(status_key)
        self._keys.clear()
