"""Focused checks for the Frostbite patch mod readers.

Run directly from the source tree::

    python3 src/Utils/frostbite/_selftest.py

Builds each mod layout (.daimod, binary .fbmod, legacy .fbmod) in a temp
folder and reads it back, round-trips the tagged object format, reads a small
synthetic game folder through the catalogue, layout and index code, and
merges mods into a patch layer for that folder.
"""

from __future__ import annotations

import hashlib
import struct
import sys
import tempfile
import uuid
import zlib
from pathlib import Path

_SRC_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from Utils.frostbite.binary import FormatError, Reader, fnv1  # noqa: E402
from Utils.frostbite import bundle as binary_bundle  # noqa: E402
from Utils.frostbite.bundle import Bundle, Member, read_bundle, write_delta  # noqa: E402
from Utils.frostbite.db import Double, Long, Sha1, read_db, read_member_names, write_db  # noqa: E402
from Utils.frostbite.cas import Catalogue, unpack_payload  # noqa: E402
from Utils.frostbite.game import GameData, read_toc, write_toc  # noqa: E402
from Utils.frostbite.index import GameIndex, fingerprint  # noqa: E402
from Utils.frostbite.merge import build_patch  # noqa: E402
from Utils.frostbite.mods import check_payloads, patch_mod_members, read_patch_mod  # noqa: E402
from Utils.frostbite import texttable  # noqa: E402
from Utils.frostbite.texttable import TextTable, read_text_table, write_text_table  # noqa: E402

_GUID = uuid.UUID("223ddc49-6335-49db-92b8-f29cf82ed74d")
_MESH_GUID = uuid.UUID("5a97057b-9304-59af-9ba4-64c116ae2ec5")
_BUNDLE = "win32/da3/actors/hero/models/hero_bundle"


def _cstr(text: str) -> bytes:
    return text.encode("latin-1") + b"\0"


def _fbmod(version: int, resources: list[tuple[bytes, bytes | None]]) -> bytes:
    """Assemble a binary .fbmod from (record bytes, payload) pairs."""
    head = _cstr("Title") + _cstr("Author") + _cstr("Cat") + _cstr("1.2") + _cstr("Desc")
    if version >= 5:
        head += _cstr("https://example.invalid/mod")
    records = struct.pack("<i", len(resources)) + b"".join(r for r, _ in resources)
    profile = b"DragonAgeInquisition"
    payloads = [p for _, p in resources if p is not None]
    table_offset = 8 + 4 + 8 + 4 + 1 + len(profile) + 4 + len(head) + len(records)
    table, blob = b"", b""
    for payload in payloads:
        table += struct.pack("<qq", len(blob), len(payload))
        blob += payload
    return (b"FROSTY\x00\x01" + struct.pack("<Iqi", version, table_offset, len(payloads))
            + bytes([len(profile)]) + profile + struct.pack("<i", 598987)
            + head + records + table + blob)


def _base(kind: int, index: int, name: str, payload: bytes, version: int,
          flags: int = 0, bundles: tuple[int, ...] = ()) -> bytes:
    out = bytes([kind]) + struct.pack("<i", index) + _cstr(name)
    out += hashlib.sha1(payload).digest() + struct.pack("<qBi", 1000, flags, 0)
    if version >= 3:
        out += _cstr("user")
    if version <= 3:
        out += struct.pack("<ii", 1, 77)
    return out + struct.pack(f"<i{len(bundles)}i", len(bundles), *bundles)


def test_fnv1_matches_known_bundle_hash() -> None:
    assert fnv1("") == 5381
    assert fnv1("a") == (5381 * 33) ^ ord("a")
    # Signed, as the formats store it.
    assert -0x80000000 <= fnv1(_BUNDLE) < 0x80000000


def test_db_round_trip_keeps_field_types() -> None:
    value = {
        "name": "Win32/globals", "delta": True, "count": 7, "offset": Long(1 << 40),
        "ratio": 0.5, "exact": Double(0.1), "id": _GUID, "sha1": Sha1(bytes(range(20))),
        "meta": b"\x01\x02", "items": [{"id": "a"}, 3, "text"], "empty": [],
    }
    encoded = write_db(value)
    reader = Reader(encoded)
    decoded = read_db(reader)
    assert reader.pos == len(encoded)
    assert decoded == value
    assert type(decoded["offset"]) is Long and type(decoded["count"]) is int
    assert type(decoded["sha1"]) is Sha1 and type(decoded["exact"]) is Double
    assert write_db(decoded) == encoded


def test_member_names_match_the_whole_bundle() -> None:
    bundle = {"path": "Win32/A", "ebx": [{"size": 1, "name": "DA3/Plot"}, {"name": "da3/b"}],
              "res": [], "chunks": [{"id": _GUID, "size": 3}], "chunkMeta": [{"h32": 1}],
              "totalSize": Long(4)}
    raw = write_db(bundle)
    assert read_member_names(raw) == [
        ("ebx", "da3/plot"), ("ebx", "da3/b"), ("chunk", str(_GUID))]
    wrong_type = write_db({"chunks": [{"id": "not a guid"}]})
    for damaged in (raw[:-20], wrong_type, write_db({"ebx": [{"size": 1}]}), write_db([1]), b""):
        try:
            read_member_names(damaged)
        except FormatError:
            continue
        raise AssertionError(f"damaged bundle {damaged!r} was accepted")


def test_binary_fbmod_current_version() -> None:
    ebx, chunk = b"EBXDATA", b"CHUNKDATA!"
    hashes = (fnv1(_BUNDLE), 5)
    mod = _fbmod(5, [
        (bytes([0]) + struct.pack("<i", -1) + _cstr("Icon") + struct.pack("<i", 0), None),
        (_base(1, 0, "da3/plots/court", ebx, 5, flags=0x08, bundles=hashes), ebx),
        (_base(2, -1, "", b"", 5)[:1] + struct.pack("<i", -1) + _cstr("da3/res/only_bundles")
         + struct.pack("<ii", 1, 9) + struct.pack("<IQi", 0x49B156D4, 2 ** 63 + 1, 2) + b"\xaa\xbb", None),
        (_base(3, 1, str(_GUID), chunk, 5, flags=0x03)
         + struct.pack("<IIIIii", 1, 2, 3, 4, -5, 6), chunk),
        (bytes([4]) + struct.pack("<i", -1) + _cstr("") + struct.pack("<i", 0)
         + _cstr(_BUNDLE) + struct.pack("<i", 1234), None),
    ])
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "mod.fbmod"
        path.write_bytes(mod)
        read = read_patch_mod(path)
    assert (read.format, read.format_version, read.game_version) == ("fbmod", 5, 598987)
    assert (read.title, read.link) == ("Title", "https://example.invalid/mod")
    icon, court, res, chunk_res, bundle = read.resources
    assert icon.kind == "embedded" and icon.data is None
    assert court.added and court.add_bundles == hashes and court.user_data == "user"
    assert res.name == "da3/res/only_bundles" and res.add_bundles == (9,)
    assert (res.res_type, res.res_rid, res.res_meta) == (0x49B156D4, 2 ** 63 + 1, b"\xaa\xbb")
    assert chunk_res.inline and chunk_res.toc_chunk and not chunk_res.added
    assert (chunk_res.range_end, chunk_res.h32, chunk_res.first_mip) == (2, -5, 6)
    assert (bundle.name, bundle.super_bundle) == (_BUNDLE, 1234)
    assert court.data.size == len(ebx) and chunk_res.data.size == len(chunk)


def test_binary_fbmod_payloads_are_read_by_reference() -> None:
    ebx, chunk = b"EBXDATA", b"CHUNKDATA!"
    mod = _fbmod(3, [
        (_base(1, 0, "da3/a", ebx, 3, bundles=(4,)), ebx),
        (bytes([1]) + struct.pack("<i", -1), None),
        (_base(3, 1, str(_GUID), chunk, 3) + struct.pack("<IIIIii", 0, 0, 0, 9, 0, -1), chunk),
    ])
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "old.fbmod"
        path.write_bytes(mod)
        read = read_patch_mod(path)
        first, unnamed, last = read.resources
        assert first.read_data() == ebx and last.read_data() == chunk
        assert hashlib.sha1(first.read_data()).digest() == first.sha1
        # Version 3 lists existing bundles first; only the added ones are kept.
        assert first.add_bundles == (4,)
        assert unnamed.name == "" and unnamed.read_data() is None


