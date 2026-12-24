"""Bundles of a binary superbundle (Inquisition's DLC and multiplayer data).

A catalogue-backed bundle is a tagged object naming payloads kept elsewhere.
A binary bundle instead carries its payloads itself, in two parts:

* a big-endian header: counts, one SHA-1 per member, the ebx, res and chunk
  tables, the chunk meta object and the name strings,
* the payloads of every member in table order, each a run of blocks as in a
  catalogue (see ``cas``).

A patched superbundle stores such a bundle as a *delta* against the base
game's copy: instructions that rebuild the header from the base header, then
instructions that rebuild the payloads block by block. A delta with nothing
to refer to is simply the whole bundle spelled out as instructions.

Rebuilt payloads come out unpacked. A bundle written here is always a delta
of that plain kind for the header, while unchanged payloads are still taken
from the base file by block count, so nothing large is copied.
"""

from __future__ import annotations

import struct
import uuid
import zlib
from dataclasses import dataclass, field

from .binary import FormatError, Reader
from .db import read_db, write_db

_MAGIC = 0x9D798ED5
_BLOCK = struct.Struct(">IBBH")
_STORED, _ZLIB, _LZ4 = 0x00, 0x02, 0x09
_BLOCK_LIMIT = 0x10000


@dataclass
class Member:
    """One ebx, res or chunk of a bundle."""
    kind: str
    name: str                 # resource path, or the chunk's GUID string
    sha1: bytes
    # Unpacked length of what the bundle stores for it.
    size: int
    res_type: int = 0
    res_meta: bytes = bytes(16)
    res_rid: int = 0
    logical_offset: int = 0
    logical_size: int = 0
    # Where the payload comes from when the bundle is written again.
    #   ("base", first block, block count): blocks of the base bundle
    #   ("raw", bytes): unpacked bytes
    #   ("packed", bytes): ready-made blocks
    source: tuple = ()

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind, self.name.lower())


@dataclass
class Bundle:
    members: list[Member] = field(default_factory=list)
    # One {h32, meta} per chunk, but not in the chunks' order: an entry
    # belongs to the texture or mesh its h32 names, not to a position.
    chunk_meta: list = field(default_factory=list)
    magic: int = _MAGIC

    def of(self, kind: str) -> list[Member]:
        return [member for member in self.members if member.kind == kind]


def _be(data, pos: int) -> int:
    return struct.unpack_from(">I", data, pos)[0]


def _parse_header(head: bytes) -> Bundle:
    """*head* starts at the magic, right after the header's length field."""
    if len(head) < 32:
        raise FormatError("binary bundle header is too short")
    magic = _be(head, 0)
    total, ebx_count, res_count, chunk_count, strings, meta, _meta_size = struct.unpack_from(
        ">7I", head, 4)
    if magic != _MAGIC:
        raise FormatError(f"unsupported binary bundle magic 0x{magic:08x}")
    if total != ebx_count + res_count + chunk_count:
        raise FormatError("binary bundle counts do not add up")
    pos = 32
    sha1s = [bytes(head[pos + 20 * i:pos + 20 * i + 20]) for i in range(total)]
    pos += 20 * total
    if pos > len(head):
        raise FormatError("binary bundle header is truncated")

    def name_at(offset: int) -> str:
        start = strings + offset
        stop = head.find(b"\0", start)
        if start > len(head) or stop < 0:
            raise FormatError("binary bundle name is out of range")
        return head[start:stop].decode("latin-1")

    bundle = Bundle(magic=magic)
    for kind, count in (("ebx", ebx_count), ("res", res_count)):
        for _ in range(count):
            name_offset, size = struct.unpack_from(">II", head, pos)
            pos += 8
            bundle.members.append(Member(
                kind, name_at(name_offset), sha1s[len(bundle.members)], size))
    resources = bundle.of("res")
    for member in resources:
        member.res_type = _be(head, pos)
        pos += 4
    for member in resources:
        member.res_meta = bytes(head[pos:pos + 16])
        pos += 16
    for member in resources:
        member.res_rid = struct.unpack_from(">Q", head, pos)[0]
        pos += 8
    for _ in range(chunk_count):
        guid = uuid.UUID(bytes=bytes(head[pos:pos + 16]))
        logical_offset, logical_size = struct.unpack_from(">II", head, pos + 16)
        pos += 24
        bundle.members.append(Member(
            "chunk", str(guid), sha1s[len(bundle.members)],
            (logical_offset & 0xFFFF) | logical_size,
            logical_offset=logical_offset, logical_size=logical_size))
    if chunk_count:
        value = read_db(Reader(head, meta))
        if not isinstance(value, list) or len(value) != chunk_count:
            raise FormatError("binary bundle chunk meta does not match its chunks")
        bundle.chunk_meta = value
    return bundle


