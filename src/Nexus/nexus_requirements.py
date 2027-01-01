"""
nexus_requirements.py
Check installed Nexus mods for missing requirements (dependencies).

Workflow:
  1. Scan ``meta.ini`` files in the staging root to find mods with Nexus IDs.
  2. Build a set of all installed Nexus mod IDs.
  3. For each installed mod, query the Nexus GraphQL API for its listed
     requirements.
  4. Cross-reference required mod IDs against the installed set.
  5. Return a mapping of mod names → list of missing requirements.

Usage::

    from Nexus.nexus_requirements import check_missing_requirements

    missing = check_missing_requirements(api, staging_root, "skyrimspecialedition")
    for mod_name, reqs in missing.items():
        print(f"{mod_name} is missing: {[r.mod_name for r in reqs]}")
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

# Game scope: None = apply to all games; str = Nexus game domain (e.g. "fallout4", "skyrimspecialedition")
GameScope = Optional[str]

if TYPE_CHECKING:
    from Nexus.nexus_api import NexusAPI, NexusModRequirement, NexusModUpdateInfo
    from Nexus.nexus_file_requirements import FileLevelLookup
from Nexus.nexus_meta import (
    NexusModMeta, normalise_game_domain, parse_req_pairs, scan_installed_mods,
    read_meta, set_meta_keys, write_meta)
from Utils.config_paths import get_requirement_external_tool_mod_ids_path
from Utils.ca_bundle import resolve_ca_bundle
from Utils.diagnostics.crash_reports import (
    mark_reporting_stage, operation_details, record_reporting_warning, reporting_operation, reporting_snapshot,
)
from Utils.mods.metadata import meta_file_lock

ProgressCallback = Callable[[str], None]

# Remote list of mod IDs to treat as external tools (script extenders, xEdit, etc.).
# Fetched on each requirement check; new IDs are merged into the local cache.
REQUIREMENT_FILTER_URL = (
    "https://raw.githubusercontent.com/ChrisDKN/Amethyst-Mod-Manager/main/src/Nexus/updatefilter.txt"
)
_FETCH_TIMEOUT = 10
# How long a check waits for a background filter fetch before using local rules.
_FILTER_WAIT = 2.0

# Requirements a game satisfies with something outside the mod list, such as
# a native Linux script extender standing in for a Windows one:
# {game domain: callable returning the Nexus mod ids it provides}.
_EXTERNAL_PROVIDERS: dict[str, Callable[[], "set[int]"]] = {}
_EXTERNAL_PROVIDER_NAME = "<installed outside the mod list>"


def register_external_provider(game_domain: str,
                               provider: Callable[[], "set[int]"]) -> None:
    """Count *provider*'s mod ids as installed for *game_domain*."""
    _EXTERNAL_PROVIDERS[normalise_game_domain(game_domain)] = provider


def externally_provided(game_domain: str) -> "set[int]":
    provider = _EXTERNAL_PROVIDERS.get(normalise_game_domain(game_domain))
    if provider is None:
        return set()
    try:
        return set(provider())
    except Exception:
        return set()


@dataclass
class MissingRequirementInfo:
    """Info about a mod that has missing requirements."""
    mod_name: str                                     # local folder name
    mod_id: int
    missing: list[NexusModRequirement] = field(default_factory=list)


