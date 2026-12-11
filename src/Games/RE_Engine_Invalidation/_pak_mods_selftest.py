"""Unit tests for RE Engine PAK mod planning, placement and staging.

Covers the pure functions in Utils.re_engine.pak_mods.

Run from the source tree with::

    cd src && python3 -m Games.RE_Engine_Invalidation._pak_mods_selftest -v

Safety: every test works in temporary directories.  A temporary directory is
created BEFORE any project import and exported as XDG_CONFIG_HOME so nothing
can reach the real config.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

# This MUST run before any project import.
_CONFIG = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _CONFIG.name

_SRC_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from Utils.deployment.shared import LinkMode  # noqa: E402
from Utils.re_engine import pak_mods  # noqa: E402
from Utils.re_engine.pak import find_pak_files  # noqa: E402


def _entry(mod, legacy_rel, destination=None, target="game"):
    """Fake filegraph entry shaped like what collect_sources consumes."""
    name = Path(legacy_rel).name
    return types.SimpleNamespace(
        legacy_rel=legacy_rel,
        destination=legacy_rel if destination is None else destination,
        target=target,
        source_path=Path("/s/" + name),
        mod_name=mod,
    )


class PlanningTests(unittest.TestCase):

    def test_classify(self):
        self.assertEqual(pak_mods.classify("Foo.pak"), "patch")
        self.assertEqual(pak_mods.classify("pak_mods/Foo.pak"), "pak_mods")
        self.assertEqual(pak_mods.classify("PAK_MODS/foo.PAK"), "pak_mods")
        self.assertIsNone(pak_mods.classify("re_chunk_000.pak"))
        self.assertIsNone(pak_mods.classify("natives/stm/x.pak"))
        self.assertIsNone(pak_mods.classify("a/b/c.pak"))
        self.assertIsNone(pak_mods.classify("readme.txt"))

    def test_collect_sources_order(self):
        entries = [
            _entry("A", "a.pak"),
            _entry("B", "pak_mods/b.pak"),
            _entry("C", "c.pak"),
            _entry("[Overwrite]", "o.pak"),
            _entry("Z", "z.pak"),
        ]
        sources = pak_mods.collect_sources(entries, ["A", "B", "C"])
        self.assertEqual([s.mod for s in sources],
                         ["Z", "C", "B", "A", "[Overwrite]"])

        # An entry with target="prefix" is ignored.
        entries.append(_entry("P", "p.pak", target="prefix"))
        # An entry whose legacy_rel.lower() is in skip_lower is ignored.
        entries.append(_entry("S", "Skip.pak"))
        sources = pak_mods.collect_sources(entries, ["A", "B", "C"],
                                           skip_lower={"skip.pak"})
        self.assertEqual([s.mod for s in sources],
                         ["Z", "C", "B", "A", "[Overwrite]"])

    def test_plan_layout_with_placeholders(self):
        entries = [
            _entry("A", "a.pak"),
            _entry("B", "pak_mods/b.pak"),
            _entry("C", "c.pak"),
            _entry("[Overwrite]", "o.pak"),
            _entry("Z", "z.pak"),
        ]
        sources = pak_mods.collect_sources(entries, ["A", "B", "C"])
        placements = pak_mods.plan_layout(sources, 15, 5)

        self.assertEqual(len(placements), 10)

        # First five placements are reserve placeholders after vanilla_max.
        expected = [f"re_chunk_000.pak.patch_{n:03d}.pak"
                    for n in range(16, 21)]
        self.assertEqual([p.dest_rel for p in placements[:5]], expected)
        for p in placements[:5]:
            self.assertTrue(p.placeholder)
            self.assertIsNone(p.source)

        # Patch sources follow in order: Z, C, A, [Overwrite].
        self.assertEqual([p.mod for p in placements[5:9]],
                         ["Z", "C", "A", "[Overwrite]"])
        self.assertEqual([p.dest_rel for p in placements[5:9]],
                         [f"re_chunk_000.pak.patch_{n:03d}.pak"
                          for n in range(21, 25)])

        # The pak_mods source lands under pak_mods/ with an x0000- prefix.
        last = placements[9]
        self.assertEqual(last.dest_rel, "pak_mods/x0000-b.pak")
        self.assertEqual(last.mod, "B")
        self.assertEqual(last.method, pak_mods.METHOD_PAK_MODS)
        self.assertFalse(last.placeholder)
        self.assertEqual(last.source, Path("/s/b.pak"))

    def test_plan_layout_pak_mods_only_and_prefix_strip(self):
        only = [pak_mods.PakSource("B", "pak_mods/b.pak",
                                   Path("/s/b.pak"), pak_mods.METHOD_PAK_MODS)]
        placements = pak_mods.plan_layout(only, 15, 5)
        # No patch sources -> no placeholders at all.
        self.assertEqual([p.dest_rel for p in placements],
                         ["pak_mods/x0000-b.pak"])
        self.assertFalse(any(p.placeholder for p in placements))

        # An existing xNNNN- prefix on the file name is stripped and the
        # placement gets a fresh x0000- prefix instead.
        old = [pak_mods.PakSource("O", "pak_mods/x0007-old.pak",
                                  Path("/s/x0007-old.pak"),
                                  pak_mods.METHOD_PAK_MODS)]
        placements = pak_mods.plan_layout(old, 15, 5)
        self.assertEqual([p.dest_rel for p in placements],
                         ["pak_mods/x0000-old.pak"])

    def test_vanilla_patch_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("re_chunk_000.pak.patch_001.pak",
                         "re_chunk_000.pak.patch_002.pak",
                         "re_chunk_000.pak.patch_003.pak",
                         "other.txt"):
                (root / name).write_bytes(b"")
            self.assertEqual(
                pak_mods.vanilla_patch_numbers(
                    root, {"re_chunk_000.pak.patch_003.pak"}),
                [1, 2])
            self.assertEqual(pak_mods.vanilla_patch_numbers(root),
                             [1, 2, 3])

    def test_patch_name(self):
        self.assertEqual(pak_mods.patch_name(7),
                         "re_chunk_000.pak.patch_007.pak")


class PlacementTests(unittest.TestCase):
    """End-to-end tests for place/remove_owned against a real game folder."""

    def _make_game(self):
        """Fresh temp dir with game/ and staging/; one empty vanilla patch."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        game = root / "game"
        staging = root / "staging"
        game.mkdir()
        staging.mkdir()
        (game / "re_chunk_000.pak.patch_001.pak").write_bytes(b"")
        return game, staging

    def _deploy_single_mod(self, game, staging):
        """Setup shared by tests A/B/C: one patch mod placed after vanilla."""
        (staging / "m.pak").write_bytes(b"MOD")
        placements = pak_mods.plan_layout(
            [pak_mods.PakSource("M", "m.pak", staging / "m.pak", "patch")],
            1, 2)
        pak_mods.place(game, placements, LinkMode.HARDLINK)

    def test_place_creates_files_and_manifest(self):
        game, staging = self._make_game()
        self._deploy_single_mod(game, staging)

        patch_002 = game / "re_chunk_000.pak.patch_002.pak"
        patch_003 = game / "re_chunk_000.pak.patch_003.pak"
        patch_004 = game / "re_chunk_000.pak.patch_004.pak"
        self.assertTrue(patch_002.exists())
        self.assertTrue(patch_003.exists())
        self.assertEqual(patch_002.read_bytes(), pak_mods.EMPTY_PAK)
        self.assertEqual(patch_003.read_bytes(), pak_mods.EMPTY_PAK)
        self.assertTrue(patch_004.exists())
        self.assertEqual(os.stat(patch_004).st_ino,
                         os.stat(staging / "m.pak").st_ino)
        self.assertTrue((game / pak_mods.MANIFEST_NAME).exists())
        self.assertEqual(len(pak_mods.read_manifest(game)[0]), 3)

    def test_remove_owned_restores_folder(self):
        game, staging = self._make_game()
        self._deploy_single_mod(game, staging)

        self.assertEqual(pak_mods.remove_owned(game), (3, 0))
        self.assertEqual(sorted(os.listdir(game)),
                         ["re_chunk_000.pak.patch_001.pak"])
        self.assertEqual((staging / "m.pak").read_bytes(), b"MOD")

    def test_replaced_file_survives(self):
        game, staging = self._make_game()
        self._deploy_single_mod(game, staging)

        patch_004 = game / "re_chunk_000.pak.patch_004.pak"
        patch_004.unlink()
        patch_004.write_bytes(b"VANILLA")

        self.assertEqual(pak_mods.remove_owned(game), (2, 1))
        self.assertTrue(patch_004.exists())
        self.assertEqual(patch_004.read_bytes(), b"VANILLA")

    def test_read_manifest_non_object(self):
        game, _staging = self._make_game()
        for text in ("[1, 2]", "3", "null", '"x"',
                     '{"files": 5, "dirs": "pak_mods"}'):
            (game / pak_mods.MANIFEST_NAME).write_text(text)
            self.assertEqual(pak_mods.read_manifest(game), ([], []), text)
            self.assertEqual(pak_mods.owned_names(game), set(), text)
            self.assertEqual(pak_mods.remove_owned(game), (0, 0), text)

    def test_read_manifest_unknown_version(self):
        game, staging = self._make_game()
        self._deploy_single_mod(game, staging)
        path = game / pak_mods.MANIFEST_NAME
        payload = json.loads(path.read_text())
        self.assertEqual(payload["version"], pak_mods.MANIFEST_VERSION)
        payload["version"] = pak_mods.MANIFEST_VERSION + 1
        path.write_text(json.dumps(payload))
        self.assertEqual(pak_mods.read_manifest(game), ([], []))
        self.assertEqual(pak_mods.owned_names(game), set())

    def test_kept_file_keeps_dir_record(self):
        game, staging = self._make_game()
        (staging / "b.pak").write_bytes(b"B")
        placements = pak_mods.plan_layout(
            [pak_mods.PakSource("B", "pak_mods/b.pak", staging / "b.pak",
                                "pak_mods")], 1, 2)
        pak_mods.place(game, placements, LinkMode.HARDLINK)
        placed = game / "pak_mods" / "x0000-b.pak"
        placed.unlink()
        placed.write_bytes(b"REPLACED")

        self.assertEqual(pak_mods.remove_owned(game), (0, 1))
        self.assertEqual(pak_mods.read_manifest(game)[1], ["pak_mods"])
        # Once the user removes the kept file, the next restore removes the
        # folder Amethyst created.
        placed.unlink()
        pak_mods.remove_owned(game)
        self.assertFalse((game / "pak_mods").exists())
        self.assertFalse((game / pak_mods.MANIFEST_NAME).exists())
        self.assertEqual(pak_mods.read_manifest(game)[0], [])
        self.assertFalse((game / ".mm_pak_mods.json").exists())

    def test_failure_rolls_back(self):
        game, staging = self._make_game()
        (staging / "a.pak").write_bytes(b"MOD")
        # The second source path does not exist.
        sources = [
            pak_mods.PakSource("A", "a.pak", staging / "a.pak", "patch"),
            pak_mods.PakSource("B", "b.pak", staging / "b.pak", "patch"),
        ]
        placements = pak_mods.plan_layout(sources, 1, 0)
        with self.assertRaises(RuntimeError):
            pak_mods.place(game, placements, LinkMode.HARDLINK)
        self.assertEqual(os.listdir(game),
                         ["re_chunk_000.pak.patch_001.pak"])

    def test_refuses_foreign_file(self):
        game, staging = self._make_game()
        foreign_dir = game / "pak_mods"
        foreign_dir.mkdir()
        foreign = foreign_dir / "x0000-b.pak"
        foreign.write_bytes(b"FOREIGN")
        (staging / "b.pak").write_bytes(b"MOD")

        placements = pak_mods.plan_layout(
            [pak_mods.PakSource("B", "pak_mods/b.pak", staging / "b.pak",
                                "pak_mods")], 1, 0)
        with self.assertRaises(RuntimeError):
            pak_mods.place(game, placements, LinkMode.HARDLINK)
        self.assertEqual(foreign.read_bytes(), b"FOREIGN")

    def test_created_dir_removed(self):
        game, staging = self._make_game()
        (staging / "b.pak").write_bytes(b"MOD")
        placements = pak_mods.plan_layout(
            [pak_mods.PakSource("B", "pak_mods/b.pak", staging / "b.pak",
                                "pak_mods")], 1, 0)
        pak_mods.place(game, placements, LinkMode.HARDLINK)

        self.assertEqual(pak_mods.remove_owned(game), (1, 0))
        self.assertFalse((game / "pak_mods").exists())

    def test_find_pak_files_exclude(self):
        game, _staging = self._make_game()
        (game / "re_chunk_000.pak").write_bytes(b"")
        (game / "re_chunk_000.pak.patch_002.pak").write_bytes(b"")

        found = find_pak_files(
            game, exclude_names={"re_chunk_000.pak.patch_002.pak"})
        self.assertEqual([p.name for p in found],
                         ["re_chunk_000.pak.patch_001.pak",
                          "re_chunk_000.pak"])


