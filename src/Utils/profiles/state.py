"""
profiles/state.py
Centralised read/write for profile_state.json - a single file that
consolidates all small per-profile JSON/text state files:

  collapsed_seps              list[str]
  separator_locks             dict[str, bool]
  separator_colors            dict[str, str]
  separator_deploy_paths      dict[str, dict]
  root_folder_state           dict  ({"enabled": bool})
  mod_strip_prefixes          dict[str, list[str]]
  plugin_locks                dict[str, ...]
  groundcover_plugins         list[str]
  disabled_plugins            dict[str, list[str]]  (mod_name -> [plugin, ...])
  excluded_mod_files          dict[str, list[str]]  (mod_name -> [raw_key_lower, ...])
  root_mod_files              dict[str, list[str]]  (mod_name -> [raw_key_lower, ...])
  ignored_mod_updates         dict[str, str]  (mod_name -> ignored_version)
  download_install_history    dict  (archive identities + temporary uninstall times)
  profile_settings            dict  (profile_specific_mods, collection_url, original_default,
                                    hide_from_profile_dropdown, …)
  ignored_missing_requirements list[str]
  custom_exes                 list[str]  (per-profile Run-menu exe paths)
  filegraph_version           dict[str, int]

Migration: when profile_state.json is missing but legacy per-key files exist,
read_profile_state() merges them into a new profile_state.json and deletes those
legacy files (cleanup). If profile_state.json is missing and no legacy files
exist, nothing is written (treated as a new / empty profile).

While profile_state.json exists, read helpers still fall back to legacy files
for any key missing from the JSON (for partially migrated folders). Saves go
to profile_state.json only.
"""

from __future__ import annotations

import json
import os
import stat
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from Utils.atomic_write import write_atomic_text

_FILENAME = "profile_state.json"
_read_only = ContextVar("profile_state_read_only", default=False)


@contextmanager
def read_only_profile_state():
    token = _read_only.set(True)
    try:
        yield
    finally:
        _read_only.reset(token)


# Guards read-modify-write cycles in _update_key against concurrent threads.
# Keyed by resolved profile_dir to allow independent profiles to update in parallel.
_profile_locks: dict[Path, threading.Lock] = {}
_profile_locks_guard = threading.Lock()

# Legacy filenames used for migration fallback
_LEGACY = {
    "collapsed_seps":               "collapsed_seps.json",
    "separator_locks":              "separator_locks.json",
    "separator_colors":             "separator_colors.json",
    "separator_deploy_paths":       "separator_deploy_paths.json",
    "root_folder_state":            "root_folder_state.json",
    "mod_strip_prefixes":           "mod_strip_prefixes.json",
    "plugin_locks":                 "plugin_locks.json",
    "disabled_plugins":             "disabled_plugins.json",
    "excluded_mod_files":           "excluded_mod_files.json",
    "profile_settings":             "profile_settings.json",
    # ignored_missing_requirements has no legacy JSON file - it was a .txt
}

_LEGACY_IGNORED_TXT = "ignored_missing_requirements.txt"


# Parsed profile_state.json by path, so reading several keys costs one parse.
_STATE_CACHE_MAX = 16
_state_cache: dict[str, tuple[tuple, dict]] = {}


def _state_path(profile_dir: Path) -> Path:
    return profile_dir / _FILENAME


def _signature(info: os.stat_result) -> tuple | None:
    if not stat.S_ISREG(info.st_mode):
        return None
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


def state_signature(profile_dir: Path) -> tuple | None:
    """Identity of the saved state file, or None when there is none."""
    try:
        return _signature(os.stat(_state_path(profile_dir)))
    except (OSError, ValueError):
        return None


def _copy_json(value):
    if isinstance(value, dict):
        return {key: _copy_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_json(item) for item in value]
    return value


