"""
Shared deployment and restoration orchestration used by the desktop app,
wizards, CLI, and headless service.

`run_deploy_pipeline` performs the full restore → build_filemap → deploy →
root-folder → root-flagged → swap_launcher → wine-dll sequence. UI-specific
concerns (button enable/disable, status bar, mod panel reload) stay at the
call site.
"""

from __future__ import annotations

import traceback
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Callable, Optional

from Utils.deployment import (
    LinkMode,
    deploy_root_folder,
    deploy_root_flagged_mods,
    load_per_mod_strip_prefixes,
    restore_root_folder_for_game,
    root_deployment_present,
)
from Utils.deployment.missing_installation import (
    MissingInstallation, archive_if_missing, path_is_missing,
)
from Utils.deployment.shared import DeploymentValidationError, RestoreIncompleteError, RestoreUnavailableError, _FILEMAP_SNAPSHOT_NAME
from Utils.diagnostics.crash_reports import (
    Failure, mark_reporting_stage, record_reporting_warning,
    report_failure, reporting_workflow,
)
from Utils.filegraph.models import (
    FileGraphCancelled, FileGraphRecoveryRequired, is_filegraph_lock_contention,
)
from Utils.operations import OperationCancelled
from Utils.profiles.backup import create_backup
from Utils.wine.dll_config import (
    deploy_game_wine_dll_overrides,
    discover_adjacent_dll_overrides,
)
from Utils.deployment.locking import guard_deployment
from amethyst_plugins.events import operation_event
from amethyst_plugins.lifecycle import with_deploy_hooks


LogFn = Callable[[str], None]
ProgressFn = Callable[[int, int, Optional[str]], None]


class _DeployTimeline:
    """Opt-in top-level timing for one user-visible deployment.

    Enabled by ``MM_PERFTRACE`` or a handler-specific profiling request.
    Each mark is written both to the terminal and the operation log.
    """

    def __init__(self, log_fn: LogFn, origin: "float | None" = None, *, force=False):
        now = time.perf_counter()
        self.origin = now if origin is None else float(origin)
        self.previous = self.origin
        self.log_fn = log_fn
        from Utils.diagnostics import performance as perftrace
        self.enabled = force or perftrace.is_enabled()

    def mark(self, label: str, *, work: str | None = None) -> None:
        if not self.enabled:
            return
        now = time.perf_counter()
        tagged_label = f"[{work}] {label}" if work else label
        message = (
            f"[DEPLOY-TIMING] +{now - self.origin:8.3f}s "
            f"(step {now - self.previous:7.3f}s) {tagged_label}"
        )
        self.previous = now
        from Utils.app_log import safe_print
        safe_print(message, flush=True)
        try:
            self.log_fn(message)
        except Exception:
            pass


def check_paths_mounted(game, *, check_game=True, allow_empty_game=False) -> "str | None":
    """Return an error message if the game or staging drive looks unmounted.

    Guards against deploying into (or restoring under) a dead mountpoint:
    mkdir(parents=True) would silently recreate the game tree on the root
    filesystem and every file would land on the wrong drive.
    """
    import os

    game_root = _safe(game.get_game_path) if check_game else None
    if game_root:
        p = Path(game_root)
        if not p.is_dir():
            return (f"game folder not found: {p} - is the drive mounted?")
        try:
            with os.scandir(p) as it:
                if next(it, None) is None and not allow_empty_game:
                    return (f"game folder is empty: {p} - is the drive mounted?")
        except OSError as exc:
            return f"game folder not accessible: {p} ({exc})"

    profile_root = _safe(game.get_profile_root)
    if profile_root is not None:
        pr = Path(profile_root)
        if not pr.is_dir():
            return (f"mod staging/profile folder not found: {pr} - "
                    f"is the drive mounted?")
        try:
            with os.scandir(pr) as it:
                if next(it, None) is None:
                    return (f"mod staging/profile folder is empty: {pr} - "
                            f"is the drive mounted?")
        except OSError as exc:
            return f"mod staging/profile folder not accessible: {pr} ({exc})"

    return None


def _recover_restore_profile(profile_dir, context, staging, log_fn, *, missing_paths=()):
    from Utils.atomic_write import write_atomic_text
    from Utils.deployment.custom_rules import _root_identity_matches
    from Utils.profiles.state import (
        read_profile_settings, read_profile_state, write_profile_state,
    )

    saved_staging = Path(context["staging_root"]["path"])
    storage = staging / Path(context["filemap_path"]).relative_to(saved_staging).parent
    if storage.resolve() not in (staging.resolve(), profile_dir.resolve()):
        raise RestoreIncompleteError(
            f"Restore cannot recover an unexpected mod-storage location: {storage}.")
    if (profile_dir.parent.resolve() != (staging / "profiles").resolve()
            or profile_dir.is_symlink()
            or (profile_dir.exists() and not profile_dir.is_dir())):
        raise RestoreIncompleteError(
            f"Restore cannot recreate an unsafe profile folder: {profile_dir}.")
    for key, label in (("staging_root", "staging folder"),
                       ("game_root", "game folder"), ("prefix_root", "prefix")):
        record = context.get(key)
        if record is None and key == "prefix_root":
            continue
        root = Path(record["path"]) if isinstance(record, dict) and record.get("path") else None
        if key == "staging_root":
            root = staging
        elif root in missing_paths and path_is_missing(root):
            continue
        if root is None or not root.is_dir() or not _root_identity_matches(record, root):
            raise RestoreUnavailableError(
                f"Restore cannot recover the deleted profile until its original "
                f"{label} is available: {root}. Check that its drive is mounted.")
    if not storage.is_dir() or not (storage / "filegraph.sqlite3").is_file():
        # A folder that is still there without its catalogue needs looking into.
        error_type = RestoreIncompleteError if storage.is_dir() else RestoreUnavailableError
        raise error_type(
            f"Restore cannot recover the deleted profile because its original "
            f"mod storage or recovery catalogue is missing at {storage}. "
            "Recover that folder, including its deployment journals and original-file "
            "backups, from a backup or trash before trying again.")

    snapshot = context.get("profile_state")
    state = dict(snapshot) if isinstance(snapshot, dict) else {}
    saved_settings = state.get("profile_settings")
    settings = dict(saved_settings) if isinstance(saved_settings, dict) else {}
    settings.update(read_profile_settings(profile_dir, read_only=True))
    settings.update({
        "profile_specific_mods": storage.resolve() == profile_dir.resolve(),
        "game_path": context["game_root"]["path"],
        "prefix_path": (context["prefix_root"]["path"] if context.get("prefix_root") else ""),
        "prefix_path_cleared": context.get("prefix_root") is None,
    })
    state.update(read_profile_state(profile_dir))
    state["profile_settings"] = settings
    profile_dir.mkdir(parents=True, exist_ok=True)
    write_profile_state(profile_dir, state)
    modlist = profile_dir / "modlist.txt"
    if not modlist.exists() and isinstance(context.get("modlist"), str):
        write_atomic_text(modlist, context["modlist"], errors="surrogateescape")
    log_fn(
        f"Recovered Restore settings for {profile_dir} from the saved deployment. "
        "Deleted mod files and saves are not recreated.")


def deleted_profile_repair(game) -> dict | None:
    from copy import deepcopy

    try:
        context = game.get_deployment_context()
        mode = game.get_last_deploy_mode()
        if not context or mode not in ("SYMLINK", "VFS", "HARDLINK", "COPY"):
            return None
        staging = Path(game.get_profile_root())
        recorded_staging = Path(context["staging_root"]["path"])
        profile = Path(context["profile_dir"])
        storage = Path(context["filemap_path"]).parent
        if (not staging.is_absolute() or not staging.is_dir()
                or staging.resolve() != recorded_staging.resolve()
                or not profile.is_absolute()
                or profile.parent != recorded_staging / "profiles"
                or profile.parent.is_symlink()
                or storage not in (profile, recorded_staging)):
            return None
        try:
            profile.lstat()
        except FileNotFoundError:
            return {"profile": profile.name, "mode": mode,
                    "context": deepcopy(context)}
    except (AttributeError, KeyError, TypeError, ValueError, OSError):
        pass
    return None