def test_binary_fbmod_rejects_newer_version_and_bad_payload() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "new.fbmod"
        path.write_bytes(_fbmod(6, []))
        try:
            read_patch_mod(path)
            raise AssertionError("version 6 was accepted")
        except FormatError as exc:
            assert "version 6" in str(exc) and "new.fbmod" in str(exc)
        path.write_bytes(_fbmod(5, [(_base(1, 3, "da3/a", b"x", 5), b"x")]))
        try:
            read_patch_mod(path)
            raise AssertionError("out-of-range payload index was accepted")
        except FormatError as exc:
            assert "payload 3" in str(exc)


def test_legacy_fbmod_reads_archive_and_actions() -> None:
    res_payload, chunk_payload = b"RESDATA", b"CHUNK"
    root = {
        "magic": "FBMODV3", "gameProfile": "DragonAgeInquisition", "gameVersion": 0,
        "title": "Old", "author": "A", "category": "DAI Mods", "version": "v1", "description": "d",
        "screenshots": [],
        "resources": [
            {"name": "da3/mesh", "type": "res", "sha1": Sha1(hashlib.sha1(res_payload).digest()),
             "compressedSize": len(res_payload), "uncompressedSize": 99, "archiveIndex": 1,
             "archiveOffset": Long(0), "shouldInline": True, "resType": -1, "resRid": Long(-2),
             "resMeta": b"\x01"},
            {"name": str(_GUID).upper(), "type": "chunk", "compressedSize": len(chunk_payload),
             "archiveIndex": 1, "archiveOffset": Long(len(res_payload)), "logicalSize": 50,
             "h32": 7, "firstMip": 2},
        ],
        "actions": [
            {"resourceId": 0, "type": "modify", "bundle": _BUNDLE.upper()},
            {"resourceId": 1, "type": "add", "bundle": "chunks"},
        ],
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "Old Mod.fbmod"
        path.write_bytes(write_db(root))
        (Path(tmp) / "Old Mod_01.archive").write_bytes(res_payload + chunk_payload)
        read = read_patch_mod(path)
        res, chunk = read.resources
        assert (read.format, read.format_version, read.title) == ("fbmod-legacy", 3, "Old")
        assert res.read_data() == res_payload and chunk.read_data() == chunk_payload
        assert res.inline and res.res_type == 0xFFFFFFFF and res.res_rid == 2 ** 64 - 2
        assert chunk.name == str(_GUID) and chunk.first_mip == 2
        assert [(a.bundle, a.action, a.kind) for a in read.bundle_actions] == [
            (fnv1(_BUNDLE), "modify", "res"), (fnv1("chunks"), "add", "chunk")]


def test_daimod_reads_manifest_payloads_and_bundle_entries() -> None:
    res_payload, chunk_payload = b"RESDATA", b"CHUNKDATA"
    manifest = f"""<daimod version="1" id="X" minPatchVersion="8" toolSet="131">
<details><name>Bumps</name><version>v0.2</version><author>Me</author><description>D</description></details>
<requirements/>
<resources>
<resource name="da3/mesh" type="res" action="modify" resType="1236358868" resRid="8554772854977652563" meta="A01D" originalSize="7932" size="7" sha1="{hashlib.sha1(res_payload).hexdigest().upper()}" resourceId="0" />
<resource name="{_GUID.bytes_le.hex().upper()}" type="chunk" action="remove" originalSha1="C96E5AAF8B3661D0005B55766413FF4658616ACF" />
<resource name="{_GUID.bytes_le.hex().upper()}" type="chunk" action="add" chunkH32="495059441" meta="00" rangeStart="0" rangeEnd="0" logicalOffset="0" logicalSize="176032" size="9" sha1="{hashlib.sha1(chunk_payload).hexdigest()}" resourceId="1" />
</resources>
<bundles><bundle name="{_BUNDLE}" action="modify"><entries><entry id="0"/><entry id="1"/><entry id="2"/></entries></bundle></bundles>
</daimod>"""
    blob = (b"DAIMODV2" + struct.pack("<i", 1) + _cstr("NewMod") + _cstr(manifest) + _cstr("")
            + struct.pack("<i", 2)
            + struct.pack("<i", len(res_payload)) + res_payload
            + struct.pack("<i", len(chunk_payload)) + chunk_payload)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "Bumps.daimod"
        path.write_bytes(blob)
        read = read_patch_mod(path)
        res, removed, added = read.resources
        assert (read.format, read.title, read.game_version, read.script) == ("daimod", "Bumps", 8, "")
        assert res.read_data() == res_payload and added.read_data() == chunk_payload
        assert (res.res_type, res.res_meta, res.original_size) == (1236358868, b"\xa0\x1d", 7932)
        assert removed.name == added.name == str(_GUID)
        assert removed.data is None and not removed.added
        assert added.added and (added.logical_size, added.h32) == (176032, 495059441)
        assert [(a.action, a.kind) for a in read.bundle_actions] == [
            ("modify", "res"), ("remove", "chunk"), ("add", "chunk")]
        assert {a.bundle for a in read.bundle_actions} == {fnv1(_BUNDLE)}

        path.write_bytes(blob[:-3])
        try:
            read_patch_mod(path)
            raise AssertionError("truncated daimod was accepted")
        except FormatError:
            pass


def test_configurable_daimod_exposes_its_script() -> None:
    blob = (b"DAIMODV2" + struct.pack("<i", 1) + _cstr("M")
            + _cstr("<daimod version='1'><details/><resources/><bundles/></daimod>")
            + _cstr("public class Script : ModScript {}") + struct.pack("<i", 0))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "cfg.daimod"
        path.write_bytes(blob)
        assert read_patch_mod(path).script.startswith("public class Script")


def test_members_list_only_replaced_resources() -> None:
    from Utils.frostbite.mods import patch_mod_members
    ebx, chunk = b"EBXDATA", b"CHUNKDATA!"
    mod = _fbmod(5, [
        (bytes([0]) + struct.pack("<i", -1) + _cstr("Icon") + struct.pack("<i", 0), None),
        (_base(1, 0, "DA3/Plots/Court", ebx, 5, flags=0x08, bundles=(5,)), ebx),
        (_base(2, -1, "", b"", 5)[:1] + struct.pack("<i", -1) + _cstr("da3/res/only_bundles")
         + struct.pack("<ii", 1, 9) + struct.pack("<IQi", 0x49B156D4, 2 ** 63 + 1, 2) + b"\xaa\xbb", None),
        (_base(3, 1, str(_GUID), chunk, 5, flags=0x03)
         + struct.pack("<IIIIii", 1, 2, 3, 4, -5, 6), chunk),
    ])
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "mod.fbmod"
        path.write_bytes(mod)
        # The icon and the entry that only joins bundles replace nothing.
        assert patch_mod_members(path) == [f"chunk/{_GUID}", "ebx/da3/plots/court"]
        path.write_bytes(b"not a mod")
        assert patch_mod_members(path) == []


def test_unknown_file_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "junk.fbmod"
        for content in (b"", b"PK\x03\x04 not a mod at all", write_db({"magic": "OTHER"})):
            path.write_bytes(content)
            try:
                read_patch_mod(path)
                raise AssertionError(f"{content[:8]!r} was accepted")
            except FormatError as exc:
                assert "junk.fbmod" in str(exc)


def _block(raw: bytes, compress: bool = True) -> bytes:
    if not compress:
        return struct.pack(">IHH", len(raw), 0x0070, 0) + raw
    packed = zlib.compress(raw)
    return struct.pack(">IHH", len(raw), 0x0270, len(packed)) + packed


def _superbundle(folder: Path, name: str, bundles: list[dict], *, cas: bool = True,
                 chunks: tuple = (), flags: dict | None = None) -> None:
    """Write <name>.toc/.sb under *folder*; *flags* maps bundle id -> index flags."""
    blob, entries = b"", []
    for bundle in bundles:
        encoded = write_db(bundle)
        entry = {"id": bundle["path"], "offset": Long(len(blob)), "size": len(encoded)}
        entry.update((flags or {}).get(bundle["path"], {}))
        entries.append(entry)
        blob += encoded
    toc = {"bundles": entries, "chunks": [{"id": guid} for guid in chunks]}
    if cas:
        toc["cas"] = True
    path = folder / (name + ".toc")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(write_toc(toc))
    path.with_suffix(".sb").write_bytes(blob)


def _bundle(path: str, ebx: tuple = (), res: tuple = (), chunks: tuple = ()) -> dict:
    sha1 = Sha1(bytes(20))
    return {
        "path": path,
        "ebx": [{"name": name, "sha1": sha1} for name in ebx],
        "res": [{"name": name, "sha1": sha1} for name in res],
        "chunks": [{"id": guid, "sha1": sha1} for guid in chunks],
    }


def _game(root: Path) -> None:
    """Base game, one DLC and a patch that replaces part of one superbundle."""
    base, dlc, patch = root / "Data", root / "Update/Story_DLC/Data", root / "Update/Patch/Data"
    _superbundle(base, "Win32/Globals", [
        _bundle("win32/shared", ebx=("da3/Plot",), res=("da3/mesh",)),
        _bundle("win32/old", ebx=("da3/gone",)),
    ])
    _superbundle(base, "Win32/untouched", [_bundle("win32/level", ebx=("da3/plot",))])
    _superbundle(dlc, "Win32/dlc/story", [_bundle("win32/dlc_bundle", chunks=(_GUID,))])
    _superbundle(base, "Win32/binary", [_bundle("win32/binary_bundle")], cas=False)
    # Patched index: one bundle kept from the base file, one replaced, one new.
    # The base file's second bundle sits at a different offset there.
    _superbundle(patch, "win32/globals", [
        _bundle("win32/new", ebx=("da3/added", "da3/plot")),
        _bundle("win32/old", ebx=("da3/renamed",)),
    ], chunks=(_GUID,))
    patched = read_toc(patch / "win32/globals.toc")
    base_entry = read_toc(base / "Win32/Globals.toc")["bundles"][0]
    patched["bundles"].append({**base_entry, "base": True})
    (patch / "win32/globals.toc").write_bytes(write_toc(patched))
    (patch / "layout.toc").write_bytes(write_toc({
        "superBundles": [
            {"name": "Win32/globals", "delta": True},
            {"name": "Win32/untouched", "same": True},
            {"name": "Win32/dlc/story", "same": True},
            {"name": "Win32/binary", "same": True},
            {"name": "Win32/loc/de", "delta": True},
        ],
        "head": 598987, "base": 318476,
    }))
    # A language pack that is not installed: patch index only, no base file.
    _superbundle(patch, "Win32/loc/de", [_bundle("win32/de_text", ebx=("da3/de",))],
                 flags={"win32/de_text": {"base": True}})


def test_catalogue_reads_and_unpacks_payloads() -> None:
    first = _block(b"A" * 5000) + _block(b"tail", compress=False)
    second = _block(b"second")
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "cas_01.cas").write_bytes(b"pad" + first)
        (folder / "cas_02.cas").write_bytes(second)
        (folder / "cas.cat").write_bytes(
            b"NyanNyanNyanNyan"
            + hashlib.sha1(first).digest() + struct.pack("<III", 3, len(first), 1)
            + hashlib.sha1(second).digest() + struct.pack("<III", 0, len(second), 2))
        catalogue = Catalogue(folder)
        assert hashlib.sha1(first).digest() in catalogue and bytes(20) not in catalogue
        assert unpack_payload(catalogue.read(hashlib.sha1(first).digest())) == b"A" * 5000 + b"tail"
        assert unpack_payload(catalogue.read(hashlib.sha1(second).digest())) == b"second"
        (folder / "cas.cat").write_bytes(b"NyanNyanNyanNyan" + b"short")
        try:
            Catalogue(folder)
            raise AssertionError("a truncated catalogue was accepted")
        except FormatError:
            pass
    try:
        unpack_payload(struct.pack(">IHH", 4, 0x0F70, 4) + b"abcd")
        raise AssertionError("an unknown compression type was accepted")
    except FormatError as exc:
        assert "0x0f70" in str(exc)


