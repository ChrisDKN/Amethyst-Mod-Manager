"""Modlist view - QTreeView + ModListModel + ModRowDelegate.

Internal-move drag-reorder (model.beginMoveRows preserves selection/scroll);
TkStyleHeader owns column resizing; column state persists via column_state.
"""

from __future__ import annotations

from time import perf_counter

from gui_qt.runtime.row_flags import row_flags

# Crash-proof diagnostic prints (Flatpak stdout can raise BrokenPipeError and
# kill worker threads). See Utils.app_log.safe_print.
from Utils.app_log import safe_print as print  # noqa: A004
from Utils.diagnostics import performance as perftrace

from PySide6.QtCore import Qt, QTimer, QRect, QPoint, QCoreApplication, QEvent
from PySide6.QtGui import QPainter, QColor, QPen, QAction
from PySide6.QtWidgets import (
    QTreeView, QAbstractItemView, QToolButton,
    QStyleOptionViewItem, QToolTip,
)

from gui_qt.modlist.model import (
    ModListModel, COLUMNS, COL_NAME, COL_CATEGORY, COL_PRIORITY, COL_FLAGS,
    COL_CONFLICTS, COL_INSTALLED, COL_VERSION, COL_AUTHOR, COL_SIZE,
    COL_NEXUS_MOD_ID, COL_NEXUS_FILE_ID, COL_CONTENT, COL_UPDATED,
    FlagsRole, HighlightRole,
)
from gui_qt.modlist.delegate import ModRowDelegate, ROW_H, SEP_H
from gui_qt.widgets import column_state
from gui_qt.widgets.tree_header import TkStyleHeader
from gui_qt.widgets.menus import _StayOpenMenu
from gui_qt.runtime.shortcuts import binding_matches_mouse
from gui_qt.appearance.theme import bind_theme, _c


# Per-column default width + minimum (design px), mirroring the Tk app's
# _layout_columns data_defaults / data_mins. Name auto-fills the leftover.
COL_DEFAULTS = {
    COL_CATEGORY: 120, COL_FLAGS: 70, COL_CONFLICTS: 95, COL_INSTALLED: 120,
    COL_VERSION: 90, COL_AUTHOR: 110, COL_PRIORITY: 75, COL_SIZE: 85,
    COL_NEXUS_MOD_ID: 105, COL_NEXUS_FILE_ID: 105, COL_CONTENT: 200,
    COL_UPDATED: 120,
}
COL_MINS = {
    COL_NAME: 120, COL_CATEGORY: 90, COL_FLAGS: 60, COL_CONFLICTS: 90,
    COL_INSTALLED: 116, COL_VERSION: 80, COL_AUTHOR: 80, COL_PRIORITY: 70,
    COL_SIZE: 70,
    COL_NEXUS_MOD_ID: 90, COL_NEXUS_FILE_ID: 90, COL_CONTENT: 90,
    COL_UPDATED: 116,
}
NAME_MIN = COL_MINS[COL_NAME]

# MIME type for archive paths dragged from the Downloads tab (newline-joined,
# utf-8). Dropping them on the modlist installs at the drop position.
ARCHIVE_DROP_MIME = "application/x-amethyst-archive-paths"

# Columns hidden by default on a fresh INI. Category, Installed, Size, Author,
# and the Nexus identity columns remain opt-in.
_FIRST_RUN_HIDDEN = {
    COL_CATEGORY, COL_INSTALLED, COL_AUTHOR, COL_SIZE,
    COL_NEXUS_MOD_ID, COL_NEXUS_FILE_ID, COL_CONTENT,
    COL_UPDATED,
}

# Order the column show/hide menu lists its entries in. COLUMNS itself is
# append-only (its indices are the persistence keys), so a new column always
# lands last there - this decouples how the menu reads from how it's stored.
# Any column missing here falls back to its COLUMNS position.
_COL_MENU_ORDER = (
    COL_CATEGORY, COL_FLAGS, COL_CONFLICTS, COL_INSTALLED, COL_UPDATED, COL_VERSION,
    COL_AUTHOR, COL_PRIORITY, COL_SIZE, COL_CONTENT,
    COL_NEXUS_MOD_ID, COL_NEXUS_FILE_ID,
)

# Show the column list as one scrollable checklist past this many entries, so
# the quick filters and "Clear all filters" below it stay on screen (same trick
# the game selector uses once its game list outgrows the menu).
_COL_SCROLL_AFTER = 7

# Same for the status filters, which are all listed rather than half-hidden in
# a submenu. Separate knob: the two lists sit in one menu, so their heights are
# tuned against each other, not shared.
_FILTER_SCROLL_AFTER = 7

# Header column → sort key (Tk _DATA_COL_SORT_KEYS; keys persisted by name via
# column_state's sort_col, which stores the COLUMNS display name).
_COL_TO_SORTKEY = {
    COL_NAME: "name", COL_CATEGORY: "category", COL_FLAGS: "flags",
    COL_CONFLICTS: "conflicts", COL_INSTALLED: "installed",
    COL_VERSION: "version", COL_AUTHOR: "author", COL_PRIORITY: "priority",
    COL_SIZE: "size", COL_NEXUS_MOD_ID: "nexus_mod_id",
    COL_NEXUS_FILE_ID: "nexus_file_id", COL_CONTENT: "content",
    COL_UPDATED: "updated",
}


def merge_partners(names, maps, exact_for):
    """Return ``(higher, lower, bsa_higher, bsa_lower)`` for *names*.

    *maps* is ``(overrides, overridden_by, bsa_overrides, bsa_overridden_by)``,
    each a ``dict[str, set[str]]``.  *exact_for(name)* returns the mod's
    ``ConflictPartners``, or None when they are not available.

    ``higher`` holds the mods that *names* beat (loose and archive), ``lower``
    the mods that beat them; the ``bsa_*`` sets are archive-only.  Each set is
    the union of the map entries and the exact partners.
    """
    ov, ob, bov, bob = maps
    higher: set[str] = set()
    lower: set[str] = set()
    bsa_higher: set[str] = set()
    bsa_lower: set[str] = set()
    for n in names:
        p = exact_for(n)
        if p is not None:
            higher |= p.loose_beats | p.archive_beats
            lower |= p.loose_beaten_by | p.archive_beaten_by
            bsa_higher |= p.archive_beats
            bsa_lower |= p.archive_beaten_by
        higher |= ov.get(n, set()) | bov.get(n, set())
        lower |= ob.get(n, set()) | bob.get(n, set())
        bsa_higher |= bov.get(n, set())
        bsa_lower |= bob.get(n, set())
    return higher, lower, bsa_higher, bsa_lower