def _load_legacy_json_file(path: Path):
    """Return parsed JSON or None if missing/unreadable/wrong type for generic dict merge."""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _consolidate_legacy_profile_state(profile_dir: Path) -> None:
    """If profile_state.json is absent, merge legacy files into it and delete them.

    No-op when the profile directory does not exist, profile_state.json already
    exists, or no legacy sources are present (new profile).
    """
    if not profile_dir.is_dir():
        return
    dest = _state_path(profile_dir)
    if dest.is_file():
        return

    legacy_paths: list[Path] = [profile_dir / name for name in _LEGACY.values()]
    ignored_txt = profile_dir / _LEGACY_IGNORED_TXT
    if not any(p.is_file() for p in legacy_paths) and not ignored_txt.is_file():
        return

    state: dict = {}
    to_unlink: list[Path] = []

    list_keys = frozenset({"collapsed_seps"})
    for key, fname in _LEGACY.items():
        p = profile_dir / fname
        raw = _load_legacy_json_file(p)
        if raw is None:
            continue
        if key in list_keys:
            if isinstance(raw, list):
                seps = sorted({x for x in raw if isinstance(x, str)})
                state[key] = seps
                to_unlink.append(p)
        elif isinstance(raw, dict):
            state[key] = raw
            to_unlink.append(p)

    if ignored_txt.is_file():
        try:
            lines = sorted({
                line.strip()
                for line in ignored_txt.read_text(encoding="utf-8").splitlines()
                if line.strip()
            })
            if lines:
                state["ignored_missing_requirements"] = lines
            to_unlink.append(ignored_txt)
        except OSError:
            pass

    if not state:
        return

    try:
        write_profile_state(profile_dir, state)
    except OSError:
        return

    for p in to_unlink:
        try:
            if p.is_file():
                p.unlink()
        except OSError:
            pass


def read_profile_state(profile_dir: Path, *, read_only: bool = False) -> dict:
    """Load profile_state.json; read_only skips legacy migration."""
    return _copy_json(_shared_state(profile_dir, read_only=read_only))


def _shared_state(profile_dir: Path, *, read_only: bool = False) -> dict:
    """Cached profile state shared between readers - never mutate the result."""
    path = _state_path(profile_dir)
    signature = state_signature(profile_dir)
    if signature is None and not read_only and not _read_only.get():
        _consolidate_legacy_profile_state(profile_dir)
        signature = state_signature(profile_dir)
    if signature is not None:
        key = os.path.abspath(path)
        cached = _state_cache.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
        try:
            with open(path, encoding="utf-8") as stream:
                before = _signature(os.fstat(stream.fileno()))
                data = json.loads(stream.read())
                unchanged = before == _signature(os.fstat(stream.fileno()))
            if isinstance(data, dict):
                if unchanged:
                    while len(_state_cache) >= _STATE_CACHE_MAX:
                        _state_cache.pop(next(iter(_state_cache), None), None)
                    _state_cache[key] = (before, data)
                return data
            from Utils.diagnostics.crash_reports import Failure, report_failure
            report_failure(Failure.PROFILE_READ, reason="invalid_data", stage="validate_profile_state")
        except FileNotFoundError:
            pass
        except Exception as exc:
            from Utils.diagnostics.crash_reports import Failure, report_failure
            report_failure(Failure.PROFILE_READ, error=exc, stage="read_profile_state")
    return {}


def write_profile_state(profile_dir: Path, state: dict) -> None:
    """Write profile_state.json atomically."""
    try:
        write_atomic_text(_state_path(profile_dir), json.dumps(state, indent=2, ensure_ascii=False))
    except (OSError, ValueError, TypeError) as exc:
        from Utils.diagnostics.crash_reports import Failure, report_failure
        report_failure(Failure.PROFILE_WRITE, error=exc, stage="write_profile_state")
        raise
    finally:
        _state_cache.pop(os.path.abspath(_state_path(profile_dir)), None)


def _read_key(profile_dir: Path, state: dict | None, key: str, *, read_only: bool = False):
    """Return state[key] if present in *state* snapshot, else current disk, else legacy file.

    If *state* is a stale in-memory snapshot (e.g. loaded at profile open) and a key was
    written later only to profile_state.json, we must read from disk - otherwise callers
    see {} and the next write drops other mods' data (e.g. disabled_plugins).
    """
    if state is not None and key in state:
        return state[key]
    disk = _shared_state(profile_dir, read_only=read_only)
    if key in disk:
        return _copy_json(disk[key])
    # Migration fallback: read old separate file
    legacy_name = _LEGACY.get(key)
    if legacy_name:
        legacy = profile_dir / legacy_name
        if legacy.is_file():
            try:
                return json.loads(legacy.read_text(encoding="utf-8"))
            except Exception:
                pass
    return None


