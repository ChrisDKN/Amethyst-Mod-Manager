"""Focused checks for the Frostbite patch mod readers.

Run directly from the source tree::

    python3 src/Utils/frostbite/_selftest.py

Builds each mod layout (.daimod, binary .fbmod, legacy .fbmod) in a temp
folder and reads it back, and round-trips the tagged object format.
"""

from __future__ import annotations

import hashlib
import struct
import sys
import tempfile
import uuid
from pathlib import Path

_SRC_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from Utils.frostbite.binary import FormatError, Reader, fnv1  # noqa: E402
from Utils.frostbite.db import Double, Long, Sha1, read_db, write_db  # noqa: E402
from Utils.frostbite.mods import read_patch_mod  # noqa: E402

_GUID = uuid.UUID("223ddc49-6335-49db-92b8-f29cf82ed74d")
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


def main() -> None:
    for check in (
        test_fnv1_matches_known_bundle_hash,
        test_db_round_trip_keeps_field_types,
        test_binary_fbmod_current_version,
        test_binary_fbmod_payloads_are_read_by_reference,
        test_binary_fbmod_rejects_newer_version_and_bad_payload,
        test_legacy_fbmod_reads_archive_and_actions,
        test_daimod_reads_manifest_payloads_and_bundle_entries,
        test_configurable_daimod_exposes_its_script,
        test_unknown_file_is_rejected,
    ):
        try:
            check()
            print(f"ok    {check.__name__}")
        except Exception as exc:
            print(f"FAIL  {check.__name__}: {type(exc).__name__}: {exc}")
            raise
    print("ok  frostbite object format and patch mod readers")


if __name__ == "__main__":
    main()