class ModListView(QTreeView):
    def _refresh_plugin_columns(self):
        self._restoring = True
        try:
            for col, (_key, _label, spec) in enumerate(
                    self.model()._plugin_columns, len(self.model().builtin_columns)):
                self.setColumnWidth(col, spec.width)
            self._restore_column_state()
            key, ascending = self.model().sort_state()
            col = next((c for c in range(self.model().columnCount())
                        if self.model().column_sort_key(c, _COL_TO_SORTKEY) == key), -1) if key else -1
            self.header().setSortIndicator(col, Qt.AscendingOrder if ascending else Qt.DescendingOrder)
        finally:
            self._restoring = False
        self._fit_name_to_width()

    def __init__(self, model: ModListModel, parent=None, *, persist_view=True):
        super().__init__(parent)
        self.persist_view = persist_view
        self.on_open_as_tab = None
        self.modlist_drag = None
        self.setModel(model)
        from gui_qt.runtime.plugin_selection import bind_selection
        bind_selection(self, self, "modlist", "modlist" if persist_view else "modlist_tab")
        model.plugin_columns_changed.connect(self._refresh_plugin_columns)
        self.setItemDelegate(ModRowDelegate(self))

        self.setRootIsDecorated(False)        # flat list, not a tree
        # Use Qt's large-list fast path while both delegate row sizes match.
        self.setUniformRowHeights(ROW_H == SEP_H)
        self.setAlternatingRowColors(False)   # delegate paints zebra itself
        self.setMouseTracking(True)
        self.setExpandsOnDoubleClick(False)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self._perf_resize_paint_pending = False
        # (row, column) of the clickable Version/Priority number under the
        # cursor, so the delegate can tint that one cell's text like a link.
        self._hover_action_cell: tuple[int, int] | None = None

        # Custom drag-reorder (NOT Qt InternalMove): we drive the reorder by
        # hand so separators (spanned rows) drag correctly and autoscroll near
        # the edges is fast/continuous like the Tk app. See _press/_move/_release.
        self.setDragDropMode(QAbstractItemView.NoDragDrop)
        self.setDragEnabled(False)
        # Retain native archive-drop support alongside the in-app mouse drag.
        self.setAcceptDrops(True)
        self.on_archives_dropped = None   # callback(paths, slot, separator)
        self._extern_drop = False         # an archive drag is over the view
        self._archive_drop_separator = None

        # Drag state.
        self._drag_rows: list[int] = []   # source rows being carried (block)
        self._drag_active = False
        self._press_row = -1
        self._press_pos = None
        self._separator_control_press: tuple[int, str] | None = None
        # Shift-click range locking: remember the last separator row whose lock
        # box was clicked and whether that click locked (True) or unlocked it,
        # so a following shift-click applies the same action across the range.
        self._lock_anchor_row = -1
        self._lock_range_locking = True
        self._drop_slot = -1              # insertion row for the drop indicator
        self._drop_collapsed_sep = -1
        self._drop_group = None
        self._drop_group_end = None
        self._group_end_markers: dict[int, str] = {}
        self._DRAG_THRESHOLD = 6          # px before a press becomes a drag

        # Continuous autoscroll while dragging near an edge (Tk cadence).
        self._scroll_zone = 40            # px from edge that triggers scroll
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setInterval(16)   # ~60fps, smooth + fast
        self._scroll_timer.timeout.connect(self._autoscroll_tick)
        self._last_mouse_y = 0

        # Right-click context menu.
        self.staging_dir = None   # set by the window for Open-folder
        self.game = None          # set by the window (for full mod removal)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)

        # Separator state persistence (profile dir set by the window on reload).
        self.profile_dir = None
        # Rows hidden by the filter side panel / search box (unioned with the
        # collapse hiding). _searching = a non-empty query is active (collapse
        # is then bypassed so matches inside collapsed separators show).
        self._filter_hidden: set[int] = set()
        self._search_hidden: set[int] = set()
        self._searching: bool = False
        # Conflict results normally arrive as a full snapshot first, but a
        # restored Filegraph profile can legitimately publish an incremental
        # delta as its first UI update.  Keep the four partner maps valid from
        # construction so that path does not abort the rest of snapshot
        # publication (Plugins, Filters, Data, and FOMOD dependency state).
        self._overrides: dict[str, set[str]] = {}
        self._overridden_by: dict[str, set[str]] = {}
        self._bsa_overrides: dict[str, set[str]] = {}
        self._bsa_overridden_by: dict[str, set[str]] = {}
        # Latest Filegraph snapshot for MO2-style exact conflict partners;
        # None means fall back to the chain-edge maps only. Cache is keyed by
        # (snapshot generation, mod name) and dropped on every new snapshot.
        self._conflict_snapshot = None
        self._exact_partner_cache: dict = {}
        # Last hidden-row set actually applied via setRowHidden - lets
        # apply_collapse touch only the delta. Row indices go stale on any
        # structural change, so drop the cache there.
        self._applied_hidden: set[int] | None = None
        self._stripe_parity: bytearray | None = None

        def _drop_applied(*_a):
            self._applied_hidden = None
            self._stripe_parity = None
        for sig in (model.modelReset, model.rowsInserted, model.rowsRemoved,
                    model.rowsMoved, model.layoutChanged):
            sig.connect(_drop_applied)
        for sig in (model.modelAboutToBeReset, model.layoutAboutToBeChanged,
                    model.rowsAboutToBeInserted, model.rowsAboutToBeRemoved,
                    model.rowsAboutToBeMoved):
            sig.connect(self._end_drag)
            sig.connect(self._end_extern_drop)
        # A sort rebuild reorders rows in place (layoutChanged) - separator
        # spanning + collapse hiding are row-indexed, so re-apply both.
        # Connected AFTER _drop_applied so the hidden-set cache is clear first.
        model.layoutChanged.connect(self._on_model_layout_changed)
        model.modelReset.connect(self._on_model_layout_changed)
        # A fast-path insert (add_separator/insert_mod) emits rowsInserted, not
        # layoutChanged - re-apply spanning so a new separator's lock box jumps
        # to the far right immediately instead of only after the next move.
        model.rowsInserted.connect(self._on_model_layout_changed)
        model.groups_changed.connect(self._on_model_layout_changed)
        model.shared_state_changed.connect(self.viewport().update)
        self.doubleClicked.connect(self._on_double_click)

        self._restoring = True
        self._configure_header()
        self._restore_column_state()
        self.apply_default_priority_mode()
        self._restoring = False

        # Persist on user changes (debounced to coalesce drag-resize bursts).
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self._save_column_state)
        h = self.header()
        # sectionResized is handled by _on_section_resized (which saves);
        # only moves + sort-indicator need a direct save hook here.
        h.sectionMoved.connect(self._on_section_moved)
        h.sortIndicatorChanged.connect(lambda *a: self._schedule_save())

        # Sticky separator header: the separator governing the topmost visible
        # rows stays pinned to the viewport top while its group scrolls under
        # it. Pixel-scrolling blits the viewport, which would smear the pinned
        # band - repaint the top strip on every scroll step.
        self._sticky_press: tuple[int, str | None] | None = None
        sb = self.verticalScrollBar()
        self._last_vscroll = sb.value()
        sb.valueChanged.connect(self._on_vscroll)

        # Marker strip: a coloured-tick gutter beside the scrollbar showing
        # highlighted/conflicting rows (Tk parity). Shared with the plugins panel.
        from gui_qt.widgets.marker_strip import install_marker_strip
        install_marker_strip(self, HighlightRole)
        self._reposition_marker_strip()
        bind_theme(self, roles={"TEXT_MAIN"})
        self._on_model_layout_changed()

    def capture_position(self):
        root = self.rootIndex()
        rows = [r for r in range(self.model().rowCount())
                if not self.isRowHidden(r, root)]
        top = next((r for r in rows
                    if self.visualRect(self.model().index(r, 0)).bottom() >= 0
                    and not self.visualRect(self.model().index(r, 0)).isEmpty()), None)
        if top is None:
            return None
        names = [self.model().entry(r).name for r in rows]
        return (names, rows.index(top),
                self.visualRect(self.model().index(top, 0)).top(),
                {self.model().entry(index.row()).name
                 for index in self.selectionModel().selectedRows()})

    def restore_position(self, position):
        if position is None:
            return
        names, at, offset, selected = position
        from PySide6.QtCore import QItemSelection, QItemSelectionModel
        selection = self.selectionModel()
        current = {self.model().entry(i.row()).name for i in selection.selectedRows()}
        if current != selected:
            items = QItemSelection()
            for r, entry in enumerate(self.model()._entries):
                if entry.name in selected:
                    items.select(self.model().index(r, 0), self.model().index(r, self.model().columnCount() - 1))
            blocked = selection.blockSignals(True)
            try:
                selection.select(items, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
            finally:
                selection.blockSignals(blocked)
        rows = {e.name: r for r, e in enumerate(self.model()._entries)
                if not self.isRowHidden(r, self.rootIndex())}
        candidates = [names[at]]
        for distance in range(1, len(names)):
            if at + distance < len(names):
                candidates.append(names[at + distance])
            if at - distance >= 0:
                candidates.append(names[at - distance])
        row = next((rows[name] for name in candidates if name in rows), None)
        if row is None:
            return
        self.doItemsLayout()
        index = self.model().index(row, 0)
        self.scrollTo(index, QAbstractItemView.PositionAtTop)
        bar = self.verticalScrollBar()
        bar.setValue(bar.value() + self.visualRect(index).top() - offset)

    def set_hide_endorsed_flag(self, hidden: bool) -> None:
        delegate = self.itemDelegate()
        if isinstance(delegate, ModRowDelegate):
            delegate.set_hide_endorsed_flag(hidden)

    def refresh_theme(self, palette: dict) -> None:
        btn = getattr(self, "_col_menu_btn", None)
        if btn is not None:
            from gui_qt.appearance.icons import icon
            btn.setIcon(icon("eye1_white.png", 16,
                             color=_c(palette, "TEXT_MAIN")))
        self.viewport().update()
        self.header().viewport().update()

    def _reposition_marker_strip(self):
        from gui_qt.widgets.marker_strip import reposition_marker_strip
        reposition_marker_strip(self)

    def _on_model_layout_changed(self, *_a):
        """Row order changed in place (sort applied/cleared/re-derived) - the
        spanning + hidden-row state is row-indexed and must be re-applied."""
        self._apply_separator_spanning()
        self.apply_collapse()
        if self.model().flat_sort_active:
            from PySide6.QtCore import QItemSelectionModel
            selection = self.selectionModel()
            for index in selection.selectedRows():
                entry = self.model().entry(index.row())
                if entry.is_group_header or self._is_real_separator(index.row()):
                    selection.select(index, QItemSelectionModel.Deselect
                                     | QItemSelectionModel.Rows)
        self.viewport().update()

    # ---- column-sort header clicks -----------------------------------------
    def _on_header_sort_clicked(self, logical: int):
        """Priority toggles away from the default; other columns cycle
        ascending → descending → clear."""
        key = self.model().column_sort_key(logical, _COL_TO_SORTKEY)
        if key is None:
            return
        m = self.model()
        cur, asc = m.sort_state()
        if key == "priority":
            new = ((None, True) if cur == "priority"
                   else ("priority", not m.default_priority_reversed))
        elif cur == key:
            new = (key, False) if asc else (None, True)
        else:
            new = (key, True)
        self._apply_sort(logical, *new)

    def apply_default_priority_mode(self):
        from Utils.ui.config import load_default_priority_mode
        self.model().set_default_priority_mode(
            load_default_priority_mode() == "reversed")
        self._apply_sort(COL_PRIORITY, None, True)

    def _apply_sort(self, logical: int, key: str | None, ascending: bool):
        m = self.model()
        m.set_sort(key, ascending)
        h = self.header()
        if key is None:
            h.setSortIndicator(-1, Qt.AscendingOrder)
        else:
            h.setSortIndicator(logical, Qt.AscendingOrder if ascending
                               else Qt.DescendingOrder)
        h.viewport().update()   # repaint the custom sort triangles
        self._schedule_save()

    def sort_triangle_spec(self, logical: int):
        """TkStyleHeader hook: (active, ascending) for the sort triangle on
        *logical*, or None for a non-sortable section. Inactive columns show a
        dim ascending hint; the active column shows the real direction."""
        key = self.model().column_sort_key(logical, _COL_TO_SORTKEY)
        if key is None:
            return None
        cur, asc = self.model().sort_state()
        if cur == key:
            return (True, asc)
        return (False, True)

    def _configure_header(self):
        # Custom Tk-style header: owns all resizing (boundary drag moves the
        # line between two columns, total constant, no overflow). All sections
        # Fixed so Qt never auto-resizes.
        h = TkStyleHeader(self, COL_MINS, COL_DEFAULTS)
        self.setHeader(h)
        # QTreeView.setHeader() re-configures the header and resets clickable
        # to follow setSortingEnabled (off - we drive the sort by hand), so
        # re-enable it AFTER installing or sectionClicked never fires.
        h.setSectionsClickable(True)
        h.setMinimumSectionSize(min(COL_MINS.values()))
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # Column sorting is driven by hand (NOT setSortingEnabled - Qt's model
        # sort can't express the Tk semantics: separators anchored, mods
        # sorted within their group, reverse-priority layout). Header clicks
        # cycle the sort; the model derives the display order. The native
        # indicator stays hidden - TkStyleHeader paints a triangle on EVERY
        # sortable column (accent-blue on the active one) via
        # sort_triangle_spec below; setSortIndicator still tracks the state
        # for persistence.
        h.setSortIndicatorShown(False)
        h.setSortIndicator(-1, Qt.AscendingOrder)
        h.sectionClicked.connect(self._on_header_sort_clicked)
        for col, w in COL_DEFAULTS.items():
            self.setColumnWidth(col, w)
        self._fitting = False
        h.sectionResized.connect(lambda *a: self._schedule_save())
        self._build_column_menu_button(h)

    # ---- column show/hide menu (eye button, aligned over the checkboxes) --
    def _build_column_menu_button(self, header):
        """A small eye button pinned to the LEFT of the Mod Name column header,
        centred over the row checkbox column below; opens a checkable menu to
        show/hide each toggleable column (Name always stays)."""
        from gui_qt.appearance.theme import active_palette, _c
        from gui_qt.appearance.icons import icon
        from PySide6.QtCore import QSize
        btn = QToolButton(header)
        # Tint the eye glyph to the theme foreground so it reads in both light
        # and dark modes (the white PNG is invisible on the light header).
        btn.setIcon(icon("eye1_white.png", 16, color=_c(active_palette(), "TEXT_MAIN")))
        btn.setIconSize(QSize(16, 16))
        btn.setCursor(Qt.ArrowCursor)
        btn.setFocusPolicy(Qt.NoFocus)
        btn.setAutoRaise(True)
        btn.setToolTip(self.tr("Show / Hide columns"))
        # Opaque header-coloured background so it sits cleanly over the Mod Name
        # header text; hover/press come from the global QToolButton QSS.
        bg = _c(active_palette(), "BG_HEADER")
        btn.setStyleSheet(
            f"QToolButton {{ background: {bg}; border: none; padding: 0px; }}")
        btn.clicked.connect(self._show_column_menu)
        self._col_menu_btn = btn
        # Callback the window sets so enabling Size can trigger a size scan.
        self.on_sizes_requested = None
        # Hooks the window sets for the quick-filter menu items: on_quick_filter
        # (key, 0|1) applies the filter; quick_filter_state(key)->int reads the
        # current tri-state so the menu shows the right check marks.
        self.on_quick_filter = None
        self.quick_filter_state = None
        self.quick_filter_enabled = None
        # filters_active() -> bool and on_clear_filters() back the menu's
        # "Clear all filters" entry (both wired by the window).
        self.filters_active = None
        self.on_clear_filters = None
        self._position_column_menu_button()
        btn.show()

    _COL_BTN_W = 26

    def _position_column_menu_button(self):
        btn = getattr(self, "_col_menu_btn", None)
        if btn is None:
            return
        from gui_qt.modlist.delegate import CHECK_BOX
        h = self.header()
        # Centre the button on the row checkbox column below it: the delegate
        # draws each checkbox at (col_left + 10, …) with width CHECK_BOX.
        col_left = h.sectionViewportPosition(COL_NAME)
        cb_center = col_left + 10 + CHECK_BOX // 2
        x = cb_center - self._COL_BTN_W // 2
        btn.setGeometry(max(0, x), 0, self._COL_BTN_W, h.height())
        btn.raise_()

    def _add_quick_filter_action(self, menu, key: str, label: str):
        """Add one checkable quick-filter action to `menu`. Checked = the
        filter is in include-mode (state 1); toggling drives the shared state."""
        get = getattr(self, "quick_filter_state", None)
        a = QAction(label, menu)
        a.setCheckable(True)
        a.setChecked(callable(get) and get(key) == 1)
        a.toggled.connect(lambda checked, k=key: self._on_quick_filter(k, checked))
        menu.addAction(a)

    def _column_menu_entries(self):
        """(col, translated label, visible) for every toggleable column, in
        _COL_MENU_ORDER. Name is omitted - it's always shown."""
        rest = [c for c in range(self.model().columnCount())
                if c != COL_NAME and c not in _COL_MENU_ORDER]
        out = []
        for col in list(_COL_MENU_ORDER) + rest:
            if col == COL_NAME or col >= self.model().columnCount():
                continue
            # Same translated label as the header (registered under ModListModel).
            out.append((col,
                        self.model().column_label(col),
                        not self.isColumnHidden(col)))
        return out

    def _fill_column_checklist(self, menu, entries):
        """Put the column toggles in one scrollable checklist so the filters
        below them stay reachable. Reuses the filter menu's checklist widget -
        same look, same click-anywhere-toggles behaviour, menu stays open."""
        from PySide6.QtWidgets import QWidgetAction
        from gui_qt.widgets.filter_menu_button import _CheckList, _checklist_qss

        lst = _CheckList(menu, lambda col, on: self._set_column_visible(col, on))
        lst.setStyleSheet(_checklist_qss())
        for col, label, visible in entries:
            lst.add_entry(col, label, visible)
        row_h = lst.sizeHintForRow(0) or 22
        lst.setFixedHeight(row_h * _COL_SCROLL_AFTER + 4)
        sbar_w = lst.verticalScrollBar().sizeHint().width()
        lst.setMinimumWidth(lst.sizeHintForColumn(0) + sbar_w + 40)
        wa = QWidgetAction(menu)
        wa.setDefaultWidget(lst)
        menu.addAction(wa)

    def _status_filter_entries(self):
        """(key, translated label, active) for every "By status" filter.

        The four most-used ones lead so the common case is reachable without
        scrolling; the rest follow in STATUS_FILTERS order. Every filter is
        listed - no submenu - because a scrollable list can hold them all.
        """
        from gui_qt.modlist.filter import STATUS_FILTERS
        get = getattr(self, "quick_filter_state", None)
        enabled = getattr(self, "quick_filter_enabled", None)

        def _usable(key):
            # A filter the active game can't answer (BSA archives on a game with
            # no archive formats) would just hide every row - don't offer it.
            return not callable(enabled) or enabled(key)
        # Short labels for the promoted four (the panel's wordier names read
        # badly at the top of a menu).
        promoted = (
            ("filter_show_enabled", self.tr("Enabled")),
            ("filter_show_disabled", self.tr("Disabled")),
            ("filter_hide_separators", self.tr("Hide separators")),
            # Already translated under FilterSidePanel (it's a STATUS_FILTERS
            # label) - reuse that entry rather than minting a ModListView copy.
            ("filter_has_updates",
             QCoreApplication.translate("FilterSidePanel", "Mods with updates")),
        )
        lead = {key for key, _label in promoted}
        out = [(key, label, callable(get) and get(key) == 1)
               for key, label in promoted if _usable(key)]
        for key, label in STATUS_FILTERS:
            if key in lead or not _usable(key):
                continue
            # STATUS_FILTERS labels are registered for translation under the
            # FilterSidePanel context (see filter_panel._TR_MARKERS).
            out.append((key,
                        QCoreApplication.translate("FilterSidePanel", label),
                        callable(get) and get(key) == 1))
        return out

    def _fill_filter_checklist(self, menu, entries):
        """Put every status filter in one scrollable checklist, so they're all
        visible without a submenu. Same widget as the column list above."""
        from PySide6.QtWidgets import QWidgetAction
        from gui_qt.widgets.filter_menu_button import _CheckList, _checklist_qss

        lst = _CheckList(menu, lambda key, on: self._on_quick_filter(key, on))
        lst.setStyleSheet(_checklist_qss())
        for key, label, active in entries:
            lst.add_entry(key, label, active)
        # Kept so "Clear all filters" can untick the rows the user is still
        # looking at - the menu doesn't close, so nothing else would.
        self._filter_check_list = lst
        row_h = lst.sizeHintForRow(0) or 22
        lst.setFixedHeight(row_h * _FILTER_SCROLL_AFTER + 4)
        sbar_w = lst.verticalScrollBar().sizeHint().width()
        lst.setMinimumWidth(lst.sizeHintForColumn(0) + sbar_w + 40)
        wa = QWidgetAction(menu)
        wa.setDefaultWidget(lst)
        menu.addAction(wa)

    def _show_column_menu(self):
        menu = _StayOpenMenu(self)
        entries = self._column_menu_entries()
        if len(entries) > _COL_SCROLL_AFTER:
            self._fill_column_checklist(menu, entries)
        else:
            for col, label, visible in entries:
                a = QAction(label, menu)
                a.setCheckable(True)
                a.setChecked(visible)
                a.toggled.connect(
                    lambda checked, c=col: self._set_column_visible(c, checked))
                menu.addAction(a)
        # Quick modlist filters - a faster way to apply the "By status" filters
        # from the Filters panel. These drive the same filter state, so the
        # panel checkboxes stay in sync (the window wires on_quick_filter).
        menu.addSeparator()
        entries = self._status_filter_entries()
        if len(entries) > _FILTER_SCROLL_AFTER:
            self._fill_filter_checklist(menu, entries)
        else:
            for key, label, _on in entries:
                self._add_quick_filter_action(menu, key, label)
        # Same escape hatch the Filters panel header offers - reachable without
        # opening the panel. Greyed while nothing is filtered.
        #
        # The menu stays open across toggles, so its enabled state can't be
        # decided once at build time: ticking a filter in the list above has to
        # light it up immediately. _sync_clear_action re-reads filters_active()
        # after every toggle (and clearing greys it back out).
        from gui_qt.runtime.plugin_filters import add_filter_menu
        add_filter_menu(self, menu)
        clear = QAction(self.tr("Clear all filters"), menu)
        clear.triggered.connect(self._on_clear_filters)
        menu.addAction(clear)
        if self.on_open_as_tab is not None:
            open_tab = menu.addAction(self.tr("Open as tab"))
            open_tab.triggered.connect(self.on_open_as_tab)
        self._clear_action = clear
        self._sync_clear_action()
        btn = self._col_menu_btn
        menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))
        # The menu and its widgets die with exec() - drop the references so a
        # later call can't touch deleted C++ objects.
        self._clear_action = None
        self._filter_check_list = None

    def _sync_clear_action(self):
        """Enable "Clear all filters" iff something is filtered right now.

        Called after every in-menu toggle - the menu outlives each change, so a
        build-time snapshot would leave the entry greyed out until reopened."""
        act = getattr(self, "_clear_action", None)
        if act is None:
            return
        try:
            act.setEnabled(self._any_filters_active())
        except RuntimeError:
            self._clear_action = None   # menu (and its actions) already gone

    def _any_filters_active(self):
        from gui_qt.runtime.plugin_filters import plugin_filters_active
        return bool(callable(self.filters_active) and self.filters_active() or plugin_filters_active(self))

    def _on_clear_filters(self):
        from gui_qt.runtime.plugin_filters import clear_plugin_filters
        clear_plugin_filters(self)
        cb = getattr(self, "on_clear_filters", None)
        if callable(cb):
            cb()
        self._reset_filter_checks()
        self._sync_clear_action()

    def _reset_filter_checks(self):
        """Untick every row of the open status-filter checklist.

        Clearing happens while the menu is still on screen, so the rows would
        otherwise keep showing ticks for filters that are no longer applied."""
        lst = getattr(self, "_filter_check_list", None)
        if lst is None:
            return
        try:
            for row in range(lst.count()):
                lst.item(row).setCheckState(Qt.Unchecked)
        except RuntimeError:
            self._filter_check_list = None   # menu already destroyed

    def _on_quick_filter(self, key: str, on: bool):
        # State 1 = include-mode (show only matching); 0 = off. Hide-separators
        # is likewise 1/0. The window hook applies it to the shared filter state.
        cb = getattr(self, "on_quick_filter", None)
        if callable(cb):
            cb(key, 1 if on else 0)
        # The menu is still open - refresh "Clear all filters" so it becomes
        # usable the moment a filter is applied (and greys out again on the
        # last one being cleared).
        self._sync_clear_action()

    def _set_column_visible(self, col: int, visible: bool):
        self.setColumnHidden(col, not visible)
        if visible:
            # Qt collapses a hidden section's width to 0; restore a sensible
            # width so the re-shown column is actually visible (not a 0-px
            # sliver that only appears after the next manual resize).
            if self.columnWidth(col) <= 0:
                self.header().resizeSection(col, COL_DEFAULTS.get(col, 90))
            # If Size was just enabled and we have no sizes yet, ask for a scan.
            if (col == COL_SIZE and not self.model()._sizes
                    and callable(getattr(self, "on_sizes_requested", None))):
                self.on_sizes_requested()
            # Same deal for Content: the badge scan only runs once the user
            # actually reveals the column.
            if (col == COL_CONTENT and not self.model()._content
                    and callable(getattr(self, "on_content_requested", None))):
                self.on_content_requested()
        self._fit_name_to_width()   # Name re-absorbs/releases the freed width
        self.viewport().update()
        self._schedule_save()

    def _on_section_moved(self, logical, old_visual, new_visual):
        """Persist column order after a drag-reorder, but keep Mod Name pinned
        as the first column (it's the stretch column + hosts the menu button)."""
        if self._restoring or getattr(self, "_pinning_name", False):
            return
        h = self.header()
        if h.visualIndex(COL_NAME) != 0:
            # A move displaced Name from position 0 - snap it back.
            self._pinning_name = True
            h.moveSection(h.visualIndex(COL_NAME), 0)
            self._pinning_name = False
        self._position_column_menu_button()
        self.viewport().update()
        self._schedule_save()

    # ---- separator collapse/expand ---------------------------------------
    def load_separator_state(self):
        """Read collapsed/lock state for the active profile into the model and
        apply row hiding. Called by the window after a modlist reload."""
        collapsed, locks, colors, deploy_paths = set(), {}, {}, {}
        if self.profile_dir is not None:
            try:
                from Utils.profiles.state import (
                    read_collapsed_seps, read_separator_locks,
                    read_separator_colors, read_separator_deploy_paths)
                collapsed = read_collapsed_seps(self.profile_dir)
                locks = read_separator_locks(self.profile_dir)
                colors = read_separator_colors(self.profile_dir)
                deploy_paths = read_separator_deploy_paths(self.profile_dir)
            except Exception:
                pass
        self.model().set_separator_state(collapsed, locks, colors, deploy_paths)
        self._apply_separator_spanning()
        self.apply_collapse()

    def _apply_separator_spanning(self):
        """Separator rows span all columns so the band + centred name + the
        right-side lock box use the full row width."""
        m = self.model()
        for r in range(m.rowCount()):
            self.setFirstColumnSpanned(r, self.rootIndex(),
                                       m.entry(r).is_separator)

    def is_alternate_row(self, row: int) -> bool:
        parity = self._stripe_parity
        if parity is None:
            parity = bytearray(self.model().rowCount())
            visible = 0
            root = self.rootIndex()
            for r in range(len(parity)):
                if not self.isRowHidden(r, root):
                    parity[r] = visible & 1
                    visible += 1
            self._stripe_parity = parity
        return bool(parity[row])

    def apply_collapse(self):
        """Hide rows under a collapsed separator, the filter panel, OR the search
        box. When a search is active it OVERRIDES collapse (Tk parity - a match
        inside a collapsed separator is still revealed); the filter still applies.
        """
        from gui_qt.runtime.plugin_filters import plugin_hidden
        flt = self._filter_hidden | plugin_hidden(self)
        srch = self._search_hidden
        query_hidden = set(flt | srch if self._searching else flt)
        if not self.model().flat_sort_active:
            for leader, rows in self.model()._group_rows().items():
                if any(r not in query_hidden for r in rows):
                    query_hidden.discard(rows[0])
        if self._searching:
            # Search drives visibility; collapse is ignored so matches surface.
            hidden = (self.model().hidden_rows() | query_hidden
                      if self.model().flat_sort_active else query_hidden)
        else:
            hidden = self.model().hidden_rows() | query_hidden
        # Only touch rows whose visibility actually changes - setRowHidden is
        # per-row layout work, and this runs per search keystroke.
        prev = getattr(self, "_applied_hidden", None)
        root = self.rootIndex()
        self.setUpdatesEnabled(False)
        try:
            if prev is None:
                for r in range(self.model().rowCount()):
                    self.setRowHidden(r, root, r in hidden)
            else:
                for r in prev - hidden:
                    self.setRowHidden(r, root, False)
                for r in hidden - prev:
                    self.setRowHidden(r, root, True)
        finally:
            self._stripe_parity = None
            self.setUpdatesEnabled(True)
        self._applied_hidden = hidden
        self.viewport().update()
        self._sync_group_end_markers()
        marker = getattr(self, "_marker_strip", None)
        if marker is not None:
            marker.invalidate_geometry()

    def set_filter_hidden(self, rows: set[int]) -> None:
        """Set the rows the filter panel wants hidden, then reapply visibility.
        Empty set clears the filter. Repaints the marker strip too."""
        self._filter_hidden = set(rows or ())
        self.apply_collapse()
        sb = self.verticalScrollBar()
        if sb is not None:
            sb.update()

    def set_search_hidden(self, rows: set[int], *, active: bool = None) -> None:
        """Set the rows the search box wants hidden, then reapply visibility.
        `active` marks whether a query is in effect (defaults to: any rows
        hidden) so collapse is bypassed only while searching."""
        self._search_hidden = set(rows or ())
        self._searching = bool(self._search_hidden) if active is None else active
        self.apply_collapse()
        sb = self.verticalScrollBar()
        if sb is not None:
            sb.update()

    def _on_double_click(self, index):
        if not index.isValid():
            return
        # Real separators collapse/expand instead (mouseDoubleClickEvent runs
        # that and never emits this signal). The synthetic pinned Overwrite /
        # Root_Folder separators open their folder like a mod.
        if self._is_real_separator(index.row()):
            return
        # Ignore double-clicks that land on the checkbox (the delegate toggles
        # enable there on single click; a double there is not an open request).
        if index.column() == COL_NAME:
            rect = self.visualRect(index)
            box = self.itemDelegate()._checkbox_hit_rect(rect, index)
            pos = self.mapFromGlobal(self.cursor().pos())
            if box.contains(pos):
                return
        folder = self._resolve_entry_folder(index.row())
        if folder is not None:
            try:
                from Utils.environment.xdg import xdg_open
                from gui_qt.modlist.menu import _notify
                # Surface opener failures - the whole chain can fail on the
                # host side (no file-manager association) and would otherwise
                # leave a double-click looking like a no-op.
                xdg_open(str(folder),
                         log_fn=lambda m: _notify(self, m, "warning"))
            except Exception as e:
                from gui_qt.modlist.menu import _notify
                _notify(self, f"Open folder failed: {e}", "warning")

    def _resolve_entry_folder(self, row: int):
        """On-disk folder for the entry at *row* (Path), or None for real
        separators / when unresolvable. Mirrors Tk _resolve_entry_folder:
        normal mods live under staging; the synthetic Overwrite / Root_Folder
        separators resolve to the game's effective paths."""
        from gui_qt.modlist.model import OVERWRITE_NAME, ROOT_FOLDER_NAME
        m = self.model()
        if not (0 <= row < m.rowCount()):
            return None
        e = m.entry(row)
        from gui_qt.modlist.external import external
        if external(e):
            return None
        staging = getattr(self, "staging_dir", None)
        if e.is_group_header:
            return None
        if not e.is_separator:
            return (staging / e.name) if staging is not None else None
        if e.name == OVERWRITE_NAME:
            game = getattr(self, "game", None)
            if game is not None:
                return game.get_effective_overwrite_path()
            return (staging.parent / "overwrite") if staging is not None else None
        if e.name == ROOT_FOLDER_NAME:
            game = getattr(self, "game", None)
            if game is not None:
                return game.get_effective_root_folder_path()
            return (staging.parent / "Root_Folder") if staging is not None else None
        return None

    def _toggle_collapse_row(self, row):
        if self.model().flat_sort_active:
            return
        if self.model().is_group_leader(self.model().entry(row).name):
            self.model().toggle_group(self.model().entry(row).name)
            self.viewport().update()
            return
        self.model().toggle_collapse(row)
        self.apply_collapse()
        self._save_separator_state()
        self.viewport().update()

    def _toggle_lock_row(self, row):
        self.model().toggle_sep_lock(row)
        self._save_separator_state()
        self.viewport().update()

    def _lock_box_click(self, row: int, shift: bool):
        """Handle a click on a separator's lock box. Plain click toggles the one
        separator and records it as the range anchor; shift-click applies the
        anchor's last action (lock/unlock) to every separator in between."""
        m = self.model()
        if shift and 0 <= self._lock_anchor_row < m.rowCount():
            m.set_sep_lock_range(self._lock_anchor_row, row,
                                 self._lock_range_locking)
            # Leave the anchor put so the range can be re-extended.
        else:
            e = m.entry(row)
            was_locked = e is not None and m.is_sep_locked(e.display_name)
            m.toggle_sep_lock(row)
            self._lock_anchor_row = row
            self._lock_range_locking = not was_locked
        self._save_separator_state()
        self.viewport().update()

    def set_all_collapsed(self, collapsed: bool):
        """Collapse or expand every separator (Expand all / Collapse all)."""
        if self.model().flat_sort_active:
            return
        self.model().set_all_collapsed(collapsed)
        self.apply_collapse()
        self._save_separator_state()
        self.viewport().update()
        sb = self.verticalScrollBar()
        if sb is not None:
            sb.update()

    def _save_separator_state(self):
        if self.profile_dir is None:
            return
        try:
            from Utils.profiles.state import (
                write_collapsed_seps, write_separator_locks)
            m = self.model()
            if self.persist_view:
                write_collapsed_seps(self.profile_dir, m._collapsed)
            write_separator_locks(self.profile_dir, m._sep_locks)
            if hasattr(m, "publish_separator_locks"):
                m.publish_separator_locks()
            else:
                m.shared_state_changed.emit()
        except Exception as exc:
            print(f"[gui_qt] separator state save failed: {exc}", flush=True)

    # ---- sticky separator header -------------------------------------------
    def _sticky_sep_info(self) -> tuple[int, QRect] | None:
        """(row, band_rect) for the separator band pinned to the viewport top,
        or None when no band should show. The band mirrors the separator that
        governs the topmost visible rows, so the group the top mods belong to
        is always identifiable. The next separator scrolling into the top
        SEP_H px pushes the band up and out (standard sticky-header handoff).
        """
        m = self.model()
        n = m.rowCount()
        if n == 0:
            return None
        top_idx = self.indexAt(QPoint(2, 0))
        if not top_idx.isValid():
            return None
        top = top_idx.row()
        from gui_qt.modlist.model import _PINNED_NAMES

        def _real_sep(r: int) -> bool:
            e = m.entry(r)
            return e.is_separator and e.name not in _PINNED_NAMES

        sep = next((r for r in range(top, -1, -1) if _real_sep(r)), None)
        if sep is None:
            return None
        # A separator hidden by the filter panel ("Hide separators", or a
        # filter that dropped its whole block) must not pin a band - it would
        # paint over the first visible mod row.
        if self.isRowHidden(sep, self.rootIndex()):
            return None
        # visualRect() of an off-screen row can be empty, so don't measure the
        # separator directly: it needs a pinned stand-in iff it sits ABOVE the
        # top visible row, or IS the top row but partially scrolled off.
        if sep == top and self.visualRect(m.index(top, 0)).top() >= 0:
            return None
        y = 0
        root = self.rootIndex()
        for r in range(top, n):
            if r == sep or self.isRowHidden(r, root):
                continue
            rect = self.visualRect(m.index(r, 0))
            if rect.top() >= SEP_H:
                break
            if _real_sep(r):
                y = min(0, rect.top() - SEP_H)
                break
        return sep, QRect(0, y, self.viewport().width(), SEP_H)

    def _paint_sticky_separator(self):
        info = self._sticky_sep_info()
        if info is None:
            return
        row, band = info
        # Reuse the delegate's separator painting (band colour, custom colour,
        # highlight tint, arrow, label + count, lock box) on the pinned rect.
        opt = QStyleOptionViewItem()
        opt.rect = band
        p = QPainter(self.viewport())
        self.itemDelegate().paint(p, opt, self.model().index(row, COL_NAME))
        # Bottom edge so the band reads as floating over the scrolling rows.
        p.setPen(QPen(self.itemDelegate().c_border, 1))
        p.drawLine(band.left(), band.bottom(), band.right(), band.bottom())
        p.end()

    def _on_vscroll(self, value: int):
        # Repaint the band area plus however far the blit shifted the old
        # pixels, so the previous band never smears down the viewport.
        delta = abs(value - self._last_vscroll)
        self._last_vscroll = value
        self.viewport().update(0, 0, self.viewport().width(),
                               SEP_H + delta + 1)

    def _is_real_separator(self, row: int) -> bool:
        """True for a user separator - the synthetic pinned ones don't count."""
        m = self.model()
        if not (0 <= row < m.rowCount()):
            return False
        from gui_qt.modlist.model import _PINNED_NAMES
        e = m.entry(row)
        return e.is_separator and e.name not in _PINNED_NAMES

    def _separator_control_at(self, row: int, pos: QPoint,
                              row_rect: QRect | None = None) -> str | None:
        m = self.model()
        if (not m.flat_sort_active and 0 <= row < m.rowCount()
                and m.is_group_leader(m.entry(row).name)):
            index = m.index(row, COL_NAME)
            rect = self.visualRect(index)
            if self.itemDelegate()._group_arrow_rect(rect).adjusted(-3, 0, 3, 0).contains(pos):
                return "collapse"
            return None
        if not self._is_real_separator(row):
            return None
        if row_rect is None:
            item_rect = self.visualRect(m.index(row, COL_NAME))
            row_rect = QRect(0, item_rect.top(), self.viewport().width(),
                             item_rect.height())
        delegate = self.itemDelegate()
        from gui_qt.modlist.external import external
        if not external(m.entry(row)) and delegate._lock_rect(row_rect).contains(pos):
            return "lock"
        if delegate._arrow_hit_rect(row_rect).contains(pos):
            return "collapse"
        return None

    def _select_separator_row(self, row: int, modifiers) -> None:
        from PySide6.QtCore import QItemSelection, QItemSelectionModel

        m = self.model()
        sm = self.selectionModel()
        idx = m.index(row, COL_NAME)
        current = sm.currentIndex()
        rows = QItemSelectionModel.Rows
        if modifiers & Qt.ShiftModifier and current.isValid():
            start, end = sorted((current.row(), row))
            selection = QItemSelection(m.index(start, COL_NAME),
                                       m.index(end, COL_NAME))
            command = (QItemSelectionModel.Select
                       if modifiers & Qt.ControlModifier
                       else QItemSelectionModel.ClearAndSelect)
            sm.select(selection, command | rows)
        else:
            command = (QItemSelectionModel.Toggle
                       if modifiers & Qt.ControlModifier
                       else QItemSelectionModel.ClearAndSelect)
            sm.select(idx, command | rows)
        sm.setCurrentIndex(idx, QItemSelectionModel.NoUpdate)

    def _sticky_click(self, row: int, control: str | None, modifiers):
        """Apply a click to the separator represented by the pinned band."""
        if control == "lock":
            self._lock_box_click(row, bool(modifiers & Qt.ShiftModifier))
        elif control == "collapse":
            self._toggle_collapse_row(row)
            self.scrollTo(self.model().index(row, 0),
                          QAbstractItemView.PositionAtTop)
        else:
            self._select_separator_row(row, modifiers)

    # ---- fill width: Name absorbs leftover on window resize ---------------
    def showEvent(self, event):
        super().showEvent(event)
        self._fit_name_to_width()
        self._position_column_menu_button()

    def resizeEvent(self, event):
        tracing = perftrace.is_enabled()
        trace_started = perf_counter() if tracing else 0.0
        viewport = self.viewport()
        super().resizeEvent(event)
        qt_finished = perf_counter() if tracing else 0.0
        h = self.header()
        widths_before = tuple(self.columnWidth(c)
                              for c in range(self.model().columnCount()))
        signals_were_blocked = h.blockSignals(True)
        try:
            self._fit_name_to_width()
        finally:
            h.blockSignals(signals_were_blocked)
        if (widths_before != tuple(self.columnWidth(c)
                                   for c in range(self.model().columnCount()))
                and hasattr(self, "_save_timer")):
            self._schedule_save()
        columns_finished = perf_counter() if tracing else 0.0
        self._position_column_menu_button()
        if hasattr(self, "_marker_strip"):
            self._reposition_marker_strip()
        # Header signals were blocked; repaint once with the fitted columns.
        if viewport.updatesEnabled():
            if tracing:
                self._perf_resize_paint_pending = True
            viewport.update()
        if tracing:
            finished = perf_counter()
            perftrace.mark("ui.resize.modlist.qt", qt_finished - trace_started)
            perftrace.mark("ui.resize.modlist.columns",
                           columns_finished - qt_finished)
            perftrace.mark("ui.resize.modlist.overlays",
                           finished - columns_finished)
            perftrace.mark("ui.resize.modlist.total", finished - trace_started)

    def _fit_name_to_width(self):
        """Keep the table exactly filling the viewport on window resize.

        Growing window: Name absorbs the extra. Shrinking window: Name gives
        back down to its minimum, then the data columns cascade down to their
        own minimums (so columns never get cut off / overflow the panel)."""
        vp = self.viewport().width()
        if vp <= 0:
            return
        h = self.header()
        others = sum(self.columnWidth(c) for c in range(self.model().columnCount())
                     if c != COL_NAME and not self.isColumnHidden(c))
        target_name = vp - others

        if target_name >= NAME_MIN:
            if target_name != self.columnWidth(COL_NAME):
                h.resizeSection(COL_NAME, target_name)
            return

        # Not enough room even at Name's minimum: pin Name to min, then shrink
        # the data columns (right-to-left) toward their minimums to fit.
        h.resizeSection(COL_NAME, NAME_MIN)
        deficit = (NAME_MIN + others) - vp
        for c in reversed([c for c in range(self.model().columnCount())
                           if c != COL_NAME and not self.isColumnHidden(c)]):
            if deficit <= 0:
                break
            room = self.columnWidth(c) - COL_MINS.get(c, 60)
            if room <= 0:
                continue
            take = min(room, deficit)
            h.resizeSection(c, self.columnWidth(c) - take)
            deficit -= take

    # ---- cross-panel highlights ------------------------------------------
    def set_conflict_maps(self, overrides, overridden_by,
                          bsa_overrides, bsa_overridden_by):
        """Store the loose + BSA override maps so a mod selection can resolve
        which mods it beats (higher/green) and which beat it (lower/red)."""
        self._overrides = {k: set(v) for k, v in (overrides or {}).items()}
        self._overridden_by = {k: set(v) for k, v in (overridden_by or {}).items()}
        self._bsa_overrides = {k: set(v) for k, v in (bsa_overrides or {}).items()}
        self._bsa_overridden_by = {k: set(v)
                                   for k, v in (bsa_overridden_by or {}).items()}
        # Re-apply any active highlight against the fresh maps.
        self._refresh_self_highlights()

    def set_conflict_snapshot(self, snapshot) -> None:
        """Store the Filegraph snapshot used for MO2-style exact conflict
        partners. A new snapshot invalidates the per-mod partner cache."""
        self._conflict_snapshot = snapshot
        self._exact_partner_cache = {}

    def _exact_partners(self, name):
        """ConflictPartners for *name* from every provider of each of its
        files (MO2 behaviour), or None when unavailable - callers then fall
        back to the chain-edge maps. Cached per (generation, name)."""
        snapshot = self._conflict_snapshot
        if snapshot is None:
            return None
        key = (getattr(snapshot, "generation", None), name)
        if key in self._exact_partner_cache:
            return self._exact_partner_cache[key]
        try:
            from Utils.ui.conflicts import all_conflict_partners
            result = all_conflict_partners(snapshot, name)
        except Exception:
            result = None
        self._exact_partner_cache[key] = result
        return result

    def apply_conflict_map_delta(
        self, overrides, overridden_by, bsa_overrides, bsa_overridden_by,
        changed_mods,
    ) -> None:
        """Copy partner sets only for mods named by a resolution delta."""
        names = set(changed_mods or ())
        for current, source in (
            (self._overrides, overrides),
            (self._overridden_by, overridden_by),
            (self._bsa_overrides, bsa_overrides),
            (self._bsa_overridden_by, bsa_overridden_by),
        ):
            for name in names:
                partners = (source or {}).get(name)
                if partners:
                    current[name] = set(partners)
                else:
                    current.pop(name, None)
        self._refresh_self_highlights()

    def selectAll(self) -> None:
        """Ctrl+A → select every *visible*, non-separator mod row. Qt's default
        selects the whole model (hidden rows + separators too), which is wrong
        while a filter / hide-separators is active: separators that aren't shown
        must not become part of the selection."""
        m = self.model()
        sm = self.selectionModel()
        if m is None or sm is None:
            return
        root = self.rootIndex()
        from PySide6.QtCore import QItemSelection, QItemSelectionModel
        sel = QItemSelection()
        for r in range(m.rowCount()):
            if self.isRowHidden(r, root):
                continue
            if m.entry(r).is_separator:
                continue
            idx = m.index(r, 0)
            sel.select(idx, idx)
        sm.select(sel, QItemSelectionModel.ClearAndSelect
                  | QItemSelectionModel.Rows)

    def selected_mod_names(self) -> set[str]:
        """Selected mods, including separator blocks and collapsed groups."""
        m = self.model()
        names: set[str] = set()
        from gui_qt.modlist.model import _PINNED_NAMES
        for idx in self.selectionModel().selectedRows():
            e = m.entry(idx.row())
            from gui_qt.modlist.external import external
            if external(e):
                continue
            if e.is_separator:
                if e.name in _PINNED_NAMES:
                    continue
                for r in m.sep_block_rows(idx.row()):
                    names.add(m.entry(r).name)
            elif e.is_group_header or m.display_group_collapsed(e.name):
                for r in m.group_rows(e.name):
                    names.add(m.entry(r).name)
            else:
                names.add(e.name)
        return names.intersection(m.mod_names())

    def conflict_partners(self, names: set[str]) -> tuple[set[str], set[str]]:
        """For a set of mod names, return (higher, lower): the mods they beat
        (loose+BSA) and the mods that beat them, excluding the selection."""
        # Conflict maps are replaced asynchronously after a toggle.  Filter
        # both anchors and partners through the synchronous modlist state so a
        # selected disabled mod cannot keep stale highlights during that gap.
        # Overwrite is always active even though it is represented by a pinned
        # separator rather than an enabled ModEntry.
        from Utils.filegraph.constants import OVERWRITE_NAME
        active = self.model().enabled_mod_names() | {OVERWRITE_NAME}
        names = set(names) & active
        ov = getattr(self, "_overrides", {})
        ob = getattr(self, "_overridden_by", {})
        bov = getattr(self, "_bsa_overrides", {})
        bob = getattr(self, "_bsa_overridden_by", {})
        higher, lower, _bh, _bl = merge_partners(
            names, (ov, ob, bov, bob), self._exact_partners)
        higher -= names
        lower -= names
        higher &= active
        lower &= active
        return higher, lower

    def bsa_conflict_partners(self, names: set[str]) -> tuple[set[str], set[str]]:
        """Like conflict_partners but BSA-only - used to colour plugins (Tk only
        tints plugins for BSA conflicts, never loose-file ones)."""
        active = self.model().enabled_mod_names()
        names = set(names) & active
        ov = getattr(self, "_overrides", {})
        ob = getattr(self, "_overridden_by", {})
        bov = getattr(self, "_bsa_overrides", {})
        bob = getattr(self, "_bsa_overridden_by", {})
        # 3rd/4th results are the archive-only partners this method tints.
        _h, _l, higher, lower = merge_partners(
            names, (ov, ob, bov, bob), self._exact_partners)
        higher -= names
        lower -= names
        higher &= active
        lower &= active
        return higher, lower

    def _refresh_self_highlights(self):
        """Recompute green/red tints from the current mod selection."""
        # View Requirements mode: the purple/blue requirement tints own the
        # modlist - don't let a conflict rebuild stomp them (the window sets
        # this while that tab is open).
        if getattr(self, "suppress_conflict_highlights", False):
            return
        names = self.selected_mod_names()
        if not names:
            return
        higher, lower = self.conflict_partners(names)
        self.model().set_highlights(higher=higher, lower=lower)

    def set_highlighted_mods(self, mods: set[str] | None):
        """Highlight (orange) the mods owning a plugin selected in the Plugins
        panel; clears the green/red conflict tint."""
        self.model().set_highlights(anchor=mods or set())
        # Scroll the first highlighted mod into view (Tk parity).
        if mods:
            m = self.model()
            for r in range(m.rowCount()):
                if not m.entry(r).is_separator and m.entry(r).name in mods:
                    self.scrollTo(m.index(r, 0),
                                  QAbstractItemView.PositionAtCenter)
                    break

    # ---- custom drag-reorder ---------------------------------------------
    def _drag_can_join_group(self):
        if not self._drag_rows:
            return False
        m = self.model()
        for row in self._drag_rows:
            entry = m.entry(row)
            if entry.is_separator or entry.locked or m.is_group_leader(entry.name):
                return False
        return True

    def _sync_group_end_markers(self):
        markers = {}
        if self._drag_active and self._drag_can_join_group():
            for leader, rows in self.model()._group_rows().items():
                last = next((r for r in reversed(rows)
                             if not self.isRowHidden(r, self.rootIndex())), None)
                if last is not None:
                    markers[last] = leader
        if markers == self._group_end_markers:
            return
        anchor = self.indexAt(QPoint(0, 0))
        top = self.visualRect(anchor).top() if anchor.isValid() else 0
        self._group_end_markers = markers
        self.setUniformRowHeights(not markers and ROW_H == SEP_H)
        self.doItemsLayout()
        if anchor.isValid():
            bar = self.verticalScrollBar()
            bar.setValue(bar.value() + self.visualRect(anchor).top() - top)
        self.viewport().update()

    def _group_end_rect(self, row):
        rect = self.visualRect(self.model().index(row, COL_NAME))
        if rect.isEmpty():
            return QRect()
        return QRect(0, rect.bottom() - SEP_H + 1, self.viewport().width(), SEP_H)

    def _end_drag(self, *_args):
        if self.modlist_drag is not None:
            self.modlist_drag.cancel()
        if not self._drag_active:
            return
        self._scroll_timer.stop()
        self._drag_active = False
        self._drag_rows = []
        self._drop_slot = -1
        self._drop_collapsed_sep = -1
        self._drop_group = None
        self._drop_group_end = None
        self._press_row = -1
        self._press_pos = None
        self._separator_control_press = None
        self._sync_group_end_markers()
        self.viewport().update()

    def hideEvent(self, event):
        self._end_drag()
        self._end_extern_drop()
        super().hideEvent(event)

    def _visible_rows(self) -> list[int]:
        """Rows currently visible (not hidden under a collapsed separator)."""
        m = self.model()
        return [r for r in range(m.rowCount())
                if not self.isRowHidden(r, self.rootIndex())]

    def _drag_block_for(self, row: int) -> list[int] | None:
        """The rows to carry when a drag starts on *row*, or None if *row* is
        un-draggable (boundary separator / locked mod). A locked separator
        carries its whole block; everything else carries the selected rows (or
        just itself)."""
        m = self.model()
        if m.flat_sort_active:
            return None
        e = m.entry(row)
        from gui_qt.modlist.external import external
        if external(e):
            return None
        from gui_qt.modlist.model import _PINNED_NAMES
        if e.name in _PINNED_NAMES:
            return None
        if not e.is_separator and e.locked:
            return None
        # Only a LOCKED separator carries its whole block (Tk parity: collapse
        # affects visibility, never the drag payload). An unlocked separator -
        # collapsed or not - moves alone: it just re-marks where a group
        # begins, and membership recomputes from the drop position.
        if e.is_separator and m.is_sep_locked(e.display_name):
            return [row] + list(m.sep_block_rows(row))
        # Multi-select: carry every selected, draggable row if this row is part
        # of the selection; otherwise just this row.
        sel = sorted({i.row() for i in self.selectionModel().selectedRows()})
        if row in sel and len(sel) > 1:
            carry = [r for r in sel
                     if m.entry(r).name not in _PINNED_NAMES
                     and not external(m.entry(r))
                     and not (not m.entry(r).is_separator and m.entry(r).locked)]
            return m.expand_group_selection(carry or [row])
        return m.expand_group_selection([row])

    def _open_source_pages(self, row: int) -> None:
        if not 0 <= row < self.model().rowCount():
            return
        rows = sorted({idx.row() for idx in self.selectionModel().selectedRows()})
        if row not in rows:
            rows = [row]
        from gui_qt.modlist.external import external
        entries = [self.model().entry(r) for r in rows]
        names = [entry.name for entry in entries
                 if not external(entry)
                 and not entry.is_separator and not entry.is_group_header]

        def _open_pages(confirmed=True):
            if confirmed:
                for name in names:
                    self._open_source_page(name)

        if len(names) > 5:
            from gui_qt.dialogs.confirm import ConfirmOverlay
            ConfirmOverlay.show_over(
                self, self.tr("Open mod pages"),
                self.tr("Open source pages for {0} selected mods in your browser?")
                .format(len(names)),
                _open_pages, confirm_label=self.tr("Open pages"), danger=False)
        else:
            _open_pages()

    def _open_source_page(self, name: str) -> None:
        from gui_qt.modlist.menu import (
            _is_thunderstore_mod, _mod_custom_url, _modio_url, _open_on_modio,
            _open_on_nexus, _open_on_thunderstore,
        )
        custom_url = _mod_custom_url(self, name)
        if custom_url:
            try:
                from Utils.environment.xdg import open_url
                open_url(custom_url)
            except Exception:
                pass
            return
        if _is_thunderstore_mod(self, name):
            _open_on_thunderstore(self, name)
        elif _modio_url(self, name):
            _open_on_modio(self, name)
        else:
            _open_on_nexus(self, name)

    def keyPressEvent(self, event):
        if self._drag_active and event.key() == Qt.Key_Escape:
            self._end_drag()
            event.accept()
            return
        # Ctrl+Up/Down extends the selection like Shift+Up/Down does. Qt's
        # default only walks the current index, which is invisible here.
        if event.modifiers() & Qt.ControlModifier and not (
                event.modifiers() & Qt.ShiftModifier):
            from gui_qt.runtime.shortcuts import ctrl_arrow_extend
            if ctrl_arrow_extend(self, event.key()):
                event.accept()
                return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        # A press on the sticky separator band must not reach the row painted
        # underneath it - consume it and remember the band's row for release.
        if not self._drag_active:
            info = self._sticky_sep_info()
            if info is not None and info[1].contains(event.position().toPoint()):
                if event.button() == Qt.LeftButton:
                    control = self._separator_control_at(
                        info[0], event.position().toPoint(), info[1])
                    self._sticky_press = (info[0], control)
                elif event.button() == Qt.RightButton:
                    idx = self.model().index(info[0], COL_NAME)
                    if not self.selectionModel().isSelected(idx):
                        self._select_separator_row(info[0], Qt.NoModifier)
                event.accept()
                return
        if binding_matches_mouse("open_mod_page", event):
            idx = self.indexAt(event.position().toPoint())
            if idx.isValid():
                self._open_source_pages(idx.row())
            event.accept()
            return
        if event.button() == Qt.LeftButton:
            self._separator_control_press = None
            idx = self.indexAt(event.position().toPoint())
            self._press_row = idx.row() if idx.isValid() else -1
            self._press_pos = event.position().toPoint()
            if idx.isValid():
                control = self._separator_control_at(
                    idx.row(), event.position().toPoint())
                if control is not None:
                    self._separator_control_press = (idx.row(), control)
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        # Swallow double-clicks on the sticky band (the single-click toggle
        # already ran); the base handler would act on the covered row.
        if not self._drag_active:
            info = self._sticky_sep_info()
            if info is not None and info[1].contains(event.position().toPoint()):
                event.accept()
                return
        # A double-click anywhere else on a real separator collapses/expands it.
        # The arrow and lock box keep their single-click behaviour, so a double
        # there must not toggle a second time.
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if (idx.isValid() and not self.model().flat_sort_active
                    and self.model().is_group_leader(self.model().entry(idx.row()).name)
                    and self._separator_control_at(idx.row(), pos) == "collapse"):
                self._separator_control_press = None
                event.accept()
                return
            if idx.isValid() and self._is_real_separator(idx.row()):
                self._separator_control_press = None
                if self._separator_control_at(idx.row(), pos) is None:
                    self._toggle_collapse_row(idx.row())
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def _update_action_cursor(self, pos):
        over = False
        cell = None
        try:
            idx = self.indexAt(pos)
            if idx.isValid():
                entry = self.model().entry(idx.row())
                delegate = self.itemDelegate()
                rect = self.visualRect(idx)
                summary = self.model().display_group_collapsed(entry.name)
                if (idx.column() == COL_NAME and not self.model().flat_sort_active
                        and self.model().is_group_leader(entry.name)):
                    over = delegate._group_arrow_rect(rect).contains(pos)
                elif (not entry.is_separator and not summary and idx.column() == COL_FLAGS
                        and callable(getattr(self, "on_flag_clicked", None))):
                    bits = idx.data(FlagsRole) or 0
                    over = bool(delegate._hit_clickable_flag_bit(
                        pos, rect, bits, row_flags(idx)))
                elif (not entry.is_separator and not summary
                      and idx.column() == COL_CONFLICTS
                      and callable(getattr(self, "on_show_conflicts", None))):
                    over = delegate._hit_conflict_icon(pos, rect, idx)
                elif (not entry.is_separator
                      and idx.column() == COL_VERSION):
                    over = delegate._hit_centered_text(pos, rect, idx)
                    if over:
                        cell = (idx.row(), idx.column())
                elif (not entry.is_separator
                      and idx.column() == COL_PRIORITY
                      and not entry.locked
                      and not self.model().flat_sort_active):
                    over = delegate._hit_centered_text(pos, rect, idx)
                    if over:
                        cell = (idx.row(), idx.column())
        except Exception:
            over = False
            cell = None
        self._set_hover_action_cell(cell)
        if over:
            self.viewport().setCursor(Qt.PointingHandCursor)
        else:
            self.viewport().unsetCursor()

    def _set_hover_action_cell(self, cell):
        """Track the hovered Version/Priority number, repainting what changed."""
        if cell == self._hover_action_cell:
            return
        old, self._hover_action_cell = self._hover_action_cell, cell
        m = self.model()
        for c in (old, cell):
            if c is not None:
                idx = m.index(c[0], c[1])
                if idx.isValid():
                    self.viewport().update(self.visualRect(idx))

    def leaveEvent(self, event):
        self._set_hover_action_cell(None)
        super().leaveEvent(event)

    def mouseMoveEvent(self, event):
        if not (event.buttons() & Qt.LeftButton) or self._press_row < 0:
            self._update_action_cursor(event.position().toPoint())
            super().mouseMoveEvent(event)
            return
        if not self._drag_active:
            if self._press_pos is None:
                return
            if (event.position().toPoint() - self._press_pos).manhattanLength() \
                    < self._DRAG_THRESHOLD:
                return
            m = self.model()
            if m.flat_sort_active:
                self._press_row = -1
                return
            block = self._drag_block_for(self._press_row)
            if block is None:
                self._press_row = -1
                return
            self._drag_active = True
            self._drag_rows = block
            self._sync_group_end_markers()
            self.viewport().unsetCursor()
        # Live drag: track cursor, compute drop slot, run autoscroll.
        if self.modlist_drag is not None:
            self.modlist_drag.move(self, event.globalPosition().toPoint())
            return
        self._last_mouse_y = event.position().toPoint().y()
        self._update_drop_slot(self._last_mouse_y)
        if not self._scroll_timer.isActive():
            self._scroll_timer.start()
        self.viewport().update()

    def mouseReleaseEvent(self, event):
        if self._drag_active:
            try:
                if self.modlist_drag is not None:
                    self.modlist_drag.finish(event.globalPosition().toPoint())
                else:
                    self._commit_drop()
            finally:
                self._end_drag()
            return
        # Release of a press that started on the sticky separator band.
        if self._sticky_press is not None:
            (row, control), self._sticky_press = self._sticky_press, None
            info = self._sticky_sep_info()
            pos = event.position().toPoint()
            if (info is not None and info[0] == row
                    and info[1].contains(pos)
                    and self._separator_control_at(row, pos, info[1]) == control):
                self._sticky_click(row, control, event.modifiers())
            self._press_row = -1
            event.accept()
            return
        if (event.button() == Qt.LeftButton
                and self._separator_control_press is not None):
            row, control = self._separator_control_press
            self._separator_control_press = None
            self._press_row = -1
            if self._separator_control_at(row, event.position().toPoint()) == control:
                if control == "lock":
                    self._lock_box_click(
                        row, bool(event.modifiers() & Qt.ShiftModifier))
                else:
                    self._toggle_collapse_row(row)
            event.accept()
            return
        self._press_row = -1
        super().mouseReleaseEvent(event)

    # Hovering a mod's Name cell shows its preferred store summary tooltip
    # (Nexus first, then Thunderstore when Nexus has no description).
    # Width-capped (Qt doesn't word-wrap plain-text tooltips, so a long
    # description is char-wrapped to keep the tip from stretching across the
    # screen) and length-capped. Gated by the show_summary_tooltips setting.
    _TOOLTIP_WRAP_CHARS = 60
    _TOOLTIP_MAX_CHARS = 500

    def viewportEvent(self, event):
        # Handle the Name-column description tooltip ourselves; anything else
        # (flags / conflicts cell tooltips) falls through to the delegate's
        # helpEvent via the base implementation.
        if event.type() == QEvent.ToolTip and (
                self._lock_tooltip(event) or self._name_tooltip(event)):
            return True
        return super().viewportEvent(event)

    def _lock_tooltip(self, help_event) -> bool:
        """Tk parity: hovering a separator's lock box explains what it does.
        Returns True if shown."""
        idx = self.indexAt(help_event.pos())
        if not idx.isValid():
            return False
        m = self.model()
        row = idx.row()
        e = m.entry(row) if 0 <= row < m.rowCount() else None
        from gui_qt.modlist.model import _PINNED_NAMES
        if e is None or not e.is_separator or e.name in _PINNED_NAMES:
            return False
        delegate = self.itemDelegate()
        lock = getattr(delegate, "_lock_rect", None)
        if lock is None:
            return False
        # Separator rows span the full width; build a full-width row rect so the
        # lock rect (computed from its right edge) lands where the delegate drew.
        row_rect = self.visualRect(m.index(row, COL_NAME))
        row_rect.setLeft(0)
        row_rect.setWidth(self.viewport().width())
        lk = lock(row_rect)
        if not lk.contains(help_event.pos()):
            return False
        QToolTip.showText(
            help_event.globalPos(),
            self.tr("Lock Separator - Mods in this separator are attached to it"),
            self, lk)
        return True

    def _name_tooltip(self, help_event) -> bool:
        """Show the hovered mod's description tooltip. Returns True if shown."""
        try:
            from Utils.ui.config import load_show_summary_tooltips
            if not load_show_summary_tooltips():
                return False
        except Exception:
            return False
        idx = self.indexAt(help_event.pos())
        if not idx.isValid() or idx.column() != COL_NAME:
            return False
        m = self.model()
        row = idx.row()
        if not (0 <= row < m.rowCount()):
            return False
        entry = m.entry(row)
        if entry is None or entry.is_separator:
            return False
        desc = m.description(entry.name)
        if not desc:
            return False
        if len(desc) > self._TOOLTIP_MAX_CHARS:
            desc = desc[:self._TOOLTIP_MAX_CHARS].rstrip() + "…"
        from gui_qt.widgets.tooltips import wrap_tooltip
        wrapped = wrap_tooltip(desc, self._TOOLTIP_WRAP_CHARS)
        # Pass the name-cell rect so Qt hides the tip once the cursor leaves it.
        QToolTip.showText(help_event.globalPos(), wrapped, self,
                          self.visualRect(idx))
        return True

    def _update_drop_slot(self, y: int):
        """Compute the model row the block would insert *before*, from cursor Y.
        Snaps to the gap nearest the cursor among visible rows."""
        m = self.model()
        n = m.rowCount()
        self._drop_collapsed_sep = -1
        self._drop_group = None
        self._drop_group_end = None
        self._archive_drop_separator = None
        from gui_qt.modlist.external import external
        hovered = self.indexAt(QPoint(5, y))
        if hovered.isValid() and external(m.entry(hovered.row())):
            self._drop_slot = -1
            return
        vis = self._visible_rows()
        if not vis:
            self._drop_slot = 0
            return
        # Resolve the drop from the ON-SCREEN rows only. Two traps:
        #  1) A row scrolled out of the viewport has an EMPTY visualRect
        #     (top==bottom==0). vis[] includes such rows (it only excludes
        #     collapse-hidden ones), so when Root Folder is scrolled below the
        #     fold, its rect.bottom()==0 made "y >= last.bottom()" true for any
        #     y - forcing the slot onto the boundary every move. That was the
        #     random flicker.
        #  2) Consecutive row rects can leave a 1px seam; requiring
        #     top() <= y < bottom() would miss a y in the seam.
        # Build the list of rows actually painted, in viewport order, then pick
        # by seam-tolerant bottom() comparison.
        vp_h = self.viewport().height()
        onscreen = []
        for r in vis:
            rect = self.visualRect(m.index(r, 0))
            if rect.height() > 0 and rect.bottom() > 0 and rect.top() < vp_h:
                onscreen.append((r, rect))
        if not onscreen:
            self._drop_slot = max(0, min(self._drop_slot, n))
            return
        if self._extern_drop:
            for row, rect in onscreen:
                if rect.top() <= y <= rect.bottom() and self._is_real_separator(row):
                    self._archive_drop_separator = m.entry(row).name
                    self._drop_collapsed_sep = row
                    self._drop_slot = row + 1
                    return
        dragged = [m.entry(r) for r in self._drag_rows]
        can_join = self._drag_can_join_group()
        dragged_names = {e.name for e in dragged}
        hit_row = None
        first_r, first_rect = onscreen[0]
        last_r, last_rect = onscreen[-1]
        if y < first_rect.top():
            slot = first_r
        elif y >= last_rect.bottom():
            slot = last_r + 1
        else:
            slot = None
            for r, rect in onscreen:
                if y < rect.bottom():        # seam belongs to the nearer row
                    hit_row = r
                    if r in self._group_end_markers:
                        marker = self._group_end_rect(r)
                        if y >= marker.top():
                            leader = self._group_end_markers[r]
                            inside = (can_join and leader not in dragged_names
                                      and y < marker.center().y())
                            self._drop_group = leader if inside else None
                            self._drop_group_end = (r, inside)
                            self._drop_slot = m.group_rows(leader)[-1] + 1
                            return
                        rect = rect.adjusted(0, 0, 0, -SEP_H)
                    slot = r if y < rect.center().y() else r + 1
                    break
            if slot is None:                 # defensive: treat as below last
                slot = last_r + 1
        if (dragged and not self._searching
                and all(not e.is_separator and not e.locked for e in dragged)):
            prev = next((r for r in reversed(vis) if r < slot), None)
            if (prev is not None and self._is_real_separator(prev)
                    and m.entry(prev).display_name in m._collapsed):
                self._drop_collapsed_sep = prev
                self._drop_slot = prev + 1
                return
        if can_join and hit_row is not None:
            entry = m.entry(hit_row)
            leader = m.group_leader(entry.name)
            if (leader and leader not in dragged_names
                    and (entry.name != leader or slot > hit_row)):
                self._drop_group = leader
                rows = m.group_rows(leader)
                slot = next((r for r in rows if r >= slot
                             and not self.isRowHidden(r, self.rootIndex())), rows[-1] + 1)
                if slot > rows[-1]:
                    end_row = next(r for r, name in self._group_end_markers.items()
                                   if name == leader)
                    self._drop_group_end = (end_row, True)
                self._drop_slot = slot
                return
        # Clamp the indicator to the valid-drop range so the blue line never
        # renders at/below the Root Folder boundary (or above Overwrite). In
        # reverse mode boundaries flip in display space and move_block_display
        # handles its own clamping, so leave the full [0, n] range there.
        lo, hi = (0, n)
        if not getattr(m, "reverse_mode_active", False):
            lo, hi = m.movable_span()
        slot = max(lo, min(slot, hi))
        # Never leave the slot on a hidden row (inside a collapsed block):
        # visualRect() of a hidden row is empty (top()==0), which would draw
        # the indicator at the viewport top instead of under the cursor. Snap
        # to the next visible row so the line and the drop agree.
        if 0 < slot < n and self.isRowHidden(slot, self.rootIndex()):
            nxt = next((r for r in vis if r >= slot), None)
            slot = nxt if nxt is not None else n
        slot = m.group_drop_slot(slot, self._drag_rows)
        self._drop_slot = slot

    def _commit_drop(self):
        if self.model().flat_sort_active:
            return
        if not self._drag_rows or self._drop_slot < 0:
            return
        dest = self._drop_slot
        src = self._drag_rows
        m = self.model()
        if m._mod_groups:
            hidden = {r for r in range(m.rowCount())
                      if self.isRowHidden(r, self.rootIndex())}
            if self._drop_collapsed_sep >= 0:
                hidden.difference_update(m.sep_block_rows(self._drop_collapsed_sep))
            m.move_group_drop(
                src, dest, self._drop_group, hidden,
                at_top=(not self._searching
                        and m.display_group_collapsed(self._drop_group)))
        elif m.reverse_mode_active:
            # Reverse-priority drag: resolve the drop in display space with the
            # Tk inverted-mode semantics, then the model uninverts + saves.
            hidden = {r for r in range(m.rowCount())
                      if self.isRowHidden(r, self.rootIndex())}
            if self._drop_collapsed_sep >= 0:
                hidden.difference_update(m.sep_block_rows(self._drop_collapsed_sep))
            m.move_block_display(src, dest, hidden=hidden)
        else:
            m.move_block(src, dest)
        # After a structural change, re-apply spanning + collapse hiding.
        self._apply_separator_spanning()
        self.apply_collapse()

    # ---- external drop: archives from the Downloads tab --------------------
    def move_archive_drag(self, pos):
        if self.on_archives_dropped is None:
            return
        self._extern_drop = True
        self._last_mouse_y = pos.y()
        self._update_drop_slot(self._last_mouse_y)
        if not self._scroll_timer.isActive():
            self._scroll_timer.start()
        self.viewport().update()

    def drop_archives(self, paths, pos):
        self.move_archive_drag(pos)
        slot = self._drop_slot
        separator = self._archive_drop_separator
        self._end_extern_drop()
        if paths and slot >= 0 and self.on_archives_dropped is not None:
            self.on_archives_dropped(paths, slot, separator)

    def _is_archive_drag(self, event) -> bool:
        return (self.on_archives_dropped is not None
                and event.mimeData().hasFormat(ARCHIVE_DROP_MIME))

    def dragEnterEvent(self, event):
        if self._is_archive_drag(event):
            self._extern_drop = True
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if self._extern_drop:
            self.move_archive_drag(event.position().toPoint())
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dragLeaveEvent(self, event):
        if self._extern_drop:
            self._end_extern_drop()
            return
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        if self._extern_drop:
            raw = bytes(event.mimeData().data(ARCHIVE_DROP_MIME)).decode("utf-8")
            paths = [p for p in raw.split("\n") if p]
            event.acceptProposedAction()
            self.drop_archives(paths, event.position().toPoint())
            return
        super().dropEvent(event)

    def _end_extern_drop(self):
        self._extern_drop = False
        self._archive_drop_separator = None
        self._drop_slot = -1
        self._drop_collapsed_sep = -1
        self._drop_group = None
        self._drop_group_end = None
        self._scroll_timer.stop()
        self.viewport().update()

    # ---- continuous autoscroll (Tk cadence: fast, proportional to depth) ---
    def _autoscroll_tick(self):
        if not (self._drag_active or self._extern_drop):
            self._scroll_timer.stop()
            return
        h = self.viewport().height()
        y = self._last_mouse_y
        zone = self._scroll_zone
        bar = self.verticalScrollBar()
        step = 0
        if y < zone:
            depth = (zone - y) / zone               # 0..1
            step = -int(2 + depth * 22)             # up to ~24 px/tick
        elif y > h - zone:
            depth = (y - (h - zone)) / zone
            step = int(2 + depth * 22)
        # Only act when the bar can actually move that direction. At the very
        # bottom (or top) setValue() clamps to a no-op, but re-running
        # _update_drop_slot + repaint every tick against a static viewport lets
        # sub-pixel mouse jitter oscillate the drop slot - the indicator
        # flickers near the Root Folder boundary. Skip the churn when pinned.
        at_edge = (step < 0 and bar.value() <= bar.minimum()) or \
                  (step > 0 and bar.value() >= bar.maximum())
        if step and not at_edge:
            bar.setValue(bar.value() + step)
            self._update_drop_slot(y)
            self.viewport().update()

    def paintEvent(self, event):
        tracing = perftrace.is_enabled()
        paint_started = perf_counter() if tracing else 0.0
        super().paintEvent(event)
        if tracing:
            elapsed = perf_counter() - paint_started
            kind = ("full" if event.rect().contains(self.viewport().rect())
                    else "partial")
            perftrace.mark("ui.paint.modlist.viewport", elapsed)
            perftrace.mark(f"ui.paint.modlist.{kind}", elapsed)
            if kind == "full":
                source = ("after_resize" if self._perf_resize_paint_pending
                          else "other")
                self._perf_resize_paint_pending = False
                perftrace.mark(f"ui.paint.modlist.full.{source}", elapsed)
        # Sticky separator band (hidden during a drag - it would cover the
        # drop zone while autoscrolling toward the top). An external archive
        # drag (Downloads tab) paints the same indicator.
        dragging = self._drag_active or self._extern_drop
        if not dragging:
            self._paint_sticky_separator()
        if self._group_end_markers:
            p = QPainter(self.viewport())
            for row in self._group_end_markers:
                rect = self._group_end_rect(row)
                if rect.intersects(self.viewport().rect()):
                    self.itemDelegate().paint_drop_divider(p, rect)
            p.end()
        if not dragging or self._drop_slot < 0:
            return
        m = self.model()
        n = m.rowCount()
        # A slot that lands ON a pinned boundary row (Root Folder / Overwrite)
        # is a valid drop (the gap between the last mod and Root Folder), but
        # anchoring the line to the boundary row's top() flickers: during
        # autoscroll the boundary rect can be measured mid-layout, so the same
        # slot paints at two heights on consecutive frames. Anchor those to the
        # previous movable row's bottom instead - one stable y for the gap.
        from gui_qt.modlist.model import _PINNED_NAMES
        on_boundary = (0 <= self._drop_slot < n
                       and m.entry(self._drop_slot).name in _PINNED_NAMES)
        # Anchor the line to visible rows only: visualRect() of a hidden row
        # (collapsed block) is empty, which would paint the line at y=0.
        if self._drop_group_end is not None:
            row, inside = self._drop_group_end
            rect = self._group_end_rect(row)
            y = rect.top() if inside else rect.bottom() + 1
        elif self._drop_collapsed_sep >= 0:
            y = self.visualRect(m.index(self._drop_collapsed_sep, 0)).bottom() + 1
        elif (not on_boundary and self._drop_slot < n
                and not self.isRowHidden(self._drop_slot, self.rootIndex())):
            y = self.visualRect(m.index(self._drop_slot, 0)).top()
        else:
            vis = self._visible_rows()
            prev = next((r for r in reversed(vis) if r < self._drop_slot), None)
            if prev is None:
                return
            y = self.visualRect(m.index(prev, 0)).bottom()
        from gui_qt.appearance.theme import active_palette, _c
        p = QPainter(self.viewport())
        pen = QPen(QColor(_c(active_palette(), "HIGHLIGHT_DRAG")))
        pen.setWidth(2)
        p.setPen(pen)
        p.drawLine(24 if self._drop_group else 0, y, self.viewport().width(), y)
        p.end()

    # ---- context menu -----------------------------------------------------
    def _on_context_menu(self, pos):
        from gui_qt.modlist.menu import show_context_menu
        # Over the sticky band, target the pinned separator, not the row under it.
        info = self._sticky_sep_info() if not self._drag_active else None
        if info is not None and info[1].contains(pos):
            index = self.model().index(info[0], 0)
        else:
            index = self.indexAt(pos)
        if index.isValid():
            show_context_menu(self, self.viewport().mapToGlobal(pos), index)

    # ---- column-state persistence (keyed by logical column name) ----------
    def _schedule_save(self):
        if not self._restoring:
            self._save_timer.start()

    def _save_column_state(self):
        if not self.persist_view:
            return
        h = self.header()
        widths = {self.model().column_names()[c]: self.columnWidth(c) for c in range(self.model().columnCount())}
        order = [self.model().column_names()[h.logicalIndex(v)] for v in range(self.model().columnCount())]
        hidden = {self.model().column_names()[c] for c in range(self.model().columnCount()) if self.isColumnHidden(c)}
        sc = h.sortIndicatorSection()
        sort_col = self.model().column_names()[sc] if 0 <= sc < self.model().columnCount() else None
        ascending = h.sortIndicatorOrder() == Qt.AscendingOrder
        column_state.save_state(widths, order, hidden, sort_col, ascending)

    def _restore_column_state(self):
        st = column_state.load_state(columns=self.model().column_names())
        if not (st["widths"] or st["order"] or st["hidden"] or st["sort_col"]):
            # Fresh INI: apply the first-run hidden columns. The user's later
            # choices persist over this.
            for col in _FIRST_RUN_HIDDEN:
                self.setColumnHidden(col, True)
            return
        name_to_col = {n: i for i, n in enumerate(self.model().column_names())}
        for name, w in st["widths"].items():
            if name in name_to_col and name != "Mod Name":  # name stays stretch
                if name in (self.model().column_names()[COL_INSTALLED], self.model().column_names()[COL_UPDATED]):
                    w = max(w, COL_MINS[name_to_col[name]])
                self.setColumnWidth(name_to_col[name], w)
        for name in st["hidden"]:
            if name in name_to_col:
                self.setColumnHidden(name_to_col[name], True)
        # A column added after the state was saved (absent from the persisted
        # order) keeps its first-run default - otherwise e.g. the new Author
        # column would pop up visible for every existing user.
        for col in _FIRST_RUN_HIDDEN:
            if st["order"] and self.model().column_names()[col] not in st["order"]:
                self.setColumnHidden(col, True)
        if (self.model().column_names()[COL_UPDATED] not in st["order"]
                and self.model().column_names()[COL_UPDATED] not in st["widths"]
                and st["sort_col"] != self.model().column_names()[COL_UPDATED]):
            self.setColumnHidden(COL_UPDATED, True)
        h = self.header()
        col = name_to_col.get(st["sort_col"])
        key = self.model().column_sort_key(col, _COL_TO_SORTKEY)
        if key:
            self.model().set_sort(key, st["ascending"])
            h.setSortIndicator(col, Qt.AscendingOrder if st["ascending"] else Qt.DescendingOrder)
        for visual, name in enumerate(st["order"]):
            if name in name_to_col:
                cur = h.visualIndex(name_to_col[name])
                if cur != -1 and cur != visual:
                    h.moveSection(cur, visual)
