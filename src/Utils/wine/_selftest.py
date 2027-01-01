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
from Utils.wine import proton
from Utils.wine import protontricks as tricks
from Utils.wine.prefix import (
    can_be_prefix, ensure_prefix_ready, normalize_prefix_path, pfx_folder,
    prefix_needs_setup, resolve_compat_data,
)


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


class PrefixPathTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        faugus = patch("Utils.launchers.faugus.is_faugus_prefix", return_value=False)
        faugus.start()
        self.addCleanup(faugus.stop)

    def folder(self, name: str) -> Path:
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_unlaunched_steam_game_uses_its_own_prefix(self) -> None:
        compat = self.folder("compatdata/489830")
        self.assertEqual(normalize_prefix_path(compat), compat / "pfx")
        self.assertEqual(resolve_compat_data(compat), compat)
        self.assertEqual(resolve_compat_data(compat / "pfx"), compat)

    def test_new_folder_never_uses_a_neighbouring_prefix(self) -> None:
        folder = self.folder("Prefixes/default/Skyrim")
        self.assertEqual(normalize_prefix_path(folder), folder)
        self.assertEqual(resolve_compat_data(folder), folder)

    def test_folder_inside_a_prefix_selects_that_prefix(self) -> None:
        windows = self.folder("compatdata/489830/pfx/drive_c/windows")
        pfx = windows.parent.parent
        (pfx / "user.reg").write_text("")
        for picked in (windows, windows.parent, pfx, pfx.parent):
            self.assertEqual(normalize_prefix_path(picked), pfx)

    def test_only_prefixes_and_empty_folders_can_be_prefixes(self) -> None:
        self.folder("compatdata/489830/pfx")
        self.assertTrue(can_be_prefix(self.root / "compatdata/489830/pfx"))
        self.assertTrue(can_be_prefix(self.root / "compatdata/489830"))
        self.assertTrue(can_be_prefix(self.folder("empty")))
        self.assertTrue(can_be_prefix(self.root / "missing"))
        self.assertFalse(can_be_prefix(self.root / "compatdata"))


