"""Merge patch mods into a patch layer the game loads in place of its own.

The output is a folder beside the official ``Update/Patch`` with the same
layout and a higher version in ``package.mft``. Files the mods do not touch
are hard-linked from the official patch; only these are written:

* the ``.toc``/``.sb`` of every superbundle holding a changed bundle,
* a new ``cas_NN.cas`` archive with the mods' payloads and a ``cas.cat``
  that lists them after the official entries,
* ``layout.toc`` (changed superbundles are flagged ``delta``) and
  ``package.mft``.

Mods are applied in list order; when two replace the same resource the later
one wins. Only catalogue-backed superbundles are rewritten.
"""

from __future__ import annotations

import copy
import hashlib
import os
import re
import shutil
import struct
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .binary import FormatError, Reader, fnv1
from .cas import Catalogue
from .db import Long, Sha1, read_db, write_db
from .game import GameData, SuperBundle, read_toc, write_toc
from .index import GameIndex
from .mods import PatchMod, PatchResource

_ARCHIVE_LIMIT = 1 << 30
_ARCHIVE_ENTRY_MAGIC = b"\xfa\xce\x0f\xf0"
# Where a daimod or legacy mod lists chunks owned by a superbundle itself.
_TOC_CHUNKS = fnv1("chunks")
_CHUNK_SUPERBUNDLE = "win32/chunks0"
_LISTS = {"ebx": "ebx", "res": "res", "chunk": "chunks"}
Key = tuple[str, str]  # (kind, name)


@dataclass
class MergeReport:
    mods: int = 0
    resources: int = 0
    bundles: int = 0
    superbundles: list[str] = field(default_factory=list)
    payload_bytes: int = 0
    version: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class _BundleOps:
    add: set[Key] = field(default_factory=set)
    modify: set[Key] = field(default_factory=set)
    # What to drop, and which mods (by position) asked for it.
    remove: dict[Key, set[int]] = field(default_factory=dict)


@dataclass
class _Plan:
    payloads: dict[Key, PatchResource] = field(default_factory=dict)
    # Position of the mod each winning payload came from.
    owners: dict[Key, int] = field(default_factory=dict)
    # A chunk's h32 is the name hash of the texture or mesh it belongs to;
    # this maps that hash to the mod whose copy of the resource won.
    res_owners: dict[int, int] = field(default_factory=dict)
    bundles: dict[str, _BundleOps] = field(default_factory=dict)
    # Chunks a superbundle lists itself: replace wherever listed, and list
    # the ones in toc_add if nothing lists them yet.
    toc_modify: set[str] = field(default_factory=set)
    toc_add: set[str] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)

    def ops(self, bundle: str) -> _BundleOps:
        return self.bundles.setdefault(bundle, _BundleOps())


def build_patch(game: GameData, index: GameIndex, mods: list[PatchMod],
                output: Path, version: int | None = None) -> MergeReport:
    """Write the merged patch for *mods* (lowest priority first) to *output*.

    *output* is replaced as a whole. It must be a folder of its own next to
    the official patch, and *game* must have been opened ignoring it.
    """
    output = Path(output)
    official = game.patch_dir.parent
    if output.resolve() == official.resolve() or output / "Data" in game.dlc_dirs:
        raise ValueError(f"{output} is game data, not an output folder")

    plan = _plan(mods, index)
    report = MergeReport(mods=len(mods), resources=len(plan.payloads),
                         warnings=plan.warnings)
    scratch = output.with_name(output.name + ".tmp")
    shutil.rmtree(scratch, ignore_errors=True)
    try:
        _write(game, index, plan, scratch, version, report)
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    shutil.rmtree(output, ignore_errors=True)
    scratch.replace(output)
    return report


# ---------------------------------------------------------------------------
# Planning: what each mod changes
# ---------------------------------------------------------------------------

