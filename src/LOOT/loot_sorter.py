"""
loot_sorter.py
Sort a plugins.txt load order using libloot's masterlist-based sorting.

Usage:
    from LOOT.loot_sorter import sort_plugins, is_available

The sort_plugins() function takes the current plugin entries and game info,
feeds them through libloot's sorting algorithm, and returns the reordered
list with enabled/disabled state preserved.

Game support is driven by the game handler's properties:
  - loot_sort_enabled: bool       - whether LOOT sorting applies to this game
  - loot_game_type: str           - libloot GameType attribute name (e.g. 'SkyrimSE')
  - loot_masterlist_repo: str     - GitHub repo slug under github.com/loot/
                                    (e.g. 'skyrimse', 'fallout4'); used to build
                                    the masterlist URL keyed to the bundled
                                    libloot version.
  - loot_masterlist_url: str      - (legacy) full URL; used as a fallback if
                                    loot_masterlist_repo is not set.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import urllib.request
import urllib.error
from pathlib import Path
from dataclasses import dataclass, field

from Utils.atomic_write import write_atomic_text
from Utils.diagnostics.crash_reports import mark_reporting_stage

try:
    import loot
    _AVAILABLE = True
except ImportError as _exc:
    loot = None
    _AVAILABLE = False
    # A missing or ABI-mismatched extension disables LOOT sorting for the
    # whole session - record why instead of failing silently (e.g. a flatpak
    # runtime whose Python version has no matching loot.cpython-3XX .so).
    try:
        import sysconfig
        _tag = sysconfig.get_config_var("EXT_SUFFIX") or ""
        # The extension lives at the src/ root (top-level `import loot`);
        # also glob this dir to flag strays from the old LOOT/-local layout.
        _here = Path(__file__).parent
        _present = sorted(
            {p.name for d in (_here.parent, _here) for p in d.glob("loot.*.so")}
        )
        _IMPORT_DETAIL = (
            "LOOT: native extension failed to import - sorting disabled. "
            f"Interpreter needs 'loot{_tag}', found {_present or 'none'}. ({_exc})"
        )
    except Exception:
        _IMPORT_DETAIL = f"LOOT: native extension failed to import: {_exc}"
    # Best-effort: app_log drops messages until the GUI registers its sink,
    # so unavailable_reason() re-surfaces this when the user tries to sort.
    try:
        from Utils.app_log import app_log
        app_log(_IMPORT_DETAIL)
    except Exception:
        pass
else:
    _IMPORT_DETAIL = None

# Bundled masterlists shipped with the application (read-only in AppImage)
_BUNDLED_DATA_DIR = Path(__file__).parent / "data"

# User-writable masterlist directory - resolved lazily to avoid import-time side effects
_DATA_DIR: Path | None = None

# Re-download masterlists at most once per 24 hours (when libloot version
# is unchanged - a libloot version bump always forces a re-fetch).
_MASTERLIST_TTL_SECS = 86400

# Walk-down floor: don't probe branches older than this. v0.21 is the oldest
# masterlist branch any of our games currently use.
_BRANCH_FLOOR = (0, 21)

# Per-minor cap when walking back through a previous major (defensive only -
# real masterlist repos haven't crossed a 1.0 boundary).
_PREV_MAJOR_MINOR_CAP = 50

_BRANCH_CACHE_FILE = "masterlist_branches.json"


def _get_data_dir() -> Path:
    global _DATA_DIR
    if _DATA_DIR is None:
        from Utils.config_paths import get_loot_data_dir
        _DATA_DIR = get_loot_data_dir()
    return _DATA_DIR


PRELUDE_FILE = "masterlist_prelude.yaml"
# Prelude lives in github.com/loot/prelude - same per-libloot-version branch scheme.
_PRELUDE_REPO = "prelude"
_PRELUDE_FILENAME_IN_REPO = "prelude.yaml"


def _libloot_version_str() -> str:
    """e.g. '0.29.4'. Used as a cache invalidation key."""
    if not _AVAILABLE:
        return "unknown"
    try:
        return str(loot.libloot_version())
    except Exception:
        return f"{loot.LIBLOOT_VERSION_MAJOR}.{loot.LIBLOOT_VERSION_MINOR}.{loot.LIBLOOT_VERSION_PATCH}"


def _libloot_branch_target() -> tuple[int, int]:
    """Major/minor pair we'd like the masterlist branch to match.
    e.g. libloot 0.29.4 -> (0, 29) -> we look for branch 'v0.29'.
    """
    if not _AVAILABLE:
        return _BRANCH_FLOOR
    return (loot.LIBLOOT_VERSION_MAJOR, loot.LIBLOOT_VERSION_MINOR)


def _branch_label(major: int, minor: int) -> str:
    return f"v{major}.{minor}"


def _build_masterlist_url(repo: str, branch: str, filename: str = "masterlist.yaml") -> str:
    return f"https://raw.githubusercontent.com/loot/{repo}/{branch}/{filename}"


def _read_branch_cache() -> dict:
    path = _get_data_dir() / _BRANCH_CACHE_FILE
    if not path.is_file():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    # Invalidate cache if libloot version differs.
    if data.get("libloot_version") != _libloot_version_str():
        return {}
    return data


def _write_branch_cache(cache: dict) -> None:
    path = _get_data_dir() / _BRANCH_CACHE_FILE
    cache["libloot_version"] = _libloot_version_str()
    try:
        write_atomic_text(path, json.dumps(cache, indent=2))
    except Exception:
        pass


def _probe_url(url: str, timeout: float = 5.0) -> tuple[bool | None, str]:
    """Check whether *url* exists without downloading the whole file.

    Returns ``(True, "")`` for a successful response, ``(False, "")`` for a
    definitive 404, and ``(None, detail)`` for a network or server error.

    A ranged GET is used instead of HEAD because some proxies and content
    filters reject HEAD even though the subsequent download would work.  Only
    one byte is read before the response is closed.
    """
    try:
        req = urllib.request.Request(
            url,
            headers={
                "Range": "bytes=0-0",
                "User-Agent": "Amethyst-Mod-Manager",
            },
            method="GET",
        )
        from Utils.ca_bundle import get_ssl_context
        with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
            status = getattr(resp, "status", 200)
            if 200 <= status < 300:
                resp.read(1)
                return True, ""
            return None, f"HTTP {status}"
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False, ""
        return None, f"HTTP {e.code}: {e.reason}"
    except Exception as exc:
        return None, str(exc)


def _walk_down_branches(start: tuple[int, int]) -> list[tuple[int, int]]:
    """Yield (major, minor) pairs from start down to _BRANCH_FLOOR (inclusive)."""
    out: list[tuple[int, int]] = []
    major, minor = start
    floor_major, floor_minor = _BRANCH_FLOOR
    while True:
        if (major, minor) < (floor_major, floor_minor):
            break
        out.append((major, minor))
        if minor > 0:
            minor -= 1
        else:
            if major <= 0:
                break
            major -= 1
            minor = _PREV_MAJOR_MINOR_CAP
    return out


def _resolve_branch(
    repo: str,
    filename: str = "masterlist.yaml",
    log_fn=None,
) -> str | None:
    """Find the highest 'vMAJOR.MINOR' branch <= bundled libloot that contains
    the given file in `repo`. Cached per (libloot_version, repo, filename).
    Returns the branch label (e.g. 'v0.29') or None if nothing matched.
    """
    _log = log_fn or (lambda _: None)
    cache_key = f"{repo}::{filename}"
    cache = _read_branch_cache()
    branches = cache.get("branches") or {}
    if not isinstance(branches, dict):
        branches = {}

    # Older versions cached ``None`` after any failed probe, including DNS,
    # TLS and timeout errors.  Ignore those poisoned negative entries so an
    # existing install recovers automatically once connectivity returns.
    cached_branch = branches.get(cache_key)
    if isinstance(cached_branch, str) and cached_branch:
        return cached_branch
    branches.pop(cache_key, None)

    target = _libloot_branch_target()
    for major, minor in _walk_down_branches(target):
        branch = _branch_label(major, minor)
        url = _build_masterlist_url(repo, branch, filename)
        exists, error = _probe_url(url)
        if exists is None:
            _log(
                f"loot/{repo}: could not check {branch}: {error}. "
                "Branch discovery will be retried next time."
            )
            return None
        if exists:
            branches[cache_key] = branch
            cache["branches"] = branches
            _write_branch_cache(cache)
            if (major, minor) != target:
                _log(
                    f"loot/{repo}: no {_branch_label(*target)} branch - "
                    f"falling back to {branch}."
                )
            return branch

    # Do not negatively cache this result.  Apart from allowing newly-created
    # upstream branches to be discovered, this ensures an ambiguous transport
    # failure can never permanently disable LOOT for the current libloot
    # version.
    _log(f"loot/{repo}: no compatible masterlist branch found.")
    return None


def masterlist_url_for_repo(repo: str, log_fn=None) -> str:
    """Build the masterlist URL for `loot/<repo>` matching the bundled libloot
    version, walking down to the most recent available branch if the exact
    version branch doesn't exist. Returns an empty string if none found.
    """
    if not repo:
        return ""
    branch = _resolve_branch(repo, "masterlist.yaml", log_fn=log_fn)
    if not branch:
        return ""
    return _build_masterlist_url(repo, branch, "masterlist.yaml")


def prelude_url(log_fn=None) -> str:
    """URL for the LOOT prelude.yaml matching the bundled libloot."""
    branch = _resolve_branch(_PRELUDE_REPO, _PRELUDE_FILENAME_IN_REPO, log_fn=log_fn)
    if not branch:
        return ""
    return _build_masterlist_url(_PRELUDE_REPO, branch, _PRELUDE_FILENAME_IN_REPO)


def _version_sidecar(dest: Path) -> Path:
    return dest.with_suffix(dest.suffix + ".libloot_version")


def _read_sidecar_version(dest: Path) -> str:
    sidecar = _version_sidecar(dest)
    if not sidecar.is_file():
        return ""
    try:
        return sidecar.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _write_sidecar_version(dest: Path) -> None:
    sidecar = _version_sidecar(dest)
    try:
        sidecar.write_text(_libloot_version_str(), encoding="utf-8")
    except Exception:
        pass


def _ensure_masterlist(
    filename: str,
    download_url: str = "",
    log_fn=None,
) -> None:
    """Ensure a masterlist exists in the config dir, fetching if stale.

    Resolution order:
      1. If libloot version changed since the cached file was written,
         force a re-download (the branch likely moved).
      2. If a cached file exists and is younger than _MASTERLIST_TTL_SECS, use it.
      3. Download from the provided URL.
         Falls back to the existing cached file if the download fails.
      4. If no URL or download fails and no cached file: copy from bundled data dir.
    """
    _log = log_fn or (lambda _: None)
    data_dir = _get_data_dir()
    dest = data_dir / filename

    current_version = _libloot_version_str()
    version_changed = (
        dest.is_file()
        and _read_sidecar_version(dest) != current_version
    )

    # Skip download if the cached file is fresh enough AND libloot version
    # hasn't changed since we last fetched it.
    if dest.is_file() and download_url and not version_changed:
        age = time.time() - dest.stat().st_mtime
        if age < _MASTERLIST_TTL_SECS:
            return

    # Try to download if a URL is provided
    if download_url:
        if version_changed:
            _log(f"libloot version changed - refreshing {filename}...")
        else:
            _log(f"Fetching latest {filename}...")
        try:
            # download_file writes to a .part temp then atomically renames.
            from Utils.ca_bundle import download_file
            download_file(download_url, dest)
            _write_sidecar_version(dest)
            _log(f"Updated {filename}.")
            return
        except Exception as exc:
            _log(f"Could not fetch {filename}: {exc} - using cached copy.")

    # Fall through: use cached file if it exists
    if dest.is_file():
        return

    # Last resort: copy from bundled data dir
    src = _BUNDLED_DATA_DIR / filename
    if src.is_file():
        shutil.copy2(src, dest)
        _write_sidecar_version(dest)
        _log(f"Copied bundled {filename} to config dir.")


def _masterlist_filename(game_type_attr: str, repo: str = "", url: str = "") -> str:
    if repo:
        identity = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:16]
        return f"masterlist_repo_{identity}.yaml"
    if url:
        identity = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        return f"masterlist_url_{identity}.yaml"
    return f"masterlist_{game_type_attr.lower()}.yaml"


def is_available() -> bool:
    """Return True if libloot is importable and ready to use."""
    return _AVAILABLE


def unavailable_reason() -> str | None:
    """Why the libloot extension failed to import, or None when available."""
    return _IMPORT_DETAIL


@dataclass
class SortResult:
    """Result of a LOOT sort operation."""
    sorted_names: list[str]
    moved_count: int
    warnings: list[str]
    # plugin name (original case) -> {
    #   "messages":        list[{"type","text"}],
    #   "requirements":    list[{"name","display_name","detail"}],
    #   "incompatibilities": list[{"name","display_name","detail","file_present"?}],
    #   "locations":       list[{"name","url"}],
    #   "dirty":           list[{"crc","itm","udr","nav","utility","detail"}],
    #   "clean":           list[{"crc","itm","udr","nav","utility","detail"}],
    #   "tags":            {"current":[...], "add":[...], "remove":[...]},
    # }
    # dirty/clean are CRC-filtered by libloot when conditions are evaluated.
    # Populated from evaluated masterlist/userlist metadata (conditions applied).
    plugin_info: dict[str, dict] = field(default_factory=dict)
    # General (masterlist-wide) messages: list[{"type","text"}].
    general_messages: list[dict] = field(default_factory=list)


_MESSAGE_TYPE_NAMES = {
    0: "say",
    1: "warn",
    2: "error",
}


class LootError(RuntimeError):
    pass


class LootUnavailableError(LootError):
    pass


class LootConfigurationError(LootError):
    pass


class LootMasterlistError(LootError):
    pass


class LootCycleError(LootError):
    pass


class LootPluginError(LootError):
    pass


def _msg_type_name(mt) -> str:
    """Map a libloot MessageType enum to a lowercase string."""
    try:
        return _MESSAGE_TYPE_NAMES.get(int(mt), "say")
    except (TypeError, ValueError):
        name = getattr(mt, "name", str(mt)).lower()
        if name in ("say", "warn", "error"):
            return name
        return "say"


def _extract_message_text(message, language: str = "en") -> str:
    """Pick the best-matching localised string out of a libloot Message."""
    contents = list(message.content) if message.content else []
    if not contents:
        return ""
    picked = None
    try:
        picked = loot.select_message_content(contents, language)
    except Exception:
        picked = None
    if picked is None:
        for c in contents:
            if getattr(c, "language", "") in (language, "en", ""):
                picked = c
                break
        if picked is None:
            picked = contents[0]
    return getattr(picked, "text", "") or ""


def _render_messages(msgs, language: str = "en") -> list[dict]:
    rendered: list[dict] = []
    for m in msgs or []:
        text = _extract_message_text(m, language)
        if not text:
            continue
        rendered.append({
            "type": _msg_type_name(m.message_type),
            "text": text,
        })
    return rendered


def _render_file_list(files, db=None) -> list[dict]:
    """Render requirements, or resolve file incompatibilities when db is given."""
    out: list[dict] = []
    for f in files or []:
        name = str(getattr(f, "name", "") or "")
        display = getattr(f, "display_name", "") or ""
        detail_msgs = getattr(f, "detail", None)
        # detail is a list[MessageContent] - pick best-match language.
        detail_text = ""
        if detail_msgs:
            try:
                picked = loot.select_message_content(list(detail_msgs), "en")
            except Exception:
                picked = None
            if picked is None and detail_msgs:
                picked = list(detail_msgs)[0]
            if picked is not None:
                detail_text = getattr(picked, "text", "") or ""
        info = {
            "name": name,
            "display_name": display or name,
            "detail": detail_text,
        }
        if db is not None:
            filename = f.name.as_str().replace("\\", "/")
            if not filename.lower().endswith(
                    (".esp", ".esm", ".esl", ".omwaddon", ".omwgame", ".omwscripts")):
                if not db.evaluate(f"file({json.dumps(filename, ensure_ascii=False)})"):
                    continue
                info["file_present"] = True
        out.append(info)
    return out


def _render_locations(locs) -> list[dict]:
    out: list[dict] = []
    for l in locs or []:
        name = getattr(l, "name", "") or ""
        url = getattr(l, "url", "") or ""
        if not url:
            continue
        out.append({"name": name or url, "url": url})
    return out


def _render_cleaning_data(entries, language: str = "en") -> list[dict]:
    """Render a libloot PluginCleaningData list (dirty / clean info).

    When metadata is fetched with evaluate_conditions=True, libloot already
    filters these against the installed plugin's CRC, so every entry here
    applies to the plugin's actual on-disk version.
    """
    out: list[dict] = []
    for d in entries or []:
        # detail is a list[MessageContent] - pick best-match language.
        detail_text = ""
        detail_msgs = getattr(d, "detail", None)
        if detail_msgs:
            try:
                picked = loot.select_message_content(list(detail_msgs), language)
            except Exception:
                picked = None
            if picked is None:
                picked = list(detail_msgs)[0]
            if picked is not None:
                detail_text = getattr(picked, "text", "") or ""
        out.append({
            "crc": getattr(d, "crc", 0),
            "itm": getattr(d, "itm_count", 0),
            "udr": getattr(d, "deleted_reference_count", 0),
            "nav": getattr(d, "deleted_navmesh_count", 0),
            "utility": getattr(d, "cleaning_utility", "") or "",
            "detail": detail_text,
        })
    return out


def _render_bash_tags(current, suggested) -> dict:
    """Merge a plugin's current (header) Bash Tags with masterlist suggestions.

    current   - iterable of tag-name strings from plugin.bash_tags()
    suggested - iterable of libloot Tag objects from evaluated metadata
                (each has .name and .is_addition).

    Returns {"current": [...], "add": [...], "remove": [...]} with empty lists
    omitted by the caller. Suggested additions already present in current are
    dropped so the UI only highlights tags the user would still need to add.
    """
    cur = sorted({str(t) for t in (current or []) if str(t)})
    cur_set = {c.lower() for c in cur}
    add: list[str] = []
    remove: list[str] = []
    for t in suggested or []:
        name = getattr(t, "name", "") or ""
        if not name:
            continue
        if getattr(t, "is_addition", True):
            if name.lower() not in cur_set:
                add.append(name)
        else:
            remove.append(name)
    out: dict = {}
    if cur:
        out["current"] = cur
    if add:
        out["add"] = sorted(set(add))
    if remove:
        out["remove"] = sorted(set(remove))
    return out


def _collect_plugin_info(
    db,
    plugin_names: list[str],
    game=None,
    language: str = "en",
    progress_fn=None,
) -> dict[str, dict]:
    """Collect evaluated masterlist/userlist metadata for each plugin.

    Returns a mapping of plugin name -> info dict (see SortResult.plugin_info).
    Only plugins that have at least one non-empty field are included.

    When `game` is provided (the libloot Game with plugins loaded),
    each plugin's current header Bash Tags are merged with the masterlist's
    suggested add/remove tags.
    """
    out: dict[str, dict] = {}
    for index, name in enumerate(plugin_names, 1):
        if progress_fn:
            progress_fn(f"Collecting metadata for plugin {index} of {len(plugin_names)}...")
        try:
            meta = db.plugin_metadata(name, True, True)
        except Exception:
            continue
        if meta is None:
            continue

        messages = _render_messages(meta.messages, language)
        requirements = _render_file_list(meta.requirements)
        incompatibilities = _render_file_list(meta.incompatibilities, db=db)
        locations = _render_locations(meta.locations)
        # dirty_info / clean_info are CRC-filtered by libloot when conditions
        # are evaluated, so they reflect the plugin's installed version.
        dirty = _render_cleaning_data(meta.dirty_info, language)
        clean = _render_cleaning_data(meta.clean_info, language)

        # Bash Tags: current (header) tags from the plugin object, merged with
        # the masterlist's suggested additions/removals.
        current_tags = []
        if game is not None:
            try:
                pl = game.plugin(name)
                if pl is not None:
                    current_tags = list(pl.bash_tags())
            except Exception:
                current_tags = []
        tags = _render_bash_tags(current_tags, meta.tags)

        if not (messages or requirements or incompatibilities or locations
                or dirty or clean or tags):
            continue

        info: dict = {}
        if messages:
            info["messages"] = messages
        if requirements:
            info["requirements"] = requirements
        if incompatibilities:
            info["incompatibilities"] = incompatibilities
        if locations:
            info["locations"] = locations
        if dirty:
            info["dirty"] = dirty
        if clean:
            info["clean"] = clean
        if tags:
            info["tags"] = tags
        out[name] = info
    return out


def _collect_general_messages(db, language: str = "en") -> list[dict]:
    gen = db.general_messages(True, True)
    out: list[dict] = []
    for m in gen or []:
        text = _extract_message_text(m, language)
        if not text:
            continue
        out.append({"type": _msg_type_name(m.message_type), "text": text})
    return out


def write_loot_info(
    profile_dir: Path,
    plugin_info: dict[str, dict],
    general_messages: list[dict],
    game_id: str = "",
) -> None:
    """Persist evaluated LOOT metadata to <profile_dir>/loot.json (atomic).

    Schema v3: plugin_info values are dicts {messages, requirements,
    incompatibilities, locations, dirty, clean, tags}. Fields are omitted when
    empty. dirty/clean are CRC-filtered PluginCleaningData lists (see
    _render_cleaning_data); tags merges header + masterlist Bash Tags (see
    _render_bash_tags).
    """
    profile_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 3,
        "generated_at": int(time.time()),
        "game_id": game_id,
        "general_messages": general_messages,
        "plugins": plugin_info,
    }
    write_atomic_text(profile_dir / "loot.json",
                      json.dumps(payload, indent=2, ensure_ascii=False))


def read_loot_info(profile_dir: Path) -> dict:
    """Read loot.json from a profile dir. Returns empty dict on any failure."""
    path = profile_dir / "loot.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_PLUGIN_MAGIC = (b"TES3", b"TES4")


def _is_valid_plugin_file(path: Path) -> bool:
    """True if the file looks like a parseable Bethesda plugin (size + magic)."""
    try:
        if path.stat().st_size < 24:
            return False
        with path.open("rb") as f:
            return f.read(4) in _PLUGIN_MAGIC
    except OSError:
        return False


def _scan_tree_for_plugins(
    root: Path,
    needed_lower: set[str],
    plugin_exts: set[str] | None = None,
) -> dict[str, Path]:
    """Walk a directory tree (depth-first) looking for files whose lowercase
    basename is in `needed_lower`.

    Returns a map of lowercase basename → first matching path, stopping the walk
    as soon as every needed name has been located. Uses os.scandir so directory
    entries are filtered without a stat per file - the bulk of mod data (meshes,
    textures, …) never gets stat'd, only candidate plugin files do.

    When `plugin_exts` is given (e.g. {".esp", ".esm", ".esl"}), matches are
    further restricted to those extensions; pass None to match by basename only.
    """
    if not needed_lower:
        return {}
    remaining = set(needed_lower)
    found: dict[str, Path] = {}
    stack: list[str] = [str(root)]
    while stack and remaining:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                    continue
            except OSError:
                continue
            name_lower = entry.name.lower()
            if name_lower not in remaining:
                continue
            if plugin_exts is not None:
                ext = name_lower.rsplit(".", 1)
                if len(ext) != 2 or ("." + ext[1]) not in plugin_exts:
                    continue
            found[name_lower] = Path(entry.path)
            remaining.discard(name_lower)
            if not remaining:
                break
    return found


def _find_plugin_paths(
    plugin_names: list[str],
    game_data_dir: Path,
    staging_root: Path | None,
    winner_paths: dict[str, Path] | None = None,
    game_type_attr: str = "",
) -> tuple[list[str], list[str]]:
    """
    Locate the winning plugin copies, with disk fallback for unmanaged files.

    Empty or malformed plugin files are skipped - libloot can hang or crash
    when handed a 0-byte or non-TES file.

    Returns:
        (found_paths, missing_names)
    """
    found: dict[str, str] = {}  # plugin name → absolute path
    # Track basenames already added to prevent duplicate filenames (libloot
    # requires every path to have a unique filename, case-insensitively).
    found_basenames: set[str] = set()
    names_lower = {n.lower(): n for n in plugin_names}

    def valid(path):
        if game_type_attr == "OpenMW" and path.suffix.lower() == ".omwscripts":
            return path.is_file()
        return _is_valid_plugin_file(path)

    for name_lower, path in (winner_paths or {}).items():
        orig = names_lower.get(name_lower.lower())
        if orig and valid(path):
            found_basenames.add(name_lower.lower())
            found[orig] = str(path)

    for directory in (game_data_dir.with_name(game_data_dir.name + "_Core"), game_data_dir):
        if not directory.is_dir():
            continue
        data_index: dict[str, str] = {}
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_file():
                        data_index.setdefault(entry.name.lower(), entry.name)
        except OSError:
            pass
        for name in plugin_names:
            low = name.lower()
            real = data_index.get(low)
            if real is None or low in found_basenames:
                continue
            full = directory / real
            if valid(full):
                found[name] = str(full)
                found_basenames.add(low)

    # Legacy callers without a snapshot can still resolve undeployed plugins.
    if winner_paths is None and staging_root and staging_root.is_dir():
        missing_lower = {n.lower() for n in plugin_names if n not in found}
        if missing_lower:
            for name_lower, path in _scan_tree_for_plugins(
                    staging_root, missing_lower).items():
                orig = names_lower.get(name_lower)
                if (orig and orig not in found
                        and name_lower not in found_basenames
                        and valid(path)):
                    found[orig] = str(path)
                    found_basenames.add(name_lower)

    # 3. For anything still missing, check the overwrite folder
    #    (staging_root's sibling: Profiles/<game>/overwrite/)
    if winner_paths is None and staging_root:
        overwrite_dir = staging_root.parent / "overwrite"
        if overwrite_dir.is_dir():
            missing_lower = {n.lower() for n in plugin_names if n not in found}
            if missing_lower:
                for name_lower, path in _scan_tree_for_plugins(
                        overwrite_dir, missing_lower).items():
                    orig = names_lower.get(name_lower)
                    if (orig and orig not in found
                            and name_lower not in found_basenames
                            and valid(path)):
                        found[orig] = str(path)
                        found_basenames.add(name_lower)

    found_paths = [found[n] for n in plugin_names if n in found]
    missing_names = [n for n in plugin_names if n not in found]
    return found_paths, missing_names


def sort_plugins(
    plugin_names: list[str],
    enabled_set: set[str],
    game_name: str,
    game_path: Path,
    staging_root: Path | None = None,
    log_fn=None,
    game_type_attr: str = "",
    game_id: str = "",
    masterlist_url: str = "",
    masterlist_repo: str = "",
    game_data_dir: Path | None = None,
    userlist_path: Path | None = None,
    plugin_winner_paths: dict[str, Path] | None = None,
    profile_sources=None,
    locked_positions: dict[str, int] | None = None,
    refresh_only: bool = False,
    cancelled=None,
) -> SortResult:
    """
    Sort plugins using libloot's masterlist rules.

    Args:
        plugin_names: Current plugin names in load order.
        enabled_set: Set of enabled plugin names, matched case-insensitively.
        game_name: Display name of the game (for log messages).
        game_path: Root install directory of the game.
        staging_root: Path to the mod staging directory (Profiles/<game>/mods/).
        log_fn: Optional callback for status messages.
        game_type_attr: libloot GameType attribute name (e.g. 'SkyrimSE').
                        Obtained from game.loot_game_type.
        profile_sources: Winning files from the selected Filegraph snapshot.
        locked_positions: Plugin names and their required zero-based positions.
        refresh_only: Perform the same metadata checks without sorting plugins.

    Returns:
        SortResult with the new order, count of moved plugins, and any warnings.

    Raises:
        RuntimeError: If libloot is not available or no masterlist is found.
    """
    def _log(message):
        if cancelled is not None and cancelled():
            raise RuntimeError("LOOT cancelled.")
        if log_fn is not None:
            log_fn(message)

    if cancelled is not None and cancelled():
        raise RuntimeError("LOOT cancelled.")
    if not _AVAILABLE:
        raise LootUnavailableError(
            "libloot is not available. "
            "Rebuild it with: ./LOOT/rebuild_libloot.sh"
        )

    # Deduplicate plugin_names case-insensitively: keep first occurrence of each
    # unique lowercase name. This prevents duplicate paths being generated when
    # the same plugin appears more than once with different capitalisation.
    seen_lower: set[str] = set()
    deduped: list[str] = []
    for n in plugin_names:
        nl = n.lower()
        if nl not in seen_lower:
            seen_lower.add(nl)
            deduped.append(n)
    plugin_names = deduped

    if not game_type_attr:
        raise LootConfigurationError(
            f"No LOOT game type configured for '{game_name}'. "
            "Set loot_game_type in the game's Python handler."
        )

    game_type = getattr(loot.GameType, game_type_attr, None)
    if game_type is None:
        raise LootConfigurationError(
            f"Unknown libloot GameType '{game_type_attr}' for '{game_name}'."
        )

    mark_reporting_stage("load_masterlists")
    ml_filename = _masterlist_filename(game_type_attr, masterlist_repo, masterlist_url)

    # Prefer the per-libloot-version branch resolver when a repo slug is set;
    # fall back to a legacy hardcoded URL if the game handler still passes one.
    effective_masterlist_url = (
        masterlist_url_for_repo(masterlist_repo, log_fn=_log)
        if masterlist_repo
        else masterlist_url
    )

    _ensure_masterlist(ml_filename, download_url=effective_masterlist_url, log_fn=_log)
    _ensure_masterlist(PRELUDE_FILE, download_url=prelude_url(log_fn=_log), log_fn=_log)

    loot_data_dir = _get_data_dir()
    masterlist_path = loot_data_dir / ml_filename
    prelude_path = loot_data_dir / PRELUDE_FILE

    if not masterlist_path.is_file():
        url_hint = (f"\nDownload from: {effective_masterlist_url}"
                    if effective_masterlist_url
                    else "\nDownload it from the LOOT GitHub repository.")
        raise LootMasterlistError(
            f"Masterlist not found: {masterlist_path}{url_hint}"
        )

    warnings: list[str] = []

    mark_reporting_stage("resolve_plugin_paths")
    effective_data_dir = game_data_dir if game_data_dir is not None else game_path / "Data"
    plugin_paths, missing = _find_plugin_paths(
        plugin_names, effective_data_dir, staging_root, plugin_winner_paths, game_type_attr)
    if missing:
        warnings.append(
            f"{len(missing)} plugin(s) not found on disk: {', '.join(missing[:5])}"
            + (f" ... and {len(missing)-5} more" if len(missing) > 5 else ""))
    missing_lower = {name.lower() for name in missing}
    sortable = [name for name in plugin_names if name.lower() not in missing_lower]

    from LOOT.game_view import GameView
    from LOOT.worker import LootWorker
    mark_reporting_stage("start_sort_worker")
    with LootWorker(_log, cancelled) as worker:
        mark_reporting_stage("build_game_view")
        view = GameView(worker.root, game_type_attr, game_path,
                        effective_data_dir, profile_sources)
        view.populate(None, plugin_names, plugin_paths)
        if game_type_attr == "OpenMW":
            view.write_config(view.root / "openmw.cfg", f"config={view.local}\n")
        view.track_source(masterlist_path)
        if prelude_path.is_file():
            view.track_source(prelude_path)
        else:
            warnings.append("Prelude file not found - sorting may be less accurate.")
        effective_userlist = None
        if userlist_path is not None and userlist_path.is_file():
            try:
                view.track_source(userlist_path)
                if userlist_path.read_text(encoding="utf-8").strip():
                    effective_userlist = str(userlist_path)
            except (ValueError, OSError) as e:
                raise LootConfigurationError(
                    f"Could not load userlist: {e}"
                ) from e
        _log("Initializing LOOT and loading metadata...")
        mark_reporting_stage("load_metadata")
        prepared = worker.call(
            "prepare", game_type=game_type_attr, game_root=str(view.root),
            local=str(view.local), masterlist=str(masterlist_path),
            prelude=str(prelude_path) if prelude_path.is_file() else None,
            userlist=effective_userlist, plugin_names=plugin_names,
            data_relative=view.data_relative)
        view.populate(None, plugin_names, plugin_paths, prepared["directories"])
        view.write_active_plugins(Path(prepared["active_path"]), plugin_names, enabled_set)
        mark_reporting_stage("sort_plugins")
        try:
            payload = worker.call(
                "sort", plugin_names=plugin_names, sortable=sortable,
                paths=[str(view.data / Path(path).name) for path in plugin_paths],
                locked_positions=locked_positions, refresh_only=refresh_only,
                enabled_set=sorted(enabled_set))
        except RuntimeError:
            if cancelled is None or not cancelled():
                view.check_sources()
            raise
        view.check_sources()
        result = SortResult(**payload)
        result.warnings[:0] = warnings
        _log(f"LOOT complete. {result.moved_count} plugin(s) changed position.")
        return result


def _load_plugins(game, paths, log_fn=None, progress_fn=None, enabled_set=None):
    skipped = []
    if game.game_type() in (loot.GameType.Morrowind, loot.GameType.OpenMW,
                            loot.GameType.Starfield):
        from graphlib import CycleError, TopologicalSorter

        by_name = {Path(path).name.lower(): path for path in paths}
        dependencies = {}
        try:
            for index, (name, path) in enumerate(by_name.items(), 1):
                game.load_plugin_headers([path])
                plugin = game.plugin(name)
                if plugin is None:
                    raise RuntimeError(f"LOOT could not load: {Path(path).name}")
                dependencies[name] = [m.lower() for m in plugin.masters()]
                if progress_fn:
                    progress_fn(f"Loaded header {index} of {len(by_name)} plugins...")
            ordered = list(TopologicalSorter(dependencies).static_order())
        except CycleError as exc:
            raise RuntimeError("LOOT found a cyclic master dependency.") from exc
        finally:
            game.clear_loaded_plugins()

        enabled = None if enabled_set is None else {name.lower() for name in enabled_set}
        unavailable = set()
        paths = []
        for name in ordered:
            if name not in by_name:
                unavailable.add(name)
                continue
            missing = [master for master in dependencies[name] if master in unavailable]
            if missing:
                filename = Path(by_name[name]).name
                if enabled is None or name in enabled:
                    raise LootPluginError(
                        f"Cannot sort {filename}: unavailable masters: {', '.join(missing)}.")
                unavailable.add(name)
                skipped.append(filename)
            else:
                paths.append(by_name[name])

    # Batch error logging can deadlock libloot's native threads on the Python GIL.
    for index, path in enumerate(paths, 1):
        game.load_plugins([path])
        if game.plugin(Path(path).name) is None:
            raise RuntimeError(f"LOOT could not load: {Path(path).name}")
        if progress_fn:
            progress_fn(f"Loaded plugin {index} of {len(paths)}...")
        if log_fn and index % 50 == 0:
            log_fn(f"Loaded {index} of {len(paths)} plugins...")
    return skipped


def _sort_game(game, plugin_names, sortable, paths, locked_positions=None,
               refresh_only=False, log_fn=None, progress_fn=None,
               enabled_set=None) -> SortResult:
    _log = log_fn or (lambda _: None)
    warnings = []
    db = game.database()
    game.load_current_load_order_state()
    if paths:
        _log(f"Loading {len(paths)} plugins and their archives...")
        skipped = _load_plugins(game, paths, _log, progress_fn, enabled_set)
        if skipped:
            skipped_lower = {name.lower() for name in skipped}
            sortable = [name for name in sortable if name.lower() not in skipped_lower]
            warning = ("Disabled plugins with unavailable masters were left in their saved "
                       "positions: " + ", ".join(skipped))
            warnings.append(warning)
            _log(warning)
    unloaded = [name for name in sortable if game.plugin(name) is None]
    if unloaded:
        raise RuntimeError(f"LOOT could not load: {', '.join(unloaded[:5])}")

    missing_lower = {name.lower() for name in plugin_names} - {name.lower() for name in sortable}
    sorted_names = list(plugin_names)
    if not refresh_only:
        _log(f"Sorting {len(sortable)} plugins...")
        if progress_fn:
            progress_fn(f"Sorting {len(sortable)} plugins...")
        try:
            ordered = game.sort_plugins(sortable)
            if (len(ordered) != len(sortable)
                    or {name.lower() for name in ordered}
                    != {name.lower() for name in sortable}):
                raise RuntimeError("LOOT returned a different plugin set; load order was not saved.")
            locked = {name.lower(): index for name, index in (locked_positions or {}).items()}
            for name, index in locked.items():
                if not 0 <= index < len(plugin_names) or plugin_names[index].lower() != name:
                    raise LootPluginError("Plugin locks changed before sorting. Run LOOT again.")
            pinned = set(locked) | missing_lower
            remaining = iter(name for name in ordered if name.lower() not in pinned)
            sorted_names = [name if name.lower() in pinned else next(remaining)
                            for name in plugin_names]
            if locked:
                loaded_order = [name for name in sorted_names if name.lower() not in missing_lower]
                if [n.lower() for n in loaded_order] == [n.lower() for n in ordered]:
                    validated = ordered
                else:
                    if progress_fn:
                        progress_fn("Checking locked plugin positions...")
                    validated = game.sort_plugins(loaded_order)
                if [n.lower() for n in validated] != [n.lower() for n in loaded_order]:
                    raise LootPluginError(
                        "Locked plugin positions conflict with LOOT's sorting rules. "
                        "Review or unlock these plugins and sort again: "
                        + ", ".join(locked_positions))
        except loot.CyclicInteractionError as e:
            raise LootCycleError(f"LOOT found a cyclic dependency: {e}") from e

    moved = sum(a.lower() != b.lower() for a, b in zip(plugin_names, sorted_names))
    try:
        if progress_fn:
            progress_fn(f"Collecting metadata for {len(sortable)} plugins...")
        plugin_info = _collect_plugin_info(db, sortable, game=game,
                                           progress_fn=progress_fn)
        general_msgs = _collect_general_messages(db)
        if plugin_info:
            _log(f"Collected LOOT metadata for {len(plugin_info)} plugin(s).")
    except Exception as e:
        plugin_info = {}
        general_msgs = []
        warnings.append(f"Could not collect LOOT metadata: {e}")

    for message in general_msgs:
        _log(f"{message['type']}: {message['text']}")

    return SortResult(
        sorted_names=sorted_names,
        moved_count=moved,
        warnings=warnings,
        plugin_info=plugin_info,
        general_messages=general_msgs,
    )


def find_overlapping_plugins(
    target_plugin: str,
    plugin_names: list[str],
    game_name: str,
    game_path: Path,
    staging_root: Path | None = None,
    log_fn=None,
    game_type_attr: str = "",
    game_data_dir: Path | None = None,
    plugin_winner_paths: dict[str, Path] | None = None,
) -> list[str]:
    """Return plugins whose records overlap with `target_plugin`.

    This requires a full plugin load so libloot can compare FormIDs via
    Plugin.do_records_overlap.
    That load is comparatively expensive (hundreds of ms to seconds for large
    profiles), so callers should run this off the UI thread.

    Returns the overlapping plugin names (original casing, as found on disk),
    excluding the target itself. Raises RuntimeError if libloot is unavailable
    or no game type is configured.
    """
    _log = log_fn or (lambda _: None)

    if not _AVAILABLE:
        raise LootUnavailableError(
            "libloot is not available. "
            "Rebuild it with: ./LOOT/rebuild_libloot.sh"
        )
    if not game_type_attr:
        raise LootConfigurationError(
            f"No LOOT game type configured for '{game_name}'. "
            "Set loot_game_type in the game's Python handler."
        )
    game_type = getattr(loot.GameType, game_type_attr, None)
    if game_type is None:
        raise LootConfigurationError(
            f"Unknown libloot GameType '{game_type_attr}' for '{game_name}'."
        )

    # Deduplicate case-insensitively and ensure the target is included.
    seen_lower: set[str] = set()
    deduped: list[str] = []
    for n in plugin_names:
        nl = n.lower()
        if nl not in seen_lower:
            seen_lower.add(nl)
            deduped.append(n)
    if target_plugin.lower() not in seen_lower:
        deduped.append(target_plugin)
    plugin_names = deduped

    effective_data_dir = game_data_dir if game_data_dir is not None else game_path / "Data"
    plugin_paths, missing = _find_plugin_paths(
        plugin_names, effective_data_dir, staging_root,
        plugin_winner_paths, game_type_attr,
    )
    if not plugin_paths:
        return []

    from LOOT.game_view import GameView
    from LOOT.worker import LootWorker
    with LootWorker(_log) as worker:
        view = GameView(worker.root, game_type_attr, game_path, effective_data_dir)
        view.populate(None, plugin_names, plugin_paths)
        if game_type_attr == "OpenMW":
            view.write_config(view.root / "openmw.cfg", f"config={view.local}\n")
        worker.call("prepare", game_type=game_type_attr, game_root=str(view.root),
                    local=str(view.local), plugin_names=plugin_names,
                    data_relative=view.data_relative)
        _log(f"Loading {len(plugin_paths)} plugins for overlap checking...")
        overlapping = worker.call(
            "overlap", target=target_plugin, plugin_names=plugin_names,
            paths=[str(view.data / Path(path).name) for path in plugin_paths])
        view.check_sources()
    _log(f"Found {len(overlapping)} overlapping plugin(s).")
    return overlapping
