"""Readers for Frostbite patch mods: Frosty's .fbmod and DAI Mod Manager's .daimod.

Neither format is a set of loose files. A mod carries replacement payloads for
named game resources plus the bundles they belong to, and only takes effect
once merged into a patch layer. Three on-disk layouts exist:

* binary .fbmod (Frosty 1.0.5+): header, resource table, then the payloads.
* legacy .fbmod: one tagged object (see ``db``) with the payloads in numbered
  ``<name>_NN.archive`` files beside it.
* .daimod: an XML manifest, an optional C# configuration script, then the
  payloads.

All three are read into the same :class:`PatchMod`. Payloads stay on disk and
are fetched through :meth:`PatchResource.read_data`; they are stored exactly
as the game's archives hold them (already compressed).
"""

from __future__ import annotations

import hashlib
import mmap
import struct
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .binary import FormatError, Reader, fnv1
from . import texttable
from .bundle import unpack_blocks
from .db import read_db

_FBMOD_MAGIC = b"FROSTY\x00\x01"
_FBMOD_MAX_VERSION = 5
_DAIMOD_MAGIC = b"DAIMODV2"
# Binary .fbmod resource type bytes.
_KINDS = {0: "embedded", 1: "ebx", 2: "res", 3: "chunk", 4: "bundle"}


@dataclass(frozen=True)
class DataRef:
    path: Path
    offset: int
    size: int


@dataclass
class PatchResource:
    """One entry of a mod: a payload and/or bundle membership for a resource.

    ``name`` is the resource path for ebx/res/bundle and the canonical GUID
    string for chunks. ``sha1`` is the hash of the stored payload.
    """
    kind: str
    name: str
    sha1: bytes | None = None
    original_size: int = 0
    inline: bool = False
    toc_chunk: bool = False
    added: bool = False
    handler: int = 0
    user_data: str = ""
    # FNV-1 hashes of the bundles this resource is added to.
    add_bundles: tuple[int, ...] = ()
    res_type: int = 0
    res_rid: int = 0
    res_meta: bytes = b""
    range_start: int = 0
    range_end: int = 0
    logical_offset: int = 0
    logical_size: int = 0
    h32: int = 0
    first_mip: int = -1
    super_bundle: int = 0
    data: DataRef | None = None

    def read_data(self) -> bytes | None:
        if self.data is None:
            return None
        with self.data.path.open("rb") as stream:
            stream.seek(self.data.offset)
            payload = stream.read(self.data.size)
        if len(payload) != self.data.size:
            raise FormatError(f"{self.data.path.name}: payload of {self.name!r} is truncated")
        return payload


@dataclass(frozen=True)
class BundleAction:
    """Legacy/daimod style: an explicit per-bundle add, modify or remove."""
    bundle: int
    action: str
    kind: str
    name: str


@dataclass
class PatchMod:
    path: Path
    format: str
    format_version: int
    title: str = ""
    author: str = ""
    category: str = ""
    version: str = ""
    description: str = ""
    link: str = ""
    game_profile: str = ""
    game_version: int = 0
    resources: list[PatchResource] = field(default_factory=list)
    bundle_actions: list[BundleAction] = field(default_factory=list)
    # C# source of a configurable daimod. Such a mod rewrites its own payloads
    # at install time, which cannot be reproduced without running the script.
    script: str = ""


def patch_mod_members(path) -> list[str]:
    """Names of the resources *path* replaces, for conflict detection.

    One entry per payload, as ``ebx/<name>``, ``res/<name>`` or
    ``chunk/<guid>``: two mods naming the same entry replace the same game
    resource, and the merge lets only the later one through. A file that
    cannot be read lists nothing.

    A text mod changes single lines of a text table, and the merge combines
    them, so each line is an entry of its own: ``text/<table>/<line id>``.
    """
    try:
        mod = read_patch_mod(Path(path))
    except (FormatError, OSError, ValueError):
        return []
    members = set()
    for res in mod.resources:
        if res.data is None or res.kind not in ("ebx", "res", "chunk"):
            continue
        name = res.name.lower()
        if not res.handler:
            members.add(f"{res.kind}/{name}")
        elif res.kind == "res" and res.handler == texttable.HANDLER:
            try:
                edits = texttable.read_text_edits(res.read_data())
            except (FormatError, OSError, struct.error):
                continue
            members.update(f"text/{name}/{number:08x}" for number in edits.texts)
            members.update(f"text/{name}/adjective/{number:08x}" for number in edits.adjectives)
    return sorted(members)


def check_payloads(mod: PatchMod) -> None:
    """Raise FormatError when a payload of *mod* is damaged.

    A payload that does not match the hash the mod records is only taken as
    damaged when it does not unpack either, in case a tool recorded some other
    hash. A text mod's lines are not stored as blocks; the merge checks them.
    """
    for res in mod.resources:
        if (res.data is None or res.sha1 is None or res.handler
                or res.kind not in ("ebx", "res", "chunk")):
            continue
        data = res.read_data()
        if hashlib.sha1(data).digest() == res.sha1:
            continue
        try:
            unpack_blocks(data)
        except FormatError as exc:
            raise FormatError(f"the data of {res.name!r} is damaged ({exc})") from None