def test_toc_header_forms() -> None:
    value = {"cas": True, "bundles": []}
    plain = write_toc(value)
    assert len(plain) - len(write_db(value)) == 0x22C
    key = bytes((i * 7 + 3) % 256 for i in range(260))
    body = bytes(byte ^ key[i % 257] for i, byte in enumerate(write_db(value)))
    header = bytearray(0x22C)
    header[:4] = b"\x00\xd1\xce\x01"
    header[0x128:0x128 + 260] = bytes(byte ^ 123 for byte in key)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "x.toc"
        for content in (plain, bytes(header) + body, write_db(value)):
            path.write_bytes(content)
            assert read_toc(path) == value


def test_game_layout_resolves_base_patch_and_dlc_files() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _game(root)
        (root / "Update/Patch_Merged/Data").mkdir(parents=True)
        game = GameData(root, ignore_update_folders=("patch_merged",))
        assert game.head == 598987
        assert [folder.parent.name for folder in game.dlc_dirs] == ["Story_DLC"]
        found = {sb.name: sb for sb in game.superbundles()}
        # The uninstalled language still has its patch index.
        assert set(found) == {"win32/globals", "win32/untouched", "win32/dlc/story",
                              "win32/binary", "win32/loc/de"}
        patched = found["win32/globals"]
        assert patched.patched and patched.base_sb.name == "Globals.sb"
        assert not found["win32/untouched"].patched
        assert "Story_DLC" in found["win32/dlc/story"].base_sb.parts
        names = {entry["id"]: [e["name"] for e in bundle["ebx"]]
                 for entry, bundle in game.bundles(patched)}
        # "old" comes from the patch file, "shared" from the base file.
        assert names == {"win32/new": ["da3/added", "da3/plot"], "win32/old": ["da3/renamed"],
                         "win32/shared": ["da3/Plot"]}
        assert list(game.bundles(found["win32/binary"])) == []
        assert list(game.bundles(found["win32/loc/de"])) == []


def test_index_lookups_and_cache_reuse() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "game"
        _game(root)
        cache = Path(tmp) / "cache" / "index.sqlite"
        game = GameData(root)
        index = GameIndex.open(game, cache)
        try:
            assert index.bundles_of("ebx", "DA3/Plot") == ["win32/new", "win32/shared", "win32/level"]
            assert index.bundles_of("ebx", "da3/gone") == []
            assert index.bundles_of("res", "da3/mesh") == ["win32/shared"]
            assert index.bundles_of("chunk", str(_GUID)) == ["win32/dlc_bundle"]
            assert index.superbundles_listing_chunk(str(_GUID)) == ["win32/globals"]
            assert index.superbundles_of_bundle("win32/level") == ["win32/untouched"]
            assert index.superbundles_of_bundle("win32/binary_bundle") == ["win32/binary"]
            assert index.binary_superbundles() == ["win32/binary"]
            assert index.counts() == {"ebx": 3, "res": 1, "chunk": 1,
                                      "bundles": 6, "superbundles": 5}
        finally:
            index.close()

        calls: list[int] = []
        GameIndex.open(game, cache, lambda done, total: calls.append(done)).close()
        assert calls == [], "an unchanged game was indexed again"

        before = fingerprint(game)
        _superbundle(root / "Data", "Win32/untouched",
                     [_bundle("win32/level", ebx=("da3/plot", "da3/extra"))])
        game = GameData(root)
        assert fingerprint(game) != before
        index = GameIndex.open(game, cache, lambda done, total: calls.append(done))
        try:
            assert calls == [1, 2, 3, 4, 5]
            assert index.bundles_of("ebx", "da3/extra") == ["win32/level"]
        finally:
            index.close()

        cache.write_bytes(b"not a database")
        # The test game's binary bundle is not a real one. The count is kept
        # with the cached index.
        for _ in range(2):
            index = GameIndex.open(game, cache)
            assert index.unreadable_bundles() == 1
            index.close()
        assert not cache.with_name("index.sqlite.tmp").exists()


