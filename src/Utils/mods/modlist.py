"""
Utils.mods.modlist
Read and write a MO2-compatible modlist.txt file.

Format (one mod per line):
  +ModName          - enabled mod
  -ModName          - disabled mod
  *ModName          - enabled, always-on (cannot be toggled)
  +Name_separator   - separator (MO2 sometimes writes these with +)
  -Name_separator   - separator (canonical form, written with - prefix)

Priority: line 0 (top) = highest priority, last line = priority 0.
Separators do not count toward priority numbering.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

from Utils.app_log import app_log
from Utils.atomic_write import write_atomic_text

_SEPARATOR_SUFFIX = "_separator"

# Serializes read-modify-write cycles per modlist.txt: two overlapping
# writers (install worker prepending, GUI thread saving a reorder) otherwise
# read the same pre-edit snapshot and the second write discards the first's
# change. In-process only - two app instances still race, as with modindex.bin.
_modlist_locks: dict[str, threading.Lock] = {}
_modlist_locks_guard = threading.Lock()


def modlist_lock(modlist_path: Path) -> threading.Lock:
    """The lock to hold around ANY read → modify → write of *modlist_path*."""
    try:
        key = str(Path(modlist_path).resolve())
    except OSError:
        key = str(modlist_path)
    with _modlist_locks_guard:
        lock = _modlist_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _modlist_locks[key] = lock
        return lock


@dataclass
class ModEntry:
    name: str
    enabled: bool        # + or *  (always True for separators)
    locked: bool         # * prefix - cannot be toggled
    is_separator: bool = field(default=False)
    group_title: str | None = None

    @property
    def is_group_header(self) -> bool:
        return self.group_title is not None

    @property
    def display_name(self) -> str:
        """Human-readable name: strip _separator suffix for separators."""
        if self.is_group_header:
            return self.group_title
        if self.is_separator and self.name.endswith(_SEPARATOR_SUFFIX):
            return self.name[: -len(_SEPARATOR_SUFFIX)]
        return self.name

    @property
    def bundle_name(self) -> str | None:
        """Bundle group name if this entry is a bundle variant, else None.

        Bundle variants are stored as ``<bundle_name>__<variant_name>`` in
        modlist.txt.  The double-underscore is the delimiter.
        """
        if self.is_separator:
            return None
        if "__" in self.name:
            return self.name.split("__", 1)[0]
        return None

    @property
    def variant_name(self) -> str | None:
        """Variant name within bundle, or None if not a bundle variant."""
        if self.is_separator:
            return None
        if "__" in self.name:
            return self.name.split("__", 1)[1]
        return None


def _is_separator(name: str) -> bool:
    return name.endswith(_SEPARATOR_SUFFIX)


def parse_modlist_text(text: str) -> list[ModEntry]:
    """
    Parse modlist.txt content and return entries in order (index 0 = highest
    priority). Lines that are blank or don't start with +/-/* are skipped.
    """
    entries: list[ModEntry] = []
    for line in text.splitlines():
        line = line.rstrip("\r\n")
        if not line:
            continue
        prefix = line[0]
        name = line[1:]
        if not name:
            continue
        if prefix == "+":
            entries.append(ModEntry(name=name, enabled=True, locked=False,
                                    is_separator=_is_separator(name)))
        elif prefix == "-":
            if _is_separator(name):
                entries.append(ModEntry(name=name, enabled=True, locked=True,
                                        is_separator=True))
            else:
                entries.append(ModEntry(name=name, enabled=False, locked=False,
                                        is_separator=False))
        elif prefix == "*":
            entries.append(ModEntry(name=name, enabled=True,  locked=True,
                                    is_separator=False))
        # else: ignore unknown lines
    return entries


def read_modlist(modlist_path: Path) -> list[ModEntry]:
    """
    Parse modlist.txt and return entries in file order (index 0 = highest priority).
    Lines that are blank or don't start with +/-/* are skipped.
    """
    if not modlist_path.is_file():
        return []
    # surrogateescape: imported MO2 modlists can carry non-UTF-8 (e.g. cp1252)
    # bytes in mod names; a strict read would raise on every profile load.
    # Only line endings are stripped - mod folder names may legitimately
    # start/end with spaces and must round-trip unchanged.
    return parse_modlist_text(modlist_path.read_text(
        encoding="utf-8", errors="surrogateescape"))


def write_modlist(modlist_path: Path, entries: list[ModEntry]) -> None:
    """
    Write entries back to modlist.txt.
    Creates parent directories if needed. Atomic (write-temp → rename) so a
    concurrent reader never observes a truncated/partial modlist.
    """
    lines = []
    for e in entries:
        if e.is_group_header:
            continue
        if e.is_separator:
            prefix = "-"          # separators always written with -
        elif e.locked:
            prefix = "*"
        elif e.enabled:
            prefix = "+"
        else:
            prefix = "-"
        lines.append(f"{prefix}{e.name}")
    write_atomic_text(modlist_path,
                      "\n".join(lines) + ("\n" if lines else ""),
                      errors="surrogateescape")


def prepend_mod(modlist_path: Path, mod_name: str, enabled: bool = True,
                preserve_existing_state: bool = False) -> None:
    """
    Add a new mod at the top of modlist.txt (highest priority).
    If an entry with the same name already exists it is moved to the top.

    When ``preserve_existing_state`` is True and an entry with the same name
    already exists, its current enabled/locked flags are kept (so reinstalling
    or updating a disabled mod does not silently re-enable it). ``enabled`` is
    only used for brand-new entries in that case.
    """
    with modlist_lock(modlist_path):
        entries = read_modlist(modlist_path)
        existing = next((e for e in entries if e.name == mod_name), None)
        # Remove any existing entry with the same name
        entries = [e for e in entries if e.name != mod_name]
        if preserve_existing_state and existing is not None:
            new_entry = ModEntry(name=mod_name, enabled=existing.enabled,
                                 locked=existing.locked)
        else:
            new_entry = ModEntry(name=mod_name, enabled=enabled, locked=False)
        entries.insert(0, new_entry)
        write_modlist(modlist_path, entries)


def ensure_mod_preserving_position(
    modlist_path: Path,
    mod_name: str,
    enabled: bool = True,
    preserve_existing_state: bool = True,
) -> None:
    """
    Ensure a mod exists in modlist.txt without changing its existing position.

    If an entry with the same name already exists, its order is preserved. When
    ``preserve_existing_state`` is True (the default for reinstalls/updates) the
    existing entry's enabled/locked flags are left untouched, so updating a
    disabled mod does not silently re-enable it. Otherwise the enabled flag is
    set to ``enabled``. If no entry exists, the mod is added at the top (highest
    priority), matching prepend_mod's behaviour for new mods.
    """
    with modlist_lock(modlist_path):
        entries = read_modlist(modlist_path)
        for e in entries:
            if e.name == mod_name:
                if not preserve_existing_state:
                    e.enabled = enabled
                write_modlist(modlist_path, entries)
                return

        # If not already present, add as a new top-priority entry.
        entries.insert(0, ModEntry(name=mod_name, enabled=enabled, locked=False))
        write_modlist(modlist_path, entries)


def replace_mod_in_place(modlist_path: Path, old_name: str,
                         new_name: str, *,
                         removed_slot: tuple[int, bool] | None = None) -> bool:
    """Give *new_name* the slot + enabled state of *old_name* and drop
    *old_name*'s row. Change Version uses this when the new version installed
    under a different folder name and the user chose to remove the old one.

    Both rows must exist unless removed_slot supplies the old position and
    enabled state after successful group cleanup. Otherwise leave the new row
    unchanged when group reconciliation has already replaced the old row.
    Returns True if the file was rewritten."""
    if not old_name or not new_name or old_name == new_name:
        return False
    with modlist_lock(modlist_path):
        entries = read_modlist(modlist_path)
        old_e = next((e for e in entries if e.name == old_name), None)
        new_e = next((e for e in entries if e.name == new_name), None)
        if new_e is None or (old_e is None and removed_slot is None):
            return False
        new_e.enabled = old_e.enabled if old_e is not None else removed_slot[1]
        # Pull the new entry out first, THEN locate old's slot in what remains,
        # drop old, and insert new exactly there.
        rest = [e for e in entries if e.name != new_name]
        idx = next((i for i, e in enumerate(rest) if e.name == old_name),
                   removed_slot[0] if removed_slot is not None else 0)
        rest = [e for e in rest if e.name != old_name]
        rest.insert(min(idx, len(rest)), new_e)
        write_modlist(modlist_path, rest)
        from Utils.mods.groups import reconcile_profile_groups
        reconcile_profile_groups(modlist_path.parent, rest,
                                 renames=[(old_name, new_name)])
        return True


def move_mods_to_anchor(
    modlist_path: Path,
    mod_names: list[str],
    anchor: str | None = None,
    after: bool = False,
    at_end: bool = False,
) -> bool:
    """Move existing entries to a new position as one block, keeping each
    entry's enabled/locked flags. Used by drag-install from the Downloads tab:
    the freshly installed mods (prepended at the top by _add_to_modlist) are
    repositioned to where the archives were dropped.

    The block is inserted directly before ``anchor`` (or after it when
    ``after`` is True - reverse-priority display), or appended at the bottom
    when ``at_end`` is True. Anchoring is by NAME, not index: rows can shift
    between the drop and the end of an install batch. If the anchor entry no
    longer exists (removed/renamed meanwhile, or it is itself one of the moved
    mods) the modlist is left untouched - the mods stay at the top, the normal
    install position. Returns True if the file was rewritten.
    """
    names = [n for n in mod_names if n]
    if not names or (anchor is None and not at_end):
        return False
    with modlist_lock(modlist_path):
        entries = read_modlist(modlist_path)
        moving = set(names)
        block = [e for e in entries if e.name in moving]
        if not block:
            return False
        # Keep the caller's order for the block where possible (install order).
        order = {n: i for i, n in enumerate(names)}
        block.sort(key=lambda e: order.get(e.name, len(order)))
        rest = [e for e in entries if e.name not in moving]
        if at_end:
            idx = len(rest)
        else:
            idx = next((i for i, e in enumerate(rest) if e.name == anchor), None)
            if idx is None:
                return False
            if after:
                idx += 1
        from Utils.mods.groups import boundary_slot, normalize_groups
        from Utils.profiles.state import read_mod_groups
        groups = normalize_groups(read_mod_groups(modlist_path.parent), rest)
        idx = boundary_slot(rest, groups, idx, after=after)
        write_modlist(modlist_path, rest[:idx] + block + rest[idx:])
        return True


# Profile-root infrastructure folder names. If one of these turns up *inside*
# the mods/ staging folder it's almost always stray/test pollution (a mirror of
# the profile-root layout), never a real mod - so the sync must never adopt it
# into modlist.txt. Case-insensitive match.
_RESERVED_STAGING_NAMES = frozenset({
    "mods", "overwrite", "profiles", "backups",
    "root_folder", "applications",
})


def _migrate_profile_renames(profile_dir: Path,
                             renamed: dict[str, str]) -> None:
    if not renamed:
        return
    try:
        from Utils.mods.rename import migrate_mod_state
    except Exception as exc:
        app_log(f"Modlist sync: could not load mod-state migration: {exc}")
        return
    for old_name, new_name in renamed.items():
        try:
            migrate_mod_state(profile_dir, old_name, new_name, log_fn=app_log)
        except Exception as exc:
            app_log(f"Modlist sync: could not migrate state for {old_name!r} "
                    f"in profile {profile_dir.name!r}: {exc}")


def _wabbajack_user_mods(settings: dict, mods_dir: Path, candidates: set[str]) -> set[str]:
    import json
    import sqlite3
    from contextlib import closing
    from Utils.mods.names import sanitize_mod_folder_name

    if not candidates:
        return set()
    try:
        directory = Path(settings["wabbajack_directory"])
        if mods_dir.resolve() != (directory / "root" / "mods").resolve():
            raise ValueError("the mods folder does not match the installation")
        database = directory / "state.sqlite"
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            metadata = {key: json.loads(value) for key, value in db.execute(
                "SELECT key,value FROM metadata WHERE key IN ('id','status')")}
            if (metadata.get("id") != settings["wabbajack_install_id"]
                    or metadata.get("status") != "complete"):
                raise ValueError("the installation record is incomplete or does not match")
            supplied = set()
            # Seek past each folder without scanning all of its file records.
            prefix = "root/mods/"
            while row := db.execute(
                    "SELECT path FROM outputs WHERE path >= ? AND path < ? "
                    "ORDER BY path LIMIT 1", (prefix, "root/mods0")).fetchone():
                name = row[0].split("/", 3)[2]
                supplied.add(name)
                clean = sanitize_mod_folder_name(name)
                if clean != "Mod":
                    supplied.add(clean)
                prefix = f"root/mods/{name}0"
            return candidates - supplied
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as exc:
        app_log(f"Modlist sync: could not identify user-added Wabbajack mods: {exc}")
        return set()


def _scan_mod_dirs(mods_dir: Path) -> tuple[list[str], list[str]]:
    """(folder names, broken link names) from one directory read, without a stat per mod."""
    folders: list[str] = []
    broken: list[str] = []
    with os.scandir(mods_dir) as entries:
        for entry in entries:
            try:
                if entry.is_dir():
                    folders.append(entry.name)
                elif entry.is_symlink() and not os.path.exists(entry.path):
                    broken.append(entry.name)
            except OSError:
                continue
    return folders, broken


def sync_modlist_with_mods_folder(
    modlist_path: Path,
    mods_dir: Path,
    *,
    adopt_unlisted: bool | None = None,
) -> dict[str, str]:
    """Sync modlist_path against mods_dir:

      - Prepend any mod folders not yet in modlist as disabled entries.
      - Remove any non-separator entries whose folder no longer exists.

    Skips MO2 separator dummy folders (_separator suffix) and profile-root
    infrastructure folder names (see _RESERVED_STAGING_NAMES). Managed
    Wabbajack profiles adopt user-added folders while retaining their authored
    subset of the shared mod pool; pass ``adopt_unlisted=True`` to adopt all
    unlisted folders. Creates modlist_path if it does not exist. Returns folder-name repairs as ``{old_name: new_name}``.
    """
    if not mods_dir.is_dir():
        if not modlist_path.exists():
            modlist_path.touch()
        return {}

    wabbajack_settings = None
    if adopt_unlisted is None:
        try:
            from Utils.profiles.state import read_profile_settings
            settings = read_profile_settings(modlist_path.parent, None)
            if settings.get("wabbajack_install_id"):
                wabbajack_settings = settings
            adopt_unlisted = True
        except Exception:
            adopt_unlisted = True
    # Normalise mod folder names that Windows/Wine path resolution would mangle
    # (leading/trailing whitespace, trailing dots, reserved characters). Such a
    # folder desyncs from the modlist: the folder name is unaddressable to
    # Wine tools, and the
    # index/filemap read the raw folder name - so build_filemap's
    # index.get(name) misses and the mod drops out of filemap.txt entirely (no
    # conflicts, no Data-tab rows, no plugins). Rename each such folder to the
    # SAME sanitized name the installer uses (sanitize_mod_folder_name), at the
    # source, so the folder, the index, and every downstream reader agree. Skip
    # when a folder with the sanitized name already exists (a distinct mod) to
    # avoid clobbering it, and skip the "Mod"/DOS-name fallbacks (never rename a
    # folder to a generic placeholder).
    try:
        from Utils.mods.names import sanitize_mod_folder_name
    except Exception:
        sanitize_mod_folder_name = None
    renamed: dict[str, str] = {}
    folders, broken = _scan_mod_dirs(mods_dir)
    if sanitize_mod_folder_name is not None:
        try:
            for d in [mods_dir / name for name in folders]:
                if d.name.endswith("_separator"):
                    continue
                clean = sanitize_mod_folder_name(d.name)
                # No change, or the sanitizer bailed to its placeholder fallback
                # (empty/reserved → "Mod"): leave the folder alone.
                if clean == d.name or clean == "Mod":
                    continue
                target = mods_dir / clean
                if target.exists() or target.is_symlink():
                    app_log(f"Modlist sync: mod folder {d.name!r} needs "
                            f"normalising but {clean!r} already exists - NOT "
                            f"renamed (rename one manually; the malformed copy "
                            f"will not deploy).")
                    continue
                try:
                    d.rename(target)
                    renamed[d.name] = clean
                    app_log(f"Modlist sync: renamed mod folder {d.name!r} → "
                            f"{clean!r} (the original name would desync the "
                            f"modlist/index and is unreachable to Wine tools).")
                except OSError as exc:
                    app_log(f"Modlist sync: could not rename {d.name!r} → "
                            f"{clean!r}: {exc}")
        except OSError:
            pass

    if renamed:
        folders, broken = _scan_mod_dirs(mods_dir)
    on_disk: set[str] = {
        name for name in (*folders, *broken)
        if not name.endswith("_separator")
        and name.lower() not in _RESERVED_STAGING_NAMES
    }

    with modlist_lock(modlist_path):
        # Parse existing modlist lines, dropping entries whose folder is gone.
        existing_lines: list[str] = []
        existing_names: set[str] = set()
        dropped: list[str] = []
        repaired_entries: dict[str, str] = {}
        if modlist_path.exists():
            raw_lines = modlist_path.read_text(
                encoding="utf-8", errors="surrogateescape").splitlines()
            listed_names = {
                line[1:] for line in raw_lines
                if line[:1] in ("+", "-", "*")
            }
            line_renames: dict[str, str] = {}
            for line in raw_lines:
                stripped = line.rstrip("\r\n")
                if not stripped or stripped[0] not in ("+", "-", "*"):
                    continue
                name = stripped[1:]
                replacement = renamed.get(name)
                if (replacement is None and sanitize_mod_folder_name is not None
                        and not name.endswith("_separator")
                        and name not in on_disk):
                    clean = sanitize_mod_folder_name(name)
                    if (clean != "Mod" and clean != name
                            and clean not in listed_names and clean in on_disk):
                        replacement = clean
                if replacement is not None:
                    line_renames[name] = replacement
            rename_targets = set(line_renames.values())

            for line in raw_lines:
                stripped = line.rstrip("\r\n")
                if not stripped.strip():
                    continue
                if stripped[0] in ("+", "-", "*"):
                    name = stripped[1:]
                    if name in line_renames:
                        old_name = name
                        name = line_renames[name]
                        stripped = stripped[0] + name
                        repaired_entries[old_name] = name
                    elif name in rename_targets:
                        continue
                    # Keep separators always; only keep mods that exist on disk.
                    if name.endswith("_separator") or name in on_disk:
                        existing_lines.append(stripped)
                        existing_names.add(name)
                    else:
                        dropped.append(name)
                else:
                    existing_lines.append(stripped)

        # Safety: dropping an entry also loses its enabled bit - unrecoverable.
        # A few missing folders is a real manual delete; MOST of the modlist
        # missing from mods_dir means mods_dir itself resolved to the wrong
        # folder (e.g. the shared mods/ while a profile-specific-mods profile
        # is active, because a background worker left game._active_profile_dir
        # stale). Never rewrite the modlist from a view of the wrong staging
        # folder.
        existing_mod_count = len(dropped) + sum(
            1 for l in existing_lines
            if l[0] in ("+", "-", "*") and not l[1:].endswith("_separator"))
        if len(dropped) >= 5 and len(dropped) * 2 >= existing_mod_count:
            app_log(f"Modlist sync ABORTED: {len(dropped)} of {existing_mod_count} "
                    f"mod entr(y/ies) have no folder under '{mods_dir}' - staging "
                    f"path desync suspected; modlist.txt left untouched.")
            return dict(renamed)

        candidates = on_disk - existing_names if adopt_unlisted else set()
        if wabbajack_settings is not None:
            candidates = _wabbajack_user_mods(
                wabbajack_settings, mods_dir, candidates)
        new_mods = sorted(candidates)
        new_lines = [f"-{name}" for name in new_mods]

        if new_mods or dropped:
            _added_names = (f" +[{', '.join(new_mods[:5])}"
                            + ("…]" if len(new_mods) > 5 else "]")) if new_mods else ""
            _dropped_names = (f" -[{', '.join(dropped[:5])}"
                              + ("…]" if len(dropped) > 5 else "]")) if dropped else ""
            app_log(f"Modlist sync: +{len(new_mods)} added (disabled), "
                    f"-{len(dropped)} removed{_added_names}{_dropped_names}")

        all_lines = new_lines + existing_lines
        updated = "\n".join(all_lines) + ("\n" if all_lines else "")
        try:
            current = modlist_path.read_text(
                encoding="utf-8", errors="surrogateescape")
        except OSError:
            current = None
        if current != updated:
            write_atomic_text(modlist_path, updated, errors="surrogateescape")

    _migrate_profile_renames(modlist_path.parent, repaired_entries)
    from Utils.mods.groups import reconcile_profile_groups
    reconcile_profile_groups(modlist_path.parent, read_modlist(modlist_path))

    # Sweep temp strays a crash mid-write left behind (temp names are unique
    # per write, so nothing else reclaims them). Runs on Refresh/profile load,
    # never on the hot save path. Age gate: a live in-flight temp is
    # milliseconds old, and deleting one would fail that writer's rename.
    try:
        import time
        cutoff = time.time() - 3600
        for stray in modlist_path.parent.glob(modlist_path.name + ".tmp*"):
            try:
                if stray.stat().st_mtime < cutoff:
                    stray.unlink()
            except OSError:
                pass
    except OSError:
        pass

    result = dict(renamed)
    result.update(repaired_entries)
    return result
