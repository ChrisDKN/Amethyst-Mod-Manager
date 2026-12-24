from __future__ import annotations

import json
import shutil
from pathlib import Path

from Games.Custom.custom_game import RootCustomGame
from Utils.config_paths import get_application_cache_dir
from Utils.deployment import LinkMode
from Utils.diagnostics.crash_reports import mark_reporting_stage, operation_details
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


class _InstallCancelled(Exception):
    """The user closed the file selection; the installer drops the mod."""
    install_cancelled = True


def _selection_path(game_name: str, mod_name: str) -> Path:
    from Utils.config_paths import get_game_config_dir
    return get_game_config_dir(game_name) / "patch_file_selections" / f"{mod_name}.json"


def _saved_rejections(game_name: str, mod_name: str) -> set[str]:
    """Patch files the user left out the last time this mod was installed."""
    try:
        saved = json.loads(_selection_path(game_name, mod_name).read_text("utf-8"))
        return set(saved["offered"]) - set(saved["selected"])
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def _save_selection(game_name: str, mod_name: str, offered, selected) -> None:
    try:
        path = _selection_path(game_name, mod_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {"offered": list(offered), "selected": list(selected)}, indent=2), "utf-8")
    except OSError:
        pass  # the choice is simply not remembered


def _select_patch_files(game_name: str, dest_root: Path, mod_name: str, log_fn,
                        interactive: bool = True) -> None:
    """Let the user mark which patch files of a freshly staged mod to keep.

    An archive often ships alternatives ("choose only one") or optional parts
    as separate patch files. The merge uses every patch file it finds in a
    mod, so the ones the user does not want must not be staged at all. The
    choice is remembered, so reinstalling the mod offers it again.
    """
    from Utils.archives.identify import bare_mod_files
    from Utils.ui import hooks

    dest_root = Path(dest_root)
    files = sorted(
        (p for p in dest_root.rglob("*")
         if p.suffix.lower() in _PATCH_MOD_SUFFIXES and p.is_file()),
        key=lambda p: str(p).lower())
    if len(files) < 2:
        return
    labels = {p.relative_to(dest_root).as_posix(): p for p in files}
    # A file the mod did not have last time starts out marked.
    rejected = _saved_rejections(game_name, mod_name)
    marked = [label for label in labels if label not in rejected] or list(labels)
    if not interactive or not hooks.has_selection_handler():
        # Nobody to ask: a reinstall keeps the earlier choice.
        chosen = marked
        if len(chosen) == len(labels):
            log_fn(f"  {len(files)} patch files in '{mod_name}': keeping all of them.")
            return
    else:
        chosen = hooks.ask_selection(
            title=f"{mod_name} - choose what to install",
            prompt=("This mod has several patch files. Mark the ones to install. "
                    "Alternatives of the same thing should not be installed "
                    "together; parts of one mod should."),
            options=list(labels), selected=marked, log_fn=log_fn)
        if not chosen:
            raise _InstallCancelled("patch file selection cancelled")
        _save_selection(game_name, mod_name, labels, chosen)

    dropped = [p for label, p in labels.items() if label not in set(chosen)]
    for patch in dropped:
        # An older .fbmod has its payloads in archive files beside it.
        for path in bare_mod_files(patch):
            path.unlink(missing_ok=True)
        folder = patch.parent
        while folder != dest_root and not any(folder.iterdir()):
            folder.rmdir()
            folder = folder.parent
    log_fn(f"  Installing {len(chosen)} of {len(files)} patch files:")
    for label in chosen:
        log_fn(f"    {label}")


