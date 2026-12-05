"""Shared RE Engine deployment, PAK invalidation, and restore support."""

import errno
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from Games.base_game import BaseGame
from Utils.vfs import ProfileVFSGameMixin
from Utils.deployment import (
    LinkMode,
    cleanup_custom_deploy_dirs,
    deploy_filemap_to_root,
    load_per_mod_strip_prefixes,
    restore_filemap_from_root,
)
from Utils.mods.modlist import read_modlist
from Utils.config_paths import get_profiles_dir
from Utils.re_engine.pak import (
    find_pak_files,
    hash_filepath,
    patch_pak_file,
    restore_from_root_manifest,
    restore_pak_file,
    update_root_manifest,
)
from Utils.launchers.steam import parse_acf_beta_key
from Utils.re_engine.tex import convert_tex_v10_to_v34, tex_needs_conversion
from Utils.re_engine import pak_bridge, pak_mods, pak_names

_PROFILES_DIR = get_profiles_dir()


class REEngineInvalidationBase(ProfileVFSGameMixin, BaseGame):

    profile_overridable_settings = (
        *BaseGame.profile_overridable_settings,
        *ProfileVFSGameMixin.vfs_profile_setting_keys,
    )

    # Loose files live only in the private view, but these games still require
    # transactional hash invalidation inside their physical vanilla PAKs.
    vfs_physical_game_mutation_note = (
        "loose files are private; required PAK invalidation is physical and "
        "restore-tracked"
    )

    # Remaps that only apply to the current (post-RT-update) game build.
    # RE2/RE3/RE7 set these; on the dx11_non-rt Steam beta branch the legacy
    # engine reads natives/x64 and .tex.10 directly, so both are skipped (GH#365).
    _rt_path_remap: dict[str, str] = {}
    _rt_ext_remap: dict[str, str] = {}
    _NON_RT_BETA_KEY = "dx11_non-rt"

    # Mods shipped as .pak archives (see Utils.re_engine.pak_mods): a mod-root
    # .pak deploys as re_chunk_000.pak.patch_NNN.pak, a pak_mods/*.pak as
    # pak_mods/xNNNN-*.pak for REFramework. ``pak_mod_patch_reserve`` empty
    # placeholder patches precede the mod patches so a game update adding the
    # next vanilla patch number does not land on a mod.
    # Opt-in per game: everything PAK-related (install hook, deploy, wizard,
    # archive conflicts) is inert unless a subclass sets this True.
    supports_pak_mods = False
    pak_mod_patch_reserve = 5

    # PAK archive conflicts (Utils.filegraph.archives reads the RE PAK hash index).
    # Rank = mod priority, then archive name, like the pak_mods deploy order.
    # None (= hook absent, the filegraph default) when PAK mods are off.
    @property
    def archive_name_ordering(self) -> bool | None:
        return False if self.supports_pak_mods else None

    # Old -> current file version suffixes for path-list name resolution (see Utils.re_engine.pak_names).
    pak_name_suffix_variants: dict[str, tuple[str, ...]] = {}

    # URL of a REE.PAK.Tool-style path list for this game ("" = none known). Downloaded only on user request.
    pak_names_list_url: str = ""

    @property
    def archive_extensions(self) -> frozenset[str]:
        if not self.supports_pak_mods:
            return super().archive_extensions
        return frozenset({".pak"})

    def archive_member_path(self, archive: str, member: str) -> str | None:
        """Readable name for a PAK hash member when a path list is installed.

        Returns None for packer metadata entries, which the filegraph then skips.
        """
        if not self.supports_pak_mods or not member.startswith("pak:"):
            return member
        if member in pak_names.IGNORED_MEMBERS:
            return None
        return pak_names.display_member(member, self._pak_name_table())

    # Seconds the loaded name table is reused before the list is stat()ed
    # again: archive_member_path runs once per PAK member during a build.
    _PAK_NAMES_RECHECK_SECONDS = 1.0

    def _pak_name_table(self) -> dict[str, str]:
        now = time.monotonic()
        cached = getattr(self, "_pak_names_cached", None)
        if cached is not None and now - cached[0] < self._PAK_NAMES_RECHECK_SECONDS:
            return cached[1]
        table = pak_names.load_names(
            pak_names.list_path(self.game_id),
            variants=self.pak_name_suffix_variants,
        )
        self._pak_names_cached = (now, table)
        return table

    def archive_member_revision(self) -> str:
        """Fingerprint of everything archive_member_path depends on; a change makes the filegraph rebuild."""
        if not self.supports_pak_mods:
            return ""
        # A new build follows a revision check: re-read the list then.
        self._pak_names_cached = None
        path = pak_names.list_path(self.game_id)
        try:
            st = path.stat()
            names = f"{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            names = "none"
        return (f"names={names};variants={pak_names.variants_signature(self.pak_name_suffix_variants)};"
                f"ignored={','.join(sorted(pak_names.IGNORED_MEMBERS))}")

    @property
    def archive_plugin_ordering(self) -> bool:
        if not self.supports_pak_mods:
            return super().archive_plugin_ordering
        return False

    def __init__(self):
        self._game_path: Path | None = None
        self._prefix_path: Path | None = None
        self._deploy_mode: LinkMode = LinkMode.HARDLINK
        self._staging_path: Path | None = None
        self._beta_branch_cache: tuple[tuple, str | None] | None = None
        self.load_paths()

    def _steam_beta_branch(self) -> str | None:
        """Installed Steam beta branch from the appmanifest, None for default."""
        if self._game_path is None:
            return None
        acf = self._game_path.parent.parent / f"appmanifest_{self.steam_id}.acf"
        try:
            st = acf.stat()
        except OSError:
            return None
        cache_key = (str(acf), st.st_mtime_ns, st.st_size)
        if self._beta_branch_cache and self._beta_branch_cache[0] == cache_key:
            return self._beta_branch_cache[1]
        branch = parse_acf_beta_key(acf)
        self._beta_branch_cache = (cache_key, branch)
        return branch

    def _is_non_rt_branch(self) -> bool:
        """True when the legacy pre-RT-update build is installed."""
        return self._steam_beta_branch() == self._NON_RT_BETA_KEY

    @property
    def mod_deploy_path_remap(self) -> dict[str, str]:
        if self._rt_path_remap and self._is_non_rt_branch():
            return {}
        return dict(self._rt_path_remap)

    @property
    def pak_hash_extension_remap(self) -> dict[str, str]:
        if self._rt_ext_remap and self._is_non_rt_branch():
            return {}
        return dict(self._rt_ext_remap)

    @property
    def mod_required_top_level_folders(self) -> set[str]:
        if self.supports_pak_mods:
            return {"reframework", "natives", pak_mods.PAK_MODS_DIR}
        return {"reframework", "natives"}

    @property
    def additional_install_logic(self) -> list:
        hooks = list(super().additional_install_logic)
        if self.supports_pak_mods:
            hooks.append(pak_mods.normalize_mod_paks)
        return hooks

    @property
    def mod_install_as_is_if_no_match(self) -> bool:
        return True

    @property
    def mod_auto_strip_until_required(self) -> bool:
        return True

    @property
    def conflict_ignore_filenames(self) -> set[str]:
        return {"modinfo.ini", "readme.txt", "*.png", "*.jpg"}

    @property
    def wine_dll_overrides(self) -> dict[str, str]:
        return {"dinput8": "native,builtin"}

    @property
    def reshade_dll(self) -> str:
        return "dxgi.dll"

    @property
    def frameworks(self) -> dict[str, str]:
        return {"ReFramework": "dinput8.dll"}

    @property
    def mod_supports_bundles(self) -> bool:
        return True

    @property
    def wizard_tools(self):
        from Games.base_game import WizardTool
        return self._base_wizard_tools() + [
            WizardTool(
                id="re_pak_restore",
                label="Repair PAK files",
                description=(
                    "Restore vanilla PAK entries from the failsafe manifest in the "
                    "game root. Use if the game won't load after mods were removed."
                ),
                dialog_class_path="wizards.re_pak_restore.RePakRestoreWizard",
            ),
        ] + ([
            WizardTool(
                id="re_pak_method",
                label="PAK load method",
                description=(
                    "Choose per mod whether its .pak files load natively as "
                    "game patches or through REFramework's pak_mods folder."
                ),
                dialog_class_path="wizards.re_pak_method.RePakMethodWizard",
            ),
        ] if self.supports_pak_mods else [])

    def get_game_path(self) -> Path | None:
        return self._game_path

    def get_mod_data_path(self) -> Path | None:
        return self._game_path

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

    def _pak_patches_dir(self, profile: str = "default") -> Path:
        return self.get_profile_root() / "profiles" / profile / "pak_patches"

    def _backup_path_for_pak(self, pak_path: Path, profile: str = "default") -> Path:
        return self._pak_patches_dir(profile) / (pak_path.name + ".json")

    def _all_pak_patch_dirs(self) -> list[Path]:
        """Every profile's pak_patches/ dir that currently holds backups.

        Restore must find the PAK backups regardless of which profile was
        active when deploy patched the PAKs.  Deploy writes backups under the
        active profile (e.g. ``profiles/MyProfile/pak_patches/``); a restore
        that only looked in ``profiles/default/`` would silently leave every
        zeroed PAK entry invalidated forever (vanilla files become
        unloadable → black screen).  Scanning all profiles also rescues
        backups orphaned by older builds that had that exact bug.
        """
        profiles_root = self.get_profile_root() / "profiles"
        dirs: list[Path] = []
        seen: set[Path] = set()
        # Prefer the active/last-deployed profile first so its backups win.
        preferred = None
        if self._active_profile_dir is not None:
            preferred = self._active_profile_dir / "pak_patches"
        for cand in (preferred, *sorted(profiles_root.glob("*/pak_patches"))):
            if cand is None:
                continue
            rcand = cand.resolve()
            if rcand in seen or not cand.is_dir():
                continue
            seen.add(rcand)
            dirs.append(cand)
        return dirs

    def _deploy_loose_filemap(
        self,
        *,
        filemap: Path,
        destination: Path,
        staging: Path,
        profile_dir: Path,
        mode: LinkMode,
        per_mod_strip: dict[str, list[str]],
        log_fn,
        progress_fn=None,
        state_dir: Path | None = None,
        write_snapshot: bool = True,
        exclude: set[str] | None = None,
    ) -> tuple[int, set[str]]:
        """Place loose files physically or into a private VFS build layer."""
        _log = log_fn or (lambda _: None)

        # RTX-updated RE2/RE3/RE7 need both a destination extension remap and
        # a converted TEX payload. Keep the generated source in profile-local
        # temporary storage until hardlink/copy placement has completed.
        tex_ext_remap = self.pak_hash_extension_remap
        tex_tmp_dir: str | None = None
        file_transform = None
        convert_count = [0]
        if tex_ext_remap:
            profile_dir.mkdir(parents=True, exist_ok=True)
            tex_tmp_dir = tempfile.mkdtemp(prefix="mm_tex_", dir=profile_dir)

            def _tex_transform(src_path: str, _dst_rel: str) -> str | None:
                src_lower = src_path.lower()
                for old_ext, new_ext in tex_ext_remap.items():
                    if src_lower.endswith(old_ext):
                        break
                else:
                    return None
                src_p = Path(src_path)
                if not tex_needs_conversion(src_p):
                    return None
                target_ext = int(new_ext.rsplit(".", 1)[-1])
                converted = (
                    Path(tex_tmp_dir)
                    / f"tex_{convert_count[0]}{new_ext}"
                )
                convert_count[0] += 1
                try:
                    if convert_tex_v10_to_v34(
                        src_p, converted, target_extension=target_ext,
                    ):
                        return str(converted)
                except OSError as exc:
                    if exc.errno == errno.ENOSPC:
                        raise RuntimeError(
                            "Not enough space in the profile directory to "
                            "convert TEX files.\nFree up space on the "
                            f"filesystem containing {profile_dir} and try "
                            "again."
                        ) from exc
                    raise
                return None

            file_transform = _tex_transform

        try:
            result = deploy_filemap_to_root(
                filemap,
                destination,
                staging,
                mode=mode,
                strip_prefixes=self.mod_folder_strip_prefixes,
                per_mod_strip_prefixes=per_mod_strip,
                log_fn=_log,
                progress_fn=progress_fn,
                exclude=exclude,
                path_remap=self.mod_deploy_path_remap or None,
                ext_remap=tex_ext_remap or None,
                file_transform=file_transform,
                state_dir=state_dir,
                write_snapshot=write_snapshot,
            )
        finally:
            # Symlink mode must retain converted sources. VFS always requests
            # hardlinks and therefore safely removes these temporary names.
            if tex_tmp_dir and mode is not LinkMode.SYMLINK:
                shutil.rmtree(tex_tmp_dir, ignore_errors=True)

        if tex_ext_remap and file_transform:
            _log(
                f"  Converted {convert_count[0]} TEX file(s) from pre-RTX "
                "to post-RTX format."
            )
        return result

    def _vfs_populate_data_layer(
        self,
        *,
        destination: Path,
        profile: str,
        filemap: Path,
        staging: Path,
        log_fn=None,
        progress_fn=None,
        **_unused,
    ) -> int:
        """Build the private loose-file root and retain its PAK hash paths."""
        profile_dir = self.get_profile_root() / "profiles" / profile
        metadata_dir = destination.parent / "re-invalidation-metadata"
        metadata_dir.mkdir(parents=True, exist_ok=True)
        pak_sources = self._pak_mod_sources(profile, log_fn=log_fn)
        pak_plan = self._plan_pak_mods(pak_sources, destination, log_fn=log_fn)
        try:
            linked, placed_lower = self._deploy_loose_filemap(
                filemap=filemap,
                destination=destination,
                staging=staging,
                profile_dir=profile_dir,
                mode=LinkMode.HARDLINK,
                per_mod_strip=load_per_mod_strip_prefixes(profile_dir),
                log_fn=log_fn,
                progress_fn=progress_fn,
                state_dir=metadata_dir,
                write_snapshot=False,
                exclude={source.legacy_rel.lower() for source in pak_sources},
            )
        finally:
            shutil.rmtree(metadata_dir, ignore_errors=True)
        # The view is private and discarded on restore: no ownership manifest.
        linked += self._place_pak_mods(
            pak_plan, destination, mode=LinkMode.HARDLINK, record=False,
            heading="  Adding .pak mods to the private view", log_fn=log_fn)
        self._vfs_re_placed_lower = placed_lower
        return linked

    def _vfs_prepare_filemap(
        self, filemap: Path, _staging: Path, log_fn=None,
    ) -> set[str]:
        """Keep transformed/remapped Overwrite entries at one final path.

        The specialized callback above resolves every filemap owner, including
        ``[Overwrite]``. The generic builder must therefore not materialize
        those same upper files again under their original pre-remap names.
        Runtime-created upper files absent from the filemap remain unaffected.
        """
        from Utils.filegraph.deploy import legacy_rows
        entries: set[str] = set()
        for relative, owner in legacy_rows():
            normalized = relative.replace("\\", "/").lower()
            # PAK mods are renamed into the view by _vfs_populate_data_layer;
            # never let the generic builder add them under their staged names.
            if owner == "[Overwrite]" or (
                    self.supports_pak_mods and pak_mods.classify(normalized)):
                entries.add(normalized)
        return entries

    def _patch_pak_files(
        self,
        placed_lower: set[str],
        *,
        profile: str,
        view_root: Path | None = None,
        log_fn=None,
    ) -> int:
        """Apply physical invalidation and mirror it into copied view PAKs.

        The shadow normally hardlinks (or symlinks) vanilla PAKs, so editing
        the physical PAK is immediately visible in the view. On filesystems
        where neither link type is available, materialization falls back to a
        copy; patch that private copy too. Its disposable journal lives inside
        VFS state and never participates in physical Restore.
        """
        _log = log_fn or (lambda _: None)
        if not placed_lower or self._game_path is None:
            return 0

        _log("Step 2: Patching physical PAK files to allow loose-file loading ...")
        ext_remap = self.pak_hash_extension_remap

        def _remap_path(path: str) -> str:
            if ext_remap:
                for old_ext, new_ext in ext_remap.items():
                    if path.endswith(old_ext):
                        return path[:-len(old_ext)] + new_ext
            return path

        hashes = {hash_filepath(_remap_path(path)) for path in placed_lower}
        pak_files = find_pak_files(
            self._game_path,
            exclude_names=(pak_mods.owned_names(self._game_path)
                           if self.supports_pak_mods else ()))
        if not pak_files:
            _log("  [WARN] No re_chunk_000.pak found - PAK patching skipped.")
            return 0

        total_patched = 0
        private_backup_dir: Path | None = None
        if view_root is not None:
            from Utils.vfs import state_dir
            private_backup_dir = state_dir(self, profile) / "view-pak-patches"
        try:
            for index, pak in enumerate(pak_files):
                backup = self._backup_path_for_pak(pak, profile)
                total_patched += patch_pak_file(
                    pak, hashes, backup, log_fn=_log)
                # This physical ledger is intentionally retained as a failsafe
                # even in VFS mode; the Repair PAK Files wizard consumes it.
                if backup.exists():
                    update_root_manifest(
                        self._game_path, pak, backup, log_fn=_log)

                if view_root is None:
                    continue
                try:
                    pak_relative = pak.relative_to(self._game_path)
                except ValueError as exc:
                    raise RuntimeError(
                        f"RE Engine PAK is outside the configured game root: {pak}"
                    ) from exc
                view_pak = view_root / pak_relative
                if not view_pak.is_file():
                    raise RuntimeError(
                        "The private VFS view is missing a required RE Engine "
                        f"PAK: {pak_relative}"
                    )
                # For a hardlink/symlink this is an idempotent no-op because
                # the physical pass already zeroed the shared entry. A copied
                # base PAK receives the same invalidation here.
                patch_pak_file(
                    view_pak,
                    hashes,
                    private_backup_dir / f"{index}.json",
                    log_fn=_log,
                )
        finally:
            if private_backup_dir is not None:
                shutil.rmtree(private_backup_dir, ignore_errors=True)

        if total_patched == 0:
            _log(
                "  [INFO] No matching PAK entries found for deployed files.\n"
                "  This is expected if the mod only adds new files (not "
                "replacements),\n  or if the RE Engine path format needs "
                "adjustment."
            )
        else:
            suffix = "y" if total_patched == 1 else "ies"
            _log(
                f"  PAK patching complete - {total_patched} total "
                f"entr{suffix} invalidated."
            )
        return total_patched

    def _restore_pak_backups(self, patch_dirs, *, log_fn=None) -> int:
        """Restore PAK journals from the supplied profile directories."""
        _log = log_fn or (lambda _: None)
        from Utils.deployment.missing_installation import archive_if_missing

        restored_entries = 0
        for patches_dir in patch_dirs:
            if not patches_dir.is_dir():
                continue
            for backup_file in sorted(patches_dir.glob("*.json")):
                try:
                    saved = json.loads(
                        backup_file.read_text(encoding="utf-8"))
                    pak_path = Path(saved.get("pak", ""))
                except (json.JSONDecodeError, KeyError, OSError):
                    backup_file.unlink(missing_ok=True)
                    continue
                if not archive_if_missing(pak_path, backup_file):
                    restored_entries += restore_pak_file(
                        pak_path, backup_file, log_fn=_log)
            try:
                patches_dir.rmdir()
            except OSError:
                pass
        return restored_entries

    # ---- .pak mods ---------------------------------------------------------
    def _pak_mod_guard(self) -> None:
        """Refuse to deploy over a folder Fluffy Mod Manager still manages.

        Fluffy's renamed mod PAKs are indistinguishable from vanilla patches;
        deploying would hash-patch them as vanilla and corrupt the mods.
        """
        if not self.supports_pak_mods or self._game_path is None:
            return
        marker = pak_mods.fluffy_marker(self._game_path)
        if marker is not None:
            raise RuntimeError(
                f"'{marker.name}' is present in the game folder: Fluffy Mod "
                "Manager still has mods installed.\nUninstall all mods in "
                "Fluffy Mod Manager and verify the game files in Steam, then "
                "deploy again."
            )

    def _pak_mod_sources(self, profile: str,
                         skip_lower: set[str] | None = None,
                         log_fn=None) -> list[pak_mods.PakSource]:
        """PAK mod winners from the pinned plan, lowest priority first."""
        if not self.supports_pak_mods:
            return []
        from Utils.filegraph.deploy import entries
        profile_dir = self.get_profile_root() / "profiles" / profile
        mods = [
            entry for entry in read_modlist(profile_dir / "modlist.txt")
            if not entry.is_separator and not entry.is_group_header
        ]
        order = [entry.name for entry in mods]
        rows = list(entries(include_vortex=False))
        sources = pak_mods.collect_sources(
            rows, order, skip_lower=skip_lower,
            staging_root=self.get_effective_mod_staging_path(),
            enabled={entry.name for entry in mods if entry.enabled})
        if log_fn is not None:
            # PAK files the plan does not recognize as a patch or pak_mods
            # source sit in folders the engine never loads PAKs from. Warn
            # so the user can fix the layout with the load method wizard.
            misplaced = []
            for row in rows:
                legacy = (row.legacy_rel or "").replace("\\", "/").lower()
                if not legacy.endswith(".pak"):
                    continue
                if pak_mods.classify(
                        row.destination or row.legacy_rel) is not None:
                    continue
                if legacy.split("/", 1)[0] in ("natives", "reframework"):
                    continue
                if legacy.rsplit("/", 1)[-1] == "re_chunk_000.pak":
                    continue
                misplaced.append(row)
            for row in misplaced[:10]:
                log_fn(
                    f"  [WARN] {row.mod_name}: {row.legacy_rel} is in a "
                    f"folder the game never loads PAKs from - open the PAK "
                    f"load method wizard to fix it.")
            if len(misplaced) > 10:
                log_fn(f"  [WARN] ... and {len(misplaced) - 10} more "
                       f"misplaced PAK file(s).")
        return sources

    def _plan_pak_mods(self, sources: list[pak_mods.PakSource], root: Path, *,
                       log_fn=None) -> tuple[list[pak_mods.Placement], int]:
        """Number PAK mods for *root* and check no destination is taken.

        Runs before anything is deployed, so a collision with a file Amethyst
        does not own aborts the deploy with the game folder untouched.
        Returns (placements, highest vanilla patch number).
        """
        _log = log_fn or (lambda _: None)
        if not sources or self._game_path is None:
            return [], 0
        owned = pak_mods.owned_names(self._game_path)
        numbers = pak_mods.vanilla_patch_numbers(self._game_path, owned)
        vanilla_max = numbers[-1] if numbers else 0
        if numbers != list(range(1, vanilla_max + 1)):
            _log("  [WARN] The game's patch PAK numbers are not contiguous; "
                 "the engine stops loading at the first missing number.")
        foreign = pak_mods.foreign_pak_mods(self._game_path, owned)
        if foreign:
            _log(f"  [WARN] {len(foreign)} file(s) in pak_mods/ were not "
                 "placed by Amethyst and will interleave with the load "
                 "order: " + ", ".join(foreign[:5]))
        placements = pak_mods.plan_layout(
            sources, vanilla_max, self.pak_mod_patch_reserve)
        for item in placements:
            if os.path.lexists(Path(root) / item.dest_rel):
                raise RuntimeError(
                    f"Cannot deploy PAK mod: {item.dest_rel} already exists "
                    "and was not placed by Amethyst. Remove it (or verify the "
                    "game files) and deploy again.")
        return placements, vanilla_max

    def _place_pak_mods(self, plan: tuple[list[pak_mods.Placement], int],
                        root: Path, *, mode: LinkMode, record: bool,
                        heading: str, log_fn=None) -> int:
        """Place a :meth:`_plan_pak_mods` plan under *root*.

        *heading* starts the log line, so each deploy path can fit it into
        its own step numbering.
        """
        _log = log_fn or (lambda _: None)
        placements, vanilla_max = plan
        if not placements:
            return 0
        _log(f"{heading} "
             f"(game patches end at {pak_mods.patch_name(vanilla_max)}) ...")
        created = pak_mods.place(
            root, placements, mode, log_fn=_log, record=record)
        native = sum(1 for f in created
                     if f.method == pak_mods.METHOD_PATCH and not f.placeholder)
        reframework = sum(1 for f in created
                          if f.method == pak_mods.METHOD_PAK_MODS)
        _log(f"  Deployed {native} native patch PAK(s) and {reframework} "
             "REFramework pak_mods PAK(s).")
        return native + reframework

    def deploy(self, log_fn=None, mode: LinkMode = LinkMode.HARDLINK,
               profile: str = "default", progress_fn=None) -> None:
        """Deploy staged mods and apply the required physical PAK edits.

        Physical mode places loose files in the game root. Profile VFS keeps
        those files in its private resolved view. Both modes must zero matching
        entries in the real PAK archives so the engine falls back to loose
        files; every physical edit retains the established repair journals.

        (Root Folder deployment is handled by the GUI after this returns.)
        """
        _log = log_fn or (lambda _: None)

        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")

        filemap = self.get_effective_filemap_path()
        staging = self.get_effective_mod_staging_path()

        from Utils.filegraph.deploy import input_ready
        if not input_ready():
            raise RuntimeError(
                f"filemap.txt not found: {filemap}\n"
                "Run 'Build Filemap' before deploying."
            )

        profile_dir = self.get_profile_root() / "profiles" / profile
        per_mod_strip = load_per_mod_strip_prefixes(profile_dir)

        if (self._rt_path_remap or self._rt_ext_remap) and self._is_non_rt_branch():
            _log(f"  Steam beta branch '{self._NON_RT_BETA_KEY}' detected - "
                 "legacy build: keeping natives/x64 paths and .tex.10 textures.")

        self._pak_mod_guard()
        # Files a previous physical deploy placed must go before numbering
        # (and before PAK invalidation could see them).
        if self.supports_pak_mods:
            pak_bridge.cleanup_runtime(self._game_path, log_fn=_log)
            pak_mods.remove_owned(self._game_path, log_fn=_log)

        if self.vfs_launch_enabled:
            _log(
                "Step 1: Building a private VFS view for loose RE Engine "
                "mod files ..."
            )
            self._vfs_re_placed_lower: set[str] = set()
            try:
                self._deploy_vfs(
                    profile=profile,
                    filemap=filemap,
                    staging=staging,
                    log_fn=_log,
                    progress_fn=progress_fn,
                )
                placed_lower = set(self._vfs_re_placed_lower)
                from Utils.vfs import effective_shadow_root
                self._patch_pak_files(
                    placed_lower,
                    profile=profile,
                    view_root=effective_shadow_root(self),
                    log_fn=_log,
                )
            except BaseException:
                # PAK patching happens only after the view is published. If a
                # later PAK fails, restore completed journals first and then
                # unpublish the loose-file view so no half-deploy survives.
                self._restore_pak_backups(
                    [self._pak_patches_dir(profile)], log_fn=_log)
                try:
                    from Utils.vfs import cleanup_deployment, has_deployment_state
                    if has_deployment_state(self):
                        cleanup_deployment(
                            self, preserve_upper=True, log_fn=_log)
                except Exception as cleanup_exc:
                    _log(
                        "  WARN: hybrid VFS rollback could not remove the "
                        f"private view: {cleanup_exc}"
                    )
                raise
            finally:
                try:
                    del self._vfs_re_placed_lower
                except AttributeError:
                    pass
            _log(
                f"Hybrid VFS deploy complete. {len(placed_lower)} loose "
                "file(s) are private; vanilla PAK invalidation is physical."
            )
            return

        _log(
            "Step 1: Deploying mod files to game root, backing up "
            "overwritten vanilla files ..."
        )
        custom_exclude = self._deploy_custom_routing_rules(mode, log_fn)
        try:
            pak_sources = self._pak_mod_sources(
                profile, skip_lower=custom_exclude, log_fn=_log)
            # Plan (and check) PAK placements before any loose file or PAK
            # edit, so a placement error leaves the game folder untouched.
            pak_plan = self._plan_pak_mods(
                pak_sources, self._game_path, log_fn=_log)
        except BaseException:
            if self.effective_custom_routing_rules:
                self._restore_custom_routing_rules(log_fn)
            raise
        pak_exclude = {source.legacy_rel.lower() for source in pak_sources}
        linked_mod, placed_lower = self._deploy_loose_filemap(
            filemap=filemap,
            destination=self._game_path,
            staging=staging,
            profile_dir=profile_dir,
            mode=mode,
            per_mod_strip=per_mod_strip,
            log_fn=_log,
            progress_fn=progress_fn,
            exclude=custom_exclude | pak_exclude,
        )
        placed_lower.update(self._custom_routing_destinations_under(
            custom_exclude, self._game_path))
        _log(f"  Deployed {linked_mod} mod file(s).")
        self._patch_pak_files(
            placed_lower, profile=profile, log_fn=_log)
        self._place_pak_mods(
            pak_plan, self._game_path, mode=mode, record=True,
            heading="Step 3: Deploying .pak mods", log_fn=_log)
        _log(f"Deploy complete. {linked_mod} mod file(s) deployed.")

    def restore(self, log_fn=None, progress_fn=None) -> None:
        """Remove deployed mod files, restore vanilla files and PAK entries."""
        _log = log_fn or (lambda _: None)

        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")

        # First: the restore sweep below would otherwise treat these as
        # runtime-created files and move them into overwrite/.
        if self.supports_pak_mods:
            _log("Restore: removing deployed .pak mods ...")
            pak_bridge.cleanup_runtime(self._game_path, log_fn=_log)
            pak_mods.remove_owned(self._game_path, log_fn=_log)

        self._restore_custom_routing_rules(log_fn)

        _profile_dir = self._active_profile_dir
        _entries = read_modlist(_profile_dir / "modlist.txt") if _profile_dir else []
        cleanup_custom_deploy_dirs(_profile_dir, _entries, log_fn=_log, game=self)

        # Restore PAK entries from every profile's pak_patches/ backups.
        # Deploy writes backups under whichever profile was active, so restore
        # must scan all profiles - looking only in default/ would permanently
        # strand zeroed entries patched under a non-default profile.
        _log("Restore: restoring PAK entries from backups ...")
        restored_entries = self._restore_pak_backups(
            self._all_pak_patch_dirs(), log_fn=_log)
        # If the per-profile backups were missing (e.g. stranded by an older
        # build, or Profiles/ partially wiped) fall back to the game-root
        # failsafe manifest so the PAKs are still healed.
        if restored_entries == 0:
            manifest_restored = restore_from_root_manifest(self._game_path, log_fn=_log)
            if manifest_restored:
                _log(f"  Restored {manifest_restored} entr"
                     f"{'y' if manifest_restored == 1 else 'ies'} from game-root manifest.")
                restored_entries += manifest_restored

        if restored_entries == 0:
            _log("  No PAK backups found (nothing to restore).")

        # NB the game-root manifest (.mm_pak_restore.json) is intentionally
        # kept - it is an append-only ledger of every entry the manager has
        # ever invalidated, so the "Repair PAK files" wizard can always re-heal
        # the PAKs even if a future deploy/restore leaves them stranded.

        from Utils.vfs import cleanup_deployment, has_deployment_state
        if has_deployment_state(self):
            _log("Restore: removing the private loose-file VFS view ...")
            cleanup_deployment(self, preserve_upper=True, log_fn=_log)
            filemap_dir = self.get_effective_filemap_path().parent
            physical_state = (
                filemap_dir / "filemap_deployed.txt"
            ).is_file() or (
                filemap_dir / "filemap_backup"
            ).is_dir()
            if not physical_state:
                _log("Restore complete.")
                return
            _log(
                "Restore: a physical loose-file deployment also remains; "
                "restoring it now ..."
            )

        _log("Restore: removing mod files from game root and restoring vanilla backups ...")
        restore_filemap_from_root(
            self.get_effective_filemap_path(),
            self._game_path,
            log_fn=_log,
            restore_whitelist=self.restore_whitelist_matcher(),
        )
        _log("Restore complete.")
