"""Frostbite content-addressed storage: ``cas.cat`` catalogues and payloads.

A catalogue maps the SHA-1 of a stored payload to its place in one of the
numbered ``cas_NN.cas`` archives beside it. Inquisition's layout is a 16-byte
magic followed by 32-byte entries: SHA-1, offset, size, archive number.

A payload is a run of blocks, each with an 8-byte big-endian header:
uncompressed size (4), compression type (2), compressed size (2).
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

from .binary import FormatError

_CAT_MAGIC = b"NyanNyanNyanNyan"
_ENTRY = struct.Struct("<20sIII")
_BLOCK = struct.Struct(">IHH")
_ZLIB = 0x0270
# Stored blocks carry no compressed size; the data is the uncompressed size long.
_STORED = (0x0070, 0x0071, 0x0000)


class Catalogue:
    """The payloads of one data folder (the one holding ``cas.cat``)."""

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)
        self.entries: dict[bytes, tuple[int, int, int]] = {}
        path = self.folder / "cas.cat"
        data = path.read_bytes()
        if data[:16] != _CAT_MAGIC or (len(data) - 16) % _ENTRY.size:
            raise FormatError(f"{path}: not an Inquisition catalogue")
        for sha1, offset, size, archive in _ENTRY.iter_unpack(data[16:]):
            self.entries[sha1] = (archive & 0xFF, offset, size)

    def __contains__(self, sha1: bytes) -> bool:
        return bytes(sha1) in self.entries

    def read(self, sha1: bytes) -> bytes:
        """Return the stored (still compressed) payload for *sha1*."""
        archive, offset, size = self.entries[bytes(sha1)]
        path = self.folder / f"cas_{archive:02d}.cas"
        with path.open("rb") as stream:
            stream.seek(offset)
            payload = stream.read(size)
        if len(payload) != size:
            raise FormatError(f"{path}: payload at {offset} is truncated")
        return payload


def unpack_payload(payload: bytes) -> bytes:
    """Decompress a stored payload into the resource's raw bytes."""
    out = []
    pos = 0
    while pos < len(payload):
        if pos + _BLOCK.size > len(payload):
            raise FormatError("payload ends inside a block header")
        size, kind, packed = _BLOCK.unpack_from(payload, pos)
        pos += _BLOCK.size
        if kind == _ZLIB:
            try:
                block = zlib.decompress(payload[pos:pos + packed])
            except zlib.error as exc:
                raise FormatError(f"payload block is damaged ({exc})") from None
            pos += packed
        elif kind in _STORED:
            block = payload[pos:pos + size]
            pos += size
        else:
            raise FormatError(f"unsupported block compression 0x{kind:04x}")
        if len(block) != size:
            raise FormatError("payload block has the wrong size")
        out.append(block)
    return b"".join(out)
