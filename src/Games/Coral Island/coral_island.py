from Games.Custom.custom_game import Ue5CustomGame


_DEFINITION = {
    "name": "Coral Island",
    "game_id": "coral_island",
    "exe_name": "ProjectCoral/Binaries/Win64/ProjectCoral-Win64-Shipping.exe",
    "deploy_type": "ue5",
    "mod_data_path": "ProjectCoral",
    "steam_id": "1158160",
    "nexus_game_domain": "coralisland",
    "auto_install_deps": ["vcredist"],
    "mod_folder_strip_prefixes": ["ProjectCoral", "Content", "Paks", "~mods", "Binaries", "Win64"],
    "conflict_ignore_filenames": ["LICENSE", "*.md", "*.ct"],
    "excluded_loose_filenames": ["*.txt", "*.exe"],
    "restore_before_deploy": True,
    "normalize_folder_case": True,
    "filemap_casing": "upper",
    "wine_dll_overrides": {"dwmapi": "native,builtin"},
    "custom_frameworks": {"UE4SS": "Binaries/Win64/dwmapi.dll"},
    "custom_routing_rules": [
        {"dest": "Content/Splash", "filenames": ["Splash.bmp"], "flatten": True},
        {"dest": "Content/Paks", "folders": ["LogicMods"], "flatten": True},
        {"dest": "Binaries/Win64", "folders": ["ue4ss"], "flatten": True},
        {
            "dest": "Content/Paks/~mods",
            "extensions": [".pak"],
            "companion_extensions": [".ucas", ".utoc", ".sig"],
            "include_siblings": True,
        },
        {
            "dest": "Binaries/Win64",
            "extensions": [".asi"],
            "companion_extensions": [".ini"],
        },
        {
            "dest": "Binaries/Win64/ue4ss",
            "folders": ["Mods"],
            "loose_only": True,
            "rule_id": "user:38f1816c67b6404096a692f76053754f",
        },
        {
            "dest": "Binaries/Win64/ue4ss/Mods",
            "folders": ["scripts", "dlls"],
            "include_siblings": True,
            "rule_id": "legacy:51a1364ff7a2ec2d4f3b",
        },
        {
            "dest": "Content",
            "folders": ["Movies"],
            "loose_only": True,
            "rule_id": "user:d11c3b99737140f8b11b2ff8561e349b",
        },
        {"dest": "Content/Movies", "extensions": [".mp4"], "include_siblings": True},
        {
            "dest": "Binaries/Win64/ue4ss/Mods",
            "filenames": ["enabled.txt"],
            "include_siblings": True,
        },
        {
            "dest": "Binaries/Win64/ue4ss/Mods",
            "folders": ["dlls"],
            "include_siblings": True,
        },
        {"dest": "Binaries/Win64/ue4ss/Mods", "filenames": ["mods.txt"], "flatten": True},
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
