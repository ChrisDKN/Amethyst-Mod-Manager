"""
nexus_meta.py
Read, write, and query Nexus Mods metadata stored in each mod's ``meta.ini``.

The ``meta.ini`` file lives at the root of every mod staging folder and uses
the MO2 ``[General]`` section format::

    [General]
    gameName=skyrimspecialedition
    modid=2014
    fileid=1234
    version=1.5.97
    installationFile=SkyUI_5_2_SE-12604-5-2SE.7z
    installed=2026-02-22T10:30:00
    nexusFileStatus=1

This module provides:

- **NexusModMeta** - data class holding per-mod Nexus info
- **read_meta** / **write_meta** - I/O helpers (non-destructive: preserves
  existing ``meta.ini`` content when writing)
- **scan_installed_mods** - walk a staging root and collect all mods that
  have Nexus metadata (``modid`` > 0)
"""

from __future__ import annotations

import configparser
import copy
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from Utils.app_log import app_log, dev_log
from Utils.atomic_write import atomic_writer
from Utils.mods.metadata import (
    locked_meta_write, meta_file_identity, meta_file_signature, read_meta_ini)
from Utils.mods.version_history import PreviousVersion, read_previous_version


@dataclass
class NexusModMeta:
    """Nexus metadata for a single installed mod."""

    mod_name: str = ""                 # folder name in staging
    game_domain: str = ""              # e.g. "skyrimspecialedition"
    mod_id: int = 0                    # Nexus mod ID
    file_id: int = 0                   # Nexus file ID
    version: str = ""                  # mod version string
    author: str = ""                   # mod author
    uploaded_by: str = ""              # Nexus username that uploaded the mod
    nexus_name: str = ""               # mod name on Nexus (may differ from folder)
    nexus_file_name: str = ""          # per-file display name on Nexus (file_details.name, e.g. "Engine Fixes - Main File")
    installation_file: str = ""        # original archive filename
    file_size: int = 0                 # original archive size in bytes
    installed: str = ""                # ISO-8601 timestamp
    updated: str = ""
    previous_version: PreviousVersion | None = None
    nexus_url: str = ""                # full Nexus mod page URL
    mmb_custom_url: str = ""
    install_random: str = ""
    workshop_app_id: str = ""
    workshop_item_id: str = ""
    workshop_title: str = ""
    workshop_updated: str = ""
    workshop_archive: str = ""
    description: str = ""              # short summary
    category_id: int = 0               # Nexus category
    category_name: str = ""            # Category display name (e.g. Armor, Weapons)
    file_category: str = ""            # MAIN / UPDATE / OPTIONAL / etc
    endorsed: bool = False             # whether the user has endorsed this mod
    latest_file_id: int = 0            # newest known file id (for update checking)
    latest_version: str = ""           # newest known version (for update checking)
    has_update: bool = False           # set by the update checker
    ignore_update: bool = False        # user asked to ignore this update
    ignored_version: str = ""          # latest_version at the time ignore was set
    missing_requirements: str = ""     # semicolon-separated "modId:name" pairs
    nexus_requirements: str = ""       # FULL requirements list, "modId:name" pairs (externals as 0:name)
    ignored_requirements: str = ""     # user-ignored requirement ids, "modId:name" pairs (suppress the ⚠ flag; still listed in the panel)
    is_fomod: bool = False             # True if installed via FOMOD installer
    is_bain: bool = False              # True if installed via BAIN sub-package installer
    root_folder: bool = False          # True if files should deploy to game root
    from_collection: str = ""          # slug of the collection that installed this mod
    collection_ownership: str = ""
    from_collection_bundled: bool = False  # True for mods extracted from collection bundled/ folder
    from_collection_patched: bool = False  # True for mods that received BSDIFF40 patches from a collection
    wabbajack_patched: bool = False    # True for mods that received Octodiff patches during Wabbajack installation
    collection_source_file_id: int = 0  # fileId authored in collection.json before policy resolution
    collection_install_type: str | None = None  # manifest details.type used for game-specific destinations
    collection_optional: bool = False  # manifest ``optional`` flag at collection-install time
    collection_phase: int = 0          # manifest ``phase`` at collection-install time
    xedit_modified_plugins: str = ""   # semicolon-separated plugin names edited in xEdit (set on restore)
    fomod_pending_deps: str = ""       # ';'-separated '+'-joined AND-clauses of fileDependency plugins on FOMOD options the user did NOT select; flags a rerun when a clause becomes fully present in the load order
    fomod_active_deps: str = ""        # ';'-separated '+'-joined AND-clauses of fileDependency plugins on FOMOD options the user DID select; flags a rerun when a clause is no longer fully present (its mod was removed)
    fomod_active_deps_seen: str = ""   # subset of fomod_active_deps observed SATISFIED at least once; the "orphaned patch" flag only fires for these, so a clause that was never satisfied (a hint pattern recorded by an older installer) can't fire it
    fomod_pending_baselined: bool = False  # True once the rerun-flag refresh has evaluated fomod_pending_deps against the first post-install load order and pruned the clauses that already held (deps the wizard showed and the user declined - an informed choice, not a change); cleared by a (re)install
    requirements_state: str = "unknown"

    @property
    def nexus_page_url(self) -> str:
        domain = normalise_game_domain(self.game_domain, preserve_case=True)
        if domain and self.mod_id:
            return f"https://www.nexusmods.com/{domain}/mods/{self.mod_id}"
        return self.nexus_url or ""


