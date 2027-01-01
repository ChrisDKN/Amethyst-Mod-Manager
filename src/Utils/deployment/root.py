"""
deployment/root.py
Root-folder deployment (BepInEx, UE5, Mewgenics, Bannerlord, KCD2, BG3).

Originally extracted from the deployment façade during the 2026-04 refactor, with
behaviour preserved at the time of extraction.
"""

from __future__ import annotations

import json
import os
import stat as _stat
import time as _time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from Utils.app_log import safe_log as _safe_log
from Utils.atomic_write import write_atomic_text
from Utils.deployment.shared import (
    LinkMode,
    OVERWRITE_LOG_NAME,
    _deploy_workers,
    _do_link_ex,
    _iter_map_batched,
    _mkdir_leaves,
    _move_crash_safe,
    _path_under_root,
    _prune_empty_dirs,
    _resolve_nocase,
    _resolve_root_path,
    _restore_backup_dir,
    _timing_print,
)


# Name of the sibling directory used to back up pre-existing root files.
_ROOT_BACKUP_NAME = "Root_Backup"
# Name of the log file written next to Root_Folder/ recording what was placed.
_ROOT_LOG_NAME    = "root_folder_deployed.txt"
# Exact identities of files placed by the root deploy.  Unlike the
# live filemap/staging tree, this survives a mod being disabled or removed.
_ROOT_IDENTITY_NAME = "root_deploy_identities.json"


def _root_identity(path: Path, rel_str: str, owner: "str | None" = None) \
        -> "dict | None":
    """Return the identity of a deployed file or symlink."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not (_stat.S_ISREG(st.st_mode) or _stat.S_ISLNK(st.st_mode)):
        return None
    return {
        "path": rel_str,
        "owner": owner,
        "symlink": _stat.S_ISLNK(st.st_mode),
        "dev": st.st_dev,
        "ino": st.st_ino,
        "nlink": st.st_nlink,
        "ctime_ns": st.st_ctime_ns,
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
    }


def _write_root_identities(path: Path, records: "list[dict]", game_root: Path) -> None:
    """Persist the deployment root and the identities of placed files."""
    payload = json.dumps(
        {"version": 2, "root": str(game_root.resolve()), "files": records},
        ensure_ascii=True,
        separators=(",", ":"),
    ) + "\n"
    write_atomic_text(path, payload, errors="surrogateescape")


def _load_root_identities(path: Path) -> "dict[str, dict]":
    """Load deployed identities keyed by normalized game-root relative path."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="surrogateescape"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict) or raw.get("version") not in (1, 2):
        return {}
    out: dict[str, dict] = {}
    for record in raw.get("files", []):
        if not isinstance(record, dict):
            continue
        rel = record.get("path")
        if isinstance(rel, str):
            out[rel.replace("\\", "/")] = record
    return out


def _matches_root_identity(st: "os.stat_result", record: dict) -> bool:
    """True only for the same file or symlink observed after deploy."""
    try:
        expected_type = _stat.S_ISLNK if record.get("symlink") else _stat.S_ISREG
        same_file = (
            expected_type(st.st_mode)
            and st.st_dev == int(record["dev"])
            and st.st_ino == int(record["ino"])
            and st.st_size == int(record["size"])
            and st.st_mtime_ns == int(record["mtime_ns"])
        )
        if not same_file:
            return False
        if st.st_ctime_ns == int(record["ctime_ns"]):
            return True
        # Removing the staging side of a hardlink changes ctime on the shared
        # inode.  A reduced link count with unchanged inode/size/mtime is still
        # the deployed artifact; other ctime changes stay conservatively kept.
        return int(record["nlink"]) > st.st_nlink >= 1
    except (KeyError, TypeError, ValueError):
        return False


