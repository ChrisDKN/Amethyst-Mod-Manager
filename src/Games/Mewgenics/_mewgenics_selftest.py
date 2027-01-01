"""Regression tests for repacking and restoring resources.gpak.

Run from the source tree with::

    PYTHONPATH=src python3 -m Games.Mewgenics._mewgenics_selftest -v
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from Games.Mewgenics.gpak import extract_gpak, pack_gpak
from Games.Mewgenics.mewgenics import Mewgenics
from Utils.deployment import LinkMode
from Utils.filegraph import deploy as filegraph_deploy
from Utils.filegraph.models import DeployEntry, DeploymentPlan

VANILLA = {"data/items.gon": "vanilla items", "data/Cats.gon": "vanilla cats",
           "textures/cat.png": "vanilla texture"}


class Session:
    def __init__(self, plan):
        self.plan = plan

    def begin_deployment(self, _generation, _mode):
        return "transaction", self.plan

    def update_deployment_phase(self, *_args):
        pass

    def commit_deployment(self, *_args):
        pass


class MewgenicsDeployTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.gpak = self.root / "game" / "resources.gpak"
        self.profile = self.root / "library" / "profiles" / "default"
        self.mods = self.root / "library" / "mods"
        for directory in (self.gpak.parent, self.profile, self.mods):
            directory.mkdir(parents=True)
        self.write_gpak(VANILLA)
        with patch.object(Mewgenics, "load_paths"):
            self.game = Mewgenics()
        self.active = False
        self.game._game_path = self.gpak.parent
        self.game._staging_path = self.mods.parent
        self.game._active_profile_dir = self.profile
        for name, value in {
                "get_profile_root": self.mods.parent,
                "get_effective_mod_staging_path": self.mods,
                "get_effective_filemap_path": self.profile / "filemap.txt",
                "_deploy_custom_routing_rules": set(),
                "_restore_custom_routing_rules": None}.items():
            patcher = patch.object(self.game, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(self.game, "get_deploy_active", side_effect=lambda: self.active)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_gpak(self, files):
        source = self.root / "source"
        for name, text in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        pack_gpak(source, self.gpak, compress=False)
        shutil.rmtree(source)

    def contents(self):
        with tempfile.TemporaryDirectory() as directory:
            extract_gpak(self.gpak, directory)
            return {path.relative_to(directory).as_posix(): path.read_text()
                    for path in Path(directory).rglob("*") if path.is_file()}

    def deploy(self, mods, mode=LinkMode.SYMLINK):
        entries = []
        for mod, files in mods.items():
            for relative, text in files.items():
                source = self.mods / mod / relative
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text(text)
                raw = os.fsencode(relative)
                entries.append(DeployEntry(
                    candidate_id=len(entries), mod_name=mod, mod_key=mod.lower(),
                    provider_kind="mod", target="game",
                    destination_key=b"unpacked/" + raw.lower(),
                    destination_display="Unpacked/" + relative, source_rel=raw,
                    source_display=relative, source_fingerprint=b"", legacy_root=False,
                    legacy_rel=relative, source_root=self.mods / mod))
        plan = DeploymentPlan(generation=1, inventory_generation=1, entries=tuple(entries))
        filegraph_deploy.begin(Session(plan), 1, mode.name.lower())
        success = False
        try:
            self.game.deploy(mode=mode)
            success = self.active = True
        finally:
            filegraph_deploy.finish(success=success)

    def restore(self):
        self.game.restore()
        self.active = False

    def test_restore_returns_the_vanilla_archive(self):
        for mode in (LinkMode.SYMLINK, LinkMode.HARDLINK, LinkMode.COPY):
            with self.subTest(mode=mode):
                self.deploy({"Mod": {"data/items.gon": "modded", "data/new.gon": "new"}}, mode)
                self.assertEqual(self.contents(), {
                    **VANILLA, "data/items.gon": "modded", "data/new.gon": "new"})
                self.restore()
                self.assertEqual(self.contents(), VANILLA)
                self.assertFalse((self.mods.parent / "vanilla_backup").exists())
                self.assertFalse((self.gpak.parent / "Unpacked").exists())

    def test_redeploy_starts_from_the_vanilla_files(self):
        self.deploy({"A": {"data/items.gon": "A items", "data/a.gon": "A only"}})
        self.deploy({"A": {"data/items.gon": "A items", "data/a.gon": "A only"}})
        self.deploy({"B": {"data/items.gon": "B items", "textures/cat.png": "B cat"}})
        self.assertEqual(self.contents(), {
            **VANILLA, "data/items.gon": "B items", "textures/cat.png": "B cat"})
        self.deploy({"C": {"data/c.gon": "C only"}})
        self.assertEqual(self.contents(), {**VANILLA, "data/c.gon": "C only"})
        self.restore()
        self.assertEqual(self.contents(), VANILLA)

    def test_names_that_differ_only_by_case(self):
        mod = {"Mod": {"Data/items.gon": "modded", "Data/cats.gon": "modded cats",
                       "Data/new.gon": "new"}}
        self.deploy(mod)
        self.deploy(mod)
        self.assertEqual(self.contents(), {
            "data/items.gon": "modded", "data/cats.gon": "modded cats",
            "data/new.gon": "new", "textures/cat.png": "vanilla texture"})
        self.restore()
        self.assertEqual(self.contents(), VANILLA)

    def test_game_update_is_not_overwritten_with_old_files(self):
        self.deploy({"Mod": {"data/items.gon": "modded", "data/new.gon": "new"}})
        updated = {**VANILLA, "data/items.gon": "updated items"}
        self.write_gpak(updated)
        self.restore()
        self.assertEqual(self.contents(), updated)

        self.deploy({"Mod": {"data/items.gon": "modded"}})
        self.write_gpak(updated)
        self.deploy({"Mod": {"data/items.gon": "modded"}})
        self.restore()
        self.assertEqual(self.contents(), updated)

    def test_failed_repack_keeps_the_archive_and_can_be_restored(self):
        self.deploy({"A": {"data/items.gon": "A items", "data/a.gon": "A only"}})
        before = self.gpak.read_bytes()
        with patch("Games.Mewgenics.gpak.writer.struct.pack",
                   side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                self.deploy({"B": {"data/items.gon": "B items", "data/Cats.gon": "B cats"}})
        self.assertEqual(self.gpak.read_bytes(), before)
        self.assertEqual(os.listdir(self.gpak.parent).count("resources.gpak"), 1)
        self.restore()
        self.assertEqual(self.contents(), VANILLA)

    def test_restore_without_a_deploy_leaves_the_archive_alone(self):
        before = self.gpak.stat().st_mtime_ns
        self.restore()
        self.deploy({"Mod": {"data/new.gon": "new"}})
        self.restore()
        after = self.gpak.stat().st_mtime_ns
        self.active = True
        self.restore()
        self.assertNotEqual(before, after)
        self.assertEqual(self.gpak.stat().st_mtime_ns, after)

    def test_deploy_from_an_older_version_is_restored(self):
        self.write_gpak({**VANILLA, "data/items.gon": "modded", "data/new.gon": "new"})
        backup = self.mods.parent / "vanilla_backup" / "data" / "items.gon"
        backup.parent.mkdir(parents=True)
        backup.write_text("vanilla items")
        self.active = True
        deployed = [types.SimpleNamespace(target="game", destination=f"Unpacked/{name}")
                    for name in ("data/items.gon", "Data/new.gon")]
        with patch.object(filegraph_deploy, "deployed_entries_for", return_value=deployed):
            self.restore()
        self.assertEqual(self.contents(), VANILLA)
        state = json.loads((self.mods.parent / "mewgenics_gpak_state.json").read_text())
        self.assertEqual(state, {"files": {}})


if __name__ == "__main__":
    unittest.main()