# ---------------------------------------------------------------------------
# Per-key typed accessors (used by modlist_panel, plugin_panel, deploy, etc.)
# ---------------------------------------------------------------------------

def read_collapsed_seps(profile_dir: Path, state: dict | None = None) -> set[str]:
    raw = _read_key(profile_dir, state, "collapsed_seps")
    if isinstance(raw, list):
        return set(raw)
    return set()


def read_filegraph_version(profile_dir: Path) -> dict:
    raw = _shared_state(profile_dir, read_only=True).get("filegraph_version")
    return dict(raw) if isinstance(raw, dict) else {}


def read_mod_groups(profile_dir: Path, state: dict | None = None) -> dict[str, dict]:
    from Utils.mods.groups import normalize_groups
    return normalize_groups(_read_key(profile_dir, state, "mod_groups"))


def read_separator_locks(profile_dir: Path, state: dict | None = None) -> dict:
    raw = _read_key(profile_dir, state, "separator_locks")
    if isinstance(raw, dict):
        return raw
    return {}


def read_separator_colors(profile_dir: Path, state: dict | None = None) -> dict[str, str]:
    raw = _read_key(profile_dir, state, "separator_colors")
    if isinstance(raw, dict):
        return {k: v for k, v in raw.items()
                if isinstance(k, str) and isinstance(v, str)}
    return {}


def read_separator_deploy_paths(profile_dir: Path, state: dict | None = None) -> dict[str, dict]:
    raw = _read_key(profile_dir, state, "separator_deploy_paths")
    if not isinstance(raw, dict):
        return {}
    result = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        if isinstance(v, str):
            result[k] = {"path": v, "raw": False, "mode": "", "merge": False}
        elif isinstance(v, dict):
            _mode = v.get("mode", "")
            if not isinstance(_mode, str) or _mode.strip().lower() not in ("", "hardlink", "symlink"):
                _mode = ""
            result[k] = {
                "path": v.get("path", "") if isinstance(v.get("path"), str) else "",
                "raw": bool(v.get("raw", False)),
                "mode": _mode.strip().lower(),
                "merge": bool(v.get("merge", False)),
            }
    return result


def read_mod_strip_prefixes(profile_dir: Path, state: dict | None = None) -> dict[str, list[str]]:
    raw = _read_key(profile_dir, state, "mod_strip_prefixes")
    if isinstance(raw, dict):
        return {
            k: v if isinstance(v, list) else []
            for k, v in raw.items() if isinstance(k, str)
        }
    return {}


def read_plugin_locks(profile_dir: Path, state: dict | None = None) -> dict:
    raw = _read_key(profile_dir, state, "plugin_locks")
    if isinstance(raw, dict):
        return raw
    return {}


def groundcover_plugins_configured(profile_dir: Path,
                                   state: dict | None = None) -> bool:
    if state is not None and "groundcover_plugins" in state:
        return True
    return "groundcover_plugins" in _shared_state(profile_dir)


def read_groundcover_plugins(profile_dir: Path,
                             state: dict | None = None) -> list[str]:
    raw = _read_key(profile_dir, state, "groundcover_plugins")
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for value in raw:
        if not isinstance(value, str):
            continue
        name = value.strip()
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            result.append(name)
    return result


def _normalize_mod_child_str_list(v) -> list[str]:
    """Coerce JSON value to list[str] (single string or list; for per-mod string lists)."""
    if isinstance(v, str):
        return [v] if v else []
    if isinstance(v, list):
        return [x for x in v if isinstance(x, str)]
    return []


def read_disabled_plugins(profile_dir: Path, state: dict | None = None) -> dict[str, list[str]]:
    """Read disabled_plugins. Returns {} if absent or corrupt. Falls back to legacy file."""
    raw = _read_key(profile_dir, state, "disabled_plugins")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        norm = _normalize_mod_child_str_list(v)
        if norm:
            out[k] = norm
    return out


