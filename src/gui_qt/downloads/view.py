"""Qt Downloads tab - scans archive folders (Downloads + per-game cache + extras),
lists them grouped by source with install-state buttons + checkboxes. Reuses
Utils.downloads.core for all scanning/filtering/installed-detection, and
Utils.downloads.locations for the (backward-compatible) settings. Built lazily:
only (re)scans when the sub-tab is visible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import threading
import time

from PySide6.QtCore import Qt, QTimer, Signal
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QTreeView, QAbstractItemView, QMenu, QComboBox,
)

import Utils.downloads.core as dc
from Utils.config_paths import (
    get_download_cache_dir, get_download_cache_dir_for_game,
)
from Utils.downloads.cache import enumerate_game_caches
from Utils.downloads.locations import (
    archive_path_key, load_hidden_archive_paths, save_hidden_archive_paths,
    is_cache_default_disabled,
)
from gui_qt.downloads.model import (
    DownloadsModel, COLUMNS, COL_CHECK, COL_NAME, COL_SIZE, COL_DOWNLOADED,
    COL_INSTALL,
)


_COL_TO_SORTKEY = {
    COL_NAME: "name", COL_SIZE: "size", COL_DOWNLOADED: "downloaded",
}
_TOGGLEABLE_COLUMNS = (COL_SIZE, COL_DOWNLOADED)
_COLUMN_STATE_SECTION = "qt_columns_downloads"
_INSTALL_PAIR_WIDTH = 170


@dataclass
class _ScanResult:
    """Everything the tab reads from disk, gathered off the UI thread."""
    cache_names: list[str] = field(default_factory=list)
    game_name: str | None = None
    watch_dirs: set[str] = field(default_factory=set)
    hidden_paths: set[str] = field(default_factory=set)
    entries: list = field(default_factory=list)
    interrupted: list = field(default_factory=list)
    installed: dc.InstalledIndex = field(default_factory=dc.InstalledIndex)


def _cache_game_names(active: str | None) -> list[str]:
    if not active or is_cache_default_disabled():
        return []
    names = [active]
    try:
        active_cache = get_download_cache_dir_for_game(active).resolve()
        names.extend(path.name for path in enumerate_game_caches()
                     if path.name not in {active, ".amethyst", "wabbajack"}
                     and path.resolve() != active_cache)
    except (OSError, RuntimeError):
        pass
    return names


def _watch_dirs(game_name: str | None, staging: Path | None) -> set[str]:
    """The scan dirs, plus staging so a removed mod flips Reinstall to Install."""
    wanted = {str(p) for p in dc.get_scan_dirs(game_name) if p.is_dir()}
    if game_name and not is_cache_default_disabled():
        try:
            wanted.add(str(get_download_cache_dir()))
        except OSError:
            pass
    if staging is not None and staging.is_dir():
        wanted.add(str(staging))
    return wanted


def _scan(active: str | None, selected: str | None,
          staging: Path | None, profile_dir: Path | None) -> _ScanResult:
    from Nexus.nexus_download import list_resumable_downloads
    names = _cache_game_names(active)
    name = selected if selected in names else active
    return _ScanResult(
        cache_names=names, game_name=name,
        watch_dirs=_watch_dirs(name, staging),
        hidden_paths=load_hidden_archive_paths(),
        entries=dc.scan_download_dirs(name),
        interrupted=list_resumable_downloads(dc.get_scan_dirs(name)),
        installed=dc.build_installed_index(staging, profile_dir))


class DownloadsView(QWidget):
    """The Downloads tab. configure() once, then refresh()/mark_dirty()."""

    selection_changed = Signal()      # checked count changed (update footer)
    filetypes_changed = Signal()      # ext/location lists changed (filter panel)
    _scan_done = Signal(object, object)   # context, _ScanResult | None

    def __init__(self, parent=None, *, selection_source_id=None):
        super().__init__(parent)
        self._selection_source_id = selection_source_id
        self.game = None
        self.profile_dir = None
        self.game_name_getter = None      # callable -> active game name | None
        self._configured_game_name = None
        self._selected_cache_game = None
        self._cache_header_row = None
        self.on_install = None            # callback(path) - per-row / selected
        self.on_move = None
        self.on_toggle_hidden = None
        self.on_remove = None
        self.on_open_file = None
        self.on_open_folder = None
        self.on_inspect = None
        self.on_nexus_page = None
        self.archive_drop_target = None
        self._archive_drag_paths = []
        self._archive_drag_label = None
        self.on_cancel_download = None
        self.on_pause_download = None
        self.on_resume_download = None
        self._dirty = True
        self._is_visible = False
        self._all_entries: list = []      # unfiltered scan result
        self._interrupted_downloads: list = []
        self._installed = dc.InstalledIndex()
        self._scan_running = False
        self._scan_again = False
        self._shown_game_name = None      # game whose archives are listed
        self._local_changes = 0           # hides made since a scan read the disk
        self._search = ""
        self._only_installed = 0
        self._only_not_installed = 0
        self._only_uninstalled = 0
        self._show_hidden = False
        self._hidden_paths = load_hidden_archive_paths()
        self._inc_exts: set = set()
        self._exc_exts: set = set()
        self._inc_locs: set = set()
        self._exc_locs: set = set()
        # Auto-refresh: watch the scan dirs for added/removed files. A short
        # debounce coalesces bursts (an archive lands as several FS events).
        from PySide6.QtCore import QFileSystemWatcher
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._on_dir_changed)
        self._watch_timer = QTimer(self)
        self._watch_timer.setSingleShot(True)
        self._watch_timer.setInterval(400)
        self._watch_timer.timeout.connect(self._rescan)
        self._uninstalled_timer = QTimer(self)
        self._uninstalled_timer.setSingleShot(True)
        self._uninstalled_timer.timeout.connect(self._rescan)
        self._scan_done.connect(self._on_scan_done)
        self._build()

    # -- context ------------------------------------------------------------
    def configure(self, game, game_name_getter, profile_dir=None):
        self._end_archive_drag()
        self.game = game
        self.profile_dir = Path(profile_dir) if profile_dir is not None else None
        self.game_name_getter = game_name_getter
        name = self._game_name()
        if name != self._configured_game_name:
            self._configured_game_name = name
            self._selected_cache_game = None
        self._dirty = True
        # Start watching immediately so files added before the tab is first
        # opened still mark it dirty (it'll rebuild on show).
        self._set_watch_dirs(_watch_dirs(self._cache_game_name(), self._paths()[0]))

    def set_visible_tab(self, visible: bool):
        self._is_visible = visible
        if visible and self._dirty:
            self.refresh()

    def mark_dirty(self):
        self._dirty = True
        if self._is_visible:
            self.refresh()

    def refresh(self):
        self._dirty = False
        self._rescan()

    # -- construction -------------------------------------------------------
    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        self._model = DownloadsModel(self)
        self._tree = QTreeView()
        self._tree.setModel(self._model)
        from gui_qt.runtime.plugin_selection import bind_selection
        bind_selection(self, self._tree, "downloads")
        self._tree.setRootIsDecorated(False)
        self._tree.setIndentation(0)
        self._tree.setUniformRowHeights(True)
        self._tree.setAlternatingRowColors(False)
        self._tree.setSelectionMode(QAbstractItemView.NoSelection)
        self._tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._on_context_menu)
        self._tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        from gui_qt.downloads.delegate import DownloadsDelegate, BTN_W
        self._delegate = DownloadsDelegate(self._tree)
        self._delegate.on_install = self._on_row_install
        self._delegate.on_cancel = self._on_cancel_download
        self._delegate.on_pause = self._on_pause_download
        self._delegate.on_resume = self._on_resume_download
        self._delegate.on_toggle_section = self._on_toggle_section
        self._tree.setItemDelegate(self._delegate)
        # Checkbox toggles (delegate → model) bubble up so the footer counts.
        self._model.dataChanged.connect(self._on_model_changed)

        from gui_qt.widgets.tree_header import TkStyleHeader
        install_width = BTN_W + 12
        col_mins = {
            COL_CHECK: 34, COL_NAME: 160, COL_SIZE: 70,
            COL_DOWNLOADED: 100, COL_INSTALL: install_width,
        }
        col_defaults = {
            COL_CHECK: 34, COL_SIZE: 90, COL_DOWNLOADED: 110,
            COL_INSTALL: install_width,
        }
        hdr = TkStyleHeader(self, col_mins, col_defaults, parent=self._tree)
        self._tree.setHeader(hdr)
        hdr.setSectionsClickable(True)
        hdr.setMinimumSectionSize(min(col_mins.values()))
        hdr.setSortIndicatorShown(False)
        hdr.setSortIndicator(-1, Qt.AscendingOrder)
        hdr.sectionClicked.connect(self._on_header_sort_clicked)
        for col, wdt in col_defaults.items():
            self._tree.setColumnWidth(col, wdt)
        self._column_defaults = col_defaults
        self._column_mins = col_mins
        self._downloaded_min = col_mins[COL_DOWNLOADED]
        self._downloaded_width_before_progress = None
        self._name_min = col_mins[COL_NAME]
        self._has_paired_buttons = False
        self._install_width_before_pair = install_width
        self._restore_column_visibility()
        self._cache_combo = QComboBox(self._tree.viewport())
        self._cache_combo.setAccessibleName(self.tr("Game download cache"))
        self._cache_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._cache_combo.setMinimumContentsLength(0)
        self._cache_combo.hide()
        self._cache_combo.activated.connect(self._on_cache_game_selected)
        self._cache_geometry_timer = QTimer(self)
        self._cache_geometry_timer.setSingleShot(True)
        self._cache_geometry_timer.timeout.connect(self._position_cache_selector)
        self._model.modelReset.connect(self._on_cache_model_reset)
        hdr.sectionResized.connect(self._schedule_cache_geometry)
        hdr.sectionMoved.connect(self._schedule_cache_geometry)
        hdr.geometriesChanged.connect(self._schedule_cache_geometry)
        self._tree.verticalScrollBar().valueChanged.connect(self._schedule_cache_geometry)
        self._tree.horizontalScrollBar().valueChanged.connect(self._schedule_cache_geometry)
        self._tree.viewport().installEventFilter(self)
        v.addWidget(self._tree, 1)

    def _on_cache_model_reset(self):
        self._cache_header_row = next((
            row for row in range(self._model.rowCount())
            if self._model.entry(row).is_section_header
            and self._model.entry(row).section_name == "Mod Manager Cache"
        ), None)
        self._schedule_cache_geometry()

    def _schedule_cache_geometry(self, *_args):
        self._cache_geometry_timer.start(0)

    def _position_cache_selector(self):
        if not isValid(self._tree) or not isValid(self._cache_combo):
            return
        row = self._cache_header_row
        if row is None or not self._cache_combo.count():
            self._cache_combo.hide()
            return
        rects = [self._tree.visualRect(self._model.index(row, col))
                 for col in (COL_SIZE, COL_DOWNLOADED)
                 if not self._tree.isColumnHidden(col)]
        if len(rects) == 2 and (rects[0].united(rects[1]).width()
                                == rects[0].width() + rects[1].width()):
            rect = rects[0].united(rects[1])
        elif rects:
            rect = max(rects, key=lambda r: r.width())
        else:
            rect = self._tree.visualRect(self._model.index(row, COL_NAME))
            if rect.width() >= 285:
                rect.setLeft(rect.left() + 175)
        rect = rect.adjusted(4, 3, -4, -3)
        if not rect.isValid() or not self._tree.viewport().rect().intersects(rect):
            self._cache_combo.hide()
            return
        self._cache_combo.setGeometry(rect)
        self._cache_combo.show()

    def _on_context_menu(self, pos):
        index = self._tree.indexAt(pos)
        if not index.isValid():
            return
        entry = self._model.entry(index.row())
        if entry is None or entry.is_section_header or entry.path is None:
            return
        path = str(entry.path)
        checked = self.checked_paths()
        paths = checked if path in checked else [path]
        hidden = not self.selected_all_hidden(paths)
        menu = QMenu(self)
        for label, callback, args in (
                (self.tr("Install"), self.on_install, (paths,)),
                (self.tr("Move"), self.on_move, (paths,)),
                (self.tr("Hide") if hidden else self.tr("Unhide"),
                 self.on_toggle_hidden, (paths, hidden)),
                (self.tr("Remove"), self.on_remove, (paths,))):
            action = menu.addAction(label)
            action.setEnabled(callback is not None)
            if callback is not None:
                action.triggered.connect(lambda _checked=False, cb=callback, values=args: cb(*values))
        menu.addSeparator()
        self._add_file_actions(menu, path)
        from gui_qt.runtime.plugin_menus import add_plugin_actions, menu_item
        add_plugin_actions(menu, self, "downloads", menu_item("file", entry.path.name, path),
                           [menu_item("file", Path(p).name, p) for p in paths])
        menu.exec(self._tree.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _add_file_actions(self, menu, path):
        for label, callback, target in (
                (self.tr("Open"), self.on_open_file, path),
                (self.tr("Open file location"), self.on_open_folder,
                 str(Path(path).parent)),
                (self.tr("Inspect archive"), self.on_inspect, path),
                (self.tr("Go to Nexus page"), self.on_nexus_page, path)):
            action = menu.addAction(label)
            action.setEnabled(callback is not None)
            if callback is not None:
                action.triggered.connect(
                    lambda _checked=False, cb=callback, value=target: cb(value))

    def eventFilter(self, obj, event):
        from PySide6.QtCore import QEvent
        if not isValid(self._tree):
            return False
        if self._archive_drag_paths:
            if event.type() == QEvent.MouseMove:
                if event.buttons() & Qt.LeftButton:
                    self._move_archive_drag(event.globalPosition().toPoint())
                else:
                    self._end_archive_drag()
                return True
            if (event.type() == QEvent.MouseButtonRelease
                    and event.button() == Qt.LeftButton):
                pos = event.globalPosition().toPoint()
                target = self._archive_target_at(pos)
                paths = self._archive_drag_paths
                self._end_archive_drag()
                if target is not None:
                    target.drop_archives(paths, target.viewport().mapFromGlobal(pos))
                return True
            if event.type() in (QEvent.ShortcutOverride, QEvent.KeyPress):
                event.accept()
                if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape:
                    self._end_archive_drag()
                return True
            if (event.type() == QEvent.ApplicationDeactivate
                    or (obj is self.window() and event.type() == QEvent.WindowDeactivate)
                    or (obj is self and event.type() == QEvent.Hide)):
                self._end_archive_drag()
        if obj is self._tree.viewport():
            if event.type() == QEvent.Resize:
                self._fit_name_to_width()
                self._schedule_cache_geometry()
            # Keep ordinary clicks with the delegate until a drag starts.
            elif (event.type() == QEvent.MouseButtonPress
                    and event.button() == Qt.LeftButton):
                self._drag_press_pos = event.position().toPoint()
                self._drag_press_path = self._draggable_path_at(self._drag_press_pos)
            elif (event.type() == QEvent.MouseMove
                    and getattr(self, "_drag_press_path", None) is not None
                    and event.buttons() & Qt.LeftButton):
                from PySide6.QtWidgets import QApplication
                delta = (event.position().toPoint() - self._drag_press_pos)
                if delta.manhattanLength() >= QApplication.startDragDistance():
                    self._start_archive_drag(event.globalPosition().toPoint())
                    return True
            elif event.type() == QEvent.MouseButtonRelease:
                self._drag_press_path = None
        return super().eventFilter(obj, event)

    def _draggable_path_at(self, pos):
        """The archive path under *pos* if a drag may start there: the Name or
        Size or Downloaded cell of a real archive row (never the checkbox /
        Install button, so press-and-slide on those still works as a click)."""
        index = self._tree.indexAt(pos)
        if (not index.isValid()
                or index.column() not in (COL_NAME, COL_SIZE, COL_DOWNLOADED)):
            return None
        e = self._model.entry(index.row())
        if e is None or e.is_section_header or e.path is None:
            return None
        return e.path

    def _start_archive_drag(self, pos):
        from PySide6.QtWidgets import QApplication, QLabel
        path = self._drag_press_path
        self._drag_press_path = None
        if self.archive_drop_target is None:
            return
        checked = self._model.checked_paths()
        paths = checked if (path in checked and len(checked) > 1) else [path]
        label = QLabel(self.window())
        label.setAttribute(Qt.WA_TransparentForMouseEvents)
        label.setPixmap(self._drag_pixmap(
            path.name if len(paths) == 1
            else self.tr("{0} archives").format(len(paths))))
        label.adjustSize()
        self._archive_drag_label = label
        self._archive_drag_paths = [str(p) for p in paths]
        QApplication.instance().installEventFilter(self)
        self._move_archive_drag(pos)
        label.show()
        label.raise_()

    def _archive_target_at(self, pos):
        from PySide6.QtWidgets import QApplication
        target = self.archive_drop_target
        if target is None or not target.isVisible() or not target.isEnabled():
            return None
        widget = QApplication.widgetAt(pos)
        viewport = target.viewport()
        if widget is viewport or (widget is not None and viewport.isAncestorOf(widget)):
            return target
        return None

    def _move_archive_drag(self, pos):
        from PySide6.QtCore import QPoint
        label = self._archive_drag_label
        label.move(label.parentWidget().mapFromGlobal(pos) + QPoint(14, 18))
        target = self._archive_target_at(pos)
        if target is not None:
            target.move_archive_drag(target.viewport().mapFromGlobal(pos))
        elif self.archive_drop_target is not None:
            self.archive_drop_target._end_extern_drop()

    def _end_archive_drag(self):
        self._drag_press_path = None
        if not self._archive_drag_paths:
            return
        from PySide6.QtWidgets import QApplication
        self._archive_drag_paths = []
        QApplication.instance().removeEventFilter(self)
        self._archive_drag_label.hide()
        self._archive_drag_label.deleteLater()
        self._archive_drag_label = None
        if self.archive_drop_target is not None:
            self.archive_drop_target._end_extern_drop()

    def _drag_pixmap(self, text: str):
        """A small translucent label following the cursor during the drag."""
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QPixmap, QPainter, QColor
        fm = self._tree.fontMetrics()
        text = fm.elidedText(text, Qt.ElideMiddle, 260)
        w = fm.horizontalAdvance(text) + 16
        h = fm.height() + 8
        pm = QPixmap(w, h)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 170))
        p.drawRoundedRect(QRectF(0, 0, w, h), 4, 4)
        p.setPen(QColor(255, 255, 255, 230))
        p.drawText(QRectF(8, 4, w - 16, h - 8), Qt.AlignLeft | Qt.AlignVCenter, text)
        p.end()
        return pm

    def _on_model_changed(self, tl, br, roles):
        if Qt.CheckStateRole in roles:
            self.selection_changed.emit()

    def _fit_name_to_width(self):
        if not isValid(self._tree):
            return
        vp = self._tree.viewport().width()
        if vp <= 0:
            return
        other_cols = [c for c in (COL_CHECK, COL_SIZE, COL_DOWNLOADED,
                                  COL_INSTALL) if not self._tree.isColumnHidden(c)]
        others = sum(self._tree.columnWidth(c) for c in other_cols)
        target = vp - others
        hdr = self._tree.header()
        if target >= self._name_min:
            if target != self._tree.columnWidth(COL_NAME):
                hdr.resizeSection(COL_NAME, target)
            return

        hdr.resizeSection(COL_NAME, self._name_min)
        deficit = self._name_min + others - vp
        for col in reversed(other_cols):
            if deficit <= 0:
                break
            width = self._tree.columnWidth(col)
            take = min(max(0, width - self._column_mins[col]), deficit)
            if take:
                hdr.resizeSection(col, width - take)
                deficit -= take

    # -- column sorting ----------------------------------------------------
    def _on_header_sort_clicked(self, logical: int):
        key = _COL_TO_SORTKEY.get(logical)
        if key is None:
            return
        current, ascending = self._model.sort_state()
        if current == key:
            new_key, new_ascending = ((key, False) if ascending
                                      else (None, True))
        else:
            new_key, new_ascending = key, True
        self._model.set_sort(new_key, new_ascending)
        hdr = self._tree.header()
        if new_key is None:
            hdr.setSortIndicator(-1, Qt.AscendingOrder)
        else:
            order = (Qt.AscendingOrder if new_ascending
                     else Qt.DescendingOrder)
            hdr.setSortIndicator(logical, order)
        hdr.viewport().update()

    def sort_triangle_spec(self, logical: int):
        key = _COL_TO_SORTKEY.get(logical)
        if key is None:
            return None
        current, ascending = self._model.sort_state()
        return (current == key, ascending if current == key else True)

    # -- column visibility -------------------------------------------------
    def column_menu_items(self):
        return [
            (col, self._model.tr(COLUMNS[col]),
             not self._tree.isColumnHidden(col))
            for col in _TOGGLEABLE_COLUMNS
        ]

    def set_column_visible(self, col: int, visible: bool):
        if col not in _TOGGLEABLE_COLUMNS:
            return
        self._tree.setColumnHidden(col, not visible)
        if visible and self._tree.columnWidth(col) <= 0:
            self._tree.header().resizeSection(
                col, self._column_defaults.get(col, 90))
        self._update_download_progress_width()
        self._fit_name_to_width()
        self._tree.viewport().update()
        self._schedule_cache_geometry()
        self._save_column_visibility()

    def _save_column_visibility(self):
        if self._selection_source_id is not None:
            return
        from gui_qt.widgets import column_state
        hidden = {
            COLUMNS[col] for col in _TOGGLEABLE_COLUMNS
            if self._tree.isColumnHidden(col)
        }
        column_state.save_state(
            {}, [], hidden, None, True, section=_COLUMN_STATE_SECTION)

    def _restore_column_visibility(self):
        from gui_qt.widgets import column_state
        state = column_state.load_state(
            section=_COLUMN_STATE_SECTION, columns=COLUMNS)
        name_to_col = {COLUMNS[col]: col for col in _TOGGLEABLE_COLUMNS}
        for name in state["hidden"]:
            col = name_to_col.get(name)
            if col is not None:
                self._tree.setColumnHidden(col, True)

    # -- scan / filter ------------------------------------------------------
    def _game_name(self):
        try:
            return self.game_name_getter() if self.game_name_getter else None
        except Exception:
            return None

    def _cache_game_name(self):
        return self._selected_cache_game or self._game_name()

    def _show_cache_games(self, names: list[str]):
        active = self._game_name()
        if self._selected_cache_game not in names:
            self._selected_cache_game = None
        combo = self._cache_combo
        if names != [combo.itemData(i) for i in range(combo.count())]:
            combo.clear()
            for name in names:
                combo.addItem(name, name)
        combo.setCurrentIndex(combo.findData(self._cache_game_name()))
        combo.setToolTip(self.tr("Browse the {0} cache. Installs target {1}.").format(
            combo.currentText(), active) if names else "")

    def _on_cache_game_selected(self, index: int):
        name = self._cache_combo.itemData(index)
        if name and name != self._cache_game_name():
            self._selected_cache_game = name
            self.refresh()

    def _rescan(self):
        if not isValid(self._tree) or not isValid(self._model):
            return
        name = self._cache_game_name()
        if name != self._shown_game_name:
            # Don't offer the previous game's archives while this one is read.
            self._shown_game_name = name
            self._all_entries = []
            self._interrupted_downloads = []
            self._installed = dc.InstalledIndex()
            self._show_entries()
        if self._scan_running:
            self._scan_again = True
            return
        self._scan_running = True
        self._scan_again = False
        context = self._scan_context()
        scan_args = context[:4]

        def worker():
            from gui_qt.runtime.safe_emit import safe_emit
            result = None
            try:
                result = _scan(*scan_args)
            finally:
                safe_emit(self._scan_done, context, result)

        threading.Thread(target=worker, daemon=True, name="downloads-scan").start()

    def _scan_context(self) -> tuple:
        """What a scan depends on; a result for any other context is stale."""
        return (self._game_name(), self._selected_cache_game, *self._paths(),
                self._local_changes)

    def _on_scan_done(self, context, result):
        self._scan_running = False
        if not isValid(self._tree) or not isValid(self._model):
            return
        if context != self._scan_context():
            self._rescan()
            return
        if result is not None:
            self._show_cache_games(result.cache_names)
            self._shown_game_name = result.game_name
            self._set_watch_dirs(result.watch_dirs)
            self._hidden_paths = result.hidden_paths
            self._all_entries = result.entries
            self._interrupted_downloads = result.interrupted
            self._installed = result.installed
            self._show_entries()
        else:
            self._dirty = True
        if self._scan_again:
            self._rescan()

    def _show_entries(self):
        self._model.set_interrupted_downloads(self._interrupted_downloads)
        self._update_download_buttons_width()
        self.filetypes_changed.emit()
        self._apply()

    def _apply(self):
        if not isValid(self._tree) or not isValid(self._model):
            return
        installed = self._installed
        rows = dc.filter_entries(
            self._all_entries, installed,
            only_installed=self._only_installed,
            only_not_installed=self._only_not_installed,
            only_uninstalled=self._only_uninstalled,
            locations=frozenset(self._inc_locs) or None,
            locations_exclude=frozenset(self._exc_locs) or None,
            filetypes=frozenset(self._inc_exts) or None,
            filetypes_exclude=frozenset(self._exc_exts) or None,
            search=self._search,
            hidden_paths=frozenset(self._hidden_paths),
            show_hidden=self._show_hidden,
            keep_cache_header=True)
        self._model.set_rows(
            rows, installed, hidden_paths=frozenset(self._hidden_paths))
        self._schedule_uninstalled_expiry(installed.next_uninstalled_expiry)
        self.selection_changed.emit()

    def _schedule_uninstalled_expiry(self, expiry: float | None):
        self._uninstalled_timer.stop()
        if expiry is None:
            return
        delay_ms = max(1000, int((expiry - time.time()) * 1000) + 1000)
        self._uninstalled_timer.start(min(delay_ms, 2_147_483_647))

    # -- auto-refresh (filesystem watch) ------------------------------------
    def _paths(self) -> tuple[Path | None, Path | None]:
        """(staging, profile dir) for this tab's profile, or (None, None)."""
        try:
            if self.game is None or not self.game.is_configured():
                return None, None
            profile_dir = self.profile_dir or getattr(
                self.game, "_active_profile_dir", None)
            if profile_dir is None:
                return Path(self.game.get_effective_mod_staging_path()), None
            from Utils.mods.copy import resolve_target_staging
            profile_dir = Path(profile_dir)
            return Path(resolve_target_staging(self.game, profile_dir)), profile_dir
        except Exception:
            return None, None

    def _set_watch_dirs(self, wanted: set[str]):
        """Watch exactly *wanted* (existing dirs only)."""
        watched = set(self._watcher.directories())
        stale = watched - wanted
        if stale:
            self._watcher.removePaths(list(stale))
        add = wanted - watched
        if add:
            self._watcher.addPaths(list(add))

    def _on_dir_changed(self, _path):
        """A watched folder's contents changed. Re-scan only when the Downloads
        tab is visible (debounced); otherwise mark dirty for the next show."""
        if self._is_visible:
            self._watch_timer.start()
        else:
            self._dirty = True

    # -- filter spec / state ------------------------------------------------
    def filter_spec(self) -> list[dict]:
        return [
            {"title": "By status", "type": "checks",
             "two_state_keys": {"show_hidden"}, "items": [
                ("only_installed", "Show only installed", True),
                ("only_not_installed", "Show only not installed", True),
                ("only_uninstalled", "Show only uninstalled", True),
                ("show_hidden", "Show hidden archives", True),
            ]},
            {"title": "By location", "type": "dynamic", "id": "locations"},
            {"title": "By file type", "type": "dynamic", "id": "filetypes"},
        ]

    def apply_filter_state(self, state: dict):
        self._only_installed = state.get("only_installed", 0)
        self._only_not_installed = state.get("only_not_installed", 0)
        self._only_uninstalled = state.get("only_uninstalled", 0)
        self._show_hidden = state.get("show_hidden", 0) == 1
        self._inc_exts = set(state.get("filetypes") or ())
        self._exc_exts = set(state.get("filetypes_exclude") or ())
        self._inc_locs = set(state.get("locations") or ())
        self._exc_locs = set(state.get("locations_exclude") or ())
        self._apply()

    def filetype_items(self) -> list[tuple]:
        items = sorted(dc.filetype_counts(self._all_entries).items())
        return [(ext or "(none)", ext or "(no ext)", n) for ext, n in items]

    def location_items(self) -> list[tuple]:
        return dc.location_options(self._all_entries, self._cache_game_name())

    # -- search -------------------------------------------------------------
    def _on_search(self, text: str):
        self._search = (text or "").strip().casefold()
        t = getattr(self, "_search_timer", None)
        if t is None:
            t = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(150)
            t.timeout.connect(self._apply)
            self._search_timer = t
        t.start()

    # -- selection / install ------------------------------------------------
    def set_active_downloads(self, downloads: list[tuple]):
        if not isValid(self._model) or not isValid(self._tree):
            return
        self._model.set_active_downloads(downloads)
        self._update_download_buttons_width()

    def hide_interrupted_download(self, metadata_path: Path):
        self._local_changes += 1
        self._interrupted_downloads = [
            item for item in self._interrupted_downloads
            if item.metadata_path != metadata_path]
        self._model.set_interrupted_downloads(self._interrupted_downloads)
        self._update_download_buttons_width()

    def _update_download_buttons_width(self):
        if not isValid(self._tree) or not isValid(self._model):
            return
        self._update_download_progress_width()
        paired = (any(entry.pausable for entry in self._model._active_downloads)
                  or bool(self._interrupted_downloads))
        if paired != self._has_paired_buttons:
            hdr = self._tree.header()
            if paired:
                self._install_width_before_pair = self._tree.columnWidth(COL_INSTALL)
                self._column_mins[COL_INSTALL] = _INSTALL_PAIR_WIDTH
                hdr.resizeSection(COL_INSTALL, max(
                    self._install_width_before_pair, _INSTALL_PAIR_WIDTH))
            else:
                self._column_mins[COL_INSTALL] = self._column_defaults[COL_INSTALL]
                hdr.resizeSection(COL_INSTALL, self._install_width_before_pair)
            self._has_paired_buttons = paired
            self._fit_name_to_width()

    def _update_download_progress_width(self):
        active = self._model._active_downloads
        interrupted = self._model._interrupted_downloads
        hdr = self._tree.header()
        if not active and not interrupted:
            if self._downloaded_width_before_progress is not None:
                self._column_mins[COL_DOWNLOADED] = self._downloaded_min
                hdr.resizeSection(COL_DOWNLOADED, self._downloaded_width_before_progress)
                self._downloaded_width_before_progress = None
                self._fit_name_to_width()
            return
        if self._tree.isColumnHidden(COL_DOWNLOADED):
            return

        from PySide6.QtGui import QFont, QFontMetrics
        from gui_qt.downloads.delegate import FONT_PX
        font = QFont()
        font.setPixelSize(FONT_PX)
        metrics = QFontMetrics(font)
        count = len(active) + bool(active) + len(interrupted) + bool(interrupted)
        required = max(
            metrics.horizontalAdvance(
                self._model.data(self._model.index(row, COL_DOWNLOADED)) or "") + 12
            for row in range(count))
        width = self._tree.columnWidth(COL_DOWNLOADED)
        if self._downloaded_width_before_progress is None:
            self._downloaded_width_before_progress = width
        self._column_mins[COL_DOWNLOADED] = max(
            self._column_mins[COL_DOWNLOADED], required)
        if width < self._column_mins[COL_DOWNLOADED]:
            hdr.resizeSection(COL_DOWNLOADED, self._column_mins[COL_DOWNLOADED])
            self._fit_name_to_width()

    def _on_cancel_download(self, key: str):
        if self.on_cancel_download is not None:
            self.on_cancel_download(key)

    def _on_pause_download(self, key: str):
        if self.on_pause_download is not None:
            self.on_pause_download(key)

    def _on_resume_download(self, key: str):
        if self.on_resume_download is not None:
            self.on_resume_download(key)

    def _on_row_install(self, path: Path):
        if self.on_install is not None:
            self.on_install([str(path)])

    def _on_toggle_section(self, header_row: int):
        # Select all if not all selected; else deselect all.
        n = self._model.rowCount()
        j = header_row + 1
        all_on = True
        any_row = False
        while j < n:
            e = self._model.entry(j)
            if e is None or e.is_section_header:
                break
            if e.path is not None:
                any_row = True
                if e.path not in self._model.checked:
                    all_on = False
            j += 1
        self._model.set_section_checked(header_row, not (any_row and all_on))
        self.selection_changed.emit()

    def checked_count(self) -> int:
        return self._model.checked_count()

    def checked_paths(self) -> list[str]:
        return [str(p) for p in self._model.checked_paths()]

    def clear_checks(self):
        self._model.clear_checks()
        self.selection_changed.emit()

    def selected_all_hidden(self, paths=None) -> bool:
        paths = self._model.checked_paths() if paths is None else paths
        return bool(paths) and all(
            archive_path_key(path) in self._hidden_paths for path in paths)

    def set_selected_hidden(self, hidden: bool, paths=None) -> int:
        paths = self._model.checked_paths() if paths is None else paths
        if not paths:
            return 0
        keys = {archive_path_key(path) for path in paths}
        updated = set(self._hidden_paths)
        before = len(updated)
        if hidden:
            updated.update(keys)
            changed = len(updated) - before
        else:
            updated.difference_update(keys)
            changed = before - len(updated)
        save_hidden_archive_paths(updated)
        self._local_changes += 1
        self._hidden_paths = updated
        self._model.clear_checks()
        self._apply()
        return changed

    def install_selected(self):
        paths = self.checked_paths()
        if paths and self.on_install is not None:
            self.on_install(paths)

    def move_selected(self):
        paths = self.checked_paths()
        if paths and self.on_move is not None:
            self.on_move(paths)

    def remove_selected(self):
        paths = self.checked_paths()
        if paths and self.on_remove is not None:
            self.on_remove(paths)