def _merge_game(root: Path, chunks: tuple = (), chunk_meta: tuple = (),
                inline_res: bytes | None = None) -> None:
    """The synthetic game plus what a merge needs: catalogue, manifest, sizes."""
    _game(root)
    patch = root / "Update/Patch"
    old = _block(b"old plot data")
    (patch / "Data/cas_01.cas").write_bytes(old)
    (patch / "Data/cas.cat").write_bytes(
        b"NyanNyanNyanNyan" + hashlib.sha1(old).digest() + struct.pack("<III", 0, len(old), 1))
    (patch / "Data/initfs_Win32").write_bytes(b"initfs")
    (patch / "package.mft").write_bytes(b"Name patch\r\nAuthoritative\r\nVersion 12\r\n")
    # Give the bundles realistic entries: sizes, a delta-patched ebx, a chunk.
    base = root / "Data"
    _superbundle(base, "Win32/Globals", [
        {"path": "win32/shared", "totalSize": Long(150), "dbx": [],
         "ebx": [{"name": "da3/Plot", "sha1": Sha1(hashlib.sha1(old).digest()),
                  "size": Long(100), "originalSize": Long(400), "casPatchType": 2,
                  "baseSha1": Sha1(bytes(20)), "deltaSha1": Sha1(bytes(20))}],
         "res": [{"name": "da3/mesh", "sha1": Sha1(bytes(20)), "size": Long(50),
                  "originalSize": Long(90), "resType": 7, "resRid": Long(1), "resMeta": b"\0",
                  **({"idata": inline_res} if inline_res is not None else {})}],
         "chunks": list(chunks), "chunkMeta": list(chunk_meta)},
        _bundle("win32/old", ebx=("da3/gone",)),
    ])
    patched = read_toc(root / "Update/Patch/Data/win32/globals.toc")
    patched["bundles"][-1] = {**read_toc(base / "Win32/Globals.toc")["bundles"][0], "base": True}
    (root / "Update/Patch/Data/win32/globals.toc").write_bytes(write_toc(patched))


def _write_fbmod(path: Path, resources: list[tuple[bytes, bytes | None]]) -> Path:
    path.write_bytes(_fbmod(5, resources))
    return path


def test_merge_replaces_resources_in_every_bundle_holding_them() -> None:
    plot, mesh, chunk = _block(b"new plot"), _block(b"new mesh"), _block(b"chunk bytes")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "game"
        _merge_game(root)
        first = _write_fbmod(Path(tmp) / "first.fbmod", [
            (_base(1, 0, "da3/plot", b"loses", 5), b"loses"),
            (_base(2, 1, "da3/mesh", mesh, 5) + struct.pack("<IQi", 7, 2 ** 64 - 3, 2) + b"\x09\x08", mesh),
        ])
        second = _write_fbmod(Path(tmp) / "second.fbmod", [
            (_base(1, 0, "da3/Plot", plot, 5), plot),
            (_base(3, 1, str(_GUID), chunk, 5, flags=0x08, bundles=(fnv1("win32/level"),))
             + struct.pack("<IIIIii", 0, 0, 0, 11, 77, -1), chunk),
            (_base(1, 2, "da3/handled", b"h", 5)[:-4 - 5 - 4] + struct.pack("<i", 99) + _cstr("user")
             + struct.pack("<i", 0), b"h"),
        ])
        game = GameData(root, ignore_update_folders=("Patch_Merged",))
        index = GameIndex.open(game, Path(tmp) / "index.sqlite")
        output = root / "Update/Patch_Merged"
        try:
            report = build_patch(game, index, [read_patch_mod(first), read_patch_mod(second)], output)
        finally:
            index.close()

        assert (report.version, report.bundles, report.resources) == (13, 4, 3), report
        assert report.superbundles == ["win32/dlc/story", "win32/globals", "win32/untouched"]
        assert any("da3/handled" in warning and "handler" in warning for warning in report.warnings)
        assert (output / "package.mft").read_bytes() == b"Name patch\r\nAuthoritative\r\nVersion 13\r\n"
        assert not output.with_name("Patch_Merged.tmp").exists()
        # Untouched files are shared with the official patch, not copied.
        assert (output / "Data/initfs_Win32").stat().st_ino == (
            root / "Update/Patch/Data/initfs_Win32").stat().st_ino
        assert (output / "Data/cas_01.cas").stat().st_nlink == 2
        assert (root / "Update/Patch/package.mft").read_bytes().endswith(b"Version 12\r\n")

        merged = GameData(root, patch_folder="Patch_Merged")
        layout = {entry["name"]: entry for entry in merged.layout["superBundles"]}
        # A superbundle the official patch left alone now has a patched index.
        assert layout["Win32/untouched"] == {"name": "Win32/untouched", "delta": True}
        assert layout["Win32/binary"] == {"name": "Win32/binary", "same": True}
        found = {sb.name: sb for sb in merged.superbundles()}
        # The chunk already lived in a DLC bundle, which is replaced there too;
        # the new index sits in the patch under the DLC file's own path.
        assert found["win32/dlc/story"].patched
        assert (output / "Data/Win32/dlc/story.toc").is_file()
        bundles = {entry["id"]: (entry, bundle)
                   for name in ("win32/globals", "win32/untouched", "win32/dlc/story")
                   for entry, bundle in merged.bundles(found[name])}

        entry, shared = bundles["win32/shared"]
        assert entry.get("delta") and "base" not in entry
        ebx = shared["ebx"][0]
        # The later mod wins, and the entry is no longer a delta against the base.
        assert ebx == {"name": "da3/Plot", "sha1": Sha1(hashlib.sha1(plot).digest()),
                       "size": Long(len(plot)), "originalSize": Long(1000), "casPatchType": 1}
        res = shared["res"][0]
        assert (res["sha1"], res["resRid"], res["resMeta"], res["resType"]) == (
            Sha1(hashlib.sha1(mesh).digest()), Long(-3), b"\x09\x08", 7)
        assert shared["totalSize"] == Long(len(plot) + len(mesh)) and "dbx" not in shared

        # The same ebx in two more bundles, one of them only in the base game.
        assert bundles["win32/new"][1]["ebx"][1]["sha1"] == ebx["sha1"]
        entry, level = bundles["win32/level"]
        assert entry.get("delta") and level["ebx"][0]["sha1"] == ebx["sha1"]
        assert level["chunks"] == [{"id": _GUID, "sha1": Sha1(hashlib.sha1(chunk).digest()),
                                    "size": len(chunk), "logicalOffset": 0, "logicalSize": 11}]
        assert level["chunkMeta"] == [{"h32": 77, "meta": {}}]
        assert bundles["win32/dlc_bundle"][1]["chunks"][0]["sha1"] == level["chunks"][0]["sha1"]
        assert bundles["win32/dlc_bundle"][1]["chunks"][0]["casPatchType"] == 1
        # A bundle the mods did not touch keeps its bytes.
        assert bundles["win32/old"][1]["ebx"][0]["name"] == "da3/renamed"

        catalogue = Catalogue(merged.patch_dir)
        for payload in (plot, mesh, chunk):
            assert catalogue.read(hashlib.sha1(payload).digest()) == payload
        assert hashlib.sha1(b"loses").digest() not in catalogue
        archive = (output / "Data/cas_02.cas").read_bytes()
        assert archive[:4] == b"\xfa\xce\x0f\xf0" and len(archive) == 3 * 32 + len(plot + mesh + chunk)


def _text_table(texts: dict[int, str], declensions: tuple = ()) -> bytes:
    table = TextTable(unknown=(1, 2, 3), node_offset=40 + 8 * (2 + len(declensions)),
                      nodes=[], texts=dict(texts), blocks=[b"\x01" * 8, b""],
                      declensions=[dict(forms) for forms in declensions])
    return write_text_table(table)[0]


def _text_edits(index: int, name: str, rid: int, texts: dict[int, str],
                adjectives: dict[int, list[str]] | None = None) -> tuple[bytes, bytes]:
    """A text mod's record and payload, as Frosty's localization plugin writes them."""
    def text(value: str) -> bytes:
        raw = value.encode("utf-8")
        return bytes([len(raw)]) + raw

    payload = _cstr("BiowareLocalizationPlugin.LocalizedResources.ModifiedLocalizationResource, "
                    "BiowareLocalizationPlugin, Version=1.0.0.0, Culture=neutral")
    payload += struct.pack("<IQi", 2 if adjectives else 1, rid, len(texts))
    payload += b"".join(struct.pack("<I", number) + text(value) for number, value in texts.items())
    if adjectives:
        payload += struct.pack("<i", len(adjectives))
        for number, forms in adjectives.items():
            payload += struct.pack("<Ii", number, len(forms)) + b"".join(map(text, forms))
    record = (_base(2, index, name, payload, 5)[:-4 - 5 - 4] + struct.pack("<i", texttable.HANDLER)
              + _cstr("user") + struct.pack("<i", 0)
              + struct.pack("<IQi", texttable.RES_TYPE, rid, 0))
    return record, payload