class PrefixWithoutPfxFolderTests(unittest.TestCase):
    """Bottles and classic Lutris Wine keep drive_c in the prefix itself."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bottle = self.build(self.root / "bottle")
        (self.bottle / "bottle.yml").write_text("Name: Test\n")

    @staticmethod
    def build(prefix: Path) -> Path:
        (prefix / "drive_c").mkdir(parents=True)
        (prefix / "user.reg").write_text("reg")
        return prefix

    def test_each_layout_resolves_to_its_real_prefix(self) -> None:
        steam = self.root / "steam"
        heroic = self.build(self.root / "heroic")
        (heroic / "pfx").symlink_to(".")
        self.assertEqual(pfx_folder(steam), steam / "pfx")
        self.build(steam / "pfx")
        self.assertEqual(pfx_folder(steam), steam / "pfx")
        self.assertEqual(pfx_folder(heroic).resolve(), heroic)
        self.assertEqual(pfx_folder(self.bottle), self.bottle)

    def test_stray_pfx_folder_is_ignored(self) -> None:
        (self.bottle / "pfx/drive_c/java8").mkdir(parents=True)
        self.assertEqual(pfx_folder(self.bottle), self.bottle)

    def test_pandora_finds_dotnet_in_a_bottle(self) -> None:
        from Utils.bethesda.pandora import install_net10, net10_installed
        self.assertFalse(net10_installed(self.bottle))

        def run(*_args, **_kwargs):
            dotnet = self.bottle / "drive_c/Program Files/dotnet"
            runtime = dotnet / "shared/Microsoft.WindowsDesktop.App/10.0.5"
            runtime.mkdir(parents=True)
            (runtime / "WindowsBase.dll").touch()
            (dotnet / "dotnet.exe").touch()
            return 0, ""

        cache = self.root / "cache"
        cache.mkdir()
        (cache / proton.DOTNET_URLS["10"].rsplit("/", 1)[-1]).write_text("exe")
        with (patch.object(tricks, "run_prefix_installer", run),
              patch("Utils.config_paths.get_dotnet_cache_dir", return_value=cache)):
            install_net10(self.root / "wine", self.bottle, {})
        self.assertTrue(net10_installed(self.bottle))

    def test_tool_files_go_into_the_bottle(self) -> None:
        from Utils.executables.arguments import _bootstrap_pandora_settings
        from Utils.wine.jre import java_exe_in_prefix
        _bootstrap_pandora_settings(
            "skyrim_se", self.root / "game", self.root / "mods", self.bottle, lambda _m: None)
        self.assertTrue((self.bottle / "drive_c/users/steamuser/AppData/Local"
                         "/Pandora Behaviour Engine/Settings.json").is_file())
        self.assertEqual(java_exe_in_prefix(self.bottle),
                         self.bottle / "drive_c/java8/bin/java.exe")
        self.assertFalse((self.bottle / "pfx").exists())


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


class DependencyInstallTests(unittest.TestCase):
    CONFLICT = "wine client error:0: version mismatch 932/931.\n"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pfx = self.root / "compat" / "pfx"
        self.pfx.mkdir(parents=True)
        self.installer = self.root / "installer.exe"
        self.installer.write_text("exe")
        self.env = {"STEAM_COMPAT_DATA_PATH": str(self.pfx.parent)}
        self.commands: list[list[str]] = []
        self.failures: list[str] = []
        self.log: list[str] = []

    def install(self, name: str, results, detected):
        """Install *name* with scripted installer results and detection answers."""
        results, detected = iter(results), iter(detected)

        def run(cmd, *_args, **_kwargs):
            self.commands.append(cmd)
            return next(results)

        def failure(reason, *_args):
            self.failures.append(reason)

        def detect(*_args):
            return next(detected)

        with (patch.object(tricks, "run_prefix_installer", run),
              patch.object(tricks, "dependency_failure", failure),
              patch.object(proton, "dependency_failure", failure),
              patch.object(tricks, "prefix_downgrade_warning", return_value=None),
              patch.object(tricks, "_vcredist_cache_needs_refresh", return_value=False),
              patch.object(tricks, "mark_dep_installed"),
              patch("Utils.flatpak.i386.preflight_i386_error", return_value=None),
              patch("Utils.launchers.steam.proton_run_command",
                    lambda _proton, *args, **_kw: list(args)),
              patch.object(proton, "proton_run_command",
                           lambda _proton, *args, **_kw: list(args)),
              patch("Utils.config_paths.get_vcredist_cache_path", return_value=self.installer),
              patch("Utils.config_paths.get_dotnet_cache_dir", return_value=self.root),
              patch("Utils.wine.health.detect_vcredist", detect),
              patch("Utils.wine.health.detect_component", detect)):
            if name == "vcredist":
                return tricks.install_vcredist(
                    Path("/proton"), self.env, self.log.append, self.pfx)
            url = proton.DOTNET_URLS["10"]
            (self.root / url.rsplit("/", 1)[-1]).write_text("exe")
            return proton.install_dotnet_runtime(
                "10", Path("/proton"), self.env, self.pfx, log_fn=self.log.append)

    def register_vcredist(self, guid: str, version: str, arch="x64") -> Path:
        installer = (self.pfx / "drive_c/ProgramData/Package Cache" / guid
                     / f"VC_redist.{arch}.exe")
        installer.parent.mkdir(parents=True)
        installer.write_text("exe")
        key = rf"Software\Wow6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{guid}"
        cache = rf"C:\ProgramData\Package Cache\{guid}\{installer.name}"
        with (self.pfx / "system.reg").open("a") as reg:
            reg.write("[{}] 1\n\"BundleCachePath\"=\"{}\"\n".format(
                key.replace("\\", "\\\\"), cache.replace("\\", "\\\\")))
            reg.write(f'"BundleProviderKey"="VC,redist.{arch},amd64,14.0,bundle"\n'
                      f'"BundleVersion"="{version}"\n\n')
        return installer

    def test_shortened_exit_codes_count_as_installed(self) -> None:
        for name in ("vcredist", "dotnet"):
            for code in (0, 102, 105, 194, 1638, 1641, 3010):
                with self.subTest(name=name, code=code):
                    self.assertTrue(self.install(name, [(code, "")], [True]))
        self.assertEqual(self.failures, [])

    def test_missing_files_are_repaired(self) -> None:
        for name in ("vcredist", "dotnet"):
            with self.subTest(name=name):
                self.commands.clear()
                self.assertTrue(self.install(name, [(0, ""), (0, "")], [False, True]))
                self.assertEqual(["/repair" in cmd for cmd in self.commands], [False, True])
        self.assertEqual(self.failures, [])

    def test_failed_repair_is_reported(self) -> None:
        for name in ("vcredist", "dotnet"):
            with self.subTest(name=name):
                self.failures.clear()
                self.assertFalse(self.install(name, [(0, ""), (0, "")], [False, False]))
                self.assertEqual(self.failures, ["verification_failed"])

    def test_repair_uses_the_newest_registered_vcredist(self) -> None:
        self.register_vcredist("{a}", "14.44.35211.0")
        newest = self.register_vcredist("{b}", "14.52.37025.0")
        self.register_vcredist("{c}", "14.60.0.0", arch="x86")
        self.register_vcredist("{d}", "14.70.0.0").unlink()
        self.assertTrue(self.install("vcredist", [(102, ""), (0, "")], [False, True]))
        self.assertEqual(self.commands[1][1:3], [str(newest), "/repair"])

    def test_other_wine_version_in_use_is_explained(self) -> None:
        for name in ("vcredist", "dotnet"):
            with self.subTest(name=name):
                self.failures.clear()
                self.log.clear()
                self.assertFalse(self.install(name, [(1, self.CONFLICT)], []))
                self.assertEqual(self.failures, ["prefix_in_use"])
                self.assertTrue(any("Close the game" in line for line in self.log))

    def test_unknown_exit_code_is_a_failure(self) -> None:
        self.assertFalse(self.install("vcredist", [(5, "broken")], []))
        self.assertEqual(self.failures, ["installer_exit"])

    def test_winetricks_timeout_stops_everything_it_started(self) -> None:
        pid_file, stopped = self.root / "pid", self.root / "stopped"
        server = self.root / "wineserver"
        server.write_text(f'#!/bin/sh\necho "$1" > "{stopped}"\n')
        server.chmod(0o755)
        command = ["sh", "-c", f'sleep 60 & echo $! > "{pid_file}"; wait']
        env = {**os.environ, "WINESERVER": str(server)}
        with patch("Utils.wine.winetricks.build_winetricks_command", return_value=(command, env)):
            self.assertFalse(tricks._install_via_winetricks(
                self.pfx, "xact", self.log.append, 1))
        self.assertEqual(stopped.read_text().strip(), "-k")
        stat = Path("/proc", pid_file.read_text().strip(), "stat")
        self.assertTrue(not stat.exists() or stat.read_text().split()[2] == "Z")


if __name__ == "__main__":
    unittest.main()