def read_excluded_mod_files(profile_dir: Path, state: dict | None = None) -> dict[str, list[str]]:
    """Read excluded_mod_files ({mod: [raw_key_lower, ...]}), {} if absent."""
    raw = _read_key(profile_dir, state, "excluded_mod_files")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        norm = _normalize_mod_child_str_list(v)
        if norm:
            out[k] = norm
    return out


def read_root_mod_files(profile_dir: Path, state: dict | None = None) -> dict[str, list[str]]:
    """Read root_mod_files ({mod: [raw_key_lower, ...]} routed to the game root)."""
    raw = _read_key(profile_dir, state, "root_mod_files")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        norm = _normalize_mod_child_str_list(v)
        if norm:
            out[k] = norm
    return out


def read_mod_notes(profile_dir: Path, state: dict | None = None) -> dict[str, str]:
    """Read mod_notes. Returns {} if absent or corrupt.

    Format: {mod_name: note_text}. Empty/whitespace-only entries are dropped on read.
    """
    raw = _read_key(profile_dir, state, "mod_notes")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, str) and v.strip():
            out[k] = v
    return out


def _normalize_download_install_history(
        raw,
) -> tuple[set[str], set[tuple[int, int]]]:
    if not isinstance(raw, dict):
        return set(), set()
    raw_names = raw.get("archive_names")
    raw_ids = raw.get("nexus_mod_file_ids")
    names = {
        value for value in (raw_names if isinstance(raw_names, list) else ())
        if isinstance(value, str) and value
    }
    ids: set[tuple[int, int]] = set()
    for value in raw_ids if isinstance(raw_ids, list) else ():
        if (isinstance(value, list) and len(value) == 2
                and all(isinstance(part, int) and not isinstance(part, bool)
                        for part in value)
                and value[0] > 0 and value[1] > 0):
            ids.add((value[0], value[1]))
    return names, ids


def _normalize_download_uninstalled_times(
        raw,
) -> tuple[dict[str, float], dict[tuple[int, int], float]]:
    if not isinstance(raw, dict):
        return {}, {}
    raw_names = raw.get("uninstalled_archive_times")
    name_times = {
        name: float(value)
        for name, value in (
            raw_names.items() if isinstance(raw_names, dict) else ())
        if (isinstance(name, str) and name
            and isinstance(value, (int, float)) and not isinstance(value, bool)
            and value > 0)
    }
    id_times: dict[tuple[int, int], float] = {}
    raw_ids = raw.get("uninstalled_nexus_times")
    for value in raw_ids if isinstance(raw_ids, list) else ():
        if (isinstance(value, list) and len(value) == 3
                and all(isinstance(part, int) and not isinstance(part, bool)
                        and part > 0 for part in value[:2])
                and isinstance(value[2], (int, float))
                and not isinstance(value[2], bool) and value[2] > 0):
            id_times[(value[0], value[1])] = float(value[2])
    return name_times, id_times


def _download_install_history_payload(
        names: set[str], ids: set[tuple[int, int]],
        name_times: dict[str, float],
        id_times: dict[tuple[int, int], float],
) -> dict:
    history = {
        "archive_names": sorted(names, key=str.casefold),
        "nexus_mod_file_ids": [list(value) for value in sorted(ids)],
    }
    if name_times:
        history["uninstalled_archive_times"] = {
            key: value for key, value in sorted(
                name_times.items(), key=lambda item: item[0].casefold())
        }
    if id_times:
        history["uninstalled_nexus_times"] = [
            [identity[0], identity[1], timestamp]
            for identity, timestamp in sorted(id_times.items())
        ]
    return history


def read_download_install_history(
        profile_dir: Path, state: dict | None = None,
) -> tuple[set[str], set[tuple[int, int]]]:
    return _normalize_download_install_history(
        _read_key(profile_dir, state, "download_install_history"))


def read_profile_settings(profile_dir: Path, state: dict | None = None, *, read_only: bool = False) -> dict:
    """Read profile_settings (flags and metadata). Returns {} if absent or corrupt.

    Typical keys: profile_specific_mods, collection_url, original_default.
    """
    raw = _read_key(profile_dir, state, "profile_settings", read_only=read_only)
    if isinstance(raw, dict):
        return dict(raw)
    return {}


