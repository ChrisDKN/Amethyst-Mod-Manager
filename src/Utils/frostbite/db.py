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


_FIXED_SIZES = {_BOOL: 1, _INT: 4, _LONG: 8, _FLOAT: 4, _DOUBLE: 8, _GUID: 16, _SHA1: 20}
_SIZED = frozenset({_LIST, _OBJECT, _STRING, _BYTES})
_I32, _I64, _F32, _F64 = (struct.Struct(fmt).unpack_from for fmt in ("<i", "<q", "<f", "<d"))


def read_db(reader: Reader):
    """Read one value from *reader*; None at a terminator byte."""
    try:
        _name, value, reader.pos = _read_entry(reader.data, reader.pos, reader.end)
    except IndexError:
        raise FormatError(f"object at {reader.pos} runs past the end ({reader.end})") from None
    return value


# An index build reads millions of fields, so the functions below work on plain
# positions in *data* rather than through a Reader.

def _read_header(data, pos: int, end: int) -> tuple[int, bytes, int, int]:
    """(type, name, start, stop) of the field at *pos*; type 0 is a terminator."""
    if pos >= end:
        raise FormatError(f"read of a field at {pos} runs past the end ({end})")
    tag = data[pos]
    pos += 1
    kind = tag & 0x1F
    if kind == 0:
        return 0, b"", pos, pos
    name = b""
    if not tag & 0x80:
        stop = data.find(b"\0", pos, end)
        if stop < 0:
            raise FormatError(f"unterminated string at {pos}")
        name = data[pos:stop]
        pos = stop + 1
    if kind in _SIZED:
        size = data[pos]
        pos += 1
        if size & 0x80:
            size &= 0x7F
            shift = 7
            while True:
                byte = data[pos]
                pos += 1
                size |= (byte & 0x7F) << shift
                if not byte & 0x80:
                    break
                shift += 7
    elif kind in _FIXED_SIZES:
        size = _FIXED_SIZES[kind]
    else:
        raise FormatError(f"unknown field type {kind} for {name!r} at {pos}")
    stop = pos + size
    if stop > end:
        raise FormatError(f"field {name!r} runs past the end")
    return kind, name, pos, stop


def _read_entry(data, pos: int, end: int):
    """(name, value, position after it) of the field at *pos*."""
    kind, raw_name, pos, stop = _read_header(data, pos, end)
    name = raw_name.decode("latin-1")
    if kind == _SHA1:
        value = Sha1(data[pos:stop])
    elif kind == _STRING:
        value = _text(data[pos:stop])
    elif kind == _LONG:
        value = Long(_I64(data, pos)[0])
    elif kind == _INT:
        value = _I32(data, pos)[0]
    elif kind == _OBJECT:
        value = {}
        while pos < stop:
            child_name, child, pos = _read_entry(data, pos, end)
            if child is None:
                break
            value[child_name] = child
    elif kind == _LIST:
        value = []
        while pos < stop:
            _name, child, pos = _read_entry(data, pos, end)
            if child is None:
                break
            value.append(child)
    elif kind == _BYTES:
        value = bytes(data[pos:stop])
    elif kind == _GUID:
        value = uuid.UUID(bytes_le=bytes(data[pos:stop]))
    elif kind == _BOOL:
        value = data[pos] == 1
    elif kind == _FLOAT:
        value = _F32(data, pos)[0]
    elif kind == _DOUBLE:
        value = Double(_F64(data, pos)[0])
    else:
        value = None
    return name, value, stop


def _text(raw: bytes) -> str:
    return raw.replace(b"\0", b"").decode("latin-1")


# List field -> (member kind, field naming a member, type of that field).
_MEMBER_LISTS = {b"ebx": ("ebx", b"name", _STRING), b"res": ("res", b"name", _STRING),
                 b"chunks": ("chunk", b"id", _GUID)}


def read_member_names(data: bytes) -> list[tuple[str, str]]:
    """(kind, name) of every member of a catalogue-backed bundle object.

    Everything else is stepped over: reading whole bundles is what makes an
    index build slow. Names come lowercase, chunks as their GUID string.
    """
    end = len(data)
    members = []
    try:
        kind, _name, pos, stop = _read_header(data, 0, end)
        if kind != _OBJECT:
            raise FormatError("not an object")
        while pos < stop:
            kind, field, item, pos = _read_header(data, pos, end)
            if not kind:
                break
            if kind != _LIST or field not in _MEMBER_LISTS:
                continue
            member_kind, wanted, wanted_type = _MEMBER_LISTS[field]
            while item < pos:
                kind, _name, at, item = _read_header(data, item, end)
                if not kind:
                    break
                while True:
                    kind, field, start, at = _read_header(data, at, item)
                    if not kind:
                        raise FormatError(f"a {member_kind} member has no name")
                    if field == wanted and kind == wanted_type:
                        break
                members.append((
                    member_kind,
                    str(uuid.UUID(bytes_le=data[start:at])) if member_kind == "chunk"
                    else _text(data[start:at]).lower()))
    except IndexError:
        raise FormatError("bundle object is truncated") from None
    return members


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


_EXACT_KINDS = {bool: _BOOL, Long: _LONG, int: _INT, Double: _DOUBLE, float: _FLOAT,
                str: _STRING, list: _LIST, dict: _OBJECT, uuid.UUID: _GUID, bytes: _BYTES}


def _kind_of(value) -> int:
    kind = _EXACT_KINDS.get(type(value))
    if kind is not None:
        return kind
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