def test_text_table_keeps_its_layout_and_takes_new_characters() -> None:
    plain, flagged = 0x10, 0x80000010
    data = _text_table({0x20: "Hello", plain: "Hello", flagged: "Maker", 0x05: ""},
                       declensions=({0x2000002A: "red", 0x40000029: "old"},))
    table = read_text_table(data)
    assert table.texts == {0x05: "", plain: "Hello", flagged: "Maker", 0x20: "Hello"}
    # Ids are ordered by their low 29 bits, a flagged one after its twin.
    assert list(table.texts) == [0x05, plain, flagged, 0x20]
    assert list(table.declensions[0]) == [0x40000029, 0x2000002A]
    assert table.blocks == [b"\x01" * 8, b""] and table.unknown == (1, 2, 3)
    # The header gives the longest text in UTF-8 bytes.
    assert struct.unpack_from("<I", data, 20)[0] == 5
    # Equal texts are stored once.
    assert table.order.count("Hello") == 1
    assert write_text_table(table) == (data, data[8:12] + bytes(12))

    # A changed line keeps the tree while it needs no new character ...
    table.texts[plain] = "Hole"
    kept, meta = write_text_table(table)
    assert read_text_table(kept).nodes == table.nodes
    assert meta == kept[8:12] + bytes(12) and len(kept) % 4 == 0
    # ... and gets a new one otherwise, also past the Basic Multilingual Plane.
    table.texts[0x21] = "Żółć \U0001F600"
    grown_data = write_text_table(table)[0]
    assert struct.unpack_from("<I", grown_data, 20)[0] == len("Żółć \U0001F600".encode("utf-8"))
    grown = read_text_table(grown_data)
    assert grown.nodes != table.nodes
    assert grown.texts == {**table.texts} and grown.declensions == table.declensions
    assert grown.texts[plain] == "Hole" and grown.texts[0x20] == "Hello"

    empty = _text_table({})
    assert len(empty) == 64 and read_text_table(empty).texts == {}
    try:
        read_text_table(b"\0" * 64)
    except FormatError as exc:
        assert "not a text table" in str(exc)
    else:
        raise AssertionError("a table without the magic was accepted")


def test_merge_applies_the_lines_of_every_text_mod() -> None:
    old = _text_table({1: "Start", 2: "Options", 3: "Quit"},
                      declensions=({0x20000007: "sharp"}, {0x20000007: "sharper"}))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "game"
        _merge_game(root, inline_res=_block(old))
        first = _write_fbmod(Path(tmp) / "first.fbmod", [
            _text_edits(0, "da3/mesh", 1, {1: "Begin", 2: "Settings"}),
            _text_edits(1, "da3/nothere", 1, {1: "lost"}),
        ])
        second = _write_fbmod(Path(tmp) / "second.fbmod", [
            _text_edits(0, "da3/Mesh", 9, {2: "Préférences", 4: "New line"},
                        {0x20000007: ["keen", "keener", "keenest"]}),
        ])
        game = GameData(root, ignore_update_folders=("Patch_Merged",))
        index = GameIndex.open(game, Path(tmp) / "index.sqlite")
        output = root / "Update/Patch_Merged"
        try:
            report = build_patch(game, index, [read_patch_mod(first), read_patch_mod(second)], output)
        finally:
            index.close()

        assert report.resources == 1, report
        assert any("da3/nothere" in warning and "no such text table" in warning
                   for warning in report.warnings), report.warnings
        assert any("another version" in warning for warning in report.warnings)
        assert any("3 forms" in warning for warning in report.warnings)
        assert not any("handler" in warning for warning in report.warnings)
        # Each changed line is a conflict entry of its own, not the whole table.
        assert patch_mod_members(first) == [
            "text/da3/mesh/00000001", "text/da3/mesh/00000002", "text/da3/nothere/00000001"]
        assert patch_mod_members(second) == [
            "text/da3/mesh/00000002", "text/da3/mesh/00000004",
            "text/da3/mesh/adjective/20000007"]

        merged = GameData(root, patch_folder="Patch_Merged")
        found = {sb.name: sb for sb in merged.superbundles()}
        shared = {entry["id"]: bundle for entry, bundle in merged.bundles(found["win32/globals"])}
        res = shared["win32/shared"]["res"][0]
        stored = res["idata"]
        table = read_text_table(binary_bundle.unpack_blocks(stored))
        # Both mods' lines are in; the later mod wins the line both change.
        assert table.texts == {1: "Begin", 2: "Préférences", 3: "Quit", 4: "New line"}
        assert table.declensions == [{0x20000007: "keen"}, {0x20000007: "keener"}]
        assert res["sha1"] == Sha1(hashlib.sha1(stored).digest())
        assert res["resType"] == 7 and res["resRid"] == Long(1)
        raw = binary_bundle.unpack_blocks(stored)
        assert res["originalSize"] == Long(len(raw)) and res["resMeta"] == raw[8:12] + bytes(12)
        assert Catalogue(merged.patch_dir).read(hashlib.sha1(stored).digest()) == stored


def test_merge_daimod_adds_chunks_and_keeps_removed_ones() -> None:
    mesh, added = _block(b"daimod mesh"), _block(b"streamed")
    other = uuid.UUID("11111111-2222-3333-4444-555555555555")
    manifest = f"""<daimod version="1"><details><name>M</name></details><resources>
<resource name="da3/mesh" type="res" action="modify" resType="7" resRid="5" meta="0A" originalSize="64" sha1="{hashlib.sha1(mesh).hexdigest()}" resourceId="0" />
<resource name="{_GUID.bytes_le.hex()}" type="chunk" action="remove" />
<resource name="{other.bytes_le.hex()}" type="chunk" action="add" chunkH32="9" meta="00" rangeStart="0" rangeEnd="0" logicalOffset="0" logicalSize="8" sha1="{hashlib.sha1(added).hexdigest()}" resourceId="1" />
</resources><bundles><bundle name="win32/shared" action="modify"><entries><entry id="0"/><entry id="1"/><entry id="2"/></entries></bundle>
<bundle name="win32/nowhere" action="modify"><entries><entry id="0"/></entries></bundle></bundles></daimod>"""
    blob = (b"DAIMODV2" + struct.pack("<i", 1) + _cstr("M") + _cstr(manifest) + _cstr("")
            + struct.pack("<i", 2) + struct.pack("<i", len(mesh)) + mesh
            + struct.pack("<i", len(added)) + added)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "game"
        _merge_game(root)
        path = Path(tmp) / "mod.daimod"
        path.write_bytes(blob)
        game = GameData(root, ignore_update_folders=("Patch_Merged",))
        index = GameIndex.open(game, Path(tmp) / "index.sqlite")
        output = root / "Update/Patch_Merged"
        try:
            report = build_patch(game, index, [read_patch_mod(path)], output, version=20)
            assert report.version == 20 and report.superbundles == ["win32/globals"]
            assert any("does not have" in warning for warning in report.warnings)
            merged = GameData(root, patch_folder="Patch_Merged")
            globals_sb = next(sb for sb in merged.superbundles() if sb.name == "win32/globals")
            shared = next(b for e, b in merged.bundles(globals_sb) if e["id"] == "win32/shared")
            assert shared["res"][0]["sha1"] == Sha1(hashlib.sha1(mesh).digest())
            assert [chunk["id"] for chunk in shared["chunks"]] == [other]
            assert shared["chunkMeta"] == [{"h32": 9, "meta": {}}]

            # Merging nothing still yields a loadable layer, and replaces the old one.
            report = build_patch(game, index, [], output)
            assert report.bundles == 0 and report.superbundles == []
            assert not (output / "Data/cas_02.cas").exists()
            assert (output / "Data/cas.cat").read_bytes() == (
                root / "Update/Patch/Data/cas.cat").read_bytes()
            for forbidden in (root / "Update/Patch", root / "Update/Story_DLC"):
                try:
                    build_patch(game, index, [], forbidden)
                    raise AssertionError(f"{forbidden.name} was accepted as output")
                except ValueError:
                    pass
        finally:
            index.close()


