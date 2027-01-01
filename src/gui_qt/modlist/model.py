"""Modlist model - QAbstractTableModel over the ModEntry list.

Columns: Mod Name, Category, Flags, Conflicts, Installed, Version, Author,
Priority, Size, Nexus Mod ID, Nexus File ID (the checkbox is painted into
column 0 by the delegate). Fed by read_modlist; metadata columns are backed by
optional dicts keyed by mod name (blank when absent). Index 0 = highest
priority; the Priority column shows a descending number (highest-priority row
= largest value).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime

from gui_qt.runtime.row_flags import RowFlagsRole
from gui_qt.runtime.plugin_columns import ColumnModel

from PySide6.QtCore import (
    Qt, QAbstractTableModel, QModelIndex, QMimeData, QByteArray, Signal,
    QT_TRANSLATE_NOOP,
)

# Crash-proof diagnostic prints (Flatpak stdout can raise BrokenPipeError and
# kill worker threads). See Utils.app_log.safe_print.
from Utils.app_log import safe_print as print  # noqa: A004
from Utils.diagnostics.conflicts import ConflictTimeline, ensure_timeline
from Utils.mods.modlist import ModEntry, read_modlist
from Utils.mods.groups import normalize_groups
from Utils.ui import config as uc
from gui_qt.modlist.groups import ModGrouping
from gui_qt.modlist.external import external
from Utils.filegraph.constants import ARCHIVE_CONFLICT_INTERNAL, OVERWRITE_NAME, ROOT_FOLDER_NAME
from gui_qt.modlist.sort import (
    DIVIDER_NAME, build_display, uninvert_display, make_divider, is_reverse,
)

# UI-only boundary separators: pinned + locked, never written to modlist.txt.
# Overwrite floats at the top, Root Folder at the bottom (Tk parity).
_BOUNDARY_NAMES = (OVERWRITE_NAME, ROOT_FOLDER_NAME)
# All UI-only pinned rows: boundaries + the reverse-mode float divider.
_PINNED_NAMES = _BOUNDARY_NAMES + (DIVIDER_NAME,)


def _installed_display(raw: str) -> str:
    if not raw:
        return ""
    try:
        installed = datetime.fromisoformat(raw)
        if installed.tzinfo is not None:
            installed = installed.astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        return raw[:10]
    if installed.date() == datetime.now().date():
        return installed.strftime("%H:%M")
    return installed.strftime(uc.display_date_pattern(with_time=True))


# Version stamped into a newly created empty mod's meta.ini, and shown in the
# Version column for it right away.
NEW_MOD_VERSION = "1.0"


# Column indices. Existing columns retain their logical positions; new optional
# metadata columns are appended so saved layouts remain compatible.
COL_NAME = 0
COL_CATEGORY = 1
COL_FLAGS = 2
COL_CONFLICTS = 3
COL_INSTALLED = 4
COL_VERSION = 5
COL_AUTHOR = 6
COL_PRIORITY = 7
COL_SIZE = 8
COL_NEXUS_MOD_ID = 9
COL_NEXUS_FILE_ID = 10
COL_CONTENT = 11
COL_UPDATED = 12
COLUMNS = ["Mod Name", "Category", "Flags", "Conflicts", "Installed",
           "Version", "Author", "Priority", "Size", "Nexus Mod ID",
           "Nexus File ID", "Content", "Updated"]

# COLUMNS doubles as canonical persistence keys, so it must stay untranslated;
# headerData() translates each label at display time via self.tr(COLUMNS[i]).
# lupdate can't see through that dynamic tr(), so register the literals here
# under the ModListModel context (QT_TRANSLATE_NOOP marks-for-extraction only,
# returns the string unchanged).
_COLUMN_TR_MARKERS = [
    QT_TRANSLATE_NOOP("ModListModel", "Mod Name"),
    QT_TRANSLATE_NOOP("ModListModel", "Category"),
    QT_TRANSLATE_NOOP("ModListModel", "Flags"),
    QT_TRANSLATE_NOOP("ModListModel", "Conflicts"),
    QT_TRANSLATE_NOOP("ModListModel", "Installed"),
    QT_TRANSLATE_NOOP("ModListModel", "Version"),
    QT_TRANSLATE_NOOP("ModListModel", "Author"),
    QT_TRANSLATE_NOOP("ModListModel", "Priority"),
    QT_TRANSLATE_NOOP("ModListModel", "Size"),
    QT_TRANSLATE_NOOP("ModListModel", "Nexus Mod ID"),
    QT_TRANSLATE_NOOP("ModListModel", "Nexus File ID"),
    QT_TRANSLATE_NOOP("ModListModel", "Content"),
    QT_TRANSLATE_NOOP("ModListModel", "Updated"),
]

# Custom roles for the delegate.
EntryRole = Qt.UserRole + 1        # the ModEntry
ConflictRole = Qt.UserRole + 2     # int: 0 none, 1 wins, -1 loses, 2 mixed (loose)
PriorityRole = Qt.UserRole + 3     # int display priority
FlagsRole = Qt.UserRole + 4        # int bitmask (gui_qt.modlist.data.FLAG_*)
BsaConflictRole = Qt.UserRole + 5  # int: BSA/BA2 archive conflict code
HighlightRole = Qt.UserRole + 6    # int: 0 none, 1 higher(green), -1 lower(red),
                                   #      2 anchor(orange, plugin-selected mod),
                                   #      3 requires(purple), -3 required-by(blue)
UuidConflictRole = Qt.UserRole + 7  # int: BG3 pak module-UUID conflict code
ContentRole = Qt.UserRole + 8      # tuple[(badge_id, from_archive), ...]

_MIME = "application/x-amethyst-modrows"
_ITEM_BASE = Qt.ItemIsEnabled | Qt.ItemIsSelectable
_ITEM_DRAG = _ITEM_BASE | Qt.ItemIsDragEnabled
_ITEM_DROP = _ITEM_BASE | Qt.ItemIsDropEnabled
_ITEM_DRAG_DROP = _ITEM_DRAG | Qt.ItemIsDropEnabled


class ModListModel(ColumnModel, ModGrouping, QAbstractTableModel):
    builtin_columns = COLUMNS
    plugin_columns_changed = Signal()

    # Mods were enabled/disabled and modlist.txt saved. Payload is
    # list[(mod_name, now_enabled)] - the window syncs plugins.txt to it
    # (Tk parity: _sync_plugins_for_toggle).
    enabled_changed = Signal(object)
    # modlist.txt write failed - the window surfaces a toast (console print
    # alone loses the user's reorder/toggle silently).
    save_failed = Signal(str)
    groups_changed = Signal()
    collapse_changed = Signal()
    shared_state_changed = Signal()
    data_batch_finished = Signal()

    def __init__(self, entries: list[ModEntry] | None = None,
                 versions: dict[str, str] | None = None,
                 installed: dict[str, str] | None = None,
                 conflicts: dict[str, int] | None = None):
        super().__init__()
        self.init_plugin_columns()
        self._data_batch_depth = 0
        # Source of truth: entries in natural modlist.txt order (boundaries
        # included). _entries is the DISPLAY list - in default priority order
        # it IS _natural (same object); reversed mode or a sort derives a permutation
        # (plus the divider row in reverse-priority mode). Both hold the same
        # ModEntry objects, so per-entry edits need no translation; save()
        # always writes from _natural.
        self._natural: list[ModEntry] = entries or []
        self._entries: list[ModEntry] = self._natural
        self._external_entries = []
        self._external_profile_path = None
        self._priority_by_entry: dict[int, int] | None = None
        # Mod names as of the last load from disk. save() needs it to tell a
        # user removal (was in baseline, now gone → drop) from an entry an
        # install worker added after we loaded (in neither → keep).
        self._baseline_names: set[str] = {
            e.name for e in self._natural if not e.is_separator}
        # Active column sort ("name"/"category"/…/"priority") + direction.
        self._sort_key: str | None = None
        self._sort_ascending: bool = True
        self._default_priority_reversed: bool = False
        # Explicit "hide separators" filter state; non-priority sorts hide
        # separators independently of this persisted filter.
        self._separators_hidden: bool = False
        # Reverse-mode divider entry, reused across rebuilds so an unchanged
        # layout compares identical (no spurious layoutChanged).
        self._divider: ModEntry = make_divider()
        self._versions = versions or {}
        self._installed = installed or {}
        self._updated = {}
        self._categories: dict[str, str] = {}
        # Nexus uploader per mod (meta.ini uploadedBy - Author column).
        self._authors: dict[str, str] = {}
        # Preferred store summary per mod (Nexus, then Thunderstore fallback) -
        # backs the name-column hover tooltip only (no column of its own).
        self._descriptions: dict[str, str] = {}
        # Formatted mod folder sizes ("12 MB"). Computed lazily - only when the
        # Size column is visible - so a default-hidden Size costs no disk walk.
        self._sizes: dict[str, str] = {}
        # Raw byte counts backing the Size column sort.
        self._size_bytes: dict[str, int] = {}
        self._nexus_mod_ids: dict[str, int] = {}
        self._nexus_file_ids: dict[str, int] = {}
        # Content badges per mod (Content column) as (badge_id, from_archive)
        # tuples. Computed lazily - only when the Content column is visible -
        # so a default-hidden Content column costs no backend query.
        self._content: dict[str, tuple] = {}
        self._conflicts = conflicts or {}
        self._bsa_conflicts: dict[str, int] = {}
        self._uuid_conflicts: dict[str, int] = {}
        self._flags: dict[str, int] = {}
        self._row_flags: dict = {}
        self._mod_links = {}
        # Per-mod user note text (for the Note flag's hover tooltip). Kept in sync
        # with the FLAG_NOTE bit; empty when no note.
        self._notes: dict[str, str] = {}
        # Mods modified in the Mod Files tab (excluded files / strip prefixes).
        # Kept separate from the meta-derived flags so a meta refresh doesn't
        # drop it; OR'd into the FlagsRole bitmask. See modlist_data.FLAG_MODIFIED_MF.
        self._modified_mf: set[str] = set()
        # Filemap-derived flag overlays (computed during the conflict/filemap
        # rebuild, not from meta.ini): mods with pre-RTX (natives/x64) files and
        # mods that own files with a custom root-routing rule. OR'd into FlagsRole.
        self._prertx_mods: set[str] = set()
        self._root_rule_mods: set[str] = set()
        self._skse_issues: dict[str, tuple] = {}
        # Live overlay: mods whose FOMOD recorded a fileDependency plugin that is
        # now present + enabled in the load order (→ rerun the FOMOD), mapped to
        # ("pending"|"active", [plugin names]) for the tooltip. Computed on every
        # plugin reload from meta.ini fomodPendingDeps. See FLAG_RERUN_FOMOD.
        self._rerun_fomod_mods: dict[str, tuple[str, list[str]]] = {}
        # Highlight state: mod names tinted green (wins over selection) / red
        # (loses to selection), and a set of "anchor" mods (orange) - the mod a
        # selected plugin belongs to. Driven by the view's cross-panel wiring.
        self._hl_higher: set[str] = set()
        self._hl_lower: set[str] = set()
        self._hl_anchor: set[str] = set()
        # Requirement highlights (View Requirements tab): mods the selection
        # requires (purple) / mods that require the selection (blue). Mutually
        # exclusive with the conflict sets - every set_highlights call replaces
        # all five, so whichever mode is active empties the other.
        self._hl_requires: set[str] = set()
        self._hl_required_by: set[str] = set()
        # When set, toggle/reorder edits are written back here.
        self.modlist_path = None
        # Optional callback invoked after a save (e.g. to rebuild conflicts).
        self.on_saved = None
        # Separator state (keyed by separator display name), persisted per
        # profile. collapsed → its mods are hidden; locked → its block can't be
        # dragged. Set via set_separator_state(); persistence lives in the view.
        self._collapsed: set[str] = set()
        self._sep_locks: dict[str, bool] = {}
        # Custom separator background colours, keyed by the internal
        # `..._separator` name (matches the Tk / profile_state storage key).
        self._sep_colors: dict[str, str] = {}
        # Custom deployment overrides ({"path","raw","mode","merge"}), keyed by
        # the internal name - drives the path badge painted on the separator.
        self._sep_deploy: dict[str, dict] = {}
        # Per-row memo for _separator_highlight (block walk is O(block size)
        # and data() asks per paint). Cleared on highlight/collapse/entry edits.
        self._sep_hl_cache: dict[int, int] = {}
        self._block_summary_cache: dict = {}
        self._sep_priority_cache: dict[int, str] = {}
        self.dataChanged.connect(self._invalidate_separator_cache)
        # File counts for the pinned Overwrite / Root Folder boundary rows -
        # they own a folder rather than a block of mods, so the "(N)" they show
        # counts files on disk. Filled by an async walk (see the app's
        # _refresh_boundary_counts); empty until it lands.
        self._boundary_counts: dict[str, int] = {}
        self._init_groups()
        self.groups_changed.connect(self._sep_hl_cache.clear)
        for signal in (self.modelReset, self.rowsInserted, self.rowsRemoved,
                       self.rowsMoved, self.layoutChanged):
            signal.connect(self._invalidate_priority_cache)

    def _invalidate_priority_cache(self, *_args) -> None:
        self._priority_by_entry = None
        self._group_row_map = None
        self._group_summary_cache.clear()
        self._invalidate_separator_cache()

    def _invalidate_separator_cache(self, _first=None, _last=None, roles=()) -> None:
        if roles and set(roles) == {HighlightRole}:
            return
        if not roles or EntryRole in roles:
            self._sep_hl_cache.clear()
        self._block_summary_cache.clear()
        self._sep_priority_cache.clear()

    @contextmanager
    def _batch_data_changes(self):
        self._data_batch_depth += 1
        try:
            yield
        finally:
            self._data_batch_depth -= 1
            if not self._data_batch_depth:
                self.data_batch_finished.emit()

    # ---- loading ----------------------------------------------------------
    @classmethod
    def from_modlist(cls, modlist_path, **kw) -> "ModListModel":
        return cls(read_modlist(modlist_path), **kw)

    @staticmethod
    def _with_boundaries(entries: list[ModEntry]) -> list[ModEntry]:
        """Wrap raw entries with the pinned Overwrite (top) + Root Folder
        (bottom) boundary separators. They're locked + UI-only."""
        body = [e for e in entries if e.name not in _PINNED_NAMES]
        top = ModEntry(OVERWRITE_NAME, True, True, True)
        bot = ModEntry(ROOT_FOLDER_NAME, True, True, True)
        return [top] + body + [bot]

    def set_entries(self, entries: list[ModEntry], mod_groups=None) -> None:
        self.beginResetModel()
        if self._external_profile_path != self.modlist_path:
            self._external_entries = []
        self._natural = self._with_boundaries(entries)
        if mod_groups is not None:
            from copy import deepcopy
            self._saved_mod_groups = deepcopy(mod_groups)
        self._mod_groups = normalize_groups(
            self._mod_groups if mod_groups is None else mod_groups, self._natural)
        from Utils.mods.groups import with_group_headers
        self._natural = with_group_headers(self._natural, self._mod_groups)
        self._index_groups()
        self._sync_group_headers()
        self._entries = self._derive_display()
        self._sep_hl_cache.clear()
        self._baseline_names = {
            e.name for e in entries if not e.is_separator}
        self.endResetModel()

    # ---- column sorting -----------------------------------------------------
    @property
    def default_priority_reversed(self) -> bool:
        return self._default_priority_reversed

    def set_default_priority_mode(self, reversed_mode: bool) -> None:
        was_flat = self.flat_sort_active
        self._default_priority_reversed = bool(reversed_mode)
        self._sort_key = None
        self._sort_ascending = True
        self._rebuild_display(force=was_flat)

    def set_sort(self, key: str | None, ascending: bool = True) -> None:
        """Set (or clear with None) the active column sort and rebuild the
        display order. The natural order is untouched."""
        key = key or None
        ascending = bool(ascending)
        if (key, ascending) == (self._sort_key, self._sort_ascending):
            return
        was_flat = self.flat_sort_active
        self._sort_key = key
        self._sort_ascending = ascending
        self._rebuild_display(force=was_flat != self.flat_sort_active)

    def sort_state(self) -> tuple[str | None, bool]:
        return self._sort_key, self._sort_ascending

    @property
    def flat_sort_active(self) -> bool:
        return self._sort_key not in (None, "priority")

    def set_separators_hidden(self, hidden: bool) -> None:
        """Tell the model whether the explicit 'hide separators' filter is active."""
        hidden = bool(hidden)
        if hidden == self._separators_hidden:
            return
        self._separators_hidden = hidden

    @property
    def reverse_mode_active(self) -> bool:
        """True in reverse-priority mode (priority ascending, 0 at top)."""
        if self._sort_key is None:
            return self._default_priority_reversed
        return is_reverse(self._sort_key, self._sort_ascending)

    def natural_entries(self, *, include_headers=False) -> list[ModEntry]:
        """Natural order, with boundaries; cosmetic headers are opt-in."""
        return (self._natural if include_headers else
                [e for e in self._natural if not e.is_group_header])

    def _sort_ctx(self) -> dict:
        """Per-name data dicts for the sort key functions. Flags are the
        effective bits (meta flags + the filemap/Mod-Files overlays)."""
        flags: dict[str, int] = {}
        for e in self._natural:
            if not e.is_separator:
                flags[e.name] = self._effective_flags(e.name)
        return {
            "categories": self._categories,
            "versions": self._versions,
            "installed": self._installed,
            "updated": self._updated,
            "authors": self._authors,
            "size_bytes": self._size_bytes,
            "nexus_mod_ids": self._nexus_mod_ids,
            "nexus_file_ids": self._nexus_file_ids,
            "flags": flags,
            "column_values": self._column_values,
            "row_flags": self._row_flags,
            "conflicts": self._conflicts,
            "content": self._content,
        }

    def _derive_display(self) -> list[ModEntry]:
        key, ascending = self._sort_key, self._sort_ascending
        if key is None and self._default_priority_reversed:
            key, ascending = "priority", True
        if not key and not self._mod_groups:
            base = self._natural
        else:
            base = build_display(self._natural, key,
                             ascending, self._sort_ctx() if key else {},
                             divider=self._divider,
                             mod_groups=self._mod_groups)
        return base + self._external_entries if self._external_entries else base

    def set_external_entries(self, entries):
        if entries == self._external_entries:
            return False
        if any(not external(e) for e in entries):
            raise ValueError('External rows must be display-only entries.')
        start = len(self._entries) - len(self._external_entries)
        same_order = [e.name for e in entries] == [e.name for e in self._external_entries]
        if same_order:
            self._external_entries = list(entries)
            self._entries = self._derive_display()
            if entries:
                self.dataChanged.emit(self.index(start, 0), self.index(self.rowCount() - 1, self.columnCount() - 1),
                                      [EntryRole, Qt.DisplayRole, Qt.ToolTipRole])
        else:
            if self._external_entries:
                self.beginRemoveRows(QModelIndex(), start, self.rowCount() - 1)
                self._external_entries = []
                self._entries = self._derive_display()
                self.endRemoveRows()
            if entries:
                self.beginInsertRows(QModelIndex(), start, start + len(entries) - 1)
                self._external_entries = list(entries)
                self._entries = self._derive_display()
                self.endInsertRows()
        self._external_profile_path = self.modlist_path
        self._priority_by_entry = None
        self._sep_hl_cache.clear()
        return True

    def _rebuild_display(self, *, force: bool = False) -> None:
        """Re-derive the display list from the natural order + active sort.
        Uses layoutChanged with a persistent-index remap (by entry identity)
        so selection/scroll follow the rows. No-op if the order is unchanged."""
        self._priority_by_entry = None
        old = self._entries
        new = self._derive_display()
        if (not force and len(new) == len(old)
                and all(a is b for a, b in zip(new, old))):
            self._entries = new
            return
        self.layoutAboutToBeChanged.emit()
        old_persist = self.persistentIndexList()
        pos_by_id = {id(e): i for i, e in enumerate(new)}
        headers_by_name = {e.name: i for i, e in enumerate(new) if e.is_group_header}
        self._entries = new
        new_persist = []
        for idx in old_persist:
            e = old[idx.row()] if 0 <= idx.row() < len(old) else None
            r = pos_by_id.get(id(e), -1) if e is not None else -1
            if r < 0 and e is not None and e.is_group_header:
                r = headers_by_name.get(e.name, -1)
            new_persist.append(self.index(r, idx.column()) if r >= 0
                               else QModelIndex())
        self.changePersistentIndexList(old_persist, new_persist)
        self._sep_hl_cache.clear()
        self.layoutChanged.emit()

    def _resort_if_key(self, *keys: str) -> None:
        """Rebuild the display when the active sort depends on data that just
        changed (avoids rebuild storms from unrelated async setters)."""
        if self._sort_key in keys:
            self._rebuild_display()

    def set_meta(self, versions: dict[str, str], installed: dict[str, str],
                 categories: dict[str, str],
                 descriptions: "dict[str, str] | None" = None,
                 authors: "dict[str, str] | None" = None,
                 nexus_mod_ids: "dict[str, int] | None" = None,
                 nexus_file_ids: "dict[str, int] | None" = None,
                 updated: "dict[str, str] | None" = None) -> None:
        """Set the meta.ini-derived column data, repaint it, and re-sort if the
        active sort reads it. The reload pushes entries first and applies the
        meta async (reading one ini per mod is disk work).

        *descriptions* backs the name-column hover tooltip (no column repaint)."""
        self._versions = versions or {}
        self._installed = installed or {}
        self._updated = updated or {}
        self._categories = categories or {}
        self._descriptions = descriptions or {}
        self._authors = authors or {}
        self._nexus_mod_ids = nexus_mod_ids or {}
        self._nexus_file_ids = nexus_file_ids or {}
        if self._entries:
            self.dataChanged.emit(
                self.index(0, COL_CATEGORY),
                self.index(len(self._entries) - 1, COL_UPDATED),
                [Qt.DisplayRole])
        self._resort_if_key(
            "version", "installed", "updated", "category", "author",
            "nexus_mod_id", "nexus_file_id")

    def set_nexus_ids(self, mod_ids: dict[str, int],
                      file_ids: dict[str, int]) -> None:
        self._nexus_mod_ids = mod_ids or {}
        self._nexus_file_ids = file_ids or {}
        if self._entries:
            self.dataChanged.emit(
                self.index(0, COL_NEXUS_MOD_ID),
                self.index(len(self._entries) - 1, COL_NEXUS_FILE_ID),
                [Qt.DisplayRole])
        self._resort_if_key("nexus_mod_id", "nexus_file_id")

    def set_version(self, name: str, version: str) -> None:
        version = (version or "").strip()
        if self._versions.get(name, "") == version:
            return
        if version:
            self._versions[name] = version
        else:
            self._versions.pop(name, None)
        self._resort_if_key("version")
        row = next((r for r, e in enumerate(self._entries)
                    if not e.is_separator and e.name == name), -1)
        if row >= 0:
            idx = self.index(row, COL_VERSION)
            self.dataChanged.emit(idx, idx, [Qt.DisplayRole, Qt.EditRole])

    def set_sizes(self, sizes: dict[str, str],
                  size_bytes: dict[str, int] | None = None) -> None:
        """Set formatted mod sizes (Size column) + raw bytes (Size sort).
        Repaints just that column - used when the user enables Size from the
        column menu after first load."""
        self._sizes = sizes or {}
        if size_bytes is not None:
            self._size_bytes = size_bytes or {}
        if self._entries:
            self.dataChanged.emit(self.index(0, COL_SIZE),
                                  self.index(len(self._entries) - 1, COL_SIZE),
                                  [Qt.DisplayRole])
        self._resort_if_key("size")

    def set_content(self, content: dict) -> None:
        """Set per-mod content badges (Content column). Repaints just that
        column - used when the user enables Content from the column menu."""
        self._content = content or {}
        if self._entries:
            self.dataChanged.emit(self.index(0, COL_CONTENT),
                                  self.index(len(self._entries) - 1, COL_CONTENT),
                                  [ContentRole, Qt.DisplayRole])
        self._resort_if_key("content")

    def set_flags(self, flags: dict[str, int]) -> None:
        self._flags = flags or {}
        if self._entries:
            self.dataChanged.emit(self.index(0, COL_FLAGS),
                                  self.index(len(self._entries) - 1, COL_FLAGS),
                                  [FlagsRole, Qt.DisplayRole])
        self._resort_if_key("flags")

    def set_notes(self, notes: dict[str, str]) -> None:
        """Store per-mod note text (for the Note flag's hover tooltip)."""
        self._notes = notes or {}
        self.shared_state_changed.emit()

    def note_for(self, name: str) -> str:
        return self._notes.get(name, "")

    def set_modified_mf(self, mods: set[str]) -> None:
        """Set which mods are modified in the Mod Files tab (overlays the
        FLAG_MODIFIED_MF eye icon in the Flags column)."""
        self._modified_mf = set(mods or ())
        self._emit_flags_changed()

    def set_prertx_mods(self, mods: set[str]) -> None:
        """Set which mods contain pre-RTX (natives/x64) files - the info icon
        (filemap-derived overlay)."""
        self._prertx_mods = set(mods or ())
        self._emit_flags_changed()

    def set_root_rule_mods(self, mods: set[str]) -> None:
        """Set which mods own files with a custom root-routing rule - the root
        icon (filemap-derived overlay)."""
        self._root_rule_mods = set(mods or ())
        self._emit_flags_changed()

    def set_skse_issues(self, issues: dict[str, tuple]) -> None:
        if self._skse_issues != issues:
            self._skse_issues = dict(issues)
            self._emit_flags_changed()

    def skse_issues_for(self, name: str) -> tuple:
        return self._skse_issues.get(name, ())

    def set_rerun_fomod_mods(self, mods) -> None:
        """Set which mods have a recorded FOMOD fileDependency plugin now present
        in the load order - the rerun-FOMOD icon (live overlay, recomputed on
        each plugin reload). *mods* maps mod name → ``("pending"|"active",
        [plugin names])`` for the hover tooltip (a bare iterable of names is
        accepted with empty reasons). See FLAG_RERUN_FOMOD."""
        if isinstance(mods, dict):
            self._rerun_fomod_mods = dict(mods)
        else:
            self._rerun_fomod_mods = {n: ("", []) for n in (mods or ())}
        self._emit_flags_changed()

    def rerun_fomod_reason(self, name: str):
        """``("pending"|"active", [plugin names])`` behind *name*'s rerun-FOMOD
        flag, or None - read by the delegate's flag tooltip."""
        return self._rerun_fomod_mods.get(name)

    def _emit_flags_changed(self) -> None:
        with self._batch_data_changes():
            if self._entries:
                self.dataChanged.emit(self.index(0, COL_FLAGS),
                                      self.index(len(self._entries) - 1, COL_FLAGS),
                                      [FlagsRole, Qt.DisplayRole])
                for row, entry in enumerate(self._entries):
                    if entry.name in _BOUNDARY_NAMES:
                        index = self.index(row, COL_NAME)
                        self.dataChanged.emit(
                            index, index, [FlagsRole, Qt.DisplayRole])
            self._resort_if_key("flags")

    def set_filemap_results(self, conflicts: dict[str, int],
                            bsa_conflicts: dict[str, int],
                            prertx: set[str], root_rule: set[str],
                            uuid_conflicts: "dict[str, int] | None" = None) -> None:
        """Apply everything a filemap rebuild produces for this model in ONE
        dataChanged pass. Equivalent to set_conflicts + set_prertx_mods +
        set_root_rule_mods, but those each emit a full-table dataChanged -
        three repaint/relayout storms per rebuild on a big modlist."""
        self._conflicts = conflicts or {}
        self._bsa_conflicts = bsa_conflicts or {}
        self._uuid_conflicts = uuid_conflicts or {}
        self._prertx_mods = set(prertx or ())
        self._root_rule_mods = set(root_rule or ())
        if self._entries:
            # COL_NAME..COL_CONFLICTS spans the Flags column too.
            self.dataChanged.emit(
                self.index(0, COL_NAME),
                self.index(len(self._entries) - 1, COL_CONFLICTS),
                [ConflictRole, BsaConflictRole, UuidConflictRole, FlagsRole,
                 Qt.DisplayRole])
        self._resort_if_key("conflicts", "flags")

    def set_conflicts(self, conflicts: dict[str, int],
                      bsa_conflicts: dict[str, int] | None = None,
                      uuid_conflicts: "dict[str, int] | None" = None) -> None:
        self._conflicts = conflicts or {}
        if bsa_conflicts is not None:
            self._bsa_conflicts = bsa_conflicts or {}
        if uuid_conflicts is not None:
            self._uuid_conflicts = uuid_conflicts or {}
        if self._entries:
            self.dataChanged.emit(self.index(0, COL_NAME),
                                  self.index(len(self._entries) - 1, COL_CONFLICTS),
                                  [ConflictRole, BsaConflictRole,
                                   UuidConflictRole, Qt.DisplayRole])
        self._resort_if_key("conflicts")

    def apply_conflict_delta(
        self,
        conflicts: dict[str, int],
        bsa_conflicts: dict[str, int],
        uuid_conflicts: dict[str, int],
        changed_mods,
        prertx_mods=None,
        root_rule_mods=None,
    ) -> None:
        """Publish one native delta and repaint only affected mod rows."""
        self._conflicts = conflicts or {}
        self._bsa_conflicts = bsa_conflicts or {}
        self._uuid_conflicts = uuid_conflicts or {}
        capabilities_changed = (
            prertx_mods is not None or root_rule_mods is not None)
        if prertx_mods is not None:
            self._prertx_mods = set(prertx_mods)
        if root_rule_mods is not None:
            self._root_rule_mods = set(root_rule_mods)
        names = set(changed_mods or ())
        rows = sorted(
            index for index, entry in enumerate(self._entries)
            if not entry.is_separator and entry.name in names
        )
        with self._batch_data_changes():
            start = previous = None
            for row in rows + [None]:
                if start is None:
                    start = previous = row
                    continue
                if row is not None and row == previous + 1:
                    previous = row
                    continue
                roles = [ConflictRole, BsaConflictRole, UuidConflictRole]
                if capabilities_changed:
                    roles.append(FlagsRole)
                roles.append(Qt.DisplayRole)
                self.dataChanged.emit(
                    self.index(start, COL_NAME),
                    self.index(previous, COL_CONFLICTS),
                    roles,
                )
                start = previous = row
            sort_keys = (("conflicts", "flags") if capabilities_changed
                         else ("conflicts",))
            self._resort_if_key(*sort_keys)

    def set_bsa_conflicts(self, bsa_conflicts: dict[str, int]) -> None:
        """Update ONLY the BSA conflict codes, leaving loose conflicts + flags
        untouched. Used when a plugin toggle/reorder changes BSA load order -
        the filemap/loose conflicts are unaffected, so only the BSA icons need
        repainting (Tk parity: recompute_bsa_conflicts)."""
        self._bsa_conflicts = bsa_conflicts or {}
        if self._entries:
            self.dataChanged.emit(self.index(0, COL_NAME),
                                  self.index(len(self._entries) - 1, COL_CONFLICTS),
                                  [BsaConflictRole, Qt.DisplayRole])
        self._resort_if_key("conflicts")

    def loose_conflict_code(self, name: str) -> int:
        """Loose-file conflict code for *name* (0 when the mod has no loose
        conflict; BSA-only conflicts don't count)."""
        return self._conflicts.get(name, 0)

    def _separator_highlight(self, row: int, e) -> int:
        """A separator is tinted ONLY when collapsed AND one of its child mods is
        a highlight partner (Tk parity - an expanded block tints the child mod
        directly instead). anchor(2) > higher(1) > lower(-1).
        Cached per row - data() asks for this on every paint, and the block walk
        is O(block size). Invalidated on highlight/collapse/entry changes."""
        cached = self._sep_hl_cache.get(row)
        if cached is not None:
            return cached
        code = self._separator_highlight_compute(row, e)
        self._sep_hl_cache[row] = code
        return code

    def _separator_highlight_compute(self, row: int, e) -> int:
        # [Overwrite] is a boundary separator but DOES light up (green) when it
        # wins over the selection - same as Tk. Root Folder never highlights.
        if e.name == OVERWRITE_NAME:
            if e.name in self._hl_anchor:
                return 2
            if e.name in self._hl_higher:
                return 1
            if e.name in self._hl_lower:
                return -1
            return 0
        if e.name in _BOUNDARY_NAMES:
            return 0
        grouped = self.is_group_collapsed(e.name)
        if not grouped and e.display_name not in self._collapsed:
            return 0
        anchor = requires = required_by = higher = lower = False
        for r in (self.group_rows(e.name) if grouped else self.sep_block_rows(row)):
            name = self._entries[r].name
            if name in self._hl_anchor:
                anchor = True
            elif name in self._hl_requires:
                requires = True
            elif name in self._hl_required_by:
                required_by = True
            elif name in self._hl_higher:
                higher = True
            elif name in self._hl_lower:
                lower = True
        if anchor:
            return 2
        if requires:
            return 3
        if required_by:
            return -3
        if higher:
            return 1
        if lower:
            return -1
        return 0

    def _highlight_code(self, row: int, e) -> int:
        if external(e):
            return 0
        if e.is_separator or self.display_group_collapsed(e.name):
            return self._separator_highlight(row, e)
        if e.name in self._hl_anchor:
            return 2
        if e.name in self._hl_requires:
            return 3
        if e.name in self._hl_required_by:
            return -3
        if e.name in self._hl_higher:
            return 1
        if e.name in self._hl_lower:
            return -1
        return 0

    def highlight_marks(self) -> list[tuple[int, int]]:
        names = (self._hl_anchor | self._hl_requires | self._hl_required_by
                 | self._hl_higher | self._hl_lower)
        if not names:
            return []
        groups = {} if self.flat_sort_active else self._mod_groups
        return [(row, code) for row, entry in enumerate(self._entries)
                if (entry.name in names or entry.is_separator or entry.name in groups)
                and (code := self._highlight_code(row, entry))]

    def set_highlights(self, higher=None, lower=None, anchor=None,
                       requires=None, required_by=None) -> None:
        """Update conflict/anchor/requirement highlight sets and repaint the
        affected rows.

        Diff-aware: a no-op refresh (e.g. the per-rebuild self-highlight
        reapply with unchanged partners) emits nothing, and a real change
        repaints only the span of rows whose tint flipped - a full-table
        HighlightRole dataChanged costs ~50-150 ms on a 550-row modlist and
        this runs after every conflict rebuild."""
        higher = set(higher or ())
        lower = set(lower or ())
        anchor = set(anchor or ())
        requires = set(requires or ())
        required_by = set(required_by or ())
        if (higher == self._hl_higher and lower == self._hl_lower
                and anchor == self._hl_anchor
                and requires == self._hl_requires
                and required_by == self._hl_required_by):
            return
        changed = ((self._hl_higher ^ higher) | (self._hl_lower ^ lower)
                   | (self._hl_anchor ^ anchor)
                   | (self._hl_requires ^ requires)
                   | (self._hl_required_by ^ required_by))
        self._hl_higher = higher
        self._hl_lower = lower
        self._hl_anchor = anchor
        self._hl_requires = requires
        self._hl_required_by = required_by
        self._sep_hl_cache.clear()
        if not self._entries:
            return
        # Rows to repaint: mods whose membership flipped + collapsed separators
        # (their tint summarises hidden children; expanded ones never tint -
        # except Overwrite, which is covered by the name check).
        collapsed_groups = {name for name, group in self._mod_groups.items()
                            if group.get("collapsed")}
        rows = [i for i, e in enumerate(self._entries)
                if e.name in changed
                or (e.is_separator and e.display_name in self._collapsed)
                or e.name in collapsed_groups]
        if not rows:
            return
        self.dataChanged.emit(self.index(min(rows), 0),
                              self.index(max(rows), self.columnCount() - 1),
                              [HighlightRole])

    # ---- Qt model interface ----------------------------------------------
    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._entries)

    def columnCount(self, parent=QModelIndex()):
        return len(self.column_names())

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            # TkStyleHeader paints the label itself (elided clear of the sort
            # triangle) - it suppresses the native text for the chrome pass.
            if getattr(self, "_suppress_header_text", False):
                return ""
            # The Name column hosts the column-menu button at its left edge;
            # pad the (left-aligned) label so it isn't drawn under the button.
            # Display-only + TRANSLATED - persistence still keys off the
            # canonical (untranslated) COLUMNS names elsewhere.
            label = self.column_label(section)
            if section == COL_NAME:
                return "    " + label
            return label
        return None

    def _priority_for_row(self, row: int) -> int:
        """Natural-order priority number for a display row."""
        e = self._entries[row]
        if e.is_separator:
            return -1
        if self._priority_by_entry is None:
            priority = 0
            cache = {}
            for entry in reversed(self._natural):
                if not entry.is_separator and not entry.is_group_header:
                    cache[id(entry)] = priority
                    priority += 1
            self._priority_by_entry = cache
        return self._priority_by_entry.get(id(e), -1)

    def set_mod_links(self, links):
        self._mod_links = links
        self._emit_flags_changed()

    def _effective_flags(self, name: str) -> int:
        """Meta flag bits + the Mod-Files / filemap-derived overlays."""
        from gui_qt.modlist.data import (
            FLAG_MODIFIED_MF, FLAG_PRERTX, FLAG_ROOT_RULE, FLAG_RERUN_FOMOD,
            FLAG_SKSE_INCOMPATIBLE, FLAG_SYMLINK)
        bits = self._flags.get(name, 0)
        if name in self._mod_links:
            bits |= FLAG_SYMLINK
        if name in self._modified_mf:
            bits |= FLAG_MODIFIED_MF
        if name in self._prertx_mods:
            bits |= FLAG_PRERTX
        if name in self._root_rule_mods:
            bits |= FLAG_ROOT_RULE
        if name in self._rerun_fomod_mods:
            bits |= FLAG_RERUN_FOMOD
        if name in self._skse_issues:
            bits |= FLAG_SKSE_INCOMPATIBLE
        return bits

    def sep_block_content(self, block) -> tuple:
        """Union of the content badges across *block* display rows, in
        BADGE_ORDER - the collapsed-separator/group summary.

        A badge is archive-toned only when every member carrying it got it from
        an archive, the same loose-wins rule compute_badges applies to a single
        mod. Walks the dict directly (like sep_block_summary) rather than going
        back through data() per row."""
        from gui_qt.modlist.content import BADGE_ORDER
        loose, packed = set(), set()
        for row in block:
            entry = self._entries[row]
            if entry.is_separator:
                continue
            for badge, from_archive in self._content.get(entry.name, ()):
                (packed if from_archive else loose).add(badge)
        return tuple(
            (badge, badge not in loose)
            for badge in BADGE_ORDER if badge in (loose | packed)
        )

    def _group_content(self, name) -> tuple:
        """Union of a collapsed group's content badges."""
        return self.sep_block_content(self.group_rows(name))

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        e = self._entries[index.row()]
        col = index.column()

        if role == EntryRole:
            return e
        if role == HighlightRole:
            return self._highlight_code(index.row(), e)
        if external(e):
            if role == Qt.DisplayRole:
                if col == COL_NAME:
                    return e.display_name
                key = {COL_CATEGORY: 'category', COL_VERSION: 'version', COL_AUTHOR: 'author',
                       COL_SIZE: 'size', COL_INSTALLED: 'installed', COL_UPDATED: 'updated'}.get(col)
                return e.values.get(key, '')
            if role == Qt.ToolTipRole:
                return e.tooltip or self.tr('Read-only entry managed by a plugin.')
            if role in (FlagsRole, ConflictRole, BsaConflictRole, UuidConflictRole):
                return 0
            if role == PriorityRole:
                return -1
            if role in (RowFlagsRole, ContentRole):
                return ()
            return None
        if col >= len(COLUMNS) and role in (Qt.DisplayRole, Qt.ToolTipRole, Qt.TextAlignmentRole):
            return self.plugin_column_data(e.name, col, role)
        if role == RowFlagsRole:
            if self.display_group_collapsed(e.name):
                return self.row_flag_summary(self.group_rows(e.name))
            if e.is_separator:
                return (self.row_flag_summary(self.sep_block_rows(index.row()))
                        if self.is_collapsed(e.display_name) else ())
            return self._row_flags.get(e.name, ())
        if self.display_group_collapsed(e.name):
            summary_roles = (FlagsRole, ConflictRole, BsaConflictRole, UuidConflictRole)
            if role in summary_roles:
                return self.group_summary(e.name)[summary_roles.index(role)]
            if role == ContentRole:
                return self._group_content(e.name)
        if role == ContentRole:
            return () if e.is_separator else self._content.get(e.name, ())
        if role == ConflictRole:
            # Filegraph publishes the authoritative zero shortly after a
            # toggle, but the row's enabled state changes synchronously.  A
            # disabled provider must never retain its previous conflict icon
            # while that reconcile is in flight (or if a stale presentation
            # cache survives a profile switch).
            return (0 if e.is_separator or not e.enabled
                    else self._conflicts.get(e.name, 0))
        if role == BsaConflictRole:
            code = self._bsa_conflicts.get(e.name, 0)
            return code if not e.is_separator and (e.enabled or code == ARCHIVE_CONFLICT_INTERNAL) else 0
        if role == UuidConflictRole:
            return (0 if e.is_separator or not e.enabled
                    else self._uuid_conflicts.get(e.name, 0))
        if role == FlagsRole:
            if not e.is_separator:
                return self._effective_flags(e.name)
            if e.name in _BOUNDARY_NAMES and e.name in self._modified_mf:
                from gui_qt.modlist.data import FLAG_MODIFIED_MF
                return FLAG_MODIFIED_MF
            return 0
        if role == PriorityRole:
            return self._priority_for_row(index.row())

        if role == Qt.EditRole and col == COL_VERSION:
            return "" if e.is_separator else self._versions.get(e.name, "")

        if role == Qt.DisplayRole:
            if e.is_separator:
                return e.display_name if col == COL_NAME else ""
            if col == COL_NAME:
                return e.display_name
            if col == COL_CATEGORY:
                return self._categories.get(e.name, "")
            if col == COL_VERSION:
                return self._versions.get(e.name, "") or "N/A"
            if col == COL_INSTALLED:
                return _installed_display(self._installed.get(e.name, ""))
            if col == COL_UPDATED:
                return _installed_display(self._updated.get(e.name, ""))
            if col == COL_AUTHOR:
                return self._authors.get(e.name, "")
            if col == COL_SIZE:
                return self._sizes.get(e.name, "")
            if col == COL_NEXUS_MOD_ID:
                value = self._nexus_mod_ids.get(e.name, 0)
                return str(value) if value > 0 else ""
            if col == COL_NEXUS_FILE_ID:
                value = self._nexus_file_ids.get(e.name, 0)
                return str(value) if value > 0 else ""
            if col == COL_PRIORITY:
                p = self._priority_for_row(index.row())
                return str(p) if p >= 0 else ""
            return ""
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemIsDropEnabled
        e = self._entries[index.row()]
        if external(e):
            return _ITEM_BASE
        # The reverse-mode float divider is a pure visual marker: enabled only
        # (not selectable, not draggable, not a drop target).
        if e.name == DIVIDER_NAME:
            return Qt.ItemIsEnabled
        # Draggable unless pinned: boundary separators + locked MODS can't be
        # dragged (a regular separator reads as locked=True but IS draggable).
        pinned = (self.flat_sort_active or e.name in _BOUNDARY_NAMES
                  or (not e.is_separator and e.locked))
        if e.is_separator:
            return _ITEM_BASE if pinned else _ITEM_DRAG
        return _ITEM_DROP if pinned else _ITEM_DRAG_DROP

    # ---- drop-validity (keep boundary separators pinned) ------------------
    def _movable_span(self) -> tuple[int, int]:
        """[lo, hi) row range mods may live in: below a leading locked
        separator (Overwrite) and above a trailing locked one (Root Folder)."""
        lo, hi = 0, len(self._entries) - len(self._external_entries)
        if self._entries and self._entries[0].is_separator and self._entries[0].locked:
            lo = 1
        if hi and self._entries[hi - 1].is_separator and self._entries[hi - 1].locked:
            hi -= 1
        return lo, hi

    def movable_span(self) -> tuple[int, int]:
        """Public accessor for the [lo, hi) valid-drop range (see
        _movable_span). The view clamps its drop indicator to this so the
        blue line never renders at/below the Root Folder boundary."""
        return self._movable_span()

    def canDropMimeData(self, data, action, row, col, parent):
        if action != Qt.MoveAction or not data.hasFormat(_MIME):
            return False
        dest = row if row != -1 else (parent.row() if parent.isValid()
                                      else len(self._entries))
        lo, hi = self._movable_span()
        return lo <= dest <= hi

    # ---- toggling ---------------------------------------------------------
    def toggle(self, row: int) -> None:
        from Utils.diagnostics.performance import span
        with span("model.toggle"):
            e = self._entries[row]
            if external(e):
                from gui_qt.runtime.plugin_rows import toggle_external
                toggle_external(e)
                return
            if e.is_group_header:
                self.set_rows_enabled(self.group_rows(e.name), not e.enabled)
                return
            if e.is_separator or e.locked:
                return
            timing = ConflictTimeline("toggle", [e.name])
            phase_started = timing.now()
            e.enabled = not e.enabled
            # Whole row: the enabled state dims the text in EVERY column, not
            # just the Name cell with the checkbox.
            self.dataChanged.emit(self.index(row, 0),
                                  self.index(row, self.columnCount() - 1),
                                  [EntryRole, ConflictRole, BsaConflictRole,
                                   UuidConflictRole, Qt.DisplayRole])
            timing.mark("mod row state and repaint notification updated",
                        phase_started=phase_started)
            if not self.save(edit_ctx=("toggle", [(e.name, e.enabled)], timing)):
                return
            phase_started = timing.now()
            self.enabled_changed.emit([(e.name, e.enabled)])
            timing.mark("plugin activation sync signal complete",
                        phase_started=phase_started)

    def set_rows_enabled(self, rows, enabled: bool) -> None:
        """Enable/disable the mods at *rows* (skips separators + locked), then
        save + emit enabled_changed ONCE for the whole batch."""
        rows = sorted({r for row in rows for r in
                       (self.group_rows(self.entry(row).name)
                        if self.entry(row).is_group_header else [row])})
        candidates = [
            self._entries[r].name for r in rows
            if not self._entries[r].is_separator
            and not self._entries[r].is_group_header
            and not self._entries[r].locked
            and self._entries[r].enabled != enabled
        ]
        if not candidates:
            return
        timing = ConflictTimeline("toggle", candidates)
        phase_started = timing.now()
        changed: list[tuple[str, bool]] = []
        changed_rows: list[int] = []
        for r in rows:
            e = self._entries[r]
            if e.is_separator or e.is_group_header or e.locked or e.enabled == enabled:
                continue
            e.enabled = enabled
            changed.append((e.name, enabled))
            changed_rows.append(r)
        # One dataChanged per contiguous run, not per row - Enable/Disable-All
        # on a large modlist would otherwise trigger a repaint per mod.
        with self._batch_data_changes():
            changed_rows.sort()
            run_start = prev = None
            for r in changed_rows + [None]:
                if prev is not None and (r is None or r != prev + 1):
                    self.dataChanged.emit(self.index(run_start, 0),
                                          self.index(prev, self.columnCount() - 1),
                                          [EntryRole, ConflictRole,
                                           BsaConflictRole, UuidConflictRole,
                                           Qt.DisplayRole])
                    run_start = None
                if r is not None and run_start is None:
                    run_start = r
                prev = r
        if changed:
            timing.mark(
                f"{len(changed)} mod row state(s) and repaint notifications updated",
                phase_started=phase_started)
            if not self.save(edit_ctx=("toggle", list(changed), timing)):
                return
            phase_started = timing.now()
            self.enabled_changed.emit(changed)
            timing.mark("plugin activation sync signal complete",
                        phase_started=phase_started)

    def entry(self, row: int) -> ModEntry:
        return self._entries[row]

    def mod_names(self) -> list[str]:
        """All non-separator mod names in the natural (unfiltered) order."""
        return [e.name for e in self._natural if not e.is_separator and not e.is_group_header]

    def enabled_mod_names(self) -> set[str]:
        """Names of non-separator mods that are currently ENABLED."""
        return {e.name for e in self._natural
                if not e.is_separator and not e.is_group_header and e.enabled}

    def description(self, name: str) -> str:
        """Preferred store summary for the name-column tooltip, or ""."""
        return self._descriptions.get(name, "")

    # ---- separators -------------------------------------------------------
    def set_separator_state(self, collapsed: set[str], locks: dict[str, bool],
                            colors: dict[str, str] | None = None,
                            deploy_paths: dict[str, dict] | None = None):
        self._sep_locks = dict(locks or {})
        if colors is not None:
            self._sep_colors = dict(colors)
        if deploy_paths is not None:
            self._sep_deploy = dict(deploy_paths)
        self._set_collapsed(set(collapsed or ()))
        self.shared_state_changed.emit()

    def _set_collapsed(self, collapsed: set[str]) -> None:
        if collapsed != self._collapsed:
            self._collapsed = collapsed
            self._sep_hl_cache.clear()
            self.collapse_changed.emit()

    def is_collapsed(self, sep_name: str) -> bool:
        return sep_name in self._collapsed

    def is_sep_locked(self, sep_name: str) -> bool:
        return bool(self._sep_locks.get(sep_name, False))

    def sep_color(self, sep_name: str) -> str | None:
        """Custom background colour ("#rrggbb") for a separator, keyed by its
        internal `..._separator` name, or None if it uses the theme default."""
        return self._sep_colors.get(sep_name)

    def set_sep_color(self, sep_name: str, color: str | None) -> None:
        """Set/clear a separator's custom colour (None clears it)."""
        if color:
            self._sep_colors[sep_name] = color
        else:
            self._sep_colors.pop(sep_name, None)
        self.shared_state_changed.emit()

    def set_boundary_counts(self, counts: dict[str, int] | None) -> None:
        """Set the on-disk file counts for the Overwrite / Root Folder rows."""
        self._boundary_counts = dict(counts or {})
        self.shared_state_changed.emit()

    def boundary_file_count(self, sep_name: str) -> int | None:
        """File count for a boundary separator's folder, or None if unknown."""
        return self._boundary_counts.get(sep_name)

    def sep_deploy_info(self, sep_name: str) -> dict:
        """Deployment override ({"path","raw","mode","merge"}) for a separator,
        keyed by its internal `..._separator` name, or {} if none."""
        return self._sep_deploy.get(sep_name) or {}

    def set_sep_deploy_info(self, sep_name: str, info: dict | None) -> None:
        """Set/clear a separator's deployment override (None/empty clears it)."""
        if info:
            self._sep_deploy[sep_name] = dict(info)
        else:
            self._sep_deploy.pop(sep_name, None)
        self.shared_state_changed.emit()

    def toggle_collapse(self, row: int) -> set[str]:
        e = self._entries[row]
        if not e.is_separator or e.name == DIVIDER_NAME:
            return self._collapsed
        self._set_collapsed(self._collapsed ^ {e.display_name})
        return self._collapsed

    def toggle_sep_lock(self, row: int) -> dict[str, bool]:
        e = self._entries[row]
        if e.is_separator and e.name not in _PINNED_NAMES and not external(e):
            name = e.display_name
            self._sep_locks[name] = not self._sep_locks.get(name, False)
        return self._sep_locks

    def set_sep_lock_range(self, row_a: int, row_b: int, locked: bool) -> dict[str, bool]:
        """Set the lock state of every (lockable) separator between *row_a* and
        *row_b* inclusive - used by shift-click range selection on the lock
        boxes. Pinned/boundary separators in the range are skipped."""
        lo, hi = sorted((row_a, row_b))
        lo = max(0, lo)
        hi = min(len(self._entries) - 1, hi)
        for r in range(lo, hi + 1):
            e = self._entries[r]
            if e.is_separator and e.name not in _PINNED_NAMES and not external(e):
                self._sep_locks[e.display_name] = locked
        return self._sep_locks

    # ---- bulk separator / mod operations (footer buttons) -----------------
    def collapsible_separator_names(self) -> list[str]:
        """Display names of separators that can be collapsed (excludes the
        Overwrite / Root Folder boundaries + the reverse-mode divider)."""
        return [e.display_name for e in self._entries
                if e.is_separator and e.name not in _PINNED_NAMES]

    def any_collapsed(self) -> bool:
        names = self.collapsible_separator_names()
        return (any(n in self._collapsed for n in names)
                or any(g["collapsed"] for g in self._mod_groups.values()))

    def set_all_collapsed(self, collapsed: bool) -> set[str]:
        """Collapse or expand every (non-boundary) separator. Returns the new
        collapsed set so the view can persist it."""
        names = set(self.collapsible_separator_names())
        self._set_collapsed(self._collapsed | names if collapsed
                            else self._collapsed - names)
        self.set_groups_collapsed(collapsed)
        return self._collapsed

    def all_mods_enabled(self) -> bool:
        mods = [e for e in self._entries
                if not e.is_separator and not e.is_group_header and not e.locked]
        return bool(mods) and all(e.enabled for e in mods)

    def has_disabled_mods(self) -> bool:
        return any(not e.is_separator and not e.is_group_header and not e.locked and not e.enabled
                   for e in self._entries)

    def set_all_enabled(self, enabled: bool) -> None:
        """Enable/disable every toggleable mod, then save once."""
        candidates = [
            e.name for e in self._entries
            if not e.is_separator and not e.is_group_header and not e.locked and e.enabled != enabled
        ]
        if not candidates:
            return
        timing = ConflictTimeline("toggle", candidates)
        phase_started = timing.now()
        changed: list[tuple[str, bool]] = []
        for r, e in enumerate(self._entries):
            if e.is_separator or e.is_group_header or e.locked:
                continue
            if e.enabled != enabled:
                e.enabled = enabled
                changed.append((e.name, enabled))
        if changed:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._entries) - 1, self.columnCount() - 1),
                [EntryRole, ConflictRole, BsaConflictRole,
                 UuidConflictRole, Qt.DisplayRole])
            timing.mark(
                f"{len(changed)} mod row state(s) and repaint notification updated",
                phase_started=phase_started)
            if not self.save(edit_ctx=("toggle", list(changed), timing)):
                return
            phase_started = timing.now()
            self.enabled_changed.emit(changed)
            timing.mark("plugin activation sync signal complete",
                        phase_started=phase_started)

    def hidden_rows(self) -> set[int]:
        """Hide collapsed blocks, or group headers and user separators during
        a non-priority sort.

        The Overwrite / Root Folder boundaries never collapse their block - they
        aren't user-collapsible (Tk excludes them from the toggle set), so a
        stale '[Overwrite]' in the persisted collapsed set must NOT hide the
        ungrouped mods that sit between Overwrite and the first real separator.

        While the 'hide separators' filter is active the separators aren't shown
        at all, so their collapse state is meaningless - every mod stays visible
        (a collapsed separator must not swallow its mods behind a hidden header).
        """
        if self.flat_sort_active:
            return {i for i, e in enumerate(self._entries)
                    if e.is_group_header or
                    (e.is_separator and e.name not in _BOUNDARY_NAMES and not external(e))}
        hidden: set[int] = set()
        collapsing = False
        collapsed_groups = {name for name in self._mod_groups
                            if self.is_group_collapsed(name)}
        for i, e in enumerate(self._entries):
            if e.is_separator:
                collapsing = (not self._separators_hidden
                              and e.name not in _BOUNDARY_NAMES
                              and e.display_name in self._collapsed)
            elif collapsing:
                hidden.add(i)
            elif (collapsed_groups and self.group_leader(e.name) != e.name
                  and self.group_leader(e.name) in collapsed_groups):
                hidden.add(i)
        return hidden

    def sep_block_rows(self, sep_row: int) -> range:
        """Row range [sep_row+1, next-separator) - the mods a separator owns."""
        end = sep_row + 1
        while end < len(self._entries) and not self._entries[end].is_separator:
            end += 1
        return range(sep_row + 1, end)

    def sep_block_priority_range(self, sep_row: int) -> str:
        """Priority range of the mods a separator owns, for the collapsed-
        separator Priority column (Tk parity - e.g. "0 - 20", or "5" when the
        block holds a single mod). Empty when the block has no mods."""
        if sep_row in self._sep_priority_cache:
            return self._sep_priority_cache[sep_row]
        prios = [
            self._priority_for_row(r)
            for r in self.sep_block_rows(sep_row)
            if not self._entries[r].is_separator
        ]
        prios = [p for p in prios if p >= 0]
        text = ""
        if prios:
            lo, hi = min(prios), max(prios)
            text = str(lo) if lo == hi else f"{lo} - {hi}"
        self._sep_priority_cache[sep_row] = text
        return text

    def row_flag_summary(self, block):
        return tuple(dict.fromkeys(
            flag for r in block for flag in self._row_flags.get(self._entries[r].name, ())))

    def sep_block_summary(self, block) -> tuple[int, set, set, set]:
        """(flag bits, loose codes, BSA codes, UUID codes) for the
        mods at *block* display rows - the collapsed-separator icon summary.
        Cached between model changes so resizing does not walk hidden mods."""
        key = block if isinstance(block, range) else tuple(block)
        cached = self._block_summary_cache.get(key)
        if cached is not None:
            return cached
        bits = 0
        codes: set = set()
        bsa: set = set()
        uuid: set = set()
        for r in key:
            e = self._entries[r]
            if e.is_separator:
                continue
            bits |= self._effective_flags(e.name)
            bc = self._bsa_conflicts.get(e.name, 0)
            if bc == ARCHIVE_CONFLICT_INTERNAL:
                bsa.add(bc)
            if not e.enabled:
                continue
            cc = self._conflicts.get(e.name, 0)
            if cc:
                codes.add(cc)
            if bc:
                bsa.add(bc)
            uc = self._uuid_conflicts.get(e.name, 0)
            if uc:
                uuid.add(uc)
        result = bits, codes, bsa, uuid
        self._block_summary_cache[key] = result
        return result

    # ---- persistence ------------------------------------------------------
    def save(self, edit_ctx=None, *, guard_mods=None) -> bool:
        """Write the current entries back to modlist.txt; return success.
        The Overwrite / Root Folder boundary separators are UI-only and are
        stripped before writing. Fires on_saved(edit_ctx) so the view can
        rebuild. edit_ctx tells the app what kind of edit this save carries
        so it can take a cheaper path than the full conflict rebuild:
          ("move", moved_names, crossed_names) - pure reorder (drag /
            set_priority / move-to-separator / sort-selection)
          ("toggle", [(name, enabled), ...])   - enable/disable only
          None - anything else (or an unclassifiable edit) → full rebuild."""
        edit_ctx, timing = ensure_timeline(edit_ctx)
        if self.modlist_path is None:
            if timing is not None:
                timing.finish("modlist save skipped: no active profile")
            return False
        # Every structural edit (drag, remove, add-separator, set_priority…)
        # funnels through here - row→block mapping may have changed.
        self._sep_hl_cache.clear()
        from Utils.mods.modlist import read_modlist, write_modlist, modlist_lock
        from Utils.diagnostics.performance import span
        # ALWAYS write the natural order - the display list may be a sorted /
        # inverted permutation (and contains the divider in reverse mode).
        body = [e for e in self._natural
                if e.name not in _PINNED_NAMES and not e.is_group_header]
        from amethyst_plugins.guards import OperationRejected, validate_modlist
        had_groups = bool(self._mod_groups or self._saved_mod_groups)
        self._group_recovery_needed = False
        if had_groups:
            from Utils.mods.groups import with_group_headers
            groups = normalize_groups(self._mod_groups, self._natural)
            self._publish_group_edit(with_group_headers(self._natural, groups), groups)
        phase_started = timing.now() if timing is not None else None
        try:
            # This model can be a stale snapshot - a background install writes
            # its new entry before our _reload_modlist lands - so writing body
            # verbatim would erase it. Take prepend_mod's lock and keep any
            # on-disk mod we've never seen; entries known at load but gone from
            # body were removed by the user and stay removed.
            with span("modlist.write_modlist"), modlist_lock(self.modlist_path):
                body_names = {e.name for e in body}
                known = body_names | self._baseline_names
                previous = read_modlist(self.modlist_path)
                external = [e for e in previous
                            if not e.is_separator and e.name not in known]
                if external:
                    print(f"[gui_qt] modlist save: preserving "
                          f"{len(external)} externally added entr(y/ies): "
                          f"{', '.join(e.name for e in external[:5])}",
                          flush=True)
                validate_modlist(getattr(self, "operation_game", None), self.modlist_path.parent,
                                 previous, external + body, edit_ctx, moving=guard_mods)
                write_modlist(self.modlist_path, external + body)
                try:
                    self._save_groups()
                except Exception as state_error:
                    try:
                        write_modlist(self.modlist_path, previous)
                    except Exception as rollback_error:
                        self._group_recovery_needed = True
                        raise OSError(f"Group state save failed: {state_error}; "
                                      f"restoring modlist failed: {rollback_error}") from rollback_error
                    raise
        except Exception as exc:
            print(f"[gui_qt] modlist save failed: {exc}", flush=True)
            if isinstance(exc, OperationRejected):
                self.set_entries(previous, mod_groups=self._saved_mod_groups)
                self.groups_changed.emit()
            self.save_failed.emit(f"Modlist save failed: {exc}")
            if self._group_recovery_needed:
                from Utils.profiles.state import read_mod_groups
                self.set_entries(read_modlist(self.modlist_path),
                                 mod_groups=read_mod_groups(self.modlist_path.parent))
                self.groups_changed.emit()
                if self.on_saved:
                    try:
                        self.on_saved(None)
                    except Exception as refresh_error:
                        self.save_failed.emit(f"Modlist reloaded, but refresh failed: {refresh_error}")
            if timing is not None:
                timing.finish(f"modlist write failed: {exc}")
            return False
        if had_groups:
            self._rebuild_display()
            self.groups_changed.emit()
        if timing is not None:
            timing.mark(
                f"modlist.txt committed ({len(body)} entries)",
                phase_started=phase_started)
        if self.on_saved:
            phase_started = timing.now() if timing is not None else None
            with span("modlist.on_saved(kickoff)"):
                try:
                    self.on_saved(edit_ctx)
                except Exception as exc:
                    self.save_failed.emit(f"Modlist saved, but refresh failed: {exc}")
            if timing is not None:
                timing.mark("modlist on-saved callback returned",
                            phase_started=phase_started)
        elif timing is not None:
            timing.finish("modlist saved; no conflict callback is connected")
        return True

    # ---- structural edits (context-menu actions) --------------------------
    def rename(self, row: int, new_name: str) -> None:
        e = self._entries[row]
        if external(e):
            return
        if e.is_group_header:
            self.rename_cosmetic_group(e.name, new_name)
            return
        # Block only pinned boundaries + locked mods (separators read as locked
        # but are renamable).
        if e.name in _PINNED_NAMES or (not e.is_separator and e.locked):
            return
        # Separators keep their suffix so they stay separators on write-out.
        from Utils.mods.modlist import _SEPARATOR_SUFFIX
        e.name = (new_name + _SEPARATOR_SUFFIX) if e.is_separator else new_name
        idx = self.index(row, COL_NAME)
        self.dataChanged.emit(idx, idx, [Qt.DisplayRole, EntryRole])
        self.save()

    def _natural_row_of(self, e: ModEntry) -> int:
        """Position of an entry object in the natural list (identity match)."""
        for i, x in enumerate(self._natural):
            if x is e:
                return i
        return -1

    def set_priority(self, row: int, priority: int) -> None:
        """Move a mod so its descending-priority number becomes *priority*.
        Re-positions within the NATURAL non-separator ordering (clamped)."""
        if self.flat_sort_active:
            return
        e = self._entries[row]
        if external(e):
            return
        if e.is_separator or e.is_group_header:
            return
        if self._mod_groups:
            self.set_group_priority(row, priority)
            return
        nat = self._natural
        nonsep = [i for i, x in enumerate(nat) if not x.is_separator]
        n = len(nonsep)
        target_from_top = max(0, min(n - 1, n - 1 - priority))
        dest_row = nonsep[target_from_top]
        if self._entries is nat:
            if dest_row != row:
                self.move_block([row],
                                dest_row if dest_row < row else dest_row + 1)
            return
        # Sorted display: splice the natural list, then re-derive.
        src = self._natural_row_of(e)
        if src < 0 or dest_row == src:
            return
        timing = ConflictTimeline("move", [e.name])
        phase_started = timing.now()
        old_order = self._mod_name_order()
        nat.pop(src)
        # Pre-removal target is dest_row (moving up: before it) or dest_row+1
        # (moving down: after it); the pop shifts the latter down by one, so
        # both cases land at dest_row post-pop.
        nat.insert(dest_row, e)
        self._rebuild_display()
        ctx = self._move_ctx(old_order, self._mod_name_order(), [e.name])
        timing.mark("priority edit reordered the Qt model",
                    phase_started=phase_started)
        save_ctx = (("move",) + ctx + (timing,) if ctx is not None
                    else ("full", timing))
        self.save(edit_ctx=save_ctx)

    def add_separator(self, row: int, name: str, above: bool) -> None:
        if external(self._entries[row]):
            return
        from Utils.mods.modlist import _SEPARATOR_SUFFIX
        from gui_qt.modlist.sort import insert_separator_display
        sep = ModEntry(name + _SEPARATOR_SUFFIX, True, False, True)
        ref = self._entries[row]
        if self.group_leader(ref.name):
            at = self.group_insert_slot(row, above)
            entries = list(self._natural)
            entries.insert(at, sep)
            self._commit_group_edit(entries, self._mod_groups)
            return
        if self.reverse_mode_active:
            # Inverted display reverses group/mod order, so a natural-order
            # insert mis-anchors - resolve in display space and uninvert
            # (Tk _add_separator_inverted).
            if self._mod_groups or self._external_entries:
                display = build_display(self._natural, "priority", True, {},
                                        divider=self._divider)
                ref_row = next(i for i, entry in enumerate(display) if entry is ref)
                entries = insert_separator_display(display, ref_row, above, sep)
                self._commit_group_edit(entries, self._mod_groups)
                return
            self._natural = insert_separator_display(self._entries, row,
                                                     above, sep)
            self._rebuild_display()
            self.save()
            return
        if self._entries is self._natural:
            at = row if above else row + 1
            self.beginInsertRows(QModelIndex(), at, at)
            self._entries.insert(at, sep)
            self.endInsertRows()
            self.save()
            return
        # Non-priority sort: insert next to the anchor entry in NATURAL order
        # (Tk operates on the natural list; the display re-sorts around it).
        ni = self._natural_row_of(ref)
        if ni < 0:
            return
        self._natural.insert(ni if above else ni + 1, sep)
        self._rebuild_display()
        self.save()

    def insert_mod(self, row: int, name: str, above: bool = False) -> bool:
        """Insert an (enabled) mod entry named *name* relative to *row*. Used by
        'Create empty mod below' - the folder/meta.ini are created by the caller."""
        entry = ModEntry(name, True, False, False)
        if self.group_leader(self.entry(row).name):
            at = self.group_insert_slot(row, above)
            entries = list(self._natural)
            entries.insert(at, entry)
            return self._commit_group_edit(entries, self._mod_groups)
        if self._entries is self._natural:
            at = row if above else row + 1
            self.beginInsertRows(QModelIndex(), at, at)
            self._entries.insert(at, entry)
            self.endInsertRows()
            if self.save():
                return True
            self.beginRemoveRows(QModelIndex(), at, at)
            del self._entries[at]
            self.endRemoveRows()
            return False
        ref = self._entries[row]
        ni = self._natural_row_of(ref)
        if ni < 0:
            return False
        if self.reverse_mode_active:
            # Inverted display: visually below *ref* = BEFORE it in natural
            # order (and vice versa) - mirror add_separator's reverse branch.
            at = ni + 1 if above else ni
        else:
            at = ni if above else ni + 1
        self._natural.insert(at, entry)
        self._rebuild_display()
        if self.save():
            return True
        del self._natural[at]
        self._rebuild_display()
        return False

    def insert_mod_at_body_edge(self, top: bool, name: str) -> bool:
        """Insert an (enabled) mod at the top or bottom of the natural body,
        just inside the boundary separators. Used by the boundary rows' 'Create
        an empty mod below' - normal mode drops it below Overwrite (top of the
        body), reverse-priority mode below Root Folder (bottom of the body).
        Roll the model insertion back and return False when saving fails."""
        entry = ModEntry(name, True, False, False)
        # Natural layout is normally [Overwrite] + body + [Root Folder]; drop the
        # mod just inside whichever boundary the caller asked for. Anchor on the
        # boundary's real position (not a fixed 0/-1) so it's correct even if a
        # boundary is somehow absent.
        if top:
            at = next((i + 1 for i, e in enumerate(self._natural)
                       if e.name == OVERWRITE_NAME), 0)
        else:
            at = next((i for i, e in enumerate(self._natural)
                       if e.name == ROOT_FOLDER_NAME), len(self._natural))
        if self._entries is self._natural:
            self.beginInsertRows(QModelIndex(), at, at)
            self._natural.insert(at, entry)
            self.endInsertRows()
            if self.save():
                return True
            self.beginRemoveRows(QModelIndex(), at, at)
            del self._natural[at]
            self.endRemoveRows()
            return False
        self._natural.insert(at, entry)
        self._rebuild_display()
        if self.save():
            return True
        del self._natural[at]
        self._rebuild_display()
        return False

    def remove_row(self, row: int, save: bool = True) -> None:
        """Drop *row*. Pass save=False when removing several rows in a loop and
        call save() once at the end - save() fires on_saved() which kicks off a
        full conflict/filemap rebuild, so per-row saving rebuilds N times."""
        e = self._entries[row]
        if external(e):
            return
        if e.name in _PINNED_NAMES or (not e.is_separator and e.locked):
            return
        self.beginRemoveRows(QModelIndex(), row, row)
        del self._entries[row]
        if self._entries is not self._natural:
            ni = self._natural_row_of(e)
            if ni >= 0:
                del self._natural[ni]
        self.endRemoveRows()
        if save:
            self.save()

    # ---- drag-reorder (beginMoveRows; selection/scroll preserved) ---------
    def supportedDropActions(self):
        return Qt.MoveAction

    def mimeTypes(self):
        return [_MIME]

    def mimeData(self, indexes):
        rows = sorted({i.row() for i in indexes if not external(self.entry(i.row()))})
        md = QMimeData()
        md.setData(_MIME, QByteArray(",".join(map(str, rows)).encode()))
        return md

    def dropMimeData(self, data, action, row, col, parent):
        if action != Qt.MoveAction or not data.hasFormat(_MIME):
            return False
        src = [int(x) for x in bytes(data.data(_MIME)).decode().split(",")]
        dest = row if row != -1 else (parent.row() if parent.isValid()
                                      else len(self._entries))
        # A separator drag (lone line, or a LOCKED separator carrying its block)
        # must land at a block boundary, never inside another separator's mods.
        dragging_sep = len(src) == 1 and self._entries[src[0]].is_separator
        if dragging_sep and self.is_sep_locked(self._entries[src[0]].display_name):
            src = [src[0]] + list(self.sep_block_rows(src[0]))
        dest = self._resolve_drop_dest(dest, separator_drag=dragging_sep,
                                       src_start=min(src))
        return self.move_block(src, dest)

    def _resolve_drop_dest(self, dest: int, separator_drag: bool,
                           src_start: int | None = None) -> int:
        """Tk drop rule: a separator (lone or carrying its block) lands at a
        block BOUNDARY so it stays self-contained and never splits another
        separator's mods. A plain mod drops as-is.

        Direction matters. Dragging DOWN, the separator lands at the END of the
        block it was dropped into (just before the next separator) so it doesn't
        split that block from the top. Dragging UP it lands EXACTLY at the drop
        point: the gap above the mod under the cursor is already a valid group
        start, so the separator sits there and absorbs that mod (and the rest of
        the block below it) - nothing above the drop point moves. Forward-snapping
        an upward drop is wrong: it would either run back into the source
        separator (a no-op) or swallow the whole preceding block."""
        n = len(self._entries)
        dest = max(0, min(dest, n))
        if not separator_drag:
            return dest
        # Upward drag: drop right where released; the gap is its own boundary.
        if src_start is not None and dest <= src_start:
            return dest
        i = dest
        while i < n and not self._entries[i].is_separator:
            i += 1
        return i

    def _mod_name_order(self) -> list[str]:
        """Mod names (separators excluded) in natural/priority order."""
        return [e.name for e in self._natural if not e.is_separator and not e.is_group_header]

    @staticmethod
    def _move_ctx(old_order: list[str], new_order: list[str],
                  moved_names: list[str]):
        """Build the "move" edit_ctx payload: (moved_names, crossed_names).

        crossed = the union over moved mods of every OTHER mod whose priority
        order relative to that mod flipped. Handles non-contiguous moved sets
        (sort-selection) - non-moved pairs never flip, so only pairs involving
        a moved mod are tested. The union may over-report for multi-mod moves
        (a partner of one moved mod crossed only by another) - that costs an
        unnecessary rebuild, never a wrong skip. Returns None (= caller must
        rebuild) if a moved name is missing from either order - the edit
        wasn't the pure reorder this reasoning assumes - or if the pairwise
        sweep would be too big to run on the UI thread."""
        if not moved_names:
            return ([], [])
        old_idx = {n: i for i, n in enumerate(old_order)}
        new_idx = {n: i for i, n in enumerate(new_order)}
        if len(moved_names) * len(old_order) > 500_000:
            return None
        pairs = [(n, i, new_idx[n]) for n, i in old_idx.items()
                 if n in new_idx]
        crossed: set[str] = set()
        for m in moved_names:
            om, nm = old_idx.get(m), new_idx.get(m)
            if om is None or nm is None:
                return None
            for n, oi, ni in pairs:
                if n != m and (oi < om) != (ni < nm):
                    crossed.add(n)
        return (moved_names, sorted(crossed))

    def move_block(self, src_rows: list[int], dest: int) -> bool:
        """Move selected rows in natural order, preserving selection and scroll."""
        if self.flat_sort_active:
            return False
        if any(external(self.entry(r)) for r in src_rows):
            return False
        lo, hi = self._movable_span()
        if not lo <= dest <= hi:
            return False
        if self._mod_groups or self._external_entries:
            return self._move_group_rows(src_rows, dest)
        if not src_rows or self._entries is not self._natural:
            return False
        src_rows = sorted(src_rows)
        first, last = src_rows[0], src_rows[-1]
        # Pinned rows never move: boundary separators (Overwrite/Root Folder)
        # and locked MODS. NB a regular separator reads back as locked=True
        # (the '-' prefix convention in read_modlist) yet is still movable - so
        # the lock guard applies to mods only, plus the boundary names.
        for r in src_rows:
            e = self._entries[r]
            if e.name in _PINNED_NAMES:
                return False
            if not e.is_separator and e.locked:
                return False
        # Keep within the movable span (below Overwrite, above Root Folder).
        lo, hi = self._movable_span()
        if first < lo or last >= hi or not (lo <= dest <= hi):
            return False
        if len(src_rows) != last - first + 1:
            return self._move_group_rows(src_rows, dest)
        # Mods may be dragged freely into or out of a locked separator's block
        # (locking now only means the separator carries its block when the
        # SEPARATOR itself is dragged - it no longer traps loose mods).
        # Qt's beginMoveRows requires dest outside the moved range.
        if first <= dest <= last + 1:
            return False
        preview = self._entries[first:last + 1]
        moved_preview = [e.name for e in preview if not e.is_separator]
        timing = ConflictTimeline("move", moved_preview)
        phase_started = timing.now()
        if not self.beginMoveRows(QModelIndex(), first, last,
                                  QModelIndex(), dest):
            timing.finish("Qt rejected the requested row move")
            return False
        from Utils.diagnostics.performance import span
        with span("model.move_block"):
            old_order = self._mod_name_order()
            block = self._entries[first:last + 1]
            del self._entries[first:last + 1]
            insert_at = dest if dest < first else dest - len(block)
            self._entries[insert_at:insert_at] = block
            self.endMoveRows()
            moved = [e.name for e in block if not e.is_separator]
            ctx = self._move_ctx(old_order, self._mod_name_order(), moved)
            timing.mark(
                f"Qt model reordered ({len(moved)} moved mod(s))",
                phase_started=phase_started)
            save_ctx = (("move",) + ctx + (timing,) if ctx is not None
                        else ("full", timing))
            saved = self.save(edit_ctx=save_ctx, guard_mods=moved)
        return saved

    def move_block_display(self, src_rows: list[int], slot: int,
                           hidden: set[int] | frozenset = frozenset()) -> bool:
        """Move selected display rows using reverse-priority drop semantics."""
        if self.flat_sort_active:
            return False
        if slot < 0:
            return False
        from gui_qt.modlist.sort import resolve_reverse_drop
        if any(external(self.entry(r)) for r in src_rows):
            return False
        if self._mod_groups or self._external_entries:
            return self._move_group_rows(src_rows, slot, hidden)
        if not src_rows or not self.reverse_mode_active:
            return False
        src_rows = sorted(src_rows)
        first, last = src_rows[0], src_rows[-1]
        for r in src_rows:
            e = self._entries[r]
            if e.name in _PINNED_NAMES:
                return False
            if not e.is_separator and e.locked:
                return False
        lo, hi = self._movable_span()
        if first < lo or last >= hi:
            return False
        if len(src_rows) != last - first + 1:
            return self._move_group_rows(src_rows, slot, hidden)
        # Full separator block = the separator plus exactly its own mods
        # moving as a unit (exempt from the join-group branch + top clamp).
        full_block = (self._entries[first].is_separator
                      and last in self.sep_block_rows(first)
                      and all(not self._entries[r].is_separator
                              for r in range(first + 1, last + 1)))
        ins = resolve_reverse_drop(self._entries, slot, set(src_rows),
                                   full_block, hidden=hidden)
        # Mods drag freely into/out of a locked separator's block (locking only
        # keeps the separator's block together when the SEPARATOR is dragged).
        ins = max(lo, min(ins, hi + 1))
        if first <= ins <= last + 1:
            return False
        preview = self._entries[first:last + 1]
        moved_preview = [e.name for e in preview if not e.is_separator]
        timing = ConflictTimeline("move", moved_preview)
        phase_started = timing.now()
        if not self.beginMoveRows(QModelIndex(), first, last,
                                  QModelIndex(), ins):
            timing.finish("Qt rejected the requested reverse-order row move")
            return False
        old_order = self._mod_name_order()
        block = self._entries[first:last + 1]
        # The display list must become independent of _natural before the
        # splice (it IS a derived list in reverse mode, but guard anyway).
        if self._entries is self._natural:
            self._entries = list(self._natural)
        del self._entries[first:last + 1]
        at = ins if ins < first else ins - len(block)
        self._entries[at:at] = block
        self.endMoveRows()
        # Uninvert the mutated display into the new natural order, then
        # re-canonicalise the display (a drop below Overwrite belongs in the
        # float; everywhere else this is a no-op - invert∘uninvert identity).
        self._natural = uninvert_display(self._entries)
        self._sep_hl_cache.clear()
        self._rebuild_display()
        moved = [e.name for e in block if not e.is_separator]
        ctx = self._move_ctx(old_order, self._mod_name_order(), moved)
        timing.mark(
            f"Qt reverse-order model reordered ({len(moved)} moved mod(s))",
            phase_started=phase_started)
        save_ctx = (("move",) + ctx + (timing,) if ctx is not None
                    else ("full", timing))
        return self.save(edit_ctx=save_ctx, guard_mods=moved)
