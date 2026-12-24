"""Frostbite's tagged binary object format.

Bundle indexes (.toc/.sb), layout.toc and old-style .fbmod files are all one
value in this format: a tree of named fields. Each entry starts with a type
byte (low 5 bits = type, high bit = entry has no name), then the name as a
NUL-terminated string, then the payload. Lists and objects carry a byte size
and end with a zero byte.
"""

from __future__ import annotations

import struct
import uuid

from .binary import FormatError, Reader

_LIST, _OBJECT, _BOOL, _STRING, _INT, _LONG = 1, 2, 6, 7, 8, 9
_FLOAT, _DOUBLE, _GUID, _SHA1, _BYTES = 11, 12, 15, 16, 19


class Sha1(bytes):
    """A 20-byte hash field, kept distinct from a plain byte array."""


class Long(int):
    """A 64-bit integer field; a plain int is written as 32-bit."""


class Double(float):
    """A 64-bit float field; a plain float is written as 32-bit."""


def read_db(reader: Reader):
    """Read one value from *reader*; None at a terminator byte."""
    return _read_entry(reader)[1]


def _read_entry(reader: Reader):
    tag = reader.u8()
    kind = tag & 0x1F
    if kind == 0:
        return "", None
    name = "" if tag & 0x80 else reader.cstr()

    if kind in (_LIST, _OBJECT):
        stop = reader.varint()
        stop += reader.pos
        if stop > reader.end:
            raise FormatError(f"container {name!r} runs past the end")
        items: list = []
        fields: dict = {}
        while reader.pos < stop:
            child_name, child = _read_entry(reader)
            if child is None:
                break
            if kind == _LIST:
                items.append(child)
            else:
                fields[child_name] = child
        reader.pos = stop
        return name, items if kind == _LIST else fields
    if kind == _BOOL:
        return name, reader.u8() == 1
    if kind == _STRING:
        return name, reader.sized_str(reader.varint())
    if kind == _INT:
        return name, reader.i32()
    if kind == _LONG:
        return name, Long(reader.i64())
    if kind == _FLOAT:
        return name, reader.f32()
    if kind == _DOUBLE:
        return name, Double(reader.f64())
    if kind == _GUID:
        return name, reader.guid()
    if kind == _SHA1:
        return name, Sha1(reader.bytes(20))
    if kind == _BYTES:
        return name, reader.bytes(reader.varint())
    raise FormatError(f"unknown field type {kind} for {name!r} at {reader.pos}")


def write_db(value, name: str = "") -> bytes:
    """Encode *value* (as produced by :func:`read_db`) back to bytes."""
    kind = _kind_of(value)
    head = bytes([kind | (0 if name else 0x80)])
    if name:
        head += name.encode("latin-1") + b"\0"

    if kind == _LIST:
        body = b"".join(write_db(item) for item in value) + b"\0"
        return head + _varint(len(body)) + body
    if kind == _OBJECT:
        body = b"".join(write_db(item, key) for key, item in value.items()) + b"\0"
        return head + _varint(len(body)) + body
    if kind == _BOOL:
        return head + (b"\x01" if value else b"\0")
    if kind == _STRING:
        text = value.encode("latin-1") + b"\0"
        return head + _varint(len(text)) + text
    if kind == _INT:
        return head + struct.pack("<i", value)
    if kind == _LONG:
        return head + struct.pack("<q", value)
    if kind == _FLOAT:
        return head + struct.pack("<f", value)
    if kind == _DOUBLE:
        return head + struct.pack("<d", value)
    if kind == _GUID:
        return head + value.bytes_le
    if kind == _SHA1:
        return head + bytes(value)
    return head + _varint(len(value)) + bytes(value)


def _kind_of(value) -> int:
    # bool before int, and the marker subclasses before their base types.
    for kind, types in (
        (_BOOL, bool), (_LONG, Long), (_INT, int), (_DOUBLE, Double), (_FLOAT, float),
        (_STRING, str), (_LIST, list), (_OBJECT, dict), (_GUID, uuid.UUID),
        (_SHA1, Sha1), (_BYTES, (bytes, bytearray)),
    ):
        if isinstance(value, types):
            if kind == _SHA1 and len(value) != 20:
                raise FormatError("a Sha1 field must be 20 bytes")
            return kind
    raise FormatError(f"cannot encode a {type(value).__name__} field")


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        if value < 0x80:
            out.append(value)
            return bytes(out)
        out.append((value & 0x7F) | 0x80)
        value >>= 7