def read_ignored_mod_updates(profile_dir: Path, state: dict | None = None, *, read_only=False) -> dict[str, str]:
    raw = _read_key(profile_dir, state, "ignored_mod_updates", read_only=read_only)
    if isinstance(raw, dict):
        return {name: version for name, version in raw.items()
                if isinstance(name, str) and isinstance(version, str)}
    return {}


def profile_uses_specific_mods(profile_dir: Path, *, read_only: bool = False) -> bool:
    """Return True if this profile stores its own mods folder inside itself."""
    return bool(read_profile_settings(profile_dir, None, read_only=read_only).get("profile_specific_mods", False))


def profile_hidden_from_dropdown(profile_dir: Path) -> bool:
    """Return True if this profile should be omitted from the main selector."""
    return bool(read_profile_settings(profile_dir, None).get(
        "hide_from_profile_dropdown", False))


def read_ignored_missing_requirements(profile_dir: Path, state: dict | None = None) -> set[str]:
    """Read ignored_missing_requirements. Falls back to legacy .txt file."""
    if state is not None and "ignored_missing_requirements" in state:
        raw = state["ignored_missing_requirements"]
        if isinstance(raw, list):
            return {s for s in raw if isinstance(s, str)}
        return set()
    disk = _shared_state(profile_dir)
    if "ignored_missing_requirements" in disk:
        raw = disk["ignored_missing_requirements"]
        if isinstance(raw, list):
            return {s for s in raw if isinstance(s, str)}
        return set()
    # Migration fallback: old .txt file
    legacy = profile_dir / "ignored_missing_requirements.txt"
    if legacy.is_file():
        try:
            return {
                line.strip() for line in legacy.read_text(encoding="utf-8").splitlines()
                if line.strip()
            }
        except OSError:
            pass
    return set()


# ---------------------------------------------------------------------------
# Per-key writers - load current state, update one key, write back
# ---------------------------------------------------------------------------

def _lock_for(profile_dir: Path) -> threading.Lock:
    resolved = profile_dir.resolve()
    with _profile_locks_guard:
        lock = _profile_locks.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _profile_locks[resolved] = lock
        return lock


def _update_key(profile_dir: Path, key: str, value) -> None:
    with _lock_for(profile_dir):
        state = read_profile_state(profile_dir)
        state[key] = value
        write_profile_state(profile_dir, state)


def _remove_key(profile_dir: Path, key: str) -> None:
    """Drop *key* from profile_state.json under the profile lock."""
    with _lock_for(profile_dir):
        state = read_profile_state(profile_dir)
        if key in state:
            state.pop(key, None)
            write_profile_state(profile_dir, state)


def write_collapsed_seps(profile_dir: Path, value: set[str]) -> None:
    _update_key(profile_dir, "collapsed_seps", sorted(value))


def write_filegraph_version(profile_dir: Path, value: dict[str, int]) -> None:
    _update_key(profile_dir, "filegraph_version", value)


def write_mod_groups(profile_dir: Path, value: dict[str, dict]) -> None:
    from Utils.mods.groups import normalize_groups
    _update_key(profile_dir, "mod_groups", normalize_groups(value))


def write_separator_locks(profile_dir: Path, value: dict) -> None:
    _update_key(profile_dir, "separator_locks", value)


def write_separator_colors(profile_dir: Path, value: dict) -> None:
    _update_key(profile_dir, "separator_colors", value)


def write_separator_deploy_paths(profile_dir: Path, value: dict) -> None:
    _update_key(profile_dir, "separator_deploy_paths", value)


def rekey_separator_state(profile_dir: Path, old_name: str,
                          new_name: str | None = None) -> None:
    with _lock_for(profile_dir):
        state = read_profile_state(profile_dir)
        changed = False
        old_display = old_name.removesuffix("_separator")
        new_display = new_name.removesuffix("_separator") if new_name else None
        for key, old, new in (
            ("separator_locks", old_display, new_display),
            ("separator_colors", old_name, new_name),
            ("separator_deploy_paths", old_name, new_name),
        ):
            values = state.get(key)
            if not isinstance(values, dict) or old not in values:
                continue
            values = dict(values)
            value = values.pop(old)
            if new is not None:
                values[new] = value
            state[key] = values
            changed = True
        collapsed = state.get("collapsed_seps")
        if isinstance(collapsed, list) and old_display in collapsed:
            values = set(collapsed)
            values.discard(old_display)
            if new_display is not None:
                values.add(new_display)
            state["collapsed_seps"] = sorted(values)
            changed = True
        if changed:
            write_profile_state(profile_dir, state)