# MO2 gameName → Nexus API domain.  Keys are lowercase for lookup.
_MO2_DOMAIN_MAP: dict[str, str] = {
    "skyrimse":              "skyrimspecialedition",
    "skyrim special edition": "skyrimspecialedition",
    "skyrim":                "skyrim",
    "fallout4":              "fallout4",
    "fallout 4":             "fallout4",
    "falloutnv":             "newvegas",
    "fallout3":              "fallout3",
    "oblivion":              "oblivion",
    "morrowind":             "morrowind",
    "starfield":             "starfield",
    "enderal":               "enderal",
    "enderalse":             "enderalspecialedition",
    "cyberpunk2077":         "cyberpunk2077",
    "cyberpunk 2077":        "cyberpunk2077",
    "baldursgate3":          "baldursgate3",
    "baldur's gate 3":       "baldursgate3",
    "stardewvalley":         "stardewvalley",
    "stardew valley":        "stardewvalley",
    "witcher3":              "witcher3",
    "the witcher 3":         "witcher3",
    "thesims3":              "thesims3",
    "the sims 3":            "thesims3",
    "thesims4":              "thesims4",
    "the sims 4":            "thesims4",
}


def normalise_game_domain(raw: str, *, preserve_case: bool = False) -> str:
    """Resolve MO2 aliases, optionally preserving domain casing for URLs."""
    if not raw:
        return ""
    key = raw.strip().lower()
    return _MO2_DOMAIN_MAP.get(key, raw.strip() if preserve_case else key)


# ---------------------------------------------------------------------------
# Read / write helpers
# ---------------------------------------------------------------------------

_SECTION = "General"

# Mapping: meta.ini key → NexusModMeta attribute
_KEY_MAP: dict[str, str] = {
    "gameName":          "game_domain",
    "modid":             "mod_id",
    "fileid":            "file_id",
    "version":           "version",
    "author":            "author",
    "uploadedBy":        "uploaded_by",
    "nexusName":         "nexus_name",
    "nexusFileName":     "nexus_file_name",
    "installationFile":  "installation_file",
    "fileSize":          "file_size",
    "installed":         "installed",
    "updated":           "updated",
    "nexusUrl":          "nexus_url",
    "mmb_custom_url":    "mmb_custom_url",
    "amethystInstallRandom": "install_random",
    "workshopAppId":     "workshop_app_id",
    "workshopItemId":    "workshop_item_id",
    "workshopTitle":     "workshop_title",
    "workshopUpdated":   "workshop_updated",
    "workshopArchive":   "workshop_archive",
    "description":       "description",
    "categoryId":        "category_id",
    "categoryName":      "category_name",
    "fileCategory":      "file_category",
    "endorsed":          "endorsed",
    "latestFileId":      "latest_file_id",
    "latestVersion":     "latest_version",
    "hasUpdate":         "has_update",
    "ignoreUpdate":      "ignore_update",
    "ignoredVersion":    "ignored_version",
    "missingRequirements": "missing_requirements",
    "nexusRequirements": "nexus_requirements",
    "requirementsState": "requirements_state",
    "ignoredRequirements": "ignored_requirements",
    "FOMOD":             "is_fomod",
    "BAIN":              "is_bain",
    "rootFolder":        "root_folder",
    "fromCollection":    "from_collection",
    "collectionOwnership": "collection_ownership",
    "fromCollectionBundled": "from_collection_bundled",
    "fromCollectionPatched": "from_collection_patched",
    "wabbajackPatched": "wabbajack_patched",
    "collectionSourceFileId": "collection_source_file_id",
    "collectionInstallType": "collection_install_type",
    "collectionOptional": "collection_optional",
    "collectionPhase":   "collection_phase",
    "xeditModifiedPlugins": "xedit_modified_plugins",
    "fomodPendingDeps":  "fomod_pending_deps",
    "fomodActiveDeps":   "fomod_active_deps",
    "fomodActiveDepsSeen": "fomod_active_deps_seen",
    "fomodPendingBaselined": "fomod_pending_baselined",
}

