"""Toolkit-neutral automatic (premium) Nexus collection installer (no Tk / no Qt).

A faithful port of ``gui/collections_dialog.py:_run_install`` - the premium
download→install pipeline - with the Tk widget calls replaced by a callback
interface and the Tk-only ``install_mod_from_archive`` replaced by the neutral
``Utils.mods.install.install_collection_archive``. The heavy backend
(``fomod_installer``/``bain_installer``/``nexus_download``/``Utils.collections.reset``/
``nexus_meta``/``loot_sorter``) is reused verbatim.

Load order is driven by ``collection.json`` from the collection archive: the
``mods`` array (via ``_resolve_collection_priorities``) defines install order,
the ``plugins`` array defines plugins.txt order. Both are written after all mods
install.

The caller (Qt) constructs :class:`CollectionInstallCallbacks` (each a single
``Signal.emit`` marshaling to a UI-thread slot) + :class:`CollectionInstallControl`
(cancel/pause/stop Events) and runs :func:`run_collection_install` on a daemon
thread. Interactive FOMOD/BAIN mods with no author selections are DEFERRED to the
end and resolved one-by-one via ``callbacks.resolve_fomod`` / ``resolve_bain``.

v1 wires the NEW-profile path (the primary flow). Append/update reconcile helpers
are ported but not yet wired (see ``overwrite_existing`` / ``update_context``).
"""

from __future__ import annotations

import itertools as _itertools
import json
import queue as _queue
import re
import threading
from collections import Counter
from contextlib import nullcontext
from pathlib import Path

from Utils.collections.reset import (
    _resolve_collection_priorities, _apply_collection_groups)
from Utils.diagnostics.performance import InstallerTrace
from Utils.config_paths import get_download_cache_dir_for_game, list_all_cache_dirs
from Utils.downloads.locations import (
    is_default_downloads_disabled, load_extra_download_locations)
from Utils.downloads.resources import InstallResources
from Utils.downloads.scheduler import order_by_size, run_pipelined, take_admitted
from Utils.downloads.speed import RollingDownloadSpeed
from Utils.archives.budget import ExtractionMemoryBudget, probe_archive
from Utils.fs.clone import clone_tree_hardlinked
from Utils.mods.install import (
    install_collection_archive, FOMOD_DEFERRED, BAIN_DEFERRED,
    _extract_archive)
from Utils.mods.modlist import read_modlist, write_modlist, ModEntry
from Utils.plugins import (
    read_plugins, read_loadorder, write_plugins, write_loadorder, PluginEntry,
    enforce_primary_plugin_order,
)
from Utils.ui.config import (
    load_collection_settings, load_clear_archive_after_install,
    load_keep_fomod_archives, _MAX_EXTRACT_WORKERS_CEILING)
from Nexus.nexus_download import (
    ArchiveLookupIndex, DownloadResult, _find_cached_archive, _clean_nexus_stem,
    delete_archive_and_sidecar, _get_downloads_dir)
from Nexus.nexus_meta import build_meta_from_download, normalise_game_domain


def _update_preferred_name(staging, preferred: str, slug: str, file_id: int) -> str:
    occupied = Path(staging) / preferred
    if not preferred or not (occupied.exists() or occupied.is_symlink()):
        return preferred
    base = f"{preferred} [{slug or 'collection'} {file_id}]"
    candidate = base
    index = 2
    while ((Path(staging) / candidate).exists()
           or (Path(staging) / candidate).is_symlink()):
        candidate = f"{base} {index}"
        index += 1
    return candidate


def _retirement_candidates(members, install_order, bundled_folders,
                           preinstalled_order=(), queued=(), pending=()):
    needed = {name.casefold() for _, name in install_order}
    needed.update(name.casefold() for name in bundled_folders)
    needed.update(name.casefold() for _, name in preinstalled_order)
    return list(dict.fromkeys(
        name for name in (*queued, *members, *pending)
        if isinstance(name, str) and name and Path(name).name == name
        and name.casefold() not in needed))


def _adopted_disabled_folders(staging_path, install_order, disabled_rows,
                              disabled_ids, previous_manifest, install_id, slug):
    from Utils.collections.installed import _manifest_match
    from Utils.collections.ownership import read_ownership
    from Nexus.nexus_meta import read_meta
    adopted = set()
    for _, folder in install_order:
        if folder.casefold() not in disabled_rows:
            continue
        path = staging_path / folder
        owner = read_ownership(path / "meta.ini")
        if owner.get("mod_id") in disabled_ids:
            adopted.add(folder.casefold())
        elif (previous_manifest and owner.get("introduced")
              and install_id in owner.get("installations", ())
              and (source := read_meta(path / "meta.ini").from_collection)
              and source.casefold() != slug.casefold()
              and not _manifest_match(path, previous_manifest)):
            adopted.add(folder.casefold())
    return adopted


# ---------------------------------------------------------------------------
# Pure map helpers moved verbatim from gui/collections_dialog.py (imported back
# there to keep ONE implementation). No Tk.
# ---------------------------------------------------------------------------
def _reserve_collection_names(base_names, queued_ids, ambiguous_ids,
                              occupied_names, claimed_names, preserve_existing):
    occupied_keys = {name.casefold() for name in occupied_names}
    reserved = {name.casefold() for name in base_names.values()}
    reserved.update(occupied_keys)
    reserved.update(claimed_names)
    planned = {}
    for fid in queued_ids:
        name = base_names[fid]
        key = name.casefold()
        if (fid in ambiguous_ids or key in claimed_names
                or (key in occupied_keys and (preserve_existing or name not in occupied_names))):
            base = f"{name} [file {fid}]"
            name = base
            index = 2
            while name.casefold() in reserved:
                name = f"{base} {index}"
                index += 1
        reserved.add(name.casefold())
        planned[fid] = name
    return planned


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


_UPDATE_POLICIES = {"exact", "prefer", "latest"}


def _resolved_file_id(mod) -> int:
    return int(getattr(mod, "resolved_file_id", 0) or mod.file_id or 0)


def _update_int(entry: dict, *keys: str) -> int:
    for key in keys:
        try:
            value = int(entry.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value:
            return value
    return 0


def _update_chain(updates: list[dict], file_id: int) -> list[dict]:
    chain: list[dict] = []
    seen = {int(file_id)}
    current = int(file_id)
    while current:
        edge = next((u for u in updates
                     if _update_int(u, "old_file_id", "oldFileId") == current), None)
        if edge is None:
            break
        new_id = _update_int(edge, "new_file_id", "newFileId")
        if not new_id or new_id in seen:
            break
        chain.append(edge)
        seen.add(new_id)
        current = new_id
    return chain


def _version_at_least(candidate: str, authored: str) -> bool:
    try:
        from Nexus.nexus_update_checker import _parse_version
        candidate_v = _parse_version(candidate)
        authored_v = _parse_version(authored)
        return candidate_v >= authored_v if candidate_v and authored_v else True
    except Exception:
        return True


def _policy_candidate(files, updates, file_id: int, version: str, policy: str):
    by_id = {int(f.file_id): f for f in files if getattr(f, "file_id", 0)}

    def _uploaded(edge) -> int:
        timestamp = _update_int(edge, "uploaded_timestamp", "uploadedTimestamp")
        candidate = by_id.get(_update_int(edge, "new_file_id", "newFileId"))
        return timestamp or int(getattr(candidate, "uploaded_timestamp", 0) or 0)

    chain = sorted(
        _update_chain(updates, file_id),
        key=_uploaded,
        reverse=True,
    )
    for edge in chain:
        candidate = by_id.get(_update_int(edge, "new_file_id", "newFileId"))
        if candidate is not None and (
                policy == "latest" or _version_at_least(candidate.version, version)):
            return candidate
    active = [f for f in files
              if int(getattr(f, "category_id", 0) or 0) not in (4, 6)
              and (getattr(f, "category_name", "") or "").upper()
              not in ("OLD_VERSION", "ARCHIVED")]
    if len(active) == 1 and (
            policy == "latest" or _version_at_least(active[0].version, version)):
        return active[0]
    return None


def _activate_policy_candidate(mod, candidate) -> None:
    if candidate is None:
        return
    mod.resolved_file_id = int(candidate.file_id)
    mod.file_name = candidate.file_name or mod.file_name
    mod.version = candidate.version or mod.version
    mod.size_bytes = int(candidate.size_in_bytes
                         or (candidate.size_kb or 0) * 1024 or mod.size_bytes or 0)
    mod.resolved_nexus_file_name = candidate.name or ""
    mod.resolved_file_category = candidate.category_name or ""


def _prepare_collection_update_policies(api, mods: list, schema_mods: list[dict],
                                        default_domain: str, status, log, stop) -> None:
    schema_by_fid: dict[int, dict] = {}
    for entry in schema_mods:
        src = entry.get("source") or {}
        try:
            fid = int(src.get("fileId") or 0)
        except (TypeError, ValueError):
            fid = 0
        if fid:
            schema_by_fid[fid] = entry

    targets: list[tuple[object, tuple[str, int], str]] = []
    for mod in mods:
        fid = int(getattr(mod, "file_id", 0) or 0)
        mod.resolved_file_id = fid
        entry = schema_by_fid.get(fid, {})
        src = entry.get("source") or {}
        policy = (src.get("updatePolicy")
                  or getattr(mod, "update_policy", "exact") or "exact").lower()
        if policy not in _UPDATE_POLICIES:
            policy = "exact"
        mod.update_policy = policy
        if policy == "exact" or not fid or api is None:
            continue
        domain = normalise_game_domain(entry.get("domainName") or "") \
            or normalise_game_domain(getattr(mod, "domain_name", "") or "") \
            or default_domain
        try:
            mod_id = int(src.get("modId") or getattr(mod, "mod_id", 0) or 0)
        except (TypeError, ValueError):
            mod_id = 0
        if domain and mod_id:
            targets.append((mod, (domain, mod_id), entry.get("version") or mod.version or ""))

    if not targets:
        return
    status(f"Resolving update policies for {len(targets)} mod(s)…")

    page_data: dict[tuple[str, int], tuple[list, list[dict]]] = {}
    keys = list(dict.fromkeys(key for _mod, key, _version in targets))

    def _fetch(key):
        if stop.is_set():
            return key, [], []
        domain, mod_id = key
        listing = api.get_mod_files(domain, mod_id)
        updates = list(getattr(listing, "file_updates", None) or [])
        if not updates:
            get_updates = getattr(api, "get_mod_file_updates", None)
            if callable(get_updates):
                updates = get_updates(domain, mod_id)
        return key, list(listing.files or []), updates

    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=min(8, len(keys)),
                            thread_name_prefix="col-policy") as pool:
        futures = {pool.submit(_fetch, key): key for key in keys}
        for future in as_completed(futures):
            key = futures[future]
            try:
                result_key, files, updates = future.result()
                page_data[result_key] = (files, updates)
            except Exception as exc:
                log(f"Collection policy: could not inspect {key[0]}/mods/{key[1]}: {exc}")

    for mod, key, version in targets:
        files, updates = page_data.get(key, ([], []))
        candidate = _policy_candidate(
            files, updates, mod.file_id, version, mod.update_policy)
        if candidate is None or int(candidate.file_id) == int(mod.file_id):
            continue
        mod._policy_fallback = candidate
        pinned = next((f for f in files if int(f.file_id) == int(mod.file_id)), None)
        archived = pinned is None or int(getattr(pinned, "category_id", 0) or 0) == 6 \
            or (getattr(pinned, "category_name", "") or "").upper() == "ARCHIVED"
        mod._policy_exact_unavailable = archived
        if mod.update_policy == "latest":
            _activate_policy_candidate(mod, candidate)
            log(f"Collection policy: '{mod.mod_name}' latest resolved "
                f"{mod.file_id} → {candidate.file_id}")
        elif archived:
            log(f"Collection policy: '{mod.mod_name}' exact file {mod.file_id} "
                f"is unavailable; prepared fallback {candidate.file_id}")


# ---------------------------------------------------------------------------
# Callback / control interface (the Qt caller wires each to a Signal.emit).
# ---------------------------------------------------------------------------
from Utils.downloads.install import (
    _noop,
    InstallCallbacks as CollectionInstallCallbacks,
    InstallControl as CollectionInstallControl,
)


# ---------------------------------------------------------------------------
# Cancel cleanup (neutral body of _do_cancel_cleanup; the Tk topbar tail is the
# caller's job).
# ---------------------------------------------------------------------------
def cleanup_cancelled_install(game, profile_dir: "Path | None", *,
                              delete_profile: bool = True,
                              clear_cache: bool = False, log_fn=_noop) -> None:
    """Restore any deployed files, optionally delete the collection profile
    dir, and optionally clear this game's download cache.

    ``delete_profile`` must be True ONLY when the cancelled install created
    the profile itself (a fresh new-profile install). Continue/append/resume/
    update installs target a pre-existing profile - deleting it would destroy
    the user's mods and settings (GH#278)."""
    import shutil
    if profile_dir is not None and Path(profile_dir).is_dir() and game is not None \
            and getattr(game, "is_configured", lambda: True)():
        try:
            game.set_active_profile_dir(Path(profile_dir))
            game.load_paths()
            if hasattr(game, "restore"):
                game.restore()
        except Exception as exc:
            log_fn(f"Cancel: restore failed: {exc}")
        try:
            from Utils.deployment import (
                restore_root_folder_for_game, root_deployment_present,
            )
            root_folder_dir = game.get_effective_root_folder_path()
            game_root = game.get_game_path()
            if root_deployment_present(root_folder_dir) and game_root:
                restore_root_folder_for_game(
                    game,
                    root_folder_dir=root_folder_dir,
                    game_root=game_root,
                )
        except Exception as exc:
            log_fn(f"Cancel: restore_root_folder failed: {exc}")
        try:
            game.set_active_profile_dir(None)
            game.load_paths()
        except Exception:
            pass
    if profile_dir is not None and Path(profile_dir).is_dir():
        if delete_profile:
            try:
                shutil.rmtree(str(profile_dir))
                log_fn(f"Cancel: deleted profile dir {profile_dir}")
            except Exception as exc:
                log_fn(f"Cancel: failed to delete profile dir: {exc}")
        else:
            log_fn(f"Cancel: kept pre-existing profile dir {profile_dir}")
    if clear_cache:
        try:
            game_cache = get_download_cache_dir_for_game(getattr(game, "name", "") or "")
            if game_cache and game_cache.is_dir():
                for item in game_cache.iterdir():
                    try:
                        if item.is_file() or item.is_symlink():
                            item.unlink()
                        elif item.is_dir():
                            shutil.rmtree(str(item), ignore_errors=True)
                    except Exception:
                        pass
                log_fn("Cancel: cleared download cache")
        except Exception as exc:
            log_fn(f"Cancel: failed to clear download cache: {exc}")


