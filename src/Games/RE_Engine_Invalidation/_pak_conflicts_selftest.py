"""End-to-end archive (PAK) conflict detection test for RE Engine games.

Also covers the DD2 handler's PAK file-name hooks.

Run from the source tree with::

    cd src && python3 -m Games.RE_Engine_Invalidation._pak_conflicts_selftest -v

Safety: never touches the real game library or ~/.config/AmethystModManager.
A temporary directory is created BEFORE any project import and exported as
XDG_CONFIG_HOME so handler construction cannot reach real config paths.
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

# Handlers create their config dirs on import and construction; keep them out
# of ~/.config. This MUST run before any project import.
_CONFIG = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _CONFIG.name

_SRC_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from Games.RE_Engine_Invalidation._pak_test_support import DD2TestHandler  # noqa: E402
from Games.RE_Engine_Invalidation.dragons_dogma_2 import DragonsDogma2  # noqa: E402
from Utils.re_engine import pak_names  # noqa: E402
from Utils.re_engine.pak import hash_filepath  # noqa: E402

x = hash_filepath("natives/stm/x.tex")
y = hash_filepath("natives/stm/y.tex")
z = hash_filepath("natives/stm/z.tex")
m = hash_filepath("__MANIFEST/MANIFEST.TXT")


def write_pak(path, pairs):
    """Write a minimal v4 RE PAK whose entry table holds *pairs*."""
    header = struct.pack("<IBBHII", 0x414B504B, 4, 0, 0, len(pairs), 0)
    entries = b""
    for hl, hu in pairs:
        entries += struct.pack("<IIqqqqQ", hl, hu, 0, 0, 0, 0, 0)
    Path(path).write_bytes(header + entries)


class PakConflictsSelfTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        self.game = DD2TestHandler(self.root)
        assert str(self.game.get_game_path()).startswith(self._tmp.name), \
            "test game path escaped the temp dir"

        game = self.root / "game"
        game.mkdir(parents=True)
        (game / "re_chunk_000.pak").write_bytes(b"")

        profiles = self.root / "profiles" / "default"
        profiles.mkdir(parents=True)
        # A is listed first = highest priority.
        (profiles / "modlist.txt").write_text("+A\n+B\n+C\n")

        stage_mods = self.root / "stage" / "mods"
        (stage_mods / "A").mkdir(parents=True)
        write_pak(stage_mods / "A" / "a.pak", [x, y])
        (stage_mods / "B" / "pak_mods").mkdir(parents=True)
        write_pak(stage_mods / "B" / "pak_mods" / "b.pak", [x, m])
        # A bundle option: its PAK must be ignored by archive scanning.
        (stage_mods / "B" / ".mm_bundle" / "Opt").mkdir(parents=True)
        write_pak(stage_mods / "B" / ".mm_bundle" / "Opt" / "o.pak", [z])
        (stage_mods / "C").mkdir(parents=True)
        write_pak(stage_mods / "C" / "c.pak", [z, m])

    def test_pak_conflicts(self):
        from Utils.filegraph.service import FileGraphService
        profile = self.root / "profiles" / "default"
        library = FileGraphService.open_library(self.game, profile)
        library.ensure_ready(profile)
        session = library.open_profile(profile)
        session.reconcile()
        state = session.snapshot().conflict_state()
        s = state.summaries   # keys are mod names

        self.assertIn("A", s)
        self.assertGreaterEqual(s["A"].archive_wins, 1)
        self.assertEqual(s["A"].archive_losses, 0)
        self.assertGreaterEqual(s["B"].archive_losses, 1)
        self.assertEqual(s["B"].archive_wins, 0)
        self.assertTrue(
            "C" not in s
            or (s["C"].archive_wins == 0 and s["C"].archive_losses == 0),
            f"mod C must have no archive conflicts, got {s.get('C')}")

    def test_names_refresh_after_list_install(self):
        """Installing the path list, then restarting the app on the SAME
        catalog, must rebuild the stored PAK candidates: the hash member of
        mod A resolves to its readable pak:<real path> name."""
        from Utils.filegraph.service import FileGraphService

        lp = pak_names.list_path(self.game.game_id)
        if lp.exists():
            lp.unlink()
        self.addCleanup(lambda: lp.unlink(missing_ok=True))
        pak_names._cache.clear()

        profile = self.root / "profiles" / "default"
        library = FileGraphService.open_library(self.game, profile)
        library.ensure_ready(profile)
        session = library.open_profile(profile)
        session.reconcile()
        dests = [bytes(f.destination_key).decode("utf-8", "surrogateescape")
                 for f in session.snapshot().archive_files("A")]
        self.assertFalse(
            any(d.endswith("pak:natives/stm/x.tex") for d in dests),
            dests)

        # Install the list, then "restart": a NEW handler object on the SAME
        # catalog.  The rules payload changes, so the stored candidates are
        # rebuilt and the x hash resolves to its real name.
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text("natives/stm/x.tex\n")
        pak_names._cache.clear()

        game2 = DD2TestHandler(self.root)
        library2 = FileGraphService.open_library(game2, profile)
        library2.ensure_ready(profile)
        session2 = library2.open_profile(profile)
        session2.reconcile()
        dests2 = [bytes(f.destination_key).decode("utf-8", "surrogateescape")
                  for f in session2.snapshot().archive_files("A")]
        self.assertTrue(
            any(d.endswith("pak:natives/stm/x.tex") for d in dests2),
            dests2)

    def test_flags(self):
        self.assertEqual(self.game.archive_extensions, frozenset({".pak"}))
        self.assertIs(self.game.archive_plugin_ordering, False)
        self.assertIs(self.game.archive_name_ordering, False)


class PakNamesHandlerTests(unittest.TestCase):
    """The DD2 handler's PAK name hooks (list URL, variants, revision)."""

    def test_dd2_declares_variants(self):
        self.assertEqual(
            DragonsDogma2.pak_name_suffix_variants[".tex.251211553"],
            (".tex.760230703",),
        )

    def test_member_revision_changes(self):
        # XDG_CONFIG_HOME points at this module's temp dir, so the list
        # path stays out of the real config.
        with tempfile.TemporaryDirectory() as tmp:
            g = DD2TestHandler(Path(tmp))
            p = pak_names.list_path(g.game_id)
            if p.exists():
                p.unlink()
            self.addCleanup(lambda: p.unlink(missing_ok=True))
            r1 = g.archive_member_revision()
            self.assertIn("names=none", r1)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("natives/stm/x.tex\n")
            r2 = g.archive_member_revision()
            self.assertNotEqual(r1, r2)
            self.assertNotIn("names=none", r2)

    def test_member_path_stats_list_once(self):
        # archive_member_path runs once per PAK member: N calls must not
        # stat the name list N times.
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            g = DD2TestHandler(Path(tmp))
            p = pak_names.list_path(g.game_id)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("natives/stm/x.tex\n")
            self.addCleanup(lambda: p.unlink(missing_ok=True))
            member = "pak:%08x%08x" % hash_filepath("natives/stm/x.tex")
            real_stat = os.stat
            list_stats = []

            def counting_stat(path, *args, **kwargs):
                if os.fspath(path) == str(p):
                    list_stats.append(path)
                return real_stat(path, *args, **kwargs)

            with mock.patch("os.stat", counting_stat):
                results = [g.archive_member_path("a.pak", member)
                           for _ in range(1000)]
            self.assertEqual(set(results), {"pak:natives/stm/x.tex"})
            self.assertLessEqual(len(list_stats), 1)

    def test_dd2_list_url(self):
        self.assertTrue(
            DragonsDogma2.pak_names_list_url.endswith("/DD2_STM_Release.list")
        )


if __name__ == "__main__":
    unittest.main()