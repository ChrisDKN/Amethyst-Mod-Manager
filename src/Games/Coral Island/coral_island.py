"""Coral Island handler."""

from Games.Custom.custom_game import Ue5CustomGame


_DEFINITION = {
    "name": "Coral Island",
    "game_id": "coral_island",
    "exe_name": "ProjectCoral.exe",
    "exe_name_alts": ["ProjectCoral/Binaries/Win64/ProjectCoral-Win64-Shipping.exe"],
    "deploy_type": "ue5",
    "mod_data_path": "ProjectCoral",
    "steam_id": "1158160",
    "nexus_game_domain": "coralisland",
    "conflict_ignore_filenames": ["readme*.txt", "changelog*.txt", "*.md"],
    "wine_dll_overrides": {"dwmapi": "native,builtin"},
    "custom_frameworks": {"UE4SS": "Binaries/Win64/dwmapi.dll"},
    "custom_routing_rules": [
        {"dest": "Binaries/Win64", "folders": ["Mods", "UE4SS_Signatures"], "flatten": True},
        {
            "dest": "Binaries/Win64",
            "filenames": ["dwmapi.dll", "UE4SS.dll", "UE4SS-settings.ini", "imgui.ini"],
            "flatten": True,
        },
    ],
    "editable": False,
}


class CoralIsland(Ue5CustomGame):
    def __init__(self) -> None:
        super().__init__(dict(_DEFINITION))

    @property
    def is_custom(self) -> bool:
        return False

    @property
    def default_launch_args(self) -> list[str]:
        # Without it the game skips unsigned paks.
        return ["-fileopenlog"]