def repair_deleted_profile(game, repair: dict, *, log_fn: LogFn) -> int:
    from copy import copy
    import json
    from Utils.atomic_write import write_atomic, write_atomic_text
    from Utils.deployment.locking import coordinated_game_mutation
    from Utils.vfs import has_any_deployment_state

    if deleted_profile_repair(game) != repair:
        raise RestoreIncompleteError(
            "The deployment or profile changed. Run Restore again before repairing it.")
    recovery = copy(game)
    if repair["mode"] == "SYMLINK":
        context = repair["context"]
        recovery._game_path = Path(context["game_root"]["path"])
        if not recovery._game_path.is_absolute():
            raise RestoreIncompleteError("The recorded game folder is not absolute.")
        prefix = context.get("prefix_root")
        recovery._prefix_path = Path(prefix["path"]) if prefix else None
        recovery.set_active_profile_dir(Path(context["profile_dir"]))
        storage = Path(context["filemap_path"]).parent
        recovery.get_effective_mod_staging_path = lambda: storage / "mods"
        recovery.get_effective_root_folder_path = lambda: storage / "Root_Folder"
    with coordinated_game_mutation(recovery, "repair-deleted-profile"):
        if deleted_profile_repair(game) != repair:
            raise RestoreIncompleteError(
                "The deployment or profile changed. Run Restore again before repairing it.")
        if has_any_deployment_state(game):
            raise RestoreIncompleteError(
                "A VFS deployment still exists. Use Restore to recover it before "
                "resetting the deployment record.")
        state_path = game._deploy_state_file
        original = state_path.read_bytes()
        state = json.loads(original)
        if (not state.get("deploy_active")
                or state.get("recovery_context") != repair["context"]
                or state.get("last_deploy_mode") != repair["mode"]):
            raise RestoreIncompleteError("The deployment record changed. Run Restore again.")
        backup = state_path.with_name(
            f"deploy_state.deleted-profile-{time.time_ns()}.json")
        write_atomic(backup, original)
        removed = 0
        if repair["mode"] == "SYMLINK":
            from Utils.deployment.wine_dll import clean_game_folder

            target = recovery.get_mod_data_path() or recovery.get_game_path()
            removed = clean_game_folder(
                recovery, target, log_fn=log_fn, _operation_locked=True)
        state["deploy_active"] = False
        for key in ("recovery_context", "last_deployed", "last_deploy_mode"):
            state.pop(key, None)
        write_atomic_text(state_path, json.dumps(state, indent=2))
        log_fn(f"Repaired deleted profile '{repair['profile']}' "
               f"({repair['mode']}); removed {removed} deployed link(s). "
               f"Previous deployment record saved to {backup}.")
        return removed


def missing_restore_paths(game) -> tuple[Path, ...]:
    if not callable(getattr(game, "restore", None)) or not game.get_deploy_active():
        return ()
    from copy import copy

    try:
        context = game.get_deployment_context()
        if context:
            game_root = Path(context["game_root"]["path"])
            prefix = context.get("prefix_root")
            prefix_root = Path(prefix["path"]) if prefix else None
        else:
            game = copy(game)
            game.set_active_profile_dir(game.get_profile_root() / "profiles"
                                        / game.get_last_deployed_profile())
            game.load_paths(read_only=True, prefix_fallback=False)
            game_root = game.get_game_path()
            if not path_is_missing(game_root):
                return ()
            prefix_root = game.get_prefix_path()
        return tuple(path for path in (game_root, prefix_root) if path_is_missing(path))
    except (KeyError, TypeError, ValueError, OSError):
        return ()


def _apply_recorded_restore_paths(game, *, missing_paths=()):
    from Utils.deployment.custom_rules import _root_identity_matches

    context = game.get_deployment_context()
    if not context:
        return
    roots = {}
    for key, attr, label in (
            ("staging_root", "_staging_path", "staging folder"),
            ("game_root", "_game_path", "game folder"),
            ("prefix_root", "_prefix_path", "prefix")):
        record = context.get(key)
        if record is None and key == "prefix_root" and key in context:
            roots[attr] = None
            continue
        raw = record.get("path") if isinstance(record, dict) else None
        root = Path(raw) if isinstance(raw, str) and raw else None
        if key != "staging_root" and root in missing_paths and path_is_missing(root):
            roots[attr] = root
            continue
        if root is None or not root.is_absolute() or not root.is_dir():
            raise RestoreUnavailableError(
                f"Restore needs the original {label}: {raw or '(not recorded)'}. "
                "Reconnect its drive or recover the original folder from backup "
                "before trying again. The deployment record has been kept.")
        if isinstance(record.get("identity"), dict) and not _root_identity_matches(record, root):
            raise RestoreUnavailableError(
                f"The original {label} has been replaced: {root}. "
                "Recover the original folder before restoring. "
                "The deployment record has been kept.")
        roots[attr] = root
    for attr, root in roots.items():
        setattr(game, attr, root)
    game._prefix_path_cleared = roots["_prefix_path"] is None


def prepare_restore_profile(game, *, profile_dir=None, log_fn: LogFn,
                            path_load_options=None, fallback_profile="default",
                            use_recorded_paths=False, missing_paths=()) -> Path:
    from Utils.deployment.custom_rules import _root_identity_matches
    from Utils.profiles.state import read_profile_settings

    get_context = getattr(game, "get_deployment_context", None)
    context = get_context() if callable(get_context) else {}
    if use_recorded_paths:
        _apply_recorded_restore_paths(game, missing_paths=missing_paths)
    staging = game.get_profile_root()

    def matches(record, current):
        if record is None:
            return current is None
        if not isinstance(record, dict) or not record.get("path") or current is None:
            return False
        return (Path(record["path"]).resolve() == Path(current).resolve()
                or _root_identity_matches(record, Path(current)))

    def require_root(label, record, current):
        if not matches(record, current):
            saved = record.get("path") if isinstance(record, dict) else None
            raise RestoreUnavailableError(
                f"Restore needs the original {label}: {saved or '(not configured)'}. "
                f"The current {label} is {current or '(not configured)'}. "
                "Re-select the original deployment's staging folder, game and "
                "prefix, then run Restore before switching installations."
            )

    if context:
        require_root("staging folder", context.get("staging_root"), staging)
        saved_staging = Path(context["staging_root"]["path"])
        expected_profile = staging / Path(context["profile_dir"]).relative_to(saved_staging)
        if profile_dir is not None and Path(profile_dir).resolve() != expected_profile.resolve():
            raise RestoreIncompleteError(
                f"Restore the active deployment in {expected_profile} before "
                f"recovering a different profile: {profile_dir}."
            )
        profile_dir = expected_profile
    elif profile_dir is None:
        profile_dir = staging / "profiles" / (game.get_last_deployed_profile() or fallback_profile)

    profile_dir = Path(profile_dir)
    if context and not profile_dir.is_dir():
        _recover_restore_profile(profile_dir, context, staging, log_fn,
                                 missing_paths=missing_paths)
    if (context or game.get_deploy_active()) and not profile_dir.is_dir():
        raise RestoreUnavailableError(
            f"Restore needs the deployed profile folder: {profile_dir}. "
            "It is missing or unavailable. If you renamed or moved this "
            "profile, return it to that location before running Restore. "
            "Otherwise, check that its drive is mounted."
        )
    log_fn(f"Restore profile: {profile_dir}")
    game.set_active_profile_dir(profile_dir)
    game.load_paths(**(path_load_options or {}))
    if use_recorded_paths:
        _apply_recorded_restore_paths(game, missing_paths=missing_paths)
    if context:
        expected_filemap = staging / Path(context["filemap_path"]).relative_to(saved_staging)
        settings = read_profile_settings(profile_dir, read_only=True)
        missing_settings = not settings
        if missing_settings and (
                game.get_effective_filemap_path().resolve() != expected_filemap.resolve()
                or not matches(context.get("game_root"), game.get_game_path())
                or not matches(context.get("prefix_root"), game.get_prefix_path())):
            _recover_restore_profile(profile_dir, context, staging, log_fn,
                                     missing_paths=missing_paths)
            game.load_paths(**(path_load_options or {}))
            if use_recorded_paths:
                _apply_recorded_restore_paths(game, missing_paths=missing_paths)
        require_root("game folder", context.get("game_root"), game.get_game_path())
        require_root("prefix", context.get("prefix_root"), game.get_prefix_path())
        prefix = game.get_prefix_path()
        if (prefix is not None and not prefix.is_dir()
                and prefix not in missing_paths):
            raise RestoreUnavailableError(
                f"Restore prefix not found: {prefix}. Check that its drive is mounted."
            )
        if game.get_effective_filemap_path().resolve() != expected_filemap.resolve():
            raise RestoreIncompleteError(
                f"Restore needs the original mod storage at {expected_filemap.parent}. "
                "Restore the profile's original mod-storage setting and try again."
            )
    game_root = game.get_game_path()
    allow_empty_game = False
    if missing_paths:
        roots = (game_root, game.get_prefix_path())
        if tuple(root for root in roots if path_is_missing(root)) != missing_paths:
            raise RestoreIncompleteError("The missing deployment locations changed. Run Restore again.")
        allow_empty_game = _root_identity_matches(context.get("game_root"), game_root)
    error = check_paths_mounted(game, check_game=game_root not in missing_paths,
                                allow_empty_game=allow_empty_game)
    if error:
        raise RestoreUnavailableError(f"Restore aborted: {error}")
    from Utils.deployment.vortex_deploy import validate_restore
    if not missing_paths:
        validate_restore(game, log_fn)
    log_fn(f"  Game path: {game.get_game_path()}")
    log_fn(f"  Prefix: {game.get_prefix_path() or '(not configured)'}")
    log_fn(f"  Recovery journal folder: {game.get_effective_filemap_path().parent}")
    return profile_dir


