"""Little-endian cursor over a bytes-like buffer (bytes or mmap)."""

from __future__ import annotations

import struct
import uuid


class FormatError(ValueError):
    """The data does not follow the expected Frostbite layout."""


class Reader:
    def __init__(self, data, pos: int = 0, end: int | None = None) -> None:
        self.data = data
        self.pos = pos
        self.end = len(data) if end is None else end

    def _take(self, size: int) -> int:
        start = self.pos
        if size < 0 or start + size > self.end:
            raise FormatError(f"read of {size} byte(s) at {start} runs past the end ({self.end})")
        self.pos = start + size
        return start

    def skip(self, size: int) -> None:
        self._take(size)

    def bytes(self, size: int) -> bytes:
        start = self._take(size)
        return bytes(self.data[start:start + size])

    def _unpack(self, fmt: str, size: int):
        return struct.unpack_from(fmt, self.data, self._take(size))[0]

    def u8(self) -> int:
        return self._unpack("<B", 1)

    def i32(self) -> int:
        return self._unpack("<i", 4)

    def u32(self) -> int:
        return self._unpack("<I", 4)

    def i64(self) -> int:
        return self._unpack("<q", 8)

    def u64(self) -> int:
        return self._unpack("<Q", 8)

    def f32(self) -> float:
        return self._unpack("<f", 4)

    def f64(self) -> float:
        return self._unpack("<d", 8)

    def varint(self) -> int:
        """7 bits per byte, least significant group first."""
        result = shift = 0
        while True:
            byte = self.u8()
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7

    def cstr(self) -> str:
        """NUL-terminated string. The tools write one byte per character."""
        stop = self.data.find(b"\0", self.pos, self.end)
        if stop < 0:
            raise FormatError(f"unterminated string at {self.pos}")
        start = self._take(stop - self.pos + 1)
        return bytes(self.data[start:stop]).decode("latin-1")

    def sized_str(self, size: int) -> str:
        return self.bytes(size).replace(b"\0", b"").decode("latin-1")

    def guid(self) -> uuid.UUID:
        return uuid.UUID(bytes_le=self.bytes(16))


def fnv1(text: str) -> int:
    """Frostbite's name hash (signed 32-bit, as the mod formats store it).

    Bundles are referenced by this hash of their lowercase name.
    """
    value = 5381
    for byte in text.encode("latin-1", "replace"):
        value = ((value * 33) & 0xFFFFFFFF) ^ byte
    return value - 0x100000000 if value & 0x80000000 else value
