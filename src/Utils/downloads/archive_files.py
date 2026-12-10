from __future__ import annotations

import errno
import os
import shutil
import stat
import tempfile
from pathlib import Path

from Utils.atomic_write import rename_new


SIDECAR_SUFFIXES = (".fileid", ".nexus.json", ".thunderstore.json",
                    ".hexium.json", ".modio.json", ".tool.json", ".plugin.json")
_LINK_UNSUPPORTED = {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS}


class ArchiveOperationError(RuntimeError):
    def __init__(self, name, message, details=None):
        super().__init__(message)
        self.name = name
        self.details = details or {}


def archive_paths(path: Path) -> list[Path]:
    return [path, *(path.with_suffix(path.suffix + suffix)
                    for suffix in SIDECAR_SUFFIXES)]


def file_token(path: Path, *, required: bool, allow_symlinks=False) -> list[int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not required:
            return None
        raise ArchiveOperationError("archive_not_found",
                       "The selected archive is no longer available.",
                       {"path": str(path)})
    except OSError as exc:
        raise ArchiveOperationError("resource_unavailable",
                       "Could not inspect an archive file.",
                       {"path": str(path), "reason": str(exc)}) from exc
    if not (stat.S_ISREG(info.st_mode) or (allow_symlinks and stat.S_ISLNK(info.st_mode))):
        raise ArchiveOperationError("unsafe_archive",
                       "The archive or its sidecar is not a regular file.",
                       {"path": str(path)})
    return [info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns]


def plan_move(source: Path, target: Path, *, allow_symlinks=False) -> dict:
    source_paths = archive_paths(source)
    target_paths = archive_paths(target)
    source_tokens = [file_token(path, required=index == 0, allow_symlinks=allow_symlinks)
                     for index, path in enumerate(source_paths)]
    same_location = source == target or (allow_symlinks and source.resolve() == target.resolve())
    target_tokens = (source_tokens if same_location else
                     [file_token(path, required=False, allow_symlinks=allow_symlinks)
                      for path in target_paths])
    return {"source_paths": source_paths, "target_paths": target_paths,
            "source_tokens": source_tokens, "target_tokens": target_tokens,
            "same_location": same_location, "allow_symlinks": allow_symlinks}


def move_collisions(entry: dict) -> list[str]:
    if entry["same_location"]:
        return []
    return [str(path) for path, token in zip(entry["target_paths"], entry["target_tokens"])
            if token is not None]


def remove_archive(path, sidecars, token, sidecar_tokens, *, allow_symlinks=False):
    from Nexus.nexus_download import delete_archive_and_sidecar

    if (file_token(path, required=True, allow_symlinks=allow_symlinks) != token
            or [file_token(sidecar, required=False, allow_symlinks=allow_symlinks)
                for sidecar in sidecars] != sidecar_tokens):
        raise ArchiveOperationError("download_removal_plan_changed",
                       "An archive changed during removal.",
                       {"path": str(path)})
    delete_archive_and_sidecar(path)
    remaining = [str(item) for item in (path, *sidecars)
                 if item.exists() or item.is_symlink()]
    if remaining:
        raise ArchiveOperationError("download_remove_failed",
                       "Could not remove an archive and all its sidecars.",
                       {"incomplete_archive": str(path),
                        "remaining": remaining})


def _stage_copy(source: Path, target: Path, expected: list[int]) -> Path:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = None
    staged = None
    try:
        descriptor = os.open(source, flags)
        info = os.fstat(descriptor)
        current = [info.st_dev, info.st_ino, info.st_mode, info.st_size,
                   info.st_mtime_ns, info.st_ctime_ns]
        if current != expected:
            raise ArchiveOperationError("download_move_plan_changed",
                           "An archive changed while preparing its move.",
                           {"path": str(source)})
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=".amm-move-", dir=target.parent,
            delete=False,
        ) as output:
            staged = Path(output.name)
            with os.fdopen(descriptor, "rb") as input_file:
                descriptor = None
                shutil.copyfileobj(input_file, output)
                if os.fstat(input_file.fileno()).st_size != expected[3]:
                    raise ArchiveOperationError("download_move_plan_changed",
                                   "An archive changed during copying.",
                                   {"path": str(source)})
            output.flush()
            os.fsync(output.fileno())
            os.fchmod(output.fileno(), stat.S_IMODE(expected[2]) & 0o777)
        os.utime(staged, ns=(info.st_atime_ns, info.st_mtime_ns))
        if file_token(source, required=False) != expected:
            raise ArchiveOperationError("download_move_plan_changed",
                           "An archive changed during copying.",
                           {"path": str(source)})
        return staged
    except BaseException:
        if staged is not None:
            staged.unlink(missing_ok=True)
        raise
    finally:
        if descriptor is not None:
            os.close(descriptor)


