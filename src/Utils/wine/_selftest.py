"""Tests for preparing Proton prefixes. Run: PYTHONPATH=src python3 -m Utils.wine._selftest"""

from __future__ import annotations

import fcntl
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Utils.wine import prefix as prefix_mod
from Utils.wine.prefix import ensure_prefix_ready, prefix_needs_setup


class PrefixSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(prefix_mod._setup_done.clear)
        self.compat = Path(tmp.name) / "compatdata" / "1"
        self.pfx = self.compat / "pfx"
        self.pfx.mkdir(parents=True)
        self.calls: list[dict] = []

    def build(self, *, finished=True, wow64=True, arch="win64") -> None:
        for name in ("system32", "syswow64") if wow64 else ("system32",):
            folder = self.pfx / "drive_c" / "windows" / name
            folder.mkdir(parents=True)
            (folder / "kernel32.dll").write_text("dll")
        for hive in ("system.reg", "user.reg", "userdef.reg"):
            (self.pfx / hive).write_text(f"#arch={arch}\n")
        if finished:
            (self.compat / "version").write_text("11.0-100\n")
            (self.compat / "config_info").write_text("11.0-100\n")
            (self.pfx / "creation_sync_guard").touch()

    def ensure(self, rc=0, pids=frozenset(), **env):
        def run(cmd, env, cwd, **kwargs):
            self.calls.append({"env": env, **kwargs})
            return rc, ""

        env = {"STEAM_COMPAT_DATA_PATH": str(self.compat), "SteamAppId": "480",
               "WINEDLLOVERRIDES": "dxgi=b", **env}
        with (patch("Utils.wine.protontricks.run_prefix_installer", run),
              patch("Utils.launchers.steam.proton_run_command", return_value=["proton"]),
              patch("Utils.processes.game.matching_pids", return_value=pids)):
            return ensure_prefix_ready("/proton/proton", env)

    def aside(self) -> int:
        return len(list(self.pfx.glob("*" + prefix_mod._UNFINISHED_SUFFIX)))

    def test_new_prefix_gets_setup_without_the_game_id(self) -> None:
        self.assertTrue(self.ensure())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["env"]["SteamAppId"], "0")
        self.assertNotIn("WINEDLLOVERRIDES", self.calls[0]["env"])
        self.assertFalse(self.calls[0]["prepare_prefix"])

    def test_working_prefixes_are_left_alone(self) -> None:
        for finished, wow64, arch in ((True, True, "win64"), (False, True, "win64"),
                                      (False, False, "win32")):
            with self.subTest(finished=finished, arch=arch):
                self.setUp()
                self.build(finished=finished, wow64=wow64, arch=arch)
                self.assertTrue(self.ensure())
                self.assertEqual((self.calls, self.aside()), ([], 0))

    def test_half_built_registry_is_set_aside(self) -> None:
        self.build(finished=False, wow64=False)
        self.ensure()
        self.assertEqual((len(self.calls), self.aside()), (1, 3))

    def test_finished_prefix_keeps_registry_and_is_relinked(self) -> None:
        self.build()
        dll = self.pfx / "drive_c/windows/system32/kernel32.dll"
        dll.unlink()
        dll.symlink_to("/removed-proton/kernel32.dll")
        self.ensure()
        self.assertEqual((len(self.calls), self.aside()), (1, 0))
        self.assertEqual((self.compat / "config_info").read_text(), "11.0-100\n\n")

    def test_prefix_in_use_is_left_alone(self) -> None:
        self.build(finished=False, wow64=False)
        for pids in ({123}, None):
            self.assertTrue(self.ensure(pids=pids))
        self.assertEqual((self.calls, self.aside()), ([], 0))

    def test_registry_is_kept_while_proton_holds_its_lock(self) -> None:
        self.build(finished=False, wow64=False)
        with (self.compat / "pfx.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.ensure()
        self.assertEqual((len(self.calls), self.aside()), (1, 0))

    def test_setup_that_never_finishes_is_reported(self) -> None:
        self.assertFalse(self.ensure(rc=None))
        self.assertTrue(self.ensure(_AMM_BOTTLES_PREFIX="x"))

    def test_setup_is_not_repeated_when_files_stay_hidden(self) -> None:
        self.ensure()
        self.ensure()
        self.assertEqual(len(self.calls), 1)

    def test_flatpak_steam_links_count_as_present(self) -> None:
        home = self.compat.parents[1] / "home"
        steam = home / ".var/app/com.valvesoftware.Steam"
        self.compat = steam / ".local/share/Steam/steamapps/compatdata/1"
        self.pfx = self.compat / "pfx"
        self.build()
        real = steam / ".local/share/Steam/proton/kernel32.dll"
        real.parent.mkdir(parents=True)
        real.touch()
        dll = self.pfx / "drive_c/windows/system32/kernel32.dll"
        dll.unlink()
        dll.symlink_to(home / ".local/share/Steam/proton/kernel32.dll")
        with patch("pathlib.Path.home", return_value=home):
            self.assertFalse(prefix_needs_setup(self.compat))


class WinetricksWrapperTests(unittest.TestCase):
    def test_flatpak_wrapper_runs_wine_from_the_current_folder(self) -> None:
        from Utils.wine.winetricks import build_winetricks_command
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "prefix").mkdir()
            cache = root / "cache with space"
            cache.mkdir()
            scripts = {
                "runner/wine": 'printf "%s|" "$PWD" "$@"',
                "runner/wineserver": "exit 0",
                # The real flatpak-spawn starts the command in --directory.
                "bin/flatpak-spawn": 'cd /; while [ "${1#--}" != "$1" ]; do shift; done; exec "$@"',
            }
            for name, body in scripts.items():
                script = root / name
                script.parent.mkdir(exist_ok=True)
                script.write_text(f"#!/bin/sh\n{body}\n")
                script.chmod(0o755)
            env = {"PATH": f"{root / 'bin'}:{os.environ['PATH']}"}
            with (patch.dict(os.environ, env),
                  patch("Utils.launchers.steam._in_flatpak_sandbox", return_value=True),
                  patch("Utils.wine.protontricks._get_tools_dir", return_value=root),
                  patch("Utils.wine.protontricks.winetricks_installed", return_value=True),
                  patch("Utils.wine.protontricks.cabextract_installed", return_value=True),
                  patch("Utils.deployment.wine_dll.set_show_dot_files")):
                command, env = build_winetricks_command(
                    root / "prefix", "lavfilters",
                    proton_script=root / "runner" / "wine", env=env)
            self.assertIsNotNone(command)
            result = subprocess.run([env["WINE"], "setup file.exe", "/q"], cwd=cache, env=env,
                                    capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, f"{cache}|setup file.exe|/q|")


if __name__ == "__main__":
    unittest.main()