def _plan(mods: list[PatchMod], index: GameIndex) -> _Plan:
    plan = _Plan()
    by_hash = {fnv1(name): name for name in index.bundle_names()}

    def bundle_name(mod: PatchMod, value: int) -> str | None:
        name = by_hash.get(value)
        if name is None:
            message = f"{mod.path.name}: refers to a bundle the game does not have"
            if message not in plan.warnings:
                plan.warnings.append(message)
        return name

    for number, mod in enumerate(mods):
        if mod.script:
            plan.warnings.append(
                f"{mod.path.name}: configurable mod applied with its default files; "
                "its settings script cannot be run")
        for res in mod.resources:
            if res.kind not in _LISTS:
                if res.kind in ("bundle", "superbundle"):
                    plan.warnings.append(
                        f"{mod.path.name}: adds the {res.kind} {res.name!r}, which is not supported")
                continue
            key = (res.kind, res.name.lower())
            if res.handler:
                plan.warnings.append(
                    f"{mod.path.name}: {res.name!r} needs a merge handler and was skipped")
                continue
            if res.data is not None and res.sha1 is None:
                # Early legacy .fbmod files do not record the payload's hash.
                try:
                    res.sha1 = hashlib.sha1(res.read_data()).digest()
                except OSError as exc:
                    plan.warnings.append(
                        f"{mod.path.name}: payload of {res.name!r} is unreadable ({exc}); skipped")
                    continue
            if res.data is not None:
                plan.payloads[key] = res
                plan.owners[key] = number
            if mod.format != "fbmod":
                if res.kind == "chunk" and res.data is not None:
                    if mod.format == "daimod" and res.first_mip != -1:
                        # A converted texture chunk also has to be listed.
                        plan.toc_add.add(key[1])
                    elif mod.format != "daimod" and mod.format_version < 2:
                        # Before version 2 a changed listing had no action.
                        plan.toc_modify.add(key[1])
                continue
            # Current .fbmod: existing bundles come from the game, new ones from the mod.
            if res.data is not None:
                for bundle in index.bundles_of(*key):
                    plan.ops(bundle).modify.add(key)
                if res.kind == "chunk":
                    plan.toc_modify.add(key[1])
                    if res.toc_chunk and res.added:
                        plan.toc_add.add(key[1])
            for value in res.add_bundles:
                if value == _TOC_CHUNKS:
                    # Frosty's name for a superbundle's own chunk list.
                    if res.kind == "chunk" and res.data is not None:
                        plan.toc_modify.add(key[1])
                        plan.toc_add.add(key[1])
                    continue
                bundle = bundle_name(mod, value)
                if bundle is not None:
                    plan.ops(bundle).add.add(key)

        for action in mod.bundle_actions:
            key = (action.kind, action.name.lower())
            if key[0] not in _LISTS:
                continue
            if action.bundle == _TOC_CHUNKS:
                if key[0] == "chunk" and action.action in ("add", "modify"):
                    plan.toc_modify.add(key[1])
                    if action.action == "add":
                        plan.toc_add.add(key[1])
                continue
            # A daimod swaps a texture's or mesh's chunks by removing the old
            # ones and adding new ones under the same h32. Leaving the old
            # chunk in place gives the game two chunks for one texture, and it
            # never finishes loading. Removing ebx or res this way is untested
            # and skipped, as Frosty does.
            if action.action == "remove" and mod.format == "daimod" and key[0] != "chunk":
                continue
            bundle = bundle_name(mod, action.bundle)
            if bundle is None:
                continue
            ops = plan.ops(bundle)
            if action.action == "remove":
                ops.remove.setdefault(key, set()).add(number)
            elif action.action in ("add", "modify"):
                (ops.add if action.action == "add" else ops.modify).add(key)
    _drop_orphaned_chunks(plan)
    return plan


