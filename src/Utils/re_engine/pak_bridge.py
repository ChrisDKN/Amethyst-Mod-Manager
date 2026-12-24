"""Remove the runtime output DD2 Pak Bridge writes into the game folder.

DD2 Pak Bridge (the REFramework plugin ``reframework/plugins/DD2PakBridge.dll``)
generates files while the game runs:

* ``reframework/plugins/DD2PakBridge.manifest`` - one TAB-separated line per
  generated file; the first field is the game-root-relative path (later fields
  may be empty).
* ``natives/STM/PakBridge/**`` - generated prefabs.  Folder names may differ
  in case (``STM``/``stm``, ``PakBridge``/``pakbridge``).
* Repaired files: the plugin renames a deployed file ``X`` to
  ``X.pakbridge-original`` (that backup is Amethyst's deployed hardlink) and
  writes a new ``X``.  Seen under ``reframework/autorun/`` and
  ``reframework/data/usercontent/bundles/``.
* ``pak_mods/zz-DD2PakBridge-loose-textures.pak`` - rebuilt at runtime.
* ``reframework/plugins/DD2PakBridge.log``, ``DD2PakBridge.previous.log``,
  ``DD2PakBridge.inventory``, ``DD2PakBridge.loosepak`` and
  ``DD2PakBridge.manifest``.

Amethyst's restore treats unknown files as runtime output and moves them into
the ``overwrite/`` mod, which then redeploys stale copies forever, so
:func:`cleanup_runtime` removes or restores the files above before the restore
sweep sees them.  Mod files deployed as links (``DD2PakBridge.dll``, ``.ini``,
``.layouts``) must survive: a file counts as "owned by Pak Bridge" only when
it is a regular, non-symlink file with ``st_nlink == 1`` - a hardlink to
staging has ``st_nlink > 1`` and is never deleted.  Everything is a no-op when
the plugin is absent.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from Utils.re_engine.pak_mods import prune_empty_parents

_MANIFEST_RELPATH = "reframework/plugins/DD2PakBridge.manifest"
_BACKUP_SUFFIX = ".pakbridge-original"
_LOOSE_TEXTURES_PAK = "zz-dd2pakbridge-loose-textures.pak"
# Lowercased names removed from reframework/plugins.
_PLUGIN_RUNTIME_FILES = (
    "dd2pakbridge.log",
    "dd2pakbridge.previous.log",
    "dd2pakbridge.inventory",
    "dd2pakbridge.loosepak",
    "dd2pakbridge.manifest",
)


def _is_pak_bridge_owned(path: Path) -> bool:
    """True when *path* is a regular, non-symlink file with st_nlink == 1."""
    try:
        st = path.lstat()
    except OSError:
        return False
    # lstat() on a symlink reports S_IFLNK, so S_ISREG excludes symlinks;
    # st_nlink > 1 means a hardlink to staging, which must never be deleted.
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def _warn(log_fn, path: Path, error: object) -> None:
    log_fn(f"  [WARN] DD2 Pak Bridge cleanup: {path}: {error}")


def _unlink(path: Path, log_fn) -> bool:
    try:
        path.unlink()
    except OSError as exc:
        _warn(log_fn, path, exc)
        return False
    return True


def _cleanup_manifest(root: Path, log_fn) -> int:
    """Delete the files listed in DD2PakBridge.manifest."""
    manifest = root / _MANIFEST_RELPATH
    try:
        text = manifest.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return 0
    except OSError as exc:
        _warn(log_fn, manifest, exc)
        return 0

    removed = 0
    for line in text.splitlines():
        if not line:
            continue
        rel = line.split("\t", 1)[0].strip().replace("\\", "/")
        if not rel or os.path.isabs(rel):
            continue
        parts = rel.split("/")
        if any(part == ".." for part in parts):
            continue
        # Windows drive-letter guard, e.g. "C:/foo".
        if len(parts[0]) == 2 and parts[0][1] == ":":
            continue
        target = root / rel
        if not _is_pak_bridge_owned(target):
            continue
        if _unlink(target, log_fn):
            removed += 1
            prune_empty_parents(target.parent, root)
    return removed


def _cleanup_dir(pb_dir: Path, log_fn) -> int:
    """Delete every Pak Bridge-owned file under *pb_dir*, then empty folders."""
    removed = 0
    for dirpath, _dirnames, filenames in os.walk(pb_dir):
        for name in filenames:
            candidate = Path(dirpath) / name
            if _is_pak_bridge_owned(candidate) and _unlink(candidate, log_fn):
                removed += 1
    # Remove empty folders bottom-up, including the pakbridge folder itself
    # when it became empty.
    directories = [pb_dir]
    directories.extend(p for p in pb_dir.rglob("*") if p.is_dir())
    for directory in sorted(directories, key=lambda p: len(p.parts),
                            reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    return removed


def _cleanup_pakbridge_tree(root: Path, log_fn) -> int:
    """Clear natives/<stm>/<pakbridge> (folder names matched case-insensitively)."""
    natives = root / "natives"
    try:
        stm_dirs = [p for p in natives.iterdir()
                    if p.is_dir() and not p.is_symlink()
                    and p.name.lower() == "stm"]
    except OSError:
        return 0

    removed = 0
    for stm_dir in stm_dirs:
        try:
            pb_dirs = [p for p in stm_dir.iterdir()
                       if p.is_dir() and not p.is_symlink()
                       and p.name.lower() == "pakbridge"]
        except OSError:
            continue
        for pb_dir in pb_dirs:
            removed += _cleanup_dir(pb_dir, log_fn)
    return removed


def _restore_backup(backup: Path, log_fn) -> int:
    """Restore one *.pakbridge-original backup; returns 0 or 1 (or 2)."""
    orig = backup.with_name(backup.name[: -len(_BACKUP_SUFFIX)])
    try:
        st = orig.lstat()
    except FileNotFoundError:
        st = None
    except OSError as exc:
        _warn(log_fn, orig, exc)
        return 0

    removed = 0
    if st is not None:
        if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
            # Owned by Pak Bridge: drop the repaired file, then restore below.
            if not _unlink(orig, log_fn):
                return 0
            removed += 1
        else:
            # st_nlink > 1 or a symlink: leave both files alone.
            _warn(log_fn, orig,
                  "not owned by Pak Bridge (link/deployed); "
                  "leaving repaired file and backup in place")
            return 0

    try:
        backup.rename(orig)
    except OSError as exc:
        _warn(log_fn, backup, exc)
        return removed
    return removed + 1


def _cleanup_backups(root: Path, log_fn) -> int:
    """Restore X.pakbridge-original backups over repaired files."""
    removed = 0
    for scan_root in (root / "reframework", root / "natives"):
        for dirpath, _dirnames, filenames in os.walk(scan_root):
            for name in filenames:
                if not name.lower().endswith(_BACKUP_SUFFIX):
                    continue
                backup = Path(dirpath) / name
                removed += _restore_backup(backup, log_fn)
    return removed


def _cleanup_loose_textures(root: Path, log_fn) -> int:
    """Delete pak_mods/zz-DD2PakBridge-loose-textures.pak (any case)."""
    pak_mods_dir = root / "pak_mods"
    try:
        entries = list(pak_mods_dir.iterdir())
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        if entry.name.lower() != _LOOSE_TEXTURES_PAK:
            continue
        if _is_pak_bridge_owned(entry) and _unlink(entry, log_fn):
            removed += 1
    return removed


def _cleanup_plugin_files(root: Path, log_fn) -> int:
    """Delete DD2PakBridge log/inventory/loosepak/manifest under plugins."""
    plugins = root / "reframework" / "plugins"
    try:
        entries = list(plugins.iterdir())
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        if entry.name.lower() not in _PLUGIN_RUNTIME_FILES:
            continue
        if _is_pak_bridge_owned(entry) and _unlink(entry, log_fn):
            removed += 1
    return removed


def cleanup_runtime(root, log_fn=None) -> int:
    """Remove/restore DD2 Pak Bridge runtime output under *root*.

    Returns the number of files removed or restored.  Only files "owned by Pak
    Bridge" (regular, non-symlink, ``st_nlink == 1``) are ever deleted; a
    single file's OSError is logged as a warning and does not stop the rest.
    """
    root = Path(root)
    log_fn = log_fn or (lambda _message: None)

    removed = 0
    removed += _cleanup_manifest(root, log_fn)
    removed += _cleanup_pakbridge_tree(root, log_fn)
    removed += _cleanup_backups(root, log_fn)
    removed += _cleanup_loose_textures(root, log_fn)
    removed += _cleanup_plugin_files(root, log_fn)

    if removed > 0:
        log_fn(f"  Removed {removed} DD2 Pak Bridge runtime file(s).")
    return removed