def deploy_root_folder(
    root_folder_dir: Path,
    game_root: Path,
    mode: LinkMode = LinkMode.HARDLINK,
    log_fn=None,
    metadata_dir: "Path | None" = None,
    no_symlink_files: frozenset[str] = frozenset(),
) -> int:
    """Transfer files from root_folder_dir into game_root.

    root_folder_dir - Profiles/<game>/Root_Folder/
    game_root       - the game's install directory (the root, not Data/)
    mode            - transfer method (HARDLINK / SYMLINK / COPY)

    Behaviour:
      - If root_folder_dir is empty or missing, does nothing and returns 0.
      - For each file that already exists in game_root, the existing file is
        moved to a sibling Root_Backup/ directory (preserving relative paths)
        before the mod file is transferred in.
      - A log file (root_folder_deployed.txt) is written next to Root_Folder/
        listing every relative path that was successfully placed.  This log is
        consumed by restore_root_folder() to undo the operation.

    Returns the number of files transferred.
    """
    _log = _safe_log(log_fn)

    if not root_folder_dir.is_dir():
        return 0

    # Collect all source files first; bail early if none.  os.walk gets the
    # file/dir split from readdir d_type - no stat per entry like rglob+is_file.
    sources: list[tuple[Path, Path]] = []   # (src, rel)
    from Utils.deployment.vortex import METADATA_NAMES
    _root_str = str(root_folder_dir)
    _root_plen = len(_root_str) + 1
    for dirpath, _dirnames, filenames in os.walk(_root_str):
        for fname in filenames:
            # Runtime-capture history belongs in overwrite/ but must never
            # become payload when overwrite is deployed to the game root.
            if fname == OVERWRITE_LOG_NAME or fname.lower() in METADATA_NAMES:
                continue
            full = dirpath + "/" + fname
            sources.append((Path(full), Path(full[_root_plen:])))

    if not sources:
        return 0

    # Physical deploys keep recovery state beside Root_Folder.  Private VFS
    # builds can supply an isolated metadata directory so resolving their
    # synthetic root payload never consumes or replaces an older physical
    # deployment's journal/backup.
    artifacts_dir = (Path(metadata_dir) if metadata_dir is not None
                     else root_folder_dir.parent)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    backup_dir = artifacts_dir / _ROOT_BACKUP_NAME
    log_path   = artifacts_dir / _ROOT_LOG_NAME
    identity_path = artifacts_dir / _ROOT_IDENTITY_NAME

    # Resolve destinations case-insensitively against the game tree (shared
    # dir cache - one iterdir per directory instead of one per file) and
    # track newly created top-level directories for cleanup on restore.
    _dir_cache: dict = {}
    _top_preexisted: dict[str, bool] = {}
    created_dirs: set[str] = set()
    tasks: list[tuple[Path, Path, Path, str]] = []  # (src, dst, rel, rel_posix)
    destinations: dict[Path, Path] = {}
    for src, rel in sources:
        dst = _resolve_root_path(game_root, rel, _dir_cache)
        if dst in destinations:
            from Utils.diagnostics.crash_reports import operation_details
            operation_details(root_destination_collision=True)
            raise RuntimeError(
                f"Root Folder files {destinations[dst]} and {src} both resolve to {dst}. "
                "Remove or rename the conflicting source before deploying.")
        destinations[dst] = src
        if len(rel.parts) > 1:
            # Use the resolved (possibly case-corrected) top-level name.
            top = dst.relative_to(game_root).parts[0]
            pre = _top_preexisted.get(top)
            if pre is None:
                pre = (game_root / top).exists()
                _top_preexisted[top] = pre
            if not pre:
                created_dirs.add(top)
        tasks.append((src, dst, rel, str(rel).replace("\\", "/")))

    _write_root_identities(identity_path, [], game_root=game_root)

    def _write_log(rels: "list[str]") -> None:
        # Files on the first line block, then a separator, then directories
        # we created that should be pruned when empty on restore.
        # surrogateescape: filenames with non-UTF-8 bytes surface as surrogate
        # code points (via the filesystem's surrogateescape decode) and would
        # otherwise raise UnicodeEncodeError here.  Round-trips the bytes out.
        with log_path.open("w", encoding="utf-8", errors="surrogateescape") as f:
            f.write("\n".join(rels))
            if created_dirs:
                f.write("\n---dirs---\n")
                f.write("\n".join(sorted(created_dirs)))

    # Write the log BEFORE touching the game dir: if the deploy is interrupted
    # mid-transfer, restore still knows everything we may have placed (a
    # listed file that never landed is a harmless no-op on restore).
    _write_log([rel_posix for _s, _d, _r, rel_posix in tasks])

    # Back up any pre-existing files so restore can put them back; drop stale
    # symlinks from a previous deploy.  One lstat per destination.
    for _src, dst, rel, _rel_posix in tasks:
        try:
            st = os.lstat(dst)
        except OSError:
            continue
        if _stat.S_ISLNK(st.st_mode):
            dst.unlink()
        elif _stat.S_ISREG(st.st_mode):
            bak = backup_dir / rel
            _move_crash_safe(dst, bak)
            _log(f"  Backed up existing {rel} → Root_Backup/")

    # Pre-create destination directories, then transfer in parallel.
    _mkdir_leaves({os.path.dirname(str(dst)) for _s, dst, _r, _p in tasks})
    placed: list[str] = []

    def _do_root(item: "tuple[Path, Path, Path, str]"):
        src, dst, _rel, rel_posix = item
        _actual, err = _do_link_ex(
            str(src), str(dst), mode,
            allow_symlink=rel_posix.lower() not in no_symlink_files)
        return rel_posix, err

    transfer_error = None
    for rel_posix, err in _iter_map_batched(
            _do_root, tasks, stop_on=lambda result: result[1] is not None):
        if err is None:
            placed.append(rel_posix)
        elif transfer_error is None:
            _log(f"  ERROR: could not transfer root file {rel_posix}: "
                 f"{err} - aborting deploy.")
            transfer_error = err

    # Drain in-flight transfers and persist their identities before raising.
    task_by_rel = {rel_posix: dst for _s, dst, _r, rel_posix in tasks}
    identities = [
        record
        for rel_posix in placed
        if (record := _root_identity(task_by_rel[rel_posix], rel_posix)) is not None
    ]
    _write_root_identities(identity_path, identities, game_root)
    if transfer_error is not None:
        raise transfer_error
    _write_log(placed)

    _timing_print(
        f"  [TIMER] deploy_root_folder: transferred {len(placed)} files")
    _log(f"  Root Folder: {len(placed)} file(s) transferred to game root.")
    return len(placed)


