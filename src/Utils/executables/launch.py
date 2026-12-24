"""
Toolkit-neutral executable launch logic for the play bar.

Ports the persistence + launch dispatch out of the Tk exe launcher
(gui/plugin_panel_exe_launcher.py, gui/dialogs.py, wizards/_proton_prefix.py)
so the Qt GUI can use it without importing tkinter. File formats and paths are
identical to the Tk app so settings are shared between both:

- <staging>.parent/Applications/custom_exes.json        - manual exe list
- ~/.config/AmethystModManager/games/<game>/exe_launch_mode.json
      exe_name → "auto"|"steam"|"heroic"|"none"
      "__deploy_before_launch" → bool (default True)
      "__launch_with_wayland" → bool (default False)
      "__lsfg_vk" → per-game LSFG-VK environment settings
      "__mangohud" → per-game MangoHud environment settings
      "__proton_override_<exe>" → Proton dir name ('' = game default)
      "__launch_options_<exe>" → Steam-style launch options string
      "__hidden_auto_exes" → [exe names] hidden auto-detected framework exes
- exe_args.json (global, or per-profile for profile-specific-mods profiles)
      exe_name → argument string

Launch entry points (launch_game / launch_exe_via_proton) are synchronous and
must be called from a worker thread; they only report through log_fn.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
import os
import shlex
import shutil
import signal
import time
import subprocess
import threading
import re
from pathlib import Path

from Utils.config_paths import (
    get_exe_args_path,
    get_game_config_dir,
    get_game_config_path,
    get_profile_exe_args_path,
)
from Utils.processes import game as game_process
from Utils.processes import report as launch_report
from Utils.executables import logs as launch_logs
from Utils.wine.protontricks import strip_appimage_env
from Utils.processes.sleep import inhibit_sleep
from Utils.environment.xdg import spawn_watched
from amethyst_plugins.launch import launch_hook

_LAUNCH_MODE_FILE = "exe_launch_mode.json"
_CUSTOM_EXES_FILE = "custom_exes.json"

_STEAM_APP_CONTEXT_KEYS = (
    "SteamAppId",
    "SteamGameId",
    "SteamOverlayGameId",
    "STEAM_COMPAT_APP_ID",
)

EXE_PICKER_FILTERS = [
    ("Executables (*.exe, *.bat, *.jar, *.sh)",
     ["*.exe", "*.bat", "*.jar", "*.sh"]),
    ("All files", ["*"]),
]

# Java-runtime modes for .jar entries, persisted per-exe in exe_launch_mode.json.
JAR_RUNTIME_HOST = "host"      # run with the host's `java` (no Proton) - default
JAR_RUNTIME_PROTON = "proton"  # run a Windows Java inside the game's Proton prefix


def is_jar(path) -> bool:
    return str(path).lower().endswith(".jar")


def is_shell_script(path) -> bool:
    """True for a .sh entry - a native Linux launcher, never a Wine target."""
    return str(path).lower().endswith(".sh")


def _noop_log(_msg: str) -> None:
    pass


# ---------------------------------------------------------------------------
# Custom exe registry - per profile, stored in profile_state.json
#
# The list of manually-added / staging-scanned exes is scoped to the active
# profile (via the ``custom_exes`` key in profile_state.json) so a tool added
# under one profile doesn't leak into others. Existing users' entries in the
# legacy shared Applications/custom_exes.json are migrated on first load.
# ---------------------------------------------------------------------------

def _active_profile_dir(game) -> Path | None:
    return getattr(game, "_active_profile_dir", None) if game is not None else None


def _legacy_custom_exes_path(game) -> Path | None:
    """Old shared location: <staging>.parent/Applications/custom_exes.json."""
    if game is None or not hasattr(game, "get_mod_staging_path"):
        return None
    return game.get_mod_staging_path().parent / "Applications" / _CUSTOM_EXES_FILE


def _read_legacy_exes(game) -> list[Path]:
    p = _legacy_custom_exes_path(game)
    if p is None or not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return [Path(s) for s in data if Path(s).is_file()]
    except (OSError, ValueError):
        return []


def load_custom_exes(game) -> list[Path]:
    """Return this profile's saved custom exe Paths (entries that still exist).

    Reads the ``custom_exes`` key from the active profile's profile_state.json.
    When that key is absent, migrates any entries from the legacy shared
    Applications/custom_exes.json so upgrading users keep their exes on the
    profile that's active at upgrade time.
    """
    pdir = _active_profile_dir(game)
    if pdir is None:
        # No active profile (edge case): read the legacy shared list read-only.
        return _read_legacy_exes(game)
    from Utils.profiles.state import read_custom_exes, read_profile_state
    raw = read_custom_exes(pdir)
    if not raw and "custom_exes" not in read_profile_state(pdir):
        migrated = _read_legacy_exes(game)
        if migrated:
            save_custom_exes(game, migrated)
            return migrated
    return [Path(s) for s in raw if Path(s).is_file()]


def save_custom_exes(game, paths: list[Path]) -> None:
    pdir = _active_profile_dir(game)
    if pdir is None:
        return
    from Utils.profiles.state import write_custom_exes
    write_custom_exes(pdir, [str(x) for x in paths])


def add_custom_exe(game, path: Path) -> None:
    existing = load_custom_exes(game)
    if path not in existing:
        existing.append(path)
        save_custom_exes(game, existing)


def remove_custom_exe(game, path: Path) -> None:
    existing = load_custom_exes(game)
    remaining = [p for p in existing if p != path]
    if len(remaining) != len(existing):
        save_custom_exes(game, remaining)


# Launchable file types picked up by the staging scan. ``.sh`` is here for
# Linux-native games, whose loaders (BepInEx) ship as shell scripts.
STAGING_EXE_SUFFIXES = (".exe", ".bat", ".jar", ".sh")

# Directory names that mark a wine/Proton prefix. The Applications/ folder holds
# some tools alongside their own prefixes, which are full of Windows system exes
# (apphost.exe, arp.exe, …) - skip any path under one so the picker only shows
# the tools themselves, not their prefix internals.
_PREFIX_DIR_NAMES = frozenset({"pfx", "drive_c"})


def _walk_launchables(root: Path, seen: set, found: list,
                      skip_key: "str | None" = None,
                      expand_links: bool = False) -> None:
    """os.walk *root* for launchable files, pruning prefix dirs before descent.

    *expand_links* - STAGING roots only: a Profile Group's mods/ is a farm of
    per-mod symlinks os.walk won't descend into, so expand them to their real
    targets (identity for a normal staging folder). Kept off for the game
    folder - a symlinked game subdir shouldn't widen that scan."""
    bases = [Path(root)]
    if expand_links:
        try:
            from Utils.profiles.groups import staging_walk_roots
            bases = staging_walk_roots(Path(root))
        except Exception:
            pass
    for base in bases:
        _walk_one_launchable_root(base, seen, found, skip_key)


def _walk_one_launchable_root(root: Path, seen: set, found: list,
                              skip_key: "str | None" = None) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        # Prune wine/Proton prefix trees in place so the walk never descends
        # into them (rglob visited every Windows system exe first and only
        # filtered them out afterwards).
        dirnames[:] = [d for d in dirnames
                       if d.lower() not in _PREFIX_DIR_NAMES]
        for fname in filenames:
            if os.path.splitext(fname)[1].lower() not in STAGING_EXE_SUFFIXES:
                continue
            full = os.path.join(dirpath, fname)
            if not os.path.isfile(full):  # broken symlink / special file
                continue
            if skip_key is not None and full.lower() == skip_key:
                continue
            # Dedupe key: plain paths are already unique within a walk and
            # across deduped roots - only a symlink can alias another entry,
            # so resolve just those instead of stat-resolving every file.
            key = os.path.realpath(full) if os.path.islink(full) else full
            if key in seen:
                continue
            seen.add(key)
            found.append(Path(full))


def scan_staging_exes(game) -> list[Path]:
    """Return launchable files found under the game's staging area.

    Scans both the profile ``mods/`` folder (installed mod tools) and the
    sibling ``Applications/`` folder (wizard tools like xEdit / BodySlide /
    Script Merger) recursively for ``.exe`` / ``.bat`` / ``.jar`` / ``.sh``
    files, while pruning wine/Proton prefix trees (``pfx`` / ``drive_c``) that
    would otherwise flood the list with Windows system exes. Results are
    de-duplicated by resolved path and sorted by name for a stable, searchable
    picker list. Returns ``[]`` when the game has no staging path or the
    folders can't be read.
    """
    if game is None or not hasattr(game, "get_mod_staging_path"):
        return []
    # Honour profile-specific mods: the active profile may keep its mods under
    # <profile>/mods/ instead of the shared mods/ folder. Applications/ always
    # lives next to profiles/ (shared), so anchor it off the shared staging path.
    shared = game.get_mod_staging_path()
    if hasattr(game, "get_effective_mod_staging_path"):
        active_mods = game.get_effective_mod_staging_path()
    else:
        active_mods = shared
    # Dedupe roots by resolved path: without profile-specific mods the
    # effective staging path IS the shared mods/ folder, and walking the same
    # tree twice doubles the scan cost for nothing.
    roots: dict[Path, Path] = {}
    for root in (active_mods, shared, shared.parent / "Applications"):
        try:
            rkey = root.resolve()
        except OSError:
            rkey = root
        roots.setdefault(rkey, root)
    seen: set[str] = set()
    found: list[Path] = []
    for root in roots.values():
        try:
            if not root.is_dir():
                continue
            _walk_launchables(root, seen, found, expand_links=True)
        except OSError:
            continue
    found.sort(key=lambda p: (p.name.lower(), str(p).lower()))
    return found


def scan_game_folder_exes(game) -> list[Path]:
    """Return launchable files found under the game's install folder.

    Recursively scans the game root for ``.exe`` / ``.bat`` / ``.jar`` /
    ``.sh`` files - including files deployed there by mods - so tools that must
    run from the game folder (patchers, injectors, bundled utilities, a
    Linux-native game's ``run_bepinex.sh``) can be added to the play-bar
    dropdown. Prunes wine/Proton prefix trees (isolated tool prefixes
    live in ``prefix_<Proton>/`` next to their exe) and skips the game's own
    resolved launch exe, which already is the Play entry. Same dedup/sort as
    scan_staging_exes. Returns ``[]`` when the game has no configured path.
    """
    if game is None or not hasattr(game, "get_game_path"):
        return []
    root = game.get_game_path()
    if root is None:
        return []
    root = Path(root)
    game_exe = resolve_game_exe(game)
    game_exe_key = str(game_exe).lower() if game_exe is not None else None
    seen: set[str] = set()
    found: list[Path] = []
    try:
        if not root.is_dir():
            return []
        _walk_launchables(root, seen, found, skip_key=game_exe_key)
    except OSError:
        pass
    found.sort(key=lambda p: (p.name.lower(), str(p).lower()))
    return found


def detect_framework_exes(game, framework_states: "dict | None" = None) -> list[Path]:
    """Framework launcher exes (script extenders) for the play-bar dropdown.

    Reads the game class's ``framework_launch_exes`` declaration and returns
    the entries actually present in the game root (case-insensitive walk) so
    the dropdown can list them without a manual "Add custom EXE". They launch
    in the game's own context: a verified launcher swap goes through Steam;
    otherwise the game prefix and its Steam/Lutris/Heroic/Faugus runner are
    used with cwd set to the loader's folder.

    *framework_states* is an optional {label: STATE_*} map - the framework
    banner's detect_frameworks result. An entry whose state is
    STATE_NOT_DEPLOYED (staged in the modlist but not deployed yet) is
    included as its FUTURE game-root path even though the file isn't on disk:
    the Run button deploys first, which materialises it. Without the map only
    on-disk exes are returned.

    Skips entries the user hid from the dropdown (hide_auto_exe) and the
    game's own resolved launch exe - a present preferred_launch_exe (OBSE64)
    already IS the Play entry, so listing it again would duplicate it.

    The game path and prefix are already profile-aware, so this applies to
    Steam, Heroic, Lutris, Faugus and manually configured installs alike. The
    launch path resolves the runner from that prefix; being outside a Steam
    library is not a reason to hide an otherwise usable loader.
    """
    if game is None:
        return []
    try:
        declared = getattr(game, "framework_launch_exes", None) or {}
    except Exception:
        declared = {}
    if not declared:
        return []
    game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
    if game_path is None:
        return []
    from Utils.games.frameworks import STATE_NOT_DEPLOYED, resolve_file_ci
    hidden = {name.lower() for name in load_hidden_auto_exes(game)}
    game_exe = resolve_game_exe(game)
    out: list[Path] = []
    for label, rel in declared.items():
        exe = resolve_file_ci(Path(game_path), Path(rel))
        if exe is None:
            virtual_exists = getattr(game, "vfs_file_exists", None)
            try:
                if callable(virtual_exists) and virtual_exists(rel):
                    exe = Path(game_path) / rel
            except Exception:
                exe = None
        if exe is None:
            # Not in the game root - list it anyway when it's staged and a
            # deploy would put it there (Run deploys before launching).
            state = (framework_states or {}).get(label)
            if state != STATE_NOT_DEPLOYED:
                continue
            exe = Path(game_path) / rel
        if exe.name.lower() in hidden:
            continue
        if game_exe is not None and str(exe).lower() == str(game_exe).lower():
            continue
        if exe not in out:
            out.append(exe)
    return out


def resolve_deployed_exe(game, exe_path: Path) -> Path | None:
    """Resolve an executable after a deploy, including VFS-only files.

    A VFS deploy deliberately leaves root payloads such as script-extender
    loaders out of the physical game directory.  Their launch command still
    uses the logical game-root path so :meth:`wrap_launch_command` can bind the
    profile view over it.  Checking only ``Path.is_file()`` here would reject
    that valid path before the VFS wrapper gets a chance to run.
    """
    exe_path = Path(exe_path)
    if exe_path.is_file():
        return exe_path
    if game is None or not hasattr(game, "get_game_path"):
        return None
    game_path = game.get_game_path()
    if game_path is None:
        return None
    game_path = Path(game_path)
    try:
        relative = exe_path.relative_to(game_path)
    except ValueError:
        return None

    # A physical deploy may have materialised the file with different casing.
    from Utils.games.frameworks import resolve_file_ci
    resolved = resolve_file_ci(game_path, relative)
    if resolved is not None:
        return resolved

    if not getattr(game, "vfs_launch_enabled", False):
        return None
    try:
        from Utils.vfs import virtual_file_path
        return virtual_file_path(game, relative)
    except (OSError, RuntimeError):
        return None


# ---------------------------------------------------------------------------
# exe_launch_mode.json - per-game launch settings
# ---------------------------------------------------------------------------

def _launch_mode_path(game) -> Path | None:
    if game is None:
        return None
    return get_game_config_dir(game.name) / _LAUNCH_MODE_FILE


def _read_launch_mode_data(game) -> dict:
    p = _launch_mode_path(game)
    if p is None or not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_launch_settings_locks = threading.local()


@contextmanager
def launch_settings_file_lock(path: Path):
    from Utils.operations import acquire_resource_operation

    resource = f"launch-settings:{path.expanduser().resolve(strict=False)}"
    held = getattr(_launch_settings_locks, "held", None)
    if held is None:
        held = _launch_settings_locks.held = set()
    if resource in held:
        yield
        return
    with acquire_resource_operation(resource, "launch.settings.write"):
        held.add(resource)
        try:
            yield
        finally:
            held.remove(resource)


@contextmanager
def launch_settings_edit(game):
    paths = {_launch_mode_path(game), exe_args_file(game), get_exe_args_path()}
    paths.discard(None)
    with ExitStack() as stack:
        for path in sorted(paths, key=lambda path: str(path.resolve(strict=False))):
            stack.enter_context(launch_settings_file_lock(path))
        yield


def _write_launch_mode_key(game, key: str, value) -> None:
    """Set (or, when value is falsy-and-poppable, remove) one key."""
    p = _launch_mode_path(game)
    if p is None:
        return
    from Utils.atomic_write import write_atomic_text
    with launch_settings_file_lock(p):
        p.parent.mkdir(parents=True, exist_ok=True)
        data = _read_launch_mode_data(game)
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
        write_atomic_text(p, json.dumps(data, indent=2))


def load_launch_mode(game, exe_name: str) -> str:
    """Saved launch mode for exe_name: 'auto' | 'steam' | 'heroic' |
    'lutris' | 'faugus' | 'bottles' | 'none'."""
    if getattr(game, "_plugin_launcher_entry", None) is not None:
        return "none"
    return _read_launch_mode_data(game).get(exe_name, "auto")


def save_launch_mode(game, exe_name: str, mode: str) -> None:
    _write_launch_mode_key(game, exe_name, mode)


def load_hidden_auto_exes(game) -> set[str]:
    """Exe basenames the user hid from the auto-detected dropdown entries."""
    val = _read_launch_mode_data(game).get("__hidden_auto_exes", [])
    return {str(n) for n in val} if isinstance(val, list) else set()


def hide_auto_exe(game, exe_name: str) -> None:
    """Hide an auto-detected framework exe from the play-bar dropdown."""
    hidden = load_hidden_auto_exes(game)
    hidden.add(exe_name)
    _write_launch_mode_key(game, "__hidden_auto_exes", sorted(hidden))


def load_deploy_before_launch(game) -> bool:
    return bool(_read_launch_mode_data(game).get("__deploy_before_launch", True))


def save_deploy_before_launch(game, enabled: bool) -> None:
    _write_launch_mode_key(game, "__deploy_before_launch", bool(enabled))


def load_capture_logs(game, exe_name: str | None = None) -> bool:
    key = f"__capture_logs_{exe_name}" if exe_name else "__capture_logs"
    return bool(_read_launch_mode_data(game).get(key, False))


def save_capture_logs(game, enabled: bool, exe_name: str | None = None) -> None:
    key = f"__capture_logs_{exe_name}" if exe_name else "__capture_logs"
    _write_launch_mode_key(game, key, True if enabled else None)


def load_launch_with_wayland(game) -> bool:
    """Whether the game's Play entry should request a Wayland backend."""
    entry = getattr(game, "_plugin_launcher_entry", None)
    return entry["wayland"] if entry is not None else bool(_read_launch_mode_data(game).get("__launch_with_wayland", False))


def save_launch_with_wayland(game, enabled: bool) -> None:
    """Persist the off-by-default Wayland launch setting for manager Play."""
    _write_launch_mode_key(
        game, "__launch_with_wayland", True if enabled else None)


_LSFG_DEFAULTS = {
    "enabled": False,
    "backend": "lsfg",
    "mako_dll_path": "",
    "mako_frame_generation": True,
    "mako_frame_generation_model": "mako-fg",
    "mako_fg_mode": "balanced",
    "mako_multiplier": 2,
    "mako_adaptive": True,
    "mako_target_fps": 60,
    "mako_base_fps_cap": 0,
    "mako_max_multiplier": 3,
    "mako_steady_base": True,
    "mako_smooth_cadence": True,
    "mako_real_frame_priority": "auto",
    "mako_cadence_recovery": False,
    "mako_probe_interval": 2.0,
    "dll_path": "",
    "allow_fp16": True,
    "multiplier": 2,
    "flow_scale": 1.0,
    "performance_mode": False,
    "pacing_mode": "vsync",
    "override_present_mode": True,
    "preserve_swapchain_image_count": False,
    "log_level": "info",
    "log_file": "",
    "legacy_hdr_mode": False,
    "legacy_present_mode": "fifo",
}

_LSFG_PROFILE_NAME = "Amethyst"
_LSFG_CONFIG_FILE = "lsfg-vk.toml"


def _normalize_lsfg_settings(settings) -> dict:
    raw = settings if isinstance(settings, dict) else {}
    result = dict(_LSFG_DEFAULTS)
    for key in (
            "enabled", "allow_fp16", "performance_mode",
            "override_present_mode", "preserve_swapchain_image_count",
            "legacy_hdr_mode", "mako_frame_generation", "mako_adaptive",
            "mako_steady_base", "mako_smooth_cadence", "mako_cadence_recovery"):
        value = raw.get(key, result[key])
        result[key] = value if isinstance(value, bool) else str(value).lower() \
            in ("1", "true", "yes", "on")
    result["backend"] = "mako" if raw.get("backend") == "mako" else "lsfg"
    model = raw.get("mako_frame_generation_model")
    if model in ("mako-fg", "lossless-scaling"):
        result["mako_frame_generation_model"] = model
    mode = raw.get("mako_fg_mode")
    if mode in ("quality", "balanced", "performance", "extra-performance"):
        result["mako_fg_mode"] = mode
    priority = raw.get("mako_real_frame_priority", "auto")
    if priority in ("auto", "low", "medium", "high", "very-high"):
        result["mako_real_frame_priority"] = priority
    try:
        interval = float(raw.get("mako_probe_interval", 2.0))
        if 0.1 <= interval <= 3.0:
            result["mako_probe_interval"] = round(interval, 1)
    except (TypeError, ValueError, OverflowError):
        pass
    for key in ("dll_path", "mako_dll_path", "log_file"):
        result[key] = str(raw.get(key, result[key]) or "").strip()
    for key, minimum, maximum in (
            ("mako_multiplier", 2, 5), ("mako_max_multiplier", 2, 5),
            ("mako_target_fps", 30, 240), ("mako_base_fps_cap", 0, 120)):
        try:
            result[key] = max(minimum, min(maximum, int(raw.get(key, result[key]))))
        except (TypeError, ValueError, OverflowError):
            pass
    if result["mako_cadence_recovery"]:
        result["mako_steady_base"] = False
        result["mako_real_frame_priority"] = "auto"
        result["mako_base_fps_cap"] = 0
    try:
        result["multiplier"] = max(1, min(20, int(raw.get("multiplier", 2))))
    except (TypeError, ValueError):
        pass
    try:
        flow = float(raw.get("flow_scale", 1.0))
        result["flow_scale"] = max(0.25, min(1.0, flow))
    except (TypeError, ValueError):
        pass
    pacing = str(raw.get("pacing_mode", "vsync") or "vsync").lower()
    result["pacing_mode"] = pacing if pacing in ("vsync",) else "vsync"
    level = str(raw.get("log_level", "info") or "info").lower()
    result["log_level"] = level if level in (
        "error", "warning", "info", "debug") else "info"
    present = str(raw.get("legacy_present_mode", "fifo") or "fifo").lower()
    result["legacy_present_mode"] = present if present in (
        "fifo", "mailbox", "immediate") else "fifo"
    return result


def load_lsfg_settings(game) -> dict:
    entry = getattr(game, "_plugin_launcher_entry", None)
    if entry is not None:
        return _normalize_lsfg_settings(entry["lsfg"])
    return _normalize_lsfg_settings(
        _read_launch_mode_data(game).get("__lsfg_vk", {}))


def save_lsfg_settings(game, settings: dict) -> None:
    _write_launch_mode_key(game, "__lsfg_vk", _normalize_lsfg_settings(settings))


_MANGOHUD_DEFAULTS = {
    "enabled": False,
    "display": "default",
    "position": "default",
    "fps_limit": 0,
    "extra_options": "",
}
_MANGOHUD_POSITIONS = (
    "default", "top-left", "top-right", "middle-left", "middle-right",
    "bottom-left", "bottom-right", "top-center", "bottom-center",
)


def _normalize_mangohud_settings(settings) -> dict:
    raw = settings if isinstance(settings, dict) else {}
    result = dict(_MANGOHUD_DEFAULTS)
    enabled = raw.get("enabled", False)
    result["enabled"] = enabled if isinstance(enabled, bool) else str(
        enabled).lower() in ("1", "true", "yes", "on")
    display = str(raw.get("display", "default") or "default")
    result["display"] = display if display in (
        "default", "fps_only", "full") else "default"
    position = str(raw.get("position", "default") or "default")
    result["position"] = position if position in _MANGOHUD_POSITIONS \
        else "default"
    try:
        result["fps_limit"] = max(0, min(1000, int(raw.get("fps_limit", 0))))
    except (TypeError, ValueError):
        pass
    result["extra_options"] = str(raw.get("extra_options", "") or "").strip()
    return result