def _drop_orphaned_chunks(plan: _Plan) -> None:
    """Forget chunks whose texture or mesh was won by another mod.

    Two mods replacing the same texture each bring their own chunk. Only the
    winner's header is used, so the loser's chunk would sit in the bundle as
    a second chunk for that texture.
    """
    plan.res_owners = {
        fnv1(key[1]): owner for key, owner in plan.owners.items() if key[0] == "res"}
    orphans = {
        key for key, res in plan.payloads.items()
        if key[0] == "chunk"
        and plan.res_owners.get(res.h32, plan.owners[key]) != plan.owners[key]}
    for key in orphans:
        del plan.payloads[key]
        del plan.owners[key]
        plan.toc_add.discard(key[1])
        plan.toc_modify.discard(key[1])
    for ops in plan.bundles.values():
        ops.add -= orphans
        ops.modify -= orphans


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def _write(game: GameData, index: GameIndex, plan: _Plan, scratch: Path,
           version: int | None, report: MergeReport) -> None:
    data_out = scratch / "Data"
    data_out.mkdir(parents=True)
    official = game.patch_dir
    superbundles = {sb.name: sb for sb in game.superbundles()}
    used: dict[bytes, bytes] = {}      # SHA-1 -> payload referenced by a rewritten entry
    payloads = _PayloadCache(plan)
    originals = _Originals(game, index, superbundles)
    rewritten: dict[str, bytes] = {}   # lowercase relative path -> new content

    affected: dict[str, list[str]] = {}
    for bundle in plan.bundles:
        owners = index.superbundles_of_bundle(bundle)
        for owner in owners:
            if superbundles[owner].catalogue_backed:
                affected.setdefault(owner, []).append(bundle)
            else:
                report.warnings.append(
                    f"bundle {bundle!r} is stored in a binary superbundle and was not changed")

    for name in sorted(affected):
        superbundle = superbundles[name]
        toc, blob, changed = _rewrite_superbundle(
            game, superbundle, plan, payloads, originals, used, report)
        if not changed:
            continue
        rewritten[name + ".toc"] = write_toc(toc)
        rewritten[name + ".sb"] = blob
        report.superbundles.append(name)
        report.bundles += changed

    for name, content in _rewrite_chunk_lists(superbundles, plan, payloads, used, report).items():
        rewritten[name] = content
        report.superbundles.append(name[:-4])

    layout = copy.deepcopy(game.layout)
    changed_names = {name.rsplit(".", 1)[0] for name in rewritten}
    for entry in layout.get("superBundles", []):
        if entry.get("name", "").lower() in changed_names:
            entry.pop("same", None)
            entry["delta"] = True
    rewritten["layout.toc"] = write_toc(layout)

    catalogue = Catalogue(official)
    new_payloads = {sha1: data for sha1, data in used.items() if sha1 not in catalogue}
    rewritten["cas.cat"] = _write_archives(official, data_out, new_payloads)
    report.payload_bytes = sum(len(data) for data in new_payloads.values())

    # Everything else is the official patch, shared rather than copied.
    for parent, _dirs, names in os.walk(official):
        for filename in names:
            source = Path(parent) / filename
            relative = source.relative_to(official)
            if relative.as_posix().lower() in rewritten:
                continue
            target = data_out / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            _link_or_copy(source, target)
    real_paths = {key: path.relative_to(official) for key, path in game.patch_files().items()}
    for key, content in rewritten.items():
        if key in real_paths:
            relative = real_paths[key]
        elif key in ("layout.toc", "cas.cat"):
            relative = Path(key)
        else:
            # Not part of the official patch yet: use the base file's spelling.
            base = superbundles[key.rsplit(".", 1)[0]].base_toc_path
            relative = _base_relative(game, base).with_suffix("." + key.rsplit(".", 1)[1])
        target = data_out / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    report.version = _write_manifest(official.parent / "package.mft",
                                     scratch / "package.mft", version)


def _base_relative(game: GameData, path: Path) -> Path:
    for folder in (game.base_dir, *game.dlc_dirs):
        try:
            return path.relative_to(folder)
        except ValueError:
            continue
    raise FormatError(f"{path} is outside the game's data folders")


def _link_or_copy(source: Path, target: Path) -> None:
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def _write_manifest(source: Path, target: Path, version: int | None) -> int:
    text = source.read_bytes().decode("latin-1")
    match = re.search(r"(?im)^(Version\s+)(\d+)", text)
    if match is None:
        raise FormatError(f"{source}: no Version line")
    if version is None:
        version = int(match.group(2)) + 1
    target.write_bytes((text[:match.start()] + match.group(1) + str(version)
                        + text[match.end():]).encode("latin-1"))
    return version