def finalize_filegraph_recovery(
    game,
    profile_dir: Path,
    *,
    log_fn: LogFn,
) -> int:
    """Close interrupted journals and catalogue restored runtime folders."""
    from Utils.filegraph.service import FileGraphService

    profile_dir = Path(profile_dir)
    library = FileGraphService.open_library(
        game, profile_dir, log_fn=log_fn)
    session = library.open_profile(profile_dir)
    operations = session.incomplete_operations()
    for operation in operations:
        session.fail_deployment(operation.operation_id)
    if operations:
        log_fn(
            f"Recovered {len(operations)} interrupted deployment "
            "operation(s); the prior committed deployed state remains "
            "authoritative."
        )
    refresh_filegraph_after_restore(
        game, profile_dir, log_fn=log_fn, library=library)
    return len(operations)


def refresh_filegraph_after_restore(
    game,
    profile_dir: Path,
    *,
    log_fn: LogFn,
    library=None,
) -> tuple[str, ...]:
    """Catalogue profile folders that Restore can populate from runtime."""
    from Utils.filegraph.constants import OVERWRITE_NAME, ROOT_FOLDER_NAME
    from Utils.filegraph.service import FileGraphService

    profile_dir = Path(profile_dir)
    try:
        if library is None:
            library = FileGraphService.open_library(
                game, profile_dir, log_fn=log_fn)
    except Exception as exc:
        log_fn(f"WARN: could not refresh restored runtime files in Filegraph: {exc}")
        return ()
    refreshed = []
    for name in (OVERWRITE_NAME, ROOT_FOLDER_NAME):
        try:
            if library.update_mod_from_disk_if_changed(profile_dir, name):
                refreshed.append(name)
        except Exception as exc:
            log_fn(f"WARN: could not refresh {name} in Filegraph: {exc}")
    if refreshed:
        log_fn("Filegraph refreshed after Restore: " + ", ".join(refreshed))
    return tuple(refreshed)


def _fs_id(path: Path) -> "int | None":
    """Return the device id for *path* (or its nearest existing parent).

    Used to detect up-front when the game directory and the mod staging live
    on different filesystems - the single most common cause of hardlink
    deploys silently falling back to copy/symlink.
    """
    p = path
    for _ in range(40):
        try:
            return p.stat().st_dev
        except OSError:
            if p.parent == p:
                return None
            p = p.parent
    return None


def _count_enabled_mods(profile_dir: Path) -> "tuple[int, int]":
    """Return (enabled_mods, separators) from the profile's modlist.txt."""
    try:
        from Utils.mods.modlist import read_modlist
        entries = read_modlist(profile_dir / "modlist.txt")
    except Exception:
        return (0, 0)
    enabled = sum(1 for e in entries if e.enabled and not e.is_separator)
    seps = sum(1 for e in entries if e.is_separator)
    return (enabled, seps)


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _vfs_deploy_active(game) -> bool:
    return bool(
        getattr(game, "vfs_deploy_active", False)
        or getattr(game, "vfs_launch_enabled", False)
    )


def _wine_dll_discovery_executable(game) -> Path | None:
    from Utils.executables.launch import resolve_game_exe

    executable = resolve_game_exe(game)
    if not _vfs_deploy_active(game):
        return executable

    try:
        from Utils.vfs import effective_shadow_root
        view_root = effective_shadow_root(game).resolve(strict=False)
        virtual_executable = game.get_vfs_launch_exe()
        candidate = virtual_executable or executable
        if candidate is None:
            return None
        candidate = Path(candidate).resolve(strict=False)
        try:
            candidate.relative_to(view_root)
            return candidate
        except ValueError:
            game_root = Path(game.get_game_path()).resolve(strict=False)
            relative = candidate.relative_to(game_root)
            mapped = view_root / relative
            return mapped if mapped.is_file() else executable
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return executable


def _log_deploy_context(game, profile: str, profile_dir: Path,
                        deploy_mode: "LinkMode", *, log_fn: LogFn) -> None:
    """Emit a diagnostic header describing the full deploy environment.

    Logged once at the start of every deploy (all games) so a saved log
    contains everything needed to diagnose a failure without re-running:
    app version, game + paths, prefix, staging, deploy mode, profile, mod
    counts, and a same-filesystem check for hardlink viability.
    """
    try:
        from version import __version__ as app_version
    except Exception:
        app_version = "?"

    import platform

    game_root  = _safe(game.get_game_path)
    staging    = _safe(game.get_effective_mod_staging_path)
    filemap    = _safe(game.get_effective_filemap_path)
    data_path  = _safe(game.get_mod_data_path)
    prefix     = _safe(game.get_prefix_path)
    last_dep   = _safe(game.get_last_deployed_profile)
    enabled, seps = _count_enabled_mods(profile_dir)
    vfs_active = _vfs_deploy_active(game)
    method_name = "VFS" if vfs_active else deploy_mode.name

    log_fn("=" * 60)
    log_fn(f"Deploy: {game.name} - profile '{profile}'")
    log_fn(f"  Mod Manager {app_version} on {platform.system()} "
           f"{platform.release()}")
    log_fn(f"  Deploy mode:   {method_name}")
    log_fn(f"  Game path:     {game_root or '(not set)'}")
    if data_path is not None and data_path != game_root:
        log_fn(f"  Mod data dir:  {data_path}")
    if prefix:
        log_fn(f"  Proton prefix: {prefix}")
    log_fn(f"  Staging:       {staging or '(unknown)'}")
    log_fn(f"  Filemap:       {filemap or '(unknown)'}")
    log_fn(f"  Enabled mods:  {enabled}" +
           (f"  ({seps} separator(s))" if seps else ""))
    if last_dep and last_dep != profile:
        log_fn(f"  Last deployed: profile '{last_dep}'")

    from Utils.fs_check import path_fs_diagnostics
    seen_fs_paths: set[str] = set()
    for label, path in (
        ("game", game_root), ("data", data_path), ("staging", staging),
        ("profile", profile_dir), ("prefix", prefix),
    ):
        if not path:
            continue
        path_text = str(path)
        if path_text in seen_fs_paths:
            continue
        seen_fs_paths.add(path_text)
        try:
            detail = path_fs_diagnostics(path)
        except Exception as exc:
            detail = f"probe failed ({type(exc).__name__}: {exc})"
        log_fn(f"  FS {label}: {detail}")

    # Hardlink viability: compare the filesystem of the deploy destination
    # against the staging folder. Different devices ⇒ hardlinks will fall
    # back to symlink/copy. Warn proactively rather than after-the-fact.
    if (not vfs_active and deploy_mode is LinkMode.HARDLINK
            and staging is not None):
        dest = data_path or game_root
        if dest is not None:
            dev_dest = _fs_id(Path(dest))
            dev_stg  = _fs_id(Path(staging))
            if dev_dest is None or dev_stg is None:
                log_fn("  WARNING: hardlink device preflight was inconclusive; "
                       "effective transfer methods will be reported after placement.")
            elif dev_dest != dev_stg:
                log_fn("  WARNING: game and mod staging are on DIFFERENT "
                       "filesystems - hardlinks will fall back to "
                       "symlink/copy (uses extra disk space; symlinks can "
                       "break some games).")
            else:
                log_fn(f"  Hardlink preflight: staging and destination share "
                       f"device {dev_stg}.")

    # Flatpak-sandboxed launchers can't read symlink targets outside their
    # own sandbox - symlinks into host-home staging look broken to the game.
    if not vfs_active and deploy_mode is LinkMode.SYMLINK and game_root:
        _app = flatpak_runtime_app(Path(game_root))
        if _app and (staging is None or flatpak_runtime_app(Path(staging)) != _app):
            log_fn(f"  NOTE: game runs inside the {_app} flatpak - sandbox "
                   f"access to the staging/profile folders is granted "
                   f"automatically so symlinked mods resolve. If mods still "
                   f"don't load, restart the launcher or run: flatpak "
                   f"override --user {_app} --filesystem='{staging}'")
    log_fn("=" * 60)


