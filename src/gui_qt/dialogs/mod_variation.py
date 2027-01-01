from __future__ import annotations

import threading

from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QLabel, QVBoxLayout, QTextBrowser,
)


def choose_variation(app, parent, *, title, prompt, options, default_index=0,
                     details=None, **_kwargs):
    def show():
        dialog = QDialog(parent)
        dialog.setWindowTitle(title)
        dialog.resize(520, 460)
        layout = QVBoxLayout(dialog)
        label = QLabel(prompt)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        layout.addWidget(label)
        combo = QComboBox()
        combo.addItems(options)
        combo.setCurrentIndex(default_index)
        layout.addWidget(combo)
        preview = QLabel()
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(preview)
        description = QTextBrowser()
        layout.addWidget(description, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        def update():
            info = (details or {}).get(combo.currentText(), {})
            description.setPlainText(info.get("description", ""))
            image = QPixmap(info.get("image", ""))
            preview.setVisible(not image.isNull())
            if not image.isNull():
                preview.setPixmap(image.scaled(480, 260, Qt.AspectRatioMode.KeepAspectRatio,
                                               Qt.TransformationMode.SmoothTransformation))
        combo.currentIndexChanged.connect(update)
        update()
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return combo.currentText()
        return None

    if QThread.currentThread() == app.thread():
        return show()
    result = [None]
    done = threading.Event()

    def dispatch():
        try:
            result[0] = show()
        finally:
            done.set()

    QTimer.singleShot(0, app, dispatch)
    done.wait()
    return result[0]