def listing(mod):
    """Sorted posix paths of all FILES under *mod*, relative to mod."""
    return sorted(p.relative_to(Path(mod)).as_posix()
                  for p in Path(mod).rglob("*") if p.is_file())


def _make_file(mod, rel):
    """Create an empty file *rel* under *mod*, parent dirs included."""
    path = Path(mod) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")


class StagingTests(unittest.TestCase):
    """Tests for the staging helpers: normalize_mod_paks, the method wizard
    (mod_paks/mod_pak_method/set_mod_pak_method) and fluffy_marker."""

    def test_normalize_moves_nested(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            for rel in ("Mod v1/foo.pak", "Mod v1/readme.txt",
                        "natives/stm/x.pak", "Opt/pak_mods/bar.pak"):
                _make_file(mod, rel)
            pak_mods.normalize_mod_paks(mod, "My Mod")
            self.assertEqual(listing(mod),
                             ["Mod v1/readme.txt", "foo.pak",
                              "natives/stm/x.pak", "pak_mods/bar.pak"])

    def test_normalize_renames_generic(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            _make_file(mod, "re_chunk_000.pak.patch_004.pak")
            _make_file(mod, "My_Mod.pak")
            pak_mods.normalize_mod_paks(mod, "My Mod")
            self.assertEqual(listing(mod), ["My_Mod-2.pak", "My_Mod.pak"])

    def test_normalize_skips_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            _make_file(mod, ".mm_bundle/OptA/foo.pak")
            _make_file(mod, "Sub/bar.pak")
            before = listing(mod)
            pak_mods.normalize_mod_paks(mod, "X")
            self.assertEqual(listing(mod), before)

    def test_normalize_empty_dir_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            _make_file(mod, "Wrapper/Inner/foo.pak")
            pak_mods.normalize_mod_paks(mod, "X")
            self.assertEqual(listing(mod), ["foo.pak"])
            self.assertFalse((mod / "Wrapper").exists())

    def test_misplaced_paks_detects_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            for rel in ("Wrap/pak_mods/a.pak", "Wrap/modinfo.ini",
                        "root.pak", "pak_mods/ok.pak", "natives/stm/x.pak",
                        "Other/b.PAK"):
                _make_file(mod, rel)
            self.assertEqual(
                [p.relative_to(mod).as_posix()
                 for p in pak_mods.misplaced_paks(mod)],
                ["Other/b.PAK", "Wrap/pak_mods/a.pak"])

    def test_misplaced_paks_bundle_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            _make_file(mod, ".mm_bundle/Opt/x.pak")
            _make_file(mod, "Wrap/y.pak")
            self.assertEqual(pak_mods.misplaced_paks(mod), [])

    def test_normalize_fixes_misplaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            _make_file(mod, "Wrap/pak_mods/a.pak")
            _make_file(mod, "Wrap/modinfo.ini")
            pak_mods.normalize_mod_paks(mod, "M")
            self.assertEqual(pak_mods.misplaced_paks(mod), [])
            self.assertTrue((mod / "pak_mods" / "a.pak").is_file())

    def test_method_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            self.assertIsNone(pak_mods.mod_pak_method(mod))
            _make_file(mod, "a.pak")
            self.assertEqual(pak_mods.mod_pak_method(mod), "patch")
            _make_file(mod, "pak_mods/b.pak")
            self.assertEqual(pak_mods.mod_pak_method(mod), "mixed")
            (mod / "a.pak").unlink()
            self.assertEqual(pak_mods.mod_pak_method(mod), "pak_mods")

    def test_set_method_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            _make_file(mod, "a.pak")
            _make_file(mod, "c.pak")
            self.assertEqual(pak_mods.set_mod_pak_method(mod, "pak_mods"), 2)
            self.assertEqual(listing(mod),
                             ["pak_mods/a.pak", "pak_mods/c.pak"])
            self.assertEqual(pak_mods.set_mod_pak_method(mod, "patch"), 2)
            self.assertEqual(listing(mod), ["a.pak", "c.pak"])
            self.assertFalse((mod / "pak_mods").exists())

    def test_set_method_rejects_bundle_and_bad_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            (mod / ".mm_bundle").mkdir()
            with self.assertRaises(ValueError):
                pak_mods.set_mod_pak_method(mod, "patch")
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            with self.assertRaises(ValueError):
                pak_mods.set_mod_pak_method(mod, "bogus")

    def test_fluffy_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self.assertIsNone(pak_mods.fluffy_marker(tmp))
            marker = tmp / "ModdedByFluffyModManager.txt"
            marker.write_bytes(b"")
            self.assertEqual(pak_mods.fluffy_marker(tmp), marker)


ZZ = "zz-DD2PakBridge-loose-textures.pak"


class FixedPakTests(unittest.TestCase):
    """DD2 Pak Bridge ships a plugin-managed PAK that keeps its exact name:
    deployed as-is (copied, never linked) under pak_mods/, and its load
    method cannot be switched."""

    def test_plan_layout_fixed_name(self):
        sources = [
            pak_mods.PakSource("PB", ZZ, Path("/s/zz"),
                               pak_mods.METHOD_PATCH),
            pak_mods.PakSource("M", "pak_mods/m.pak", Path("/s/m"),
                               pak_mods.METHOD_PAK_MODS),
        ]
        # The fixed source is out of the patch list and out of the pak_mods
        # loop: the only patch-method source is the fixed one, so no reserve
        # placeholders are written and no xNNNN index is consumed.
        self.assertEqual(
            pak_mods.plan_layout(sources, 15, 5),
            [pak_mods.Placement("pak_mods/x0000-m.pak", Path("/s/m"),
                                "pak_mods", "M"),
             pak_mods.Placement("pak_mods/" + ZZ, Path("/s/zz"),
                                "pak_mods", "PB", copy=True)])

    def test_plan_layout_fixed_duplicate_keeps_last(self):
        # Two sources with the same fixed name (case-insensitive): only the
        # last one in sources (highest priority) is kept.
        sources = [
            pak_mods.PakSource("PB", ZZ, Path("/s/zz-old"),
                               pak_mods.METHOD_PATCH),
            pak_mods.PakSource("PB2",
                               "ZZ-DD2PAKBRIDGE-LOOSE-TEXTURES.PAK",
                               Path("/s/zz-new"), pak_mods.METHOD_PAK_MODS),
        ]
        placements = pak_mods.plan_layout(sources, 15, 0)
        self.assertEqual(len(placements), 1)
        self.assertEqual(placements[0].dest_rel,
                         "pak_mods/ZZ-DD2PAKBRIDGE-LOOSE-TEXTURES.PAK")
        self.assertEqual(placements[0].source, Path("/s/zz-new"))
        self.assertEqual(placements[0].mod, "PB2")
        self.assertTrue(placements[0].copy)

    def test_place_copies_fixed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "zz"
            src.write_bytes(b"KPKA0000")
            game = root / "game"
            game.mkdir()
            pak_mods.place(
                game,
                [pak_mods.Placement("pak_mods/" + ZZ, src, "pak_mods", "PB",
                                    copy=True)],
                LinkMode.HARDLINK, record=True)
            dest = game / "pak_mods" / ZZ
            self.assertTrue(dest.exists())
            self.assertEqual(dest.read_bytes(), b"KPKA0000")
            self.assertNotEqual(os.stat(dest).st_ino, os.stat(src).st_ino)
            entry = pak_mods.read_manifest(game)[0][0]
            self.assertEqual(entry.link_mode, "COPY")

    def test_method_of_fixed_root_pak(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            (mod / ZZ).write_bytes(b"")
            self.assertEqual(pak_mods.mod_pak_method(mod), "pak_mods")
            self.assertEqual(pak_mods.set_mod_pak_method(mod, "patch"), 0)
            self.assertTrue((mod / ZZ).exists())

    def test_normalize_moves_fixed_to_pak_mods(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp)
            (mod / ZZ).write_bytes(b"")
            pak_mods.normalize_mod_paks(mod, "PB")
            self.assertTrue((mod / "pak_mods" / ZZ).exists())
            self.assertFalse((mod / ZZ).exists())


if __name__ == "__main__":
    unittest.main()
