"""
atomic_write.py
Shared `.tmp` → rename helpers used wherever we write a file that must never
be observed half-written (filemap index, profile state, deploy snapshot, …).

Two shapes:

- ``write_atomic`` / ``write_atomic_text`` - caller hands over the full
  payload as bytes or text. Best when the payload is built in memory.
- ``atomic_writer`` - context manager that yields an open temp file. Best
  when the payload is streamed (e.g. walking a directory, writing line by
  line) so we don't have to buffer the whole thing first.

All three create the parent directory, write to ``<path>.tmp`` (or a custom
suffix), and atomically ``rename`` over the destination on success. On
failure, the partial temp file is removed so retries see a clean slate.
"""

from __future__ import annotations

import errno
import os
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path

_NO_REPLACE_UNSUPPORTED = {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP}
_HARDLINK_UNSUPPORTED = {errno.EPERM, errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL, errno.EMLINK}


def filename_limit(directory: Path) -> int:
    directory = Path(directory)
    while not directory.exists() and directory != directory.parent:
        directory = directory.parent
    try:
        limit = os.pathconf(directory, "PC_NAME_MAX")
        return limit if limit > 0 else 255
    except (OSError, ValueError):
        return 255


def _tmp_for(path: Path, *, suffix: str = ".tmp") -> Path:
    """Return a unique temporary sibling within the filesystem's name limit."""
    unique = uuid.uuid4().hex
    name = f"{path.name}{suffix}-{os.getpid()}-{unique[:8]}"
    if len(os.fsencode(name)) > filename_limit(path.parent):
        name = f".amm-{unique}{suffix}"
    return path.with_name(name)


def rename_new(source: Path, destination: Path) -> None:
    import ctypes

    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
        error = ctypes.get_errno()
        if error in _NO_REPLACE_UNSUPPORTED:
            _rename_new_fallback(source, destination)
            return
        raise OSError(error, os.strerror(error), str(destination))


def _rename_new_fallback(source: Path, destination: Path) -> None:
    """rename_new for filesystems without RENAME_NOREPLACE, such as eCryptfs and some FUSE mounts."""
    if not stat.S_ISDIR(os.lstat(source).st_mode):
        try:
            os.link(source, destination, follow_symlinks=False)
        except OSError as exc:
            if exc.errno not in _HARDLINK_UNSUPPORTED:
                raise
        else:
            try:
                os.unlink(source)
            except OSError:
                os.unlink(destination)
                raise
            return
    if os.path.lexists(destination):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination))
    os.rename(source, destination)


def write_atomic(path: Path, data: bytes, *, suffix: str = ".tmp") -> None:
    """Write *data* to *path* atomically (write-temp → rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_for(path, suffix=suffix)
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def write_atomic_text(path: Path, text: str, *, encoding: str = "utf-8",
                      errors: str | None = None, suffix: str = ".tmp") -> None:
    """Write *text* to *path* atomically (write-temp → rename).

    ``errors`` is forwarded to ``write_text`` - pass ``"surrogateescape"``
    when *text* may contain filesystem-derived paths with non-UTF-8 bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_for(path, suffix=suffix)
    try:
        tmp.write_text(text, encoding=encoding, errors=errors)
        tmp.replace(path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


@contextmanager
def atomic_writer(path: Path, mode: str = "w", *, encoding: str | None = "utf-8",
                  errors: str | None = None, suffix: str = ".tmp", prepare_parent=None):
    """Open ``<path><suffix>`` for writing; on clean exit rename it onto *path*.

    ``mode`` follows ``open()`` semantics. For binary mode, pass
    ``encoding=None``. ``errors`` is forwarded to ``open()`` - pass
    ``"surrogateescape"`` when writing filesystem-derived paths that may
    carry non-UTF-8 bytes. On any exception the temp file is removed and the
    original *path* is left untouched.
    """
    if prepare_parent is None:
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        prepare_parent(path.parent)
    tmp = _tmp_for(path, suffix=suffix)
    if "b" in mode:
        fh = tmp.open(mode)
    else:
        fh = tmp.open(mode, encoding=encoding, errors=errors)
    try:
        yield fh
        fh.close()
        tmp.replace(path)
    except BaseException:
        try:
            fh.close()
        except Exception:
            pass
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