# Attributes that are ints
_INT_FIELDS = {"mod_id", "file_id", "category_id", "latest_file_id", "file_size",
               "collection_source_file_id", "collection_phase"}

# Attributes that are bools
_BOOL_FIELDS = {
    "endorsed", "has_update", "ignore_update", "is_fomod", "is_bain",
    "root_folder", "from_collection_bundled", "from_collection_patched",
    "wabbajack_patched",
    "collection_optional", "fomod_pending_baselined",
}


# File identity and timestamps invalidate cached metadata; callers receive a copy.
_META_CACHE: dict[str, tuple[tuple, NexusModMeta]] = {}
_META_CACHE_MAX = 8192


def read_meta(meta_ini_path: Path) -> NexusModMeta:
    """
    Parse a ``meta.ini`` file and return a :class:`NexusModMeta`.

    Missing keys are silently defaulted. Results are cached by file signature.
    """
    path_str = str(meta_ini_path)
    signature = meta_file_signature(path_str)
    if signature is not None:
        entry = _META_CACHE.get(path_str)
        if entry is not None and entry[0] == signature:
            return copy.copy(entry[1])

    signature, cp, _ = read_meta_ini(path_str)

    meta = NexusModMeta()
    meta.mod_name = meta_ini_path.parent.name

    if cp.has_section(_SECTION):
        present = set(cp.options(_SECTION))
        for ini_key, attr in _KEY_MAP.items():
            if ini_key.lower() not in present:
                continue
            raw = cp.get(_SECTION, ini_key, fallback=None,
                         raw=attr == "mmb_custom_url")
            if raw is None:
                continue
            if attr in _INT_FIELDS:
                try:
                    setattr(meta, attr, int(raw))
                except ValueError:
                    pass
            elif attr in _BOOL_FIELDS:
                setattr(meta, attr, raw.lower() in ("true", "1", "yes"))
            else:
                setattr(meta, attr, raw)

    meta.previous_version = read_previous_version(cp)

    if signature is not None:
        if len(_META_CACHE) >= _META_CACHE_MAX:
            for k in list(_META_CACHE.keys())[: _META_CACHE_MAX // 4]:
                _META_CACHE.pop(k, None)
        _META_CACHE[path_str] = (signature, copy.copy(meta))
    return meta


@locked_meta_write
def write_meta(meta_ini_path: Path, meta: NexusModMeta) -> None:
    """
    Write (or update) Nexus metadata into a ``meta.ini`` file.

    Existing content is preserved - only the keys we manage are touched.
    """
    cp = configparser.ConfigParser(interpolation=None)
    # Preserve existing content (e.g. FOMOD flags, notes, etc.)
    if meta_ini_path.is_file():
        cp.read(str(meta_ini_path), encoding="utf-8")

    if not cp.has_section(_SECTION):
        cp.add_section(_SECTION)

    for ini_key, attr in _KEY_MAP.items():
        value = getattr(meta, attr, None)
        if value is None:
            continue
        if attr == "install_random" and not value and cp.has_option(_SECTION, ini_key):
            continue
        if attr == "mmb_custom_url":
            # This user-owned value must survive unrelated metadata writes.
            if not cp.has_option(_SECTION, ini_key):
                cp.set(_SECTION, ini_key, str(value))
            continue
        if attr in _BOOL_FIELDS:
            # Never clobber an existing True flag with False for state set by
            # the installer (FOMOD, collection bundle/patch markers) - those
            # come from a one-shot install step and should survive callers
            # that construct fresh ``NexusModMeta`` objects without them.
            if attr in (
                "is_fomod", "is_bain", "from_collection_bundled",
                "from_collection_patched", "wabbajack_patched",
                "collection_optional",
                "fomod_pending_baselined",
            ) and not value:
                continue
            cp.set(_SECTION, ini_key, "true" if value else "false")
        else:
            # Never clobber the xEdit-modified plugin list with an empty value:
            # it is set by restore_data_core (not the installer), so callers
            # that build a fresh NexusModMeta to update other fields would
            # otherwise wipe it.
            if attr == "xedit_modified_plugins" and not value:
                continue
            if attr == "collection_ownership" and not value:
                continue
            # Same for the FOMOD pending-deps list: written by the FOMOD
            # installer only. A fresh NexusModMeta from an unrelated update
            # (endorse toggle, update check) must not wipe it - the installer
            # clears it explicitly (removing the ini key) when a rerun finds no
            # unselected deps, so it never needs to write an empty value here.
            if attr == "fomod_pending_deps" and not value:
                continue
            # Same for the FOMOD active-deps list (selected options' deps) and
            # its observed-satisfied subset (maintained by the modlist flag
            # refresh, not the installer).
            if attr in ("fomod_active_deps",
                        "fomod_active_deps_seen") and not value:
                continue
            # Same for the archive size: stamped once at install time; callers
            # that build a fresh NexusModMeta must not zero it.
            if attr == "file_size" and not value:
                continue
            # Collection source/phase are stamped by collection installs. Their
            # zero values must not erase existing metadata from unrelated writers.
            if attr in ("collection_source_file_id", "collection_phase") and not value:
                continue
            # Same for the uploader: stamped by the install lookup / update
            # check; a fresh NexusModMeta without it must not blank the value.
            if attr == "uploaded_by" and not value:
                continue
            if attr == "updated" and not value:
                continue
            if attr.startswith("workshop_") and not value:
                continue
            cp.set(_SECTION, ini_key, str(value).replace("%", "%%"))

    meta_ini_path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_writer(meta_ini_path) as f:
        cp.write(f)

    dev_log(f"Wrote meta.ini: {meta_ini_path}")


@locked_meta_write
def set_ignore_update(meta_ini_path: Path, state: bool) -> NexusModMeta:
    meta = read_meta(meta_ini_path)
    meta.ignore_update = bool(state)
    if state:
        meta.has_update = False
        meta.ignored_version = meta.latest_version
    else:
        meta.ignored_version = ""
    write_meta(meta_ini_path, meta)
    return meta


def set_meta_key(meta_ini_path: Path, ini_key: str, value: str) -> None:
    """Set one key in a meta.ini's [General] section, leaving the rest untouched.

    Cheaper and safer than a read/modify/write_meta round-trip for callers that
    only maintain a single bookkeeping key.
    """
    set_meta_keys(meta_ini_path, {ini_key: value})


@locked_meta_write
def set_meta_keys(meta_ini_path: Path, values: dict) -> None:
    """Set several keys in a meta.ini's [General] section in ONE write, leaving
    the rest untouched. A value of ``None`` REMOVES that key."""
    if not meta_ini_path.is_file():
        return
    cp = configparser.ConfigParser(allow_no_value=True, strict=False)
    try:
        cp.read(str(meta_ini_path), encoding="utf-8")
    except configparser.Error:
        return
    if not cp.has_section(_SECTION):
        cp.add_section(_SECTION)
    for ini_key, value in values.items():
        if value is None:
            cp.remove_option(_SECTION, ini_key)
        else:
            cp.set(_SECTION, ini_key, str(value).replace("%", "%%"))
    with atomic_writer(meta_ini_path) as f:
        cp.write(f)


@locked_meta_write
def ensure_installed_stamp(meta_ini_path: Path) -> bool:
    """
    If ``installed`` is missing from meta.ini, backfill it from the file's mtime
    in MO2 format (YYYY-MM-DDTHH:MM:SS) for backwards compatibility.  Returns
    True if a stamp was written.
    """
    if not meta_ini_path.is_file():
        return False
    cp = configparser.ConfigParser()
    cp.read(str(meta_ini_path), encoding="utf-8")
    if not cp.has_section(_SECTION):
        cp.add_section(_SECTION)
    if cp.get(_SECTION, "installed", fallback=""):
        return False
    mtime = meta_ini_path.stat().st_mtime
    dt = datetime.fromtimestamp(mtime)
    cp.set(_SECTION, "installed", dt.strftime("%Y-%m-%dT%H:%M:%S"))
    with atomic_writer(meta_ini_path) as f:
        cp.write(f)
    return True


def build_meta_from_download(
    *,
    game_domain: str,
    mod_id: int,
    file_id: int,
    archive_name: str = "",
    mod_info: Optional[object] = None,        # NexusModInfo
    file_info: Optional[object] = None,       # NexusModFile
    from_collection: str = "",
) -> NexusModMeta:
    """
    Create a :class:`NexusModMeta` from download result + optional API data.

    ``mod_info`` and ``file_info`` are NexusModInfo/NexusModFile if the
    caller chose to fetch them; they enrich the metadata but aren't required.

    ``from_collection`` is the collection slug if this mod is being installed
    as part of a collection; leave empty for manual installs.
    """
    meta = NexusModMeta(
        game_domain=game_domain,
        mod_id=mod_id,
        file_id=file_id,
        installation_file=archive_name,
        installed=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        from_collection=from_collection,
    )

    if mod_info is not None:
        meta.nexus_name = getattr(mod_info, "name", "")
        meta.version = getattr(mod_info, "version", "")
        meta.author = getattr(mod_info, "author", "")
        meta.uploaded_by = getattr(mod_info, "uploaded_by", "") or ""
        meta.description = getattr(mod_info, "summary", "")
        meta.category_id = getattr(mod_info, "category_id", 0)
        meta.category_name = getattr(mod_info, "category_name", "") or ""
        meta.nexus_url = (
            f"https://www.nexusmods.com/{game_domain}/mods/{mod_id}"
        )

    if file_info is not None:
        meta.version = getattr(file_info, "version", "") or meta.version
        meta.file_category = getattr(file_info, "category_name", "")
        meta.nexus_file_name = (
            getattr(file_info, "name", "")
            or getattr(file_info, "file_name", "") or "")

    return meta


def has_reinstall_carryover(installed: "NexusModMeta | None") -> bool:
    """True when an installed meta carries anything merge_reinstall_metadata
    would preserve. Reinstall callers must NOT hand _write_install_meta a
    prebuilt meta otherwise: an identity-less prebuilt short-circuits its
    filename/MD5 Nexus lookup, so a mod that was never identified at install
    time would stay unidentified forever."""
    return installed is not None and bool(
        getattr(installed, "mod_id", 0)
        or getattr(installed, "workshop_item_id", "")
        or getattr(installed, "root_folder", False)
        or getattr(installed, "from_collection", "")
        or getattr(installed, "collection_ownership", "")
        or getattr(installed, "collection_install_type", ""))


def merge_reinstall_metadata(
    refreshed: "NexusModMeta | None",
    installed: "NexusModMeta | None",
) -> NexusModMeta:
    """Build metadata for reinstalling the same installed archive.

    API/download metadata remains authoritative when available.  A local
    reinstall can reuse stable package identity from the installed metadata,
    while install-layout and collection ownership must survive either path.
    Transient update-check state is deliberately excluded (re-derived by the
    next check), as are the collection/Wabbajack patch markers (a plain
    reinstall does not reapply their binary patches, so the badge would lie).
    """
    meta = copy.copy(refreshed) if refreshed is not None else NexusModMeta()
    if installed is None:
        return meta

    stable_identity = (
        "workshop_app_id",
        "workshop_item_id",
        "workshop_title",
        "workshop_updated",
        "workshop_archive",
        "game_domain",
        "mod_id",
        "file_id",
        "version",
        "author",
        "uploaded_by",
        "nexus_name",
        "nexus_file_name",
        "nexus_url",
        "description",
        "category_id",
        "category_name",
        "file_category",
    )
    for field_name in stable_identity:
        if not getattr(meta, field_name):
            setattr(meta, field_name, getattr(installed, field_name))

    # Layout + ownership come from the INSTALLED meta unconditionally - a
    # fresh API/download meta can never know them (build_meta_from_download
    # leaves them at defaults), and losing root_folder flattens a root
    # package's Data/ tree on reinstall (the bug this merge exists to fix).
    meta.root_folder = installed.root_folder
    meta.mmb_custom_url = installed.mmb_custom_url
    meta.install_random = installed.install_random
    meta.from_collection = installed.from_collection
    from Utils.collections.ownership import carry_ownership
    meta.collection_ownership = carry_ownership(installed, meta)
    meta.from_collection_bundled = installed.from_collection_bundled
    meta.collection_source_file_id = installed.collection_source_file_id
    meta.collection_install_type = installed.collection_install_type
    # A dismissed update nag survives reinstalling the SAME file - the update
    # checker un-ignores by itself when a version STRICTLY NEWER than
    # ignored_version appears (nexus_update_checker), so this can't hide a
    # genuinely new update.
    meta.ignore_update = installed.ignore_update
    meta.ignored_version = installed.ignored_version
    return meta


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------

def scan_installed_mods(staging_root: Path) -> list[NexusModMeta]:
    """
    Walk all mod folders under *staging_root* and return metadata for
    those that have a Nexus ``modid`` set (i.e. were installed from Nexus).
    """
    results: list[NexusModMeta] = []
    if not staging_root.is_dir():
        return results

    for folder in sorted(staging_root.iterdir()):
        meta_path = folder / "meta.ini"
        if not meta_path.is_file():
            continue
        meta = read_meta(meta_path)
        if meta.mod_id > 0:
            results.append(meta)

    return results


def parse_req_pairs(raw: str) -> list[tuple[int, str]]:
    """Parse a ``modId:name;modId:name`` requirements string (the format of
    ``missing_requirements`` / ``nexus_requirements``) into (id, name) tuples.
    Malformed parts are skipped; names keep any embedded colons (split-once)."""
    pairs: list[tuple[int, str]] = []
    for part in (raw or "").split(";"):
        part = part.strip()
        if not part:
            continue
        head, _, tail = part.partition(":")
        try:
            rid = int(head.strip())
        except ValueError:
            continue
        pairs.append((rid, tail.strip()))
    return pairs


# (path, file identity) → rootFolder bit, so the per-toggle filemap rebuild doesn't
# re-parse one meta.ini per enabled mod (~500 INI parses ≈ 0.5 s on a big
# modlist just to find a couple of flagged mods). A meta edit changes the identity
# and refreshes its entry; entries for removed mods are dropped on rebuild.
_root_flag_cache: dict[str, tuple[tuple, bool]] = {}


def collect_root_flagged_mods(modlist_path: Path, staging_root: Path,
                              log_fn=None) -> set[str]:
    """Return the set of mods in *modlist_path* whose meta.ini sets
    rootFolder=true - DISABLED mods included. Malformed meta.ini files are
    logged (if *log_fn* is provided) and skipped. Per-file results are
    cached by file identity.

    Disabled mods MUST be included: the set drives rebuild_mod_index /
    rescan_mods_in_index, and the index describes a mod's CONTENT (root mods
    keep their Data/ prefix unstripped) independent of its enabled state.
    Skipping disabled entries meant a root mod that was disabled during a
    Refresh had its index entry rebuilt STRIPPED; enabling it later (no
    rescan on toggle) root-deployed the stripped paths - e.g. a freshly
    wizard-installed SKSE put Scripts/ in the game root instead of Data/.
    For build_filemap the extra names are harmless - it only tests membership
    for mods already in the enabled iteration."""
    from Utils.mods.modlist import read_modlist

    flagged: set[str] = set()
    if not modlist_path.is_file():
        return flagged

    fresh_cache: dict[str, tuple[tuple, bool]] = {}
    for entry in read_modlist(modlist_path):
        if entry.is_separator:
            continue
        meta_path = staging_root / entry.name / "meta.ini"
        try:
            identity = meta_file_identity(meta_path)
        except OSError:
            continue   # no meta.ini
        key = str(meta_path)
        cached = _root_flag_cache.get(key)
        if cached is not None and cached[0] == identity:
            fresh_cache[key] = cached
            if cached[1]:
                flagged.add(entry.name)
            continue
        try:
            is_root = read_meta(meta_path).root_folder
        except Exception as e:
            if log_fn is not None:
                log_fn(f"  WARN: could not read meta.ini for '{entry.name}': {e}")
            else:
                app_log(f"collect_root_flagged_mods: meta.ini unreadable for '{entry.name}': {e}")
            continue
        fresh_cache[key] = (identity, is_root)
        if is_root:
            flagged.add(entry.name)
    # Replace (don't merge) so entries for removed/renamed mods don't
    # accumulate across profile switches.
    _root_flag_cache.clear()
    _root_flag_cache.update(fresh_cache)
    return flagged


# ---------------------------------------------------------------------------
# Filename parsing
# ---------------------------------------------------------------------------

# Nexus download filenames typically end with: -<mod_id>-<version segments>-<file_id_or_timestamp>
# Example: "A StoryWealth - Caves Of The Commonwealth-60927-1-1-1-1758182764"
#           → mod_id=60927, trailing numbers = [1, 1, 1, 1758182764]
_NEXUS_SUFFIX_RE = re.compile(r"-(\d+(?:-\d+)*)$")


@dataclass
class NexusFilenameInfo:
    """Metadata extracted from a Nexus-style archive filename."""
    mod_id: int = 0
    version_parts: list[int] = field(default_factory=list)
    raw_suffix: str = ""

    @property
    def version(self) -> str:
        """Reconstruct a dotted version string from the numeric parts."""
        if self.version_parts:
            return ".".join(str(p) for p in self.version_parts)
        return ""


def parse_nexus_filename(filename_stem: str) -> Optional[NexusFilenameInfo]:
    """
    Try to extract Nexus mod ID and version from a filename stem.

    Nexus download filenames follow the pattern::

        <mod name>-<mod_id>-<version numbers...>

    For example:
        ``A StoryWealth - Caves Of The Commonwealth-60927-1-1-1-1758182764``
          → mod_id=60927, version_parts=[1, 1, 1, 1758182764]

        ``UIExtensions v1-2-0-17561-1-2-0``
          → mod_id=17561, version_parts=[1, 2, 0]

    Returns None if no Nexus-style suffix is found.
    """
    candidates = _nexus_filename_candidates(filename_stem)
    return candidates[0] if candidates else None


def _nexus_filename_candidates(filename_stem: str) -> list[NexusFilenameInfo]:
    m = _NEXUS_SUFFIX_RE.search(filename_stem)
    if not m:
        return []

    parts = m.group(1).split("-")
    later_ids = [i for i, part in enumerate(parts[1:-1], 1) if len(part) >= 3][-4:][::-1]
    version_in_title = re.search(r"(?:^|[ _])v\d+$", filename_stem[:m.start()], re.I)
    if version_in_title and not later_ids:
        return []
    starts = later_ids + [0] if version_in_title else [0] + later_ids

    return [NexusFilenameInfo(
        mod_id=int(parts[i]),
        version_parts=[int(part) for part in parts[i + 1:]],
        raw_suffix="-" + "-".join(parts[i:]),
    ) for i in starts]


# ---------------------------------------------------------------------------
# Auto-detect metadata for manually installed archives
# ---------------------------------------------------------------------------

def managed_download_identity(
    archive_path: Path,
) -> tuple[str, int, int] | None:
    try:
        identity_path = archive_path.with_suffix(
            archive_path.suffix + ".nexus.json")
        identity = json.loads(identity_path.read_text(encoding="utf-8"))
        if not isinstance(identity, dict) or identity.get("version") != 1:
            return None
        domain = normalise_game_domain(
            str(identity.get("game_domain") or ""))
        mod_id = int(identity.get("mod_id") or 0)
        file_id = int(identity.get("file_id") or 0)
        if not domain or mod_id <= 0 or file_id <= 0:
            return None
        return domain, mod_id, file_id
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


def resolve_nexus_meta_for_archive(
    archive_path: Path,
    game_domain: str,
    api: Optional[object] = None,
    log_fn: Optional[callable] = None,
) -> Optional[NexusModMeta]:
    """
    Try to identify a Nexus mod from an archive using:

      1. **Managed identity** - read the sidecar written by Amethyst's Nexus
         downloader.
      2. **Filename parsing** - extract mod_id from the Nexus-style filename
         suffix, then query the API for full details.
      3. **MD5 hash lookup** - hash the archive and query
         ``GET /games/{domain}/mods/md5_search/{hash}``.

    Returns a :class:`NexusModMeta` if identified, or ``None``.
    Managed identity and filename-only partial results work without an API.
    """
    _log = log_fn or (lambda m: None)

    archive_name = archive_path.name
    stem = archive_path.stem
    # Handle double extensions like .tar.gz
    if stem.endswith(".tar"):
        stem = Path(stem).stem

    # --- Strategy 0: exact managed-download sidecar ---
    identity = managed_download_identity(archive_path)
    if (identity is not None
            and identity[0] == normalise_game_domain(game_domain)):
        identity_domain, identity_mod_id, identity_file_id = identity
        _log(
            f"Nexus: Found managed identity for mod {identity_mod_id}, "
            f"file {identity_file_id}.")
        mod_info = None
        file_info = None
        if api is not None:
            try:
                mod_info, file_info = api.get_mod_and_file_info_graphql(
                    identity_domain, identity_mod_id, identity_file_id)
                if file_info is None:
                    file_info = api.get_file_info(
                        identity_domain, identity_mod_id, identity_file_id)
            except Exception as exc:
                _log(f"Nexus: Managed identity lookup failed ({exc}); "
                     "keeping exact local IDs.")
        return build_meta_from_download(
            game_domain=identity_domain,
            mod_id=identity_mod_id,
            file_id=identity_file_id,
            archive_name=archive_name,
            mod_info=mod_info,
            file_info=file_info,
        )

    # --- Strategy 1: parse filename ---
    filename_candidates = _nexus_filename_candidates(stem)
    if api is None:
        if filename_candidates and filename_candidates[0].mod_id > 0:
            fn_info = filename_candidates[0]
            _log(f"Nexus: Detected mod ID {fn_info.mod_id} from filename.")
            # Offline - save what we can from the filename alone.
            _log("Nexus: Not connected - saving mod ID and install date from filename.")
            now = datetime.now(timezone.utc)
            date_version = now.strftime("d%Y.%-m.%-d.0")
            return NexusModMeta(
                game_domain=game_domain,
                mod_id=fn_info.mod_id,
                installation_file=archive_name,
                installed=now.strftime("%Y-%m-%dT%H:%M:%S"),
                version=date_version,
            )
        return None

    for fn_info in filename_candidates:
        if fn_info.mod_id <= 0:
            continue
        _log(f"Nexus: Checking mod ID {fn_info.mod_id} from filename.")
        try:
            files_resp = api.get_mod_files(game_domain, fn_info.mod_id)
            matched_file = next((f for f in files_resp.files
                                 if f.file_name and f.file_name.casefold() == archive_name.casefold()), None)
            if matched_file is None:
                _log(f"Nexus: Mod {fn_info.mod_id} has no file named {archive_name}.")
                continue
            # Use GraphQL for mod info (avoids 2 REST calls: get_mod + get_game_categories)
            mod_info, _ = api.get_mod_and_file_info_graphql(
                game_domain, fn_info.mod_id, file_id=0
            )
            if mod_info is None:
                mod_info = api.get_mod(game_domain, fn_info.mod_id)  # fallback to REST
            if not mod_info or mod_info.mod_id != fn_info.mod_id or not mod_info.name:
                continue
            meta = build_meta_from_download(
                game_domain=game_domain,
                mod_id=fn_info.mod_id,
                file_id=matched_file.file_id,
                archive_name=archive_name,
                mod_info=mod_info,
            )
            meta.version = matched_file.version or matched_file.mod_version or meta.version
            meta.file_category = matched_file.category_name
            meta.nexus_file_name = matched_file.name or ""

            _log(f"Nexus: Identified as '{mod_info.name}' "
                 f"(mod {meta.mod_id}, file {meta.file_id}).")
            return meta
        except Exception as exc:
            _log(f"Nexus: Mod {fn_info.mod_id} filename lookup failed ({exc}).")

    # --- Strategy 2: MD5 hash lookup ---
    _log(f"Nexus: Computing MD5 hash of {archive_name}...")
    try:
        import hashlib
        md5 = hashlib.md5()
        with open(archive_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                md5.update(chunk)
        md5_hex = md5.hexdigest()
        _log(f"Nexus: MD5 = {md5_hex}, searching...")

        results = api.get_file_by_md5(game_domain, md5_hex)
        if isinstance(results, list) and results:
            valid = {}
            live_mods = {}
            for hit in results:
                if not isinstance(hit, dict):
                    continue
                mod_data = hit.get("mod") or {}
                file_data = hit.get("file_details") or {}
                if not isinstance(mod_data, dict) or not isinstance(file_data, dict):
                    continue
                try:
                    mod_id = int(mod_data.get("mod_id") or 0)
                    file_id = int(file_data.get("file_id") or 0)
                except (TypeError, ValueError):
                    continue
                if mod_id <= 0 or file_id <= 0 or not mod_data.get("name") or mod_data.get("available") is False:
                    continue
                if mod_id not in live_mods:
                    try:
                        live_mod, _ = api.get_mod_and_file_info_graphql(
                            game_domain, mod_id, file_id=file_id)
                    except Exception:
                        live_mod = None
                    if live_mod is None:
                        try:
                            live_mod = api.get_mod(game_domain, mod_id)
                        except Exception:
                            live_mod = None
                    live_mods[mod_id] = live_mod
                live_mod = live_mods[mod_id]
                if live_mod is None:
                    continue
                if (live_mod.mod_id != mod_id or not live_mod.name
                        or not getattr(live_mod, "available", True)
                        or getattr(live_mod, "status", "").casefold() in
                        {"deleted", "discarded", "hidden", "removed"}):
                    continue
                valid[mod_id, file_id] = (hit, live_mod)

            exact = [match for match in valid.values() if
                     (match[0]["file_details"].get("file_name") or "").casefold() == archive_name.casefold()]
            matches = exact if exact else list(valid.values())
            if len(matches) != 1:
                _log(f"Nexus: MD5 returned {len(results)} result(s), but no unique usable match.")
                return None
            hit, live_mod = matches[0]
            file_data = hit.get("file_details", {})

            meta = build_meta_from_download(
                game_domain=game_domain,
                mod_id=live_mod.mod_id,
                file_id=int(file_data["file_id"]),
                archive_name=archive_name,
                mod_info=live_mod,
            )
            meta.version = file_data.get("version", "") or file_data.get("mod_version", "") or meta.version
            meta.nexus_file_name = file_data.get("name", "") or file_data.get("file_name", "")
            meta.file_category = file_data.get("category_name", "")
            _log(f"Nexus: MD5 match - '{meta.nexus_name}' "
                 f"(mod {meta.mod_id}, file {meta.file_id}).")
            return meta
        else:
            _log("Nexus: No MD5 match found - this file may not be from Nexus.")
    except Exception as exc:
        _log(f"Nexus: MD5 lookup failed - {exc}")

    return None


def resolve_nexus_meta_for_archive_domains(
    archive_path: Path,
    game_domains: Iterable[str],
    api: Optional[object] = None,
    log_fn: Optional[callable] = None,
) -> Optional[NexusModMeta]:
    """Identify an archive across a game's primary and additional domains.

    A result that identifies the exact Nexus file wins over a filename-only
    mod-page match. If no domain can identify the file, the primary domain's
    partial result preserves the legacy fallback behaviour.
    """
    domains: list[str] = []
    seen: set[str] = set()
    for raw in game_domains:
        domain = normalise_game_domain(raw or "")
        if domain and domain not in seen:
            seen.add(domain)
            domains.append(domain)
    if not domains:
        return None

    identity = managed_download_identity(archive_path)
    if identity is not None and identity[0] in seen:
        domains.remove(identity[0])
        domains.insert(0, identity[0])

    partial: Optional[NexusModMeta] = None
    for domain in domains:
        meta = resolve_nexus_meta_for_archive(
            archive_path, domain, api=api, log_fn=log_fn)
        if meta is None:
            continue
        if meta.file_id > 0:
            return meta
        if partial is None:
            partial = meta
    return partial
