"""Dressmaker game handler."""

from Games.BepInEx.bepinex_base import BepInExBase
from Utils.deployment import CustomRule
from Utils.games.install_rules import InstallRule


class Dressmaker(BepInExBase):
    @property
    def name(self) -> str:
        return "Dressmaker"

    @property
    def game_id(self) -> str:
        return "dressmaker"

    @property
    def exe_name(self) -> str:
        return "Dressmaker.exe"

    @property
    def steam_id(self) -> str:
        return "4019220"

    @property
    def nexus_game_domain(self) -> str:
        return "dressmaker"

    @property
    def mods_dir(self) -> str:
        return "Mods"

    @property
    def frameworks(self) -> dict[str, tuple[str, ...]]:
        return {"Yuuma's Dressmaker ModLoader": ("BepInEx/plugins/DressmakerMods.dll",)}

    @property
    def mod_folder_strip_prefixes(self) -> set[str]:
        return super().mod_folder_strip_prefixes - {"bepinex", "plugins"}

    @property
    def mod_required_top_level_folders(self) -> set[str]:
        return super().mod_required_top_level_folders | {self.mods_dir.lower()}

    @property
    def custom_install_rules(self) -> list[InstallRule]:
        return [
            InstallRule(rule_id="dressmaker:preserve-install-folders", dest="",
                        folders=["BepInEx", self.mods_dir], loose_only=True),
            InstallRule(rule_id="dressmaker:wrap-content-pack",
                        dest="<modname>", filenames=["mod.json"],
                        loose_only=True, include_siblings=True),
        ]

    @property
    def custom_routing_rules(self) -> list[CustomRule]:
        return [
            CustomRule(rule_id="dressmaker:root-folders", dest="",
                       folders=["BepInEx", self.mods_dir], loose_only=True),
            *super().custom_routing_rules,
            CustomRule(rule_id="dressmaker:content-pack", dest=self.mods_dir,
                       filenames=["mod.json"], include_siblings=True),
            CustomRule(rule_id="dressmaker:plugins", dest="BepInEx/plugins",
                       extensions=[".dll"], filenames=["DressmakerMods-ufbx-LICENSE"],
                       include_siblings=True),
        ]

    @property
    def conflict_ignore_filenames(self) -> set[str]:
        return (
            super().conflict_ignore_filenames - {"icon.png", "manifest.json"}
            | {"bepinex-license"}
        )

    @property
    def conflict_ignore_foldernames(self) -> set[str]:
        return super().conflict_ignore_foldernames | {"licenses", "referencesformodding"}

    @property
    def excluded_loose_filenames(self) -> set[str]:
        return super().excluded_loose_filenames | {"*.txt", "*.png", "manifest.json"}