class DragonAgeInquisition(RootCustomGame):
    def __init__(self) -> None:
        super().__init__(dict(_DEFINITION))

    @property
    def is_custom(self) -> bool:
        return False

    # Patch mods are shown as archives of the resources they replace, so the
    # conflict views tell which mod wins each one. The merge applies mods in
    # priority order, and that is the order conflicts are ranked in.
    archive_name_ordering = False

    @property
    def archive_extensions(self) -> frozenset[str]:
        return frozenset(_PATCH_MOD_SUFFIXES)

    @property
    def archive_plugin_ordering(self) -> bool:
        return False

    @property
    def additional_install_logic(self) -> list:
        return [*super().additional_install_logic, self._select_patch_files]

    def _select_patch_files(self, dest_root, mod_name, log_fn, interactive=True) -> None:
        _select_patch_files(self.name, dest_root, mod_name, log_fn, interactive)

    def deployment_preflight_error(self) -> str | None:
        """Block the deploy when there is no official patch to merge into."""
        layout = self._game_path and self._game_path / "Update" / "Patch" / "Data" / "layout.toc"
        if not layout or layout.is_file() or self._active_profile_dir is None:
            return None
        if not self._patch_mod_files(
                self._active_profile_dir, self.get_effective_mod_staging_path()):
            return None
        return ("Dragon Age: Inquisition's official patch (Update/Patch) is missing, and "
                "mods are merged into it. Update or repair the game, then deploy again.")

    def deploy(self, log_fn=None, mode: LinkMode = LinkMode.HARDLINK,
               profile: str = "default", progress_fn=None) -> None:
        super().deploy(log_fn=log_fn, mode=mode, profile=profile,
                       progress_fn=progress_fn)
        profile_dir = self.get_profile_root() / "profiles" / profile
        self._build_merged_patch(
            profile_dir, self.get_effective_mod_staging_path(),
            log_fn or (lambda _: None), progress_fn)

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

    def _build_merged_patch(self, profile_dir: Path, staging: Path, log,
                            progress_fn=None) -> None:
        from Utils.frostbite.binary import FormatError
        from Utils.frostbite.game import GameData
        from Utils.frostbite.index import GameIndex
        from Utils.frostbite.merge import build_patch
        from Utils.frostbite.mods import check_payloads, read_patch_mod

        files = self._patch_mod_files(profile_dir, staging)
        if not files:
            self._remove_merged_patch(log)
            return

        # Stages and details only go along with a failure that is reported anyway.
        mark_reporting_stage("read_patch_mods")
        mods = []
        for path in files:
            try:
                mod = read_patch_mod(path)
                check_payloads(mod)
            except (FormatError, OSError, ValueError) as exc:
                log(f"WARNING: skipped {path.name}, try downloading it again: {exc}")
                continue
            mods.append(mod)
        formats = [mod.format for mod in mods]
        operation_details(
            patch_mods=len(mods), patch_mods_skipped=len(files) - len(mods),
            daimods=formats.count("daimod"), fbmods=formats.count("fbmod"),
            legacy_fbmods=formats.count("fbmod-legacy"))
        if not mods:
            self._remove_merged_patch(log)
            mark_reporting_stage("deploy_game_files")
            return

        mark_reporting_stage("index_game_data")
        game = GameData(
            self._game_path, ignore_update_folders=(_MERGED_PATCH_FOLDER,))
        for mod in mods:
            if mod.game_profile and mod.game_profile != "DragonAgeInquisition":
                log(f"WARNING: {mod.path.name} was made for "
                    f"{mod.game_profile}, not Dragon Age: Inquisition.")

        operation_details(game_patch_head=int(game.head), game_index_rebuilt=False)

        cache = get_application_cache_dir("frostbite", self.game_id)
        cache.mkdir(parents=True, exist_ok=True)
        log("Reading the game's data index (slow the first time) ...")
        progress = progress_fn or (lambda *_: None)

        def on_index_progress(done: int, total: int) -> None:
            operation_details(game_index_rebuilt=True)
            progress(done, total, "Indexing the game's data (first time only)…")

        index = GameIndex.open(game, cache / "index.sqlite", on_index_progress)
        try:
            unreadable = index.unreadable_bundles()
            operation_details(unreadable_bundles=unreadable)
            if unreadable:
                log(f"WARNING: {unreadable} of the game's bundles could not be read; "
                    "mods changing them may not work.")
            mark_reporting_stage("merge_patch_mods")
            progress(0, 0, "Merging patch mods…")
            log(f"Merging {len(mods)} patch mod(s) into "
                f"Update/{_MERGED_PATCH_FOLDER} ...")
            report = build_patch(game, index, mods, self._merged_patch_dir())
        finally:
            index.close()
        mark_reporting_stage("deploy_game_files")
        for warning in report.warnings:
            log(f"WARNING: {warning}")
        log(f"Merged patch built: {report.resources} resource(s) in "
            f"{report.bundles} bundle(s), patch version {report.version}.")
