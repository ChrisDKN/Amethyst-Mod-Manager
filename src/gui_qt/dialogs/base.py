"""OverlayBase - shared skeleton for the borderless in-window overlays.

Every overlay is a dimmed CHILD widget over the main window (NOT a top-level
window - gaming-mode opens top-levels behind the app) with a centred card.
Before this base class each ``*_overlay.py`` re-implemented the same backdrop,
card frame, Esc handling, host-resize tracking and finish-once lifecycle;
subclasses now only build the card's content.

Subclass contract:
  * call ``super().__init__(host, on_done=...)`` first,
  * build the card with ``self._make_card("MyCard")`` (returns (frame, vbox)),
  * call ``self._present()`` at the end of ``__init__``,
  * funnel every outcome through ``self._finish(result)``.

Class attributes tune behaviour: CARD_W/CARD_H (preferred card size, per-
instance override via ``card_w=``/``card_h=``), MIN_W/MIN_H (floor when the
host is small), ESC_RESULT (what Esc / a backdrop click reports) and
CLICK_OUTSIDE_CANCELS. Overlays whose geometry or finish semantics genuinely
differ override ``_reposition()`` / ``_finish()``.

Cards are draggable by their header strip via ``CardMover``, which also owns
placement: a ``_reposition()`` override sizes the card, then calls
``self._mover.place()`` instead of centring it by hand.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QEvent, QObject, QPoint
from PySide6.QtWidgets import QApplication, QWidget, QFrame, QVBoxLayout

from gui_qt.appearance.theme import active_palette, _c


class CardMover(QObject):
    """Places a modal card in its parent and lets its header strip drag it."""

    HEADER_H = 56       # draggable strip; its buttons/fields keep their clicks

    def __init__(self, card: QWidget):
        super().__init__(card)
        self._card = card
        self._pos: QPoint | None = None     # user-chosen spot; None = centred
        self._grab: QPoint | None = None    # cursor offset within the card
        card.installEventFilter(self)

    def place(self):
        """Put the card at the dragged spot (else centred), inside the parent."""
        area, card = self._card.parentWidget(), self._card
        room_x = area.width() - card.width()
        room_y = area.height() - card.height()
        x, y = room_x // 2, room_y // 2
        if self._pos is not None:
            # An axis with no spare room stays centred.
            if room_x > 0:
                x = max(0, min(self._pos.x(), room_x))
            if room_y > 0:
                y = max(0, min(self._pos.y(), room_y))
        card.move(x, y)

    def eventFilter(self, obj, event):
        # Only presses the header's own children ignored propagate to the card.
        kind = event.type()
        # A press soon after a click arrives as a double-click.
        if kind in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            pos = event.position().toPoint()
            if event.button() == Qt.LeftButton and pos.y() < self.HEADER_H:
                self._grab = pos
                event.accept()
                return True
        elif self._grab is not None:
            if kind == QEvent.MouseMove:
                self._drag_to(event.globalPosition().toPoint())
                event.accept()
                return True
            if kind == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
                self._end_drag()
                event.accept()
                return True
            if kind == QEvent.Hide:
                self._end_drag()
        return False

    def _drag_to(self, global_pos: QPoint):
        target = self._card.parentWidget().mapFromGlobal(global_pos) - self._grab
        if self._pos is None:
            # Ignore the jitter of a plain click so the card stays centred.
            moved = (target - self._card.pos()).manhattanLength()
            if moved < QApplication.startDragDistance():
                return
        self._card.setCursor(Qt.ClosedHandCursor)
        self._pos = target
        self.place()

    def _end_drag(self):
        self._grab = None
        self._card.unsetCursor()
        if self._pos is not None:
            self._pos = self._card.pos()    # drop any overshoot past the edge


class OverlayBase(QWidget):
    CARD_W = 480
    CARD_H = 240
    MIN_W = 340
    MIN_H = 160
    ESC_RESULT = None               # _finish() arg for Esc / backdrop click
    CLICK_OUTSIDE_CANCELS = False

    def __init__(self, host: QWidget, on_done=None,
                 card_w: int | None = None, card_h: int | None = None):
        super().__init__(host)
        self._host = host
        self._on_done = on_done
        self._done = False
        self._card: QFrame | None = None
        self._card_w = card_w if card_w is not None else self.CARD_W
        self._card_h = card_h if card_h is not None else self.CARD_H
        self.setObjectName("OverlayBackdrop")
        self.setStyleSheet("#OverlayBackdrop { background: rgba(0,0,0,150); }")
        self.setGeometry(host.rect())

    # -- card ---------------------------------------------------------------
    def _make_card(self, obj_name: str, extra_qss: str = "",
                   margins: tuple = (18, 16, 18, 16), spacing: int = 8,
                   bg_key: str = "BG_PANEL"):
        """The standard panel card + its QVBoxLayout. *extra_qss* is appended
        to the card stylesheet (e.g. a #DangerButton rule)."""
        p = active_palette()
        card = QFrame(self)
        card.setObjectName(obj_name)
        card.setStyleSheet(
            f"#{obj_name} {{ background:{_c(p, bg_key)};"
            f" border:1px solid {_c(p, 'BORDER')}; border-radius:8px; }}"
            + extra_qss)
        v = QVBoxLayout(card)
        v.setContentsMargins(*margins)
        v.setSpacing(spacing)
        self._card = card
        self._mover = CardMover(card)
        return card, v

    def _present(self):
        """Show the overlay - call at the end of the subclass __init__."""
        from Utils.diagnostics.crash_reports import report_view
        report_view("dialog", self)
        self._host.installEventFilter(self)
        self._reposition()
        self.show()
        self.raise_()

    # -- lifecycle ------------------------------------------------------------
    def _reposition(self):
        self.setGeometry(self._host.rect())
        w = min(self._card_w, self._host.width() - 40)
        h = min(self._card_h, self._host.height() - 40)
        self._card.setFixedSize(max(self.MIN_W, w), max(self.MIN_H, h))
        self._mover.place()

    def _finish(self, result=None):
        if self._done:
            return
        self._done = True
        from Utils.diagnostics.crash_reports import report_view
        report_view("dialog", self, closed=True)
        self._host.removeEventFilter(self)
        cb = self._on_done
        self.hide()
        self.deleteLater()
        if cb is not None:
            cb(result)

    # -- events ---------------------------------------------------------------
    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self._finish(self.ESC_RESULT)
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if (self.CLICK_OUTSIDE_CANCELS and self._card is not None
                and not self._card.geometry().contains(
                    event.position().toPoint())):
            self._finish(self.ESC_RESULT)

    def eventFilter(self, obj, event):
        if obj is self._host and event.type() == QEvent.Resize:
            self._reposition()
        return super().eventFilter(obj, event)
