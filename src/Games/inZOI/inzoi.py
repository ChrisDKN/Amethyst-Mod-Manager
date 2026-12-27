"""Game handler for inZOI (Unreal Engine 5, project name "BlueClient").

Two kinds of mods exist:

  Official (ModKit / ModScript): a folder containing ``mod_manifest.json``.
      -> <prefix>/drive_c/users/steamuser/Documents/inZOI/Mods/<Folder>/
      The whole folder must stay together: the manifest lists checksums of the
      other files, and the paks inside must NOT be moved to ``~mods``.

  Classic pak mods: loose .pak/.ucas/.utoc files.
      -> <game>/BlueClient/Content/Paks/~mods/   (UE5Game's default rules)
      These need a community mod enabler (dsound.dll + bitfix/), which goes to
      <game>/BlueClient/Binaries/Win64/.

Engine.ini tweaks go to the game's config folder in the prefix:
      <prefix>/drive_c/users/steamuser/AppData/Local/BlueClient/Saved/Config/Windows/
"""

from __future__ import annotations

import json
from itertools import chain, count
from pathlib import Path

from Games.ue5_game import UE5Game, UE5Rule
from Utils.config_paths import get_profiles_dir
from Utils.deployment import CustomRule

_MANIFEST = "mod_manifest.json"
_PROJECT_DIR = "BlueClient"
_DOCUMENTS = "drive_c/users/steamuser/Documents/inZOI"
_MODS_DIR = f"{_DOCUMENTS}/Mods"
_CONFIG_DIR = f"drive_c/users/steamuser/AppData/Local/{_PROJECT_DIR}/Saved/Config/Windows"
_STRIP_PREFIXES = frozenset({"inzoi", "blueclient"})


def _manifest_in(folder: Path) -> Path | None:
    """The folder's own manifest, matched case-insensitively."""
    return next((f for f in folder.iterdir()
                 if f.name.casefold() == _MANIFEST and f.is_file()), None)


def _free_name(root: Path, *candidates: str) -> str:
    """First candidate (then numbered variants of it) usable as a folder in *root*."""
    taken = {child.name.casefold() for child in root.iterdir()} | _STRIP_PREFIXES
    numbered = (f"{candidates[0]}_{n}" for n in count(2))
    return next(name for name in chain(candidates, numbered)
                if name.casefold() not in taken)


def _mod_folders(root: Path) -> list[Path]:
    """Topmost folders below *root* that contain a manifest."""
    found: list[Path] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.is_symlink():
            continue
        if _manifest_in(child):
            found.append(child)
        else:
            found.extend(_mod_folders(child))
    return found


