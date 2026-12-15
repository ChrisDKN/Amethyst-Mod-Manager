from __future__ import annotations

import threading
from time import perf_counter

from PySide6.QtCore import QCoreApplication, QObject, Signal
from PySide6.QtWidgets import QApplication

from gui_qt.runtime.safe_emit import safe_emit


class NexusConnection(QObject):
    api_changed = Signal(object)
    username_changed = Signal(object)
    status_changed = Signal()
    link_ready = Signal(str)
    signed_in = Signal()
    _saved_login_ready = Signal(object)
    _validation_ready = Signal(object)
    _oauth_event = Signal(str, int, object)

    def __init__(self, parent, *, notify, log, startup_timing=None):
        super().__init__(parent)
        self._notify = notify
        self._log = log
        self._startup_timing = startup_timing
        self.api = None
        self.restore_deferred = True
        self.restoring = False
        self.clearing = False
        self.generation = 0
        self.validation_error = ""
        self._reload_pending = False
        self._login_starting = False
        self._client = None
        self._auth_url = ""
        self._copy_link_pending = False
        self._auth_lock = threading.Lock()
        self._pending_links = []
        self._saved_login_ready.connect(self._on_saved_login_ready)
        self._validation_ready.connect(self._on_validation_ready)
        self._oauth_event.connect(self._on_oauth_event)

    @property
    def login_running(self):
        return self._login_starting or (self._client is not None and self._client.is_running)

    @property
    def can_paste_code(self):
        return not self.clearing and self._client is not None and self._client.is_running

    @staticmethod
    def _load_saved_login():
        from Nexus.session import load_saved_nexus_api
        return load_saved_nexus_api()

    def start_saved_login(self):
        self.restore_deferred = False
        if self.clearing or self.api is not None or self.restoring:
            return
        self.restoring = True
        self._reload_pending = False
        generation = self.generation
        self.status_changed.emit()

        def worker():
            started = perf_counter()
            try:
                result = self._load_saved_login()
            except Exception as exc:
                result = {"api": None, "error": str(exc), "revoked": False}
            timing = self._startup_timing
            if timing is not None and timing.active:
                timing.record("Restore optional saved Nexus session",
                              phase_started=started, lane="Nexus login", category="services")
            result["generation"] = generation
            safe_emit(self._saved_login_ready, result)

        threading.Thread(target=worker, daemon=True, name="nexus-login-init").start()

    def _apply_saved_login(self, result):
        if self.clearing or result.get("generation", self.generation) != self.generation:
            return None
        if result.get("error"):
            self._log(f"[nexus] api init failed: {result['error']}")
        if result.get("revoked"):
            self._log("[nexus] cleared expired login - please log in again")
            self._notify(QCoreApplication.translate(
                "MainWindow", "Your Nexus session expired - please log in again "
                "(Nexus ▸ Login to Nexus)."), "warning")
        api = result.get("api")
        if api is None:
            return None
        if self.api is None:
            self.api = api
            self.api_changed.emit(api)
            self._start_validation(api)
        return self.api

    def _on_saved_login_ready(self, result):
        self.restoring = False
        if result["generation"] != self.generation or self._reload_pending:
            self.start_saved_login()
            self.status_changed.emit()
            return
        self._apply_saved_login(result)
        self.status_changed.emit()
        pending, self._pending_links = self._pending_links, []
        for url in pending:
            self.link_ready.emit(url)

    def defer_link(self, url):
        if self.restore_deferred:
            self.start_saved_login()
        if not self.restoring:
            return False
        if url not in self._pending_links:
            self._pending_links.append(url)
        return True

    def ensure_api(self):
        if self.clearing:
            return None
        if self.api is not None:
            return self.api
        if self.restoring:
            return None
        self.restore_deferred = False
        return self._apply_saved_login(self._load_saved_login())

    def _start_validation(self, api):
        self.validation_error = ""

        def worker():
            name, error = None, ""
            try:
                user = api.validate()
                name = user.name
                try:
                    from Utils.ui.config import save_nexus_last_premium
                    save_nexus_last_premium(bool(getattr(user, "is_premium", False)))
                except Exception:
                    pass
            except Exception as exc:
                error = str(exc)
            safe_emit(self._validation_ready, (api, name, error))

        threading.Thread(target=worker, daemon=True, name="nexus-validate").start()

    def _on_validation_ready(self, result):
        api, name, error = result
        if api is not self.api:
            return
        self.validation_error = error
        if error:
            self._log(f"[nexus] validate failed: {error}")
        if name:
            self._log(f"[nexus] logged in as {name}")
        self.username_changed.emit(name)
        self.status_changed.emit()

    def login(self):
        self._start_sso(copy_link=False)

    def reopen_login_page(self):
        """Open the pending login's Nexus page again, e.g. after the user closed
        the browser tab. The callback server is still waiting, so approving on
        the re-opened page completes the same login. Returns False if there is
        no pending login page (yet)."""
        if self.clearing or not self.login_running or not self._auth_url:
            return False
        from Utils.environment.xdg import open_url
        open_url(self._auth_url)
        self._notify(QCoreApplication.translate(
            "MainWindow", "Re-opened the Nexus login page."), "info")
        return True

    def copy_login_link(self):
        self._start_sso(copy_link=True)

    def _copy_auth_url(self):
        if not self._auth_url:
            return False
        try:
            QApplication.clipboard().setText(self._auth_url)
        except Exception:
            self._notify(QCoreApplication.translate(
                "MainWindow", "Could not copy the Nexus login link."), "error")
            return False
        self._notify(QCoreApplication.translate(
            "MainWindow", "Nexus login link copied. Paste it into your browser."), "info")
        return True

    def _start_sso(self, *, copy_link):
        if self.clearing:
            return
        preparing = QCoreApplication.translate("MainWindow", "Preparing Nexus login link…")
        if self.login_running:
            if copy_link:
                if not self._copy_auth_url():
                    self._copy_link_pending = True
                    self._notify(preparing, "info")
            else:
                self._notify(QCoreApplication.translate(
                    "MainWindow", "A Nexus login is already in progress."), "info")
            return
        self._auth_url = ""
        self._copy_link_pending = copy_link
        self._login_starting = True
        self.validation_error = ""
        self.generation += 1
        generation = self.generation
        self.status_changed.emit()

        def event(kind, value):
            safe_emit(self._oauth_event, kind, generation, value)

        def worker():
            try:
                from Nexus.nexus_oauth import NexusOAuthClient, CLIENT_ID
                if not CLIENT_ID:
                    event("error", "Nexus login is unavailable in this build.")
                    return
                client = NexusOAuthClient(
                    on_token=lambda t: event("token", t),
                    on_error=lambda m: event("error", m),
                    on_status=lambda m: event("status", m),
                    on_authorization_url=lambda url: event("authorization_url", url))
                with self._auth_lock:
                    if generation != self.generation:
                        return
                    event("client", client)
                    client.start()
                event("started", None)
            except Exception:
                event("error", "Could not start Nexus login. Please try again.")

        threading.Thread(target=worker, daemon=True, name="nexus-login-start").start()
        message = preparing if copy_link else QCoreApplication.translate(
            "MainWindow", "Opening browser to log in to Nexus Mods…")
        self._notify(message, "info")

    def paste_code(self):
        if not self.can_paste_code:
            self._notify(QCoreApplication.translate(
                "MainWindow", "Start 'Login via SSO' first, then paste the code."), "warning")
            return

        def pasted(blob):
            if not blob or not blob.strip():
                return
            if not self.can_paste_code:
                self._notify(QCoreApplication.translate(
                    "MainWindow", "The login session has ended - start 'Login via SSO' again."), "warning")
                return
            ok, message = self._client.submit_manual_code(blob)
            self._notify(message, "info" if ok else "warning")

        from gui_qt.dialogs.text_input import TextInputOverlay
        TextInputOverlay.show_over(
            self.parent(), "Paste Nexus login code",
            "Paste the code from the Nexus 'Having issues?' page:", pasted,
            ok_label=QCoreApplication.translate("MainWindow", "Submit"))

    def clear_credentials(self):
        if self.clearing:
            return
        self.clearing = True
        self.validation_error = ""
        self.generation += 1
        generation = self.generation
        client = self._client
        self._reset_login()
        self._clear_api()
        self.username_changed.emit(None)
        self.status_changed.emit()

        def worker():
            error = False
            try:
                from Nexus.nexus_api import clear_api_key
                from Nexus.nexus_oauth import clear_oauth_tokens
                with self._auth_lock:
                    if client is not None:
                        try:
                            client.cancel()
                        except Exception:
                            pass
                    for clear in (clear_api_key, clear_oauth_tokens):
                        try:
                            clear()
                        except Exception:
                            error = True
            except Exception:
                error = True
            safe_emit(self._oauth_event, "cleared", generation, error)

        threading.Thread(target=worker, daemon=True, name="nexus-credentials-clear").start()

    def _reset_login(self):
        self._login_starting = False
        self._client = None
        self._auth_url = ""
        self._copy_link_pending = False

    def _clear_api(self):
        self.api = None
        self.api_changed.emit(None)

    def _on_oauth_event(self, kind, generation, payload):
        if generation != self.generation:
            if kind == "client":
                def cancel():
                    with self._auth_lock:
                        payload.cancel()

                threading.Thread(target=cancel, daemon=True, name="nexus-login-cancel").start()
            return
        if kind == "client":
            self._client = payload
        elif kind == "authorization_url":
            self._auth_url = payload
            if self._copy_link_pending:
                self._copy_link_pending = False
                self._copy_auth_url()
        elif kind == "started":
            self._login_starting = False
        elif kind == "cleared":
            self.clearing = False
            if payload:
                self._notify(QCoreApplication.translate(
                    "MainWindow", "Could not clear Nexus credentials. Please try again."), "error")
            else:
                self._notify(QCoreApplication.translate(
                    "MainWindow", "Nexus credentials cleared."), "warning")
                self._log("[nexus] credentials cleared")
        elif kind == "status":
            self._log(f"[nexus] {payload}")
        elif kind == "error":
            self._reset_login()
            self._notify(QCoreApplication.translate(
                "MainWindow", "Nexus login failed: {0}").format(payload), "error")
        elif kind == "token":
            self._reset_login()
            self._clear_api()
            self._reload_pending = True
            self.start_saved_login()
            self._notify(QCoreApplication.translate(
                "MainWindow", "Logged in to Nexus Mods."), "info")
            self._log("[nexus] OAuth login complete")
            self.signed_in.emit()
        self.status_changed.emit()
