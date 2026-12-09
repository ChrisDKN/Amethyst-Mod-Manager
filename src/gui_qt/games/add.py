"""Add-Game view - a reflowing card grid for selecting/adding games.

Qt port of gui/game_picker_dialog.py (v1 scope). Each card shows the game's
square logo, its name, and a button: "Select" (green) if the game is already
configured, else "Add" (blue accent) to configure it. A search box filters by
name.

The grid is split into two sections: "Installed" games (detected via supported
launchers) on top, and "Not Installed" games below, so users can quickly find
the games they actually own. A "Show only installed" checkbox hides the bottom
section entirely.

The view embeds as a detachable tab. It calls back:
    on_select(game_name)  - a configured game was picked (switch to it)
    on_add(game_name)     - an unconfigured game was picked (start configure)
    on_configure(game_name) - configure a game without switching to it
"""

from __future__ import annotations

import threading
import time
import traceback

from PySide6.QtCore import QEvent, Qt, QTimer, Signal, QSize
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QLineEdit,
    QScrollArea, QPushButton, QFrame, QCheckBox, QToolButton,
)

from gui_qt.appearance.theme import active_palette, bind_theme_icon, _c
from gui_qt.appearance.icons import icon, launcher_provider_icon
from amethyst_plugins.icons import icon_override, icon_path

_LAUNCHER_NAMES = {
    "steam": "Steam", "heroic": "Heroic", "lutris": "Lutris",
    "faugus": "Faugus", "bottles": "Bottles",
}

CARD_W = 180
CARD_H = 210
IMG_SQ = 140


def _game_logo(game_id: str, size: int) -> QPixmap | None:
    """Load <game_id>.png (or lowercase / custom-images variant), center-crop to
    a square and scale to *size*. Returns None if no logo file exists."""
    names = [f"games/{game_id}.png", f"games/{game_id.lower()}.png"]
    candidates = [path for name in names if (path := icon_override(name)) is not None]
    candidates.extend(icon_path(name) for name in names)
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        try:
            from Utils.config_paths import get_custom_game_images_dir
            path = get_custom_game_images_dir() / f"{game_id}.png"
            if not path.is_file():
                return None
        except Exception:
            return None
    pm = QPixmap(str(path))
    if pm.isNull():
        return None
    # Center-crop to square (cover), then scale.
    side = min(pm.width(), pm.height())
    x = (pm.width() - side) // 2
    y = (pm.height() - side) // 2
    pm = pm.copy(x, y, side, side)
    return pm.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)