class _PayloadCache:
    """Stored payloads of the winning resources, read once."""

    def __init__(self, plan: _Plan) -> None:
        self._plan = plan
        self._data: dict[Key, bytes] = {}

    def resource(self, key: Key) -> PatchResource | None:
        return self._plan.payloads.get(key)

    def res_owner(self, h32: int) -> int | None:
        return self._plan.res_owners.get(h32)

    def data(self, key: Key) -> bytes:
        if key not in self._data:
            self._data[key] = self._plan.payloads[key].read_data()
        return self._data[key]


class _Originals:
    """Finds a resource's existing bundle entry, to add it to another bundle."""

    def __init__(self, game: GameData, index: GameIndex,
                 superbundles: dict[str, SuperBundle]) -> None:
        self._game, self._index, self._superbundles = game, index, superbundles

    def entry(self, key: Key) -> dict | None:
        kind, name = key
        for bundle_name in self._index.bundles_of(kind, name):
            for owner in self._index.superbundles_of_bundle(bundle_name):
                for entry, bundle in self._game.bundles(self._superbundles[owner]):
                    if entry["id"].lower() != bundle_name:
                        continue
                    for item in bundle.get(_LISTS[kind], []):
                        if _entry_key(kind, item) == key:
                            return copy.deepcopy(item)
        return None


def _entry_key(kind: str, item: dict) -> Key:
    return (kind, str(item["id"]) if kind == "chunk" else item["name"].lower())


def _rewrite_superbundle(game: GameData, superbundle: SuperBundle, plan: _Plan,
                         payloads: _PayloadCache, originals: _Originals,
                         used: dict[bytes, bytes], report: MergeReport):
    """Return (index object, .sb content, number of bundles changed)."""
    toc = copy.deepcopy(superbundle.toc)
    body = bytearray()
    placed: list[tuple[dict, int]] = []   # index entries now stored in the new file
    changed = 0
    handles: dict[Path, object] = {}
    try:
        for entry in toc.get("bundles", []):
            from_base = bool(entry.get("base")) or not superbundle.patched
            ops = plan.bundles.get(entry["id"].lower())
            path = superbundle.base_sb if from_base else superbundle.patch_sb
            if path is None or (from_base and ops is None):
                if from_base:
                    entry["base"] = True
                continue
            stream = handles.get(path)
            if stream is None:
                stream = handles[path] = path.open("rb")
            stream.seek(entry["offset"])
            raw = stream.read(entry["size"])
            if ops is not None:
                bundle = read_db(Reader(raw))
                if _apply(bundle, ops, payloads, originals, used, report):
                    raw = write_db(bundle)
                    changed += 1
                elif from_base:
                    entry["base"] = True
                    continue
            entry.pop("base", None)
            entry["delta"] = True
            entry["size"] = len(raw)
            placed.append((entry, len(body)))
            body += raw
    finally:
        for stream in handles.values():
            stream.close()
    if not changed:
        return toc, b"", 0

    # The file is one object holding a "bundles" list; offsets point into it.
    listing = _varint(len(body) + 1)
    head = b"\x82" + _varint(len(listing) + len(body) + 11) + b"\x01bundles\x00" + listing
    for entry, offset in placed:
        entry["offset"] = Long(len(head) + offset)
    return toc, head + bytes(body) + b"\x00\x00", changed


