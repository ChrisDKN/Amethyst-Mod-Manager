"""Turn game rules and raw mod manifests into filegraph candidate batches.

All filesystem and game-specific interpretation lives here.  Reconciliation
after an enable/disable/reorder submits only a compact ``ProfileIntent`` to
Rust; it never walks mod directories or serializes a complete winner map.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable

from Utils.deployment.vortex import (
    FLAG_VORTEX_ROUTE, INSTRUCTIONS, METADATA_NAMES, mod_types, read_instructions, resolve_routes,
)
from Utils.filegraph.models import FileGraphCancelled, RefreshProgress
from Utils.filegraph.constants import (FLAG_CONFLICT_IGNORED, FLAG_INTERNAL_RESOURCE_CONFLICT,
                                      FLAG_RESOURCE_SCAN_FAILED,
                                      OVERWRITE_NAME, ROOT_FOLDER_NAME)
from Utils.filegraph.link_changes import ctime_ns, load_changes
from Utils.filegraph.paths import mod_strip_args
from Utils.filegraph.archives import (
    ArchiveFile, owning_plugin, pak_name_rank, scan_mod_archives,
)
from Utils.filegraph.identities import (
    bg3_uuid_conflicts_enabled, is_multipart_pak,
)
from Utils.games.conflict_blacklist import path_is_ignored
from Utils.games.frameworks import framework_exe_candidates

# Candidate flags consumed directly by ConflictSummary/UI filters.
FLAG_PRE_RTX = 1 << 0
FLAG_ROOT_RULE = 1 << 1
FLAG_PLUGIN = 1 << 2
FLAG_ARCHIVE = 1 << 3
FLAG_FRAMEWORK = 1 << 4
FLAG_TEXT = 1 << 5
# Raw-inventory-only marker: the retired mod index retained this file after
# the game's install-extension filter.  Candidate flags never need it, but
# inventory filters and wizard/plugin scans use it to preserve index parity
# while the catalog still keeps a complete raw manifest.
FLAG_INDEXED = 1 << 6
# Raw-inventory identity for a plugin that the game's routing places at the
# top of its plugin directory.  This is intentionally independent of profile
# exclusions: plugin-state cleanup uses it to distinguish a disabled mod's
# plugin from a genuinely stale plugins.txt entry.
FLAG_STAGED_PLUGIN = 1 << 7
# The retired index's normal/root partition for raw-inventory consumers.  This
# does not activate the file when profile exclusions suppress its candidate.
FLAG_INDEX_ROOT = 1 << 8

_TEXT_EXTENSIONS = (
    ".ini", ".json", ".toml", ".txt", ".cfg", ".conf", ".config",
    ".yaml", ".yml", ".xml", ".log", ".md",
)


def _catalog_timestamp_ns(value: int) -> int:
    if -(1 << 63) <= value < (1 << 63):
        return value
    # Native records and deployment fingerprints store timestamps as i64.
    return int.from_bytes(hashlib.blake2b(
        str(value).encode("ascii"), digest_size=8,
        person=b"filegraph-time").digest(), "little", signed=True)


@dataclass(frozen=True, slots=True)
class RawFile:
    relative: bytes
    display: str
    size: int
    mtime_ns: int
    ordinal: int
    ctime_ns: int = 0

    def __post_init__(self):
        object.__setattr__(self, "mtime_ns", _catalog_timestamp_ns(self.mtime_ns))
        object.__setattr__(self, "ctime_ns", _catalog_timestamp_ns(self.ctime_ns))


class RawInventory(list[RawFile]):
    def __init__(self, files=(), *, archives=(), metadata_paths=None):
        super().__init__(files)
        self.archives = list(archives)
        self.metadata_paths = metadata_paths


@dataclass(frozen=True, slots=True)
class _Route:
    target: str
    destination_key: bytes
    destination_display: str
    legacy_rel: str
    root: bool = False
    root_rule: bool = False
    # Whether BaseGame's destination-only path/extension remaps still need to
    # be applied. Handler, UE, custom, and separator routes already describe
    # their final domain and must not be remapped a second time.
    deploy_remap: bool = True
    vortex: bool = False
    default_route: bool = False


def _wire_path(value: str) -> bytes:
    return value.replace("\\", "/").lower().encode(
        "utf-8", "surrogateescape")


def _display_path(value: bytes) -> str:
    return os.fsdecode(value).replace("\\", "/")


def _normalise_mod_key(name: str) -> str:
    return name.lower() if name in (OVERWRITE_NAME, ROOT_FOLDER_NAME) else name


def _cancelled(cancel) -> bool:
    if cancel is None:
        return False
    fn = getattr(cancel, "is_cancelled", None)
    return bool(fn()) if callable(fn) else bool(getattr(cancel, "cancelled", False))


def _check_cancel(cancel) -> None:
    if _cancelled(cancel):
        raise FileGraphCancelled("filegraph operation cancelled")


_shared_inventory = ContextVar("filegraph_shared_inventory", default=None)


@contextmanager
def shared_inventory_scope(inventory):
    token = _shared_inventory.set(inventory)
    try:
        yield
    finally:
        _shared_inventory.reset(token)


class SharedInventory:
    """Reuse source inventory while the caller holds shared mods unchanged."""
    def __init__(self, mods_root: Path):
        self.root = mods_root.resolve()
        self.files = {}
        self.archives = {}
        self.fingerprints = {}

    def fingerprint(self, files):
        key = id(files)
        if key not in self.fingerprints:
            self.fingerprints[key] = files, manifest_fingerprint(files)
        return self.fingerprints[key][1]

    def key(self, root: Path):
        resolved = root.resolve()
        if resolved.parent != self.root:
            return None
        info = resolved.stat()
        return (str(resolved), info.st_dev, info.st_ino,
                info.st_mtime_ns, info.st_ctime_ns)

    def scan(self, adapter, root: Path, cancel):
        _check_cancel(cancel)
        key = self.key(root)
        if key is None:
            return adapter._scan_root(root, cancel=cancel)
        exclusions = frozenset(str(name).lower() for name in
                               (getattr(adapter.game, "filemap_exclude_dirs", None) or ()))
        extensions = frozenset(str(ext).lower() for ext in
                               (getattr(adapter.game, "archive_extensions", None) or ()))
        key = key, exclusions, extensions
        if key not in self.files:
            self.files[key] = adapter._scan_root(root, cancel=cancel)
        if self.files[key].metadata_paths is not None:
            adapter._vortex_discovery[root] = self.files[key].metadata_paths
        return self.files[key]


def manifest_fingerprint(files):
    fingerprint = hashlib.blake2b(digest_size=24)
    fingerprint.update(b"filegraph-inventory-v2\0")
    for raw in files:
        fingerprint.update(len(raw.relative).to_bytes(4, "little"))
        fingerprint.update(raw.relative)
        fingerprint.update(raw.size.to_bytes(8, "little", signed=False))
        fingerprint.update(raw.mtime_ns.to_bytes(8, "little", signed=True))
        fingerprint.update(raw.ctime_ns.to_bytes(8, "little", signed=True))
    for archive in sorted(getattr(files, "archives", ()), key=lambda item: item.relative):
        relative = os.fsencode(archive.relative)
        fingerprint.update(len(relative).to_bytes(4, "little"))
        fingerprint.update(relative)
        for value in (archive.stat.st_dev, archive.stat.st_ino, archive.stat.st_size,
                      archive.stat.st_mtime_ns, archive.catalog_ctime_ns):
            fingerprint.update(str(value).encode("ascii") + b"\0")
    return fingerprint.digest()


def _json_default(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset, tuple)):
        return sorted(map(str, value))
    if hasattr(value, "__dict__"):
        return {
            key: item for key, item in vars(value).items()
            if not key.startswith("_")
        }
    return str(value)


def _hash_payload(value) -> bytes:
    payload = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        default=_json_default,
    ).encode("utf-8", "surrogateescape")
    return hashlib.blake2b(payload, digest_size=20).digest()


class GameCandidateAdapter:
    """Build complete per-mod candidates using one whole-manifest pass."""

    def __init__(self, game, profile_dir: Path, *, log_fn=None,
                 staging_dir: Path | None = None):
        self.game = game
        self.profile_dir = Path(profile_dir)
        self.staging = (Path(staging_dir) if staging_dir is not None
                        else Path(game.get_effective_mod_staging_path()))
        self.library_root = self.staging.parent
        self.overwrite = self.library_root / "overwrite"
        self.root_folder = self.library_root / "Root_Folder"
        self.log = log_fn or (lambda _message: None)
        self._root_mods: set[str] = set()
        self._raw_root_files: dict[str, set[str]] = {}
        self._raw_excluded: dict[str, set[str]] = {}
        self._per_mod_strips: dict[str, list[str]] = {}
        self._archive_units: list[tuple[tuple, str]] = []
        self._archive_order: list[str] = []
        self._plugin_rank: dict[str, int] = {}
        self._mod_low_rank: dict[str, int] = {}
        self._top_level_exempt: set[str] = set()
        self._normalize_folder_case = True
        self._per_mod_deploy: dict[str, Path] = {}
        self._handler_mod_deploy: dict[str, tuple] = {}
        self._raw_route_mods: set[str] = set()
        self._rules_hash_cache: bytes | None = None
        self._variant_rules_hash_cache: bytes | None = None
        self.resource_prebuilt: dict[str, Path] = {}
        self.resource_baseline_key = ""
        self._resource_context: str | None = None
        self._failed_resource_scans: set[str] = set()
        self._vortex_instructions: dict = {}
        self._vortex_discovery: dict = {}
        self.scan_timings: dict[str, float] = {}
        self._refresh_profile_rules()

    def _record_scan_time(self, phase: str, started: float) -> None:
        self.scan_timings[phase] = (
            self.scan_timings.get(phase, 0.0) + time.perf_counter() - started)

    def _refresh_profile_rules(self) -> None:
        self._vortex_instructions.clear()
        self._vortex_discovery.clear()
        self._rules_hash_cache = None
        self._variant_rules_hash_cache = None
        self._resource_context = None
        self._refresh_blacklist()
        modlist = self.profile_dir / "modlist.txt"
        try:
            from Nexus.nexus_meta import collect_root_flagged_mods
            self._root_mods = collect_root_flagged_mods(
                modlist, self.staging, log_fn=self.log)
        except Exception as exc:
            self.log(f"Root-folder rule scan warning: {exc}")
            self._root_mods = set()
        try:
            from Utils.mods.files import excluded_raw_by_mod
            self._raw_excluded = excluded_raw_by_mod(self.profile_dir)
        except Exception:
            self._raw_excluded = {}
        try:
            from Utils.profiles.state import read_root_mod_files
            self._raw_root_files = {
                name: {str(path).replace("\\", "/").lower() for path in paths}
                for name, paths in read_root_mod_files(
                    self.profile_dir, None).items()
            }
        except Exception:
            self._raw_root_files = {}
        try:
            from Utils.deployment import load_per_mod_strip_prefixes
            self._per_mod_strips = load_per_mod_strip_prefixes(self.profile_dir)
        except Exception:
            self._per_mod_strips = {}
        try:
            from Utils.deployment.shared import (
                expand_separator_deploy_paths, expand_separator_raw_deploy,
                load_separator_deploy_paths,
            )
            from Utils.mods.modlist import read_modlist
            separators = load_separator_deploy_paths(self.profile_dir)
            entries = (read_modlist(self.profile_dir / "modlist.txt")
                       if separators else [])
            self._per_mod_deploy = expand_separator_deploy_paths(
                separators, entries)
            self._raw_route_mods = expand_separator_raw_deploy(
                separators, entries)
        except Exception:
            self._per_mod_deploy = {}
            self._raw_route_mods = set()
            entries = []
        try:
            if not entries:
                from Utils.mods.modlist import read_modlist
                entries = read_modlist(self.profile_dir / "modlist.txt")
            hook = getattr(self.game, "mod_deploy_specs", None)
            self._handler_mod_deploy = (
                dict(hook(self.profile_dir, self.staging,
                          [e.name for e in entries if not e.is_separator]) or {})
                if callable(hook) else {}
            )
            for name in self._per_mod_deploy:
                self._handler_mod_deploy.pop(name, None)
        except Exception as exc:
            self.log(f"Handler destination scan warning: {exc}")
            self._handler_mod_deploy = {}
        self._top_level_exempt = self._top_level_exempt_mods()
        try:
            from Utils.ui.config import load_normalize_folder_case
            self._normalize_folder_case = bool(
                getattr(self.game, "normalize_folder_case", True)
                and load_normalize_folder_case())
        except Exception:
            self._normalize_folder_case = bool(
                getattr(self.game, "normalize_folder_case", True))
        self._prepare_scan_rules()

    def _prepare_scan_rules(self):
        game = self.game
        self._install_exts = tuple(str(ext).lower() for ext in
                                   (getattr(game, "mod_install_extensions", None) or ()))
        self._plugin_exts = tuple(str(ext).lower() for ext in
                                  (getattr(game, "plugin_extensions", None) or ()))
        self._archive_exts = tuple(str(ext).lower() for ext in
                                   (getattr(game, "archive_extensions", None) or ()))
        self._strip_prefixes = {str(value).lower() for value in
                               (getattr(game, "mod_folder_strip_prefixes", None) or ())}
        self._required_top = {str(value).lower() for value in
                              (getattr(game, "mod_required_top_level_folders", None) or ())}
        self._filter_top = bool(getattr(game, "filemap_exclude_unknown_top_level", False))
        self._excluded_loose = tuple(str(value).lower() for value in
                                    (getattr(game, "excluded_loose_filenames", None) or ()))
        self._flag_remaps = tuple(str(value).replace("\\", "/").strip("/").lower()
                                 for value in (getattr(game, "mod_deploy_path_remap", {}) or {}))
        try:
            self._framework_names = {
                str(path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
                for value in (getattr(game, "frameworks", {}) or {}).values()
                for path in framework_exe_candidates(value)
            }
        except Exception:
            self._framework_names = set()
        self._handler_extensions = {
            name: tuple(str(ext).casefold() for ext in (spec[2] if len(spec) > 2 else ()))
            for name, spec in self._handler_mod_deploy.items()
        }
        self._strip_rules = {}
        self._path_flags = {}
        self._ignored_paths = {}
        self._custom_claim_cache = {}

    def _refresh_blacklist(self) -> None:
        from Utils.games.conflict_blacklist import effective_rules, load_overrides
        from Utils.games.routing_rules import get_rules
        default_domain = self._default_domain()
        if default_domain != getattr(self, "_default_route_domain", None):
            self._default_route_domain = default_domain
            self._rules_hash_cache = None
            self._variant_rules_hash_cache = None
        root_getter = getattr(self.game, "get_root_deploy_path", None)
        root_path = root_getter(self.profile_dir) if callable(root_getter) else self.game.get_game_path()
        game_path = self.game.get_game_path()
        root_domain = None
        if root_path is not None and game_path is not None:
            root_path, game_path = Path(root_path).resolve(), Path(game_path).resolve()
            if root_path != game_path:
                try:
                    project_prefix = game_path.relative_to(root_path).as_posix()
                except ValueError:
                    project_prefix = ""
                root_domain = str(root_path), project_prefix
        if root_domain != getattr(self, "_root_route_domain", None):
            self._root_route_domain = root_domain
            self._rules_hash_cache = None
            self._variant_rules_hash_cache = None
        overrides = load_overrides(self.game)
        rules = effective_rules(self.game, overrides)
        if rules != getattr(self, "_ignore_rules", None):
            self._ignore_rules = rules
            self._rules_hash_cache = None
        conflict_rules = effective_rules(self.game, overrides, conflict_only=True)
        previous_conflict_rules = (
            getattr(self, "_conflict_detection_ignore", None),
            getattr(self, "_conflict_detection_ignore_folders", None),
        )
        if conflict_rules != previous_conflict_rules:
            (self._conflict_detection_ignore,
             self._conflict_detection_ignore_folders) = conflict_rules
            self._rules_hash_cache = None
            self._variant_rules_hash_cache = None
        routing = get_rules(self.game)
        if routing != getattr(self, "_routing_rules", None):
            self._routing_rules = routing
            self._rules_hash_cache = None
            self._variant_rules_hash_cache = None
        customized = getattr(self.game, "_routing_overrides_active", False)
        if customized != getattr(self, "_routing_overrides_active", None):
            self._routing_overrides_active = customized
            self._rules_hash_cache = None
            self._variant_rules_hash_cache = None

    def rules_hash(self) -> bytes:
        return self.rules_hash_for(self._ignore_rules)

    def rules_hash_for(self, ignore_rules) -> bytes:
        if ignore_rules == self._ignore_rules and self._rules_hash_cache is not None:
            return self._rules_hash_cache
        relevant = self._rules_payload()
        relevant.update({
            "ignore_files": ignore_rules[0],
            "ignore_folders": ignore_rules[1],
        })
        value = _hash_payload(relevant)
        if ignore_rules == self._ignore_rules:
            self._rules_hash_cache = value
        return value

    def blacklist_hash(self, ignore_rules=None) -> bytes:
        filenames, folders = ignore_rules or self._ignore_rules
        return _hash_payload({"files": filenames, "folders": folders})

    def _rules_payload(self) -> dict:
        game = self.game
        from Utils.filegraph.native import ENGINE_REVISION, RULES_REVISION
        manifest_context = getattr(game, "filegraph_manifest_context", None)
        return {
            **({"manifest_context": self._resource_context or manifest_context()}
               if callable(manifest_context) else {}),
            "engine_revision": ENGINE_REVISION,
            "rules_revision": RULES_REVISION,
            "ignore_legacy_zip_directory_markers": True,
            "game_id": getattr(game, "game_id", getattr(game, "name", "")),
            **({"handler_routing_revision": game.filegraph_routing_revision}
               if getattr(game, "filegraph_routing_revision", 0) else {}),
            "default_domain": self._default_route_domain,
            **({"root_domain": self._root_route_domain}
               if getattr(self, "_root_route_domain", None) else {}),
            "strip": getattr(game, "mod_folder_strip_prefixes", ()),
            "post_strip": getattr(game, "mod_folder_strip_prefixes_post", ()),
            "extensions": getattr(game, "mod_install_extensions", ()),
            "exclude_dirs": getattr(game, "filemap_exclude_dirs", ()),
            "exclude_loose": getattr(game, "excluded_loose_filenames", ()),
            "conflict_detection_ignore": self._conflict_detection_ignore,
            "conflict_detection_ignore_folders": self._conflict_detection_ignore_folders,
            "required_top": getattr(game, "mod_required_top_level_folders", ()),
            "filter_top": getattr(game, "filemap_exclude_unknown_top_level", False),
            "routing": self._routing_rules,
            "vortex_mod_types": mod_types(game),
            "routing_overrides": self._routing_overrides_active,
            "ue_routing": getattr(game, "ue5_routing_rules", ()),
            "ue_default": getattr(game, "ue5_default_dest", ""),
            "deploy_path_remap": getattr(game, "mod_deploy_path_remap", {}),
            "deploy_extension_remap": getattr(
                game, "pak_hash_extension_remap", {}),
            "casing": getattr(game, "filemap_casing", "upper"),
            "pins": getattr(game, "filemap_casing_pins", None),
            "normalize": self._normalize_folder_case,
            "archive_extensions": getattr(game, "archive_extensions", ()),
            "plugin_extensions": getattr(game, "plugin_extensions", ()),
            "frameworks": getattr(game, "frameworks", {}),
        }

    def _variant_rules_hash(self) -> bytes:
        if self._variant_rules_hash_cache is None:
            self._variant_rules_hash_cache = _hash_payload(self._rules_payload())
        return self._variant_rules_hash_cache

    def _vortex_metadata(self, mod_name: str):
        if mod_name not in self._vortex_instructions:
            root = self.staging / mod_name
            self._vortex_instructions[mod_name] = read_instructions(
                root, self.log, discovered=self._vortex_discovery.get(root))
        return self._vortex_instructions[mod_name]

    def variant_key(self, mod_name: str) -> str:
        per_mod = {
            "rules": self._variant_rules_hash().hex(),
            "strip": self._per_mod_strips.get(mod_name, ()),
            "root": mod_name in self._root_mods,
            "vortex": (self._vortex_metadata(mod_name).fingerprint
                       if mod_name not in (OVERWRITE_NAME, ROOT_FOLDER_NAME) else ""),
            "root_files": sorted(self._raw_root_files.get(mod_name, ())),
            "excluded": sorted(self._raw_excluded.get(mod_name, ())),
            "deploy": self._per_mod_deploy.get(mod_name),
            "handler_mod_deploy": self._handler_mod_deploy.get(mod_name),
            "raw_deploy": mod_name in self._raw_route_mods,
            "top_level_exempt": mod_name in self._top_level_exempt,
        }
        key = _hash_payload(per_mod).hex()
        return key + ".inspection-failed" if mod_name in self._failed_resource_scans else key

    def cached_variant_key(self, mod_name: str, variants) -> str:
        key = self.variant_key(mod_name)
        if key not in variants and key + ".inspection-failed" in variants:
            self._failed_resource_scans.add(mod_name)
            return self.variant_key(mod_name)
        return key

    def _scan_root(self, root: Path, cancel=None) -> list[RawFile]:
        """Byte-preserving, non-symlink-following manifest walk."""
        from Utils.filegraph.paths import EXCLUDE_NAMES, is_macos_junk
        from Utils.filegraph.archives import RECURSIVE_ARCHIVE_EXTENSIONS

        started = time.perf_counter()
        archive_extensions = frozenset(
            str(ext).lower() for ext in (getattr(self.game, "archive_extensions", None) or ()))
        recursive_archives = bool(archive_extensions & RECURSIVE_ARCHIVE_EXTENSIONS)
        excluded_dirs = {
            str(name).lower()
            for name in (getattr(self.game, "filemap_exclude_dirs", None) or ())
        }
        root_bytes = os.fsencode(root)
        link_changes = load_changes(self.library_root)
        pending = [(b"", root_bytes, True, bool(archive_extensions), True, ())]
        rows = []
        archives = []
        metadata = []
        root_metadata = []
        while pending:
            _check_cancel(cancel)
            prefix, current, raw_visible, archive_visible, metadata_visible, walk_order = pending.pop()
            metadata_visible = metadata_visible and not (prefix and root_metadata)
            if not (raw_visible or archive_visible or metadata_visible):
                continue
            try:
                iterator = os.scandir(current)
            except OSError as exc:
                self.log(f"Manifest scan skipped unreadable folder {os.fsdecode(current)}: {exc}")
                continue
            with iterator:
                for entry_index, entry in enumerate(iterator):
                    _check_cancel(cancel)
                    try:
                        name = bytes(entry.name)
                        display_name = os.fsdecode(name)
                        if entry.is_dir(follow_symlinks=False):
                            lower = display_name.lower()
                            raw_child = raw_visible and not (
                                    lower in excluded_dirs or is_macos_junk(display_name)
                                    or display_name.startswith("prefix_")
                                    or display_name == ".mm_bundle")
                            archive_child = archive_visible and recursive_archives and lower != "fomod"
                            metadata_child = metadata_visible and not display_name.startswith(".")
                            if raw_child or archive_child or metadata_child:
                                pending.append((prefix + name + b"/", bytes(entry.path),
                                                raw_child, archive_child, metadata_child,
                                                (*walk_order, entry_index)))
                            continue
                        if (metadata_visible and display_name.lower() == INSTRUCTIONS
                                and not (entry.is_symlink() and entry.is_dir())):
                            found = Path(os.fsdecode(entry.path))
                            metadata.append(found)
                            if not prefix:
                                root_metadata.append(found)
                        extension = (os.path.splitext(display_name)[1].lower()
                                     if archive_visible else "")
                        if (archive_visible and extension in archive_extensions
                                and entry.is_file(follow_symlinks=recursive_archives)):
                            info = entry.stat(follow_symlinks=recursive_archives)
                            archives.append(((*walk_order, -1, entry_index), ArchiveFile(
                                os.fsdecode(prefix + name).replace(os.sep, "/"),
                                os.fsdecode(entry.path), extension, info,
                                ctime_ns(info, link_changes))))
                        if raw_visible and entry.is_file(follow_symlinks=False):
                            if display_name.lower() in EXCLUDE_NAMES or is_macos_junk(display_name):
                                continue
                            stat = entry.stat(follow_symlinks=False)
                            rows.append((
                                prefix + name,
                                int(stat.st_size),
                                int(stat.st_mtime_ns),
                                ctime_ns(stat, link_changes),
                            ))
                    except OSError:
                        continue
        rows.sort(key=lambda row: row[0].lower())
        metadata = tuple(sorted(root_metadata or metadata))
        self._vortex_discovery[root] = metadata
        result = RawInventory((
            RawFile(relative=relative, display=_display_path(relative),
                    size=size, mtime_ns=mtime_ns, ordinal=index, ctime_ns=ctime_ns)
            for index, (relative, size, mtime_ns, ctime_ns) in enumerate(rows)
        ), archives=(archive for _order, archive in sorted(archives)), metadata_paths=metadata)
        self._record_scan_time("walk", started)
        return result

    def _strip(self, mod_name: str, relative: str) -> str:
        if mod_name == ROOT_FOLDER_NAME or mod_name in self._raw_route_mods:
            return relative
        path = relative.replace("\\", "/")
        if mod_name not in self._strip_rules:
            segments, configured = mod_strip_args(
                mod_name, self._strip_prefixes, self._per_mod_strips,
                self._root_mods)
            full_paths = sorted(configured, key=len, reverse=True)
            self._strip_rules[mod_name] = full_paths, segments
        full_paths, segments = self._strip_rules[mod_name]
        lower = path.lower()
        for prefix in full_paths:
            prefix_lower = prefix.lower().strip("/")
            if lower == prefix_lower or lower.startswith(prefix_lower + "/"):
                path = path[len(prefix.strip("/")):].lstrip("/")
                break
        while "/" in path:
            head, tail = path.split("/", 1)
            if head.lower() not in segments:
                break
            path = tail
        return path

    def _top_level_exempt_mods(self) -> set[str]:
        if not getattr(self.game, "filemap_exclude_unknown_top_level", False):
            return set()
        hook = getattr(self.game, "filemap_top_level_exempt_mods", None)
        if not callable(hook):
            return set()
        try:
            return set(hook(self.profile_dir / "modlist.txt", self.staging) or ())
        except Exception as exc:
            self.log(f"Top-level exemption check warning: {exc}")
            return set()

    def _accept(self, mod_name: str, raw_lower: str, routed_rel: str,
                *, custom_routed: bool = False) -> bool:
        routed_lower = routed_rel.lower()
        if raw_lower.rsplit("/", 1)[-1] in METADATA_NAMES:
            return False
        if raw_lower in self._raw_excluded.get(mod_name, ()):
            return False
        allowed_extensions = self._install_exts
        if allowed_extensions and not custom_routed:
            filename = routed_lower.rsplit("/", 1)[-1]
            if not any(filename.endswith(ext) and len(filename) > len(ext)
                       for ext in allowed_extensions):
                return False
        filename = routed_lower.rsplit("/", 1)[-1]
        if routed_lower not in self._ignored_paths:
            self._ignored_paths[routed_lower] = path_is_ignored(routed_lower, self._ignore_rules)
        if self._ignored_paths[routed_lower]:
            return False
        if "/" not in routed_lower and any(
                fnmatch.fnmatchcase(filename, pattern) for pattern in self._excluded_loose):
            return False
        if (self._filter_top
                and not custom_routed
                and mod_name not in self._top_level_exempt
                and mod_name not in self._per_mod_deploy
                and "/" in routed_lower):
            allowed = self._required_top
            if allowed and routed_lower.split("/", 1)[0] not in allowed:
                return False
        handler_spec = self._handler_mod_deploy.get(mod_name)
        if handler_spec is not None:
            allowed_extensions = self._handler_extensions[mod_name]
            if (allowed_extensions
                    and not filename.endswith(allowed_extensions)):
                return False
        allow_default = getattr(self.game, "filegraph_allow_default_path", None)
        if (handler_spec is None
                and not custom_routed
                and mod_name not in self._root_mods
                and raw_lower not in self._raw_root_files.get(mod_name, ())
                and mod_name not in self._per_mod_deploy
                and callable(allow_default)
                and not allow_default(mod_name, routed_rel)):
            return False
        return True

    def _default_domain(self) -> tuple[str, str]:
        try:
            game_root = self.game.get_game_path()
            data_root = self.game.get_mod_data_path()
        except Exception:
            game_root = data_root = None
        if data_root is None:
            return "game", ""
        if getattr(self.game, "mod_data_root", "game") == "prefix":
            prefix_root = self.game.get_prefix_path()
            if prefix_root is not None:
                try:
                    relative = Path(data_root).relative_to(Path(prefix_root).resolve())
                except (OSError, RuntimeError, ValueError):
                    pass
                else:
                    return "prefix", relative.as_posix()
        if game_root is not None:
            try:
                relative = Path(data_root).relative_to(Path(game_root))
            except ValueError:
                pass
            else:
                prefix = "" if relative == Path(".") else relative.as_posix()
                return "game", prefix
        try:
            canonical = str(Path(data_root).resolve(strict=False))
        except OSError:
            canonical = str(data_root)
        return "custom:" + canonical, ""

    @staticmethod
    def _join(prefix: str, relative: str) -> str:
        prefix = prefix.replace("\\", "/").strip("/")
        relative = relative.replace("\\", "/").strip("/")
        return f"{prefix}/{relative}" if prefix and relative else prefix or relative

    def _custom_claims(self, paths):
        from Utils.deployment.custom_rules import compute_routed_destinations
        key = tuple(paths)
        if key not in self._custom_claim_cache:
            self._custom_claim_cache[key] = compute_routed_destinations(paths, self._routing_rules)
        return self._custom_claim_cache[key]

    def _routes_for_manifest(
        self, mod_name: str, staged: list[str], roots: set[str], *,
        root_rule_mod: bool | None = None,
        vortex_routes: dict | None = None,
    ) -> dict[str, list[_Route]]:
        target, data_prefix = self._default_domain()
        out: dict[str, list[_Route]] = {}
        normal = [path for path in staged if path.lower() not in roots]

        # The root-rule icon means "this mod matched an explicit rule whose
        # destination is the game root".  It must not be guessed from the
        # resolved path: games that normally deploy to their root (Elden Ring
        # among them) would otherwise flag every mod, while handler-remapped
        # script extenders could lose the flag entirely.
        if root_rule_mod is None:
            root_rule_mod = self._matches_root_rule(mod_name, staged)

        # Handler-specific deploy remaps belong here, before destination
        # identity is interned. Raw-deploy separator groups explicitly bypass
        # them and retain their staged layout.
        route_hook = getattr(self.game, "filegraph_route_path", None)
        if callable(route_hook) and mod_name not in self._raw_route_mods:
            for path in normal:
                try:
                    destination, final_rel = route_hook(path)
                except Exception as exc:
                    self.log(f"Candidate route warning for {mod_name}: {exc}")
                    continue
                full = self._join(destination, final_rel)
                out[path.lower()] = [_Route(
                    "game", _wire_path(full), full, full,
                    deploy_remap=False)]

        # UE handlers already expose the exact whole-manifest sibling rules.
        resolver = getattr(self.game, "_resolve_filemap_entries", None)
        if callable(resolver) and normal and mod_name not in self._raw_route_mods:
            try:
                resolved = resolver([(path, mod_name) for path in normal])
            except Exception as exc:
                self.log(f"Candidate routing warning for {mod_name}: {exc}")
                resolved = ()
            for staged_rel, _owner, destination, final_rel in resolved:
                if destination == getattr(self.game, "_PREFIX_SKIP_DEST", object()):
                    route_target = "prefix"
                    destination = ""
                else:
                    route_target = "game"
                full = self._join(destination, final_rel)
                out.setdefault(staged_rel.lower(), []).append(_Route(
                    route_target, _wire_path(full), full, staged_rel,
                    root_rule=bool(
                        getattr(self.game, "filegraph_projected_deploy", False)
                        and route_target == "game" and data_prefix
                        and not full.lower().startswith(data_prefix.lower() + "/")),
                    deploy_remap=False))

        # Generic custom routing uses the same matcher as deployment.  The
        # identity key is exact; display spelling remains the candidate's own
        # spelling until the Rust casing pass chooses a winner-dependent form.
        rules = self._routing_rules
        if rules:
            try:
                custom_routes = self._custom_claims(normal)
            except Exception:
                custom_routes = {}
            for path in normal:
                key = path.lower()
                if key in out and all(route.target != "prefix" for route in out[key]):
                    continue
                destinations = custom_routes.get(key)
                if destinations:
                    out[key] = [
                        _Route(
                            "prefix" if to_prefix else "game",
                            _wire_path(destination), destination, path,
                            deploy_remap=False,
                        )
                        for to_prefix, destination in destinations
                    ]

        for path in normal:
            key = path.lower()
            route = (vortex_routes or {}).get(key)
            if route is not None:
                route_target, destination = route
                out[key] = [_Route(
                    route_target, _wire_path(destination), destination, path,
                    root_rule=bool(route_target == "game" and (
                        target != "game" or data_prefix and not
                        destination.lower().startswith(data_prefix.lower() + "/"))),
                    deploy_remap=False,
                    vortex=True)]

        handler_spec = self._handler_mod_deploy.get(mod_name)
        if handler_spec is not None:
            handler_root, leading_folders = handler_spec[:2]
            flatten = bool(handler_spec[3]) if len(handler_spec) > 3 else False
            handler_path = Path(handler_root).expanduser().resolve(strict=False)
            handler_target = "custom:" + str(handler_path)
            handler_prefix = ""
            try:
                game_root = self.game.get_game_path()
                if game_root is not None:
                    relative_root = handler_path.relative_to(
                        Path(game_root).expanduser().resolve(strict=False))
                    handler_target = "game"
                    handler_prefix = (
                        "" if relative_root == Path(".")
                        else relative_root.as_posix())
            except (AttributeError, OSError, ValueError):
                pass
            prefixes = {
                str(item).replace("\\", "/").strip("/").casefold()
                for item in leading_folders
                if str(item).replace("\\", "/").strip("/")
            }
            for path in normal:
                key = path.lower()
                if key in out:
                    continue
                relative = path.replace("\\", "/").strip("/")
                head, separator, tail = relative.partition("/")
                if separator and head.casefold() in prefixes:
                    relative = tail
                if flatten:
                    relative = relative.rsplit("/", 1)[-1]
                destination = self._join(handler_prefix, relative)
                out[key] = [_Route(
                    handler_target, _wire_path(destination), destination,
                    relative, deploy_remap=False)]

        # BG3's primary .pak deployment is the Larian Mods folder and flattened.
        # That folder can physically sit below the configured game root when a
        # user keeps their Proton prefix there, so retain _default_domain's
        # relative prefix instead of treating every in-root target as <root>.
        # A custom rule still wins: Data/foo.pak is a game Data pak, while an
        # otherwise-unclaimed foo.pak belongs in the Larian Mods folder.
        game_id = str(getattr(self.game, "game_id", "")).lower()
        if game_id == "baldurs_gate_3":
            mods_target, mods_prefix = self._default_domain()
            for path in normal:
                key = path.lower()
                if key.endswith(".pak") and key not in out:
                    basename = path.rsplit("/", 1)[-1]
                    destination = self._join(mods_prefix, basename)
                    out[key] = [_Route(
                        mods_target, _wire_path(destination), destination, basename,
                        deploy_remap=False)]

        for path in normal:
            key = path.lower()
            if key not in out:
                full = self._join(data_prefix, path)
                out[key] = [_Route(target, _wire_path(full), full, path, default_route=True)]

        # BaseGame path/extension remaps are destination-only: the staged
        # spelling remains in ``legacy_rel`` so compatibility handlers can
        # resolve the source, while conflict identity, Data, deployed-state,
        # and restore all observe the path that is actually written to disk.
        # This is important for RE Engine's x64 -> STM and TEX-version maps,
        # and Cyberpunk's archive/pc/patch -> archive/pc/mod transition.
        # Raw separator deploys explicitly bypass game routing rules.
        if mod_name not in self._raw_route_mods:
            for key, routes in tuple(out.items()):
                rewritten = []
                for route in routes:
                    if route.target != "game" or not route.deploy_remap:
                        rewritten.append(route)
                        continue
                    destination = route.destination_display
                    lower = destination.lower()
                    for old, new in (
                            getattr(self.game, "mod_deploy_path_remap", {}) or {}
                    ).items():
                        old_text = str(old).replace("\\", "/")
                        if old_text and lower.startswith(old_text.lower()):
                            destination = (
                                str(new).replace("\\", "/")
                                + destination[len(old_text):]
                            )
                            lower = destination.lower()
                            break
                    for old, new in (
                            getattr(self.game, "pak_hash_extension_remap", {}) or {}
                    ).items():
                        old_text = str(old)
                        if old_text and lower.endswith(old_text.lower()):
                            destination = destination[:-len(old_text)] + str(new)
                            break
                    rewritten.append(replace(
                        route,
                        destination_key=_wire_path(destination),
                        destination_display=destination,
                        deploy_remap=False,
                    ))
                out[key] = rewritten
        custom_root = self._per_mod_deploy.get(mod_name)
        if custom_root is not None:
            custom_target = "custom:" + str(
                Path(custom_root).expanduser().resolve(strict=False))
            for key, routes in tuple(out.items()):
                rewritten = []
                for route in routes:
                    relative = route.destination_display
                    if mod_name in self._raw_route_mods:
                        relative = next(
                            (path for path in staged if path.lower() == key),
                            route.destination_display)
                    rewritten.append(_Route(
                        custom_target, _wire_path(relative), relative,
                        route.legacy_rel, root_rule=route.root_rule,
                        deploy_remap=False))
                out[key] = rewritten
        for path in staged:
            key = path.lower()
            if key in roots:
                full = path.replace("\\", "/").strip("/")
                root_target = "game"
                if getattr(self, "_root_route_domain", None):
                    root_path, project_prefix = self._root_route_domain
                    if project_prefix and full.casefold().startswith(project_prefix.casefold() + "/"):
                        full = full[len(project_prefix) + 1:]
                    else:
                        root_target = "custom:" + root_path
                out[key] = [_Route(
                    root_target, _wire_path(full), full, path,
                    root=True, deploy_remap=False,
                )]
        if root_rule_mod:
            out = {
                key: [replace(route, root_rule=True) for route in routes]
                for key, routes in out.items()
            }
        return out

    def _matches_root_rule(self, mod_name: str, staged: list[str]) -> bool:
        try:
            from Utils.deployment.custom_rules import (
                mods_matching_root_rules,
                root_rule_flag_candidates,
            )
            flag_rules = root_rule_flag_candidates(self.game)
            return mod_name in mods_matching_root_rules(
                {mod_name: staged}, flag_rules
            )
        except Exception as exc:
            self.log(f"Root-rule capability warning for {mod_name}: {exc}")
            return False

    def _flags(self, routed: _Route, staged: str) -> int:
        result = FLAG_ROOT_RULE if routed.root_rule else 0
        result |= self._conflict_flags(routed.destination_display)
        if routed.vortex:
            result |= FLAG_VORTEX_ROUTE
        lower = staged.lower()
        if lower in self._path_flags:
            return result | self._path_flags[lower]
        flags = 0
        if any(lower == prefix or lower.startswith(prefix + "/")
               for prefix in self._flag_remaps):
            flags |= FLAG_PRE_RTX
        filename = lower.rsplit("/", 1)[-1]
        if filename.endswith(self._plugin_exts):
            flags |= FLAG_PLUGIN
        if filename.endswith(self._archive_exts):
            flags |= FLAG_ARCHIVE
        if filename in self._framework_names:
            flags |= FLAG_FRAMEWORK
        if filename.endswith(_TEXT_EXTENSIONS):
            flags |= FLAG_TEXT
        self._path_flags[lower] = flags
        return result | flags

    def _conflict_flags(self, destination: str) -> int:
        if not (self._conflict_detection_ignore or self._conflict_detection_ignore_folders):
            return 0
        return FLAG_CONFLICT_IGNORED if path_is_ignored(
            destination, (self._conflict_detection_ignore,
                          self._conflict_detection_ignore_folders)) else 0

    def _plugin_key_for_route(self, route: _Route, staged: str) -> str | None:
        filename = staged.lower().rsplit("/", 1)[-1]
        if not filename.endswith(self._plugin_exts):
            return None
        plugin_target, plugin_prefix = self._default_route_domain
        expected = self._join(plugin_prefix, filename)
        if (route.target == plugin_target
                and route.destination_key == _wire_path(expected)):
            return filename
        return None

    def _identity(self, path: Path, staged: str, all_staged: set[str]) -> list[bytes]:
        if not staged.lower().endswith(".pak"):
            return []
        try:
            if not bg3_uuid_conflicts_enabled():
                return []
            fake_index = {item.lower(): item for item in all_staged}
            if is_multipart_pak(staged.lower(), fake_index):
                return []
            from Utils.bg3.pak import extract_meta_lsx
            from Utils.bg3.modsettings import parse_meta_lsx
            xml = extract_meta_lsx(path)
            info = parse_meta_lsx(xml) if xml else None
            uuid = (getattr(info, "uuid", "") or "").strip().lower()
            return [b"pak\0" + uuid.encode("ascii")] if uuid else []
        except Exception:
            return []

    def build_manifest(
        self, mod_name: str, *, cancel=None,
        catalog_manifest: dict | None = None,
        inventory: SharedInventory | None = None,
        raw_files: list[RawFile] | None = None,
        project_only: bool = False,
    ) -> dict:
        started = time.perf_counter()
        _check_cancel(cancel)
        archive_builder = getattr(self.game, "filegraph_resource_claims", None)
        if callable(archive_builder) and not project_only:
            if self._resource_context is None:
                self.prepare_profile_rules(cancel=cancel)
            self._failed_resource_scans.discard(mod_name)
        self._path_flags.clear()
        self._ignored_paths.clear()
        self._custom_claim_cache.clear()
        inventory = inventory if inventory is not None else _shared_inventory.get()
        if mod_name == OVERWRITE_NAME:
            root = self.overwrite
            inventory = None
        elif mod_name == ROOT_FOLDER_NAME:
            root = self.root_folder
            inventory = None
        else:
            root = self.staging / mod_name
        if raw_files is None and catalog_manifest is None:
            raw_files = ((inventory.scan(self, root, cancel) if inventory is not None
                          else self._scan_root(root, cancel=cancel))
                         if root.is_dir() else [])
        elif raw_files is None:
            raw_files = [
                RawFile(
                    relative=bytes(record["source_rel"]),
                    display=str(record["source_display"]),
                    size=int(record.get("size", 0)),
                    mtime_ns=int(record.get("mtime_ns", 0)),
                    ordinal=int(record.get("ordinal", 0)),
                )
                for record in catalog_manifest.get("raw_files", ())
            ]
        whole_mod_root = mod_name in self._root_mods
        if (mod_name not in (OVERWRITE_NAME, ROOT_FOLDER_NAME)
                and not whole_mod_root):
            try:
                from Nexus.nexus_meta import read_meta
                whole_mod_root = bool(read_meta(root / "meta.ini").root_folder)
            except Exception:
                pass
        fingerprint = (
            bytes(catalog_manifest.get("manifest_fingerprint", ()))
            if catalog_manifest is not None
            else inventory.fingerprint(raw_files) if inventory is not None
            else manifest_fingerprint(raw_files)
        )
        cached_identities: dict[bytes, list[bytes]] = {}
        if catalog_manifest is not None:
            for candidate in catalog_manifest.get("candidates", ()):
                if candidate.get("kind") == "archive_member":
                    continue
                identities = [
                    bytes(identity) for identity in candidate.get("identities", ())
                ]
                if identities:
                    cached_identities[bytes(candidate["source_rel"])] = identities

        processed: list[tuple[RawFile, str, str]] = []
        # The retired mod index applied only the game's install-extension
        # filter before the UI capability scan.  Profile exclusions and
        # conflict-ignore rules affected deployment, not whether a mod was
        # described as shipping a plugin/root-router/framework/archive.
        # Preserve that distinction in raw inventory flags.
        indexed_by_key: dict[str, tuple[RawFile, str]] = {}
        indexed_groups: dict[str, list[tuple[RawFile, str]]] = {}
        allowed_extensions = self._install_exts
        per_file_roots = self._raw_root_files.get(mod_name, set())
        staged_files = [(raw, self._strip(mod_name, raw.display.replace("\\", "/")))
                        for raw in raw_files
                        if not (raw.size == 0 and raw.relative.endswith(b"\\"))
                        and raw.display.replace("\\", "/").rsplit("/", 1)[-1].lower()
                        not in METADATA_NAMES]
        custom_claims = {}
        metadata = (self._vortex_metadata(mod_name)
                    if mod_name not in (OVERWRITE_NAME, ROOT_FOLDER_NAME) else None)
        all_claims = self._custom_claims(
            [staged for raw, staged in staged_files if staged and self._accept(
                mod_name, raw.display.replace("\\", "/").lower(), staged,
                custom_routed=True)]) if (
                    self._routing_overrides_active or (metadata and metadata.valid)) else {}
        if self._routing_overrides_active and mod_name not in self._raw_route_mods:
            custom_claims = all_claims
        vortex_routes = {}
        if (mod_name not in (OVERWRITE_NAME, ROOT_FOLDER_NAME)
                and not whole_mod_root and mod_name not in self._raw_route_mods
                and mod_name not in self._per_mod_deploy):
            resolved = resolve_routes(
                root, self._vortex_metadata(mod_name),
                [raw.display for raw, staged in staged_files],
                mod_types(self.game), self._default_domain(), self.log)
            for raw, staged in staged_files:
                key = raw.display.replace("\\", "/").lower()
                if key in resolved and key not in per_file_roots and staged.lower() not in all_claims:
                    vortex_routes[staged.lower()] = resolved[key]
        for raw, staged in staged_files:
            if not staged:
                continue
            filename = staged.lower().rsplit("/", 1)[-1]
            if (not allowed_extensions or staged.lower() in custom_claims
                    or staged.lower() in vortex_routes
                    or any(filename.endswith(ext) and len(filename) > len(ext)
                           for ext in allowed_extensions)):
                key = staged.lower()
                indexed_groups.setdefault(key, []).append((raw, staged))
                existing = indexed_by_key.get(key)
                if existing is None:
                    indexed_by_key[key] = (raw, staged)
                else:
                    # The retired index collapsed physical case collisions and
                    # preferred the spelling with the greatest number of
                    # uppercase folder characters.  Keep the raw rows, but
                    # derive exactly one candidate/inventory identity from the
                    # same winner so source selection and facet counts match.
                    old_staged = existing[1]
                    old_folder = old_staged.rpartition("/")[0]
                    new_folder = staged.rpartition("/")[0]
                    if (sum(char.isupper() for char in new_folder)
                            > sum(char.isupper() for char in old_folder)):
                        indexed_by_key[key] = (raw, staged)

        indexed_staged = list(indexed_by_key.values())
        routed_archives = set()
        if callable(archive_builder):
            from Utils.tomb_raider.runtime import INPUT_TARGET, is_archive
            if mod_name not in self._raw_route_mods and mod_name != ROOT_FOLDER_NAME:
                archive_paths = [staged for _raw, staged in indexed_staged
                                 if is_archive(staged)]
                routed_archives = set(self._custom_claims(archive_paths))
        roots: set[str] = set()
        indexed_roots: set[str] = set()
        for key, members in indexed_groups.items():
            raw, staged = indexed_by_key[key]
            if key not in routed_archives and (mod_name == ROOT_FOLDER_NAME
                    or whole_mod_root
                    or any(
                        member.display.replace("\\", "/").lower()
                        in per_file_roots
                        for member, _member_staged in members
                    )):
                indexed_roots.add(key)

            # Exclusions are stored against raw paths. Several wrapper/casing
            # variants can collapse to one retired-index key; that key stayed
            # active unless every physical variant was excluded. Pick a real
            # surviving source, but retain the index winner's staged spelling
            # for conflict/deployment identity.
            surviving = [
                (member, member_staged)
                for member, member_staged in members
                if member.display.replace("\\", "/").lower()
                not in self._raw_excluded.get(mod_name, ())
            ]
            if not surviving:
                continue
            source_raw, _source_staged = next(
                (
                    pair for pair in surviving
                    if pair[0].display.replace("\\", "/").lower() == key
                ),
                next(
                    (pair for pair in surviving if pair[0] is raw),
                    surviving[0],
                ),
            )
            source_lower = source_raw.display.replace("\\", "/").lower()
            if not self._accept(mod_name, source_lower, staged,
                                custom_routed=key in custom_claims or key in vortex_routes):
                continue
            processed.append((source_raw, source_lower, staged))
            if key in indexed_roots:
                roots.add(key)
        spelling_hook = getattr(self.game, "filegraph_manifest_spelling", None)
        if callable(spelling_hook) and processed:
            try:
                replacements = spelling_hook(
                    root,
                    [(raw.display, staged) for raw, _lower, staged in processed],
                ) or {}
            except Exception as exc:
                self.log(f"Candidate spelling warning for {mod_name}: {exc}")
                replacements = {}
            roots = {
                replacements.get(staged_lower, staged_lower).lower()
                for staged_lower in roots
            }
            processed = [
                (raw, raw_lower, replacements.get(staged.lower(), staged))
                for raw, raw_lower, staged in processed
            ]
        active_vortex_routes = vortex_routes
        if callable(spelling_hook) and processed:
            active_vortex_routes = {replacements.get(key, key).lower(): value
                                    for key, value in vortex_routes.items()}
        root_rule_mod = self._matches_root_rule(
            mod_name, [staged for _raw, staged in indexed_staged])
        routing_started = time.perf_counter()
        capability_paths = [staged for _raw, staged in indexed_staged]
        active_paths = [staged for _raw, _lower, staged in processed]
        capability_routes = self._routes_for_manifest(
            mod_name, capability_paths,
            indexed_roots, root_rule_mod=root_rule_mod,
            vortex_routes=vortex_routes)
        routes = (capability_routes
                  if capability_paths == active_paths and indexed_roots == roots
                  else self._routes_for_manifest(
                      mod_name, active_paths, roots, root_rule_mod=root_rule_mod,
                      vortex_routes=active_vortex_routes))
        self._record_scan_time("routing", routing_started)
        raw_capabilities: dict[bytes, int] = {}
        for raw, staged in indexed_staged:
            capability_variants = capability_routes[staged.lower()]
            flags = FLAG_INDEXED
            for route in capability_variants:
                flags |= self._flags(route, staged)
            if any(
                    self._plugin_key_for_route(route, staged) is not None
                    for route in capability_variants):
                flags |= FLAG_STAGED_PLUGIN
            if staged.lower() in indexed_roots:
                flags |= FLAG_INDEX_ROOT
            raw_capabilities[raw.relative] = flags
        indexed_display = {
            raw.relative: staged for raw, staged in indexed_staged
        }
        # Archive inventory was maintained by its own index and did not depend
        # on the loose-file install-extension filter.  Keep that independent
        # capability so the BSA filter/toggle guard still sees every archive
        # the archive scanner can activate.
        archive_exts = tuple(
            str(ext).lower()
            for ext in (getattr(self.game, "archive_extensions", None) or ())
        )
        if archive_exts:
            for raw in raw_files:
                filename = raw.display.replace("\\", "/").lower().rsplit(
                    "/", 1)[-1]
                if filename.endswith(archive_exts):
                    raw_capabilities[raw.relative] = (
                        raw_capabilities.get(raw.relative, 0) | FLAG_ARCHIVE)
        plugin_exts = tuple(
            str(ext).lower()
            for ext in (getattr(self.game, "plugin_extensions", None) or ())
        )
        inventory_plugin_stems = {
            staged.lower().rsplit("/", 1)[-1].rsplit(".", 1)[0]
            for _raw, staged in indexed_staged
            if plugin_exts and staged.lower().endswith(plugin_exts)
        }
        all_staged = {staged for _raw, _lower, staged in processed}
        candidates: list[dict] = []
        builder_paths = []
        for raw, _raw_lower, staged in processed:
            identities = (
                cached_identities.get(raw.relative, [])
                if catalog_manifest is not None
                else self._identity(root / raw.display, staged, all_staged)
            )
            for route in routes[staged.lower()]:
                if (callable(archive_builder) and route.target == "game"
                        and not route.root and not route.vortex
                        and route.default_route):
                    builder_paths.append((raw.display, route.legacy_rel))
                    candidates.append({
                        "source_rel": raw.relative,
                        "source_display": raw.display,
                        "target": INPUT_TARGET,
                        "destination_key": _wire_path(mod_name + "/" + route.legacy_rel),
                        "destination_display": route.legacy_rel,
                        "kind": "overwrite" if mod_name == OVERWRITE_NAME else "loose",
                        "size": raw.size,
                        "mtime_ns": raw.mtime_ns,
                        "ordinal": raw.ordinal,
                        "identities": [],
                        "archive_key": None,
                        "plugin_key": None,
                        "deployable": False,
                        "legacy_root": False,
                        "legacy_rel": route.legacy_rel,
                        "flags": FLAG_CONFLICT_IGNORED,
                    })
                    continue
                kind = (
                    "overwrite" if mod_name == OVERWRITE_NAME
                    else "root" if route.root else "loose"
                )
                plugin_key = self._plugin_key_for_route(route, staged)
                flags = self._flags(route, staged)
                if plugin_key is None:
                    flags &= ~FLAG_PLUGIN
                candidates.append({
                    "source_rel": raw.relative,
                    "source_display": raw.display,
                    "target": route.target,
                    "destination_key": route.destination_key,
                    "destination_display": route.destination_display,
                    "kind": kind,
                    "size": raw.size,
                    "mtime_ns": raw.mtime_ns,
                    "ordinal": raw.ordinal,
                    "identities": identities,
                    "archive_key": None,
                    "plugin_key": plugin_key,
                    "deployable": True,
                    "legacy_root": route.root,
                    "legacy_rel": route.legacy_rel,
                    "flags": flags,
                })

        if project_only:
            return {"candidates": candidates}
        archive_started = time.perf_counter()
        if callable(archive_builder):
            self._append_builder_candidates(
                archive_builder, mod_name, root, raw_files, builder_paths,
                candidates, raw_capabilities, cancel=cancel)
        elif catalog_manifest is None:
            self._append_archive_candidates(
                mod_name, root, raw_files, inventory_plugin_stems, candidates,
                cancel=cancel, inventory=inventory)
        else:
            self._append_cached_archive_candidates(
                mod_name, raw_files, inventory_plugin_stems,
                catalog_manifest, candidates,
                cancel=cancel)
        self._record_scan_time("archives", archive_started)
        result = {
            "mod_name": mod_name,
            "mod_key": _normalise_mod_key(mod_name),
            "variant_key": self.variant_key(mod_name),
            "rules_hash": self.blacklist_hash(),
            "manifest_fingerprint": fingerprint,
            "raw_files": [
                {
                    "source_rel": raw.relative,
                    "source_display": raw.display,
                    "index_display": indexed_display.get(raw.relative, ""),
                    "size": raw.size,
                    "mtime_ns": raw.mtime_ns,
                    "ordinal": raw.ordinal,
                    "flags": raw_capabilities.get(raw.relative, 0),
                }
                for raw in raw_files
            ],
            "candidates": candidates,
        }
        self._record_scan_time("manifest", started)
        return result

    def _archive_mod_rank(self, mod_name: str) -> int:
        if (getattr(self.game, "archive_name_ordering", None) is False
                and mod_name in {OVERWRITE_NAME, ROOT_FOLDER_NAME}):
            return len(self._mod_low_rank) + (mod_name == ROOT_FOLDER_NAME)
        return self._mod_low_rank.get(mod_name, 0)

    def _append_builder_candidates(self, inspect, mod_name, root, raw_files,
                                   paths, candidates, raw_capabilities, *, cancel=None):
        if not paths:
            return
        started = time.perf_counter()
        self.log(f"Tomb Raider: indexing {len(paths)} files from '{mod_name}'.")
        try:
            claims = inspect(mod_name, root, paths, cancel=cancel, log_fn=self.log,
                             prebuilt=self.resource_prebuilt, baseline_key=self.resource_baseline_key)
        except FileGraphCancelled:
            raise
        except Exception as exc:
            self.log(f"Tomb Raider resource scan failed for {mod_name} after {time.perf_counter() - started:.1f}s: {exc}")
            self._failed_resource_scans.add(mod_name)
            for candidate in candidates:
                if candidate["target"] == "tomb_raider_input":
                    candidate["flags"] |= FLAG_RESOURCE_SCAN_FAILED
                    raw = candidate["source_rel"]
                    raw_capabilities[raw] = raw_capabilities.get(raw, 0) | FLAG_RESOURCE_SCAN_FAILED
            return
        self.log(f"Tomb Raider: indexed {len(claims)} resource claims from '{mod_name}' in {time.perf_counter() - started:.1f}s.")
        raw_by_path = {raw.display: raw for raw in raw_files}
        mod_key = _normalise_mod_key(mod_name)
        ranked = set()
        for source, resource, conflict in claims:
            raw = raw_by_path.get(source)
            if raw is None:
                continue
            flags = FLAG_ARCHIVE | (FLAG_INTERNAL_RESOURCE_CONFLICT if conflict else 0)
            raw_capabilities[raw.relative] = raw_capabilities.get(raw.relative, 0) | flags
            archive_key = mod_key + "\0" + source.lower()
            if archive_key not in ranked:
                ranked.add(archive_key)
                self._archive_units.append(((0, self._archive_mod_rank(mod_name),
                                             self._archive_mod_rank(mod_name),
                                             source.lower(), mod_key), archive_key))
            destination = "TIGER/" + resource
            candidates.append({
                "source_rel": raw.relative,
                "source_display": raw.display,
                "target": "game",
                "destination_key": _wire_path(destination),
                "destination_display": destination,
                "kind": "archive_member",
                "size": 0,
                "mtime_ns": raw.mtime_ns,
                "ordinal": raw.ordinal,
                "identities": [],
                "archive_key": archive_key,
                "plugin_key": None,
                "deployable": False,
                "legacy_root": False,
                "legacy_rel": destination,
                "flags": flags,
            })

    def _append_archive_candidates(
        self,
        mod_name: str,
        root: Path,
        raw_files: list[RawFile],
        plugin_stems: set[str],
        candidates: list[dict],
        *,
        cancel=None,
        inventory: SharedInventory | None = None,
    ) -> None:
        extensions = frozenset(
            str(ext).lower()
            for ext in (getattr(self.game, "archive_extensions", None) or ())
        )
        if not extensions or not root.is_dir():
            return
        try:
            key = inventory.key(root) if inventory is not None else None
            key = (key, extensions) if key is not None else None
            archives = inventory.archives.get(key) if key is not None else None
            if archives is None:
                _name, archives, _parsed = scan_mod_archives(
                    mod_name, str(root), extensions, None,
                    discovered=getattr(raw_files, "archives", None))
                if key is not None:
                    inventory.archives[key] = archives
        except Exception as exc:
            self.log(f"Archive scan warning for {mod_name}: {exc}")
            return
        if not archives:
            return
        raw_by_lower = {
            raw.display.replace("\\", "/").lower(): raw for raw in raw_files
        }
        target, data_prefix = self._default_domain()
        mod_key = _normalise_mod_key(mod_name)
        try:
            from Utils.unreal.archives import UE_ARCHIVE_EXTENSIONS
            name_ordering = getattr(self.game, "archive_name_ordering",
                                    bool(extensions & UE_ARCHIVE_EXTENSIONS))
        except Exception:
            name_ordering = False
        for archive_name, mtime, paths in archives:
            _check_cancel(cancel)
            archive_lower = archive_name.replace("\\", "/").lower()
            raw = raw_by_lower.get(archive_lower)
            if raw is None:
                # Archive scanning happens before install-extension filtering;
                # retain a stable source ordinal beyond the loose manifest.
                try:
                    stat = (root / archive_name).stat()
                    size = int(stat.st_size)
                    mtime_ns = int(stat.st_mtime_ns)
                except OSError:
                    size, mtime_ns = 0, int(float(mtime) * 1_000_000_000)
                raw = RawFile(
                    archive_name.encode("utf-8", "surrogateescape"),
                    archive_name, size, mtime_ns,
                    len(raw_files) + len(self._archive_units),
                )
            stem = archive_lower.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            owner = (owning_plugin(stem, plugin_stems)
                     if getattr(self.game, "archive_plugin_ordering", True) else None)
            unique_archive = mod_key + "\0" + archive_lower
            mod_rank = self._archive_mod_rank(mod_name)
            if name_ordering:
                try:
                    rank = (1, *pak_name_rank(archive_lower), mod_rank, mod_key)
                except Exception:
                    rank = (1, archive_lower, mod_rank, mod_key)
            else:
                rank = (
                    0 if owner is None else 2,
                    mod_rank if owner is None else self._plugin_rank.get(owner, mod_rank),
                    mod_rank,
                    archive_lower,
                    mod_key,
                )
            self._archive_units.append((rank, unique_archive))
            for offset, member in enumerate(paths, 1):
                member = str(member).replace("\\", "/").lstrip("/")
                member_path = getattr(self.game, "archive_member_path", None)
                mapped = member_path(archive_lower, member) if callable(member_path) else member
                full = self._join(data_prefix, mapped)
                candidates.append({
                    "source_rel": raw.relative,
                    "source_display": raw.display,
                    "target": target,
                    "destination_key": _wire_path(full),
                    "destination_display": full,
                    "kind": "archive_member",
                    "size": 0,
                    "mtime_ns": raw.mtime_ns,
                    "ordinal": raw.ordinal,
                    "identities": [],
                    "archive_key": unique_archive,
                    "plugin_key": owner,
                    "deployable": False,
                    "legacy_root": False,
                    "legacy_rel": member,
                    "flags": FLAG_ARCHIVE | self._conflict_flags(full),
                })

    def _append_cached_archive_candidates(
        self,
        mod_name: str,
        raw_files: list[RawFile],
        plugin_stems: set[str],
        catalog_manifest: dict,
        candidates: list[dict],
        *,
        cancel=None,
    ) -> None:
        """Re-route parsed archive members without reopening archive files."""
        archive_records = [
            record for record in catalog_manifest.get("candidates", ())
            if record.get("kind") == "archive_member"
        ]
        if not archive_records:
            return
        raw_by_path = {raw.relative: raw for raw in raw_files}
        target, data_prefix = self._default_domain()
        extensions = frozenset(
            str(ext).lower()
            for ext in (getattr(self.game, "archive_extensions", None) or ())
        )
        try:
            from Utils.unreal.archives import UE_ARCHIVE_EXTENSIONS
            name_ordering = getattr(self.game, "archive_name_ordering",
                                    bool(extensions & UE_ARCHIVE_EXTENSIONS))
        except Exception:
            name_ordering = False
        mod_key = _normalise_mod_key(mod_name)
        ranked: set[str] = set()
        for offset, record in enumerate(archive_records, 1):
            _check_cancel(cancel)
            source_rel = bytes(record["source_rel"])
            raw = raw_by_path.get(source_rel)
            if raw is None:
                continue
            archive_lower = raw.display.replace("\\", "/").lower()
            archive_key = str(
                record.get("archive_key") or (mod_key + "\0" + archive_lower))
            stem = archive_lower.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            owner = (owning_plugin(stem, plugin_stems)
                     if getattr(self.game, "archive_plugin_ordering", True) else None)
            if archive_key not in ranked:
                ranked.add(archive_key)
                mod_rank = self._archive_mod_rank(mod_name)
                if name_ordering:
                    try:
                        rank = (
                            1, *pak_name_rank(archive_lower), mod_rank, mod_key)
                    except Exception:
                        rank = (1, archive_lower, mod_rank, mod_key)
                else:
                    rank = (
                        0 if owner is None else 2,
                        mod_rank if owner is None else self._plugin_rank.get(
                            str(owner), mod_rank),
                        mod_rank,
                        archive_lower,
                        mod_key,
                    )
                self._archive_units.append((rank, archive_key))
            member = str(record.get("legacy_rel", "")).replace(
                "\\", "/").lstrip("/")
            if not member:
                continue
            member_path = getattr(self.game, "archive_member_path", None)
            mapped = member_path(archive_lower, member) if callable(member_path) else member
            full = self._join(data_prefix, mapped)
            candidates.append({
                "source_rel": source_rel,
                "source_display": raw.display,
                "target": target,
                "destination_key": _wire_path(full),
                "destination_display": full,
                "kind": "archive_member",
                "size": 0,
                "mtime_ns": raw.mtime_ns,
                "ordinal": int(record.get("ordinal", raw.ordinal + offset)),
                "identities": [],
                "archive_key": archive_key,
                "plugin_key": owner,
                "deployable": False,
                "legacy_root": False,
                "legacy_rel": member,
                "flags": FLAG_ARCHIVE | self._conflict_flags(full),
            })

    def prepare_profile_rules(self, *, refresh_rules: bool = True, cancel=None) -> None:
        # Toggle operations cannot change routing, exclusions, root flags, or
        # per-mod variants.  Re-reading those profile files (and statting every
        # mod's meta.ini) dominated hot toggles on large libraries.  Moves do
        # refresh because crossing a separator can change a custom route.
        if refresh_rules:
            self._refresh_profile_rules()
        else:
            self._refresh_blacklist()
        try:
            from Utils.mods.modlist import read_modlist
            ordered = [
                entry.name for entry in read_modlist(self.profile_dir / "modlist.txt")
                if not entry.is_separator
            ]
            self._mod_low_rank = {
                name: index for index, name in enumerate(reversed(ordered))
            }
        except Exception:
            self._mod_low_rank = {}
        try:
            from Utils.plugins import read_loadorder
            loadorder = read_loadorder(self.profile_dir / "loadorder.txt")
            self._plugin_rank = {
                name.lower().rsplit(".", 1)[0]: index
                for index, name in enumerate(loadorder)
            }
        except Exception:
            self._plugin_rank = {}
        if callable(getattr(self.game, "filegraph_resource_claims", None)):
            self._failed_resource_scans.clear()
            self._prepare_resource_baseline(cancel=cancel)

    def _prepare_resource_baseline(self, *, cancel=None) -> None:
        from Utils.mods.modlist import read_modlist
        from Utils.tomb_raider.runtime import is_archive, prebuilt_digest

        enabled = [entry.name for entry in read_modlist(self.profile_dir / "modlist.txt")
                   if entry.enabled and not entry.is_separator
                   and entry.name not in (ROOT_FOLDER_NAME, OVERWRITE_NAME)]
        prebuilt = {}
        identities = {}
        seen = set()
        for name in [OVERWRITE_NAME, *enabled]:
            _check_cancel(cancel)
            root = self.overwrite if name == OVERWRITE_NAME else self.staging / name
            if not root.is_dir():
                continue
            has_archives = False
            for _directory, _dirs, names in os.walk(root):
                _check_cancel(cancel)
                if any(is_archive(filename) for filename in names):
                    has_archives = True
                    break
            if not has_archives:
                continue
            raw_files = self._scan_root(root, cancel=cancel)
            raw_by_key = {raw.relative: raw for raw in raw_files}
            projected = self.build_manifest(name, raw_files=raw_files,
                                            project_only=True, cancel=cancel)
            for candidate in sorted(projected["candidates"], key=lambda row: row["ordinal"], reverse=True):
                relative = candidate["destination_display"]
                key = relative.lower()
                if (key in seen or candidate["target"] != "game"
                        or not candidate["deployable"] or candidate["legacy_root"]
                        or candidate["kind"] == "root"
                        or candidate["flags"] & FLAG_VORTEX_ROUTE
                        or not is_archive(relative)):
                    continue
                seen.add(key)
                raw = raw_by_key[candidate["source_rel"]]
                source = root / raw.display
                prebuilt[relative] = source
                try:
                    identities[key] = prebuilt_digest(source, raw.size, raw.mtime_ns, raw.ctime_ns)
                except OSError:
                    identities[key] = (str(source), raw.size, raw.mtime_ns, raw.ctime_ns)
        baseline_key = _hash_payload(identities).hex() if identities else ""
        context = self.game.filegraph_manifest_context(prebuilt=prebuilt, baseline_key=baseline_key)
        if context != self._resource_context:
            self._rules_hash_cache = None
            self._variant_rules_hash_cache = None
        self.resource_prebuilt = prebuilt
        self.resource_baseline_key = baseline_key
        self._resource_context = context

    def load_catalog_archive_order(self, records: Iterable[tuple]) -> None:
        """Rebuild archive ranking from catalog metadata, without disk I/O."""
        self._archive_units.clear()
        extensions = frozenset(
            str(ext).lower()
            for ext in (getattr(self.game, "archive_extensions", None) or ())
        )
        try:
            from Utils.unreal.archives import UE_ARCHIVE_EXTENSIONS
            name_ordering = getattr(self.game, "archive_name_ordering",
                                    bool(extensions & UE_ARCHIVE_EXTENSIONS))
        except Exception:
            name_ordering = False
        for mod_name, mod_key, archive_key, source_display, owner in records:
            archive_lower = str(source_display).replace("\\", "/").lower()
            mod_rank = self._archive_mod_rank(str(mod_name))
            if name_ordering:
                try:
                    rank = (
                        1, *pak_name_rank(archive_lower), mod_rank, str(mod_key))
                except Exception:
                    rank = (1, archive_lower, mod_rank, str(mod_key))
            else:
                rank = (
                    0 if owner is None else 2,
                    mod_rank if owner is None else self._plugin_rank.get(
                        str(owner), mod_rank),
                    mod_rank,
                    archive_lower,
                    str(mod_key),
                )
            self._archive_units.append((rank, str(archive_key)))
        self._archive_order = [
            archive for _rank, archive in sorted(self._archive_units)
        ]

    def refresh_batches(
        self,
        mod_names: Iterable[str] | None = None,
        *,
        progress: Callable[[RefreshProgress], None] | None = None,
        cancel=None,
        inventory: SharedInventory | None = None,
    ) -> Iterable[dict]:
        self.prepare_profile_rules(cancel=cancel)
        self._archive_units.clear()
        if mod_names is None:
            try:
                names = sorted(
                    entry.name for entry in self.staging.iterdir()
                    if entry.is_dir() and not entry.name.endswith("_separator")
                )
            except OSError:
                names = []
            names.append(OVERWRITE_NAME)
            names.append(ROOT_FOLDER_NAME)
        else:
            names = list(dict.fromkeys(mod_names))
        total = len(names)
        files_scanned = archives_scanned = 0
        for index, name in enumerate(names, 1):
            _check_cancel(cancel)
            batch = self.build_manifest(name, cancel=cancel, inventory=inventory)
            files_scanned += sum(
                1 for candidate in batch["candidates"]
                if candidate["kind"] != "archive_member")
            archives_scanned += len({
                candidate["archive_key"] for candidate in batch["candidates"]
                if candidate["archive_key"]
            })
            if progress is not None:
                progress(RefreshProgress(
                    index, total, files_scanned, archives_scanned, name))
            yield batch
        self._archive_order = [
            archive for _rank, archive in sorted(self._archive_units)
        ]

    @property
    def archive_order(self) -> list[str]:
        return list(self._archive_order)

    def build_intent(self, operation_hint: dict | None = None) -> dict:
        from Utils.mods.modlist import read_modlist
        entries = read_modlist(self.profile_dir / "modlist.txt")
        mods = [
            {
                "name": entry.name,
                "key": _normalise_mod_key(entry.name),
                "enabled": bool(entry.enabled),
                "variant_key": self.variant_key(entry.name),
            }
            for entry in entries
            if not entry.is_separator and entry.name != ROOT_FOLDER_NAME
        ]
        try:
            from Utils.profiles.state import read_disabled_plugins
            disabled = {
                _normalise_mod_key(name): sorted({
                    str(path).lower().encode("utf-8", "surrogateescape")
                    for path in paths
                })
                for name, paths in read_disabled_plugins(
                    self.profile_dir, None).items()
                if paths
            }
        except Exception:
            disabled = {}
        try:
            from Utils.plugins import read_loadorder
            plugin_order = read_loadorder(self.profile_dir / "loadorder.txt")
        except Exception:
            plugin_order = []
        intent_sources = [
            self.profile_dir / "modlist.txt",
            self.profile_dir / "profile_state.json",
            self.profile_dir / "plugins.txt",
            self.profile_dir / "loadorder.txt",
        ]
        digest = hashlib.blake2b(digest_size=24)
        for path in intent_sources:
            digest.update(path.name.encode())
            try:
                digest.update(path.read_bytes())
            except OSError:
                digest.update(b"\0")
        return {
            "profile_id": str(self.profile_dir.resolve(strict=False)),
            "intent_hash": digest.digest(),
            "rules_hash": self.rules_hash(),
            "previous_rules_hash": (operation_hint or {}).get(
                "previous_rules_hash", b""),
            "mods": mods,
            # The volatile providers are active outside the visible modlist,
            # but still have rule-derived candidate variants.  Carry their
            # selected keys explicitly so Rust can restore only this profile's
            # variants instead of loading every cached profile variant.
            "special_variants": {
                OVERWRITE_NAME.lower(): self.variant_key(OVERWRITE_NAME),
                ROOT_FOLDER_NAME.lower(): self.variant_key(ROOT_FOLDER_NAME),
            },
            "archive_order": self.archive_order,
            "plugin_order": [
                str(name).lower().rsplit(".", 1)[0]
                for name in plugin_order
            ],
            "plugin_extensions": [
                str(ext).lower()
                for ext in (getattr(self.game, "plugin_extensions", None) or ())
            ],
            "disabled_plugin_paths": disabled,
            "loose_beats_archive": not bool(
                set(getattr(self.game, "archive_extensions", ()) or ())
                & {".pak", ".utoc", ".ucas"}
            ),
            "normalize_folder_case": self._normalize_folder_case,
            "casing_strategy": str(
                getattr(self.game, "filemap_casing", "upper") or "upper"),
            "casing_pins": {
                str(segment).lower(): str(spelling)
                for segment, spelling in (
                    getattr(self.game, "filemap_casing_pins", None) or {}
                ).items()
            },
            "hint": operation_hint or {},
        }
