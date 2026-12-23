"""The game's text tables and the edits a text mod brings for them.

A text table is a ``res`` of type ``LocalizedStringResource``: every line of
one language for one level, stored as Huffman-coded UTF-16 units. A Frosty
text mod does not replace the table. It carries only the lines it changes
(``TextEdits``), so several mods can change the same table; the merge reads
the game's table, applies the edits of all mods in order and writes it anew.

Layout of a table, all values little-endian::

    header   10 x u32: magic, ?, data offset, ?, ?, longest text in UTF-8
             bytes, node count, node offset, string count, string offset
             then (count, offset) pairs up to the node offset: two blocks of
             8-byte records of unknown use, then one block per declension
    nodes    u32 each, in pairs: the two branches of a tree node. A value
             below the pair count is the number of another pair, anything
             else is the complement of a UTF-16 unit. The last pair is the
             root; unit 0 ends a text.
    strings  (u32 id, i32 bit position), sorted by the low 29 bits of the
             id. The top three bits are flags; a flagged id follows its
             plain twin.
    blocks   the unknown records, then (id, bit position) per declension
    data     the coded texts, bits numbered from the low bit of each byte

The data offset is repeated in the first four bytes of the res meta, which
is where the game takes it from.
"""

from __future__ import annotations

import heapq
import struct
from dataclasses import dataclass, field

from .binary import FormatError, Reader, fnv1

RES_TYPE = 0x5E862E05
# Frosty names the handler after the res type.
HANDLER = fnv1("localizedstringresource")
_MAGIC = 0xD78B40EB
_HEADER = struct.Struct("<10I")
_EDITS_TYPE = "ModifiedLocalizationResource"
_EDITS_VERSION = 2


@dataclass
class TextTable:
    # Header fields of unknown use: the second, fourth and fifth.
    unknown: tuple[int, int, int]
    node_offset: int
    nodes: list[int]
    texts: dict[int, str]
    # The blocks of unknown records, kept as they are.
    blocks: list[bytes]
    # One id -> text map per declension of the crafting adjectives.
    declensions: list[dict[int, str]]
    # The texts in the order the table stores them.
    order: list[str] = field(default_factory=list)


@dataclass
class TextEdits:
    res_rid: int = 0
    texts: dict[int, str] = field(default_factory=dict)
    # Adjective id -> its forms, one per declension.
    adjectives: dict[int, list[str]] = field(default_factory=dict)

    def update(self, later: "TextEdits") -> None:
        """Take over the edits of a mod that comes later and so wins."""
        self.texts.update(later.texts)
        self.adjectives.update(later.adjectives)


def read_text_edits(payload: bytes) -> TextEdits:
    """Parse the payload of a text mod's ``res`` entry."""
    reader = Reader(payload)
    kind = reader.cstr()
    if _EDITS_TYPE not in kind:
        raise FormatError(f"not text edits: {kind[:60]!r}")
    version = reader.u32()
    if version > _EDITS_VERSION:
        raise FormatError(f"text edits of version {version} are not supported")
    edits = TextEdits(res_rid=reader.u64())

    def text() -> str:
        return reader.bytes(reader.varint()).decode("utf-8", "replace")

    for _ in range(reader.i32()):
        number = reader.u32()
        edits.texts[number] = text()
    if version >= 2:
        for _ in range(reader.i32()):
            number = reader.u32()
            edits.adjectives[number] = [text() for _ in range(reader.i32())]
    return edits