def write_mod_strip_prefixes(profile_dir: Path, value: dict[str, list[str]]) -> None:
    _update_key(profile_dir, "mod_strip_prefixes", value)


def write_plugin_locks(profile_dir: Path, value: dict) -> None:
    _update_key(profile_dir, "plugin_locks", value)


def write_groundcover_plugins(profile_dir: Path, value) -> None:
    """Persist the classification, including an explicit empty selection."""
    names: dict[str, str] = {}
    for item in value or ():
        if isinstance(item, str) and item.strip():
            name = item.strip()
            names.setdefault(name.lower(), name)
    _update_key(
        profile_dir,
        "groundcover_plugins",
        sorted(names.values(), key=str.casefold),
    )


def write_disabled_plugins(profile_dir: Path, value: dict[str, list[str]]) -> None:
    """Persist disabled_plugins to profile_state.json. Values are stored sorted per mod."""
    normalized = {k: sorted(v) for k, v in value.items() if v}
    if normalized:
        _update_key(profile_dir, "disabled_plugins", normalized)
    else:
        _remove_key(profile_dir, "disabled_plugins")


def write_excluded_mod_files(profile_dir: Path, value: dict[str, list[str]]) -> None:
    """Persist excluded_mod_files to profile_state.json. Values are stored sorted per mod."""
    normalized = {k: sorted(v) for k, v in value.items() if v}
    if normalized:
        _update_key(profile_dir, "excluded_mod_files", normalized)
    else:
        _remove_key(profile_dir, "excluded_mod_files")


def write_root_mod_files(profile_dir: Path, value: dict[str, list[str]]) -> None:
    """Persist root_mod_files to profile_state.json. Values are stored sorted per mod."""
    normalized = {k: sorted(v) for k, v in value.items() if v}
    if normalized:
        _update_key(profile_dir, "root_mod_files", normalized)
    else:
        _remove_key(profile_dir, "root_mod_files")


def write_mod_notes(profile_dir: Path, value: dict[str, str]) -> None:
    """Persist mod_notes to profile_state.json. Empty/whitespace-only entries are dropped."""
    cleaned = {k: v for k, v in value.items()
               if isinstance(k, str) and isinstance(v, str) and v.strip()}
    if cleaned:
        _update_key(profile_dir, "mod_notes", cleaned)
    else:
        _remove_key(profile_dir, "mod_notes")


def merge_ignored_mod_updates(ignored: dict[str, str], metas) -> dict[str, str]:
    ignored = dict(ignored)
    for meta in metas:
        if meta.ignore_update:
            ignored[meta.mod_name] = meta.ignored_version or ""
        else:
            ignored.pop(meta.mod_name, None)
    return ignored


def update_ignored_mod_updates(profile_dir: Path, metas) -> None:
    with _lock_for(profile_dir):
        state = read_profile_state(profile_dir)
        ignored = merge_ignored_mod_updates(read_ignored_mod_updates(profile_dir, state), metas)
        if ignored:
            if state.get("ignored_mod_updates") == ignored:
                return
            state["ignored_mod_updates"] = ignored
        else:
            if "ignored_mod_updates" not in state:
                return
            state.pop("ignored_mod_updates", None)
        write_profile_state(profile_dir, state)


def write_ignored_mod_updates(profile_dir: Path, value: dict[str, str]) -> None:
    cleaned = {name: version for name, version in value.items()
               if isinstance(name, str) and isinstance(version, str)}
    if cleaned:
        _update_key(profile_dir, "ignored_mod_updates", cleaned)
    else:
        _remove_key(profile_dir, "ignored_mod_updates")


