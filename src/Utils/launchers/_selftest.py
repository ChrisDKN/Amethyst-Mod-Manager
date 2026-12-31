"""Focused checks for InstalledIndex Steam detection.

Run directly from the source tree::

    python3 src/Utils/launchers/_selftest.py

Covers the Steam exe-scan fallback: a folder owned by a different Steam app
must not be reported as the game just because it holds a generic alternate
exe such as launcher/Launcher.exe.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_SRC_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from Utils.launchers import installed  # noqa: E402

_DARKTIDE = SimpleNamespace(
    name="Darktide", steam_id="1361210", alt_steam_ids=[],
    exe_name="binaries/Darktide.exe", exe_name_alts=["launcher/Launcher.exe"],
)


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


def _acf(steamapps: Path, app_id: str, installdir: str) -> None:
    (steamapps / f"appmanifest_{app_id}.acf").write_text(
        f'"AppState"\n{{\n\t"appid"\t"{app_id}"\n'
        f'\t"installdir"\t"{installdir}"\n}}\n')


def _launchers(common: Path, game) -> tuple[str, ...]:
    empty = {"entries": []}
    with patch.object(installed, "find_steam_libraries", lambda: [common]), \
         patch.object(installed.InstalledIndex, "_build_shortcuts",
                      lambda s: setattr(s, "_shortcut_exes", [])), \
         patch.object(installed.InstalledIndex, "_build_heroic",
                      lambda s: [setattr(s, a, v) for a, v in (
                          ("_epic_ok_names", set()), ("_epic_exes", []),
                          ("_gog_ok_ids", set()), ("_gog_exes", []),
                          ("_sideload_exes", []))]), \
         patch.object(installed.InstalledIndex, "_build_lutris",
                      lambda s: setattr(s, "_lutris_index", None)), \
         patch.object(installed.InstalledIndex, "_build_faugus",
                      lambda s: setattr(s, "_faugus_exes", [])), \
         patch.object(installed.InstalledIndex, "_build_bottles",
                      lambda s: setattr(s, "_bottles_exes", [])), \
         patch("amethyst_plugins.launchers.list_entries",
               lambda log=None: empty):
        return installed.InstalledIndex().game_launchers(game)


def test_other_steam_app_with_generic_launcher_is_not_the_game():
    with tempfile.TemporaryDirectory() as tmp:
        steamapps = Path(tmp) / "steamapps"
        common = steamapps / "common"
        _touch(common / "XCOM 2" / "Launcher" / "Launcher.exe")
        _acf(steamapps, "268500", "XCOM 2")
        assert _launchers(common, _DARKTIDE) == ()


def test_unmanifested_folder_still_found_by_exe_scan():
    with tempfile.TemporaryDirectory() as tmp:
        common = Path(tmp) / "steamapps" / "common"
        _touch(common / "Warhammer 40,000 DARKTIDE" / "binaries" / "Darktide.exe")
        assert _launchers(common, _DARKTIDE) == ("steam",)


def test_own_manifest_still_found():
    with tempfile.TemporaryDirectory() as tmp:
        steamapps = Path(tmp) / "steamapps"
        common = steamapps / "common"
        _touch(common / "Warhammer 40,000 DARKTIDE" / "binaries" / "Darktide.exe")
        _acf(steamapps, "1361210", "Warhammer 40,000 DARKTIDE")
        assert _launchers(common, _DARKTIDE) == ("steam",)


def test_folder_shared_with_another_app_is_still_the_game():
    with tempfile.TemporaryDirectory() as tmp:
        steamapps = Path(tmp) / "steamapps"
        common = steamapps / "common"
        _touch(common / "Darktide" / "launcher" / "Launcher.exe")
        _acf(steamapps, "1361210", "Darktide")
        _acf(steamapps, "999999", "Darktide")
        assert _launchers(common, _DARKTIDE) == ("steam",)


def main() -> None:
    for check in (
        test_other_steam_app_with_generic_launcher_is_not_the_game,
        test_unmanifested_folder_still_found_by_exe_scan,
        test_own_manifest_still_found,
        test_folder_shared_with_another_app_is_still_the_game,
    ):
        check()
        print(f"ok    {check.__name__}")
    print("ok  installed-game Steam detection")


if __name__ == "__main__":
    main()
