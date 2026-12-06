"""
GUI-neutral core of the ESLifier wizard.

Moved out of wizards/eslifier.py (which imports customtkinter) so the Qt
wizard view can share it: the settings.json writer (MO2 mode, Wine paths)
and the hardlinked prefix-free staging mirror ESLifier scans (its os.walk +
relpath crashes on Wine-prefix ``\\.\\com1`` dosdevices symlinks left inside
tool-as-mod folders).  The fake MO2 instance ESLifier 0.16+ reads is
fabricated by ``Utils.mo2.stub``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from Games.base_game import BaseGame
    from Nexus.nexus_api import NexusAPI, NexusModFile

GITHUB_RELEASES_URL = "https://api.github.com/repos/MaskPlague/ESLifier/releases"
NEXUS_DOMAIN = "skyrimspecialedition"
NEXUS_MOD_ID = 145168
NEXUS_URL = f"https://www.nexusmods.com/{NEXUS_DOMAIN}/mods/{NEXUS_MOD_ID}?tab=files"
EXE_NAME = "ESLifier-SSE.exe"
APP_DIR = "ESLifier"
OUTPUT_NAME = "ESLifier Output"
_BROWSER_ARCHIVE = re.compile(rf"^eslifier[ _-]+{NEXUS_MOD_ID}[ _-]", re.IGNORECASE)


def _noop(_msg: str) -> None:
    pass


def github_release_archive() -> tuple[str, str]:
    from Utils.wizards.archives import fetch_newest_github_asset

    return fetch_newest_github_asset(
        GITHUB_RELEASES_URL, ["eslifier-sse.zip"], extensions={".zip"})


def find_eslifier_exe(game: "BaseGame") -> Path | None:
    from Utils.bethesda.xedit import tool_exe_path
    return (tool_exe_path(game, EXE_NAME, APP_DIR)
            or tool_exe_path(game, "ESLifier.exe", APP_DIR))


def latest_main_file(api: NexusAPI) -> NexusModFile:
    files = api.get_mod_files(NEXUS_DOMAIN, NEXUS_MOD_ID).files
    main = [file for file in files if file.category_id == 1
            or (file.category_name or "").strip().upper() == "MAIN"]
    if not main:
        raise RuntimeError("Nexus Mods returned no ESLifier Main files.")
    return max(main, key=lambda file: (file.uploaded_timestamp, file.file_id))


def find_browser_archive(*, since: float) -> Path | None:
    from Nexus.nexus_download import _zip_is_intact
    from Utils.downloads.locations import get_effective_download_locations
    from Utils.wizards.archives import is_archive

    candidates = []
    for folder in get_effective_download_locations():
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for path in entries:
            if not _BROWSER_ARCHIVE.match(path.name) or not is_archive(path.name):
                continue
            try:
                modified = path.stat().st_mtime
                if modified >= since and path.is_file() and _zip_is_intact(path):
                    candidates.append((modified, path))
            except OSError:
                continue
    return max(candidates, default=(0, None), key=lambda item: item[0])[1]


def install_eslifier_archive(game: BaseGame, archive: Path,
                            log_fn: Callable[[str], None] = _noop, *,
                            checkpoint: Callable[[], None] = lambda: None) -> Path:
    from Utils.wizards.applications import (
        install_application_payload, prepare_application_payload,
    )

    choice = {"app_dir": APP_DIR, "exe_name": EXE_NAME, "label": "ESLifier"}
    with prepare_application_payload(archive, choice, log_fn=log_fn,
                                     checkpoint=checkpoint) as payload:
        if Path("bsarch/BSArch.exe") not in payload.files:
            raise RuntimeError("The ESLifier archive is missing bsarch/BSArch.exe.")
        target, _ = install_application_payload(game, payload, choice,
                                                log_fn=log_fn, family="eslifier",
                                                checkpoint=checkpoint)
    return target / EXE_NAME


def _safe_profile_name(profile: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in profile)


def write_settings(game: "BaseGame", exe: Path, pfx: Path, profile: str,
                   log_fn: Callable[[str], None] = _noop) -> "Path | None":
    """Write/merge ESLifier_Data/settings.json next to the exe and return the
    scan-mirror path (None when scanning staging directly).

    All paths are stored as Wine (Z:\\) paths because ESLifier walks and
    opens them from inside the Proton prefix. Existing user-tweaked keys are
    preserved; only the path/mode keys we manage are overwritten.

    ESLifier 0.16+ dropped the explicit MO2-mode path keys: it now takes an
    MO2 instance folder (``mo2_base_path``) plus a profile name and derives
    the mods folder, overwrite folder, modlist.txt and plugins.txt itself
    from ``ModOrganizer.ini``. We fabricate a minimal fake instance inside
    ESLifier_Data whose ini points the mods folder at the prefix-free scan
    mirror and whose single profile holds the filtered modlist plus a copy
    of the real plugins.txt. The pre-0.16 keys are still written alongside
    so an already-installed older ESLifier keeps working.
    """
    from Utils.mo2.stub import (
        disable_wine_incompatible_names, drop_prefix_mods, write_mo2_stub,
    )
    from Utils.wine.paths import to_wine_path

    game.set_active_profile_dir(
        game.get_profile_root() / "profiles" / profile
    )
    # Reload so this profile's game/prefix path overrides apply.
    game.load_paths()

    staging = game.get_effective_mod_staging_path()
    overwrite = game.get_effective_overwrite_path()
    profile_dir = game.get_profile_root() / "profiles" / profile
    plugins_txt = profile_dir / "plugins.txt"
    modlist_txt = profile_dir / "modlist.txt"

    overwrite.mkdir(parents=True, exist_ok=True)

    settings_dir = exe.parent / "ESLifier_Data"
    settings_file = settings_dir / "settings.json"
    settings_dir.mkdir(parents=True, exist_ok=True)

    # ESLifier walks every enabled mod's folder with os.walk + os.path.relpath.
    # Tool wizards that run a tool installed as a mod (Pandora, BodySlide, …)
    # leave an isolated Wine prefix (prefix_<ProtonName>/) inside that mod's
    # staging folder. Those prefixes contain dosdevices/com1..6 symlinks which
    # Wine reports as being on mount '\\.\com1' - relpath then crashes ESLifier
    # with "path is on mount '\\.\com1', start on mount 'Z:'".
    #
    # Build a hardlinked mirror of the staging folder that omits every
    # prefix_*/ directory, and point ESLifier's scan path at the mirror so it
    # can never descend into a Wine prefix. Output still goes to the real
    # staging folder so the "ESLifier Output" mod lands in the mod list.
    scan_root = build_mods_mirror(staging, profile, settings_dir, log_fn)
    scan_mirror = scan_root if scan_root != staging else None

    # Fake MO2 instance for ESLifier 0.16+. It lists <profiles_dir>/ to
    # populate its profile dropdown and reads modlist.txt/plugins.txt from
    # <profiles_dir>/<profile>/, so the instance needs exactly one profile
    # folder carrying both files. ESLifier only ever reads them, so plain
    # copies are safe. Its configparser (interpolation off) reads just the
    # mod_directory / overwrite_directory / profiles_directory keys and
    # ignores everything else the stub writes. The stub's modlist drops
    # prefix-carrying mods (keeps ESLifier's enabled set in sync with the
    # mirror); pre-0.16 versions read the same copy via mo2_modlist_txt_path.
    instance_dir = settings_dir / f"mo2_instance_{_safe_profile_name(profile)}"
    modlist_for_eslifier = instance_dir / "profiles" / profile / "modlist.txt"
    try:
        write_mo2_stub(
            instance_dir,
            prefix=pfx,
            mod_directory=scan_root,
            profile_name=profile,
            modlist_src=modlist_txt,
            overwrite_dir=overwrite,
            plugins_txt=plugins_txt,
            modlist_transforms=[
                drop_prefix_mods(staging),
                disable_wine_incompatible_names(),
            ],
            log_fn=log_fn,
        )
    except (OSError, RuntimeError) as exc:
        log_fn(f"could not build the fake MO2 instance ({exc})")
        modlist_for_eslifier = modlist_txt

    existing: dict = {}
    if settings_file.is_file():
        try:
            existing = json.loads(settings_file.read_text(encoding="utf-8"))
            if not isinstance(existing, dict):
                existing = {}
        except (OSError, ValueError):
            existing = {}

    existing.update({
        # ESLifier 0.16+ keys. On load it migrates a present mo2_mode=True to
        # mod_manager_mode=2, so writing both stays consistent.
        "mod_manager_mode":     2,
        "mo2_base_path":        to_wine_path(instance_dir, pfx),
        "mo2_profile":          profile,
        "mo2_profiles_dir":     to_wine_path(instance_dir / "profiles", pfx),
        # Pre-0.16 keys, kept for already-installed older ESLifiers.
        "mo2_mode": True,
        # In MO2 mode "skyrim_folder_path" is actually the MO2 mods folder.
        # Point it at the prefix-free mirror so ESLifier never walks into a
        # Wine prefix; output still goes to the real staging folder.
        "skyrim_folder_path":   to_wine_path(scan_root, pfx),
        "output_folder_path":   to_wine_path(staging, pfx),
        "output_folder_name":   existing.get("output_folder_name") or OUTPUT_NAME,
        "overwrite_path":       to_wine_path(overwrite, pfx),
        "plugins_txt_path":     to_wine_path(plugins_txt, pfx),
        "mo2_modlist_txt_path": to_wine_path(modlist_for_eslifier, pfx),
    })

    settings_file.write_text(
        json.dumps(existing, ensure_ascii=False, indent=4),
        encoding="utf-8",
    )
    log_fn(f"wrote settings → {settings_file}")
    log_fn(f"  MO2 instance: {instance_dir}")
    log_fn(f"  scan folder:  {scan_root}")
    log_fn(f"  output:       {staging}")
    log_fn(f"  overwrite:    {overwrite}")
    log_fn(f"  plugins.txt:  {plugins_txt}")
    log_fn(f"  modlist.txt:  {modlist_for_eslifier}")
    return scan_mirror


def build_mods_mirror(staging: Path, profile: str, settings_dir: Path,
                      log_fn: Callable[[str], None] = _noop) -> Path:
    """Build a hardlinked mirror of *staging* that omits every ``prefix_*``
    directory, and return the mirror root.

    Mirroring with hardlinks is cheap (no data copied). Falls back to
    returning *staging* unchanged if the mirror can't be built.

    The mirror lives inside the ESLifier app dir
    (``<app>/ESLifier_Data/scan_<profile>/``). Hardlinks need the mirror on
    the same filesystem as *staging*; the Applications folder is a sibling of
    ``mods/`` under the profile root, so in practice they always match, and
    :func:`mirror_tree` falls back to a symlink on failure. Rebuilt from
    scratch each run so it always reflects the current load order.
    """
    mirror = settings_dir / f"scan_{_safe_profile_name(profile)}"

    try:
        if mirror.exists():
            shutil.rmtree(mirror)
        mirror.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log_fn(f"could not prepare mods mirror ({exc}); scanning staging directly.")
        return staging

    skipped: list[str] = []
    try:
        for entry in os.scandir(staging):
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.name == mirror.name:
                continue
            src_mod = Path(entry.path)
            dst_mod = mirror / entry.name
            mirror_tree(src_mod, dst_mod, skipped)
    except OSError as exc:
        log_fn(f"error building mods mirror ({exc}); scanning staging directly.")
        shutil.rmtree(mirror, ignore_errors=True)
        return staging

    if skipped:
        log_fn(f"omitted {len(skipped)} Wine prefix folder(s) from the scan "
               "mirror: " + ", ".join(skipped))
    log_fn(f"built scan mirror at {mirror}")
    return mirror


def mirror_tree(src: Path, dst: Path, skipped: list[str]) -> None:
    """Recursively mirror files under *src* into *dst*, skipping any
    ``prefix_*`` directory (appending its path to *skipped*).

    Each file is hardlinked; on failure it falls back to a symlink. Both
    avoid copying data (the mods folder can be many GB). If neither works the
    ``OSError`` propagates so the caller can abandon the mirror and scan the
    real staging folder directly instead of copying."""
    dst.mkdir(parents=True, exist_ok=True)
    try:
        entries = list(os.scandir(src))
    except OSError:
        return
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            if entry.name.startswith("prefix_"):
                skipped.append(str(Path(entry.path)))
                continue
            mirror_tree(Path(entry.path), dst / entry.name, skipped)
        elif entry.is_file(follow_symlinks=False):
            target = dst / entry.name
            # Prefer a hardlink (cheapest, shares inode). If that fails
            # (cross-device, link count, …), fall back to an absolute symlink
            # to the real file - still no data copied. A file symlink can't
            # lead Wine's os.walk into a prefix_* dir because those are
            # pruned at the directory level above, so this stays safe against
            # the com1 crash.
            try:
                os.link(entry.path, target)
            except OSError:
                os.symlink(entry.path, target)
        elif entry.is_symlink():
            # Preserve symlinks (e.g. deployed loose files) verbatim.
            try:
                os.symlink(os.readlink(entry.path), dst / entry.name)
            except OSError:
                pass


def cleanup_scan_mirror(mirror: "Path | None",
                        log_fn: Callable[[str], None] = _noop) -> None:
    """Remove the hardlinked scan mirror built for this run, if any."""
    if not mirror:
        return
    try:
        shutil.rmtree(mirror, ignore_errors=True)
        log_fn(f"removed scan mirror {mirror}")
    except OSError:
        pass
