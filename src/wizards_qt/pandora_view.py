"""Pandora Behaviour Engine+ wizard - Qt port of wizards/pandora.py.

Steps (plugins-panel-scoped tab):
  1. If Pandora is missing, open its Nexus page and detect either a manually
     downloaded archive or a mod installed through an nxm:// link.
  2. Deploy the modlist (through the app's deploy machinery via
     QtWizardContext.run_deploy, so the deploy mutex + progress popup apply).
     The user is reminded to delete any previous 'Pandora_output' mod first.
  3. Choose Proton version + prefix placement (shared ProtonStepWidget).
  4. Silently install the .NET 10 desktop runtime into that prefix
     (skipped when already marked installed).
  5. Run Pandora via Proton with --tesv:<game_path>; Done enables once it
     has launched.

All blocking work (prefix init, .NET install, Pandora run) happens on daemon
threads with Signals marshalling status back to the UI thread.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QStackedWidget,
    QCheckBox,
)

from gui_qt.appearance.theme import (
    active_palette, _c, button_qss, close_button, ok_text, err_text,
)
from gui_qt.runtime.safe_emit import safe_emit
from Utils.bethesda.pandora import (
    EXE_NAME, NEXUS_URL, find_pandora_archive, find_pandora_exe,
)

if TYPE_CHECKING:
    from Games.base_game import BaseGame



class PandoraView(QWidget):
    """Install or run Pandora Behaviour Engine+."""

    # (text, color) status updates from workers → UI thread.
    _deploy_status_sig = Signal(str, object)
    _deps_status_sig = Signal(str, object)
    _run_status_sig = Signal(str, object)
    _install_done_sig = Signal(object, bool)
    _goto_step_sig = Signal(int)          # advance the stack from a worker
    _run_started_sig = Signal()           # Pandora launched → enable Done

    _PG_ACQUIRE, _PG_DEPLOY, _PG_PROTON, _PG_DEPS, _PG_RUN = range(5)

    def __init__(self, game: "BaseGame", log_fn=None, on_close=None, ctx=None):
        super().__init__()
        self._game = game
        self._log = log_fn or (lambda _m: None)
        self._on_close_cb = on_close or (lambda: None)
        self._ctx = ctx
        self._exe = find_pandora_exe(game)
        self._updating = False
        self._upgrade_started = 0.0
        self._proton_name = ""
        self._prefix_mode = ""
        self._prefix_env = None       # (proton_script, compat_data, env)
        self._installing_archive = False
        self._install_archive_path: str | None = None
        self._rejected_archive: str | None = None
        self._busy = False            # a worker step is running
        self._ran = False             # Pandora was launched at least once
        self._closing = False         # teardown started - ignore late signals

        # Guard every worker→UI signal: a daemon worker (deps install, or the
        # run worker blocking on proc.communicate()) can emit AFTER the user
        # closed the tab and the widget was deleteLater()'d. Dropping late
        # signals avoids touching a half-deleted widget.
        self._deploy_status_sig.connect(
            lambda t, c: None if self._closing
            else self._set_status(self._deploy_status, t, c))
        self._deps_status_sig.connect(
            lambda t, c: None if self._closing
            else self._set_status(self._deps_status, t, c))
        self._run_status_sig.connect(
            lambda t, c: None if self._closing
            else self._set_status(self._run_status, t, c))
        self._install_done_sig.connect(
            lambda names, handoff: None if self._closing
            else self._on_archive_installed(names, handoff))
        self._goto_step_sig.connect(
            lambda i: None if self._closing else self._goto_step(i))
        self._run_started_sig.connect(
            lambda: None if self._closing else self._on_run_started())

        self.setObjectName("PandoraView")
        self._build()

        self._acquire_timer = QTimer(self)
        self._acquire_timer.setInterval(1500)
        self._acquire_timer.timeout.connect(self._check_for_pandora)
        if self._exe is None:
            self._acquire_timer.start()
            QTimer.singleShot(0, self._check_for_pandora)

    # ---- layout -------------------------------------------------------------
    def _build(self):
        p = active_palette()
        self._dim = f"color:{_c(p,'TEXT_DIM')};"
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        bar = QWidget(); bar.setObjectName("HeaderBar")
        hb = QHBoxLayout(bar); hb.setContentsMargins(12, 8, 8, 8); hb.setSpacing(8)
        title = QLabel(self.tr("Run Pandora - {0}").format(self._game.name))
        title.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-weight:600;")
        hb.addWidget(title)
        hb.addStretch(1)
        if self._exe is not None:
            upgrade = QPushButton(self.tr("Update Tool"))
            upgrade.setCursor(Qt.PointingHandCursor)
            upgrade.setStyleSheet(button_qss("BTN_INFO"))
            upgrade.clicked.connect(self._start_update)
            hb.addWidget(upgrade)
        close = close_button(self.tr("✕ Close"), pal=p)
        close.clicked.connect(self._on_close)
        hb.addWidget(close)
        v.addWidget(bar)

        self._stack = QStackedWidget()
        v.addWidget(self._stack, 1)
        if self._exe is not None:
            self._stack.currentChanged.connect(
                lambda index: upgrade.setVisible(index == self._PG_DEPLOY))

        self._stack.addWidget(self._build_step_acquire())  # 0
        self._stack.addWidget(self._build_step_deploy())   # 1
        self._stack.addWidget(self._build_step_proton())   # 2
        self._stack.addWidget(self._build_step_deps())     # 3
        self._stack.addWidget(self._build_step_run())      # 4
        self._stack.setCurrentIndex(
            self._PG_ACQUIRE if self._exe is None else self._PG_DEPLOY)

    def _step_page(self, title: str) -> tuple[QWidget, QVBoxLayout]:
        p = active_palette()
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(8)
        head = QLabel(title)
        head.setAlignment(Qt.AlignHCenter)
        head.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-weight:700;")
        lay.addWidget(head)
        return page, lay

    def _make_status(self, lay: QVBoxLayout) -> QLabel:
        lbl = QLabel("")
        lbl.setAlignment(Qt.AlignHCenter)
        lbl.setWordWrap(True)
        lbl.setStyleSheet(self._dim)
        lay.addWidget(lbl)
        return lbl

    def _set_status(self, lbl: QLabel, text: str, color: str):
        lbl.setStyleSheet(f"color:{color};" if color else self._dim)
        lbl.setText(text)

    # ---- step 1: acquire ------------------------------------------------------
    def _build_step_acquire(self) -> QWidget:
        page, lay = self._step_page(self.tr("Step 1: Install Pandora"))
        note = QLabel(self.tr(
            "Pandora Behaviour Engine+ is not installed in this modlist.\n\n"
            "Open its Nexus files page and download the archive manually, or "
            "choose Download with Mod Manager. This wizard will detect either "
            "the archive or the installed mod automatically."))
        note.setAlignment(Qt.AlignHCenter)
        note.setWordWrap(True)
        note.setStyleSheet(self._dim)
        lay.addWidget(note)
        self._acquire_status = self._make_status(lay)
        self._acquire_status.setText(self.tr(
            "Looking for Pandora Behaviour Engine*.zip in your download locations…"))
        lay.addStretch(1)

        row = QWidget()
        rh = QHBoxLayout(row); rh.setContentsMargins(0, 8, 0, 0); rh.setSpacing(8)
        rh.addStretch(1)
        nexus = QPushButton(self.tr("Open Nexus Files Page"))
        nexus.setCursor(Qt.PointingHandCursor)
        nexus.setStyleSheet(button_qss("BTN_WARN"))
        nexus.clicked.connect(self._open_nexus)
        rh.addWidget(nexus)
        retry = QPushButton(self.tr("Try Again"))
        retry.setCursor(Qt.PointingHandCursor)
        retry.clicked.connect(self._retry_acquire)
        rh.addWidget(retry)
        rh.addStretch(1)
        lay.addWidget(row)
        return page

    def _open_nexus(self):
        from Utils.environment.xdg import open_url
        open_url(NEXUS_URL, log_fn=self._log)

    def _retry_acquire(self):
        self._rejected_archive = None
        self._check_for_pandora()

    def _start_update(self):
        import time
        self._updating = True
        self._upgrade_started = time.time()
        self._stack.setCurrentIndex(self._PG_ACQUIRE)
        self._acquire_timer.start()
        self._open_nexus()

    def _check_for_pandora(self):
        if self._closing:
            return
        exe = find_pandora_exe(self._game)
        if exe is not None and not self._updating:
            self._exe = exe
            self._acquire_timer.stop()
            self._replace_proton_page()
            self._set_status(
                self._acquire_status,
                self.tr("Pandora is installed. Continuing…"), ok_text())
            self._goto_step(self._PG_DEPLOY)
            return
        if self._installing_archive:
            return
        archive = find_pandora_archive()
        if archive is None or str(archive) == self._rejected_archive:
            return
        if self._updating:
            try:
                if archive.stat().st_mtime < self._upgrade_started - 5:
                    return
            except OSError:
                return
        self._install_pandora_archive(archive)

    def _install_pandora_archive(self, archive):
        install = getattr(self._ctx, "install_archive", None)
        if install is None:
            self._rejected_archive = str(archive)
            self._set_status(
                self._acquire_status,
                self.tr("Found {0}, but the mod installer is unavailable.").format(
                    archive.name), err_text())
            return
        self._installing_archive = True
        self._install_archive_path = str(archive)
        self._set_status(
            self._acquire_status,
            self.tr("Found {0}. Installing it into the modlist…").format(
                archive.name), "")
        self._log(f"Pandora Wizard: found archive → {archive}; installing.")
        try:
            install(
                str(archive), None,
                lambda names, handoff: safe_emit(
                    self._install_done_sig, names, bool(handoff)))
        except Exception as exc:
            self._installing_archive = False
            self._rejected_archive = self._install_archive_path
            self._set_status(
                self._acquire_status,
                self.tr("Could not install Pandora: {0}").format(exc), err_text())

    def _on_archive_installed(self, names, handoff: bool):
        self._installing_archive = False
        if handoff:
            self._rejected_archive = self._install_archive_path
            if self._updating:
                self._updating = False
                self._acquire_timer.stop()
                self._set_status(
                    self._acquire_status,
                    self.tr("Complete the update in the mod installer, then reopen this wizard."),
                    "")
                return
            self._set_status(
                self._acquire_status,
                self.tr("Complete the mod installer tab to finish installing Pandora."),
                "")
            return
        if names:
            # Do not immediately reinstall the same archive while the
            # asynchronous mod-index refresh catches up with the new files.
            self._rejected_archive = self._install_archive_path
            self._updating = False
            self._set_status(
                self._acquire_status,
                self.tr("Pandora installed. Checking the modlist…"), ok_text())
            self._check_for_pandora()
            return
        self._rejected_archive = self._install_archive_path
        self._set_status(
            self._acquire_status,
            self.tr("Pandora was not installed. Press Try Again to retry."),
            err_text())

    def _replace_proton_page(self):
        old = self._stack.widget(self._PG_PROTON)
        self._stack.removeWidget(old)
        old.deleteLater()
        self._stack.insertWidget(self._PG_PROTON, self._build_step_proton())

    # ---- step 2: deploy -------------------------------------------------------
    def _build_step_deploy(self) -> QWidget:
        page, lay = self._step_page(self.tr("Step 2: Deploy Modlist"))
        note = QLabel(
            self.tr("Before deploying, please delete any output from a previous\n"
            "Pandora run (the 'Pandora_output' mod in your mod list).\n\n"
            "Once you have done this, click Deploy."))
        note.setAlignment(Qt.AlignHCenter)
        note.setWordWrap(True)
        note.setStyleSheet(self._dim)
        lay.addWidget(note)
        self._rendering_workaround_chk = QCheckBox(
            self.tr("Use rendering workaround"))
        self._rendering_workaround_chk.setChecked(True)
        self._rendering_workaround_chk.setToolTip(self.tr(
            "Helps with double title bars and window rendering glitches. "
            "Disable this if Pandora opens with a black window."))
        lay.addWidget(self._rendering_workaround_chk, 0, Qt.AlignHCenter)
        self._deploy_status = self._make_status(lay)
        lay.addStretch(1)

        row = QWidget()
        rh = QHBoxLayout(row); rh.setContentsMargins(0, 8, 0, 0); rh.setSpacing(8)
        rh.addStretch(1)
        self._skip_btn = QPushButton(self.tr("Skip"))
        self._skip_btn.setCursor(Qt.PointingHandCursor)
        self._skip_btn.clicked.connect(lambda: self._goto_step(self._PG_PROTON))
        rh.addWidget(self._skip_btn)
        self._deploy_btn = QPushButton(self.tr("Deploy"))
        self._deploy_btn.setCursor(Qt.PointingHandCursor)
        self._deploy_btn.setStyleSheet(
            button_qss("BTN_INFO"))
        self._deploy_btn.clicked.connect(self._start_deploy)
        rh.addWidget(self._deploy_btn)
        rh.addStretch(1)
        lay.addWidget(row)
        return page

    def _start_deploy(self):
        run_deploy = getattr(self._ctx, "run_deploy", None)
        if run_deploy is None:
            safe_emit(self._deploy_status_sig,
                      self.tr("Deploy is unavailable here."), err_text())
            return
        self._busy = True
        self._deploy_btn.setEnabled(False)
        self._skip_btn.setEnabled(False)
        safe_emit(self._deploy_status_sig, self.tr("Deploying…"), "")

        def _done(ok: bool):
            # Fired on the UI thread by the app's deploy completion handler.
            self._busy = False
            if ok:
                self._set_status(self._deploy_status, self.tr("Deploy complete."), ok_text())
                self._goto_step(self._PG_PROTON)
            else:
                self._set_status(self._deploy_status,
                                 self.tr("Deploy failed - see log."), err_text())
                self._deploy_btn.setEnabled(True)
                self._skip_btn.setEnabled(True)

        if not run_deploy(_done):
            self._busy = False
            self._set_status(self._deploy_status,
                             self.tr("Could not start deploy - see log."), err_text())
            self._deploy_btn.setEnabled(True)
            self._skip_btn.setEnabled(True)

    # ---- step 3: proton -------------------------------------------------------
    def _build_step_proton(self) -> QWidget:
        if self._exe is None:
            page, lay = self._step_page(self.tr("Step 3: Choose Proton Version"))
            err = QLabel(self.tr("Install Pandora Behaviour Engine+ first."))
            err.setAlignment(Qt.AlignHCenter)
            err.setWordWrap(True)
            err.setStyleSheet(f"color:{err_text()};")
            lay.addWidget(err)
            lay.addStretch(1)
            return page
        from wizards_qt.proton_step import ProtonStepWidget
        return ProtonStepWidget(
            self._game, self._exe, EXE_NAME, "Pandora",
            on_continue=self._on_proton_chosen,
            log_fn=self._log,
            title=self.tr("Step 3: Choose Proton Version"),
            wizard_id=getattr(self._ctx, "wizard_tool_id", ""),
            wizard_label=getattr(self._ctx, "wizard_tool_label", ""),
            wizard_label_args=getattr(
                self._ctx, "wizard_tool_label_args", ()),
        )

    def _on_proton_chosen(self, proton_name: str, prefix_mode: str):
        self._proton_name = proton_name
        self._prefix_mode = prefix_mode
        self._goto_step(self._PG_DEPS)
        self._start_deps()

    # ---- step 4: .NET 10 --------------------------------------------------------
    def _build_step_deps(self) -> QWidget:
        page, lay = self._step_page(self.tr("Step 4: Install Dependencies"))
        self._deps_status = self._make_status(lay)
        self._deps_status.setText(self.tr("Checking .NET 10…"))
        lay.addStretch(1)
        return page

    def _start_deps(self):
        if self._busy:
            return
        self._busy = True
        exe, game = self._exe, self._game
        proton_name, prefix_mode = self._proton_name, self._prefix_mode

        def worker():
            from Utils.executables.launch import PREFIX_MODE_GAME, resolve_tool_prefix
            from Utils.bethesda.pandora import install_net10, net10_installed
            try:
                safe_emit(self._deps_status_sig,
                    self.tr("Preparing Pandora's Wine prefix…"), "")
                result = resolve_tool_prefix(
                    exe, game, proton_name, prefix_mode,
                    log_fn=lambda m: self._log(f"Pandora Wizard: {m}"))
                if result is None:
                    if prefix_mode == PREFIX_MODE_GAME:
                        safe_emit(self._deps_status_sig,
                            self.tr("Could not resolve the Proton version for "
                            "the game's own prefix - launch the game once, or "
                            "pick a different prefix option."), err_text())
                    else:
                        safe_emit(self._deps_status_sig,
                            self.tr("Could not find Proton '{0}' - check that "
                            "it is installed in Steam, Heroic or ProtonPlus, "
                            "then reopen this wizard.").format(proton_name),
                            err_text())
                    return
                self._prefix_env = result
                proton_script, compat_data, env = result
                if net10_installed(compat_data):
                    safe_emit(self._deps_status_sig,
                        self.tr(".NET 10 already installed - skipping."), ok_text())
                else:
                    install_net10(
                        proton_script, compat_data, env,
                        log_fn=lambda m: self._log(f"Pandora Wizard: {m}"),
                        status_fn=lambda t: safe_emit(self._deps_status_sig, t, ""),
                        wizard=self)
                    safe_emit(self._deps_status_sig,
                        self.tr(".NET 10 installed successfully."), ok_text())
                safe_emit(self._goto_step_sig, self._PG_RUN)
            except Exception as exc:
                safe_emit(self._deps_status_sig,
                          self.tr("Error: {0}").format(exc), err_text())
                self._log(f"Pandora Wizard: .NET 10 install error: {exc}")
            finally:
                self._busy = False

        threading.Thread(target=worker, daemon=True,
                         name="pandora-deps").start()

    # ---- step 5: run ------------------------------------------------------------
    def _build_step_run(self) -> QWidget:
        page, lay = self._step_page(self.tr("Step 5: Run Pandora"))
        self._run_status = self._make_status(lay)
        self._run_status.setText(self.tr("Launching Pandora…"))
        lay.addStretch(1)
        self._done_btn = QPushButton(self.tr("Done"))
        self._done_btn.setCursor(Qt.PointingHandCursor)
        self._done_btn.setEnabled(False)
        self._done_btn.setStyleSheet(
            button_qss("BTN_SUCCESS"))
        self._done_btn.clicked.connect(self._on_done)
        lay.addWidget(self._done_btn, 0, Qt.AlignHCenter)
        return page

    def _start_run(self):
        if self._busy:
            return
        self._busy = True
        exe, game = self._exe, self._game
        prefix_env = self._prefix_env
        rendering_workaround = self._rendering_workaround_chk.isChecked()

        def worker():
            from Utils.bethesda.pandora import run_pandora
            try:
                if prefix_env is None:
                    safe_emit(self._run_status_sig,
                        self.tr("Prefix was not prepared - go back and retry."),
                        err_text())
                    return
                proton_script, compat_data, env = prefix_env
                self._log(f"Pandora Wizard: launching {exe} via Proton")
                rc = run_pandora(
                    exe, game, proton_script, compat_data, env,
                    log_fn=lambda m: self._log(f"Pandora Wizard: {m}"),
                    on_started=lambda *a: safe_emit(self._run_started_sig, *a),
                    owner=self, rendering_workaround=rendering_workaround)
                if rc != 0:
                    safe_emit(self._run_status_sig,
                        self.tr("Pandora exited with error (code {0}).\nSee the "
                        "log for details. Click Done to close.").format(rc),
                        err_text())
                else:
                    safe_emit(self._run_status_sig,
                        self.tr("Pandora finished. Click Done to close."), ok_text())
            except Exception as exc:
                safe_emit(self._run_status_sig,
                          self.tr("Launch error: {0}").format(exc), err_text())
                self._log(f"Pandora Wizard: launch error: {exc}")
            finally:
                self._busy = False

        threading.Thread(target=worker, daemon=True,
                         name="pandora-run").start()

    def _on_run_started(self):
        self._ran = True
        self._set_status(
            self._run_status,
            self.tr("Pandora is running.\nClose it when you are done, then click Done."),
            ok_text())
        self._done_btn.setEnabled(True)

    # ---- shared -------------------------------------------------------------
    def _goto_step(self, idx: int):
        self._stack.setCurrentIndex(idx)
        if idx == self._PG_RUN:
            self._start_run()

    def _on_close(self):
        # Both the header ✕ and the Done button always close. Any in-flight
        # daemon worker keeps running harmlessly (Pandora is its own process;
        # deploy/.NET steps finish in the background) - the _closing guard
        # drops their late UI signals so nothing touches the deleted widget.
        self._finish()

    def _on_done(self):
        self._finish()

    def _finish(self):
        if self._closing:
            return
        self._closing = True
        if hasattr(self, "_acquire_timer"):
            self._acquire_timer.stop()
        # Snapshot before the widget is torn down - the refresh is a ctx
        # method (safe post-close), but read our own flags/ctx first.
        do_refresh = self._ran and getattr(self._ctx, "refresh_modlist", None)
        self._on_close_cb()
        if do_refresh:
            # Pandora may have written a new Pandora_output mod - re-sync the
            # modlist so it appears (mirrors the Tk wizard's _reload_mod_panel).
            do_refresh()
