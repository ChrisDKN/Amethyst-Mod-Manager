"""End-to-end deploy/restore test for Dragon's Dogma 2 pak mod placement.

Run from the source tree with::

    cd src && python3 -m Games.RE_Engine_Invalidation._pak_mods_deploy_selftest -v

Safety: never touches the real game library or ~/.config/AmethystModManager.
A temporary directory is created BEFORE any project import and exported as
XDG_CONFIG_HOME so handler construction cannot reach real config paths.
"""

from __future__ import annotations

import os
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
from Games.RE_Engine_Invalidation.street_fighter_6 import StreetFighter6  # noqa: E402
from Utils.deployment import LinkMode  # noqa: E402
from Utils.filegraph.deploy import begin, finish  # noqa: E402
from Utils.filegraph.models import DeployEntry, DeploymentPlan  # noqa: E402
from Utils.re_engine import pak_mods  # noqa: E402


class _ProfileSession:
    def __init__(self, plan: DeploymentPlan):
        self.plan = plan
        self.phases: list[str] = []
        self.commits: list[str] = []

    def ensure_reconciled(self, **_kwargs) -> None:
        return None

    def snapshot(self):
        import types
        return types.SimpleNamespace(generation=self.plan.generation)

    def incomplete_operations(self):
        return ()

    def begin_deployment(self, _generation: int, _mode: str):
        return "test-transaction", self.plan

    def update_deployment_phase(self, transaction_id: str, phase: str) -> None:
        assert transaction_id == "test-transaction"
        self.phases.append(phase)

    def commit_deployment(self, transaction_id: str) -> None:
        self.commits.append(transaction_id)


def _entry(source_root: Path, mod: str, rel: str, candidate_id: int) -> DeployEntry:
    encoded = os.fsencode(rel)
    return DeployEntry(
        candidate_id=candidate_id,
        mod_name=mod,
        mod_key=mod.lower(),
        provider_kind="mod",
        target="game",
        destination_key=encoded,
        destination_display=rel,
        source_rel=encoded,
        source_display=rel,
        source_fingerprint=b"fp",
        legacy_root=False,
        legacy_rel=rel,
        source_root=source_root,
    )


class PakModsDeploySelfTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        self.game = DD2TestHandler(self.root)
        assert str(self.game.get_game_path()).startswith(self._tmp.name), \
            "test game path escaped the temp dir"

        game = self.root / "game"
        game.mkdir(parents=True)
        for name in (
            "re_chunk_000.pak",
            "re_chunk_000.pak.patch_001.pak",
            "re_chunk_000.pak.patch_002.pak",
            "re_chunk_000.pak.patch_003.pak",
        ):
            (game / name).write_bytes(b"")

        profiles = self.root / "profiles" / "default"
        profiles.mkdir(parents=True)
        (profiles / "modlist.txt").write_text("+A\n+B\n+C\n+D\n")

        stage_mods = self.root / "stage" / "mods"
        (stage_mods / "A").mkdir(parents=True)
        (stage_mods / "A" / "a.pak").write_bytes(b"A")
        (stage_mods / "B" / "pak_mods").mkdir(parents=True)
        (stage_mods / "B" / "pak_mods" / "b.pak").write_bytes(b"B")
        (stage_mods / "C").mkdir(parents=True)
        (stage_mods / "C" / "c.pak").write_bytes(b"C")
        (stage_mods / "D" / "W" / "pak_mods").mkdir(parents=True)
        (stage_mods / "D" / "W" / "pak_mods" / "d.pak").write_bytes(b"D")

    # -- helpers ---------------------------------------------------------

    def _entries(self):
        mods = self.root / "stage" / "mods"
        return (
            _entry(mods / "A", "A", "a.pak", 1),
            _entry(mods / "B", "B", "pak_mods/b.pak", 2),
            _entry(mods / "C", "C", "c.pak", 3),
            _entry(mods / "D", "D", "W/pak_mods/d.pak", 4),
        )

    def _pinned_deploy(self):
        plan = DeploymentPlan(1, 1, self._entries())
        session = _ProfileSession(plan)
        begin(session, 1, "hardlink")
        logs: list[str] = []
        try:
            self.game.deploy(log_fn=logs.append, mode=LinkMode.HARDLINK,
                             profile="default")
        finally:
            finish(success=True)
        return logs

    def _listing(self) -> set[str]:
        return {
            str(p.relative_to(self.game.get_game_path()))
            for p in self.game.get_game_path().rglob("*")
        }

    # -- tests -----------------------------------------------------------

    def test_deploy_then_restore(self):
        logs = self._pinned_deploy()

        game = self.game.get_game_path()
        for i in range(4, 9):
            path = game / pak_mods.patch_name(i)
            self.assertTrue(path.exists(), f"missing {path}")
            self.assertEqual(path.read_bytes(), pak_mods.EMPTY_PAK)
        self.assertEqual((game / pak_mods.patch_name(9)).read_bytes(), b"C")
        self.assertEqual((game / pak_mods.patch_name(10)).read_bytes(), b"A")
        self.assertEqual(
            (game / "pak_mods" / "x0000-b.pak").read_bytes(), b"B")
        self.assertFalse((game / "a.pak").exists())
        self.assertFalse((game / "c.pak").exists())
        self.assertFalse((game / "pak_mods" / "b.pak").exists())
        self.assertTrue((game / pak_mods.MANIFEST_NAME).exists())

        # Mod D ships a PAK inside a folder the game never loads PAKs from:
        # deploy must warn, and D must not become a placed PAK mod.
        self.assertTrue(
            any("[WARN] D: W/pak_mods/d.pak" in line for line in logs),
            f"missing misplaced-PAK warning for mod D, logs: {logs}")

        self.game.restore(log_fn=logs.append)

        for i in range(4, 11):
            self.assertFalse((game / pak_mods.patch_name(i)).exists(),
                             f"{pak_mods.patch_name(i)} survived restore")
        self.assertFalse((game / "pak_mods").exists())
        self.assertFalse((game / pak_mods.MANIFEST_NAME).exists())
        for name in (
            "re_chunk_000.pak",
            "re_chunk_000.pak.patch_001.pak",
            "re_chunk_000.pak.patch_002.pak",
            "re_chunk_000.pak.patch_003.pak",
        ):
            self.assertTrue((game / name).exists(), f"vanilla {name} gone")

        # Mod D's misplaced PAK leaves no trace under the game folder.
        for placed in game.rglob("*"):
            if placed.is_file():
                self.assertNotEqual(
                    placed.read_bytes(), b"D",
                    "mod D's misplaced PAK survived under the game folder")

        mods = self.root / "stage" / "mods"
        self.assertEqual((mods / "A" / "a.pak").read_bytes(), b"A")
        self.assertEqual((mods / "B" / "pak_mods" / "b.pak").read_bytes(), b"B")
        self.assertEqual((mods / "C" / "c.pak").read_bytes(), b"C")

    def test_fluffy_marker_blocks_deploy(self):
        game = self.game.get_game_path()
        (game / pak_mods.FLUFFY_MARKER).write_text("fluffy\n")
        before = self._listing()
        with self.assertRaises(RuntimeError):
            self._pinned_deploy()
        self.assertEqual(self._listing(), before)

    def test_placement_collision_aborts_before_loose_deploy(self):
        # Mod A also ships a loose file, so a late placement error would
        # leave it (and its PAK invalidation) behind.
        mods = self.root / "stage" / "mods"
        loose = "natives/stm/loose.user.2"
        (mods / "A" / "natives" / "stm").mkdir(parents=True)
        (mods / "A" / loose).write_bytes(b"loose")
        self._entries = lambda: (
            PakModsDeploySelfTest._entries(self)
            + (_entry(mods / "A", "A", loose, 5),))
        game = self.game.get_game_path()
        # A foreign file already sits at B's planned pak_mods destination.
        (game / "pak_mods").mkdir()
        (game / "pak_mods" / "x0000-b.pak").write_bytes(b"foreign")
        before = self._listing()
        vanilla = {p.name: p.read_bytes() for p in game.glob("re_chunk_000*")}
        with self.assertRaisesRegex(RuntimeError, "x0000-b.pak already exists"):
            self._pinned_deploy()
        self.assertEqual(self._listing(), before)
        self.assertFalse((game / loose).exists())
        self.assertEqual(
            {p.name: p.read_bytes() for p in game.glob("re_chunk_000*")},
            vanilla)
        self.assertFalse(
            any(self.game._pak_patches_dir("default").rglob("*")),
            "vanilla PAK backups were written before the placement check")
        self.assertEqual(
            (game / "pak_mods" / "x0000-b.pak").read_bytes(), b"foreign")


    def test_same_named_paks_from_different_mods_all_load(self):
        # E/F both ship pak_mods/Foo.pak, G/H both ship a root Bar.pak. The
        # filegraph plan only carries the winner of each destination (E, G:
        # higher in modlist.txt); the losers must still deploy.
        (self.root / "profiles" / "default" / "modlist.txt").write_text(
            "+E\n+F\n+G\n+H\n-I\n")
        mods = self.root / "stage" / "mods"
        for mod, rel in (("E", "pak_mods/Foo.pak"), ("F", "pak_mods/Foo.pak"),
                         ("G", "Bar.pak"), ("H", "Bar.pak"),
                         ("I", "Bar.pak")):     # I is disabled
            (mods / mod / rel).parent.mkdir(parents=True, exist_ok=True)
            (mods / mod / rel).write_bytes(mod.encode())
        self._entries = lambda: (
            _entry(mods / "E", "E", "pak_mods/Foo.pak", 1),
            _entry(mods / "G", "G", "Bar.pak", 2),
        )
        self._pinned_deploy()
        game = self.game.get_game_path()
        # Lowest priority first: H then G as native patches after the
        # 3 vanilla patches and 5 placeholders; F then E in pak_mods.
        self.assertEqual((game / pak_mods.patch_name(9)).read_bytes(), b"H")
        self.assertEqual((game / pak_mods.patch_name(10)).read_bytes(), b"G")
        self.assertFalse((game / pak_mods.patch_name(11)).exists())
        self.assertEqual(
            (game / "pak_mods" / "x0000-Foo.pak").read_bytes(), b"F")
        self.assertEqual(
            (game / "pak_mods" / "x0001-Foo.pak").read_bytes(), b"E")
        self.assertFalse((game / "pak_mods" / "x0002-Foo.pak").exists())