def read_text_table(data: bytes) -> TextTable:
    reader = Reader(data)
    (magic, unknown1, data_offset, unknown2, unknown3, _longest,
     node_count, node_offset, string_count, string_offset) = (
        reader.u32() for _ in range(_HEADER.size // 4))
    if magic != _MAGIC:
        raise FormatError(f"not a text table (magic {magic:#x})")
    if node_count % 2 or node_offset < reader.pos or (node_offset - reader.pos) % 8:
        raise FormatError("text table header is damaged")
    pairs = [(reader.u32(), reader.u32()) for _ in range((node_offset - reader.pos) // 8)]

    reader.pos = node_offset
    nodes = [reader.u32() for _ in range(node_count)]
    reader.pos = string_offset
    places = [(reader.u32(), reader.i32()) for _ in range(string_count)]
    blocks, tables = [], []
    for position, (count, offset) in enumerate(pairs):
        reader.pos = offset
        if position < 2:
            blocks.append(reader.bytes(count * 8))
        else:
            tables.append([(reader.u32(), reader.i32()) for _ in range(count)])

    decode = _decoder(nodes, memoryview(data)[data_offset:])
    table = TextTable(
        unknown=(unknown1, unknown2, unknown3), node_offset=node_offset,
        nodes=nodes, blocks=blocks,
        texts={number: decode(place) for number, place in places},
        declensions=[{number: decode(place) for number, place in rows} for rows in tables])
    table.order = [text for _place, text in sorted(decode.cache.items())]
    return table


def _decoder(nodes: list[int], stream):
    """A function giving the text at a bit position, remembering each."""
    branches = len(nodes) // 2
    root = branches - 1
    size = len(stream) * 8
    cache: dict[int, str] = {}

    def decode(place: int) -> str:
        if place in cache:
            return cache[place]
        if not 0 <= place < size or root < 0:
            raise FormatError(f"text position {place} is outside the table")
        units = bytearray()
        node, bit = root, place
        while bit < size:
            value = nodes[2 * node + ((stream[bit >> 3] >> (bit & 7)) & 1)]
            bit += 1
            if value < branches:
                node = value
                continue
            unit = ~value & 0xFFFF
            if not unit:
                break
            units += unit.to_bytes(2, "little")
            node = root
        cache[place] = units.decode("utf-16-le", "surrogatepass")
        return cache[place]

    decode.cache = cache
    return decode


def apply_text_edits(table: TextTable, edits: TextEdits) -> list[str]:
    """Change *table* as *edits* asks; returns what could not be applied."""
    problems = []
    table.texts.update(edits.texts)
    for number, forms in edits.adjectives.items():
        if len(forms) > len(table.declensions):
            problems.append(
                f"adjective {number:#x} has {len(forms)} forms, the table holds "
                f"{len(table.declensions)}; the rest are left out")
        for forms_of_one, form in zip(table.declensions, forms):
            forms_of_one[number] = form
    return problems


def write_text_table(table: TextTable) -> tuple[bytes, bytes]:
    """The table's bytes and the res meta that goes with them."""
    groups = [table.texts, *table.declensions]
    used = {text for group in groups for text in group.values()}
    # Texts stay where they were; new ones follow in id order.
    order = list(dict.fromkeys(text for text in table.order if text in used))
    known = set(order)
    for group in groups:
        for _number, text in _sorted(group):
            if text not in known:
                known.add(text)
                order.append(text)

    units = {text: _units(text) for text in order}
    nodes = table.nodes
    codes = _codes(nodes)
    if order and (
            0 not in codes or any(unit not in codes for text in order for unit in units[text])):
        nodes = _build_nodes(units.values())
        codes = _codes(nodes)

    stream = bytearray()
    places: dict[str, int] = {}
    pending = pending_bits = total_bits = 0
    for text in order:
        places[text] = total_bits
        for unit in (*units[text], 0):
            code, length = codes[unit]
            pending |= code << pending_bits
            pending_bits += length
            total_bits += length
        whole = pending_bits // 8
        stream += (pending & ((1 << (whole * 8)) - 1)).to_bytes(whole, "little")
        pending >>= whole * 8
        pending_bits -= whole * 8
    if pending_bits:
        stream += pending.to_bytes(1, "little")
    # The game reads the data four bytes at a time.
    stream += bytes(-len(stream) % 4)
    if total_bits >= 1 << 31:
        raise FormatError("text table is too large")

    pair_count = len(table.blocks) + len(table.declensions)
    if table.node_offset != _HEADER.size + pair_count * 8:
        raise FormatError("text table header does not fit its blocks")
    string_offset = table.node_offset + len(nodes) * 4
    offset = string_offset + len(table.texts) * 8
    pairs = []
    for block in table.blocks:
        pairs.append((len(block) // 8, offset))
        offset += len(block)
    for group in table.declensions:
        pairs.append((len(group), offset))
        offset += len(group) * 8
    data_offset = offset

    longest = max((len(text.encode("utf-8", "surrogatepass")) for text in order), default=0)
    out = bytearray(_HEADER.pack(
        _MAGIC, table.unknown[0], data_offset, *table.unknown[1:], longest,
        len(nodes), table.node_offset, len(table.texts), string_offset))
    for pair in pairs:
        out += struct.pack("<II", *pair)
    out += struct.pack(f"<{len(nodes)}I", *nodes)
    for number, text in _sorted(table.texts):
        out += struct.pack("<Ii", number, places[text])
    for block in table.blocks:
        out += block
    for group in table.declensions:
        for number, text in _sorted(group):
            out += struct.pack("<Ii", number, places[text])
    out += stream
    return bytes(out), struct.pack("<I12x", data_offset)


def _sorted(texts: dict[int, str]) -> list[tuple[int, str]]:
    return sorted(texts.items(), key=lambda item: (item[0] & 0x1FFFFFFF, item[0]))


def _units(text: str) -> tuple[int, ...]:
    raw = text.encode("utf-16-le", "surrogatepass")
    # Unit 0 ends a text, so one inside it cannot be stored.
    return tuple(unit for (unit,) in struct.iter_unpack("<H", raw) if unit)


def _codes(nodes: list[int]) -> dict[int, tuple[int, int]]:
    """UTF-16 unit -> (bits, bit count), the first bit lowest."""
    branches = len(nodes) // 2
    codes: dict[int, tuple[int, int]] = {}
    todo = [(branches - 1, 0, 0)] if branches else []
    while todo:
        node, code, length = todo.pop()
        if length > 64:
            raise FormatError("text table tree is damaged")
        for bit in (0, 1):
            value = nodes[2 * node + bit]
            step = (code | (bit << length), length + 1)
            if value < branches:
                todo.append((value, *step))
            else:
                codes.setdefault(~value & 0xFFFF, step)
    return codes


def _build_nodes(texts) -> list[int]:
    """A Huffman tree for *texts* (as UTF-16 units), root pair last."""
    counts: dict[int, int] = {0: 0}
    for text in texts:
        counts[0] += 1
        for unit in text:
            counts[unit] = counts.get(unit, 0) + 1
    # (weight, tie break, node value); a leaf's value is its unit's complement.
    heap = [(count, unit, ~unit & 0xFFFFFFFF) for unit, count in counts.items()]
    heapq.heapify(heap)
    if len(heap) == 1:
        heap.append((0, 0x10000, heap[0][2]))
    nodes: list[int] = []
    while len(heap) > 1:
        left, right = heapq.heappop(heap), heapq.heappop(heap)
        nodes += (left[2], right[2])
        heapq.heappush(heap, (left[0] + right[0], 0x10000 + len(nodes), len(nodes) // 2 - 1))
    return nodes