def test_merge_gives_a_replaced_base_chunk_a_new_id() -> None:
    h32 = fnv1("da3/mesh")
    header = _block(b"mesh " + _MESH_GUID.bytes_le + b" end")
    chunk = _block(b"vertices")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "game"
        _merge_game(root, chunks=({"id": _MESH_GUID, "sha1": Sha1(bytes(20)), "size": 5,
                                   "logicalOffset": 0, "logicalSize": 5},),
                    chunk_meta=({"h32": h32, "meta": {}},))
        # The base game lists the chunk itself, outside any bundle.
        _superbundle(root / "Data", "Win32/chunks0", [], chunks=(_MESH_GUID,))
        layout = read_toc(root / "Update/Patch/Data/layout.toc")
        layout["superBundles"].append({"name": "Win32/chunks0", "same": True})
        (root / "Update/Patch/Data/layout.toc").write_bytes(write_toc(layout))
        mod = _write_fbmod(Path(tmp) / "mod.fbmod", [
            (_base(2, 0, "da3/mesh", header, 5) + struct.pack("<IQi", 7, 1, 1) + b"\x00", header),
            (_base(3, 1, str(_MESH_GUID), chunk, 5)
             + struct.pack("<IIIIii", 0, 0, 0, 8, h32, -1), chunk),
        ])
        game = GameData(root, ignore_update_folders=("Patch_Merged",))
        index = GameIndex.open(game, Path(tmp) / "index.sqlite")
        output = root / "Update/Patch_Merged"
        try:
            assert index.base_lists_chunk(str(_MESH_GUID))
            # The patch's own list is not the base game's.
            assert not index.base_lists_chunk(str(_GUID))
            report = build_patch(game, index, [read_patch_mod(mod)], output)
        finally:
            index.close()
        assert not report.warnings, report.warnings

        new_id = uuid.UUID(bytes=hashlib.sha1(
            _MESH_GUID.bytes + hashlib.sha1(chunk).digest()).digest()[:16])
        merged = GameData(root, patch_folder="Patch_Merged")
        found = {sb.name: sb for sb in merged.superbundles()}
        shared = {entry["id"]: bundle
                  for entry, bundle in merged.bundles(found["win32/globals"])}["win32/shared"]
        # The bundle holds the chunk under its new id, in its old place.
        assert shared["chunks"] == [{
            "id": new_id, "sha1": Sha1(hashlib.sha1(chunk).digest()), "size": len(chunk),
            "logicalOffset": 0, "logicalSize": 8, "casPatchType": 1}]
        assert shared["chunkMeta"] == [{"h32": h32, "meta": {}}]
        # The mesh names the new id and nothing else about it changed.
        catalogue = Catalogue(merged.patch_dir)
        stored = catalogue.read(bytes(shared["res"][0]["sha1"]))
        assert unpack_payload(stored) == b"mesh " + new_id.bytes_le + b" end"
        assert shared["res"][0]["size"] == Long(len(stored))
        # The patch lists the new chunk and leaves the base game's entry alone.
        assert found["win32/chunks0"].patched
        assert read_toc(output / "Data/Win32/chunks0.toc")["chunks"] == [
            {"id": new_id, "sha1": Sha1(hashlib.sha1(chunk).digest())}]
        assert catalogue.read(hashlib.sha1(chunk).digest()) == chunk


def test_merge_gives_a_replaced_sound_chunk_a_new_id() -> None:
    other = uuid.UUID(int=77)
    plot = _block(b"wave " + _MESH_GUID.bytes_le + other.bytes_le + _MESH_GUID.bytes_le)
    sounds = {_MESH_GUID: _block(b"music"), other: _block(b"more music")}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "game"
        _merge_game(root)
        _superbundle(root / "Data", "Win32/chunks0", [], chunks=tuple(sounds))
        layout = read_toc(root / "Update/Patch/Data/layout.toc")
        layout["superBundles"].append({"name": "Win32/chunks0", "same": True})
        (root / "Update/Patch/Data/layout.toc").write_bytes(write_toc(layout))
        # A sound's chunk has no h32; only the ebx names it.
        mod = _write_fbmod(Path(tmp) / "mod.fbmod", [(_base(1, 0, "da3/plot", plot, 5), plot)] + [
            (_base(3, number, str(guid), data, 5, flags=0x02, bundles=(fnv1("chunks"),))
             + struct.pack("<IIIIii", 0, 0, 0, 8, 0, -1), data)
            for number, (guid, data) in enumerate(sounds.items(), 1)])
        game = GameData(root, ignore_update_folders=("Patch_Merged",))
        index = GameIndex.open(game, Path(tmp) / "index.sqlite")
        output = root / "Update/Patch_Merged"
        try:
            report = build_patch(game, index, [read_patch_mod(mod)], output)
        finally:
            index.close()
        assert not report.warnings, report.warnings

        first, second = (
            uuid.UUID(bytes=hashlib.sha1(guid.bytes + hashlib.sha1(data).digest()).digest()[:16])
            for guid, data in sounds.items())
        merged = GameData(root, patch_folder="Patch_Merged")
        catalogue = Catalogue(merged.patch_dir)
        found = {sb.name: sb for sb in merged.superbundles()}
        shared = {entry["id"]: bundle
                  for entry, bundle in merged.bundles(found["win32/globals"])}["win32/shared"]
        stored = catalogue.read(bytes(shared["ebx"][0]["sha1"]))
        assert unpack_payload(stored) == (
            b"wave " + first.bytes_le + second.bytes_le + first.bytes_le)
        listed = read_toc(output / "Data/Win32/chunks0.toc")["chunks"]
        assert {chunk["id"]: chunk["sha1"] for chunk in listed} == {
            new: hashlib.sha1(data).digest()
            for new, data in zip((first, second), sounds.values())}


def test_damaged_payloads_are_noticed() -> None:
    good = _block(b"a payload long enough to be damaged in the middle" * 4)
    broken = good[:20] + b"\xff" * 8 + good[28:]
    text = b"lines of a text mod, not stored as blocks"

    def mod_with(tmp: str, record: bytes, payload: bytes):
        return read_patch_mod(_write_fbmod(Path(tmp) / "mod.fbmod", [(record, payload)]))

    with tempfile.TemporaryDirectory() as tmp:
        check_payloads(mod_with(tmp, _base(1, 0, "da3/a", good, 5), good))
        # Recorded under some other hash, but the data is whole.
        check_payloads(mod_with(tmp, _base(1, 0, "da3/a", b"other", 5), good))
        handled = bytearray(_base(2, 0, "da3/a", b"other", 5) + struct.pack("<IQi", 7, 1, 0))
        at = 1 + 4 + len(_cstr("da3/a")) + 20 + 9
        handled[at:at + 4] = struct.pack("<i", 1234)
        check_payloads(mod_with(tmp, bytes(handled), text))
        try:
            check_payloads(mod_with(tmp, _base(1, 0, "da3/a", good, 5), broken))
        except FormatError as exc:
            assert "da3/a" in str(exc)
        else:
            raise AssertionError("a damaged payload was accepted")
    for unpack in (unpack_payload, binary_bundle.unpack_blocks):
        try:
            unpack(broken)
        except FormatError:
            continue
        raise AssertionError(f"{unpack.__name__} accepted damaged data")


def _texture_daimod(path: Path, new_chunk: uuid.UUID, label: bytes,
                    range_end: int | None = None) -> Path:
    """A daimod that swaps the chunk of the texture ``da3/mesh`` for a new one."""
    header, streamed = _block(b"header " + label), _block(b"mips " + label)
    h32 = fnv1("da3/mesh")
    manifest = f"""<daimod version="1"><details><name>T</name></details><resources>
<resource name="da3/mesh" type="res" action="modify" resType="7" resRid="5" meta="0A" originalSize="64" sha1="{hashlib.sha1(header).hexdigest()}" resourceId="0" />
<resource name="{_GUID.bytes_le.hex()}" type="chunk" action="remove" />
<resource name="{new_chunk.bytes_le.hex()}" type="chunk" action="add" chunkH32="{h32}" meta="0866697273744D6970000200000000" rangeStart="0" rangeEnd="{len(streamed) if range_end is None else range_end}" logicalOffset="0" logicalSize="8" sha1="{hashlib.sha1(streamed).hexdigest()}" resourceId="1" />
</resources><bundles><bundle name="win32/shared" action="modify"><entries><entry id="0"/><entry id="1"/><entry id="2"/></entries></bundle></bundles></daimod>"""
    path.write_bytes(
        b"DAIMODV2" + struct.pack("<i", 1) + _cstr("T") + _cstr(manifest) + _cstr("")
        + struct.pack("<i", 2) + struct.pack("<i", len(header)) + header
        + struct.pack("<i", len(streamed)) + streamed)
    return path