def _parse_filter_text(
    text: str,
) -> tuple[
    set[tuple[GameScope, int]],
    dict[tuple[GameScope, int], set[int]],
    dict[tuple[GameScope, int], tuple[int, str]],
]:
    """
    Parse filter file: one entry per line. Skip empty lines and # comments.

    Optional game prefix: "game_domain:..." applies the rule only to that game.
    No prefix applies to all games (backward compatible).

    Lines:
      - "12345"              -> external for all games (never flag 12345).
      - "fallout4:42147"     -> external only for Fallout 4 (F4SE).
      - "33746#92109"        -> alternative for all games.
      - "skyrimspecialedition:33746#92109" -> alternative only for Skyrim SE.
      - "60033>133232|Pandora Behaviour Engine+" -> substitution: wherever a mod
        requires 60033 (Nemesis), report 133232 (Pandora) instead. The "|name"
        half is optional and only supplies the display name written to meta.ini.

    Returns (external_set, alternatives_dict, substitutions_dict).
    external_set contains (game_scope, mod_id); alternatives and substitutions
    are keyed on (game_scope, req_id).
    """
    external: set[tuple[GameScope, int]] = set()
    alternatives: dict[tuple[GameScope, int], set[int]] = {}
    substitutions: dict[tuple[GameScope, int], tuple[int, str]] = {}
    for line in text.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        # Optional "game_domain:" prefix (first colon only)
        scope: GameScope = None
        rest = raw
        if ":" in raw:
            before, _, after = raw.partition(":")
            if before.strip() and after.strip():
                scope = before.strip().lower()
                rest = after.strip()
        if ">" in rest:
            src_part, _, dst_part = rest.partition(">")
            dst_id_part, _, dst_name = dst_part.partition("|")
            try:
                src_id = int(src_part.strip())
                dst_id = int(dst_id_part.strip())
            except ValueError:
                continue
            if src_id <= 0 or dst_id <= 0 or src_id == dst_id:
                continue
            substitutions[(scope, src_id)] = (dst_id, dst_name.strip())
        elif "#" in rest:
            part0, _, part1 = rest.partition("#")
            try:
                req_id = int(part0.strip())
                alt_id = int(part1.strip())
                key = (scope, req_id)
                alternatives.setdefault(key, set()).add(alt_id)
            except ValueError:
                continue
        else:
            try:
                external.add((scope, int(rest)))
            except ValueError:
                continue
    return external, alternatives, substitutions


def _filter_content_lines(text: str) -> list[str]:
    """Return list of stripped non-empty, non-comment lines (for merge comparison)."""
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def bundled_filter_text() -> str:
    """The copy of ``updatefilter.txt`` shipped next to this module.

    The remote list is fetched from the repo's ``main`` branch, so without this
    a rule added to the packaged file would do nothing until it was merged and
    re-downloaded - the app would ignore its own bundled list.
    """
    try:
        return (Path(__file__).resolve().parent / "updatefilter.txt").read_text(
            encoding="utf-8")
    except OSError:
        return ""


def _load_requirement_filter() -> tuple[
    set[tuple[GameScope, int]],
    dict[tuple[GameScope, int], set[int]],
    dict[tuple[GameScope, int], tuple[int, str]],
]:
    """
    Load external-tool IDs, alternatives and substitutions from the three
    sources: the list bundled with the app, the local cache, and GitHub.

    Returns (external_set, alternatives_dict, substitutions_dict) with
    game-scoped keys so e.g. 42147 can be external for Fallout 4 only, not for
    Skyrim. No prefix = all games. New bundled/remote lines are appended to the
    cache, which keeps the user's own additions.
    """
    cache_path = get_requirement_external_tool_mod_ids_path()
    cache_text = ""
    if cache_path.exists():
        try:
            cache_text = cache_path.read_text(encoding="utf-8")
        except OSError:
            pass

    cache_external, cache_alternatives, cache_subs = _parse_filter_text(cache_text)
    cache_line_set = set(_filter_content_lines(cache_text))

    bundled_text = bundled_filter_text()
    bundled_external, bundled_alternatives, bundled_subs = _parse_filter_text(bundled_text)

    remote_text = ""
    try:
        import requests
        resp = requests.get(REQUIREMENT_FILTER_URL, timeout=_FETCH_TIMEOUT, verify=resolve_ca_bundle() or True)
        if resp.ok:
            remote_text = resp.text
    except Exception:
        pass

    remote_external, remote_alternatives, remote_subs = _parse_filter_text(remote_text)

    # Merge: union of externals; for alternatives, union sets per key
    merged_external = cache_external | bundled_external | remote_external
    merged_alternatives: dict[tuple[GameScope, int], set[int]] = {}
    for key in set(cache_alternatives) | set(bundled_alternatives) | set(remote_alternatives):
        merged_alternatives[key] = (cache_alternatives.get(key, set())
                                    | bundled_alternatives.get(key, set())
                                    | remote_alternatives.get(key, set()))
    # Substitutions can't be unioned (one target per requirement) - the local
    # cache wins, so a hand-edited redirect isn't overridden by the shipped or
    # remote list.
    merged_subs = {**bundled_subs, **remote_subs, **cache_subs}

    # Append new bundled/remote lines to the cache (keeps user additions).
    new_lines = [line for line in
                 _filter_content_lines(bundled_text) + _filter_content_lines(remote_text)
                 if line not in cache_line_set]
    if new_lines:
        try:
            with cache_path.open("a", encoding="utf-8") as f:
                if cache_path.stat().st_size > 0:
                    f.write("\n")
                for line in dict.fromkeys(new_lines):
                    f.write(line + "\n")
        except OSError:
            pass

    return merged_external, merged_alternatives, merged_subs


