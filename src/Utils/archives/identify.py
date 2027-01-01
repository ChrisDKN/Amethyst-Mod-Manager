from __future__ import annotations

import os
import re
import struct
import tarfile
import zipfile
import zlib
from enum import StrEnum
from pathlib import Path


class ArchiveType(StrEnum):
    ZIP = "zip"
    RAR = "rar"
    SEVEN_ZIP = "7z"
    TAR = "tar"
    GZIP = "gzip"
    BZIP2 = "bzip2"
    XZ = "xz"
    ZSTD = "zstd"
    UNKNOWN = "unknown"


TAR_TYPES = {ArchiveType.TAR, ArchiveType.GZIP, ArchiveType.BZIP2, ArchiveType.XZ}
_SEVEN_ZIP_SIGNATURE = b"7z\xbc\xaf\x27\x1c"
_SEVEN_ZIP_START = struct.Struct("<6sBBIQQI")

# Mod files that are installed as they are. They are not archives to unpack:
# the game's own support reads them, as with Frostbite patch mods.
BARE_MOD_SUFFIXES = (".daimod", ".fbmod")


def is_bare_mod(path) -> bool:
    return str(path).lower().endswith(BARE_MOD_SUFFIXES)


def bare_mod_files(path) -> list[Path]:
    """*path* and the files beside it that belong to it.

    An older ``.fbmod`` keeps its payloads in ``<name>_NN.archive`` files next
    to it, and is useless without them.
    """
    path = Path(path)
    files = [path]
    if path.suffix.lower() == ".fbmod":
        part = re.compile(re.escape(path.stem) + r"_\d+\.archive", re.IGNORECASE)
        try:
            files += sorted(other for other in path.parent.iterdir()
                            if part.fullmatch(other.name) and other.is_file())
        except OSError:
            pass
    return files


def identify_archive(path) -> ArchiveType:
    """Identify the outer header; unknown formats remain eligible for native extraction."""
    with open(path, "rb") as source:
        header = source.read(512)
    for signatures, kind in (
        ((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"PK\x06\x06"), ArchiveType.ZIP),
        ((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00"), ArchiveType.RAR),
        ((_SEVEN_ZIP_SIGNATURE,), ArchiveType.SEVEN_ZIP),
        ((b"\x1f\x8b\x08",), ArchiveType.GZIP),
        ((b"BZh1", b"BZh2", b"BZh3", b"BZh4", b"BZh5", b"BZh6", b"BZh7", b"BZh8", b"BZh9"), ArchiveType.BZIP2),
        ((b"\xfd7zXZ\x00",), ArchiveType.XZ),
        ((b"\x28\xb5\x2f\xfd",), ArchiveType.ZSTD),
    ):
        if header.startswith(signatures):
            return kind
    try:
        tarfile.TarInfo.frombuf(header, "utf-8", "surrogateescape")
    except tarfile.HeaderError:
        return ArchiveType.UNKNOWN
    return ArchiveType.TAR


def is_truncated_7z(path: Path) -> bool:
    if not path.name.lower().removesuffix(".part").endswith(".7z"):
        return False
    try:
        if not path.is_file():
            return False
        with path.open("rb") as source:
            header = source.read(_SEVEN_ZIP_START.size)
            size = os.fstat(source.fileno()).st_size
    except OSError:
        return False
    if len(header) != _SEVEN_ZIP_START.size:
        return header.startswith(_SEVEN_ZIP_SIGNATURE)
    signature, major, _, crc, offset, length, _ = _SEVEN_ZIP_START.unpack(header)
    return (signature == _SEVEN_ZIP_SIGNATURE and major == 0
            and zlib.crc32(header[12:]) == crc
            and _SEVEN_ZIP_START.size + offset + length > size)


def may_be_zip(path, archive_type: ArchiveType) -> bool:
    return (archive_type == ArchiveType.ZIP
            or archive_type == ArchiveType.UNKNOWN and zipfile.is_zipfile(path))
