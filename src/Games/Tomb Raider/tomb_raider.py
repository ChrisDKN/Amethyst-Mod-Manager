from pathlib import Path

from Games.base_game import BaseGame
from Utils.deployment import DeploymentValidationError, LinkMode
from Utils.deployment.game_root import deploy_filemap_to_root, restore_filemap_from_root
from Utils.filegraph.deploy import require_active
from Utils.tomb_raider import runtime
from Utils.tomb_raider.install import select_variation
from Utils.vfs import ProfileVFSGameMixin, cleanup_deployment, has_deployment_state

_HELPER_FRAMEWORK = "Amethyst Tomb Raider archive helper"


class TombRaiderBase(ProfileVFSGameMixin, BaseGame):
    mod_data_path = ""
    default_deploy_mode = "symlink"
    supports_auto_deploy = False
    mod_install_as_is_if_no_match = True
    normalize_folder_case = False
    filemap_casing = "preserve"
    case_alias_links_default = False
    archive_plugin_ordering = False
    archive_name_ordering = False
    filegraph_routing_revision = 4
    filegraph_projected_deploy = True
    filegraph_refresh_before_deploy = True
    vfs_runtime_to_root_folder = True
    profile_overridable_settings = (
        *BaseGame.profile_overridable_settings,
        *ProfileVFSGameMixin.vfs_profile_setting_keys,
    )

    def __init__(self):
        self._deploy_mode = LinkMode.SYMLINK
        self.load_paths()

    def set_staging_path(self, path):
        self._staging_path = Path(path) if path else None
        self.save_paths()

    def get_deploy_mode(self):
        return self._deploy_mode

    def set_deploy_mode(self, mode):
        self._deploy_mode = mode
        self.save_paths()

    @property
    def excluded_loose_filenames(self) -> set[str]:
        return {"*.txt"}

    @property
    def custom_routing_rules(self):
        from Utils.deployment import CustomRule
        return [
            CustomRule(rule_id="tr_prebuilt_archives", dest="",
                       extensions=[".tiger", ".nfo"],
                       filenames=["*.nfo.disabled", "*.specmasks.toc"],
                       flatten_contents=True),
        ]

    @property
    def install_required_paths(self):
        return (self.exe_name,)

    @property
    def additional_install_logic(self):
        return [self._prepare_mod]

    def _prepare_mod(self, root, name, log_fn, *, interactive=True):
        select_variation(root, name, log_fn, interactive=interactive)
        runtime.validate_resource_formats(self, (path.name for path in root.rglob("*") if path.is_file()))

    def validate_install(self):
        errors = super().validate_install()
        root = self.get_game_path()
        if root and root.is_dir():
            executables = {p.name.lower() for p in root.iterdir() if p.is_file()}
            if self.exe_name.lower() not in executables:
                errors.append("Install the Windows edition of Tomb Raider (select Proton in Steam).")
            if not any(root.rglob("*.000.tiger")):
                errors.append("The game installation is missing TIGER archives.")
        return errors

    @property
    def frameworks(self) -> dict[str, str]:
        # Outside the game folder; framework_installed answers for it.
        return {_HELPER_FRAMEWORK: "amethyst-trreboot"}

    def framework_installed(self, label: str) -> bool | None:
        if label == _HELPER_FRAMEWORK:
            from Utils.tomb_raider.helper import is_installed
            return is_installed()
        return None

    def ensure_game_tools(self, log_fn=None, progress_fn=None):
        from Utils.tomb_raider.helper import ensure_helper
        return ensure_helper(log_fn=log_fn, progress_fn=progress_fn)

    def filegraph_manifest_context(self, *, prebuilt=None, baseline_key=""):
        return runtime.manifest_context(self, prebuilt=prebuilt, baseline_key=baseline_key)

    def filegraph_resource_claims(self, name, root, paths, *, cancel=None, log_fn=None,
                                  prebuilt=None, baseline_key=""):
        return runtime.inspect_mod(self, name, root, paths, cancel=cancel, log_fn=log_fn,
                                   prebuilt=prebuilt, baseline_key=baseline_key)

    def validate_deployment_snapshot(self, snapshot, *, plan, adapter):
        runtime.validate_deployment_snapshot(snapshot, plan, adapter)

    def validate_deployment_plan(self, plan, *, root_folder_enabled):
        from Utils.filegraph.deploy import absolute_destination
        root = self.get_game_path()
        prebuilt = set(runtime.prebuilt_archive_entries(plan))
        for entry in plan.entries:
            if entry.mod_name == "[Root_Folder]" and not root_folder_enabled:
                continue
            if entry in prebuilt:
                continue
            destination = absolute_destination(self, entry)
            if (root is not None and destination is not None
                    and destination.parent.resolve().is_relative_to(root.resolve())
                    and runtime.is_archive(entry.destination)):
                raise DeploymentValidationError(
                    f"{entry.mod_name}: {entry.destination} must use the Tomb Raider "
                    "prebuilt archive routing rule. Install the archive as a mod "
                    "and enable the rule in Routing Rules.")

    def data_tab_resource_entries(self, snapshot):
        winners = [winner for winner in snapshot.export().winners
                   if winner.namespace == "archive" and winner.destination.startswith("TIGER/")]
        contested = snapshot.contested_winner_ids(winner.candidate_id for winner in winners)
        return [(winner.candidate_id, winner.mod_name, winner.target, winner.destination,
                 winner.candidate_id in contested) for winner in winners]

    def restore_whitelist_matcher(self, rel_prefix=""):
        whitelist = super().restore_whitelist_matcher(rel_prefix)
        return lambda path: runtime.is_archive(path) or (whitelist is not None and whitelist(path))

    def _vfs_prepare_filemap(self, filemap, staging, *, log_fn):
        # Overwrite is already represented in the pinned plan, including resource inputs.
        overwrite = self.get_effective_overwrite_path()
        return {path.relative_to(overwrite).as_posix()
                for path in overwrite.rglob("*") if path.is_file()}

    def _vfs_pre_root_payload_build(self, *, view_root, profile, filemap, staging,
                                    log_fn, progress_fn=None):
        active = require_active()
        runtime.normalize_prebuilt_view(self, active.plan, view_root, log_fn=log_fn)
        return runtime.deploy(self, active, log_fn=log_fn, progress_fn=progress_fn,
                              view_root=view_root) or 0

    def deploy(self, log_fn=None, mode=LinkMode.SYMLINK, profile="default", progress_fn=None):
        log = log_fn or (lambda _message: None)
        active = require_active()
        errors = self.validate_install()
        if errors:
            raise RuntimeError("\n".join(errors))
        if self.vfs_launch_enabled:
            return self._deploy_vfs(
                profile=profile, filemap=self.get_effective_filemap_path(),
                staging=self.get_effective_mod_staging_path(),
                log_fn=log, progress_fn=progress_fn)
        prebuilt_paths = runtime.deploy_prebuilt(
            self, active, mode, log_fn=log, progress_fn=progress_fn)
        archive_work = runtime.deploy(self, active, log_fn=log, progress_fn=progress_fn) is not None
        if any(entry.target == "game" and not entry.legacy_root
               and entry.legacy_rel.lower() not in prebuilt_paths
               for entry in active.plan.entries):
            loose_progress = None
            if progress_fn:
                start = 99 if archive_work else 0
                progress_fn(start, 100, "Deploying loose game files…")

                def loose_progress(done, total):
                    value = start + round((99 - start) * done / max(1, total))
                    progress_fn(value, 100, "Deploying loose game files…")
            deploy_filemap_to_root(
                self.get_effective_filemap_path(), self.get_game_path(),
                self.get_effective_mod_staging_path(), mode=mode,
                log_fn=log, progress_fn=loose_progress, game=self,
                exclude=prebuilt_paths,
                projected_destinations=True, write_snapshot=False)
        self.snapshot_root_for_runtime_capture(log_fn=log)
        if progress_fn:
            progress_fn(99, 100, "Finishing Tomb Raider deployment…")

    def restore(self, log_fn=None, progress_fn=None):
        log = log_fn or (lambda _message: None)
        if has_deployment_state(self):
            from Utils.deployment import cleanup_custom_deploy_dirs, restore_custom_rules
            cleanup_custom_deploy_dirs(self._active_profile_dir, (), log_fn=log)
            if self.get_game_path() is not None:
                restore_custom_rules(self.get_effective_filemap_path(), self.get_game_path(),
                                     rules=[], log_fn=log, prefix_root=self.get_prefix_path())
            cleanup_deployment(self, preserve_upper=True, log_fn=log)
        runtime.restore(self, log)
        if self.get_game_path() is not None:
            restore_filemap_from_root(self.get_effective_filemap_path(), self.get_game_path(),
                                      log_fn=log, move_runtime_files=False)
        moved = self.capture_runtime_files_to_root_folder(log_fn=log)
        if moved:
            log(f"  Moved {moved} runtime file(s) to Root_Folder/.")

    def pre_clean_game_folder(self, log_fn=None):
        runtime.restore(self, log_fn or (lambda _message: None))