def test_merge_daimod_swaps_a_texture_chunk_and_drops_losing_variants() -> None:
    h32 = fnv1("da3/mesh")
    bystander = uuid.UUID("99999999-2222-3333-4444-555555555555")
    first, second = (uuid.UUID(int=number) for number in (1, 2))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "game"
        _merge_game(
            root,
            chunks=({"id": bystander, "sha1": Sha1(bytes(20)), "size": 4,
                     "logicalOffset": 0, "logicalSize": 4},
                    {"id": _GUID, "sha1": Sha1(bytes(20)), "size": 10, "rangeStart": 0,
                     "rangeEnd": 10, "logicalOffset": 0, "logicalSize": 8}),
            chunk_meta=({"h32": 77, "meta": {}}, {"h32": h32, "meta": {"firstMip": 1}}),
            inline_res=b"old header kept in the bundle")
        low = _texture_daimod(Path(tmp) / "low.daimod", first, b"low")
        high = _texture_daimod(Path(tmp) / "high.daimod", second, b"high")
        assert next(r for r in read_patch_mod(low).resources
                    if r.kind == "chunk" and r.data is not None).first_mip == 2
        game = GameData(root, ignore_update_folders=("Patch_Merged",))
        index = GameIndex.open(game, Path(tmp) / "index.sqlite")
        try:
            def shared_after(*paths: Path) -> dict:
                build_patch(game, index, [read_patch_mod(path) for path in paths],
                            root / "Update/Patch_Merged")
                merged = GameData(root, patch_folder="Patch_Merged")
                globals_sb = next(sb for sb in merged.superbundles() if sb.name == "win32/globals")
                return next(b for e, b in merged.bundles(globals_sb) if e["id"] == "win32/shared")

            # The replaced chunk and its metadata go; an unrelated chunk stays.
            shared = shared_after(low)
            assert [chunk["id"] for chunk in shared["chunks"]] == [bystander, first]
            assert shared["chunkMeta"] == [
                {"h32": 77, "meta": {}}, {"h32": h32, "meta": {"firstMip": 2}}]
            # A header the bundle carries inline is replaced there too.
            assert shared["res"][0]["idata"] == _block(b"header low")
            assert hashlib.sha1(shared["res"][0]["idata"]).digest() == shared["res"][0]["sha1"]

            # Two variants of one texture: only the winner's chunk is added.
            shared = shared_after(low, high)
            assert [chunk["id"] for chunk in shared["chunks"]] == [bystander, second]
            assert [meta["h32"] for meta in shared["chunkMeta"]] == [77, h32]

            # A mod that leaves the range empty gets the whole payload as one.
            empty = _texture_daimod(Path(tmp) / "empty.daimod", first, b"low", range_end=0)
            chunk = shared_after(empty)["chunks"][1]
            assert (chunk["rangeStart"], chunk["rangeEnd"]) == (0, chunk["size"])
            assert chunk["size"] == len(_block(b"mips low"))
        finally:
            index.close()


# ---------------------------------------------------------------------------
# Binary superbundles
# ---------------------------------------------------------------------------

def _member(kind: str, name: str, raw: bytes, **fields) -> Member:
    if kind == "chunk":
        fields.setdefault("logical_size", len(raw))
    return Member(kind, name, hashlib.sha1(raw).digest(), len(raw),
                  source=("packed", _block(raw)), **fields)


def _plain(bundle: Bundle) -> bytes:
    """A bundle as the base game stores it: header, then every payload."""
    return binary_bundle._build_header(bundle) + b"".join(
        binary_bundle.member_blocks(member, None) for member in bundle.members)


def _level_bundle() -> Bundle:
    return Bundle(
        members=[
            _member("ebx", "da3/plot", b"old plot " * 30),
            _member("ebx", "da3/other", b"other"),
            _member("res", "da3/mesh", b"mesh data", res_type=7, res_meta=b"\x01" * 16, res_rid=9),
            _member("chunk", str(_GUID), b"chunk data"),
            _member("chunk", str(_MESH_GUID), b"mesh chunk"),
        ],
        # Not in the chunks' order: an entry goes with its h32.
        chunk_meta=[{"h32": 5, "meta": {}}, {"h32": 77, "meta": {"firstMip": 1}}])


def _facts(bundle: Bundle, base: bytes | None) -> list:
    return [(m.kind, m.name, m.sha1, m.res_type, m.res_meta, m.res_rid, m.logical_offset,
             m.logical_size, binary_bundle.member_data(m, base)) for m in bundle.members]


def test_binary_bundle_reads_back_what_it_writes() -> None:
    made = _level_bundle()
    base = _plain(made)
    read = read_bundle(base)
    assert _facts(read, base) == _facts(made, None) and read.chunk_meta == made.chunk_meta
    assert [m.source for m in read.members] == [("base", n, 1) for n in range(5)]
    # A chunk's GUID is stored in the order it is written out as text.
    assert _GUID.bytes != _GUID.bytes_le and _GUID.bytes in base and _GUID.bytes_le not in base
    assert [m.key for m in read_bundle(base, payloads=False).members] == [m.key for m in made.members]
    # The header is rebuilt byte for byte, ending on a 16-byte boundary.
    head = binary_bundle._build_header(read)
    assert base.startswith(head) and len(head) % 16 == 0

    # Replace one member, drop another, add a third: only those are spelled out.
    read.members[0].source = ("raw", b"new plot")
    read.members[0].size = 8
    del read.members[1]
    read.members.insert(1, Member("ebx", "da3/added", bytes(20), 3, source=("raw", b"add")))
    delta = write_delta(read, base)
    assert delta[:8] == struct.pack(">II", 1, 0) and len(delta) < len(base)
    again = read_bundle(base, delta)
    assert _facts(again, base) == _facts(read, base) and again.chunk_meta == made.chunk_meta
    assert [m.source[0] for m in again.members] == ["packed", "packed", "base", "base", "base"]
    # A bundle the base game does not have is a delta against nothing.
    wanted = _facts(read, base)
    for member in again.members:
        member.source = ("raw", binary_bundle.member_data(member, base))
    assert _facts(read_bundle(None, write_delta(again, None)), None) == wanted

    for junk in (b"", b"\0" * 40, base[:30], struct.pack(">I", 28) + b"\xff" * 28):
        try:
            read_bundle(junk)
            raise AssertionError("junk was read as a bundle")
        except (FormatError, struct.error):
            pass


def test_binary_delta_instructions_of_the_official_patch() -> None:
    """Forms the patch uses and the writer never does: partial header copies,
    blocks merged with the base copy, LZ4 blocks, implied trailing blocks."""
    made = Bundle(members=[_member("ebx", "da3/a", b"0123456789" * 3),
                           _member("ebx", "da3/b", b"abcdefghij"),
                           _member("ebx", "da3/c", b"tail")])
    base = _plain(made)
    want = Bundle(members=[_member("ebx", "da3/a", b"0123XY89" + b"0123456789" * 2),
                           _member("ebx", "da3/b", b"abZZZhij"),
                           _member("ebx", "da3/c", b"tail")])
    head = binary_bundle._build_header(want)
    old_head = binary_bundle._build_header(made)
    assert len(head) == len(old_head)
    # Header: keep the first 32 bytes after the length, replace the rest.
    keep = 32
    instructions = (struct.pack(">I", keep) + struct.pack(">I", (0x40 << 24) | (len(head) - 4 - keep))
                    + struct.pack(">I", (0x80 << 24) | (len(head) - 4 - keep)) + head[4 + keep:])
    # "XY" as an LZ4 block: one sequence of two literals.
    lz4 = struct.pack(">IBBH", 2, 0x09, 0x70, 3) + b"\x20XY"
    body = (struct.pack(">I", (1 << 28) | 1) + struct.pack(">HH", 4, 4) + lz4
            + struct.pack(">I", (2 << 28) | 7) + struct.pack(">H", 8 - 1)
            + struct.pack(">HBB", 2, 5, 3) + b"ZZZ")
    delta = (struct.pack(">IIII", 1, 0, 4 + len(instructions), len(body)) + head[:4]
             + instructions + body)
    read = read_bundle(base, delta)
    assert _facts(read, base) == _facts(want, None)
    assert read.members[2].source == ("base", 2, 1)
    # A long match that overlaps its own output.
    assert binary_bundle._unlz4(b"\x1fa\x01\x00\x05", 24) == b"a" * 25


