"""Restore tests for the generated Kingdom Come and RDR2 load-order files.

Run from the source tree with::

    PYTHONPATH=src python3 -m Utils.games._load_order_selftest -v
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

from Utils.deployment import move_to_core
from Utils.deployment.wine_dll import clean_game_folder
from Utils.games import rdr2_load_order
from Utils.kcd import load_order as kcd_load_order

GENERATED = "generated order\n"


class _Base:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        library = root / "library"
        self.staged = library / "mods" / "Mod" / "mod.pak"
        self.overwrite = library / "overwrite"
        self.profile = library / "profiles" / "default"
        for directory in (root / "game", self.staged.parent, self.overwrite, self.profile):
            directory.mkdir(parents=True)
        self.staged.write_text("mod")
        with patch.object(self.game_type(), "load_paths"):
            self.game = self.game_type()()
        self.game._game_path = root / "game"
        self.game._staging_path = library
        self.game._active_profile_dir = self.profile
        for name, value in {"get_profile_root": library,
                            "get_deployment_context": {}}.items():
            patcher = patch.object(self.game, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.mods = self.game.get_game_path() / self.folder
        self.core = self.mods.with_name(self.folder + "_Core")
        self.order = self.mods / self.order_name
        self.state = self.profile / self.module.STATE_FILE
        self.log = []

    def deploy(self, original=None, link=os.link):
        self.mods.mkdir(exist_ok=True)
        if original is not None:
            self.order.write_text(original)
        move_to_core(self.mods, core_dir=self.core)
        self.mods.mkdir(exist_ok=True)
        target = self.mods / "mod" / "mod.pak"
        target.parent.mkdir()
        link(self.staged, target)
        text = GENERATED.encode() if self.binary else GENERATED
        with patch.object(self.module, "build_order", return_value=text):
            self.module.write_order(self.game, self.mods, self.profile,
                                    self.log.append, physical=True)
        self.assertEqual(self.order.read_text(), GENERATED)

    def restore(self):
        self.game.restore(log_fn=self.log.append)

    def assert_restored(self, original=None):
        self.assertFalse(self.state.exists())
        self.assertFalse(self.core.exists())
        self.assertFalse((self.mods / "mod" / "mod.pak").exists())
        self.assertEqual(self.staged.read_text(), "mod")
        self.assertEqual(self.order.read_text() if self.order.exists() else None, original)
        self.assertEqual([p for p in self.overwrite.rglob("*") if p.is_file()], [])

    def test_restore_brings_the_original_back(self):
        for original in (None, "original\n"):
            with self.subTest(original=original):
                self.deploy(original)
                self.restore()
                self.assert_restored(original)

    def test_clean_game_folder_restores_the_original(self):
        for original in (None, "original\n"):
            with self.subTest(original=original):
                self.deploy(original)
                clean_game_folder(self.game, self.mods, self.log.append)
                self.assert_restored(original)

    def test_restore_without_the_backup_removes_deployed_files(self):
        for link in (os.link, os.symlink):
            with self.subTest(link=link.__name__):
                self.deploy("original\n", link)
                shutil.rmtree(self.core)
                self.restore()
                self.assert_restored()
                self.assertTrue(any("backup" in line and self.order_name in line
                                    for line in self.log))
                self.deploy()
                self.restore()
                self.assert_restored()

    def test_restore_without_the_backup_keeps_a_changed_order(self):
        self.deploy()
        shutil.rmtree(self.core)
        self.order.write_text("changed\n")
        self.restore()
        self.assert_restored("changed\n")

    def test_restore_after_the_game_was_reinstalled(self):
        self.deploy()
        shutil.rmtree(self.core)
        shutil.rmtree(self.mods)
        self.restore()
        self.assert_restored()

    def test_restore_leaves_unmanaged_files_when_the_backup_is_missing(self):
        self.deploy()
        shutil.rmtree(self.core)
        manual = self.mods / "manual" / "file.pak"
        manual.parent.mkdir()
        manual.write_text("manual")
        self.restore()
        self.assert_restored()
        self.assertEqual(manual.read_text(), "manual")

    def test_restore_recovers_from_a_clean_by_an_older_version(self):
        self.deploy("original\n")
        with (patch.object(type(self.game), "pre_clean_game_folder"),
              patch.object(type(self.game), "post_clean_game_folder")):
            clean_game_folder(self.game, self.mods, self.log.append)
        self.assertTrue(self.state.exists())
        self.restore()
        self.assert_restored()

    def test_record_for_another_folder_is_refused(self):
        self.deploy()
        shutil.rmtree(self.core)
        self.state.write_text(self.state.read_text().replace(str(self.mods), "/elsewhere"))
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            self.restore()
        self.assertTrue(self.state.exists())


class KingdomComeTests(_Base, unittest.TestCase):
    module, folder, order_name, binary = kcd_load_order, "Mods", "mod_order.txt", False

    def game_type(self):
        return import_module("Games.Kingdom Come Deliverance II."
                             "kingdom_come_deliverance_2").KingdomComeDeliverance2


class RedDeadTests(_Base, unittest.TestCase):
    module, folder, order_name, binary = rdr2_load_order, "lml", "mods.xml", True

    def game_type(self):
        return import_module("Games.Red Dead Redemption 2."
                             "red_dead_redemption_2").RedDeadRedemption2


if __name__ == "__main__":
    unittest.main()
