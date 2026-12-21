"""
Utils.launchers.installed
One-pass installed-game detection for the Add Game picker.

The picker needs an installed/not-installed verdict for every known game
(~60-100 with synced custom handlers). The individual finders in
the Steam/Heroic integrations re-enumerate the disk on every call, so calling
them per game made the scan O(picker games x installed games) - minutes on
slow media. Worst offender: the Heroic GOG fallback re-walked entire game
installs recursively for every handler exe that didn't match.

InstalledIndex touches each data source once and answers game_launchers()
from memory:
  - Steam: appmanifest_*.acf parsed once per library, plus a memoized
    directory-listing cache over steamapps/common - each directory is
    scandir'd at most once across the whole scan, no matter how many games
    probe it.
  - Heroic: Epic/GOG/sideload manifests parsed once. GOG entries with no
    stored executable get their install tree walked once (not once per
    handler exe) into a filename index.
  - Non-Steam shortcuts: every account's binary shortcuts.vdf parsed once
    into an exe index.
  - Lutris: database and YAML read once, with cached installation searches
    when its launch target differs from the real game executable.

Detection semantics mirror the old per-game finder calls: games with a Steam
ID use the manifest first and then an exe search across Steam libraries;
non-Steam games skip Steam matching. Heroic app names and bare exe matching
follow. Launcher lookups are case-insensitive on names. Unmatched games can
provide a bounded standalone-install lookup.

No UI, no game-specific knowledge.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from Utils.launchers.steam import find_steam_libraries, _parse_acf_installdir
from Utils.launchers.heroic import (
    _find_heroic_config_roots, _load_epic_installed, _load_gog_installed,
    _load_sideload_installed, _sideload_game_root, _stored_exe_matches,
)

_ACF_ID_RE = re.compile(r"appmanifest_(\d+)\.acf$")


def _exe_parts(exe_name: str) -> list[str]:
    """Lowercase path segments of an exe name ('bin/x64/Game.exe' or bare)."""
    return [p for p in exe_name.replace("\\", "/").lower().split("/") if p]


def _tail_matches(stored_index: list[list[str]], exe_name: str) -> bool:
    """True if any entry of *stored_index* ends with *exe_name*'s segments.

    Matching mirrors find_lutris_game_info_by_exe: a bare handler name matches
    on filename; a multi-segment name must match segment-for-segment at the
    tail (same rule as _stored_exe_matches), since generic names like
    Launcher.exe collide across games.
    """
    rel_parts = _exe_parts(exe_name)
    if not rel_parts:
        return False
    for stored_parts in stored_index:
        if len(rel_parts) > 1:
            if (len(stored_parts) >= len(rel_parts)
                    and stored_parts[-len(rel_parts):] == rel_parts):
                return True
        elif stored_parts and stored_parts[-1] == rel_parts[0]:
            return True
    return False


class InstalledIndex:
    """Build once (worker thread), then query detected launchers per game."""

    def __init__(self, log=None):
        self._log = log or (lambda msg: None)
        # dir path (str) -> {lowercase name: (actual name, is_file)}
        self._listings: dict[str, dict[str, tuple[str, bool]]] = {}
        # GOG install path (str) -> {lowercase filename: [relative part tuples]}
        self._gog_walks: dict[str, dict[str, list[tuple[str, ...]]]] = {}
        self._build_steam()
        self._build_shortcuts()
        self._build_heroic()
        self._build_lutris()
        self._build_faugus()
        self._build_bottles()
        from amethyst_plugins.launchers import list_entries
        self._plugin_entries = list_entries(log=self._log)["entries"]

    @property
    def provider_badges(self) -> dict[str, tuple[str, str | None]]:
        return {entry["provider_id"]: (entry["provider_label"], entry["provider_icon"])
                for entry in self._plugin_entries}

    # ------------------------------------------------------------------
    # Steam
    # ------------------------------------------------------------------

    def _build_steam(self) -> None:
        try:
            libraries = find_steam_libraries()
        except Exception as exc:
            self._log(f"find_steam_libraries failed, continuing with none: {exc}")
            libraries = []

        # Every <library>/steamapps/common/<GameDir>, listed once each.
        self._steam_game_dirs: list[Path] = []
        # steam_id -> [game dirs from appmanifest installdir], across libraries.
        self._acf_dirs: dict[str, list[Path]] = {}
        # game dir -> steam ids whose appmanifest installs there.
        self._acf_dir_owners: dict[Path, set[str]] = {}

        for common in libraries:
            for low, (name, is_file) in self._listing(common).items():
                if not is_file:
                    self._steam_game_dirs.append(common / name)
            steamapps = common.parent
            try:
                acf_files = list(steamapps.glob("appmanifest_*.acf"))
            except OSError:
                acf_files = []
            for acf in acf_files:
                m = _ACF_ID_RE.match(acf.name)
                if not m:
                    continue
                installdir = _parse_acf_installdir(acf)
                if not installdir:
                    continue
                game_dir = common / installdir
                if game_dir.is_dir():
                    self._acf_dirs.setdefault(m.group(1), []).append(game_dir)
                    self._acf_dir_owners.setdefault(game_dir, set()).add(m.group(1))

    def _listing(self, path: Path) -> dict[str, tuple[str, bool]]:
        """Memoized scandir: lowercase name -> (actual name, is_file)."""
        key = str(path)
        cached = self._listings.get(key)
        if cached is None:
            cached = {}
            try:
                with os.scandir(path) as it:
                    for entry in it:
                        try:
                            is_file = entry.is_file()
                        except OSError:
                            is_file = False
                        cached[entry.name.lower()] = (entry.name, is_file)
            except OSError:
                pass
            self._listings[key] = cached
        return cached

    def _exe_in_dir(self, game_dir: Path, exe_name: str) -> bool:
        """Case-insensitive check that exe_name (may contain subdirs) exists
        as a file under game_dir. Only descends directories a lookup actually
        names, each listed at most once (memoized)."""
        parts = _exe_parts(exe_name)
        if not parts:
            return False
        cur = game_dir
        for i, part in enumerate(parts):
            hit = self._listing(cur).get(part)
            if hit is None:
                return False
            name, is_file = hit
            if i == len(parts) - 1:
                return is_file
            if is_file:
                return False
            cur = cur / name
        return False

    # ------------------------------------------------------------------
    # Non-Steam shortcuts
    # ------------------------------------------------------------------

    def _build_shortcuts(self) -> None:
        # Per non-Steam shortcut: lowercase path segments of its target exe,
        # read from every account's shortcuts.vdf in a single pass (same shape
        # as the Lutris/Faugus indexes below).
        self._shortcut_exes: list[list[str]] = []
        try:
            from Utils.launchers.steam_shortcuts import build_installed_exe_index
            self._shortcut_exes = build_installed_exe_index()
        except Exception as exc:
            self._log(f"steam shortcut index build failed, continuing with none: {exc}")
            self._shortcut_exes = []

    def _shortcuts_by_exe(self, exe_name: str) -> bool:
        """True if any non-Steam shortcut's exe tail matches exe_name (same
        rules as _lutris_by_exe)."""
        return _tail_matches(self._shortcut_exes, exe_name)

    # ------------------------------------------------------------------
    # Heroic
    # ------------------------------------------------------------------

    def _build_heroic(self) -> None:
        # Epic app names with an existing install dir (exact-case, like
        # _find_epic_game's installed.get(app_name)).
        self._epic_ok_names: set[str] = set()
        # Stored executables of installed Epic games, for exe matching.
        self._epic_exes: list[str] = []
        # GOG product ids (lowercase) with an existing install dir.
        self._gog_ok_ids: set[str] = set()
        # (stored_exe or "", install_path) of installed GOG games.
        self._gog_exes: list[tuple[str, Path]] = []
        # Stored executables of sideloaded apps.
        self._sideload_exes: list[str] = []

        try:
            roots = _find_heroic_config_roots()
        except Exception as exc:
            self._log(f"heroic config lookup failed, continuing with none: {exc}")
            roots = []

        for root in roots:
            for app_name, entry in _load_epic_installed(root).items():
                if not isinstance(entry, dict):
                    continue
                install_path = entry.get("install_path", "")
                if not install_path or not Path(install_path).is_dir():
                    continue
                self._epic_ok_names.add(str(app_name))
                stored_exe = entry.get("executable", "")
                if stored_exe:
                    self._epic_exes.append(stored_exe)

            for entry in _load_gog_installed(root):
                if not isinstance(entry, dict):
                    continue
                install_path_raw = entry.get("install_path", entry.get("path", ""))
                if not install_path_raw:
                    continue
                install_path = Path(install_path_raw)
                if not install_path.is_dir():
                    continue
                app_id = str(entry.get("appName") or entry.get("app_name") or "")
                if app_id:
                    self._gog_ok_ids.add(app_id.lower())
                stored_exe = entry.get("executable", "") or entry.get("exe", "")
                self._gog_exes.append((stored_exe, install_path))

            for entry in _load_sideload_installed(root):
                if not isinstance(entry, dict):
                    continue
                install = entry.get("install") or {}
                stored_exe = (install.get("executable", "")
                              if isinstance(install, dict) else "")
                if stored_exe:
                    self._sideload_exes.append(stored_exe)

    def _gog_walk_index(self, install_path: Path) -> dict[str, list[tuple[str, ...]]]:
        """Walk a GOG install once (memoized): lowercase filename -> relative
        lowercase part tuples. Only built for entries with no stored exe."""
        key = str(install_path)
        index = self._gog_walks.get(key)
        if index is None:
            self._log(f"indexing GOG install with no stored executable: {install_path}")
            index = {}
            try:
                for dirpath, _dirnames, filenames in os.walk(install_path):
                    rel = os.path.relpath(dirpath, str(install_path))
                    rel_parts = (() if rel == "." else
                                 tuple(rel.lower().split(os.sep)))
                    for fn in filenames:
                        low = fn.lower()
                        index.setdefault(low, []).append(rel_parts + (low,))
            except OSError:
                pass
            self._gog_walks[key] = index
        return index

    def _heroic_by_app_names(self, app_names: list[str]) -> bool:
        if any(str(n) in self._epic_ok_names for n in app_names):
            return True
        lower = {str(n).lower() for n in app_names}
        return bool(lower & self._gog_ok_ids)

    def _heroic_by_exe(self, exe_name: str) -> bool:
        rel_parts = _exe_parts(exe_name)
        if not rel_parts:
            return False
        exe_lower = rel_parts[-1]

        for stored_exe in self._epic_exes:
            if _stored_exe_matches(stored_exe, rel_parts):
                return True

        for stored_exe, install_path in self._gog_exes:
            if stored_exe:
                if _stored_exe_matches(stored_exe, rel_parts):
                    return True
            else:
                hits = self._gog_walk_index(install_path).get(exe_lower)
                if hits and (len(rel_parts) == 1 or any(
                        t[-len(rel_parts):] == tuple(rel_parts) for t in hits)):
                    return True

        for stored_exe in self._sideload_exes:
            if (_stored_exe_matches(stored_exe, rel_parts)
                    and _sideload_game_root(stored_exe, exe_name)):
                return True

        return False

    # ------------------------------------------------------------------
    # Lutris
    # ------------------------------------------------------------------

    def _build_lutris(self) -> None:
        self._lutris_index = None
        try:
            from Utils.launchers.lutris import LutrisInstalledIndex
            self._lutris_index = LutrisInstalledIndex()
        except Exception as exc:
            self._log(f"lutris index build failed, continuing with none: {exc}")

    def _lutris_by_exe(self, exe_name: str) -> bool:
        return bool(self._lutris_index and self._lutris_index.has_exe(exe_name))

    # ------------------------------------------------------------------
    # Faugus
    # ------------------------------------------------------------------

    def _build_faugus(self) -> None:
        # Per Faugus game: lowercase path segments of its configured exe,
        # read from games.json in a single pass.
        self._faugus_exes: list[list[str]] = []
        try:
            from Utils.launchers.faugus import build_installed_exe_index
            self._faugus_exes = build_installed_exe_index()
        except Exception as exc:
            self._log(f"faugus index build failed, continuing with none: {exc}")
            self._faugus_exes = []

    def _faugus_by_exe(self, exe_name: str) -> bool:
        """True if any Faugus game's exe tail matches exe_name."""
        return _tail_matches(self._faugus_exes, exe_name)

    def _build_bottles(self) -> None:
        self._bottles_exes: list[list[str]] = []
        try:
            from Utils.launchers.bottles import build_installed_exe_index
            self._bottles_exes = build_installed_exe_index()
        except Exception as exc:
            self._log(f"bottles index build failed, continuing with none: {exc}")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def game_installed(self, game) -> bool:
        return bool(self.game_launchers(game))

    def game_launchers(self, game) -> tuple[str, ...]:
        """Return matching launchers, or 'standalone' for a validated local install."""
        if getattr(game, "install_required_paths", ()):
            from Utils.games.installations import discover_installations

            return tuple(dict.fromkeys(
                ("plugin:" + row["provider_id"] if row["source"] == "plugin"
                 else "steam" if row["source"] == "shortcut" else row["source"])
                for row in discover_installations(
                    game, log_fn=self._log, plugin_entries=self._plugin_entries)))
        launchers = []
        exe_name = getattr(game, "exe_name", "") or ""
        all_exe = [e for e in
                   ([exe_name] + list(getattr(game, "exe_name_alts", []) or []))
                   if e]
        steam_id = str(getattr(game, "steam_id", "") or "")

        steam_found = bool(steam_id and exe_name and any(
            self._exe_in_dir(game_dir, exe_name)
            for game_dir in self._acf_dirs.get(steam_id, ())))
        if not steam_found and steam_id:
            # The exe scan is for installs without a manifest for this game;
            # a folder owned by another Steam app is never this game (generic
            # names like launcher/Launcher.exe collide across games).
            own_ids = {steam_id, *map(str, getattr(game, "alt_steam_ids", []) or [])}
            steam_found = any(self._exe_in_dir(game_dir, exe)
                              for exe in all_exe
                              for game_dir in self._steam_game_dirs
                              if not (self._acf_dir_owners.get(game_dir, set())
                                      - own_ids))
        if steam_found or any(self._shortcuts_by_exe(exe) for exe in all_exe):
            launchers.append("steam")

        # Declared app names are authoritative for Heroic - when set, the exe
        # scan is skipped: generic launcher names collide across games
        # (FalloutLauncher.exe = both Fallout 3 GOTY and classic Fallout).
        heroic_names = list(getattr(game, "heroic_app_names", []) or [])
        if heroic_names:
            heroic_found = self._heroic_by_app_names(heroic_names)
        else:
            heroic_found = any(self._heroic_by_exe(
                exe.replace("\\", "/").rsplit("/", 1)[-1]) for exe in all_exe)
        if heroic_found:
            launchers.append("heroic")

        if any(self._lutris_by_exe(exe) for exe in all_exe):
            launchers.append("lutris")

        if any(self._faugus_by_exe(exe) for exe in all_exe):
            launchers.append("faugus")

        if any(_tail_matches(self._bottles_exes, exe) for exe in all_exe):
            launchers.append("bottles")

        from amethyst_plugins.launchers import matches
        launchers.extend(dict.fromkeys(
            "plugin:" + entry["provider_id"] for entry in self._plugin_entries if matches(game, entry)))
        if not launchers:
            detect = getattr(game, "detect_standalone_install", None)
            if callable(detect) and detect() is not None:
                launchers.append("standalone")

        return tuple(launchers)