class TombRaider(TombRaiderBase):
    name = "Tomb Raider (2013)"
    game_id = "tomb_raider_2013"
    exe_name = "TombRaider.exe"
    steam_id = "203160"
    nexus_game_domain = "tombraider2013"
    tr_game = "Tr2013"

    @property
    def custom_routing_rules(self) -> list:
        from Utils.deployment import CustomRule
        return super().custom_routing_rules + [
            CustomRule(
                rule_id='tr13_exe', dest='', filenames=['TombRaider.exe','steam_api.dll'],
            ),
        ]


class RiseOfTheTombRaider(TombRaiderBase):
    name = "Rise of the Tomb Raider"
    game_id = "rise_of_the_tomb_raider"
    exe_name = "ROTTR.exe"
    steam_id = "391220"
    nexus_game_domain = "riseofthetombraider"
    tr_game = "Rise"

    @property
    def custom_routing_rules(self) -> list:
        from Utils.deployment import CustomRule
        return super().custom_routing_rules + [
            CustomRule(
                rule_id='rottrframework_folder', dest='', folders=['ROTTRFramework'],
            ),
            CustomRule(
                rule_id='rottrframework_files', dest='', filenames=['ROTTRFramework.asi','faultrep.dll'],
            ),
            CustomRule(
                rule_id='rottr_exe', dest='', filenames=['ROTTR.exe'],
            ),
        ]


class ShadowOfTheTombRaider(TombRaiderBase):
    name = "Shadow of the Tomb Raider"
    game_id = "shadow_of_the_tomb_raider"
    exe_name = "SOTTR.exe"
    steam_id = "750920"
    nexus_game_domain = "shadowofthetombraider"
    tr_game = "Shadow"

    @property
    def custom_routing_rules(self) -> list:
        from Utils.deployment import CustomRule
        return super().custom_routing_rules + [
            CustomRule(
                rule_id='sottr_exe', dest='', filenames=['SOTTR.exe'],
            ),
        ]
