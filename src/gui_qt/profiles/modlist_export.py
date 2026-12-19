from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)

from gui_qt.dialogs.base import OverlayBase
from gui_qt.dialogs.portal_picker import pick_save_file
from gui_qt.i18n import profile_display
from gui_qt.runtime.worker import run_in_worker
from gui_qt.widgets.wheel_guard import no_wheel
from Utils.atomic_write import write_atomic_text
from Utils.profiles.modlist_export import load_rows, render


class ModListExportOverlay(OverlayBase):
    CARD_W = 820
    CARD_H = 560
    MIN_W = 480
    MIN_H = 320
    _rows_ready = Signal(object)
    _save_ready = Signal(object)

    def __init__(self, host, modlist_path: Path, staging_dir: Path | None, *, nexus_domain=""):
        super().__init__(host)
        self._profile_name = modlist_path.parent.name
        self._rows = None
        self._text = ""
        self._saving = False
        self._rows_ready.connect(self._on_rows_ready)
        self._save_ready.connect(self._on_save_ready)

        _card, layout = self._make_card("ModListExportCard")
        title = QLabel(self.tr("Export mod list"))
        title.setStyleSheet("font-size:16px; font-weight:600;")
        layout.addWidget(title)
        profile = QLabel(self.tr("Profile: {0}").format(profile_display(self._profile_name)))
        profile.setTextFormat(Qt.PlainText)
        layout.addWidget(profile)

        options = QHBoxLayout()
        options.addWidget(QLabel(self.tr("Format")))
        self._format = QComboBox()
        self._format.addItem(self.tr("Plain text (*.txt)"), "txt")
        self._format.addItem(self.tr("Markdown (*.md)"), "md")
        self._format.addItem(self.tr("CSV (*.csv)"), "csv")
        no_wheel(self._format)
        options.addWidget(self._format)
        self._enabled_only = QCheckBox(self.tr("Enabled mods only"))
        options.addWidget(self._enabled_only)
        options.addStretch(1)
        layout.addLayout(options)

        fields = QWidget()
        field_layout = QVBoxLayout(fields)
        field_layout.setContentsMargins(0, 0, 8, 0)
        field_layout.setSpacing(4)
        self._fields = {}
        for key, label in (
            ("name", self.tr("Mod name")),
            ("priority", self.tr("Priority")),
            ("enabled", self.tr("Enabled state")),
            ("description", self.tr("Description")),
            ("author", self.tr("Author")),
            ("version", self.tr("Version")),
            ("file_size", self.tr("File size")),
            ("source", self.tr("Source")),
            ("nexus_mod_id", self.tr("Nexus mod ID")),
            ("nexus_file_id", self.tr("Nexus file ID")),
            ("modio_mod_id", self.tr("mod.io mod ID")),
            ("modio_file_id", self.tr("mod.io file ID")),
            ("thunderstore_package", self.tr("Thunderstore package")),
            ("hexium_package", self.tr("Hexium package")),
            ("source_urls", self.tr("Source URLs")),
        ):
            check = QCheckBox(label)
            self._fields[key] = check
            check.toggled.connect(self._update_preview)
            field_layout.addWidget(check)
        field_layout.addStretch()
        self._field_panel = QScrollArea()
        self._field_panel.setWidgetResizable(True)
        self._field_panel.setFrameShape(QScrollArea.NoFrame)
        self._field_panel.setWidget(fields)
        self._field_panel.setMinimumWidth(fields.sizeHint().width() + 24)

        content = QHBoxLayout()
        field_column = QVBoxLayout()
        field_column.addWidget(QLabel(self.tr("Fields")))
        field_column.addWidget(self._field_panel, 1)
        content.addLayout(field_column)
        preview_column = QVBoxLayout()
        preview_column.addWidget(QLabel(self.tr("Preview")))
        self._preview = QPlainTextEdit()
        self._preview.setReadOnly(True)
        preview_column.addWidget(self._preview, 1)
        content.addLayout(preview_column, 1)
        layout.addLayout(content, 1)

        self._status = QLabel(self.tr("Reading mod list…"))
        self._status.setTextFormat(Qt.PlainText)
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        buttons = QHBoxLayout()
        buttons.addStretch()
        close = QPushButton(self.tr("Close"))
        close.setObjectName("FormButton")
        close.clicked.connect(self._finish)
        buttons.addWidget(close)
        self._copy = QPushButton(self.tr("Copy to clipboard"))
        self._copy.setObjectName("FormButton")
        self._copy.clicked.connect(self._copy_text)
        buttons.addWidget(self._copy)
        self._save = QPushButton(self.tr("Save…"))
        self._save.setObjectName("PrimaryButton")
        self._save.clicked.connect(self._pick_path)
        buttons.addWidget(self._save)
        layout.addLayout(buttons)

        self._format.currentIndexChanged.connect(self._update_preview)
        self._enabled_only.toggled.connect(self._update_preview)
        self._sync_controls()
        self._present()
        run_in_worker(lambda: load_rows(modlist_path, staging_dir, nexus_domain=nexus_domain),
                      self._rows_ready, name="modlist-export-read")

    def _on_rows_ready(self, rows):
        if self._done:
            return
        if rows is None:
            self._status.setText(self.tr("Could not read the mod list."))
            return
        for key, check in self._fields.items():
            check.setChecked(key in {"name", "priority", "enabled", "description", "version"}
                             or any(row.get(key) for row in rows))
        self._rows = rows
        self._update_preview()

    def _sync_controls(self):
        ready = self._rows is not None and not self._saving
        self._field_panel.setEnabled(ready)
        self._format.setEnabled(ready)
        self._enabled_only.setEnabled(ready)
        self._copy.setEnabled(ready and bool(self._text))
        self._save.setEnabled(ready and bool(self._text))

    def _update_preview(self, *_args):
        if self._rows is None:
            return
        rows = [row for row in self._rows if row["enabled"] or not self._enabled_only.isChecked()]
        fields = [(key, check.text()) for key, check in self._fields.items() if check.isChecked()]
        format_key = self._format.currentData()
        self._text = render(rows, fields, format_key,
                            enabled_label=self.tr("Enabled"), disabled_label=self.tr("Disabled"))
        self._preview.setLineWrapMode(QPlainTextEdit.WidgetWidth if format_key == "txt"
                                      else QPlainTextEdit.NoWrap)
        self._preview.setPlainText(self._text)
        if not fields:
            message = self.tr("Select at least one field.")
        elif not rows:
            message = self.tr("No mods to export.")
        else:
            message = self.tr("{0} of {1} mods").format(len(rows), len(self._rows))
        self._status.setText(message)
        self._sync_controls()

    def _copy_text(self):
        QGuiApplication.clipboard().setText(self._text)
        self._status.setText(self.tr("Copied to clipboard."))

    def _pick_path(self):
        self._saving = True
        self._sync_controls()
        format_key = self._format.currentData()
        pick_save_file(self, self.tr("Export mod list"), self._on_path_picked,
                       current_name=f"{self._profile_name}_modlist.{format_key}",
                       filters=[(self._format.currentText(), [f"*.{format_key}"])])

    def _on_path_picked(self, path):
        if not path:
            self._saving = False
            self._sync_controls()
            return
        self._status.setText(self.tr("Saving mod list…"))
        text = self._text

        def save():
            try:
                write_atomic_text(Path(path), text)
            except OSError as exc:
                return exc
            return path

        run_in_worker(save, self._save_ready, name="modlist-export-save")

    def _on_save_ready(self, path):
        if self._done:
            return
        self._saving = False
        if path is None:
            self._status.setText(self.tr("Could not save the mod list."))
        elif isinstance(path, OSError):
            self._status.setText(self.tr("Could not save the mod list: {0}").format(path))
        else:
            self._status.setText(self.tr("Saved mod list to {0}").format(path))
        self._sync_controls()