def flatpak_runtime_app(path: Path) -> "str | None":
    """Return the flatpak app id whose sandbox data dir contains *path*."""
    var_app = Path.home() / ".var" / "app"
    try:
        rel = path.relative_to(var_app)
    except ValueError:
        return None
    return rel.parts[0] if rel.parts else None


def _ensure_flatpak_manager_access(game, *, log_fn: LogFn) -> bool:
    from Utils.environment.sandbox import (
        flatpak_blocked_path_hint,
        grant_flatpak_path_access,
    )

    paths = []
    for getter in (
        game.get_game_path,
        getattr(game, "get_profile_root", None),
        getattr(game, "get_effective_mod_staging_path", None),
        getattr(game, "get_prefix_path", None),
        getattr(game, "get_mod_data_path", None),
    ):
        path = _safe(getter) if callable(getter) else None
        if path is not None and flatpak_blocked_path_hint(path):
            paths.append(Path(path))
    if not paths:
        return True

    ok, grants, error = grant_flatpak_path_access(paths)
    if not ok:
        log_fn("Deploy aborted: Flatpak access could not be granted "
               f"automatically.\n{error}")
        return False
    if not grants:
        return True

    roots = ", ".join(str(path) for path in grants)
    log_fn(f"Granted Amethyst Flatpak access to {roots}.")
    log_fn("Restart Amethyst, then deploy again so the new filesystem access "
           "is present in its sandbox.")
    try:
        from Utils.ui import hooks as ui_hooks
        ui_hooks.warn(
            "Restart Amethyst to finish Flatpak access",
            (f"Amethyst was granted access to:\n\n{roots}\n\nFully close "
             "and restart Amethyst, then deploy again."),
            height=280,
        )
    except Exception:
        pass
    return False