class InZOI(UE5Game):

    # -- Identity -----------------------------------------------------------

    @property
    def name(self) -> str:
        return "inZOI"

    @property
    def game_id(self) -> str:
        return "inzoi"

    @property
    def exe_name(self) -> str:
        return f"{_PROJECT_DIR}/Binaries/Win64/inZOI-Win64-Shipping.exe"

    @property
    def exe_name_alts(self) -> list[str]:
        return ["inZOI.exe"]

    @property
    def steam_id(self) -> str:
        return "2456740"

    @property
    def nexus_game_domain(self) -> str:
        return "inzoi"

    # -- Paths --------------------------------------------------------------

    extra_open_locations = (
        ("inZOI Mods", "{prefix}/" + _MODS_DIR),
        ("inZOI Documents", "{prefix}/" + _DOCUMENTS),
    )

    def get_game_path(self) -> Path | None:
        """The UE5 project root (<install>/BlueClient)."""
        if self._game_path is None:
            return None
        project = self._game_path / _PROJECT_DIR
        return project if project.is_dir() else self._game_path

    def get_mod_staging_path(self) -> Path:
        if self._staging_path is not None:
            return self._staging_path / "mods"
        return get_profiles_dir() / self.name / "mods"

    def get_hardlink_deploy_targets(self) -> list[tuple[str, Path | None]]:
        return [*super().get_hardlink_deploy_targets(),
                ("Proton prefix", self.get_prefix_path())]

    # -- Routing ------------------------------------------------------------

    @property
    def custom_routing_rules(self) -> list[CustomRule]:
        # Evaluated before all UE5 rules. include_siblings moves the complete
        # top-level folder, so its paks never reach the ~mods rule.
        return [CustomRule(rule_id="inzoi:official-mods", dest=_MODS_DIR,
                           filenames=[_MANIFEST], include_siblings=True,
                           to_prefix=True),
                CustomRule(rule_id="inzoi:engine-ini", dest=_CONFIG_DIR,
                           filenames=["Engine.ini"], flatten=True,
                           to_prefix=True)]

    @property
    def _ue5_pre_passthrough_rules(self) -> list[UE5Rule]:
        return [UE5Rule(dest="Binaries/Win64", folder_anywhere="bitfix",
                        flatten=True)]

    @property
    def _ue5_post_passthrough_rules(self) -> list[UE5Rule]:
        # .ini files are the settings of the .dll/.asi they ship with.
        return [UE5Rule(dest="Binaries/Win64",
                        extensions=[".dll", ".asi", ".ini"], flatten=True)]

    @property
    def wine_dll_overrides(self) -> dict[str, str]:
        # Used by the mod enabler; falls back to Wine's own dsound without it.
        return {"dsound": "native,builtin"}

    @property
    def excluded_loose_filenames(self) -> set[str]:
        # Only files at the archive's top level. Files inside a mod folder are
        # always deployed, since the manifest may reference them.
        return {"*.txt", "*.md", "*.html", "*.url", "*.png", "*.jpg",
                "*.jpeg", "*.webp"}

    # -- Install layout -----------------------------------------------------
    # Every official mod needs its own top-level folder in staging. Otherwise
    # all manifests would share one path and only one mod would be deployed.

    @property
    def mod_folder_strip_prefixes(self) -> set[str]:
        return set(_STRIP_PREFIXES)

    @property
    def mod_staging_requires_subdir(self) -> bool:
        return True

    @property
    def mod_staging_wrap_signals(self) -> tuple[set[str], set[str]]:
        return ({_MANIFEST}, set())

    @staticmethod
    def mod_staging_wrap_subdir_name(mod_dir: Path) -> str:
        """Folder name for a mod packed without one: its ``ProjectName``."""
        try:
            # ModKit writes the manifest with a UTF-8 BOM.
            data = json.loads(_manifest_in(mod_dir).read_text(encoding="utf-8-sig"))
            name = data["ProjectName"].strip()
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            name = ""
        if not name or name.startswith(".") or "\\" in name or Path(name).name != name:
            name = mod_dir.name
        return _free_name(mod_dir, name, mod_dir.name)

    @property
    def additional_install_logic(self) -> list:
        return [self._lift_nested_mods]

    @staticmethod
    def _lift_nested_mods(mod_dir: Path, _name: str, log_fn) -> None:
        """Turn ``Wrapper/.../<Mod>/mod_manifest.json`` into ``<Mod>/...``."""
        if _manifest_in(mod_dir):
            return
        # Free the name of a wrapper that is called the same as the mod inside it.
        for wrapper in {mod_dir / folder.relative_to(mod_dir).parts[0]
                        for folder in _mod_folders(mod_dir)
                        if folder.parent != mod_dir and folder.name.casefold()
                        == folder.relative_to(mod_dir).parts[0].casefold()}:
            wrapper.rename(mod_dir / _free_name(mod_dir, f"{wrapper.name}_wrapper"))
        for folder in _mod_folders(mod_dir):
            if folder.parent == mod_dir:
                continue
            target = mod_dir / folder.name
            if target.exists():
                log_fn(f"inZOI: '{folder.relative_to(mod_dir)}' was left in place, "
                       f"because '{folder.name}' already exists in this mod.")
                continue
            parent = folder.parent
            folder.rename(target)
            log_fn(f"inZOI: moved mod folder '{folder.name}' to the top level.")
            while parent != mod_dir and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