def resolve_preinstalled_order(collection_schema: dict,
                               staged: "list[tuple[int, str]]",
                               ) -> "list[tuple[int, str]]":
    """Map ``(mods-array index, folder)`` pairs into the install_order key space.

    Mods installed outside the Nexus pipeline (currently Thunderstore) still
    have to land at the position the manifest author gave them. They cannot use
    their array index directly: ``_resolve_collection_priorities`` only ranks
    entries that HAVE a fileId, so its positions are dense over the Nexus
    entries alone (0 = top of modlist) while an array index counts every entry.

    So the array is walked once, in the same reversed order the topo sort uses
    (mods[-1] wins conflicts → position 0), and each pre-installed mod takes a
    fractional key between its neighbouring Nexus positions. Fractions keep the
    integer keys the Nexus mods already own untouched, and ``install_order`` is
    only ever sorted, never indexed by key.

    Returns ``(key, folder)`` pairs, empty when nothing was pre-installed.
    """
    if not staged:
        return []
    if collection_schema.get("r2Import") is not None:
        return list(staged)
    schema_mods = collection_schema.get("mods") or []
    fid_to_pos = _resolve_collection_priorities(collection_schema)
    by_index = {int(i): folder for i, folder in staged}

    out: list = []
    # Walk highest-priority-first, mirroring _topo_sort_collection's reversal.
    # `last_pos` tracks the rank of the most recent Nexus entry seen, so a
    # pre-installed mod slots just after it - i.e. exactly where the author
    # put it relative to the mods that DO have a position.
    last_pos = -1.0
    run = 0
    for idx in range(len(schema_mods) - 1, -1, -1):
        src = (schema_mods[idx] or {}).get("source") or {}
        fid = src.get("fileId")
        if fid is not None and int(fid) in fid_to_pos:
            last_pos = float(fid_to_pos[int(fid)])
            run = 0
            continue
        folder = by_index.get(idx)
        if folder is None:
            continue
        # Successive pre-installed mods between the same pair of Nexus mods
        # keep their relative order via an increasing fraction.
        run += 1
        out.append((last_pos + run / (len(schema_mods) + 1.0), folder))
    return out


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
def run_collection_install(
        *, game, api, downloader, mods: list, download_link_path: str,
        profile_dir: "Path | None", old_profile_dir: "Path | None",
        collection_slug: str, revision_number: "int | None" = None,
        collection_domain: str = "",
        collection_total_size: int = 0,
        collection_schema_cache: "dict | None" = None,
        overwrite_existing: "bool | None" = None,
        skipped_fids: "set[int] | None" = None,
        skipped_mods: "list | None" = None,
        skip_existing: bool = False,
        with_bundled: bool = True,
        update_context: "dict | None" = None,
        manual_mode: bool = False,
        manual_archive_paths: "dict[int, Path] | None" = None,
        download_only: bool = False,
        append_card_info: "dict | None" = None,
        ownership=None,
        local_bundle_zip: str = "",
        preinstalled_order: "list[tuple[int, str]] | None" = None,
        append_pre_existing: "list[ModEntry] | None" = None,
        preinstall_failures: "list[str] | None" = None,
        mutation_coordinated: bool = False,
        callbacks: "CollectionInstallCallbacks | None" = None,
        control: "CollectionInstallControl | None" = None) -> None:
    """Download then install every mod in *mods* in collection-defined order.

    Faithful port of ``CollectionsDialog._run_install`` - see module docstring.
    ``overwrite_existing``: None=new-profile install; a bool selects append.
    ``append_card_info``: display fields for the collection (NexusCollection as
    a dict) - on append runs the manifest is recorded to
    ``<profile>/installed_collections/<slug>.json`` (instead of clobbering the
    profile's primary ``collection.json``) so the Collections browser can list
    and cleanly remove appended collections. Written up-front, so a cancelled
    or paused append still leaves the record and Remove cleans up the partial
    install.
    ``update_context``: for update or reinstall in an existing profile, use a
    snapshot to preserve current order and states while inserting new mods
    beside their schema neighbours after bundled content is staged.
    ``manual_mode``: non-premium install (port of Tk ``_run_manual_install``):
    the download producer is replaced by a sequential per-mod prompt
    (``callbacks.on_manual_mod``) + download-folder poll; the user downloads
    each archive in a browser (or picks it / skips via ``control.manual_queue``)
    and the same install consumers take it from there.
    ``manual_archive_paths``: exact file-ID to local archive mapping for an
    unattended manual-mode run. Every queued file must have a supplied archive.
    ``download_only``: fetch every manifest archive into the download cache and
    install NOTHING - no extraction, staging or profile writes. ``profile_dir``
    is then None and the run ends once the download pipeline drains.
    ``local_bundle_zip``: the ``.amethyst`` file behind a local-manifest import.
    There is no cached collection archive for those, so Step 3b reads the
    manifest's binary patches (``patches/`` members) from this zip instead; the
    bundled ``mods/`` + ``profile/`` members are extracted by the caller after
    the run (``Utils.profiles.export.install_local_bundle``).
    """
    cb = callbacks or CollectionInstallCallbacks()
    ctl = control or CollectionInstallControl()
    log = cb.on_log
    from Utils.collections.options import CollectionInstallReport, BUNDLE_PENDING
    report = CollectionInstallReport(failed_stages=list(preinstall_failures or []))
    failure_stages = ["preinstall"] if preinstall_failures else []

    def record_failure(stage, message):
        failure_stages.append(stage)
        report.failed_stages.append(message)

    if local_bundle_zip:
        report.failed_stages.append(BUNDLE_PENDING)
    if profile_dir is not None and overwrite_existing is None and not download_only:
        from Utils.profiles.state import merge_profile_settings
        merge_profile_settings(profile_dir, {"collection_install_report": {
            "failed_stages": ["Installation did not finish"], "verified": False}})
    game_domain = normalise_game_domain(
        (collection_domain or "").strip()
        or getattr(game, "nexus_game_domain", None)
        or getattr(game, "game_id", "") or "")

    _slug = collection_slug or ""
    _set_status = cb.on_status
    _set_progress = cb.on_progress

    # download_only never touches a profile: no active-profile swap (that would
    # repoint the live game object), and the paths stay None so a missed write
    # raises instead of landing in the user's real profile.
    if download_only:
        modlist_path = plugins_path = staging_path = None
    else:
        game.set_active_profile_dir(profile_dir)
        game.load_paths()
        modlist_path = profile_dir / "modlist.txt"
        plugins_path = profile_dir / "plugins.txt"
        staging_path = game.get_effective_mod_staging_path()
        if update_context is not None:
            star_prefix = getattr(game, "plugins_use_star_prefix", True)
            update_context["plugin_baseline"] = {
                "plugins": [(entry.name, entry.enabled) for entry in
                            read_plugins(plugins_path, star_prefix=star_prefix)],
                "loadorder": read_loadorder(profile_dir / "loadorder.txt"),
            }
    installed = 0
    skipped = 0
    total = len(mods)

    _is_append_run = overwrite_existing is not None
    _append_pre_existing: "list[ModEntry]" = []
    if _is_append_run:
        if append_pre_existing is not None:
            _append_pre_existing = list(append_pre_existing)
        elif modlist_path is not None:
            _append_pre_existing = read_modlist(modlist_path)

    # ------------------------------------------------------------------
    # Step 1: fetch/parse collection.json for authoritative order
    # ------------------------------------------------------------------
    from Utils.collections.manifest import is_collection_manifest
    collection_schema: dict = {}
    if is_collection_manifest(collection_schema_cache):
        collection_schema = collection_schema_cache
        log("Collection install: reusing cached collection.json")
    if download_link_path and not collection_schema:
        _set_status("Downloading collection manifest…")
        try:
            # Cache-first (reads/keeps <slug>_rev<rev>.7z in the download cache)
            # - the detail view usually cached it already, so a flaky CDN at
            # install time doesn't cost us the manifest.
            from Utils.collections.manifest import load_collection_manifest
            collection_schema = load_collection_manifest(
                api, getattr(game, "name", "") or "", _slug, revision_number,
                download_link_path, log_fn=log)
            log(f"Collection install: parsed collection.json "
                f"({len(collection_schema.get('mods', []))} mod entries, "
                f"{len(collection_schema.get('plugins', []))} plugins)")
        except Exception as exc:
            log(f"Collection install: could not download collection.json: {exc}")
    if not collection_schema and not _is_append_run and update_context is None \
            and profile_dir is not None:
        # Last resort for a resume/continue run. An update needs the new
        # revision's manifest; an append needs its own collection's manifest.
        _saved = profile_dir / "collection.json"
        if _saved.is_file():
            try:
                saved_schema = json.loads(_saved.read_text(encoding="utf-8"))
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
        _set_status(message)
        raise RuntimeError(message)

    if not download_only:
        from Utils.collections.installed import begin_collection
        from Utils.collections.ownership import CollectionOwnership
        if ownership is None:
            record = begin_collection(
                profile_dir, slug=_slug, revision=revision_number,
                card=append_card_info or {}, manifest=collection_schema,
                appended=_is_append_run)
            record["skipped_fids"] = sorted(skipped_fids or ())
            from Utils.collections.installed import save_record
            save_record(record)
            ownership = CollectionOwnership(staging_path, record)
        else:
            ownership.record["manifest"] = collection_schema
            from Utils.collections.installed import save_record
            save_record(ownership.record)
        if not _is_append_run and update_context is None:
            from Utils.atomic_write import write_atomic_text
            write_atomic_text(profile_dir / "collection.json", json.dumps(collection_schema, indent=2))

    def _track_collection_mod(name):
        if ownership is None or not name:
            return
        try:
            ownership.track(name)
        except Exception as exc:
            message = f"Collection ownership for {name}: {exc}"
            record_failure("collection_ownership", message)
            log(message)

    from Utils.collections.providers import acquire as acquire_provider_entries
    provider_order, provider_failures = acquire_provider_entries(
        collection_schema, game, profile_dir, ctl, cb, ownership,
        download_only=download_only, skipped=[getattr(mod, "mod_name", mod) for mod in (skipped_mods or [])])
    preinstalled_order = list(preinstalled_order or []) + provider_order
    installed += len(provider_order)
    total += len(provider_order)
    report.failed_stages.extend(provider_failures)
    if provider_failures:
        failure_stages.append("provider_mods")
    for _position, name in preinstalled_order or []:
        _track_collection_mod(name)

    schema_mods: list[dict] = collection_schema.get("mods", [])
    report.intentional_skips.extend((collection_schema.get("r2Import") or {}).get("omitted", []))
    report.intentional_skips.extend(
        mod.get("name") or str((mod.get("source") or {}).get("fileId"))
        for mod in schema_mods
        if mod.get("optional") and int((mod.get("source") or {}).get("fileId") or 0) in (skipped_fids or set()))
    schema_plugins: list[dict] = collection_schema.get("plugins", [])
    fomod_expected_installed_files = {
        str(plugin.get("name") or "").strip().lower()
        for plugin in schema_plugins if plugin.get("name")
    }
    fomod_expected_active_files = {
        str(plugin.get("name") or "").strip().lower()
        for plugin in schema_plugins
        if plugin.get("name") and plugin.get("enabled", True)
    }
    schema_file_id_to_pos: dict[int, int] = _resolve_collection_priorities(collection_schema)
    schema_pos_to_name: dict[int, str] = {}
    schema_file_id_to_logical: dict[int, str] = {}
    schema_file_id_to_mod_id: dict[int, int] = {}
    schema_file_id_to_install_type: dict[int, str] = {}
    schema_file_id_to_category: dict[int, str] = {}
    schema_file_id_to_phase: dict[int, int] = {}
    # source.fileSize / source.md5 / mods[].domainName - the GraphQL mod list
    # omits these for cross-domain entries (e.g. a Skyrim SE mod referenced by
    # an Enderal SE collection), so manual mode matches against the manifest
    # values first (Tk parity: collections_dialog.py schema_file_id_to_size/…).
    schema_file_id_to_size: dict[int, int] = {}
    schema_file_id_to_md5: dict[int, str] = {}
    schema_file_id_to_domain: dict[int, str] = {}
    # Manifest order for balanced manual downloads, separate from modlist rank.
    schema_file_id_to_arrayidx: dict[int, int] = {}
    fomod_by_file_id: dict[int, dict] = {}
    bain_by_file_id: dict[int, dict] = {}
    replicate_by_file_id: dict[int, list] = {}
    _raw_logical: dict[int, str] = {}
    _raw_name: dict[int, str] = {}
    for schema_mod in schema_mods:
        src = schema_mod.get("source") or {}
        fid = src.get("fileId")
        if fid is not None:
            fid = int(fid)
            _raw_logical[fid] = src.get("logicalFilename") or ""
            _raw_name[fid] = schema_mod.get("name") or ""
    _logical_counts: dict[str, int] = {}
    for raw in _raw_logical.values():
        if raw:
            _logical_counts[raw] = _logical_counts.get(raw, 0) + 1

    for pos, schema_mod in enumerate(schema_mods):
        src = schema_mod.get("source") or {}
        fid = src.get("fileId")
        if fid is not None:
            fid = int(fid)
            topo_pos = schema_file_id_to_pos.get(fid, pos)
            schema_pos_to_name[topo_pos] = schema_mod.get("name") or ""
            raw_logical = _raw_logical.get(fid, "")
            schema_name = _raw_name.get(fid, "")
            if raw_logical and _logical_counts.get(raw_logical, 0) > 1:
                logical = schema_name or raw_logical
            else:
                logical = raw_logical or schema_name
            schema_file_id_to_logical[fid] = logical
            mid = src.get("modId")
            if mid:
                schema_file_id_to_mod_id[fid] = int(mid)
            _sz = src.get("fileSize")
            if _sz:
                try:
                    schema_file_id_to_size[fid] = int(_sz)
                except (TypeError, ValueError):
                    pass
            _md5_v = (src.get("md5") or "").strip().lower()
            if _md5_v:
                schema_file_id_to_md5[fid] = _md5_v
            _dom = (schema_mod.get("domainName") or "").strip()
            if _dom:
                schema_file_id_to_domain[fid] = _dom
            schema_file_id_to_arrayidx[fid] = pos
            _details = schema_mod.get("details") or {}
            _det_type = (_details.get("type") or "").strip()
            if _det_type:
                schema_file_id_to_install_type[fid] = _det_type
            _det_cat = (_details.get("category") or "").strip()
            if _det_cat:
                schema_file_id_to_category[fid] = _det_cat
            try:
                schema_file_id_to_phase[fid] = int(schema_mod.get("phase") or 0)
            except (TypeError, ValueError):
                schema_file_id_to_phase[fid] = 0
            choices = schema_mod.get("choices") or {}
            if schema_mod.get("hashes") is not None:
                from Utils.collections.replicate import validate_hashes
                validate_hashes(schema_mod["hashes"])
                replicate_by_file_id[fid] = schema_mod["hashes"]
            _ctype = choices.get("type") or ""
            # Vortex manifests carry no "type" key - a bare {"options": [...]}
            # (see any published collection.json) is the FOMOD replay format.
            if _ctype == "fomod" or (not _ctype and choices.get("options")):
                fomod_by_file_id[fid] = _fomod_choices_from_collection(choices)
            elif _ctype == "fomod_selections":
                fomod_by_file_id[fid] = choices["selections"]
            elif _ctype == "bain_selections":
                bain_by_file_id[fid] = choices["selections"]

    _prepare_collection_update_policies(
        api, mods, schema_mods, game_domain, _set_status, log, ctl.stop)

    def _sort_key(m):
        return schema_file_id_to_pos.get(m.file_id, len(schema_mods))

    ordered_mods = []
    seen_ids = set()
    for mod in sorted(mods, key=_sort_key):
        if mod.file_id and mod.file_id in seen_ids:
            total -= 1
            continue
        seen_ids.add(mod.file_id)
        ordered_mods.append(mod)

    base_names = {}
    for mod in (*ordered_mods, *(skipped_mods or [])):
        fid = mod.file_id
        if fid and fid not in base_names:
            base_names[fid] = (schema_file_id_to_logical.get(fid)
                               or schema_pos_to_name.get(schema_file_id_to_pos.get(fid))
                               or mod.mod_name or f"Nexus file {fid}")
    name_counts = Counter(name.casefold() for name in base_names.values())
    ambiguous_ids = {fid for fid, name in base_names.items()
                     if name_counts[name.casefold()] > 1}

    # ------------------------------------------------------------------
    # Step 2 pre-scan staging for already-installed mods
    # ------------------------------------------------------------------
    already_installed_by_ids: dict[tuple[str, int, int], str] = {}
    already_installed_by_fid: dict[tuple[str, int], str] = {}
    already_installed_by_collection: dict[tuple[str, int], str] = {}
    staging_lower_map: dict[str, str] = {}
    staging_all_names: dict[str, str] = {}
    # folder name (lower) -> file_id recorded in its meta.ini (0 if none). Used to
    # guard name-fallback removal of unticked optionals: a folder that carries a
    # DIFFERENT mod's file_id must never be removed just because its name matches
    # the cleaned-up title of a skipped optional (e.g. "X - AE" cleans to "X").
    staging_folder_identity: dict[str, tuple[str, int, int]] = {}

    # download_only leaves these paths None, so the pre-scan and the
    # unticked-optional removal below are both inert.
    _profile_mod_names: set[str] = set()
    if modlist_path is not None and modlist_path.is_file():
        try:
            for entry in read_modlist(modlist_path):
                _profile_mod_names.add(entry.name.lower())
        except Exception:
            pass

    import configparser as _cp
    if staging_path is not None and staging_path.exists():
        for mod_dir in staging_path.iterdir():
            if not mod_dir.is_dir():
                continue
            staging_all_names[mod_dir.name.lower()] = mod_dir.name
            if mod_dir.name.lower() in _profile_mod_names:
                staging_lower_map[mod_dir.name.lower()] = mod_dir.name
            meta_ini = mod_dir / "meta.ini"
            if not meta_ini.is_file():
                continue
            try:
                _parser = _cp.ConfigParser()
                _parser.read(str(meta_ini), encoding="utf-8")
                fid_str = _parser.get("General", "fileid", fallback="").strip()
                mid_str = _parser.get("General", "modid", fallback="").strip()
                source_fid_str = _parser.get(
                    "General", "collectionSourceFileId", fallback="").strip()
                source_slug = _parser.get(
                    "General", "fromCollection", fallback="").strip().lower()
                meta_domain = normalise_game_domain(
                    _parser.get("General", "gameName", fallback="")) \
                    or normalise_game_domain(game_domain)
                if fid_str and fid_str != "0":
                    if skip_existing and mod_dir.name.lower() not in _profile_mod_names:
                        continue
                    _fid = int(fid_str)
                    _mid = int(mid_str) if mid_str.isdigit() else 0
                    staging_folder_identity[mod_dir.name.lower()] = (
                        meta_domain, _mid, _fid)
                    if _mid > 0:
                        already_installed_by_ids[
                            (meta_domain, _mid, _fid)] = mod_dir.name
                    else:
                        already_installed_by_fid[
                            (meta_domain, _fid)] = mod_dir.name
                    if source_slug and source_fid_str.isdigit() \
                            and int(source_fid_str) > 0:
                        already_installed_by_collection[
                            (source_slug, int(source_fid_str))] = mod_dir.name
            except Exception:
                pass

    def _match_existing(mod) -> str:
        collection_match = already_installed_by_collection.get(
            ((_slug or "").strip().lower(), int(mod.file_id or 0)))
        if collection_match and (update_context is None or
                staging_folder_identity.get(collection_match.lower(), (None, None, None))[2]
                == _resolved_file_id(mod)):
            return collection_match
        _mid = (schema_file_id_to_mod_id.get(mod.file_id, 0)
                or getattr(mod, "mod_id", 0) or 0)
        _domain = normalise_game_domain(
            getattr(mod, "domain_name", "")
            or schema_file_id_to_domain.get(mod.file_id, "")
            or game_domain)
        resolved_fid = _resolved_file_id(mod)
        if _mid > 0 and (_domain, _mid, resolved_fid) in already_installed_by_ids:
            return already_installed_by_ids[(_domain, _mid, resolved_fid)]
        return already_installed_by_fid.get((_domain, resolved_fid), "")

    def _name_match_conflicts(mod, folder_name: str) -> bool:
        """Whether a name fallback points at a different Nexus identity."""
        existing = staging_folder_identity.get(folder_name.lower())
        if not existing:
            return update_context is not None
        domain, mid, fid = existing
        wanted_domain = normalise_game_domain(
            getattr(mod, "domain_name", "")
            or schema_file_id_to_domain.get(mod.file_id, "")
            or game_domain)
        wanted_mid = (schema_file_id_to_mod_id.get(mod.file_id, 0)
                      or getattr(mod, "mod_id", 0) or 0)
        if domain != wanted_domain or fid != _resolved_file_id(mod):
            return True
        return bool(mid and wanted_mid and mid != wanted_mid)

    def _name_candidates(mod) -> "list[str]":
        from Utils.mods.names import _suggest_mod_names
        logical = schema_file_id_to_logical.get(mod.file_id, "") or ""
        schema_name = schema_pos_to_name.get(
            schema_file_id_to_pos.get(mod.file_id, -1), "") or ""
        candidates: list[str] = []
        name_sources = (logical, schema_name) if (logical or schema_name) \
            else (mod.mod_name or "",)
        for raw in name_sources:
            if raw:
                for s in _suggest_mod_names(raw):
                    if s and s not in candidates:
                        candidates.append(s)
        return candidates

    # Remove staging folders for unticked optional mods
    if skipped_fids and skipped_mods and staging_path is not None:
        _removed_folders: list[str] = []
        for mod in skipped_mods:
            if not mod.file_id or mod.file_id not in skipped_fids:
                continue
            # Identity finds a candidate; ownership authorizes removal.
            folder_name = _match_existing(mod)
            if not folder_name and mod.file_id not in ambiguous_ids:
                # Name fallback: only for legacy installs with no id match. A
                # cleaned title ("HSMarkarth - The Warrens - AE" → "HSMarkarth -
                # The Warrens") can collide with a DIFFERENT mod's folder, so
                # never remove a folder that carries another mod's file_id -
                # removing an optional must never take out another mod.
                for candidate in _name_candidates(mod):
                    key = candidate.lower()
                    if key not in staging_lower_map:
                        continue
                    cand_folder = staging_lower_map[key]
                    _cand_identity = staging_folder_identity.get(
                        cand_folder.lower())
                    if _name_match_conflicts(mod, cand_folder):
                        log(f"Collection install: NOT removing '{cand_folder}' as "
                            f"the unticked optional '{mod.mod_name}' "
                            f"(file_id={mod.file_id}) - folder belongs to "
                            f"identity={_cand_identity}")
                        continue
                    folder_name = cand_folder
                    break
            if folder_name and ownership is not None:
                if update_context is not None:
                    update_context.setdefault("retire", []).append(folder_name)
                else:
                    from Utils.collections.installed import remove_collection_members
                    outcome = remove_collection_members(
                        game, profile_dir, ownership.record, candidates=[folder_name],
                        log_fn=log, mutation_coordinated=mutation_coordinated)
                    for mod_id in outcome.release.values():
                        ownership.members.pop(mod_id, None)
                    _removed_folders.extend(outcome.delete)
                    for name in outcome.retain:
                        log(f"Collection install: retained existing optional mod '{name}'")
        if _removed_folders and modlist_path is not None and modlist_path.is_file():
            try:
                _removed_set = set(_removed_folders)
                entries = [e for e in read_modlist(modlist_path)
                           if e.name not in _removed_set]
                write_modlist(modlist_path, entries)
            except Exception:
                pass

    if not download_only:
        try:
            from Utils.filegraph.service import FileGraphService
            _library = FileGraphService.open_library(
                game, profile_dir, log_fn=log)
            _library.ensure_ready(profile_dir)
            _catalog_names = {
                name.lower() for name in _library.manifest_fingerprints()
            }
            _missing_catalog = list(dict.fromkeys(
                staging_lower_map[entry.name.lower()]
                for entry in read_modlist(modlist_path)
                if not entry.is_separator
                and entry.name.lower() in staging_lower_map
                and entry.name.lower() not in _catalog_names
            )) if modlist_path is not None and modlist_path.is_file() else []
            if _missing_catalog:
                _library.refresh(profile_dir, mod_names=_missing_catalog)
                log(f"Collection install: repaired {len(_missing_catalog)} "
                    "missing catalog manifest(s) before installing.")
        except Exception as exc:
            log(f"Collection install: Filegraph catalog preparation skipped "
                f"({exc}).")

    # Keys are ints for Nexus mods and floats for pre-installed ones (see
    # resolve_preinstalled_order); they are only ever sorted and compared.
    install_order: list[tuple[float, str]] = []
    # Mods already staged by a pass that runs before this one (Thunderstore
    # imports). They are absent from `mods`, so without this they would look
    # like unknown folders and be appended at the BOTTOM of the new profile's
    # modlist instead of the position the manifest gave them.
    if preinstalled_order:
        install_order.extend(
            resolve_preinstalled_order(collection_schema, preinstalled_order))
    to_download: list = []

    # Per-mod outcome tracker for the end-of-install verification summary. Maps
    # file_id -> {name, status, detail}. Every mod that should end up staged is
    # recorded so we can loudly report any that silently fell out of the pipeline
    # (the "N mods missing" bug). status ∈ existing/queued/installed/deferred/
    # download_failed/stage_empty/error/no_file_id.
    _mod_outcomes: "dict[int, dict]" = {}

    def _record_outcome(mod, status, detail=""):
        fid = getattr(mod, "file_id", 0) or 0
        _mod_outcomes[fid] = {"name": getattr(mod, "mod_name", "") or "",
                              "mod_id": getattr(mod, "mod_id", 0) or 0,
                              "status": status, "detail": detail}

    # Bundle-source entries ship inside the collection archive and have no Nexus
    # file ID - Step 2c installs + counts them (or, for local .amethyst imports,
    # the post-install bundle extraction does). Counting them "skipped" here
    # reported perfectly-installed bundled mods as skipped in the final summary.
    _schema_bundle_names = {
        (m.get("name") or "").strip().lower() for m in schema_mods
        if ((m.get("source") or {}).get("type") or "").lower() == "bundle"
        or (m.get("source") or {}).get("bundle") is True}
    patched_fids = {
        int(entry["source"]["fileId"])
        for entry in schema_mods
        if entry.get("patches") and (entry.get("source") or {}).get("fileId")}
    claimed_names = {name.casefold() for _, name in install_order}

    # Classify: already-installed (skip) vs needs downloading
    for mod in ordered_mods:
        if not mod.file_id:
            if (getattr(mod, "source_type", "") == "bundle"
                    or (mod.mod_name or "").strip().lower() in _schema_bundle_names):
                _record_outcome(mod, "bundled")
                continue
            log(f"Collection install: skipping '{mod.mod_name}' - no file ID")
            _record_outcome(mod, "no_file_id")
            skipped += 1
            continue
        existing_folder: str = _match_existing(mod)
        if not existing_folder and mod.file_id not in ambiguous_ids:
            for candidate in _name_candidates(mod):
                key = candidate.lower()
                if key in staging_lower_map:
                    candidate_folder = staging_lower_map[key]
                    if not _name_match_conflicts(mod, candidate_folder):
                        existing_folder = candidate_folder
                        break
        if (existing_folder and update_context is not None and ownership is not None
                and mod.file_id in patched_fids):
            from Utils.collections.installed import plan_collection_removal
            wanted = (
                normalise_game_domain(getattr(mod, "domain_name", "")
                    or schema_file_id_to_domain.get(mod.file_id, "") or game_domain),
                schema_file_id_to_mod_id.get(mod.file_id, 0) or getattr(mod, "mod_id", 0),
                _resolved_file_id(mod))
            alternatives = [staging_all_names[lower]
                            for lower, identity in staging_folder_identity.items()
                            if identity == wanted and lower != existing_folder.lower()]
            safe = set(plan_collection_removal(
                game, profile_dir, ownership.record,
                candidates=[existing_folder, *alternatives]).delete)
            if existing_folder not in safe:
                replacement = next((name for name in alternatives if name in safe), "")
                if replacement:
                    existing_folder = replacement
                else:
                    log(f"Collection update: installing a separate copy of shared patch target "
                        f"'{existing_folder}'")
                    existing_folder = ""
        if existing_folder and existing_folder.casefold() not in claimed_names:
            claimed_names.add(existing_folder.casefold())
            log(f"Collection install: '{mod.mod_name}' already installed as "
                f"'{existing_folder}' - skipping")
            _track_collection_mod(existing_folder)
            _record_outcome(mod, "existing", existing_folder)
            if not skip_existing:
                install_order.append((_sort_key(mod), existing_folder))
            installed += 1
        else:
            _record_outcome(mod, "queued")
            to_download.append(mod)

    occupied_names = ({entry.name for entry in staging_path.iterdir()}
                      if staging_path is not None and staging_path.is_dir() else set())
    preferred_names = _reserve_collection_names(
        base_names, (mod.file_id for mod in to_download), ambiguous_ids,
        occupied_names, claimed_names,
        update_context is not None or overwrite_existing is False)

    # Mods classified as already-present/skipped BEFORE the pipeline. Status
    # and progress always count the whole collection - "Downloaded X/546" -
    # never just the to-download subset (Tk parity: _pre_done + count / total).
    _pre_done = installed + skipped
    if manual_archive_paths is not None and not manual_mode:
        raise ValueError("Manual archives require manual mode")
    if manual_archive_paths is not None:
        missing_archives = sorted({
            int(mod.file_id) for mod in to_download
            if int(mod.file_id) not in manual_archive_paths
        })
        if missing_archives:
            raise ValueError(
                "Manual archives are missing for file IDs: "
                + ", ".join(map(str, missing_archives)))

    # ------------------------------------------------------------------
    # Step 2 pipeline: download + install concurrently (producer/consumer).
    # ------------------------------------------------------------------
    _col_cfg = load_collection_settings()
    _DL_WORKERS = _col_cfg["max_concurrent"]
    _download_order = _col_cfg.get("download_order", "balanced")
    _initial_install_workers = _col_cfg.get("max_extract_workers", 4)
    _INSTALL_POOL_SIZE = _MAX_EXTRACT_WORKERS_CEILING
    ctl.extract_workers.set_default(_initial_install_workers)
    # Archive-clear settings, read ONCE - _maybe_delete_archive used to re-parse
    # the settings INI per mod while holding _install_lock, serialising the
    # install consumers on file I/O for nothing (settings don't change mid-run).
    _col_force_clear_cfg = bool(_col_cfg.get("clear_archive_after_install", False))
    _clear_after_install_cfg = load_clear_archive_after_install()
    _keep_fomod_archives_cfg = load_keep_fomod_archives()

    def _scan_dirs(include_all: bool = False) -> "list[Path]":
        """Folders checked for an already-downloaded archive: game cache dirs,
        plus (when the premium check_download_locations setting allows it, or
        always in manual mode) the system Downloads dir + extra locations."""
        dirs: list[Path] = list(list_all_cache_dirs(getattr(game, "name", "") or ""))
        seen: set = {p.resolve() for p in dirs}
        if include_all or _col_cfg.get("check_download_locations", True):
            if not is_default_downloads_disabled():
                _sys_dl = _get_downloads_dir()
                if _sys_dl.resolve() not in seen and _sys_dl.is_dir():
                    dirs.append(_sys_dl)
                    seen.add(_sys_dl.resolve())
            for _xl in load_extra_download_locations():
                _xp = Path(_xl).expanduser().resolve()
                if _xp not in seen and Path(_xl).is_dir():
                    dirs.append(Path(_xl).expanduser())
                    seen.add(_xp)
        return dirs
    # Re-reading every sidecar for every mod makes large collections quadratic.
    _automatic_scan_dirs = (_scan_dirs(include_all=manual_mode)
                            if manual_archive_paths is None else [])
    _archive_index = ArchiveLookupIndex(_automatic_scan_dirs)
    _PIPELINE_QUEUE_SIZE = max(
        _DL_WORKERS + _INSTALL_POOL_SIZE + 8, 32, len(to_download))
    _DONE_SENTINEL = None
    import os as _os_col
    _COL_TIMING = bool(_os_col.environ.get("MM_COL_TIMING"))
    # Wall-clock run start. _maybe_delete_archive only ever deletes archives
    # whose mtime is at/after this - i.e. fetched DURING this run. An archive
    # that predates the run was detected on disk (another manager's download
    # folder, an earlier manual download, a previous run's cache) and must
    # survive 'Clear archive after install' - the manager didn't download it.
    import time as _wall_time
    _run_started_ts = _wall_time.time()

    _dl_results: dict[int, tuple] = {}
    _dl_lock = threading.Lock()
    _dl_done = 0
    _dl_total = len(to_download)

    _to_download_fids = {getattr(m, "file_id", None) for m in to_download}
    _total_bytes = sum(getattr(m, "size_bytes", 0) or 0 for m in ordered_mods)
    # The real collection size (installed/uncompressed = totalSize + assetsSizeBytes,
    # from get_collection_detail) is what the detail header shows and what the user
    # expects to see. The download bar tracks compressed archive bytes (_total_bytes),
    # which is much smaller, so surface the true size separately for the label.
    if collection_total_size > 0:
        cb.on_display_total(int(collection_total_size))
    _dl_bytes_done = sum(
        getattr(m, "size_bytes", 0) or 0 for m in ordered_mods
        if getattr(m, "file_id", None) not in _to_download_fids)
    _per_mod_prev: dict[int, int] = {}
    _dl_started: set[int] = set()

    import time as _time_mod
    _speed = RollingDownloadSpeed()
    # Progress-emit throttle: NexusDownloader calls progress_cb per read (~every
    # few KB). Emitting a Signal per chunk (×N concurrent downloads) floods the Qt
    # event loop and the X server's shared-memory backing store → the desktop can
    # freeze (xcb_shm_create_segment failures). Cap emissions to ~10/sec each, as
    # the Tk version did via a 200ms after()-timer poll.
    _EMIT_INTERVAL = 0.1
    _dl_last_emit: dict[int, float] = {}

    def _status_line(downloaded: int, done: int) -> str:
        """Overlay progress line; download_only has no install half."""
        if download_only:
            return f"Downloaded {downloaded}/{total}…"
        return f"Downloaded {downloaded}/{total}, installed {done}/{total}…"

    _col_cancel = ctl.cancel
    _col_pause = ctl.pause
    _col_stop = ctl.stop
    _dl_finished = threading.Event()

    resources = None
    _ready_budget = 0
    _ready_bytes = _ready_waiters = 0
    _ready_condition = threading.Condition()
    _network_active = set()
    _archive_use_count: dict[str, int] = {}
    _external_archive_paths: set[str] = set()

    _install_lock = threading.Lock()
    _install_counters = {"installed": 0, "skipped": 0, "done": 0, "downloaded": 0}
    _catalogued_during_run: set[str] = set()

    def _record_catalogued(name: str) -> None:
        _track_collection_mod(name)
        _catalogued_during_run.add(name.lower())
    # Seed with the already-installed mods, keyed by file_id ALONE - that is
    # what every reader here uses (_install_results[mod.file_id]). The two
    # source dicts are keyed by identity tuples, (domain, file_id) and
    # (domain, mod_id, file_id), so the file id has to be pulled out of each:
    # copying their keys verbatim put tuples in an int-keyed dict, which
    # matched nothing and raised "too many values to unpack" on the 3-tuple.
    _install_results: dict[int, str] = {
        fid: folder for (_domain, fid), folder in already_installed_by_fid.items()}
    _install_results.update(
        {fid: folder
         for (_domain, _mid, fid), folder in already_installed_by_ids.items()})
    _install_results.update(
        {source_fid: folder for (_slug_key, source_fid), folder
         in already_installed_by_collection.items()})
    _fomod_deferred: list = []
    _bain_deferred: list = []

    # Priority hand-off queue: when several downloaded archives are waiting, the
    # install consumers always take the SMALLEST first so one big archive can't
    # back up a pile of quick installs behind it. Items are
    # ``(unknown, size, seq, payload)`` so known small files come first and
    # unknown sizes come last. The sequence keeps payloads out of comparisons.
    _install_queue: _queue.PriorityQueue = _queue.PriorityQueue(
        maxsize=_PIPELINE_QUEUE_SIZE)
    _iq_seq = _itertools.count()
    _iq_seq_lock = threading.Lock()
    _install_claim_lock = threading.Lock()

    def _iq_next_seq() -> int:
        with _iq_seq_lock:
            return next(_iq_seq)

    def _install_priority(mod, result) -> tuple[int, int]:
        size = 0
        try:
            if result is not None and getattr(result, "file_path", None):
                size = Path(result.file_path).stat().st_size
        except OSError:
            size = 0
        if not size:
            size = getattr(mod, "size_bytes", 0) or 0
        return (1 if size <= 0 else 0, int(size))

    def _enqueue_install(mod, result, domain) -> None:
        nonlocal _ready_bytes, _ready_waiters
        priority = _install_priority(mod, result)
        cost = (max(1, priority[1]) if result is not None and result.success
                and str(result.file_path) not in _external_archive_paths else 0)
        blocked_at = _time_mod.monotonic() if scheduler_trace_enabled else 0.0
        with _ready_condition:
            waiting = False
            try:
                while (_ready_budget and cost and _ready_bytes
                       and _ready_bytes + cost > _ready_budget and not _col_stop.is_set()):
                    if not waiting:
                        waiting = True
                        _ready_waiters += 1
                        resources.queue_changed(_ready_bytes, _ready_waiters)
                    _ready_condition.wait(0.2)
            finally:
                if waiting:
                    _ready_waiters -= 1
            _ready_bytes += cost
            if resources is not None:
                resources.queue_changed(_ready_bytes, _ready_waiters)
            _install_queue.put((*priority, _iq_next_seq(), (
                mod, result, domain, cost,
                _time_mod.monotonic() if scheduler_trace_enabled else 0.0)))
            if scheduler_trace_enabled:
                scheduler_trace.wait("ready_budget", _time_mod.monotonic() - blocked_at)
                scheduler_trace.queue("install_ready", _install_queue.qsize(),
                                      queued_bytes=_ready_bytes,
                                      waiters=_ready_waiters,
                                      capacity=_PIPELINE_QUEUE_SIZE)

    def _enqueue_done() -> None:
        _install_queue.put((2, 0, _iq_next_seq(), _DONE_SENTINEL))

    def _agg_push():
        with _dl_lock:
            agg = _dl_bytes_done
            total = _total_bytes
        speed = _speed.rate()
        cb.on_agg_download(agg, total, speed / (1024 * 1024))

    def _aggregate_loop():
        while not _dl_finished.wait(_EMIT_INTERVAL):
            _agg_push()

    def _effective_mod_domain(mod) -> str:
        """Per-mod domain, then collection.json recovery, then collection."""
        return (normalise_game_domain(
                    getattr(mod, "domain_name", "") or "")
                or normalise_game_domain(
                    schema_file_id_to_domain.get(mod.file_id, ""))
                or game_domain)

    def _effective_mod_id(mod) -> int:
        """Recover a missing GraphQL mod id from collection.json."""
        return schema_file_id_to_mod_id.get(mod.file_id, 0) or mod.mod_id

    def _build_prebuilt_meta(mod, effective_domain):
        try:
            effective_mod_id = _effective_mod_id(mod)
            pmeta = build_meta_from_download(
                game_domain=effective_domain, mod_id=effective_mod_id,
                file_id=_resolved_file_id(mod), archive_name=mod.file_name or "",
                from_collection=_slug)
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
            pmeta.collection_install_type = schema_file_id_to_install_type.get(
                mod.file_id, "")
            # Manifest category name (details.category) - the only source, as
            # the GraphQL mod list omits categories. Applied when the mod
            # object itself carries none.
            _schema_cat = schema_file_id_to_category.get(mod.file_id, "")
            if _schema_cat and not pmeta.category_name:
                pmeta.category_name = _schema_cat
            if schema_file_id_to_install_type.get(mod.file_id, "").lower() == "dinput":
                pmeta.root_folder = True
            pmeta.collection_optional = bool(getattr(mod, "optional", False))
            pmeta.collection_phase = schema_file_id_to_phase.get(mod.file_id, 0)
            return pmeta
        except Exception:
            return None

    def _expected_size(mod) -> int:
        if _resolved_file_id(mod) != int(mod.file_id or 0):
            return int(getattr(mod, "size_bytes", 0) or 0)
        return int(schema_file_id_to_size.get(mod.file_id, 0)
                   or getattr(mod, "size_bytes", 0) or 0)

    def _expected_md5(mod) -> str:
        if _resolved_file_id(mod) != int(mod.file_id or 0):
            return ""
        return (schema_file_id_to_md5.get(mod.file_id, "")
                or (getattr(mod, "md5", "") or "").strip().lower())

    def _use_prefer_fallback(mod) -> bool:
        candidate = getattr(mod, "_policy_fallback", None)
        if (getattr(mod, "update_policy", "exact") != "prefer"
                or candidate is None
                or _resolved_file_id(mod) != int(mod.file_id or 0)):
            return False
        _activate_policy_candidate(mod, candidate)
        log(f"Collection policy: '{mod.mod_name}' prefer fallback resolved "
            f"{mod.file_id} → {candidate.file_id}")
        return True

    # ---- link prefetch (stage 1 of the pipeline) ----------------------
    def _cached_archive_for(mod, mod_domain):
        """Return a validated local archive without requesting download links."""
        _exp_size = _expected_size(mod)
        resolved_fid = _resolved_file_id(mod)
        for _ext_dir in _automatic_scan_dirs:
            effective_mod_id = _effective_mod_id(mod)
            _ext_found, _ext_complete = _find_cached_archive(
                _ext_dir, mod.file_name or mod.mod_name or "",
                _exp_size, effective_mod_id, resolved_fid,
                expected_md5=_expected_md5(mod), cache_index=_archive_index)
            if _ext_found and _ext_complete:
                log(f"Collection install: '{mod.mod_name}' found in {_ext_dir} - "
                    "using local copy, skipping download")
                with _install_lock:
                    _external_archive_paths.add(str(_ext_found))
                return DownloadResult(
                    success=True, file_path=_ext_found, file_name=_ext_found.name,
                    bytes_downloaded=_ext_found.stat().st_size, game_domain=mod_domain,
                    mod_id=effective_mod_id, file_id=resolved_fid)
        return None

    def _plan_cached_archives(mods):
        cached, missing = [], []
        for mod in mods:
            result = None
            if not _col_stop.is_set():
                try:
                    domain = _effective_mod_domain(mod)
                    result = _cached_archive_for(mod, domain)
                    if (result is None and getattr(mod, "_policy_exact_unavailable", False)
                            and _use_prefer_fallback(mod)):
                        result = _cached_archive_for(mod, domain)
                except Exception as exc:
                    log(f"Collection install: cache check failed for '{mod.mod_name}': {exc}")
            if result is None:
                missing.append(mod)
            else:
                cached.append((mod, result))
        cached.sort(key=lambda item: _install_priority(*item))
        return cached, order_by_size(missing, _expected_size,
                                     reverse=_download_order == "largest")

    def _fetch_link_one(mod):
        """Stage 1: hand back either a cached-archive DownloadResult (no download
        needed) or the mod's signed CDN links, fetched AHEAD of the download so
        the download worker starts transferring with zero link-fetch latency.
        Returns a ``(kind, payload)`` tuple: ("cached", DownloadResult) or
        ("links", links|None). Never raises - a link-fetch failure yields
        ("links", None) and download_file re-fetches (surfacing the error)."""
        mod_domain = _effective_mod_domain(mod)
        effective_mod_id = _effective_mod_id(mod)
        if _col_stop.is_set():
            return ("links", None)
        cached = _cached_archive_for(mod, mod_domain)
        if cached is not None:
            return ("cached", cached)
        if getattr(mod, "_policy_exact_unavailable", False) \
                and _use_prefer_fallback(mod):
            cached = _cached_archive_for(mod, mod_domain)
            if cached is not None:
                return ("cached", cached)
        try:
            links = api.get_download_links(
                game_domain=mod_domain, mod_id=effective_mod_id,
                file_id=_resolved_file_id(mod))
        except Exception as exc:
            if _use_prefer_fallback(mod):
                cached = _cached_archive_for(mod, mod_domain)
                if cached is not None:
                    return ("cached", cached)
                try:
                    links = api.get_download_links(
                        game_domain=mod_domain, mod_id=effective_mod_id,
                        file_id=_resolved_file_id(mod))
                    return ("links", links)
                except Exception as fallback_exc:
                    exc = fallback_exc
            log(f"Collection install: link prefetch failed for '{mod.mod_name}' "
                f"(mod_id={effective_mod_id}, file_id={_resolved_file_id(mod)}): {exc} - will "
                "retry the fetch inline")
            links = None
        return ("links", links)

    # ---- download producer (stage 2 of the pipeline) ------------------
    def _download_one(mod, prefetched=None):
        with (scheduler_trace.activity("download") if scheduler_trace_enabled
              else nullcontext()):
            with resources.scope() if resources is not None else nullcontext():
                return _download_one_scoped(mod, prefetched)

    def _download_one_scoped(mod, prefetched=None):
        nonlocal _dl_done
        mod_domain = _effective_mod_domain(mod)
        effective_mod_id = _effective_mod_id(mod)
        # Expected archive size for cache validation / partial-download detection.
        # The GraphQL mod list omits size_bytes for cross-domain entries (e.g. a
        # Skyrim SE mod referenced by an imported/Enderal collection), so fall
        # back to the manifest's source.fileSize like the manual path does. Without
        # this, expected_size_bytes=0 disables the 95%-truncation check and a
        # partially-downloaded archive gets extracted (and fails) instead of being
        # redownloaded.
        _exp_size = _expected_size(mod)
        if _col_stop.is_set():
            with _dl_lock:
                _dl_done += 1
            _enqueue_install(mod, None, mod_domain)
            return

        def _progress_cb(cur, tot, _fid=mod.file_id, _mod=mod, *, network=True):
            nonlocal _dl_bytes_done, _total_bytes
            with _dl_lock:
                prev = _per_mod_prev.get(_fid, 0)
                delta = cur - prev
                _per_mod_prev[_fid] = cur
                _dl_bytes_done += delta
                if network and delta > 0:
                    _speed.add(delta)
                is_first = _fid not in _dl_started and cur > 0
                if is_first:
                    _dl_started.add(_fid)
                # A mod's declared size is often unknown (0) or an estimate; the
                # real content-length (`tot`) or bytes seen so far may exceed it.
                # Grow the aggregate denominator so the download bar stays within
                # 0–100% instead of pegging early / overshooting.
                _declared = getattr(_mod, "size_bytes", 0) or 0
                _real = max(tot if tot and tot > 0 else 0, cur)
                if _real > _declared:
                    _total_bytes += _real - _declared
                    _mod.size_bytes = _real
            if is_first:
                cb.on_dl_mod_start(_fid, _mod.mod_name or _mod.file_name or "",
                                   getattr(_mod, "size_bytes", 0) or 0)
            # Throttle per-mod bar updates to ~10/sec per file (always emit the
            # final 100% so the bar never sticks short).
            _now = _time_mod.monotonic()
            _complete = tot > 0 and cur >= tot
            if is_first or _complete or _now - _dl_last_emit.get(_fid, 0.0) >= _EMIT_INTERVAL:
                _dl_last_emit[_fid] = _now
                cb.on_dl_mod_update(_fid, cur, tot)

        result = None
        download_started = _time_mod.monotonic()
        effective_domain = mod_domain

        # Stage 1 (_fetch_link_one) already handled the cached-archive scan and
        # link prefetch. A ("cached", result) payload means the archive is on
        # disk - skip the download entirely; ("links", links) feeds the signed
        # CDN links straight into download_file so it doesn't re-fetch. A bare
        # None (e.g. non-pipelined caller) falls back to download_file's own
        # cache check + link fetch.
        _pref_links = None
        if prefetched is not None:
            _kind, _payload = prefetched
            if _kind == "cached":
                result = _payload
            else:
                _pref_links = _payload

        try:
            if result is None:
                with _dl_lock:
                    _network_active.add(mod.file_id)
                result = downloader.download_file(
                    game_domain=mod_domain, mod_id=effective_mod_id,
                    file_id=_resolved_file_id(mod),
                    progress_cb=_progress_cb, cancel=_col_stop,
                    known_file_name=mod.file_name or "",
                    expected_size_bytes=_exp_size,
                    expected_md5=_expected_md5(mod),
                    prefetched_links=_pref_links,
                    cache_index=_archive_index,
                    dest_dir=get_download_cache_dir_for_game(getattr(game, "name", "") or ""))
        except Exception as exc:
            import traceback as _tb
            log(f"Collection install: download exception for '{mod.mod_name}' "
                f"(mod_id={effective_mod_id}, file_id={mod.file_id}): "
                f"{exc}\n{_tb.format_exc()}")

        finally:
            with _dl_lock:
                _network_active.discard(mod.file_id)
            if resources is not None:
                resources.emit("install.download.completed", row=mod.file_id,
                               seconds=round(_time_mod.monotonic() - download_started, 4),
                               success=bool(result and result.success))

        # From here on the counters and the install-queue handoff MUST fire
        # exactly once per mod no matter what the UI callbacks do - an escaped
        # exception would kill this download worker and wedge the whole
        # pipeline (fetchers block on the bounded ready queue, run_pipelined
        # never returns, Cancel can't unblock it).
        mod_size = getattr(mod, "size_bytes", 0) or 0
        try:
            if mod_size > 0 and _per_mod_prev.get(mod.file_id, 0) == 0:
                _progress_cb(mod_size, mod_size, network=False)
        except Exception as exc:
            log(f"Collection install: progress callback failed for "
                f"'{mod.mod_name}': {exc}")

        with _dl_lock:
            _dl_done += 1
            _dl_results[mod.file_id] = (result, effective_domain)
            done = _dl_done
        if result and result.success and result.file_path:
            _archive_index.add(result.file_path, _resolved_file_id(mod))
        with _install_lock:
            if result and result.success and result.file_path:
                _akey = str(result.file_path)
                _archive_use_count[_akey] = _archive_use_count.get(_akey, 0) + 1
            _inst_done = _install_counters["done"]
        try:
            _set_status(_status_line(_pre_done + done, _pre_done + _inst_done))
            cb.on_dl_mod_finish(mod.file_id)
            # No extract queue in download_only - nothing is ever extracted.
            if result and result.success and result.file_path and not download_only:
                cb.on_extract_queue(mod.file_id,
                                    mod.mod_name or mod.file_name or "")
        except Exception as exc:
            log(f"Collection install: finish callback failed for "
                f"'{mod.mod_name}': {exc}")
        # MM_COL_TIMING retains a diagnostic in case a malformed plan hands off
        # more entries than were counted when the queue was sized.
        if _COL_TIMING:
            _t_put = _time_mod.monotonic()
            _enqueue_install(mod, result, effective_domain)
            _blocked = _time_mod.monotonic() - _t_put
            if _blocked > 0.05:
                log(f"[timing] download worker blocked {_blocked:.2f}s on install "
                    f"queue for '{mod.mod_name}' (queue full - install is the "
                    f"bottleneck)")
        else:
            _enqueue_install(mod, result, effective_domain)

    # ---- install consumer --------------------------------------------
    def _install_one(mod, result, effective_domain):
        if _col_stop.is_set():
            with _install_lock:
                _install_counters["skipped"] += 1
                _install_counters["done"] += 1
            cb.on_extract_remove(mod.file_id)
            return
        if result is None or not result.success or not result.file_path:
            if result is None:
                _reason = "no result (exception during download)"
            elif not result.success:
                _reason = (result.error or "unknown error").strip() or "unknown error"
                if not result.file_path:
                    _reason += " (no file_path)"
            else:
                _reason = "success but no file_path"
            log(f"Collection install: download failed for '{mod.mod_name}' "
                f"(mod_id={mod.mod_id}, file_id={mod.file_id}): {_reason}")
            with _install_lock:
                _record_outcome(mod, "download_failed", _reason)
                _install_counters["skipped"] += 1
                _install_counters["done"] += 1
            cb.on_extract_remove(mod.file_id)
            return

        if download_only:
            # The cached archive IS the result. Returning here also skips
            # _maybe_delete_archive, so 'Clear archive after install' can never
            # delete what we just fetched.
            with _install_lock:
                _record_outcome(mod, "downloaded", Path(result.file_path).name)
                _install_counters["downloaded"] += 1
                _install_counters["done"] += 1
                done_so_far = _install_counters["done"]
            cb.on_extract_remove(mod.file_id)
            with _dl_lock:
                dl_done_now = _dl_done
            _set_status(_status_line(_pre_done + dl_done_now, _pre_done + done_so_far))
            _set_progress((_pre_done + done_so_far) / total if total else 1.0)
            return

        archive_path = str(result.file_path)
        auto_fomod = fomod_by_file_id.get(mod.file_id)
        auto_bain = bain_by_file_id.get(mod.file_id)
        replicate_hashes = replicate_by_file_id.get(mod.file_id)
        _pmeta = _build_prebuilt_meta(mod, effective_domain)
        _preferred = preferred_names[mod.file_id]

        # One listing supplies the memory estimate, optional FOMOD preflight and
        # extraction-placement decision. Small archives without a preflight keep
        # the conservative no-spawn fallback inside probe_archive.
        from Utils.downloads.resources import current_work
        work = current_work()
        with work.phase("archive_probe") if work is not None else nullcontext():
            _archive_probe = probe_archive(
                archive_path, inspect_members=(auto_fomod is None and replicate_hashes is None))
        _fomod_flag = {"value": False}

        def _capture_fomod(is_fomod=False):
            _fomod_flag["value"] = is_fomod

        cb.on_extract_add(mod.file_id, _preferred or (mod.mod_name or mod.file_name or ""))
        def _install_progress(done, total, _phase=None, _file_id=mod.file_id):
            if resources is not None and _phase == "Extracting":
                resources.progress(_file_id, int(done), int(total))
            cb.on_extract_update(_file_id, int(done), int(total))
        try:
            folder_name = install_collection_archive(
                archive_path, game, profile_dir, log_fn=log,
                progress_fn=_install_progress,
                fomod_auto_selections=auto_fomod, bain_auto_selections=auto_bain,
                replicate_hashes=replicate_hashes,
                fomod_expected_installed_files=fomod_expected_installed_files,
                fomod_expected_active_files=fomod_expected_active_files,
                prebuilt_meta=_pmeta, preferred_name=_preferred,
                skip_index_update=False, overwrite_existing=overwrite_existing,
                defer_interactive_fomod=(auto_fomod is None and replicate_hashes is None),
                defer_interactive_bain=(auto_bain is None and replicate_hashes is None),
                resolve_fomod=cb.resolve_fomod, resolve_bain=cb.resolve_bain,
                resolve_layout=cb.resolve_layout, resolve_choice=cb.resolve_choice,
                on_installed=_capture_fomod,
                on_catalogued=_record_catalogued,
                cancel=_col_stop,
                archive_probe=_archive_probe)
        finally:
            cb.on_extract_remove(mod.file_id)
        _installed_was_fomod = _fomod_flag["value"]

        if folder_name == FOMOD_DEFERRED:
            with _install_lock:
                _fomod_deferred.append((mod, result, effective_domain))
                _record_outcome(mod, "deferred", "fomod")
                _install_counters["done"] += 1
            return
        if folder_name == BAIN_DEFERRED:
            with _install_lock:
                _bain_deferred.append((mod, result, effective_domain))
                _record_outcome(mod, "deferred", "bain")
                _install_counters["done"] += 1
            return

        # Paused/cancelled mid-extraction: the temp files are already removed by
        # prepare_archive; KEEP the downloaded archive so resume can reuse it, and
        # skip the "produced NO staged files - dropped" warning (that's for a real
        # structural failure, not a user pause).
        if not folder_name and _col_stop.is_set():
            with _install_lock:
                _record_outcome(mod, "cancelled", "paused mid-extraction")
                _install_counters["skipped"] += 1
                _install_counters["done"] += 1
            return

        with _install_lock:
            if folder_name:
                _track_collection_mod(folder_name)
                _install_results[mod.file_id] = folder_name
                _record_outcome(mod, "installed", folder_name)
                _install_counters["installed"] += 1
            else:
                # install_collection_archive returned falsy - the mod extracted
                # but nothing was staged (structure not recognised / all files
                # filtered out). This is the silent-drop path behind "N mods
                # missing"; log it prominently for the end-of-install summary.
                log(f"Collection install: '{mod.mod_name}' produced NO staged "
                    f"files (mod_id={mod.mod_id}, file_id={mod.file_id}, "
                    f"archive={Path(archive_path).name}) - dropped.")
                _record_outcome(mod, "stage_empty",
                                f"archive={Path(archive_path).name}")
                _install_counters["skipped"] += 1
            _install_counters["done"] += 1
            done_so_far = _install_counters["done"]
            _maybe_delete_archive(archive_path, _installed_was_fomod)

        with _dl_lock:
            dl_done_now = _dl_done
        _set_status(_status_line(_pre_done + dl_done_now, _pre_done + done_so_far))
        _set_progress((_pre_done + done_so_far) / total if total else 1.0)
        if mod.file_id and folder_name:
            cb.on_row_installed(mod.file_id)
        return bool(folder_name)

    def _maybe_delete_archive(archive_path: str, was_fomod: bool) -> None:
        """Decrement archive use-count; delete at zero honoring settings, but
        never an archive that predates the run. Caller must hold _install_lock."""
        if archive_path not in _archive_use_count:
            return
        _archive_use_count[archive_path] -= 1
        _keep_for_fomod = (not _col_force_clear_cfg and was_fomod
                           and _keep_fomod_archives_cfg)
        _should_clear = _col_force_clear_cfg or (
            _clear_after_install_cfg and not _keep_for_fomod)
        if not (_archive_use_count[archive_path] == 0 and _should_clear
                and archive_path not in _external_archive_paths):
            return
        try:
            _pre_existing = Path(archive_path).stat().st_mtime < _run_started_ts
        except OSError:
            _pre_existing = True  # can't prove we downloaded it - keep it
        if _pre_existing:
            log(f"Collection install: kept pre-existing archive "
                f"'{Path(archive_path).name}' (not downloaded by this run)")
            return
        try:
            archive = Path(archive_path)
            delete_archive_and_sidecar(archive)
            if not archive.exists():
                _archive_index.discard(archive)
        except Exception as _del_exc:
            log(f"Collection install: could not remove archive '{archive_path}': {_del_exc}")

    def _install_consumer():
        nonlocal _ready_bytes
        limit = resources or ctl.extract_workers
        while True:
            entry, admitted = take_admitted(
                _install_queue, limit, _col_stop, _install_claim_lock,
                size_key=lambda entry: None if entry[3] is _DONE_SENTINEL else entry[1],
                trace=scheduler_trace if scheduler_trace_enabled else None)
            _unknown, _size, _seq, payload = entry
            if payload is _DONE_SENTINEL:
                _install_queue.task_done()
                break
            mod, result, effective_domain, cost, queued_at = payload
            if scheduler_trace_enabled:
                scheduler_trace.wait("ready_to_install", _time_mod.monotonic() - queued_at)
            completed = False
            try:
                with (scheduler_trace.activity("install") if scheduler_trace_enabled
                      else nullcontext()):
                    with (resources.work(mod.file_id, _col_stop, name=mod.mod_name,
                          on_wait=lambda: cb.on_extract_wait(mod.file_id, "Waiting for extraction capacity"))
                          if resources is not None and admitted else nullcontext()):
                        completed = bool(_install_one(mod, result, effective_domain))
            except Exception as exc:
                import traceback as _tbx
                if not _col_stop.is_set():
                    log(f"Collection install: unexpected error installing "
                        f"'{mod.mod_name}' (mod_id={getattr(mod,'mod_id',0)}, "
                        f"file_id={getattr(mod,'file_id',0)}): {exc}\n{_tbx.format_exc()}")
                with _install_lock:
                    _record_outcome(mod, "cancelled" if _col_stop.is_set() else "error", str(exc))
                    _install_counters["skipped"] += 1
                    _install_counters["done"] += 1
            finally:
                if admitted:
                    if resources is not None:
                        resources.release(work_bytes=_size)
                    else:
                        limit.release()
                with _ready_condition:
                    _ready_bytes -= cost
                    if resources is not None:
                        if completed:
                            resources.completed(mod.file_id)
                        resources.queue_changed(_ready_bytes, _ready_waiters)
                    _ready_condition.notify_all()
                _install_queue.task_done()
                if scheduler_trace_enabled:
                    scheduler_trace.queue("install_ready", _install_queue.qsize(),
                                          queued_bytes=_ready_bytes,
                                          waiters=_ready_waiters,
                                          capacity=_PIPELINE_QUEUE_SIZE)

    def _write_preliminary_plugins_txt(label: str) -> None:
        try:
            import os as _os
            _plugin_exts = (".esm", ".esl", ".esp")
            _pre_plugins: list = []
            _seen_plugins: set = set()
            _pre_staging = game.get_effective_mod_staging_path()
            with _install_lock:
                _pre_results = dict(_install_results)
            for _fid, _fname in _pre_results.items():
                _mod_dir = _pre_staging / _fname
                if not _mod_dir.is_dir():
                    continue
                for _root, _dirs, _files in _os.walk(str(_mod_dir)):
                    for _fn in _files:
                        if _fn.lower().endswith(_plugin_exts):
                            _pname_low = _fn.lower()
                            if _pname_low not in _seen_plugins:
                                _seen_plugins.add(_pname_low)
                                _pre_plugins.append(PluginEntry(name=_fn, enabled=True))
            if _pre_plugins:
                _star_pre = getattr(game, "plugins_use_star_prefix", True)
                if update_context is not None or _is_append_run:
                    plugin_path = profile_dir / "plugins.txt"
                    existing = read_plugins(plugin_path, star_prefix=_star_pre)
                    order = read_loadorder(profile_dir / "loadorder.txt")
                    order_seen = {name.casefold() for name in order}
                    states = _profile_plugin_enabled_states(plugin_path, _star_pre)
                    seen = {entry.name.casefold() for entry in existing}
                    if not _star_pre:
                        existing += [PluginEntry(name, False) for name in order
                                     if name.casefold() not in seen]
                        seen = {entry.name.casefold() for entry in existing}
                    added = [entry for entry in _pre_plugins
                             if entry.name.casefold() not in seen
                             and entry.name.casefold() not in order_seen]
                    _pre_plugins = existing + added
                    loadorder_entries = [PluginEntry(name, states.get(name.casefold(), True))
                                         for name in order]
                    loadorder_entries += [entry for entry in _pre_plugins
                                          if entry.name.casefold() not in order_seen]
                else:
                    loadorder_entries = _pre_plugins
                write_plugins(profile_dir / "plugins.txt", _pre_plugins, star_prefix=_star_pre)
                write_loadorder(profile_dir / "loadorder.txt", loadorder_entries)
                log(f"Collection install: wrote preliminary plugins.txt "
                    f"({len(_pre_plugins)} plugin(s)) - {label}.")
        except Exception as _pre_exc:
            log(f"Collection install: preliminary plugins.txt skipped - {_pre_exc}")

    # ---- manual (non-premium) producer --------------------------------
    # Port of Tk _run_manual_install's sequential prompt+poll loop; the
    # install side is the shared consumer pipeline above.
    def _manual_url(mod) -> str:
        # Prefer collection.json's source.modId + domainName for cross-domain
        # entries so "Open Download Page" lands on the mod's real Nexus page.
        _mid = _effective_mod_id(mod)
        return (f"https://www.nexusmods.com/{_effective_mod_domain(mod)}/mods/{_mid}"
                f"?tab=files&file_id={_resolved_file_id(mod)}")

    # file_id → (real archive filename, size_bytes) from the Nexus files API.
    # The manifest's file_name/logicalFilename is display-quality only (a
    # share-code export writes the staging FOLDER name there), so it neither
    # shows the user the archive they're about to download nor reliably
    # matches it on disk. Best-effort: ("", 0) when offline/unresolvable.
    _manual_real_file: dict[int, tuple[str, int]] = {}

    def _resolve_manual_file(mod) -> "tuple[str, int]":
        cached = _manual_real_file.get(mod.file_id)
        if cached is not None:
            return cached
        real_name, real_size = "", 0
        _mid = _effective_mod_id(mod)
        try:
            if api is not None and _mid and _resolved_file_id(mod):
                files = api.get_mod_files(_effective_mod_domain(mod), _mid)
                for f in files.files:
                    if f.file_id == _resolved_file_id(mod):
                        fn = (f.file_name or "").strip()
                        if fn and "/" not in fn:
                            real_name = fn
                        real_size = int(f.size_in_bytes
                                        or (f.size_kb or 0) * 1024 or 0)
                        break
        except Exception as exc:
            log(f"Manual install: file lookup failed for mod {_mid} "
                f"file {_resolved_file_id(mod)} - {exc}")
        _manual_real_file[mod.file_id] = (real_name, real_size)
        return real_name, real_size

    def _wait_for_manual_file(mod, request_id: int, prompt: dict) -> "Path | None":
        """Poll download folders until the mod's archive appears, or the user
        picks a file / skips / pauses / cancels."""
        if manual_archive_paths is not None:
            from Nexus.nexus_download import _md5_matches, _zip_is_intact

            archive = Path(manual_archive_paths[mod.file_id])
            if archive.is_symlink() or not archive.is_file():
                raise ValueError(
                    f"Manual archive for file {mod.file_id} is unavailable")
            expected_size = _expected_size(mod)
            actual_size = archive.stat().st_size
            if (expected_size > 0
                    and abs(actual_size - expected_size) > expected_size * 0.01):
                raise ValueError(
                    f"Manual archive for file {mod.file_id} has the wrong size")
            if not _md5_matches(archive, _expected_md5(mod)):
                raise ValueError(
                    f"Manual archive for file {mod.file_id} has the wrong MD5")
            if not _zip_is_intact(archive):
                raise ValueError(
                    f"Manual archive for file {mod.file_id} is incomplete")
            return archive
        scan_dirs = _scan_dirs(include_all=True)
        _eff_mod_id = _effective_mod_id(mod)
        _real_name, _real_size = _resolve_manual_file(mod)
        _exp_size = _expected_size(mod) or _real_size
        _exp_md5 = _expected_md5(mod)
        # Match on the real upload's display stem when known - the manifest
        # name may be a mod-page or staging-folder label that shares no stem
        # with the archive the browser actually saves.
        _match_name = (_clean_nexus_stem(
                           Path(_real_name).stem,
                           str(_eff_mod_id) if _eff_mod_id else "")
                       if _real_name else (mod.file_name or mod.mod_name or ""))
        prompted = False
        while not _col_stop.is_set():
            try:
                item = ctl.manual_queue.get_nowait()
                if isinstance(item, tuple) and len(item) == 2:
                    response_id, item = item
                    if response_id != request_id:
                        continue
                if item is None:
                    return None  # skip
                p = Path(item)
                try:
                    valid_size = (not p.is_symlink() and p.is_file()
                                  and (not _exp_size
                                       or abs(p.stat().st_size - _exp_size)
                                       <= _exp_size * 0.01))
                except OSError:
                    valid_size = False
                if valid_size:
                    from Nexus.nexus_download import _md5_matches, _zip_is_intact
                    if _md5_matches(p, _exp_md5) and _zip_is_intact(p):
                        return p
                log(f"Manual install: rejected archive for file {mod.file_id}")
                cb.on_manual_rejected(request_id)
            except _queue.Empty:
                pass
            for folder in scan_dirs:
                if not folder.is_dir():
                    continue
                found, is_complete = _find_cached_archive(
                    folder, _match_name,
                    _exp_size, _eff_mod_id, _resolved_file_id(mod),
                    expected_md5=_exp_md5)
                if found and is_complete:
                    return found
            if not prompted:
                cb.on_manual_mod(prompt)
                prompted = True
            _col_stop.wait(2.0)
        return None  # paused / cancelled

    def _manual_produce(mods_seq: list) -> None:
        nonlocal _dl_done
        for pending_mod in mods_seq:
            if (manual_archive_paths is None
                    and getattr(pending_mod, "_policy_exact_unavailable", False)):
                _use_prefer_fallback(pending_mod)
        cached_results = {}
        if manual_archive_paths is None:
            _set_status("Checking downloaded archives…")
            cached, _missing = _plan_cached_archives(mods_seq)
            cached_results = {mod.file_id: result for mod, result in cached}
            ordered = []
            for _phase, phase_mods in _itertools.groupby(
                    mods_seq, key=lambda m: schema_file_id_to_phase.get(m.file_id, 0)):
                ordered.extend(sorted(phase_mods, key=lambda m:
                    (0, *_install_priority(m, cached_results[m.file_id]))
                    if m.file_id in cached_results else (1, 0, 0)))
            mods_seq = ordered
        _current_phase: "int | None" = None
        for i, mod in enumerate(mods_seq):
            mod_domain = _effective_mod_domain(mod)
            if _col_stop.is_set():
                with _dl_lock:
                    _dl_done += 1
                _enqueue_install(mod, None, mod_domain)
                continue

            _this_phase = schema_file_id_to_phase.get(mod.file_id, 0)
            if (_current_phase is not None and _this_phase != _current_phase
                    and not download_only):
                # All earlier-phase installs must land before a later-phase
                # FOMOD reads plugins.txt (Tk _write_phase_plugins_txt parity).
                _install_queue.join()
                _write_preliminary_plugins_txt(
                    f"phase {_current_phase} → {_this_phase}")
            _current_phase = _this_phase

            if mod.file_id in cached_results:
                _download_one(mod, ("cached", cached_results[mod.file_id]))
                continue

            if manual_archive_paths is not None:
                _supplied = manual_archive_paths[mod.file_id]
                _real_name, _real_size = _supplied.name, _supplied.stat().st_size
            else:
                _real_name, _real_size = _resolve_manual_file(mod)
            prompt = {
                "request_id": i + 1,
                "file_id": mod.file_id,
                "idx": _pre_done + i + 1,
                "total": total,
                "n_manual": len(mods_seq),
                "installed_base": installed,
                "name": mod.mod_name or f"Mod {mod.mod_id}",
                "size": (_expected_size(mod) or _real_size),
                "md5": _expected_md5(mod),
                "file_name": _real_name or mod.file_name or "",
                "optional": bool(getattr(mod, "optional", False)),
                "url": _manual_url(mod),
                "upcoming": [(m.mod_name or f"Mod {m.mod_id}", _manual_url(m))
                             for m in mods_seq[i + 1:i + 5]],
            }

            archive = _wait_for_manual_file(mod, i + 1, prompt)
            cb.on_manual_resolved(i + 1)
            if _col_stop.is_set():
                with _dl_lock:
                    _dl_done += 1
                _enqueue_install(mod, None, mod_domain)
                continue
            if archive is None:
                log(f"Manual install: skipped '{mod.mod_name}'")
                with _install_lock:
                    _record_outcome(mod, "skipped_manual")
                    _install_counters["skipped"] += 1
                    _install_counters["done"] += 1
                    if getattr(mod, "optional", False) and skipped_fids is not None:
                        skipped_fids.add(int(mod.file_id))
                        if ownership is not None:
                            ownership.record["skipped_fids"] = sorted(skipped_fids)
                            from Utils.collections.installed import save_record
                            save_record(ownership.record)
                with _dl_lock:
                    _dl_done += 1
                continue

            result = DownloadResult(
                success=True, file_path=archive, file_name=archive.name,
                bytes_downloaded=archive.stat().st_size,
                game_domain=mod_domain, mod_id=_effective_mod_id(mod),
                file_id=_resolved_file_id(mod))
            with _dl_lock:
                _dl_done += 1
            with _install_lock:
                _akey = str(archive)
                _external_archive_paths.add(_akey)
                _archive_use_count[_akey] = _archive_use_count.get(_akey, 0) + 1
                if manual_archive_paths is not None:
                    _external_archive_paths.add(_akey)
            if not download_only:
                cb.on_extract_queue(mod.file_id, mod.mod_name or mod.file_name or "")
            _enqueue_install(mod, result, mod_domain)

    # ---- launch pipeline ---------------------------------------------
    if to_download:
        scheduler_trace = InstallerTrace("collection")
        scheduler_trace.configure(download_workers=_DL_WORKERS,
                                  install_workers=_INSTALL_POOL_SIZE)
        scheduler_trace_enabled = scheduler_trace.enabled
        if manual_mode:
            _set_status(
                f"Installing supplied archives - {_dl_total} mod(s)…"
                if manual_archive_paths is not None else
                f"Waiting for manual downloads - {_dl_total} mod(s)…")
        else:
            cb.on_mod_plan([
                (int(mod.file_id), _expected_size(mod)) for mod in to_download])
            _set_status(f"Downloading {_dl_total} mod(s)…" if download_only
                        else f"Downloading & installing {_dl_total} mod(s)…")
        _set_progress(_pre_done / total if total else 0.0)
        if not manual_mode:
            _to_download_sorted = order_by_size(
                to_download, _expected_size, reverse=_download_order == "largest")
            if _total_bytes > 0:
                cb.on_agg_download(_dl_bytes_done, _total_bytes, 0.0)

        if not download_only:
            import shutil
            downloads = get_download_cache_dir_for_game(getattr(game, "name", "") or "")
            def network_snapshot():
                with _dl_lock:
                    return _speed.total_bytes, bool(_network_active)
            def resource_event(event, **fields):
                log("[collection resources] " + json.dumps({"event": event, **fields}, sort_keys=True))
            resources = InstallResources(
                ctl.extract_workers, downloads, staging_path, network_snapshot,
                sum(_expected_size(mod) for mod in to_download),
                {mod.file_id: max(1, _expected_size(mod)) for mod in to_download},
                on_event=resource_event, on_state=cb.on_extract_state,
                on_system_stats=cb.on_system_stats, trace=scheduler_trace)
            _ready_budget = min(4 * 1024 ** 3, max(256 * 1024 ** 2,
                                shutil.disk_usage(downloads).free // 16))
            resources.emit("install.pipeline.configured", ready_budget_bytes=_ready_budget,
                           download_workers=_DL_WORKERS, extraction_workers=ctl.extract_workers.limit,
                           download_order=_download_order,
                           cpu_threads_per_extractor=resources.cpu_threads,
                           cpu_threads_policy="adaptive-shared-budget")
        cached_archives = []
        if not manual_mode:
            _set_status("Checking downloaded archives…")
            _cache_started = _time_mod.monotonic()
            with (scheduler_trace.activity("cache_scan") if scheduler_trace_enabled
                  else nullcontext()):
                cached_archives, _to_download_sorted = _plan_cached_archives(to_download)
            if resources is not None:
                resources.emit(
                    "install.cache_scan.completed", cached=len(cached_archives),
                    missing=len(_to_download_sorted),
                    seconds=round(_time_mod.monotonic() - _cache_started, 4),
                    cached_bytes=sum(result.bytes_downloaded for _, result in cached_archives),
                    extraction_order="smallest-cached-first")
        with resources if resources is not None else nullcontext():
            for mod, result in cached_archives:
                _download_one(mod, ("cached", result))
            _consumer_threads: list[threading.Thread] = []
            for _ci in range(_INSTALL_POOL_SIZE):
                t = threading.Thread(target=_install_consumer, daemon=True,
                                     name=f"col-install-{_ci}")
                t.start()
                _consumer_threads.append(t)
            _pipeline_failed = False
            try:
                if manual_mode:
                    for pending_mod in to_download:
                        if getattr(pending_mod, "_policy_exact_unavailable", False):
                            _use_prefer_fallback(pending_mod)
                    if _download_order == "balanced":
                        manual_downloads = sorted(to_download,
                            key=lambda m: (schema_file_id_to_phase.get(m.file_id, 0),
                                           schema_file_id_to_arrayidx.get(m.file_id, len(schema_mods))))
                    else:
                        manual_downloads = order_by_size(
                            to_download, _expected_size, reverse=_download_order == "largest")
                        if not download_only:
                            manual_downloads.sort(
                                key=lambda m: schema_file_id_to_phase.get(m.file_id, 0))
                    _manual_produce(manual_downloads)
                else:
                    _aggregate_thread = threading.Thread(
                        target=_aggregate_loop, name="col-speed", daemon=True)
                    _aggregate_thread.start()
                    try:
                        run_pipelined(_to_download_sorted, _fetch_link_one, _download_one,
                                      _DL_WORKERS, link_workers=max(4, _DL_WORKERS),
                                      large_workers=2 if _download_order == "balanced" else 0,
                                      strict_order=_download_order != "balanced",
                                      size_key=_expected_size, stop=_col_stop,
                                      worker_done=downloader.close_worker_session,
                                      trace=(scheduler_trace if scheduler_trace_enabled
                                             else None))
                    finally:
                        _dl_finished.set()
                        _aggregate_thread.join()
            except BaseException:
                _pipeline_failed = True
                raise
            finally:
                _dl_finished.set()
                if resources is not None:
                    resources.downloads_complete()
                for _ in range(_INSTALL_POOL_SIZE):
                    _enqueue_done()
                for t in _consumer_threads:
                    t.join()
                scheduler_trace.finish(
                    "failed" if _pipeline_failed else
                    "stopped" if _col_stop.is_set() else "complete")
        if not manual_mode:
            cb.on_agg_download(_total_bytes, _total_bytes, 0.0)

        # download_only extracts nothing, so nothing can be deferred.
        if not download_only:
            _process_deferred(
                _bain_deferred, _fomod_deferred, game, profile_dir, api,
                schema_mods, schema_file_id_to_phase, schema_file_id_to_pos,
                schema_file_id_to_mod_id, schema_file_id_to_install_type,
                schema_file_id_to_category,
                preferred_names,
                fomod_by_file_id, bain_by_file_id, replicate_by_file_id, _install_results,
                fomod_expected_installed_files, fomod_expected_active_files,
                _install_counters, _record_catalogued, _install_lock,
                _archive_use_count,
                _external_archive_paths, _col_stop, _slug, overwrite_existing,
                _write_preliminary_plugins_txt, _maybe_delete_archive, cb, log, _set_status,
                track_mod=_track_collection_mod)

    if download_only:
        # Everything below (mod index, bundled assets, modlist/plugins/filemap,
        # reconciliation, separators, the staged-files verification) writes to a
        # profile this run never created.
        _downloaded = _install_counters["downloaded"]
        skipped += _install_counters["skipped"]     # failed/stopped downloads
        log(f"Collection download: {_downloaded} archive(s) downloaded, "
            f"{skipped} skipped, {total} total - nothing installed "
            f"(Download only).")
        if _col_cancel.is_set():
            cb.on_cancelled(None)
            return
        # Pause can't be resumed here (a resume point needs a profile), so report
        # it as stopped-early rather than letting it read as a complete run.
        _set_status(f"Stopped - downloaded {_downloaded}/{total}."
                    if _col_pause.is_set()
                    else f"Downloaded {_downloaded}/{total} - nothing installed.")
        cb.on_done(_downloaded, skipped, total, "")
        return

    installed += _install_counters["installed"]
    skipped += _install_counters["skipped"]

    # build install_order from parallel results
    for mod in to_download:
        sort_key = _sort_key(mod)
        folder = (_install_results.get(mod.file_id)
                  or schema_pos_to_name.get(sort_key) or mod.mod_name)
        if mod.file_id in _install_results:
            install_order.append((sort_key, folder))

    # Step 2c: bundled assets from the collection archive. Collections carrying
    # bundled mods also need this same tree again in Step 3b; keep one native
    # extraction alive across both phases instead of expanding the .7z twice.
    _bundled_folders: list[str] = []
    _shared_collection_archive_root = None
    _has_bundled_schema_mods = any(
        ((entry.get("source") or {}).get("type") or "").lower() == "bundle"
        for entry in schema_mods)
    if (with_bundled and _has_bundled_schema_mods
            and not _col_stop.is_set() and not local_bundle_zip):
        try:
            _set_status("Extracting collection archive for bundled content…")
            _shared_collection_archive_root = _ensure_collection_archive_extracted(
                game, api, collection_slug, revision_number,
                download_link_path or "", log)
        except Exception as exc:
            log(f"Collection install: collection archive extraction failed: {exc}")
    if with_bundled:
        try:
            _n_bundled, _n_bundle_skipped, _b_names = _install_bundled_assets(
                game, api, profile_dir, staging_path, collection_schema,
                schema_mods, download_link_path, revision_number,
                collection_slug, staging_lower_map, install_order, log, _set_status,
                archive_root=_shared_collection_archive_root, track_mod=_track_collection_mod,
                update_context=update_context,
                install_id=ownership.install_id if ownership is not None else "")
            installed += _n_bundled
            skipped += _n_bundle_skipped
            _bundled_folders.extend(_b_names)
            if _n_bundle_skipped:
                record_failure("bundled_mods", f"{_n_bundle_skipped} bundled mods could not be installed")
        except Exception as exc:
            record_failure("bundled_mods", f"Bundled mods: {exc}")
            log(f"Collection install: error processing bundled assets: {exc}")

    # Existing-profile reconciliation runs after bundled content is staged.
    if overwrite_existing is None and update_context is None and not _col_pause.is_set():
        _write_new_profile_modlist(profile_dir, modlist_path, install_order, log)
    elif _is_append_run and update_context is None and not _col_pause.is_set():
        install_order.sort(key=lambda x: x[0])
        _append_reconcile_modlist(modlist_path, install_order, _append_pre_existing, log)

    # Step 3b: bundled folders + binary patches + INI tweaks (before LOOT).
    _amethyst_state = None
    if with_bundled and not _col_pause.is_set() and overwrite_existing is None:
        failed_before_setup = len(report.failed_stages)
        try:
            safe_patch_folders = None
            if update_context is not None and ownership is not None:
                from Utils.collections.installed import plan_collection_removal
                safe_patch_folders = set(plan_collection_removal(
                    game, profile_dir, ownership.record,
                    candidates=list(_install_results.values())).delete)
            _step3b_bundled, _amethyst_state = _run_step3b(
                game, api, profile_dir, staging_path,
                collection_schema, download_link_path,
                collection_slug, revision_number,
                _install_results, log,
                local_bundle_zip=local_bundle_zip,
                archive_root=_shared_collection_archive_root,
                error_sink=report.failed_stages, track_mod=_track_collection_mod,
                install_bundled=update_context is None,
                allowed_patch_folders=safe_patch_folders)
            _bundled_folders.extend(_step3b_bundled or [])
        except Exception as exc:
            report.failed_stages.append(f"Collection setup: {exc}")
            log(f"Collection install: Step 3b failed: {exc}")
        if len(report.failed_stages) > failed_before_setup:
            failure_stages.append("collection_setup")
    if _shared_collection_archive_root is not None:
        try:
            import shutil as _shared_archive_shutil
            _shared_archive_shutil.rmtree(
                _shared_collection_archive_root, ignore_errors=True)
        finally:
            _shared_collection_archive_root = None
    if _amethyst_state and not _col_pause.is_set() and update_context is None:
        try:
            _persist_amethyst_stash(profile_dir, _amethyst_state, log)
        except Exception as exc:
            record_failure("profile_snapshot", f"Amethyst snapshot: {exc}")
            log(f"Collection install: could not save Amethyst snapshot: {exc}")

    if update_context is not None and not _col_pause.is_set():
        try:
            if ownership is not None and not _is_append_run:
                from Utils.collections.installed import list_appended_collections
                disabled_ids = {
                    mod_id for record in list_appended_collections(profile_dir)
                    for mod_id in (record.get("disabled_members") or {})}
                disabled_rows = {entry.name.casefold() for entry in read_modlist(modlist_path)
                                 if not entry.is_separator and not entry.enabled}
                prior_failures = (ownership.record.get("report") or {}).get("failed_stages") or ()
                previous_manifest = {}
                if any(str(stage).startswith(
                        "Collection patches skipped for protected existing mods:")
                        for stage in prior_failures):
                    previous_manifest = (ownership.record.get("previous") or {}).get("manifest") or {}
                update_context["enable_folders"] = _adopted_disabled_folders(
                    staging_path, install_order, disabled_rows, disabled_ids,
                    previous_manifest, ownership.install_id, _slug)
            install_order.sort(key=lambda item: item[0])
            update_context["new_state_by_folder"] = {
                folder.casefold(): state
                for fid, state in update_context.get("replacement_states", {}).items()
                if (folder := _install_results.get(fid))}
            _reconcile_update_modlist(
                modlist_path, install_order, update_context, log,
                staging_path=staging_path)
        except Exception as exc:
            record_failure("modlist_update", f"Modlist update: {exc}")
            log(f"Collection install: reconcile existing modlist failed: {exc}")

    # Manager-owned installs update just the affected raw manifests. Candidate
    # derivation still runs whole-mod so sibling routing and archive identities
    # remain correct, but unrelated staging folders are never scanned.
    def _rescan_staged_subset(mod_names, what):
        _uniq = list(dict.fromkeys(mod_names))
        if not _uniq:
            return
        from Utils.filegraph.service import FileGraphService
        library = FileGraphService.open_library(game, profile_dir, log_fn=log)
        library.refresh(profile_dir, mod_names=_uniq)
        log(f"Collection install: catalogued {len(_uniq)} {what}: "
            f"{', '.join(_uniq[:5])}" + (" …" if len(_uniq) > 5 else ""))

    _catalog_folders = [
        folder for _order, folder in install_order
        if folder.lower() not in _catalogued_during_run
    ]
    _catalog_folders.extend(_bundled_folders)
    if _catalog_folders and not _col_pause.is_set():
        try:
            _rescan_staged_subset(
                _catalog_folders, "installed/bundled mod folder(s)")
        except Exception as exc:
            record_failure("filegraph_catalog", f"Filegraph catalog: {exc}")
            log(f"Collection install: could not update the Filegraph catalog ({exc}) "
                "- run Refresh if bundled content does not deploy")

    # Reconcile before LOOT so it reads each plugin from the exact winning
    # provider of this completed modlist generation.
    if (not _col_pause.is_set() and overwrite_existing is None
            and getattr(game, "loot_sort_enabled", False) and _loot_available()):
        try:
            from Utils.filegraph.service import FileGraphService
            _library = FileGraphService.open_library(game, profile_dir, log_fn=log)
            _library.ensure_ready(profile_dir)
            _library.open_profile(profile_dir).reconcile(
                operation_hint={"kind": "collection_install"})
        except Exception as exc:
            record_failure("filegraph_reconcile", f"Filegraph reconciliation: {exc}")
            log(f"Collection install: Filegraph reconcile before LOOT failed: {exc}")

    # Step 4: write plugins.txt / loadorder.txt from collection.json (or the
    # archive's exact exported order, which also skips the LOOT sort).
    if not _col_pause.is_set():
        _collection_mod_folders = {
            folder for _order, folder in install_order
        }
        _collection_mod_folders.update(_bundled_folders)
        failed_before_plugins = len(report.failed_stages)
        _write_collection_plugins(
            game, profile_dir, plugins_path, collection_schema,
            overwrite_existing, _is_append_run, log, _set_status,
            amethyst_state=_amethyst_state,
            collection_mod_folders=_collection_mod_folders, error_sink=report.failed_stages,
            preserve_existing=bool((update_context or {}).get("preserve_plugins")),
            baseline=(update_context or {}).get("plugin_baseline"))
        if len(report.failed_stages) > failed_before_plugins:
            failure_stages.append("plugin_setup")
        # Also covers manifests with no plugins array: a collection install
        # must not leave a freshly-created/cloned profile with a stale native
        # block simply because there was no authored plugin order to write.
        try:
            from Utils.games.registry import _ensure_profile_primary_plugin_order
            _ensure_profile_primary_plugin_order(game, profile_dir)
        except Exception as exc:
            record_failure("primary_plugin_order", f"Primary plugin order: {exc}")
            log(f"Collection install: primary-plugin order repair failed: {exc}")
        if update_context is not None and update_context.get("enable_folders"):
            try:
                from Utils.plugins.sync import sync_plugins_for_mods
                changes = [(entry.name, True) for entry in read_modlist(modlist_path)
                           if entry.name.casefold() in update_context["enable_folders"]]
                sync_plugins_for_mods(game, profile_dir, staging_path, changes, log_fn=log)
            except Exception as exc:
                record_failure("adopted_plugin_states", f"Adopted mod plugin states: {exc}")

    # Final reconciliation - new-profile path only. Existing profiles were
    # reconciled after bundled content, append runs by
    # _append_reconcile_modlist; re-sorting here would shove the user's
    # existing mods around (Tk parity: skipped for update + append).
    if (install_order and modlist_path.is_file() and not _col_pause.is_set()
            and overwrite_existing is None and update_context is None):
        try:
            _folder_to_key: dict[str, float] = {folder: key for key, folder in install_order}
            _existing = read_modlist(modlist_path)
            _known = [e for e in _existing if e.name in _folder_to_key]
            _unknown = [e for e in _existing if e.name not in _folder_to_key]
            for e in _known:
                e.enabled = True
            for e in _unknown:
                if not e.is_separator:
                    e.enabled = True
            _known.sort(key=lambda e: _folder_to_key[e.name])
            _reconciled = _known + _unknown
            write_modlist(modlist_path, _reconciled)
            log(f"Collection install: reconciled modlist.txt "
                f"({len(_known)} ordered, {len(_unknown)} trailing)")
        except Exception as exc:
            record_failure("modlist_order", f"Modlist order: {exc}")
            log(f"Collection install: reconcile modlist failed: {exc}")

    # Share-code extras - must run AFTER the reconcile passes above (the final
    # reconcile force-enables every entry and would shove freshly-inserted
    # separators, which have no install_order key, to the bottom).
    if modlist_path.is_file() and not _col_pause.is_set():
        try:
            _apply_schema_disabled_mods(
                modlist_path, collection_schema, schema_file_id_to_pos,
                install_order, log, preinstalled_order=preinstalled_order,
                preserve_names={e.name.casefold() for e in (
                    _append_pre_existing if _is_append_run else
                    (update_context or {}).get("snapshot") or ())}
                if _is_append_run or update_context is not None else None)
        except Exception as exc:
            record_failure("disabled_states", f"Disabled states: {exc}")
            log(f"Collection install: apply disabled states failed: {exc}")
        if update_context is None:
            try:
                _apply_manifest_separators(
                    profile_dir, modlist_path, collection_schema, log)
            except Exception as exc:
                record_failure("separators", f"Separators: {exc}")
                log(f"Collection install: apply separators failed: {exc}")

    # Amethyst profile fidelity: an archive exported by our Create Collection
    # carries the source profile's exact modlist + portable state in Amethyst/
    # (read out of the extracted archive in Step 3b). Applied LAST - it is the
    # authored order, so it overrides the reconcile/rule-derived one - and only
    # on fresh installs: update/append runs must keep the user's own
    # arrangement (same philosophy as _reconcile_update_modlist).
    if (_amethyst_state and modlist_path.is_file() and not _col_pause.is_set()
            and overwrite_existing is None and update_context is None
            and not _is_append_run):
        try:
            _am_stats = _apply_amethyst_profile_state(
                profile_dir, modlist_path, _amethyst_state, log,
                staging_root=staging_path)
            _strip_changed = (_am_stats or {}).get("strip_changed") or []
            if _strip_changed:
                # Strip prefixes are baked into modindex.bin at rebuild time -
                # mods whose prefixes just changed need their entries redone or
                # the next deploy uses the un-stripped paths.
                try:
                    _rescan_staged_subset(
                        _strip_changed, "mod(s) with imported strip prefixes")
                except Exception as exc:
                    record_failure("strip_prefix_catalog", f"Strip prefix catalog: {exc}")
                    log(f"Collection install: strip-prefix rescan failed "
                        f"({exc}) - run Refresh before deploying")
        except Exception as exc:
            record_failure("profile_state", f"Amethyst profile state: {exc}")
            log(f"Collection install: Amethyst profile state failed: {exc}")

    # Restore the original profile dir
    try:
        game.set_active_profile_dir(old_profile_dir)
        game.load_paths()
    except Exception:
        pass

    if not _col_cancel.is_set() and not _col_pause.is_set():
        if update_context is not None and ownership is not None:
            update_context["retire"] = _retirement_candidates(
                ownership.members.values(), install_order, _bundled_folders,
                preinstalled_order or (), update_context.get("retire", ()),
                ownership.record.get("pending_delete") or ())
        for mod in ordered_mods:
            fid = getattr(mod, "file_id", 0) or 0
            name = getattr(mod, "mod_name", "") or f"file {fid}"
            outcome = _mod_outcomes.get(fid, {})
            folder = _install_results.get(fid)
            if not folder and outcome.get("status") == "existing":
                folder = outcome.get("detail")
            if outcome.get("status") == "skipped_manual" and getattr(mod, "optional", False):
                report.intentional_skips.append(name)
                continue
            if not fid and (getattr(mod, "source_type", "") == "bundle"
                            or name.strip().lower() in _schema_bundle_names):
                continue
            if folder and (Path(staging_path) / folder).is_dir():
                if not getattr(mod, "optional", False):
                    report.required_folders.append(folder)
            elif not getattr(mod, "optional", False):
                report.missing_required.append(name)
                log(f"Collection install: required mod missing: {name} "
                    f"({outcome.get('status', 'unknown')}: {outcome.get('detail', '')})")
        report.required_folders.extend(_bundled_folders)
        if not local_bundle_zip:
            found, missing = required_bundle_folders(
                staging_path, collection_schema, collection_slug,
                exclude_names=(update_context or {}).get("retire", ()))
            report.required_folders.extend(found)
            report.missing_required.extend(missing)
        for _position, folder in preinstalled_order or []:
            if (Path(staging_path) / folder).is_dir():
                report.required_folders.append(folder)
            else:
                report.missing_required.append(folder)
        report.required_folders = list(dict.fromkeys(report.required_folders))
        if update_context is not None:
            retiring = {name.casefold() for name in update_context.get("retire", ())}
            if any(name.casefold() in retiring for name in report.required_folders):
                record_failure("verify_revision", "New revision still depends on an old mod queued for removal")
        listed = {entry.name for entry in read_modlist(modlist_path) if not entry.is_separator}
        if any(folder not in listed for folder in report.required_folders):
            record_failure("verify_modlist", "Required mods are missing from the profile modlist")
        report.verified = True
        if report.has_failures:
            _set_status("Required installation work failed - see the log.")
        if report.ready and update_context is not None and update_context.get("retire"):
            try:
                from Utils.collections.installed import remove_collection_members
                outcome = remove_collection_members(
                    game, profile_dir, ownership.record,
                    candidates=update_context["retire"], log_fn=log,
                    mutation_coordinated=mutation_coordinated)
                for mod_id in outcome.release.values():
                    ownership.members.pop(mod_id, None)
            except Exception as exc:
                record_failure("revision_cleanup", f"Old revision cleanup: {exc}")
                log(f"Collection update: old revision cleanup failed: {exc}")
        if report.ready and update_context is not None and not _is_append_run:
            try:
                from Utils.atomic_write import write_atomic_text
                write_atomic_text(profile_dir / "collection.json", json.dumps(collection_schema, indent=2))
            except Exception as exc:
                record_failure("collection_manifest", f"Collection manifest: {exc}")
        if report.ready and update_context is not None and _amethyst_state:
            try:
                _persist_amethyst_stash(profile_dir, _amethyst_state, log)
            except Exception as exc:
                record_failure("profile_snapshot", f"Amethyst snapshot: {exc}")
        if not _is_append_run:
            from Utils.profiles.state import merge_profile_settings
            merge_profile_settings(profile_dir, {"collection_install_report": report.to_dict()})
        cb.on_result(report)

    if ownership is not None:
        status = ("cancelled" if _col_cancel.is_set() else "paused" if _col_pause.is_set()
                  else "complete" if report.ready else "incomplete")
        ownership.finish(status, report=report.to_dict())

    if report.verified and report.has_failures and not _col_stop.is_set():
        from Utils.diagnostics.crash_reports import Failure, built_in_component, report_failure
        missing = bool(report.missing_required)
        report_failure(Failure.COLLECTION_INSTALL, component=built_in_component(game, "Games"),
                       reason="required_files_missing" if missing else "finalization_failed",
                       workflow="collection_install",
                       stage="verify_required_files" if missing else next(iter(failure_stages), ""))

    # Terminal handling
    if _col_cancel.is_set():
        cb.on_cancelled(profile_dir)
        return
    if _col_pause.is_set():
        try:
            from Utils.profiles.state import write_collection_install_paused
            if not _is_append_run:
                write_collection_install_paused(profile_dir, True)
        except Exception:
            pass
        cb.on_paused(installed, str(profile_dir.name))
        return

    cb.on_done(installed, skipped, total, str(profile_dir.name))


# ---------------------------------------------------------------------------
# Deferred BAIN/FOMOD (extracted from _run_install 3508-3735 for readability).
# ---------------------------------------------------------------------------
def _process_deferred(
        _bain_deferred, _fomod_deferred, game, profile_dir, api,
        schema_mods, schema_file_id_to_phase, schema_file_id_to_pos,
        schema_file_id_to_mod_id, schema_file_id_to_install_type,
        schema_file_id_to_category,
        preferred_names,
        fomod_by_file_id, bain_by_file_id, replicate_by_file_id, _install_results,
        fomod_expected_installed_files, fomod_expected_active_files,
        _install_counters, _record_catalogued, _install_lock,
        _archive_use_count,
        _external_archive_paths, _col_stop, _slug, overwrite_existing,
        _write_preliminary_plugins_txt, _maybe_delete_archive, cb, log, _set_status,
        track_mod=None):
    from Nexus.nexus_meta import build_meta_from_download

    def _mk_meta_and_name(mod, domain):
        try:
            _mid = schema_file_id_to_mod_id.get(mod.file_id, 0) or mod.mod_id
            pmeta = build_meta_from_download(
                game_domain=domain, mod_id=_mid, file_id=_resolved_file_id(mod),
                archive_name=mod.file_name or "", from_collection=_slug)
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
            pmeta.collection_install_type = schema_file_id_to_install_type.get(
                mod.file_id, "")
            _schema_cat = schema_file_id_to_category.get(mod.file_id, "")
            if _schema_cat and not pmeta.category_name:
                pmeta.category_name = _schema_cat
            if schema_file_id_to_install_type.get(mod.file_id, "").lower() == "dinput":
                pmeta.root_folder = True
            pmeta.collection_optional = bool(getattr(mod, "optional", False))
            pmeta.collection_phase = schema_file_id_to_phase.get(mod.file_id, 0)
        except Exception:
            pmeta = None
        return pmeta, preferred_names[mod.file_id]

    def _record(mod, folder):
        if folder and track_mod is not None:
            track_mod(folder)
        with _install_lock:
            if folder:
                _install_results[mod.file_id] = folder
                _install_counters["installed"] += 1
            else:
                log(f"Collection install: deferred mod '{mod.mod_name}' produced "
                    f"NO staged files (mod_id={getattr(mod,'mod_id',0)}, "
                    f"file_id={mod.file_id}) - dropped.")
                _install_counters["skipped"] += 1
        if folder and mod.file_id:
            cb.on_row_installed(mod.file_id)

    # Deferred BAIN first (before FOMODs).
    if _bain_deferred and not _col_stop.is_set():
        _bain_deferred.sort(key=lambda t: (
            schema_file_id_to_phase.get(t[0].file_id, 0),
            schema_file_id_to_pos.get(t[0].file_id, len(schema_mods))))
        log(f"Installing {len(_bain_deferred)} deferred BAIN mod(s)…")
        _set_status(f"Installing {len(_bain_deferred)} deferred BAIN mod(s)…")
        for _mod, _result, _domain in _bain_deferred:
            if _col_stop.is_set():
                break
            _archive = str(_result.file_path)
            _pmeta, _pref = _mk_meta_and_name(_mod, _domain)
            cb.on_extract_add(_mod.file_id, _pref or (_mod.mod_name or ""))
            try:
                _folder = install_collection_archive(
                    _archive, game, profile_dir, log_fn=log,
                    progress_fn=lambda d, t, p=None, _f=_mod.file_id:
                        cb.on_extract_update(_f, int(d), int(t)),
                    bain_auto_selections=bain_by_file_id.get(_mod.file_id),
                    replicate_hashes=replicate_by_file_id.get(_mod.file_id),
                    prebuilt_meta=_pmeta, preferred_name=_pref,
                    skip_index_update=False, overwrite_existing=overwrite_existing,
                    resolve_bain=cb.resolve_bain, resolve_layout=cb.resolve_layout, resolve_choice=cb.resolve_choice,
                    on_catalogued=_record_catalogued,
                    cancel=_col_stop)
            except Exception as _exc:
                log(f"Collection install: failed to install deferred BAIN "
                    f"'{_mod.mod_name}': {_exc}")
                _folder = None
            finally:
                cb.on_extract_remove(_mod.file_id)
            _record(_mod, _folder)
            with _install_lock:
                _maybe_delete_archive(_archive, True)

    # Deferred FOMODs - write prelim plugins.txt first, then per-phase.
    if _fomod_deferred and not _col_stop.is_set():
        _write_preliminary_plugins_txt("pre-FOMOD")
        _fomod_deferred.sort(key=lambda t: (
            schema_file_id_to_phase.get(t[0].file_id, 0),
            schema_file_id_to_pos.get(t[0].file_id, len(schema_mods))))
        _phase_counts: dict[int, int] = {}
        for _t in _fomod_deferred:
            _ph = schema_file_id_to_phase.get(_t[0].file_id, 0)
            _phase_counts[_ph] = _phase_counts.get(_ph, 0) + 1
        _phase_summary = ", ".join(
            f"phase {p}: {_phase_counts[p]}" for p in sorted(_phase_counts))
        log(f"Installing {len(_fomod_deferred)} deferred FOMOD mod(s) ({_phase_summary})…")
        _set_status(f"Installing {len(_fomod_deferred)} deferred FOMOD mod(s)…")
        _current_phase = None
        for _mod, _result, _domain in _fomod_deferred:
            if _col_stop.is_set():
                break
            _this_phase = schema_file_id_to_phase.get(_mod.file_id, 0)
            if _current_phase is not None and _this_phase != _current_phase:
                _write_preliminary_plugins_txt(f"phase {_current_phase} → {_this_phase}")
            _current_phase = _this_phase
            _archive = str(_result.file_path)
            _pmeta, _pref = _mk_meta_and_name(_mod, _domain)
            cb.on_extract_add(_mod.file_id, _pref or (_mod.mod_name or ""))
            try:
                _folder = install_collection_archive(
                    _archive, game, profile_dir, log_fn=log,
                    progress_fn=lambda d, t, p=None, _f=_mod.file_id:
                        cb.on_extract_update(_f, int(d), int(t)),
                    fomod_auto_selections=fomod_by_file_id.get(_mod.file_id),
                    replicate_hashes=replicate_by_file_id.get(_mod.file_id),
                    fomod_expected_installed_files=fomod_expected_installed_files,
                    fomod_expected_active_files=fomod_expected_active_files,
                    bain_auto_selections=bain_by_file_id.get(_mod.file_id),
                    prebuilt_meta=_pmeta, preferred_name=_pref,
                    skip_index_update=False, overwrite_existing=overwrite_existing,
                    resolve_fomod=cb.resolve_fomod, resolve_bain=cb.resolve_bain,
                    resolve_layout=cb.resolve_layout, resolve_choice=cb.resolve_choice,
                    on_catalogued=_record_catalogued,
                    cancel=_col_stop)
            except Exception as _exc:
                log(f"Collection install: failed to install deferred FOMOD "
                    f"'{_mod.mod_name}': {_exc}")
                _folder = None
            finally:
                cb.on_extract_remove(_mod.file_id)
            _record(_mod, _folder)
            with _install_lock:
                _maybe_delete_archive(_archive, True)


# ---------------------------------------------------------------------------
# modlist / plugins writers (new-profile path, extracted for readability).
# ---------------------------------------------------------------------------
def _write_new_profile_modlist(profile_dir, modlist_path, install_order, log):
    install_order.sort(key=lambda x: x[0])
    try:
        _pre_existing = read_modlist(modlist_path) if modlist_path.is_file() else []
    except Exception:
        _pre_existing = []
    _ord_names_lower = {folder.lower() for _, folder in install_order}
    _preserved = [e for e in _pre_existing
                  if not e.is_separator and e.name.lower() not in _ord_names_lower]
    modlist_entries = [ModEntry(name=folder, enabled=True, locked=False)
                       for _, folder in install_order]
    if not modlist_entries:
        return
    try:
        _candidates: dict[str, list] = {}
        _order: list = []
        for me in modlist_entries:
            _order.append(me)
            if "__" in me.name:
                bname = me.name.split("__", 1)[0]
                _candidates.setdefault(bname, []).append(me)
        _bundle_map = {k: v for k, v in _candidates.items() if len(v) >= 2}
        _bundle_members = {id(e) for vs in _bundle_map.values() for e in vs}
        _non_bundle = [e for e in _order if id(e) not in _bundle_members]
        final_entries: list = list(_non_bundle)
        for bname, variants in _bundle_map.items():
            final_entries.append(
                ModEntry(name=f"{bname}_separator", enabled=True, locked=True, is_separator=True))
            for v in variants:
                v.locked = False
                v.enabled = True
                final_entries.append(v)
        user_sep_name = "User_Installed_separator"
        if _preserved:
            final_entries.append(
                ModEntry(name=user_sep_name, enabled=True, locked=True, is_separator=True))
            final_entries.extend(_preserved)
        write_modlist(modlist_path, final_entries)
        if _bundle_map or _preserved:
            from Utils.profiles.state import read_separator_locks, write_separator_locks
            _locks = read_separator_locks(profile_dir)
            for bname in _bundle_map:
                _locks[f"{bname}_separator"] = True
            if _preserved:
                _locks[user_sep_name] = True
            write_separator_locks(profile_dir, _locks)
        log(f"Collection install: wrote modlist.txt with {len(final_entries)} entries")
    except Exception as exc:
        log(f"Collection install: failed to write modlist.txt: {exc}")


def _apply_schema_disabled_mods(modlist_path, collection_schema,
                                schema_file_id_to_pos, install_order, log,
                                preserve_names=None, preinstalled_order=None):
    """Mark mods the manifest carries as ``enabled: false`` disabled in
    modlist.txt (share-code exports include the source profile's disabled mods
    so the recipient gets the same modlist, not an everything-on one). The mod
    is resolved to its staged folder via its priority key in ``install_order``
    (covers renamed/suffixed folders), falling back to a name match."""
    schema_mods: list[dict] = collection_schema.get("mods", [])
    key_to_folder: dict[int, str] = {key: folder for key, folder in install_order}
    preinstalled_by_index = {
        int(index): folder for index, folder in (preinstalled_order or ())}
    targets: set[str] = set()
    for index, m in enumerate(schema_mods):
        if m.get("enabled") is not False:
            continue
        folder = ""
        if (m.get("source") or {}).get("type") in {"thunderstore", "hexium"}:
            folder = preinstalled_by_index.get(index, "")
        fid = (m.get("source") or {}).get("fileId")
        if fid is not None:
            try:
                folder = key_to_folder.get(
                    schema_file_id_to_pos.get(int(fid), -1), "")
            except (TypeError, ValueError):
                folder = ""
        if not folder:
            folder = preinstalled_by_index.get(index, m.get("name") or "")
        if folder:
            targets.add(folder.lower())
    if not targets:
        return
    entries = read_modlist(modlist_path)
    changed = 0
    protected = preserve_names or set()
    for e in entries:
        if (not e.is_separator and not e.locked and e.enabled
                and e.name.lower() in targets
                and e.name.casefold() not in protected):
            e.enabled = False
            changed += 1
    if changed:
        write_modlist(modlist_path, entries)
        log(f"Collection install: disabled {changed} mod(s) "
            f"(manifest enabled=false).")


def _apply_manifest_separators(profile_dir, modlist_path, collection_schema, log):
    """Re-insert the source modlist's separators from the manifest's
    ``modlistSeparators`` block (share-code exports; see
    ``Utils.profiles.export._separator_blocks``). Each separator lands above
    its first member mod present in modlist.txt; separators whose name already exists
    (append / update re-runs) or whose members all fell out are skipped.
    Colors / locks are written to the profile's separator state for the
    separators actually inserted."""
    seps: list[dict] = collection_schema.get("modlistSeparators") or []
    if not seps:
        return
    entries = read_modlist(modlist_path)
    existing = {e.name.lower() for e in entries}
    colors: dict[str, str] = {}
    locks: dict[str, bool] = {}
    added = 0
    for sep in seps:
        name = (sep.get("name") or "").strip()
        if not name:
            continue
        if not name.endswith("_separator"):
            name += "_separator"
        if name.lower() in existing:
            continue
        members = {str(m).lower() for m in (sep.get("mods") or [])}
        idx = next((i for i, e in enumerate(entries)
                    if not e.is_separator and e.name.lower() in members), None)
        if idx is None:
            continue
        entries.insert(idx, ModEntry(name=name, enabled=True, locked=True,
                                     is_separator=True))
        existing.add(name.lower())
        added += 1
        # State keys use the DISPLAY name - that is what the modlist UI
        # reads (modlist_model keys _sep_locks/_sep_colors by display_name).
        disp = name[:-len("_separator")]
        if sep.get("color"):
            colors[disp] = str(sep["color"])
        if sep.get("locked"):
            locks[disp] = True
    if not added:
        return
    write_modlist(modlist_path, entries)
    try:
        from Utils.profiles.state import (
            read_separator_colors, write_separator_colors,
            read_separator_locks, write_separator_locks)
        if colors:
            merged_c = read_separator_colors(profile_dir)
            merged_c.update(colors)
            write_separator_colors(profile_dir, merged_c)
        if locks:
            merged_l = read_separator_locks(profile_dir)
            merged_l.update(locks)
            write_separator_locks(profile_dir, merged_l)
    except Exception as exc:
        log(f"Collection install: separator colors/locks skipped: {exc}")
    log(f"Collection install: inserted {added} separator(s) from manifest.")


def _read_amethyst_export_data(archive_root, log) -> "dict | None":
    """Read the archive's ``Amethyst/`` profile-fidelity folder (written by
    Utils.collections.export._amethyst_state_jobs). Returns ``{modlist_text,
    profile_state, bundles, format}`` or None when absent (Vortex-authored
    collections). Files are additive across formats, so a newer format is
    still read - unknown content is simply ignored."""
    adir = archive_root / "Amethyst"
    modlist_file = adir / "modlist.txt"
    if not modlist_file.is_file():
        return None
    data: dict = {
        "modlist_text": modlist_file.read_text(encoding="utf-8",
                                               errors="surrogateescape"),
        "profile_state": {},
        "bundles": {},
        "format": 1,
    }
    try:
        exp = json.loads((adir / "export.json").read_text(encoding="utf-8"))
        data["format"] = int(exp.get("format") or 1)
        bundles = exp.get("bundles")
        if isinstance(bundles, dict):
            data["bundles"] = {str(k): str(v) for k, v in bundles.items()}
    except Exception:
        pass
    ps_file = adir / "profile_state.json"
    if ps_file.is_file():
        try:
            raw = json.loads(ps_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data["profile_state"] = raw
        except Exception as exc:
            log(f"Collection install: Amethyst profile_state unreadable: {exc}")
    # Kept as bytes: the game rewrites plugins.txt in cp1252, and read_plugins'
    # encoding fallback needs the raw file, not a lossy decode.
    for key, fname in (("plugins_bytes", "plugins.txt"),
                       ("loadorder_bytes", "loadorder.txt"),
                       ("userlist_bytes", "userlist.yaml")):
        f = adir / fname
        if f.is_file():
            try:
                data[key] = f.read_bytes()
            except OSError as exc:
                log(f"Collection install: Amethyst {fname} unreadable: {exc}")
    log(f"Collection install: archive carries Amethyst profile data "
        f"(format {data['format']})")
    return data


def _apply_amethyst_profile_state(profile_dir, modlist_path, data,
                                  log, staging_root=None) -> dict:
    """Apply an Amethyst-authored collection's exact modlist (order, separators,
    enabled state) and portable profile_state on top of the finished install.
    Caller gates to fresh installs (Reset Load Order reuses it on an existing
    profile - same semantics). Entries naming mods that never got installed
    (deselected optionals, disabled-at-export mods) are skipped; installed mods
    the modlist doesn't know are kept below the ordered block. Returns
    ``{strip_changed, ordered, leftovers, skipped}`` - *strip_changed* lists
    installed mods whose strip prefixes changed (the caller must subset-rescan
    them); the counts cover mods only, not separators."""
    from Utils.mods.modlist import modlist_lock, parse_modlist_text

    authored = parse_modlist_text(data.get("modlist_text") or "")
    bundles: dict = data.get("bundles") or {}
    renames: dict[str, str] = {}      # authored name -> installed folder name
    final_entries: list = []
    stats = {"strip_changed": [], "ordered": 0, "leftovers": 0, "skipped": 0}
    if authored:
        with modlist_lock(modlist_path):
            existing = read_modlist(modlist_path)
            by_lower = {e.name.lower(): e for e in existing
                        if not e.is_separator}
            consumed: set[int] = set()
            ordered: list = []
            sep_names: set[str] = set()
            skipped = 0
            for a in authored:
                if a.is_separator:
                    if a.name.lower() in sep_names:
                        continue
                    sep_names.add(a.name.lower())
                    ordered.append(ModEntry(name=a.name, enabled=True,
                                            locked=True, is_separator=True))
                    continue
                target = by_lower.get(a.name.lower())
                if target is None and a.name in bundles:
                    for cand in (bundles.get(a.name), a.name):
                        if not cand:
                            continue
                        clean = (re.sub(r"[^\w\s\-]", "", str(cand)).strip()
                                 .replace(" ", "_") or str(cand))
                        target = by_lower.get(clean.lower())
                        if target is not None:
                            break
                if target is None or id(target) in consumed:
                    skipped += 1
                    continue
                consumed.add(id(target))
                renames[a.name] = target.name
                ordered.append(ModEntry(name=target.name, enabled=a.enabled,
                                        locked=a.locked))
            leftovers = [
                e for e in existing
                if id(e) not in consumed
                and not (e.is_separator and e.name.lower() in sep_names)]
            final_entries = ordered + leftovers
            write_modlist(modlist_path, final_entries)
            stats["ordered"] = sum(1 for e in ordered if not e.is_separator)
            stats["leftovers"] = sum(1 for e in leftovers
                                     if not e.is_separator)
            stats["skipped"] = skipped
            log(f"Collection install: applied exported load order - "
                f"{len(ordered)} entries, {skipped} skipped (not installed), "
                f"{len(leftovers)} unlisted kept below")
    else:
        final_entries = read_modlist(modlist_path)

    # LOOT user rules, verbatim. Step 4's _apply_collection_groups already
    # merged the manifest's pluginRules into userlist.yaml, but those rules
    # were DERIVED from this file at export - the original is the superset
    # (custom groups, rules on plugins outside the collection), so it wins.
    userlist_bytes = data.get("userlist_bytes")
    if userlist_bytes:
        try:
            (Path(profile_dir) / "userlist.yaml").write_bytes(userlist_bytes)
            log("Collection install: wrote exported userlist.yaml (LOOT rules)")
        except OSError as exc:
            log(f"Collection install: userlist.yaml not applied: {exc}")

    state = data.get("profile_state") or {}
    if not isinstance(state, dict) or not state:
        return stats
    installed_lower = {e.name.lower() for e in final_entries
                       if not e.is_separator}
    # Separator state (locks/colors/collapsed/deploy paths) is keyed by DISPLAY
    # name in profile_state ("Movement", not "Movement_separator") - that is
    # what the modlist UI reads and writes. Accept both spellings when
    # filtering so hand-edited or older state still comes through.
    seps_lower = set()
    for e in final_entries:
        if e.is_separator:
            seps_lower.add(e.name.lower())
            seps_lower.add(e.display_name.lower())

    def _mod_dict(raw) -> dict:
        """Filter a mod-keyed dict to installed mods, remapping authored
        (pre-bundle-rename) names to their installed folder names."""
        out: dict = {}
        if not isinstance(raw, dict):
            return out
        for k, v in raw.items():
            name = renames.get(str(k), str(k))
            if name.lower() in installed_lower:
                out[name] = v
        return out

    def _sep_dict(raw) -> dict:
        if not isinstance(raw, dict):
            return {}
        return {str(k): v for k, v in raw.items()
                if str(k).lower() in seps_lower}

    from Utils.profiles import state as _ps

    strip_changed: list[str] = []
    try:
        incoming = _mod_dict(state.get("mod_strip_prefixes"))
        if incoming:
            cur = _ps.read_mod_strip_prefixes(profile_dir)
            for name, val in incoming.items():
                new = [str(x) for x in (val or [])]
                if cur.get(name) != new:
                    cur[name] = new
                    strip_changed.append(name)
            if strip_changed:
                _ps.write_mod_strip_prefixes(profile_dir, cur)
    except Exception as exc:
        log(f"Collection install: strip prefixes not applied: {exc}")

    applied: list[str] = ["mod_strip_prefixes"] if strip_changed else []

    def _merge_dict(key, read_fn, write_fn, mapper):
        try:
            incoming = mapper(state.get(key))
            if not incoming:
                return
            cur = read_fn(profile_dir)
            cur.update(incoming)
            write_fn(profile_dir, cur)
            applied.append(key)
        except Exception as exc:
            log(f"Collection install: {key} not applied: {exc}")

    _merge_dict("separator_locks",
                _ps.read_separator_locks, _ps.write_separator_locks, _sep_dict)
    _merge_dict("separator_colors",
                _ps.read_separator_colors, _ps.write_separator_colors, _sep_dict)
    _merge_dict("separator_deploy_paths",
                _ps.read_separator_deploy_paths,
                _ps.write_separator_deploy_paths, _sep_dict)
    _merge_dict("disabled_plugins",
                _ps.read_disabled_plugins, _ps.write_disabled_plugins, _mod_dict)
    _merge_dict("excluded_mod_files",
                _ps.read_excluded_mod_files, _ps.write_excluded_mod_files,
                _mod_dict)
    _merge_dict("root_mod_files",
                _ps.read_root_mod_files, _ps.write_root_mod_files, _mod_dict)
    _merge_dict("mod_notes",
                _ps.read_mod_notes, _ps.write_mod_notes, _mod_dict)
    if "plugin_metadata" in state:
        try:
            from amethyst_plugins.metadata import import_portable
            names = [entry.name for entry in final_entries if not entry.is_separator]
            if import_portable(profile_dir, state["plugin_metadata"], renames, names):
                applied.append("plugin_metadata")
        except Exception as exc:
            log(f"Collection install: plugin metadata not applied: {exc}")
    _merge_dict("ignored_mod_updates",
                _ps.read_ignored_mod_updates, _ps.write_ignored_mod_updates,
                _mod_dict)
    if staging_root is not None:
        try:
            _ps.restore_ignored_mod_updates(profile_dir, staging_root)
        except Exception as exc:
            log(f"Collection install: ignored updates not restored: {exc}")
    _merge_dict("plugin_locks",
                _ps.read_plugin_locks, _ps.write_plugin_locks,
                lambda raw: dict(raw) if isinstance(raw, dict) else {})

    try:
        raw = state.get("groundcover_plugins")
        if isinstance(raw, list):
            merged = {
                name.lower(): name
                for name in _ps.read_groundcover_plugins(profile_dir)
            } if raw else {}
            for name in raw:
                if isinstance(name, str) and name.strip():
                    merged[name.strip().lower()] = name.strip()
            _ps.write_groundcover_plugins(profile_dir, merged.values())
            applied.append("groundcover_plugins")
    except Exception as exc:
        log(f"Collection install: groundcover plugins not applied: {exc}")

    try:
        raw = state.get("collapsed_seps")
        if isinstance(raw, list) and raw:
            vals = {str(x) for x in raw if str(x).lower() in seps_lower}
            if vals:
                _ps.write_collapsed_seps(
                    profile_dir, set(_ps.read_collapsed_seps(profile_dir)) | vals)
                applied.append("collapsed_seps")
    except Exception as exc:
        log(f"Collection install: collapsed_seps not applied: {exc}")
    try:
        raw = state.get("ignored_missing_requirements")
        if isinstance(raw, list) and raw:
            _ps.write_ignored_missing_requirements(
                profile_dir,
                set(_ps.read_ignored_missing_requirements(profile_dir))
                | {str(x) for x in raw})
            applied.append("ignored_missing_requirements")
    except Exception as exc:
        log(f"Collection install: ignored requirements not applied: {exc}")

    if applied:
        log(f"Collection install: merged exported profile state "
            f"({', '.join(applied)})")
    stats["strip_changed"] = strip_changed
    return stats


def _persist_amethyst_stash(profile_dir, data, log) -> None:
    """Persist the archive's Amethyst/ data as ``<profile>/Amethyst/`` so Reset
    Load Order restores the exact exported profile offline - no archive
    re-extract (or redownload) needed. Same layout the ``.amethyst`` import
    snapshots via ``Utils.collections.export.write_amethyst_stash``."""
    stash = Path(profile_dir) / "Amethyst"
    stash.mkdir(parents=True, exist_ok=True)
    (stash / "modlist.txt").write_text(
        data.get("modlist_text") or "", encoding="utf-8",
        errors="surrogateescape")
    for key, fname in (("plugins_bytes", "plugins.txt"),
                       ("loadorder_bytes", "loadorder.txt"),
                       ("userlist_bytes", "userlist.yaml")):
        b = data.get(key)
        if b:
            (stash / fname).write_bytes(b)
    ps = data.get("profile_state")
    if ps:
        (stash / "profile_state.json").write_text(
            json.dumps(ps, indent=1), encoding="utf-8")
    (stash / "export.json").write_text(json.dumps({
        "format": data.get("format", 1),
        "bundles": data.get("bundles") or {},
    }, indent=1), encoding="utf-8")
    log("Collection install: saved Amethyst/ order snapshot to the profile")


def _extract_amethyst_members(archive_path, cache_dir, log) -> "dict | None":
    """Extract ONLY the Amethyst/ members of a cached collection .7z and read
    them. Returns None when the archive has no Amethyst folder (Vortex-authored
    or pre-feature export). Far cheaper than a full extractall - the archive
    can be multi-GB of bundled tool output."""
    import shutil as _shutil
    import tempfile as _tf
    import py7zr
    tmp = Path(_tf.mkdtemp(prefix="amethyst_reset_", dir=str(cache_dir)))
    try:
        with py7zr.SevenZipFile(str(archive_path), mode="r") as arc:
            targets = [n for n in arc.getnames()
                       if n == "Amethyst" or n.startswith("Amethyst/")]
            if not targets:
                return None
            arc.reset()
            arc.extract(path=str(tmp), targets=targets)
        return _read_amethyst_export_data(tmp, log)
    except Exception as exc:
        log(f"Reset load order: could not read Amethyst data from "
            f"{archive_path.name}: {exc}")
        return None
    finally:
        _shutil.rmtree(tmp, ignore_errors=True)


def load_amethyst_reset_data(game, slug, *, profile_dir=None,
                             revision_hint=None, domain="",
                             api_provider=None, log=None) -> "dict | None":
    """Amethyst profile-fidelity data for Reset Load Order.

    Checks the profile's own ``Amethyst/`` snapshot first (written by every
    collection install and ``.amethyst`` import - this is the only source for
    imported profiles, which have no slug). Then a cached ``<slug>_rev<N>.7z``
    (preferring *revision_hint*, else the newest cached revision), extracting
    only its Amethyst/ folder. On a cache miss it calls *api_provider*
    (lazily, so no auth work happens when a local source hits) and redownloads
    the archive via the collection's download link. Returns None when the
    collection carries no Amethyst data - the caller falls back to the
    manifest-based reset.
    """
    import shutil as _shutil
    log = log or (lambda *_a: None)
    if profile_dir is not None:
        try:
            data = _read_amethyst_export_data(Path(profile_dir), log)
        except Exception:
            data = None
        if data is not None:
            log("Reset load order: using the profile's Amethyst snapshot")
            return data
    slug = (slug or "").strip()
    if not slug:
        return None
    cache_dir = get_download_cache_dir_for_game(getattr(game, "name", "") or "")
    best = None
    best_rev = -1
    try:
        for p in cache_dir.glob(f"{slug}_rev*.7z"):
            m = re.fullmatch(re.escape(slug) + r"_rev(\d+)\.7z", p.name)
            rev = int(m.group(1)) if m else -1
            if revision_hint is not None and rev == int(revision_hint):
                best, best_rev = p, rev
                break
            if revision_hint is None and rev > best_rev:
                best, best_rev = p, rev
    except OSError:
        pass
    if best is not None:
        data = _extract_amethyst_members(best, cache_dir, log)
        if data is not None:
            log(f"Reset load order: using Amethyst data from cached "
                f"{best.name}")
            return data
        # The cached archive predates the Amethyst folder (or is
        # Vortex-authored) - redownloading the same revision can't help.
        return None
    if api_provider is None:
        return None
    try:
        api = api_provider()
    except Exception as exc:
        log(f"Reset load order: Nexus API unavailable: {exc}")
        return None
    if api is None:
        return None
    try:
        (_name, _sz, _cnt, _mods, dl_path, revs,
         _card) = api.get_collection_detail(slug, domain, revision_hint)
    except Exception as exc:
        log(f"Reset load order: collection lookup failed: {exc}")
        return None
    rev = revision_hint
    if rev is None:
        try:
            pub = [int(r.get("revisionNumber") or 0) for r in (revs or [])
                   if (r.get("revisionStatus") or "").lower() == "published"]
            rev = max(pub) if pub else None
        except Exception:
            rev = None
    root = _ensure_collection_archive_extracted(
        game, api, slug, rev, dl_path or "", log)
    if root is None:
        return None
    try:
        return _read_amethyst_export_data(root, log)
    finally:
        _shutil.rmtree(root, ignore_errors=True)


def _entries_from_amethyst_plugins(amethyst_state, author_entries, vanilla_map,
                                   star_prefix, log) -> "list[PluginEntry]":
    """Order the install's plugin set by the exported profile's exact
    plugins.txt/loadorder.txt (Amethyst/ folder). Returns [] when the archive
    carries no plugin files or they don't parse - the caller falls back to the
    LOOT sort. Only ORDER and enabled state come from the export; the plugin
    SET stays the one this install actually produced (deselected optionals are
    already filtered out of *author_entries*, conditional plugins recovered
    from the filemap ride along at the end in their current order)."""
    import tempfile as _tf
    from Utils.plugins import read_loadorder, read_plugins
    plugins_bytes = (amethyst_state or {}).get("plugins_bytes")
    if not plugins_bytes:
        return []
    lo_names: list[str] = []
    with _tf.TemporaryDirectory() as td:
        pp = Path(td) / "plugins.txt"
        pp.write_bytes(plugins_bytes)
        authored = read_plugins(pp, star_prefix=star_prefix)
        lo_bytes = amethyst_state.get("loadorder_bytes")
        if lo_bytes:
            lp = Path(td) / "loadorder.txt"
            lp.write_bytes(lo_bytes)
            lo_names = read_loadorder(lp)
    if not authored and not lo_names:
        return []
    enabled_map = {e.name.lower(): e.enabled for e in authored}
    if not star_prefix:
        # Legacy format: plugins.txt lists only ENABLED plugins; a plugin in
        # loadorder.txt but absent from plugins.txt is installed-but-disabled.
        for n in lo_names:
            enabled_map.setdefault(n.lower(), False)
    # loadorder.txt is the full order including vanilla masters; plugins.txt
    # order is the fallback when it wasn't exported.
    order_names = lo_names or [e.name for e in authored]
    order_map = {n.lower(): i for i, n in enumerate(order_names)}
    author_lower = {e.name.lower() for e in author_entries}
    _ext_order = {".esm": 0, ".esp": 1, ".esl": 2}
    vanilla_prepend = [
        PluginEntry(name=orig, enabled=True)
        for low, orig in sorted(
            vanilla_map.items(),
            key=lambda kv: (_ext_order.get(Path(kv[0]).suffix, 9), kv[0]))
        if low not in author_lower]
    candidates = vanilla_prepend + author_entries
    unknown_base = len(order_map)
    keyed: list = []
    for i, e in enumerate(candidates):
        low = e.name.lower()
        # Vanilla masters stay force-enabled; everything else takes the
        # exported enabled state when the export knows the plugin.
        if low not in vanilla_map and low in enabled_map:
            e = PluginEntry(name=e.name, enabled=enabled_map[low])
        keyed.append((order_map.get(low, unknown_base + i), i, e))
    keyed.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in keyed]


def _write_collection_plugins(game, profile_dir, plugins_path, collection_schema,
                              overwrite_existing, _is_append_run, log, _set_status,
                              amethyst_state=None,
                              collection_mod_folders=None, error_sink=None,
                              preserve_existing=False, baseline=None):
    from Utils.games.registry import _vanilla_plugins_for_game
    schema_plugins: list[dict] = collection_schema.get("plugins", [])
    has_plugin_state = isinstance(collection_schema.get("plugins"), list)
    if has_plugin_state and overwrite_existing is None and not preserve_existing:
        try:
            author_entries = [
                PluginEntry(name=p.get("name", ""), enabled=p.get("enabled", True))
                for p in schema_plugins if p.get("name", "")]
            author_lower = {e.name.lower() for e in author_entries}
            vanilla_map = _vanilla_plugins_for_game(game)
            plugins_include_vanilla = getattr(game, "plugins_include_vanilla", False)
            # The full vanilla set (base + DLC + .ccc-listed CC content) stays out
            # of plugins.txt: the engine force-loads it before reading the file and
            # strips any such entries on launch. MO2/Vortex/LOOT exclude it too.
            vanilla_lower = set() if plugins_include_vanilla else set(vanilla_map.keys())
            if collection_mod_folders is None:
                collection_mod_folders = _collection_member_folders(
                    profile_dir, collection_schema)
            deployed, plugin_winner_paths, loot_sources, member_plugins = \
                _filegraph_deployed_plugins(
                    game, profile_dir, collection_mod_folders)
            # Drop manifest plugins whose file was never installed. A collection's
            # ``plugins`` array can include active plugins from optional mods the
            # user skipped (e.g. GTS's 119 Anniversary-Edition patch mods), and
            # Vortex only lists plugins that exist on disk - writing the array
            # verbatim leaves phantom plugins.txt entries that inflate the
            # regular-slot count and that the panel's prune refuses to bulk-remove
            # (> _PRUNE_MAX). Keep = deployed per the filemap / vanilla+CC /
            # on disk at a staged-mod root, overwrite or Data. Skip the filter
            # when both scans come back empty (no filemap AND wrong/empty staging
            # path) - a miss means nothing then.
            on_disk = _on_disk_plugin_names(game)
            if deployed or on_disk:
                kept: list[PluginEntry] = []
                missing: list[str] = []
                for e in author_entries:
                    low = e.name.lower()
                    if low in deployed or low in vanilla_map or low in on_disk:
                        kept.append(e)
                    else:
                        missing.append(e.name)
                if missing:
                    author_entries = kept
                    author_lower = {e.name.lower() for e in author_entries}
                    log(f"Collection install: skipped {len(missing)} manifest "
                        f"plugin(s) with no installed file (skipped optional "
                        f"mods): {', '.join(missing[:8])}"
                        f"{', …' if len(missing) > 8 else ''}")
            star_prefix = getattr(game, "plugins_use_star_prefix", True)
            existing_states = _profile_plugin_enabled_states(
                plugins_path, star_prefix)
            disabled_members: list[str] = []
            # Vortex applies this list only to collection members: an absent
            # member plugin is disabled, while external plugin state is retained.
            for low, orig in deployed.items():
                if low in author_lower or low in vanilla_map:
                    continue
                if low in member_plugins:
                    enabled = False
                    disabled_members.append(orig)
                else:
                    enabled = existing_states.get(low, True)
                author_entries.append(PluginEntry(name=orig, enabled=enabled))
                author_lower.add(low)
            if disabled_members:
                log(f"Collection install: kept {len(disabled_members)} plugin(s) "
                    f"shipped by collection mods disabled because they are absent "
                    f"from the manifest: {', '.join(disabled_members[:8])}"
                    f"{', …' if len(disabled_members) > 8 else ''}")
            _apply_collection_groups(profile_dir, collection_schema, log, error_sink=error_sink)
            final_entries: list[PluginEntry] = []
            if amethyst_state:
                # An Amethyst-authored archive carries the exact exported
                # plugin order - apply it and skip the LOOT sort (LOOT would
                # re-sort away the author's manual tweaks).
                try:
                    final_entries = _entries_from_amethyst_plugins(
                        amethyst_state, author_entries, vanilla_map,
                        star_prefix, log)
                    if final_entries:
                        log(f"Collection install: applied exported plugin "
                            f"order ({len(final_entries)} plugin(s)) - "
                            "LOOT sort skipped.")
                except Exception as exc:
                    if error_sink is not None:
                        error_sink.append(f"Exported plugin order: {exc}")
                    log(f"Collection install: exported plugin order failed "
                        f"({exc}) - falling back to LOOT.")
                    final_entries = []
            loot_enabled = getattr(game, "loot_sort_enabled", False)
            if not final_entries and loot_enabled and _loot_available():
                try:
                    _set_status("Running LOOT sort to apply collection load order…")
                    from LOOT.loot_sorter import sort_plugins as _loot_sort
                    _ext_order = {".esm": 0, ".esp": 1, ".esl": 2}
                    vanilla_prepend = [
                        PluginEntry(name=orig, enabled=True)
                        for low, orig in sorted(
                            vanilla_map.items(),
                            key=lambda kv: (_ext_order.get(Path(kv[0]).suffix, 9), kv[0]))
                        if low not in author_lower]
                    all_entries = vanilla_prepend + author_entries
                    name_to_enabled = {e.name.lower(): e.enabled for e in all_entries}
                    loot_result = _loot_sort(
                        plugin_names=[e.name for e in all_entries],
                        enabled_set={e.name for e in all_entries if e.enabled},
                        game_name=game.name, game_path=game.get_game_path(),
                        staging_root=game.get_effective_mod_staging_path(), log_fn=log,
                        game_type_attr=getattr(game, "loot_game_type", ""),
                        game_id=getattr(game, "game_id", ""),
                        masterlist_url=getattr(game, "loot_masterlist_url", ""),
                        masterlist_repo=getattr(game, "loot_masterlist_repo", ""),
                        game_data_dir=(game.get_vanilla_plugins_path()
                                       if hasattr(game, "get_vanilla_plugins_path") else None),
                        userlist_path=profile_dir / "userlist.yaml",
                        plugin_winner_paths=plugin_winner_paths,
                        profile_sources=loot_sources)
                    final_entries = [
                        PluginEntry(name=n, enabled=name_to_enabled.get(n.lower(), True))
                        for n in loot_result.sorted_names]
                    log(f"Collection install: LOOT sort produced {len(final_entries)} plugin(s).")
                except Exception as loot_exc:
                    if error_sink is not None:
                        error_sink.append(f"LOOT sort: {loot_exc}")
                    log(f"Collection install: LOOT sort failed - {loot_exc}; "
                        "falling back to flat list.")
            if not final_entries:
                _ext_order = {".esm": 0, ".esp": 1, ".esl": 2}
                vanilla_prefix = [
                    PluginEntry(name=orig, enabled=True)
                    for low, orig in sorted(
                        vanilla_map.items(),
                        key=lambda kv: (_ext_order.get(Path(kv[0]).suffix, 9), kv[0]))
                    if low not in author_lower]
                final_entries = vanilla_prefix + author_entries
            # MO2-style primary plugins are engine-owned: their fixed order
            # overrides the collection manifest/export and LOOT alike.  Games
            # without an explicit primary_plugin_order are unchanged.
            final_entries, primary_changed = enforce_primary_plugin_order(
                game, final_entries)
            if primary_changed:
                log("Collection install: restored the game's fixed "
                    "primary-plugin order.")
            write_plugins(plugins_path,
                          [e for e in final_entries if e.name.lower() not in vanilla_lower],
                          star_prefix=star_prefix)
            write_loadorder(plugins_path.parent / "loadorder.txt", final_entries)
            active_count = sum(entry.enabled for entry in final_entries)
            log(f"Collection install: wrote plugins.txt ({active_count} active / "
                f"{len(final_entries)} known plugin(s)).")
        except Exception as exc:
            if error_sink is not None:
                error_sink.append(f"Plugin setup: {exc}")
            log(f"Collection install: failed to write plugins.txt: {exc}")
    elif has_plugin_state and preserve_existing:
        try:
            star_prefix = getattr(game, "plugins_use_star_prefix", True)
            baseline = baseline or {}
            base_plugins = [PluginEntry(name, enabled) for name, enabled in
                            baseline.get("plugins", ())]
            base_order = list(baseline.get("loadorder", ()))
            known = {entry.name.casefold() for entry in base_plugins}
            known.update(name.casefold() for name in base_order)
            on_disk = set()
            staging = Path(game.get_effective_mod_staging_path())
            extensions = tuple(ext.casefold() for ext in
                               (getattr(game, "plugin_extensions", ()) or
                                (".esm", ".esp", ".esl")))
            for folder in collection_mod_folders or ():
                try:
                    on_disk.update(entry.name.casefold()
                                   for entry in (staging / folder).iterdir()
                                   if entry.is_file()
                                   and entry.suffix.casefold() in extensions)
                except OSError:
                    pass
            try:
                _, _, _, member_plugins = _filegraph_deployed_plugins(
                    game, profile_dir, collection_mod_folders)
                on_disk.update(member_plugins)
            except Exception as exc:
                log(f"Collection update: plugin filemap unavailable ({exc})")
            added = []
            for plugin in schema_plugins:
                name = plugin.get("name") or ""
                if name and name.casefold() not in known and name.casefold() in on_disk:
                    added.append(PluginEntry(name, bool(plugin.get("enabled", True))))
                    known.add(name.casefold())
            write_plugins(plugins_path, base_plugins + added,
                          star_prefix=star_prefix)
            states = {entry.name.casefold(): entry.enabled for entry in base_plugins}
            final_order = [PluginEntry(name, states.get(name.casefold(), True))
                           for name in base_order]
            ordered = {name.casefold() for name in base_order}
            final_order.extend(entry for entry in base_plugins
                               if entry.name.casefold() not in ordered)
            final_order.extend(added)
            write_loadorder(profile_dir / "loadorder.txt", final_order)
            if added:
                log(f"Collection update: added {len(added)} new plugin(s) while "
                    "preserving existing plugin states and order")
            _apply_collection_groups(profile_dir, collection_schema, log)
        except Exception as exc:
            if error_sink is not None:
                error_sink.append(f"Plugin setup: {exc}")
            log(f"Collection update: plugin setup failed: {exc}")
    elif has_plugin_state and _is_append_run:
        try:
            _apply_collection_groups(profile_dir, collection_schema, log)
        except Exception as exc:
            log(f"Collection append: failed to write userlist.yaml rules: {exc}")


def _loot_available() -> bool:
    try:
        from LOOT.loot_sorter import is_available
        return bool(is_available())
    except Exception:
        return False


def _filegraph_deployed_plugins(game, profile_dir, collection_mod_folders=()):
    """Winning plugin spellings and sources from one reconciled generation."""
    from Utils.filegraph.service import FileGraphService, plugin_source_paths
    library = FileGraphService.open_library(game, profile_dir)
    library.ensure_ready(profile_dir)
    profile = library.open_profile(profile_dir)
    profile.reconcile(operation_hint={"kind": "collection_plugins"})
    snapshot = profile.snapshot()
    found = {
        name.lower(): winner.destination_display.rsplit("/", 1)[-1]
        for name, winner in snapshot.plugin_winners().items()
    }
    member_plugins: set[str] = set()
    for folder in collection_mod_folders or ():
        try:
            member_plugins.update(
                name.lower() for name in snapshot.mod_plugins(folder))
        except (OSError, RuntimeError):
            continue
    from LOOT.game_view import ProfileSources
    return (found, plugin_source_paths(snapshot, game),
            ProfileSources.from_game(snapshot, game), member_plugins)


def _profile_plugin_enabled_states(plugins_path: Path,
                                   star_prefix: bool) -> dict[str, bool]:
    states = {
        entry.name.lower(): entry.enabled
        for entry in read_plugins(plugins_path, star_prefix=star_prefix)
    }
    if not star_prefix:
        for name in read_loadorder(plugins_path.parent / "loadorder.txt"):
            states.setdefault(name.lower(), False)
    return states


def _collection_member_folders(profile_dir: Path,
                               collection_schema: dict) -> set[str]:
    """Recover this collection's staged member folders for Reset Load Order."""
    source_ids: set[int] = set()
    for entry in collection_schema.get("mods", []):
        try:
            source_id = int((entry.get("source") or {}).get("fileId") or 0)
        except (TypeError, ValueError):
            continue
        if source_id:
            source_ids.add(source_id)
    slugs: set[str] = set()
    try:
        from Utils.collections.manifest import parse_collection_url
        from Utils.profiles.state import read_profile_settings
        url = read_profile_settings(profile_dir, None).get("collection_url", "")
        slug, _domain, _revision = parse_collection_url(url)
        if slug:
            slugs.add(slug.lower())
    except Exception:
        pass

    from Nexus.nexus_meta import read_meta
    metadata = []
    try:
        mod_dirs = [entry for entry in (profile_dir / "mods").iterdir()
                    if entry.is_dir()]
    except OSError:
        return set()
    members: set[str] = set()
    for mod_dir in mod_dirs:
        try:
            meta = read_meta(mod_dir / "meta.ini")
            source_id = int(meta.collection_source_file_id or 0)
            file_id = int(meta.file_id or 0)
        except (OSError, TypeError, ValueError):
            continue
        metadata.append((mod_dir.name, meta))
        if (source_id in source_ids
                or (not source_id and file_id in source_ids)):
            members.add(mod_dir.name)
            if meta.from_collection:
                slugs.add(meta.from_collection.lower())
    if slugs:
        members.update(
            name for name, meta in metadata
            if meta.from_collection.lower() in slugs)
    return members


def _on_disk_plugin_names(game) -> "set[str]":
    """Lowercase filenames of plugin files present on disk outside the filemap:
    each staged mod's root, overwrite/ (+ overwrite/Data) and the game Data dir
    (+ its _Core swap-deploy variant). Complements _filemap_deployed_plugins as
    evidence that a manifest-listed plugin was actually installed - the filemap
    is only rebuilt at Step 3c when LOOT is enabled, so it can be missing or
    stale here. Mod roots only (no recursion): a plugin nested deeper that still
    deploys top-level always appears in a fresh filemap, and load_plugins'
    deployed-plugin recovery re-adds any such miss on the next reload."""
    exts = tuple(e.lower() for e in (getattr(game, "plugin_extensions", []) or ())) \
        or (".esp", ".esm", ".esl")
    found: "set[str]" = set()

    def _scan_flat(d: Path) -> None:
        try:
            for entry in d.iterdir():
                if entry.is_file() and entry.name.lower().endswith(exts):
                    found.add(entry.name.lower())
        except OSError:
            pass

    staging = (game.get_effective_mod_staging_path()
               if hasattr(game, "get_effective_mod_staging_path") else None)
    if staging is not None and staging.is_dir():
        try:
            for mod_dir in staging.iterdir():
                if mod_dir.is_dir():
                    _scan_flat(mod_dir)
        except OSError:
            pass
        overwrite_dir = staging.parent / "overwrite"
        _scan_flat(overwrite_dir)
        _scan_flat(overwrite_dir / "Data")
    data_dir = (game.get_vanilla_plugins_path()
                if hasattr(game, "get_vanilla_plugins_path") else None)
    if data_dir is not None:
        _scan_flat(data_dir)
        _scan_flat(data_dir.parent / (data_dir.name + "_Core"))
    return found


# ---------------------------------------------------------------------------
# Bundled assets (Step 2c). Ported from _run_install 3771-3888.
# ---------------------------------------------------------------------------
def _install_bundled_assets(game, api, profile_dir, staging_path, collection_schema,
                            schema_mods, download_link_path, revision_number,
                            collection_slug, staging_lower_map, install_order, log,
                            _set_status, *, archive_root=None, track_mod=None,
                            update_context=None, install_id=""
                            ) -> "tuple[int, int, list[str]]":
    """Returns ``(installed, skipped, folders)`` - skipped counts bundled assets
    missing from the archive or that failed to copy (Tk counted these in the
    final "(N skipped)" summary). *folders* is every staging folder this touched,
    so the caller can get them into the mod index: they land AFTER the index
    rebuild, and build_filemap deploys nothing for a mod with no index entry."""
    import shutil as _shutil
    bundle_schema_mods = [
        m for m in schema_mods
        if (m.get("source") or {}).get("type", "").lower() == "bundle"]
    if not bundle_schema_mods or archive_root is None:
        return 0, 0, []
    installed = 0
    skipped = 0
    touched: list[str] = []
    bundle_extract_dir = Path(archive_root)
    bundled_root = bundle_extract_dir / "bundled"
    if bundled_root.is_symlink():
        log("Collection install: bundled source is a symbolic link")
        return 0, len(bundle_schema_mods), []
    try:
        _slug = (collection_slug or "").strip()
        cj_full: dict = {}
        collection_json = bundle_extract_dir / "collection.json"
        if collection_json.is_file():
            cj_full = json.loads(collection_json.read_text(encoding="utf-8"))
        if cj_full:
            _bundled_meta_map = _installed_bundled_meta_map(staging_path, _slug)
            for bm in bundle_schema_mods:
                bm_name = bm.get("name") or ""
                src = bm.get("source") or {}
                file_expr = src.get("fileExpression") or bm_name
                bundle_subdir = bundled_root / file_expr
                if not bundle_subdir.is_dir():
                    bundle_subdir = bundled_root / bm_name
                if not bundle_subdir.is_dir():
                    log(f"Collection install: bundled asset '{bm_name}' not found in archive")
                    skipped += 1
                    continue
                mod_name_clean = re.sub(r"[^\w\s\-]", "", bm_name).strip().replace(" ", "_") or file_expr
                def reusable(name):
                    if update_context is None:
                        return True
                    from Utils.collections.ownership import read_ownership
                    from Nexus.nexus_meta import read_meta
                    meta_path = staging_path / name / "meta.ini"
                    return (install_id in read_ownership(meta_path).get("installations", ())
                            and str(read_meta(meta_path).installation_file or "").casefold()
                            == file_expr.casefold())

                if (mod_name_clean.lower() in staging_lower_map
                        and reusable(staging_lower_map[mod_name_clean.lower()])):
                    log(f"Collection install: bundled '{bm_name}' already installed - skipping")
                    existing = staging_lower_map.get(mod_name_clean.lower(), mod_name_clean)
                    install_order.append((-1, existing))
                    if track_mod is not None:
                        track_mod(existing)
                    touched.append(existing)
                    installed += 1
                    continue
                _meta_hit = (_bundled_meta_map.get(file_expr.lower())
                             or _bundled_meta_map.get(bm_name.lower()))
                if _meta_hit and reusable(_meta_hit):
                    log(f"Collection install: bundled '{bm_name}' already installed "
                        f"as '{_meta_hit}' - skipping")
                    install_order.append((-1, _meta_hit))
                    if track_mod is not None:
                        track_mod(_meta_hit)
                    touched.append(_meta_hit)
                    installed += 1
                    continue
                _set_status(f"Installing bundled asset: {bm_name}…")
                created = False
                try:
                    import configparser as _cpi
                    if not bundle_subdir.resolve().is_relative_to(
                            bundled_root.resolve()):
                        raise ValueError("Bundled source escapes the archive")
                    if update_context is not None:
                        mod_name_clean = _update_preferred_name(
                            staging_path, mod_name_clean, _slug, 0)
                    dest = staging_path / mod_name_clean
                    if dest.exists():
                        raise FileExistsError(dest)
                    created = True
                    clone_tree_hardlinked(bundle_subdir, dest)
                    cp = _cpi.ConfigParser()
                    general = {
                        "modname": bm_name, "installationfile": file_expr,
                        "fromCollection": _slug, "fromCollectionBundled": "true"}
                    _bm_type = ((bm.get("details") or {}).get("type") or "").strip()
                    if _bm_type:
                        general["collectionInstallType"] = _bm_type
                        if _bm_type.lower() == "dinput":
                            general["rootFolder"] = "true"
                    if revision_number is not None:
                        general["fromCollectionRevision"] = str(int(revision_number))
                    if bm.get("optional"):
                        general["collectionOptional"] = "true"
                    try:
                        _bm_phase = int(bm.get("phase") or 0)
                    except (TypeError, ValueError):
                        _bm_phase = 0
                    if _bm_phase:
                        general["collectionPhase"] = str(_bm_phase)
                    cp["General"] = general
                    meta_path = dest / "meta.ini"
                    if meta_path.exists() or meta_path.is_symlink():
                        meta_path.unlink()
                    with open(meta_path, "w", encoding="utf-8") as mf:
                        cp.write(mf)
                    install_order.append((-1, mod_name_clean))
                    if track_mod is not None:
                        track_mod(mod_name_clean)
                    touched.append(mod_name_clean)
                    installed += 1
                    log(f"Collection install: installed bundled asset "
                        f"'{bm_name}' → '{mod_name_clean}'")
                except Exception as exc:
                    if created:
                        _shutil.rmtree(dest, ignore_errors=True)
                    log(f"Collection install: failed to install bundled asset '{bm_name}': {exc}")
                    skipped += 1
    except Exception as exc:
        log(f"Collection install: bundled archive could not be read ({exc})")
    return installed, skipped, touched


def required_bundle_folders(staging_path: Path, manifest: dict, slug: str = "",
                            exclude_names=()) -> tuple[list[str], list[str]]:
    bundles = []
    for mod in manifest.get("mods", []):
        source = mod.get("source") or {}
        if not mod.get("optional") and (source.get("type", "").lower() == "bundle" or source.get("bundle") is True):
            bundles.append(mod)
    if not bundles:
        return [], []
    staging_path = Path(staging_path)
    excluded = {name.casefold() for name in exclude_names}
    staged = {path.name.lower(): path.name for path in staging_path.iterdir()
              if path.is_dir() and path.name.casefold() not in excluded} if staging_path.is_dir() else {}
    metadata = _installed_bundled_meta_map(staging_path, slug, exclude_names=excluded)
    found, missing = [], []
    for mod in bundles:
        source = mod.get("source") or {}
        folder = None
        for name in (mod.get("name"), source.get("fileExpression")):
            if name:
                clean = re.sub(r"[^\w\s-]", "", name).strip().replace(" ", "_")
                folder = staged.get(name.lower()) or staged.get(clean.lower()) or metadata.get(name.lower())
                if folder:
                    break
        if folder:
            found.append(folder)
        else:
            missing.append(mod.get("name") or source.get("fileExpression") or "Bundled mod")
    return found, missing


def _installed_bundled_meta_map(staging_path: Path, slug: str,
                                exclude_names=()) -> "dict[str, str]":
    """Map installationfile/modname of installed bundled mods → folder name
    (ported from _installed_bundled_meta_map)."""
    import configparser as _cpi
    meta_map: dict[str, str] = {}
    if not staging_path.is_dir():
        return meta_map
    for mod_dir in staging_path.iterdir():
        if mod_dir.name.casefold() in exclude_names:
            continue
        meta_path = mod_dir / "meta.ini"
        if not mod_dir.is_dir() or not meta_path.is_file():
            continue
        cp = _cpi.ConfigParser()
        try:
            cp.read(meta_path, encoding="utf-8")
            if not cp.has_section("General"):
                continue
            if not cp["General"].getboolean("fromCollectionBundled", fallback=False):
                continue
            if (cp["General"].get("fromCollection", "") or "").strip() != slug:
                continue
            for key in ("installationfile", "modname"):
                val = (cp["General"].get(key, "") or "").strip()
                if val:
                    meta_map[val.lower()] = mod_dir.name
        except Exception:
            continue
    return meta_map


# ---------------------------------------------------------------------------
# Step 3b: bundled folders + binary patches + INI tweaks from the cached archive.
# Ported from _install_bundled_from_extracted / _apply_collection_binary_patches
# / _apply_collection_ini_tweaks (+ _ensure_collection_archive_extracted).
# ---------------------------------------------------------------------------
def _ensure_collection_archive_extracted(game, api, collection_slug,
                                         revision_number, download_link_path, log):
    """Return a dir with the extracted collection archive (cached .7z preferred),
    or None. Caller rmtree's the returned dir."""
    import shutil as _shutil
    import tempfile as _tf
    slug = (collection_slug or "").strip()
    rev = int(revision_number) if revision_number is not None else "x"
    if not slug:
        return None
    cache_dir = get_download_cache_dir_for_game(getattr(game, "name", "") or "")
    archive_path = cache_dir / f"{slug}_rev{rev}.7z"
    if not archive_path.is_file():
        if not download_link_path:
            log(f"Collection archive: not at {archive_path} and no link - skipping")
            return None
        log(f"Collection archive: not cached, downloading to {archive_path}")
        # The normal Nexus API exposes a raw download method: use it so the
        # shared native extractor below handles the archive instead of py7zr.
        download_raw = getattr(api, "download_collection_archive", None)
        if callable(download_raw):
            if not download_raw(download_link_path, str(archive_path)):
                log("Collection archive: download failed")
                return None
        else:
            # Compatibility for older/fake API providers. This legacy method
            # downloads and extracts in one call, so return that one extraction
            # directly rather than extracting the cached copy a second time.
            fetch_dir = Path(_tf.mkdtemp(
                prefix="amethyst_bundle_fetch_", dir=str(cache_dir)))
            cj = api.get_collection_archive_full(
                download_link_path, str(fetch_dir),
                keep_archive_at=str(archive_path))
            if cj and (fetch_dir / "collection.json").is_file():
                return fetch_dir
            _shutil.rmtree(fetch_dir, ignore_errors=True)
            log("Collection archive: fallback download failed")
            return None
    extract_dir = Path(_tf.mkdtemp(prefix="amethyst_archive_extract_", dir=str(cache_dir)))
    archive_probe = probe_archive(str(archive_path))
    memory_budget = ExtractionMemoryBudget(max_workers=1)
    memory_budget.acquire(archive_probe.uncompressed_size)
    try:
        extracted = _extract_archive(
            str(archive_path), str(extract_dir), log,
            error_sink=[])
    except Exception as exc:
        log(f"Collection archive: failed to extract {archive_path}: {exc}")
        _shutil.rmtree(extract_dir, ignore_errors=True)
        return None
    finally:
        memory_budget.release(archive_probe.uncompressed_size)
    if not extracted:
        log(f"Collection archive: failed to extract {archive_path}")
        _shutil.rmtree(extract_dir, ignore_errors=True)
        return None
    return extract_dir


def _extract_local_bundle_patches(game, bundle_zip, log) -> "Path | None":
    """Extract a local ``.amethyst``'s ``patches/`` members into a temp dir
    usable as a Step-3b archive root, or None when it has none. The zip's
    other members (mods/, overwrite/, profile/) are deliberately left alone -
    ``install_local_bundle`` extracts those after the install run.
    Caller rmtree's the returned dir."""
    import shutil as _shutil
    import tempfile as _tf
    import zipfile as _zip
    bundle_zip = Path(bundle_zip)
    try:
        if not _zip.is_zipfile(bundle_zip):
            return None
        with _zip.ZipFile(bundle_zip, "r") as zf:
            members = [
                n for n in zf.namelist()
                if n.startswith("patches/") and not n.endswith("/")
                # Arcnames are author-controlled: never let one climb out.
                and ".." not in Path(n).parts
            ]
            if not members:
                return None
            cache_dir = get_download_cache_dir_for_game(
                getattr(game, "name", "") or "")
            extract_dir = Path(_tf.mkdtemp(
                prefix="amethyst_import_patches_", dir=str(cache_dir)))
            try:
                for n in members:
                    dest = extract_dir / n
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(n) as srcf, open(dest, "wb") as dstf:
                        _shutil.copyfileobj(srcf, dstf)
            except Exception:
                _shutil.rmtree(extract_dir, ignore_errors=True)
                raise
            log(f"Import: extracted {len(members)} binary patch file(s) "
                "from the bundle")
            return extract_dir
    except Exception as exc:
        log(f"Import: could not read patches from {bundle_zip.name}: {exc}")
        return None


def _install_bundled_from_extracted(archive_root, modlist_path, staging_path,
                                    collection_slug, revision_number, log, *, track_mod=None
                                    ) -> "list[str]":
    """Install the archive's bundled/ folders; returns the staging folders used
    (the caller must get them into the mod index - see _install_bundled_assets)."""
    import re as _re
    import shutil as _shutil
    import configparser as _cpi
    slug = (collection_slug or "").strip()
    rev_str = str(int(revision_number)) if revision_number is not None else ""
    bundled_root = archive_root / "bundled"
    if bundled_root.is_symlink():
        raise ValueError("Bundled source is a symbolic link")
    if not bundled_root.is_dir():
        return []
    bundle_folders = [p for p in sorted(bundled_root.iterdir()) if p.is_dir()]
    if not bundle_folders:
        return []
    log(f"Collection bundled-cache: installing {len(bundle_folders)} bundled folder(s)")
    # fileExpression/name → (optional, phase) from the archive's own manifest,
    # so bundled meta.ini gets the same collectionOptional/collectionPhase
    # stamps as Nexus-sourced mods.
    bundle_flags: "dict[str, tuple[bool, int, str]]" = {}
    try:
        cj = json.loads((archive_root / "collection.json").read_text(encoding="utf-8"))
        for m in cj.get("mods") or []:
            src = m.get("source") or {}
            if (src.get("type") or "").lower() != "bundle":
                continue
            try:
                _ph = int(m.get("phase") or 0)
            except (TypeError, ValueError):
                _ph = 0
            _install_type = ((m.get("details") or {}).get("type") or "").strip()
            flags = (bool(m.get("optional")), _ph, _install_type)
            for key in (src.get("fileExpression"), m.get("name")):
                if key:
                    bundle_flags.setdefault(str(key).lower(), flags)
    except Exception:
        pass
    staging_lower_map = ({p.name.lower(): p.name for p in staging_path.iterdir() if p.is_dir()}
                         if staging_path.exists() else {})
    bundled_meta_map = _installed_bundled_meta_map(staging_path, slug)
    new_mod_names: list[str] = []
    for src_folder in bundle_folders:
        raw_name = src_folder.name
        clean = _re.sub(r"[^\w\s\-]", "", raw_name).strip().replace(" ", "_") or raw_name
        if clean.lower() in staging_lower_map:
            if track_mod is not None:
                track_mod(staging_lower_map[clean.lower()])
            new_mod_names.append(staging_lower_map[clean.lower()])
            continue
        if raw_name.lower() in bundled_meta_map:
            if track_mod is not None:
                track_mod(bundled_meta_map[raw_name.lower()])
            new_mod_names.append(bundled_meta_map[raw_name.lower()])
            continue
        dest = staging_path / clean
        if dest.exists():
            _shutil.rmtree(dest, ignore_errors=True)
        try:
            clone_tree_hardlinked(src_folder, dest)
        except Exception:
            _shutil.rmtree(dest, ignore_errors=True)
            raise
        cp = _cpi.ConfigParser()
        general = {"modname": raw_name, "installationfile": raw_name,
                   "fromCollection": slug, "fromCollectionBundled": "true"}
        if rev_str:
            general["fromCollectionRevision"] = rev_str
        _opt, _ph, _install_type = bundle_flags.get(
            raw_name.lower(), (False, 0, ""))
        if _opt:
            general["collectionOptional"] = "true"
        if _ph:
            general["collectionPhase"] = str(_ph)
        if _install_type:
            general["collectionInstallType"] = _install_type
            if _install_type.lower() == "dinput":
                general["rootFolder"] = "true"
        cp["General"] = general
        try:
            meta_path = dest / "meta.ini"
            if meta_path.exists() or meta_path.is_symlink():
                meta_path.unlink()
            with open(meta_path, "w", encoding="utf-8") as mf:
                cp.write(mf)
        except Exception:
            pass
        if track_mod is not None:
            track_mod(clean)
        new_mod_names.append(clean)
        log(f"Collection bundled-cache: installed '{raw_name}' → '{clean}'")
    if new_mod_names and modlist_path.is_file():
        try:
            existing = read_modlist(modlist_path)
            existing_lower = {e.name.lower() for e in existing}
            prepend = [ModEntry(name=n, enabled=True, locked=False)
                       for n in new_mod_names if n.lower() not in existing_lower]
            if prepend:
                write_modlist(modlist_path, prepend + existing)
                log(f"Collection bundled-cache: prepended {len(prepend)} bundled mod(s)")
        except Exception as exc:
            log(f"Collection bundled-cache: modlist update failed: {exc}")
    return new_mod_names


def _apply_collection_binary_patches(archive_root, collection_schema, staging_path,
                                     install_results, collection_slug,
                                     revision_number, log, *, game, profile_dir,
                                     error_sink=None, allowed_folders=None):
    from Utils.collections.patches import apply_collection_patches
    from Utils.deployment.shared import expand_separator_raw_deploy
    from Utils.filegraph.constants import ROOT_FOLDER_NAME
    from Utils.filegraph.paths import mod_strip_args
    from Utils.profiles.state import read_mod_strip_prefixes, read_separator_deploy_paths

    staging_lower = ({p.name.lower(): p.name for p in staging_path.iterdir() if p.is_dir()}
                     if staging_path.exists() else {})
    protected = set()
    per_mod_strips = read_mod_strip_prefixes(profile_dir)
    separators = read_separator_deploy_paths(profile_dir)
    raw_mods = expand_separator_raw_deploy(
        separators, read_modlist(profile_dir / "modlist.txt")) if separators else set()
    game_prefixes = getattr(game, "mod_folder_strip_prefixes", None)

    def _strip_rules_for(folder, root_mod):
        if folder == ROOT_FOLDER_NAME or folder in raw_mods:
            return frozenset(), []
        return mod_strip_args(folder, None if root_mod else game_prefixes, per_mod_strips)

    def _folder_for(schema_entry):
        src = schema_entry.get("source") or {}
        fid = src.get("fileId")
        if fid is not None:
            folder = install_results.get(int(fid))
            if folder:
                if allowed_folders is None or folder in allowed_folders:
                    return folder
                protected.add(folder)
                return None
        schema_name = schema_entry.get("name") or ""
        if schema_name:
            folder = staging_lower.get(schema_name.lower())
            if folder and allowed_folders is not None and folder not in allowed_folders:
                protected.add(folder)
                return None
            return folder
        return None

    slug = (collection_slug or "").strip()
    rev_str = str(int(revision_number)) if revision_number is not None else None
    result = apply_collection_patches(
        archive_root=archive_root, collection_schema=collection_schema,
        staging_path=staging_path, mod_folder_for=_folder_for, log_fn=log,
        collection_slug=slug, collection_revision=rev_str, strip_rules_for=_strip_rules_for)
    if protected:
        message = ("Collection patches skipped for protected existing mods: "
                   + ", ".join(sorted(protected)))
        if error_sink is not None:
            error_sink.append(message)
        log(message)
    if error_sink is not None and (result.crc_mismatch or result.missing_diff or result.missing_target or result.failed):
        error_sink.append("Collection binary patches did not all apply")
    if (result.applied or result.crc_mismatch or result.missing_diff
            or result.missing_target or result.failed):
        log(f"Collection patches: applied={result.applied}, "
            f"crc_mismatch={result.crc_mismatch}, missing_diff={result.missing_diff}, "
            f"missing_target={result.missing_target}, failed={result.failed}")


def _apply_collection_ini_tweaks(archive_root, profile_dir, game, log):
    from Utils.collections.ini_tweaks import GAME_INI_TARGETS, apply_collection_ini_tweaks
    if not (archive_root / "INI Tweaks").is_dir():
        return
    try:
        from Games.Bethesda.bethesda_ini import _read_ini_key, _set_ini_key
    except Exception as exc:
        log(f"Collection INI tweaks: INI helpers unavailable ({exc}) - skipped")
        raise
    prefix_ini_dir = None
    get_mygames = getattr(game, "_mygames_path", None)
    if callable(get_mygames):
        try:
            prefix_ini_dir = get_mygames()
        except Exception:
            prefix_ini_dir = None
    game_name = getattr(game, "name", "") or ""
    allowed_targets = GAME_INI_TARGETS.get(game_name)
    ini_target_dir = profile_dir
    profile_name = profile_dir.name
    get_ini_dir = getattr(game, "_profile_ini_dir", None)
    if callable(get_ini_dir):
        try:
            ini_target_dir = get_ini_dir(profile_name)
            ini_target_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            log(f"Collection INI tweaks: could not resolve profile 'ini files' "
                f"folder ({exc}) - using profile root")
            ini_target_dir = profile_dir
    if not getattr(game, "profile_ini_files", False):
        try:
            game.set_profile_ini_files(True)
            log("Collection INI tweaks: enabled profile-specific INI files")
        except Exception as exc:
            log(f"Collection INI tweaks: could not enable profile INI files ({exc})")
            raise
    result = apply_collection_ini_tweaks(
        archive_root=archive_root, profile_dir=ini_target_dir,
        prefix_ini_dir=prefix_ini_dir, set_ini_key=_set_ini_key,
        read_ini_key=_read_ini_key, log_fn=log, allowed_targets=allowed_targets,
        game_root=game.get_game_path())
    if result.files_processed or result.skipped:
        log(f"Collection INI tweaks: files={result.files_processed}, "
            f"added={result.keys_added}, changed={result.keys_changed}, "
            f"unchanged={result.keys_unchanged}, skipped={result.skipped}")


def _run_step3b(game, api, profile_dir, staging_path, collection_schema,
                download_link_path, collection_slug, revision_number,
                install_results, log, *, local_bundle_zip="",
                archive_root=None, error_sink=None, track_mod=None,
                install_bundled=True, allowed_patch_folders=None
                ) -> "tuple[list[str], dict | None]":
    """Install bundled folders + apply binary patches + INI tweaks from the cached
    collection archive. Runs after modlist is written, before LOOT. Returns
    ``(bundled_folders, amethyst_state)``: the bundled staging folders (the
    caller must add them to the mod index) and the archive's ``Amethyst/``
    profile-fidelity data (None when absent - Vortex-authored collections).

    A local ``.amethyst`` import has no cached collection archive - its binary
    patches come out of the bundle zip itself (*local_bundle_zip*); the zip's
    bundled mods/profile files are handled by the caller afterwards."""
    import shutil as _shutil
    owns_archive_root = archive_root is None
    if archive_root is None:
        archive_root = _ensure_collection_archive_extracted(
            game, api, collection_slug, revision_number,
            download_link_path or "", log)
    if archive_root is None and local_bundle_zip:
        archive_root = _extract_local_bundle_patches(
            game, local_bundle_zip, log)
    if archive_root is None:
        if error_sink is not None and ((download_link_path and not local_bundle_zip)
                                      or any(mod.get("patches") for mod in collection_schema.get("mods", []))):
            error_sink.append("Collection setup archive unavailable")
        return [], None
    modlist_path = profile_dir / "modlist.txt"
    bundled: list[str] = []
    amethyst_state = None
    try:
        if install_bundled:
            try:
                bundled = _install_bundled_from_extracted(
                    archive_root, modlist_path, staging_path, collection_slug,
                    revision_number, log, track_mod=track_mod) or []
            except Exception as exc:
                if error_sink is not None:
                    error_sink.append(f"bundled: {exc}")
                log(f"Collection install: bundled step failed: {exc}")
        try:
            _apply_collection_binary_patches(
                archive_root, collection_schema, staging_path, install_results,
                collection_slug, revision_number, log, game=game, profile_dir=profile_dir,
                error_sink=error_sink,
                allowed_folders=allowed_patch_folders)
        except Exception as exc:
            if error_sink is not None:
                error_sink.append(f"patches: {exc}")
            log(f"Collection install: patches step failed: {exc}")
        try:
            _apply_collection_ini_tweaks(archive_root, profile_dir, game, log)
        except Exception as exc:
            if error_sink is not None:
                error_sink.append(f"INI tweaks: {exc}")
            log(f"Collection install: INI tweaks step failed: {exc}")
        try:
            amethyst_state = _read_amethyst_export_data(archive_root, log)
        except Exception as exc:
            if error_sink is not None:
                error_sink.append(f"Amethyst state read: {exc}")
            log(f"Collection install: Amethyst state read failed: {exc}")
    finally:
        if owns_archive_root:
            _shutil.rmtree(archive_root, ignore_errors=True)
    return bundled, amethyst_state


# ---------------------------------------------------------------------------
# Append reconcile.
# ---------------------------------------------------------------------------
def _append_reconcile_modlist(modlist_path, install_order, pre_existing, log):
    """Place new mods first and restore every existing row's order and state."""
    from Utils.mods.modlist import modlist_lock
    with modlist_lock(modlist_path):
        existing = read_modlist(modlist_path)
        current = {e.name: e for e in existing}
        original_names = {e.name for e in pre_existing}
        ordered_new = []
        placed = set()
        for _, folder in sorted(install_order, key=lambda item: item[0]):
            key = folder
            if key not in original_names and key not in placed and key in current:
                ordered_new.append(current[key])
                placed.add(key)
        other_new = [e for e in existing if e.name not in original_names
                     and e.name not in placed]
        kept = [ModEntry(e.name, e.enabled, e.locked, e.is_separator)
                for e in pre_existing if e.name in current]
        write_modlist(modlist_path, ordered_new + other_new + kept)
    log(f"Collection append: placed {len(ordered_new) + len(other_new)} new mod(s), "
        f"preserved {len(kept)} existing entrie(s)")


def _reconcile_update_modlist(modlist_path, install_order, update_context, log,
                              staging_path=None):
    """Insert newly installed mods without changing existing order or state.

    New mods are inserted beside schema neighbours. Existing rows keep their
    positions and enabled states across updates and reinstalls."""
    snapshot: "list[ModEntry]" = list(update_context.get("snapshot") or [])
    current = read_modlist(modlist_path)
    current_names = {e.name.casefold() for e in current if not e.is_separator}
    if staging_path is not None:
        current_names.update(
            folder.casefold() for _, folder in install_order
            if (Path(staging_path) / folder).is_dir())
    enable_folders = update_context.get("enable_folders") or set()
    snapshot = [ModEntry(e.name, e.enabled or e.name.casefold() in enable_folders,
                         e.locked, e.is_separator)
                for e in snapshot if e.is_separator or e.name.casefold() in current_names]

    # Existing snapshot folder names (non-separator) - the mods staying put.
    snapshot_folder_lower: set[str] = {
        e.name.lower() for e in snapshot if not e.is_separator
    }
    new_states = update_context.get("new_state_by_folder") or {}

    # Partition install_order into "already in snapshot" (no-op, order preserved)
    # vs "new" (need insertion).
    new_folders: "list[tuple[int, str]]" = [
        (pos, folder) for pos, folder in install_order
        if folder.lower() not in snapshot_folder_lower
        and folder.lower() in current_names
    ]

    # Split new folders by whether they have a defined schema position.
    unplaced: "list[str]" = []
    placeable: "list[tuple[int, str]]" = []
    for pos, folder in new_folders:
        if pos < 0:
            unplaced.append(folder)
        else:
            placeable.append((pos, folder))
    placeable.sort(key=lambda x: x[0])

    installed_names = {folder.casefold() for _, folder in install_order}
    snapshot_names = {e.name.casefold() for e in snapshot}
    other_new = [e for e in current if e.name.casefold() not in snapshot_names
                 and (e.is_separator or e.name.casefold() not in installed_names)]
    result: list = other_new + snapshot
    sorted_io = sorted(install_order, key=lambda x: x[0])

    def _find_result_index(folder_lower: str) -> int:
        for i, e in enumerate(result):
            if not e.is_separator and e.name.lower() == folder_lower:
                return i
        return -1

    for pos, folder in placeable:
        # Right neighbour: first folder in sorted_io with pos > this pos that is
        # currently present in result (and not this same folder).
        insert_idx = None
        for npos, nfolder in sorted_io:
            if npos <= pos or nfolder == folder:
                continue
            idx = _find_result_index(nfolder.lower())
            if idx >= 0:
                insert_idx = idx
                break
        if insert_idx is None:
            # Left neighbour: last folder with pos < this pos in result.
            left_candidates = [
                (npos, nfolder) for npos, nfolder in sorted_io
                if npos < pos and nfolder != folder
            ]
            for npos, nfolder in sorted(left_candidates, key=lambda x: -x[0]):
                idx = _find_result_index(nfolder.lower())
                if idx >= 0:
                    insert_idx = idx + 1
                    break
        if insert_idx is None:
            insert_idx = 0
        enabled, locked = new_states.get(folder.casefold(), (True, False))
        enabled = enabled or folder.casefold() in enable_folders
        result.insert(insert_idx, ModEntry(name=folder, enabled=enabled, locked=locked))

    # Unplaced (no schema position) go at the very top.
    for folder in reversed(unplaced):
        enabled, locked = new_states.get(folder.casefold(), (True, False))
        enabled = enabled or folder.casefold() in enable_folders
        result.insert(0, ModEntry(name=folder, enabled=enabled, locked=locked))

    write_modlist(modlist_path, result)
    log(f"Collection install: reconciled existing modlist.txt "
        f"({len(snapshot)} preserved, {len(placeable)} inserted, "
        f"{len(unplaced)} unplaced at top)")