def deploy_root_flagged_mods(
    filemap_root_path: Path,
    game_root: Path,
    staging_root: Path,
    mode: LinkMode = LinkMode.HARDLINK,
    strip_prefixes: "set[str] | None" = None,
    per_mod_strip_prefixes: "dict[str, list[str]] | None" = None,
    excluded_raw: "dict[str, set[str]] | None" = None,
    log_fn=None,
    metadata_dir: "Path | None" = None,
    no_symlink_files: frozenset[str] = frozenset(),
) -> int:
    """Deploy files from root-flagged mods (filemap_root.txt) directly into game_root.

    filemap_root_path      - Profiles/<game>/filemap_root.txt  (written by build_filemap)
    game_root              - the game's install directory (not Data/)
    staging_root           - the mod staging root (same as used by deploy_filemap)
    mode                   - HARDLINK / SYMLINK / COPY
    strip_prefixes         - shared top-level folder names stripped during staging
    per_mod_strip_prefixes - per-mod overrides for strip_prefixes (same as deploy_filemap)
    excluded_raw           - per-mod RAW excluded keys; skipped as sources, so a
                             collision deploys the variant the user kept

    Files are appended to the same root_folder_deployed.txt log and Root_Backup/ directory
    used by deploy_root_folder(), so restore_root_folder() undoes everything in one pass.

    Returns the number of files transferred.
    """
    _log = _safe_log(log_fn)

    from Utils.filegraph.deploy import entries as filegraph_entries, legacy_rows
    entries = list(legacy_rows(root=True))
    sources = {
        (entry.legacy_rel.lower(), entry.mod_name): entry.source_path
        for entry in filegraph_entries(include_root=True)
        if entry.mod_name != "[Root_Folder]"
        and entry.legacy_rel and entry.source_path is not None
    }

    if not entries:
        return 0

    # See deploy_root_folder(): VFS resolution uses a disposable artifact
    # directory, while physical deployments retain the historical sibling
    # journal layout.
    artifacts_dir = (Path(metadata_dir) if metadata_dir is not None
                     else filemap_root_path.parent)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    backup_dir = artifacts_dir / _ROOT_BACKUP_NAME
    log_path   = artifacts_dir / _ROOT_LOG_NAME
    identity_path = artifacts_dir / _ROOT_IDENTITY_NAME

    # Read existing log so we can append (deploy_root_folder may run after us)
    existing_placed: list[str] = []
    existing_dirs: list[str] = []
    if log_path.is_file():
        content = log_path.read_text(encoding="utf-8", errors="surrogateescape")
        if "---dirs---" in content:
            _files_sec, _dirs_sec = content.split("---dirs---", 1)
            existing_placed = [p for p in _files_sec.splitlines() if p]
            existing_dirs   = [d for d in _dirs_sec.splitlines()  if d]
        else:
            existing_placed = [p for p in content.splitlines() if p]

    existing_placed_set = set(existing_placed)
    created_dirs: set[str] = set(existing_dirs)
    existing_identities = _load_root_identities(identity_path)
    _write_root_identities(identity_path, list(existing_identities.values()),
                           game_root=game_root)

    # Build a quick dir-resolution cache for game_root lookups
    _dir_cache: dict = {}
    _top_seen: dict[str, bool] = {}
    tasks: list[tuple[Path, Path, str]] = []  # (src, dst, rel_posix)

    _excluded_raw = excluded_raw or {}
    _nocase_cache: dict = {}

    def _usable(candidate: Path, rel_raw: str, exc) -> bool:
        """A real file the user has not disabled."""
        if exc and rel_raw.lower().replace("\\", "/") in exc:
            return False
        return candidate.is_file()

    for rel_str, mod_name in entries:
        src = sources.get((rel_str.lower(), mod_name))
        if src is None or not src.is_file():
            _log(f"  WARN: source not found for root-flagged file: {mod_name}/{rel_str}")
            continue

        dst = _resolve_root_path(game_root, Path(rel_str), _dir_cache)
        rel_posix = str(Path(rel_str)).replace("\\", "/")

        # Skip if already placed by a previous call (avoid double-backup)
        if rel_posix in existing_placed_set:
            continue

        # Record whether the top-level dir existed *before* we transfer,
        # so restore knows whether to remove it. Only meaningful for nested paths.
        if len(Path(rel_str).parts) > 1:
            try:
                _top_name = dst.relative_to(game_root).parts[0]
            except ValueError:
                _top_name = None
            if _top_name:
                pre = _top_seen.get(_top_name)
                if pre is None:
                    pre = (game_root / _top_name).exists()
                    _top_seen[_top_name] = pre
                if not pre:
                    created_dirs.add(_top_name)

        tasks.append((src, dst, rel_posix))

    if not tasks:
        return 0

    def _write_log(rels: "list[str]") -> None:
        # Merge with any existing entries from deploy_root_folder.
        with log_path.open("w", encoding="utf-8", errors="surrogateescape") as f:
            f.write("\n".join(existing_placed + rels))
            if created_dirs:
                f.write("\n---dirs---\n")
                f.write("\n".join(sorted(created_dirs)))

    # Write the log BEFORE touching the game dir (see deploy_root_folder).
    _write_log([rel_posix for _s, _d, rel_posix in tasks])

    # Back up pre-existing files / drop stale symlinks.  One lstat each.
    for _src, dst, rel_posix in tasks:
        try:
            st = os.lstat(dst)
        except OSError:
            continue
        if _stat.S_ISLNK(st.st_mode):
            dst.unlink()
        elif _stat.S_ISREG(st.st_mode):
            bak = backup_dir / rel_posix
            _move_crash_safe(dst, bak)
            _log(f"  Backed up existing {rel_posix} → Root_Backup/")

    # Pre-create destination directories, then transfer in parallel.
    _mkdir_leaves({os.path.dirname(str(dst)) for _s, dst, _p in tasks})
    placed: list[str] = []

    def _do_flagged(item: "tuple[Path, Path, str]"):
        src, dst, rel_posix = item
        _actual, err = _do_link_ex(
            str(src), str(dst), mode,
            allow_symlink=rel_posix.lower() not in no_symlink_files)
        return rel_posix, err

    transfer_error = None
    for rel_posix, err in _iter_map_batched(
            _do_flagged, tasks, stop_on=lambda result: result[1] is not None):
        if err is None:
            placed.append(rel_posix)
        elif transfer_error is None:
            _log(f"  ERROR: could not transfer root-flagged file "
                 f"{rel_posix}: {err} - aborting deploy.")
            transfer_error = err

    task_by_rel = {}
    for src, dst, rel_posix in tasks:
        try:
            owner = src.relative_to(staging_root).parts[0]
        except (ValueError, IndexError):
            owner = None
        task_by_rel[rel_posix] = (dst, owner)
    new_identities = []
    for rel_posix in placed:
        dst, owner = task_by_rel[rel_posix]
        record = _root_identity(dst, rel_posix, owner)
        if record is not None:
            new_identities.append(record)
    merged_identities = {
        **existing_identities,
        **{r["path"].replace("\\", "/"): r for r in new_identities},
    }
    _write_root_identities(identity_path, list(merged_identities.values()), game_root)
    if transfer_error is not None:
        raise transfer_error
    _write_log(placed)

    _log(f"  Root-flagged mods: {len(placed)} file(s) transferred to game root.")
    return len(placed)


