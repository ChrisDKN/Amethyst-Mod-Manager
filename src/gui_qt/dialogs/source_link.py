from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QComboBox, QCheckBox, QStyledItemDelegate,
)

from gui_qt.dialogs.base import OverlayBase
from gui_qt.dialogs.confirm import ConfirmOverlay
from gui_qt.appearance.theme import active_palette, _c
from gui_qt.runtime.worker import run_in_worker
from gui_qt.widgets.wheel_guard import no_wheel
from Utils.app_log import app_log
from Utils.mods.source_link import (
    SourceLinkError, apply_link, read_source_link, resolve_link, verify_choice,
)


class _VersionChoiceDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        # Let the popup width determine where labels are elided.
        size.setWidth(0)
        return size


class SourceLinkOverlay(OverlayBase):
    CARD_W = 520
    CLICK_OUTSIDE_CANCELS = True

    resolve_ready = Signal(object)
    apply_ready = Signal(object)
    verify_ready = Signal(object)

    def __init__(self, host: QWidget, *, game, profile, staging, mod,
                 api=None, on_done=None, origin_provider=None):
        super().__init__(host, on_done=on_done)
        self._game = game
        self._profile = Path(profile) if profile is not None else None
        self._api = api
        self._mod_dir = (Path(staging) / mod) if staging is not None else None
        self._origin_provider = origin_provider
        self._origin = origin_provider() if origin_provider is not None else None
        self._resolved = None
        self._confirm = None
        self._linking = False
        self._verified = False
        self._needs_ack = False
        self._request = 0

        self.resolve_ready.connect(self._on_resolve)
        self.apply_ready.connect(self._on_apply)
        self.verify_ready.connect(self._on_verify)

        p = active_palette()
        _card, layout = self._make_card("SourceLinkCard")

        title = QLabel(self.tr("Link mod to source"))
        title.setStyleSheet(
            f"color:{_c(p,'TEXT_MAIN')}; font-weight:600; font-size:16px;")
        layout.addWidget(title)

        url_row = QHBoxLayout()
        url_row.setSpacing(6)
        self._edit = QLineEdit()
        if self._mod_dir is not None:
            marker = read_source_link(self._mod_dir / "meta.ini")
            if marker.get("provider") != "plugin":
                self._edit.setText(marker.get("url", ""))
        self._edit.setPlaceholderText(self.tr("Source URL"))
        self._edit.setAccessibleName(self.tr("Source URL"))
        self._edit.textChanged.connect(self._on_url_changed)
        self._edit.returnPressed.connect(self._resolve)
        url_row.addWidget(self._edit, 1)
        self._resolve_btn = QPushButton(self.tr("Resolve"))
        self._resolve_btn.setObjectName("FormButton")
        self._resolve_btn.setCursor(Qt.PointingHandCursor)
        self._resolve_btn.clicked.connect(self._resolve)
        url_row.addWidget(self._resolve_btn)
        layout.addLayout(url_row)

        self._source = QLabel()
        self._source.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-size:13px;")
        self._source.setTextFormat(Qt.PlainText)
        self._source.setWordWrap(True)
        self._source.hide()
        layout.addWidget(self._source)

        self._version_row = QWidget()
        version_row = QHBoxLayout(self._version_row)
        version_row.setContentsMargins(0, 0, 0, 0)
        version_row.setSpacing(6)
        self._combo = QComboBox()
        self._combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._combo.setMinimumContentsLength(12)
        self._combo.setMaxVisibleItems(12)
        self._combo.setStyleSheet("QComboBox { combobox-popup: 0; }")
        self._combo.setItemDelegate(_VersionChoiceDelegate(self._combo))
        version_list = self._combo.view()
        version_list.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        version_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        version_list.setTextElideMode(Qt.ElideMiddle)
        no_wheel(self._combo)
        self._combo.currentIndexChanged.connect(self._on_combo_changed)
        version_label = QLabel(self.tr("Version"))
        version_label.setBuddy(self._combo)
        version_row.addWidget(version_label)
        version_row.addWidget(self._combo, 1)
        self._version_row.hide()
        layout.addWidget(self._version_row)

        self._status = QLabel()
        self._status.setStyleSheet(f"color:{_c(p,'TEXT_DIM')}; font-size:12px;")
        self._status.setTextFormat(Qt.PlainText)
        self._status.setWordWrap(True)
        self._status.hide()
        layout.addWidget(self._status)

        self._anyway = QCheckBox(self.tr("Link anyway"))
        self._anyway.hide()
        self._anyway.toggled.connect(self._sync_controls)
        layout.addWidget(self._anyway)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self._cancel = QPushButton(self.tr("Cancel"))
        self._cancel.setObjectName("FormButton")
        self._cancel.setCursor(Qt.PointingHandCursor)
        self._cancel.clicked.connect(lambda: self._finish(None))
        buttons.addWidget(self._cancel)
        self._link_btn = QPushButton(self.tr("Link"))
        self._link_btn.setObjectName("PrimaryButton")
        self._link_btn.setCursor(Qt.PointingHandCursor)
        self._link_btn.clicked.connect(lambda: self._apply())
        buttons.addWidget(self._link_btn)
        layout.addLayout(buttons)

        self._sync_controls()
        self._present()
        self._edit.setFocus()

    @classmethod
    def show_over(cls, host, *, game, profile, staging, mod, api=None,
                  on_done=None, origin_provider=None):
        return cls(host.window(), game=game, profile=profile, staging=staging,
                   mod=mod, api=api, on_done=on_done,
                   origin_provider=origin_provider)

    def _reposition(self):
        self.setGeometry(self._host.rect())
        width = max(self.MIN_W, min(self._card_w, self._host.width() - 40))
        layout = self._card.layout()
        layout.invalidate()
        height = (layout.heightForWidth(width) if layout.hasHeightForWidth()
                  else layout.sizeHint().height())
        self._card.setFixedSize(width, height)
        self._card.move((self.width() - width) // 2, (self.height() - height) // 2)

    def keyPressEvent(self, event):
        if self._confirm is not None:
            self._confirm.keyPressEvent(event)
        elif not self._linking:
            super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if self._confirm is None and not self._linking:
            super().mousePressEvent(event)

    def _set_status(self, text):
        self._status.setText(text)
        self._status.setVisible(bool(text))
        self._reposition()

    def _sync_controls(self, *_args):
        busy = self._linking or self._confirm is not None
        self._edit.setEnabled(not busy)
        self._resolve_btn.setEnabled(not busy and bool(self._edit.text().strip()))
        self._combo.setEnabled(not busy)
        self._cancel.setEnabled(not busy)
        self._anyway.setEnabled(not busy)
        self._link_btn.setEnabled(
            not busy and self._resolved is not None and self._verified
            and (not self._needs_ack or self._anyway.isChecked()))

    def _reset_preview(self):
        self._request += 1
        self._resolved = None
        self._verified = False
        self._needs_ack = False
        self._source.hide()
        self._version_row.hide()
        self._anyway.hide()
        self._anyway.setChecked(False)
        self._sync_controls()

    def _on_url_changed(self):
        self._reset_preview()
        self._set_status("")

    def _stale(self):
        if self._origin_provider is not None and self._origin_provider() != self._origin:
            self._reset_preview()
            self._set_status(self.tr("Game or profile changed. Start linking again."))
            return True
        return False

    def _resolve(self):
        if self._linking or self._confirm is not None or self._stale():
            return
        url = self._edit.text().strip()
        if not url or self._mod_dir is None:
            return
        self._reset_preview()
        request = self._request
        self._set_status(self.tr("Resolving…"))

        def work():
            try:
                result = resolve_link(url, self._game, self._mod_dir, api=self._api)
            except Exception as exc:
                result = exc
            return request, result

        run_in_worker(work, self.resolve_ready, name="source-link-resolve")

    def _on_resolve(self, payload):
        request, result = payload
        if request != self._request or self._stale():
            return
        if isinstance(result, Exception):
            self._set_status(getattr(result, "message", None) or str(result))
            return

        self._resolved = result
        candidate = result.candidate
        prefix = f"{candidate.name} " if candidate.provider == "nexus" and candidate.name else ""
        self._combo.blockSignals(True)
        self._combo.clear()
        for choice in result.versions:
            label = choice.label
            if prefix and label[:len(prefix)].casefold() == prefix.casefold():
                label = label[len(prefix):].lstrip(" -–—:") or label
                if choice.version and label == f"({choice.version})":
                    label = choice.version
            self._combo.addItem(label, choice.id)
            self._combo.setItemData(self._combo.count() - 1, choice.label, Qt.ToolTipRole)
        selected = next((i for i, choice in enumerate(result.versions)
                         if choice.recommended), 0)
        self._combo.setCurrentIndex(selected)
        self._combo.blockSignals(False)
        self._combo.setToolTip(self._combo.currentData(Qt.ToolTipRole) or "")
        self._version_row.setVisible(len(result.versions) > 1)

        providers = {"nexus": self.tr("Nexus Mods"), "thunderstore": "Thunderstore",
                     "hexium": "Hexium", "modio": "mod.io",
                     "workshop": self.tr("Steam Workshop"), "plugin": self.tr("Manager plugin")}
        parts = [candidate.name, providers.get(candidate.provider, candidate.provider)]
        if len(result.versions) == 1:
            parts.append(result.versions[0].version)
        self._source.setText(" · ".join(part for part in parts if part))
        self._source.show()
        self._show_verification(result.verification, result.local_version, result.warning)

    def _on_combo_changed(self):
        self._combo.setToolTip(self._combo.currentData(Qt.ToolTipRole) or "")
        resolved = self._resolved
        if resolved is None or self._linking or self._confirm is not None:
            return
        choice_id = self._combo.currentData()
        if not choice_id:
            return
        self._request += 1
        request = self._request
        self._verified = False
        self._anyway.hide()
        self._anyway.setChecked(False)
        self._sync_controls()
        self._set_status(self.tr("Checking the selected version…"))

        def work():
            try:
                result = verify_choice(
                    self._game, self._mod_dir, resolved, choice_id, api=self._api)
            except Exception as exc:
                result = exc
            return request, result

        run_in_worker(work, self.verify_ready, name="source-link-verify")

    def _on_verify(self, payload):
        request, result = payload
        if request != self._request or self._stale():
            return
        if isinstance(result, Exception):
            self._set_status(getattr(result, "message", None) or str(result))
            return
        self._show_verification(*result)

    def _show_verification(self, verification, local_version, warning=""):
        self._needs_ack = verification == "mismatch" or (
            verification == "none" and bool(local_version))
        self._anyway.setChecked(False)
        self._anyway.setVisible(self._needs_ack)
        if verification == "mismatch":
            message = self.tr("The original archive matches a different Nexus file.")
        elif self._needs_ack:
            message = self.tr("Could not verify the installed version ({0}).").format(local_version)
        elif verification == "archive-hash":
            message = self.tr("Verified against the original archive.")
        elif verification in ("metadata", "manifest"):
            message = self.tr("Matches the installed version.")
        else:
            message = self.tr("Installed version could not be verified.")
        self._set_status(warning or message)
        self._verified = True
        self._sync_controls()

    def _apply(self, confirm_replace=False):
        if self._stale() or not self._link_btn.isEnabled() or self._profile is None:
            return
        resolved = self._resolved
        choice_id = self._combo.currentData()
        confirm_mismatch = self._needs_ack and self._anyway.isChecked()
        self._linking = True
        self._sync_controls()
        self._set_status(self.tr("Linking…"))

        def work():
            try:
                return apply_link(
                    self._game, self._profile, self._mod_dir, resolved,
                    choice_id, api=self._api, confirm_replace=confirm_replace,
                    confirm_mismatch=confirm_mismatch, log=app_log)
            except Exception as exc:
                return exc

        run_in_worker(work, self.apply_ready, name="source-link-apply")

    def _on_apply(self, result):
        self._linking = False
        if self._stale():
            return
        if isinstance(result, SourceLinkError):
            if result.code == "source_conflict":
                def decided(yes):
                    self._confirm = None
                    self._sync_controls()
                    if yes:
                        self._apply(confirm_replace=True)
                    else:
                        self._set_status(self.tr("Link cancelled."))

                self._confirm = ConfirmOverlay.show_over(
                    self, self.tr("Replace existing source?"), result.message,
                    decided, confirm_label=self.tr("Replace"), danger=False)
                self._confirm.setFocusPolicy(Qt.StrongFocus)
                self._confirm.setFocus()
                self._sync_controls()
                return
            if result.code == "source_link_mismatch":
                self._show_verification("mismatch", "")
                return
            if result.code == "stale_source_link":
                self._reset_preview()
        if isinstance(result, Exception):
            self._set_status(getattr(result, "message", None) or str(result))
            self._sync_controls()
            return
        self._finish(result)