# Local rules are shared by UI reads without contacting GitHub.
_LOCAL_FILTER_CACHE = None


def load_local_requirement_filter():
    global _LOCAL_FILTER_CACHE
    path = get_requirement_external_tool_mod_ids_path()
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(path), 0, 0)
    if _LOCAL_FILTER_CACHE is None or _LOCAL_FILTER_CACHE[0] != key:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        external, alternatives, subs = _parse_filter_text(bundled_filter_text())
        cached_external, cached_alternatives, cached_subs = _parse_filter_text(text)
        external |= cached_external
        for identity, ids in cached_alternatives.items():
            alternatives.setdefault(identity, set()).update(ids)
        rules = external, alternatives, {**subs, **cached_subs}
        _LOCAL_FILTER_CACHE = key, rules
    return _LOCAL_FILTER_CACHE[1]


def start_requirement_filter_fetch() -> Callable[[], tuple]:
    """Refresh the filter in the background; the getter uses local rules if GitHub is slow."""
    box = []
    thread = threading.Thread(target=lambda: box.append(_load_requirement_filter()),
                              daemon=True, name="requirement-filter")
    thread.start()

    def get():
        thread.join(_FILTER_WAIT)
        return box[0] if box else load_local_requirement_filter()

    return get


def load_requirement_substitutions(game_domain: str = "") -> dict[int, tuple[int, str]]:
    """{req_id: (replacement_id, replacement_name)} for *game_domain*, read from
    the bundled list + the local filter cache - no network, memoised on the
    cache file's mtime/size.

    For UI paths (modlist flags, Missing Requirements panel) that need to honour
    a substitution against meta.ini values stamped before the rule existed. The
    checkers use ``_load_requirement_filter`` instead, which also refreshes the
    cache from GitHub.
    """
    return _substitutions_for_game(game_domain, load_local_requirement_filter()[2])