def load_mangohud_settings(game) -> dict:
    entry = getattr(game, "_plugin_launcher_entry", None)
    if entry is not None:
        return _normalize_mangohud_settings(entry["mangohud"])
    return _normalize_mangohud_settings(
        _read_launch_mode_data(game).get("__mangohud", {}))


def save_mangohud_settings(game, settings: dict) -> None:
    _write_launch_mode_key(
        game, "__mangohud", _normalize_mangohud_settings(settings))


def lsfg_config_path(game_or_name) -> Path:
    name = getattr(game_or_name, "name", game_or_name)
    return get_game_config_dir(str(name)) / _LSFG_CONFIG_FILE


def write_lsfg_config(game_or_name, settings: dict) -> Path:
    settings = _normalize_lsfg_settings(settings)
    dll_path = settings["dll_path"] or detect_lsfg_dll()
    if dll_path:
        dll_path = os.path.expandvars(os.path.expanduser(dll_path))
    log_file = settings["log_file"]
    if log_file:
        log_file = os.path.expandvars(os.path.expanduser(log_file))

    def string(value):
        return json.dumps(str(value), ensure_ascii=False)
    lines = ["version = 2", "", "[global]"]
    if dll_path:
        lines.append(f"dll = {string(dll_path)}")
    lines.extend([
        f"allow_fp16 = {str(settings['allow_fp16']).lower()}",
        f"log_level = {string(settings['log_level'])}",
    ])
    if log_file:
        lines.append(f"log_file = {string(log_file)}")
    lines.extend([
        "", "[[profile]]", f"name = {string(_LSFG_PROFILE_NAME)}",
        f"pacing_mode = {string(settings['pacing_mode'])}",
        f"multiplier = {settings['multiplier']}",
        f"flow_scale = {settings['flow_scale']!r}",
        f"performance_mode = {str(settings['performance_mode']).lower()}",
        "override_present_mode = "
        f"{str(settings['override_present_mode']).lower()}",
        "preserve_swapchain_image_count = "
        f"{str(settings['preserve_swapchain_image_count']).lower()}",
        "",
    ])
    path = lsfg_config_path(game_or_name)
    from Utils.atomic_write import write_atomic_text
    write_atomic_text(path, "\n".join(lines))
    return path


def detect_lsfg_dll(*, mako: bool = False) -> str:
    """Return the installed Lossless Scaling DLL, preferring LSFG-VK 2.x."""
    try:
        from Utils.games.frameworks import resolve_file_ci
        from Utils.launchers.steam import find_steam_libraries

        libraries = find_steam_libraries()
    except Exception:
        return ""

    for filename in (("Lossless.dll",) if mako else ("lsfg-vk.dll", "Lossless.dll")):
        relative = Path("Lossless Scaling") / filename
        for common in libraries:
            found = resolve_file_ci(common, relative)
            if found is not None:
                return str(found)
    return ""


def load_launch_toggle(game, key: str, default: bool | None = False) -> bool | None:
    """State of a handler-declared Launch settings checkbox (BaseGame.launch_toggles).

    Per game, not per exe: these describe HOW the game itself starts, and the
    same answer applies however the user got there.
    Handlers can supply values for settings that the game also updates.
    """
    reader = getattr(game, "launch_toggle_value", None)
    val = reader(key) if callable(reader) else None
    if val is None:
        val = _read_launch_mode_data(game).get(f"__toggle_{key}")
    return default if val is None else bool(val)


def save_launch_toggle(game, key: str, enabled: bool | None) -> None:
    writer = getattr(game, "set_launch_toggle_value", None)
    if callable(writer) and writer(key, enabled):
        return
    _write_launch_mode_key(game, f"__toggle_{key}",
                           None if enabled is None else bool(enabled))


def load_proton_override(game, exe_name: str) -> str | None:
    """Saved Proton override name, '' for game default, None if never saved."""
    data = _read_launch_mode_data(game)
    return data.get(f"__proton_override_{exe_name}")


def save_proton_override(game, exe_name: str, proton_name: str) -> None:
    _write_launch_mode_key(game, f"__proton_override_{exe_name}",
                           proton_name if proton_name else None)


def load_launch_options(game, exe_name: str) -> str:
    entry = getattr(game, "_plugin_launcher_entry", None)
    if entry is not None:
        return entry["launch_options"]
    return _read_launch_mode_data(game).get(f"__launch_options_{exe_name}", "")


def save_launch_options(game, exe_name: str, options: str) -> None:
    _write_launch_mode_key(game, f"__launch_options_{exe_name}",
                           options if options else None)


def load_deploy_on_run(game, exe_name: str) -> bool:
    """Whether to deploy the modlist before running this exe (default False)."""
    return bool(_read_launch_mode_data(game).get(f"__deploy_on_run_{exe_name}",
                                                 False))


def save_deploy_on_run(game, exe_name: str, enabled: bool) -> None:
    _write_launch_mode_key(game, f"__deploy_on_run_{exe_name}",
                           True if enabled else None)


def load_jar_runtime(game, exe_name: str) -> str:
    """Saved Java runtime for a .jar entry: 'host' (default) or 'proton'."""
    val = _read_launch_mode_data(game).get(f"__jar_runtime_{exe_name}")
    return val if val == JAR_RUNTIME_PROTON else JAR_RUNTIME_HOST


def save_jar_runtime(game, exe_name: str, runtime: str) -> None:
    _write_launch_mode_key(
        game, f"__jar_runtime_{exe_name}",
        runtime if runtime == JAR_RUNTIME_PROTON else None)


# ---------------------------------------------------------------------------
# exe_args.json - per-exe launch arguments
# ---------------------------------------------------------------------------

def exe_args_file(game) -> Path:
    """The exe_args.json to use for *game*'s active profile.

    Profiles with the profile_specific_mods flag store args inside the profile
    dir so each profile can have independent tool output paths; everything
    else shares the global file.
    """
    try:
        active_dir = getattr(game, "_active_profile_dir", None)
        if active_dir is not None:
            from Utils.profiles.state import profile_uses_specific_mods
            if profile_uses_specific_mods(Path(active_dir)):
                return get_profile_exe_args_path(Path(active_dir))
    except Exception:
        pass
    return get_exe_args_path()


def load_exe_args(game, exe_name: str) -> str:
    """Saved args for an exe, profile-local file first, then the global file."""
    entry = getattr(game, "_plugin_launcher_entry", None)
    if entry is not None:
        return entry["arguments"]
    try:
        profile_file = exe_args_file(game)
        if profile_file.is_file():
            data = json.loads(profile_file.read_text(encoding="utf-8"))
            if exe_name in data:
                return data[exe_name]
    except (OSError, ValueError):
        pass
    try:
        data = json.loads(get_exe_args_path().read_text(encoding="utf-8"))
        return data.get(exe_name, "")
    except (OSError, ValueError):
        return ""


def save_exe_args(game, exe_name: str, args_str: str) -> None:
    p = exe_args_file(game)
    from Utils.atomic_write import write_atomic_text
    try:
        with launch_settings_file_lock(p):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            data[exe_name] = args_str
            p.parent.mkdir(parents=True, exist_ok=True)
            write_atomic_text(p, json.dumps(data, indent=2))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Launch options parser (Steam-style)
# ---------------------------------------------------------------------------

_ENV_VAR_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')

_NATIVE_WAYLAND_ENV = {
    "SDL_VIDEODRIVER": "wayland",
    "QT_QPA_PLATFORM": "wayland",
    "GDK_BACKEND": "wayland",
}
_WAYLAND_ENV_KEYS = (
    "PROTON_ENABLE_WAYLAND", *_NATIVE_WAYLAND_ENV, "SDL_DYNAMIC_API")

_LSFG_ENV_KEYS = (
    "LSFGVK_ENV",
    "LSFGVK_CONFIG",
    "LSFGVK_PROFILE",
    "LSFGVK_DLL_PATH",
    "LSFGVK_NO_FP16",
    "LSFGVK_LOG_LEVEL",
    "LSFGVK_LOG_FILE",
    "LSFGVK_MULTIPLIER",
    "LSFGVK_FLOW_SCALE",
    "LSFGVK_PERFORMANCE_MODE",
    "LSFGVK_PACING_MODE",
    "LSFGVK_OVERRIDE_PRESENT_MODE",
    "LSFGVK_PRESERVE_SWAPCHAIN_IMAGE_COUNT",
    "LSFG_LEGACY",
    "LSFG_DLL_PATH",
    "LSFG_MULTIPLIER",
    "LSFG_FLOW_SCALE",
    "LSFG_PERFORMANCE_MODE",
    "LSFG_HDR_MODE",
    "LSFG_EXPERIMENTAL_PRESENT_MODE",
)


def split_preserving_backslash(s: str) -> list:
    """shlex.split but without treating ``\\`` as an escape character.

    Steam-style options for a Windows target contain paths like
    ``C:\\java8\\bin\\java.exe``; the default POSIX shlex would strip the
    backslashes (turning it into ``C:java8binjava.exe``). We keep whitespace
    splitting and quotes but disable escapes so Windows paths survive.
    """
    lex = shlex.shlex(s, posix=True)
    lex.whitespace_split = True
    lex.escape = ""  # don't treat backslash as an escape char
    try:
        return list(lex)
    except ValueError:
        return s.split()


def parse_launch_options(opts: str, command: list,
                         split_fn=shlex.split) -> tuple[dict, list]:
    """Parse Steam-style launch options into (env_vars, final_command).

    Tokens matching KEY=VALUE are extracted as environment variables.
    If ``%command%`` is present it is replaced by the actual *command* list
    (wrappers before it are prepended; tokens after it are appended).
    If ``%command%`` is absent the remaining tokens are appended as a suffix.
    An existing Flatpak host portal stays outside the wrapped command.

    *split_fn* tokenises each side; pass ``split_preserving_backslash`` when the
    options carry Windows paths (jar launches) so backslashes aren't eaten.
    """
    opts = (opts or "").strip()
    if not opts:
        return {}, list(command)

    if (len(command) >= 2
            and Path(command[0]).name == "flatpak-spawn"
            and command[1] == "--host"):
        index = 2
        while index < len(command) and command[index].startswith("--"):
            token = command[index]
            index += 1
            if token == "--":
                break
        env_vars, wrapped = parse_launch_options(
            opts, command[index:], split_fn=split_fn)
        return env_vars, [*command[:index], *wrapped]

    env_vars: dict = {}

    if "%command%" in opts:
        idx = opts.index("%command%")
        prefix_str = opts[:idx]
        suffix_str = opts[idx + len("%command%"):]

        try:
            prefix_tokens = split_fn(prefix_str)
        except ValueError:
            prefix_tokens = prefix_str.split()
        try:
            suffix_tokens = split_fn(suffix_str)
        except ValueError:
            suffix_tokens = suffix_str.split()

        wrappers: list = []
        for token in prefix_tokens:
            if _ENV_VAR_RE.match(token):
                k, v = token.split("=", 1)
                env_vars[k] = v
            else:
                wrappers.append(token)

        suffix: list = []
        for token in suffix_tokens:
            if _ENV_VAR_RE.match(token):
                k, v = token.split("=", 1)
                env_vars[k] = v
            else:
                suffix.append(token)

        return env_vars, wrappers + list(command) + suffix
    else:
        try:
            tokens = split_fn(opts)
        except ValueError:
            tokens = opts.split()

        suffix = []
        for token in tokens:
            if _ENV_VAR_RE.match(token):
                k, v = token.split("=", 1)
                env_vars[k] = v
            else:
                suffix.append(token)

        return env_vars, list(command) + suffix


def _is_native_unity_player(exe_path: "Path | None") -> bool:
    """Whether *exe_path* has the normal Unity Linux player layout."""
    if exe_path is None:
        return False
    exe_path = Path(exe_path)
    if (exe_path.parent / "UnityPlayer.so").is_file():
        return True
    data_name = f"{exe_path.stem}_Data".casefold()
    try:
        return any(
            child.is_dir() and child.name.casefold() == data_name
            for child in exe_path.parent.iterdir()
        )
    except OSError:
        return False


def apply_wayland_launch_setting(
        game, env: dict, command: list[str], *, native: bool,
        exe_path: "Path | None" = None, log_fn=_noop_log,
        log_prefix: str = "Play",
        enabled: "bool | None" = None) -> list[str]:
    """Apply the saved Wayland request to a concrete launch environment.

    Proton consumes ``PROTON_ENABLE_WAYLAND``. Native games commonly select
    their backend through SDL, Qt or GTK; Unity Linux players additionally
    require their documented ``-force-wayland`` argument.
    """
    command = list(command)
    if enabled is None:
        enabled = load_launch_with_wayland(game)
    if not enabled:
        return command

    env["PROTON_ENABLE_WAYLAND"] = "1"
    custom_message = None
    if native:
        env.update(_NATIVE_WAYLAND_ENV)
        customize_env = getattr(game, "customize_native_wayland_env", None)
        if callable(customize_env):
            result = customize_env(env, command)
            if isinstance(result, str):
                custom_message = result
        if (_is_native_unity_player(exe_path)
                and "-force-wayland" not in command):
            command.append("-force-wayland")
    log_fn(f"{log_prefix}: {custom_message or 'Launch with Wayland enabled.'}")
    return command


def apply_lsfg_launch_setting(game, env: dict, *, log_fn=_noop_log,
                              log_prefix: str = "Play", settings=None) -> None:
    settings = load_lsfg_settings(game) if settings is None else _normalize_lsfg_settings(settings)
    env["AMM_MAKO_LAUNCH"] = "0"
    if not settings["enabled"]:
        return

    if settings["backend"] == "mako":
        from Utils.executables.mako import apply_environment
        for key in _LSFG_ENV_KEYS:
            env.pop(key, None)
        env.update(DISABLE_LSFG="1", DISABLE_LSFGVK="1")
        apply_environment(game, settings, env)
        mode = (f"adaptive, target {settings['mako_target_fps']} FPS, "
                f"ceiling {settings['mako_max_multiplier']}×"
                if settings["mako_adaptive"] else
                f"fixed {settings['mako_multiplier']}×")
        state = "on" if settings["mako_frame_generation"] else "off"
        log_fn(f"{log_prefix}: MAKO enabled ({mode}, generation {state}).")
        return

    env["DISABLE_MAKO"] = "1"
    env.pop("MAKO_CONFIG", None)
    env.pop("DISABLE_LSFG", None)
    env.pop("DISABLE_LSFGVK", None)
    for key in _LSFG_ENV_KEYS:
        env.pop(key, None)

    flow = f"{settings['flow_scale']:.2f}".rstrip("0").rstrip(".")
    dll_path = settings["dll_path"] or detect_lsfg_dll()
    if dll_path:
        dll_path = os.path.expandvars(os.path.expanduser(dll_path))
        env["LSFG_DLL_PATH"] = dll_path

    try:
        config_path = write_lsfg_config(game, settings)
    except OSError as exc:
        log_fn(f"{log_prefix}: could not write the LSFG-VK live config; "
               f"using launch-time settings instead ({exc}).")
        env["LSFGVK_ENV"] = "1"
        env["LSFGVK_NO_FP16"] = "0" if settings["allow_fp16"] else "1"
        env["LSFGVK_LOG_LEVEL"] = settings["log_level"]
        env["LSFGVK_MULTIPLIER"] = str(settings["multiplier"])
        env["LSFGVK_FLOW_SCALE"] = flow
        env["LSFGVK_PERFORMANCE_MODE"] = (
            "1" if settings["performance_mode"] else "0")
        env["LSFGVK_PACING_MODE"] = settings["pacing_mode"]
        env["LSFGVK_OVERRIDE_PRESENT_MODE"] = (
            "1" if settings["override_present_mode"] else "0")
        env["LSFGVK_PRESERVE_SWAPCHAIN_IMAGE_COUNT"] = (
            "1" if settings["preserve_swapchain_image_count"] else "0")
        if dll_path:
            env["LSFGVK_DLL_PATH"] = dll_path
        log_file = settings["log_file"]
        if log_file:
            env["LSFGVK_LOG_FILE"] = os.path.expandvars(
                os.path.expanduser(log_file))
    else:
        env["LSFGVK_CONFIG"] = str(config_path)
        env["LSFGVK_PROFILE"] = _LSFG_PROFILE_NAME

    # Faugus-compatible variables keep LSFG-VK 1.x installations working.
    # Version 2.x ignores these and consumes the LSFGVK_* values above.
    env["LSFG_LEGACY"] = "1"
    env["LSFG_MULTIPLIER"] = str(settings["multiplier"])
    env["LSFG_FLOW_SCALE"] = flow
    env["LSFG_PERFORMANCE_MODE"] = (
        "1" if settings["performance_mode"] else "0")
    env["LSFG_HDR_MODE"] = "1" if settings["legacy_hdr_mode"] else "0"
    env["LSFG_EXPERIMENTAL_PRESENT_MODE"] = settings[
        "legacy_present_mode"]

    log_fn(
        f"{log_prefix}: LSFG-VK enabled "
        f"({settings['multiplier']}×, flow {flow}, "
        f"performance={'on' if settings['performance_mode'] else 'off'}).")


def apply_mangohud_launch_setting(game, env: dict, *, log_fn=_noop_log,
                                  log_prefix: str = "Play", settings=None) -> None:
    settings = load_mangohud_settings(game) if settings is None else _normalize_mangohud_settings(settings)
    if not settings["enabled"]:
        return

    env["MANGOHUD"] = "1"
    options = []
    if settings["display"] == "fps_only":
        options.append("preset=1")
    elif settings["display"] == "full":
        options.append("full")
    if settings["position"] != "default":
        options.append(f"position={settings['position']}")
    if settings["fps_limit"]:
        options.append(f"fps_limit={settings['fps_limit']}")
    extra = settings["extra_options"].strip(" ,")
    if extra:
        options.append(extra)
    if options:
        existing = env.get("MANGOHUD_CONFIG", "").strip(" ,")
        env["MANGOHUD_CONFIG"] = ",".join(
            [existing or "read_cfg", *options])
    log_fn(f"{log_prefix}: MangoHud enabled.")


def _forward_env_through_flatpak_spawn(
        command: list[str], env: dict, keys: tuple[str, ...]) -> list[str]:
    command = list(command)
    if (len(command) < 2
            or Path(command[0]).name != "flatpak-spawn"
            or command[1] != "--host"):
        return command
    existing = {
        token[len("--env="):].split("=", 1)[0]
        for token in command
        if token.startswith("--env=") and "=" in token[len("--env="):]
    }
    forwarded = [
        f"--env={key}={env[key]}"
        for key in keys
        if key in env and key not in existing
    ]
    return [*command[:2], *forwarded, *command[2:]]


def forward_wayland_env_through_flatpak_spawn(
        command: list[str], env: dict) -> list[str]:
    """Carry an explicit native Wayland request across a host portal."""
    return _forward_env_through_flatpak_spawn(
        command, env, _WAYLAND_ENV_KEYS)


def forward_manager_env_through_flatpak_spawn(
        command: list[str], env: dict) -> list[str]:
    """Carry manager-owned game settings across a native host portal."""
    from Utils.executables.mako import ENV_KEYS
    overlay_keys = ()
    if (env.get("LD_PRELOAD")
            and env.get("_AMM_STEAM_OVERLAY_PRELOAD") == env["LD_PRELOAD"]):
        overlay_keys = ("LD_PRELOAD", "ENABLE_VK_LAYER_VALVE_steam_overlay_1")
    return _forward_env_through_flatpak_spawn(
        command, env, (*_WAYLAND_ENV_KEYS, *_LSFG_ENV_KEYS, *ENV_KEYS,
                       "DISABLE_LSFG", "DISABLE_LSFGVK",
                       "MANGOHUD", "MANGOHUD_CONFIG",
                       "MANGOHUD_CONFIGFILE", "MANGOHUD_DLSYM", *overlay_keys))


# ---------------------------------------------------------------------------
# Game exe resolution + install detection
# ---------------------------------------------------------------------------

def resolve_game_exe(game) -> Path | None:
    """Resolve the game's launch exe on disk.

    exe_name / exe_name_alts against game_path, recursive fallback for bare
    names (UE5 games keep the exe in Binaries/Win64/); a present
    preferred_launch_exe (e.g. a script extender) wins.
    """
    if game is None:
        return None
    game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
    if game_path is None:
        return None
    exe_name = getattr(game, "exe_name", None)
    exe_name_alts = list(getattr(game, "exe_name_alts", []) or [])
    candidates_rel = [n for n in [exe_name, *exe_name_alts] if n]

    found_exe: Path | None = None
    for rel in candidates_rel:
        candidate = game_path / rel
        if candidate.is_file():
            found_exe = candidate
            break
    if found_exe is None:
        try:
            for rel in candidates_rel:
                bare = Path(rel).name
                for hit in game_path.rglob(bare):
                    if hit.is_file():
                        found_exe = hit
                        break
                if found_exe is not None:
                    break
        except OSError:
            pass

    preferred_rel = getattr(game, "preferred_launch_exe", "")
    if preferred_rel:
        preferred = game_path / preferred_rel
        if preferred.is_file():
            return preferred
    return found_exe


def game_exe_key(game) -> str:
    """The exe filename used to key the game's launch settings.

    Matches Tk, which keys exe_launch_mode.json by the resolved dropdown
    entry's filename (the preferred launch exe when present). Falls back to
    the configured exe_name when nothing resolves on disk.
    """
    resolved = resolve_game_exe(game)
    if resolved is not None:
        return resolved.name
    preferred_rel = getattr(game, "preferred_launch_exe", "")
    if preferred_rel:
        return Path(preferred_rel).name
    exe_name = getattr(game, "exe_name", None)
    return Path(exe_name).name if exe_name else ""


def effective_steam_id(game) -> str:
    from Utils.launchers.steam import game_steam_id
    return game_steam_id(game)


def set_game_steam_context(env: dict, steam_id: str) -> None:
    """Pin a child process to the Steam app it is about to launch.

    Amethyst itself may have been started by Steam/Gaming Mode, in which case
    its environment carries the non-Steam shortcut's IDs.  ``setdefault``
    would preserve that unrelated context and can make SteamAPI/DLC checks in
    the child resolve against the manager rather than the game.
    """
    app_id = str(steam_id)
    env["SteamAppId"] = app_id
    env["SteamGameId"] = app_id
    env["SteamOverlayGameId"] = app_id
    env["STEAM_COMPAT_APP_ID"] = app_id


def _without_amethyst_steam_handoff(options: str, game) -> str | None:
    """Remove Amethyst's own wrapper from saved Steam launch options.

    Return the options remaining after the handoff, ``"%command%"`` when
    there are no additional options, or ``None`` when this is not Amethyst's
    handoff. User environment, wrappers, and suffix arguments surrounding the
    handoff must survive when the manager launches the game directly.
    """
    if not options or "%command%" not in options:
        return None
    prefix, suffix = options.split("%command%", 1)
    try:
        tokens = shlex.split(prefix)
    except ValueError:
        return None
    if not tokens:
        return None
    game_id = str(getattr(game, "game_id", "") or "")
    if not game_id:
        return None

    def _remaining_options(remaining: list[str]) -> str:
        before = shlex.join(remaining)
        return f"{before + ' ' if before else ''}%command%{suffix}"

    # Current handoffs use a stable short script so Steam's saved command does
    # not depend on an AppImage mount or source-checkout path. Profile-pinned
    # variants add ``-profile-<10 hex chars>`` to the same generated basename.
    # Match only that exact directory/name contract; an unrelated user wrapper
    # elsewhere must still be replayed by manager launches.
    try:
        from Utils.launchers.handoff import launch_handoff_script_path
        expected = launch_handoff_script_path(game).resolve(strict=False)
        profile_name = re.compile(
            rf"{re.escape(expected.stem)}-profile-[0-9a-f]{{10}}\.sh"
        )
        for index, token in enumerate(tokens[:-1]):
            candidate = Path(token).expanduser().resolve(strict=False)
            if tokens[index + 1] == "--" \
                    and candidate.parent == expected.parent and (
                    candidate.name == expected.name
                    or profile_name.fullmatch(candidate.name)):
                return _remaining_options(
                    tokens[:index] + tokens[index + 2:])
    except (OSError, RuntimeError, ValueError):
        # The legacy inline check below remains usable if the configured data
        # root cannot currently be resolved.
        pass

    # Older handoffs embedded the full CLI invocation. Everything through its
    # ``--`` belongs to Amethyst; anything after that marker is a user wrapper.
    for index in range(len(tokens) - 1):
        if tokens[index] != "launch" or tokens[index + 1] != game_id:
            continue
        try:
            marker = tokens.index("--", index + 2)
        except ValueError:
            return None
        return _remaining_options(tokens[marker + 1:])
    return None


