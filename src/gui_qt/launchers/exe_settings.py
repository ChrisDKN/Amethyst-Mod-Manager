"""Per-executable settings - a plugins-panel-scoped tab.

Qt port of the non-launcher branch of Tk's ExeConfigPanel (gui/dialogs.py):
launch arguments (+ insert game/mod path), Proton version override with the
prefix tools menu, Steam-style launch
options, and Remove EXE. "Run from Data folder" is gone - the dropdown no
longer scans the staging tree. Entries are manual custom exes, plus
auto-detected framework launchers (installed script extenders) for which
Remove becomes "Hide from dropdown" (they aren't in custom_exes.json).

All persistence goes through Utils.executables.launch (same files the Tk app uses).
The prefix tool workers run on daemon threads and only touch log_fn (the
app's thread-safe _append_log) - never widgets.
"""

from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QFrame,
    QComboBox, QLineEdit, QPlainTextEdit, QMenu, QScrollArea, QCheckBox,
)

from gui_qt.runtime.safe_emit import safe_emit
from gui_qt.appearance.theme import active_palette, _c, close_button, button_qss
from gui_qt.widgets.help_marker import tip_text, make_help_marker, help_mark_qss
from gui_qt.widgets.wheel_guard import no_wheel
from Utils.executables import launch as exe_launch
from Utils.wine.paths import to_wine_path


