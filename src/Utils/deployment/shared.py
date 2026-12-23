"""
deployment/shared.py
Shared primitives used by the deploy_* mode modules.

Extracted from the deployment façade during the 2026-04 refactor. No behaviour
changes; the package façade re-exports everything here via `from ... import *`.
"""

from __future__ import annotations

import errno
import fnmatch as _fnmatch
import os
import shutil
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager as _contextmanager
from contextlib import suppress as _suppress
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path

from Utils.app_log import safe_log as _safe_log
from Utils.atomic_write import atomic_writer, rename_new, write_atomic_text
from Utils.diagnostics.expected import ExpectedProblem
from Utils.environment.paths import has_path_traversal as _has_traversal
from Utils.filegraph.link_changes import link as _tracked_link


def _timing_print(message: str) -> None:
    """Print detailed deployment timings only in an opt-in perftrace run."""
    from Utils.diagnostics import performance as perftrace
    if perftrace.is_enabled():
        print(message)


class RestoreIncompleteError(RuntimeError):
    """A deployment restore retained recovery state and must be retried.

    Deploy orchestration may tolerate an ordinary ``RuntimeError`` when there
    is nothing to restore yet (for example, the first deploy of an
    unconfigured game).  This exception marks the opposite case: managed
    files or irreplaceable backups still exist, so starting another deploy
    would risk overwriting the recovery journal.
    """


class RestoreUnavailableError(ExpectedProblem, RestoreIncompleteError):
    """A folder the restore needs was moved, replaced or disconnected."""


class DeploymentValidationError(ExpectedProblem, RuntimeError):
    """An expected problem with the selected deployment inputs."""


def _mkdir_leaves(dirs: "set[str]") -> None:
    """Create all directories in *dirs*, skipping any that are a prefix of
    another (mkdir -p on a deep leaf also creates every ancestor).

    Reduces os.makedirs() calls by dropping redundant parents before the
    stat-heavy exist_ok=True check runs on each one.
    """
    if not dirs:
        return
    # A dir is redundant if any of its ancestor-or-self chain members
    # (besides itself) is also in *dirs* as a deeper path - equivalently,
    # any ancestor of a deeper dir is redundant. Build the set of all
    # strict ancestors of every dir, then keep only dirs not in that set.
    redundant: set[str] = set()
    for d in dirs:
        # Walk up: every parent of d is an ancestor and thus not a leaf
        # (if that parent also appears in dirs).
        p = d.rsplit("/", 1)[0]
        while p and p != d:
            if p in dirs:
                redundant.add(p)
            nxt = p.rsplit("/", 1)[0]
            if nxt == p:
                break
            p = nxt
    for d in dirs:
        if d not in redundant:
            os.makedirs(d, exist_ok=True)


def _deploy_workers() -> int:
    """Thread-pool size for parallel file transfers. Override with
    MOD_MANAGER_DEPLOY_WORKERS for quick benchmarking."""
    try:
        n = int(os.environ.get("MOD_MANAGER_DEPLOY_WORKERS", "16"))
        return max(1, n)
    except ValueError:
        return 16


def _map_batched(fn, items: list, chunk: int = 2048) -> list:
    """Preserve input order, parallelizing metadata reads only when they stall."""
    if not items:
        return []
    if len(items) <= chunk:
        return [fn(x) for x in items]
    try:
        workers = max(0, int(os.environ.get("MOD_MANAGER_METADATA_WORKERS", "0")))
    except ValueError:
        workers = 0
    out: list = []
    if workers == 0:
        sample = min(256, chunk)
        started = _time.perf_counter()
        out = [fn(x) for x in items[:sample]]
        # Cached metadata is cheaper than Python thread handoffs. Retain
        # parallel reads for slow storage without repeating the sampled work.
        workers = (1 if _time.perf_counter() - started <= sample * 0.000020
                   else _deploy_workers())
    if workers == 1:
        out.extend(fn(x) for x in items[len(out):])
        return out
    slices = [items[i:i + chunk] for i in range(len(out), len(items), chunk)]

    def _run(sl: list) -> list:
        return [fn(x) for x in sl]

    with ThreadPoolExecutor(
            max_workers=min(workers, len(slices))) as pool:
        for part in pool.map(_run, slices):
            out.extend(part)
    return out