class RequirementIndex:
    """Profile-local dependency graph; toggles visit only affected dependents."""

    def __init__(self, enabled_names=(), game_domain: str = ""):
        self.enabled = set(enabled_names)
        self.game_domain = normalise_game_domain(game_domain)
        self.metas: dict[str, NexusModMeta] = {}
        self.identities = {}
        self.installed = {}
        self.providers = {}
        self.dependents = {}
        self.requirements = {}
        self.ignored = {}
        self.missing = {}
        self._flagged = set()
        self.dirty = set()

    def refresh(self, metas: dict[str, NexusModMeta]):
        self.metas.update(metas)
        external, alternatives, substitutions = load_local_requirement_filter()
        self.identities = {}
        self.installed = {}
        self.providers = {}
        self.dependents = {}
        self.requirements = {}
        self.ignored = {}
        for name, meta in self.metas.items():
            domain = normalise_game_domain(meta.game_domain) or self.game_domain
            if meta.mod_id > 0:
                identity = domain, meta.mod_id
                self.identities[name] = identity
                self.installed.setdefault(identity, []).append(name)
                if name in self.enabled:
                    self.providers.setdefault(identity, set()).add(name)
            subs = _substitutions_for_game(domain, substitutions)
            self.ignored[name] = {
                subs.get(mid, (mid, label))[0]
                for mid, label in parse_req_pairs(meta.ignored_requirements)}
            reqs = {}
            for mid, label in parse_req_pairs(
                    meta.nexus_requirements or meta.missing_requirements):
                mid, replacement = subs.get(mid, (mid, ""))
                label = replacement or label
                if mid <= 0 or _is_external_for_game(domain, mid, external):
                    continue
                candidates = {(domain, mid)}
                for scope in (None, domain or None):
                    candidates.update((domain, alt) for alt in
                                      alternatives.get((scope, mid), ()))
                reqs[mid] = label, candidates
                for identity in candidates:
                    self.dependents.setdefault(identity, set()).add(name)
            self.requirements[name] = reqs
        for mid in externally_provided(self.game_domain):
            self.providers.setdefault((self.game_domain, mid), set()).add(
                _EXTERNAL_PROVIDER_NAME)
        self._recompute(self.metas)
        # Reconcile disk after a reload, including a superseded writer/profile.
        self.dirty.update(name for name, meta in self.metas.items()
                          if meta.nexus_requirements or meta.missing_requirements)

    def set_enabled(self, enabled_names):
        enabled = set(enabled_names)
        affected = set()
        for name in self.enabled ^ enabled:
            identity = self.identities.get(name)
            if identity is None:
                continue
            providers = self.providers.setdefault(identity, set())
            was_available = bool(providers)
            if name in enabled:
                providers.add(name)
            else:
                providers.discard(name)
            if was_available != bool(providers):
                affected.update(self.dependents.get(identity, ()))
        self.enabled = enabled
        self._recompute(affected)
        return affected

    def _recompute(self, names):
        for name in names:
            missing = [(mid, label) for mid, (label, candidates) in
                       self.requirements.get(name, {}).items()
                       if not any(self.providers.get(key) for key in candidates)]
            if self.missing.get(name) != missing:
                self.missing[name] = missing
                meta = self.metas[name]
                if missing or meta.missing_requirements or meta.nexus_requirements:
                    self.dirty.add(name)
            if any(mid not in self.ignored.get(name, ()) for mid, _ in missing):
                self._flagged.add(name)
            else:
                self._flagged.discard(name)

    def flagged(self, ignored_owners=()):
        return self._flagged.difference(ignored_owners)

    def take_writes(self):
        writes = []
        for name in self.dirty:
            meta = self.metas[name]
            missing = ";".join(f"{mid}:{label}" for mid, label in self.missing[name])
            writes.append((name, meta.nexus_requirements,
                           meta.missing_requirements, missing))
        self.dirty.clear()
        return writes

    @staticmethod
    def persist(staging, writes, is_current=lambda: True):
        from Nexus.nexus_meta import read_meta, set_meta_keys
        from Utils.mods.metadata import meta_file_lock

        for name, full, legacy, missing in writes:
            path = staging / name / "meta.ini"
            with meta_file_lock(path):
                if not is_current():
                    return
                meta = read_meta(path)
                promoted = full or legacy
                if meta.nexus_requirements not in (full, promoted):
                    continue
                if (not full and not meta.nexus_requirements
                        and meta.missing_requirements != legacy):
                    continue
                values = {}
                if not meta.nexus_requirements and promoted:
                    values["nexusRequirements"] = promoted
                if meta.missing_requirements != missing:
                    values["missingRequirements"] = missing
                if values:
                    set_meta_keys(path, values)


def _is_external_for_game(
    game_domain: str,
    mod_id: int,
    external_set: set[tuple[GameScope, int]],
) -> bool:
    """True if mod_id is treated as external (don't flag) for this game."""
    scope: GameScope = (game_domain.strip().lower() or None) if game_domain else None
    return (None, mod_id) in external_set or (scope, mod_id) in external_set


def _alternative_satisfied_for_game(
    game_domain: str,
    req_id: int,
    installed_mod_ids: set[int],
    alternatives_dict: dict[tuple[GameScope, int], set[int]],
) -> bool:
    """True if requirement req_id is satisfied by an alternative for this game."""
    scope: GameScope = (game_domain.strip().lower() or None) if game_domain else None
    for key in ((None, req_id), (scope, req_id)):
        if key in alternatives_dict and alternatives_dict[key] & installed_mod_ids:
            return True
    return False


def _substitutions_for_game(
    game_domain: str,
    substitutions: dict[tuple[GameScope, int], tuple[int, str]],
) -> dict[int, tuple[int, str]]:
    """Flatten the game-scoped substitution rules for one game: {req_id:
    (replacement_id, replacement_name)}. A game-scoped rule beats an all-games
    one for the same requirement."""
    scope: GameScope = (game_domain.strip().lower() or None) if game_domain else None
    flat: dict[int, tuple[int, str]] = {
        src: val for (sc, src), val in substitutions.items() if sc is None}
    if scope is not None:
        flat.update({src: val for (sc, src), val in substitutions.items()
                     if sc == scope})
    return flat


