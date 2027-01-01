"""Layout of an installed Frostbite 3 game (Dragon Age: Inquisition).

Data is grouped into *superbundles*: a ``<name>.toc`` index beside a
``<name>.sb`` file. The base game keeps them in ``Data/`` and each DLC in
``Update/<dlc>/Data/``. The official patch in ``Update/Patch/Data/`` lists
every superbundle in its ``layout.toc`` and marks each as unchanged (``same``)
or replaced by the patch's own index (``delta``). A patched index may still
point individual bundles back at the base file (``base``).

Two kinds of superbundle exist. In a catalogue-backed one (``cas`` set in the
index) a bundle is a tagged object naming its members by SHA-1. In a binary
one the bundle has a different layout with the data stored inline, see
``bundle``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Container, Iterator

from .binary import FormatError, Reader
from .db import read_db, read_member_names, write_db

_HEADER_SIZE = 0x22C
_MAGIC_PLAIN = b"\x00\xd1\xce\x03"
_MAGIC_XOR = b"\x00\xd1\xce\x01"
PATCH_FOLDER = "Patch"
# First read of a binary bundle's header; most headers fit in it.
_BINARY_LEAD = 0x4000


def read_toc(path: Path):
    """Read a ``.toc`` (or ``layout.toc``) file into its object tree."""
    data = Path(path).read_bytes()
    magic = data[:4]
    if magic == _MAGIC_PLAIN:
        body = data[_HEADER_SIZE:]
    elif magic == _MAGIC_XOR:
        key = bytes(byte ^ 123 for byte in data[0x128:0x128 + 260])
        body = bytes(byte ^ key[i % 257] for i, byte in enumerate(data[_HEADER_SIZE:]))
    else:
        body = data
    try:
        value = read_db(Reader(body))
    except FormatError as exc:
        raise FormatError(f"{path}: {exc}") from None
    if not isinstance(value, dict):
        raise FormatError(f"{path}: not an index file")
    return value


def write_toc(value) -> bytes:
    """Encode an index object with the header Inquisition expects."""
    return _MAGIC_PLAIN + bytes(_HEADER_SIZE - 4) + write_db(value)


@dataclass(frozen=True)
class SuperBundle:
    name: str                 # lowercase, e.g. "win32/globals"
    toc_path: Path            # the index in effect (the patch's when patched)
    base_sb: Path | None      # .sb holding bundles flagged ``base``
    patch_sb: Path | None     # .sb holding the patch's own bundles
    patched: bool
    toc: dict
    base_toc_path: Path | None = None

    def chunk_ids(self) -> set:
        """Chunks listed by the superbundle itself, patch and base index alike.

        A patched index only lists the chunks the patch adds or replaces.
        """
        return {chunk["id"] for chunk in self.toc.get("chunks", [])} | self.base_chunk_ids()

    def base_chunk_ids(self) -> set:
        """Chunks the base game's index lists, whatever the patch adds."""
        if not self.patched:
            return {chunk["id"] for chunk in self.toc.get("chunks", [])}
        if self.base_toc_path is None:
            return set()
        return {chunk["id"] for chunk in read_toc(self.base_toc_path).get("chunks", [])}

    @property
    def catalogue_backed(self) -> bool:
        return bool(self.toc.get("cas"))