class _GameCard(QFrame):
    def __init__(self, name: str, game, on_select, on_add, on_unavailable,
                 on_configure, parent=None):
        super().__init__(parent)
        self.setObjectName("GameCard")
        self.setFixedSize(CARD_W, CARD_H)
        self._name = name
        self._launcher_badges: list[QLabel] = []
        configured = bool(game and game.is_configured())
        missing = (game.missing_configured_paths()
                   if game is not None and not configured else [])
        game_id = (getattr(game, "game_id", None)
                   or name.lower().replace(" ", "_"))
        self._game_id = game_id

        v = QVBoxLayout(self)
        v.setContentsMargins(8, 8, 8, 8)
        v.setSpacing(6)

        # Logo (or a "?" placeholder).
        self._logo = QLabel()
        self._logo.setAlignment(Qt.AlignCenter)
        self._logo.setFixedHeight(IMG_SQ)
        self._logo_loaded = False
        v.addWidget(self._logo)

        # Name (wraps, centered).
        title = QLabel(name)
        title.setAlignment(Qt.AlignCenter)
        title.setWordWrap(True)
        title.setObjectName("GameCardName")
        v.addWidget(title, 1)

        label = (self.tr("Select") if configured else
                 self.tr("Unavailable") if missing else self.tr("Add"))
        btn = QPushButton(label)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setObjectName("GameSelectBtn" if configured else "GameAddBtn")
        if missing:
            btn.setToolTip(self.tr("Saved game unavailable. Check these locations:\n{0}").format(
                "\n".join(str(path) for path in missing)))
        btn.clicked.connect(
            (lambda: on_select(name)) if configured else
            (lambda: on_unavailable(name)) if missing else
            (lambda: on_add(name)))
        actions = QHBoxLayout()
        actions.setSpacing(4)
        actions.addWidget(btn, 1)
        if configured:
            configure = QToolButton()
            configure.setObjectName("IconButton")
            configure.setFixedSize(28, 28)
            configure.setStyleSheet("padding:0;")
            configure.setIconSize(QSize(18, 18))
            bind_theme_icon(configure, "settings.png", 18, "TEXT_MAIN")
            configure.setToolTip(self.tr("Configure game"))
            configure.setAccessibleName(self.tr("Configure {0}").format(name))
            configure.setCursor(Qt.PointingHandCursor)
            configure.clicked.connect(lambda: on_configure(name))
            actions.addWidget(configure)
        v.addLayout(actions)

    def set_launchers(self, launchers: tuple[str, ...], provider_badges=None) -> None:
        for badge in self._launcher_badges:
            badge.hide()
            badge.deleteLater()
        self._launcher_badges.clear()
        palette = active_palette()
        names = dict(_LAUNCHER_NAMES)
        provider_badges = provider_badges or {}
        names.update((source, provider_badges.get(source.removeprefix("plugin:"),
                                                  (source.removeprefix("plugin:"), None))[0])
                     for source in launchers if source.startswith("plugin:"))
        for source, name in names.items():
            if source not in launchers:
                continue
            badge = QLabel(self)
            badge.setFixedSize(28, 28)
            badge.setAlignment(Qt.AlignCenter)
            badge.setStyleSheet(
                f"background:{_c(palette, 'BG_PANEL')};"
                f"border:1px solid {_c(palette, 'BORDER')};"
                "border-radius:6px; padding:0;")
            if source.startswith("plugin:"):
                image = provider_badges.get(source.removeprefix("plugin:"), (None, None))[1]
                badge.setPixmap(launcher_provider_icon(image, 20).pixmap(20, 20))
            else:
                badge.setPixmap(icon(f"{source}.png", 20).pixmap(20, 20))
            badge.setToolTip(name)
            badge.setAccessibleName(name)
            badge.move(8 + len(self._launcher_badges) * 32, 8)
            badge.show()
            badge.raise_()
            self._launcher_badges.append(badge)

    def reload_logo(self) -> None:
        pm = _game_logo(self._game_id, IMG_SQ)
        self._logo_loaded = True
        if pm is not None:
            self._logo.setText("")
            self._logo.setStyleSheet("")
            self._logo.setPixmap(pm)
        else:
            self._logo.setPixmap(QPixmap())
            self._logo.setText("?")
            self._logo.setStyleSheet(
                f"color:{_c(active_palette(),'TEXT_DIM')}; font-size:36px;"
                " font-weight:bold;")