def _build_header(bundle: Bundle) -> bytes:
    """The header from its length field up to the first payload."""
    ebx, res, chunks = bundle.of("ebx"), bundle.of("res"), bundle.of("chunk")
    ordered = [*ebx, *res, *chunks]
    strings = bytearray()
    offsets: dict[str, int] = {}
    table = bytearray()
    for member in (*ebx, *res):
        if member.name not in offsets:
            offsets[member.name] = len(strings)
            strings += member.name.encode("latin-1") + b"\0"
        table += struct.pack(">II", offsets[member.name], member.size)
    for member in res:
        table += struct.pack(">I", member.res_type)
    for member in res:
        table += member.res_meta.ljust(16, b"\0")[:16]
    for member in res:
        table += struct.pack(">Q", member.res_rid & 0xFFFFFFFFFFFFFFFF)
    for member in chunks:
        table += uuid.UUID(member.name).bytes + struct.pack(
            ">II", member.logical_offset, member.logical_size)
    meta = write_db(bundle.chunk_meta, "chunkMeta") if chunks else b""
    body = b"".join(member.sha1 for member in ordered) + bytes(table)
    meta_offset = 32 + len(body)
    strings_offset = meta_offset + len(meta)
    head = struct.pack(
        ">8I", bundle.magic, len(ordered), len(ebx), len(res), len(chunks),
        strings_offset, meta_offset if chunks else 0, len(meta)) + body + meta + bytes(strings)
    # With its length field the header ends on a 16-byte boundary.
    head += bytes(-(len(head) + 4) % 16)
    return struct.pack(">I", len(head)) + head


# ---------------------------------------------------------------------------
# Payload blocks
# ---------------------------------------------------------------------------

def _block_at(data, pos: int) -> tuple[int, int, int]:
    """(unpacked size, stored size including the header, compression) of a block.

    The header is the unpacked size, a compression byte, a flag byte whose low
    four bits extend the stored size, and the stored size.
    """
    if pos + 8 > len(data):
        raise FormatError("payload ends inside a block header")
    size, code, flags, packed = _BLOCK.unpack_from(data, pos)
    size &= 0x00FFFFFF
    code &= 0x7F
    if code == _STORED:
        return size, 8 + size, code
    if code not in (_ZLIB, _LZ4):
        raise FormatError(f"unsupported block compression 0x{code:02x}")
    return size, 8 + packed + ((flags & 0x0F) << 16), code


def _read_block(data, pos: int) -> tuple[bytes, int]:
    size, stored, code = _block_at(data, pos)
    raw = bytes(data[pos + 8:pos + stored])
    if len(raw) != stored - 8:
        raise FormatError("payload block is truncated")
    if code == _ZLIB:
        try:
            raw = zlib.decompress(raw)
        except zlib.error as exc:
            raise FormatError(f"payload block is damaged ({exc})") from None
    elif code == _LZ4:
        raw = _unlz4(raw, size)
    if len(raw) != size:
        raise FormatError("payload block has the wrong size")
    return raw, pos + stored


