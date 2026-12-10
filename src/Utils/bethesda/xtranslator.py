from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from Utils.atomic_write import write_atomic
from Utils.bethesda.staged_plugins import staged_plugins

if TYPE_CHECKING:
    from Games.base_game import BaseGame


APP_DIR = "_xTranslator"
EXE_NAME = "xTranslator.exe"

_GAME_CONFIG = {
    "skyrim": ("Skyrim", "Skyrim"),
    "enderal": ("Skyrim", "Skyrim"),
    "skyrim_se": ("SkyrimSE", "SkyrimSE"),
    "skyrimvr": ("SkyrimSE", "SkyrimSE"),
    "enderalse": ("SkyrimSE", "SkyrimSE"),
    "FalloutNV": ("FalloutNV", "FalloutNV"),
    "Fallout4": ("Fallout4", "Fallout4"),
    "Fallout4VR": ("Fallout4", "Fallout4"),
    "Fallout76": ("Fallout76", "Fallout76"),
    "Starfield": ("Starfield", "Starfield"),
}


def find_xtranslator_exe(game: "BaseGame") -> Path | None:
    from Utils.bethesda.xedit import tool_exe_path
    return tool_exe_path(game, EXE_NAME, APP_DIR)


def workspace_for_game(game: "BaseGame") -> str:
    try:
        return _GAME_CONFIG[game.game_id][0]
    except KeyError as exc:
        raise RuntimeError(
            f"xTranslator is not configured for {game.name}.") from exc


def prefs_folder_for_game(game: "BaseGame") -> str:
    try:
        return _GAME_CONFIG[game.game_id][1]
    except KeyError as exc:
        raise RuntimeError(
            f"xTranslator is not configured for {game.name}.") from exc


def _with_trailing_backslash(path: str) -> str:
    return path.rstrip("\\/") + "\\"


def _set_ini_values(path: Path, values: dict[str, str]) -> None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = b""
    except OSError as exc:
        raise RuntimeError(
            f"xTranslator preferences could not be read: {path}") from exc

    had_bom = raw.startswith(b"\xef\xbb\xbf") or not raw
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise RuntimeError(
            f"xTranslator preferences are not valid UTF-8: {path}") from exc

    newline = "\r\n" if "\r\n" in text or not text else "\n"
    lines = text.splitlines()
    positions: dict[str, int] = {}
    for index, line in enumerate(lines):
        key, separator, _value = line.partition("=")
        if separator:
            positions.setdefault(key.strip().casefold(), index)

    for key, value in values.items():
        index = positions.get(key.casefold())
        line = f"{key}={value}"
        if index is None:
            positions[key.casefold()] = len(lines)
            lines.append(line)
        else:
            lines[index] = line

    payload = (newline.join(lines) + newline).encode("utf-8")
    if had_bom:
        payload = b"\xef\xbb\xbf" + payload
    write_atomic(path, payload)


def configure_paths(exe: Path, game: "BaseGame", wine_data_path: str,
                    wine_plugin_folder: str) -> Path:
    data = _with_trailing_backslash(wine_data_path)
    plugin_folder = _with_trailing_backslash(wine_plugin_folder)
    prefs = (Path(exe).parent / "UserPrefs" / prefs_folder_for_game(game)
             / "prefs.ini")
    _set_ini_values(prefs, {
        "isFirstLaunch2": "0",
        "Game_CacheStringFolder": data + "strings\\",
        "Game_CacheDataFolder": data,
        "Game_FuzDataFolder": data,
        "StringAddonFolder": data + "strings\\",
        "StringsAddonFolder": data + "strings\\",
        "Game_StringCompareFolder": plugin_folder,
        "papyrusPexFolder": data + "scripts\\",
        "EspFolder": plugin_folder,
        "NpcMapFolder": data,
        "BSAFolder": data,
        "TXTFolder": data + "interface\\",
        "EspFolderSaveAs": plugin_folder,
        "EspFolderFixedExport": plugin_folder,
        "EspCompareFolder": plugin_folder,
        "EspBackup": plugin_folder,
    })
    return prefs