@guard_deployment
@reporting_workflow("deploy")
def _run_deploy_pipeline(
    game,
    profile: str,
    *,
    log_fn: LogFn,
    progress_fn: Optional[ProgressFn] = None,
    root_folder_enabled: bool = True,
    confirm_cet: Optional[Callable[[], bool]] = None,
    confirm_windows_fs: Optional[Callable[[], bool]] = None,
    confirm_downgrade: Optional[Callable[[], bool]] = None,
    do_backup: bool = True,
    on_pre_filemap: Optional[Callable[[], None]] = None,
    timing_origin: "float | None" = None,
    path_load_options=None,
    error_fn: Optional[LogFn] = None,
    validation_error_fn: Optional[LogFn] = None,
) -> bool:
    """Run the standard deploy sequence for *game* / *profile*.

    Parameters
    ----------
    log_fn / progress_fn
        Sinks for human-readable log lines and progress ticks. Callers supply
        thread-safe wrappers when invoked from a worker thread.
    root_folder_enabled
        Honors the Mod List panel's Root_Folder toggle; always True off the GUI.
    confirm_cet
        Optional blocking confirmation prompt (Cyberpunk CET symlink check).
        Return False to abort the deploy. None means "always proceed".
    confirm_windows_fs
        Optional blocking advisory when deploy folders sit on a Windows
        filesystem (NTFS/exFAT - see Utils.fs_check; GH#307). Called before
        any state is touched, so returning False is a clean no-op cancel.
        None means "always proceed".
    confirm_downgrade
        Optional blocking advisory when Fallout 3's exe is the Anniversary
        build FOSE cannot load (see Utils.bethesda.fo3_version). Called before any
        state is touched, so returning False is a clean no-op cancel - the GUI
        returns False when the user opts to open the Downgrade wizard instead.
        None means "always proceed".
    do_backup
        If True, run `create_backup` for the profile dir before deploy.
    on_pre_filemap
        Optional hook fired *after* the profile switch but *before* the
        filemap rebuild. Used by wizards (e.g. BodySlide output redirect)
        to materialize a placeholder mod that needs to be in the filemap.

    Returns True on success, False on user-cancel / error. The active profile
    is always reset to *profile* before returning, even on error.
    """
    timeline = _DeployTimeline(log_fn, timing_origin, force=bool(getattr(game, "tr_game", None)))
    mark_reporting_stage("preflight")
    timeline.mark("pipeline worker entered")
    game_root = game.get_game_path()

    if not _ensure_flatpak_manager_access(game, log_fn=log_fn):
        return False

    mount_err = check_paths_mounted(game)
    if mount_err:
        log_fn(f"Deploy aborted: {mount_err}")
        if error_fn is not None:
            error_fn(mount_err)
        return False

    if confirm_windows_fs is not None and not confirm_windows_fs():
        log_fn("Deploy: cancelled - deploy folders are on a Windows "
               "filesystem (NTFS/exFAT) and the warning was declined.")
        return False

    if confirm_downgrade is not None and not confirm_downgrade():
        log_fn("Deploy: cancelled - Fallout 3 is on the Anniversary Edition "
               "exe (1.7.0.4), which the script extender cannot load.")
        return False

    timeline.mark("preflight and confirmations complete")
    _t_start = timeline.origin
    _filegraph_deployment_started = False

    try:
        ensure_tools = getattr(game, "ensure_game_tools", None)
        if callable(ensure_tools):
            mark_reporting_stage("prepare_game_tools")
            ensure_tools(log_fn=log_fn, progress_fn=progress_fn)
        from Utils.deployment import incremental as _incr
        from Utils.deployment.incremental import IncrementalFallback
        recovery_profile = None
        recovery_operations = ()

        # Restore against the last-deployed profile so runtime files (saves,
        # ShaderCache, etc.) land in *that* profile's overwrite/ folder.
        mark_reporting_stage("inspect_previous_deployment")
        try:
            restored_profile_dir = prepare_restore_profile(
                game, log_fn=log_fn, path_load_options=path_load_options)
        except RestoreIncompleteError as exc:
            missing = missing_restore_paths(game)
            if not missing:
                raise
            log_fn(f"Previous deployment is unavailable: {exc}")
            raise DeploymentValidationError(
                "The previous deployment used locations that are now missing.\n\n"
                + "\n".join(str(path) for path in missing)
                + "\n\nIf a drive is disconnected, reconnect it and deploy again. "
                "Otherwise, run Restore to continue without them, then deploy again."
            ) from exc
        last_deployed = restored_profile_dir.name
        if last_deployed:
            game_root = game.get_game_path()
            try:
                from Utils.filegraph.service import FileGraphService
                recovery_dir = restored_profile_dir
                recovery_library = FileGraphService.open_library(
                    game, recovery_dir, log_fn=log_fn)
                recovery_profile = recovery_library.open_profile(recovery_dir)
                recovery_operations = recovery_profile.incomplete_operations()
                if recovery_operations:
                    log_fn(
                        "Recovering an interrupted deployment before any new "
                        "profile mutation or placement."
                    )
            except Exception as recovery_error:
                raise RuntimeError(
                    "Could not inspect Filegraph deployment recovery state: "
                    f"{recovery_error}"
                ) from recovery_error

        # Profile Group target: reconcile it against its members' current
        # state BEFORE the incremental probe / filemap build so both see the
        # post-reconcile modlist, links and index. Explicit-dir based - the
        # active profile still points at last_deployed for the restore.
        try:
            from Utils.profiles.groups import materialize_if_group
            materialize_if_group(
                game, game.get_profile_root() / "profiles" / profile,
                log_fn=log_fn)
        except Exception as _pg_err:
            log_fn(f"Profile Group reconcile warning: {_pg_err}")
        timeline.mark("recovery inspection and profile-group reconcile complete")

        # Even an unchanged file plan must continue through the handler: load
        # order and game settings can regenerate files outside that plan.
        # Incremental fast path: redeploying the profile that is already
        # deployed with the same link mode → skip the restore and let the
        # standard primitives diff against the previous deploy instead.
        incr_plan = None
        vfs_redeploy = False
        runtime_plugin_states = {}
        new_data_plugins = []
        if last_deployed == profile:
            if getattr(game, "uses_plugins_txt", False):
                from Utils.plugins import read_plugins
                target = game._plugins_txt_target()
                if target is not None:
                    runtime_plugin_states = {
                        entry.name.lower(): entry.enabled
                        for entry in read_plugins(
                            target, star_prefix=game.plugins_use_star_prefix)
                    }
            if progress_fn is not None:
                progress_fn(0, 0, "Inspecting the current deployment…")
            probe_mode = (
                game.get_deploy_mode()
                if hasattr(game, "get_deploy_mode")
                else LinkMode.HARDLINK
            )
            incr_plan = _incr.plan_incremental(
                game, profile, probe_mode, recovery_profile, log_fn=log_fn)
            if incr_plan is not None:
                new_data_plugins = _incr.new_data_plugins(incr_plan)
                if new_data_plugins:
                    log_fn("New unmanaged Data plugins require runtime capture "
                           "before deployment: " + ", ".join(new_data_plugins))
                    incr_plan = None
            if incr_plan is None and not new_data_plugins:
                vfs_redeploy = _incr.plan_vfs_redeploy(
                    game, profile, log_fn=log_fn)
        timeline.mark(
            "incremental eligibility and deployed-state projection complete",
            work="DB I/O + CPU")
        restore_completed = False
        if incr_plan is not None:
            log_fn("Incremental deploy: existing deployment reused - "
                   "skipping restore.")
            # swap_launcher (end of pipeline) backs up the *current* launcher
            # over <stem>.bak.  Without the full restore that current file is
            # the script-extender copy from the last deploy, which would
            # clobber the vanilla backup.  Undo the swap now; it is re-applied
            # after the deploy as usual.
            if hasattr(game, "_restore_launcher"):
                try:
                    game._restore_launcher(log_fn)
                except Exception as exc:
                    log_fn(f"  WARN: launcher un-swap failed: {exc}")
            timeline.mark("incremental deployment retained; launcher prepared")
        elif vfs_redeploy:
            log_fn("Incremental VFS deploy: existing private view retained - "
                   "skipping restore.")
            timeline.mark("incremental VFS deployment retained")
        elif recovery_operations and not hasattr(game, "restore"):
            raise RestoreIncompleteError(
                "An interrupted deployment requires recovery, but this game "
                "handler does not provide Restore."
            )
        elif ((recovery_operations or new_data_plugins
               or getattr(game, "restore_before_deploy", True))
              and hasattr(game, "restore")):
            mark_reporting_stage("restore_previous_deployment")
            try:
                if progress_fn is not None:
                    game.restore(log_fn=log_fn, progress_fn=progress_fn)
                else:
                    game.restore(log_fn=log_fn)
                restore_completed = True
            except RestoreIncompleteError:
                # Recovery state is still authoritative. Never place another
                # deployment over files/backups which Restore could not clear.
                raise
            except RuntimeError as restore_err:
                if recovery_operations or new_data_plugins or game.get_deploy_active():
                    raise RestoreIncompleteError(
                        "Required deployment restore did not complete: "
                        f"{restore_err}"
                    ) from restore_err
                # Expected on first deploy / unconfigured paths; the deploy
                # steps have their own leftover-deploy guards, so continue -
                # but never hide the failure from the log.
                log_fn(f"Restore before deploy failed: {restore_err} - continuing.")
            timeline.mark("pre-deploy restore complete", work="FS I/O")
        else:
            timeline.mark("pre-deploy restore not required")
        last_root_folder_dir = game.get_effective_root_folder_path()
        if root_deployment_present(last_root_folder_dir) and game_root:
            # The persisted root-deploy identity lets restore remove a leftover
            # root payload under Data/ without risking the vanilla file that
            # Data_Core may just have restored at the same path.  This runs
            # against the last-deployed profile before switching to the target.
            restore_root_folder_for_game(
                game,
                root_folder_dir=last_root_folder_dir,
                game_root=game_root,
                log_fn=log_fn,
            )
        if recovery_operations:
            if recovery_profile is None:
                raise RestoreIncompleteError(
                    "Interrupted deployment recovery lost its catalog session."
                )
            for operation in recovery_operations:
                recovery_profile.fail_deployment(operation.operation_id)
            log_fn(
                f"Recovered {len(recovery_operations)} interrupted "
                "deployment operation(s); the prior committed deployed state "
                "remains authoritative."
            )
        refresh_filegraph_after_restore(
            game, restored_profile_dir, log_fn=log_fn)
        if restore_completed:
            mark_reporting_stage("clear_deployment_state")
            game.clear_deploy_active()
        timeline.mark(
            "root cleanup and recovery finalization complete", work="FS I/O")

        # Switch to the target profile before filemap + deploy.
        mark_reporting_stage("reconcile_target_profile")
        game.set_active_profile_dir(
            game.get_profile_root() / "profiles" / profile
        )
        # Reload so the deploy uses the target profile's path overrides.
        game.load_paths(**(path_load_options or {}))
        game_root = game.get_game_path()

        deploy_preflight = getattr(game, "deployment_preflight_error", None)
        if callable(deploy_preflight):
            preflight_error = deploy_preflight()
            if preflight_error:
                message = str(preflight_error)
                log_fn(f"Deploy aborted: {message}")
                if error_fn is not None:
                    error_fn(message)
                return False

        if on_pre_filemap is not None:
            on_pre_filemap()

        prepare_staging = getattr(game, "prepare_mod_staging", None)
        staging_changed = (prepare_staging(
            game.get_effective_mod_staging_path(), log_fn)
            if callable(prepare_staging) else False)

        # Open/reconcile the required native catalog and pin the generation
        # that every deploy handler below will consume. No legacy map is built
        # or refreshed here.
        if progress_fn is not None:
            progress_fn(0, 0, "Reconciling the selected profile…")
        from Utils.filegraph.service import FileGraphService
        profile_dir = game.get_profile_root() / "profiles" / profile
        filegraph_library = FileGraphService.open_library(
            game, profile_dir, log_fn=log_fn)
        if (on_pre_filemap is not None or staging_changed
                or getattr(game, "filegraph_refresh_before_deploy", False)):
            # The hook is a manager-owned staging mutation (wizard output), so
            # update the catalog immediately rather than waiting for Refresh.
            filegraph_library.refresh(profile_dir)
        else:
            filegraph_library.ensure_ready(profile_dir)
        filegraph_profile = filegraph_library.open_profile(profile_dir)
        filegraph_profile.ensure_reconciled(
            operation_hint={"kind": "deployment"})
        filegraph_generation = filegraph_profile.snapshot().generation
        timeline.mark(
            "target profile load and Filegraph reconcile complete",
            work="DB I/O + CPU")

        if confirm_cet is not None and not confirm_cet():
            log_fn("Deploy: cancelled - CET requires Hardlink mode.")
            return False

        if do_backup:
            try:
                create_backup(profile_dir, log_fn)
            except Exception as backup_err:
                log_fn(f"Backup skipped: {backup_err}")
        timeline.mark("profile backup complete", work="FS I/O")

        from Utils.plugins.sync import sync_overwrite_plugins
        if sync_overwrite_plugins(
                game, profile_dir, filegraph_profile.snapshot(),
                enabled_states=runtime_plugin_states, log_fn=log_fn):
            filegraph_profile.ensure_reconciled(
                operation_hint={"kind": "deployment"})
            filegraph_generation = filegraph_profile.snapshot().generation

        deploy_mode = (
            game.get_deploy_mode()
            if hasattr(game, "get_deploy_mode")
            else LinkMode.HARDLINK
        )
        from Utils.filegraph.deploy import begin as begin_filegraph_deployment
        from Utils.filegraph.deploy import missing_source, validate_destination_paths
        from Utils.filegraph.models import FileGraphStale
        mark_reporting_stage("plan_deployment")
        if progress_fn is not None:
            progress_fn(0, 0, "Building the deployment plan…")

        refreshed_missing_sources = False

        def begin_validated_deployment():
            nonlocal filegraph_generation, refreshed_missing_sources
            # The catalog can only be refreshed before reserving the deployment journal.
            while True:
                plan = filegraph_profile.build_deployment_plan(filegraph_generation)
                if progress_fn is not None:
                    progress_fn(0, 0, "Checking deployment sources…")
                missing = missing_source(plan, root_folder_enabled=root_folder_enabled)
                if missing is None:
                    break
                if refreshed_missing_sources:
                    raise RuntimeError(
                        f"Deployment source is still missing after refreshing the modlist: {missing}")
                refreshed_missing_sources = True
                staging = game.get_effective_mod_staging_path()
                if not staging.is_dir():
                    raise RuntimeError(f"Mod staging folder is unavailable: {staging}")
                log_fn(f"Deployment source missing: {missing}. "
                       "Refreshing the modlist and rebuilding the deployment plan.")
                if progress_fn is not None:
                    progress_fn(0, 0, "Refreshing modlist after external file changes…")
                from Utils.mods.modlist import sync_modlist_with_mods_folder
                sync_modlist_with_mods_folder(profile_dir / "modlist.txt", staging)
                filegraph_library.refresh(profile_dir)
                filegraph_profile.ensure_reconciled(
                    operation_hint={"kind": "deployment"})
                filegraph_generation = filegraph_profile.snapshot().generation
            validate_destination_paths(plan, root_folder_enabled=root_folder_enabled)
            validate_plan = getattr(game, "validate_deployment_plan", None)
            if callable(validate_plan):
                validate_plan(
                    plan,
                    root_folder_enabled=root_folder_enabled,
                )
            validate_snapshot = getattr(game, "validate_deployment_snapshot", None)
            if callable(validate_snapshot):
                snapshot = filegraph_profile.snapshot()
                if snapshot.generation != plan.generation:
                    raise FileGraphStale("Profile changed during deployment validation.")
                validate_snapshot(snapshot, plan=plan, adapter=filegraph_profile.adapter)
            return begin_filegraph_deployment(
                filegraph_profile, filegraph_generation,
                deploy_mode.name.lower())

        try:
            active_deployment = begin_validated_deployment()
        except FileGraphStale:
            log_fn(
                "Profile changed before deployment reserved its generation; "
                "reconciling once more."
            )
            if progress_fn is not None:
                progress_fn(0, 0, "Profile changed; rebuilding the plan…")
            filegraph_profile.ensure_reconciled(
                operation_hint={"kind": "deployment"})
            filegraph_generation = filegraph_profile.snapshot().generation
            active_deployment = begin_validated_deployment()
        _filegraph_deployment_started = True

        if incr_plan is not None:
            incremental_error = None
            if incr_plan.mode is not deploy_mode:
                incremental_error = "link mode changed after profile switch"
            else:
                try:
                    _incr.bind_deployment_plan(
                        incr_plan,
                        active_deployment.plan,
                    )
                except IncrementalFallback as bind_error:
                    incremental_error = str(bind_error)
            if incremental_error is not None:
                log_fn(
                    "Incremental deploy unavailable after reconciliation "
                    f"({incremental_error}); restoring the full deployment."
                )
                incr_plan = None
                try:
                    if progress_fn is not None:
                        game.restore(log_fn=log_fn, progress_fn=progress_fn)
                    else:
                        game.restore(log_fn=log_fn)
                except RestoreIncompleteError:
                    raise
                except RuntimeError as restore_err:
                    log_fn(
                        f"Restore before deploy failed: {restore_err} - "
                        "continuing."
                    )
        timeline.mark(
            "deployment plan built and recovery journal started",
            work="DB I/O + CPU")
        # Games launched by a flatpak launcher (Heroic flatpak et al.) run in
        # its sandbox and can't follow symlinks whose targets aren't mounted
        # there - grant staging/profile access up front (GH#275).
        try:
            from Utils.flatpak.sandbox import (
                ensure_launcher_handoff_access,
                ensure_symlink_target_access,
            )
            ensure_symlink_target_access(
                game,
                game_root=Path(game_root) if game_root else None,
                staging=_safe(game.get_effective_mod_staging_path),
                profile_dir=profile_dir,
                log_fn=log_fn,
            )
            ensure_launcher_handoff_access(game, log_fn=log_fn)
        except Exception as exc:
            log_fn(f"  WARN: flatpak sandbox access check failed: {exc}")

        _log_deploy_context(game, profile, profile_dir, deploy_mode,
                            log_fn=log_fn)
        timeline.mark(
            "filesystem/sandbox deployment preparation complete", work="FS I/O")

        def _run_game_deploy():
            from Utils.deployment.vortex_deploy import restore_routes, deploy_routes, validate_routes
            validate_routes(game)
            restore_routes(game, log_fn)
            if progress_fn is not None:
                game.deploy(log_fn=log_fn, profile=profile,
                            progress_fn=progress_fn, mode=deploy_mode)
            else:
                game.deploy(log_fn=log_fn, profile=profile, mode=deploy_mode)
            if not getattr(game, "vfs_launch_enabled", False):
                deploy_routes(game, deploy_mode, log_fn)

        from Utils.mods.files import excluded_raw_by_mod
        from Utils.deployment.shared import set_deploy_excluded_raw

        # Defer the handler's end-of-deploy game-root snapshot: the pipeline
        # writes it once after the root-folder files land (below), instead of
        # the handler walking the game root now and the pipeline walking it
        # again for the refresh.
        game.begin_deferred_runtime_snapshot()
        # Handlers also need this toggle when checking root payload ownership.
        game._pipeline_root_folder_enabled = bool(root_folder_enabled)
        try:
            mark_reporting_stage("record_deployment_state")
            method_name = "VFS" if _vfs_deploy_active(game) else deploy_mode.name
            game.save_last_deployed_profile(profile, deploy_mode=method_name)
            # Source resolution must never pick a disabled variant when two
            # staged files collapse onto one filemap key. Set inside the try so
            # the finally always clears it - a leak would follow into restore.
            set_deploy_excluded_raw(excluded_raw_by_mod(profile_dir) or None)
            from Utils.filegraph.deploy import mark_phase as mark_deploy_phase
            mark_deploy_phase("backing_up")
            mark_reporting_stage("deploy_game_files")
            if incr_plan is not None:
                _incr.activate(incr_plan)
                try:
                    _run_game_deploy()
                except IncrementalFallback as fb:
                    _incr.deactivate()
                    incr_plan = None
                    log_fn(f"Incremental deploy fell back to the full path: {fb}")
                    # restore_data_core recovers any partially-diffed Data/,
                    # then the classic full deploy runs.  Same profile, so no
                    # profile switch is needed around the restore.
                    try:
                        mark_reporting_stage("restore_previous_deployment")
                        if progress_fn is not None:
                            game.restore(log_fn=log_fn, progress_fn=progress_fn)
                        else:
                            game.restore(log_fn=log_fn)
                    except RestoreIncompleteError:
                        raise
                    except RuntimeError as restore_err:
                        log_fn(f"Restore before deploy failed: {restore_err} "
                               f"- continuing.")
                    mark_reporting_stage("deploy_game_files")
                    _run_game_deploy()
                finally:
                    _incr.deactivate()
            else:
                _run_game_deploy()
        finally:
            set_deploy_excluded_raw(None)
            try:
                delattr(game, "_pipeline_root_folder_enabled")
            except AttributeError:
                pass
            (generic_snapshot_requested,
             direct_snapshot_requests) = game.end_deferred_runtime_snapshot()
        timeline.mark(
            "game handler filesystem deployment complete",
            work="FS I/O + CPU")

        from Utils.filegraph.deploy import mark_phase as mark_deploy_phase
        mark_deploy_phase("post_deploy")
        mark_reporting_stage("finish_deployment")

        method_name = (
            "VFS" if _vfs_deploy_active(game)
            else deploy_mode.name
        )
        game.save_last_deployed_profile(profile, deploy_mode=method_name)
        timeline.mark(
            "deployed-profile marker complete",
            work="FS I/O")

        target_rf = game.get_effective_root_folder_path()
        root_deploy_path = getattr(game, "get_root_deploy_path", game.get_game_path)()
        no_symlink_files = getattr(game, "root_deploy_no_symlink_files", frozenset())
        rf_allowed = (
            getattr(game, "root_folder_deploy_enabled", True)
            and not getattr(game, "virtualizes_game_root", False)
        )

        # Step A: shared Root_Folder must run first - its log file is what
        # Step B's root-flagged-mods deploy merges into.
        if rf_allowed and root_folder_enabled and target_rf.is_dir() and root_deploy_path:
            count = deploy_root_folder(
                target_rf, root_deploy_path, mode=deploy_mode, log_fn=log_fn,
                no_symlink_files=no_symlink_files,
            )
            if count:
                log_fn("Root Folder: transferred files to game root.")

        # rf_allowed=False means this game never writes into the game folder at
        # all (its mods are served by an external loader), so per-mod root-flagged
        # files must be skipped too - not just the shared Root_Folder above.
        if root_deploy_path and rf_allowed:
            filemap_root_path = (
                game.get_effective_filemap_path().parent / "filemap_root.txt"
            )
            staging = game.get_effective_mod_staging_path()
            strip = getattr(game, "mod_folder_strip_prefixes", None)
            per_mod_strip = load_per_mod_strip_prefixes(profile_dir)
            rf_count = deploy_root_flagged_mods(
                filemap_root_path, root_deploy_path, staging,
                mode=deploy_mode, strip_prefixes=strip,
                per_mod_strip_prefixes=per_mod_strip or None,
                excluded_raw=excluded_raw_by_mod(profile_dir) or None,
                log_fn=log_fn,
                no_symlink_files=no_symlink_files,
            )
            if rf_count:
                log_fn(f"Root-flagged mods: {rf_count} file(s) deployed to game root.")

            # Wine path-lookup optimisation (GH#374): empty stubs for
            # directories the engine probes but that never exist, then
            # case-variant aliases so its case-mismatched lookups hit Wine's
            # exact-case fast path instead of scanning a whole directory.
            # Stubs first so the alias pass gives them their case variants.
            # Before the snapshot refresh so both are recorded as
            # deploy-time state, never runtime files.  With the setting off,
            # deploy removes what it previously created so toggling it
            # cleans up without waiting for a restore.
            alias_dirs = getattr(game, "case_alias_dirs", None)
            stub_dirs = getattr(game, "probe_stub_dirs", None)
            if alias_dirs or stub_dirs:
                from Utils.deployment.shared import (create_probe_stub_dirs,
                                                 deploy_case_alias_links,
                                                 remove_case_alias_links,
                                                 remove_probe_stub_dirs)
                try:
                    if getattr(game, "case_alias_links", True):
                        create_probe_stub_dirs(Path(game_root), stub_dirs,
                                               log_fn=log_fn)
                        deploy_case_alias_links(Path(game_root), alias_dirs,
                                                log_fn=log_fn)
                    else:
                        remove_case_alias_links(Path(game_root), alias_dirs,
                                                log_fn=log_fn)
                        remove_probe_stub_dirs(Path(game_root), stub_dirs,
                                               log_fn=log_fn)
                except Exception as exc:
                    log_fn(f"  WARN: Wine path-lookup optimisation failed: {exc}")
        timeline.mark(
            "root files and path-lookup aliases complete", work="FS I/O")

        # Write runtime snapshots now that every game-root mutation has landed.
        # Direct requests carry their own roots and destinations, so flush them
        # even when the pipeline's generic game_root value is unavailable.
        snapshot_requests = list(direct_snapshot_requests)
        try:
            snapshot_path = (
                game.get_effective_filemap_path().parent / _FILEMAP_SNAPSHOT_NAME
            )
            # BaseGame requests use the handler-derived default path/exclusions.
            # The existing-file check preserves refresh behavior for older state.
            if generic_snapshot_requested or (
                    game_root and snapshot_path.is_file()):
                generic_root = game.get_game_path()
                if generic_root:
                    snapshot_requests.insert(0, (
                        Path(generic_root), snapshot_path, log_fn,
                        game.runtime_snapshot_exclude_dirs(),
                    ))
        except Exception as exc:
            log_fn(f"WARN: could not prepare generic deploy snapshot: {exc}")
        try:
            from Utils.deployment.shared import _flush_deferred_deploy_snapshots
            # Direct requests follow the generic one in the collection, so an
            # explicit handler request wins if both target the same path.
            _flush_deferred_deploy_snapshots(snapshot_requests)
        except Exception as exc:
            log_fn(f"WARN: could not refresh deploy snapshot: {exc}")
        timeline.mark("runtime snapshots complete", work="FS I/O")

        # Launcher swap last so SE/SKSE/etc. dlls are present first.
        if hasattr(game, "swap_launcher"):
            game.swap_launcher(log_fn)

        try:
            game.post_deploy(log_fn=log_fn)
        except Exception as pd_err:
            if getattr(game, "post_deploy_failure_is_fatal", False):
                raise
            log_fn(f"post_deploy warning: {pd_err}")

        pfx = game.get_prefix_path()
        if pfx and pfx.is_dir():
            game_exe = _wine_dll_discovery_executable(game)
            discovered = discover_adjacent_dll_overrides(
                game_exe, log_fn=log_fn)
            if discovered:
                log_fn(
                    f"Wine DLL overrides: detected {len(discovered)} DLL(s) "
                    f"beside {game_exe.name}."
                )
            deploy_game_wine_dll_overrides(
                game.name,
                pfx,
                game.wine_dll_overrides,
                discovered_overrides=discovered,
                log_fn=log_fn,
            )

        # External launchers retain one short per-game script. Refresh it after
        # every successful deploy (including silent Play/wizard deployments),
        # so an AppImage upgrade or moved source checkout cannot leave stale
        # implementation details hidden in the launcher's saved settings.
        try:
            from Utils.launchers.handoff import refresh_launch_handoff_script
            refresh_launch_handoff_script(game, log_fn=log_fn)
        except Exception as handoff_err:
            log_fn(f"Launcher handoff warning: {handoff_err}")
        timeline.mark(
            "launcher, post-deploy, and Wine configuration complete",
            work="FS I/O")

        if incr_plan is not None:
            _tag = " (incremental)"
        elif vfs_redeploy:
            _tag = " (incremental VFS rebuild)"
        else:
            _tag = ""
        from Utils.filegraph.deploy import finish as finish_filegraph_deployment
        mark_reporting_stage("commit_deployment")
        finish_filegraph_deployment(success=True)
        _filegraph_deployment_started = False
        timeline.mark(
            "Filegraph deployed state committed", work="DB I/O + CPU")
        log_fn(f"Deploy finished OK in {time.perf_counter() - _t_start:.1f}s "
               f"- profile '{profile}'.{_tag}")
        if progress_fn is not None and getattr(game, "tr_game", None):
            try:
                progress_fn(100, 100, "Deployment complete")
            except Exception:
                pass
        return True
    except Exception as e:
        if isinstance(e, DeploymentValidationError) and not _filegraph_deployment_started:
            timeline.mark("deployment blocked by validation")
            log_fn(f"Deploy blocked: {e}")
            callback = validation_error_fn or error_fn
            if callback is not None:
                callback(str(e))
            return False
        failure = (Failure.DEPLOY_RECOVERY
                   if _filegraph_deployment_started or isinstance(
                       e, (RestoreIncompleteError, FileGraphRecoveryRequired))
                   else Failure.DEPLOY)
        busy = is_filegraph_lock_contention(e)
        reason = ""
        report_error = e
        if _filegraph_deployment_started:
            try:
                from Utils.filegraph.deploy import finish as finish_filegraph_deployment
                finish_filegraph_deployment(success=False)
            except Exception as journal_error:
                log_fn(f"Deployment recovery journal warning: {journal_error}")
                reason = "journal_update_failed"
                if busy:
                    report_error = journal_error
            _filegraph_deployment_started = False
        if busy:
            timeline.mark("deployment blocked by mod library lock")
            log_fn(f"Deploy warning: {e}")
        else:
            timeline.mark("deployment failed")
            log_fn(f"Deploy FAILED after {time.perf_counter() - _t_start:.1f}s: "
                   f"{e}\n{traceback.format_exc()}")
        if reason or not isinstance(e, (OperationCancelled, FileGraphCancelled, InterruptedError)):
            report_failure(failure, game=game,
                           reason=reason, error=report_error)
        if error_fn is not None:
            error_fn(str(e))
        return False
    finally:
        game.set_active_profile_dir(
            game.get_profile_root() / "profiles" / profile
        )
        game.load_paths(**(path_load_options or {}))
        timeline.mark("active profile paths restored; worker complete")


