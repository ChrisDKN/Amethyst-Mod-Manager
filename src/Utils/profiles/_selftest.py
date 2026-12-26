"""Focused regression tests for profile backup and restore.

Run from the repository root with::

    PYTHONPATH=src python3 -m Utils.profiles._selftest -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from Utils.profiles.backup import create_backup, restore_backup
from Utils.profiles.state import read_profile_settings, write_profile_settings


class ProfileBackupTests(unittest.TestCase):
    def test_restore_includes_plugins_and_loadorder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            profile_dir = Path(temporary) / "profile"
            profile_dir.mkdir()
            plugins = profile_dir / "plugins.txt"
            loadorder = profile_dir / "loadorder.txt"
            plugins.write_text("*Original.esp\n", encoding="utf-8")
            loadorder.write_text("Original.esp\n", encoding="utf-8")

            create_backup(profile_dir)
            backup_dir = next((profile_dir / "backups").iterdir())
            plugins.write_text("*Changed.esp\n", encoding="utf-8")
            loadorder.write_text("Changed.esp\n", encoding="utf-8")

            restore_backup(profile_dir, backup_dir)

            self.assertEqual(
                plugins.read_text(encoding="utf-8"), "*Original.esp\n")
            self.assertEqual(
                loadorder.read_text(encoding="utf-8"), "Original.esp\n")

    def test_restore_old_backup_leaves_current_loadorder_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            profile_dir = Path(temporary) / "profile"
            backup_dir = Path(temporary) / "old-backup"
            profile_dir.mkdir()
            backup_dir.mkdir()
            (profile_dir / "plugins.txt").write_text(
                "*Current.esp\n", encoding="utf-8")
            (profile_dir / "loadorder.txt").write_text(
                "Current.esp\n", encoding="utf-8")
            (backup_dir / "plugins.txt").write_text(
                "*Original.esp\n", encoding="utf-8")

            restore_backup(profile_dir, backup_dir)

            self.assertEqual(
                (profile_dir / "plugins.txt").read_text(encoding="utf-8"),
                "*Original.esp\n",
            )
            self.assertEqual(
                (profile_dir / "loadorder.txt").read_text(encoding="utf-8"),
                "Current.esp\n",
            )


class CreateProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.default = self.root / "profiles" / "default"
        self.default.mkdir(parents=True)
        (self.default / "modlist.txt").write_text("+Mod\n", encoding="utf-8")
        (self.default / "ini files").mkdir()
        (self.default / "ini files" / "Skyrim.ini").write_text("[General]\n", encoding="utf-8")
        for name in ("backups", "mods", "overwrite"):
            (self.default / name).mkdir()
            (self.default / name / "file.bin").write_bytes(b"x")
        # A VFS deployment keeps a symlink view of the game in the profile.
        game_data = self.root / "game" / "Data"
        game_data.mkdir(parents=True)
        (game_data / "Skyrim.esm").write_bytes(b"x")
        view = self.default / ".amethyst-vfs" / "view"
        view.mkdir(parents=True)
        (view / "Data").symlink_to(game_data)
        write_profile_settings(self.default, {
            "profile_specific_mods": True, "original_default": True, "kept": 1})

    def _game(self):
        return SimpleNamespace(name="Test", get_profile_root=lambda: self.root)

    def _check_clone(self, clone: Path) -> None:
        self.assertFalse((clone / ".amethyst-vfs").exists())
        self.assertFalse((clone / "backups").exists())
        self.assertEqual((clone / "modlist.txt").read_text(encoding="utf-8"), "+Mod\n")
        self.assertTrue((clone / "ini files" / "Skyrim.ini").is_file())
        self.assertEqual({"default", clone.name},
                         {path.name for path in clone.parent.iterdir()})

    def test_desktop_clone_skips_generated_state(self) -> None:
        from Utils.games import registry
        with (patch.dict(registry._GAMES, {"Test": self._game()}),
              patch.object(registry, "_ensure_profile_primary_plugin_order")):
            clone = registry._create_profile("Test", "New")
        self._check_clone(clone)
        self.assertFalse((clone / "mods").exists())
        self.assertFalse((clone / "overwrite").exists())
        self.assertEqual(read_profile_settings(clone, None), {"kept": 1})

    def test_failed_desktop_clone_leaves_nothing_behind(self) -> None:
        from Utils.games import registry
        with (patch.dict(registry._GAMES, {"Test": self._game()}),
              patch.object(registry, "_ensure_profile_primary_plugin_order",
                           side_effect=OSError("disk full"))):
            with self.assertRaises(OSError):
                registry._create_profile("Test", "New")
        self.assertEqual(["default"], [path.name for path in self.default.parent.iterdir()])

    def test_headless_clone_skips_generated_state(self) -> None:
        from Utils.profiles.manage import _copy_profile
        clone = self.default.parent / "New"
        _copy_profile(self.default, clone)
        self._check_clone(clone)


if __name__ == "__main__":
    unittest.main()
