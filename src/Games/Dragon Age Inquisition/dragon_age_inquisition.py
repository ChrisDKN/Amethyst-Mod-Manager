from __future__ import annotations

import shutil
from pathlib import Path

from Games.Custom.custom_game import RootCustomGame
from Utils.config_paths import get_application_cache_dir
from Utils.deployment import LinkMode
from Utils.mods.modlist import read_modlist


# Frostbite mods are patches, not loose overrides: .fbmod (Frosty) and .daimod
# (DAI Mod Manager) are merged into a patch layer beside the official one. The
# game loads the layer whose package.mft has the highest version, so nothing
# of the game's own is changed and no launch argument is needed.
_MERGED_PATCH_FOLDER = "Patch_Amethyst"
_PATCH_MOD_SUFFIXES = (".fbmod", ".daimod")

_DEFINITION = {
    "name": "Dragon Age: Inquisition",
    "game_id": "dragon_age_inquisition",
    "exe_name": "DragonAgeInquisition.exe",
    "deploy_type": "root",
    "mod_data_path": "",
    "steam_id": "1222690",
    "nexus_game_domain": "dragonageinquisition",
    # Patch mods are read from staging by the merge and never placed in the
    # game folder. Large Frosty mods keep payloads in .archive files beside
    # the .fbmod.
    "conflict_ignore_filenames": [
        "*read*me*.txt", "*.md", "*.pdf", "*.fbmod", "*.daimod", "*.archive",
    ],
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

    def deploy(self, log_fn=None, mode: LinkMode = LinkMode.HARDLINK,
               profile: str = "default", progress_fn=None) -> None:
        super().deploy(log_fn=log_fn, mode=mode, profile=profile,
                       progress_fn=progress_fn)
        profile_dir = self.get_profile_root() / "profiles" / profile
        self._build_merged_patch(
            profile_dir, self.get_effective_mod_staging_path(),
            log_fn or (lambda _: None))

    def restore(self, log_fn=None, progress_fn=None) -> None:
        super().restore(log_fn=log_fn, progress_fn=progress_fn)
        self._remove_merged_patch(log_fn or (lambda _: None))

    def _merged_patch_dir(self) -> Path:
        return self._game_path / "Update" / _MERGED_PATCH_FOLDER

    def _remove_merged_patch(self, log) -> None:
        if self._game_path is None:
            return
        target = self._merged_patch_dir()
        for path in (target, target.with_name(target.name + ".tmp")):
            if path.is_dir():
                shutil.rmtree(path)
                log(f"Removed merged patch: {path.name}")

    def _patch_mod_files(self, profile_dir: Path, staging: Path) -> list[Path]:
        """Patch mod files of the enabled mods, lowest priority first."""
        files: list[Path] = []
        entries = read_modlist(profile_dir / "modlist.txt")
        # modlist.txt has the highest priority first; the merge lets the last
        # mod win.
        for entry in reversed(entries):
            if not entry.enabled or entry.is_separator or entry.is_group_header:
                continue
            mod_dir = staging / entry.name
            if not mod_dir.is_dir():
                continue
            files.extend(sorted(
                (p for p in mod_dir.rglob("*")
                 if p.suffix.lower() in _PATCH_MOD_SUFFIXES and p.is_file()),
                key=lambda p: str(p).lower()))
        return files

    def _build_merged_patch(self, profile_dir: Path, staging: Path, log) -> None:
        from Utils.frostbite.binary import FormatError
        from Utils.frostbite.game import GameData
        from Utils.frostbite.index import GameIndex
        from Utils.frostbite.merge import build_patch
        from Utils.frostbite.mods import read_patch_mod

        files = self._patch_mod_files(profile_dir, staging)
        if not files:
            self._remove_merged_patch(log)
            return

        mods = []
        for path in files:
            try:
                mods.append(read_patch_mod(path))
            except (FormatError, OSError, ValueError) as exc:
                log(f"WARNING: skipped {path.name}: {exc}")
        if not mods:
            self._remove_merged_patch(log)
            return

        game = GameData(
            self._game_path, ignore_update_folders=(_MERGED_PATCH_FOLDER,))
        for mod in mods:
            if mod.game_profile and mod.game_profile != "DragonAgeInquisition":
                log(f"WARNING: {mod.path.name} was made for "
                    f"{mod.game_profile}, not Dragon Age: Inquisition.")

        cache = get_application_cache_dir("frostbite", self.game_id)
        cache.mkdir(parents=True, exist_ok=True)
        log("Reading the game's data index (slow the first time) ...")
        index = GameIndex.open(game, cache / "index.sqlite")
        try:
            log(f"Merging {len(mods)} patch mod(s) into "
                f"Update/{_MERGED_PATCH_FOLDER} ...")
            report = build_patch(game, index, mods, self._merged_patch_dir())
        finally:
            index.close()
        for warning in report.warnings:
            log(f"WARNING: {warning}")
        log(f"Merged patch built: {report.resources} resource(s) in "
            f"{report.bundles} bundle(s), patch version {report.version}.")