@operation_event("deploy")
@reporting_workflow("deploy")
def run_deploy_pipeline(
    game,
    profile: str,
    *,
    log_fn: LogFn,
    progress_fn: Optional[ProgressFn] = None,
    root_folder_enabled: bool = True,
    confirm_cet: Optional[Callable[[], bool]] = None,
    confirm_windows_fs: Optional[Callable[[], bool]] = None,
    confirm_downgrade: Optional[Callable[[], bool]] = None,
    do_backup: bool = True,
    on_pre_filemap: Optional[Callable[[], None]] = None,
    timing_origin: "float | None" = None,
    operation_owner: "str | None" = None,
    raise_busy: bool = False,
    error_fn: Optional[LogFn] = None,
    validation_error_fn: Optional[LogFn] = None,
) -> bool:
    """Run the standard deployment under the shared operation lock."""
    from Utils.operations import OperationBusy, acquire_game_operation

    mark_reporting_stage("acquire_operation_lock")
    try:
        lease = acquire_game_operation(
            game, "deploy", owner=operation_owner or "deploy", wait_for_registry=True)
        lease.acquire()
    except OperationBusy as exc:
        if raise_busy:
            raise
        log_fn(f"Deploy failed: {exc}")
        if error_fn is not None:
            error_fn(str(exc))
        return False
    except OSError as exc:
        message = f"Deploy aborted: could not acquire the operation lock: {exc}"
        record_reporting_warning(message)
        report_failure(Failure.DEPLOY, game=game,
                       reason="operation_lock", workflow="deploy", stage="acquire_operation_lock", error=exc)
        if raise_busy:
            raise
        log_fn(message)
        if error_fn is not None:
            error_fn(f"Could not acquire the operation lock: {exc}")
        return False
    try:
        from Utils.games.instances import InstanceError, validate_paths
        from copy import copy
        mark_reporting_stage("load_profile_paths")
        try:
            selected = copy(game)
            selected.set_active_profile_dir(None)
            selected.load_paths(read_only=True, prefix_fallback=False)
            selected.set_active_profile_dir(selected.get_profile_root() / "profiles" / profile)
            selected.load_paths(read_only=True, prefix_fallback=False)
        except OSError as exc:
            record_reporting_warning("Deploy profile path load failed", exc)
            report_failure(Failure.DEPLOY, game=game,
                           reason="profile_paths", workflow="deploy", stage="load_profile_paths", error=exc)
            raise
        try:
            validate_paths(selected)
        except InstanceError as exc:
            if raise_busy:
                raise
            log_fn(f"Deploy aborted: {exc}")
            if error_fn is not None:
                error_fn(str(exc))
            return False
        return with_deploy_hooks(game, profile, log_fn, lambda: _run_deploy_pipeline(
            game,
            profile,
            log_fn=log_fn,
            progress_fn=progress_fn,
            root_folder_enabled=root_folder_enabled,
            confirm_cet=confirm_cet,
            confirm_windows_fs=confirm_windows_fs,
            confirm_downgrade=confirm_downgrade,
            do_backup=do_backup,
            on_pre_filemap=on_pre_filemap,
            timing_origin=timing_origin,
            error_fn=error_fn,
            validation_error_fn=validation_error_fn,
        ))
    finally:
        lease.release()


