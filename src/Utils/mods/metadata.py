"""Shared locking for ``meta.ini`` transactions.

Nexus, mod.io and Thunderstore metadata share the same file.  Update checks may
run concurrently, so each complete read/modify/write transaction must use the
same lock even though the integrations own different sections or keys.
"""

from __future__ import annotations

import configparser
import os
import threading
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from Utils.memory_cache import ByteLruCache
from Utils.mods.saved_metadata import IniSections, PercentEscapes, active_saved_metadata


# A fixed stripe table avoids an unbounded path-to-lock cache. Hash collisions
# only serialize unrelated metadata writes; they cannot affect correctness.
_LOCKS = tuple(threading.RLock() for _ in range(64))
_held = threading.local()


def _lock_for(key: str) -> threading.RLock:
    return _LOCKS[hash(os.path.normcase(key)) % len(_LOCKS)]


@contextmanager
def _meta_file_lease(key):
    """Acquire the cross-process lease while holding the path's stripe lock."""
    from Utils.operations import acquire_resource_operation

    held = getattr(_held, "paths", None)
    if held is None:
        held = _held.paths = set()
    if key in held:
        yield
        return
    with acquire_resource_operation(f"mod-metadata:{key}", "Mod metadata edit"):
        held.add(key)
        try:
            yield
        finally:
            held.remove(key)


@contextmanager
def meta_file_lock(path):
    key = str(Path(path).resolve(strict=False))
    with _lock_for(key), _meta_file_lease(key):
        yield


def meta_file_identity(path):
    info = os.stat(path)
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


def meta_file_signature(path) -> tuple | None:
    try:
        st = os.stat(path)
        return st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_dev, st.st_ino
    except OSError:
        return None


_META_INI_CACHE = ByteLruCache(8 * 1024 * 1024)
_MAX_CACHED_FILE = 128 * 1024


def _parser_cost(parser, file_size: int) -> int:
    """Estimate a parser's memory use; walking its objects costs more than parsing."""
    if isinstance(parser, IniSections):
        return 1000 + 600 * len(parser.sections()) + 6 * file_size
    return 6000 + 1700 * len(parser.sections()) + 6 * file_size


def read_meta_ini(path):
    """Return (signature, read-only parser, parse error) shared by metadata readers."""
    path = os.path.abspath(path)
    signature = meta_file_signature(path)
    cached = _META_INI_CACHE.get(path)
    if signature is not None and cached is not None and cached[0] == signature:
        return cached

    # Writers replace the file atomically, so readers skip the cross-process lease.
    with _lock_for(os.path.realpath(path)):
        signature = meta_file_signature(path)
        cached = _META_INI_CACHE.get(path)
        if signature is not None and cached is not None and cached[0] == signature:
            return cached

        saved = active_saved_metadata()
        cacheable = signature is not None and signature[2] <= _MAX_CACHED_FILE
        if saved is not None and cacheable:
            sections = saved.lookup(path, signature)
            if sections is not None:
                result = signature, sections, False
                _META_INI_CACHE.put(path, result, _parser_cost(sections, signature[2]))
                return result

        parser = configparser.ConfigParser(
            allow_no_value=True, strict=False, interpolation=PercentEscapes())
        error = False
        try:
            loaded = bool(parser.read(path, encoding="utf-8"))
        except configparser.Error as exc:
            from Utils.app_log import app_log
            app_log(f"read_meta: tolerating malformed metadata {path}: {exc}")
            loaded = error = True
        if not loaded or meta_file_signature(path) != signature:
            signature = None
        if not error:
            parser = IniSections.from_parser(parser) or parser
        result = signature, parser, error
        if signature is not None and cacheable:
            if saved is not None and isinstance(parser, IniSections):
                saved.record(path, signature, parser)
            _META_INI_CACHE.put(path, result, _parser_cost(parser, signature[2]))
        return result


def locked_meta_write(func):
    """Decorate a writer whose first argument is a ``meta.ini`` path."""
    @wraps(func)
    def wrapped(meta_ini_path, *args, **kwargs):
        with meta_file_lock(meta_ini_path):
            return func(meta_ini_path, *args, **kwargs)
    return wrapped