def read_patch_mod(path: Path) -> PatchMod:
    """Read *path* as whichever patch mod format its content is."""
    path = Path(path)
    with path.open("rb") as stream:
        if path.stat().st_size == 0:
            raise FormatError(f"{path.name}: empty file")
        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            try:
                if data[:8] == _FBMOD_MAGIC:
                    return _read_fbmod(path, data)
                if data[:8] == _DAIMOD_MAGIC:
                    return _read_daimod(path, data)
                return _read_legacy_fbmod(path, data)
            except FormatError as exc:
                raise FormatError(f"{path.name}: {exc}") from None


# ---------------------------------------------------------------------------
# Binary .fbmod
# ---------------------------------------------------------------------------

def _read_fbmod(path: Path, data) -> PatchMod:
    reader = Reader(data, 8)
    version = reader.u32()
    if version > _FBMOD_MAX_VERSION:
        raise FormatError(f"unsupported .fbmod version {version}")
    table_offset = reader.i64()
    table_count = reader.i32()
    payload_base = table_offset + table_count * 16
    if not 0 <= table_offset <= payload_base <= len(data):
        raise FormatError("payload table lies outside the file")

    mod = PatchMod(path=path, format="fbmod", format_version=version)
    mod.game_profile = reader.sized_str(reader.u8())
    mod.game_version = reader.i32()
    mod.title = reader.cstr()
    mod.author = reader.cstr()
    mod.category = reader.cstr()
    mod.version = reader.cstr()
    mod.description = reader.cstr()
    if version >= 5:
        mod.link = reader.cstr()

    for _ in range(reader.i32()):
        kind = _KINDS.get(reader.u8())
        if kind is None:
            raise FormatError(f"unknown resource type at {reader.pos - 1}")
        res = PatchResource(kind=kind, name="")
        index = reader.i32()
        # Up to version 3 a resource without a payload had no name either.
        if version > 3 or index != -1:
            res.name = reader.cstr()
        if index != -1:
            res.sha1 = reader.bytes(20)
            res.original_size = reader.i64()
            flags = reader.u8()
            res.inline = bool(flags & 0x01)
            res.toc_chunk = bool(flags & 0x02)
            res.added = bool(flags & 0x08)
            res.handler = reader.i32()
            if version >= 3:
                res.user_data = reader.cstr()
        if version <= 3 and index != -1:
            # Bundles the resource already lives in; derived from the game now.
            for _ in range(reader.i32()):
                reader.i32()
        if version > 3 or index != -1:
            res.add_bundles = tuple(reader.i32() for _ in range(reader.i32()))

        if kind == "res":
            res.res_type = reader.u32()
            res.res_rid = reader.u64()
            res.res_meta = reader.bytes(reader.i32())
        elif kind == "chunk":
            res.range_start = reader.u32()
            res.range_end = reader.u32()
            res.logical_offset = reader.u32()
            res.logical_size = reader.u32()
            res.h32 = reader.i32()
            res.first_mip = reader.i32()
        elif kind == "bundle":
            res.name = reader.cstr()
            res.super_bundle = reader.i32()

        if index != -1:
            if not 0 <= index < table_count:
                raise FormatError(f"{res.name!r} points at payload {index} of {table_count}")
            entry = Reader(data, table_offset + index * 16)
            offset, size = entry.i64(), entry.i64()
            if offset < 0 or size < 0 or payload_base + offset + size > len(data):
                raise FormatError(f"payload of {res.name!r} lies outside the file")
            res.data = DataRef(path, payload_base + offset, size)
        mod.resources.append(res)
    return mod


# ---------------------------------------------------------------------------
# Legacy .fbmod (tagged object + .archive files)
# ---------------------------------------------------------------------------