@reporting_workflow("restore")
def _run_restore_pipeline(
    game,
    profile: str,
    *,
    log_fn: LogFn,
    progress_fn: Optional[ProgressFn] = None,
    recovery_profile_dir: Path | None = None,
    path_load_options=None,
    use_recorded_paths: bool = False,
    missing_paths: tuple[Path, ...] = (),
) -> bool:
    started = time.perf_counter()
    ok = False
    failure = None
    try:
        restore = getattr(game, "restore", None)
        if not callable(restore):
            log_fn(f"Restore failed: {game.name} does not support restore.")
            return False

        mark_reporting_stage("prepare_restore_profile")
        recovery_profile_dir = prepare_restore_profile(
            game, profile_dir=recovery_profile_dir, log_fn=log_fn,
            path_load_options=path_load_options, fallback_profile=profile,
            use_recorded_paths=use_recorded_paths, missing_paths=missing_paths)
        game_root = game.get_game_path()
        missing_installation = (
            MissingInstallation(game, missing_paths, log_fn)
            if missing_paths else None)
        mark_reporting_stage("restore_game_files")
        with missing_installation.activate() if missing_installation is not None else nullcontext():
            options = {"progress_fn": progress_fn} if progress_fn is not None else {}
            if restore(log_fn=log_fn, **options) is False:
                raise RuntimeError("The game's restore operation did not complete.")

            if missing_installation is not None:
                from Utils.vfs import cleanup_deployment, has_deployment_state

                if has_deployment_state(game):
                    cleanup_deployment(game, preserve_upper=True, log_fn=log_fn)
                archive_if_missing(game_root, game.get_effective_filemap_path().parent
                                   / _FILEMAP_SNAPSHOT_NAME)
            root_folder_dir = game.get_effective_root_folder_path()
            if game_root and (root_deployment_present(root_folder_dir)
                              or missing_installation is not None):
                restore_root_folder_for_game(
                    game, root_folder_dir=root_folder_dir, game_root=game_root, log_fn=log_fn)
        mark_reporting_stage("finalize_recovery_journal")
        finalize_filegraph_recovery(
            game, recovery_profile_dir, log_fn=log_fn)
        clear_deploy_active = getattr(game, "clear_deploy_active", None)
        if missing_installation is not None:
            missing_installation.finish()
        elif callable(clear_deploy_active):
            mark_reporting_stage("clear_deployment_state")
            clear_deploy_active()
        ok = True
    except Exception as exc:
        failure = exc
        if is_filegraph_lock_contention(exc):
            log_fn(f"Restore warning: {exc}")
        else:
            log_fn(
                f"Restore FAILED after {time.perf_counter() - started:.1f}s: "
                f"{exc}\n{traceback.format_exc()}"
            )
    finally:
        try:
            game.set_active_profile_dir(
                game.get_profile_root() / "profiles" / profile)
            game.load_paths(**(path_load_options or {}))
        except Exception as exc:
            log_fn(f"Restore profile reset warning: {exc}")
            if failure is None or is_filegraph_lock_contention(failure):
                mark_reporting_stage("reset_active_profile")
                failure = exc
            ok = False

    if failure is not None and not isinstance(failure, (OperationCancelled, FileGraphCancelled, InterruptedError)):
        report_failure(Failure.RESTORE, game=game, error=failure)

    if ok:
        log_fn(
            f"Restore finished OK in {time.perf_counter() - started:.1f}s.")
    return ok