def restore_ignored_mod_updates(profile_dir: Path, staging_root: Path) -> None:
    from Nexus.nexus_meta import read_meta, write_meta

    for name, version in read_ignored_mod_updates(profile_dir).items():
        if not name or Path(name).name != name:
            continue
        meta_path = Path(staging_root) / name / "meta.ini"
        if not meta_path.is_file():
            continue
        meta = read_meta(meta_path)
        if meta.ignore_update and meta.ignored_version == version and not meta.has_update:
            continue
        meta.ignore_update = True
        meta.ignored_version = version
        meta.has_update = False
        write_meta(meta_path, meta)


def merge_download_install_history(
        profile_dir: Path, archive_names, nexus_mod_file_ids,
) -> tuple[set[str], set[tuple[int, int]]]:
    """Add successful archive identities and return the complete history."""
    with _lock_for(profile_dir):
        state = read_profile_state(profile_dir)
        raw = state.get("download_install_history")
        names, ids = _normalize_download_install_history(raw)
        name_times, id_times = _normalize_download_uninstalled_times(raw)
        added_names = {
            value for value in archive_names or ()
            if isinstance(value, str) and value
        }
        added_ids = {
            (int(value[0]), int(value[1]))
            for value in nexus_mod_file_ids or ()
            if (isinstance(value, tuple) and len(value) == 2
                and all(isinstance(part, int) and not isinstance(part, bool)
                        for part in value)
                and value[0] > 0 and value[1] > 0)
        }
        merged_names = names | added_names
        merged_ids = ids | added_ids
        for name in added_names:
            name_times.pop(name, None)
        for identity in added_ids:
            id_times.pop(identity, None)
        history = _download_install_history_payload(
            merged_names, merged_ids, name_times, id_times)
        if history != raw:
            state["download_install_history"] = history
            write_profile_state(profile_dir, state)
        return merged_names, merged_ids


def reconcile_download_install_history(
        profile_dir: Path, archive_names, nexus_mod_file_ids,
        installed_archive_names, installed_nexus_mod_file_ids, *,
        now: float, max_age_seconds: float,
) -> tuple[set[str], set[tuple[int, int]], float | None]:
    """Update uninstall times and return identities still inside the window."""
    with _lock_for(profile_dir):
        state = read_profile_state(profile_dir)
        raw = state.get("download_install_history")
        names, ids = _normalize_download_install_history(raw)
        name_times, id_times = _normalize_download_uninstalled_times(raw)
        names.update(
            value for value in archive_names or ()
            if isinstance(value, str) and value)
        ids.update(
            (int(value[0]), int(value[1]))
            for value in nexus_mod_file_ids or ()
            if (isinstance(value, tuple) and len(value) == 2
                and all(isinstance(part, int) and not isinstance(part, bool)
                        and part > 0 for part in value)))
        if not names and not ids and not isinstance(raw, dict):
            return set(), set(), None
        installed_names = {
            value for value in installed_archive_names or ()
            if isinstance(value, str) and value
        }
        installed_ids = {
            (int(value[0]), int(value[1]))
            for value in installed_nexus_mod_file_ids or ()
            if (isinstance(value, tuple) and len(value) == 2
                and all(isinstance(part, int) and not isinstance(part, bool)
                        and part > 0 for part in value))
        }

        name_times = {key: value for key, value in name_times.items()
                      if key in names}
        id_times = {key: value for key, value in id_times.items()
                    if key in ids}
        for name in names:
            if name in installed_names:
                name_times.pop(name, None)
            else:
                name_times.setdefault(name, now)
        for identity in ids:
            if identity in installed_ids:
                id_times.pop(identity, None)
            else:
                id_times.setdefault(identity, now)

        active_names = {
            name for name, timestamp in name_times.items()
            if now - timestamp < max_age_seconds
        }
        active_ids = {
            identity for identity, timestamp in id_times.items()
            if now - timestamp < max_age_seconds
        }
        expiries = [
            timestamp + max_age_seconds
            for timestamp in (*name_times.values(), *id_times.values())
            if timestamp + max_age_seconds > now
        ]

        history = _download_install_history_payload(
            names, ids, name_times, id_times)
        if history != raw:
            state["download_install_history"] = history
            write_profile_state(profile_dir, state)
        return active_names, active_ids, min(expiries) if expiries else None