class _TestSF6(StreetFighter6):
    """A non-DD2 RE invalidation game built like DD2TestHandler."""

    def __init__(self, root: Path):
        self._root = root
        super().__init__()
        self._game_path = root / "game"
        self._staging_path = root / "stage"
        self._prefix_path = None
        self._active_profile_dir = root / "profiles" / "default"

    load_paths = DD2TestHandler.load_paths
    save_paths = DD2TestHandler.save_paths
    get_profile_root = DD2TestHandler.get_profile_root
    get_effective_mod_staging_path = DD2TestHandler.get_effective_mod_staging_path
    get_effective_filemap_path = DD2TestHandler.get_effective_filemap_path
    vfs_launch_enabled = DD2TestHandler.vfs_launch_enabled


class NonDD2PakInertTest(PakModsDeploySelfTest):
    """PAK support is opt-in: other RE invalidation games behave as before."""

    def setUp(self):
        super().setUp()
        self.game = _TestSF6(self.root)

    def test_hooks_inert(self):
        g = self.game
        self.assertFalse(g.supports_pak_mods)
        self.assertTrue(DragonsDogma2.supports_pak_mods)
        self.assertNotIn("re_pak_method", [t.id for t in g.wizard_tools])
        self.assertEqual(g.archive_member_revision(), "")
        # origin/main: RE invalidation games inherit BaseGame's defaults.
        self.assertEqual(g.archive_extensions, frozenset())
        self.assertTrue(g.archive_plugin_ordering)
        self.assertIsNone(g.archive_name_ordering)
        self.assertEqual(g.archive_member_path("a.pak", "pak:0123"), "pak:0123")
        self.assertEqual(g.mod_required_top_level_folders,
                         {"reframework", "natives"})
        self.assertNotIn(pak_mods.normalize_mod_paks,
                         g.additional_install_logic)

    def test_fluffy_marker_does_not_block(self):
        game = self.game.get_game_path()
        (game / pak_mods.FLUFFY_MARKER).write_text("fluffy\n")
        self._pinned_deploy()     # must not raise the PAK guard error
        # PAKs deploy as plain loose files, no renumbering, no manifest.
        self.assertEqual((game / "a.pak").read_bytes(), b"A")
        self.assertEqual((game / "pak_mods" / "b.pak").read_bytes(), b"B")
        self.assertFalse((game / pak_mods.patch_name(4)).exists())
        self.assertFalse((game / pak_mods.MANIFEST_NAME).exists())

    # The DD2 behaviour tests inherited from the base class do not apply.
    test_deploy_then_restore = None
    test_fluffy_marker_blocks_deploy = None
    test_placement_collision_aborts_before_loose_deploy = None
    test_same_named_paks_from_different_mods_all_load = None


if __name__ == "__main__":
    unittest.main()