def _is_amethyst_steam_handoff(options: str, game) -> bool:
    """Whether saved Steam options contain Amethyst's own launch handoff."""
    return _without_amethyst_steam_handoff(options, game) is not None


def _direct_steam_launch_options_for_game(
        game, log_fn=_noop_log, *, log_prefix: str = "Run EXE") -> str:
    """Steam options that are safe to replay during a direct game launch.

    Steam applies Amethyst's generated handoff when Steam owns the launch.
    A launch already running inside Amethyst must not replay that command or
    it recursively invokes ``cli.py launch`` and tries to deploy the profile
    a second time.  Keep the raw reader separate because the Steam-owned
    launcher-swap path still needs to compare Steam's actual saved options.
    """
    options = steam_launch_options_for_game(game, log_fn)
    remaining = _without_amethyst_steam_handoff(options, game)
    if remaining is not None:
        log_fn(
            f"{log_prefix}: ignoring Amethyst's Steam VFS handoff while "
            "already launching from Amethyst."
        )
        return remaining
    return options


def _prepare_native_game_launch(game, exe_path: Path, env: dict,
                                log_fn=_noop_log) -> "tuple[dict, list[str]] | None":
    """Build the canonical command/environment for a native game binary.

    Both profile-VFS Play and an explicit ``Run Via: None`` are direct native
    launches. Keep them on one path so Steam app identity, saved arguments,
    handler defaults and Steam-style Launch Options cannot drift apart.
    """
    # Never let a game inherit Amethyst's non-Steam-shortcut identity from
    # Gaming Mode. Pin the child only when this is a real Steam-library
    # install with a resolvable app ID; standalone native games stay neutral.
    for key in _STEAM_APP_CONTEXT_KEYS:
        env.pop(key, None)
    is_steam_install = game_is_steam_install(game)
    steam_id = ""
    if is_steam_install:
        steam_id = effective_steam_id(game)
        if steam_id:
            set_game_steam_context(env, steam_id)
            log_fn(f"Play: native Steam app context: {steam_id}")

    # Launcher Settings uses the normal resolved game key. Unified depots can
    # select a Linux VFS alternative while the UI remains keyed by the
    # declared Windows primary, so using exe_path.name alone loses settings.
    settings_key = game_exe_key(game) or exe_path.name
    try:
        extra_args = shlex.split(load_exe_args(game, settings_key))
    except ValueError as exc:
        reason = f"invalid launch arguments: {exc}"
        log_fn(f"Play: {reason}")
        launch_report.mark_failed(launch_report.actionable(reason), step="invalid_launch_arguments", error=exc)
        return None

    try:
        declared = game.default_launch_args_for_exe(exe_path.name)
    except AttributeError:
        declared = getattr(game, "default_launch_args", []) or []
    default_args = [
        str(arg) for arg in declared
        if str(arg) not in extra_args
    ]
    if default_args:
        log_fn("Play: adding default launch args: " + " ".join(default_args))
    command = [str(exe_path), *default_args, *extra_args]

    launch_opts = load_launch_options(game, settings_key)
    if not launch_opts:
        launch_opts = _direct_steam_launch_options_for_game(
            game, log_fn, log_prefix="Play")
    env_updates, command = parse_launch_options(launch_opts, command)
    if env_updates:
        env.update(env_updates)
    if not command:
        reason = "launch options produced no command"
        log_fn(f"Play: {reason}.")
        launch_report.mark_failed(launch_report.actionable(reason), step="empty_launch_command")
        return None
    command = apply_wayland_launch_setting(
        game, env, command, native=True, exe_path=exe_path, log_fn=log_fn)
    from Utils.launchers.steam_overlay import apply_steam_overlay
    apply_steam_overlay(
        env, steam_game=bool(is_steam_install and steam_id),
        explicit_preload="LD_PRELOAD" in env_updates, log_fn=log_fn)
    from Utils.executables.mako import wrap_command
    try:
        apply_lsfg_launch_setting(game, env, log_fn=log_fn)
        apply_mangohud_launch_setting(game, env, log_fn=log_fn)
        runtime_appid = getattr(game, "native_steam_runtime_appid", "")
        if runtime_appid:
            from Utils.launchers.steam import native_steam_runtime_command
            env.update(steam_compat_mounts(game, exe_path, env=env))
            game_path = game.get_game_path()
            if game_path is not None:
                env["STEAM_COMPAT_INSTALL_PATH"] = str(game_path)
            command = native_steam_runtime_command(
                runtime_appid, command, env=env, cwd=exe_path.parent)
            log_fn(f"Play: prepared native Steam Linux Runtime (app ID {runtime_appid}).")
        command = wrap_command(command, env, log_fn=log_fn)
    except (OSError, RuntimeError) as exc:
        log_fn(f"Play: {exc}")
        launch_report.mark_failed(launch_report.actionable(str(exc)), step="prepare_native_runtime", error=exc)
        return None

    if (is_steam_install and steam_id
            and getattr(game, "native_steam_client_required", False)):
        from Utils.launchers.steam_client import ensure_steam_client_running
        if not ensure_steam_client_running(log_fn=log_fn):
            reason = (
                "Steam is required by this native game but its client did "
                "not become ready. Start/sign in to Steam and try again."
            )
            log_fn(f"Play: refusing to launch - {reason}")
            launch_report.mark_failed(launch_report.actionable(reason), step="steam_client_unavailable")
            return None
    return env, command


def _require_direct_steam_client(game, log_fn=_noop_log) -> bool:
    """Ensure a Steam client is running before a direct Steam launch."""
    if not game_is_steam_install(game):
        return True
    from Utils.launchers.steam import steam_client_running
    if steam_client_running(strict=True):
        return True
    from Utils.launchers.steam_client import ensure_steam_client_running
    if ensure_steam_client_running(log_fn=log_fn):
        return True
    reason = (
        "Steam is required by this game, but Amethyst could not start or "
        "confirm a running client. Finish starting/signing in to Steam, then "
        "press Play again."
    )
    log_fn(f"Play: refusing to launch - {reason}")
    launch_report.mark_failed(launch_report.actionable(reason), step="steam_client_unavailable")
    return False


def path_is_steam_install(game_path) -> bool:
    """True if *game_path* lives inside a Steam library."""
    if game_path is None:
        return False
    from Utils.launchers.steam import find_steam_libraries
    try:
        resolved = game_path.resolve()
        for lib in find_steam_libraries():
            if resolved.is_relative_to(lib.resolve()):
                return True
    except Exception:
        pass
    return False


def game_is_steam_install(game) -> bool:
    """True if the active game folder lives inside a Steam library."""
    from amethyst_plugins.launchers import identity
    if identity(game):
        return False
    game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
    return path_is_steam_install(game_path)


def _saved_launcher_id(game, key: str) -> str:
    """Launcher id saved for the game's ACTIVE profile, or "".

    Goes through the handler, which overlays the active profile's pinned
    override on paths.json - a profile pointed at a different install of the
    same game must launch its own, not the default profile's. Falls back to a
    plain paths.json read for objects that predate the accessor.
    """
    getter = getattr(game, "get_saved_launcher_id", None)
    if callable(getter):
        try:
            return (getter(key) or "").strip()
        except Exception:
            return ""
    if not hasattr(game, "name"):
        return ""
    try:
        paths_file = get_game_config_path(game.name)
        if paths_file.is_file():
            data = json.loads(paths_file.read_text(encoding="utf-8"))
            return str((data or {}).get(key, "") or "").strip()
    except (OSError, json.JSONDecodeError):
        pass
    return ""


def heroic_app_names_for_launch(game) -> list:
    """Heroic app names for launch - handler-declared names and the value
    saved in paths.json at configure time are authoritative; the exe scan
    runs only when neither is set, since generic launcher names collide
    across games (e.g. FalloutLauncher.exe ships with both Fallout 3 GOTY
    and classic Fallout on GOG)."""
    from Games.heroic_appnames import canonical_heroic_app_name

    names = [n for n in (getattr(game, "heroic_app_names", []) or []) if n]
    saved = _saved_launcher_id(game, "heroic_app_name")
    if saved and saved not in names:
        # Saved first: it records what configure actually resolved to, so it
        # beats the handler's declared list.
        saved = canonical_heroic_app_name(getattr(game, "game_id", ""), saved)
        if saved in names:
            names.remove(saved)
        names.insert(0, saved)
    if names:
        return names

    from Utils.launchers.heroic import find_heroic_app_name_by_exe
    exe_names = [getattr(game, "exe_name", None)]
    exe_names += list(getattr(game, "exe_name_alts", []) or [])
    for exe in [e for e in exe_names if e]:
        try:
            found = find_heroic_app_name_by_exe(exe)
        except Exception:
            found = None
        if found and found not in names:
            names.append(found)
    return names


def game_is_heroic_install(game) -> bool:
    app_names = heroic_app_names_for_launch(game)
    if not app_names:
        return False
    from Utils.launchers.heroic import find_heroic_launch_info
    try:
        return find_heroic_launch_info(app_names) is not None
    except Exception:
        return False


def lutris_slugs_for_launch(game) -> list:
    """Lutris slugs for launch - detected by matching the game's exe against
    Lutris's installed games, plus the saved paths.json value (written when
    the game was configured via Lutris detection)."""
    from Utils.launchers.lutris import find_lutris_slugs_by_exes
    exe_names = [getattr(game, "exe_name", None)]
    exe_names += list(getattr(game, "exe_name_alts", []) or [])
    try:
        # One pass over Lutris's DB + YAML for all names - per-name lookups
        # re-scanned everything once per alt on every Play click.
        slugs = find_lutris_slugs_by_exes([e for e in exe_names if e])
    except Exception:
        slugs = []

    if not slugs:
        saved = _saved_launcher_id(game, "lutris_slug")
        if saved:
            slugs = [saved]
    return slugs


def game_is_lutris_install(game) -> bool:
    slugs = lutris_slugs_for_launch(game)
    if not slugs:
        return False
    from Utils.launchers.lutris import find_lutris_launch_info
    try:
        return find_lutris_launch_info(slugs) is not None
    except Exception:
        return False


def faugus_gameids_for_launch(game) -> list:
    """Faugus gameids for launch - detected by matching the game's exe
    against Faugus's games.json, plus the saved paths.json value (written
    when the game was configured via Faugus detection)."""
    from Utils.launchers.faugus import find_faugus_gameids_by_exes
    exe_names = [getattr(game, "exe_name", None)]
    exe_names += list(getattr(game, "exe_name_alts", []) or [])
    try:
        gameids = find_faugus_gameids_by_exes([e for e in exe_names if e])
    except Exception:
        gameids = []

    if not gameids:
        saved = _saved_launcher_id(game, "faugus_gameid")
        if saved:
            gameids = [saved]
    return gameids


def game_is_faugus_install(game) -> bool:
    gameids = faugus_gameids_for_launch(game)
    if not gameids:
        return False
    from Utils.launchers.faugus import find_faugus_launch_info
    try:
        return find_faugus_launch_info(gameids) is not None
    except Exception:
        return False


def bottles_programs_for_launch(game, *, force=False) -> list[str]:
    saved = _saved_launcher_id(game, "bottles_program")
    if saved:
        return [saved]
    if not force and any(_saved_launcher_id(game, key) for key in
                         ("shortcut_appid", "heroic_app_name", "lutris_slug", "faugus_gameid")):
        return []
    from Utils.launchers.bottles import find_bottles_programs_by_exes
    exe_names = [getattr(game, "exe_name", None),
                 *(getattr(game, "exe_name_alts", []) or [])]
    try:
        path = game.get_game_path() if hasattr(game, "get_game_path") else None
        return find_bottles_programs_by_exes(exe_names, path)
    except Exception:
        return []


def launch_via_bottles(program_ids: list, log_fn=_noop_log,
                       process_markers=None) -> bool:
    from Utils.launchers.bottles import find_bottles_launch_info, bottles_launch_commands
    program = find_bottles_launch_info(program_ids)
    if program is None:
        log_fn("Play: game not found in Bottles library.")
        return False
    launch_report.set_route("bottles")
    log_fn(f"Play: launching via Bottles ({program.bottle}: {program.name}) ...")
    game_process.arm_external(process_markers or (), "Bottles")
    candidates = bottles_launch_commands(program)

    def _try(idx):
        if idx >= len(candidates):
            msg = "Play error: could not reach Bottles (no working launcher)."
            log_fn(msg)
            launch_report.mark_failed(msg, step="launcher_handoff_failed")
            return
        spawn_watched(candidates[idx], f"Play Bottles: {program.name}", log_fn,
                      on_fail=lambda: _try(idx + 1), log_success=True)

    _try(0)
    return True


# ---------------------------------------------------------------------------
# Steam / Heroic / Lutris / Faugus launch
# ---------------------------------------------------------------------------