def substitute_requirements(
    reqs: list[NexusModRequirement],
    game_domain: str,
    substitutions: dict[tuple[GameScope, int], tuple[int, str]],
) -> list[NexusModRequirement]:
    """Rewrite requirements that have a replacement rule (e.g. Nemesis 60033 →
    Pandora 133232, since Nemesis doesn't run under Proton).

    Applied to the whole requirement pool before the installed/external filters,
    so the replacement is what gets satisfaction-checked, stored in meta.ini and
    offered for install. Substitution is single-hop (a rule whose target is
    itself a rule's source is not followed) and duplicates collapse, so a mod
    requiring both Nemesis and Pandora ends up with one Pandora entry.
    """
    flat = _substitutions_for_game(game_domain, substitutions)
    if not flat:
        return list(reqs)
    out: list[NexusModRequirement] = []
    seen: set[int] = set()
    for req in reqs:
        repl = flat.get(req.mod_id) if not req.is_external else None
        if repl is not None and req.mod_id > 0:
            new_id, new_name = repl
            # The old url points at the replaced mod's page - drop it so the
            # panel rebuilds it from the new id.
            req = replace(req, mod_id=new_id,
                          mod_name=new_name or req.mod_name or f"Mod {new_id}",
                          url="")
        if req.mod_id > 0:
            if req.mod_id in seen:
                continue
            seen.add(req.mod_id)
        out.append(req)
    return out


def _merge_reqs(
    mod_level: list[NexusModRequirement],
    file_level: list[NexusModRequirement],
) -> list[NexusModRequirement]:
    """Merge file-level missing requirements into mod-level ones (dedupe by mod_id)."""
    seen = {r.mod_id for r in mod_level}
    return mod_level + [r for r in file_level if r.mod_id not in seen]


def check_missing_requirements(
    api: NexusAPI,
    staging_root: Path,
    game_domain: str = "",
    progress_cb: Optional[ProgressCallback] = None,
    save_results: bool = True,
    enabled_only: Optional[set] = None,
) -> list[MissingRequirementInfo]:
    """Check requirements in separate Nexus-domain batches."""
    _log = progress_cb or (lambda m: None)
    installed = scan_installed_mods(staging_root)
    selected = [m for m in installed
                if enabled_only is None or m.mod_name in enabled_only]
    fallback = normalise_game_domain(game_domain)
    by_domain: dict[str, set[str]] = {}
    for meta in selected:
        domain = normalise_game_domain(meta.game_domain) or fallback
        if domain:
            by_domain.setdefault(domain, set()).add(meta.mod_name)
    if not by_domain:
        _log("No Nexus-sourced mods with a game domain found.")
        return []

    results: list[MissingRequirementInfo] = []
    for domain, names in by_domain.items():
        results.extend(_check_missing_requirements_one_domain(
            api, staging_root, game_domain=domain, progress_cb=progress_cb,
            save_results=save_results, enabled_only=names))
    return results