class GameData:
    def __init__(self, game_root: Path, ignore_update_folders: tuple[str, ...] = (),
                 patch_folder: str = PATCH_FOLDER) -> None:
        """*patch_folder* names the patch layer to read, the official one by
        default; *ignore_update_folders* are other layers that are not DLC."""
        self.root = Path(game_root)
        self.base_dir = self.root / "Data"
        self.patch_dir = self.root / "Update" / patch_folder / "Data"
        ignored = {PATCH_FOLDER.lower(), patch_folder.lower(),
                   *(name.lower() for name in ignore_update_folders)}
        self.dlc_dirs = sorted(
            entry / "Data" for entry in _listdir(self.root / "Update")
            if entry.name.lower() not in ignored and (entry / "Data").is_dir())
        if not (self.patch_dir / "layout.toc").is_file():
            raise FormatError(f"no patch layout in {self.patch_dir}")
        self.layout = read_toc(self.patch_dir / "layout.toc")
        self._patch_files = _index_files(self.patch_dir)
        # The base game wins over a DLC shipping the same file.
        self._base_files: dict[str, Path] = {}
        for folder in (self.base_dir, *self.dlc_dirs):
            for key, path in _index_files(folder).items():
                self._base_files.setdefault(key, path)

    @property
    def head(self) -> int:
        """The patch's data version, which .fbmod files record."""
        return self.layout.get("head", 0)

    def superbundles(self) -> Iterator[SuperBundle]:
        """Every listed superbundle whose index is installed."""
        for entry in self.layout.get("superBundles", []):
            name = entry.get("name", "").lower()
            base_toc = self._base_files.get(name + ".toc")
            patch_toc = self._patch_files.get(name + ".toc")
            patched = bool(entry.get("delta")) and patch_toc is not None
            toc_path = patch_toc if patched else base_toc
            if toc_path is None:
                continue  # e.g. a language pack that is not installed
            yield SuperBundle(
                name=name, toc_path=toc_path, patched=patched, base_toc_path=base_toc,
                base_sb=self._base_files.get(name + ".sb"),
                patch_sb=self._patch_files.get(name + ".sb") if patched else None,
                toc=read_toc(toc_path))

    def bundles(self, superbundle: SuperBundle, names: Container[str] | None = None
                ) -> Iterator[tuple[dict, dict]]:
        """Yield (index entry, bundle object) for a catalogue-backed superbundle.

        Bundles whose file is missing (uninstalled language data the patch
        still lists) are skipped. *names*, in lowercase, limits what is read.
        """
        for entry, path, raw in self._stored_bundles(superbundle, names):
            try:
                bundle = read_db(Reader(raw))
            except FormatError as exc:
                raise FormatError(f"{path}: bundle {entry.get('id')!r}: {exc}") from None
            if not isinstance(bundle, dict):
                raise FormatError(f"{path}: bundle {entry.get('id')!r} is not an object")
            yield entry, bundle

    def bundle_members(self, superbundle: SuperBundle
                       ) -> Iterator[tuple[dict, list[tuple[str, str]]]]:
        """Like :meth:`bundles`, but only the (kind, name) of each member."""
        for entry, path, raw in self._stored_bundles(superbundle):
            try:
                yield entry, read_member_names(raw)
            except FormatError as exc:
                raise FormatError(f"{path}: bundle {entry.get('id')!r}: {exc}") from None

    def _stored_bundles(self, superbundle: SuperBundle, names: Container[str] | None = None
                        ) -> Iterator[tuple[dict, Path, bytes]]:
        if not superbundle.catalogue_backed:
            return
        handles: dict[Path, object] = {}
        try:
            for entry in superbundle.toc.get("bundles", []):
                if names is not None and entry["id"].lower() not in names:
                    continue
                from_base = entry.get("base") or not superbundle.patched
                path = superbundle.base_sb if from_base else superbundle.patch_sb
                if path is None:
                    continue
                stream = handles.get(path)
                if stream is None:
                    stream = handles[path] = path.open("rb")
                stream.seek(entry["offset"])
                yield entry, path, stream.read(entry["size"])
        finally:
            for stream in handles.values():
                stream.close()

    def binary_bundles(self, superbundle: SuperBundle, names: Container[str] | None = None,
                       headers_only: bool = False
                       ) -> Iterator[tuple[dict, bytes | None, bytes | None]]:
        """Yield (index entry, base copy, delta) for a binary superbundle.

        A bundle the patch left alone has no delta; one the patch added has
        no base copy. Both are given as stored, see ``bundle.read_bundle``,
        and both are missing when the bundle's file is not installed.

        Every bundle is yielded, but the base copy of one not in *names*
        (lowercase) is left out. With *headers_only* the data stops after the
        header, which is all ``read_bundle`` needs with its payloads off.
        """
        if superbundle.catalogue_backed:
            return
        originals: dict[str, dict] = {}
        if superbundle.patched and superbundle.base_toc_path is not None:
            originals = {entry["id"].lower(): entry
                         for entry in read_toc(superbundle.base_toc_path).get("bundles", [])}
        handles: dict[Path, object] = {}

        def piece(path: Path | None, entry: dict | None, delta: bool = False) -> bytes | None:
            if path is None or entry is None:
                return None
            stream = handles.get(path)
            if stream is None:
                stream = handles[path] = path.open("rb")
            stream.seek(entry["offset"])
            if not headers_only:
                return stream.read(entry["size"])
            data = stream.read(min(_BINARY_LEAD, entry["size"]))
            if len(data) < 16:
                return data
            # A delta gives the length of its header part third, a plain
            # bundle first; see ``bundle``.
            size = (16 + int.from_bytes(data[8:12], "big") if delta
                    else 4 + int.from_bytes(data[:4], "big"))
            return data + stream.read(max(0, min(size, entry["size"]) - len(data)))

        try:
            for entry in superbundle.toc.get("bundles", []):
                wanted = names is None or entry["id"].lower() in names
                if entry.get("delta") and superbundle.patched:
                    delta = piece(superbundle.patch_sb, entry, delta=True)
                    base = None if delta is None or not wanted else piece(
                        superbundle.base_sb, originals.get(entry["id"].lower()))
                    yield entry, base, delta
                    continue
                if not wanted:
                    yield entry, None, None
                    continue
                from_base = entry.get("base") or not superbundle.patched
                yield entry, piece(
                    superbundle.base_sb if from_base else superbundle.patch_sb, entry), None
        finally:
            for stream in handles.values():
                stream.close()

    def patch_files(self) -> dict[str, Path]:
        """Lowercase relative path -> file, for the official patch's indexes."""
        return dict(self._patch_files)

    def index_sources(self) -> list[Path]:
        """Files whose change invalidates anything derived from the layout."""
        return sorted({*self._patch_files.values(), *self._base_files.values()})


def _listdir(folder: Path) -> list[Path]:
    try:
        return sorted(entry for entry in folder.iterdir() if entry.is_dir())
    except OSError:
        return []


def _index_files(folder: Path) -> dict[str, Path]:
    """Map lowercase relative path -> real path for the .toc/.sb files."""
    found: dict[str, Path] = {}
    for parent, _dirs, names in os.walk(folder):
        for name in names:
            if name.lower().endswith((".toc", ".sb")):
                path = Path(parent) / name
                found[path.relative_to(folder).as_posix().lower()] = path
    return found
