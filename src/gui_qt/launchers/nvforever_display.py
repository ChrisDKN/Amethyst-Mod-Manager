from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QFrame, QHBoxLayout, QLabel,
    QPushButton, QScrollArea, QWidget,
)

from gui_qt.appearance.theme import active_palette, _c, err_text
from gui_qt.dialogs.base import OverlayBase
from gui_qt.widgets.wheel_guard import no_wheel


class NVForeverDisplayOverlay(OverlayBase):
    CARD_W = 545
    CARD_H = 555
    MIN_H = 320

    def __init__(self, host, values, save_values):
        super().__init__(host)
        self._values = values
        self._save_values = save_values
        self._choices = {}
        palette = active_palette()
        _card, layout = self._make_card("NVForeverDisplayCard")

        title = QLabel(self.tr("NVForever display settings"))
        title.setStyleSheet(f"color:{_c(palette, 'TEXT_MAIN')}; font-weight:600; font-size:16px;")
        layout.addWidget(title)
        hint = QLabel(self.tr("Applies to all New Vegas profiles the next time NVForever starts."))
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color:{_c(palette, 'TEXT_DIM')};")
        layout.addWidget(hint)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        form = QFormLayout(body)
        form.setContentsMargins(0, 4, 8, 0)
        form.setVerticalSpacing(8)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)

        self._full_screen = QCheckBox()
        self._full_screen.setChecked(values["borderless"].lower() in ("1", "true", "on", "yes"))
        form.addRow(self.tr("Full screen"), self._full_screen)
        screens = QGuiApplication.screens()
        monitors = dict.fromkeys(screen.name() for screen in screens if screen.name())
        self._add_choice(form, "monitor", self.tr("Monitor"),
                         [(self.tr("System default"), ""), *((name, name) for name in monitors)])

        modes = {(1280, 720), (1280, 800), (1600, 900), (1920, 1080), (1920, 1200),
                 (2560, 1440), (2560, 1600), (3840, 2160)}
        for screen in screens:
            size = screen.size() * screen.devicePixelRatio()
            modes.add((size.width(), size.height()))
        resolutions = [f"{width}x{height}" for width, height in sorted(modes)]
        window, _, fullscreen = values["resolution"].partition(";")
        self._window = self._resolution(form, self.tr("Window resolution"), window, resolutions)
        self._fullscreen = self._resolution(
            form, self.tr("Fullscreen resolution"), fullscreen or "desktop",
            ["desktop", *resolutions])

        self._add_choice(form, "display-sync", self.tr("Display sync"), [
            (self.tr("Vertical sync"), "vsync"),
            (self.tr("Variable refresh"), "variable"),
            (self.tr("Off"), "off"),
        ], aliases={"vertical sync": "vsync", "variable refresh": "variable", "1": "vsync",
                    "0": "off", "on": "vsync", "true": "vsync", "false": "off",
                    "yes": "vsync", "no": "off"})
        self._add_choice(form, "frame-cap", self.tr("Frame rate limit"),
                         [(self.tr("Off"), "Off"), *((str(fps), str(fps)) for fps in (30, 60, 90, 120, 144))])
        upscaler = self._add_choice(form, "upscaler", self.tr("Upscaler"), [
            (self.tr("Off"), "Off"), ("SGSR 2", "SGSR 2"), ("FSR 3.1", "FSR 3.1"), ("DLSS", "DLSS"),
        ])
        quality = self._add_choice(form, "upscaler-quality", self.tr("Upscaling mode"), [
            (self.tr("Native AA"), "Native AA"), (self.tr("Quality"), "Quality"),
            (self.tr("Balanced"), "Balanced"), (self.tr("Performance"), "Performance"),
            (self.tr("Ultra Performance"), "Ultra Performance"),
        ])
        aa = self._add_choice(form, "anti-aliasing", self.tr("Anti-aliasing"),
                              [(self.tr("Off"), "Off"), *((name, name) for name in ("2x", "4x", "8x", "FXAA", "SMAA", "TAA"))])
        scale_options = [(f"{scale}%", f"{scale}%") for scale in range(50, 101, 10)]
        self._add_choice(form, "ui-scale", self.tr("HUD scale"), scale_options)
        self._add_choice(form, "menu-scale", self.tr("Menu scale"), scale_options)
        self._fps_counter = QCheckBox()
        self._fps_counter.setChecked(values["fps-counter"].lower() in ("1", "true", "on", "yes"))
        form.addRow(self.tr("FPS counter"), self._fps_counter)

        def sync_upscaling():
            enabled = upscaler.currentData() != "Off"
            quality.setEnabled(enabled)
            aa.setEnabled(not enabled)

        upscaler.currentIndexChanged.connect(sync_upscaling)
        sync_upscaling()

        self._error = QLabel()
        self._error.setWordWrap(True)
        self._error.setStyleSheet(f"color:{err_text(palette)};")
        self._error.hide()
        layout.addWidget(self._error)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton(self.tr("Cancel"))
        cancel.setObjectName("FormButton")
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.clicked.connect(self._finish)
        buttons.addWidget(cancel)
        save = QPushButton(self.tr("Save"))
        save.setObjectName("PrimaryButton")
        save.setCursor(Qt.PointingHandCursor)
        save.clicked.connect(self._accept)
        buttons.addWidget(save)
        layout.addLayout(buttons)
        self._present()

    def _add_choice(self, form, key, label, entries, *, aliases=None):
        choice = QComboBox()
        for caption, value in entries:
            choice.addItem(caption, value)
        current = self._values[key]
        current = (aliases or {}).get(current.casefold(), current)
        index = next((i for i, (_, value) in enumerate(entries)
                      if value.casefold() == current.casefold()), -1)
        if index < 0:
            choice.addItem(current, current)
            index = choice.count() - 1
        choice.setCurrentIndex(index)
        no_wheel(choice)
        form.addRow(label, choice)
        self._choices[key] = choice
        return choice

    def _resolution(self, form, label, value, choices):
        editor = QComboBox()
        editor.setEditable(True)
        editor.setInsertPolicy(QComboBox.NoInsert)
        editor.addItems(choices)
        editor.setCurrentText(value)
        editor.lineEdit().setPlaceholderText(self.tr("Width x height"))
        no_wheel(editor)
        form.addRow(label, editor)
        return editor

    def _accept(self):
        window = self._window.currentText().strip().lower()
        fullscreen = self._fullscreen.currentText().strip().lower()
        size = r"[1-9][0-9]{0,4}\s*x\s*[1-9][0-9]{0,4}"
        if not re.fullmatch(size, window) or not re.fullmatch(rf"desktop|{size}", fullscreen):
            self._show_error(self.tr("Enter a resolution such as 1280x800, or choose desktop for fullscreen."))
            return
        values = {key: choice.currentData() for key, choice in self._choices.items()}
        values["resolution"] = "".join(f"{window};{fullscreen}".split())
        values["borderless"] = str(int(self._full_screen.isChecked()))
        values["fps-counter"] = str(int(self._fps_counter.isChecked()))
        try:
            self._save_values(values)
        except (OSError, RuntimeError, ValueError) as error:
            self._show_error(self.tr("Could not save NVForever settings. {0}").format(error))
            return
        self._finish()

    def _show_error(self, message):
        self._error.setText(message)
        self._error.show()
