from __future__ import annotations

import json
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal

from gui_qt.runtime.safe_emit import safe_emit
from wizards_qt._view_base import GREEN, RED, WizardViewBase
from Utils.bethesda.eslifier import (
    EXE_NAME, NEXUS_DOMAIN, NEXUS_MOD_ID, NEXUS_URL, OUTPUT_NAME,
    find_browser_archive, find_eslifier_exe, github_release_archive,
    install_eslifier_archive, latest_main_file,
)
from Utils.wine.prefix import pfx_folder

if TYPE_CHECKING:
    from Games.base_game import BaseGame

_PG_GITHUB, _PG_NEXUS, _PG_INSTALL, _PG_PROTON, _PG_RUN = range(5)


class ESLifierView(WizardViewBase):
    """Install and run ESLifier in MO2 mode."""

    _installed_sig = Signal(object)
    _github_status_sig = Signal(str)
    _github_failed_sig = Signal()

    def __init__(self, game: "BaseGame", log_fn=None, on_close=None, ctx=None,
                 **_extra):
        super().__init__(game, log_fn, on_close, ctx,
                         title=self.tr("Run ESLifier - {0}").format(game.name))
        self._exe = find_eslifier_exe(game)
        self._proton_name = ""
        self._prefix_mode = ""

        self._installed_sig.connect(self._guard(self._on_installed))
        self._github_status_sig.connect(self._guard(
            lambda message: self._set_status(self._github_status, message)))
        self._github_failed_sig.connect(self._guard(self._start_nexus_fetch))
        page, lay = self._step_page(self.tr("Step 1: Download ESLifier"))
        self._github_status = self._make_status(lay)
        lay.addStretch(1)
        self._stack.addWidget(page)
        self._locate_pick_title = self.tr("Select the ESLifier Main archive")
        self._stack.addWidget(self._build_manual_download_page(
            self.tr("Step 1: Download ESLifier"),
            self.tr("The GitHub download could not be installed. "
                    "Nexus Premium accounts download the latest Main file automatically. "
                    "With a free account, open the Nexus files page and download the "
                    "latest file under Main files. The wizard installs it when the "
                    "download finishes."),
            NEXUS_URL, self._browse_archive,
            next_text=self.tr("Browse for Archive…"),
        ))
        page, lay = self._step_page(self.tr("Step 2: Install ESLifier"))
        self._extract_status = self._make_status(lay)
        lay.addStretch(1)
        self._retry_btn = self._accent_btn(self.tr("Back to Download"))
        self._retry_btn.clicked.connect(self._start_nexus_fetch)
        lay.addWidget(self._retry_btn, 0, Qt.AlignHCenter)
        self._stack.addWidget(page)
        self._stack.addWidget(self._build_proton_holder())
        page, lay = self._step_page(self.tr("Step 4: Run ESLifier"))
        self._make_note(lay, self.tr(
            "ESLifier runs in MO2 mode, reading your load order directly from\n"
            "the mod staging folder, so no deploy is required.\n\n"
            "When ESLifier finishes, it writes its output as the\n"
            "'{0}' mod, which will appear in your mod list.").format(OUTPUT_NAME))
        self._run_status = self._make_status(lay)
        lay.addStretch(1)
        self._done_btn = self._green_btn(self.tr("Done"))
        self._done_btn.setEnabled(False)
        self._done_btn.clicked.connect(self._finish)
        lay.addWidget(self._done_btn, 0, Qt.AlignHCenter)
        self._stack.addWidget(page)

        self._offer_tool_upgrade(_PG_PROTON, self._start_github_fetch)
        if self._exe is not None:
            self._goto_step(_PG_PROTON)
        else:
            self._start_github_fetch()

    def _goto_step(self, idx: int):
        self._stack.setCurrentIndex(idx)
        if idx == _PG_PROTON:
            self._enter_proton(
                self._exe, self._exe.name, "ESLifier", self._on_proton_chosen,
                title=self.tr("Step 3: Choose Proton Version"))
        elif idx == _PG_RUN:
            self._set_status(self._run_status, self.tr("Launching ESLifier…"))
            self._start_run()

    def _start_github_fetch(self):
        self._auto_fetch_cancel.set()
        cancel = self._auto_fetch_cancel = threading.Event()
        self._stack.setCurrentIndex(_PG_GITHUB)
        self._set_status(self._github_status, self.tr("Checking GitHub for ESLifier…"))

        def checkpoint():
            if cancel.is_set():
                raise RuntimeError("ESLifier download or installation cancelled.")

        def worker():
            from Utils.ca_bundle import download_file

            try:
                tag, url = github_release_archive()
                checkpoint()
                self._log(f"ESLifier Wizard: downloading {tag} from {url}")
                safe_emit(self._github_status_sig,
                          self.tr("Downloading ESLifier {0} from GitHub…").format(tag))

                def progress(blocks, block_size, total):
                    checkpoint()
                    if total > 0:
                        percent = min(100, blocks * block_size * 100 // total)
                        safe_emit(self._github_status_sig,
                                  self.tr("Downloading ESLifier from GitHub… {0}%").format(percent))

                with tempfile.TemporaryDirectory(prefix="eslifier-github-") as temporary:
                    archive = Path(temporary) / "ESLifier-SSE.zip"
                    download_file(url, archive, reporthook=progress)
                    checkpoint()
                    safe_emit(self._github_status_sig, self.tr("Installing ESLifier…"))
                    exe = install_eslifier_archive(self._game, archive,
                                                   log_fn=self._log, checkpoint=checkpoint)
            except Exception as exc:
                if not cancel.is_set():
                    self._log(f"ESLifier Wizard: GitHub install failed: {exc}. Trying Nexus Mods.")
                    safe_emit(self._github_failed_sig)
            else:
                safe_emit(self._installed_sig, exe)

        threading.Thread(target=worker, daemon=True, name="eslifier-github").start()

    def _start_nexus_fetch(self):
        self._auto_fetch_cancel.set()
        cancel = self._auto_fetch_cancel = threading.Event()
        self._auto_fetch_pages = (_PG_NEXUS,)
        self._auto_fetch_on_archive = self._install_archive
        self._stack.setCurrentIndex(_PG_NEXUS)
        self._dl_next_btn.setEnabled(False)
        self._set_status(self._dl_status, self.tr("Checking for the latest Main file…"))
        api_fn = getattr(self._ctx, "nexus_api", None)
        try:
            api = api_fn() if api_fn is not None else None
        except Exception as exc:
            self._log(f"ESLifier Wizard: Nexus login unavailable: {exc}")
            api = None
        since = time.time() - 5

        def worker():
            from Utils.downloads.mpi import start_auto_fetch

            file_id = 0
            if api is not None:
                try:
                    file_id = latest_main_file(api).file_id
                except Exception as exc:
                    self._log(f"ESLifier Wizard: Nexus file lookup failed: {exc}")
            if cancel.is_set():
                return

            def progress(done, total):
                if total > 0:
                    safe_emit(self._auto_dl_status_sig,
                              self.tr("Downloading ESLifier… {0}%").format(
                                  min(100, int(done * 100 / total))), "")

            def waiting():
                safe_emit(self._auto_dl_gate_sig, True)
                safe_emit(self._auto_dl_status_sig,
                          self.tr("Waiting for the browser download to finish…"), "")

            start_auto_fetch(
                api=api if file_id else None, game_domain=NEXUS_DOMAIN,
                mod_id=NEXUS_MOD_ID, file_id=file_id, label="ESLifier", cancel=cancel,
                find_archive_fn=lambda: find_browser_archive(since=since),
                on_archive=lambda path: safe_emit(self._auto_dl_archive_sig, path),
                on_download_started=lambda: safe_emit(
                    self._auto_dl_status_sig, self.tr("Downloading ESLifier from Nexus…"), ""),
                on_progress=progress, on_waiting=waiting,
                log_fn=lambda message: self._log(f"ESLifier Wizard: {message}"),
            )

        threading.Thread(target=worker, daemon=True, name="eslifier-main-file").start()

    def _on_picked(self, path):
        if self._stack.currentIndex() == _PG_NEXUS and path and Path(path).is_file():
            self._install_archive(Path(path))

    def _install_archive(self, archive: Path):
        self._auto_fetch_cancel.set()
        self._stack.setCurrentIndex(_PG_INSTALL)
        self._retry_btn.hide()
        self._set_status(self._extract_status, self.tr("Installing {0}…").format(archive.name))

        def worker():
            try:
                exe = install_eslifier_archive(self._game, archive, log_fn=self._log)
            except Exception as exc:
                self._log(f"ESLifier Wizard: install failed: {exc}")
                safe_emit(self._extract_status_sig, self.tr("Install failed: {0}").format(exc), RED)
                safe_emit(self._installed_sig, None)
            else:
                safe_emit(self._installed_sig, exe)

        threading.Thread(target=worker, daemon=True, name="eslifier-install").start()

    def _on_installed(self, exe: Path | None):
        if exe is None:
            self._retry_btn.show()
            return
        self._exe = exe
        self._goto_step(_PG_PROTON)

    def _on_proton_chosen(self, proton_name: str, prefix_mode: str):
        if self._stack.currentIndex() != _PG_PROTON:
            return
        self._proton_name = proton_name
        self._prefix_mode = prefix_mode
        self._goto_step(_PG_RUN)

    # ---- run ----------------------------------------------------------------------
    def _start_run(self):
        exe, game = self._exe, self._game
        if exe is None:
            self._set_status(self._run_status,
                             self.tr("{0} was not found.").format(EXE_NAME), RED)
            return
        proton_name, prefix_mode = self._proton_name, self._prefix_mode
        profile = getattr(self._ctx, "profile_name", None) or "default"

        def worker():
            from Utils.bethesda.eslifier import cleanup_scan_mirror, write_settings
            from Utils.executables.launch import (
                PREFIX_MODE_GAME, resolve_tool_prefix, run_tool_logged,
                shutdown_prefix_wineserver,
            )
            _wlog = lambda m: self._log(f"ESLifier Wizard: {m}")
            scan_mirror = None
            proton_script = compat_data = None
            try:
                result = resolve_tool_prefix(
                    exe, game, proton_name, prefix_mode, log_fn=_wlog)
                if result is None:
                    if prefix_mode == PREFIX_MODE_GAME:
                        safe_emit(self._run_status_sig,
                            self.tr("Could not resolve the Proton version for the "
                            "game's own prefix - launch the game once, or pick a "
                            "different prefix option."), RED)
                    else:
                        safe_emit(self._run_status_sig,
                            self.tr("Could not find Proton '{0}' - check that it "
                            "is installed in Steam, Heroic or ProtonPlus.").format(
                                proton_name), RED)
                    return
                proton_script, compat_data, env = result
                pfx = pfx_folder(compat_data)

                try:
                    scan_mirror = write_settings(game, exe, pfx, profile,
                                                 log_fn=_wlog)
                except Exception as exc:
                    safe_emit(self._run_status_sig,
                              self.tr("Could not write settings: {0}").format(exc), RED)
                    _wlog(f"settings error: {exc}")
                    return

                profile_dir = getattr(game, "_active_profile_dir", None)
                staging = game.get_effective_mod_staging_path()
                _wlog(f"launching {exe} via Proton")
                safe_emit(self._run_status_sig,
                          self.tr("ESLifier is running.\nClose it when you are done, "
                          "then click Done."), GREEN)
                safe_emit(self._run_started_sig)
                run_tool_logged(proton_script, exe, env, log_fn=_wlog,
                                label="ESLifier", owner=self)
                _wlog("ESLifier closed.")
                from Utils.mods.install_as_mod import register_output_mod
                settings = json.loads(
                    (exe.parent / "ESLifier_Data" / "settings.json").read_text(
                        encoding="utf-8"))
                register_output_mod(
                    profile_dir, staging,
                    settings.get("output_folder_name") or OUTPUT_NAME,
                    log_fn=_wlog)
                cleanup_scan_mirror(scan_mirror, log_fn=_wlog)
                scan_mirror = None
                safe_emit(self._run_status_sig,
                          self.tr("ESLifier finished. Click Done to close."), GREEN)
            except Exception as exc:
                cleanup_scan_mirror(scan_mirror, log_fn=_wlog)
                safe_emit(self._run_status_sig, self.tr("Launch error: {0}").format(exc), RED)
                self._log(f"ESLifier Wizard: launch error: {exc}")
            finally:
                # In finally: a tool that crashed is exactly when Proton
                # sidecars are most likely to be left holding the prefix.
                if proton_script is not None and compat_data is not None:
                    shutdown_prefix_wineserver(proton_script, compat_data,
                                               log_fn=_wlog)

        threading.Thread(target=worker, daemon=True, name="eslifier-run").start()

    def _on_run_started(self):
        self._ran = True
        self._done_btn.setEnabled(True)