class ExeSettingsView(QWidget):
    """Scoped-tab body for configuring one custom exe."""

    # Emitted from the Java-install worker to re-enable the button on the UI thread.
    _install_java_done = Signal()
    _prefix_action_done = Signal(object, object)

    def __init__(self, game, exe_path: Path, on_close, log_fn=None,
                 is_auto: bool = False, *, window=None):
        super().__init__()
        self._game = game
        self._exe_path = exe_path
        self._on_close = on_close or (lambda removed: None)
        self._log = log_fn or (lambda _m: None)
        self._window = window
        # Auto-detected framework entry (installed script extender): not in
        # custom_exes.json, so "Remove" becomes "Hide from dropdown".
        self._is_auto = is_auto
        # Script extender: pinned to the game's prefix, so the Proton picker
        # is disabled below.
        from Utils.bethesda.skyrim_together import is_launcher
        self._is_framework = (exe_launch.is_framework_launch_exe(
            game, exe_path.name) or is_launcher(game, exe_path))

        from Utils.launchers.steam import list_installed_proton
        self._proton_versions = (
            ["Game default"] + [p.parent.name for p in list_installed_proton()]
        )

        self.setObjectName("ExeSettingsView")
        self._build()
        self._load_saved()
        self._install_java_done.connect(self._on_install_java_done)
        self._prefix_action_done.connect(self._on_prefix_action_done)

    def _on_install_java_done(self):
        if hasattr(self, "_install_java_btn"):
            self._install_java_btn.setEnabled(True)
            self._install_java_btn.setText(self.tr("Install Java into prefix"))

    # ---- tooltip helpers --------------------------------------------------
    def _tip_text(self, text: str) -> str:
        return tip_text(text)

    def _help_marker(self, text: str) -> QLabel:
        return make_help_marker(text)

    # ---- layout -----------------------------------------------------------
    def _build(self):
        p = self._pal = active_palette()
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        # Header bar: title + Close.
        bar = QWidget(); bar.setObjectName("HeaderBar")
        hb = QHBoxLayout(bar); hb.setContentsMargins(12, 8, 8, 8); hb.setSpacing(8)
        title = QLabel(self.tr("Configure: {0}").format(self._exe_path.name))
        title.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-weight:600;")
        hb.addWidget(title)
        hb.addStretch(1)
        close = close_button(pal=p)
        close.clicked.connect(lambda: self._on_close(False))
        hb.addWidget(close)
        v.addWidget(bar)

        # Scrollable body with the settings sections.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        bv = QVBoxLayout(body)
        bv.setContentsMargins(12, 12, 12, 12)
        bv.setSpacing(10)

        def section(title_text: str, tip: str = "") -> tuple[QFrame, QVBoxLayout]:
            sec = QFrame()
            sec.setObjectName("SettingsSection")
            sec.setStyleSheet(
                f"#SettingsSection {{ background:{_c(p,'BG_PANEL')};"
                f" border:1px solid {_c(p,'BORDER')}; border-radius:6px; }}"
                f" {help_mark_qss(p)}")
            sv = QVBoxLayout(sec)
            sv.setContentsMargins(10, 8, 10, 8)
            sv.setSpacing(4)
            # Title row: label + a "?" marker whose tooltip carries the
            # description (matches the Settings menu - no inline hint text).
            head = QHBoxLayout(); head.setContentsMargins(0, 0, 0, 0); head.setSpacing(6)
            lbl = QLabel(title_text)
            lbl.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')}; font-weight:600;")
            head.addWidget(lbl)
            if tip:
                head.addWidget(self._help_marker(tip))
            head.addStretch(1)
            sv.addLayout(head)
            return sec, sv

        self._is_jar = exe_launch.is_jar(self._exe_path)
        # Native Linux launcher: runs on the host, so every Proton/Wine
        # control below is meaningless for it and the section is skipped.
        self._is_sh = exe_launch.is_shell_script(self._exe_path)

        # -- Java runtime (.jar only) ----------------------------------------
        if self._is_jar:
            sec_jar, sj = section(self.tr("Java runtime"), self.tr(
                "How to run this .jar:\n"
                "Host: run with your system's java (no Proton). Set the Java "
                "command in Launch Options, e.g. 'java -jar %command%' "
                "(%command% is the jar path).\n"
                "Proton prefix: click 'Install Java into prefix' once, then it "
                "runs automatically as 'java.exe -jar <jar>' - anything you put "
                "in Launch Options / Launch arguments is appended as extra "
                "flags. 'Game default' uses the game's prefix. With a specific "
                "Proton version, choose an isolated prefix next to the jar or "
                "the shared prefix used by wizard tools."))
            self._jar_runtime_combo = QComboBox()
            self._jar_runtime_combo.addItem(self.tr("Host (system java)"),
                                            exe_launch.JAR_RUNTIME_HOST)
            self._jar_runtime_combo.addItem(self.tr("Proton prefix (Windows Java)"),
                                            exe_launch.JAR_RUNTIME_PROTON)
            no_wheel(self._jar_runtime_combo)
            jr_row = QHBoxLayout(); jr_row.setSpacing(8)
            jr_row.addWidget(self._jar_runtime_combo)
            self._install_java_btn = QPushButton(self.tr("Install Java into prefix"))
            self._install_java_btn.setObjectName("FormButton")
            self._install_java_btn.setCursor(Qt.PointingHandCursor)
            self._install_java_btn.clicked.connect(self._install_java_into_prefix)
            jr_row.addWidget(self._install_java_btn)
            jr_row.addStretch(1)
            sj.addLayout(jr_row)
            bv.addWidget(sec_jar)

        # -- Launch arguments ------------------------------------------------
        args_help = self.tr(
            "Arguments passed to the script. The buttons below insert Linux "
            "paths for file arguments.") if self._is_sh else self.tr(
            "Arguments passed to the exe. Use Wine paths for file arguments "
            "(e.g. Z:\\home\\...) - the buttons below insert them for you.")
        sec_args, sa = section(self.tr("Launch arguments"), args_help)
        self._args_box = QPlainTextEdit()
        self._args_box.setFixedHeight(90)
        sa.addWidget(self._args_box)
        insert_row = QHBoxLayout()
        insert_row.setSpacing(6)
        btn_game = QPushButton(self.tr("Insert game path"))
        btn_game.setObjectName("FormButton")
        btn_game.setCursor(Qt.PointingHandCursor)
        btn_game.clicked.connect(self._insert_game_path)
        insert_row.addWidget(btn_game)
        self._insert_mod_btn = QPushButton(self.tr("Insert mod path ▼"))
        self._insert_mod_btn.setObjectName("FormButton")
        self._insert_mod_btn.setCursor(Qt.PointingHandCursor)
        self._insert_mod_btn.clicked.connect(self._open_mod_menu)
        insert_row.addWidget(self._insert_mod_btn)
        insert_row.addStretch(1)
        sa.addLayout(insert_row)
        bv.addWidget(sec_args)

        # -- Proton version ---------------------------------------------------
        # A .sh runs on the host, so it gets no Proton picker and no prefix
        # tools; _proton_combo / _winetricks_chk stay None for it.
        self._proton_combo = None
        self._winetricks_chk = None
        if not self._is_sh:
            proton_help = self.tr(
                "Game default uses the game's prefix. A specific Proton version "
                "uses an isolated prefix for the tool, or a shared prefix "
                "when selected below. For Bethesda games the game path "
                "(registry), plugins.txt and My Games INIs are set up in the "
                "prefix automatically at launch.")
            if self._is_framework:
                proton_help = self.tr(
                    "Game loaders always run in the game's own prefix with the "
                    "game's Proton version: they launch the game itself, which "
                    "needs the game's Steam app ID and its INIs, saves and mod "
                    "DLLs. Change the game's Proton version in the game settings "
                    "instead.")
            sec_proton, sp = section(self.tr("Proton version"), proton_help)
            proton_row = QHBoxLayout()
            proton_row.setSpacing(8)
            self._proton_combo = QComboBox()
            self._proton_combo.addItems(self._proton_versions)
            no_wheel(self._proton_combo)
            if self._is_framework:
                self._proton_combo.setCurrentText("Game default")
                self._proton_combo.setEnabled(False)
                self._proton_combo.setToolTip(self._tip_text(proton_help))
            proton_row.addWidget(self._proton_combo)
            proton_row.addStretch(1)
            sp.addLayout(proton_row)
            self._shared_prefix_chk = QCheckBox(self.tr("Use shared prefix"))
            shared_help = self.tr(
                "Reuse the wizard tools' shared prefix for this Proton version, "
                "stored in the app config folder. Every tool using that version "
                "and shared mode sees the same installed dependencies.")
            self._shared_prefix_chk.setToolTip(self._tip_text(shared_help))
            self._shared_prefix_chk.setEnabled(False)
            shared_row = QHBoxLayout(); shared_row.setSpacing(6)
            shared_row.addWidget(self._shared_prefix_chk)
            shared_row.addWidget(self._help_marker(shared_help))
            shared_row.addStretch(1)
            sp.addLayout(shared_row)
            self._proton_combo.currentTextChanged.connect(
                self._update_shared_prefix_state)
            if not self._is_jar:
                if self._is_framework:
                    wt_help = self.tr(
                        "Game loaders must use the game's normal runner. Plain "
                        "Wine removes the Steam/Proton context that Steam builds "
                        "need to start the game.")
                else:
                    wt_help = self.tr(
                        "Run this exe with bare Wine against the same prefix instead "
                        "of a Proton session - no Steam client attach, so Steam Input "
                        "keeps the desktop controls (trackpad / on-screen keyboard). "
                        "The prefix is still created and updated through Proton. Env "
                        "vars in Launch Options still apply; wrappers and %command% "
                        "are skipped in this mode.")
                self._winetricks_chk = QCheckBox(
                    self.tr("Launch with plain Wine (winetricks-style)"))
                self._winetricks_chk.setStyleSheet(f"color:{_c(p,'TEXT_MAIN')};")
                self._winetricks_chk.setToolTip(self._tip_text(wt_help))
                self._winetricks_chk.setEnabled(not self._is_framework)
                wt_row = QHBoxLayout(); wt_row.setContentsMargins(0, 0, 0, 0)
                wt_row.setSpacing(6)
                wt_row.addWidget(self._winetricks_chk)
                wt_row.addWidget(self._help_marker(wt_help))
                wt_row.addStretch(1)
                sp.addLayout(wt_row)
            tool_row = QHBoxLayout()
            tool_row.setSpacing(6)
            self._prefix_tools_btn = QPushButton(self.tr("Proton tools"))
            self._prefix_tools_btn.setObjectName("FormButton")
            self._prefix_tools_btn.setCursor(Qt.PointingHandCursor)
            self._prefix_tools_btn.setMenu(self._build_prefix_tools_menu())
            tool_row.addWidget(self._prefix_tools_btn)
            tool_row.addStretch(1)
            sp.addLayout(tool_row)
            bv.addWidget(sec_proton)

        # -- Launch options ----------------------------------------------------
        sec_opts, so = section(self.tr("Launch Options"), self.tr(
            "Steam-style options: env vars (KEY=VALUE), wrappers (e.g. "
            "gamemoderun), and %command% as placeholder for the full command. "
            "Without %command%, appended as suffix."))
        self._options_edit = QLineEdit()
        self._options_edit.setPlaceholderText(
            self.tr("e.g. PROTON_ENABLE_WAYLAND=0 gamemoderun %command%"))
        so.addWidget(self._options_edit)
        self._capture_logs_chk = QCheckBox(self.tr("Capture launch logs"))
        self._capture_logs_chk.setToolTip(self.tr(
            "Save launch output and Proton diagnostic logs in the cache."))
        so.addWidget(self._capture_logs_chk)
        bv.addWidget(sec_opts)

        # -- Deploy on run -----------------------------------------------------
        deploy_help = self.tr(
            "Runs the same deploy as the Deploy button, then launches this exe "
            "once the deploy finishes.")
        sec_deploy, sd = section(self.tr("Deploy on run"), deploy_help)
        self._deploy_on_run_chk = QCheckBox(
            self.tr("Deploy the modlist before running this exe"))
        self._deploy_on_run_chk.setStyleSheet(
            f"color:{_c(p,'TEXT_MAIN')};")
        self._deploy_on_run_chk.setToolTip(self._tip_text(deploy_help))
        sd.addWidget(self._deploy_on_run_chk)
        bv.addWidget(sec_deploy)

        bv.addStretch(1)
        scroll.setWidget(body)
        v.addWidget(scroll, 1)

        # -- Bottom bar ---------------------------------------------------------
        foot = QWidget(); foot.setObjectName("HeaderBar")
        fb = QHBoxLayout(foot); fb.setContentsMargins(12, 8, 12, 8); fb.setSpacing(6)
        remove = QPushButton(self.tr("Hide from dropdown") if self._is_auto
                             else self.tr("Remove EXE"))
        remove.setCursor(Qt.PointingHandCursor)
        remove.setStyleSheet(button_qss("BTN_DANGER", padding="6px 14px"))
        remove.clicked.connect(self._on_remove)
        fb.addWidget(remove)
        fb.addStretch(1)
        cancel = QPushButton(self.tr("Cancel"))
        cancel.setObjectName("FormButton")
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.clicked.connect(lambda: self._on_close(False))
        fb.addWidget(cancel)
        save = QPushButton(self.tr("Save"))
        save.setObjectName("PrimaryButton")
        save.setCursor(Qt.PointingHandCursor)
        save.clicked.connect(self._on_save)
        fb.addWidget(save)
        v.addWidget(foot)

    # ---- saved state --------------------------------------------------------
    def _load_saved(self):
        game, name = self._game, self._exe_path.name
        self._args_box.setPlainText(exe_launch.load_exe_args(game, name))
        self._options_edit.setText(exe_launch.load_launch_options(game, name))
        self._capture_logs_chk.setChecked(exe_launch.load_capture_logs(game, name))
        # Script extenders stay on "Game default" whatever was saved before the
        # picker was gated (the launch path ignores it too).
        if self._proton_combo is not None and not self._is_framework:
            saved = exe_launch.load_proton_override(game, name) or ""
            mode = exe_launch.load_prefix_mode(game, name)
            if mode == exe_launch.PREFIX_MODE_GAME:
                saved = ""
            self._proton_combo.setCurrentText(self._best_proton_match(saved))
            self._shared_prefix_chk.setChecked(
                self._proton_combo.currentText() != "Game default"
                and mode == exe_launch.PREFIX_MODE_SHARED)
        if self._proton_combo is not None:
            self._update_shared_prefix_state()
        self._deploy_on_run_chk.setChecked(
            exe_launch.load_deploy_on_run(game, name))
        if self._winetricks_chk is not None and not self._is_framework:
            self._winetricks_chk.setChecked(
                exe_launch.load_winetricks_style(game, name))
        if self._is_jar:
            runtime = exe_launch.load_jar_runtime(game, name)
            idx = self._jar_runtime_combo.findData(runtime)
            if idx >= 0:
                self._jar_runtime_combo.setCurrentIndex(idx)

    def _best_proton_match(self, name: str) -> str:
        """Exact match first, then prefix match ("Proton 10" → "Proton 10.0")."""
        if not name:
            return "Game default"
        if name in self._proton_versions:
            return name
        name_lower = name.lower()
        for v in self._proton_versions:
            if v.lower().startswith(name_lower):
                return v
        return "Game default"

    def _update_shared_prefix_state(self):
        available = (not self._is_framework
                     and self._proton_combo.currentText() != "Game default")
        if not available:
            self._shared_prefix_chk.setChecked(False)
        self._shared_prefix_chk.setEnabled(available)

    def _selected_prefix_mode(self) -> str:
        if self._proton_combo.currentText() == "Game default":
            return exe_launch.PREFIX_MODE_GAME
        return (exe_launch.PREFIX_MODE_SHARED
                if self._shared_prefix_chk.isChecked()
                else exe_launch.PREFIX_MODE_ISOLATED)

    def _on_save(self):
        game, name = self._game, self._exe_path.name
        exe_launch.save_exe_args(game, name, self._args_box.toPlainText().strip())
        if self._proton_combo is not None:
            selected = self._proton_combo.currentText()
            exe_launch.save_proton_override(
                game, name, "" if selected == "Game default" else selected)
            exe_launch.save_prefix_mode(game, name, self._selected_prefix_mode())
        exe_launch.save_launch_options(game, name,
                                       self._options_edit.text().strip())
        exe_launch.save_capture_logs(game, self._capture_logs_chk.isChecked(), name)
        exe_launch.save_deploy_on_run(
            game, name, self._deploy_on_run_chk.isChecked())
        if self._winetricks_chk is not None:
            exe_launch.save_winetricks_style(
                game, name, self._winetricks_chk.isChecked())
        if self._is_jar:
            exe_launch.save_jar_runtime(
                game, name, self._jar_runtime_combo.currentData())
        self._log(f"[exe] settings saved for {name}")
        self._on_close(False)

    def _on_remove(self):
        if self._is_auto:
            # Auto-detected entry - persist the hide so it stays gone across
            # refreshes; also drop any duplicate manual entry for the same exe.
            exe_launch.hide_auto_exe(self._game, self._exe_path.name)
            exe_launch.remove_custom_exe(self._game, self._exe_path)
            self._log(f"[exe] hid {self._exe_path.name} from the exe dropdown")
        else:
            exe_launch.remove_custom_exe(self._game, self._exe_path)
            self._log(f"[exe] removed {self._exe_path.name} from the exe list")
        self._on_close(True)

    # ---- insert helpers -----------------------------------------------------
    def _insert_arg_text(self, text: str):
        existing = self._args_box.toPlainText()
        if existing and not existing.endswith(" "):
            text = " " + text
        self._args_box.moveCursor(self._args_box.textCursor().MoveOperation.End)
        self._args_box.insertPlainText(text)

    def _path_token(self, path) -> str:
        """Quoted path for the args box: a Wine path for Wine targets, the
        plain Linux path for a .sh, which runs on the host."""
        return f'"{path if self._is_sh else to_wine_path(path)}"'

    def _insert_game_path(self):
        game_path = (self._game.get_game_path()
                     if hasattr(self._game, "get_game_path") else None)
        if game_path is None:
            self._log("[exe] game path not set.")
            return
        self._insert_arg_text(self._path_token(game_path))

    def _mod_entries(self) -> list[tuple[str, Path]]:
        """overwrite + staging mod dirs, like Tk's insert-mod-path popup."""
        entries: list[tuple[str, Path]] = []
        mods_path = (self._game.get_effective_mod_staging_path()
                     if hasattr(self._game, "get_effective_mod_staging_path")
                     else None)
        overwrite = mods_path.parent / "overwrite" if mods_path else None
        if overwrite is not None and overwrite.is_dir():
            entries.append(("overwrite", overwrite))
        if mods_path is not None and mods_path.is_dir():
            for e in sorted(mods_path.iterdir(), key=lambda p: p.name.casefold()):
                if e.is_dir() and "_separator" not in e.name:
                    entries.append((e.name, e))
        return entries

    def _open_mod_menu(self):
        menu = QMenu(self)
        entries = self._mod_entries()
        if not entries:
            menu.addAction(self.tr("(no mods found)")).setEnabled(False)
        for name, path in entries:
            menu.addAction(name, lambda pa=path:
                           self._insert_arg_text(self._path_token(pa)))
        from gui_qt.runtime.plugin_menus import add_plugin_actions, menu_item
        add_plugin_actions(menu, self, "launcher", menu_item(
            "launcher", self._exe_path.name, self._exe_path), utility="insert_mod_path")
        menu.exec(self._insert_mod_btn.mapToGlobal(
            self._insert_mod_btn.rect().bottomLeft()))

    # ---- prefix tools ---------------------------------------------------------
    # Workers only touch exe_launch + log_fn (thread-safe); the Proton pick is
    # read from the combo on the UI thread before the thread starts.

    def _build_prefix_tools_menu(self):
        from Utils.wine import proton

        menu = QMenu(self)
        menu.addAction(self.tr("Run winecfg"), self._run_winecfg_in_prefix)
        menu.addAction(self.tr("Run winetricks"), self._run_winetricks_in_prefix)
        menu.addAction(self.tr("Run an .exe in this prefix…"), self._run_exe_in_prefix)
        menu.addAction(self.tr("Open prefix folder"), self._open_prefix_folder)
        menu.addSeparator()
        menu.addAction(self.tr("Open wine registry"), lambda: self._run_wine_tool("regedit"))
        menu.addAction(self.tr("Wine DLL overrides"), self._open_dll_overrides)
        menu.addSeparator()
        menu.addAction(self.tr("Install Windows component…"), self._open_windows_components)
        for label, installer in (
            (self.tr("Install VC++ Redistributable"), proton.install_vcredist),
            (self.tr("Install d3dcompiler_47"), proton.install_d3dcompiler_47),
            (self.tr("Install XACT audio (XAudio2)"), proton.install_xact),
            (self.tr("Install LAV Filters (radio/music codecs)"), proton.install_lavfilters),
        ):
            menu.addAction(label, lambda _=False, fn=installer, title=label:
                           self._run_prefix_action(title, fn))
        dotnet = menu.addMenu(self.tr(".NET runtime"))
        for version in ("4.8", *proton.DOTNET_VERSIONS):
            label = (self.tr(".NET Framework 4.8") if version == "4.8" else
                     self.tr(".NET {0}").format(version))
            dotnet.addAction(label, lambda _=False, v=version, title=label:
                             self._run_prefix_action(
                                 self.tr("Installing {0}").format(title),
                                 lambda target, log_fn: proton.install_dotnet(
                                     target, v, log_fn=log_fn)))
        from gui_qt.runtime.plugin_menus import bind_plugin_menu, menu_item
        bind_plugin_menu(menu, self, "launcher", lambda: {
            "clicked": menu_item("launcher", self._exe_path.name, self._exe_path),
            "utility": "prefix_tools"})
        return menu

    def _run_prefix_action(self, title, action=None, *, on_ready=None):
        selected = self._proton_combo.currentText()
        mode = self._selected_prefix_mode()
        game, exe_path = self._game, self._exe_path
        window = self._window or self.window()
        target = []
        done = self._prefix_action_done

        def worker(log):
            prepared = exe_launch.prepare_prefix_tools_target(
                exe_path, selected, game, mode, log_fn=log)
            if prepared is None:
                return False
            target.append(prepared)
            return bool(action(prepared, log_fn=log)) if action else True

        self._prefix_tools_btn.setEnabled(False)
        started = window._run_proton_installer(
            title, worker, on_done=lambda ok: safe_emit(
                done, on_ready, target[0] if ok and target else None))
        if not started:
            self._prefix_tools_btn.setEnabled(True)

    def _on_prefix_action_done(self, on_ready, target):
        self._prefix_tools_btn.setEnabled(True)
        if on_ready is not None and target is not None:
            on_ready(target)

    def _run_exe_in_prefix(self):
        log = self._log

        def ready(target):
            def on_picked(exe):
                if exe is None:
                    return
                if not exe.is_file():
                    log(f"Prefix tools: file not found: {exe}")
                    return
                log(f"Prefix tools: launching {exe.name} …")
                from Utils.launchers.steam import proton_run_command
                from Utils.processes.watch import spawn_process_logged
                from Utils.wine.proton import _host_forward
                env = target.env.copy()
                cmd = proton_run_command(target.proton_script, "runinprefix",
                                         str(exe), env=env)
                spawn_process_logged(
                    _host_forward(cmd, env, log),
                    env=env, cwd=exe.parent,
                    label=f"Prefix tools {exe.name}", log_fn=log)

            from Utils.ui.portal import pick_exe_file
            pick_exe_file(self.tr("Select EXE to run in prefix"), on_picked)

        self._run_prefix_action(self.tr("Preparing prefix"), on_ready=ready)

    def _run_winetricks_in_prefix(self):
        from Utils.wine.proton import launch_winetricks
        self._run_prefix_action(self.tr("Launching winetricks"), launch_winetricks)

    def _run_winecfg_in_prefix(self):
        self._run_wine_tool("winecfg")

    def _run_wine_tool(self, tool):
        from Utils.wine.proton import launch_wine_tool
        self._run_prefix_action(
            self.tr("Launching {0}").format(tool),
            lambda target, log_fn: launch_wine_tool(target, tool, log_fn=log_fn))

    def _open_windows_components(self):
        from gui_qt.wine.components import WindowsComponentsOverlay
        self._run_prefix_action(
            self.tr("Preparing prefix"), on_ready=lambda target:
            WindowsComponentsOverlay(self.window(), target,
                                     window=self._window or self.window()))

    def _open_dll_overrides(self):
        from gui_qt.launchers.dll_overrides import DllOverridesView
        from gui_qt.dialogs.base import OverlayBase

        def ready(target):
            overlay = OverlayBase(self.window(), card_w=800, card_h=600)
            _, layout = overlay._make_card("ExeDllOverridesCard")
            view = DllOverridesView(
                self._window or self.window(), target, log_fn=self._log,
                prefix_only=True, on_close=lambda: overlay._finish(None))
            layout.addWidget(view)
            overlay._present()

        self._run_prefix_action(self.tr("Preparing prefix"), on_ready=ready)

    def _install_java_into_prefix(self):
        """Install a Windows JRE (with JavaFX) into the jar's target prefix.

        Persist the selected Proton and prefix mode so Java goes into the
        prefix that a Proton-mode launch will use.
        """
        game, jar_path, log = self._game, self._exe_path, self._log
        # Persist the chosen Proton override so the worker resolves the same
        # prefix the launch will use (Game default → game prefix).
        selected = self._proton_combo.currentText()
        exe_launch.save_proton_override(
            game, jar_path.name, "" if selected == "Game default" else selected)
        exe_launch.save_prefix_mode(game, jar_path.name,
                                    self._selected_prefix_mode())
        self._install_java_btn.setEnabled(False)
        self._install_java_btn.setText(self.tr("Installing Java …"))

        def worker():
            try:
                result = exe_launch.resolve_jar_prefix_env(jar_path, game, log_fn=log)
                if result is None:
                    log("Java: could not resolve a prefix - pick a Proton "
                        "version or deploy/launch the game once first.")
                    return
                script, compat_data, _env = result
                from Utils.wine.jre import install_windows_jre
                install_windows_jre(compat_data, log_fn=log, game=game, proton_script=script)
            finally:
                safe_emit(self._install_java_done)

        threading.Thread(target=worker, daemon=True,
                         name="jar-install-java").start()

    def _open_prefix_folder(self):
        mode = self._selected_prefix_mode()
        if mode == exe_launch.PREFIX_MODE_GAME:
            prefix_dir = self._game.get_prefix_path()
        else:
            from Utils.launchers.steam import find_any_installed_proton
            selected = self._proton_combo.currentText()
            proton_script = find_any_installed_proton(selected)
            if proton_script is None or proton_script.parent.name != selected:
                self._log(f"Prefix tools: could not find Proton '{selected}'.")
                return
            prefix_dir = exe_launch.tool_prefix_dir(
                self._exe_path, proton_script, mode, self._game) / "pfx"
        if not prefix_dir or not Path(prefix_dir).is_dir():
            self._log("Prefix tools: no prefix exists yet for this version - "
                      "run the exe once first.")
            return
        from Utils.environment.xdg import xdg_open
        xdg_open(prefix_dir, log_fn=self._log)
