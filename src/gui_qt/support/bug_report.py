from __future__ import annotations

import threading
from uuid import uuid4

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)

from Utils.diagnostics.crash_reports import submit_bug_report
from Utils.processes.watch import redact_text
from gui_qt.appearance.theme import active_palette, _c
from gui_qt.dialogs.base import OverlayBase
from gui_qt.runtime.safe_emit import safe_emit
from gui_qt.support.log_upload import read_log_tail

_MAX_LOG_BYTES = 1024 * 1024
_MAX_REPORT_CHARS = 4000


def _log_attachment(path, records) -> bytes:
    text = ""
    if path is not None:
        try:
            text = read_log_tail(path, _MAX_LOG_BYTES)
        except OSError:
            pass
    if not text:
        text = "\n".join(f"[{timestamp}]  {line}" for line, _severity, timestamp in records)
    data = redact_text(text).encode("utf-8", "replace")
    if len(data) <= _MAX_LOG_BYTES:
        return data
    note = b"[Earlier log content omitted]\n"
    tail = data[-(_MAX_LOG_BYTES - len(note)):]
    return note + tail.decode("utf-8", "ignore").encode("utf-8")


class BugReportOverlay(OverlayBase):
    CARD_W = 550
    CARD_H = 520
    MIN_H = 320
    _submitted = Signal(str, bool)

    def __init__(self, host: QWidget, session_log, on_done=None):
        super().__init__(host, on_done=on_done)
        self._session_log = session_log
        self._sending = False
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

        self._include_log = QCheckBox(self.tr("Include current session log"))
        self._include_log.setChecked(True)
        layout.addWidget(self._include_log)

        self._status = QLabel(self.tr("Sends to Sentry. Large logs are limited to the most recent 1 MiB."))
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
        message = redact_text("\n\n".join(sections))
        if len(message) > _MAX_REPORT_CHARS:
            self._status.setText(self.tr("Keep the report under {0} characters.").format(_MAX_REPORT_CHARS))
            return

        include_log = self._include_log.isChecked()
        path, records = self._session_log() if include_log else (None, ())
        attempt = message, include_log
        if attempt != self._last_attempt:
            self._last_attempt = attempt
            self._report_id = uuid4().hex
        report_id = self._report_id
        self._sending = True
        self._set_inputs_enabled(False)
        self._status.setText(self.tr("Sending report…"))

        def send():
            try:
                submit_bug_report(report_id, message, _log_attachment(path, records))
            except Exception:
                safe_emit(self._submitted, report_id, False)
            else:
                safe_emit(self._submitted, report_id, True)

        threading.Thread(target=send, name="bug-report", daemon=True).start()

    def _set_inputs_enabled(self, enabled):
        for widget in (self._summary, self._description, self._steps, self._expected,
                       self._include_log, self._cancel, self._send):
            widget.setEnabled(enabled)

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
