"""In-window overlay for marking which of a mod's files to install.

A dimmed child overlay (see gui_qt/dialogs/base.py) with a checklist. Used when
an archive ships several files that are alternatives or optional parts and the
game has no installer format to say so, as with Frostbite patch mods.

``on_done(result)`` is called with the list of marked labels, or ``None`` when
the user cancels.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
)

from gui_qt.dialogs.base import OverlayBase
from gui_qt.appearance.theme import active_palette, _c


class FileSelectionOverlay(OverlayBase):
    CARD_W = 620
    CARD_H = 480
    MIN_W = 340
    MIN_H = 260
    ESC_RESULT = None

    def __init__(self, host: QWidget, title: str, prompt: str, options,
                 selected, on_done):
        super().__init__(host, on_done=on_done)
        p = active_palette()
        marked = set(selected)

        _card, v = self._make_card("FileSelectionCard")

        header = QLabel(title)
        header.setStyleSheet(
            f"color:{_c(p,'TEXT_MAIN')}; font-weight:600; font-size:16px;")
        header.setWordWrap(True)
        v.addWidget(header)

        if prompt:
            body = QLabel(prompt)
            body.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:13px;")
            body.setWordWrap(True)
            v.addWidget(body)

        self._list = QListWidget()
        self._list.setAlternatingRowColors(True)
        self._list.setStyleSheet(
            f"QListWidget {{ font-size:14px; }}"
            f"QListWidget::item {{ padding:6px 6px;"
            f" border-bottom:1px solid {_c(p,'BORDER')}; }}"
            # An empty box has to be seen as a box on a dark row.
            f"QListWidget::indicator:unchecked {{ width:14px; height:14px;"
            f" border:1px solid {_c(p,'TEXT_DIM')}; border-radius:3px;"
            f" background:transparent; }}")
        for option in options:
            item = QListWidgetItem(option)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
            item.setCheckState(Qt.Checked if option in marked else Qt.Unchecked)
            item.setToolTip(option)
            self._list.addItem(item)
        self._list.itemChanged.connect(lambda _item: self._refresh())
        self._list.itemDoubleClicked.connect(self._toggle)
        v.addWidget(self._list, 1)

        bar = QHBoxLayout()
        everything = QPushButton(self.tr("Select all"))
        everything.setObjectName("FormButton")
        everything.setCursor(Qt.PointingHandCursor)
        everything.clicked.connect(lambda: self._mark_all(Qt.Checked))
        bar.addWidget(everything)
        nothing = QPushButton(self.tr("Select none"))
        nothing.setObjectName("FormButton")
        nothing.setCursor(Qt.PointingHandCursor)
        nothing.clicked.connect(lambda: self._mark_all(Qt.Unchecked))
        bar.addWidget(nothing)
        self._count = QLabel()
        self._count.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:13px;")
        bar.addWidget(self._count)
        bar.addStretch(1)
        cancel = QPushButton(self.tr("Cancel"))
        cancel.setObjectName("FormButton")
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.clicked.connect(lambda: self._finish(None))
        bar.addWidget(cancel)
        self._install = QPushButton(self.tr("Install"))
        self._install.setObjectName("PrimaryButton")
        self._install.setCursor(Qt.PointingHandCursor)
        self._install.clicked.connect(lambda: self._finish(self._marked()))
        bar.addWidget(self._install)
        v.addLayout(bar)

        self._refresh()
        self._present()
        self._list.setFocus()

    @classmethod
    def show_over(cls, host, title, prompt, options, selected, on_done):
        top = host.window() if host is not None else None
        return cls(top or host, title, prompt, options, selected, on_done)

    # -- internals ----------------------------------------------------------
    def _marked(self) -> list[str]:
        return [self._list.item(row).text() for row in range(self._list.count())
                if self._list.item(row).checkState() == Qt.Checked]

    def _mark_all(self, state) -> None:
        for row in range(self._list.count()):
            self._list.item(row).setCheckState(state)

    def _toggle(self, item) -> None:
        item.setCheckState(
            Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked)

    def _refresh(self) -> None:
        marked = len(self._marked())
        self._count.setText(
            self.tr("{0} of {1} selected").format(marked, self._list.count()))
        # Installing nothing is what Cancel is for.
        self._install.setEnabled(marked > 0)
