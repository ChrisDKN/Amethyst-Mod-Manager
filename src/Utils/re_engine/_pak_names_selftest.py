"""Unit tests for RE Engine PAK hash reading and file-name lookup.

Covers Utils.re_engine.pak (entry-table hashes), RE PAK scanning in
Utils.filegraph.archives and the optional path list in Utils.re_engine.pak_names.

Run from the source tree with::

    cd src && python3 -m Utils.re_engine._pak_names_selftest -v

Safety: every test works in temporary directories.  A temporary directory is
created BEFORE any project import and exported as XDG_CONFIG_HOME so the name
list path cannot reach the real config.
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

# This MUST run before any project import.
_CONFIG = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _CONFIG.name

_SRC_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from Utils.filegraph.archives import scan_mod_archives  # noqa: E402
from Utils.re_engine import pak_names  # noqa: E402
from Utils.re_engine.pak import (  # noqa: E402
    hash_filepath, is_re_pak, read_re_pak_hashes)


def _write_pak(path, major, pairs, feature=0):
    """Write a minimal RE PAK (v2 or v4) whose entry table holds *pairs*."""
    header = struct.pack("<IBBHII", 0x414B504B, major, 0, feature, len(pairs), 0)
    entries = b""
    for hl, hu in pairs:
        if major == 4:
            entries += struct.pack("<IIqqqqQ", hl, hu, 0, 0, 0, 0, 0)
        else:
            entries += struct.pack("<qqII", 0, 0, hl, hu)
    Path(path).write_bytes(header + entries)


class PakIndexTests(unittest.TestCase):

    def test_v4_reads_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.pak"
            a = hash_filepath("natives/stm/a.tex")
            b = hash_filepath("natives/stm/b.mesh")
            _write_pak(p, 4, [a, (0, 0), b, a])
            self.assertEqual(
                read_re_pak_hashes(p),
                ["pak:%08x%08x" % a, "pak:%08x%08x" % b],
            )
            self.assertTrue(is_re_pak(p))

    def test_v2_reads_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.pak"
            a = hash_filepath("natives/stm/a.tex")
            b = hash_filepath("natives/stm/b.mesh")
            _write_pak(p, 2, [a, (0, 0), b, a])
            self.assertEqual(
                read_re_pak_hashes(p),
                ["pak:%08x%08x" % a, "pak:%08x%08x" % b],
            )
            self.assertTrue(is_re_pak(p))

    def test_encrypted_table_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.pak"
            a = hash_filepath("natives/stm/a.tex")
            _write_pak(p, 4, [a], feature=0x8)
            self.assertEqual(read_re_pak_hashes(p), [])

    def test_bad_magic(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.pak"
            p.write_bytes(b"PK\x03\x04" + b"\x00" * 60)
            self.assertEqual(read_re_pak_hashes(p), [])
            self.assertFalse(is_re_pak(p))

    def test_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.pak"
            a = hash_filepath("natives/stm/a.tex")
            header = struct.pack("<IBBHII", 0x414B504B, 4, 0, 0, 3, 0)
            entry = struct.pack("<IIqqqqQ", a[0], a[1], 0, 0, 0, 0, 0)
            p.write_bytes(header + entry)
            self.assertEqual(read_re_pak_hashes(p), ["pak:%08x%08x" % a])

    def test_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "does_not_exist.pak"
            self.assertEqual(read_re_pak_hashes(p), [])
            self.assertFalse(is_re_pak(p))


class ArchiveScanTests(unittest.TestCase):

    def _scan(self, tmp):
        mod_dir = str(Path(tmp) / "M")
        name, results, parsed = scan_mod_archives(
            "M", mod_dir, frozenset({".pak"}))
        return name, {key: paths for key, _modified, paths in results}, parsed

    def test_re_paks_root_and_pak_mods(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "M"
            root.mkdir()
            a = hash_filepath("natives/stm/a.tex")
            b = hash_filepath("natives/stm/b.tex")
            _write_pak(root / "root.pak", 4, [a])
            (root / "pak_mods").mkdir()
            _write_pak(root / "pak_mods" / "x.pak", 4, [b])
            name, got, parsed = self._scan(tmp)
            self.assertEqual(name, "M")
            self.assertEqual(
                got,
                {"root.pak": ["pak:%08x%08x" % a],
                 "pak_mods/x.pak": ["pak:%08x%08x" % b]})
            self.assertEqual(parsed, 2)

    def test_bundle_options_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "M"
            (root / ".mm_bundle" / "Opt1").mkdir(parents=True)
            a = hash_filepath("natives/stm/a.tex")
            b = hash_filepath("natives/stm/b.tex")
            _write_pak(root / "root.pak", 4, [a])
            _write_pak(
                root / ".mm_bundle" / "Opt1" / "other.pak", 4, [b])
            name, got, _parsed = self._scan(tmp)
            self.assertEqual(set(got), {"root.pak"})

    def test_kcd_zip_pak_still_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "M"
            root.mkdir()
            with zipfile.ZipFile(root / "data.pak", "w") as archive:
                archive.writestr("Data/A.xml", "x")
            name, got, parsed = self._scan(tmp)
            self.assertEqual(name, "M")
            self.assertEqual(got, {"data.pak": ["data/a.xml"]})

    def test_non_pak_file_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "M"
            root.mkdir()
            (root / "bad.pak").write_bytes(b"hello world, not a pak")
            name, results, parsed = scan_mod_archives(
                "M", str(root), frozenset({".pak"}))
            self.assertEqual(name, "M")


class PakNamesTests(unittest.TestCase):

    @staticmethod
    def _cache_path(path, variants=None):
        """Sidecar file pak_names.load_names writes for *path*/*variants*."""
        sig = pak_names.variants_signature(variants)
        return Path(str(path) + f".{sig}.hashes")

    def test_load_and_display(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.list"
            path.write_text(
                "# comment\n\nnatives/STM/a.tex.760230703\n"
                "\\natives\\STM\\b.mesh.1\nnatives/STM/a.tex.760230703\n",
                encoding="utf-8",
            )
            names = pak_names.load_names(path)
            ka = "pak:%08x%08x" % hash_filepath("natives/STM/a.tex.760230703")
            kb = "pak:%08x%08x" % hash_filepath("natives/STM/b.mesh.1")
            self.assertEqual(
                names,
                {ka: "natives/STM/a.tex.760230703", kb: "natives/STM/b.mesh.1"},
            )
            self.assertEqual(
                pak_names.display_member(ka, names),
                "pak:natives/STM/a.tex.760230703",
            )
            self.assertEqual(
                pak_names.display_member("pak:0000000000000000", names),
                "pak:0000000000000000",
            )

    def test_missing_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(pak_names.load_names(Path(tmp) / "nope.list"), {})

    def test_cache_reloads_on_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.list"
            path.write_text("natives/STM/a.tex.760230703\n", encoding="utf-8")
            first = pak_names.load_names(path)
            self.assertEqual(len(first), 1)
            path.write_text(
                "natives/STM/a.tex.760230703\nnatives/STM/b.mesh.1\n",
                encoding="utf-8",
            )
            os.utime(path, ns=(1, 2_000_000_000))
            second = pak_names.load_names(path)
            self.assertEqual(len(second), 2)

    def test_list_path_uses_config_dir(self):
        old = os.environ.get("XDG_CONFIG_HOME")
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["XDG_CONFIG_HOME"] = tmp
            try:
                self.assertEqual(
                    pak_names.list_path("dragons_dogma_2"),
                    Path(tmp) / "AmethystModManager" / "re_engine"
                    / "dragons_dogma_2.list",
                )
            finally:
                if old is None:
                    del os.environ["XDG_CONFIG_HOME"]
                else:
                    os.environ["XDG_CONFIG_HOME"] = old

    def test_disk_cache_written(self):
        pak_names._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.list"
            path.write_text("natives/STM/a.tex.1\n", encoding="utf-8")
            names = pak_names.load_names(path)
            self.assertEqual(len(names), 1)
            cache = self._cache_path(path)
            self.assertTrue(cache.exists())
            self.assertTrue(
                cache.read_text(encoding="utf-8").startswith("AMM-PAKNAMES 2 ")
            )

    def test_disk_cache_used(self):
        pak_names._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.list"
            path.write_text("natives/STM/a.tex.1\n", encoding="utf-8")
            names = pak_names.load_names(path)
            key = "pak:%08x%08x" % hash_filepath("natives/STM/a.tex.1")
            cache = self._cache_path(path)
            lines = cache.read_text(encoding="utf-8").splitlines()
            lines[1] = "%s\tCACHED" % key
            cache.write_text("\n".join(lines) + "\n", encoding="utf-8")
            pak_names._cache.clear()
            self.assertEqual(pak_names.load_names(path)[key], "CACHED")

    def test_disk_cache_invalidated(self):
        pak_names._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.list"
            path.write_text("natives/STM/a.tex.1\n", encoding="utf-8")
            names = pak_names.load_names(path)
            key = "pak:%08x%08x" % hash_filepath("natives/STM/a.tex.1")
            cache = self._cache_path(path)
            lines = cache.read_text(encoding="utf-8").splitlines()
            lines[1] = "%s\tCACHED" % key
            cache.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.utime(path, ns=(1, 3_000_000_000))
            pak_names._cache.clear()
            self.assertEqual(
                pak_names.load_names(path)[key], "natives/STM/a.tex.1"
            )

    def test_unwritable_cache_dir_still_returns(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        pak_names._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.list"
            path.write_text("natives/STM/a.tex.1\n", encoding="utf-8")
            os.chmod(tmp, 0o500)
            try:
                names = pak_names.load_names(path)
            finally:
                os.chmod(tmp, 0o700)
            self.assertEqual(len(names), 1)
            key = "pak:%08x%08x" % hash_filepath("natives/STM/a.tex.1")
            self.assertEqual(names[key], "natives/STM/a.tex.1")

    def test_variants_map_to_current(self):
        pak_names._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.list"
            path.write_text(
                "natives/STM/a.tex.251211553\nnatives/STM/b.mesh.1\n",
                encoding="utf-8",
            )
            v = {".tex.251211553": (".tex.760230703",)}
            names = pak_names.load_names(path, variants=v)
            K = lambda p: "pak:%08x%08x" % hash_filepath(p)
            self.assertEqual(
                names[K("natives/STM/a.tex.760230703")],
                "natives/STM/a.tex.251211553",
            )
            self.assertEqual(
                names[K("natives/STM/a.tex.251211553")],
                "natives/STM/a.tex.251211553",
            )
            self.assertNotIn(K("natives/STM/b.mesh.0"), names)
            self.assertEqual(len(names), 3)

    def test_listed_path_beats_variant(self):
        pak_names._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.list"
            path.write_text(
                "x/a.tex.251211553\nx/a.tex.760230703\n", encoding="utf-8"
            )
            v = {".tex.251211553": (".tex.760230703",)}
            names = pak_names.load_names(path, variants=v)
            K = lambda p: "pak:%08x%08x" % hash_filepath(p)
            self.assertEqual(names[K("x/a.tex.760230703")], "x/a.tex.760230703")

    def test_variant_cache_separate(self):
        pak_names._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.list"
            path.write_text(
                "natives/STM/a.tex.251211553\nnatives/STM/b.mesh.1\n",
                encoding="utf-8",
            )
            v = {".tex.251211553": (".tex.760230703",)}
            first = pak_names.load_names(path, variants=v)
            self.assertEqual(len(first), 3)
            second = pak_names.load_names(path)
            self.assertEqual(len(second), 2)
            hashes_files = sorted(p.name for p in Path(tmp).glob("*.hashes"))
            self.assertEqual(len(hashes_files), 2)
            self.assertNotEqual(hashes_files[0], hashes_files[1])

    def test_download_list_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src.list"
            src.write_text(
                "natives/STM/a.tex.1\nnatives/STM/b.mesh.2\n\n",
                encoding="utf-8",
            )
            dest = tmp / "sub" / "g.list"
            self.assertEqual(pak_names.download_list(src.as_uri(), dest), 2)
            self.assertEqual(
                dest.read_text(encoding="utf-8"),
                src.read_text(encoding="utf-8"),
            )
            self.assertFalse(Path(str(dest) + ".download").exists())

    def test_download_list_refreshes_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            dest = tmp / "g.list"
            dest.write_text("natives/STM/a.tex.1\n", encoding="utf-8")
            pak_names._cache.clear()
            self.assertEqual(len(pak_names.load_names(dest)), 1)
            src = tmp / "src.list"
            src.write_text(
                "natives/STM/a.tex.1\nnatives/STM/c.tex.1\n",
                encoding="utf-8",
            )
            self.assertEqual(pak_names.download_list(src.as_uri(), dest), 2)
            self.assertEqual(len(pak_names.load_names(dest)), 2)

    def test_download_list_rejects_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src.list"
            src.write_text("<html>404</html>\n", encoding="utf-8")
            dest = tmp / "g.list"
            dest.write_text("natives/STM/a.tex.1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                pak_names.download_list(src.as_uri(), dest)
            self.assertEqual(
                dest.read_text(encoding="utf-8"), "natives/STM/a.tex.1\n"
            )
            self.assertFalse(Path(str(dest) + ".download").exists())

    def test_download_list_missing_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            url = (tmp / "nope.list").as_uri()
            dest = tmp / "g.list"
            with self.assertRaises(OSError):
                pak_names.download_list(url, dest)
            self.assertFalse(dest.exists())
            self.assertFalse(Path(str(dest) + ".download").exists())

    def test_ignored_members(self):
        self.assertIn("pak:5e10341c2015b2a9", pak_names.IGNORED_MEMBERS)
        self.assertIn("pak:a3cfd8f2a62a579c", pak_names.IGNORED_MEMBERS)
        self.assertEqual(len(pak_names.IGNORED_MEMBERS), 2)


if __name__ == "__main__":
    unittest.main()
