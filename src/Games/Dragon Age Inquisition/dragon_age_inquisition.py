from __future__ import annotations

from Games.Custom.custom_game import RootCustomGame
from Utils.deployment import CustomRule


# Frostbite mods are patches, not loose overrides: .fbmod (Frosty) and .daimod
# (DAI Mod Manager) have to be merged into a patch layer before the game sees
# them. Until that merge exists they are only collected in this folder.
_PATCH_MOD_DIR = "Mods"
# Large Frosty mods ship their payload in numbered .archive files next to the .fbmod.
_PATCH_MOD_EXTENSIONS = [".fbmod", ".daimod", ".archive"]

_DEFINITION = {
    "name": "Dragon Age: Inquisition",
    "game_id": "dragon_age_inquisition",
    "exe_name": "DragonAgeInquisition.exe",
    "deploy_type": "root",
    "mod_data_path": "",
    "steam_id": "1222690",
    "nexus_game_domain": "dragonageinquisition",
    "conflict_ignore_filenames": ["*read*me*.txt", "*.md", "*.pdf"],
    "mod_required_file_types": [".fbmod", ".daimod"],
    "mod_install_as_is_if_no_match": True,
    "restore_before_deploy": True,
    "restore_whitelist": [],
    "custom_frameworks": {},
    "editable": False,
}


class DragonAgeInquisition(RootCustomGame):
    def __init__(self) -> None:
        super().__init__(dict(_DEFINITION))

    @property
    def is_custom(self) -> bool:
        return False

    @property
    def custom_routing_rules(self) -> list[CustomRule]:
        return [CustomRule(dest=_PATCH_MOD_DIR, extensions=_PATCH_MOD_EXTENSIONS)]