def _check_missing_requirements_one_domain(
    api: NexusAPI,
    staging_root: Path,
    game_domain: str = "",
    progress_cb: Optional[ProgressCallback] = None,
    save_results: bool = True,
    enabled_only: Optional[set] = None,
) -> list[MissingRequirementInfo]:
    """
    Check all Nexus-sourced mods under *staging_root* for missing requirements.

    For every mod that has a ``mod_id`` in its ``meta.ini``, we query the
    Nexus GraphQL API for that mod's listed requirements.  Any required
    mod ID not found among installed mods is flagged as missing.

    Parameters
    ----------
    api : NexusAPI
        Authenticated API client.
    staging_root : Path
        Root of the mod staging area (``game.get_mod_staging_path()``).
    game_domain : str
        The Nexus API game domain (e.g. ``"skyrimspecialedition"``).
    progress_cb : callable, optional
        Called with status strings for UI feedback.
    save_results : bool
        If True, write ``missingRequirements`` back to each mod's
        ``meta.ini`` so the UI can show warning flags without re-checking.

    Returns
    -------
    list[MissingRequirementInfo]
        Mods that have at least one missing requirement.
    """
    _log = progress_cb or (lambda m: None)

    # 1. Scan installed mods with Nexus metadata
    installed = scan_installed_mods(staging_root)
    if not installed:
        _log("No Nexus-sourced mods found.")
        return []

    wanted_domain = normalise_game_domain(game_domain)
    installed = [m for m in installed
                 if (normalise_game_domain(m.game_domain) or wanted_domain)
                 == wanted_domain]

    all_installed = installed
    if enabled_only is not None:
        installed = [m for m in installed if m.mod_name in enabled_only]

    checkable = [m for m in installed if m.mod_id > 0]
    if not checkable:
        _log("No mods with Nexus IDs to check requirements for.")
        return []

    # Determine the domain to use
    if not game_domain:
        game_domain = checkable[0].game_domain.strip().lower()
    if not game_domain:
        _log("No game domain available - cannot check requirements.")
        return []

    # 2. Build set of all installed Nexus mod IDs
    installed_mod_ids: set[int] = {
        m.mod_id for m in all_installed if m.mod_id > 0}
    installed_mod_ids |= externally_provided(game_domain)

    # External tools (never flag), requirement alternatives and requirement
    # substitutions; all three can be game-scoped
    external_set, alternatives_dict, substitutions = _load_requirement_filter()

    # Deduplicate by mod_id
    by_mod_id: dict[int, list[NexusModMeta]] = {}
    for meta in checkable:
        by_mod_id.setdefault(meta.mod_id, []).append(meta)

    _log(f"Checking requirements for {len(by_mod_id)} Nexus mod(s)...")

    # File-level requirements (v3 API) for all checkable mods, in one batch.
    # {} on kill switch or any v3 failure - mod-level results are unaffected.
    from Nexus.nexus_file_requirements import compute_file_level_all
    file_all = compute_file_level_all(api, checkable, game_domain, log=_log)

    results: list[MissingRequirementInfo] = []
    checked = 0
    total = len(by_mod_id)

    for mod_id, metas in by_mod_id.items():
        checked += 1
        representative = metas[0]

        # 3. Query requirements via GraphQL
        try:
            reqs = api.get_mod_requirements(game_domain, mod_id)
        except Exception as exc:
            _log(f"  [{checked}/{total}] {representative.mod_name}: "
                 f"could not fetch requirements ({exc})")
            continue

        reqs = _merge_reqs(list(reqs), file_all.get(mod_id, []))
        # Replacement rules (e.g. Nemesis → Pandora) applied first: the
        # replacement is what we satisfaction-check and store.
        reqs = substitute_requirements(reqs, game_domain, substitutions)

        # 4. Filter to Nexus-hosted requirements whose mod_id is not installed
        missing: list[NexusModRequirement] = []
        for req in reqs:
            if req.is_external:
                # External requirements (non-Nexus) - skip, we can't track them
                continue
            if req.mod_id <= 0:
                continue
            if _is_external_for_game(game_domain, req.mod_id, external_set):
                # External tools (script extenders, xEdit) - installed to game folder, not mod list
                continue
            if _alternative_satisfied_for_game(game_domain, req.mod_id, installed_mod_ids, alternatives_dict):
                # e.g. 33746#92109: requirement 33746 satisfied if 92109 (Open Animation Replacer) installed
                continue
            if req.mod_id not in installed_mod_ids:
                missing.append(req)

        full_str = ";".join(
            f"{0 if r.is_external else max(r.mod_id, 0)}:{(r.mod_name or '').replace(';', ',')}"
            for r in reqs)
        missing_str = ";".join(
            f"{r.mod_id}:{(r.mod_name or '').replace(';', ',')}" for r in missing)
        for meta in metas:
            if missing:
                info = MissingRequirementInfo(
                    mod_name=meta.mod_name,
                    mod_id=mod_id,
                    missing=missing,
                )
                results.append(info)
                names = ", ".join(r.mod_name for r in missing[:3])
                suffix = f" (+{len(missing) - 3} more)" if len(missing) > 3 else ""
                _log(f"  ⚠ {meta.mod_name}: missing {names}{suffix}")

            if save_results and (meta.missing_requirements != missing_str
                                 or meta.nexus_requirements != full_str):
                meta.missing_requirements = missing_str
                meta.nexus_requirements = full_str
                write_meta(staging_root / meta.mod_name / "meta.ini", meta)

        if checked % 10 == 0:
            _log(f"  Checked {checked}/{total} mods...")

    _log(f"Requirements check complete: {len(results)} mod(s) with missing dependencies.")
    return results


