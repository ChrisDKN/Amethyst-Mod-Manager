from __future__ import annotations

import json
from collections import Counter

from Nexus.nexus_meta import build_meta_from_download, normalise_game_domain
from Utils.collections.manifest import is_collection_manifest, load_collection_manifest
from Utils.collections.reset import _resolve_collection_priorities


def resolve_install_manifest(api, game_name, slug, revision_number,
                             download_link_path, collection_schema_cache, saved_path,
                             *, log, status):
    collection_schema: dict = {}
    if is_collection_manifest(collection_schema_cache):
        collection_schema = collection_schema_cache
        log("Collection install: reusing cached collection.json")
    if download_link_path and not collection_schema:
        status("Downloading collection manifest…")
        try:
            # Cache-first (reads/keeps <slug>_rev<rev>.7z in the download cache)
            # - the detail view usually cached it already, so a flaky CDN at
            # install time doesn't cost us the manifest.
            collection_schema = load_collection_manifest(
                api, game_name, slug, revision_number,
                download_link_path, log_fn=log)
            log(f"Collection install: parsed collection.json "
                f"({len(collection_schema.get('mods', []))} mod entries, "
                f"{len(collection_schema.get('plugins', []))} plugins)")
        except Exception as exc:
            log(f"Collection install: could not download collection.json: {exc}")
    if not collection_schema and saved_path is not None and saved_path.is_file():
        try:
            saved_schema = json.loads(saved_path.read_text(encoding="utf-8"))
            if is_collection_manifest(saved_schema):
                collection_schema = saved_schema
                log("Collection install: using the profile's saved collection.json")
        except Exception:
            collection_schema = {}
    if not collection_schema:
        message = ("Collection manifest unavailable or invalid; installation "
                   "stopped before downloading mods. Retry when collection.json "
                   "is available.")
        log(f"Collection install: {message}")
        status(message)
        raise RuntimeError(message)

    return collection_schema


def _fomod_choices_from_collection(choices: dict) -> "dict[str, dict[str, list[str]]]":
    """Convert a collection.json FOMOD ``choices`` block to the saved_selections
    format ``{step_key: {group: [plugins]}}`` that ``resolve_files`` expects.

    Vortex includes hidden steps and empty groups in ``options``. Keep them so
    duplicate step indexes remain aligned, but only non-empty choice lists are
    treated as evidence that the curator selected something. Blank plugin names
    are valid and must be preserved as explicit selections.
    """
    result: dict = {}
    seen_names: set = set()
    for step_idx, step in enumerate(choices.get("options", [])):
        groups: dict = {}
        for group in step.get("groups", []):
            group_name = group.get("name", "")
            plugin_names = [c.get("name", "")
                            for c in group.get("choices", [])
                            if isinstance(c, dict) and "name" in c]
            groups.setdefault(group_name, []).extend(plugin_names)
        step_name = step.get("name") or ""
        if step_name.strip() and step_name not in seen_names:
            seen_names.add(step_name)
            result[step_name] = groups
        else:
            result[str(step_idx)] = groups
    return result


def resolved_file_id(mod) -> int:
    return int(getattr(mod, "resolved_file_id", 0) or mod.file_id or 0)


