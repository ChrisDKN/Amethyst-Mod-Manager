"""
red_dead_redemption_2.py
Game handler for Red Dead Redemption 2.

Mod structure:
  Mods install into <game root>/lml/ (Lenny's Mod Loader).
  Staged mods live in Profiles/Red Dead Redemption 2/mods/.

  Script packages and their support files are routed to the game root.
  Explicit LML folders and install.xml packages retain their LML layout.
"""

from pathlib import Path

from Games.base_game import BaseGame
from Utils.vfs import ProfileVFSGameMixin
from Utils.deployment import (
    CustomRule,
    LinkMode,
    deploy_core,
    deploy_custom_rules,
    deploy_filemap,
    load_per_mod_strip_prefixes,
    load_separator_deploy_paths,
    expand_separator_deploy_paths,
    expand_separator_link_modes, expand_separator_raw_deploy,
    cleanup_custom_deploy_dirs,
    move_to_core,
    remove_deployed_files,
    restore_custom_rules,
    restore_data_core,
)
from Utils.mods.modlist import read_modlist
from Utils.config_paths import get_profiles_dir

_PROFILES_DIR = get_profiles_dir()


class RedDeadRedemption2(ProfileVFSGameMixin, BaseGame):

    filegraph_projected_deploy = True
    filegraph_routing_revision = 2
    post_deploy_failure_is_fatal = True
    _PREFIX_SKIP_DEST = "\x00prefix"

    profile_overridable_settings = (
        *BaseGame.profile_overridable_settings,
        *ProfileVFSGameMixin.vfs_profile_setting_keys,
        "manage_lml_load_order",
    )

    def __init__(self):
        self._game_path: Path | None = None
        self._prefix_path: Path | None = None
        self._deploy_mode: LinkMode = LinkMode.HARDLINK
        self._staging_path: Path | None = None
        self.load_paths()

    # -----------------------------------------------------------------------
    # Identity
    # -----------------------------------------------------------------------

    @property
    def name(self) -> str:
        return "Red Dead Redemption 2"

    @property
    def game_id(self) -> str:
        return "red_dead_redemption_2"

    @property
    def exe_name(self) -> str:
        return "RDR2.exe"

    @property
    def steam_id(self) -> str:
        return "1174180"

    @property
    def nexus_game_domain(self) -> str:
        return "reddeadredemption2"

    @property
    def reshade_dll(self) -> str:
        return "dxgi.dll"

    @property
    def mods_dir(self) -> str:
        return "lml"

    def runtime_snapshot_exclude_dirs(self) -> set[str] | None:
        # lml/ is reverted via its _Core backup; capture only files outside it.
        return {self.mods_dir.split("/")[0]}

    @property
    def mod_required_top_level_folders(self) -> set[str]:
        return {"lml"}

    @property
    def mod_folder_strip_prefixes_post(self) -> set[str]:
        # Retain the archive's root/LML distinction until manifest routing.
        return set()

    @property
    def mod_auto_strip_until_required(self) -> bool:
        return False

    @property
    def mod_install_as_is_if_no_match(self) -> bool:
        return True

    @property
    def conflict_ignore_filenames(self) -> set[str]:
        ignored = {"*readme*", "license*", "*.pdf", "how to install.txt", "*release*.txt", "instructions.txt"}
        if self.manage_lml_load_order:
            ignored.add("mods.xml")
        return ignored

    def filegraph_allow_default_path(self, mod_name: str, path: str) -> bool:
        from Utils.games.rdr2_routing import is_payload
        return is_payload(path)

    def _resolve_filemap_entries(
        self, entries: list[tuple[str, str]],
    ) -> list[tuple[str, str, str, str]]:
        from collections import defaultdict
        from Utils.games.rdr2_routing import resolve_package
        from Utils.games.routing_rules import get_rules
        from Utils.deployment.custom_rules import compute_routed_destinations

        rules = get_rules(self)
        grouped = defaultdict(list)
        for path, mod in entries:
            grouped[mod].append(path)
        result = []
        for mod, paths in grouped.items():
            resolved, _variants = resolve_package(paths, mod, rules)
            custom = {}
            if getattr(self, "_routing_overrides_active", False):
                defaults = compute_routed_destinations(paths, self.custom_routing_rules)
                custom = {path: destinations for path, destinations in
                          compute_routed_destinations(paths, rules).items()
                          if destinations != defaults.get(path)}
            for path, destinations in resolved.items():
                for prefix, destination in custom.get(path.lower(), destinations):
                    result.append((path, mod,
                                   self._PREFIX_SKIP_DEST if prefix else "",
                                   destination))
        return result

    def deployment_preflight_error(self) -> str:
        from Utils.games.rdr2_routing import is_payload, resolve_package
        from Utils.games.routing_rules import get_rules
        from Utils.mods.files import excluded_raw_by_mod, scan_mod_files

        profile_dir = self._active_profile_dir
        if profile_dir is None:
            return ""
        excluded = excluded_raw_by_mod(profile_dir)
        entries = read_modlist(profile_dir / "modlist.txt")
        raw = expand_separator_raw_deploy(load_separator_deploy_paths(profile_dir), entries)
        rules = get_rules(self)
        for entry in entries:
            if not entry.enabled or entry.is_separator or entry.name in raw:
                continue
            paths = [path for key, path in scan_mod_files(
                self.get_effective_mod_staging_path() / entry.name).items()
                if key not in excluded.get(entry.name, ()) and is_payload(path)]
            _resolved, variants = resolve_package(paths, entry.name, rules)
            if variants:
                choices = ", ".join(variants[0])
                return (f"'{entry.name}' contains multiple variants of the same ASI: "
                        f"{choices}. Exclude the unused variant folders in the mod's "
                        "file tree, or reinstall only one variant, then deploy again.")
        return ""

    @property
    def wine_dll_overrides(self) -> dict[str, str]:
        return {"dinput8": "native,builtin","version": "native,builtin"}

    @property
    def custom_routing_rules(self) -> list[CustomRule]:
        return [
            CustomRule(rule_id='red_dead_redemption_2:b4115a1d67b4',
                    dest="",
                    filenames=[
                        "dinput8.dll",
                        "ScriptHookRDR2.dll",
                        "ScriptHookRDRNetAPI.dll",
                        "ModManager.Core.dll",
                        "ModManager.NativeInterop.dll",
                        "NLog.dll",
                        "lml.ini",
                        "vfs.asi",
                        "version.dll",
                    ], 
                    flatten=True
                ),
            CustomRule(rule_id='red_dead_redemption_2:a33957964bc3',
                    dest="", 
                    extensions=[
                        ".asi"
                    ],
                    companion_extensions=[
                        ".ini"
                    ],
                    flatten=True, loose_only=True
                ),
            CustomRule(rule_id='red_dead_redemption_2:653d49ce3c8f',
                    dest="",
                    folders=["x64"],
                    flatten=True, loose_only=True
                ),
            CustomRule(rule_id='red_dead_redemption_2:8f70c38a9e21',
                    dest="",
                    folders=["RampageFiles"],
                    flatten=True
                ),
            CustomRule(rule_id='red_dead_redemption_2:scripts',
                       dest="", folders=["scripts"], flatten=True),
        ]

    @property
    def frameworks(self) -> dict[str, str]:
        return {
            "ScriptHookRDR2": "ScriptHookRDR2.dll",
            "Lenny's Mod Loader": "ModManager.Core.dll",
        }

    # -----------------------------------------------------------------------
    # Paths
    # -----------------------------------------------------------------------

    def get_game_path(self) -> Path | None:
        return self._game_path

    def get_mod_data_path(self) -> Path | None:
        """Mods go into lml/ inside the game directory."""
        if self._game_path is None:
            return None
        return self._game_path / self.mods_dir

    def get_mod_staging_path(self) -> Path:
        if self._staging_path is not None:
            return self._staging_path / "mods"
        return _PROFILES_DIR / self.name / "mods"

    def set_staging_path(self, path: Path | str | None) -> None:
        self._staging_path = Path(path) if path else None
        self.save_paths()

    def get_prefix_path(self) -> Path | None:
        return self._prefix_path

    def get_deploy_mode(self) -> LinkMode:
        return self._deploy_mode

    def set_deploy_mode(self, mode: LinkMode) -> None:
        self._deploy_mode = mode
        self.save_paths()

    def set_prefix_path(self, path: Path | str | None) -> None:
        self._prefix_path = Path(path) if path else None
        self.save_paths()

    # -----------------------------------------------------------------------
    # Deployment
    # -----------------------------------------------------------------------

    @property
    def manage_lml_load_order(self) -> bool:
        return bool(self._load_settings().get("manage_lml_load_order", True))

    @manage_lml_load_order.setter
    def manage_lml_load_order(self, value: bool) -> None:
        data = self._load_settings()
        data["manage_lml_load_order"] = bool(value)
        self._save_settings(data)

    def post_deploy(self, log_fn=None) -> None:
        if self.manage_lml_load_order and not self.vfs_launch_enabled:
            from Utils.games.rdr2_load_order import write_order
            profile_dir = (self._active_profile_dir
                           or self.get_profile_root() / "profiles" / "default")
            write_order(self, self.get_mod_data_path(), profile_dir,
                        log_fn or (lambda _: None), physical=True)

    def _vfs_post_view_build(self, *, view_root: Path, profile: str,
                             filemap: Path, staging: Path, log_fn) -> None:
        if self.manage_lml_load_order:
            from Utils.games.rdr2_load_order import write_order
            write_order(self, view_root / self.mods_dir,
                        self.get_profile_root() / "profiles" / profile,
                        log_fn, physical=False)

    def pre_clean_game_folder(self, log_fn=None) -> None:
        # The generated order must go before the vanilla backup is put back.
        from Utils.games.rdr2_load_order import remove_generated_order
        profile_dir = (self._active_profile_dir
                       or self.get_profile_root() / "profiles" / "default")
        remove_generated_order(self.get_mod_data_path(), profile_dir,
                               log_fn or (lambda _: None))

    def post_clean_game_folder(self, log_fn=None) -> None:
        from Utils.games.rdr2_load_order import STATE_FILE
        profile_dir = (self._active_profile_dir
                       or self.get_profile_root() / "profiles" / "default")
        if (profile_dir / STATE_FILE).exists():
            self.restore(log_fn=log_fn)

    def deploy(self, log_fn=None, mode: LinkMode = LinkMode.HARDLINK,
               profile: str = "default", progress_fn=None) -> None:
        """Deploy staged mods into <game root>/lml/.

        Workflow:
          1. Route loader binaries (*.asi, dinput8.dll, x64/, etc.) to game root
          2. Move lml/ → lml_Core/  (vanilla backup)
          3. Transfer mod files listed in filemap.txt into lml/
          4. Fill gaps with vanilla files from lml_Core/
        (Root Folder deployment is handled by the GUI after this returns.)
        """
        _log = log_fn or (lambda _: None)

        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")

        game_root = self._game_path
        data_dir = self._game_path / self.mods_dir
        filemap = self.get_effective_filemap_path()
        staging = self.get_effective_mod_staging_path()
        core = self.mods_dir + "_Core"

        from Utils.filegraph.deploy import input_ready
        if not input_ready():
            raise RuntimeError(
                f"filemap.txt not found: {filemap}\n"
                "Run 'Build Filemap' before deploying."
            )

        if self.vfs_launch_enabled:
            return self._deploy_vfs(
                profile=profile,
                filemap=filemap,
                staging=staging,
                log_fn=_log,
                progress_fn=progress_fn,
            )

        profile_dir = self.get_profile_root() / "profiles" / profile
        per_mod_strip = load_per_mod_strip_prefixes(profile_dir)

        # Separator overrides - loaded from the real profile_dir and passed
        # explicitly so shared-staging layouts get the right link modes.
        _sep_deploy = load_separator_deploy_paths(profile_dir)
        _sep_entries = read_modlist(profile_dir / "modlist.txt") if _sep_deploy else []
        per_mod_deploy = expand_separator_deploy_paths(_sep_deploy, _sep_entries) or None
        per_mod_modes = expand_separator_link_modes(_sep_deploy, _sep_entries) or None
        per_mod_raw = expand_separator_raw_deploy(_sep_deploy, _sep_entries) or None

        custom_rules = self.effective_custom_routing_rules
        custom_exclude: set[str] = set()
        if custom_rules or self.filegraph_projected_deploy:
            _log("Step 1: Routing loader binaries to game root ...")
            custom_exclude = deploy_custom_rules(
                filemap, game_root, staging,
                rules=custom_rules,
                mode=mode,
                strip_prefixes=self.mod_folder_strip_prefixes,
                per_mod_strip_prefixes=per_mod_strip,
                per_mod_link_modes=per_mod_modes,
                log_fn=_log,
                raw_mods=per_mod_raw,
                prefix_root=self.get_prefix_path(),
                projected_data_prefix=self.mods_dir,
            )
            _log(f"Step 2: Moving {data_dir.name}/ → {core}/ ...")
        else:
            _log(f"Step 1: Moving {data_dir.name}/ → {core}/ ...")
        move_to_core(data_dir, log_fn=_log)
        _log(f"  Backed up existing files → {core}/.")
        data_dir.mkdir(parents=True, exist_ok=True)

        _log(f"{'Step 3' if custom_rules else 'Step 2'}: Transferring mod files into {data_dir} ({mode.name}) ...")
        linked_mod, placed = deploy_filemap(
            filemap, data_dir, staging,
            mode=mode,
            strip_prefixes=self.mod_folder_strip_prefixes,
            per_mod_strip_prefixes=per_mod_strip,
            per_mod_deploy_dirs=per_mod_deploy,
            per_mod_link_modes=per_mod_modes,
            log_fn=_log,
            progress_fn=progress_fn,
            exclude=custom_exclude or None,
            core_dir=data_dir.parent / (data_dir.name + "_Core"),
            projected_data_prefix=self.mods_dir,
        )
        _log(f"  Transferred {linked_mod} mod file(s).")

        _log(f"{'Step 4' if custom_rules else 'Step 3'}: Filling gaps with vanilla files from {core}/ ...")
        linked_core = deploy_core(data_dir, placed, mode=mode, log_fn=_log)
        _log(f"  Transferred {linked_core} vanilla file(s).")

        _log(
            f"Deploy complete. "
            f"{linked_mod} mod + {linked_core} vanilla "
            f"= {linked_mod + linked_core} total file(s) in {data_dir.name}/."
        )

        # Capture runtime files generated outside lml/ on the next restore.
        self.snapshot_root_for_runtime_capture(log_fn=_log)

    def restore(self, log_fn=None, progress_fn=None) -> None:
        """Restore lml/ to vanilla and remove custom-routed loader binaries."""
        _log = log_fn or (lambda _: None)

        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")

        game_root = self._game_path
        data_dir = self._game_path / self.mods_dir
        core = self.mods_dir + "_Core"
        core_dir = self._game_path / core

        from Utils.games.rdr2_load_order import STATE_FILE, remove_generated_order
        _profile_dir = (self._active_profile_dir
                        or self.get_profile_root() / "profiles" / "default")
        _entries = read_modlist(_profile_dir / "modlist.txt") if _profile_dir else []
        cleanup_custom_deploy_dirs(_profile_dir, _entries, log_fn=_log, game=self)

        _log("Restore: removing custom-routed loader binaries ...")
        restore_custom_rules(
            self.get_effective_filemap_path(), game_root,
            rules=[], log_fn=_log,
            prefix_root=self.get_prefix_path(),
        )

        from Utils.vfs import cleanup_deployment, has_deployment_state
        if has_deployment_state(self):
            cleanup_deployment(self, preserve_upper=True, log_fn=_log)
            if not core_dir.is_dir() and not (_profile_dir / STATE_FILE).exists():
                _log("Restore complete.")
                return
            _log("Restore: a physical deployment also remains; restoring it now ...")

        _log(f"Restore: clearing {data_dir.name}/ and moving {core}/ back if present ...")
        if remove_generated_order(data_dir, _profile_dir, _log):
            remove_deployed_files(
                data_dir, _log, core_dirs=(),
                source_roots=(self.get_effective_mod_staging_path(),
                              self.get_effective_overwrite_path(),
                              self.get_effective_root_folder_path()))
        restored = restore_data_core(
            data_dir, core_dir=core_dir,
            overwrite_dir=self.get_effective_overwrite_path(), log_fn=_log,
            game=self, profile_dir=_profile_dir,
        )
        (_profile_dir / STATE_FILE).unlink(missing_ok=True)
        if restored > 0:
            _log(f"  Restored {restored} file(s). {core}/ removed.")

        moved = self.capture_runtime_files_to_root_folder(log_fn=_log)
        if moved:
            _log(f"  Moved {moved} runtime file(s) to Root_Folder/.")

        _log("Restore complete.")