def _binary_game(root: Path) -> tuple[bytes, bytes]:
    """The merge game plus a DLC level stored the binary way, half patched."""
    _merge_game(root)
    dlc, patch = root / "Update/Story_DLC/Data", root / "Update/Patch/Data"
    level, extra = _plain(_level_bundle()), _plain(Bundle(members=[_member("ebx", "da3/plot", b"x")]))
    (dlc / "Win32/dlc/level.sb").write_bytes(level + extra)
    (dlc / "Win32/dlc/level.toc").write_bytes(write_toc({"bundles": [
        {"id": "Win32/dlc/Area", "offset": Long(0), "size": Long(len(level))},
        {"id": "win32/dlc/extra", "offset": Long(len(level)), "size": Long(len(extra))},
        {"id": "win32/dlc/patched", "offset": Long(0), "size": Long(len(level))},
    ], "chunks": [], "name": "Win32/dlc/level"}))
    # The patch replaces "patched" with a bundle of its own and keeps the rest.
    patched = write_delta(Bundle(members=[_member("ebx", "da3/unrelated", b"patched")]), level)
    (patch / "win32/dlc").mkdir(parents=True)
    (patch / "win32/dlc/level.sb").write_bytes(patched)
    (patch / "win32/dlc/level.toc").write_bytes(write_toc({"bundles": [
        {"id": "Win32/dlc/Area", "offset": Long(0), "size": len(level), "base": True},
        {"id": "win32/dlc/extra", "offset": Long(len(level)), "size": len(extra), "base": True},
        {"id": "win32/dlc/patched", "offset": Long(0), "size": len(patched), "delta": True},
    ], "chunks": []}))
    # Chunks listed by a binary superbundle sit in its file.
    (dlc / "Win32/dlc/chunks.sb").write_bytes(b"old chunk")
    (dlc / "Win32/dlc/chunks.toc").write_bytes(write_toc({"bundles": [], "chunks": [
        {"id": _GUID, "offset": Long(0), "size": 9}]}))
    layout = read_toc(patch / "layout.toc")
    layout["superBundles"] += [{"name": "Win32/dlc/level", "delta": True},
                               {"name": "Win32/dlc/chunks", "same": True}]
    (patch / "layout.toc").write_bytes(write_toc(layout))
    return level, patched


def test_merge_rewrites_binary_superbundles() -> None:
    plot, mesh, chunk = _block(b"new plot"), _block(b"new mesh"), _block(b"new chunk")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "game"
        level, patched = _binary_game(root)
        mod = _write_fbmod(Path(tmp) / "mod.fbmod", [
            (_base(1, 0, "da3/Plot", plot, 5), plot),
            (_base(2, 1, "da3/mesh", mesh, 5) + struct.pack("<IQi", 7, 2 ** 64 - 3, 2) + b"\x09\x08", mesh),
            (_base(3, 2, str(_GUID), chunk, 5) + struct.pack("<IIIIii", 0, 0, 0, 9, 77, 2), chunk),
        ])
        game = GameData(root, ignore_update_folders=("Patch_Merged",))
        index = GameIndex.open(game, Path(tmp) / "index.sqlite")
        output = root / "Update/Patch_Merged"
        try:
            assert "win32/dlc/area" in index.bundles_of("ebx", "da3/plot")
            assert index.bundles_of("ebx", "da3/unrelated") == ["win32/dlc/patched"]
            report = build_patch(game, index, [read_patch_mod(mod)], output)
        finally:
            index.close()
        # The mod brings no mesh or texture for the listed chunk, so it keeps its id.
        assert len(report.warnings) == 1 and "keep using the original" in report.warnings[0]
        assert {"win32/dlc/level", "win32/dlc/chunks"} <= set(report.superbundles)

        toc = read_toc(output / "Data/win32/dlc/level.toc")
        blob = (output / "Data/win32/dlc/level.sb").read_bytes()
        area, extra, kept = toc["bundles"]
        assert set(toc) == {"bundles", "chunks"}
        assert (area["id"], area.get("delta"), "base" in area) == ("Win32/dlc/Area", True, False)
        assert (extra["delta"], kept["delta"]) == (True, True)
        # The patch's own delta is carried over as it is.
        assert blob[kept["offset"]:kept["offset"] + kept["size"]] == patched

        merged = read_bundle(level, blob[area["offset"]:area["offset"] + area["size"]])
        by_key = {member.key: member for member in merged.members}
        new_plot = by_key[("ebx", "da3/plot")]
        assert binary_bundle.member_data(new_plot, level) == b"new plot"
        assert (new_plot.sha1, new_plot.size) == (hashlib.sha1(plot).digest(), 8)
        new_mesh = by_key[("res", "da3/mesh")]
        assert (new_mesh.res_type, new_mesh.res_rid, new_mesh.res_meta) == (
            7, 2 ** 64 - 3, b"\x09\x08" + bytes(14))
        new_chunk = by_key[("chunk", str(_GUID))]
        assert binary_bundle.member_data(new_chunk, level) == b"new chunk"
        assert (new_chunk.logical_offset, new_chunk.logical_size) == (0, 9)
        # The texture's own entry gets the new first mip, wherever it sits.
        assert merged.chunk_meta == [{"h32": 5, "meta": {}}, {"h32": 77, "meta": {"firstMip": 2}}]
        # What the mod left alone still comes from the base file.
        assert by_key[("ebx", "da3/other")].source == ("base", 1, 1)

        # The replaced chunk is listed with its place in the patch's own file.
        chunks = read_toc(output / "Data/Win32/dlc/chunks.toc")
        assert chunks == {"bundles": [], "chunks": [
            {"id": _GUID, "offset": Long(0), "size": len(chunk)}]}
        assert (output / "Data/Win32/dlc/chunks.sb").read_bytes() == chunk
        layout = {entry["name"]: entry for entry in
                  read_toc(output / "Data/layout.toc")["superBundles"]}
        assert layout["Win32/dlc/chunks"] == {"name": "Win32/dlc/chunks", "delta": True}


def main() -> None:
    for check in (
        test_fnv1_matches_known_bundle_hash,
        test_db_round_trip_keeps_field_types,
        test_member_names_match_the_whole_bundle,
        test_binary_fbmod_current_version,
        test_binary_fbmod_payloads_are_read_by_reference,
        test_binary_fbmod_rejects_newer_version_and_bad_payload,
        test_legacy_fbmod_reads_archive_and_actions,
        test_daimod_reads_manifest_payloads_and_bundle_entries,
        test_configurable_daimod_exposes_its_script,
        test_members_list_only_replaced_resources,
        test_unknown_file_is_rejected,
        test_catalogue_reads_and_unpacks_payloads,
        test_toc_header_forms,
        test_game_layout_resolves_base_patch_and_dlc_files,
        test_index_lookups_and_cache_reuse,
        test_merge_replaces_resources_in_every_bundle_holding_them,
        test_text_table_keeps_its_layout_and_takes_new_characters,
        test_merge_applies_the_lines_of_every_text_mod,
        test_merge_daimod_adds_chunks_and_keeps_removed_ones,
        test_merge_daimod_swaps_a_texture_chunk_and_drops_losing_variants,
        test_merge_gives_a_replaced_base_chunk_a_new_id,
        test_merge_gives_a_replaced_sound_chunk_a_new_id,
        test_damaged_payloads_are_noticed,
        test_binary_bundle_reads_back_what_it_writes,
        test_binary_delta_instructions_of_the_official_patch,
        test_merge_rewrites_binary_superbundles,
    ):
        try:
            check()
            print(f"ok    {check.__name__}")
        except Exception as exc:
            print(f"FAIL  {check.__name__}: {type(exc).__name__}: {exc}")
            raise
    print("ok  frostbite object format, patch mod readers, game layout, index and merge")


if __name__ == "__main__":
    main()