def spawn_process_watched(cmd: list, *, env: "dict | None" = None,
                          cwd=None, label: str, log_fn=_noop_log) -> None:
    """Popen *cmd* detached and watch its exit so failures aren't silent.

    The old ``Popen(..., stdout=DEVNULL, stderr=DEVNULL)`` pattern made a
    Proton/game process that died instantly (bad prefix, missing runtime,
    umu error) indistinguishable from a successful launch - the log ended at
    "launching …" and the Play button looked like it did nothing.

    stderr goes to a *file* (not a pipe: a pipe would EPIPE the game if
    our app exits first, and a full pipe buffer could block it); a daemon
    thread waits for the exit and logs the code plus a stderr tail. The exit
    line also fires on a normal quit hours later - that's fine, it confirms
    the lifecycle in the session log.

    Every standard handle must also be a concrete, queryable file. A
    desktop-started Flatpak can inherit an anonymous stdin from its launcher;
    after ``flatpak-spawn --host`` GE-Proton10-33's Wine cold boot crashes in
    ``NtQueryInformationFile/get_std_handle`` (exit 245) before the game
    starts. Use /dev/null for stdin and named files for captured output.
    ``tempfile.TemporaryFile`` is an anonymous O_TMPFILE fd and triggers the
    same Wine bug. Verified against the GE-Proton10-33 coredumps.
    """
    from concurrent.futures import Future
    import tempfile
    import time

    errfile = None
    try:
        errfile = launch_logs.open_output()
    except OSError as exc:
        log_fn(f"{label}: could not capture launch output: {exc}")
    try:
        # Flatpak gives the app a private /tmp. A named file created there is
        # still effectively anonymous after flatpak-spawn hands its descriptor
        # to a host process: the host cannot resolve the sandbox-only pathname,
        # and GE-Proton10's Wine crashes while querying that std handle. XDG's
        # per-app cache lives below ~/.var/app in Flatpak and is visible at the
        # same absolute path from both namespaces. It is also the normal cache
        # location for native/AppImage builds.
        cache_base = Path(
            os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        capture_dir = cache_base / "AmethystModManager"
        capture_dir.mkdir(parents=True, exist_ok=True)
        if errfile is None:
            errfile = tempfile.NamedTemporaryFile(
                prefix="amm-launch-stderr-", dir=capture_dir)
    except Exception:
        # /dev/null remains a concrete standard handle. Do not fall back to
        # tempfile's private /tmp, which recreates the Wine crash above.
        pass
    cmd, env = game_process.prepare_spawn(cmd, env)
    # After prepare_spawn, so the `flatpak run` it may have rewritten is the
    # command actually inspected.
    from Utils.environment.xdg import strip_sandbox_display_env
    env = strip_sandbox_display_env(cmd, env)
    stdout = errfile if launch_logs.active() and errfile is not None else subprocess.DEVNULL
    rep = launch_report.current()
    spawned: Future[subprocess.Popen] = Future()
    registered = threading.Event()

    def _spawn_and_watch() -> None:
        # Bubblewrap's --die-with-parent tracks the spawning thread on Linux.
        try:
            proc = subprocess.Popen(
                cmd,
                env=env,
                cwd=str(cwd) if cwd is not None else None,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=errfile if errfile is not None else subprocess.DEVNULL,
                start_new_session=True,
            )
        except BaseException as exc:
            spawned.set_exception(exc)
            return
        started = time.monotonic()
        spawned.set_result(proc)
        registered.wait()
        rc = proc.wait()
        # Read stderr BEFORE reporting the exit: a launcher that refuses to
        # start (me3 with no matching Proton, say) explains itself there, and
        # that explanation is what the failure popup should show instead of a
        # bare exit code.
        tail = None
        if errfile is not None:
            try:
                errfile.seek(0, os.SEEK_END)
                size = errfile.tell()
                offset = max(0, size - 4096)
                errfile.seek(offset)
                captured = errfile.read(4096).decode(errors="replace")
                tail = captured.strip()
            except Exception:
                pass
            finally:
                try:
                    errfile.close()
                except Exception:
                    pass
        launch_report.mark_exit(rep, started, rc, label, stderr_tail=tail)
        elapsed = time.monotonic() - started
        if rc == 0 and elapsed > launch_report.EARLY_EXIT_SECONDS:
            log_fn(f"{label}: exited cleanly (rc=0)")
            return
        if rc == 0:
            # rc=0 seconds after starting is not a played session: the game
            # started and then bailed, and whatever it said went to stderr.
            # Reporting that as a clean exit and DROPPING the output left
            # "it launches and instantly closes" with nothing to diagnose.
            # Not a failure though - a launcher that hands the game off to
            # another process (`flatpak run` on the OpenMW launcher, a Steam
            # URL) legitimately exits 0 straight away.
            log_fn(f"{label}: exited cleanly (rc=0) after {elapsed:.1f}s - too "
                   "soon to be a played session; its output follows (empty "
                   "means it handed off to another process).")
        else:
            log_fn(f"{label}: exited with code {rc} after {elapsed:.1f}s")
        for line in (tail or "").splitlines()[-8:]:
            if line.strip():
                log_fn(f"{label}:   {line}")

    try:
        try:
            threading.Thread(target=_spawn_and_watch, daemon=True).start()
            proc = spawned.result()
        except Exception as e:
            if errfile is not None:
                errfile.close()
            log_fn(f"{label} error: {e}")
            launch_report.mark_failed(f"{label} could not be started - {e}",
                                      step="spawn_process", error=e)
            return
        log_fn(f"{label}: started (pid {proc.pid})")
        if rep is not None:
            rep.mark_spawned()
        game_process.attach_process(proc)
    finally:
        registered.set()


def launch_via_steam(steam_id: str, log_fn=_noop_log,
                     extra_args: "list[str] | None" = None) -> None:
    """Launch through Steam (steam://rungameid) so the Steam API initialises.

    Inside a Flatpak sandbox the runtime has no `steam` binary and its own
    xdg-open can't resolve steam:// URLs, so we must forward to the host via
    ``flatpak-spawn --host``. A bare ``subprocess.Popen`` of that command
    "succeeds" (it finds flatpak-spawn) even when the *host* side fails -
    wrong host CWD, missing binary - which is why the Play button silently
    did nothing. ``spawn_watched`` fixes the CWD, watches the real exit code,
    and chains to the next candidate on failure.

    *extra_args* are forwarded to the game's command line. Two forms, tried
    in this order when args are present:
      1. ``steam -applaunch <id> <args>`` - the documented CLI form, Steam
         reliably appends the args (after the user's Launch Options).
      2. the rungameid URL with args after ``//`` ('+'-separated, URL-quoted)
         - best-effort: some Steam builds ignore URL args, but it's the only
         route into a Flatpak Steam (no host ``steam`` binary). xdg-open
         exits 0 once the URL is handed off, so a dropped arg can't be
         detected - which is why it comes after -applaunch when forwarding args.

    A non-Steam shortcut is addressed differently: rungameid wants the 64-bit
    composite id built from the shortcut's app id, and ``-applaunch`` doesn't
    accept shortcuts at all (it only resolves real store app ids), so that
    candidate is dropped for them.
    """
    from Utils.environment.xdg import host_env, run_host_tool

    in_flatpak = Path("/.flatpak-info").exists()
    have_spawn = shutil.which("flatpak-spawn") is not None

    # Shortcuts have no appmanifest, so Steam addresses them by a composite id
    # rather than the bare app id a store game uses.
    is_shortcut = False
    run_id = str(steam_id)
    try:
        from Utils.launchers.steam_shortcuts import is_shortcut_appid, run_gameid
        if is_shortcut_appid(steam_id):
            composite = run_gameid(steam_id)
            if composite:
                is_shortcut, run_id = True, composite
    except Exception:
        pass

    def _url_candidates(target: str) -> "list[list[str]]":
        if in_flatpak and have_spawn:
            return [
                ["flatpak-spawn", "--host", "xdg-open", target],
                ["flatpak-spawn", "--host", "steam", target],
                ["xdg-open", target],
            ]
        desktop = ["xdg-open", target]
        direct = ["steam", target]
        if not in_flatpak and shutil.which("steam", path=host_env().get("PATH")):
            # Bypass KDE's blocking URL error while honoring other Steam handlers.
            try:
                handler = run_host_tool(
                    ["xdg-mime", "query", "default", "x-scheme-handler/steam"],
                    timeout=2,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            else:
                if (handler.returncode == 0
                        and handler.stdout.strip() in (b"", b"steam.desktop")):
                    return [direct, desktop]
        return [desktop, direct]

    launch_report.set_route("steam")
    log_fn(f"Play: launching via Steam "
           f"({'non-Steam shortcut' if is_shortcut else 'app'} {steam_id}) ...")
    url = f"steam://rungameid/{run_id}"
    if extra_args and is_shortcut:
        # No -applaunch route for a shortcut; the URL form is all there is, so
        # it keeps the full route chain rather than a trimmed one.
        from urllib.parse import quote
        url += "//" + "+".join(quote(a, safe="-_.~") for a in extra_args)
        log_fn(f"Play: forwarding launch args through Steam: {' '.join(extra_args)}")
        candidates = _url_candidates(url)
    elif extra_args:
        from urllib.parse import quote
        url += "//" + "+".join(quote(a, safe="-_.~") for a in extra_args)
        applaunch = ["steam", "-applaunch", steam_id, *extra_args]
        log_fn(f"Play: forwarding launch args through Steam: {' '.join(extra_args)}")
        if in_flatpak and have_spawn:
            candidates = [
                ["flatpak-spawn", "--host", *applaunch],
                ["flatpak-spawn", "--host", "xdg-open", url],
                ["xdg-open", url],
            ]
        else:
            candidates = [
                applaunch,
                ["xdg-open", url],
            ]
    else:
        # Ordered candidates, each falling through to the next on non-zero exit.
        candidates = _url_candidates(url)

    # Steam owns the actual process tree, so the xdg-open/steam Popen below is
    # only a hand-off. Steam stamps the game descendants with their app id;
    # watch that identity rather than the short-lived hand-off process.
    game_process.arm_external(
        [f"{key}={steam_id}" for key in (
            "SteamAppId", "SteamGameId", "SteamOverlayGameId",
            "STEAM_COMPAT_APP_ID")],
        "Steam")

    def _try(idx: int) -> None:
        if idx >= len(candidates):
            msg = "Play error: could not reach Steam (no working launcher)."
            log_fn(msg)
            launch_report.mark_failed(msg, step="launcher_handoff_failed")
            return
        spawn_watched(
            candidates[idx],
            f"Play steam://{steam_id}",
            log_fn,
            on_fail=lambda: _try(idx + 1),
            log_success=True,
        )

    _try(0)


def launch_via_heroic(heroic_app_names: list, log_fn=_noop_log,
                      process_markers: "list[str] | None" = None) -> bool:
    """Launch through Heroic (heroic://launch). Returns False if the game
    isn't in a Heroic library (caller may fall through to Proton).

    Same chain-on-failure pattern as launch_via_steam: xdg-open only works
    when a heroic:// scheme handler is registered on the host, which AppImage
    Heroic installs don't do - fall through to invoking the Heroic flatpak /
    binary directly with the URL as argument (Heroic accepts it via its
    protocol Exec line)."""
    from Utils.launchers.heroic import find_heroic_launch_info
    info = find_heroic_launch_info(heroic_app_names)
    if info is None:
        log_fn("Play: game not found in Heroic library.")
        return False
    store, app_name = info
    launch_report.set_route("heroic")
    url = f"heroic://launch/{store}/{app_name}"
    log_fn(f"Play: launching via Heroic ({store}/{app_name}) ...")
    game_process.arm_external(process_markers or (), "Heroic")

    in_flatpak = Path("/.flatpak-info").exists()
    host = (["flatpak-spawn", "--host"]
            if in_flatpak and shutil.which("flatpak-spawn") else [])
    candidates = [
        [*host, "xdg-open", url],
        [*host, "flatpak", "run", "com.heroicgameslauncher.hgl", url],
        [*host, "heroic", url],
    ]

    def _try(idx: int) -> None:
        if idx >= len(candidates):
            msg = "Play error: could not reach Heroic (no working launcher)."
            log_fn(msg)
            launch_report.mark_failed(msg, step="launcher_handoff_failed")
            return
        spawn_watched(
            candidates[idx],
            f"Play heroic://{store}/{app_name}",
            log_fn,
            on_fail=lambda: _try(idx + 1),
            log_success=True,
        )

    _try(0)
    return True


def launch_via_lutris(slugs: list, log_fn=_noop_log,
                      process_markers: "list[str] | None" = None) -> bool:
    """Launch through Lutris (lutris:rungame/<slug>). Returns False if the
    game isn't in a Lutris library (caller may fall through to Proton).

    Lutris runs the game itself - its configured runner, env and runtime -
    so this works for both flavors of Lutris install. Flatpak Lutris is
    invoked with ``flatpak run``; from inside our own sandbox everything is
    forwarded to the host via ``flatpak-spawn --host`` (same chain-on-failure
    pattern as launch_via_steam)."""
    from Utils.launchers.lutris import find_lutris_launch_info
    try:
        info = find_lutris_launch_info(slugs)
    except Exception:
        info = None
    if info is None:
        log_fn("Play: game not found in Lutris library.")
        return False
    slug, lutris_is_flatpak = info
    launch_report.set_route("lutris")
    url = f"lutris:rungame/{slug}"
    log_fn(f"Play: launching via Lutris ({slug}"
           f"{', flatpak' if lutris_is_flatpak else ''}) ...")
    game_process.arm_external(process_markers or (), "Lutris")

    in_flatpak = Path("/.flatpak-info").exists()
    host = (["flatpak-spawn", "--host"]
            if in_flatpak and shutil.which("flatpak-spawn") else [])
    if lutris_is_flatpak:
        # Most direct for the flatpak; xdg-open as a backstop (routes the
        # lutris: URL to whichever Lutris registered the scheme handler).
        candidates = [
            [*host, "flatpak", "run", "net.lutris.Lutris", url],
            [*host, "xdg-open", url],
        ]
    else:
        # Native and AppImage installs both register the ``lutris:`` URL
        # scheme with the desktop, so xdg-open reaches them without a
        # ``lutris`` binary on PATH (AppImage installs have none). The bare
        # ``lutris`` command is only a fallback for the rare setup where the
        # scheme isn't registered but the binary is installed.
        candidates = [
            [*host, "xdg-open", url],
            [*host, "lutris", url],
        ]
        # AppImage installs aren't launchable by command or reachable via the
        # lutris: scheme (which may be registered to a *different* Lutris, e.g.
        # a co-installed Flatpak). When the user has pointed us at the AppImage
        # file, run it directly with the URL first so the request reaches the
        # instance that actually owns the game - and so Play can start Lutris
        # when it isn't already open.
        from Utils.ui.config import load_lutris_appimage_path
        appimage = load_lutris_appimage_path()
        if appimage and Path(appimage).is_file():
            candidates.insert(0, [*host, appimage, url])

    def _try(idx: int) -> None:
        if idx >= len(candidates):
            msg = "Play error: could not reach Lutris (no working launcher)."
            log_fn(msg)
            launch_report.mark_failed(msg, step="launcher_handoff_failed")
            return
        spawn_watched(
            candidates[idx],
            f"Play lutris:{slug}",
            log_fn,
            on_fail=lambda: _try(idx + 1),
            log_success=True,
        )

    _try(0)
    return True


def launch_via_faugus(gameids: list, log_fn=_noop_log) -> bool:
    """Launch through Faugus (faugus-launcher --game <gameid>). Returns False
    if the game isn't in a Faugus library (caller may fall through to Proton).

    Faugus runs the game itself - its configured runner, env, MangoHud etc. -
    via umu. There is no URL scheme, so the flatpak is invoked with
    ``flatpak run`` and native installs by command; an AppImage install has
    no binary on PATH, so when the user has pointed us at the AppImage file
    it is tried first (same chain-on-failure pattern as launch_via_lutris)."""
    from Utils.launchers.faugus import FAUGUS_FLATPAK_ID, find_faugus_launch_info
    try:
        info = find_faugus_launch_info(gameids)
    except Exception:
        info = None
    if info is None:
        log_fn("Play: game not found in Faugus library.")
        return False
    gameid, faugus_is_flatpak = info
    launch_report.set_route("faugus")
    log_fn(f"Play: launching via Faugus ({gameid}"
           f"{', flatpak' if faugus_is_flatpak else ''}) ...")
    # Mirrors Faugus's own scoped kill_by_faugusid implementation. Every
    # runner/game child inherits this value, including through umu/Proton.
    game_process.arm_external([f"FAUGUSID={gameid}"], "Faugus")

    in_flatpak = Path("/.flatpak-info").exists()
    host = (["flatpak-spawn", "--host"]
            if in_flatpak and shutil.which("flatpak-spawn") else [])
    if faugus_is_flatpak:
        candidates = [
            [*host, "flatpak", "run", FAUGUS_FLATPAK_ID, "--game", gameid],
        ]
    else:
        candidates = [
            [*host, "faugus-launcher", "--game", gameid],
        ]
        from Utils.ui.config import load_faugus_appimage_path
        appimage = load_faugus_appimage_path()
        if appimage and Path(appimage).is_file():
            candidates.insert(0, [*host, appimage, "--game", gameid])

    def _try(idx: int) -> None:
        if idx >= len(candidates):
            msg = "Play error: could not reach Faugus (no working launcher)."
            log_fn(msg)
            launch_report.mark_failed(msg, step="launcher_handoff_failed")
            return
        spawn_watched(
            candidates[idx],
            f"Play faugus:{gameid}",
            log_fn,
            on_fail=lambda: _try(idx + 1),
            log_success=True,
        )

    _try(0)
    return True


# ---------------------------------------------------------------------------
# Bethesda tool-prefix setup (ported from wizards/_proton_prefix.py, which
# imports customtkinter and therefore can't be reused from Qt)
# ---------------------------------------------------------------------------

def link_plugins_txt(game, pfx: Path, log_fn=_noop_log) -> None:
    """Symlink the deployed profile's plugins.txt into a tool prefix.

    No-op for games without the Bethesda plugins.txt machinery.
    """
    if not hasattr(game, "_symlink_plugins_txt"):
        return
    profile = ""
    try:
        profile = game.get_last_deployed_profile() or ""
    except Exception:
        pass
    try:
        game._symlink_plugins_txt(profile or "default", log_fn, prefix_root=pfx)
    except Exception as exc:
        log_fn(f"plugins.txt link failed: {exc}")


def link_mygames(game, pfx: Path, log_fn=_noop_log) -> None:
    """Symlink the game prefix's My Games/<Game> dir into a tool prefix.

    Gives tools that read the game INIs (xEdit needs Skyrim.ini or it exits
    with a fatal error) the same files the game itself uses.
    """
    game_pfx = game.get_prefix_path() if hasattr(game, "get_prefix_path") else None
    docs = getattr(game, "_MYGAMES_DOCS", None)
    sub = getattr(game, "_MYGAMES_SUBPATH", None)
    if game_pfx is None or docs is None or sub is None:
        return
    src = game_pfx / docs / sub
    if not src.is_dir():
        log_fn(f"game-prefix My Games folder not found ({src}) - skipping link.")
        return
    dst = pfx / docs / sub
    if dst.is_symlink() or dst.exists():
        return
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(src, target_is_directory=True)
        log_fn(f"linked My Games → {dst}")
    except OSError as exc:
        log_fn(f"My Games link failed: {exc}")


_DOCUMENTS_REL = Path("drive_c/users/steamuser/Documents")


def link_game_documents(game, pfx: Path, subpath, log_fn=_noop_log) -> None:
    """Link the game prefix's Documents/<subpath> folder into a tool prefix.

    Some tools (e.g. Witcher 3 Script Merger) put a FileSystemWatcher on the
    game's user-documents folder (Documents\\The Witcher 3, where the mod
    load order lives) and crash on construction if it doesn't exist.  A fresh
    isolated/shared tool prefix has no such folder, so we symlink the game
    prefix's real one in (keeping the load order in sync).  If the game prefix
    doesn't have it either, create an empty directory so the watcher is happy.
    """
    sub = Path(subpath)
    dst = pfx / _DOCUMENTS_REL / sub
    if dst.is_symlink() or dst.exists():
        return
    game_pfx = game.get_prefix_path() if hasattr(game, "get_prefix_path") else None
    from Utils.wine.prefix import normalize_prefix_path
    src = (normalize_prefix_path(Path(game_pfx)) / _DOCUMENTS_REL / sub
           if game_pfx is not None else None)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src is not None:
            src.mkdir(parents=True, exist_ok=True)
            if src.resolve() != dst.resolve():
                dst.symlink_to(src, target_is_directory=True)
                log_fn(f"linked Documents/{sub} → {dst}")
        else:
            dst.mkdir(parents=True, exist_ok=True)
            log_fn(f"created empty Documents/{sub} in tool prefix "
                   "(game prefix copy not found).")
    except OSError as exc:
        log_fn(f"Documents/{sub} link failed: {exc}")


def enable_show_dotfiles(proton_script: Path, env: dict,
                         log_fn=_noop_log) -> None:
    """Set Wine's ``ShowDotFiles=Y`` in the prefix behind *proton_script*/*env*.

    Enables browsing of Unix dot-dirs (e.g. under Z:) from Wine file dialogs so
    tools can reach mod-manager data. Idempotent - ``reg add /f`` overwrites any
    existing value - so it's safe to call on every prefix resolution, not just
    on first creation; that also repairs prefixes made before this behaviour.

    Prefers a direct user.reg edit (no wine startup, so callers on the UI thread
    don't stall) and only falls back to ``reg add`` for a prefix too young to
    have a user.reg yet.
    """
    compat_data = env.get("STEAM_COMPAT_DATA_PATH") or env.get("WINEPREFIX")
    if compat_data:
        from Utils.deployment.wine_dll import set_show_dot_files
        if set_show_dot_files(Path(compat_data), log_fn=log_fn):
            return

    from Utils.launchers.steam import proton_run_command
    try:
        subprocess.run(
            # runinprefix: no steam.exe shim, so the write doesn't flash the
            # game as "Running" in Steam (prefix already exists by this point).
            proton_run_command(proton_script, "runinprefix", "reg", "add",
                               r"HKCU\Software\Wine", "/v", "ShowDotFiles",
                               "/t", "REG_SZ", "/d", "Y", "/f", env=env),
            env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except Exception as exc:
        log_fn(f"ShowDotFiles: could not enable ({exc}).")


def get_tool_prefix_env(
    exe_path: Path, proton_name: str, prefix_dir: Path | None = None,
    steam_id: str | None = None, *, game=None,
) -> tuple[Path, Path, dict] | None:
    """Resolve (proton_script, prefix_dir, env) for a tool's isolated prefix.

    proton_name is the display name from the dropdown (e.g. "Proton 10.0").
    Returns None if the Proton version can't be found. The prefix directory is
    created if missing; wineboot initialises it when brand new (synchronous,
    up to 60s - call from a worker thread).

    *steam_id* is accepted for call-site symmetry but intentionally NOT used to
    set SteamAppId - see the app-context note below (the tool env pins app 0 so
    Steam Input doesn't apply the game's controller profile to the tool).
    """
    from Utils.launchers.steam import (
        find_any_installed_proton,
        find_steam_root_for_proton_script,
        proton_run_command,
    )
    # Steam-less box with no umu anywhere: fetch one before resolving, or the
    # steam-root lookup below has to fail (there is no viable launcher).
    from Utils.launchers.umu import ensure_umu_run
    ensure_umu_run()

    proton_script = find_any_installed_proton(proton_name)
    if proton_script is None:
        return None

    steam_root = find_steam_root_for_proton_script(proton_script)
    if steam_root is None:
        return None

    if prefix_dir is None:
        prefix_dir = isolated_tool_prefix_dir(exe_path, proton_script.parent.name, game)
    game_process.claim_wine_prefix(prefix_dir)
    is_new = not (prefix_dir / "pfx").is_dir()
    prefix_dir.mkdir(parents=True, exist_ok=True)

    env = strip_appimage_env(os.environ.copy())
    env["STEAM_COMPAT_DATA_PATH"] = str(prefix_dir)
    env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(steam_root)
    # App *context* of 0 (not the game's AppId): lsteamclient asserts when it
    # attaches with no app context at all, so it needs *some* value - but the
    # real game AppId also makes Steam Input bind the game's controller profile
    # to the tool (mouse-less, no on-screen keyboard, trackpad-as-mouse gone),
    # even though "runinprefix" keeps the game from showing as Running. Tools in
    # an isolated prefix don't need SteamAPI_Init to see the *game*, so app 0
    # keeps lsteamclient happy while leaving the desktop/OSK input profile in
    # place. The game's own launch path still sets the real AppId (where the
    # profile swap is wanted).
    env["SteamAppId"] = "0"
    env["SteamGameId"] = "0"
    env["SteamOverlayGameId"] = "0"
    env["STEAM_COMPAT_APP_ID"] = "0"

    if is_new:
        try:
            from Utils.launchers.steam import steam_client_installed
            subprocess.run(
                # Must stay on the "run" verb: it's what triggers Proton's
                # full prefix setup (dist files, DLL overrides, tracked_files)
                # on a brand-new prefix - "runinprefix" deliberately skips it.
                proton_run_command(proton_script, "run", "wineboot", "--init",
                                   env=env),
                env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                # Steam-less systems boot the prefix through umu-run, whose
                # first ever run downloads the Steam Linux Runtime - allow
                # for that instead of aborting the init at 60s.
                timeout=60 if steam_client_installed() else 600,
            )
        except Exception:
            pass

    # Enable "Show dotfiles" so tools can browse Unix dot-dirs under Z:.
    # Applied on every resolution (idempotent) - always ensures the property is
    # set, and repairs prefixes created before this behaviour existed.
    enable_show_dotfiles(proton_script, env)

    return proton_script, prefix_dir, env


def prepare_tool_prefix(exe_path: Path, proton_name: str, game,
                        log_fn=_noop_log, *,
                        prefix_mode: str = "isolated") -> tuple[Path, Path, dict] | None:
    """get_tool_prefix_env + the Bethesda registry/plugins.txt/My Games setup.

    Mirrors Tk's ExeConfigPanel._get_selected_tool_env. Synchronous (wineboot
    on first use) - call from a worker thread.
    """
    prefix_dir = None
    if prefix_mode == PREFIX_MODE_SHARED:
        from Utils.launchers.steam import find_any_installed_proton
        proton_script = find_any_installed_proton(proton_name)
        if proton_script is not None:
            prefix_dir = tool_prefix_dir(exe_path, proton_script, prefix_mode)
    result = get_tool_prefix_env(
        exe_path, proton_name, prefix_dir=prefix_dir,
        steam_id=effective_steam_id(game), game=game,
    )
    if result is None:
        from Utils.launchers.steam import steamless_launch_error
        reason = steamless_launch_error()
        log_fn(f"Prefix tools: {reason}" if reason else
               f"Prefix tools: could not find Proton '{proton_name}'.")
        return None
    proton_script, prefix_dir, env = result
    if getattr(game, "synthesis_registry_name", None):
        from Utils.bethesda.registry import maybe_register_for_game
        maybe_register_for_game(
            prefix_dir=prefix_dir,
            proton_script=proton_script,
            env=env,
            game=game,
            log_fn=log_fn,
        )
    pfx = prefix_dir / "pfx"
    link_plugins_txt(game, pfx, lambda m: log_fn(f"Prefix tools: {m}"))
    link_mygames(game, pfx, lambda m: log_fn(f"Prefix tools: {m}"))
    return result


# ---------------------------------------------------------------------------
# Wizard-tool prefix placement (ported from wizards/_proton_prefix.py; file
# formats identical so choices are shared with the Tk wizards)
# ---------------------------------------------------------------------------

# Prefix-placement modes persisted per-exe alongside the Proton override.
PREFIX_MODE_ISOLATED = "isolated"  # per-tool prefix_<Proton>/ (default)
PREFIX_MODE_SHARED = "shared"      # wine_prefixes/shared_<Proton>/, one per Proton
PREFIX_MODE_GAME = "game"          # reuse the game's own prefix

_LAUNCH_ENV_FILE = "launch_env.json"
_LAUNCH_ARGS_FILE = "launch_args.json"
_ENV_VAR_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
_WIZARD_ALWAYS_USE_PREFIX = "__wizard_always_use_"
_WIZARD_DISCRETE_GPU_PREFIX = "__wizard_discrete_gpu_"


def prepare_prefix_tools_target(exe_path: Path, proton_name: str, game,
                                prefix_mode: str, log_fn=_noop_log):
    from Utils.wine.proton import PrefixToolsTarget, resolve_proton_env

    if prefix_mode == PREFIX_MODE_GAME:
        script, env = resolve_proton_env(game, log_fn, allow_fallback=False)
        if script is None:
            return None
        prefix = Path(game.get_prefix_path())
    else:
        from Utils.launchers.steam import find_any_installed_proton
        script = find_any_installed_proton(proton_name)
        if script is None or script.parent.name != proton_name:
            log_fn(f"Prefix tools: selected Proton '{proton_name}' is unavailable.")
            return None
        result = prepare_tool_prefix(exe_path, proton_name, game,
                                     log_fn=log_fn, prefix_mode=prefix_mode)
        if result is None:
            return None
        script, compat_data, env = result
        prefix = compat_data / "pfx"
    if not (prefix / "drive_c").is_dir():
        log_fn(f"Prefix tools: prefix was not initialised: {prefix}")
        return None
    env = dict(env, WINEPREFIX=str(prefix))
    log_fn(f"Prefix tools: {script} -> {prefix}")
    return PrefixToolsTarget(exe_path.name, prefix, script, env, reporting_game=game)


def shared_prefix_dir(proton_dir_name: str) -> Path:
    """Return the shared tool prefix dir for a Proton version (one per version).

    Lives under the app config ``wine_prefixes/`` folder so it is shared by
    every wizard tool that opts into the shared prefix and survives Clear Cache.
    """
    from Utils.config_paths import get_wine_prefixes_dir
    return get_wine_prefixes_dir() / f"shared_{proton_dir_name}"


def isolated_tool_prefix_dir(exe_path: Path, proton_name: str, game=None) -> Path:
    app_dir = {
        "bodyslide.exe": "BodySlide",
        "bodyslide x64.exe": "BodySlide",
        "outfitstudio.exe": "BodySlide",
        "outfitstudio x64.exe": "BodySlide",
        "pandora behaviour engine+.exe": "Pandora",
    }.get(exe_path.name.lower())
    if app_dir is not None and game is not None:
        from Utils.bethesda.xedit import applications_dir
        root = applications_dir(game, app_dir)
    else:
        root = exe_path.parent
    return root / f"prefix_{proton_name}"


def tool_prefix_dir(exe_path: Path, proton_script: Path,
                    prefix_mode: str, game=None) -> Path:
    if prefix_mode == PREFIX_MODE_SHARED:
        return shared_prefix_dir(proton_script.parent.name)
    return isolated_tool_prefix_dir(exe_path, proton_script.parent.name, game)


def load_prefix_mode(game, exe_name: str) -> str:
    """Return the saved prefix-placement mode for exe_name (isolated default)."""
    val = _read_launch_mode_data(game).get(f"__prefix_mode_{exe_name}")
    return val if val in (PREFIX_MODE_SHARED, PREFIX_MODE_GAME) else PREFIX_MODE_ISOLATED


def save_prefix_mode(game, exe_name: str, mode: str) -> None:
    """Persist the prefix-placement mode for exe_name (isolated = remove key)."""
    _write_launch_mode_key(
        game, f"__prefix_mode_{exe_name}",
        mode if mode in (PREFIX_MODE_SHARED, PREFIX_MODE_GAME) else None)


def load_winetricks_style(game, exe_name: str) -> bool:
    """Whether exe_name should launch via plain Wine (winetricks-style)
    instead of the proton script. Off by default; opt-in per tool."""
    return bool(_read_launch_mode_data(game).get(
        f"__winetricks_style_{exe_name}", False))


def save_winetricks_style(game, exe_name: str, enabled: bool) -> None:
    """Persist the winetricks-style launch choice (off = remove key)."""
    _write_launch_mode_key(game, f"__winetricks_style_{exe_name}",
                           True if enabled else None)


def load_wizard_output_name(game, wizard_id: str) -> str:
    value = _read_launch_mode_data(game).get(f"__wizard_output_name_{wizard_id}")
    return value if isinstance(value, str) else ""


def save_wizard_output_name(game, wizard_id: str, name: str) -> None:
    _write_launch_mode_key(game, f"__wizard_output_name_{wizard_id}", name or None)


def load_wizard_always_use_settings(game, wizard_id: str) -> bool:
    if not wizard_id:
        return False
    return bool(_read_launch_mode_data(game).get(
        f"{_WIZARD_ALWAYS_USE_PREFIX}{wizard_id}"))


def save_wizard_always_use_settings(
        game, wizard_id: str, enabled: bool, *, label: str = "",
        label_args=()) -> None:
    if not wizard_id:
        return
    value = None
    if enabled:
        value = {
            "label": str(label or wizard_id),
            "label_args": [str(arg) for arg in (label_args or ())],
        }
    _write_launch_mode_key(
        game, f"{_WIZARD_ALWAYS_USE_PREFIX}{wizard_id}", value)


def list_wizard_always_use_settings(game) -> list[dict]:
    entries = []
    for key, value in _read_launch_mode_data(game).items():
        if not key.startswith(_WIZARD_ALWAYS_USE_PREFIX) or not value:
            continue
        wizard_id = key[len(_WIZARD_ALWAYS_USE_PREFIX):]
        if not wizard_id:
            continue
        if isinstance(value, dict):
            label = str(value.get("label") or wizard_id)
            raw_args = value.get("label_args")
            label_args = tuple(str(arg) for arg in raw_args) \
                if isinstance(raw_args, list) else ()
        else:
            label = wizard_id
            label_args = ()
        entries.append({
            "wizard_id": wizard_id,
            "label": label,
            "label_args": label_args,
        })
    return entries


def load_wizard_prefer_discrete_gpu(game, wizard_id: str) -> bool:
    if not wizard_id:
        return False
    return bool(_read_launch_mode_data(game).get(
        f"{_WIZARD_DISCRETE_GPU_PREFIX}{wizard_id}"))


def save_wizard_prefer_discrete_gpu(
        game, wizard_id: str, enabled: bool) -> None:
    if not wizard_id:
        return
    _write_launch_mode_key(
        game, f"{_WIZARD_DISCRETE_GPU_PREFIX}{wizard_id}",
        True if enabled else None)


def load_tool_use_64bit(game, exe_name: str) -> bool:
    return bool(_read_launch_mode_data(game).get(f"__use_64bit_{exe_name}"))


def save_tool_use_64bit(game, exe_name: str, enabled: bool) -> None:
    _write_launch_mode_key(
        game, f"__use_64bit_{exe_name}", True if enabled else None)


def load_tool_launch_env(exe: Path | None) -> str:
    """Return the saved env-var string for this exe ('' if none)."""
    if exe is None:
        return ""
    p = exe.parent / _LAUNCH_ENV_FILE
    try:
        return json.loads(p.read_text(encoding="utf-8")).get(exe.name) or ""
    except (OSError, ValueError):
        return ""


def save_tool_launch_env(exe: Path | None, text: str) -> None:
    """Persist the env-var string in launch_env.json next to the exe."""
    if exe is None:
        return
    p = exe.parent / _LAUNCH_ENV_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except (OSError, ValueError):
        data = {}
    if text:
        data[exe.name] = text
    else:
        data.pop(exe.name, None)
    try:
        if data:
            p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        elif p.is_file():
            p.unlink()
    except OSError:
        pass


def load_tool_launch_args(exe: Path | None) -> str:
    """Return the saved extra launch-args string for this exe ('' if none)."""
    if exe is None:
        return ""
    p = exe.parent / _LAUNCH_ARGS_FILE
    try:
        return json.loads(p.read_text(encoding="utf-8")).get(exe.name) or ""
    except (OSError, ValueError):
        return ""


def save_tool_launch_args(exe: Path | None, text: str) -> None:
    """Persist the extra launch-args string in launch_args.json next to the exe."""
    if exe is None:
        return
    p = exe.parent / _LAUNCH_ARGS_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except (OSError, ValueError):
        data = {}
    if text:
        data[exe.name] = text
    else:
        data.pop(exe.name, None)
    try:
        if data:
            p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        elif p.is_file():
            p.unlink()
    except OSError:
        pass


def parse_launch_args(text: str) -> list:
    """Split a launch-args string into a list of tokens (shell-quoting aware)."""
    text = (text or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def parse_env_overrides(text: str) -> dict:
    """Parse a space-separated KEY=VALUE string into a dict (bad tokens skipped)."""
    text = (text or "").strip()
    if not text:
        return {}
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    out: dict = {}
    for token in tokens:
        if _ENV_VAR_RE.match(token):
            k, v = token.split("=", 1)
            out[k] = v
    return out


# --------------------------------------------------------------------------
# Live wizard-tool registry
#
# Every wizard wraps its tool launch in `finally: shutdown_prefix_wineserver`,
# and that cleanup is correct - but it is unreachable when a tool finishes its
# work and then fails to exit. PGPatcher does exactly that: it writes its last
# file, logs "took N seconds to complete", then busy-spins its main thread
# forever. A spinning process holds its stdout pipe open, so the reader loop in
# run_tool_logged never sees EOF, never returns, and the `finally` never runs.
# The tool then outlives the app itself - it belongs to wineserver, not to us,
# so killing the Python process just reparents it to init.
#
# So every launch registers here, and the app-exit / wizard-close paths reap
# what the tool would not release on its own.
# --------------------------------------------------------------------------

_live_tools: "dict[int, dict]" = {}
_live_tools_lock = threading.Lock()
_live_tools_seq = 0


def _register_live_tool(proc, label: str, proton_script, compat_data,
                        owner=None) -> int:
    """Record a running tool process; returns a token for _forget_live_tool."""
    global _live_tools_seq
    with _live_tools_lock:
        _live_tools_seq += 1
        token = _live_tools_seq
        _live_tools[token] = {
            "proc": proc, "label": label, "owner": owner,
            "proton_script": proton_script, "compat_data": compat_data,
        }
    return token


def _forget_live_tool(token: int) -> bool:
    with _live_tools_lock:
        entry = _live_tools.pop(token, None)
        return entry is None or entry.get("stopping", False)


def live_tool_labels(owner=None) -> "list[str]":
    """Labels of tools still running (optionally only *owner*'s).

    Lets a caller ask "is anything still up?" before deciding to prompt.
    """
    with _live_tools_lock:
        entries = list(_live_tools.values())
    return [e["label"] for e in entries
            if (owner is None or e["owner"] is owner)
            and e["proc"].poll() is None]


def _kill_process_group(proc, sig) -> bool:
    """Signal the tool's whole process group. False if it was already gone."""
    try:
        os.killpg(os.getpgid(proc.pid), sig)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        # No process group (already reaped) - fall back to the direct child.
        try:
            proc.send_signal(sig)
            return True
        except Exception:
            return False


def reap_live_tools(owner=None, log_fn=None, timeout: float = 4.0, *,
                    kill_wineserver: bool = True) -> int:
    """Terminate registered tools that are still running; returns how many.

    Escalates deliberately, because the Popen we hold is only the *launcher*
    (the Proton script). SIGTERM to the group gives a well-behaved tool the
    chance to exit; the wineserver kill is what actually reaches an .exe
    spinning inside the prefix; SIGKILL is the backstop for the launcher
    itself. Killing the tool closes its pipe, which unblocks run_tool_logged
    and lets each wizard's own `finally` cleanup finally run.

    With *owner* set, only that owner's tools are touched - one wizard tab
    closing must not kill a tool another tab is still using. Set
    *kill_wineserver* false when other tools may share the prefix.
    """
    def _log(msg):
        if log_fn is not None:
            try:
                log_fn(msg)
            except Exception:
                pass

    with _live_tools_lock:
        entries = [(tok, dict(e)) for tok, e in _live_tools.items()
                   if owner is None or e["owner"] is owner]

    reaped = 0
    for token, entry in entries:
        proc = entry["proc"]
        label = entry["label"]
        if proc.poll() is not None:
            _forget_live_tool(token)
            continue

        with _live_tools_lock:
            live = _live_tools.get(token)
            if live is not None:
                live["stopping"] = True
        _log(f"{label}: still running - terminating")
        _kill_process_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=timeout / 2)
        except Exception:
            pass

        if proc.poll() is None and kill_wineserver:
            # The launcher is blocked on an .exe that will not exit. The
            # prefix's wineserver owns that .exe, so this is what reaches it.
            script, compat = entry["proton_script"], entry["compat_data"]
            if script is not None and compat is not None:
                _log(f"{label}: unresponsive - shutting down its wineserver")
                shutdown_prefix_wineserver(Path(script), Path(compat),
                                           log_fn=None)
            try:
                proc.wait(timeout=timeout / 2)
            except Exception:
                pass

        if proc.poll() is None:
            _log(f"{label}: forcing SIGKILL")
            _kill_process_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass

        _forget_live_tool(token)
        reaped += 1

    return reaped


def shutdown_prefix_wineserver(proton_script: Path, compat_data: Path,
                               log_fn=None, *, wait=False) -> None:
    """Kill leftover wine processes still attached to a tool prefix.

    Proton sidecars (xalia.exe, services.exe, explorer.exe) can keep the
    prefix's wineserver alive indefinitely after the tool itself closes;
    they outlive the app and linger until the desktop session ends.
    """
    try:
        script = Path(proton_script)
        if script.name in ("wine", "wine64"):
            # Lutris wine binary: wineserver sits next to wine.
            bin_dir = script.parent if (script.parent / "wineserver").is_file() else None
        else:
            proton_dir = script.parent
            bin_dir = next(
                (proton_dir / d / "bin" for d in ("files", "dist")
                 if (proton_dir / d / "bin" / "wineserver").is_file()),
                None,
            )
        if bin_dir is None:
            return
        env = strip_appimage_env(os.environ.copy())
        pfx = Path(compat_data) / "pfx"
        env["WINEPREFIX"] = str(pfx if pfx.exists() else Path(compat_data))
        from Utils.launchers.nixos import wrap_nixos_command
        commands = [
            wrap_nixos_command([str(bin_dir / "wineserver"), option],
                               env=env, forward_host=True, cwd=compat_data)
            for option in (("-k", "-w") if wait else ("-k",))
        ]
        if commands[0][0] != "flatpak-spawn":
            env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        for command in commands:
            subprocess.run(
                command,
                env=env, timeout=15,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        if log_fn is not None:
            log_fn("tool prefix wineserver shut down")
    except Exception:
        pass


def get_game_prefix_env(game, log_fn=_noop_log, *,
                        allow_runner_fallback: bool = False,
                        read_only: bool = False):
    """Resolve (proton_script, compat_data, env) for the game's OWN prefix.

    Reuses the existing game prefix (already initialised by the game), so no
    wineboot is run. Picks the Proton version Steam assigns to the game;
    with *allow_runner_fallback* it falls back to the prefix's recorded
    runner / any installed Proton when there is no Steam mapping (Heroic and
    GOG installs - mirrors the Tk downgrade/Morrowind wizards' resolver).
    Returns None on failure (after logging why).
    read_only skips UMU setup and registry edits.
    """
    from amethyst_plugins.launchers import selected_entry
    entry = selected_entry(game, log=log_fn)
    if entry is not None:
        from amethyst_plugins.launcher_runtime import prefix_environment
        game_process.claim_wine_prefix(entry["prefix_path"])
        return prefix_environment(entry, log_fn, read_only=read_only)
    from Utils.launchers.steam import (
        find_proton_for_game, find_steam_root_for_proton_script,
    )
    from Utils.launchers.umu import ensure_umu_run

    pfx = game.get_prefix_path() if hasattr(game, "get_prefix_path") else None
    if pfx is None or not Path(pfx).is_dir():
        log_fn(f"game prefix not found (looked for: {pfx or 'no path configured'}) "
               "- deploy/launch the game once, or pick a different prefix option.")
        return None
    log_fn(f"game prefix: {pfx}")
    game_process.claim_wine_prefix(pfx)

    # winecfg's "Show dot files": tools launched into the game's prefix must be
    # able to browse to the manager's dot-dirs (profiles, staged mods) through
    # their own file dialogs. Done here so every caller of this resolver gets
    # it, and before anything is launched into the prefix (a live wineserver
    # would rewrite user.reg from memory on shutdown and drop the edit).
    from Utils.deployment.wine_dll import set_show_dot_files
    if not read_only:
        set_show_dot_files(Path(pfx), log_fn=log_fn)

    from Utils.launchers.bottles import is_bottles_prefix
    if is_bottles_prefix(pfx):
        from Utils.wine.proton import resolve_proton_env
        runner, env = resolve_proton_env(
            game, log_fn, allow_fallback=False, read_only=read_only)
        return (runner, Path(pfx), env) if runner is not None else None

    # Classic lutris-wine prefixes run tools with the Lutris runner's own
    # wine binary (proton_run_command handles the wine-binary form); the
    # prefix root doubles as the compat-data path.
    from Utils.wine.proton import _resolve_lutris_wine_env
    wine_bin, wenv = _resolve_lutris_wine_env(Path(pfx), log_fn)
    if wine_bin is not None:
        log_fn(f"using Lutris wine binary: {wine_bin}")
        return wine_bin, Path(pfx), wenv

    if not read_only:
        ensure_umu_run(log_fn)
    from Utils.wine.prefix import resolve_compat_data
    steam_id = effective_steam_id(game)
    proton_script = find_proton_for_game(steam_id) if steam_id else None
    if proton_script is not None:
        log_fn(f"Proton from this game's Steam mapping (app id {steam_id}): "
               f"{proton_script}")
    elif steam_id:
        log_fn(f"no Proton mapping in Steam's config for app id {steam_id}.")
    else:
        log_fn("no Steam app id for this game (Heroic/GOG/Lutris install).")
    if proton_script is None and allow_runner_fallback:
        from Utils.wine.prefix import read_prefix_runner
        from Utils.launchers.steam import find_any_installed_proton
        runner_source = "the prefix's recorded runner"
        preferred_runner = read_prefix_runner(resolve_compat_data(Path(pfx)))
        if not preferred_runner:
            # Fresh Lutris umu prefixes record the runner in the game yml
            # rather than config_info.
            try:
                from Utils.launchers.lutris import find_lutris_proton_name_for_prefix
                preferred_runner = find_lutris_proton_name_for_prefix(Path(pfx)) or ""
                if preferred_runner:
                    runner_source = "Lutris' game config"
            except Exception:
                preferred_runner = ""
        if not preferred_runner:
            # Faugus records the runner in games.json (resolved through its
            # own "<family> Latest" name matching).
            try:
                from Utils.launchers.faugus import find_faugus_proton_for_prefix
                faugus_script = find_faugus_proton_for_prefix(Path(pfx))
                if faugus_script is not None:
                    preferred_runner = faugus_script.parent.name
                    runner_source = "Faugus' games.json"
            except Exception:
                pass
        if preferred_runner:
            log_fn(f"preferred runner '{preferred_runner}' (from {runner_source}).")
        else:
            log_fn("no runner recorded for this prefix - taking the newest "
                   "installed Proton.")
        proton_script = find_any_installed_proton(preferred_runner)
        if proton_script is not None:
            log_fn(f"using fallback Proton tool {proton_script.parent.name} "
                   f"(no per-game Steam mapping found): {proton_script}")
    if proton_script is None:
        # List what we DID find, so a report shows whether the problem is "no
        # Proton installed anywhere" or "installed somewhere we don't scan"
        # (GH#414: builds under a Steam root that was missing from the list).
        from Utils.launchers.steam import list_installed_proton
        try:
            installed = [p.parent.name for p in list_installed_proton()]
        except Exception:
            installed = []
        if installed:
            log_fn("Proton versions found on this system: " + ", ".join(installed))
        else:
            log_fn("no Proton installs were found in any known Steam, Heroic "
                   "or ProtonPlus location.")
        log_fn("could not resolve the game's Proton version - pick a "
               "different prefix option.")
        return None
    steam_root = find_steam_root_for_proton_script(proton_script)
    if steam_root is None:
        log_fn(f"could not resolve a Steam client root for {proton_script} - "
               "pick a different prefix option.")
        return None
    # Steam layout: compat data is the pfx's parent; Heroic/Lutris layouts:
    # the prefix root itself.
    compat_data = resolve_compat_data(Path(pfx))
    env = strip_appimage_env(os.environ.copy())
    env["STEAM_COMPAT_DATA_PATH"] = str(compat_data)
    env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(steam_root)
    log_fn(f"STEAM_COMPAT_DATA_PATH={compat_data}")
    log_fn(f"STEAM_COMPAT_CLIENT_INSTALL_PATH={steam_root}")
    if steam_id:
        set_game_steam_context(env, steam_id)
    return proton_script, compat_data, env


def resolve_tool_prefix(exe: Path, game, proton_name: str, prefix_mode: str,
                        log_fn=_noop_log, *,
                        isolated_prefix_dir: "Path | None" = None,
                        launch_env: "str | None" = None,
                        winetricks_style: "bool | None" = None):
    """Resolve (proton_script, compat_data, env) for a wizard tool's prefix.

    Honours the chosen placement mode:
      * isolated - creates/initialises prefix_<ProtonName>/ next to the exe
                   (BodySlide/Outfit Studio and Pandora use Applications/),
                   or *isolated_prefix_dir* when given (tools whose exe sits
                   somewhere a prefix shouldn't go, e.g. Creation Kit in the
                   game root, relocate it)
      * shared   - creates/initialises wine_prefixes/shared_<ProtonName>/
      * game     - reuses the game's own prefix (no init)
    Saved per-exe env-var overrides (launch_env.json) are merged into env.
    First use of an isolated/shared prefix runs a synchronous wineboot -
    only call from a worker thread. Returns None on failure.

    Port of the Tk ProtonPrefixStepMixin._get_tool_env (note the different
    tuple order: compat_data before env, matching get_tool_prefix_env).
    """
    log_fn(f"prefix mode: {prefix_mode}"
           + (f", selected Proton '{proton_name}'"
              if prefix_mode != PREFIX_MODE_GAME else
              " (the selected Proton version is not used in this mode - "
              "the game's own prefix decides it)"))
    if prefix_mode == PREFIX_MODE_GAME:
        result = get_game_prefix_env(game, log_fn=log_fn,
                                     allow_runner_fallback=True)
    else:
        target = isolated_prefix_dir
        if prefix_mode == PREFIX_MODE_SHARED:
            from Utils.launchers.steam import find_any_installed_proton
            proton_script = find_any_installed_proton(proton_name)
            if proton_script is None:
                from Utils.launchers.steam import list_installed_proton
                try:
                    installed = [p.parent.name for p in list_installed_proton()]
                except Exception:
                    installed = []
                log_fn(f"could not find Proton '{proton_name}'. "
                       + ("Found instead: " + ", ".join(installed) if installed
                          else "No Proton installs were found in any known "
                               "Steam, Heroic or ProtonPlus location."))
                return None
            # find_any_installed_proton() treats the name as a preference, not
            # a requirement - say so when it substitutes, or the prefix ends up
            # named after a build the user never picked.
            if proton_script.parent.name != proton_name:
                log_fn(f"Proton '{proton_name}' is not installed - falling back "
                       f"to {proton_script.parent.name}: {proton_script}")
            else:
                log_fn(f"using Proton: {proton_script}")
            target = shared_prefix_dir(proton_script.parent.name)
        result = get_tool_prefix_env(
            exe, proton_name, prefix_dir=target,
            steam_id=effective_steam_id(game), game=game,
        )
    if result is None:
        # A Steam-less box with no umu-run has no viable launcher at all; say
        # so instead of leaving the caller's vague "could not find Proton"
        # (GH#320 - the reporter's SSEEdit run failed here).
        from Utils.launchers.steam import steamless_launch_error
        reason = steamless_launch_error()
        if reason:
            log_fn(reason)
        return None
    proton_script, compat_data, env = result
    # One line that pins down the whole resolution for a bug report: which
    # build, from which install root, against which prefix.
    log_fn(f"resolved Proton {Path(proton_script).parent.name} -> "
           f"{proton_script} (prefix: {compat_data})")
    extra = parse_env_overrides(load_tool_launch_env(exe) if launch_env is None else launch_env)
    if extra:
        env.update(extra)
        log_fn("applying saved env var names: " + ", ".join(sorted(extra)))
    env.update(steam_compat_mounts(game, exe, env=env))
    # Marker consumed by run_tool_logged: launch this tool winetricks-style
    # (plain wine, no proton session - see run_tool_winetricks_style). Set
    # here so every wizard honours the Proton-step checkbox without each
    # run call having to look the setting up itself.
    style = load_winetricks_style(game, exe.name) if winetricks_style is None else winetricks_style
    if style:
        env["AMM_WINETRICKS_STYLE"] = "1"
    elif winetricks_style is False:
        env.pop("AMM_WINETRICKS_STYLE", None)
    return proton_script, compat_data, env


def wrap_tool_command(game, command: list[str], env: dict,
                      log_fn=_noop_log, label: str = "Tool", *,
                      cwd: Path | None = None) -> list[str]:
    """Run a wizard command in its profile's published game view when present."""
    if game is None:
        return command
    from Utils.vfs import manifest_path, wrap_command
    if not manifest_path(game).is_file():
        return command
    wrapped = wrap_command(game, command, env=env, log_fn=log_fn, cwd=cwd)
    log_fn(f"{label}: using the deployed profile VFS game view.")
    return wrapped


def run_tool_logged(
    proton_script: Path,
    exe: Path,
    env: dict,
    log_fn=_noop_log,
    *,
    extra_args: "list[str] | None" = None,
    cwd: "Path | None" = None,
    label: str | None = None,
    winedebug: str = "+err,+warn,fixme-all",
    game=None,
    owner=None,
    cancel_codes: tuple[int, ...] = (),
) -> int:
    """Launch *exe* through Proton and stream its output to *log_fn*.

    Replaces the old ``Popen(..., stdout=DEVNULL, stderr=DEVNULL)`` pattern the
    wizard tools all used, which silently swallowed crash traces (e.g.
    WitcherScriptMerger dying instantly with no visible cause). We now:

      * force ``WINEDEBUG`` (unless the caller already set one in *env*) so
        Wine-side load failures are emitted, and
      * merge the tool's stdout+stderr and pump it line-by-line to *log_fn*.

    Blocks until the process exits (call from a worker thread) and returns the
    exit code. *proton_script* and *env* come from ``resolve_tool_prefix``;
    *extra_args* are appended after the exe (e.g. xEdit's data-path flag).

    The launch is registered in the live-tool registry for as long as it runs,
    so ``reap_live_tools`` can kill a tool that finishes its work and then
    refuses to exit (see the registry comment above). Pass *owner* - normally
    the wizard view - to let that wizard reap only its own tools.
    *cancel_codes* are exit codes the tool returns when the user cancels it, so
    they are not reported as a failed launch.
    """
    from Utils.launchers.steam import proton_run_command

    label = label or exe.name

    # Winetricks-style launch chosen on the Proton step (marker set by
    # resolve_tool_prefix): bypass the proton script entirely and run the
    # tool the way winetricks does. The prefix location travels in env.
    if env.get("AMM_WINETRICKS_STYLE") == "1":
        prefix = env.get("STEAM_COMPAT_DATA_PATH") or env.get("WINEPREFIX")
        if prefix:
            # The plain-Wine helper deliberately rebuilds a clean environment
            # to drop Proton/Steam session state. Preserve GPU selectors and
            # DLL overrides for tools that spawn Texconv children.
            gpu_env_keys = (
                "DRI_PRIME", "__NV_PRIME_RENDER_OFFLOAD",
                "__VK_LAYER_NV_optimus", "__GLX_VENDOR_LIBRARY_NAME",
            )
            extra_env = {key: env.get(key) for key in gpu_env_keys}
            if "WINEDLLOVERRIDES" in env:
                extra_env["WINEDLLOVERRIDES"] = env["WINEDLLOVERRIDES"]
            return run_tool_winetricks_style(
                proton_script, exe, Path(prefix), log_fn=log_fn,
                extra_args=extra_args,
                extra_env=extra_env,
                cwd=cwd, label=label, game=game, owner=owner,
                cancel_codes=cancel_codes)
        log_fn(f"{label}: winetricks-style launch requested but no prefix "
               "path in env - falling back to Proton.")

    # Only set WINEDEBUG when the caller hasn't chosen its own channels
    # (BodySlide sets +wgl,+opengl for its GL trace and must win).
    env.setdefault("WINEDEBUG", winedebug)

    # Proton's Xalia UI-automation sidecar is useless to these tools and
    # actively harmful: it crashes on its own (C# traces from
    # NonclientScrollProvider land in our merged pipe, mislabelled with
    # whichever tool we happen to be running) and it destabilises wxWidgets
    # apps by flooding them with window-handle queries. It also inherits our
    # stdout, so it keeps writing after the tool exits. Proton 10 renamed the
    # knob, so set both; setdefault lets a caller opt back in.
    env.setdefault("PROTON_DISABLE_XALIA", "1")
    env.setdefault("PROTON_USE_XALIA", "0")

    # "runinprefix" (not "run"): the run verb boots Proton's steam.exe shim,
    # which attaches to the Steam client and shows the game as "Running" in
    # Steam for the whole tool session (and aborts when no client is
    # reachable). The shim's other services don't apply here: the prefix was
    # already created/updated by get_tool_prefix_env's wineboot step, and every
    # caller converts its path arguments to wine paths itself.
    # Run the tool from its own folder (or the caller's cwd). Pass this to
    # proton_run_command too: inside the flatpak sandbox the portal chdirs the
    # host process itself, and the Popen cwd below is ignored - without it a
    # tool writing files relative to its cwd (e.g. WitcherScriptMerger's
    # MergeInventory.xml) would land at Z:\\ (host "/", unwritable).
    from Utils.wine.prefix import ensure_prefix_ready
    ensure_prefix_ready(proton_script, env, log_fn=log_fn)
    tool_cwd = Path(cwd) if cwd is not None else exe.parent
    env.update(steam_compat_mounts(game, exe, cwd=tool_cwd, env=env))
    cmd = proton_run_command(proton_script, "runinprefix", str(exe), env=env,
                             host_cwd=tool_cwd)
    if extra_args:
        cmd = cmd + list(extra_args)

    # Wizard executables live outside the game folder, so replacing their exe
    # path with the shadow path (the normal game-launch fast path) cannot work.
    # Bind the published view over the configured game directory around the
    # *whole tool process* instead. Registry/config paths remain the ordinary
    # game paths and Wine tools see exactly the same resolved files as Skyrim.
    cmd = wrap_tool_command(game, cmd, env, log_fn=log_fn, label=label,
                            cwd=tool_cwd)

    output = launch_report.capture_wizard_output(owner, cmd=cmd, env=env,
                                                game=game, proton_script=proton_script)
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            cwd=tool_cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
            # Own session/process group, so reap_live_tools can signal the
            # whole tool tree without that signal also reaching Amethyst.
            start_new_session=True,
        )
    except OSError as exc:
        log_fn(f"{label}: failed to launch - {exc}")
        launch_report.wizard_failure(owner, "proton", error=exc,
                                     game=game, runner_build=proton_script.parent.name, output=output)
        raise

    # Registered for the whole blocking read below: this loop is exactly where
    # a tool that never exits strands us, so the reaper has to be able to find
    # the process while we are stuck here.
    token = _register_live_tool(
        proc, label, proton_script,
        env.get("STEAM_COMPAT_DATA_PATH") or env.get("WINEPREFIX"),
        owner=owner)
    try:
        # A patcher can run for an hour with no input; without this the Deck
        # autosuspends mid-build and Wine rarely survives the resume.
        with inhibit_sleep(f"{label} is running",
                           lambda m: log_fn(f"{label}: {m}")):
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip("\n")
                if line:
                    log_fn(f"{label}: {line}")
                    if output is not None and time.monotonic() - started <= launch_report.EARLY_EXIT_SECONDS:
                        output.add(line)
            rc = proc.wait()
    finally:
        stopped = _forget_live_tool(token)
    if not stopped:
        launch_report.wizard_failure(
            owner, "proton", started=started, status=rc, game=game,
            runner_build=proton_script.parent.name, output=output,
            cancel_codes=cancel_codes)
    if rc != 0:
        log_fn(f"{label}: exited with code {rc}")
    return rc


def run_tool_winetricks_style(
    proton_script: Path,
    exe: Path,
    compat_data: Path,
    log_fn=_noop_log,
    *,
    extra_args: "list[str] | None" = None,
    extra_env: "dict | None" = None,
    cwd: "Path | None" = None,
    label: str | None = None,
    game=None,
    owner=None,
    cancel_codes: tuple[int, ...] = (),
) -> int:
    """Launch *exe* exactly the way winetricks' "Run an arbitrary executable"
    does: plain ``wine start.exe`` against WINEPREFIX, no ``proton`` script.

    Rationale (Steam Deck): the Proton session env carries the bridge to the
    running Steam client (STEAM_COMPAT_CLIENT_INSTALL_PATH + lsteamclient), and
    some users report Steam Input still swapping to the game's controller
    profile - locking the trackpad/OSK out of the tool's UI - even with
    SteamAppId neutralised. Running an exe from the winetricks GUI never has
    that problem, because winetricks knows nothing of Steam: it inherits the
    desktop environment, sets WINEPREFIX, and calls the raw wine binary. This
    helper mirrors that launch byte-for-byte (env from ``os.environ`` + \
WINEPREFIX + Proton's bin on PATH, ``wine start.exe <exe>``), with only two
    deviations: ``/wait`` so the wizard flow can block until the tool exits,
    and ``/unix`` in place of winetricks' winepath round-trip.

    The prefix itself must already exist (still created/updated through the
    proton script - only the tool launch goes bare). Saved per-exe env-var
    overrides (launch_env.json) are merged like the Proton path does;
    *extra_env* is applied last, a value of ``None`` removes the variable.
    Blocking - call from a worker thread. Returns the exit code.
    """
    label = label or exe.name
    script = Path(proton_script)
    if script.name in ("wine", "wine64"):
        # Lutris/Heroic classic-wine prefix: the runner's wine IS the script.
        wine_bin = script
    else:
        wine_bin = next(
            (script.parent / d / "bin" / "wine" for d in ("files", "dist")
             if (script.parent / d / "bin" / "wine").is_file()),
            None,
        )
    if wine_bin is None:
        from Utils.wine.protontricks import _get_proton_bin
        found = _get_proton_bin()
        wine_bin = Path(found) / "wine" if found else None
    if wine_bin is None or not wine_bin.is_file():
        log_fn(f"{label}: no bare wine binary found for {script.parent.name}.")
        launch_report.wizard_failure(owner, "wine", game=game, runner_build=script.parent.name,
                                     step="wine_binary_missing")
        return 1
    bin_dir = wine_bin.parent

    pfx = Path(compat_data) / "pfx"
    env = strip_appimage_env(os.environ.copy())
    env["WINEPREFIX"] = str(pfx if pfx.is_dir() else Path(compat_data))
    # Same Xalia suppression as the Proton path - set before the saved/extra
    # overrides so a caller can still turn it back on.
    env["PROTON_DISABLE_XALIA"] = "1"
    env["PROTON_USE_XALIA"] = "0"
    saved = parse_env_overrides(load_tool_launch_env(exe))
    if saved:
        env.update(saved)
        log_fn(f"{label}: applying saved env var names: "
               + ", ".join(sorted(saved)))
    for k, v in (extra_env or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v

    cmd = [str(wine_bin), "start.exe", "/wait", "/unix", str(exe)]
    if extra_args:
        cmd = cmd + list(extra_args)
    from Utils.launchers.bottles import is_bottles_prefix
    if is_bottles_prefix(env["WINEPREFIX"]):
        from Utils.launchers.bottles_runtime import bottles_tool_command
        cmd = bottles_tool_command(env["WINEPREFIX"], cmd[1:], env,
                                   cwd=cwd or exe.parent)
    else:
        from Utils.launchers.nixos import wrap_nixos_command
        cmd = wrap_nixos_command(cmd, env=env, forward_host=True,
                                 cwd=cwd or exe.parent)
    if (cmd[0] != "flatpak-spawn"
            and "PATH" not in saved and "PATH" not in (extra_env or {})):
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    cmd = wrap_tool_command(game, cmd, env, log_fn=log_fn, label=label,
                            cwd=cwd or exe.parent)
    log_fn(f"{label}: launching with plain Wine (winetricks-style): "
           f"{' '.join(cmd)}")
    cmd, env = game_process.prepare_spawn(cmd, env)
    rep = launch_report.current()
    output = (launch_report.capture_wizard_output(owner, cmd=cmd, env=env,
                                                 game=game, proton_script=wine_bin)
              if rep is None else None)
    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            cwd=str(cwd) if cwd is not None else str(exe.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        log_fn(f"{label}: failed to launch - {exc}")
        launch_report.mark_failed(f"{label}: failed to launch - {exc}", step="spawn_process", error=exc)
        if launch_report.current() is None:
            launch_report.wizard_failure(owner, "wine", error=exc, game=game,
                                         runner_build=script.parent.name, output=output)
        raise
    started = time.monotonic()
    if rep is not None:
        rep.mark_spawned()
    game_process.attach_process(proc)

    # Same stranding risk as the Proton path - see the live-tool registry.
    token = _register_live_tool(proc, label, proton_script, compat_data,
                                owner=owner)
    try:
        with inhibit_sleep(f"{label} is running",
                           lambda m: log_fn(f"{label}: {m}")):
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip("\n")
                if line:
                    log_fn(f"{label}: {line}")
                    if output is not None and time.monotonic() - started <= launch_report.EARLY_EXIT_SECONDS:
                        output.add(line)
            rc = proc.wait()
    finally:
        stopped = _forget_live_tool(token)
    launch_report.mark_exit(rep, started, rc, label)
    if rep is None and not stopped:
        launch_report.wizard_failure(owner, "wine", started=started, status=rc, game=game,
                                     runner_build=script.parent.name, output=output,
                                     cancel_codes=cancel_codes)
    if rc != 0:
        log_fn(f"{label}: exited with code {rc}")
    return rc


def launch_winetricks_in_prefix(wineprefix: Path, log_fn=_noop_log, *,
                               proton_script=None, env=None) -> None:
    """Launch Winetricks using the selected runner for an isolated tool prefix."""
    from Utils.wine.winetricks import build_winetricks_command
    from Utils.processes.watch import spawn_process_logged

    cmd, env = build_winetricks_command(
        wineprefix, "--gui", proton_script=proton_script, env=env, log_fn=log_fn)
    if cmd is None:
        return
    log_fn(f"Prefix tools: launching winetricks GUI against {wineprefix} …")
    spawn_process_logged(cmd, env=env, label="Prefix tools winetricks", log_fn=log_fn)


def launch_wine_tool_in_prefix(proton_script: Path, prefix_dir: Path, env: dict,
                               tool: str, log_fn=_noop_log) -> bool:
    """Launch a bundled wine tool (``winecfg`` / ``regedit``) inside an isolated
    tool prefix. Returns False if the launch failed.

    *proton_script*/*env* come from ``get_tool_prefix_env`` (env already carries
    STEAM_COMPAT_DATA_PATH); *prefix_dir* is that same isolated prefix. Mirrors
    Utils.wine.proton.wine_tool_command: uses Proton's ``runinprefix`` verb (running
    the raw ``files/bin/wine`` binary core-dumps on modern GE-Proton) and, inside
    our own Flatpak sandbox, forwards the launch to the host.
    """
    from Utils.wine.proton import _host_forward
    from Utils.launchers.steam import proton_run_command

    env["WINEPREFIX"] = str(prefix_dir / "pfx")
    cmd = proton_run_command(proton_script, "runinprefix", tool, env=env)
    cmd = _host_forward(cmd, env, lambda m: log_fn(f"Prefix tools: {m}"))
    log_fn(f"Prefix tools: launching {tool} …")
    from Utils.processes.watch import spawn_process_logged
    return spawn_process_logged(
        cmd, env=env, label=f"Prefix tools {tool}", log_fn=log_fn)


# ---------------------------------------------------------------------------
# Launch entry points
# ---------------------------------------------------------------------------

@launch_hook(0)
def launch_game(game, log_fn=_noop_log) -> None:
    """Launch the game itself: native command / Steam / Heroic / Proton,
    honouring the saved launch mode. Call from a worker thread."""
    from Utils.environment.xdg import host_env
    from amethyst_plugins.launchers import selected_entry
    entry = selected_entry(game, log=log_fn)

    # Launcher Settings belongs to the Play entry, not necessarily to the
    # executable that ultimately starts.  A VFS profile may replace a stock
    # launcher with a script extender (FalloutNVLauncher.exe ->
    # nvse_loader.exe), while the settings dialog remains keyed by the normal
    # resolved game entry.
    settings_key = game_exe_key(game)

    # A mount-namespace VFS must sit outside Proton/the store launcher so all
    # descendants inherit the virtual game tree. Store URL routes cannot
    # provide that parent process, so VFS handlers deliberately use the same
    # direct Proton resolver as a game-like Run entry.
    if getattr(game, "vfs_launch_enabled", False):
        launch_report.set_route("vfs")
        try:
            exe_path = game.get_vfs_launch_exe()
        except Exception as exc:
            reason = f"could not resolve the VFS launch executable: {exc}"
            log_fn(f"Play: refusing to launch - {reason}")
            launch_report.mark_failed(launch_report.actionable(reason), step="resolve_vfs_executable", error=exc)
            return
        if exe_path is None:
            reason = (
                "the VFS launch executable is unavailable; deploy the profile "
                "and verify the game installation."
            )
            log_fn(f"Play: refusing to launch - {reason}")
            launch_report.mark_failed(launch_report.actionable(reason), step="vfs_executable_missing")
            return
        log_fn(f"Play: launching through the profile VFS: {exe_path.name}")
        if exe_path.suffix.lower() not in (".exe", ".bat"):
            launch_report.set_route("vfs_native")
            if not _require_direct_steam_client(game, log_fn):
                return
            prepared = _prepare_native_game_launch(
                game, exe_path, host_env(), log_fn)
            if prepared is None:
                return
            launch_env, command = prepared

            wrapper = getattr(game, "wrap_launch_command", None)
            try:
                if callable(wrapper):
                    command = wrapper(command, env=launch_env)
            except Exception as exc:
                reason = f"could not prepare the virtual filesystem launch: {exc}"
                log_fn(f"Play: {reason}")
                launch_report.mark_failed(launch_report.actionable(reason), step="prepare_vfs", error=exc)
                return
            command = forward_manager_env_through_flatpak_spawn(
                command, launch_env)
            log_fn(f"Play: VFS native cmd: {' '.join(command)}")
            spawn_process_watched(
                command,
                env=launch_env,
                cwd=exe_path.parent,
                label="Play (VFS native)",
                log_fn=log_fn,
            )
            return
        launch_exe_via_proton(
            exe_path, game, log_fn, launch_settings_key=settings_key)
        return

    native_bepinex = getattr(game, "get_native_bepinex_launch", None)
    native_launch = native_bepinex() if callable(native_bepinex) else None
    if native_launch is not None:
        launch_report.set_route("native_bepinex")
        exe_path, launcher = native_launch
        if not _require_direct_steam_client(game, log_fn):
            return
        prepared = _prepare_native_game_launch(
            game, exe_path, host_env(), log_fn)
        if prepared is None:
            return
        launch_env, command = prepared
        try:
            command = game.wrap_native_bepinex_command(
                command, exe_path, launcher)
        except Exception as exc:
            reason = f"could not prepare the native BepInEx launch: {exc}"
            log_fn(f"Play: {reason}")
            launch_report.mark_failed(launch_report.actionable(reason), step="prepare_mod_loader", error=exc)
            return
        from Utils.environment.sandbox import in_flatpak, resolve_document_portal_path
        if (in_flatpak() and command[0] in {"mangohud", "gamemoderun", "gamescope"}
                and shutil.which(command[0], path=launch_env.get("PATH")) is None):
            from Utils.flatpak.env import flatpak_forward_env_args

            host_cwd = resolve_document_portal_path(exe_path.parent)
            native_paths = {str(exe_path), str(launcher)}
            log_fn(f"Play: using the Flatpak host for {command[0]}.")
            command = ["flatpak-spawn", "--host", f"--directory={host_cwd}",
                       *flatpak_forward_env_args(launch_env),
                       *(str(resolve_document_portal_path(arg)) if arg in native_paths else arg
                         for arg in command)]
        command = forward_manager_env_through_flatpak_spawn(
            command, launch_env)
        log_fn(f"Play: launching native BepInEx via {launcher.name}: "
               f"{' '.join(command)}")
        spawn_process_watched(
            command, env=launch_env, cwd=exe_path.parent,
            label="Play (native BepInEx)", log_fn=log_fn)
        return

    native_cmd = getattr(game, "get_launch_command", lambda: None)()
    if native_cmd is not None:
        launch_report.set_route("native")
        # Launch settings' arguments/options apply to a native command too - it
        # IS the game, and those fields are the only way to pass e.g. openmw's
        # --skip-menu or a gamemoderun wrapper. Same key the dialog saves under.
        env = host_env()
        try:
            extra_args = shlex.split(load_exe_args(game, settings_key))
        except ValueError as exc:
            reason = f"invalid launch arguments: {exc}"
            log_fn(f"Play: {reason}")
            launch_report.mark_failed(launch_report.actionable(reason), step="invalid_launch_arguments", error=exc)
            return
        cmd = list(native_cmd) + extra_args
        launch_opts = load_launch_options(game, settings_key)
        if launch_opts:
            env_updates, cmd = parse_launch_options(launch_opts, cmd)
            if env_updates:
                env.update(env_updates)
            if not cmd:
                log_fn("Play: launch options produced no command.")
                launch_report.mark_failed(launch_report.actionable(
                    "the launch options produced no command to run."), step="empty_launch_command")
                return
        cmd = apply_wayland_launch_setting(
            game, env, cmd, native=True, exe_path=resolve_game_exe(game),
            log_fn=log_fn)
        from Utils.launchers.steam_overlay import apply_steam_overlay
        apply_steam_overlay(
            env, steam_game=game_is_steam_install(game),
            explicit_preload=bool(launch_opts and "LD_PRELOAD" in env_updates),
            log_fn=log_fn)
        from Utils.executables.mako import wrap_command
        try:
            apply_lsfg_launch_setting(game, env, log_fn=log_fn)
            apply_mangohud_launch_setting(game, env, log_fn=log_fn)
            cmd = forward_manager_env_through_flatpak_spawn(cmd, env)
            cmd = wrap_command(cmd, env, log_fn=log_fn)
        except (OSError, RuntimeError) as exc:
            log_fn(f"Play: {exc}")
            launch_report.mark_failed(launch_report.actionable(str(exc)), step="prepare_native_runtime", error=exc)
            return
        # A wrapper from Launch Options (gamemoderun, mangohud) that isn't
        # installed would otherwise fail as a bare Popen error.
        if os.sep not in cmd[0] and shutil.which(cmd[0]) is None:
            reason = f"'{cmd[0]}' not found - check Launch Options."
            log_fn(f"Play error: {reason}")
            launch_report.mark_failed(launch_report.actionable(reason), step="launch_command_missing")
            return
        log_fn(f"Play: launching natively: {' '.join(cmd)}")
        spawn_process_watched(cmd, env=env, label="Play (native)", log_fn=log_fn)
        return

    # A game whose mods are served by an external loader (me3) has no usable
    # Proton route: falling through would start it VANILLA - no mods, and none
    # of the profile's save isolation - while looking like a success. Refuse
    # with the handler's own reason instead.
    if getattr(game, "native_launch_required", False):
        launch_report.set_route("native")
        reason = ""
        try:
            reason = game.native_launch_blocked_reason() or ""
        except Exception:
            pass
        reason = reason or (
            "the external mod loader is not ready, and launching without it "
            "would start the game with no mods.")
        log_fn(f"Play: refusing to launch - {reason}")
        launch_report.mark_failed(launch_report.actionable(reason), step="mod_loader_unavailable")
        return

    if entry is not None:
        launch_report.set_route("provider")
        from amethyst_plugins.launcher_runtime import launch_entry
        launch_entry(entry, game=game, log=log_fn)
        return

    from Utils.wabbajack.runtime import uses_stock_game
    stock_game = uses_stock_game(game)
    mode = "none" if stock_game else load_launch_mode(game, settings_key)
    if stock_game:
        log_fn("Play: launching the reconstructed game copy through the selected prefix.")
    # The direct route consumes its settings below; only inspect them here
    # when a launcher hand-off would otherwise bypass the manager entirely.
    manager_launch_options = (
        load_launch_options(game, settings_key) if mode != "none" else ""
    )
    launch_with_wayland = load_launch_with_wayland(game)
    launch_with_lsfg = load_lsfg_settings(game)["enabled"]
    launch_with_mangohud = load_mangohud_settings(game)["enabled"]
    effective_mode = mode
    direct_play_rel = getattr(game, "direct_play_exe", "") or ""
    direct_play_path = None
    if direct_play_rel:
        game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
        if game_path is not None:
            candidate = Path(game_path) / direct_play_rel
            if candidate.is_file():
                direct_play_path = candidate
    preferred_rel = getattr(game, "preferred_launch_exe", "") or ""
    preferred_path = None
    if preferred_rel:
        game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
        if game_path is not None:
            candidate = Path(game_path) / preferred_rel
            if candidate.is_file():
                preferred_path = candidate
    direct_preferred = (
        mode == "auto"
        and preferred_path is not None
        and bool(getattr(game, "preferred_launch_requires_direct", False))
    )
    direct_handler_play = (
        mode == "auto"
        and direct_play_path is not None
        and bool(getattr(game, "direct_play_requires_direct", False))
    )
    if direct_handler_play:
        effective_mode = "none"
        log_fn(f"Play: {direct_play_path.name} is the handler's direct launch "
               "target - using the game's Proton context.")
    elif direct_preferred:
        effective_mode = "none"
        log_fn(f"Play: {preferred_path.name} is the preferred launcher - "
               "launching it directly in the game's Proton context.")
    elif manager_launch_options and mode != "none":
        # steam://, heroic:// and the other launcher hand-offs talk to a
        # normally already-running client.  Environment variables or wrappers
        # placed around that short-lived IPC process do not reach the game;
        # only options saved in the launcher's own configuration do.
        effective_mode = "none"
        log_fn("Play: manager Launch Options are set - launching the game "
               "directly so the manager-controlled launch environment is "
               "applied.")
    elif launch_with_lsfg and mode != "none":
        effective_mode = "none"
        log_fn("Play: frame generation is enabled - launching the game directly so "
               "its frame-generation environment reaches the game process.")
    elif launch_with_mangohud and mode != "none":
        effective_mode = "none"
        log_fn("Play: MangoHud is enabled - launching the game directly so "
               "its overlay environment reaches the game process.")
    elif launch_logs.active() and mode != "none":
        effective_mode = "none"
        log_fn("Play: launching directly with the configured runner and prefix "
               "to capture UMU and Proton logs.")
    elif launch_with_wayland and mode != "none":
        log_fn("Play: Launch with Wayland is enabled, but launcher routing "
               "takes precedence. Configure Wayland in the selected launcher "
               "or choose launch mode None to have the manager apply it.")
    steam_id = effective_steam_id(game)
    heroic_app_names = heroic_app_names_for_launch(game)
    is_steam = game_is_steam_install(game)
    # A game added to Steam as a non-Steam shortcut is a Steam route too, even
    # though its files sit outside every Steam library so game_is_steam_install
    # is False. effective_steam_id() only returns a shortcut id when the user
    # configured the game through that shortcut, so this can't hijack a game
    # that merely happens to have one lying around.
    is_shortcut = False
    if steam_id:
        try:
            from Utils.launchers.steam_shortcuts import is_shortcut_appid
            is_shortcut = is_shortcut_appid(steam_id)
        except Exception:
            is_shortcut = False
    default_args = list(getattr(game, "default_launch_args", []) or [])
    try:
        launcher_process_markers = game_process.prefix_markers(
            game.get_prefix_path())
    except Exception:
        launcher_process_markers = []

    def _note_launcher_args(launcher: str) -> None:
        # heroic:// / lutris: / faugus URLs can't carry a command line - the
        # handler's deploy warning tells the user where to add the args.
        if default_args:
            log_fn(f"Play: note - the {launcher} route can't pass launch "
                   f"args; make sure '{' '.join(default_args)}' is set in "
                   f"{launcher}'s own launch settings for this game.")

    # One routing-trace line so a user's session log shows WHY a launch route
    # was chosen or skipped - "the Play button does nothing" reports are
    # undiagnosable without it.
    pkg = ("flatpak" if Path("/.flatpak-info").exists()
           else "appimage" if os.environ.get("APPIMAGE") else "host")
    log_fn(f"Play: routing - mode={mode}, steam_id={steam_id or 'none'}, "
           f"steam_library_install={is_steam}, "
           f"non_steam_shortcut={is_shortcut}, "
           f"heroic={','.join(heroic_app_names) if heroic_app_names else 'none'}, "
           f"pkg={pkg}")

    if effective_mode == "steam":
        if steam_id:
            launch_via_steam(steam_id, log_fn, extra_args=default_args or None)
        else:
            launch_report.set_route("steam")
            log_fn("Play: launch mode is Steam but game has no Steam ID.")
            launch_report.mark_failed(step="launcher_mapping_missing")
        return

    if effective_mode == "heroic":
        launch_report.set_route("heroic")
        if heroic_app_names:
            _note_launcher_args("Heroic")
            if launch_via_heroic(
                    heroic_app_names, log_fn, process_markers=launcher_process_markers):
                return
        else:
            log_fn("Play: launch mode is Heroic but game has no Heroic app name.")
        launch_report.mark_failed(step="launcher_mapping_missing")
        return

    if effective_mode == "lutris":
        launch_report.set_route("lutris")
        slugs = lutris_slugs_for_launch(game)
        if slugs:
            _note_launcher_args("Lutris")
            if launch_via_lutris(
                    slugs, log_fn, process_markers=launcher_process_markers):
                return
        else:
            log_fn("Play: launch mode is Lutris but the game was not found in Lutris.")
        launch_report.mark_failed(step="launcher_mapping_missing")
        return

    if effective_mode == "faugus":
        launch_report.set_route("faugus")
        gameids = faugus_gameids_for_launch(game)
        if gameids:
            _note_launcher_args("Faugus")
            if launch_via_faugus(gameids, log_fn):
                return
        else:
            log_fn("Play: launch mode is Faugus but the game was not found in Faugus.")
        launch_report.mark_failed(step="launcher_mapping_missing")
        return

    if (effective_mode == "bottles" or
            (effective_mode == "auto" and _saved_launcher_id(game, "bottles_program"))):
        launch_report.set_route("bottles")
        programs = bottles_programs_for_launch(game, force=effective_mode == "bottles")
        if programs:
            _note_launcher_args("Bottles")
            if launch_via_bottles(programs, log_fn, launcher_process_markers):
                return
        else:
            log_fn("Play: launch mode is Bottles but the game was not found in Bottles.")
        launch_report.mark_failed(step="launcher_mapping_missing")
        return

    if effective_mode != "none":  # "auto"
        if steam_id and (is_steam or is_shortcut):
            launch_via_steam(steam_id, log_fn, extra_args=default_args or None)
            return
        if heroic_app_names and game_is_heroic_install(game):
            _note_launcher_args("Heroic")
            if launch_via_heroic(
                    heroic_app_names, log_fn,
                    process_markers=launcher_process_markers):
                return
        # Lutris/Faugus last among launchers (computed lazily - the scans
        # read Lutris's sqlite DB + yml configs / Faugus's games.json).
        lutris_slugs = lutris_slugs_for_launch(game)
        if lutris_slugs:
            if launch_via_lutris(
                    lutris_slugs, log_fn,
                    process_markers=launcher_process_markers):
                _note_launcher_args("Lutris")
                return
        faugus_gameids = faugus_gameids_for_launch(game)
        if faugus_gameids:
            if launch_via_faugus(faugus_gameids, log_fn):
                _note_launcher_args("Faugus")
                return
        bottles_programs = bottles_programs_for_launch(game)
        if bottles_programs:
            if launch_via_bottles(bottles_programs, log_fn, launcher_process_markers):
                _note_launcher_args("Bottles")
                return
        log_fn("Play: no Steam/Heroic/Lutris/Faugus/Bottles route matched - launching "
               "the game executable directly.")

    launch_report.set_route("direct")
    if effective_mode == "none" and not _require_direct_steam_client(
            game, log_fn):
        return

    exe_path = direct_play_path or resolve_game_exe(game)
    if exe_path is None:
        log_fn("Play: could not find the game's executable on disk.")
        launch_report.mark_failed(step="executable_missing")
        return

    # Native Linux binary (no .exe/.bat suffix): run directly instead of
    # routing through Proton, which would fail on an ELF executable.
    if exe_path.suffix.lower() not in (".exe", ".bat"):
        launch_report.set_route("native")
        log_fn(f"Play: launching native binary: {exe_path}")
        prepared = _prepare_native_game_launch(
            game, exe_path, host_env(), log_fn)
        if prepared is None:
            return
        launch_env, command = prepared
        command = forward_manager_env_through_flatpak_spawn(
            command, launch_env)
        spawn_process_watched(command, env=launch_env,
                              cwd=exe_path.parent,
                              label="Play (native)", log_fn=log_fn)
        return

    launch_exe_via_proton(
        exe_path, game, log_fn, launch_settings_key=settings_key)


def is_framework_launch_exe(game, exe_name: str) -> bool:
    """True when *exe_name* is a declared framework launcher (script extender).

    These start the game rather than a tool, so they need the game's own
    prefix and Steam app context - see launch_exe_via_proton.
    """
    if game is None or not exe_name:
        return False
    try:
        declared = getattr(game, "framework_launch_exes", None) or {}
    except Exception:
        return False
    target = exe_name.lower()
    return any(Path(rel).name.lower() == target for rel in declared.values())


def is_game_launch_exe(game, exe_path: Path) -> bool:
    """True when *exe_path* starts the game rather than a utility.

    Besides the primary launcher and framework loaders, handlers may declare
    direct runtime binaries such as SkyrimSE.exe.  Those binaries need the
    Steam shim/game verb just as much as the launcher does; treating one as a
    generic tool uses ``runinprefix`` and leaves SteamAPI partially detached.
    """
    if game is None:
        return False
    from Utils.bethesda.skyrim_together import is_launcher
    if is_launcher(game, exe_path):
        return True
    if is_framework_launch_exe(game, exe_path.name):
        return True
    if getattr(game, "vfs_launch_enabled", False):
        try:
            selected = game.get_vfs_launch_exe()
        except Exception:
            selected = None
        if (selected is not None
                and str(Path(selected)).casefold()
                == str(Path(exe_path)).casefold()):
            return True
    game_exe = resolve_game_exe(game)
    if (game_exe is not None
            and str(exe_path).lower() == str(game_exe).lower()):
        return True
    game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
    if game_path is None:
        return False
    try:
        declared = getattr(game, "direct_launch_exes", None) or []
    except Exception:
        declared = []
    target = str(exe_path).lower()
    return any(target == str(Path(game_path) / rel).lower() for rel in declared)


def _files_identical(left: Path, right: Path) -> bool:
    """Content comparison used to verify a deployed launcher swap."""
    try:
        if left.stat().st_size != right.stat().st_size:
            return False
        with left.open("rb") as a, right.open("rb") as b:
            while True:
                ac = a.read(1024 * 1024)
                bc = b.read(1024 * 1024)
                if ac != bc:
                    return False
                if not ac:
                    return True
    except OSError:
        return False


def swapped_framework_steam_id(game, exe_path: Path) -> str:
    """Steam app ID for a verified original or copied script-extender loader.

    Bethesda deploys normally replace the store launcher with a copy of the
    selected script-extender loader. When that exact, verified swap is active,
    asking Steam to start the game is more portable than driving Proton
    ourselves: native, Flatpak and distro-specific Steam packages all supply
    their own runtime and container correctly.

    Content equality and the vanilla ``.bak`` are both required. Merely finding
    a similarly named launcher is not enough to reroute a user's explicit Run
    selection through Steam.
    """
    if game is None:
        return ""
    try:
        if (not bool(getattr(game, "supports_script_extender_swap", True))
                or not bool(getattr(game, "script_extender_swap", False))):
            return ""
    except Exception:
        return ""
    if not game_is_steam_install(game):
        return ""

    game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
    if game_path is None:
        return ""
    launcher = resolve_game_exe(game)
    if launcher is None:
        return ""
    launching_launcher = False
    if not is_framework_launch_exe(game, exe_path.name):
        try:
            launching_launcher = launcher.samefile(exe_path)
        except OSError:
            return ""
        if not launching_launcher:
            return ""
    from Utils.games.frameworks import resolve_file_ci
    try:
        declared = getattr(game, "framework_launch_exes", None) or {}
    except Exception:
        return ""
    selected = None
    for rel in declared.values():
        candidate = resolve_file_ci(Path(game_path), Path(rel))
        if candidate is None:
            continue
        try:
            same = candidate.samefile(exe_path)
        except OSError:
            same = str(candidate).lower() == str(exe_path).lower()
        if same or (launching_launcher
                    and _files_identical(launcher, candidate)):
            selected = candidate
            break
    if selected is None:
        return ""

    try:
        if launcher.samefile(selected):
            return ""
    except OSError:
        if str(launcher).lower() == str(selected).lower():
            return ""
    backup = launcher.with_name(launcher.stem + ".bak")
    if not backup.is_file() or not _files_identical(launcher, selected):
        return ""
    return effective_steam_id(game) or ""


def _effective_launch_options(game, exe_name: str, log_fn=_noop_log) -> tuple:
    """Canonical (environment, command) for a direct game-like launch."""
    steam_options = steam_launch_options_for_game(game, log_fn)
    remaining = _without_amethyst_steam_handoff(steam_options, game)
    if remaining is not None:
        steam_options = remaining
    direct_options = load_launch_options(game, exe_name) or steam_options
    marker = ["__AMETHYST_COMMAND__"]
    return (parse_launch_options(direct_options, marker),
            parse_launch_options(steam_options, marker))


def launch_swapped_framework_via_steam(exe_path: Path, game,
                                       log_fn=_noop_log) -> bool:
    """Use Steam for a verified launcher-swapped framework when equivalent.

    Returns True when the launch was handed to Steam. A loader-specific Launch
    Options value that differs from Steam's own options keeps the direct route,
    because Steam cannot apply that per-entry override. Loader arguments and
    handler defaults can be forwarded through ``steam -applaunch`` and do not
    prevent the safer route.
    """
    steam_id = swapped_framework_steam_id(game, exe_path)
    if not steam_id:
        return False

    direct_options, steam_options = _effective_launch_options(
        game, exe_path.name, log_fn)
    if direct_options != steam_options:
        log_fn("Run EXE: the script extender has different Launch Options "
               "from Steam - keeping the direct Proton route.")
        return False

    try:
        extra_args = shlex.split(load_exe_args(game, exe_path.name))
    except ValueError as exc:
        log_fn(f"Run EXE: invalid arguments - {exc}")
        return False
    try:
        declared = game.default_launch_args_for_exe(exe_path.name)
    except AttributeError:
        declared = getattr(game, "default_launch_args", []) or []
    defaults = [arg for arg in declared if arg not in extra_args]
    extra_args = defaults + extra_args

    log_fn("Run EXE: the deployed Steam launcher is the selected script "
           "extender - launching it through Steam for runtime compatibility.")
    launch_via_steam(steam_id, log_fn, extra_args=extra_args or None)
    return True


def steam_launch_options_for_game(game, log_fn=_noop_log) -> str:
    """Steam's saved Launch Options for this game, for a launcher-less launch.

    Only a fallback: options set in the app's own launch settings win. Steam
    applies these when it starts the game, so without them a "None" launch
    silently drops what the user relies on (SteamDeck=0, a gamemoderun/mangohud
    wrapper).
    """
    steam_id = effective_steam_id(game)
    if not steam_id:
        return ""
    try:
        from Utils.launchers.steam import steam_launch_options
        opts = steam_launch_options(steam_id)
    except Exception as e:
        log_fn(f"Run EXE: could not read Steam's launch options - {e}")
        return ""
    if not opts:
        return ""
    # Popen does no tilde expansion, so a wrapper like "~/lsfg %command%"
    # would fail to exec where it works under Steam.
    opts = re.sub(r"(?<![\w~/])~/", str(Path.home()) + "/", opts)
    log_fn(f"Run EXE: using Steam's launch options for app {steam_id}: {opts}")
    return opts


def epic_args_for_game(game, log_fn=_noop_log) -> list:
    """Epic (EOS) login arguments for a Heroic-managed Epic game, else []."""
    app_names = heroic_app_names_for_launch(game)
    if not app_names:
        return []
    try:
        from Utils.launchers.heroic import epic_launch_args, find_heroic_launch_info
        info = find_heroic_launch_info(app_names)
        if info is None or info[0] != "legendary":
            return []
        return epic_launch_args(info[1], lambda m: log_fn(f"Run EXE: {m}"))
    except Exception as e:
        log_fn(f"Run EXE: could not fetch Epic launch arguments - {e}")
        return []


def steam_compat_mounts(game, exe_path: Path, *, cwd: Path | None = None,
                        env: dict | None = None) -> dict:
    """Extra paths a Steam Linux Runtime launch must see, as env vars.

    pressure-vessel exposes $HOME, the game install and whatever Steam names
    explicitly, so a deployed mod that symlinks into a staging tree elsewhere
    (SD card, second drive) would dangle inside the container.
    STEAM_COMPAT_MOUNTS is Steam's channel for that; a bare Proton call
    ignores it.
    """
    paths = list(dict.fromkeys(
        path for path in (env or {}).get("STEAM_COMPAT_MOUNTS", "").split(":")
        if path))

    def _add(candidate) -> None:
        if candidate is None:
            return
        try:
            p = Path(candidate)
            if not p.is_dir():
                return
            real = str(p.resolve())
        except OSError:
            return
        # A ":" in the path would split into two bogus entries - drop it
        # rather than corrupt the list.
        if ":" in real or real in paths:
            return
        paths.append(real)

    for getter in ("get_game_path", "get_vfs_game_root",
                   "get_effective_overwrite_path"):
        fn = getattr(game, getter, None)
        if callable(fn):
            try:
                _add(fn())
            except Exception:
                pass
    _add(getattr(game, "_active_profile_dir", None))
    for getter in ("get_effective_mod_staging_path", "get_mod_staging_path"):
        fn = getattr(game, getter, None)
        if fn is None:
            continue
        try:
            staging = fn()
        except Exception:
            continue
        _add(staging)
        # The staging root itself covers the sibling Applications/ (wizard
        # tools) and profiles/ trees a launch may reach into.
        if staging is not None:
            _add(Path(staging).parent)
    _add(exe_path.parent)
    _add(cwd)
    compat_data = (env or {}).get("STEAM_COMPAT_DATA_PATH")
    if compat_data:
        # Proton points the driver shader caches here.
        _add(Path(compat_data).parent.parent / "shadercache" / Path(compat_data).name)
    try:
        _add(exe_path.resolve().parent)
    except OSError:
        pass
    return {"STEAM_COMPAT_MOUNTS": ":".join(paths)} if paths else {}


@launch_hook(1)
def launch_exe_via_proton(
        exe_path: Path, game, log_fn=_noop_log, *,
        launch_settings_key: "str | None" = None) -> None:
    """Standard Proton launch path for .exe files. Call from a worker thread.

    Uses the game's prefix by default; a saved per-exe Proton override uses
    the selected isolated or shared tool prefix (with Bethesda registry /
    plugins.txt / My Games setup mirrored from the wizard prefixes).

    Non-Steam prefixes (Lutris, Heroic, hand-made): classic lutris-wine
    prefixes run with the runner's own wine binary; Proton-managed ones run
    through umu-run (as Lutris and modern Heroic do) so the launch never
    attaches to the Steam client - no Steam ownership needed, no "running"
    status in Steam, and the Steam Linux Runtime container is used (fixes
    missing audio vs a raw `proton run`).
    """
    # A normal Run entry owns settings under its own filename.  Manager Play
    # can intentionally resolve to another executable, notably a VFS-only
    # script extender, so its caller supplies the canonical Play-entry key.
    manager_play_launch = launch_settings_key is not None
    launch_report.set_route("proton")
    from amethyst_plugins.launchers import selected_entry
    entry = selected_entry(game, log=log_fn)
    if entry is not None and is_game_launch_exe(game, exe_path):
        launch_report.set_route("provider")
        from amethyst_plugins.launcher_runtime import launch_entry
        launch_entry(entry, game=game, executable=exe_path, log=log_fn)
        return
    settings_key = launch_settings_key or exe_path.name
    from Utils.bethesda import skyrim_together
    together_launch = skyrim_together.is_launcher(game, exe_path)
    if together_launch:
        exe_path = skyrim_together.resolve_launcher(game, exe_path)
    from Utils.wabbajack.runtime import working_directory, launch_environment, uses_stock_game
    launch_cwd = working_directory(game, exe_path)
    if together_launch:
        launch_cwd = game.get_game_path()
    from Utils.wabbajack.runtime import configure_tool_output
    configure_tool_output(game, exe_path, log_fn)
    framework_launch = (
        is_framework_launch_exe(game, exe_path.name)
        or bool(swapped_framework_steam_id(game, exe_path)))
    vfs_game_launch = False
    vfs_launch = bool(getattr(game, "vfs_launch_enabled", False))
    if vfs_launch:
        launch_report.set_route("vfs_proton")
        try:
            selected = game.get_vfs_launch_exe()
        except Exception:
            selected = None
        vfs_game_launch = (
            selected is not None
            and str(Path(selected)).casefold() == str(exe_path).casefold()
        )
    protected_game_launch = framework_launch or vfs_game_launch or together_launch
    if protected_game_launch and not _require_direct_steam_client(game, log_fn):
        return
    if (framework_launch
            and not launch_logs.active()
            and not vfs_launch
            and not uses_stock_game(game)
            and launch_swapped_framework_via_steam(
                exe_path, game, log_fn)):
        return

    from Utils.wine.prefix import read_prefix_runner, resolve_compat_data
    from Utils.launchers.steam import (
        find_any_installed_proton,
        find_proton_for_game,
        find_steam_root_for_proton_script,
        list_installed_proton,
        proton_run_command,
    )
    from Utils.launchers.umu import ensure_umu_run

    proton_override_name = load_proton_override(game, exe_path.name)
    prefix_mode = load_prefix_mode(game, exe_path.name)
    if prefix_mode == PREFIX_MODE_GAME:
        proton_override_name = None
    # Script extenders always use the game's prefix. The settings UI disables
    # the picker for these, but an override saved before that gate existed (or
    # edited by hand) must not resurrect the isolated-prefix path.
    if proton_override_name and protected_game_launch:
        launch_kind = ("Skyrim Together" if together_launch else
                       "a script extender" if framework_launch else "the VFS game launcher")
        log_fn(f"Run EXE: {exe_path.name} is {launch_kind} - ignoring the "
               f"'{proton_override_name}' override and using the game's prefix "
               "(it launches the game, which needs the game's Steam app ID).")
        proton_override_name = None
    lutris_env_extra = None  # set for classic lutris-wine prefixes only
    umu_bin = None  # set for Lutris umu/Proton prefixes when umu-run exists
    prefix_path = None  # game-prefix branch only (None with a Proton override)
    lutris_is_prefix = False
    if proton_override_name:
        ensure_umu_run(log_fn)
        # Try exact match first, then prefix match ("Proton 10" → "Proton 10.0")
        proton_script = find_any_installed_proton(proton_override_name)
        if proton_script is None:
            override_lower = proton_override_name.lower()
            for candidate in list_installed_proton():
                if candidate.parent.name.lower().startswith(override_lower):
                    proton_script = candidate
                    break
        if proton_script is None:
            log_fn(f"Run EXE: Proton override '{proton_override_name}' not found.")
            launch_report.mark_failed(step="proton_override_missing")
            return
        compat_data = tool_prefix_dir(exe_path, proton_script, prefix_mode, game)
        game_process.claim_wine_prefix(compat_data)
        compat_data.mkdir(parents=True, exist_ok=True)
        log_fn(f"Run EXE: using {proton_script.parent.name} with "
               f"{prefix_mode} prefix at {compat_data}.")
    else:
        prefix_path = (
            game.get_prefix_path()
            if hasattr(game, "get_prefix_path") else None
        )
        if prefix_path is None or not prefix_path.is_dir():
            log_fn("Run EXE: Proton prefix not configured for this game.")
            launch_report.mark_failed(step="prefix_missing")
            return
        game_process.claim_wine_prefix(prefix_path)

        from Utils.launchers.bottles import is_bottles_prefix
        if not is_bottles_prefix(prefix_path):
            ensure_umu_run(log_fn)
        compat_data = resolve_compat_data(prefix_path)
        # A hard-coded Steam app ID exists on most game handlers even when
        # this profile points at a GOG/Heroic/Lutris/Faugus install. Prefix
        # shape, not that ID, decides whose runner configuration is relevant.
        steam_managed = compat_data.parent.name.lower() == "compatdata"

        proton_script = None
        lutris_is_prefix = False
        try:
            from Utils.launchers.lutris import (
                is_lutris_prefix, find_lutris_wine_for_prefix,
                find_lutris_proton_name_for_prefix, lutris_wine_env)
            lutris_is_prefix = (not is_bottles_prefix(prefix_path)
                                and is_lutris_prefix(prefix_path))
            if lutris_is_prefix:
                # Classic lutris-wine prefix: launch with the Lutris runner's
                # own wine binary (umu/Proton-made ones use Proton below).
                wine_bin = find_lutris_wine_for_prefix(prefix_path)
                if wine_bin is not None:
                    proton_script = wine_bin
                    lutris_env_extra = lutris_wine_env(wine_bin, prefix_path)
                    log_fn(f"Run EXE: Lutris prefix - using Lutris wine "
                           f"runner {wine_bin.parent.parent.name}.")
        except Exception:
            lutris_is_prefix = False

        if is_bottles_prefix(prefix_path):
            from Utils.wine.proton import _resolve_bottles_wine_env
            proton_script, lutris_env_extra = _resolve_bottles_wine_env(prefix_path, log_fn)
            if proton_script is None:
                launch_report.mark_failed(step="bottles_runner_missing")
                return
            lutris_is_prefix = True
            log_fn("Run EXE: using the Bottles runtime and bottle settings.")

        steam_id = effective_steam_id(game)
        if proton_script is None and steam_managed:
            proton_script = find_proton_for_game(steam_id) if steam_id else None
        if proton_script is None and lutris_is_prefix:
            # Fresh Lutris prefixes have no config_info yet - the runner is
            # recorded in the game's Lutris yml instead.
            lutris_runner = find_lutris_proton_name_for_prefix(prefix_path)
            if lutris_runner:
                proton_script = find_any_installed_proton(lutris_runner)
                if proton_script is not None:
                    log_fn(f"Run EXE: using Lutris-configured Proton "
                           f"{proton_script.parent.name}.")
        if proton_script is None:
            # Faugus records the game's runner in games.json - using it keeps
            # tool launches on the same Proton Faugus itself uses.
            try:
                from Utils.launchers.faugus import find_faugus_proton_for_prefix
                proton_script = find_faugus_proton_for_prefix(prefix_path)
            except Exception:
                proton_script = None
            if proton_script is not None:
                log_fn(f"Run EXE: using Faugus-configured Proton "
                       f"{proton_script.parent.name}.")
        if proton_script is None:
            # Heroic records the game's runner in its GamesConfig - using it
            # keeps tool launches on the same Proton Heroic itself uses.
            try:
                from Utils.launchers.heroic import find_heroic_proton_for_prefix
                proton_script = find_heroic_proton_for_prefix(prefix_path)
            except Exception:
                proton_script = None
            if proton_script is not None:
                log_fn(f"Run EXE: using Heroic-configured Proton "
                       f"{proton_script.parent.name}.")
        if proton_script is None:
            # Use the same Proton version the prefix was built with.
            preferred_runner = read_prefix_runner(compat_data)
            proton_script = find_any_installed_proton(preferred_runner)
            if proton_script is None:
                if steam_id:
                    log_fn(
                        f"Run EXE: could not find Proton version for app {steam_id}, "
                        "and no installed Proton tool was found."
                    )
                else:
                    log_fn("Run EXE: no Steam ID and no installed Proton tool was found.")
                launch_report.mark_failed(step="proton_missing")
                return
            log_fn(
                f"Run EXE: using fallback Proton tool {proton_script.parent.name} "
                "(no per-game Steam mapping found)."
            )

        if lutris_env_extra is None and (lutris_is_prefix or not steam_managed):
            # Non-Steam Proton prefix: launch through umu-run, the same
            # launcher Lutris (and modern Heroic) use. Raw `proton run`
            # attaches to the Steam client (SteamAppId + client install
            # path), so the game shows as "running" in Steam, needs to be
            # owned there, and runs outside the Steam Linux Runtime container
            # (broken audio on some setups). umu runs Proton inside the
            # container with no Steam client attach at all.
            from Utils.launchers.lutris import find_umu_run
            umu_bin = find_umu_run()
            if umu_bin is None:
                log_fn("Run EXE: umu-run not found - falling back to Proton "
                       "without the Steam Linux Runtime container.")

    if lutris_env_extra is not None:
        launch_report.set_route("vfs_wine" if vfs_launch else "wine")
    elif umu_bin is not None:
        launch_report.set_route("vfs_umu" if vfs_launch else "umu")
    launch_report.set_runner(proton_script.parent.name)

    # winecfg's "Show dot files", so the exe's own file dialogs can browse to
    # the manager's dot-dirs (profiles, staged mods). This resolver doesn't go
    # through get_game_prefix_env/resolve_proton_env, so it needs its own call;
    # compat_data is set by both branches above (game prefix or the override's
    # isolated one). Must happen before the launch below - a live wineserver
    # rewrites user.reg from memory on shutdown and would drop the edit.
    from Utils.deployment.wine_dll import set_show_dot_files
    set_show_dot_files(prefix_path if lutris_is_prefix else compat_data,
                       log_fn=lambda m: log_fn(f"Run EXE: {m}"))

    env = strip_appimage_env(os.environ.copy())
    if lutris_env_extra is not None:
        # Bare wine invocation: WINEPREFIX + runner libs; no Steam client or
        # compat-data plumbing applies.
        env.update(lutris_env_extra)
        for key in ("SteamAppId", "SteamGameId", "SteamOverlayGameId",
                    "STEAM_COMPAT_APP_ID"):
            env.pop(key, None)
    elif umu_bin is not None:
        # umu derives its own compat plumbing from WINEPREFIX + PROTONPATH;
        # deliberately no STEAM_COMPAT_* / SteamAppId here - that's what
        # makes the launch independent of the Steam client. Proton resolves
        # the actual prefix as $WINEPREFIX/pfx (umu adds a pfx → . self-link
        # when absent), so WINEPREFIX is the compat-data root - except for
        # Lutris-shaped prefixes (drive_c at the prefix path itself; for a
        # bare hand-made prefix resolve_compat_data returns the parent,
        # which would be a different prefix).
        env["WINEPREFIX"] = str(prefix_path if lutris_is_prefix
                                else compat_data)
        env["PROTONPATH"] = str(proton_script.parent)
        # A parent Steam/Gaming Mode launch can leave an unrelated app context
        # in Amethyst's environment. umu is deliberately Steam-independent.
        for key in ("SteamAppId", "SteamGameId", "SteamOverlayGameId",
                    "STEAM_COMPAT_APP_ID"):
            env.pop(key, None)
        env["GAMEID"] = "umu-default"
    else:
        steam_root = find_steam_root_for_proton_script(proton_script)
        if steam_root is None:
            log_fn("Run EXE: could not determine Steam root for the selected Proton tool.")
            launch_report.mark_failed(step="proton_steam_root_missing")
            return
        env["STEAM_COMPAT_DATA_PATH"] = str(compat_data)
        env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(steam_root)
        # Proton expects these to locate the game install and per-game shader/
        # compat caches; without them GE-Proton falls back to app ID 0.
        if getattr(game, "vfs_launch_enabled", False):
            root_getter = getattr(game, "get_vfs_game_root", None)
            game_path = root_getter() if callable(root_getter) else None
        else:
            game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
        if game_path and not proton_override_name:
            env["STEAM_COMPAT_INSTALL_PATH"] = str(game_path)
        if not proton_override_name:
            steam_id = effective_steam_id(game)
            if steam_id:
                set_game_steam_context(env, steam_id)
        else:
            # A tool prefix must not inherit Amethyst's Steam
            # shortcut/game context. Keep lsteamclient neutral, matching
            # get_tool_prefix_env's dedicated-prefix path.
            env["SteamAppId"] = "0"
            env["SteamGameId"] = "0"
            env["SteamOverlayGameId"] = "0"
            env["STEAM_COMPAT_APP_ID"] = "0"
        for key, value in steam_compat_mounts(game, exe_path, env=env).items():
            env[key] = value

    if proton_override_name:
        # Bethesda games: mirror the wizard-prefix setup so tools in the
        # tool prefix see the game path (registry), the deployed
        # plugins.txt and the game's My Games INIs. All no-ops otherwise.
        if getattr(game, "synthesis_registry_name", None):
            from Utils.bethesda.registry import maybe_register_for_game
            maybe_register_for_game(
                prefix_dir=compat_data,
                proton_script=proton_script,
                env=env,
                game=game,
                log_fn=log_fn,
            )
        pfx = compat_data / "pfx"
        link_plugins_txt(game, pfx, lambda m: log_fn(f"Run EXE: {m}"))
        link_mygames(game, pfx, lambda m: log_fn(f"Run EXE: {m}"))

    try:
        extra_args = shlex.split(load_exe_args(game, settings_key))
    except ValueError as e:
        log_fn(f"Run EXE: invalid arguments - {e}")
        launch_report.mark_failed(step="invalid_launch_arguments", error=e)
        return

    winetricks_style = load_winetricks_style(game, exe_path.name)
    if winetricks_style and protected_game_launch:
        # Like a per-exe Proton override, this is a tool-only mode. It strips
        # the Steam/Proton session down to bare Wine, which makes Steam builds
        # of SKSE/NVSE/etc. fail DRM/SteamAPI initialisation. Keep a stale or
        # hand-edited setting from silently breaking a direct game launch.
        log_fn(f"Run EXE: {exe_path.name} launches the game - ignoring "
               "the plain-Wine override and using the game's normal runner.")
        winetricks_style = False

    if winetricks_style:
        launch_report.set_route("wine")
        launch_report.set_runner(proton_script.parent.name)
        # Per-exe opt-in mirrored from the wizards' Proton step: bypass the
        # Proton session and run bare `wine start.exe` against the resolved
        # prefix (see run_tool_winetricks_style). The prefix itself is still
        # created/updated through Proton. Env vars from Launch Options are
        # applied; wrappers/%command% are not - there is no wrapped command.
        extra_env, _ = parse_launch_options(
            load_launch_options(game, settings_key), [])
        pfx_root = prefix_path if lutris_is_prefix else compat_data
        if (lutris_env_extra is None
                and not (pfx_root / "pfx" / "user.reg").is_file()
                and not (pfx_root / "user.reg").is_file()):
            log_fn("Run EXE: initialising the prefix via Proton before the "
                   "plain-Wine launch …")
            try:
                from Utils.launchers.steam import steam_client_installed
                subprocess.run(
                    # "run" (not "runinprefix"): triggers Proton's full
                    # first-time prefix setup, same as get_tool_prefix_env.
                    proton_run_command(proton_script, "run", "wineboot",
                                       "--init", env=env),
                    env=env,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    # umu-run's first ever run on a Steam-less system
                    # downloads the Steam Linux Runtime - allow for it.
                    timeout=60 if steam_client_installed() else 600,
                )
            except Exception:
                pass
        run_tool_winetricks_style(
            proton_script, exe_path, pfx_root, log_fn=log_fn,
            extra_args=extra_args, extra_env=extra_env or None,
            label=exe_path.name)
        return

    runner_name = (proton_script.parent.parent.name
                   if lutris_env_extra is not None else proton_script.parent.name)
    if umu_bin is not None:
        runner_name = f"{runner_name} (umu)"
    log_fn(f"Run EXE: launching {exe_path.name} via {runner_name} ...")

    launches_game = (
        not proton_override_name
        and is_game_launch_exe(game, exe_path))
    # Epic builds need their EOS login arguments or they die at the main menu
    # ("Missing platform services") - Heroic passes them, so a direct launch
    # must too. Only when we ARE the launcher: mode=heroic never gets here.
    epic_args = (epic_args_for_game(game, log_fn)
                 if launches_game and not game_is_steam_install(game) else [])
    extra_args = extra_args + epic_args

    # Handler-declared default args (e.g. Cyberpunk's -modded). Prepended so
    # the user's own saved args stay last; skipped when already passed.
    # Asked per-exe: some args only fit some launch targets.
    if launches_game:
        try:
            _declared = game.default_launch_args_for_exe(exe_path.name)
        except AttributeError:
            _declared = getattr(game, "default_launch_args", []) or []
        default_args = [a for a in _declared if a not in extra_args]
        if default_args:
            log_fn(f"Run EXE: adding default launch args: {' '.join(default_args)}")
            extra_args = default_args + extra_args

    # Apply launch-option env vars before building the command: when the
    # command gets wrapped in flatpak-spawn --host, proton_run_command
    # explicitly forwards launch/runtime values via --env= flags, so env must
    # be final here.
    launch_opts = load_launch_options(game, settings_key)
    if launch_opts:
        log_fn(f"Run EXE: applying manager Launch Options for {settings_key}.")
    elif launches_game:
        launch_opts = _direct_steam_launch_options_for_game(game, log_fn)
    env_updates, _ = parse_launch_options(launch_opts, [])
    if env_updates:
        env.update(env_updates)
    if manager_play_launch:
        apply_wayland_launch_setting(
            game, env, [], native=False, log_fn=log_fn,
            log_prefix="Run EXE")
        try:
            apply_lsfg_launch_setting(
                game, env, log_fn=log_fn, log_prefix="Run EXE")
        except (OSError, RuntimeError) as exc:
            log_fn(f"Run EXE: could not configure frame generation: {exc}")
            launch_report.mark_failed(launch_report.actionable(str(exc)), step="frame_generation_setup", error=exc)
            return
        apply_mangohud_launch_setting(
            game, env, log_fn=log_fn, log_prefix="Run EXE")

    launch_environment(game, env)
    if together_launch:
        extra_args = skyrim_together.launch_args(game, extra_args)
        skyrim_together.prepare_compatibility(
            proton_script, env, exe_name=exe_path.name,
            umu_bin=umu_bin, log_fn=log_fn)
    try:
        prepare_env = getattr(game, "prepare_launch_environment_for_exe", None)
        if callable(prepare_env):
            prepare_env(exe_path, env, log_fn)
    except Exception as exc:
        reason = f"could not prepare the game launch environment: {exc}"
        log_fn(f"Run EXE: {reason}")
        launch_report.mark_failed(launch_report.actionable(reason), step="prepare_launch_environment", error=exc)
        return
    if launches_game:
        from Utils.launchers.steam_overlay import apply_steam_overlay
        apply_steam_overlay(
            env, steam_game=bool(
                env.get("STEAM_COMPAT_CLIENT_INSTALL_PATH")
                and env.get("SteamAppId") not in (None, "", "0")),
            proton_script=proton_script,
            explicit_preload="LD_PRELOAD" in env_updates, log_fn=log_fn)
    if umu_bin is not None:
        from Utils.launchers.lutris import umu_run_command
        base_cmd = umu_run_command(
            umu_bin, str(exe_path), env=env,
            host_cwd=launch_cwd) + extra_args
    else:
        # Anything that starts the game needs "waitforexitandrun" (the verb
        # Steam itself uses): it boots the steam.exe shim, without which
        # Steam-stub DRM fails SteamAPI init even with SteamAppId in env -
        # NVSE shows "Application load error 5:0000065434", skse64_loader
        # exits 245. Steam Input swapping to the game's controller profile is
        # correct here; it IS the game.
        # Tools keep "runinprefix" - no shim, so no "Running" status and no
        # profile swap, which on Steam Deck would lock the trackpad/OSK out of
        # the tool's UI. A never-booted prefix still needs "run" for Proton's
        # initial setup.
        if launches_game:
            verb = "waitforexitandrun"
        else:
            from Utils.wine.prefix import ensure_prefix_ready
            ensure_prefix_ready(proton_script, env, log_fn=log_fn)
            verb = ("runinprefix"
                    if (compat_data / "pfx" / "user.reg").is_file() else "run")
        base_cmd = proton_run_command(
            proton_script, verb, str(exe_path), env=env,
            host_cwd=launch_cwd) + extra_args
        # proton_run_command routes game launches through Steam's runtime
        # container (as Steam does). Name it in the log: a container failure
        # looks nothing like a Proton failure, and the escape hatch has to be
        # discoverable from the session log.
        runtime_dir = next((Path(a).parent.name for a in base_cmd
                            if a.endswith("_v2-entry-point")), "")
        if runtime_dir:
            log_fn(f"Run EXE: using the Steam Linux Runtime container "
                   f"({runtime_dir}) - set AMM_STEAM_RUNTIME=0 to launch "
                   "Proton bare instead.")
    if not launch_opts:
        final_cmd = base_cmd
    else:
        _, final_cmd = parse_launch_options(launch_opts, base_cmd)

    wrapper = getattr(game, "wrap_launch_command", None)
    try:
        if manager_play_launch:
            from Utils.executables.mako import wrap_command
            final_cmd = wrap_command(final_cmd, env, log_fn=log_fn)
        if callable(wrapper):
            final_cmd = wrapper(final_cmd, env=env)
        if launches_game and not getattr(game, "vfs_launch_enabled", False):
            from Utils.vfs.overlay import wrap_stock_game_command
            final_cmd = wrap_stock_game_command(
                game, final_cmd, exe_path=exe_path, cwd=launch_cwd,
                env=env, log_fn=log_fn)
    except Exception as exc:
        reason = f"could not prepare the game filesystem launch: {exc}"
        log_fn(f"Run EXE: {reason}")
        launch_report.mark_failed(launch_report.actionable(reason), step="prepare_game_filesystem", error=exc)
        return

    # The Epic exchange code is a live credential - never write it to a log the
    # user may attach to a bug report.
    from Utils.launchers.heroic import redact_epic_args
    log_fn(f"Run EXE:   cmd: {' '.join(redact_epic_args(final_cmd))}")
    _env_keys = (
        "WINE_D3D_CONFIG", "PROTON_USE_WINED3D", "WINEDLLOVERRIDES",
        "LD_PRELOAD", "ENABLE_VK_LAYER_VALVE_steam_overlay_1",
        "DISABLE_VK_LAYER_VALVE_steam_overlay_1",
        "STEAM_COMPAT_DATA_PATH", "WINEDEBUG", "DXVK_HUD", "PROTON_LOG",
        "WINEPREFIX", "PROTONPATH", "GAMEID",
        "PROTONFIXES_DISABLE",
        # App context: a missing/zero SteamAppId is what DRM load errors report.
        "SteamAppId", "SteamGameId", "SteamOverlayGameId",
        "STEAM_COMPAT_APP_ID", "STEAM_COMPAT_INSTALL_PATH",
        "STEAM_COMPAT_MOUNTS",
    )
    _env_summary = " ".join(
        f"{k}={env.get(k)}" for k in _env_keys if env.get(k) is not None
    )
    if _env_summary:
        log_fn(f"Run EXE:   env: {_env_summary}")

    spawn_process_watched(final_cmd, env=env, cwd=launch_cwd,
                          label=f"Run EXE {exe_path.name}", log_fn=log_fn)


def resolve_jar_prefix_env(jar_path: Path, game, log_fn=_noop_log):
    """Resolve (proton_script, compat_data, env) for running a .jar under Proton.

    Follows the same rule as regular exes (launch_exe_via_proton): with no
    Proton override the game's own prefix is used; with an override the saved
    isolated or shared tool prefix is used. Returns None on failure
    (after logging why). First use of a tool prefix runs wineboot - call
    from a worker thread.
    """
    from Utils.launchers.steam import (
        find_any_installed_proton, list_installed_proton,
    )
    override = load_proton_override(game, jar_path.name)
    prefix_mode = load_prefix_mode(game, jar_path.name)
    if prefix_mode == PREFIX_MODE_GAME:
        override = None
    if not override:
        # Game prefix (no wineboot; already initialised by the game).
        return get_game_prefix_env(
            game, log_fn=lambda m: log_fn(f"Run JAR: {m}"),
            allow_runner_fallback=True)

    proton_script = find_any_installed_proton(override)
    if proton_script is None:
        override_lower = override.lower()
        for candidate in list_installed_proton():
            if candidate.parent.name.lower().startswith(override_lower):
                proton_script = candidate
                break
    if proton_script is None:
        log_fn(f"Run JAR: Proton override '{override}' not found.")
        return None
    prefix_dir = tool_prefix_dir(jar_path, proton_script, prefix_mode)
    result = get_tool_prefix_env(
        jar_path, override, prefix_dir=prefix_dir,
        steam_id=effective_steam_id(game))
    return result


@launch_hook(1)
def launch_shell_script(sh_path: Path, game, log_fn=_noop_log) -> None:
    """Run a .sh entry natively on the host. Call from a worker thread.

    Linux-native games launch through a shell script (BepInEx's
    run_bepinex.sh sets the loader's env, then execs the game binary), so this
    never goes near Proton - handing a text file to wine would just fail. cwd
    is the script's own folder because those scripts resolve the game
    executable relative to themselves.
    """
    launch_report.set_route("shell")
    from Utils.environment.xdg import host_env
    env = host_env()

    try:
        extra_args = shlex.split(load_exe_args(game, sh_path.name))
    except ValueError as e:
        log_fn(f"Run SH: invalid arguments - {e}")
        return

    cmd = [str(sh_path)]
    if not os.access(sh_path, os.X_OK):
        # Mod archives routinely lose the exec bit; restore it, and fall back
        # to an explicit interpreter when the file can't be chmod'ed.
        try:
            os.chmod(sh_path, os.stat(sh_path).st_mode | 0o111)
            log_fn(f"Run SH: {sh_path.name} was not executable - "
                   "added the executable bit.")
        except OSError as e:
            log_fn(f"Run SH: {sh_path.name} is not executable ({e}) - "
                   "running it with /bin/sh instead.")
            cmd = ["/bin/sh", str(sh_path)]

    launch_opts = load_launch_options(game, sh_path.name)
    if launch_opts:
        env_updates, cmd = parse_launch_options(launch_opts, cmd)
        if env_updates:
            env.update(env_updates)
        if not cmd:
            log_fn("Run SH: launch options produced no command.")
            return
    cmd += extra_args

    # A wrapper from Launch Options (gamemoderun, mangohud) that isn't
    # installed would otherwise fail as a bare Popen error.
    launcher = cmd[0]
    if os.path.exists("/.flatpak-info"):
        if not shutil.which("flatpak-spawn"):
            log_fn("Run SH error: flatpak-spawn is unavailable.")
            launch_report.mark_failed("Flatpak host spawning is unavailable", step="host_spawn_missing")
            return
        from Utils.flatpak.env import flatpak_forward_env_args
        forwarded_env = dict(env)
        if "_AMM_ENV_KEYS" in os.environ:
            forwarded_env["_AMM_ENV_KEYS"] = os.environ["_AMM_ENV_KEYS"]
        cmd = ["flatpak-spawn", "--host", f"--directory={sh_path.parent}",
               *flatpak_forward_env_args(forwarded_env), "/usr/bin/env", *cmd]
    elif os.sep not in launcher and shutil.which(launcher) is None:
        log_fn(f"Run SH error: '{launcher}' not found - check Launch Options.")
        launch_report.mark_failed(f"'{launcher}' not found", step="launch_command_missing")
        return

    log_fn(f"Run SH: launching {sh_path.name} ...")
    log_fn(f"Run SH:   cmd: {' '.join(cmd)}")
    spawn_process_watched(cmd, env=env, cwd=sh_path.parent,
                          label=f"Run SH ({sh_path.name})", log_fn=log_fn)


@launch_hook(1)
def launch_jar(jar_path: Path, game, log_fn=_noop_log) -> None:
    """Launch a .jar via a user-supplied Java command. Call from a worker thread.

    Java runtimes can't be run through ``proton run <jar>``, so the actual
    command comes from the exe's Launch Options / Launch arguments, which the
    user fills in themselves. ``%command%`` is substituted with the jar's path
    so a typical invocation looks like ``java -jar %command%``.

    Two runtime modes (per-exe, saved in exe_launch_mode.json):
      * host   - the jar path is the native Unix path and the command runs
                 directly on the host (its `java`); no Proton.
      * proton - the jar path is the prefix's Z: Wine path and the whole
                 command is wrapped in ``proton run`` so a Windows Java inside
                 a Proton prefix runs it. Which prefix follows the exe's Proton
                 override: none → the game's prefix; a specific version → an
                 isolated ``prefix_<Proton>/`` next to the jar.
    """
    runtime = load_jar_runtime(game, jar_path.name)
    launch_report.set_route("java_proton" if runtime == JAR_RUNTIME_PROTON else "java_host")
    launch_opts = load_launch_options(game, jar_path.name)
    args_str = load_exe_args(game, jar_path.name)

    if runtime == JAR_RUNTIME_PROTON:
        result = resolve_jar_prefix_env(jar_path, game, log_fn=log_fn)
        if result is None:
            return
        from Utils.launchers.steam import proton_run_command
        from Utils.wine.paths import to_wine_path
        proton_script, compat_data, env = result
        jar_token = to_wine_path(jar_path)
        # Windows target: keep backslashes in paths and any file arguments the
        # user added.
        extra_args = split_preserving_backslash(args_str)
        # Always launch the bundled Windows Java on the jar; the user doesn't
        # have to type a command. We reference java.exe by its in-prefix C:
        # path (C:\java8\bin\java.exe) rather than a Z: path - a Z: path into
        # the prefix's own drive (and one with spaces, e.g. "Proton -
        # Experimental") is what made the launch fail.
        from Utils.wine.jre import java_exe_in_prefix, JAVA_EXE_WIN
        java_native = java_exe_in_prefix(compat_data)
        if not java_native.is_file():
            log_fn("Run JAR: no Java in this prefix - click 'Install Java into "
                   "prefix' in the exe settings first (it installs into the "
                   "prefix the Proton version selects).")
            return
        jvm_cmd = [JAVA_EXE_WIN, "-jar", jar_token]
        # Launch Options are appended as extra flags. Steam-style %command% is
        # still honoured (it stands for the whole java command) for power users;
        # otherwise env vars are extracted and the rest appended after the jar.
        if launch_opts:
            env_updates, jvm_cmd = parse_launch_options(
                launch_opts, jvm_cmd, split_fn=split_preserving_backslash)
            if env_updates:
                env.update(env_updates)
        final_cmd = proton_run_command(
            proton_script, "run", *jvm_cmd, env=env,
            host_cwd=jar_path.parent) + extra_args
    else:  # host
        env = strip_appimage_env(os.environ.copy())
        jar_token = str(jar_path)
        try:
            extra_args = shlex.split(args_str)
        except ValueError as e:
            log_fn(f"Run JAR: invalid arguments - {e}")
            return
        opts_for_cmd = launch_opts or "java -jar %command%"
        env_updates, host_cmd = parse_launch_options(opts_for_cmd, [jar_token])
        if env_updates:
            env.update(env_updates)
        if not host_cmd:
            log_fn("Run JAR: launch options produced no command - add e.g. "
                   "'java -jar %command%' in Launch Options.")
            return
        # Fail loudly when the launcher (java) isn't installed - otherwise the
        # process errors out invisibly and nothing opens.
        launcher = host_cmd[0]
        if os.sep not in launcher and shutil.which(launcher) is None:
            in_flatpak = Path("/.flatpak-info").exists()
            if in_flatpak and shutil.which("flatpak-spawn"):
                # The host may have java even if the sandbox doesn't - try it.
                host_cmd = ["flatpak-spawn", "--host", *host_cmd]
                log_fn(f"Run JAR: '{launcher}' not in sandbox - forwarding to host.")
            else:
                log_fn(f"Run JAR error: '{launcher}' not found. Install a Java "
                       "runtime (e.g. `sudo pacman -S jre-openjdk` / your "
                       "distro's JRE) or set the full path in Launch Options.")
                return
        final_cmd = host_cmd + extra_args

    log_fn(f"Run JAR: launching {jar_path.name} ({runtime}) ...")
    log_fn(f"Run JAR:   cmd: {' '.join(final_cmd)}")
    final_cmd, env = game_process.prepare_spawn(final_cmd, env)
    try:
        proc = subprocess.Popen(
            final_cmd,
            env=env,
            cwd=str(jar_path.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except Exception as e:
        log_fn(f"Run JAR error: {e}")
        launch_report.mark_failed(f"Run JAR error: {e}", step="spawn_process", error=e)
        return
    import time as _time
    rep = launch_report.current()
    started = _time.monotonic()
    if rep is not None:
        rep.mark_spawned()
    game_process.attach_process(proc)

    # Stream the launcher's output to the log so failures (missing java.exe in
    # the prefix, a jar that crashes on start) are visible instead of silent.
    def _pump():
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\n")
            if line:
                log_fn(f"Run JAR: {line}")
        rc = proc.wait()
        launch_report.mark_exit(rep, started, rc, f"Run JAR {jar_path.name}")
        if rc != 0:
            log_fn(f"Run JAR: {jar_path.name} exited with code {rc}")

    import threading
    threading.Thread(target=_pump, daemon=True).start()