@operation_event("restore")
@reporting_workflow("restore")
def run_restore_pipeline(
    game,
    profile: str,
    *,
    log_fn: LogFn,
    progress_fn: Optional[ProgressFn] = None,
    recovery_profile_dir: Path | None = None,
    operation_owner: "str | None" = None,
    raise_busy: bool = False,
    use_recorded_paths: bool = False,
    missing_paths: tuple[Path, ...] = (),
) -> bool:
    """Run the standard restore under the shared operation lock."""
    from Utils.operations import OperationBusy, acquire_game_operation

    if missing_paths:
        if missing_restore_paths(game) != missing_paths:
            log_fn("Restore aborted: the missing deployment locations changed. Run Restore again.")
            return False
        use_recorded_paths = True
    try:
        if use_recorded_paths:
            mark_reporting_stage("prepare_recorded_paths")
            from copy import copy
            game = copy(game)
            _apply_recorded_restore_paths(game, missing_paths=missing_paths)
        mark_reporting_stage("acquire_operation_lock")
        lease = acquire_game_operation(
            game, "restore", owner=operation_owner or "restore", wait_for_registry=True)
        lease.acquire()
    except OperationBusy as exc:
        if raise_busy:
            raise
        log_fn(f"Restore failed: {exc}")
        return False
    except OSError as exc:
        message = f"Restore aborted: could not acquire the operation lock: {exc}"
        record_reporting_warning(message)
        report_failure(Failure.RESTORE, game=game,
                       reason="operation_lock", workflow="restore", stage="acquire_operation_lock", error=exc)
        if raise_busy:
            raise
        log_fn(message)
        return False
    except RestoreIncompleteError as exc:
        record_reporting_warning("Restore recovery preparation failed", exc)
        report_failure(Failure.RESTORE, game=game,
                       reason="recovery_preparation", workflow="restore", stage="prepare_restore_profile", error=exc)
        log_fn(f"Restore aborted: {exc}")
        return False
    try:
        return _run_restore_pipeline(
            game, profile, log_fn=log_fn, progress_fn=progress_fn,
            recovery_profile_dir=recovery_profile_dir,
            use_recorded_paths=use_recorded_paths,
            missing_paths=missing_paths,
            path_load_options={"read_only": True, "prefix_fallback": False}
            if use_recorded_paths else None)
    finally:
        lease.release()