def _unlz4(data: bytes, size: int) -> bytes:
    """Decode one LZ4 block."""
    out = bytearray()
    pos, end = 0, len(data)
    try:
        while pos < end:
            token = data[pos]
            pos += 1
            length = token >> 4
            if length == 15:
                while True:
                    extra = data[pos]
                    pos += 1
                    length += extra
                    if extra != 255:
                        break
            out += data[pos:pos + length]
            pos += length
            if pos >= end:
                break
            offset = data[pos] | (data[pos + 1] << 8)
            pos += 2
            length = token & 15
            if length == 15:
                while True:
                    extra = data[pos]
                    pos += 1
                    length += extra
                    if extra != 255:
                        break
            length += 4
            start = len(out) - offset
            if offset == 0 or start < 0:
                raise FormatError("LZ4 block refers outside its data")
            if offset >= length:
                out += out[start:start + length]
            else:
                # The copy overlaps what it writes: the pattern repeats.
                pattern = bytes(out[start:])
                out += (pattern * (length // offset + 1))[:length]
    except IndexError:
        raise FormatError("LZ4 block is truncated") from None
    return bytes(out)


def unpack_blocks(packed: bytes) -> bytes:
    out, pos = [], 0
    while pos < len(packed):
        raw, pos = _read_block(packed, pos)
        out.append(raw)
    return b"".join(out)


def pack_blocks(raw: bytes) -> tuple[bytes, int]:
    """Store *raw* as plain blocks; return them and how many there are."""
    out = bytearray()
    count = 0
    for start in range(0, len(raw), _BLOCK_LIMIT):
        piece = raw[start:start + _BLOCK_LIMIT]
        # A stored block repeats its size, split over the flag and size fields.
        out += _BLOCK.pack(len(piece), _STORED, 0x70 | (len(piece) >> 16),
                           len(piece) & 0xFFFF) + piece
        count += 1
    return bytes(out), count


def count_blocks(packed: bytes) -> int:
    pos = count = 0
    while pos < len(packed):
        pos += _block_at(packed, pos)[1]
        count += 1
    if pos != len(packed):
        raise FormatError("payload does not end on a block")
    return count


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def read_bundle(base: bytes | None, delta: bytes | None = None,
                payloads: bool = True) -> Bundle:
    """Read a bundle from its base copy, its delta, or both.

    Every member's ``source`` says where its payload is: blocks of the base
    copy when it is taken over unchanged, ready-made blocks otherwise. With
    *payloads* off only the members are listed.
    """
    if delta is not None:
        return _read_delta(base, delta, payloads)
    if base is None:
        raise FormatError("no bundle data")
    if not payloads:
        return _parse_header(base[4:4 + _be(base, 0)])
    return _read_plain(base)


def _read_plain(data: bytes) -> Bundle:
    head_size = _be(data, 0)
    bundle = _parse_header(data[4:4 + head_size])
    pos = 4 + head_size
    index = 0
    for member in bundle.members:
        first, remaining = index, member.size
        while remaining > 0:
            size, stored, _code = _block_at(data, pos)
            pos += stored
            remaining -= size
            index += 1
        if remaining:
            raise FormatError(f"payload of {member.name!r} does not end on a block")
        member.source = ("base", first, index - first)
    return bundle


def base_blocks(data: bytes) -> list[tuple[int, int, int]]:
    """(position, stored size, unpacked size) of every payload block of a plain bundle."""
    pos = 4 + _be(data, 0)
    out = []
    while pos < len(data):
        size, stored, _code = _block_at(data, pos)
        out.append((pos, stored, size))
        pos += stored
    return out


def _read_delta(base: bytes | None, delta: bytes, payloads: bool = True) -> Bundle:
    if len(delta) < 20:
        raise FormatError("delta bundle is too short")
    data_offset, data_size = struct.unpack_from(">II", delta, 8)
    head = bytearray(delta[16:20])            # the rebuilt header's length
    base_pos = 4 if base is not None else 0
    pos = 20
    while pos <= data_offset + 0x0F and pos + 4 <= len(delta):
        word = _be(delta, pos)
        pos += 4
        kind, amount = word >> 24, word & 0x00FFFFFF
        if kind == 0x00:
            if base is None:
                raise FormatError("delta bundle copies from a base it does not have")
            head += base[base_pos:base_pos + amount]
            base_pos += amount
        elif kind == 0x40:
            base_pos += amount
        elif kind == 0x80:
            head += delta[pos:pos + amount]
            pos += amount
        else:
            raise FormatError(f"unknown delta header instruction 0x{kind:02x}")
    bundle = _parse_header(bytes(head[4:]))
    if not payloads:
        return bundle

    # Payload instructions run against the base bundle's blocks in order.
    blocks = base_blocks(base) if base is not None else []
    cursor = 0                                 # next base block
    pieces: list[tuple] = []                   # ("base", index) | ("raw", bytes)
    pos = data_offset + 16
    end = min(len(delta), pos + data_size) if data_size else len(delta)

    def base_block() -> bytes:
        nonlocal cursor
        if cursor >= len(blocks):
            raise FormatError("delta bundle runs past the base bundle's payloads")
        raw, _next = _read_block(base, blocks[cursor][0])
        cursor += 1
        return raw

    while pos + 4 <= end:
        word = _be(delta, pos)
        pos += 4
        kind, amount = word >> 28, word & 0x0FFFFFFF
        if kind == 0:
            for _ in range(amount):
                if cursor >= len(blocks):
                    raise FormatError("delta bundle runs past the base bundle's payloads")
                pieces.append(("base", cursor, blocks[cursor][2]))
                cursor += 1
        elif kind == 1:
            old = base_block()
            out = bytearray()
            at = 0
            for _ in range(amount):
                offset, skip = struct.unpack_from(">HH", delta, pos)
                pos += 4
                out += old[at:offset]
                raw, pos = _read_block(delta, pos)
                out += raw
                at = offset + skip
            out += old[at:]
            pieces.append(("raw", bytes(out)))
        elif kind == 2:
            old = base_block()
            new_size = struct.unpack_from(">H", delta, pos)[0] + 1
            pos += 2
            stop = pos + amount
            out = bytearray()
            at = 0
            while pos < stop:
                offset, skip, add = struct.unpack_from(">HBB", delta, pos)
                pos += 4
                out += old[at:offset]
                at = offset + skip
                out += delta[pos:pos + add]
                pos += add
            out += old[at:at + new_size - len(out)]
            if len(out) != new_size:
                raise FormatError("delta bundle rebuilds a block of the wrong size")
            pieces.append(("raw", bytes(out)))
        elif kind == 3:
            for _ in range(amount):
                size, stored, _code = _block_at(delta, pos)
                pieces.append(("packed", bytes(delta[pos:pos + stored]), size))
                pos += stored
        elif kind == 4:
            cursor += amount
        else:
            raise FormatError(f"unknown delta payload instruction {kind}")

    # Base blocks the instructions never reached follow as they are.
    pieces += [("base", index, blocks[index][2]) for index in range(cursor, len(blocks))]

    # Hand the rebuilt run of blocks out to the members in table order.
    queue = pieces[::-1]
    carry = b""
    for member in bundle.members:
        remaining = member.size
        taken: list[tuple] = []
        if carry:
            raise FormatError("delta bundle payloads do not line up with its members")
        while remaining > 0:
            if not queue:
                raise FormatError(f"delta bundle has no payload for {member.name!r}")
            piece = queue.pop()
            length = len(piece[1]) if piece[0] == "raw" else piece[2]
            if length > remaining:
                raise FormatError("delta bundle payloads do not line up with its members")
            remaining -= length
            taken.append(piece)
        if taken and all(piece[0] == "base" for piece in taken) and all(
                b[1] == a[1] + 1 for a, b in zip(taken, taken[1:])):
            member.source = ("base", taken[0][1], len(taken))
        else:
            # Kept as blocks: those of the delta as they are, the rest stored.
            member.source = ("packed", b"".join(
                piece[1] if piece[0] == "packed"
                else pack_blocks(piece[1])[0] if piece[0] == "raw"
                else bytes(base[blocks[piece[1]][0]:blocks[piece[1]][0] + blocks[piece[1]][1]])
                for piece in taken))
    return bundle


def member_data(member: Member, base: bytes | None) -> bytes:
    """A member's unpacked payload."""
    how = member.source[0]
    if how == "raw":
        return member.source[1]
    if how == "packed":
        return unpack_blocks(member.source[1])
    blocks = base_blocks(base)
    _how, first, count = member.source
    return b"".join(_read_block(base, blocks[i][0])[0] for i in range(first, first + count))


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def write_delta(bundle: Bundle, base: bytes | None) -> bytes:
    """Encode *bundle* as a delta against *base* (or against nothing)."""
    head = _build_header(bundle)
    blocks = base_blocks(base) if base is not None else []
    body = bytearray()
    cursor = 0

    def emit(kind: int, amount: int) -> None:
        body.extend(struct.pack(">I", (kind << 28) | amount))

    for member in (*bundle.of("ebx"), *bundle.of("res"), *bundle.of("chunk")):
        how = member.source[0]
        if how == "base" and base is None:
            raise FormatError(f"{member.name!r} has no payload to write")
        if how == "base" and member.source[1] >= cursor:
            _how, first, count = member.source
            if first > cursor:
                emit(4, first - cursor)
            if count:
                emit(0, count)
            cursor = first + count
            continue
        if how == "base":
            # Out of order for a forward-only delta: spell it out.
            packed, count = pack_blocks(member_data(member, base))
        elif how == "raw":
            packed, count = pack_blocks(member.source[1])
        else:
            packed, count = member.source[1], count_blocks(member.source[1])
        if count:
            emit(3, count)
            body += packed
    if cursor < len(blocks):
        emit(4, len(blocks) - cursor)

    # The header is given whole; the base header, if any, is skipped.
    instructions = bytearray()
    if base is not None:
        instructions += struct.pack(">I", (0x40 << 24) | _be(base, 0))
    literal = head[4:]
    for start in range(0, len(literal), 0xFFFFFC):
        piece = literal[start:start + 0xFFFFFC]
        instructions += struct.pack(">I", (0x80 << 24) | len(piece)) + piece
    data_offset = 4 + len(instructions)        # counted from byte 16
    return (struct.pack(">II", 1, 0) + struct.pack(">II", data_offset, len(body))
            + head[:4] + bytes(instructions) + bytes(body))


def member_blocks(member: Member, base: bytes | None) -> bytes:
    """A member's payload as stored blocks, which is what its SHA-1 covers."""
    how = member.source[0]
    if how == "packed":
        return member.source[1]
    if how == "raw":
        return pack_blocks(member.source[1])[0]
    blocks = base_blocks(base)
    _how, first, count = member.source
    if not count:
        return b""
    last = blocks[first + count - 1]
    return bytes(base[blocks[first][0]:last[0] + last[1]])
