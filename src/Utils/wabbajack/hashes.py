from __future__ import annotations

import base64
import ctypes
import ctypes.util
import hashlib
import os
import uuid
from functools import lru_cache
from pathlib import Path

from Utils.downloads.resources import wait_for_io

from .paths import WabbajackError


def hash_bytes(value) -> bytes:
    try:
        if isinstance(value, int):
            return (value & ((1 << 64) - 1)).to_bytes(8, "little")
        text = str(value)
        decoded = base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
        if len(decoded) != 8:
            raise ValueError("not 64 bits")
        return decoded
    except (ValueError, TypeError) as exc:
        raise WabbajackError(f"Invalid archive hash: {value!r}") from exc


def canonical_hash(value) -> str:
    return base64.b64encode(hash_bytes(value)).decode("ascii")


@lru_cache(maxsize=1)
def _native_library():
    name = ctypes.util.find_library("xxhash")
    if not name:
        from Utils.diagnostics.crash_reports import Failure, report_failure
        report_failure(Failure.WABBAJACK_INSTALL, reason="xxhash_unavailable")
        raise WabbajackError("xxHash64 is unavailable. Install python-xxhash or libxxhash.")
    library = ctypes.CDLL(name)
    library.XXH64_createState.restype = ctypes.c_void_p
    library.XXH64_reset.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
    library.XXH64_update.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
    library.XXH64_digest.argtypes = [ctypes.c_void_p]
    library.XXH64_digest.restype = ctypes.c_uint64
    library.XXH64_freeState.argtypes = [ctypes.c_void_p]
    return library


class XXHash:
    def __init__(self):
        try:
            import xxhash
            self._python = xxhash.xxh64()
            self._state = None
        except ImportError:
            self._python = None
            self._lib = _native_library()
            self._state = self._lib.XXH64_createState()
            if not self._state:
                raise MemoryError("Could not allocate xxHash64 state")
            self._lib.XXH64_reset(self._state, 0)

    def update(self, data: bytes) -> None:
        if self._python is not None:
            self._python.update(data)
        elif self._lib.XXH64_update(self._state, data, len(data)):
            raise WabbajackError("xxHash64 update failed")

    def digest(self) -> str:
        value = (self._python.intdigest() if self._python is not None
                 else self._lib.XXH64_digest(self._state))
        return base64.b64encode(value.to_bytes(8, "little")).decode("ascii")

    def __del__(self):
        if getattr(self, "_state", None):
            self._lib.XXH64_freeState(self._state)
            self._state = None


def file_hash(path: Path, stop=None) -> str:
    from .verification import verified_read
    if stop is not None and stop.is_set():
        raise InterruptedError("Installation stopped")
    return verified_read(path, "xxhash64", lambda: _file_hash(path, stop))


def _file_hash(path, stop):
    h = XXHash()
    with path.open("rb") as stream:
        while data := stream.read(1024 * 1024):
            wait_for_io(stop)
            if stop is not None and stop.is_set():
                raise InterruptedError("Installation stopped")
            h.update(data)
    return h.digest()


def verify_file(path: Path, expected: str, size: int, stop=None) -> bool:
    return (path.is_file() and path.stat().st_size == size
            and file_hash(path, stop) == expected)


def package_hash(path: Path) -> str:
    from .verification import file_stamp, verified_read
    path = Path(path).absolute()
    return verified_read(path, "sha256", lambda: _package_hash(path, file_stamp(path)))


@lru_cache(maxsize=16)
def _package_hash(path, stamp):
    from .verification import file_stamp
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if file_stamp(path) != stamp:
        raise WabbajackError(f"Package changed during inspection: {path}")
    return digest


def copy_package(source, target, identity, stop=None):
    from Utils.atomic_write import atomic_writer
    from .store import Store
    from .verification import file_stamp, remember_verified
    before = file_stamp(source)
    sha, xxhash = hashlib.sha256(), XXHash()
    with source.open("rb") as incoming, atomic_writer(target, "wb", encoding=None) as output:
        while data := incoming.read(1024 * 1024):
            wait_for_io(stop)
            if stop is not None and stop.is_set():
                raise InterruptedError("Package copy stopped")
            sha.update(data)
            xxhash.update(data)
            output.write(data)
        if sha.hexdigest() != identity or file_stamp(source) != before:
            raise WabbajackError("Modlist package changed while saving the installation")
        output.flush()
        os.fsync(output.fileno())
    Store._sync_directory(target.parent)
    stamp = file_stamp(target)
    remember_verified(target, identity, stamp, kind="sha256")
    remember_verified(target, xxhash.digest(), stamp)
    return xxhash.digest()


def persist_package(source, target, identity, stop=None, *, allow_hardlink=False):
    from .store import Store
    from .verification import file_stamp, remember_verified
    source, target = Path(source), Path(target)
    if not allow_hardlink or source.is_symlink():
        return copy_package(source, target, identity, stop), "copy"
    if stop is not None and stop.is_set():
        raise InterruptedError("Package persistence stopped")
    if package_hash(source) != identity:
        raise WabbajackError("Modlist package changed while saving the installation")
    verified_stamp = file_stamp(source)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.link")
    try:
        try:
            os.link(source, temporary, follow_symlinks=False)
        except OSError:
            return copy_package(source, target, identity, stop), "copy"
        if stop is not None and stop.is_set():
            raise InterruptedError("Package persistence stopped")
        linked_stamp = file_stamp(temporary)
        if linked_stamp[:4] != verified_stamp[:4]:
            raise WabbajackError("Modlist package changed while saving the installation")
        digest = file_hash(temporary, stop)
        linked_stamp = file_stamp(temporary)
        if file_stamp(source) != linked_stamp:
            raise WabbajackError("Modlist package changed while saving the installation")
        os.replace(temporary, target)
        Store._sync_directory(target.parent)
        stamp = file_stamp(target)
        if stamp[:4] != linked_stamp[:4]:
            raise WabbajackError("Saved modlist package changed during persistence")
        remember_verified(target, identity, stamp, kind="sha256")
        remember_verified(target, digest, stamp)
        return digest, "hardlink"
    finally:
        temporary.unlink(missing_ok=True)