def _iter_map_batched(fn, items: list, chunk: int = 256, stop_on=None):
    """Yield a parallel map while creating one Future per *chunk*.

    This is the streaming counterpart to :func:`_map_batched`, intended for
    file transfers where callers need to process errors/progress as results
    arrive.  Keeping transfer chunks smaller than the cheap-syscall helper's
    default limits how much work can still be in flight after a fatal error,
    while avoiding one Future allocation per deployed file. If ``stop_on``
    returns True for a result, workers stop between items and that result is
    still yielded so the caller can raise or report it.
    """
    if not items:
        return
    workers = min(_deploy_workers(), len(items))
    # Keep at least one chunk per worker for small/medium deployments; cap
    # large chunks so fatal errors do not leave too much sequential work in
    # each already-running worker.
    chunk = min(chunk, max(1, (len(items) + workers - 1) // workers))
    slices = [items[i:i + chunk] for i in range(0, len(items), chunk)]
    stop_event = threading.Event() if stop_on is not None else None

    def _run(sl: list) -> list:
        results = []
        for item in sl:
            if stop_event is not None and stop_event.is_set():
                break
            result = fn(item)
            results.append(result)
            if stop_on is not None and stop_on(result):
                stop_event.set()
                break
        return results

    pool = ThreadPoolExecutor(
        max_workers=min(workers, len(slices))
    )
    try:
        for part in pool.map(_run, slices):
            yield from part
    finally:
        # A caller may abort while consuming a chunk (ENOSPC, cancellation,
        # etc.). The stop event halts active chunk loops between items; this
        # shutdown also drops chunk futures that have not started.
        pool.shutdown(wait=True, cancel_futures=True)


@_contextmanager
def _timer(label: str, *, work: str = "FS I/O"):
    """Print elapsed wall-clock time for a labelled block when enabled."""
    t0 = _time.perf_counter()
    yield
    dt = _time.perf_counter() - t0
    _timing_print(f"  [TIMER][{work}] {label}: {dt:.3f}s")


def load_per_mod_strip_prefixes(profile_dir: Path) -> dict[str, list[str]]:
    """Load per-mod strip prefixes from profile_state.json (falls back to legacy file)."""
    from Utils.profiles.state import read_mod_strip_prefixes
    return read_mod_strip_prefixes(profile_dir)


def load_separator_deploy_paths(profile_dir: Path) -> dict[str, dict]:
    """Load separator deploy paths from profile_state.json (falls back to legacy file)."""
    from Utils.profiles.state import read_separator_deploy_paths
    return read_separator_deploy_paths(profile_dir)


def expand_separator_deploy_paths(
    sep_paths: dict[str, dict],
    entries,
) -> dict[str, Path]:
    """Convert sep_paths → {mod_name: Path} using modlist order.

    Only mods whose separator has a non-empty path override are included.
    entries - list[ModEntry] from read_modlist()
    """
    result: dict[str, Path] = {}
    current_override: Path | None = None
    for entry in entries:
        if entry.is_separator:
            raw_path = sep_paths.get(entry.name, {}).get("path", "")
            current_override = Path(raw_path) if raw_path else None
        else:
            if current_override is not None:
                result[entry.name] = current_override
    return result


def expand_separator_raw_deploy(
    sep_paths: dict[str, dict],
    entries,
) -> set[str]:
    """Return the set of mod names whose separator has 'raw deploy' enabled.

    When raw deploy is on, deployment rules (routing, strip) are ignored and
    files are placed as-is relative to the custom deploy directory.
    entries - list[ModEntry] from read_modlist()
    """
    result: set[str] = set()
    current_raw = False
    for entry in entries:
        if entry.is_separator:
            info = sep_paths.get(entry.name, {})
            current_raw = bool(info.get("raw", False))
        else:
            if current_raw:
                result.add(entry.name)
    return result


def _catalog_custom_deploy_list(
    profile_dir: "Path",
    game,
    log_fn,
) -> list[tuple[str, str | None]]:
    """Recover custom destinations from the committed Filegraph generation."""
    if game is None:
        return []
    from Utils.filegraph.deploy import absolute_destination, deployed_entries_for
    from Utils.filegraph.service import source_path

    result: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    try:
        deployed = deployed_entries_for(game, profile_dir)
    except Exception as exc:
        log_fn(f"  WARN: could not read deployed catalog state: {exc}")
        return []
    for entry in deployed:
        if not entry.target.startswith("custom:"):
            continue
        destination = absolute_destination(game, entry)
        if destination is None:
            continue
        dst = str(destination)
        if dst in seen:
            continue
        seen.add(dst)
        src = source_path(game, entry.mod_name, entry.source_rel)
        result.append((dst, str(src) if src.is_file() else None))
    if result:
        log_fn(
            "  custom_deploy_log.txt missing - reconstructed "
            f"{len(result)} entry/entries from committed catalog state."
        )
    return result


def cleanup_custom_deploy_dirs(
    profile_dir: "Path | None",
    entries,
    log_fn=None,
    filemap_path: "Path | None" = None,
    game=None,
) -> int:
    """Remove files deployed to custom separator locations and restore originals.

    Reads custom_deploy_log.txt written by deploy_filemap() and deletes every
    file listed there, then restores any originals from custom_deploy_backup/.

    Returns the number of files removed.
    """
    from Utils.deployment.missing_installation import current_recovery

    missing_installation = current_recovery.get()
    _log = _safe_log(log_fn)

    if profile_dir is None:
        return 0

    # Locate log: search profile_dir and two levels up (profile root)
    log_path: Path | None = None
    for candidate_dir in (profile_dir, profile_dir.parent.parent):
        c = candidate_dir / "custom_deploy_log.txt"
        if c.is_file():
            log_path = c
            break

    # Each entry: (absolute_dst, optional_staging_src). The src is only
    # populated by the filemap-fallback path and used to confirm a regular
    # file genuinely came from our staging (same inode) before deleting it.
    file_list: list[tuple[str, str | None]]
    fallback_mode: bool
    if log_path is not None:
        fallback_mode = False
        file_list = [(p, None) for p in log_path.read_text(encoding="utf-8", errors="surrogateescape").splitlines() if p]
        backup_dir = log_path.parent / "custom_deploy_backup"
    else:
        # No log on disk (e.g. deploy happened with an older build, log got
        # cleared mid-restore, or the profile dir moved). Fall back to
        # reconstructing the deployed file list from the last committed
        # Filegraph generation.
        fallback_mode = True
        file_list = _catalog_custom_deploy_list(profile_dir, game, _log)
        backup_candidates = (
            profile_dir / "custom_deploy_backup",
            profile_dir.parent.parent / "custom_deploy_backup",
        )
        backup_dir = next(
            (candidate for candidate in backup_candidates
             if candidate.is_dir()),
            backup_candidates[0],
        )
        if not file_list and not backup_dir.is_dir():
            return 0

    removed = 0
    skipped_unknown = 0
    retry_entries: list[str] = []
    dirs_to_prune: set[Path] = set()
    # Seed stop_dirs with the user-configured custom deploy roots - those are
    # always-existing parents we must never remove. Subfolders we created
    # underneath them are fair game for empty-dir pruning so the destination
    # is left clean.
    stop_dirs: set[Path] = set()
    try:
        _sep_paths_for_stops = load_separator_deploy_paths(profile_dir)
        for _info in _sep_paths_for_stops.values():
            _p = _info.get("path", "") if isinstance(_info, dict) else ""
            if isinstance(_p, str) and _p:
                stop_dirs.add(Path(_p))
    except Exception:
        pass

    import stat as _stat
    for abs_str, src_str in file_list:
        # Entries are absolute filesystem paths by design - only reject ``..``
        # segments, not the leading ``/``.
        _norm = abs_str.replace("\\", "/")
        if ".." in _norm.split("/"):
            _log(f"  WARN: skipping suspicious path in custom_deploy_log: {abs_str!r}")
            if not fallback_mode:
                retry_entries.append(abs_str)
            continue
        target = Path(abs_str)
        if missing_installation is not None and missing_installation.contains(target):
            continue
        try:
            tgt_stat = os.lstat(abs_str)
        except FileNotFoundError:
            continue
        except OSError as exc:
            _log(f"  WARN: could not inspect custom-deployed {target}: {exc}")
            retry_entries.append(abs_str)
            continue
        is_symlink = _stat.S_ISLNK(tgt_stat.st_mode)
        is_regular = _stat.S_ISREG(tgt_stat.st_mode)
        if not (is_symlink or is_regular):
            if not fallback_mode:
                retry_entries.append(abs_str)
            continue

        if fallback_mode and is_regular:
            # In fallback mode we have no proof this regular file came from
            # our deploy. Only delete if it shares an inode with the staging
            # source (i.e. it's a hardlink we created). Otherwise leave it
            # alone - it may be a pre-existing vanilla file that the original
            # deploy failed to back up.
            same_inode = False
            if src_str:
                try:
                    src_stat = os.stat(src_str)
                    same_inode = (
                        src_stat.st_dev == tgt_stat.st_dev
                        and src_stat.st_ino == tgt_stat.st_ino
                    )
                except OSError:
                    pass
            if not same_inode:
                skipped_unknown += 1
                _log(f"  Skipped (no backup, not a known link) - {target}")
                continue

        try:
            target.unlink()
            removed += 1
            dirs_to_prune.add(target.parent)
        except OSError as exc:
            _log(f"  WARN: could not remove custom-deployed {target}: {exc}")
            retry_entries.append(abs_str)

    # Never restore (or discard) originals while any managed destination could
    # not be removed. Persist only those paths for a retry; already-cleared
    # entries are harmlessly absent until the next Restore completes.
    if retry_entries:
        _prune_empty_dirs(dirs_to_prune, stop_dirs)
        retry_log = log_path or (backup_dir.parent / "custom_deploy_log.txt")
        try:
            write_atomic_text(
                retry_log,
                "\n".join(retry_entries),
                errors="surrogateescape",
            )
        except OSError as exc:
            raise RestoreIncompleteError(
                "Could not preserve external deployment recovery state: "
                f"{exc}"
            ) from exc
        raise RestoreIncompleteError(
            "Some files at external deployment locations could not be "
            "removed; their backups and recovery journal were retained for "
            "another Restore attempt."
        )

    # Clear the destination journal before moving originals back. If the
    # process stops during backup restoration, a later call takes the
    # backup-only path and never mistakes an already-restored original for a
    # deployed mod file.
    if log_path is not None:
        try:
            log_path.unlink()
        except OSError as exc:
            raise RestoreIncompleteError(
                "Could not clear the external deployment journal before "
                f"restoring originals: {exc}"
            ) from exc

    # Restore any originals that were backed up before deployment.  Backups
    # under custom_deploy_backup/ mirror absolute filesystem paths, so we
    # rebuild the destination from the filesystem root.
    restored = _restore_backup_dir(
        backup_dir, Path("/"), _log,
        check_traversal=False, swallow_errors=True,
    )
    if backup_dir.is_dir():
        raise RestoreIncompleteError(
            "Some originals at external deployment locations could not be "
            "restored; their backups were retained for another Restore attempt."
        )

    _prune_empty_dirs(dirs_to_prune, stop_dirs)

    if removed:
        _log(f"  Removed {removed} file(s) from custom deployment location(s).")
    if restored:
        _log(f"  Restored {restored} original file(s) to custom deployment location(s).")
    if skipped_unknown:
        _log(
            f"  Skipped {skipped_unknown} pre-existing file(s) at custom deploy "
            f"location(s) - no backup found, left untouched to avoid data loss."
        )
    return removed


def restore_custom_deploy_backup_for_path(
    filemap_path: "Path | None",
    custom_path: Path,
    log_fn=None,
) -> int:
    """Restore backed-up originals whose location is under custom_path.

    Called when a separator with a custom deploy location is removed while the
    game is still deployed - the backup files for that location must be put back
    immediately rather than waiting for the next full restore.

    Also removes the corresponding entries from custom_deploy_log.txt so that
    the full cleanup later does not try to delete the restored originals.

    Returns the number of files restored.
    """
    _log = _safe_log(log_fn)

    if filemap_path is None:
        return 0

    profile_dir = filemap_path.parent
    backup_dir  = profile_dir / "custom_deploy_backup"
    log_path    = profile_dir / "custom_deploy_log.txt"

    if not backup_dir.is_dir():
        return 0

    # The backup mirrors absolute paths: backup_dir / <abs-path-minus-anchor>
    # Files whose original location is under custom_path will be under:
    #   backup_dir / custom_path.relative_to(custom_path.anchor)
    try:
        backup_subtree = backup_dir / custom_path.relative_to(custom_path.anchor)
    except ValueError:
        return 0

    if not backup_subtree.is_dir():
        return 0

    restored = 0
    for bak_src in backup_subtree.rglob("*"):
        if not bak_src.is_file():
            continue
        rel = bak_src.relative_to(backup_dir)
        if any(part.endswith(_MOVE_TMP_SUFFIX) for part in rel.parts):
            continue  # interrupted-move partial - cleaned with the subtree below
        orig = Path("/") / rel
        try:
            _move_crash_safe(bak_src, orig)
            restored += 1
            _log(f"  Restored {orig.name} from custom_deploy_backup/")
        except OSError as exc:
            _log(f"  WARN: could not restore {orig}: {exc}")

    # Clean up the now-empty backup subtree.
    shutil.rmtree(backup_subtree, ignore_errors=True)

    # Remove entries for this path from the deploy log so full cleanup won't
    # try to delete the now-restored originals.
    if log_path.is_file() and restored:
        try:
            lines = [l for l in log_path.read_text(encoding="utf-8", errors="surrogateescape").splitlines() if l]
            kept = [l for l in lines if not Path(l).is_relative_to(custom_path)]
            if len(kept) < len(lines):
                if kept:
                    log_path.write_text("\n".join(kept), encoding="utf-8", errors="surrogateescape")
                else:
                    log_path.unlink()
        except OSError:
            pass

    if restored:
        _log(f"  Restored {restored} original file(s) for removed separator.")
    return restored


def _prune_empty_dirs(dirs: "set[Path]", stop_dirs: "set[Path] | None" = None) -> None:
    """Remove empty directories bottom-up, stopping at (and never removing) stop_dirs."""
    _stop = stop_dirs or set()
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        current = d
        while current not in _stop:
            try:
                if current.is_dir() and not any(current.iterdir()):
                    current.rmdir()
                    current = current.parent
                else:
                    break
            except OSError:
                break


def _restore_backup_dir(
    backup_dir: Path,
    target_root: Path,
    log_fn=None,
    *,
    label: str | None = None,
    check_traversal: bool = True,
    swallow_errors: bool = False,
    resolve_dir_case: bool = False,
    overwrite_existing: bool = True,
) -> int:
    """Move every file under *backup_dir* back into *target_root* (preserving
    relative path), then remove *backup_dir* after complete success.

    Used by every restore path that has a sibling backup directory holding
    pre-deployment originals (Root_Backup/, custom_rules_backup/,
    custom_deploy_backup/, …).

    Parameters
    ----------
    backup_dir
        Directory whose tree mirrors *target_root* (or absolute paths, if
        target_root is ``Path("/")``).  No-op if missing or empty.
    target_root
        Where files are moved back to.  Pass ``Path("/")`` for the
        custom-deploy case where backups mirror absolute filesystem paths.
    label
        Tag used in log messages (defaults to ``backup_dir.name``).  Passed
        through unchanged so callers can keep their existing wording.
    check_traversal
        When True (the default), skip any backup whose reconstructed
        destination would escape *target_root*.  Set False for the
        absolute-path case (custom_deploy_backup), where ``target_root`` is
        the root of the filesystem and the check is meaningless.
    swallow_errors
        When True, catch ``OSError`` per file and log a warning rather than
        propagating. Failed entries and their backup tree remain for retry.
    resolve_dir_case
        Match existing destination directory names case-insensitively.  Root
        deployment uses this on case-sensitive filesystems because deploy
        merges into the game's existing directory casing.

    overwrite_existing - Replace occupied destinations. When false, an
        occupied destination supersedes its backup.

    Returns the number of files restored.
    """
    from Utils.deployment.missing_installation import current_recovery

    missing_installation = current_recovery.get()
    _log = _safe_log(log_fn)
    if not backup_dir.is_dir():
        return 0
    if missing_installation is not None and missing_installation.contains(target_root):
        missing_installation.archive(backup_dir)
        return 0

    tag = label if label is not None else f"{backup_dir.name}/"
    restored = 0
    restore_failed = False
    dir_cache: dict = {}
    _bak_files: list[Path] = []
    for _dp, _dns, _fns in os.walk(str(backup_dir)):
        # Interrupted cross-device moves leave *.mm_tmp partials - never
        # restore those; drop them so they don't survive into the next deploy.
        for _dn in [d for d in _dns if d.endswith(_MOVE_TMP_SUFFIX)]:
            _dns.remove(_dn)
            shutil.rmtree(os.path.join(_dp, _dn), ignore_errors=True)
        # os.walk classifies symlinks to directories as directories even when
        # followlinks=False.  They are backed-up path entries, not containers,
        # and must be moved back just like symlinks to files.
        for _dn in list(_dns):
            _candidate = Path(_dp) / _dn
            if _candidate.is_symlink():
                _dns.remove(_dn)
                _bak_files.append(_candidate)
        for _fn in _fns:
            if _fn.endswith(_MOVE_TMP_SUFFIX):
                _rm_any(os.path.join(_dp, _fn))
                continue
            _bak_files.append(Path(_dp) / _fn)
    for bak_src in _bak_files:
        rel = bak_src.relative_to(backup_dir)
        orig = (_resolve_root_path(target_root, rel, dir_cache)
                if resolve_dir_case else target_root / rel)
        if check_traversal and not _path_under_root(orig, target_root):
            _log(f"  SKIP: path traversal blocked - {rel}")
            restore_failed = True
            continue
        try:
            if missing_installation is not None and missing_installation.contains(orig):
                missing_installation.archive(bak_src)
                continue
            _move_crash_safe(bak_src, orig, overwrite_existing=overwrite_existing)
            restored += 1
            _log(f"  Restored {rel} from {tag}")
        except OSError as exc:
            if not overwrite_existing and exc.errno == errno.EEXIST:
                _log(f"  Kept {rel}; it supersedes the backup in {tag}")
                continue
            if not swallow_errors:
                raise
            _log(f"  WARN: could not restore {orig}: {exc}")
            restore_failed = True

    # Failed originals are the only recoverable copies. Never discard the
    # backup tree merely because this cleanup path was asked to continue after
    # an error; a later Restore can retry the entries which remain in it.
    if not restore_failed:
        shutil.rmtree(backup_dir, ignore_errors=True)
    return restored


class LinkMode(Enum):
    HARDLINK = auto()
    SYMLINK  = auto()
    COPY     = auto()


def expand_separator_merge_dirs(
    sep_paths: dict[str, dict],
    entries,
) -> set[str]:
    """Return the set of mod names whose separator has 'merge folders' enabled.

    When merge is on, the wholesale-folder-replace pass in deploy_filemap is
    skipped for that mod's top-level folders - files are still backed up and
    deployed individually, so file-level overwrites are still reversible.
    """
    result: set[str] = set()
    current_merge = False
    for entry in entries:
        if entry.is_separator:
            current_merge = bool(sep_paths.get(entry.name, {}).get("merge", False))
        else:
            if current_merge:
                result.add(entry.name)
    return result


def expand_separator_link_modes(
    sep_paths: dict[str, dict],
    entries,
) -> dict[str, LinkMode]:
    """Return {mod_name: LinkMode} for mods whose separator overrides the link mode.

    Mods whose separator has no `mode` key (or "default") are omitted, signalling
    "inherit the global deploy mode". Recognised values: "hardlink", "symlink";
    anything else inherits the global mode.
    """
    result: dict[str, LinkMode] = {}
    current_mode: LinkMode | None = None
    for entry in entries:
        if entry.is_separator:
            raw = sep_paths.get(entry.name, {}).get("mode", "")
            raw_l = (raw or "").strip().lower()
            if raw_l == "hardlink":
                current_mode = LinkMode.HARDLINK
            elif raw_l == "symlink":
                current_mode = LinkMode.SYMLINK
            else:
                current_mode = None
        else:
            if current_mode is not None:
                result[entry.name] = current_mode
    return result


@dataclass
class CustomRule:
    """A file-routing rule that sends matched files to a game-root-relative
    destination directory.

    Extensions, folders, and filenames match independently. A folder match
    includes its contents regardless of extension.

    dest       - path relative to the game install root (e.g. "pak_mods", "")
    extensions - lowercase file extensions to match (e.g. [".pak"]).
                 Empty list means no extension matches.
    folders    - path-segment names to match (e.g. ["natives"]).  Matching is
                 case-insensitive, but the casing spelled here is the canonical
                 one: a matched folder deploys under this spelling no matter
                 what casing the mod shipped, so ``~Mods`` and ``~mods`` can't
                 become two folders on a case-sensitive filesystem.
                 Empty list means no folder matches.
    loose_only - when True, the rule only matches files that are not inside
                 any folder (i.e. files at the mod root with no directory
                 components in their relative path).  Default False.
    companion_extensions - lowercase file extensions (e.g. [".ini"]) whose
                 owners ride along with a primary match.  When this rule
                 matches a file, any sibling in the same folder with the same
                 basename stem and one of these extensions is also routed to
                 the same destination.  Used for formats like RDR2's ASI
                 plugins where "Foo.asi" and "Foo.ini" must both live at the
                 game root even though the ``.ini`` extension is too generic
                 to route unconditionally.
    flatten    - drop parents above a matched folder, or use the bare filename
                 for extension/filename matches. Default False.
    flatten_contents - place matched files directly under ``dest``, removing
                 all folders. Include Siblings still takes precedence.
    include_siblings - when True, a single match drags the *containing
                 folder* of the matched file along with it: every sibling
                 file under that folder (from the same mod) is routed to
                 ``dest`` too, preserving its path relative to the
                 containing folder.  ``flatten`` is ignored for these
                 matches; the containing folder's name is kept under
                 ``dest`` so files stay grouped.  Useful for mods like
                 ``PD2-AdvancedCrosshairs/mod.txt`` where matching
                 ``mod.txt`` should also bring the whole mod folder along.
    to_prefix  - when True, ``dest`` is resolved relative to the game's
                 Proton/Wine prefix root (the ``pfx/`` directory) instead
                 of the game install root.  Use for files that belong
                 inside the virtual Windows filesystem (e.g.
                 ``drive_c/users/steamuser/AppData/...``).  Requires the
                 caller to pass ``prefix_root`` to ``deploy_custom_rules``;
                 rules with ``to_prefix=True`` are skipped when no prefix
                 is available.
    mirror_dests - additional destination dirs (resolved under the same
                 base as ``dest``) that every matched file is also placed
                 into.  Used for Steam/GOG dual My Games folders where the
                 same save must land in both variants.
    exclude_extensions - lowercase file extensions this rule must NOT claim,
                 even when the folder/filename criteria match.  Used by BG3's
                 ``mods`` folder rule so loose files under Mods/ route to the
                 game Data dir while ``Mods/Foo.pak`` stays with the normal
                 deploy into the Larian AppData Mods folder.
    rule_id    - stable handler identity; keep it when editing or reordering.

    Placement behaviour:
    - extension-only match: file placed as game_root/dest/<filename> (flat)
    - folder match (with or without extension): file placed as
      game_root/dest/<original rel_path> (full path preserved)
    - filename match: file placed flat as game_root/dest/<filename>
    - companion match: file placed using the same rule as its primary owner
    """
    dest: str
    extensions: list[str] = field(default_factory=list)
    folders: list[str] = field(default_factory=list)
    filenames: list[str] = field(default_factory=list)
    loose_only: bool = False
    companion_extensions: list[str] = field(default_factory=list)
    flatten: bool = False
    include_siblings: bool = False
    to_prefix: bool = False
    mirror_dests: list[str] = field(default_factory=list)
    exclude_extensions: list[str] = field(default_factory=list)
    rule_id: str = ""
    flatten_contents: bool = False


@dataclass
class RestoreWhitelistRule:
    """A rule that keeps matching runtime files in the game folder on restore.

    Matching is anchored at ``path`` (relative to the game root, "" = root),
    case-insensitive and not recursive.  ``folders`` match names directly at
    ``path`` and protect the whole subtree; ``filenames`` and ``extensions``
    match files directly at ``path`` only.  ``folders``/``filenames`` accept
    fnmatch globs (``ego_dlc*``, ``*.log``).  Only runtime-generated files are
    protected - deployed mod files are still removed by restore.
    """
    path: str = ""
    extensions: list[str] = field(default_factory=list)
    folders: list[str] = field(default_factory=list)
    filenames: list[str] = field(default_factory=list)


# Default case-insensitive filename/folder globs that are never treated as
# runtime output by a physical restore. User settings can replace either list.
GLOBAL_RESTORE_IGNORE_FILES: tuple[str, ...] = (
    "vkd3d-proton.cache.write",
)
GLOBAL_RESTORE_IGNORE_FOLDERS: tuple[str, ...] = ()


def build_restore_whitelist_matcher(rules, rel_prefix: str = ""):
    """Compile restore-whitelist rules into a ``match(rel_lower) -> bool``.

    rel_lower is a lowercased, "/"-separated path relative to the walk root.
    Returns None when no rule is effective, so callers keep a no-op fast path.

    rel_prefix (e.g. "data/") re-bases rules for a walk root that is a
    subdirectory of the game root: rules anchored under it have the prefix
    stripped; rules anchored elsewhere are dropped (the game-root sweep's own
    matcher covers them).  A glob folder rule matching the deploy subfolder
    name itself is not re-based into the subtree (rare; use a literal instead).
    """
    def _norm(p: str) -> str:
        return p.replace("\\", "/").strip("/ ").lower()

    def _is_glob(s: str) -> bool:
        return any(c in s for c in "*?[")

    rel_prefix = _norm(rel_prefix)
    if rel_prefix:
        rel_prefix += "/"

    dir_prefixes: list[str] = []
    exact_files: set[str] = set()
    exts_by_dir: dict[str, tuple[str, ...]] = {}
    # Glob variants keyed by the walk-root-relative anchor dir they apply to.
    folder_globs_by_dir: dict[str, list[str]] = {}
    file_globs_by_dir: dict[str, list[str]] = {}
    for rule in rules or []:
        anchor = _norm(getattr(rule, "path", ""))
        base = anchor + "/" if anchor else ""
        for folder in getattr(rule, "folders", None) or []:
            folder = _norm(folder)
            if not folder:
                continue
            if _is_glob(folder):
                if not rel_prefix or (base or "/").startswith(rel_prefix):
                    key = anchor[len(rel_prefix):] if rel_prefix else anchor
                    folder_globs_by_dir.setdefault(key, []).append(folder)
                continue
            full = base + folder + "/"
            if full.startswith(rel_prefix):
                dir_prefixes.append(full[len(rel_prefix):])
            elif rel_prefix.startswith(full):
                # Protected folder contains the walk root - protect everything.
                dir_prefixes.append("")
        for fname in getattr(rule, "filenames", None) or []:
            fname = fname.strip().lower()
            if not fname:
                continue
            if _is_glob(fname):
                if not rel_prefix or (base or "/").startswith(rel_prefix):
                    key = anchor[len(rel_prefix):] if rel_prefix else anchor
                    file_globs_by_dir.setdefault(key, []).append(fname)
                continue
            full = base + fname
            if full.startswith(rel_prefix):
                exact_files.add(full[len(rel_prefix):])
        exts = tuple(
            e if e.startswith(".") else "." + e
            for e in (x.strip().lower() for x in getattr(rule, "extensions", None) or [])
            if e
        )
        if exts and (not rel_prefix or (anchor + "/").startswith(rel_prefix)):
            key = anchor[len(rel_prefix):]
            exts_by_dir[key] = exts_by_dir.get(key, ()) + exts

    if not (dir_prefixes or exact_files or exts_by_dir
            or folder_globs_by_dir or file_globs_by_dir):
        return None

    dir_prefixes_t = tuple(dir_prefixes)
    exact_files_f = frozenset(exact_files)
    _fnmatchcase = _fnmatch.fnmatchcase

    def _split_at(rel_lower: str, anchor: str):
        """(first-segment, has-more) of rel_lower below anchor, or None."""
        if anchor:
            if not rel_lower.startswith(anchor + "/"):
                return None
            rest = rel_lower[len(anchor) + 1:]
        else:
            rest = rel_lower
        slash = rest.find("/")
        if slash == -1:
            return rest, False
        return rest[:slash], True

    def _match(rel_lower: str) -> bool:
        if rel_lower in exact_files_f:
            return True
        for p in dir_prefixes_t:
            if rel_lower.startswith(p):
                return True
        if exts_by_dir:
            slash = rel_lower.rfind("/")
            parent = rel_lower[:slash] if slash != -1 else ""
            exts = exts_by_dir.get(parent)
            if exts and rel_lower.endswith(exts):
                return True
        for anchor, pats in folder_globs_by_dir.items():
            seg = _split_at(rel_lower, anchor)
            if seg is not None and any(_fnmatchcase(seg[0], p) for p in pats):
                return True
        for anchor, pats in file_globs_by_dir.items():
            seg = _split_at(rel_lower, anchor)
            if seg is not None and not seg[1] and any(_fnmatchcase(seg[0], p) for p in pats):
                return True
        return False

    return _match


def build_global_restore_ignore_matcher():
    """Build a matcher from the current app-wide restore settings."""
    try:
        from Utils.ui.config import load_global_restore_whitelist
        files, folders = load_global_restore_whitelist()
    except Exception:
        files = GLOBAL_RESTORE_IGNORE_FILES
        folders = GLOBAL_RESTORE_IGNORE_FOLDERS

    file_patterns = tuple(pattern.casefold() for pattern in files if pattern)
    folder_patterns = tuple(pattern.casefold() for pattern in folders if pattern)
    if not file_patterns and not folder_patterns:
        return None

    def _match(rel_path: str, *, is_dir: bool = False) -> bool:
        parts = tuple(
            part.casefold()
            for part in rel_path.replace("\\", "/").strip("/ ").split("/")
            if part
        )
        if not parts:
            return False
        if (not is_dir and any(
                _fnmatch.fnmatchcase(parts[-1], pattern)
                for pattern in file_patterns)):
            return True
        folder_parts = parts if is_dir else parts[:-1]
        return any(
            _fnmatch.fnmatchcase(folder, pattern)
            for folder in folder_parts
            for pattern in folder_patterns
        )

    return _match


def is_global_restore_ignored(rel_path: str, *, is_dir: bool = False) -> bool:
    """Return whether a relative path matches the app-wide restore filter."""
    matcher = build_global_restore_ignore_matcher()
    return bool(matcher is not None and matcher(rel_path, is_dir=is_dir))


def _default_core(deploy_dir: Path) -> Path:
    """Return the default backup directory for deploy_dir."""
    return deploy_dir.parent / f"{deploy_dir.name}_Core"


# Errnos that mean "hardlink can't work here" rather than a real failure:
#   EXDEV  - src and dst on different filesystems (SD card, external drive)
#   EPERM  - filesystem doesn't support hardlinks (exFAT, some FUSE mounts)
#   ENOTSUP/EOPNOTSUPP - explicit "operation not supported" from the FS
#   EMLINK - link count exceeded (rare, but unrecoverable for hardlink)
# On any of these we fall back to symlink, then copy.
_HARDLINK_FALLBACK_ERRNOS = frozenset(
    e for e in (
        getattr(errno, "EXDEV", None),
        getattr(errno, "EPERM", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "EMLINK", None),
    ) if e is not None
)

# Errnos that mean "symlink can't work here" rather than a real failure:
#   EPERM  - filesystem doesn't support symlinks (exFAT, FAT32, most CIFS)
#   ENOSYS/ENOTSUP/EOPNOTSUPP - explicit "operation not supported" from the FS
# On any of these we fall back to copy. EEXIST and friends still raise.
_SYMLINK_FALLBACK_ERRNOS = frozenset(
    e for e in (
        getattr(errno, "EPERM", None),
        getattr(errno, "ENOSYS", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    ) if e is not None
)

_hardlink_fallback_notified = False
_symlink_fallback_notified = False
_fallback_lock = threading.Lock()
_fallback_counts: dict[tuple[str, int | None], int] = {}


def _record_link_fallback(kind: str, exc: OSError) -> None:
    key = (kind, getattr(exc, "errno", None))
    with _fallback_lock:
        _fallback_counts[key] = _fallback_counts.get(key, 0) + 1


def _fallback_snapshot() -> dict[tuple[str, int | None], int]:
    with _fallback_lock:
        return dict(_fallback_counts)


def _report_fallbacks(log_fn, before: dict[tuple[str, int | None], int]) -> None:
    with _fallback_lock:
        after = dict(_fallback_counts)
    parts = []
    for (kind, number), total in sorted(
            after.items(), key=lambda item: (item[0][0], item[0][1] or -1)):
        count = total - before.get((kind, number), 0)
        if count <= 0:
            continue
        name = errno.errorcode.get(number, f"errno {number}") if number else "unknown errno"
        parts.append(f"{count} {kind} ({name})")
    if parts:
        log_fn("  Link fallbacks: " + ", ".join(parts) + ".")


def _notify_symlink_fallback(exc: OSError) -> None:
    """Emit a one-time stderr note when symlink → copy fallback kicks in."""
    global _symlink_fallback_notified
    _record_link_fallback("symlink→copy", exc)
    if _symlink_fallback_notified:
        return
    _symlink_fallback_notified = True
    import sys
    sys.stderr.write(
        f"[deploy] symlink failed on this path "
        f"({errno.errorcode.get(exc.errno, exc.errno)}: {exc.strerror or exc}); "
        f"falling back to copy. This usually means the game lives on a "
        f"filesystem without symlink support (exFAT/FAT32/SMB).\n"
    )


def _notify_hardlink_fallback(exc: OSError) -> None:
    """Emit a one-time stderr note when hardlink → symlink fallback kicks in.

    Printed to stderr (not the app log) so it's visible when debugging but
    doesn't spam the UI log per-file. Further fallbacks in the same session
    are silent.
    """
    global _hardlink_fallback_notified
    _record_link_fallback("hardlink→symlink/copy", exc)
    if _hardlink_fallback_notified:
        return
    _hardlink_fallback_notified = True
    import sys
    sys.stderr.write(
        f"[deploy] hardlink failed on this path "
        f"({errno.errorcode.get(exc.errno, exc.errno)}: {exc.strerror or exc}); "
        f"falling back to symlink/copy. This usually means the game and mod "
        f"staging live on different filesystems.\n"
    )


def _transfer(src: Path, dst: Path, mode: LinkMode) -> None:
    """Transfer a single file from src to dst using the requested mode.

    If HARDLINK fails because src and dst are on different filesystems (or
    the filesystem doesn't support hardlinks), automatically fall back to
    symlink, then to copy. This lets users keep mods on one drive and the
    game on another without silently losing files.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    if mode is LinkMode.HARDLINK:
        try:
            _tracked_link(src, dst)
            return
        except OSError as exc:
            if exc.errno not in _HARDLINK_FALLBACK_ERRNOS:
                raise
            _notify_hardlink_fallback(exc)
        # Cross-FS or unsupported - try symlink, then copy.
        try:
            os.symlink(src, dst)
            return
        except OSError as exc:
            _notify_symlink_fallback(exc)
            shutil.copy2(src, dst)
            return
    if mode is LinkMode.SYMLINK:
        try:
            os.symlink(src, dst)
            return
        except OSError as exc:
            if exc.errno not in _SYMLINK_FALLBACK_ERRNOS:
                raise
            _notify_symlink_fallback(exc)
        shutil.copy2(src, dst)
    else:
        shutil.copy2(src, dst)


# Suffix for in-flight cross-device move targets. A crash mid-copy leaves
# only a *.mm_tmp leftover, never a partial file/folder at the real path -
# restore walkers skip and clean these.
_MOVE_TMP_SUFFIX = ".mm_tmp"

# Sibling-name infix for restore's deferred delete (see deploy_standard):
# "Data" is renamed to "Data.mm_trash-<time_ns>" and deleted in a background
# thread.  Every game-root walker must skip these dirs - they can hold
# thousands of files mid-delete, which would poison the deploy snapshot or
# trip _move_runtime_files' low-overlap safety net.
_TRASH_INFIX = ".mm_trash-"


def _move_crash_safe(
    src: "Path | str", dst: "Path | str", *, overwrite_existing: bool = True,
) -> None:
    """Move a file or directory, surviving interruption across devices.

    Same-device moves are a single atomic rename. Cross-device (EXDEV), the
    data is copied to a sibling ``<name>.mm_tmp`` first, renamed into place,
    and only then is the source deleted - shutil.move's copy-then-delete can
    leave a partial copy at the destination that a later restore would trust.
    """
    src_str, dst_str = str(src), str(dst)
    os.makedirs(os.path.dirname(dst_str), exist_ok=True)
    rename = os.replace if overwrite_existing else rename_new
    try:
        rename(src_str, dst_str)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    if not overwrite_existing and os.path.lexists(dst_str):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst_str)
    tmp = dst_str + _MOVE_TMP_SUFFIX
    _rm_any(tmp)
    src_st = os.lstat(src_str)
    import stat as _stat_m
    is_dir = _stat_m.S_ISDIR(src_st.st_mode)
    if is_dir:
        shutil.copytree(src_str, tmp, symlinks=True)
    else:
        shutil.copy2(src_str, tmp, follow_symlinks=False)
    try:
        rename(tmp, dst_str)
    except FileExistsError:
        _rm_any(tmp)
        raise
    if is_dir:
        shutil.rmtree(src_str)
    else:
        with _suppress(FileNotFoundError):
            os.unlink(src_str)


def _move_unless_vanished(src: str, dst: str) -> bool:
    """Move a file; False if another program already removed or renamed it."""
    try:
        _move_crash_safe(src, dst)
    except FileNotFoundError:
        if os.path.lexists(src):
            raise
        return False
    return True


def _rm_any(path: str) -> None:
    """Remove a leftover file, symlink, or directory tree; missing is fine."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    import stat as _stat_m
    if _stat_m.S_ISDIR(st.st_mode):
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            os.unlink(path)
        except OSError:
            pass


def _clear_dir(directory: Path) -> int:
    """Delete all files inside directory and remove empty subdirectories.
    Returns the number of files deleted.  The directory itself is kept.
    """
    if not directory.is_dir():
        return 0
    # Single bottom-up walk: unlink files (counting as we go) and rmdir the
    # emptied subdirs - os.walk classifies entries via readdir d_type, so
    # there is no stat per entry, and no second walk just to get the count.
    count = 0
    for dp, dns, fns in os.walk(str(directory), topdown=False):
        for fn in fns:
            os.unlink(os.path.join(dp, fn))
            count += 1
        for dn in dns:
            sub = os.path.join(dp, dn)
            try:
                os.rmdir(sub)
            except NotADirectoryError:
                # Symlink to a dir - walk lists it in dns but never descends.
                os.unlink(sub)
    return count


_OVERWRITE_NAME = "[Overwrite]"

# Deploy-scoped per-mod RAW excluded keys, set by run_deploy_pipeline around
# the handler's deploy: when two staged files collapse onto one filemap key,
# source resolution must pick the variant the user did NOT disable. Deploys are
# serialized by the app's deploy mutex, so a module global is safe; callers
# outside the pipeline see {} and behave exactly as before.
_DEPLOY_EXCLUDED_RAW: dict[str, set[str]] = {}


def set_deploy_excluded_raw(value: "dict[str, set[str]] | None") -> None:
    """Install (or clear, with None) the deploy-scoped raw exclusions."""
    global _DEPLOY_EXCLUDED_RAW
    _DEPLOY_EXCLUDED_RAW = value or {}


def _build_mod_index_deploy(mod_root: "Path", mod_name: str):
    """_build_mod_index minus the deploy-scoped excluded keys - deploy_filemap
    reads these maps directly, so a miss must fall through to _resolve_source."""
    built = _build_mod_index(mod_root)
    exc = _DEPLOY_EXCLUDED_RAW.get(mod_name)
    if exc:
        for k in exc:
            built.pop(k, None)
    return built


def _resolve_source(
    mod_name: str,
    rel_str: str,
    rel_lower: str,
    overwrite_dir: Path,
    staging_root: Path,
    overwrite_str: str,
    staging_str: str,
    sorted_strip: list[str],
    per_mod_strip: dict[str, list[str]],
    nocase_cache: dict,
    mod_index_cache: "dict[Path, dict[str, Path]] | None" = None,
) -> str | None:
    """Resolve the on-disk source path for a filemap entry.

    Returns the source path as a string, or None if not found.
    Tries (in order): direct stat, mod-index O(1) lookup, case-insensitive
    walk, strip-prefix combinations, per-mod strip prefixes. Candidates in
    _DEPLOY_EXCLUDED_RAW are skipped so a surviving variant can be found.
    """
    _isfile = os.path.isfile
    exc = _DEPLOY_EXCLUDED_RAW.get(mod_name)

    # Fast path: direct string join + stat
    if mod_name == _OVERWRITE_NAME:
        candidate = overwrite_str + "/" + rel_str
    else:
        candidate = staging_str + "/" + mod_name + "/" + rel_str
    if (exc is None or rel_lower not in exc) and _isfile(candidate):
        return candidate

    # Slow path
    mod_root = overwrite_dir if mod_name == _OVERWRITE_NAME else staging_root / mod_name
    _mr_plen = len(str(mod_root)) + 1
    src: Path | None = None

    def _keep(p) -> bool:
        """False when the deploy-scoped exclusions cover this resolved path."""
        if exc is None:
            return True
        return str(p)[_mr_plen:].replace("\\", "/").lower() not in exc

    if mod_index_cache is not None:
        if mod_root not in mod_index_cache:
            mod_index_cache[mod_root] = _build_mod_index_deploy(mod_root, mod_name)
        src = mod_index_cache[mod_root].get(rel_lower)
        if src is not None and not _keep(src):
            src = None

    if src is None and (exc is None or rel_lower not in exc):
        src = _resolve_nocase(mod_root, rel_str, cache=nocase_cache)

    if src is None and sorted_strip:
        for p1 in sorted_strip:
            src = _resolve_nocase(mod_root, p1 + "/" + rel_str, cache=nocase_cache)
            if src is not None and not _keep(src):
                src = None
            if src is not None:
                break
            for p2 in sorted_strip:
                src = _resolve_nocase(mod_root, p1 + "/" + p2 + "/" + rel_str, cache=nocase_cache)
                if src is not None and not _keep(src):
                    src = None
                if src is not None:
                    break
            if src is not None:
                break

    if src is None and mod_name != _OVERWRITE_NAME:
        mod_strip = per_mod_strip.get(mod_name)
        if mod_strip:
            path_prefixes = [p for p in mod_strip if "/" in p]
            for p in path_prefixes:
                src = _resolve_nocase(mod_root, p + "/" + rel_str, cache=nocase_cache)
                if src is not None and not _keep(src):
                    src = None
                if src is not None:
                    break
            if src is None:
                segment_list = [p for p in mod_strip if "/" not in p]
                prefix_path = ""
                for seg in segment_list:
                    prefix_path = prefix_path + seg + "/" if prefix_path else seg + "/"
                    src = _resolve_nocase(mod_root, prefix_path + rel_str, cache=nocase_cache)
                    if src is not None and not _keep(src):
                        src = None
                    if src is not None:
                        break

    return str(src) if src is not None else None


def _do_link(src: str, dst: str, mode: LinkMode) -> OSError | None:
    """Transfer a single file. Returns None on success, or the OSError.

    HARDLINK auto-falls-back to symlink then copy when the filesystem
    refuses the hardlink (EXDEV for cross-device, EPERM/ENOTSUP for FS
    types like exFAT that don't support hardlinks). Without this, users
    whose game is on a different drive from their mod staging would see
    per-file WARN lines and silently broken deployments.
    """
    return _do_link_ex(src, dst, mode)[1]


def _do_link_ex(src: str, dst: str, mode: LinkMode, *,
                allow_symlink: bool = True) -> tuple["LinkMode | None", OSError | None]:
    """Like _do_link but also reports the mode that actually succeeded.

    Returns (effective_mode, None) on success - effective_mode reflects the
    real transfer used after any hardlink → symlink → copy fallback, so the
    caller can report a per-mode breakdown. Returns (None, OSError) on failure.
    With allow_symlink=False, dereference sources and fall back directly to copy.
    """
    try:
        if not allow_symlink:
            src = os.path.realpath(src)
            if mode is LinkMode.SYMLINK:
                mode = LinkMode.COPY
        if mode is LinkMode.HARDLINK:
            try:
                _tracked_link(src, dst)
                return LinkMode.HARDLINK, None
            except OSError as exc:
                if exc.errno not in _HARDLINK_FALLBACK_ERRNOS:
                    return None, exc
                if not allow_symlink:
                    _record_link_fallback("hardlink→copy", exc)
                    shutil.copy2(src, dst)
                    return LinkMode.COPY, None
                _notify_hardlink_fallback(exc)
            try:
                os.symlink(src, dst)
                return LinkMode.SYMLINK, None
            except OSError as exc:
                _notify_symlink_fallback(exc)
                shutil.copy2(src, dst)
                return LinkMode.COPY, None
        if mode is LinkMode.SYMLINK:
            try:
                os.symlink(src, dst)
                return LinkMode.SYMLINK, None
            except OSError as exc:
                if exc.errno not in _SYMLINK_FALLBACK_ERRNOS:
                    return None, exc
                _notify_symlink_fallback(exc)
            shutil.copy2(src, dst)
            return LinkMode.COPY, None
        shutil.copy2(src, dst)
        return mode, None
    except OSError as e:
        return None, e


def _restore_from_log(
    log_path: Path,
    target_root: Path,
    backup_dir: "Path | None",
    log_fn,
    *,
    prune_dirs: bool = True,
) -> int:
    """Shared restore logic: read log, delete placed files, restore backups.

    log_path    - file listing relative paths (one per line) that were deployed
    target_root - directory the files were deployed into
    backup_dir  - directory holding backed-up originals (or None)
    prune_dirs  - if True, remove empty directories left behind

    Returns the number of files removed from target_root.
    """
    _log = _safe_log(log_fn)

    if not log_path.is_file():
        return 0

    placed = [p for p in log_path.read_text(encoding="utf-8", errors="surrogateescape").splitlines() if p]
    removed = 0

    # Pre-filter for path traversal (cheap, serial) so the worker pool only
    # does syscalls.  lstat + S_ISLNK/S_ISREG check + unlink in one worker call
    # keeps each task to two syscalls; previously is_file()+is_symlink()+unlink
    # was three.
    import stat as _stat
    _target_str = str(target_root)
    safe_targets: list[str] = []
    for rel_str in placed:
        dst = target_root / rel_str
        if not _path_under_root(dst, target_root):
            _log(f"  SKIP: path traversal blocked - {rel_str}")
            continue
        safe_targets.append(_target_str + "/" + rel_str)

    def _unlink_one(p: str) -> int:
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            return 0
        if _stat.S_ISLNK(st.st_mode) or _stat.S_ISREG(st.st_mode):
            try:
                os.unlink(p)
                return 1
            except FileNotFoundError:
                return 0
        return 0

    if safe_targets:
        with ThreadPoolExecutor(max_workers=_deploy_workers()) as pool:
            for n in pool.map(_unlink_one, safe_targets):
                removed += n

    # Restore backed-up originals.
    if backup_dir is not None:
        _restore_backup_dir(backup_dir, target_root, _log)

    log_path.unlink()

    # Prune empty directories left behind.
    if prune_dirs:
        dirs_to_check: set[Path] = set()
        for rel_str in placed:
            p = (target_root / rel_str).parent
            while p != target_root and p != target_root.parent:
                dirs_to_check.add(p)
                p = p.parent
        for d in sorted(dirs_to_check, key=lambda x: len(x.parts), reverse=True):
            try:
                d.rmdir()
            except OSError:
                pass

    return removed


def _wrapper_chains(
    mod_root_str: str,
    strip_set: "set[str]",
    max_depth: int = 3,
) -> "list[tuple[str, set[str]]]":
    """Discover wrapper-folder chains that filemap's scan would have stripped.

    Returns [(chain_rel, names_lower), ...] where the first entry is always
    ("", <entry names at mod root>) and each further entry is a wrapper chain
    like "Data" or "Data/oblivion" (actual on-disk casing) with the lowercase
    entry names directly inside it.  A couple of scandir calls per mod - no
    tree walk.
    """
    out: list[tuple[str, set[str]]] = []
    stack: list[tuple[str, str, int]] = [(mod_root_str, "", 0)]
    while stack:
        dir_str, chain, depth = stack.pop()
        names: set[str] = set()
        try:
            with os.scandir(dir_str) as it:
                for e in it:
                    nl = e.name.lower()
                    names.add(nl)
                    if depth < max_depth and nl in strip_set:
                        try:
                            if e.is_dir(follow_symlinks=False):
                                stack.append((
                                    e.path,
                                    (chain + "/" + e.name) if chain else e.name,
                                    depth + 1,
                                ))
                        except OSError:
                            pass
        except OSError:
            pass
        out.append((chain, names))
    return out


def _pick_case_variant(variants: "list[str]", requested: str, parent_str: str,
                       next_lower: "str | None", listing_fn) -> str:
    """Choose among same-named-but-differently-cased sibling directories.

    Only reached when the destination tree already holds case-variant
    duplicates (e.g. a stray ``archive/PC`` next to the game's vanilla
    ``archive/pc``).  Preference order:

    1. Exact match with the *requested* (filemap) casing.  Games that pin
       their engine skeleton via ``filemap_casing_pins`` (e.g. Cyberpunk's
       lowercase ``archive/pc/mod``) get a deterministic vanilla pick here
       regardless of what else is on disk.
    2. The variant that already contains the next path segment - merge into
       the chain that exists.
    3. The most-lowercase name (vanilla game trees on Linux ship lowercase),
       then lexicographic.

    scandir order must never decide: it differs between filesystems, and once
    a wrong-case dir existed it could capture every future deploy.
    """
    if requested in variants:
        return requested
    if next_lower is not None:
        with_next = [v for v in variants
                     if next_lower in listing_fn(parent_str + "/" + v)]
        if with_next:
            variants = with_next
    return min(variants, key=lambda v: (sum(c.isupper() for c in v), v))


def _dir_case_listing(dir_str: str,
                      cache: "dict[str, dict[str, str | list[str]]]",
                      ) -> "dict[str, str | list[str]]":
    """Map lower_name → actual dir name(s) for *dir_str*, cached.

    Values are a plain str normally; a list when case-variant duplicate dirs
    exist (resolved via _pick_case_variant at lookup time).  Symlinked dirs
    are included - a game folder reached through a symlink must still
    case-match, else deploy creates a parallel wrong-case tree beside it.
    """
    listing = cache.get(dir_str)
    if listing is None:
        listing = {}
        if os.path.isdir(dir_str):
            try:
                with os.scandir(dir_str) as it:
                    for e in it:
                        if e.is_dir():
                            nl = e.name.lower()
                            prev = listing.get(nl)
                            if prev is None:
                                listing[nl] = e.name
                            elif type(prev) is str:
                                if prev != e.name:
                                    listing[nl] = [prev, e.name]
                            elif e.name not in prev:
                                prev.append(e.name)
            except OSError:
                pass
        cache[dir_str] = listing
    return listing


def _log_case_collisions(dir_listing_cache: dict, log_fn) -> None:
    """Warn about case-variant duplicate directories seen during destination
    resolution (e.g. a stray ``archive/PC`` beside the game's ``archive/pc``,
    typically left by a manual mod install).  Deploy picks one chain
    deterministically, but files someone placed in the losing variant are
    invisible to the game - worth surfacing so users can merge/remove them.
    """
    for parent, listing in dir_listing_cache.items():
        for variants in listing.values():
            if type(variants) is not str:
                log_fn(
                    f"  WARN: duplicate folders differing only by case in "
                    f"{parent}: " + ", ".join(sorted(variants)) +
                    " - deploying into one of them; files in the other are "
                    "ignored by the game and may need manual clean-up."
                )


def _resolve_root_path(base: Path, rel: Path,
                       dir_cache: "dict | None" = None,
                       core_base: "Path | None" = None) -> Path:
    """Resolve *rel* under *base*, matching existing directory names
    case-insensitively so that mod folders (e.g. ``R6/``) merge into whatever
    casing the game already has on disk (e.g. ``r6/``).  Segments that don't
    yet exist use the casing from the filemap.

    Only directory segments are normalised; the final filename is kept as-is.
    dir_cache maps parent path str → {lower_name: actual_name(s)} to avoid
    repeated scandir calls across many files with the same directory
    structure (shared shape with _resolve_root_path_str).

    core_base - optional sibling backup dir (e.g. Data_Core/) consulted when
    a segment isn't found in *base*.  This preserves vanilla folder casing
    (e.g. ``Scripts/``) even when *base* is empty at deploy time.
    """
    if dir_cache is None:
        dir_cache = {}
    resolved = _resolve_root_path_str(
        str(base), "/".join(rel.parts), dir_cache,
        core_base_str=str(core_base) if core_base is not None else None,
    )
    return Path(resolved)


def _resolve_root_path_str(base_str: str, rel_str: str,
                           dir_listing_cache: "dict[str, dict[str, str]]",
                           core_base_str: "str | None" = None,
                           resolved_dir_cache: "dict[str, str] | None" = None) -> str:
    """Fast string-based variant of _resolve_root_path for bulk deploy.

    Instead of creating Path objects per call, works entirely with strings
    and caches the fully-resolved directory path so files sharing the same
    parent directory skip all resolution after the first.

    dir_listing_cache - maps dir_path_str → {lower_name: actual_name(s)}
    (see _dir_case_listing; a list value marks case-variant duplicate dirs)
    resolved_dir_cache - maps (base_str + "\\0" + dir_parts_lower) → resolved_dir_str.
    The base is part of the key so one cache can safely serve resolutions
    under several roots (deploy dir, per-separator custom dirs, game root).
    """
    # Split rel_str into directory part and filename
    slash_pos = rel_str.rfind("/")
    if slash_pos < 0:
        # No directory component - file directly under base
        return base_str + "/" + rel_str

    dir_part = rel_str[:slash_pos]
    filename = rel_str[slash_pos + 1:]
    dir_lower = dir_part.lower()

    # Check resolved dir cache first - covers the common case where many
    # files share the same directory.
    cache_key = base_str + "\x00" + dir_lower
    if resolved_dir_cache is not None:
        cached = resolved_dir_cache.get(cache_key)
        if cached is not None:
            return cached + "/" + filename

    # Walk each directory segment, resolving case
    parts = dir_part.split("/")
    current = base_str
    core_current = core_base_str

    for i, part in enumerate(parts):
        part_lower = part.lower()

        matched_parent = current
        matched = _dir_case_listing(current, dir_listing_cache).get(part_lower)
        if matched is None and core_current is not None:
            matched = _dir_case_listing(
                core_current, dir_listing_cache).get(part_lower)
            matched_parent = core_current
        if matched is not None and type(matched) is not str:
            # Case-variant duplicate dirs on disk - deterministic pick,
            # preferring the chain the next segment already lives in.
            nxt = parts[i + 1].lower() if i + 1 < len(parts) else None
            matched = _pick_case_variant(
                matched, part, matched_parent, nxt,
                lambda d: _dir_case_listing(d, dir_listing_cache))

        chosen = matched if matched is not None else part
        current = current + "/" + chosen
        core_current = (core_current + "/" + chosen) if core_current is not None else None

    if resolved_dir_cache is not None:
        resolved_dir_cache[cache_key] = current

    return current + "/" + filename


# ---------------------------------------------------------------------------
# Snapshot helpers (shared by root and game-root modes)
# ---------------------------------------------------------------------------

# Snapshot of the game root written at deploy time; consumed by restore to
# identify runtime-generated files (files that appeared after deploy).
_FILEMAP_SNAPSHOT_NAME = "deploy_snapshot.txt"

# run_deploy_pipeline coalesces snapshot requests from handlers and low-level
# game-root deploy helpers into one final walk after Root_Folder files land.
# Deploys are serialized by the application. Requests live here only during
# game.deploy(); _end_deferred_deploy_snapshots transfers ownership to the
# pipeline and clears this process-local state immediately.
_DEPLOY_SNAPSHOT_DEFERRED = False
_DEPLOY_SNAPSHOT_PENDING: dict[str, tuple] = {}


def _begin_deferred_deploy_snapshots() -> None:
    """Defer direct :func:`_write_deploy_snapshot` calls for one deploy."""
    global _DEPLOY_SNAPSHOT_DEFERRED, _DEPLOY_SNAPSHOT_PENDING
    _DEPLOY_SNAPSHOT_DEFERRED = True
    _DEPLOY_SNAPSHOT_PENDING = {}


def _end_deferred_deploy_snapshots() -> list[tuple]:
    """End deferral and transfer pending direct requests to the caller.

    Module state is cleared before returning, so a failed deploy cannot retain
    paths or logging callbacks for a later deploy to accidentally reuse.
    """
    global _DEPLOY_SNAPSHOT_DEFERRED, _DEPLOY_SNAPSHOT_PENDING
    pending = list(_DEPLOY_SNAPSHOT_PENDING.values())
    _DEPLOY_SNAPSHOT_DEFERRED = False
    _DEPLOY_SNAPSHOT_PENDING = {}
    return pending


def _flush_deferred_deploy_snapshots(requests) -> int:
    """Write pipeline-owned direct snapshot requests; return the count handled.

    Each request retains its original root, destination and exclusions. Multiple
    calls targeting the same snapshot path are deduplicated during deferral;
    distinct restore consumers each receive their own snapshot.
    """
    by_path = {str(request[1]): request for request in requests}
    handled = 0
    for game_root, snapshot_path, log_fn, exclude_dirs in by_path.values():
        _write_deploy_snapshot(game_root, snapshot_path, log_fn=log_fn,
                               exclude_dirs=exclude_dirs)
        handled += 1
    return handled


def _normalize_exclude_dirs(exclude_dirs):
    """Return a set of lowercased, forward-slash relative dir paths, or None.

    Accepts plain top-level names ("Data") or nested paths ("BepInEx/plugins").
    """
    if not exclude_dirs:
        return None
    return {d.replace("\\", "/").strip("/").lower() for d in exclude_dirs}


def _write_deploy_snapshot(
    game_root: Path,
    snapshot_path: Path,
    log_fn=None,
    exclude_dirs=None,
    *,
    strict: bool = False,
) -> int:
    """Walk game_root and record every file's relative path, one per line.

    Written atomically via a .tmp sibling then renamed.  Returns the number
    of files recorded, or 0 on error (the deploy is normally never aborted).
    ``strict=True`` bypasses pipeline deferral and propagates walk/write
    failures; transactional VFS publication uses it before clearing its
    incomplete-view recovery marker.

    The format is one rel_path per line; v3 also records each directory as a
    rel_path with a trailing "/" so restore can distinguish runtime-created
    dirs from ones present at deploy time.  Older snapshots also recorded
    `\\tmtime_ns\\tsize` columns; _load_deploy_snapshot ignores anything past
    the first tab, so the trailing columns were dead cost (one extra stat
    per file) and have been dropped.  Old snapshots remain readable.

    Symlinks are recorded too (not just regular files): a deploy places mod
    files as symlinks, and on restore those paths are handed back to a vanilla
    file (e.g. a custom-rules-routed vanilla restored from custom_rules_backup/).
    If the deployed symlink path were omitted here, _move_runtime_files would
    see the restored vanilla as a brand-new file and wrongly sweep it into
    overwrite/.  Recording symlinks keeps every deploy-time path "known".

    exclude_dirs - dir paths (case-insensitive, relative to game_root) to skip;
    standard games pass their deploy subfolder so its files stay on the
    Data_Core path.  Nested paths like "BepInEx/plugins" are supported.
    """
    global _DEPLOY_SNAPSHOT_PENDING
    if _DEPLOY_SNAPSHOT_DEFERRED and not strict:
        # Path-keyed storage preserves distinct restore consumers while
        # coalescing repeated requests for the same snapshot destination.
        _DEPLOY_SNAPSHOT_PENDING[str(snapshot_path)] = (
            game_root, snapshot_path, log_fn,
            tuple(exclude_dirs) if exclude_dirs else None,
        )
        return 0

    _log = _safe_log(log_fn)
    excluded = _normalize_exclude_dirs(exclude_dirs)
    count = 0
    game_root_str = str(game_root)
    prefix_len = len(game_root_str) + 1          # +1 for trailing separator
    try:
        with atomic_writer(snapshot_path, "w") as fh:
            fh.write("# deploy_snapshot v3\n")
            stack = [game_root_str]
            while stack:
                cur = stack.pop()
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            if entry.is_dir(follow_symlinks=False):
                                if _TRASH_INFIX in entry.name:
                                    continue  # deferred-delete dir mid-removal
                                if (excluded is not None
                                        and entry.path[prefix_len:].replace(
                                            "\\", "/").lower() in excluded):
                                    continue
                                stack.append(entry.path)
                                # v3: record dirs too (trailing "/") so restore
                                # can tell runtime-created dirs from ones that
                                # existed at deploy time.
                                fh.write(entry.path[prefix_len:])
                                fh.write("/\n")
                            elif (entry.is_file(follow_symlinks=False)
                                  or entry.is_symlink()):
                                fh.write(entry.path[prefix_len:])
                                fh.write("\n")
                                count += 1
                except OSError:
                    if strict:
                        raise
        _log(f"  Snapshot: recorded {count} files in game root.")
    except OSError as exc:
        _log(f"  WARN: could not write deploy snapshot: {exc}")
        if strict:
            raise
        return 0
    return count


def _load_deploy_snapshot(snapshot_path: Path) -> set[str]:
    """Return a set of lowercased relative paths from a deploy snapshot file.

    Returns an empty set if the file is missing or unreadable - callers treat
    this as "no snapshot available" and skip runtime-file detection.
    """
    if not snapshot_path.is_file():
        return set()
    try:
        known: set[str] = set()
        with snapshot_path.open(encoding="utf-8", errors="surrogateescape") as fh:
            for line in fh:
                if line[0] == "#":
                    continue
                tab = line.find("\t")
                rel = line[:tab] if tab != -1 else line.rstrip("\n")
                if rel.endswith("/"):
                    continue  # v3 directory line
                known.add(rel.lower())
        return known
    except OSError:
        return set()


def _load_deploy_snapshot_dirs(snapshot_path: Path) -> "set[str] | None":
    """Return lowercased relative dir paths from a v3 snapshot, or None if the
    snapshot is missing or predates v3 (no dir info recorded)."""
    try:
        with snapshot_path.open(encoding="utf-8", errors="surrogateescape") as fh:
            if not fh.readline().startswith("# deploy_snapshot v3"):
                return None
            dirs: set[str] = set()
            for line in fh:
                rel = line.rstrip("\n")
                if rel.endswith("/"):
                    dirs.add(rel[:-1].lower())
            return dirs
    except OSError:
        return None


# Per-restore log written at the destination root (overwrite/ or Root_Folder/).
# Excluded from the filemap scan via filemap._EXCLUDE_NAMES.
OVERWRITE_LOG_NAME = ".mm_overwrite_log.txt"
_OVERWRITE_LOG_MAX_SECTIONS = 200


def _append_overwrite_log(dest_dir: Path, rels: "list[str]", log_fn=None) -> None:
    """Append one timestamped section listing *rels* to dest_dir's overwrite log.

    Best-effort: OSErrors are swallowed so logging can never break a restore."""
    log_path = dest_dir / OVERWRITE_LOG_NAME
    ts = _time.strftime("%Y-%m-%d %H:%M:%S")
    header = f"# {ts} - {len(rels)} file(s) moved on restore"
    section = "\n".join([header, *sorted(rels)]) + "\n\n"
    try:
        try:
            existing = log_path.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            existing = ""
        combined = existing + section
        headers = [i for i, ln in enumerate(combined.splitlines())
                   if ln.startswith("# ")]
        if len(headers) > _OVERWRITE_LOG_MAX_SECTIONS:
            lines = combined.splitlines()
            cut = headers[len(headers) - _OVERWRITE_LOG_MAX_SECTIONS]
            combined = "\n".join(lines[cut:]) + "\n"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(combined, encoding="utf-8", errors="surrogateescape")
    except OSError as e:
        if log_fn is not None:
            log_fn(f"  WARN: could not write overwrite log: {e}")


def _move_runtime_files(
    game_root: Path,
    snapshot_path: Path,
    dest_dir: Path,
    log_fn=None,
    exclude_dirs=None,
    restore_whitelist=None,
    apply_global_ignore: bool = True,
) -> int:
    """Move files that appeared after deploy (runtime-generated) to dest_dir.

    Compares the current game_root contents against the deploy snapshot.
    Files present now but absent from the snapshot are moved to dest_dir
    preserving their relative path.  dest_dir is usually the [Overwrite] mod
    folder, but standard-deployed games pass Root_Folder/ so the captured
    files re-deploy to the game root next time instead of the data folder.
    Vanilla files (present in snapshot) are left untouched.
    Symlinks are skipped entirely.

    With a v3 snapshot, empty directories created since deploy are also
    removed (they hold no files, so the move alone never touches them).

    exclude_dirs - must match the value passed to _write_deploy_snapshot so the
    excluded subtree is never treated as runtime-generated.

    restore_whitelist - optional matcher from build_restore_whitelist_matcher
    (over lowercased game_root-relative paths); matching files are left in
    the game folder instead of being moved.

    apply_global_ignore - disable only for disposable virtual game views, where
    leaving a matched file in place would discard it with the view.

    Safety net: if the on-disk game root barely overlaps the snapshot (the
    deploy path or sub-folder setting was changed while deployed, so restore
    is walking a different directory than the snapshot describes), the move is
    skipped entirely rather than wiping the whole folder into dest_dir.

    Returns the number of files moved.
    """
    _log = _safe_log(log_fn)
    known = _load_deploy_snapshot(snapshot_path)
    if not known:
        _log("  WARN: deploy snapshot empty or unreadable - skipping runtime file detection.")
        return 0

    excluded = _normalize_exclude_dirs(exclude_dirs)
    global_restore_ignore = (
        build_global_restore_ignore_matcher() if apply_global_ignore else None)
    game_root_str = str(game_root)
    prefix_len = len(game_root_str) + 1
    overwrite_str = str(dest_dir)

    # Safety net: a deploy snapshot is taken of the game root resolved at deploy
    # time.  If the game-path or sub-folder setting was changed while deployed,
    # restore walks a *different* directory than the snapshot describes, so
    # almost nothing matches `known` and every vanilla file would be wrongly
    # classed as runtime-generated and moved to overwrite/ (wiping the game
    # folder).  Compare the on-disk files against the snapshot first: if the
    # overlap is implausibly low for a non-empty game root, the snapshot does
    # not describe this directory - bail out rather than destroy the install.
    candidate_rels: list[str] = []
    dir_rels: list[str] = []
    matched_known = 0
    whitelisted = 0
    stack = [game_root_str]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        if _TRASH_INFIX in entry.name:
                            continue  # deferred-delete dir mid-removal
                        rel = entry.path[prefix_len:]
                        rel_lower = rel.replace("\\", "/").lower()
                        if excluded is not None and rel_lower in excluded:
                            continue
                        if (global_restore_ignore is not None
                                and global_restore_ignore(
                                    rel_lower, is_dir=True)):
                            continue
                        stack.append(entry.path)
                        dir_rels.append(rel)
                    elif entry.is_file(follow_symlinks=False):
                        rel = entry.path[prefix_len:]
                        rel_lower = rel.replace("\\", "/").lower()
                        if (global_restore_ignore is not None
                                and global_restore_ignore(rel_lower)):
                            if rel_lower not in known:
                                whitelisted += 1
                        elif rel_lower in known:
                            matched_known += 1
                        else:
                            candidate_rels.append(rel)
        except OSError:
            pass

    total_files = matched_known + len(candidate_rels)
    # Require at least a 10% overlap with the snapshot before trusting it.  A
    # genuine restore leaves nearly every vanilla file matching the snapshot
    # (only a handful of runtime files differ), so real overlap is ~100%; a
    # mismatched directory sits near 0%.  The 10% floor and the 20-file minimum
    # avoid false alarms on tiny game roots while still catching the wholesale
    # mismatch that the path-change bug produces.
    _MIN_FILES_FOR_CHECK = 20
    _MIN_OVERLAP = 0.10
    if (total_files >= _MIN_FILES_FOR_CHECK
            and matched_known / total_files < _MIN_OVERLAP):
        _log(
            "  WARN: deploy snapshot does not match the current game folder "
            f"({matched_known}/{total_files} files known) - the game path or "
            "sub-folder setting may have changed since deploy. Skipping "
            "runtime-file move to avoid wiping the game folder into overwrite/. "
            "Restore from a matching configuration if mod files remain."
        )
        return 0

    made_dirs: set[str] = set()
    emptied_dirs: set[Path] = set()
    moved_rels: list[str] = []
    moved = 0
    for rel in candidate_rels:
        rel_lower = rel.replace("\\", "/").lower()
        if restore_whitelist is not None and restore_whitelist(rel_lower):
            whitelisted += 1
            continue
        src_path = game_root_str + "/" + rel
        dst = overwrite_str + "/" + rel
        if os.path.exists(dst):
            _log(f"  WARN: overwrite/{rel} already exists - skipping.")
            continue
        dst_dir = os.path.dirname(dst)
        if dst_dir not in made_dirs:
            os.makedirs(dst_dir, exist_ok=True)
            made_dirs.add(dst_dir)
        try:
            _move_crash_safe(src_path, dst)
        except OSError:
            continue
        emptied_dirs.add(Path(src_path).parent)
        moved_rels.append(rel)
        moved += 1

    # Sweep runtime-created directories that hold no files at restore time.
    # Such dirs are invisible to the file move above (snapshot and move are
    # file-based) and, left in place, block the bottom-up ancestor prune -
    # e.g. an empty Nautilus RestrictedIDs/ keeping the whole BepInEx/ chain
    # alive after restore.  Only v3 snapshots record dirs; on an older
    # snapshot known_dirs is None and the sweep is skipped (a vanilla-shipped
    # empty dir can't be told apart from a runtime one without dir info).
    known_dirs = _load_deploy_snapshot_dirs(snapshot_path)
    if known_dirs is not None and dir_rels:
        swept = 0
        for rel in sorted(dir_rels, key=lambda r: r.count("/"), reverse=True):
            if rel.lower() in known_dirs:
                continue
            rel_lower = rel.replace("\\", "/").lower()
            if ((global_restore_ignore is not None
                 and global_restore_ignore(rel_lower, is_dir=True))
                    or (restore_whitelist is not None
                        and restore_whitelist(rel_lower))):
                continue  # dir sits in a whitelisted runtime area - leave it
            try:
                os.rmdir(game_root_str + "/" + rel)  # only succeeds if empty
            except OSError:
                continue
            swept += 1
            # Seed the ancestor prune below: the parent may itself be a
            # now-empty deploy-created dir whose earlier prune was blocked
            # by this runtime dir.
            emptied_dirs.add(Path(game_root_str + "/" + rel).parent)
        if swept:
            _log(f"  Removed {swept} empty runtime-created folder(s).")

    # Prune any directories left empty after moving runtime files out
    if emptied_dirs:
        _prune_empty_dirs(emptied_dirs, stop_dirs={game_root})

    if whitelisted:
        _log(f"  Left {whitelisted} whitelisted runtime file(s) in the game folder.")

    if moved_rels:
        _append_overwrite_log(dest_dir, moved_rels, _log)

    return moved


def _resolve_nocase_dir(game_root: Path, rel: str) -> "Path | None":
    """Resolve a game-root-relative dir path, matching each segment
    case-insensitively against what is actually on disk.

    Handler alias lists are written in conventional casing ("Data/Grass"),
    but a mod can create the folder with any casing it likes - a grass-cache
    generator shipped ``Data/grass`` lowercase on the measured install.  An
    exact-spelling check silently skipped that directory, so the one folder
    that needed an alias most never got one (it cost 773k directory-entry
    reads per exterior cell load).  Resolve what is really there instead.

    Returns the real path, or None when no segment matches or the target is
    itself a symlink (an alias we or someone else created).
    """
    cur = game_root
    for seg in rel.split("/"):
        if not seg:
            continue
        cand = cur / seg
        if cand.is_dir() and not cand.is_symlink():
            cur = cand
            continue
        seg_l = seg.lower()
        found = None
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if (entry.name.lower() == seg_l
                            and entry.is_dir(follow_symlinks=False)):
                        found = cur / entry.name
                        break
        except OSError:
            return None
        if found is None:
            return None
        cur = found
    return cur if cur != game_root else None


def _expand_case_alias_dirs(game_root: Path, alias_dirs):
    """Yield ``(real_dir, extra_spelling)`` for each *alias_dirs* entry.

    Entries resolve case-insensitively against the disk, so a list written
    as "Data/Grass" still finds a folder a mod created as "grass".  In that
    situation the listed spelling is itself an alias worth creating: the
    engine asked for ``Data\\Grass`` on the measured install while the grass
    cache generator had written ``grass``, and lowercase+UPPERCASE variants
    alone do not cover a mixed-case request.  extra_spelling carries the
    handler's spelling when it differs from the real name, else None.

    A trailing ``/*`` expands to every real subdirectory of the base dir.
    Symlinked dirs are excluded in all forms so aliases never alias each
    other (an alias-of-an-alias, or re-aliasing on a second pass).
    """
    for rel in alias_dirs or ():
        rel = rel.replace("\\", "/").strip("/")
        if rel.endswith("/*"):
            base = _resolve_nocase_dir(game_root, rel[:-2])
            if base is None:
                continue
            try:
                with os.scandir(base) as it:
                    for entry in it:
                        if entry.is_dir(follow_symlinks=False):
                            yield base / entry.name, None
            except OSError:
                pass
        else:
            real = _resolve_nocase_dir(game_root, rel)
            if real is not None:
                wanted = rel.rsplit("/", 1)[-1]
                yield real, (wanted if wanted != real.name else None)


def deploy_case_alias_links(game_root: Path, alias_dirs, log_fn=None) -> int:
    """Create case-variant symlink aliases for *alias_dirs* under game_root.

    alias_dirs - game-root-relative directory paths (e.g. ["Data",
    "Data/Textures"]); a trailing ``/*`` aliases every subdirectory
    (``"Data/*"``).  For each real dir, sibling symlinks named with the
    lowercase and UPPERCASE spellings of its final segment are created
    pointing at the real name (``data -> Data``), so Wine's exact-case stat
    fast path satisfies the engine's case-mismatched requests without a
    per-lookup directory scan (GH#374 - measured ~50 s of Skyrim SE load).

    Idempotent: correct aliases are kept, stale alias symlinks are
    re-pointed, and a real file/dir occupying an alias name is never touched
    (which also covers case-insensitive filesystems, where the alias name IS
    the real directory).  Aliases whose real dir has since disappeared are
    pruned - an incremental redeploy skips the restore that would otherwise
    clear them, so a removed mod's alias would dangle until the next full
    restore.  Runs before the deploy snapshot so root-level aliases are
    recorded as deploy-time state; `remove_case_alias_links` is the
    restore-side counterpart.  Returns the number of aliases created or
    re-pointed.
    """
    _log = _safe_log(log_fn)
    created = 0
    for real, extra in _expand_case_alias_dirs(game_root, alias_dirs):
        variants = {real.name.lower(), real.name.upper()}
        if extra:
            variants.add(extra)
        for variant in variants - {real.name}:
            alias = real.parent / variant
            try:
                if os.path.lexists(alias):
                    if not alias.is_symlink():
                        continue
                    if os.readlink(alias) == real.name:
                        continue
                    alias.unlink()
                os.symlink(real.name, alias)
                created += 1
            except OSError as exc:
                _log(f"  WARN: case alias {variant!r} -> {real.name!r}: {exc}")
    pruned = 0
    for parent in _case_alias_parent_dirs(game_root, alias_dirs):
        try:
            with os.scandir(parent) as it:
                entries = [e.name for e in it if e.is_symlink()]
        except OSError:
            continue
        for name in entries:
            alias = parent / name
            try:
                target = os.readlink(alias)
                # Only case-alias-shaped links (sibling name differing by
                # case alone) whose real dir is gone - never foreign
                # symlinks such as root-flagged mod files.
                if ("/" not in target and target != name
                        and target.lower() == name.lower()
                        and not (parent / target).is_dir()):
                    alias.unlink()
                    pruned += 1
            except OSError:
                pass
    if created or pruned:
        _log(f"  Case aliases: {created} symlink(s) created, {pruned} stale pruned.")
    return created


def create_probe_stub_dirs(game_root: Path, stub_dirs, log_fn=None) -> int:
    """Create empty stub directories for paths the engine probes but that
    never exist (GH#374).

    The Creation Engine repeatedly prepends ``Data\\`` to paths that already
    start with it, producing tens of thousands of lookups for
    ``Data\\Data\\...``.  Every one of those misses makes Wine scan the whole
    Data directory (~550 entries) just to prove the name is absent -
    measured at 31.4M of the load's 33.4M total directory-entry visits.
    An empty stub turns each miss into an exact hit on a directory with
    nothing in it, which costs nothing to scan: entry visits dropped to
    1.9M (-94%) and the load got measurably faster.

    Stubs are created before the case-alias step so the alias pass gives
    them their case variants too (the engine asks in lowercase).  Returns
    the number created.
    """
    _log = _safe_log(log_fn)
    created = 0
    for rel in stub_dirs or ():
        rel = rel.replace("\\", "/").strip("/")
        # Case-insensitive check first: if the engine's probe target already
        # exists under any casing, creating our own spelling beside it would
        # add a second real directory instead of satisfying the lookup.
        if _resolve_nocase_dir(game_root, rel) is not None:
            continue
        target = game_root / rel
        try:
            target.mkdir(parents=True, exist_ok=True)
            created += 1
        except OSError as exc:
            _log(f"  WARN: probe stub {rel!r}: {exc}")
    if created:
        _log(f"  Probe stubs: {created} empty dir(s) created.")
    return created


def remove_probe_stub_dirs(game_root: Path, stub_dirs, log_fn=None) -> int:
    """Remove stub directories created by `create_probe_stub_dirs`.

    Only ever removes an EMPTY directory, so a stub that has since been
    filled (a mod deploying real content there) is left alone.  Parents are
    not touched.  Returns the number removed.
    """
    _log = _safe_log(log_fn)
    removed = 0
    for rel in stub_dirs or ():
        target = _resolve_nocase_dir(game_root, rel.replace("\\", "/").strip("/"))
        if target is None:
            continue
        try:
            target.rmdir()              # raises if non-empty - intended
            removed += 1
        except OSError:
            pass
    if removed:
        _log(f"  Probe stubs: {removed} empty dir(s) removed.")
    return removed


def _case_alias_parent_dirs(game_root: Path, alias_dirs):
    """Yield the unique parent directories that hold aliases for *alias_dirs*."""
    seen = set()
    for rel in alias_dirs or ():
        rel = rel.replace("\\", "/").strip("/")
        parent = game_root / rel[:-2] if rel.endswith("/*") \
            else (game_root / rel).parent
        if parent not in seen and parent.is_dir():
            seen.add(parent)
            yield parent


def remove_case_alias_links(game_root: Path, alias_dirs, log_fn=None, *,
                            strict: bool = False) -> int:
    """Remove alias symlinks created by `deploy_case_alias_links`.

    Called from handlers' restore() so the game folder returns to true
    vanilla.  Only removes symlinks whose target is the sibling real name -
    real entries and foreign symlinks are never touched.  Returns the number
    removed.
    """
    _log = _safe_log(log_fn)
    removed = 0
    parents: dict[Path, set[str]] = {}
    for rel in alias_dirs or ():
        rel = rel.replace("\\", "/").strip("/")
        parent_rel, _, name = rel.rpartition("/")
        parent = _resolve_nocase_dir(game_root, parent_rel) if parent_rel else game_root
        if parent is not None:
            parents.setdefault(parent, set()).add(name.casefold())
    for parent, names in parents.items():
        try:
            with os.scandir(parent) as entries:
                aliases = [entry.name for entry in entries if entry.is_symlink()]
            for name in aliases:
                if "*" not in names and name.casefold() not in names:
                    continue
                alias = parent / name
                target = os.readlink(alias)
                if ("/" not in target and target != name
                        and target.casefold() == name.casefold()):
                    alias.unlink()
                    removed += 1
        except OSError as exc:
            if strict:
                raise
            _log(f"  WARN: case alias cleanup in {parent}: {exc}")
    if removed:
        _log(f"  Case aliases: {removed} symlink(s) removed.")
    return removed


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _path_under_root(path: Path, root: Path) -> bool:
    """Return True if path is under root (no path traversal).

    Checks the unresolved path first so that symlinks whose targets live
    outside root (e.g. symlinks into staging) are not incorrectly blocked.
    Any ``..`` component below root is rejected outright - relative_to()
    never collapses ``..``, so "root/a/../../x" would otherwise pass the
    prefix check while actually pointing outside root.
    """
    try:
        rel = path.relative_to(root)
    except ValueError:
        pass
    else:
        return ".." not in rel.parts
    try:
        rel = path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return ".." not in rel.parts


def _get_staging_source_path(
    mod_root: Path,
    rel_str: str,
    strip_prefixes: set[str],
    index_cache: "dict[Path, dict] | None" = None,
) -> Path | None:
    """Return the path of the given file in the mod staging folder, or None if absent.

    Tries rel_str directly, then strip_prefix/rel_str for each prefix (e.g.
    mods/ModName/Data/Plugin.esp when rel_str is Plugin.esp and strip has "data").
    index_cache, when given, memoizes the per-mod file index across calls -
    building it walks the whole mod folder, far too expensive to repeat per file.
    """
    if not mod_root.is_dir():
        return None
    rel_lower = rel_str.lower()
    if index_cache is not None:
        idx = index_cache.get(mod_root)
        if idx is None:
            idx = _build_mod_index(mod_root)
            index_cache[mod_root] = idx
    else:
        idx = _build_mod_index(mod_root)
    hit = idx.get(rel_lower)
    if hit is None:
        for prefix in sorted(strip_prefixes):
            candidate = (prefix + "/" + rel_str).lower()
            hit = idx.get(candidate)
            if hit is not None:
                break
            for prefix2 in strip_prefixes:
                if prefix2 == prefix:
                    continue
                candidate2 = (prefix + "/" + prefix2 + "/" + rel_str).lower()
                hit = idx.get(candidate2)
                if hit is not None:
                    break
            if hit is not None:
                break
    return Path(hit) if hit is not None else None


def _build_mod_index(mod_root: Path) -> "dict[str, str | Path]":
    """Build a case-insensitive index of all files under mod_root.

    Returns dict mapping lowercase rel_path -> full path (str) for O(1) lookup.
    Uses os.walk to avoid stat() per file (walk separates dirs from files).
    """
    out: dict[str, str | Path] = {}
    _root_str = str(mod_root)
    _root_plen = len(_root_str) + 1  # +1 for the trailing "/"
    try:
        for dirpath, _dirnames, filenames in os.walk(_root_str):
            for name in filenames:
                full_str = dirpath + "/" + name
                rel_lower = full_str[_root_plen:].lower()
                out[rel_lower] = full_str
    except OSError:
        pass
    return out


def _resolve_nocase(root: Path, rel_str: str,
                    cache: dict[Path, dict[str, list[Path]]] | None = None) -> Path | None:
    """Resolve a relative path case-insensitively under root.

    Each path segment is matched case-insensitively against the real
    filesystem entries so that a canonical rel_str (e.g. "Scripts/foo.pex")
    will find the actual file even if the mod folder uses "scripts/foo.pex".

    When a directory contains multiple entries whose names differ only in case
    (e.g. both "Textures/" and "textures/"), *all* are explored so the correct
    file is found regardless of which casing the filemap recorded.

    An optional *cache* dict maps directory Paths to {lowercase_name: [entries]}
    dicts so that repeated lookups in the same directory avoid re-scanning.

    Returns the resolved Path if it exists, or None.
    """
    if cache is None:
        cache = {}
    parts = rel_str.replace("\\", "/").split("/")
    # Stack entries: (current_dir, parts_index)
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        current, idx = stack.pop()
        if idx == len(parts):
            if current.is_file():
                return current
            continue
        part_lower = parts[idx].lower()
        listing = cache.get(current)
        if listing is None:
            listing = {}
            try:
                for e in current.iterdir():
                    key = e.name.lower()
                    if key not in listing:
                        listing[key] = []
                    listing[key].append(e)
            except OSError:
                pass
            cache[current] = listing
        candidates = listing.get(part_lower)
        if not candidates:
            continue
        for candidate in candidates:
            # Skip directory symlinks to prevent traversal outside root
            if idx + 1 < len(parts) and candidate.is_symlink():
                continue
            stack.append((candidate, idx + 1))
    return None


__all__ = [
    # Public classes/enums
    "LinkMode",
    "CustomRule",
    "RestoreWhitelistRule",
    "RestoreIncompleteError", "RestoreUnavailableError", "DeploymentValidationError",
    "GLOBAL_RESTORE_IGNORE_FILES",
    "GLOBAL_RESTORE_IGNORE_FOLDERS",
    "build_global_restore_ignore_matcher",
    "build_restore_whitelist_matcher",
    "is_global_restore_ignored",
    # Public helpers
    "load_per_mod_strip_prefixes",
    "load_separator_deploy_paths",
    "expand_separator_deploy_paths",
    "expand_separator_raw_deploy",
    "expand_separator_link_modes",
    "expand_separator_merge_dirs",
    "cleanup_custom_deploy_dirs",
    "restore_custom_deploy_backup_for_path",
    "deploy_case_alias_links",
    "remove_case_alias_links",
    "create_probe_stub_dirs",
    "remove_probe_stub_dirs",
    # Private helpers (re-exported via façade for back-compat)
    "_mkdir_leaves",
    "_deploy_workers",
    "_iter_map_batched",
    "_timer",
    "_prune_empty_dirs",
    "_restore_backup_dir",
    "_default_core",
    "_transfer",
    "_clear_dir",
    "_OVERWRITE_NAME",
    "_resolve_source",
    "_do_link",
    "_do_link_ex",
    "_restore_from_log",
    "_resolve_root_path",
    "_resolve_root_path_str",
    "_log_case_collisions",
    "_FILEMAP_SNAPSHOT_NAME",
    "_begin_deferred_deploy_snapshots",
    "_end_deferred_deploy_snapshots",
    "_flush_deferred_deploy_snapshots",
    "_write_deploy_snapshot",
    "_load_deploy_snapshot",
    "_move_runtime_files",
    "_append_overwrite_log",
    "OVERWRITE_LOG_NAME",
    "_path_under_root",
    "_get_staging_source_path",
    "_build_mod_index",
    "_build_mod_index_deploy",
    "set_deploy_excluded_raw",
    "_resolve_nocase",
    # Re-exported stdlib/project imports used by other deploy_* modules
    "_safe_log",
    "_has_traversal",
    "_time",
    "_contextmanager",
]