@reporting_operation("nexus_requirements")
def check_requirements_from_gql(
    gql_info: dict[int, NexusModUpdateInfo],
    all_installed: list,
    game_domain: str = "",
    staging_root: Path = Path(),
    progress_cb: Optional[ProgressCallback] = None,
    save_results: bool = True,
    enabled_only: Optional[set] = None,
    api: Optional[NexusAPI] = None,
    write_meta_cb: Optional[Callable[[Path, NexusModMeta], None]] = None,
    filter_cb: Optional[Callable[[], tuple]] = None,
    file_lookup_cb: Optional[Callable[[], FileLevelLookup]] = None,
) -> list[MissingRequirementInfo]:
    """
    Check for missing requirements using pre-fetched GraphQL data.

    Unlike ``check_missing_requirements``, this function reads mod-level
    requirements from *gql_info* which was already retrieved by the update
    checker's batch GraphQL call, so both checks share a single set of
    GraphQL requests.  When *api* is provided, file-level requirements are
    additionally fetched from the v3 API (one or two batched calls) and
    merged in.

    Parameters
    ----------
    gql_info :
        Mapping of mod_id → NexusModUpdateInfo as returned by
        ``NexusAPI.graphql_mod_update_info_batch``.  Each entry's
        ``requirements`` list is used directly.
    all_installed :
        Full list of all installed NexusModMeta objects (used to build the
        set of installed mod IDs for dependency resolution - includes both
        enabled and disabled mods).
    game_domain :
        Nexus game domain string (e.g. ``"skyrimspecialedition"``).
    staging_root :
        Root of the mod staging area.
    progress_cb :
        Called with status strings for UI feedback.
    save_results :
        If True, write ``missingRequirements`` back to each mod's
        ``meta.ini``.
    enabled_only :
        When provided, only mods whose folder name is in this set are
        checked.  All installed mod IDs are still used for dependency
        resolution regardless of this filter.
    api :
        Optional authenticated API client.  When provided, file-level
        requirements (Nexus v3 API) are checked and merged with the
        mod-level ones; when None, only mod-level requirements are checked.
    filter_cb, file_lookup_cb :
        Return a filter / file-level lookup the caller already started, in
        place of fetching them here.

    Returns
    -------
    list[MissingRequirementInfo]
    """
    _log = progress_cb or (lambda m: None)

    def save_check(meta, state, full=None, missing=None):
        if not save_results:
            return
        path = staging_root / meta.mod_name / "meta.ini"
        if write_meta_cb is not None:
            changes = {"requirements_state": state}
            if full is not None and (state == "ok" or not (
                    meta.nexus_requirements or meta.missing_requirements)):
                changes.update(nexus_requirements=full, missing_requirements=missing)
            if any(getattr(meta, key) != value for key, value in changes.items()):
                for key, value in changes.items():
                    setattr(meta, key, value)
                write_meta_cb(path, meta)
            return
        with meta_file_lock(path):
            current = read_meta(path)
            if (current.game_domain, current.mod_id, current.file_id, current.installed) != (
                    meta.game_domain, meta.mod_id, meta.file_id, meta.installed):
                return
            values = {}
            if current.requirements_state != state:
                values["requirementsState"] = state
            if full is not None and (state == "ok" or not (
                    current.nexus_requirements or current.missing_requirements)):
                if current.nexus_requirements != full:
                    values["nexusRequirements"] = full
                if current.missing_requirements != missing:
                    values["missingRequirements"] = missing
            if values:
                set_meta_keys(path, values)

    # Work within one Nexus game. The update checker calls this once per
    # domain, and the filter also protects direct callers from treating an
    # equal id in another game as an installed dependency.
    wanted_domain = normalise_game_domain(game_domain)
    domain_installed = [
        m for m in all_installed
        if (normalise_game_domain(getattr(m, "game_domain", ""))
            or wanted_domain) == wanted_domain
    ]

    mark_reporting_stage("check_mod_requirements")
    by_mod_id: dict[int, list[NexusModMeta]] = {}
    missing_ids, incomplete_ids = set(), set()
    for meta in domain_installed:
        if meta.mod_id <= 0 or (enabled_only is not None and meta.mod_name not in enabled_only):
            continue
        info = gql_info.get(meta.mod_id)
        if info is None or not info.requirements_complete:
            (missing_ids if info is None else incomplete_ids).add(meta.mod_id)
            _log(f"  {meta.mod_name}: could not fetch complete Nexus requirements.")
            save_check(meta, "failed")
            continue
        by_mod_id.setdefault(meta.mod_id, []).append(meta)
    lookup_incomplete = bool(missing_ids or incomplete_ids)
    operation_details(requested=len(by_mod_id) + len(missing_ids) + len(incomplete_ids),
                      returned=len(by_mod_id) + len(incomplete_ids), missing=len(missing_ids),
                      incomplete=len(incomplete_ids), endpoint_category="graphql",
                      game_domain=wanted_domain)
    if lookup_incomplete:
        for label, ids in (("missing", missing_ids), ("incomplete", incomplete_ids)):
            if ids:
                sample = ", ".join(map(str, sorted(ids)[:10]))
                record_reporting_warning(f"Nexus requirements warning: {label} mod IDs: {sample}")
    if not by_mod_id:
        if lookup_incomplete:
            from Utils.diagnostics.crash_reports import Failure, report_failure
            report_failure(Failure.NEXUS_REQUIREMENTS, reason="mod_lookup_incomplete")
        return []

    installed_mod_ids = {m.mod_id for m in domain_installed if m.mod_id > 0}
    installed_mod_ids |= externally_provided(wanted_domain)
    external_set, alternatives_dict, substitutions = (filter_cb or _load_requirement_filter)()

    file_all: dict[int, list[NexusModRequirement]] = {}
    file_failed: set[int] = set()
    if file_lookup_cb is not None:
        mark_reporting_stage("fetch_file_requirements")
        lookup = file_lookup_cb()
        lookup.replay(_log)
        file_all = lookup.requirements
        file_failed = lookup.failed_mod_ids & by_mod_id.keys()
    elif api is not None:
        mark_reporting_stage("fetch_file_requirements")
        from Nexus.nexus_file_requirements import compute_file_level_all
        file_all = compute_file_level_all(
            api, [meta for metas in by_mod_id.values() for meta in metas],
            game_domain, log=_log, failed_mod_ids=file_failed)
    if lookup_incomplete or file_failed:
        operation_details(failed_file_lookups=len(file_failed))
        from Utils.diagnostics.crash_reports import Failure, report_failure
        if file_failed:
            sample = ", ".join(map(str, sorted(file_failed)[:10]))
            record_reporting_warning(f"Nexus requirements warning: failed file lookup mod IDs: {sample}")
        report_failure(Failure.NEXUS_REQUIREMENTS,
                       reason="mod_lookup_incomplete" if lookup_incomplete else "file_lookup_incomplete",
                       stage="check_mod_requirements" if lookup_incomplete else "fetch_file_requirements",
                       **reporting_snapshot())

    results: list[MissingRequirementInfo] = []

    for mod_id, metas in by_mod_id.items():
        info = gql_info[mod_id]
        state = "failed" if mod_id in file_failed else "ok"

        # Full requirement pool: mod-level (GraphQL) + file-level (v3), deduped,
        # then rewritten through the replacement rules (e.g. Nemesis → Pandora)
        # so both the missing list and the stored full list name the mod we
        # actually want installed.
        reqs = _merge_reqs(list(info.requirements), file_all.get(mod_id, []))
        reqs = substitute_requirements(reqs, game_domain, substitutions)

        missing: list[NexusModRequirement] = []
        for req in reqs:
            if req.is_external:
                continue
            if req.mod_id <= 0:
                continue
            if _is_external_for_game(game_domain, req.mod_id, external_set):
                continue
            if _alternative_satisfied_for_game(game_domain, req.mod_id, installed_mod_ids, alternatives_dict):
                continue
            if req.mod_id not in installed_mod_ids:
                missing.append(req)

        # Full requirements list (installed or not) - powers View Requirements.
        # ';' in names would corrupt the pair format, swap for ','.
        full_str = ";".join(
            f"{0 if r.is_external else max(r.mod_id, 0)}:{(r.mod_name or '').replace(';', ',')}"
            for r in reqs
        )
        missing_str = ";".join(
            f"{r.mod_id}:{(r.mod_name or '').replace(';', ',')}" for r in missing)

        for meta in metas:
            if missing:
                info_result = MissingRequirementInfo(
                    mod_name=meta.mod_name,
                    mod_id=mod_id,
                    missing=missing,
                )
                results.append(info_result)
                names = ", ".join(r.mod_name for r in missing[:3])
                suffix = f" (+{len(missing) - 3} more)" if len(missing) > 3 else ""
                _log(f"  ⚠ {meta.mod_name}: missing {names}{suffix}")
            save_check(meta, state, full_str, missing_str)

    _log(f"Requirements check complete: {len(results)} mod(s) with missing dependencies.")
    return results
