from __future__ import annotations

import threading
from uuid import uuid4

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)

from Utils.diagnostics.crash_reports import recent_reports, submit_bug_report
from Utils.diagnostics.report_logs import format_report_log, redact_report_text, warning_lines
from gui_qt.appearance.theme import active_palette, _c
from gui_qt.dialogs.base import OverlayBase
from gui_qt.runtime.safe_emit import safe_emit

_MAX_REPORT_CHARS = 4000


def _log_attachment(records) -> bytes:
    return format_report_log(
        f"[{timestamp}] {line}"
        for message, severity, timestamp in records if severity in ("warning", "error")
        for line in warning_lines(message)
    )


class BugReportOverlay(OverlayBase):
    CARD_W = 550
    CARD_H = 520
    MIN_H = 320
    _submitted = Signal(str, bool)

    def __init__(self, host: QWidget, log_records, on_done=None):
        super().__init__(host, on_done=on_done)
        self._log_records = log_records
        self._sending = False
        self._attachment = None
        self._last_attempt = None
        self._report_id = ""
        _card, layout = self._make_card("BugReportCard")

        palette = active_palette()
        title = QLabel(self.tr("Report Bug"))
        title.setStyleSheet(f"color:{_c(palette, 'TEXT_MAIN')}; font-weight:600; font-size:16px;")
        layout.addWidget(title)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        layout.addWidget(scroll, 1)
        body = QWidget()
        scroll.setWidget(body)
        form = QVBoxLayout(body)
        form.setContentsMargins(0, 0, 4, 0)
        form.setSpacing(6)

        self._summary = QLineEdit()
        self._summary.setMaxLength(150)
        self._description = QPlainTextEdit()
        self._steps = QPlainTextEdit()
        self._expected = QPlainTextEdit()
        for label_text, editor in (
            (self.tr("Summary"), self._summary),
            (self.tr("What happened?"), self._description),
            (self.tr("Steps to reproduce (optional)"), self._steps),
            (self.tr("Expected result (optional)"), self._expected),
        ):
            label = QLabel(label_text)
            label.setBuddy(editor)
            form.addWidget(label)
            multiline = isinstance(editor, QPlainTextEdit)
            if multiline:
                editor.setMinimumHeight(54)
                editor.setTabChangesFocus(True)
            form.addWidget(editor, int(multiline))

        self._related = QComboBox()
        self._related.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._related.setMinimumContentsLength(18)
        self._related.addItem(self.tr("Do not link an automatic report"), "")
        for event_id, title in recent_reports():
            self._related.addItem(f"{title} ({event_id[:8]})", event_id)
        if self._related.count() > 1:
            label = QLabel(self.tr("Link to a recent error (optional)"))
            label.setBuddy(self._related)
            form.addWidget(label)
            form.addWidget(self._related)
        self._include_log = QCheckBox(self.tr("Include system information and recent warnings and errors"))
        self._include_log.toggled.connect(self._toggle_attachment)
        layout.addWidget(self._include_log)
        self._preview_button = QPushButton(self.tr("Preview attachment"))
        self._preview_button.setObjectName("FormButton")
        self._preview_button.setCheckable(True)
        self._preview_button.setEnabled(False)
        self._preview_button.toggled.connect(self._toggle_preview)
        layout.addWidget(self._preview_button, alignment=Qt.AlignLeft)
        self._preview = QPlainTextEdit()
        self._preview.setAccessibleName(self.tr("Diagnostic log attachment"))
        self._preview.setReadOnly(True)
        self._preview.setTabChangesFocus(True)
        self._preview.setFixedHeight(100)
        self._preview.hide()
        layout.addWidget(self._preview)

        self._status = QLabel(self.tr("Sends to Sentry, which receives your IP address. (Not visible to the developer)"))
        self._status.setStyleSheet(f"color:{_c(palette, 'TEXT_DIM')};")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self._cancel = QPushButton(self.tr("Cancel"))
        self._cancel.setObjectName("FormButton")
        self._cancel.clicked.connect(lambda: self._finish())
        buttons.addWidget(self._cancel)
        self._send = QPushButton(self.tr("Send report"))
        self._send.setObjectName("PrimaryButton")
        self._send.clicked.connect(self._submit)
        buttons.addWidget(self._send)
        layout.addLayout(buttons)

        self._submitted.connect(self._on_submitted)
        self._present()
        self._summary.setFocus()

    def _toggle_attachment(self, enabled: bool):
        self._preview_button.setEnabled(enabled)
        if not enabled:
            self._preview_button.setChecked(False)
            self._preview.clear()
            self._attachment = None

    def _toggle_preview(self, visible: bool):
        if visible:
            attachment = self._get_attachment()
            if attachment is None:
                self._preview_button.setChecked(False)
                return
            self._preview.setPlainText(attachment.decode("utf-8"))
        self._preview.setVisible(visible)
        self._preview_button.setText(self.tr("Hide attachment") if visible else
                                     self.tr("Preview attachment"))

    def _get_attachment(self) -> bytes | None:
        if self._attachment is None:
            try:
                self._attachment = _log_attachment(self._log_records())
            except Exception:
                self._status.setText(self.tr("Could not prepare the diagnostic log."))
        return self._attachment

    def _submit(self):
        if self._sending:
            return
        summary = self._summary.text().strip()
        description = self._description.toPlainText().strip()
        if not summary or not description:
            self._status.setText(self.tr("Enter a summary and describe what happened."))
            (self._summary if not summary else self._description).setFocus()
            return

        sections = [summary, description]
        for label, editor in (("Steps to reproduce", self._steps), ("Expected result", self._expected)):
            text = editor.toPlainText().strip()
            if text:
                sections.append(f"{label}\n{text}")
        message = redact_report_text("\n\n".join(sections))
        if len(message) > _MAX_REPORT_CHARS:
            self._status.setText(self.tr("Keep the report under {0} characters.").format(_MAX_REPORT_CHARS))
            return

        log = self._get_attachment() if self._include_log.isChecked() else b""
        if log is None:
            return
        related = self._related.currentData() or ""
        attempt = message, log, related
        if attempt != self._last_attempt:
            self._last_attempt = attempt
            self._report_id = uuid4().hex
        report_id = self._report_id
        self._sending = True
        self._set_inputs_enabled(False)
        self._status.setText(self.tr("Sending report…"))

        def send():
            try:
                submit_bug_report(report_id, message, log, associated_event_id=related)
            except Exception:
                safe_emit(self._submitted, report_id, False)
            else:
                safe_emit(self._submitted, report_id, True)

        threading.Thread(target=send, name="bug-report", daemon=True).start()

    def _set_inputs_enabled(self, enabled):
        for widget in (self._summary, self._description, self._steps, self._expected,
                       self._related, self._include_log, self._cancel, self._send):
            widget.setEnabled(enabled)
        self._preview_button.setEnabled(enabled and self._include_log.isChecked())

    def _on_submitted(self, report_id: str, success: bool):
        self._sending = False
        if success:
            self._finish(report_id)
        else:
            self._set_inputs_enabled(True)
            self._status.setText(self.tr("Could not send the report. Your text is still here. Try again."))

    def _finish(self, result=None):
        if not self._sending:
            super()._finish(result)