class AddGameView(QWidget):
    """The reflowing card grid. *on_select(name)* / *on_add(name)* are required."""

    _installed_scanned = Signal(int, dict, dict)

    # game_id whose freshly-downloaded logo just landed → refresh its card.
    _image_ready = Signal(str)
    _repositories_synced = Signal(dict)
    handlers_changed = Signal()

    def __init__(self, games: dict, on_select, on_add, on_unavailable,
                 on_configure, parent=None, *, installed_only: bool = False):
        super().__init__(parent)
        self._installed_only = installed_only
        self._repositories_overlay = None
        self._game_sources_overlay = None
        self._repositories_busy = False
        self._repositories_synced.connect(self._on_repositories_synced)
        self._on_select = on_select
        self._on_add = on_add
        self._on_unavailable = on_unavailable
        self._on_configure = on_configure
        self._cards: list[tuple[str, _GameCard]] = []   # (search_text, card)
        self._cols = 0
        self._installed_game_names: set[str] | None = None
        self._scan_generation = 0
        self._scan_running = False
        self._installed_scanned.connect(self._on_installed_scanned)
        self._image_ready.connect(self._on_image_ready)
        self._logo_timer = QTimer(self)
        self._logo_timer.setSingleShot(True)
        self._logo_timer.timeout.connect(self._load_visible_logos)
        self._build()
        self.refresh_games(games)

    def refresh_games(self, games: dict) -> None:
        self._games = dict(games)
        for _s, card in self._cards:
            self._grid.removeWidget(card)
            card.hide()
            card.deleteLater()
        self._cards.clear()
        self._installed_game_names = None
        self._scan_generation += 1
        if not self._installed_only:
            self._populate(self._games)
        self._relayout()
        self._start_installed_scan()

    def on_image_downloaded(self, game_id: str) -> None:
        """Worker-thread callback from download_missing_custom_game_images -
        marshal to the GUI thread to refresh the matching card's logo."""
        from gui_qt.runtime.safe_emit import safe_emit
        safe_emit(self._image_ready, game_id)

    def _on_image_ready(self, game_id: str) -> None:
        for _s, card in self._cards:
            if card._game_id == game_id:
                card._logo_loaded = False
        self._logo_timer.start()

    def _load_visible_logos(self) -> None:
        if not self.isVisible():
            return
        if self._cols_for_width() != self._cols:
            self._relayout()
            return
        viewport = self._scroll.viewport().rect().translated(-self._grid_host.pos())
        for _search, card in self._cards:
            if (not card._logo_loaded and card.isVisible()
                    and viewport.intersects(card.geometry())):
                card.reload_logo()

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Header: title + search.
        header = QWidget()
        header.setObjectName("HeaderBar")
        hb = QVBoxLayout(header) if self._installed_only else QHBoxLayout(header)
        hb.setContentsMargins(12, 8, 12, 8)
        title = QLabel(self.tr("Installed Games") if self._installed_only
                       else self.tr("Select a game to add"))
        title.setStyleSheet("font-size:15px; font-weight:600;")
        hb.addWidget(title)
        if not self._installed_only:
            hb.addStretch(1)
        self._installed_cb = QCheckBox(self.tr("Show only installed"))
        self._installed_cb.setChecked(self._installed_only)
        self._installed_cb.setCursor(Qt.PointingHandCursor)
        self._installed_cb.toggled.connect(self._relayout)
        hb.addWidget(self._installed_cb)
        self._installed_cb.setVisible(not self._installed_only)
        self._search = QLineEdit()
        self._search.setPlaceholderText(self.tr("Search by name…"))
        self._search.setClearButtonEnabled(True)
        if not self._installed_only:
            self._search.setFixedWidth(260)
        self._search.textChanged.connect(self._relayout)
        hb.addWidget(self._search)
        self._repositories_button = QPushButton(self.tr("Repositories…"), header)
        self._repositories_button.clicked.connect(self._repositories)
        self._repositories_button.setVisible(not self._installed_only)
        hb.addWidget(self._repositories_button)
        outer.addWidget(header)

        self._repositories_status = QLabel()
        self._repositories_status.setTextFormat(Qt.PlainText)
        self._repositories_status.setWordWrap(True)
        self._repositories_status.setContentsMargins(12, 4, 12, 4)
        self._repositories_status.hide()
        outer.addWidget(self._repositories_status)

        # Scroll area holding the grid. Cards reflow to fit the width, so the
        # horizontal scrollbar is never needed (it only appears when the grid is
        # momentarily wider than the viewport - disable it outright).
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._grid_host = QWidget()
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(16, 12, 16, 12)
        self._grid.setSpacing(12)
        self._grid.setAlignment(Qt.AlignTop)
        self._scroll.setWidget(self._grid_host)
        self._scroll.verticalScrollBar().valueChanged.connect(
            lambda _value: self._logo_timer.start())
        self._scroll.viewport().installEventFilter(self)
        from gui_qt.dialogs.loading import LoadingOverlay
        self._loading_overlay = LoadingOverlay(self._scroll)
        scan_text = self.tr("Detecting installed games…")
        self._loading_overlay.set_text(scan_text)
        outer.addWidget(self._scroll, 1)
        self._scan_status = QLabel(scan_text)
        self._scan_status.setContentsMargins(12, 4, 12, 4)
        outer.addWidget(self._scan_status)

    def _repositories(self):
        if self._repositories_overlay is not None or self._repositories_busy:
            return
        from Utils.github.handler_sources import HandlerSources
        from gui_qt.games.repositories import GameRepositoriesOverlay

        def done(changed):
            self._repositories_overlay = None
            if not changed:
                return
            from Utils.github.sync import sync_custom_handlers
            from gui_qt.runtime.safe_emit import safe_emit
            self._repositories_busy = True
            self._repositories_button.setEnabled(False)
            self._repositories_status.setText(self.tr("Syncing game handlers…"))
            self._repositories_status.setToolTip("")
            self._repositories_status.show()
            sync_custom_handlers(force=True, on_done=lambda result: safe_emit(
                self._repositories_synced, result))

        self._repositories_overlay = GameRepositoriesOverlay(
            self, HandlerSources(), on_done=done, on_sources=self._game_sources)

    def _game_sources(self):
        if self._game_sources_overlay is not None:
            return
        from Utils.github.handler_sources import HandlerSources
        from gui_qt.games.repositories import GameSourcesOverlay

        def done(changed):
            self._game_sources_overlay = None
            if changed:
                self.handlers_changed.emit()

        self._game_sources_overlay = GameSourcesOverlay(
            self._repositories_overlay or self, HandlerSources(), on_done=done)

    def _on_repositories_synced(self, result):
        self._repositories_busy = False
        self._repositories_button.setEnabled(True)
        errors = result["errors"]
        self._repositories_status.setText(
            self.tr("Handler sync finished with {0} error(s). {1}").format(len(errors), errors[0])
            if errors else self.tr("Game handlers are up to date."))
        self._repositories_status.setToolTip("\n".join(errors))
        self.handlers_changed.emit()
        if result.get("conflicts"):
            self._game_sources()

    def eventFilter(self, obj, event):
        if obj is self._scroll.viewport() and event.type() == QEvent.Resize:
            self._logo_timer.start()
        return super().eventFilter(obj, event)

    def _populate(self, names):
        for name in sorted(names, key=str.lower):
            game = self._games[name]
            card = _GameCard(name, game, self._on_select, self._on_add,
                             self._on_unavailable, self._on_configure,
                             parent=self._grid_host)
            search = self._search_text(name, game)
            self._cards.append((search, card))

    @staticmethod
    def _search_text(name: str, game) -> str:
        parts = [name]
        if game is not None:
            for attr in ("game_id", "steam_id"):
                val = getattr(game, attr, None)
                if val:
                    parts.append(str(val))
        return " ".join(parts).lower()

    def _matching_cards(self) -> list[_GameCard]:
        """Cards matching the current search query (section split happens later)."""
        q = self._search.text().strip().lower()
        return [c for s, c in self._cards if not q or q in s]

    def _start_installed_scan(self):
        if self._scan_running:
            return
        self._scan_running = True
        threading.Thread(target=self._scan_installed_games, daemon=True,
                         args=(self._scan_generation, self._games,
                               self._installed_scanned)).start()

    @staticmethod
    def _scan_installed_games(generation, games, result_signal):
        from gui_qt.runtime.safe_emit import safe_emit

        def _log(msg: str) -> None:
            try:
                from Utils.app_log import app_log
                app_log(f"add-game scan: {msg}")
            except Exception:
                pass

        installed: dict[str, tuple[str, ...]] = {}
        badges = {}
        try:
            from Utils.launchers.installed import InstalledIndex

            t0 = time.monotonic()
            index = InstalledIndex(log=_log)
            badges = index.provider_badges
            for name, game in games.items():
                # Per-game guard: one malformed game definition (e.g. a synced
                # custom handler missing exe_name) must not abort the whole scan.
                try:
                    launchers = index.game_launchers(game)
                except Exception as exc:
                    _log(f"detection failed for game '{name}', treating as "
                         f"not installed: {exc}\n{traceback.format_exc()}")
                    launchers = ()
                if launchers:
                    installed[name] = launchers
            _log(f"scanned {len(games)} games in "
                 f"{time.monotonic() - t0:.2f}s - {len(installed)} installed")
        except Exception as exc:
            _log(f"scan aborted unexpectedly: {exc}\n{traceback.format_exc()}")

        safe_emit(result_signal, generation, installed, badges)

    def _on_installed_scanned(self, generation: int, installed: dict, badges: dict):
        self._scan_running = False
        if generation != self._scan_generation:
            # A refresh arrived while the previous catalogue was being scanned.
            self._start_installed_scan()
            return
        self._installed_game_names = set(installed)
        if self._installed_only:
            self._populate(installed)
        for _search, card in self._cards:
            if card._name in installed:
                card.set_launchers(installed[card._name], badges)
        self._relayout()

    def _cols_for_width(self) -> int:
        vp_w = self._scroll.viewport().width()
        slot = CARD_W + self._grid.spacing()
        return max(1, (vp_w - 32) // slot)

    def _make_section_header(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("GameSectionHeader")
        lbl.setStyleSheet(
            f"color:{_c(active_palette(),'TEXT_DIM')}; font-size:13px;"
            " font-weight:600; padding:4px 0;")
        return lbl

    def _add_card_run(self, cards: list[_GameCard], cols: int, start_row: int) -> int:
        """Place *cards* into the grid starting at *start_row*. Cards occupy
        columns 1..cols; columns 0 and cols+1 are equal-weight spacers so the
        block is centered. Returns the next free row."""
        for i, card in enumerate(cards):
            self._grid.addWidget(
                card, start_row + i // cols, 1 + (i % cols),
                Qt.AlignTop | Qt.AlignHCenter)
            card.show()
        rows = (len(cards) + cols - 1) // cols
        return start_row + rows

    def _relayout(self):
        cols = self._cols_for_width()
        pending = self._installed_game_names is None
        show_only_installed = self._installed_cb.isChecked()
        self._scan_status.setVisible(pending and not show_only_installed)
        matching = self._matching_cards()
        if pending and show_only_installed:
            matching = []
            if self._loading_overlay.isHidden():
                self._loading_overlay.show_over()
        else:
            self._loading_overlay.hide_overlay()

        if not pending:
            installed = [c for c in matching if c._name in self._installed_game_names]
            not_installed = ([] if show_only_installed else
                             [c for c in matching if c._name not in self._installed_game_names])
            matching = installed + not_installed
        visible_cards = set(matching)
        while self._grid.count():
            item = self._grid.takeAt(0)
            w = item.widget()
            if isinstance(w, QLabel):   # section header (cards are _GameCard)
                w.deleteLater()
            if w not in visible_cards:
                w.hide()

        if pending:
            self._add_card_run(matching, cols, 0)
        else:
            row = 0
            # Only show the "Installed" header when the other section is present
            # too (otherwise a lone header is just noise).
            show_headers = bool(installed and not_installed)
            if installed:
                if show_headers:
                    self._grid.addWidget(
                        self._make_section_header(self.tr("Installed")), row, 1, 1, cols)
                    row += 1
                row = self._add_card_run(installed, cols, row)
            if not_installed:
                if show_headers:
                    self._grid.addWidget(
                        self._make_section_header(self.tr("Not Installed")), row, 1, 1, cols)
                    row += 1
                row = self._add_card_run(not_installed, cols, row)

            if self._installed_only and not installed:
                message = self._make_section_header(
                    self.tr("No installed games match your search.")
                    if self._installed_game_names else
                    self.tr("No installed games detected. Browse all games to add one manually."))
                message.setWordWrap(True)
                message.setAlignment(Qt.AlignCenter)
                self._grid.addWidget(message, 0, 1, 1, cols)

        for c in range(self._grid.columnCount()):
            self._grid.setColumnStretch(c, 0)
        self._grid.setColumnStretch(0, 1)
        self._grid.setColumnStretch(cols + 1, 1)
        self._cols = cols
        self._logo_timer.start()

    def showEvent(self, event):
        super().showEvent(event)
        self._logo_timer.start()
