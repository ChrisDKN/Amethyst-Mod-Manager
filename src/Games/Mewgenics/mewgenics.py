"""
mewgenics.py
Game handler for Mewgenics.

Mod structure:
  The game uses resources.gpak in the game root. Deploy unpacks it to
  Unpacked/, undoes the previous deploy, backs up the vanilla files the mods
  replace to vanilla_backup/, merges the mod files, repacks to resources.gpak,
  then removes Unpacked/. mewgenics_gpak_state.json records the merged files.

  Restore: unpack → remove the recorded files from Unpacked → put their
  originals back from vanilla_backup/ → repack → remove Unpacked.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from Games.base_game import BaseGame, WizardTool
from Utils.atomic_write import write_atomic_text
from Utils.config_paths import get_profiles_dir
from Utils.deployment import (
    LinkMode,
    deploy_filemap,
    load_per_mod_strip_prefixes,
    load_separator_deploy_paths,
    expand_separator_deploy_paths,
    cleanup_custom_deploy_dirs,
)
from Utils.mods.modlist import read_modlist

_PROFILES_DIR = get_profiles_dir()

_RESOURCES_GPAK = "resources.gpak"
_UNPACKED_DIR = "Unpacked"
_VANILLA_BACKUP_DIR = "vanilla_backup"
# {"files": {path in the archive: [sha256 of the merged file]}}
_STATE_FILE = "mewgenics_gpak_state.json"


def _digest(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _copy_into(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


class Mewgenics(BaseGame):

    # Mewgenics repacks archives, so it deploys by copying only (no symlink/
    # hardlink) - preserve "copy" and fall back to it for unknown saved modes.
    deploy_mode_supports_copy = True
    deploy_mode_fallback = LinkMode.COPY

    def __init__(self) -> None:
        self._game_path: Path | None = None
        self._prefix_path: Path | None = None
        self._staging_path: Path | None = None
        self._deploy_mode: LinkMode = LinkMode.COPY
        self.load_paths()

    # -----------------------------------------------------------------------
    # Identity
    # -----------------------------------------------------------------------

    @property
    def name(self) -> str:
        return "Mewgenics"

    @property
    def game_id(self) -> str:
        return "mewgenics"

    @property
    def exe_name(self) -> str:
        return "Mewgenics.exe"

    @property
    def steam_id(self) -> str:
        return "686060"

    @property
    def nexus_game_domain(self) -> str:
        return "mewgenics"

    @property
    def mod_folder_strip_prefixes(self) -> set[str]:
        return set()

    @property
    def mod_install_prefix(self) -> str:
        return ""

    @property
    def mod_required_top_level_folders(self) -> set[str]:
        return {"textures", "swfs", "shaders", "levels", "data", "audio"}
    
    @property
    def conflict_ignore_filenames(self) -> set[str]:
        return {"description.json", "info.json" , "preview.png" , "changelog.txt" , "README.md" }

    @property
    def mod_auto_strip_until_required(self) -> bool:
        return True

    @property
    def restore_before_deploy(self) -> bool:
        return False  # deploy() does unpack → remove modded → add mods → repack in one cycle

    @property
    def restore_on_close_eligible(self) -> bool:
        return False

    @property
    def wizard_tools(self) -> list[WizardTool]:
        return self._base_wizard_tools() + [
            WizardTool(
                id="mewgenics_gpak",
                label="GPAK unpack / repack",
                description="Unpack resources.gpak to Unpacked/ or repack Unpacked/ to resources.gpak in the game root.",
                dialog_class_path="wizards.mewgenics_gpak.MewgenicsGpakWizard",
            ),
        ]

    # -----------------------------------------------------------------------
    # Paths
    # -----------------------------------------------------------------------

    def get_game_path(self) -> Path | None:
        return self._game_path

    def get_mod_data_path(self) -> Path | None:
        """Intended deploy target once unpack/deploy are implemented: unpacked gpak content."""
        if self._game_path is None:
            return None
        return self._game_path / "Unpacked"

    def get_mod_staging_path(self) -> Path:
        if self._staging_path is not None:
            return self._staging_path / "mods"
        return _PROFILES_DIR / self.name / "mods"

    def get_modpaths_launch_string(self, profile: str) -> tuple[str, Path | None]:
        """Build a launcher shell script for Steam from the current profile modlist.

        Writes a shell script (modpaths.sh) to the profile folder that forwards
        %command% with the full -modpaths argument appended.  Returns a tuple of:
          - the Steam launch option string: /path/to/modpaths.sh %command%
          - the Path to modpaths.sh (so callers can display it)

        If there are no enabled mods, returns ("-modpaths", None) and does not
        write a file.
        """
        modlist_path = self.get_profile_root() / "profiles" / profile / "modlist.txt"
        if not modlist_path.is_file():
            return "-modpaths", None
        staging = self.get_effective_mod_staging_path().resolve()
        entries = read_modlist(modlist_path)
        enabled = [e for e in entries if e.enabled and not e.is_separator]
        paths: list[str] = []
        for e in enabled:
            mod_dir = staging / e.name
            if mod_dir.is_dir():
                wine_path = "Z:" + str(mod_dir).replace("\\", "/")
                paths.append(wine_path)
        if not paths:
            return "-modpaths", None

        profile_dir = self.get_profile_root() / "profiles" / profile
        profile_dir.mkdir(parents=True, exist_ok=True)
        script_path = profile_dir / "modpaths.sh"

        quoted = " ".join(f'"{p}"' for p in paths)
        script = (
            "#!/bin/bash\n"
            f'exec "$@" -modpaths {quoted}\n'
        )
        script_path.write_text(script, encoding="utf-8")
        script_path.chmod(0o755)

        launch_option = f'"{script_path}" %command%'
        return launch_option, script_path

    # -----------------------------------------------------------------------
    # Configuration persistence
    # -----------------------------------------------------------------------

    # load_paths / save_paths are inherited from BaseGame (profile-aware);
    # deploy_mode_supports_copy + deploy_mode_fallback keep copy-only behaviour.

    def set_staging_path(self, path: Path | str | None) -> None:
        self._staging_path = Path(path) if path else None
        self.save_paths()

    def get_deploy_mode(self) -> LinkMode:
        return self._deploy_mode

    def set_deploy_mode(self, mode: LinkMode) -> None:
        self._deploy_mode = mode
        self.save_paths()

    # -----------------------------------------------------------------------
    # Merged file record
    # -----------------------------------------------------------------------

    def _read_gpak_state(self) -> dict[str, list[str]] | None:
        """Return the merged files, or None when no deploy has recorded them."""
        try:
            text = (self.get_profile_root() / _STATE_FILE).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return json.loads(text)["files"]

    def _write_gpak_state(self, files: dict[str, list[str]]) -> None:
        write_atomic_text(self.get_profile_root() / _STATE_FILE,
                          json.dumps({"files": files}, indent=1))

    def _revert_unpacked(self, unpack_dir: Path, state, log_fn, *, older_files=()) -> int:
        """Undo the last deploy inside unpack_dir and return how many files changed."""
        from Utils.deployment.shared import _resolve_nocase

        backup_dir = self.get_profile_root() / _VANILLA_BACKUP_DIR
        cache: dict = {}
        backup_cache: dict = {}
        removed = restored = 0
        for relative in older_files if state is None else state:
            target = _resolve_nocase(unpack_dir, relative, cache)
            # A game update may have replaced the file, which is then vanilla.
            if target is None or (state is not None and _digest(target) not in state[relative]):
                continue
            target.unlink()
            removed += 1
            backup = (_resolve_nocase(backup_dir, relative, backup_cache)
                      if state is not None else None)
            if backup is not None:
                _copy_into(backup, unpack_dir / backup.relative_to(backup_dir))
                restored += 1
        if state is None and backup_dir.is_dir():
            for backup in backup_dir.rglob("*"):
                if backup.is_file():
                    _copy_into(backup, unpack_dir / backup.relative_to(backup_dir))
                    restored += 1
        if removed or restored:
            log_fn(f"Removed {removed} modded file(s) and restored {restored} vanilla file(s).")
        return removed + restored

    # -----------------------------------------------------------------------
    # Deploy (unpack → merge mods → repack → remove Unpacked)
    # -----------------------------------------------------------------------

    def deploy(
        self,
        log_fn=None,
        mode: LinkMode = LinkMode.COPY,
        profile: str = "default",
        progress_fn=None,
    ) -> None:
        from Games.Mewgenics.gpak import extract_gpak, pack_gpak

        _log = log_fn or (lambda _: None)
        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")

        game_root = self._game_path
        resources_gpak = game_root / _RESOURCES_GPAK
        unpack_dir = game_root / _UNPACKED_DIR

        if not resources_gpak.is_file():
            raise RuntimeError(
                f"'{_RESOURCES_GPAK}' not found in game root: {game_root}"
            )

        # 1. Remove any previous Unpacked dir, then unpack resources.gpak
        if unpack_dir.exists():
            _log("Removing previous Unpacked folder…")
            shutil.rmtree(unpack_dir)
        _log("Unpacking resources.gpak…")
        unpack_progress = (
            (lambda d, t: progress_fn(d, t, "Unpacking")) if progress_fn else None
        )
        extract_gpak(
            resources_gpak, unpack_dir, try_zlib=True, progress_fn=unpack_progress
        )
        _log("Unpack complete.")

        # 2. Undo the previous deploy, then back up what the current mods replace
        from Utils.deployment.shared import _resolve_nocase
        from Utils.filegraph.deploy import legacy_rows

        previous = self._read_gpak_state()
        self._revert_unpacked(unpack_dir, previous, _log)
        backup_dir = self.get_profile_root() / _VANILLA_BACKUP_DIR
        relatives = [relative for relative, _owner in legacy_rows()]
        replaced: list[str] = []
        cache: dict = {}
        backup_cache: dict = {}
        for relative in relatives:
            target = _resolve_nocase(unpack_dir, relative, cache)
            if target is None:
                stale = _resolve_nocase(backup_dir, relative, backup_cache)
                if stale is not None:
                    stale.unlink()
                continue
            name = target.relative_to(unpack_dir).as_posix()
            _copy_into(target, backup_dir / name)
            target.unlink()
            replaced.append(name)
        if replaced:
            _log(f"Backed up {len(replaced)} vanilla file(s).")

        filemap = self.get_effective_filemap_path()
        staging = self.get_effective_mod_staging_path()
        profile_dir = self.get_profile_root() / "profiles" / profile
        per_mod_strip = load_per_mod_strip_prefixes(profile_dir)
        _sep_deploy = load_separator_deploy_paths(profile_dir)
        _sep_entries = read_modlist(profile_dir / "modlist.txt") if _sep_deploy else []
        per_mod_deploy = expand_separator_deploy_paths(_sep_deploy, _sep_entries) or None

        linked, _ = deploy_filemap(
            filemap,
            unpack_dir,
            staging,
            exclude=self._deploy_custom_routing_rules(mode, log_fn),
            mode=mode,
            strip_prefixes=self.mod_folder_strip_prefixes,
            per_mod_strip_prefixes=per_mod_strip,
            per_mod_deploy_dirs=per_mod_deploy,
            log_fn=_log,
            progress_fn=progress_fn,
        )
        _log(f"Deployed {linked} mod file(s) into Unpacked.")

        deployed: dict[str, list[str]] = {}
        cache = {}
        for relative in relatives:
            target = _resolve_nocase(unpack_dir, relative, cache)
            if target is not None:
                deployed[target.relative_to(unpack_dir).as_posix()] = [_digest(target)]
        # Files routed elsewhere leave their vanilla copy in the archive.
        for name in replaced:
            if _resolve_nocase(unpack_dir, name, cache) is None:
                _copy_into(backup_dir / name, unpack_dir / name)

        # 3. Repack Unpacked → resources.gpak (uncompressed)
        if previous is not None:
            # Until the repack finishes the archive may hold either deploy.
            self._write_gpak_state({
                name: sorted({*previous.get(name, ()), *deployed.get(name, ())})
                for name in {*previous, *deployed}})
        _log("Repacking to resources.gpak…")
        repack_progress = (
            (lambda d, t: progress_fn(d, t, "Repacking")) if progress_fn else None
        )
        pack_gpak(
            unpack_dir, resources_gpak, compress=False, progress_fn=repack_progress
        )
        self._write_gpak_state(deployed)
        _log("Repack complete.")

        # 4. Remove Unpacked folder
        shutil.rmtree(unpack_dir)
        _log("Removed Unpacked folder.")
        _log("Deploy complete.")

    def restore(self, log_fn=None, progress_fn=None) -> None:
        """Unpack resources.gpak, remove modded files, restore vanilla from backup, repack, remove Unpacked."""
        self._restore_custom_routing_rules(log_fn)
        from Games.Mewgenics.gpak import extract_gpak, pack_gpak

        _log = log_fn or (lambda _: None)
        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")

        game_root = self._game_path
        resources_gpak = game_root / _RESOURCES_GPAK
        unpack_dir = game_root / _UNPACKED_DIR

        from Utils.deployment.missing_installation import archive_if_missing

        backup_dir = self.get_profile_root() / _VANILLA_BACKUP_DIR
        if archive_if_missing(game_root, backup_dir, self.get_profile_root() / _STATE_FILE):
            cleanup_custom_deploy_dirs(self._active_profile_dir, (), log_fn=_log, game=self)
            return
        _profile_dir = self._active_profile_dir
        _entries = read_modlist(_profile_dir / "modlist.txt") if _profile_dir else []
        cleanup_custom_deploy_dirs(_profile_dir, _entries, log_fn=_log, game=self)
        state = self._read_gpak_state()
        if not (state or (state is None and (backup_dir.is_dir() or self.get_deploy_active()))):
            _log("No modded files in resources.gpak - nothing to restore.")
            return
        if not resources_gpak.is_file():
            raise RuntimeError(
                f"'{_RESOURCES_GPAK}' not found in game root: {game_root}"
            )

        # 1. Remove any previous Unpacked dir, then unpack resources.gpak
        if unpack_dir.exists():
            _log("Removing previous Unpacked folder…")
            shutil.rmtree(unpack_dir)
        _log("Unpacking resources.gpak…")
        unpack_progress = (
            (lambda d, t: progress_fn(d, t, "Unpacking")) if progress_fn else None
        )
        extract_gpak(
            resources_gpak, unpack_dir, try_zlib=True, progress_fn=unpack_progress
        )
        _log("Unpack complete.")

        # 2. Remove modded files and put the vanilla ones back
        recorded: tuple[str, ...] = ()
        if state is None and _profile_dir is not None:
            from Utils.filegraph.deploy import deployed_paths_below

            recorded = deployed_paths_below(self, _profile_dir, unpack_dir)
            if recorded:
                _log("These mods were deployed by an older Amethyst version. If any of "
                     "their changes remain, verify the game files in Steam.")
        changed = self._revert_unpacked(unpack_dir, state, _log, older_files=recorded)

        # 3. Repack Unpacked → resources.gpak (uncompressed)
        if changed:
            _log("Repacking to resources.gpak…")
            repack_progress = (
                (lambda d, t: progress_fn(d, t, "Repacking")) if progress_fn else None
            )
            pack_gpak(
                unpack_dir, resources_gpak, compress=False, progress_fn=repack_progress
            )
            _log("Repack complete.")
        else:
            _log("resources.gpak no longer contains any modded files.")
        self._write_gpak_state({})
        if backup_dir.is_dir():
            shutil.rmtree(backup_dir)
            _log("Removed vanilla backup folder.")

        # 4. Remove Unpacked folder
        shutil.rmtree(unpack_dir)
        _log("Removed Unpacked folder.")
        _log("Restore complete.")

    def validate_install(self) -> list[str]:
        """Only require game path for now; deploy/mod data dir not used yet."""
        errors: list[str] = []
        if not self.is_configured():
            errors.append(
                f"Game path not set or does not exist for '{self.name}'."
            )
        return errors