def _read_legacy_fbmod(path: Path, data) -> PatchMod:
    root = read_db(Reader(data))
    magic = root.get("magic", "") if isinstance(root, dict) else ""
    if not magic.startswith("FBMOD"):
        raise FormatError("not a Frostbite patch mod")
    version = int(magic[6:]) if magic[6:].isdigit() else 0

    mod = PatchMod(
        path=path, format="fbmod-legacy", format_version=version,
        title=root.get("title", ""), author=root.get("author", ""),
        category=root.get("category", ""), version=root.get("version", ""),
        description=root.get("description", ""),
        game_profile=root.get("gameProfile", ""),
        game_version=root.get("gameVersion", 0),
    )
    for entry in root.get("resources", []):
        kind = entry.get("type", "")
        res = PatchResource(kind=kind, name=entry.get("name", ""))
        if kind == "chunk":
            res.name = str(uuid.UUID(res.name))
        sha1 = entry.get("sha1")
        res.sha1 = bytes(sha1) if sha1 is not None else None
        res.original_size = entry.get("uncompressedSize", 0)
        res.inline = entry.get("shouldInline", False)
        res.res_type = entry.get("resType", 0) & 0xFFFFFFFF
        res.res_rid = entry.get("resRid", 0) & 0xFFFFFFFFFFFFFFFF
        res.res_meta = entry.get("resMeta", b"")
        res.range_start = entry.get("rangeStart", 0) & 0xFFFFFFFF
        res.range_end = entry.get("rangeEnd", 0) & 0xFFFFFFFF
        res.logical_offset = entry.get("logicalOffset", 0) & 0xFFFFFFFF
        res.logical_size = entry.get("logicalSize", 0) & 0xFFFFFFFF
        res.h32 = entry.get("h32", 0)
        res.first_mip = entry.get("firstMip", -1)
        if "archiveIndex" in entry:
            archive = path.with_name(f"{path.stem}_{entry['archiveIndex']:02d}.archive")
            res.data = DataRef(archive, entry.get("archiveOffset", 0),
                               entry.get("compressedSize", 0))
        mod.resources.append(res)

    for action in root.get("actions", []):
        index = action.get("resourceId", -1)
        if not 0 <= index < len(mod.resources):
            raise FormatError(f"bundle action points at resource {index}")
        res = mod.resources[index]
        mod.bundle_actions.append(BundleAction(
            fnv1(action.get("bundle", "").lower()), action.get("type", ""), res.kind, res.name))
    return mod


# ---------------------------------------------------------------------------
# .daimod
# ---------------------------------------------------------------------------

def _read_daimod(path: Path, data) -> PatchMod:
    reader = Reader(data, 8)
    reader.i32()
    reader.cstr()
    manifest = reader.cstr()
    script = reader.cstr()
    payloads: list[DataRef] = []
    for _ in range(reader.i32()):
        size = reader.i32()
        payloads.append(DataRef(path, reader.pos, size))
        reader.skip(size)

    try:
        root = ET.fromstring(manifest)
    except ET.ParseError as exc:
        raise FormatError(f"unreadable manifest ({exc})") from None

    def text(tag: str) -> str:
        return (root.findtext(f"details/{tag}") or "").strip()

    mod = PatchMod(
        path=path, format="daimod", format_version=_int(root.get("version")),
        title=text("name"), author=text("author"), version=text("version"),
        description=text("description"), category="DAI Mods",
        game_profile="DragonAgeInquisition",
        game_version=_int(root.get("minPatchVersion")), script=script,
    )

    # Bundle entries point at manifest positions, removals included.
    actions: list[str] = []
    for element in root.findall("resources/resource"):
        kind = element.get("type", "")
        action = element.get("action", "")
        actions.append(action)
        res = PatchResource(kind=kind, name=element.get("name", ""))
        res.added = action == "add"
        if element.get("sha1"):
            res.sha1 = bytes.fromhex(element.get("sha1"))
        res.original_size = _int(element.get("originalSize"))
        if kind == "res":
            res.res_type = _int(element.get("resType")) & 0xFFFFFFFF
            res.res_rid = _int(element.get("resRid")) & 0xFFFFFFFFFFFFFFFF
            res.res_meta = bytes.fromhex(element.get("meta", ""))
        elif kind == "chunk":
            # Stored as the hex of the GUID's on-disk bytes.
            res.name = str(uuid.UUID(bytes_le=bytes.fromhex(res.name)))
            res.range_start = _int(element.get("rangeStart"))
            res.range_end = _int(element.get("rangeEnd"))
            res.logical_offset = _int(element.get("logicalOffset"))
            res.logical_size = _int(element.get("logicalSize"))
            res.h32 = _int(element.get("chunkH32"))
            res.original_size = res.logical_size
            meta = element.get("meta", "00")
            if meta != "00" and len(meta) >= 28:
                # A little-endian int32 inside a small tagged object.
                res.first_mip = int.from_bytes(
                    bytes.fromhex(meta[20:28]), "little", signed=True)
        if element.get("resourceId") is not None:
            index = _int(element.get("resourceId"))
            if not 0 <= index < len(payloads):
                raise FormatError(f"{res.name!r} points at payload {index} of {len(payloads)}")
            res.data = payloads[index]
        mod.resources.append(res)

    for bundle in root.findall("bundles/bundle"):
        name = fnv1(bundle.get("name", "").lower())
        for entry in bundle.findall("entries/entry"):
            index = _int(entry.get("id"), -1)
            if not 0 <= index < len(mod.resources):
                raise FormatError(f"bundle {bundle.get('name')!r} points at resource {index}")
            res = mod.resources[index]
            mod.bundle_actions.append(BundleAction(name, actions[index], res.kind, res.name))
    return mod


def _int(value: str | None, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except ValueError:
        return default
