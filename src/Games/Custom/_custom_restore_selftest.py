"""Restore tests for custom games whose mod folder can no longer be resolved.

Run from the source tree with::

    PYTHONPATH=src python3 -m Games.Custom._custom_restore_selftest -v
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Games.Custom.custom_game import make_custom_game
from Games.Owlcat.rogue_trader import RogueTrader
from Utils.deployment import move_to_core
from Utils.deployment.pipeline import missing_restore_paths, run_restore_pipeline


class _Base:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.log = []
        self.game = self.create()
        profile = self.root / "library" / "profiles" / "default"
        for directory in (self.root / "game", profile,
                          self.root / "pfx" / "drive_c" / "users" / "steamuser"):
            directory.mkdir(parents=True)
        (self.root / "game" / "game.exe").touch()
        (profile / "modlist.txt").touch()
        for patcher in (
                patch("Utils.deployment.pipeline.finalize_filegraph_recovery"),
                patch("Utils.deployment.pipeline.report_failure"),
                patch.object(type(self.game), "load_paths"),
                patch.object(type(self.game), "_deploy_state_file",
                             self.root / "deploy_state.json")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.game._game_path = self.root / "game"
        self.game._prefix_path = self.root / "pfx"
        self.game._staging_path = self.root / "library"
        self.game.set_active_profile_dir(profile)

    def deploy(self):
        data = self.game.get_mod_data_path()
        data.mkdir(parents=True)
        (data / "vanilla.txt").write_text("vanilla")
        self.game.save_last_deployed_profile("default", deploy_mode="SYMLINK")
        move_to_core(data)
        source = self.game.get_effective_mod_staging_path() / "Mod" / "mod.txt"
        source.parent.mkdir(parents=True)
        source.write_text("mod")
        (data / "mod.txt").symlink_to(source)
        return data

    def restore(self, **options):
        return run_restore_pipeline(self.game, "default", log_fn=self.log.append, **options)

    def assert_restored(self, **options):
        self.log.clear()
        self.assertTrue(self.restore(**options), "\n".join(self.log))
        self.assertFalse(self.game.get_deploy_active())

    def test_restore_puts_the_original_files_back(self):
        data = self.deploy()
        self.assert_restored(use_recorded_paths=True)
        self.assertEqual([p.name for p in data.iterdir()], ["vanilla.txt"])

    def remove_and_restore(self, *names):
        data = self.deploy()
        for name in names:
            shutil.rmtree(self.root / name)
        missing = missing_restore_paths(self.game)
        self.assertEqual(missing, tuple(self.root / name for name in names))
        self.assert_restored(missing_paths=missing)
        for name in names:
            self.assertFalse((self.root / name).exists())
        return data

    def test_restore_after_the_game_and_prefix_were_removed(self):
        self.remove_and_restore("game", "pfx")

    def test_restore_after_the_prefix_was_removed(self):
        self.remove_and_restore("pfx")

    def test_restore_after_only_the_game_was_removed(self):
        data = self.remove_and_restore("game")
        self.assertEqual([p.name for p in data.iterdir()], ["vanilla.txt"])

    def test_restore_after_removal_without_a_recorded_mod_folder(self):
        self.deploy()
        state = json.loads(self.game._deploy_state_file.read_text())
        del state["recovery_context"]["instance_write_targets"]
        self.game._deploy_state_file.write_text(json.dumps(state))
        shutil.rmtree(self.root / "game")
        shutil.rmtree(self.root / "pfx")
        self.assert_restored(missing_paths=missing_restore_paths(self.game))

    def test_restore_after_a_deploy_without_a_prefix(self):
        self.game._prefix_path = None
        self.game.save_last_deployed_profile("default", deploy_mode="SYMLINK")
        with self.assertRaisesRegex(RuntimeError, "could not be resolved"):
            self.game.deploy()
        self.assert_restored(use_recorded_paths=True)

    def test_restore_after_the_prefix_was_emptied(self):
        self.deploy()
        shutil.rmtree(self.game._prefix_path / "drive_c")
        self.assert_restored(use_recorded_paths=True)

    def test_unresolved_folder_with_original_files_is_refused(self):
        data = self.deploy()
        core = data.with_name(data.name + "_Core")
        with patch.object(type(self.game), "get_mod_data_path", return_value=None):
            self.assertFalse(self.restore(use_recorded_paths=True))
        self.assertTrue(self.game.get_deploy_active())
        self.assertEqual((core / "vanilla.txt").read_text(), "vanilla")


class PrefixGameTests(_Base, unittest.TestCase):
    def create(self):
        return make_custom_game({
            "name": "Restore Selftest", "game_id": "restore_selftest", "exe_name": "game.exe",
            "deploy_type": "standard", "mod_data_root": "prefix",
            "mod_data_path": "drive_c/users/steamuser/Documents/Mods"})


class RogueTraderTests(_Base, unittest.TestCase):
    def create(self):
        return RogueTrader()


if __name__ == "__main__":
    unittest.main()
