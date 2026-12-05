"""RE Engine PAK load-method wizard.

Mods shipped as ``.pak`` archives load one of two ways (see
``Utils.re_engine.pak_mods``):

* Native patch - the ``.pak`` sits at the mod root and deploys as
  ``re_chunk_000.pak.patch_NNN.pak``.
* REFramework - the ``.pak`` sits in the mod's ``pak_mods/`` folder and deploys
  to the game's ``pak_mods/`` for REFramework to inject.

Not every PAK mod works through REFramework, so this view lets the user move a
mod's PAKs between the two layouts in staging.  Changes apply on next deploy.
Mods whose ``.pak`` files sit in sub-folders the game never reads are listed
as misplaced, and picking a load method for them moves the files into place.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QHeaderView, QLabel, QPlainTextEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from gui_qt.appearance.theme import active_palette, _c, close_button, err_text
from gui_qt.runtime.safe_emit import safe_emit
from Utils.diagnostics.privacy import redact_paths
from Utils.re_engine import pak_mods, pak_names

if TYPE_CHECKING:
    from Games.base_game import BaseGame


class RePakMethodView(QWidget):
    """Switch staged mods between native-patch and REFramework PAK loading."""

    # Download worker thread -> UI thread.
    _dl_log = Signal(str)
    _dl_done = Signal(str)

    def __init__(self, game: "BaseGame", log_fn=None, on_close=None, ctx=None):
        super().__init__()
        self._game = game
        self._ctx = ctx
        self._log_fn = log_fn or (lambda _m: None)
        self._on_close_cb = on_close or (lambda: None)
        self._staging: Path | None = None
        try:
            self._staging = Path(game.get_effective_mod_staging_path())
        except Exception:  # noqa: BLE001 - shown as an error label below
            self._staging = None
        self._combos: dict[str, QComboBox] = {}
        self._initial: dict[str, str] = {}

        # On-demand file-name list download (empty URL -> no button at all).
        self._dl_url = getattr(game, "pak_names_list_url", "") or ""
        self._dl_running = False
        self._dl_btn: QPushButton | None = None
        self._dl_log.connect(self._log)
        self._dl_done.connect(self._dl_finish)

        self.setObjectName("RePakMethodView")
        self._build()

    # ---- layout -----------------------------------------------------------
    def _build(self):
        p = active_palette()
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        bar = QWidget(); bar.setObjectName("HeaderBar")
        hb = QHBoxLayout(bar); hb.setContentsMargins(12, 8, 8, 8); hb.setSpacing(8)
        title = QLabel(self.tr("PAK load method - {0}").format(self._game.name))
        title.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-weight:600;")
        hb.addWidget(title)
        hb.addStretch(1)
        close = close_button(self.tr("✕ Close"), pal=p)
        close.clicked.connect(self._on_close)
        hb.addWidget(close)
        v.addWidget(bar)

        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(16, 12, 16, 12)
        bl.setSpacing(8)
        v.addWidget(body, 1)

        if self._staging is None or not self._staging.is_dir():
            err = QLabel(self.tr("The mod staging folder is not available."))
            err.setStyleSheet(f"color:{err_text()};")
            bl.addWidget(err)
            bl.addStretch(1)
            return

        info = QLabel(self.tr(
            "Native patch: the .pak is renamed to re_chunk_000.pak.patch_NNN.pak "
            "and loaded by the game itself.\n"
            "REFramework: the .pak goes to the game's pak_mods folder and is "
            "injected by REFramework.\n"
            "If a mod does nothing under one method, try the other. Changes "
            "apply on the next deploy."))
        info.setWordWrap(True)
        info.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')};")
        bl.addWidget(info)

        rows = self._scan()
        if not rows:
            # The download button below still applies: conflict names
            # matter as soon as a PAK mod is installed.
            empty = QLabel(self.tr("No installed mod contains .pak files."))
            empty.setStyleSheet(f"color:{_c(p,'TEXT_DIM')};")
            bl.addWidget(empty)
            bl.addStretch(1)
        else:
            table = QTableWidget(len(rows), 3)
            table.setHorizontalHeaderLabels(
                [self.tr("Mod"), self.tr("PAK files"), self.tr("Load method")])
            table.verticalHeader().setVisible(False)
            table.setEditTriggers(QTableWidget.NoEditTriggers)
            table.setSelectionMode(QTableWidget.NoSelection)
            header = table.horizontalHeader()
            header.setSectionResizeMode(0, QHeaderView.Stretch)
            header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
            header.setSectionResizeMode(2, QHeaderView.ResizeToContents)

            labels = {
                pak_mods.METHOD_PATCH: self.tr("Native patch"),
                pak_mods.METHOD_PAK_MODS: self.tr("REFramework (pak_mods)"),
                "mixed": self.tr("Mixed"),
                "misplaced": self.tr("Misplaced - not loaded"),
            }
            for row, (name, method, count, bundle, fixed) in enumerate(rows):
                name_item = QTableWidgetItem(name)
                if method == "misplaced" and not bundle:
                    name_item.setToolTip(self.tr(
                        "The .pak files are inside a sub-folder the game never "
                        "reads. Pick a load method to move them."))
                table.setItem(row, 0, name_item)
                count_item = QTableWidgetItem(str(count))
                count_item.setTextAlignment(Qt.AlignCenter)
                table.setItem(row, 1, count_item)
                if bundle:
                    item = QTableWidgetItem(
                        self.tr("{0} (bundle - fixed)").format(labels[method]))
                    item.setToolTip(self.tr(
                        "Bundle mods are rebuilt from their selected options, so "
                        "their PAK layout is decided by the bundle itself."))
                    table.setItem(row, 2, item)
                    continue
                if fixed:
                    # A runtime plugin rewrites these PAKs under a fixed name;
                    # there is no combo, so _apply never changes them.
                    item = QTableWidgetItem(self.tr("REFramework (fixed name)"))
                    item.setToolTip(self.tr(
                        "A runtime plugin rewrites this PAK under a fixed name, "
                        "so its load method cannot be changed."))
                    table.setItem(row, 2, item)
                    continue
                combo = QComboBox()
                combo.addItem(labels[pak_mods.METHOD_PATCH], pak_mods.METHOD_PATCH)
                combo.addItem(labels[pak_mods.METHOD_PAK_MODS],
                              pak_mods.METHOD_PAK_MODS)
                if method == "mixed":
                    combo.insertItem(0, labels["mixed"], "mixed")
                elif method == "misplaced":
                    combo.insertItem(0, labels["misplaced"], "misplaced")
                combo.setCurrentIndex(combo.findData(method))
                table.setCellWidget(row, 2, combo)
                self._combos[name] = combo
                self._initial[name] = method
            bl.addWidget(table, 1)

        apply_row = QHBoxLayout()
        if rows:
            self._apply_btn = QPushButton(self.tr("Apply"))
            self._apply_btn.setCursor(Qt.PointingHandCursor)
            self._apply_btn.clicked.connect(self._apply)
            apply_row.addWidget(self._apply_btn)
        if self._dl_url:
            self._dl_btn = QPushButton(self._dl_label())
            self._dl_btn.setCursor(Qt.PointingHandCursor)
            self._dl_btn.setToolTip(self.tr(
                "Downloads the list of known game file names from {0} so PAK "
                "conflicts show real file names.").format(self._dl_url))
            self._dl_btn.clicked.connect(self._download)
            apply_row.addWidget(self._dl_btn)
        apply_row.addStretch(1)
        bl.addLayout(apply_row)

        self._log_text = QPlainTextEdit()
        self._log_text.setReadOnly(True)
        self._log_text.setMaximumHeight(140)
        self._log_text.setStyleSheet(
            f"QPlainTextEdit{{background:{_c(p,'BG_PANEL')};"
            f" color:{_c(p,'TEXT_MAIN')}; border:none;"
            " font-family:monospace;}")
        bl.addWidget(self._log_text)

    def _on_close(self):
        self._on_close_cb()

    # ---- data -------------------------------------------------------------
    def _scan(self) -> list[tuple[str, str, int, bool, bool]]:
        rows = []
        try:
            mods = sorted((d for d in self._staging.iterdir() if d.is_dir()),
                          key=lambda d: d.name.casefold())
        except OSError:
            return rows
        for mod_dir in mods:
            misplaced = pak_mods.misplaced_paks(mod_dir)
            paks = pak_mods.mod_paks(mod_dir)
            count = len(misplaced) + sum(len(v) for v in paks.values())
            if count == 0:
                continue
            method = pak_mods.mod_pak_method(mod_dir)
            if misplaced:
                method = "misplaced"
            fixed = any(pak_mods.is_fixed_pak(p.name)
                        for paths in paks.values() for p in paths)
            rows.append((mod_dir.name, method, count,
                         pak_mods.is_bundle_mod(mod_dir), fixed))
        return rows

    def _log(self, msg: str):
        self._log_fn(msg)
        self._log_text.appendPlainText(redact_paths(msg))

    def _apply(self):
        changed: list[str] = []
        for name, combo in self._combos.items():
            target = combo.currentData()
            if target == self._initial.get(name) \
                    or target in ("mixed", "misplaced"):
                continue
            mod_dir = self._staging / name
            was_misplaced = self._initial.get(name) == "misplaced"
            try:
                if was_misplaced:
                    pak_mods.normalize_mod_paks(mod_dir, name,
                                                log_fn=self._log)
                moved = pak_mods.set_mod_pak_method(mod_dir, target)
            except (OSError, ValueError) as exc:
                self._log(self.tr("{0}: failed - {1}").format(name, exc))
                continue
            self._initial[name] = target
            for tag in ("mixed", "misplaced"):
                index = combo.findData(tag)
                if index >= 0:
                    combo.removeItem(index)
            changed.append(name)
            if was_misplaced:
                count = len(pak_mods.mod_paks(mod_dir)[target])
                self._log(self.tr(
                    "{0}: fixed layout, {1} file(s) now use {2}.").format(
                        name, count, combo.currentText()))
            else:
                self._log(self.tr("{0}: moved {1} file(s) to {2}.").format(
                    name, moved, combo.currentText()))
        if not changed:
            self._log(self.tr("Nothing to change."))
            return
        refresh = getattr(self._ctx, "refresh_mods", None)
        if callable(refresh):
            refresh(changed)
        elif callable(getattr(self._ctx, "refresh_modlist", None)):
            self._ctx.refresh_modlist()
        self._log(self.tr("Done. Deploy again to apply the new load order."))

    # ---- file name list download ------------------------------------------
    def _dl_label(self) -> str:
        try:
            have_list = pak_names.list_path(self._game.game_id).is_file()
        except Exception:  # noqa: BLE001 - the label just falls back
            have_list = False
        return self.tr("Update file names") if have_list \
            else self.tr("Download file names")

    def _download_worker(self) -> str:
        """Runs off the UI thread: no widget access, only the signals."""
        try:
            n = pak_names.download_list(
                self._dl_url, pak_names.list_path(self._game.game_id),
                log_fn=lambda m: safe_emit(self._dl_log, m))
            return self.tr("Downloaded {0} file names. Conflict names "
                           "update on the next refresh.").format(n)
        except Exception as e:  # noqa: BLE001 - surface, don't kill the tab
            return self.tr("Download failed: {0}").format(e)

    def _download(self, *_args):
        if self._dl_running:
            return
        self._dl_running = True
        if self._dl_btn is not None:
            self._dl_btn.setEnabled(False)
        self._log(self.tr("Downloading file names from {0} …").format(self._dl_url))
        threading.Thread(
            target=lambda: safe_emit(self._dl_done, self._download_worker()),
            daemon=True, name="re-pak-names-download").start()

    def _dl_finish(self, msg: str):
        self._log(msg)
        self._dl_running = False
        if self._dl_btn is not None:
            self._dl_btn.setEnabled(True)
            self._dl_btn.setText(self._dl_label())