def _apply(bundle: dict, ops: _BundleOps, payloads: _PayloadCache,
           originals: _Originals, used: dict[bytes, bytes], report: MergeReport) -> bool:
    """Apply *ops* to a bundle object in place. True when something changed."""
    changed = False
    for kind, field_name in _LISTS.items():
        items = bundle.get(field_name)
        present = {_entry_key(kind, item): item for item in items or []}

        doomed = {key for key in ops.remove if key[0] == kind and key in present}
        if doomed and kind == "chunk":
            # chunkMeta runs parallel to the chunk list.
            metas = bundle.get("chunkMeta")
            paired = metas is not None and len(metas) == len(items)
            if paired:
                # Keep a chunk when the mod that won its texture or mesh did
                # not ask for the removal: that mod still refers to it.
                for item, meta in zip(items, metas):
                    key = _entry_key(kind, item)
                    owner = payloads.res_owner(meta.get("h32"))
                    if key in doomed and owner is not None and owner not in ops.remove[key]:
                        doomed.discard(key)
                bundle["chunkMeta"] = [
                    meta for item, meta in zip(items, metas)
                    if _entry_key(kind, item) not in doomed]
            else:
                doomed = set()
        if doomed:
            items[:] = [item for item in items if _entry_key(kind, item) not in doomed]
            changed = True

        for key in sorted(k for k in ops.modify | ops.add if k[0] == kind):
            item = present.get(key)
            res = payloads.resource(key)
            if key in doomed:
                continue
            if item is not None:
                if res is None:
                    continue  # already a member, nothing to replace it with
                _fill(kind, item, res, payloads.data(key), bundle, replacing=True)
            elif key in ops.add:
                if res is not None:
                    item = {"id": uuid.UUID(key[1])} if kind == "chunk" else {"name": res.name}
                    _fill(kind, item, res, payloads.data(key), bundle, replacing=False)
                else:
                    item = originals.entry(key)
                    if item is None:
                        report.warnings.append(
                            f"{key[1]!r} is added to a bundle but exists nowhere in the game")
                        continue
                if items is None:
                    items = bundle[field_name] = []
                    if kind == "chunk":
                        bundle.setdefault("chunkMeta", [])
                items.append(item)
            else:
                continue
            if res is not None and not res.inline:
                used[bytes(res.sha1)] = payloads.data(key)
            changed = True

    if changed:
        bundle.pop("bmm", None)
        bundle.pop("dbx", None)
        bundle["totalSize"] = _like(bundle.get("totalSize", Long(0)), _total_size(bundle))
    return changed


def _total_size(bundle: dict) -> int:
    """Stored bytes the bundle loads; a ranged chunk counts only its range.

    This reproduces the value in every bundle of the shipped game.
    """
    total = sum(item.get("size", 0)
                for name in ("ebx", "res") for item in bundle.get(name) or [])
    for chunk in bundle.get("chunks") or []:
        if "rangeEnd" in chunk:
            total += chunk["rangeEnd"] - chunk.get("rangeStart", 0)
        else:
            total += chunk.get("size", 0)
    return total


def _fill(kind: str, item: dict, res: PatchResource, data: bytes, bundle: dict,
          replacing: bool) -> None:
    """Point a bundle entry at a mod's payload."""
    item["sha1"] = Sha1(res.sha1)
    item["size"] = _like(item.get("size", 0 if kind == "chunk" else Long(0)), len(data))
    if kind != "chunk":
        item["originalSize"] = _like(item.get("originalSize", Long(0)), res.original_size)
    if kind == "res":
        if not replacing:
            item["resType"] = _signed(res.res_type, 32)
        item["resMeta"] = res.res_meta
        item["resRid"] = Long(_signed(res.res_rid, 64))
    if kind == "chunk":
        if res.first_mip != -1:
            # The range is the part of the payload the bundle's own mips sit
            # in, and the game waits forever on an empty one. Some mods leave
            # it at zero, or longer than the payload; the game's own way of
            # saying "all of it" is nought to the payload's size.
            start, end = res.range_start, res.range_end
            if not start < end <= len(data):
                start, end = 0, len(data)
            item["rangeStart"] = _signed(start, 32)
            item["rangeEnd"] = _signed(end, 32)
            if replacing:
                # chunkMeta runs parallel to the chunk list. A new chunk gets
                # its own entry below; another chunk's entry is never touched,
                # even when it shares the h32 of the texture it belonged to.
                chunks, metas = bundle.get("chunks") or [], bundle.get("chunkMeta") or []
                position = next((i for i, other in enumerate(chunks) if other is item), -1)
                if 0 <= position < len(metas) and len(metas) == len(chunks):
                    metas[position].setdefault("meta", {})["firstMip"] = res.first_mip
        elif replacing:
            item.pop("rangeStart", None)
            item.pop("rangeEnd", None)
        item["logicalOffset"] = _signed(res.logical_offset, 32)
        item["logicalSize"] = _signed(res.logical_size, 32)
        if not replacing:
            meta = {"firstMip": res.first_mip} if res.first_mip != -1 else {}
            bundle.setdefault("chunkMeta", []).append({"h32": res.h32, "meta": meta})
    # Some entries carry their payload in the bundle itself as well as in the
    # catalogue, texture headers above all. The game reads that copy, so an
    # entry that had one keeps one.
    if res.inline or "idata" in item:
        item["idata"] = data
    if replacing:
        # A full replacement, not a delta against the base game's copy.
        item["casPatchType"] = 1
        item.pop("baseSha1", None)
        item.pop("deltaSha1", None)