def move_archive(entry: dict) -> dict[str, str]:
    from Nexus.nexus_download import _md5_cache_forget

    source_paths = entry["source_paths"]
    target_paths = entry["target_paths"]
    source_tokens = entry["source_tokens"]
    target_tokens = entry["target_tokens"]
    allow_symlinks = entry["allow_symlinks"]
    staged: list[tuple[Path, Path, bool]] = []
    symlinks: list[tuple[str, Path]] = []
    linked_sources: set[Path] = set()
    backups: list[tuple[Path, Path]] = []
    placed: list[Path] = []
    source_deleted: list[Path] = []
    try:
        for source, target, token in zip(source_paths, target_paths, source_tokens):
            if token is None:
                continue
            if stat.S_ISLNK(token[2]):
                symlinks.append((os.readlink(source), target))
                continue
            same_device = token[0] == target.parent.stat().st_dev
            if same_device:
                linked_sources.add(source)
            staged.append((source if same_device else _stage_copy(source, target, token),
                           target, not same_device))
        if ([file_token(path, required=False, allow_symlinks=allow_symlinks)
             for path in source_paths] != source_tokens
                or [file_token(path, required=False, allow_symlinks=allow_symlinks)
                    for path in target_paths] != target_tokens):
            raise ArchiveOperationError("download_move_plan_changed",
                           "An archive or destination changed during the move.",
                           {"path": str(source_paths[0])})
        for target, token in zip(target_paths, target_tokens):
            if token is None:
                continue
            if file_token(target, required=False, allow_symlinks=allow_symlinks) != token:
                raise ArchiveOperationError("download_move_plan_changed",
                               "A destination changed during the move.",
                               {"path": str(target)})
            with tempfile.NamedTemporaryFile(
                prefix=".amm-backup-", dir=target.parent, delete=False,
            ) as placeholder:
                backup = Path(placeholder.name)
            try:
                target.replace(backup)
            except BaseException:
                backup.unlink(missing_ok=True)
                raise
            backups.append((backup, target))
        for staged_path, target, _temporary in staged:
            try:
                os.link(staged_path, target, follow_symlinks=False)
            except OSError as exc:
                if exc.errno not in _LINK_UNSUPPORTED:
                    raise
                if _temporary:
                    rename_new(staged_path, target)
                else:
                    token = source_tokens[source_paths.index(staged_path)]
                    copy_path = _stage_copy(staged_path, target, token)
                    try:
                        rename_new(copy_path, target)
                    finally:
                        copy_path.unlink(missing_ok=True)
                    linked_sources.discard(staged_path)
            placed.append(target)
        for link, target in symlinks:
            os.symlink(link, target)
            placed.append(target)
        for source, token in zip(source_paths, source_tokens):
            if token is not None:
                current = file_token(source, required=False, allow_symlinks=allow_symlinks)
                unchanged = (current is not None and current[:5] == token[:5]
                             if source in linked_sources else current == token)
                if not unchanged:
                    raise ArchiveOperationError("download_move_plan_changed",
                                   "An archive changed before source cleanup.",
                                   {"path": str(source)})
                source.unlink()
                source_deleted.append(source)
        for backup, _target in backups:
            backup.unlink(missing_ok=True)
        _md5_cache_forget(source_paths[0])
        _md5_cache_forget(target_paths[0])
        return {"source": str(source_paths[0]),
                "destination": str(target_paths[0])}
    except BaseException as exc:
        if source_deleted:
            raise ArchiveOperationError("download_move_incomplete",
                           "The destination was written but final cleanup failed.",
                           {"source": str(source_paths[0]),
                            "destination": str(target_paths[0]),
                            "reason": str(exc),
                            "deleted_sources": [str(path) for path in source_deleted],
                            "backups": [str(path) for path, _ in backups]}) from exc
        rollback_errors: list[str] = []
        for target in placed:
            try:
                target.unlink(missing_ok=True)
            except OSError as rollback_exc:
                rollback_errors.append(f"{target}: {rollback_exc}")
        for backup, target in reversed(backups):
            try:
                try:
                    os.link(backup, target, follow_symlinks=False)
                except OSError as link_exc:
                    if link_exc.errno not in _LINK_UNSUPPORTED:
                        raise
                    rename_new(backup, target)
                else:
                    backup.unlink()
            except OSError as rollback_exc:
                rollback_errors.append(f"{target}: {rollback_exc}")
        if rollback_errors:
            raise ArchiveOperationError("download_move_rollback_failed",
                           "Could not restore the destination after a failed move.",
                           {"source": str(source_paths[0]),
                            "destination": str(target_paths[0]),
                            "rollback_errors": rollback_errors,
                            "backups": [str(path) for path, _ in backups]}) from exc
        raise
    finally:
        for staged_path, _target, temporary in staged:
            if temporary:
                staged_path.unlink(missing_ok=True)


def relocate_hidden_archive(source, destination):
    from Utils.downloads.locations import (
        archive_path_key, load_hidden_archive_paths, save_hidden_archive_paths,
    )

    hidden = load_hidden_archive_paths()
    old_key = archive_path_key(source)
    if old_key in hidden:
        hidden.discard(old_key)
        hidden.add(archive_path_key(destination))
        save_hidden_archive_paths(hidden)
