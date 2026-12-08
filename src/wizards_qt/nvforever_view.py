from __future__ import annotations

import copy
import threading

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QCheckBox, QComboBox

from gui_qt.appearance.theme import err_text, ok_text
from gui_qt.runtime.safe_emit import safe_emit
from Utils.bethesda import nvforever
from Utils.operations import OperationCancelled
from wizards_qt._view_base import WizardViewBase


class NVForeverView(WizardViewBase):
    _completed = Signal(object, str)
    _status_changed = Signal(str)

    def __init__(self, game, log_fn=None, on_close=None, ctx=None):
        super().__init__(copy.copy(game), log_fn, on_close, ctx,
                         title=self.tr("Install or Update NVForever"))
        self._releases = []
        self._installed = nvforever.installed_version(self._game)
        self._busy = False
        self._supported = nvforever.supports_game(game)
        self._completed.connect(self._guard(self._on_completed))
        self._status_changed.connect(self._guard(lambda text: self._set_status(self._status, text)))

        page, layout = self._step_page(self.tr("NVForever engine"))
        self._make_note(layout, self.tr(
            "Run New Vegas natively with your active Amethyst mod list and separate saves for each profile. "
            "NVForever provides some script-extender functions internally. Mods that depend on Windows NVSE DLLs may be incompatible."))
        self._version = self._make_status(layout)
        self._stable = QCheckBox(self.tr("Stable releases only"))
        self._stable.toggled.connect(self._populate_releases)
        layout.addWidget(self._stable, 0, Qt.AlignHCenter)
        self._picker = QComboBox()
        self._picker.currentIndexChanged.connect(self._update_buttons)
        layout.addWidget(self._picker, 0, Qt.AlignHCenter)
        self._install = self._green_btn(self.tr("Install"))
        self._install.clicked.connect(self._on_download)
        layout.addWidget(self._install, 0, Qt.AlignHCenter)
        self._browse = self._accent_btn(self.tr("Choose archive…"))
        self._browse.clicked.connect(self._choose_archive)
        layout.addWidget(self._browse, 0, Qt.AlignHCenter)
        self._refresh = self._accent_btn(self.tr("Check for releases"))
        self._refresh.clicked.connect(self._check_releases)
        layout.addWidget(self._refresh, 0, Qt.AlignHCenter)
        self._status = self._make_status(layout)
        self._cancel = self._accent_btn(self.tr("Cancel"))
        self._cancel.clicked.connect(self._cancel_work)
        layout.addWidget(self._cancel, 0, Qt.AlignHCenter)
        layout.addStretch(1)
        self._stack.addWidget(page)
        self._populate_releases()
        if self._supported:
            self._check_releases()
        else:
            self._set_status(self._status, self.tr("NVForever requires a Linux x86-64 host."), err_text())

    def _populate_releases(self):
        self._version.setText(self.tr("Installed version: {0}").format(self._installed)
                              if self._installed else self.tr("NVForever is not installed."))
        self._picker.blockSignals(True)
        self._picker.clear()
        for release in self._releases:
            if not self._stable.isChecked() or not release.prerelease:
                channel = self.tr("Prerelease") if release.prerelease else self.tr("Stable")
                self._picker.addItem(self.tr("{0} ({1})").format(release.tag, channel), release)
        if not self._picker.count():
            self._picker.addItem(self.tr("No compatible releases"))
        self._picker.blockSignals(False)
        self._update_buttons()

    def _update_buttons(self):
        enabled = self._supported and not self._busy
        release = self._picker.currentData()
        available = (release is not None and (not self._installed
                     or nvforever.release_key(release.tag) > nvforever.release_key(self._installed)))
        self._install.setText(self.tr("Update") if self._installed else self.tr("Install"))
        self._install.setEnabled(enabled and available)
        self._picker.setEnabled(enabled and release is not None)
        self._stable.setEnabled(enabled)
        self._refresh.setEnabled(enabled)
        self._browse.setEnabled(enabled)
        self._cancel.setVisible(self._busy)

    def _start(self, status, task, *, installing=False):
        if self._busy:
            return
        self._busy = True
        self._auto_fetch_cancel = cancel = threading.Event()
        self._set_status(self._status, status)
        self._cancel.setEnabled(True)
        self._lock_close(installing)
        self._update_buttons()

        def checkpoint():
            if cancel.is_set():
                raise OperationCancelled("NVForever operation cancelled.")

        def worker():
            try:
                result = task(cancel, checkpoint)
            except Exception as exc:
                if cancel.is_set():
                    safe_emit(self._completed, None, "")
                else:
                    self._log(f"NVForever: {exc}")
                    safe_emit(self._completed, None, str(exc))
            else:
                safe_emit(self._completed, result, "")

        threading.Thread(target=worker, daemon=True, name="nvforever-wizard").start()

    def _cancel_work(self):
        self._auto_fetch_cancel.set()
        self._cancel.setEnabled(False)
        self._set_status(self._status, self.tr("Cancelling…"))

    def tab_closing(self):
        self._closing = True
        self._auto_fetch_cancel.set()

    def _on_completed(self, result, error):
        self._busy = False
        self._lock_close(False)
        if error:
            self._set_status(self._status, error, err_text())
        elif result is None:
            self._set_status(self._status, self.tr("Cancelled."))
        elif isinstance(result, str):
            self._installed = result
            self._set_status(self._status, self.tr("NVForever {0} is ready to play.").format(result), ok_text())
        else:
            self._releases = result
            self._set_status(self._status, "" if result else self.tr("GitHub has no compatible Linux releases."))
        self._populate_releases()

    def _check_releases(self):
        self._start(self.tr("Checking GitHub for NVForever releases…"),
                    lambda _cancel, checkpoint: nvforever.fetch_releases(checkpoint=checkpoint))

    def _choose_archive(self):
        from Utils.ui.portal import pick_file

        pick_file(self.tr("Choose an NVForever Linux archive"),
                  lambda path: safe_emit(self._picked_sig, path),
                  filters=[(self.tr("Linux release archives"), ["*.tar.gz", "*.tgz"])])

    def _on_picked(self, path):
        if path:
            self._start(self.tr("Installing NVForever…"), lambda cancel, checkpoint:
                        nvforever.install_archive(self._game, path, log_fn=self._log,
                                                 checkpoint=checkpoint, cancel=cancel),
                        installing=True)

    def _on_download(self):
        release = self._picker.currentData()
        if release is None:
            return

        def install(cancel, checkpoint):
            percent = -1

            def progress(value):
                nonlocal percent
                if value != percent:
                    percent = value
                    safe_emit(self._status_changed, self.tr("Downloading {0}… {1}%").format(release.tag, value))

            return nvforever.install_release(
                self._game, release, log_fn=self._log, checkpoint=checkpoint, cancel=cancel,
                progress=progress,
                installing=lambda: safe_emit(self._status_changed, self.tr("Installing NVForever…")))

        self._start(self.tr("Downloading {0}…").format(release.tag), install, installing=True)