def restore_root_folder(
    root_folder_dir: Path,
    game_root: Path,
    log_fn=None,
    data_deploy_dirs: "set[str] | None" = None,
) -> int:
    """Remove deployed payloads and restore backups into vacant paths.

    Returns the number of files removed from game_root.
    """
    _log = _safe_log(log_fn)
    _t_root_restore = _time.perf_counter()

    log_path   = root_folder_dir.parent / _ROOT_LOG_NAME
    backup_dir = root_folder_dir.parent / _ROOT_BACKUP_NAME
    identity_path = root_folder_dir.parent / _ROOT_IDENTITY_NAME

    from Utils.deployment.missing_installation import archive_if_missing, current_recovery

    recovering = current_recovery.get() is not None
    has_log = log_path.is_file()
    if not has_log and not recovering:
        return 0

    has_identities = identity_path.is_file()
    legacy_symlinks = True
    if has_identities:
        state = json.loads(identity_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise RuntimeError("Invalid root deployment recovery state")
        legacy_symlinks = state.get("version") == 1
        recorded_root = state.get("root")
        if recorded_root is not None:
            if not isinstance(recorded_root, str) or not Path(recorded_root).is_absolute():
                raise RuntimeError("Invalid recorded root deployment path")
            game_root = Path(recorded_root)

    if archive_if_missing(game_root, log_path, backup_dir, identity_path) or not has_log:
        return 0
    if recovering and not game_root.is_dir():
        raise RuntimeError(f"Root Folder deployment belongs to {game_root}.")

    # Parse log: files section and optional ---dirs--- section.
    content = log_path.read_text(encoding="utf-8", errors="surrogateescape")
    if "---dirs---" in content:
        files_section, dirs_section = content.split("---dirs---", 1)
    else:
        files_section, dirs_section = content, ""
    placed      = [p for p in files_section.splitlines() if p]
    created_dirs = [d for d in dirs_section.splitlines() if d]
    removed = 0

    protect_dirs = {d.lower() for d in (data_deploy_dirs or set())}
    deployed_identities = _load_root_identities(identity_path)
    safe_targets: list[tuple[Path, dict | None, bool]] = []
    dir_cache: dict = {}
    for rel_str in placed:
        dst = _resolve_root_path(game_root, Path(rel_str), dir_cache)
        if not _path_under_root(dst, game_root):
            _log(f"  SKIP: path traversal blocked - {rel_str}")
            continue
        rel_key = rel_str.replace("\\", "/")
        under_data_deploy = rel_key.split("/", 1)[0].lower() in protect_dirs
        # Journals without identities retain the legacy Data_Core protection.
        legacy_regular = not has_identities and (
            not under_data_deploy or os.path.lexists(backup_dir / rel_str)
        )
        safe_targets.append((dst, deployed_identities.get(rel_key), legacy_regular))

    def _unlink_one(item) -> int:
        path, record, legacy_regular = item
        try:
            st = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return 0
        if record is not None:
            if not _matches_root_identity(st, record):
                return 0
        elif not ((legacy_symlinks and _stat.S_ISLNK(st.st_mode))
                  or (legacy_regular and _stat.S_ISREG(st.st_mode))):
            return 0
        try:
            path.unlink()
        except FileNotFoundError:
            return 0
        return 1

    if safe_targets:
        with ThreadPoolExecutor(max_workers=_deploy_workers()) as pool:
            for n in pool.map(_unlink_one, safe_targets):
                removed += n

    _restore_backup_dir(
        backup_dir, game_root, _log, resolve_dir_case=True, overwrite_existing=False)

    log_path.unlink()
    identity_path.unlink(missing_ok=True)

    dirs_to_check = {path.parent for path, _record, _legacy in safe_targets}
    for dir_name in created_dirs:
        if ".." in dir_name or "/" in dir_name or "\\" in dir_name:
            _log(f"  SKIP: path traversal blocked - {dir_name}/")
            continue
        dirs_to_check.add(game_root / dir_name)
    _prune_empty_dirs(dirs_to_check, stop_dirs={game_root})

    _timing_print(
        f"  [TIMER] restore_root_folder: "
        f"{_time.perf_counter() - _t_root_restore:.3f}s")
    _log(f"  Root Folder restore: removed {removed} file(s) from game root.")
    return removed


def root_deployment_present(root_folder_dir: Path) -> bool:
    """Whether *root_folder_dir* may have root deployment state to restore.

    The journal lives beside Root_Folder/, not inside it.  Root-flagged mods
    write it even when the profile has no Root_Folder/ directory (for example
    a profile-specific-mods profile created by a Wabbajack install), so the
    directory's existence alone does not decide whether restore is needed.
    """
    root_folder_dir = Path(root_folder_dir)
    return (root_folder_dir.is_dir()
            or (root_folder_dir.parent / _ROOT_LOG_NAME).is_file())


def restore_root_folder_for_game(
    game,
    *,
    root_folder_dir: "Path | None" = None,
    game_root: "Path | None" = None,
    log_fn=None,
) -> int:
    """Restore root deployment state using all context exposed by *game*.

    Keeping this derivation in one place prevents UI, CLI, wizard, and profile
    cleanup paths from accidentally falling back to the context-free restore.
    """
    root_folder_dir = (
        root_folder_dir
        if root_folder_dir is not None
        else game.get_effective_root_folder_path()
    )
    game_root = game_root if game_root is not None else game.get_game_path()
    if not game_root:
        return 0

    return restore_root_folder(
        Path(root_folder_dir), Path(game_root), log_fn=log_fn,
        data_deploy_dirs=(
            game.root_restore_protect_dirs()
            if hasattr(game, "root_restore_protect_dirs") else None
        ),
    )


__all__ = [
    "_ROOT_BACKUP_NAME",
    "_ROOT_IDENTITY_NAME",
    "_ROOT_LOG_NAME",
    "deploy_root_folder",
    "deploy_root_flagged_mods",
    "restore_root_folder",
    "restore_root_folder_for_game",
    "root_deployment_present",
]