def _rewrite_chunk_lists(superbundles: dict[str, SuperBundle], plan: _Plan,
                         payloads: _PayloadCache, used: dict[bytes, bytes],
                         report: MergeReport) -> dict[str, bytes]:
    """Update chunks that a superbundle lists itself, outside any bundle."""
    out: dict[str, bytes] = {}
    pending = {guid for guid in plan.toc_modify | plan.toc_add
               if ("chunk", guid) in plan.payloads}
    if not pending:
        return out
    listings = {
        name: {str(guid) for guid in superbundle.chunk_ids()}
        for name, superbundle in superbundles.items()
        if superbundle.catalogue_backed and not superbundle.toc.get("bundles")}
    unlisted = (pending & plan.toc_add).difference(*listings.values())
    for name, listed in listings.items():
        superbundle = superbundles[name]
        wanted = pending & listed
        if name == _CHUNK_SUPERBUNDLE:
            wanted |= unlisted
        if not wanted:
            continue
        # A patched list holds only what the patch changed, so start from it;
        # an unpatched one starts empty and gains just the changed chunks.
        chunks = copy.deepcopy(superbundle.toc.get("chunks", [])) if superbundle.patched else []
        by_id = {str(chunk["id"]): chunk for chunk in chunks}
        for guid in sorted(wanted):
            res = plan.payloads[("chunk", guid)]
            chunk = by_id.get(guid)
            if chunk is None:
                chunk = {"id": uuid.UUID(guid)}
                chunks.append(chunk)
            chunk["sha1"] = Sha1(res.sha1)
            if guid in listed:
                chunk.pop("base", None)
                chunk["delta"] = True
            used[bytes(res.sha1)] = payloads.data(("chunk", guid))
        # The shipped patch keeps this list ordered by the GUID's stored bytes.
        chunks.sort(key=lambda chunk: chunk["id"].bytes_le)
        out[name + ".toc"] = write_toc({"bundles": [], "chunks": chunks, "cas": True})
        if not superbundle.patched:
            out[name + ".sb"] = write_db({"bundles": []})
    return out


def _write_archives(official: Path, data_out: Path, payloads: dict[bytes, bytes]) -> bytes:
    """Store *payloads* in new archives; return the extended catalogue."""
    catalogue = bytearray((official / "cas.cat").read_bytes())
    number = 1
    taken = {path.name.lower() for path in official.glob("cas_*.cas")}
    while f"cas_{number:02d}.cas" in taken:
        number += 1
    stream = None
    written = 0
    try:
        for sha1, data in sorted(payloads.items()):
            entry = _ARCHIVE_ENTRY_MAGIC + sha1 + struct.pack("<q", len(data))
            if stream is None or written + len(entry) + len(data) > _ARCHIVE_LIMIT:
                if stream is not None:
                    stream.close()
                    number += 1
                stream = (data_out / f"cas_{number:02d}.cas").open("wb")
                written = 0
            stream.write(entry)
            stream.write(data)
            catalogue += sha1 + struct.pack("<III", written + len(entry), len(data), number)
            written += len(entry) + len(data)
    finally:
        if stream is not None:
            stream.close()
    return bytes(catalogue)


def _varint(value: int) -> bytes:
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _like(old, value: int):
    """Keep a rewritten number in the integer width the field already had."""
    return Long(value) if isinstance(old, Long) else int(value)


def _signed(value: int, bits: int) -> int:
    value &= (1 << bits) - 1
    return value - (1 << bits) if value >> (bits - 1) else value