def write_profile_settings(profile_dir: Path, value: dict) -> None:
    """Replace the entire profile_settings object. Pass {} to remove the key."""
    if value:
        _update_key(profile_dir, "profile_settings", dict(value))
    else:
        _remove_key(profile_dir, "profile_settings")


def merge_profile_settings(profile_dir: Path, updates: dict) -> None:
    """Shallow-merge *updates* into profile_settings as one locked read-modify-write."""
    with _lock_for(profile_dir):
        state = read_profile_state(profile_dir)
        raw = state.get("profile_settings")
        if not isinstance(raw, dict):
            # Migration fallback (legacy profile_settings.json) via _read_key.
            raw = _read_key(profile_dir, state, "profile_settings")
        cur = dict(raw) if isinstance(raw, dict) else {}
        for k, v in updates.items():
            if v is None:
                cur.pop(k, None)
            else:
                cur[k] = v
        if cur:
            state["profile_settings"] = cur
        else:
            state.pop("profile_settings", None)
        write_profile_state(profile_dir, state)


def write_ignored_missing_requirements(profile_dir: Path, value: set[str]) -> None:
    if value:
        _update_key(profile_dir, "ignored_missing_requirements", sorted(value))
    else:
        _remove_key(profile_dir, "ignored_missing_requirements")


def read_selected_exe(profile_dir: Path) -> str | None:
    """Return the exe dropdown label last selected for this profile, or None."""
    raw = _read_key(profile_dir, None, "selected_exe")
    return raw if isinstance(raw, str) and raw else None


def write_selected_exe(profile_dir: Path, label: str | None) -> None:
    """Persist the exe dropdown selection for this profile. Pass None/'' to clear."""
    if label:
        _update_key(profile_dir, "selected_exe", label)
    else:
        _remove_key(profile_dir, "selected_exe")


def read_custom_exes(profile_dir: Path) -> list[str]:
    """Return the manually-added / staging-scanned exe path strings for this
    profile (order preserved), or an empty list."""
    raw = _read_key(profile_dir, None, "custom_exes")
    if isinstance(raw, list):
        return [s for s in raw if isinstance(s, str) and s]
    return []


def write_custom_exes(profile_dir: Path, paths: list[str]) -> None:
    """Persist this profile's custom exe path strings. Pass [] to clear."""
    _update_key(profile_dir, "custom_exes", list(paths))


def read_collection_optional_skipped(profile_dir: Path) -> set[int]:
    """Return the set of file_ids that were skipped (unchecked) in the optional mods panel
    when this profile's collection was last installed. Returns empty set if not saved."""
    raw = _read_key(profile_dir, None, "collection_optional_skipped_fids")
    if isinstance(raw, list):
        return {int(x) for x in raw if isinstance(x, (int, float))}
    return set()


def write_collection_optional_skipped(profile_dir: Path, skipped_fids: set[int]) -> None:
    """Persist the set of skipped optional mod file_ids to profile_state.json."""
    if skipped_fids:
        _update_key(profile_dir, "collection_optional_skipped_fids", sorted(skipped_fids))
    else:
        _remove_key(profile_dir, "collection_optional_skipped_fids")


def read_collection_revision(profile_dir: Path) -> int | None:
    """Return the revisionNumber this profile's collection was installed at, or None
    if unknown (no collection installed, or pre-update-feature install)."""
    raw = _read_key(profile_dir, None, "collection_revision_number")
    if isinstance(raw, (int, float)):
        try:
            return int(raw)
        except Exception:
            return None
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


def write_collection_revision(profile_dir: Path, revision_number: int | None) -> None:
    """Persist the installed collection revisionNumber. Pass None to clear it."""
    if revision_number is None:
        _remove_key(profile_dir, "collection_revision_number")
    else:
        _update_key(profile_dir, "collection_revision_number", int(revision_number))


def read_collection_install_paused(profile_dir: Path) -> bool:
    """Return True if this profile's collection install was paused partway through."""
    raw = _read_key(profile_dir, None, "collection_install_paused")
    return bool(raw)


def write_collection_install_paused(profile_dir: Path, paused: bool) -> None:
    """Persist the paused-mid-install flag. Pass False to clear it."""
    if paused:
        _update_key(profile_dir, "collection_install_paused", True)
    else:
        _remove_key(profile_dir, "collection_install_paused")