class CollectionManifestIndex:
    def __init__(self, collection_schema: dict):
        schema_mods = collection_schema.get("mods", [])
        self.mod_count = len(schema_mods)
        schema_plugins: list[dict] = collection_schema.get("plugins", [])
        self.fomod_expected_installed_files = {
            str(plugin.get("name") or "").strip().lower()
            for plugin in schema_plugins if plugin.get("name")
        }
        self.fomod_expected_active_files = {
            str(plugin.get("name") or "").strip().lower()
            for plugin in schema_plugins
            if plugin.get("name") and plugin.get("enabled", True)
        }
        self.priorities: dict[int, int] = _resolve_collection_priorities(collection_schema)
        self.names_by_priority: dict[int, str] = {}
        self.logical_names: dict[int, str] = {}
        self.mod_ids: dict[int, int] = {}
        self.install_types: dict[int, str] = {}
        self.categories: dict[int, str] = {}
        self.phases: dict[int, int] = {}
        self.sizes: dict[int, int] = {}
        self.checksums: dict[int, str] = {}
        self.domains: dict[int, str] = {}
        # Download order can differ from modlist priority.
        self.array_positions: dict[int, int] = {}
        self.fomod_choices: dict[int, dict] = {}
        self.bain_choices: dict[int, dict] = {}
        self.replicate_hashes: dict[int, list] = {}
        raw_logical_names: dict[int, str] = {}
        raw_display_names: dict[int, str] = {}
        for schema_mod in schema_mods:
            src = schema_mod.get("source") or {}
            fid = src.get("fileId")
            if fid is not None:
                fid = int(fid)
                raw_logical_names[fid] = src.get("logicalFilename") or ""
                raw_display_names[fid] = schema_mod.get("name") or ""
        logical_counts = Counter(name for name in raw_logical_names.values() if name)

        for pos, schema_mod in enumerate(schema_mods):
            src = schema_mod.get("source") or {}
            fid = src.get("fileId")
            if fid is None:
                continue
            fid = int(fid)
            topo_pos = self.priorities.get(fid, pos)
            self.names_by_priority[topo_pos] = schema_mod.get("name") or ""
            raw_logical = raw_logical_names.get(fid, "")
            schema_name = raw_display_names.get(fid, "")
            if raw_logical and logical_counts.get(raw_logical, 0) > 1:
                logical = schema_name or raw_logical
            else:
                logical = raw_logical or schema_name
            self.logical_names[fid] = logical
            mid = src.get("modId")
            if mid:
                self.mod_ids[fid] = int(mid)
            size = src.get("fileSize")
            if size:
                try:
                    self.sizes[fid] = int(size)
                except (TypeError, ValueError):
                    pass
            checksum = (src.get("md5") or "").strip().lower()
            if checksum:
                self.checksums[fid] = checksum
            domain = (schema_mod.get("domainName") or "").strip()
            if domain:
                self.domains[fid] = domain
            self.array_positions[fid] = pos
            details = schema_mod.get("details") or {}
            install_type = (details.get("type") or "").strip()
            if install_type:
                self.install_types[fid] = install_type
            category = (details.get("category") or "").strip()
            if category:
                self.categories[fid] = category
            try:
                self.phases[fid] = int(schema_mod.get("phase") or 0)
            except (TypeError, ValueError):
                self.phases[fid] = 0
            choices = schema_mod.get("choices") or {}
            if schema_mod.get("hashes") is not None:
                from Utils.collections.replicate import validate_hashes
                validate_hashes(schema_mod["hashes"])
                self.replicate_hashes[fid] = schema_mod["hashes"]
            choice_type = choices.get("type") or ""
            # Vortex manifests carry no "type" key - a bare {"options": [...]}
            # (see any published collection.json) is the FOMOD replay format.
            if choice_type == "fomod" or (not choice_type and choices.get("options")):
                self.fomod_choices[fid] = _fomod_choices_from_collection(choices)
            elif choice_type == "fomod_selections":
                self.fomod_choices[fid] = choices["selections"]
            elif choice_type == "bain_selections":
                self.bain_choices[fid] = choices["selections"]

    def sort_key(self, mod):
        return self.priorities.get(mod.file_id, self.mod_count)

    def mod_domain(self, mod, game_domain) -> str:
        return (normalise_game_domain(
                    getattr(mod, "domain_name", "") or "")
                or normalise_game_domain(
                    self.domains.get(mod.file_id, ""))
                or game_domain)

    def mod_id(self, mod) -> int:
        return self.mod_ids.get(mod.file_id, 0) or mod.mod_id

    def install_metadata(self, mod, effective_domain, slug):
        try:
            effective_mod_id = self.mod_id(mod)
            pmeta = build_meta_from_download(
                game_domain=effective_domain, mod_id=effective_mod_id,
                file_id=resolved_file_id(mod), archive_name=mod.file_name or "",
                from_collection=slug)
            pmeta.nexus_name = mod.mod_name or ""
            pmeta.nexus_file_name = getattr(mod, "resolved_nexus_file_name", "") or ""
            pmeta.author = mod.mod_author or ""
            pmeta.version = mod.version or ""
            if getattr(mod, "category_id", 0):
                pmeta.category_id = mod.category_id
            if getattr(mod, "category_name", ""):
                pmeta.category_name = mod.category_name
            pmeta.file_category = getattr(mod, "resolved_file_category", "") or ""
            pmeta.collection_source_file_id = int(mod.file_id or 0)
            pmeta.collection_install_type = self.install_types.get(
                mod.file_id, "")
            # Manifest category name (details.category) - the only source, as
            # the GraphQL mod list omits categories. Applied when the mod
            # object itself carries none.
            schema_category = self.categories.get(mod.file_id, "")
            if schema_category and not pmeta.category_name:
                pmeta.category_name = schema_category
            if pmeta.collection_install_type.lower() == "dinput":
                pmeta.root_folder = True
            pmeta.collection_optional = bool(getattr(mod, "optional", False))
            pmeta.collection_phase = self.phases.get(mod.file_id, 0)
            return pmeta
        except Exception:
            return None

    def expected_size(self, mod) -> int:
        if resolved_file_id(mod) != int(mod.file_id or 0):
            return int(getattr(mod, "size_bytes", 0) or 0)
        return int(self.sizes.get(mod.file_id, 0)
                   or getattr(mod, "size_bytes", 0) or 0)

    def expected_md5(self, mod) -> str:
        if resolved_file_id(mod) != int(mod.file_id or 0):
            return ""
        return (self.checksums.get(mod.file_id, "")
                or (getattr(mod, "md5", "") or "").strip().lower())
