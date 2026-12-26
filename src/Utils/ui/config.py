"""UI configuration stored in ~/.config/AmethystModManager/amethyst.ini.

Users can set ui_scale (e.g. 1.0, 1.25, 1.5, 2.0) for HiDPI displays.
Set scale=auto to use automatic scaling based on screen size.
"""

import configparser
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import io
import json
import os
import re as _re
import subprocess
import threading
import time
from pathlib import Path

from Utils.atomic_write import write_atomic_text
from Utils.config_paths import get_config_dir

_INI_SECTION = "ui"

# Incompatible INIs are backed up before startup creates current defaults.
_META_SECTION = "meta"
_APP_INI_VERSION = 2
# Last-used game + profile (restored at startup).
_SESSION_SECTION = "session"
# First-run onboarding completion flag (missing/0 → show onboarding on launch).
_ONBOARDING_SECTION = "onboarding"
_INI_OPTION = "scale"
_INI_AUTO = "auto"
_DEFAULT_SCALE = 1.0
_MIN_SCALE = 0.5
_MAX_SCALE = 3.0
# Auto-detection caps out lower than the manual ceiling: HiDPI/portal readings
# can be over-eager (e.g. 4K TVs reporting 2.0) and the UI is still legible at
# 1.5x. Users who want larger can still pick it manually.
_AUTO_MAX_SCALE = 1.5

_DEFAULT_FONT_FAMILY = "Noto Sans"
_INI_FONT_OPTION = "font_family"

# Language / locale. Empty string ("") means "follow the system locale"; any
# other value is a locale code (e.g. "en", "de", "fr") matching a compiled
# translations/amethyst_<code>.qm file.
_DEFAULT_LANGUAGE = ""
_INI_LANGUAGE_OPTION = "language"
_INI_DATE_FORMAT_OPTION = "date_format"
_DATE_FORMAT_PATTERNS = {
    "mm/dd/yy": "%m/%d/%y",
    "dd/mm/yy": "%d/%m/%y",
    "yyyy-mm-dd": "%Y-%m-%d",
}
_date_format = "mm/dd/yy"
_date_format_loaded = False

_RESTORE_SECTION = "restore"
_RESTORE_WHITELIST_FILES_OPTION = "whitelist_files"
_RESTORE_WHITELIST_FOLDERS_OPTION = "whitelist_folders"
DEFAULT_GLOBAL_RESTORE_WHITELIST_FILES: tuple[str, ...] = (
    "vkd3d-proton.cache.write",
)
DEFAULT_GLOBAL_RESTORE_WHITELIST_FOLDERS: tuple[str, ...] = ()

_ui_scale: float = _DEFAULT_SCALE
_font_family: str = _DEFAULT_FONT_FAMILY
_language: str = _DEFAULT_LANGUAGE


def get_ui_config_path() -> Path:
    """Return the path to the amethyst.ini config file."""
    return get_config_dir() / "amethyst.ini"


def _clean_restore_whitelist_patterns(patterns) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in patterns or []:
        pattern = str(value).strip()
        key = pattern.casefold()
        if not pattern or key in seen:
            continue
        seen.add(key)
        cleaned.append(pattern)
    return cleaned


def load_global_restore_whitelist() -> tuple[list[str], list[str]]:
    """Return app-wide runtime file and folder patterns kept on restore."""
    import json

    path = get_ui_config_path()
    if not path.is_file():
        return (list(DEFAULT_GLOBAL_RESTORE_WHITELIST_FILES),
                list(DEFAULT_GLOBAL_RESTORE_WHITELIST_FOLDERS))
    try:
        parser = _read_ini(path)
    except Exception:
        return (list(DEFAULT_GLOBAL_RESTORE_WHITELIST_FILES),
                list(DEFAULT_GLOBAL_RESTORE_WHITELIST_FOLDERS))

    def _load(option: str, defaults: tuple[str, ...]) -> list[str]:
        if not parser.has_option(_RESTORE_SECTION, option):
            return list(defaults)
        try:
            value = json.loads(parser.get(_RESTORE_SECTION, option))
            if not isinstance(value, list):
                return list(defaults)
            return _clean_restore_whitelist_patterns(value)
        except Exception:
            return list(defaults)

    return (
        _load(_RESTORE_WHITELIST_FILES_OPTION,
              DEFAULT_GLOBAL_RESTORE_WHITELIST_FILES),
        _load(_RESTORE_WHITELIST_FOLDERS_OPTION,
              DEFAULT_GLOBAL_RESTORE_WHITELIST_FOLDERS),
    )


def save_global_restore_whitelist(files, folders) -> None:
    """Persist app-wide runtime file and folder patterns."""
    import json

    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _RESTORE_SECTION not in parser:
        parser[_RESTORE_SECTION] = {}
    section = parser[_RESTORE_SECTION]
    section[_RESTORE_WHITELIST_FILES_OPTION] = json.dumps(
        _clean_restore_whitelist_patterns(files)).replace("%", "%%")
    section[_RESTORE_WHITELIST_FOLDERS_OPTION] = json.dumps(
        _clean_restore_whitelist_patterns(folders)).replace("%", "%%")
    _write_ini(parser, path)


def _new_parser() -> "configparser.ConfigParser":
    """A ConfigParser tolerant of a duplicated option/section (last value wins
    instead of raising). amethyst.ini is shared with column_state.py, which uses
    a case-preserving optionxform; a legacy key that differs only in case (e.g.
    ``w_Mod Name`` vs ``w_mod name`` in [qt_columns]) would otherwise make EVERY
    read here raise DuplicateOptionError and break all saves. strict=False lets
    the file still load so settings can be written."""
    return configparser.ConfigParser(strict=False)


# ---------------------------------------------------------------------------
# Shared ini read cache + atomic writer
# ---------------------------------------------------------------------------
# Parsed-parser cache keyed by path, validated by (st_mtime_ns, st_size) so an
# external edit is picked up. Read-only call sites share the cached parser via
# _read_ini and must never mutate it; save paths build their OWN parser from a
# fresh disk read, mutate that, and hand it to _write_ini - which writes
# atomically and refreshes the cache with exactly what was written.
_ini_cache: dict[str, tuple[tuple[int, int], "configparser.ConfigParser"]] = {}
_ini_cache_lock = threading.Lock()


def _ini_stat_key(path: Path) -> tuple[int, int]:
    """(st_mtime_ns, st_size) cache-validity key for *path*."""
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)


def _read_ini(path: Path) -> "configparser.ConfigParser":
    """Cached parse of *path* - treat the returned parser as read-only."""
    try:
        key = _ini_stat_key(path)
    except OSError:
        return _new_parser()
    path_str = str(path)
    with _ini_cache_lock:
        cached = _ini_cache.get(path_str)
        if cached is not None and cached[0] == key:
            return cached[1]
    parser = _new_parser()
    parser.read(path)
    with _ini_cache_lock:
        _ini_cache[path_str] = (key, parser)
    return parser


def _write_ini(parser: "configparser.ConfigParser", path: Path) -> None:
    """Serialize *parser* to *path* atomically and refresh the read cache."""
    edit = _settings_edit.get()
    if edit is not None and path == edit["path"]:
        edit["parser"] = deepcopy(parser)
        edit["changed"] = True
        return
    buf = io.StringIO()
    parser.write(buf)
    write_atomic_text(path, buf.getvalue())
    if parser.optionxform("A") == "A":
        parser = _new_parser()
        parser.read_string(buf.getvalue())
    path_str = str(path)
    with _ini_cache_lock:
        try:
            _ini_cache[path_str] = (_ini_stat_key(path), parser)
        except OSError:
            _ini_cache.pop(path_str, None)


_settings_edit = ContextVar("ui_settings_edit", default=None)


class UiSettingsChangedError(ValueError):
    pass


def _read_for_write(path):
    edit = _settings_edit.get()
    if edit is not None and path == edit["path"]:
        return deepcopy(edit["parser"])
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    return parser


@contextmanager
def edit_ui_settings():
    """Stage existing save helpers and publish their changes in one write."""
    global _language, _ui_scale, _date_format, _date_format_loaded
    from Utils.operations import acquire_resource_operation

    path = get_ui_config_path()
    if _settings_edit.get() is not None:
        raise RuntimeError("Nested settings edits are not supported.")
    with acquire_resource_operation(
            "ui.settings:" + str(path.absolute()), "settings.set",
            owner="headless:settings.set"):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("The settings file must be a regular file.")
        original = path.read_bytes() if path.exists() else None
        parser = _new_parser()
        parser.optionxform = str
        if original is not None:
            parser.read_string(original.decode("utf-8"))
        state = (_language, _ui_scale, _date_format, _date_format_loaded)
        edit = {"path": path, "parser": parser, "changed": False}
        token = _settings_edit.set(edit)
        try:
            yield
            if edit["changed"]:
                latest = path.read_bytes() if path.exists() else None
                if path.is_symlink() or latest != original:
                    raise UiSettingsChangedError("Settings changed during the edit; read them again.")
                parser = edit["parser"]
                if _META_SECTION not in parser:
                    parser[_META_SECTION] = {}
                parser[_META_SECTION]["version"] = str(_APP_INI_VERSION)
                if not parser.has_option(_INI_SECTION, _APPEARANCE_OPTION):
                    if _INI_SECTION not in parser:
                        parser[_INI_SECTION] = {}
                    parser[_INI_SECTION][_APPEARANCE_OPTION] = _APPEARANCE_DEFAULT
                _settings_edit.reset(token)
                token = None
                _write_ini(parser, path)
        except BaseException:
            _language, _ui_scale, _date_format, _date_format_loaded = state
            raise
        finally:
            if token is not None:
                _settings_edit.reset(token)


def _get_portal_scale() -> float:
    """Read the DE scale via the XDG Settings portal.

    Works inside Flatpak sandboxes and on Wayland where xrandr / kscreen-doctor
    are absent.  Reads ``org.gnome.desktop.interface`` because every major
    portal backend (xdg-desktop-portal-gnome/-kde/-hyprland/-wlr) exposes
    ``scaling-factor`` and ``text-scaling-factor`` under that namespace
    regardless of the actual DE.  Returns the larger of the two, or 1.0 if the
    portal is unreachable.
    """
    def _read(key: str) -> str:
        # Use gdbus if available, fall back to dbus-send - one of the two
        # ships with essentially every Linux distro and Flatpak runtime.
        for cmd in (
            ["gdbus", "call", "--session",
             "--dest", "org.freedesktop.portal.Desktop",
             "--object-path", "/org/freedesktop/portal/desktop",
             "--method", "org.freedesktop.portal.Settings.Read",
             "org.gnome.desktop.interface", key],
            ["dbus-send", "--session", "--print-reply=literal",
             "--dest=org.freedesktop.portal.Desktop",
             "/org/freedesktop/portal/desktop",
             "org.freedesktop.portal.Settings.Read",
             "string:org.gnome.desktop.interface", f"string:{key}"],
        ):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
                if r.returncode == 0 and r.stdout.strip():
                    return r.stdout
            except Exception:
                continue
        return ""

    scale = 1.0
    # Integer scaling-factor (uint32): 0 or 1 → no scaling, ≥2 → HiDPI
    raw = _read("scaling-factor")
    m = _re.search(r"uint32\s+(\d+)", raw) or _re.search(r"\b(\d+)\b", raw)
    if m:
        try:
            v = int(m.group(1))
            if v >= 2:
                scale = max(scale, float(v))
        except ValueError:
            pass
    # Fractional text-scaling-factor (double), e.g. 1.25
    raw = _read("text-scaling-factor")
    m = _re.search(r"([0-9]+\.[0-9]+)", raw)
    if m:
        try:
            v = float(m.group(1))
            if v > 1.0:
                scale = max(scale, v)
        except ValueError:
            pass
    return scale


def _get_compositor_scale(portal_scale: "float | None" = None) -> float:
    """Return the display compositor's global scale factor (>1.0 on HiDPI).

    Tries, in order:
      1. XDG Settings portal (Flatpak-safe, works on Wayland & fractional)
      2. kscreen-doctor  (KDE Plasma 6 - per-output scale from compositor)
      3. gsettings       (GNOME - integer scaling-factor)
      4. GDK_SCALE / QT_SCALE_FACTOR / GDK_DPI_SCALE environment variables

    Returns 1.0 if nothing is detected or all sources fail.
    """
    # get_screen_info() already queries the portal separately so it can expose
    # that subprocess cost in the startup trace.  Reuse that result instead of
    # making the same two D-Bus calls for a second time.  Direct callers retain
    # the original behaviour by leaving *portal_scale* unset.
    portal = (_get_portal_scale() if portal_scale is None
              else float(portal_scale))
    if portal > 1.0:
        return portal

    # KDE Plasma 6: per-output scale lives in the compositor; kscreen-doctor
    # exposes it.  Output contains ANSI colour codes so strip those first.
    # The binary isn't in Flatpak runtimes, so retry via flatpak-spawn --host
    # (--directory=/ because the sandbox cwd doesn't exist on the host) so
    # Flatpak and AppImage detect the same scale on the same machine.
    out = _run_capture(["kscreen-doctor", "-o"])
    if not out:
        out = _run_capture(["flatpak-spawn", "--host", "--directory=/", "kscreen-doctor", "-o"])
    if out:
        clean = _re.sub(r"\x1b\[[0-9;]*m", "", out)
        scales = [float(m.group(1)) for m in _re.finditer(r"Scale:\s*([\d.]+)", clean)]
        if scales:
            return max(1.0, max(scales))

    # GNOME: integer scaling-factor (fractional scaling is not exposed here,
    # but integer scaling is still better than nothing).  Output looks like
    # "uint32 2" - anchor on the type prefix so the regex doesn't match the
    # "32" inside "uint32".  Inside Flatpak, sandboxed gsettings reads default
    # (empty) dconf, so ask the host when the sandbox copy reports nothing.
    for argv in (
        ["gsettings", "get", "org.gnome.desktop.interface", "scaling-factor"],
        ["flatpak-spawn", "--host", "--directory=/",
         "gsettings", "get", "org.gnome.desktop.interface", "scaling-factor"],
    ):
        out = _run_capture(argv, timeout=2)
        m = _re.search(r"uint32\s+(\d+)", out)
        if m and int(m.group(1)) > 1:
            return float(int(m.group(1)))

    # Environment variables set by some DEs / launch wrappers. QT_SCALE_FACTOR
    # only counts when someone ELSE set it: after a settings re-exec the env
    # holds OUR OWN value (marker _AMM_OWNS_SCALE, see gui_qt/app.py run()),
    # and reading it back as a "compositor" signal would make a once-applied
    # auto scale sticky forever.
    ours = os.environ.get("_AMM_OWNS_SCALE") == "1"
    env_vars = ("GDK_SCALE",) if ours else ("GDK_SCALE", "QT_SCALE_FACTOR")
    env_scale = 1.0
    for var in env_vars:
        try:
            v = os.environ.get(var, "").strip()
            if v:
                f = float(v)
                if f > 1.0:
                    env_scale = max(env_scale, f)
        except Exception:
            pass
    # GDK_DPI_SCALE is a fractional multiplier applied on top of GDK_SCALE
    try:
        v = os.environ.get("GDK_DPI_SCALE", "").strip()
        if v:
            f = float(v)
            if f > 1.0:
                env_scale *= f
    except Exception:
        pass
    if env_scale > 1.0:
        return env_scale

    return 1.0


def _get_xft_dpi_scale() -> float:
    """Return the DE-advertised Xft.dpi as a scale factor (Xft.dpi / 96).

    Qt's xcb backend consumes Xft.dpi itself (devicePixelRatio = Xft.dpi/96),
    so a raised value means Qt already scales the UI and any QT_SCALE_FACTOR
    we add would multiply on top of it.  Probed via xrdb, retried through
    flatpak-spawn --host because the Flatpak runtime doesn't ship xrdb.
    Returns 1.0 when unset/unreadable.
    """
    out = _run_capture(["xrdb", "-query"], timeout=2)
    if not out:
        out = _run_capture(
            ["flatpak-spawn", "--host", "--directory=/", "xrdb", "-query"],
            timeout=2)
    m = _re.search(r"^Xft\.dpi:\s*([\d.]+)", out, _re.MULTILINE)
    if m:
        try:
            dpi = float(m.group(1))
            if dpi > 0:
                return dpi / 96.0
        except ValueError:
            pass
    return 1.0


def _parse_xrandr(stdout: str, screen_name: str | None = None) -> tuple[int, int]:
    """Pick (w, h) of the 'primary' monitor from xrandr output, else first connected."""
    first = (0, 0)
    for line in stdout.splitlines():
        match = _re.match(r"(\S+) connected (primary )?(\d+)x(\d+)[+-]\d+[+-]\d+", line)
        if match is None:
            continue
        name, primary, width, height = match.groups()
        size = int(width), int(height)
        if screen_name and name != screen_name:
            continue
        if screen_name or primary:
            return size
        if first == (0, 0):
            first = size
    return first


def _parse_wlr_randr(stdout: str, screen_name: str | None = None) -> tuple[int, int]:
    if screen_name:
        stdout = next((block for block in _re.split(r"(?m)(?=^\S)", stdout)
                       if block.split(maxsplit=1)[:1] == [screen_name]), "")
    match = _re.search(r"(\d+)x(\d+) px.*\bcurrent\b", stdout)
    if match is None:
        return 0, 0
    width, height = map(int, match.groups())
    if screen_name and _re.search(r"(?m)^\s*Transform: (?:flipped-)?(?:90|270)\s*$", stdout):
        return height, width
    return width, height


def _parse_kscreen_mode(stdout: str, screen_name: str) -> tuple[int, int]:
    try:
        outputs = json.loads(stdout)["outputs"]
        output = next(o for o in outputs if o["name"] == screen_name and o["enabled"])
        mode = next(m for m in output["modes"] if m["id"] == output["currentModeId"])
        width, height = mode["size"]["width"], mode["size"]["height"]
        if type(width) is not int or type(height) is not int:
            return 0, 0
        return (height, width) if output["rotation"] in (2, 8) else (width, height)
    except (KeyError, TypeError, ValueError, StopIteration):
        return 0, 0


def _run_capture(argv: list[str], timeout: int = 3) -> str:
    """Run argv, return stdout on success, '' on any failure."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            return r.stdout
    except Exception:
        pass
    return ""


def get_monitor_pixel_size(screen_name: str | None = None) -> tuple[int, int]:
    """Return the named or primary output's size in pixels, or (0, 0)."""
    probes = [(["xrandr", "--current"], _parse_xrandr), (["wlr-randr"], _parse_wlr_randr)]
    if screen_name and os.environ.get("WAYLAND_DISPLAY"):
        probes.reverse()
        if "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").split(":"):
            probes.insert(0, (["kscreen-doctor", "-j"], _parse_kscreen_mode))
    for command, parse in probes:
        out = _run_capture(command) or _run_capture(["flatpak-spawn", "--host", "--directory=/", *command])
        if out:
            size = parse(out, screen_name)
            if size != (0, 0):
                return size
    return 0, 0


# Toolkit-specific display probe → (width, height, de_scale). Injected by the
# GUI (set_screen_probe) so this module needn't import a GUI toolkit. When
# unset, get_screen_info falls back to the xrandr/wlr-randr + portal path.
_screen_probe: "callable | None" = None


def set_screen_probe(fn: "callable | None") -> None:
    """Register a callable() -> (width, height, de_scale) display probe."""
    global _screen_probe
    _screen_probe = fn


def _record_display_probe(timing, label: str, started: float) -> None:
    if timing is not None:
        timing.record(label, phase_started=started,
                      category="display probe")


def get_screen_info(timing=None) -> tuple[int, int, float]:
    """Return (screen_width, screen_height, detected_scale) for the primary display."""
    probe_started = time.perf_counter()
    if _screen_probe is not None:
        try:
            w, h, de_scale = _screen_probe()
        except Exception:
            _record_display_probe(
                timing, "Probe display through GUI toolkit", probe_started)
            return 0, 0, _DEFAULT_SCALE
        _record_display_probe(
            timing, "Probe display through GUI toolkit", probe_started)
    else:
        # No GUI toolkit attached: derive size from xrandr/wlr-randr and let the
        # portal/compositor path below supply the scale.
        w, h = get_monitor_pixel_size()
        de_scale = 1.0
        _record_display_probe(
            timing, "Probe primary display geometry", probe_started)
    if w <= 0 or h <= 0:
        return w, h, _DEFAULT_SCALE

    # Xft.dpi guard: Qt's xcb backend reads Xft.dpi on its own and scales the
    # whole UI by Xft.dpi/96 (that is where devicePixelRatio comes from on
    # X11/XWayland). When the DE advertises a raised Xft.dpi - KDE/GNOME on
    # X11 with scaling, GNOME 47+ XWayland native scaling (GH#337: Xft.dpi=192
    # at 200%) - the display scale is ALREADY handled, and a QT_SCALE_FACTOR
    # we set would multiply on top of it, not replace it. So auto must stay
    # at 1.0. (The opposite of the Tk era: Tk ignores Xft.dpi, which is why
    # this module used to apply the scale itself.)
    probe_started = time.perf_counter()
    xft_scale = _get_xft_dpi_scale()
    _record_display_probe(timing, "Probe Xft DPI scaling", probe_started)
    if xft_scale > 1.05:
        return w, h, 1.0

    # Wayland guard: we force xcb, so on Wayland we run under XWayland and
    # compositors without a raised Xft.dpi (GNOME pre-47, KDE in "Scaled by
    # the system" mode) upscale the window themselves. Either way the scale
    # is applied outside the app - scaling again would double-scale.
    on_wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    # Before QApplication exists there is no toolkit screen probe, so
    # de_scale is necessarily 1.0.  In that exact startup case every branch
    # below already resolves to 1.0 on Wayland, regardless of what the portal
    # or compositor reports.  Return the same answer immediately instead of
    # waiting on kscreen-doctor/gsettings subprocesses (kscreen-doctor alone
    # can consume its full three-second timeout during login/startup).
    if on_wayland and _screen_probe is None:
        probe_started = time.perf_counter()
        _record_display_probe(
            timing, "Skip redundant XWayland compositor probes",
            probe_started)
        return w, h, 1.0

    probe_started = time.perf_counter()
    portal_scale = _get_portal_scale()
    _record_display_probe(timing, "Probe XDG portal scaling", probe_started)
    probe_started = time.perf_counter()
    compositor_scale = _get_compositor_scale(portal_scale=portal_scale)
    _record_display_probe(timing, "Probe desktop compositor scaling",
                          probe_started)
    compositor = max(portal_scale, compositor_scale)
    if on_wayland and compositor > 1.0 and de_scale <= 1.05:
        return w, h, 1.0

    # XDG Settings portal / compositor gives an authoritative scale on every
    # backend that supports fractional scaling (GNOME/KDE/wlroots). When it
    # reports a value, trust it and skip the brittle "derive from monitor
    # height" path - that exists only for setups that don't tell us their
    # scale.
    if compositor > 1.0:
        scale = round(min(_AUTO_MAX_SCALE, compositor) * 20) / 20
        return w, h, scale
    if on_wayland:
        return w, h, 1.0

    # On multi-monitor setups winfo_screenwidth/height is the combined virtual
    # desktop - use xrandr to get just the primary monitor's physical size.
    # xrandr reports unscaled physical pixels, so we divide by de_scale.
    # When xrandr is unavailable (e.g. Flatpak sandbox without host xrandr),
    # Tk's winfo_screenheight on Wayland/XWayland typically reports the
    # logical (already-scaled) size, so dividing again would halve the scale.
    probe_started = time.perf_counter()
    pm_w, pm_h = get_monitor_pixel_size()
    _record_display_probe(
        timing, "Confirm primary display geometry", probe_started)
    if pm_h > 0:
        w, h = pm_w, pm_h
        physical_h = h / de_scale if de_scale > 1.0 else h
    else:
        physical_h = h
    # Resolution-only fallback. A bare resolution is a weak scaling signal -
    # a 27" 1440p desktop monitor at 100% DE scale wants 1.0 - so only kick
    # in above 1600p (e.g. 4K), capped at _AUTO_MAX_SCALE. Never auto-scale
    # below 1.0: detection is unreliable enough on Wayland / Flatpak /
    # multi-monitor that a sub-1.0 result is almost always wrong.
    if physical_h > 1600:
        scale = min(_AUTO_MAX_SCALE, physical_h / 1080)
    else:
        scale = 1.0
    scale = round(scale * 20) / 20  # Snap to nearest 0.05
    return w, h, scale


def detect_hidpi_scale(timing=None) -> float:
    """Detect suggested UI scale (compositor-reported, else screen height).

    Returns 1.0 whenever the scale is already applied outside the app: a
    raised Xft.dpi (Qt xcb self-scales by it) or a Wayland session (the
    compositor upscales XWayland). Otherwise prefers the DE/compositor's own
    scale (portal, kscreen-doctor, gsettings, env vars). Resolution fallback:
    heights ≤1600 → 1.0; above scales by h/1080, capped at _AUTO_MAX_SCALE
    (1.5x); manual selection can still go higher.
    """
    _, _, scale = get_screen_info(timing=timing)
    return scale


def load_ui_scale(timing=None) -> float:
    """Load ui_scale from INI. Returns the value, clamped to [0.5, 3.0].

    When config is missing or scale=auto, uses detect_hidpi_scale() for automatic
    scaling based on screen size.
    """
    global _ui_scale
    path = get_ui_config_path()
    if not path.is_file():
        _ui_scale = detect_hidpi_scale(timing=timing)
        _write_scale_ini(path, _INI_AUTO)
        _seed_first_run_defaults(path)
        return _ui_scale
    try:
        parser = _read_ini(path)
        if parser.has_section(_INI_SECTION) and parser.has_option(_INI_SECTION, _INI_OPTION):
            raw = parser.get(_INI_SECTION, _INI_OPTION).strip().lower()
            if raw == _INI_AUTO:
                _ui_scale = detect_hidpi_scale(timing=timing)
            else:
                _ui_scale = _clamp(float(raw))
        else:
            _ui_scale = detect_hidpi_scale(timing=timing)
    except (configparser.Error, ValueError):
        _ui_scale = detect_hidpi_scale(timing=timing)
    return _ui_scale


def _write_scale_ini(path: Path, scale_str: str) -> None:
    """Write the [ui] scale to amethyst.ini."""
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _INI_SECTION not in parser:
        parser[_INI_SECTION] = {}
    parser[_INI_SECTION][_INI_OPTION] = scale_str
    _write_ini(parser, path)


def _seed_first_run_defaults(path: Path) -> None:
    """Write first-run-only defaults for collections and hidden columns.

    Called exactly once, when the INI file is first created. Existing installs
    never run this code path so their behaviour is unchanged.
    """
    try:
        parser = _new_parser()
        if path.is_file():
            parser.read(path)
        if _COLLECTIONS_SECTION not in parser:
            parser[_COLLECTIONS_SECTION] = {}
        parser[_COLLECTIONS_SECTION]["max_concurrent"] = str(_FIRST_RUN_MAX_CONCURRENT)
        parser[_COLLECTIONS_SECTION]["max_extract_workers"] = str(_FIRST_RUN_MAX_EXTRACT_WORKERS)
        if _COLUMNS_SECTION not in parser:
            parser[_COLUMNS_SECTION] = {}
        parser[_COLUMNS_SECTION]["hidden"] = ",".join(str(x) for x in _FIRST_RUN_HIDDEN_COLUMNS)
        parser[_COLUMNS_SECTION]["introduced"] = ",".join(str(x) for x in _FIRST_RUN_HIDDEN_COLUMNS)
        _write_ini(parser, path)
    except Exception:
        pass


def save_ui_scale(scale: float | str) -> None:
    """Write ui_scale to INI. Value is clamped to [0.5, 3.0]. Pass 'auto' for automatic."""
    global _ui_scale
    if isinstance(scale, str) and scale.strip().lower() == _INI_AUTO:
        _ui_scale = detect_hidpi_scale()
        scale_str = _INI_AUTO
    else:
        _ui_scale = _clamp(float(scale))
        scale_str = str(_ui_scale)
    _write_scale_ini(get_ui_config_path(), scale_str)


def get_ui_scale() -> float:
    """Return the current ui_scale (call load_ui_scale first at startup)."""
    return _ui_scale


def load_ui_scale_is_auto() -> bool:
    """Return True when [ui] scale is literally 'auto' (or unset → auto default).

    load_ui_scale() resolves 'auto' into a concrete float, so the Settings UI
    needs this to know whether to show the Auto checkbox as ticked. A missing
    file / section / key counts as auto (that is the first-run default written
    by load_ui_scale)."""
    path = get_ui_config_path()
    if not path.is_file():
        return True
    try:
        parser = _read_ini(path)
        raw = parser.get(_INI_SECTION, _INI_OPTION, fallback=_INI_AUTO).strip().lower()
        return raw == _INI_AUTO
    except Exception:
        return True


def load_font_family() -> str:
    """Load font_family from INI. Returns the value, or the default if unset."""
    global _font_family
    path = get_ui_config_path()
    if not path.is_file():
        return _font_family
    try:
        parser = _read_ini(path)
        value = parser.get(_INI_SECTION, _INI_FONT_OPTION, fallback="").strip()
        _font_family = value if value else _DEFAULT_FONT_FAMILY
    except Exception:
        pass
    return _font_family


def load_language() -> str:
    """Load the UI language code from amethyst.ini [ui] language.

    Returns "" (follow system locale) when unset. The value is cached so
    get_language() can be called cheaply after this runs once at startup.
    """
    global _language
    path = get_ui_config_path()
    if not path.is_file():
        return _language
    try:
        parser = _read_ini(path)
        _language = parser.get(
            _INI_SECTION, _INI_LANGUAGE_OPTION, fallback="").strip()
    except Exception:
        pass
    return _language


def save_language(code: str) -> None:
    """Persist the UI language code to amethyst.ini [ui] language.

    Pass "" to follow the system locale. Takes effect on next launch.
    """
    global _language
    _language = (code or "").strip()
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _INI_SECTION not in parser:
        parser[_INI_SECTION] = {}
    parser[_INI_SECTION][_INI_LANGUAGE_OPTION] = _language
    _write_ini(parser, path)


def get_language() -> str:
    """Return the current language code (call load_language first at startup)."""
    return _language


def load_date_format() -> str:
    global _date_format, _date_format_loaded
    try:
        value = _read_ini(get_ui_config_path()).get(
            _INI_SECTION, _INI_DATE_FORMAT_OPTION,
            fallback="mm/dd/yy").strip().lower()
    except (configparser.Error, OSError):
        value = "mm/dd/yy"
    _date_format = value if value in _DATE_FORMAT_PATTERNS else "mm/dd/yy"
    _date_format_loaded = True
    return _date_format


def save_date_format(value: str) -> None:
    global _date_format, _date_format_loaded
    if value not in _DATE_FORMAT_PATTERNS:
        raise ValueError(f"Unsupported date format: {value}")
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _INI_SECTION not in parser:
        parser[_INI_SECTION] = {}
    parser[_INI_SECTION][_INI_DATE_FORMAT_OPTION] = value
    _write_ini(parser, path)
    _date_format = value
    _date_format_loaded = True


def display_date_pattern(*, with_time: bool = False) -> str:
    if not _date_format_loaded:
        load_date_format()
    pattern = _DATE_FORMAT_PATTERNS[_date_format]
    return pattern + " %H:%M" if with_time else pattern


def load_default_priority_mode() -> str:
    try:
        value = _read_ini(get_ui_config_path()).get(
            _INI_SECTION, "default_priority_mode", fallback="default").strip().lower()
    except (configparser.Error, OSError):
        value = "default"
    return value if value in ("default", "reversed") else "default"


def save_default_priority_mode(value: str) -> None:
    if value not in ("default", "reversed"):
        raise ValueError(f"Unsupported priority mode: {value}")
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _INI_SECTION not in parser:
        parser[_INI_SECTION] = {}
    parser[_INI_SECTION]["default_priority_mode"] = value
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Shortcut overrides. Defaults and validation live in the Qt module; this
# layer only persists its portable keyboard and mouse binding strings.
# ---------------------------------------------------------------------------
_SHORTCUTS_SECTION = "shortcuts"
_MOUSE_SHORTCUTS_SECTION = "mouse_shortcuts"
_SHORTCUT_SETTINGS_SECTION = "shortcut_settings"


def _load_shortcut_section(section: str) -> dict[str, str]:
    path = get_ui_config_path()
    if not path.is_file():
        return {}
    try:
        parser = _read_ini(path)
        if section not in parser:
            return {}
        return {key.strip().lower(): value.strip().replace("%%", "%")
                for key, value in parser.items(
                    section, raw=True)
                if key.strip() and value.strip()}
    except Exception:
        return {}


def load_shortcut_overrides() -> dict[str, str]:
    """Return saved shortcut overrides keyed by action ID.

    The old mouse-only section is merged for a seamless migration. New values
    in the unified section take precedence.
    """
    overrides = _load_shortcut_section(_MOUSE_SHORTCUTS_SECTION)
    overrides.update(_load_shortcut_section(_SHORTCUTS_SECTION))
    return overrides


def load_disabled_shortcut_inputs() -> set[str]:
    values = _load_shortcut_section(_SHORTCUT_SETTINGS_SECTION)
    return {kind for kind in ("keyboard", "mouse")
            if values.get(f"disable_{kind}", "").lower()
            in ("1", "true", "yes", "on")}


def save_disabled_shortcut_inputs(disabled: set[str]) -> None:
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    parser[_SHORTCUT_SETTINGS_SECTION] = {
        f"disable_{kind}": "1" if kind in disabled else "0"
        for kind in ("keyboard", "mouse")
    }
    _write_ini(parser, path)


def save_shortcut_overrides(overrides: dict[str, str]) -> None:
    """Replace all saved keyboard and mouse shortcut overrides."""
    from Utils.ui.shortcut_bindings import plugin_shortcut_id
    cleaned = {}
    for key, value in overrides.items():
        key = str(key).strip().lower()
        value = str(value).strip()
        if (_re.fullmatch(r"[a-z0-9_]+", key) or plugin_shortcut_id(key)) and value:
            # BasicInterpolation requires literal percent keys to be escaped.
            cleaned[key] = value.replace("%", "%%")

    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    parser.remove_section(_SHORTCUTS_SECTION)
    parser.remove_section(_MOUSE_SHORTCUTS_SECTION)
    if cleaned:
        parser[_SHORTCUTS_SECTION] = cleaned
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Filter selections. Each tab is one compact JSON object in [filters]; fixed
# checks are tri-state integers and dynamic selections are string lists.
# ---------------------------------------------------------------------------
_FILTERS_SECTION = "filters"
_FILTER_STATE_NAMES = (
    "modlist",
    "plugins",
    "mod_files",
    "data",
    "downloads",
    "text_files",
    "saves",
)


def _normalise_filter_state(state) -> dict:
    if not isinstance(state, dict):
        return {}
    cleaned = {}
    for raw_key, value in state.items():
        key = str(raw_key).strip().lower()
        if not _re.fullmatch(r"[a-z0-9_]+", key):
            continue
        if isinstance(value, int) and not isinstance(value, bool):
            if value in (1, 2):
                cleaned[key] = value
        elif isinstance(value, (list, tuple, set, frozenset)):
            items = frozenset(item for item in value if isinstance(item, str))
            if items:
                cleaned[key] = items
    return cleaned


def load_filter_states() -> dict[str, dict]:
    """Return active filter selections keyed by tab name."""
    import json
    path = get_ui_config_path()
    if not path.is_file():
        return {}
    try:
        parser = _read_ini(path)
        if _FILTERS_SECTION not in parser:
            return {}
        states = {}
        for name in _FILTER_STATE_NAMES:
            raw = parser.get(
                _FILTERS_SECTION, name, raw=True, fallback="").strip()
            if not raw:
                continue
            state = _normalise_filter_state(
                json.loads(raw.replace("%%", "%")))
            if state:
                states[name] = state
        return states
    except Exception:
        return {}


def save_filter_states(states: dict[str, dict]) -> None:
    """Replace the saved filter selections in amethyst.ini."""
    import json
    encoded = {}
    for name in _FILTER_STATE_NAMES:
        state = _normalise_filter_state((states or {}).get(name))
        if not state:
            continue
        serializable = {
            key: sorted(value) if isinstance(value, frozenset) else value
            for key, value in state.items()
        }
        encoded[name] = json.dumps(
            serializable, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"),
        ).replace("%", "%%")

    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    parser.remove_section(_FILTERS_SECTION)
    if encoded:
        parser[_FILTERS_SECTION] = encoded
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Tab pins - per-view preferred presentation mode (full / modlist / plugins).
# A view is identified by its tab `key` (e.g. "change_version", "nexus_browser").
# When a user re-pins a tab we remember the choice here so the same view reopens
# in that mode next time. Section is [tab_pins]; value is one of the mode names.
# ---------------------------------------------------------------------------
_TAB_PINS_SECTION = "tab_pins"
_VALID_TAB_MODES = ("full", "modlist", "plugins")


def get_tab_pin(key: str) -> "str | None":
    """Return the saved presentation mode for the view *key*, or None if unset
    (view opens in whatever mode its call site requests)."""
    if not key:
        return None
    path = get_ui_config_path()
    if not path.is_file():
        return None
    try:
        parser = _read_ini(path)
        val = parser.get(_TAB_PINS_SECTION, key, fallback="").strip()
        return val if val in _VALID_TAB_MODES else None
    except Exception:
        return None


def save_tab_pin(key: str, mode: str) -> None:
    """Persist the preferred presentation *mode* for the view *key* to
    amethyst.ini [tab_pins]. No-op for an empty key or unknown mode."""
    if not key or mode not in _VALID_TAB_MODES:
        return
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _TAB_PINS_SECTION not in parser:
        parser[_TAB_PINS_SECTION] = {}
    parser[_TAB_PINS_SECTION][key] = mode
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Windows-filesystem deploy warning acknowledgements - per-game fingerprint of
# the drive layout the user chose to "Deploy anyway" on (see Utils.fs_check).
# Stored so the advisory shows once per game, re-arming if the drives change.
# ---------------------------------------------------------------------------
_FS_WARNINGS_SECTION = "fs_warnings"


def get_fs_warning_ack(game_name: str) -> str:
    """Return the acknowledged fs_check fingerprint for *game_name* ("" if
    the user has never confirmed the Windows-filesystem warning for it)."""
    if not game_name:
        return ""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_FS_WARNINGS_SECTION, game_name, fallback="").strip()
    except Exception:
        return ""


def save_fs_warning_ack(game_name: str, fingerprint: str) -> None:
    """Persist the acknowledged Windows-filesystem fingerprint for *game_name*."""
    if not game_name or not fingerprint:
        return
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _FS_WARNINGS_SECTION not in parser:
        parser[_FS_WARNINGS_SECTION] = {}
    # Escape % for ConfigParser interpolation (mount paths may contain it);
    # parser.get() on read resolves %% back to %.
    parser[_FS_WARNINGS_SECTION][game_name] = fingerprint.replace("%", "%%")
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Launcher handoff notice for loader/VFS games. The old Steam-only section is
# retained below as a compatibility fallback for existing preferences.
# ---------------------------------------------------------------------------
_STEAM_LAUNCH_SECTION = "steam_launch_notice"
_LAUNCH_HANDOFF_SECTION = "launch_handoff_notice"


def get_launch_handoff_notice_hidden(game_name: str, launcher_id: str) -> bool:
    """Whether this launcher's post-deploy wrapper notice is suppressed."""
    if not game_name or not launcher_id:
        return False
    path = get_ui_config_path()
    if not path.is_file():
        return False
    key = f"{launcher_id}.{game_name}"
    try:
        parser = _read_ini(path)
        if parser.has_option(_LAUNCH_HANDOFF_SECTION, key):
            return parser.getboolean(_LAUNCH_HANDOFF_SECTION, key,
                                     fallback=False)
        # Preserve the old Steam-only preference without suppressing a newly
        # detected Heroic/Lutris/Faugus notice for the same game.
        if launcher_id == "steam":
            return parser.getboolean(_STEAM_LAUNCH_SECTION, game_name,
                                     fallback=False)
    except Exception:
        pass
    return False


def save_launch_handoff_notice_hidden(
    game_name: str, launcher_id: str, hidden: bool,
) -> None:
    """Persist suppression per game and launcher."""
    if not game_name or not launcher_id:
        return
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _LAUNCH_HANDOFF_SECTION not in parser:
        parser[_LAUNCH_HANDOFF_SECTION] = {}
    parser[_LAUNCH_HANDOFF_SECTION][f"{launcher_id}.{game_name}"] = (
        "true" if hidden else "false"
    )
    _write_ini(parser, path)


def get_steam_launch_notice_hidden(game_name: str) -> bool:
    """Whether the post-deploy Steam launch-command notice is suppressed."""
    if not game_name:
        return False
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_STEAM_LAUNCH_SECTION, game_name,
                                 fallback=False)
    except Exception:
        return False


def save_steam_launch_notice_hidden(game_name: str, hidden: bool) -> None:
    """Persist whether to stop showing the Steam launch-command notice."""
    if not game_name:
        return
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _STEAM_LAUNCH_SECTION not in parser:
        parser[_STEAM_LAUNCH_SECTION] = {}
    parser[_STEAM_LAUNCH_SECTION][game_name] = "true" if hidden else "false"
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Fallout 3 Anniversary-Edition downgrade prompt: records the exe version the
# user chose to "Deploy anyway" on (see Utils.bethesda.fo3_version). Stored so the
# prompt shows once per game, re-arming if a game update changes the exe again.
# ---------------------------------------------------------------------------
_FO3_DOWNGRADE_SECTION = "fo3_downgrade_ack"


def get_fo3_downgrade_ack(game_name: str) -> str:
    """Return the exe version the user acknowledged the FO3 downgrade prompt
    for ("" if they never dismissed it for *game_name*)."""
    if not game_name:
        return ""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_FO3_DOWNGRADE_SECTION, game_name, fallback="").strip()
    except Exception:
        return ""


def save_fo3_downgrade_ack(game_name: str, version: str) -> None:
    """Persist the acknowledged Fallout 3 exe version for *game_name*."""
    if not game_name or not version:
        return
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _FO3_DOWNGRADE_SECTION not in parser:
        parser[_FO3_DOWNGRADE_SECTION] = {}
    parser[_FO3_DOWNGRADE_SECTION][game_name] = version.replace("%", "%%")
    _write_ini(parser, path)


def _clamp(value: float) -> float:
    return max(_MIN_SCALE, min(_MAX_SCALE, value))


# ---------------------------------------------------------------------------
# Collection settings
# ---------------------------------------------------------------------------
_COLLECTIONS_SECTION = "collections"

# Defaults are 8/8; more concurrency past this gives little practical benefit.
_DEFAULT_MAX_CONCURRENT = 8
_DEFAULT_MAX_EXTRACT_WORKERS = 8
_DEFAULT_DOWNLOAD_ORDER = "balanced"

# Upper clamps for the user-configurable concurrency (Settings ▸ Downloads).
_MAX_CONCURRENT_CEILING = 12
_MAX_EXTRACT_WORKERS_CEILING = 8

# First-run defaults - written to the INI only when it is being created for
# the first time (see load_ui_scale). Existing installs keep whatever defaults
# they had even if they have never saved these settings explicitly.
_FIRST_RUN_MAX_CONCURRENT = 8
_FIRST_RUN_MAX_EXTRACT_WORKERS = 8
_FIRST_RUN_HIDDEN_COLUMNS = [2, 5, 8]  # category, installed, size


def load_collection_settings() -> dict:
    """Return shared collection and Wabbajack download settings."""
    path = get_ui_config_path()
    defaults = {
        "max_concurrent": _DEFAULT_MAX_CONCURRENT,
        "max_extract_workers": _DEFAULT_MAX_EXTRACT_WORKERS,
        "check_download_locations": True,
        "clear_archive_after_install": False,
        "download_order": _DEFAULT_DOWNLOAD_ORDER,
    }
    if not path.is_file():
        return defaults
    try:
        parser = _read_ini(path)
        if not parser.has_section(_COLLECTIONS_SECTION):
            return defaults
        s = parser[_COLLECTIONS_SECTION]
        max_concurrent = int(s.get("max_concurrent", str(_DEFAULT_MAX_CONCURRENT)))
        max_concurrent = max(1, min(_MAX_CONCURRENT_CEILING, max_concurrent))
        max_extract_workers = int(s.get("max_extract_workers", str(_DEFAULT_MAX_EXTRACT_WORKERS)))
        max_extract_workers = max(1, min(_MAX_EXTRACT_WORKERS_CEILING, max_extract_workers))
        check_download_locations = s.getboolean("check_download_locations", True)
        clear_archive_after_install = s.getboolean("clear_archive_after_install", False)
        download_order = s.get("download_order", _DEFAULT_DOWNLOAD_ORDER).strip().lower()
        if download_order not in ("balanced", "largest", "smallest"):
            download_order = _DEFAULT_DOWNLOAD_ORDER
        return {
            "max_concurrent": max_concurrent,
            "max_extract_workers": max_extract_workers,
            "check_download_locations": check_download_locations,
            "clear_archive_after_install": clear_archive_after_install,
            "download_order": download_order,
        }
    except Exception:
        return defaults


# Download speed limit (all Nexus downloads, MB/s; 0 = unlimited). Stored in
# the [collections] section because the collection installer is its main UI
# entry point, but the cap applies to every download the app performs.
_DL_SPEED_LIMIT_KEY = "download_speed_limit"
_DL_SPEED_LIMIT_CEILING = 1000.0


def load_download_speed_limit() -> float:
    """Return the download speed limit in MB/s (0 = unlimited)."""
    path = get_ui_config_path()
    if not path.is_file():
        return 0.0
    try:
        parser = _read_ini(path)
        if not parser.has_section(_COLLECTIONS_SECTION):
            return 0.0
        raw = parser[_COLLECTIONS_SECTION].get(_DL_SPEED_LIMIT_KEY, "0")
        return max(0.0, min(_DL_SPEED_LIMIT_CEILING, float(raw)))
    except Exception:
        return 0.0


def save_download_speed_limit(mbps: float) -> None:
    """Persist the download speed limit (MB/s, 0 = unlimited) to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _COLLECTIONS_SECTION not in parser:
        parser[_COLLECTIONS_SECTION] = {}
    value = max(0.0, min(_DL_SPEED_LIMIT_CEILING, float(mbps or 0)))
    parser[_COLLECTIONS_SECTION][_DL_SPEED_LIMIT_KEY] = f"{value:g}"
    _write_ini(parser, path)


_DOWNLOADS_SECTION = "downloads"
NEXUS_DOWNLOAD_SERVERS = (
    "Nexus CDN", "Amsterdam", "Prague", "Chicago", "Los Angeles", "Miami", "Dallas",
)


def load_nexus_download_server() -> str:
    try:
        value = _read_ini(get_ui_config_path()).get(
            _DOWNLOADS_SECTION, "nexus_server", fallback="")
        return value if value in NEXUS_DOWNLOAD_SERVERS else ""
    except Exception:
        return ""


def save_nexus_download_server(value: str) -> None:
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _DOWNLOADS_SECTION not in parser:
        parser[_DOWNLOADS_SECTION] = {}
    parser[_DOWNLOADS_SECTION]["nexus_server"] = (
        value if value in NEXUS_DOWNLOAD_SERVERS else "")
    _write_ini(parser, path)


def load_nexus_free_download_nxm() -> bool:
    try:
        return _read_ini(get_ui_config_path()).getboolean(
            _DOWNLOADS_SECTION, "nexus_free_download_nxm", fallback=True)
    except Exception:
        return True


def save_nexus_free_download_nxm(value: bool) -> None:
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _DOWNLOADS_SECTION not in parser:
        parser[_DOWNLOADS_SECTION] = {}
    parser[_DOWNLOADS_SECTION]["nexus_free_download_nxm"] = "true" if value else "false"
    _write_ini(parser, path)


def load_download_only() -> bool:
    """True = archives the app downloads are kept in the cache, not installed."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_DOWNLOADS_SECTION, "download_only", fallback=False)
    except Exception:
        return False


def save_download_only(value: bool) -> None:
    """Persist download_only to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _DOWNLOADS_SECTION not in parser:
        parser[_DOWNLOADS_SECTION] = {}
    parser[_DOWNLOADS_SECTION]["download_only"] = "true" if value else "false"
    _write_ini(parser, path)


def load_focus_on_download() -> bool:
    """True = raises the main window when a download is started."""
    try:
        return _read_ini(get_ui_config_path()).getboolean(
            _DOWNLOADS_SECTION, "focus_on_download", fallback=True)
    except Exception:
        return True


def save_focus_on_download(value: bool) -> None:
    """Persist focus_on_download to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _DOWNLOADS_SECTION not in parser:
        parser[_DOWNLOADS_SECTION] = {}
    parser[_DOWNLOADS_SECTION]["focus_on_download"] = "true" if value else "false"
    _write_ini(parser, path)

def save_collection_settings(max_concurrent: int,
                              check_download_locations: bool = True,
                              clear_archive_after_install: bool = False,
                              max_extract_workers: int = _DEFAULT_MAX_EXTRACT_WORKERS,
                              download_order: str | None = None) -> None:
    """Persist shared collection and Wabbajack download settings."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _COLLECTIONS_SECTION not in parser:
        parser[_COLLECTIONS_SECTION] = {}
    if download_order is not None:
        parser[_COLLECTIONS_SECTION]["download_order"] = download_order
    parser[_COLLECTIONS_SECTION]["max_concurrent"] = str(max(1, min(_MAX_CONCURRENT_CEILING, max_concurrent)))
    parser[_COLLECTIONS_SECTION]["max_extract_workers"] = str(max(1, min(_MAX_EXTRACT_WORKERS_CEILING, max_extract_workers)))
    parser[_COLLECTIONS_SECTION]["check_download_locations"] = "true" if check_download_locations else "false"
    parser[_COLLECTIONS_SECTION]["clear_archive_after_install"] = "true" if clear_archive_after_install else "false"
    _write_ini(parser, path)


def save_max_extract_workers(value: int) -> None:
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _COLLECTIONS_SECTION not in parser:
        parser[_COLLECTIONS_SECTION] = {}
    parser[_COLLECTIONS_SECTION]["max_extract_workers"] = str(
        max(1, min(_MAX_EXTRACT_WORKERS_CEILING, int(value))))
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Extraction resource limits
# ---------------------------------------------------------------------------
# Applies to potentially expensive extraction work across single installs,
# Downloads and collections. Tiny ZIPs retain their in-process fast path.
_EXTRACTION_SECTION = "extraction"

# 0 = no cap (7z -mmt=on, all cores). Clamp guards a hand-edited INI.
_EXTRACTION_THREADS_CEILING = 128


def load_extraction_settings() -> dict:
    """Return extraction resource settings with keys:

    * ``cpu_threads`` - int; max CPU threads per extractor process
      (0 = use all cores).
    * ``low_priority`` - bool; run extractor processes at low CPU + disk
      priority so foreground applications stay responsive.
    """
    path = get_ui_config_path()
    defaults = {"cpu_threads": 0, "low_priority": False}
    if not path.is_file():
        return defaults
    try:
        parser = _read_ini(path)
        if not parser.has_section(_EXTRACTION_SECTION):
            return defaults
        s = parser[_EXTRACTION_SECTION]
        cpu_threads = int(s.get("cpu_threads", "0"))
        cpu_threads = max(0, min(_EXTRACTION_THREADS_CEILING, cpu_threads))
        low_priority = s.getboolean("low_priority", False)
        return {"cpu_threads": cpu_threads, "low_priority": low_priority}
    except Exception:
        return defaults


def _save_extraction_option(key: str, value: str) -> None:
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _EXTRACTION_SECTION not in parser:
        parser[_EXTRACTION_SECTION] = {}
    parser[_EXTRACTION_SECTION][key] = value
    _write_ini(parser, path)


def save_extraction_cpu_threads(threads: int) -> None:
    """Persist the per-extraction CPU thread cap (0 = use all cores)."""
    threads = max(0, min(_EXTRACTION_THREADS_CEILING, int(threads)))
    _save_extraction_option("cpu_threads", str(threads))


def save_extraction_low_priority(value: bool) -> None:
    """Persist whether extractor processes run at low CPU/disk priority."""
    _save_extraction_option("low_priority", "true" if value else "false")


# ---------------------------------------------------------------------------
# Nexus browser settings
# ---------------------------------------------------------------------------
_NEXUS_SECTION = "nexus"


def load_nexus_show_adult() -> bool:
    """Return the persisted show_adult setting (default False)."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_NEXUS_SECTION, "show_adult", fallback=False)
    except Exception:
        return False


def load_nexus_last_premium() -> "bool | None":
    """Last successfully-validated Nexus premium status, or None if never
    recorded. Fallback for the collection-install premium gate when a live
    validate() errors (network hiccup / rate limit) - a transient failure must
    not silently demote a premium user to manual mode (GH#278)."""
    path = get_ui_config_path()
    if not path.is_file():
        return None
    try:
        parser = _read_ini(path)
        raw = parser.get(_NEXUS_SECTION, "last_known_premium", fallback="")
        if raw.strip().lower() in ("true", "false"):
            return raw.strip().lower() == "true"
        return None
    except Exception:
        return None


def save_nexus_last_premium(value: bool) -> None:
    """Persist the last successfully-validated Nexus premium status."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _NEXUS_SECTION not in parser:
        parser[_NEXUS_SECTION] = {}
    parser[_NEXUS_SECTION]["last_known_premium"] = "true" if value else "false"
    _write_ini(parser, path)


_COLUMNS_SECTION = "columns"
_WINDOW_SECTION = "window"


def load_framework_banners_collapsed() -> bool:
    path = get_ui_config_path()
    try:
        return _read_ini(path).getboolean(
            _WINDOW_SECTION, "framework_banners_collapsed", fallback=False)
    except Exception:
        return False


def save_framework_banners_collapsed(value: bool) -> None:
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _WINDOW_SECTION not in parser:
        parser[_WINDOW_SECTION] = {}
    parser[_WINDOW_SECTION]["framework_banners_collapsed"] = (
        "true" if value else "false")
    _write_ini(parser, path)


def load_qt_window_state() -> dict:
    """Return the saved Qt main-window state from amethyst.ini [window]:

    * ``geometry`` - base64 str of QMainWindow.saveGeometry() (position, size
      and maximized flag), or None if never saved.
    * ``body_split`` - [left, right] pixel sizes of the modlist ║ plugins
      splitter, or None if never saved / unparseable.
    """
    result = {"geometry": None, "body_split": None}
    path = get_ui_config_path()
    if not path.is_file():
        return result
    try:
        parser = _read_ini(path)
        geo = parser.get(_WINDOW_SECTION, "qt_geometry", fallback="").strip()
        if geo:
            result["geometry"] = geo
        raw = parser.get(_WINDOW_SECTION, "body_split", fallback="").strip()
        if raw:
            sizes = [int(x) for x in raw.split(",")]
            if len(sizes) == 2 and all(s >= 0 for s in sizes) and sum(sizes) > 0:
                result["body_split"] = sizes
    except Exception:
        pass
    return result


def save_qt_window_state(geometry_b64: str, body_split: "list[int] | None") -> None:
    """Persist the Qt main-window geometry (base64 of saveGeometry()) and the
    modlist ║ plugins splitter sizes to amethyst.ini [window] in one write."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _WINDOW_SECTION not in parser:
        parser[_WINDOW_SECTION] = {}
    parser[_WINDOW_SECTION]["qt_geometry"] = geometry_b64
    if body_split and len(body_split) == 2:
        parser[_WINDOW_SECTION]["body_split"] = ",".join(str(int(s)) for s in body_split)
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Dev mode
# ---------------------------------------------------------------------------
_DEV_SECTION = "dev"

DEV_MODE_ENV = "AMM_DEV_MODE"
FORCE_MANUAL_INSTALL_ENV = "AMM_FORCE_MANUAL_INSTALL"


def _env_flag(name: str) -> "bool | None":
    """Read *name* as a boolean, or None when it isn't set."""
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return None
    return raw in ("1", "true", "yes", "on")


def _dev_flag(key: str, env_name: str) -> bool:
    """True if *env_name* is set truthy, else [dev] *key* = true in the ini."""
    override = _env_flag(env_name)
    if override is not None:
        return override
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.get(_DEV_SECTION, key, fallback="false").strip().lower() == "true"
    except Exception:
        return False


def load_dev_mode() -> bool:
    """True with AMM_DEV_MODE=1 or [dev] devmode = true in amethyst.ini."""
    return _dev_flag("devmode", DEV_MODE_ENV)


def load_force_manual_install() -> bool:
    """True with AMM_FORCE_MANUAL_INSTALL=1 or [dev] force_manual_install = true;
    Nexus installs then use the non-premium manual-download flow."""
    return _dev_flag("force_manual_install", FORCE_MANUAL_INSTALL_ENV)


# ---------------------------------------------------------------------------
# Flatpak 32-bit self-heal warning suppression
# ---------------------------------------------------------------------------
_FLATPAK_SECTION = "flatpak"


def load_suppress_i386_warning() -> bool:
    """Return True if the user has dismissed the missing-32-bit-support warning.

    Set when the user chose "Don't show again" on the failed-auto-install
    notice - they've opted to handle it themselves (or don't run Windows tools),
    so the startup self-heal stays silent.
    """
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FLATPAK_SECTION, "suppress_i386_warning", fallback=False)
    except Exception:
        return False


def save_suppress_i386_warning(value: bool) -> None:
    """Persist the suppress_i386_warning setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _FLATPAK_SECTION not in parser:
        parser[_FLATPAK_SECTION] = {}
    parser[_FLATPAK_SECTION]["suppress_i386_warning"] = "true" if value else "false"
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Folder case normalisation setting
# ---------------------------------------------------------------------------
_FILEMAP_SECTION = "filemap"


# ---------------------------------------------------------------------------
# .nif preview settings
# ---------------------------------------------------------------------------
_NIF_SECTION = "nif_preview"


def load_nif_texture_cache() -> int:
    try:
        parser = _read_ini(get_ui_config_path())
        value = parser.getint(_NIF_SECTION, "texture_cache_mb", fallback=96)
        return value if value in (96, 192, 384) else 96
    except Exception:
        return 96


def save_nif_texture_cache(value: int) -> None:
    if value not in (96, 192, 384):
        raise ValueError("Unsupported texture cache budget")
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_ini(path) if path.is_file() else _new_parser()
    if _NIF_SECTION not in parser:
        parser[_NIF_SECTION] = {}
    parser[_NIF_SECTION]["texture_cache_mb"] = str(value)
    _write_ini(parser, path)


def load_nif_background() -> str:
    """Return the .nif viewer background preset key (default "light")."""
    path = get_ui_config_path()
    if not path.is_file():
        return "light"
    try:
        parser = _read_ini(path)
        return parser.get(_NIF_SECTION, "background", fallback="light")
    except Exception:
        return "light"


def load_nif_brightness() -> int:
    """Return the .nif viewer brightness percent (default 100 = neutral)."""
    path = get_ui_config_path()
    if not path.is_file():
        return 100
    try:
        parser = _read_ini(path)
        return parser.getint(_NIF_SECTION, "brightness", fallback=100)
    except Exception:
        return 100


def save_nif_brightness(percent: int) -> None:
    """Persist the .nif viewer brightness percent to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _NIF_SECTION not in parser:
        parser[_NIF_SECTION] = {}
    parser[_NIF_SECTION]["brightness"] = str(int(percent))
    _write_ini(parser, path)


def load_nif_cull_backfaces() -> bool:
    """Return whether the .nif viewer culls backfaces (default False)."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_NIF_SECTION, "cull_backfaces", fallback=False)
    except Exception:
        return False


def save_nif_cull_backfaces(value: bool) -> None:
    """Persist the .nif viewer backface-culling setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _NIF_SECTION not in parser:
        parser[_NIF_SECTION] = {}
    parser[_NIF_SECTION]["cull_backfaces"] = "true" if value else "false"
    _write_ini(parser, path)


def load_nif_invert_mouse() -> bool:
    """Return whether the .nif viewer inverts orbit/pan (default True)."""
    path = get_ui_config_path()
    if not path.is_file():
        return True
    try:
        parser = _read_ini(path)
        return parser.getboolean(_NIF_SECTION, "invert_mouse", fallback=True)
    except Exception:
        return True


def save_nif_invert_mouse(value: bool) -> None:
    """Persist the .nif viewer mouse-inversion setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _NIF_SECTION not in parser:
        parser[_NIF_SECTION] = {}
    parser[_NIF_SECTION]["invert_mouse"] = "true" if value else "false"
    _write_ini(parser, path)


def load_nif_free_camera() -> bool:
    """Return whether the .nif viewer uses unrestricted rotation."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_NIF_SECTION, "free_camera", fallback=False)
    except Exception:
        return False


def save_nif_free_camera(value: bool) -> None:
    """Persist the .nif viewer camera mode to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _NIF_SECTION not in parser:
        parser[_NIF_SECTION] = {}
    parser[_NIF_SECTION]["free_camera"] = "true" if value else "false"
    _write_ini(parser, path)


def save_nif_background(key: str) -> None:
    """Persist the .nif viewer background preset to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _NIF_SECTION not in parser:
        parser[_NIF_SECTION] = {}
    parser[_NIF_SECTION]["background"] = str(key)
    _write_ini(parser, path)


def load_normalize_folder_case() -> bool:
    """Return the global normalize_folder_case setting (default True)."""
    path = get_ui_config_path()
    if not path.is_file():
        return True
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FILEMAP_SECTION, "normalize_folder_case", fallback=True)
    except Exception:
        return True


def save_normalize_folder_case(value: bool) -> None:
    """Persist the normalize_folder_case setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["normalize_folder_case"] = "true" if value else "false"
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# App update channel setting
# ---------------------------------------------------------------------------
_UPDATES_SECTION = "updates"


def load_allow_prerelease() -> bool:
    """Return the allow_prerelease setting (default False)."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_UPDATES_SECTION, "allow_prerelease", fallback=False)
    except Exception:
        return False


def save_allow_prerelease(value: bool) -> None:
    """Persist the allow_prerelease setting to amethyst.ini under [updates]."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _UPDATES_SECTION not in parser:
        parser[_UPDATES_SECTION] = {}
    parser[_UPDATES_SECTION]["allow_prerelease"] = "true" if value else "false"
    _write_ini(parser, path)


def load_update_notifications() -> bool:
    """Whether to show the app-update banner on startup (default True)."""
    path = get_ui_config_path()
    if not path.is_file():
        return True
    try:
        parser = _read_ini(path)
        return parser.getboolean(_UPDATES_SECTION, "update_notifications",
                                 fallback=True)
    except Exception:
        return True


def save_update_notifications(value: bool) -> None:
    """Persist the update_notifications setting under [updates]."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _UPDATES_SECTION not in parser:
        parser[_UPDATES_SECTION] = {}
    parser[_UPDATES_SECTION]["update_notifications"] = ("true" if value
                                                        else "false")
    _write_ini(parser, path)


_NOTIFICATIONS_SECTION = "notifications"


def load_suppress_notification_popups() -> bool:
    """True = toasts stay hidden and only reach the notification menu."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_NOTIFICATIONS_SECTION, "suppress_popups",
                                 fallback=False)
    except Exception:
        return False


def save_suppress_notification_popups(value: bool) -> None:
    """Persist suppress_popups under [notifications]."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _NOTIFICATIONS_SECTION not in parser:
        parser[_NOTIFICATIONS_SECTION] = {}
    parser[_NOTIFICATIONS_SECTION]["suppress_popups"] = ("true" if value
                                                         else "false")
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Favourite wizard tools (global, shown at the top of the Wizard header menu)
# ---------------------------------------------------------------------------
# Stored as one key per favourited tool id under [wizard_favourites] (value is
# ignored, presence = favourited). Global across games - a tool id is unique
# per tool, and the Wizard menu only lists tools applicable to the active game
# anyway, so unrelated ids simply never match.
_WIZARD_FAV_SECTION = "wizard_favourites"


def load_favourite_wizards() -> set[str]:
    """Return the set of favourited wizard-tool ids (empty if none/unset)."""
    path = get_ui_config_path()
    if not path.is_file():
        return set()
    try:
        parser = _read_ini(path)
        if _WIZARD_FAV_SECTION not in parser:
            return set()
        return {k for k, v in parser[_WIZARD_FAV_SECTION].items()
                if str(v).strip().lower() in ("1", "true", "yes", "on", "")}
    except Exception:
        return set()


def save_favourite_wizards(tool_ids) -> None:
    """Persist the set of favourited wizard-tool ids under [wizard_favourites],
    replacing any previous contents."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    # Rewrite the section from scratch so unchecked tools are dropped.
    parser[_WIZARD_FAV_SECTION] = {tid: "true" for tid in sorted(set(tool_ids))}
    _write_ini(parser, path)


def load_clear_archive_after_install() -> bool:
    """Return the clear_archive_after_install setting (default True)."""
    path = get_ui_config_path()
    if not path.is_file():
        return True
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FILEMAP_SECTION, "clear_archive_after_install", fallback=True)
    except Exception:
        return True


def save_clear_archive_after_install(value: bool) -> None:
    """Persist the clear_archive_after_install setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["clear_archive_after_install"] = "true" if value else "false"
    _write_ini(parser, path)


def load_install_mods_disabled() -> bool:
    """Return the install_mods_disabled setting (default False). When True,
    newly installed mods land in the modlist disabled instead of enabled.
    Applies to every install path except collection installs."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FILEMAP_SECTION, "install_mods_disabled", fallback=False)
    except Exception:
        return False


def save_install_mods_disabled(value: bool) -> None:
    """Persist the install_mods_disabled setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["install_mods_disabled"] = "true" if value else "false"
    _write_ini(parser, path)


def load_keep_fomod_archives() -> bool:
    """Return the keep_fomod_archives setting (default False).

    When True, archives of mods that use a FOMOD installer are always kept
    regardless of the clear_archive_after_install setting.
    """
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FILEMAP_SECTION, "keep_fomod_archives", fallback=False)
    except Exception:
        return False


def save_keep_fomod_archives(value: bool) -> None:
    """Persist the keep_fomod_archives setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["keep_fomod_archives"] = "true" if value else "false"
    _write_ini(parser, path)


def load_show_summary_tooltips() -> bool:
    """Return the show_summary_tooltips setting (default True)."""
    path = get_ui_config_path()
    if not path.is_file():
        return True
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FILEMAP_SECTION, "show_summary_tooltips", fallback=True)
    except Exception:
        return True


def save_show_summary_tooltips(value: bool) -> None:
    """Persist the show_summary_tooltips setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["show_summary_tooltips"] = "true" if value else "false"
    _write_ini(parser, path)


def load_hide_bsa_conflicts() -> bool:
    """Return the hide_bsa_conflicts setting (default False).

    When True, the modlist panel hides BSA/BA2 archive conflict flags and the
    BSA conflict parsing is skipped entirely (for better performance).
    """
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FILEMAP_SECTION, "hide_bsa_conflicts", fallback=False)
    except Exception:
        return False


def save_hide_bsa_conflicts(value: bool) -> None:
    """Persist the hide_bsa_conflicts setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["hide_bsa_conflicts"] = "true" if value else "false"
    _write_ini(parser, path)


def load_hide_endorsed_flag() -> bool:
    """Return the hide_endorsed_flag setting (default False)."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(
            _FILEMAP_SECTION, "hide_endorsed_flag", fallback=False)
    except Exception:
        return False


def save_hide_endorsed_flag(value: bool) -> None:
    """Persist the hide_endorsed_flag setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["hide_endorsed_flag"] = \
        "true" if value else "false"
    _write_ini(parser, path)


def load_hide_kofi_button() -> bool:
    """Return the hide_kofi_button setting (default False)."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FILEMAP_SECTION, "hide_kofi_button", fallback=False)
    except Exception:
        return False


def save_hide_kofi_button(value: bool) -> None:
    """Persist the hide_kofi_button setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["hide_kofi_button"] = "true" if value else "false"
    _write_ini(parser, path)


def load_hide_endorse_button() -> bool:
    """Return the hide_endorse_button setting (default False)."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FILEMAP_SECTION, "hide_endorse_button", fallback=False)
    except Exception:
        return False


def save_hide_endorse_button(value: bool) -> None:
    """Persist the hide_endorse_button setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["hide_endorse_button"] = "true" if value else "false"
    _write_ini(parser, path)


_HEADER_POSITIONS = ("top", "bottom", "left", "right")


def load_header_position() -> str:
    """Return where the toolbar sits: "top" (default), "bottom", "left", "right"."""
    path = get_ui_config_path()
    if not path.is_file():
        return "top"
    try:
        parser = _read_ini(path)
        value = parser.get(
            _FILEMAP_SECTION, "header_position", fallback="top").strip().lower()
        return value if value in _HEADER_POSITIONS else "top"
    except Exception:
        return "top"


def save_header_position(value: str) -> None:
    """Persist the header_position setting to amethyst.ini."""
    value = (value or "top").strip().lower()
    if value not in _HEADER_POSITIONS:
        value = "top"
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["header_position"] = value
    _write_ini(parser, path)


# Top-bar buttons the user may hide. The game/profile selectors, Deploy,
# Restore, notifications and Settings are deliberately absent - hiding those
# would leave the bar unable to do its job.
_HIDEABLE_HEADER_BUTTONS = (
    "install", "proton", "wizard", "nexus", "thunderstore", "hexium", "wabbajack")


def load_hidden_header_buttons() -> set[str]:
    """Return the set of top-bar buttons the user has hidden."""
    path = get_ui_config_path()
    if not path.is_file():
        return set()
    try:
        parser = _read_ini(path)
        raw = parser.get(
            _FILEMAP_SECTION, "hidden_header_buttons", fallback="")
    except Exception:
        return set()
    names = {p.strip().lower() for p in raw.split(",")}
    return {n for n in names if n in _HIDEABLE_HEADER_BUTTONS}


def save_hidden_header_buttons(value) -> None:
    """Persist the set of hidden top-bar buttons to amethyst.ini."""
    names = sorted({str(v).strip().lower() for v in (value or ())}
                   & set(_HIDEABLE_HEADER_BUTTONS))
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["hidden_header_buttons"] = ",".join(names)
    _write_ini(parser, path)


def load_header_force_compact() -> bool:
    """Return the header_force_compact setting (default False)."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(
            _FILEMAP_SECTION, "header_force_compact", fallback=False)
    except Exception:
        return False


def save_header_force_compact(value: bool) -> None:
    """Persist the header_force_compact setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["header_force_compact"] = (
        "true" if value else "false")
    _write_ini(parser, path)


NEXUS_INSTALL_NAME_MODES = ("file_name", "mod_name", "mod_and_file_name", "original_file_name")


def load_nexus_install_name() -> str:
    try:
        value = _read_ini(get_ui_config_path()).get(
            _FILEMAP_SECTION, "nexus_install_name", fallback="file_name")
    except (configparser.Error, OSError):
        value = "file_name"
    return value if value in NEXUS_INSTALL_NAME_MODES else "file_name"


def save_nexus_install_name(value: str) -> None:
    if value not in NEXUS_INSTALL_NAME_MODES:
        raise ValueError(f"Unsupported Nexus install name: {value}")
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["nexus_install_name"] = value
    _write_ini(parser, path)


def load_rename_mod_after_install() -> bool:
    """Return the rename_mod_after_install setting (default False).

    When True, a rename prompt is shown after each (non-collection) mod install.
    """
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FILEMAP_SECTION, "rename_mod_after_install", fallback=False)
    except Exception:
        return False


def save_rename_mod_after_install(value: bool) -> None:
    """Persist the rename_mod_after_install setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["rename_mod_after_install"] = "true" if value else "false"
    _write_ini(parser, path)


def load_restore_on_close() -> bool:
    """Return the restore_on_close setting (default False).

    When True, every configured game with active deployment is restored to
    vanilla when the application window is closed.
    """
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_FILEMAP_SECTION, "restore_on_close", fallback=False)
    except Exception:
        return False


def save_restore_on_close(value: bool) -> None:
    """Persist the restore_on_close setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _FILEMAP_SECTION not in parser:
        parser[_FILEMAP_SECTION] = {}
    parser[_FILEMAP_SECTION]["restore_on_close"] = "true" if value else "false"
    _write_ini(parser, path)


# Older tokens could be saved by advancing onboarding with a prechecked box.
_REPORTING_OPT_IN = _re.compile(r"on:([0-9a-f]{32})")


def _reporting_preference() -> str:
    path = get_ui_config_path()
    try:
        return path.with_name("diagnostic-reporting").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return ""
    try:
        return _read_ini(path).get("diagnostics", "crash_reporting", fallback="")
    except (OSError, ValueError, configparser.Error):
        return ""


def load_crash_reporting_enabled() -> bool:
    return bool(load_crash_reporting_consent())


def load_crash_reporting_consent() -> str:
    match = _REPORTING_OPT_IN.fullmatch(_reporting_preference())
    return match[1] if match else ""


def load_reporting_notice_seen() -> bool:
    value = _reporting_preference()
    return value == "off" or bool(_REPORTING_OPT_IN.fullmatch(value))


def save_crash_reporting(enabled: bool) -> None:
    from uuid import uuid4

    value = f"on:{load_crash_reporting_consent() or uuid4().hex}" if enabled else "off"
    write_atomic_text(get_ui_config_path().with_name("diagnostic-reporting"), value + "\n")


def load_failure_reporting_consent() -> str:
    return load_crash_reporting_consent()


def save_nexus_show_adult(value: bool) -> None:
    """Persist the show_adult setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _NEXUS_SECTION not in parser:
        parser[_NEXUS_SECTION] = {}
    parser[_NEXUS_SECTION]["show_adult"] = "true" if value else "false"
    _write_ini(parser, path)


_WABBAJACK_SECTION = "wabbajack"
_WABBAJACK_FILTERS = {
    "featured_only", "installed_only", "show_adult", "hide_unavailable",
}


def load_wabbajack_filter(key: str) -> bool:
    if key not in _WABBAJACK_FILTERS:
        return False
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_WABBAJACK_SECTION, key, fallback=False)
    except Exception:
        return False


def save_wabbajack_filter(key: str, value: bool) -> None:
    if key not in _WABBAJACK_FILTERS:
        return
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _WABBAJACK_SECTION not in parser:
        parser[_WABBAJACK_SECTION] = {}
    parser[_WABBAJACK_SECTION][key] = "true" if value else "false"
    _write_ini(parser, path)


def load_wabbajack_display_override() -> bool:
    """True = new Wabbajack installs start with the display resolution
    override on, set to the primary screen's resolution."""
    try:
        return _read_ini(get_ui_config_path()).getboolean(
            _WABBAJACK_SECTION, "display_override", fallback=False)
    except Exception:
        return False


def save_wabbajack_display_override(value: bool) -> None:
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _WABBAJACK_SECTION not in parser:
        parser[_WABBAJACK_SECTION] = {}
    parser[_WABBAJACK_SECTION]["display_override"] = "true" if value else "false"
    _write_ini(parser, path)


_THUNDERSTORE_SECTION = "thunderstore"


def load_thunderstore_flag(key: str) -> bool:
    """Return a persisted Thunderstore browser toggle (default False).

    *key* is "show_nsfw" or "show_deprecated". Kept in its own [thunderstore]
    section rather than reusing the Nexus show_adult key - different site,
    different user intent.
    """
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_THUNDERSTORE_SECTION, key, fallback=False)
    except Exception:
        return False


def save_thunderstore_flag(key: str, value: bool) -> None:
    """Persist a Thunderstore browser toggle to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _THUNDERSTORE_SECTION not in parser:
        parser[_THUNDERSTORE_SECTION] = {}
    parser[_THUNDERSTORE_SECTION][key] = "true" if value else "false"
    _write_ini(parser, path)


def load_nexus_page_size(default: int = 30) -> int:
    """Return the persisted Nexus browser 'shown per page' setting."""
    path = get_ui_config_path()
    if not path.is_file():
        return default
    try:
        parser = _read_ini(path)
        val = parser.getint(_NEXUS_SECTION, "page_size", fallback=default)
        return val if val in (20, 30, 40, 50) else default
    except Exception:
        return default


def save_nexus_page_size(value: int) -> None:
    """Persist the Nexus browser 'shown per page' setting to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _NEXUS_SECTION not in parser:
        parser[_NEXUS_SECTION] = {}
    parser[_NEXUS_SECTION]["page_size"] = str(int(value))
    _write_ini(parser, path)


def load_nexus_tag_excludes(domain: str) -> list[str]:
    import json

    domain = domain.strip().lower()
    path = get_ui_config_path()
    if not domain or not path.is_file():
        return []
    try:
        parser = _read_ini(path)
        tags = json.loads(parser.get(
            _NEXUS_SECTION, f"tag_excludes.{domain}", fallback="[]"))
        if not isinstance(tags, list):
            return []
        return list(dict.fromkeys(
            tag.strip() for tag in tags if isinstance(tag, str) and tag.strip()))
    except Exception:
        return []


def save_nexus_tag_excludes(domain: str, tags: list[str]) -> None:
    import json

    domain = domain.strip().lower()
    if not domain:
        return
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _NEXUS_SECTION not in parser:
        parser[_NEXUS_SECTION] = {}
    parser[_NEXUS_SECTION][f"tag_excludes.{domain}"] = json.dumps(tags).replace("%", "%%")
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Custom launcher paths
# ---------------------------------------------------------------------------
_PATHS_SECTION = "paths"
_CUSTOM_PROTON_SECTION = "custom_proton"


def load_custom_proton_path() -> str:
    """Return the user-configured Proton build directory, or '' if unset."""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "custom_proton_path", fallback="").strip()
    except Exception:
        return ""


def save_custom_proton_path(value: str) -> None:
    """Persist an additional Proton build directory. Pass '' to clear."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["custom_proton_path"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_custom_proton_warning_ack() -> bool:
    """Whether the unsupported custom-Proton warning was accepted."""
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        return _read_ini(path).getboolean(
            _CUSTOM_PROTON_SECTION, "warning_ack", fallback=False)
    except Exception:
        return False


def save_custom_proton_warning_ack(value: bool) -> None:
    """Persist the custom-Proton warning acknowledgement."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _CUSTOM_PROTON_SECTION not in parser:
        parser[_CUSTOM_PROTON_SECTION] = {}
    parser[_CUSTOM_PROTON_SECTION]["warning_ack"] = "1" if value else "0"
    _write_ini(parser, path)


def load_heroic_config_path() -> str:
    """Return the user-configured Heroic config directory path, or '' if unset."""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "heroic_config_path", fallback="").strip()
    except Exception:
        return ""


def save_heroic_config_path(value: str) -> None:
    """Persist the Heroic config directory path to amethyst.ini. Pass '' to clear."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["heroic_config_path"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_lutris_data_path() -> str:
    """Return the user-configured Lutris data directory path, or '' if unset."""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "lutris_data_path", fallback="").strip()
    except Exception:
        return ""


def save_lutris_data_path(value: str) -> None:
    """Persist the Lutris data directory path to amethyst.ini. Pass '' to clear."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["lutris_data_path"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_lutris_appimage_path() -> str:
    """Return the user-configured Lutris AppImage path, or '' if unset."""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "lutris_appimage_path", fallback="").strip()
    except Exception:
        return ""


def save_lutris_appimage_path(value: str) -> None:
    """Persist the Lutris AppImage path to amethyst.ini. Pass '' to clear."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["lutris_appimage_path"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_faugus_data_path() -> str:
    """Return the user-configured Faugus data directory path, or '' if unset."""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "faugus_data_path", fallback="").strip()
    except Exception:
        return ""


def save_faugus_data_path(value: str) -> None:
    """Persist the Faugus data directory path to amethyst.ini. Pass '' to clear."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["faugus_data_path"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_faugus_appimage_path() -> str:
    """Return the user-configured Faugus AppImage path, or '' if unset."""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "faugus_appimage_path", fallback="").strip()
    except Exception:
        return ""


def save_faugus_appimage_path(value: str) -> None:
    """Persist the Faugus AppImage path to amethyst.ini. Pass '' to clear."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["faugus_appimage_path"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_bottles_data_path() -> str:
    """Return the user-configured Bottles data directory path, or '' if unset."""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "bottles_data_path", fallback="").strip()
    except Exception:
        return ""


def save_bottles_data_path(value: str) -> None:
    """Persist the Bottles data directory path to amethyst.ini. Pass '' to clear."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["bottles_data_path"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_bottles_appimage_path() -> str:
    """Return the user-configured Bottles AppImage path, or '' if unset."""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "bottles_appimage_path", fallback="").strip()
    except Exception:
        return ""


def save_bottles_appimage_path(value: str) -> None:
    """Persist the Bottles AppImage path to amethyst.ini. Pass '' to clear."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["bottles_appimage_path"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_steam_libraries_vdf_path() -> str:
    """Return the user-configured path to Steam's libraryfolders.vdf, or '' if unset."""
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "steam_libraries_vdf", fallback="").strip()
    except Exception:
        return ""


def save_steam_libraries_vdf_path(value: str) -> None:
    """Persist the Steam libraryfolders.vdf path to amethyst.ini. Pass '' to clear."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["steam_libraries_vdf"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_default_staging_path() -> str:
    """Return the user-configured default mod staging folder, or '' if unset.

    When set, adding a new game uses ``<this>/<game_name>`` as its mod staging
    folder instead of the built-in default (~/.config/AmethystModManager/Profiles).
    """
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "default_staging_path", fallback="").strip()
    except Exception:
        return ""


def save_default_staging_path(value: str) -> None:
    """Persist the default mod staging folder to amethyst.ini. Pass '' to clear."""
    value = value.strip()
    if value:
        from Utils.environment.sandbox import (
            document_portal_path_hint, flatpak_blocked_path_hint,
        )
        problem = document_portal_path_hint(value)
        if problem:
            raise ValueError(problem)
        command = flatpak_blocked_path_hint(value)
        if command:
            raise ValueError(
                "Flatpak needs direct access to this staging folder. "
                f"Run this command, restart Amethyst, then select it again: {command}")
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["default_staging_path"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_download_cache_path() -> str:
    """Return the user-configured download cache root, or '' if unset.

    When set, archives downloaded for any game are stored under
    ``<this>/<game name>/`` instead of the built-in default
    (~/.config/AmethystModManager/download_cache).
    """
    path = get_ui_config_path()
    if not path.is_file():
        return ""
    try:
        parser = _read_ini(path)
        return parser.get(_PATHS_SECTION, "download_cache_path", fallback="").strip()
    except Exception:
        return ""


def save_download_cache_path(value: str) -> None:
    """Persist the download cache root to amethyst.ini. Pass '' to clear."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _PATHS_SECTION not in parser:
        parser[_PATHS_SECTION] = {}
    parser[_PATHS_SECTION]["download_cache_path"] = value.strip().replace("%", "%%")
    _write_ini(parser, path)


def load_onboarding_complete() -> bool:
    """Return True once first-run onboarding has been finished/dismissed.

    False when the file / section / key is missing (covers 'missing or 0'), so
    a fresh amethyst.ini shows the onboarding on launch exactly once.
    """
    path = get_ui_config_path()
    if not path.is_file():
        return False
    try:
        parser = _read_ini(path)
        return parser.getboolean(_ONBOARDING_SECTION, "complete", fallback=False)
    except Exception:
        return False


def save_onboarding_complete(value: bool) -> None:
    """Persist the onboarding completion flag to amethyst.ini."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _ONBOARDING_SECTION not in parser:
        parser[_ONBOARDING_SECTION] = {}
    parser[_ONBOARDING_SECTION]["complete"] = "1" if value else "0"
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# "Don't show this again" reset
#
# Every notice a user can silence permanently writes its flag to amethyst.ini.
# Listing them in one place lets Settings > General re-arm the lot in a single
# click. Entries are (section, option); option None means "the whole section" -
# those sections hold nothing but per-game/per-launcher dismissals, so dropping
# them is exactly the reset. A named option clears one key out of a section
# that also holds unrelated settings.
#
# Excluded on purpose: the update-notification mute, which the update banner
# also writes but which already has its own visible checkbox in this same
# General tab - resetting it from here would silently undo a deliberate choice.
# ---------------------------------------------------------------------------
_DISMISSIBLE_NOTICES: tuple[tuple[str, "str | None"], ...] = (
    (_LAUNCH_HANDOFF_SECTION, None),    # post-deploy launcher handoff notice
    (_STEAM_LAUNCH_SECTION, None),      # its legacy Steam-only predecessor
    (_FS_WARNINGS_SECTION, None),       # Windows-filesystem warning, per game
    (_FO3_DOWNGRADE_SECTION, None),     # Fallout 3 Anniversary downgrade prompt
    (_FLATPAK_SECTION, "suppress_i386_warning"),
    (_CUSTOM_PROTON_SECTION, "warning_ack"),
)

# Values that mean "not dismissed" even though the key exists: boolean notices
# write "false" when unticked, and an empty ack string never suppressed a thing.
_UNSET_NOTICE_VALUES = {"", "false", "0", "no", "off"}


def _notice_is_set(value: str) -> bool:
    return value.strip().lower() not in _UNSET_NOTICE_VALUES


def _count_notice_flags(parser: "configparser.ConfigParser") -> int:
    """How many dismissal flags in *parser* are actually suppressing a prompt."""
    total = 0
    for section, option in _DISMISSIBLE_NOTICES:
        if not parser.has_section(section):
            continue
        try:
            if option is None:
                total += sum(1 for _k, v in parser.items(section)
                             if _notice_is_set(v))
            elif parser.has_option(section, option):
                total += 1 if _notice_is_set(
                    parser.get(section, option, fallback="")) else 0
        except Exception:
            continue
    return total


def count_dismissed_notices() -> int:
    """Number of prompts currently hidden by a "Don't show this again" tick."""
    path = get_ui_config_path()
    if not path.is_file():
        return 0
    try:
        return _count_notice_flags(_read_ini(path))
    except Exception:
        return 0


def reset_dismissed_notices() -> int:
    """Clear every dismissal flag; returns how many prompts were hidden."""
    path = get_ui_config_path()
    if not path.is_file():
        return 0
    try:
        parser = _read_for_write(path)
    except Exception:
        return 0
    cleared = _count_notice_flags(parser)
    changed = False
    for section, option in _DISMISSIBLE_NOTICES:
        if not parser.has_section(section):
            continue
        if option is None:
            changed = parser.remove_section(section) or changed
        else:
            changed = parser.remove_option(section, option) or changed
    if changed:
        _write_ini(parser, path)
    return cleared


# ---------------------------------------------------------------------------
# Custom install-name regex patterns
#
# User-defined search/replace rules applied to a downloaded archive's filename
# stem *before* the built-in Nexus/mod.io parsers, so users can adapt to a new
# download-name format (Nexus changes these often) without a code change. Each
# rule is a {"search": <regex>, "replace": <repl>, "enabled": bool} dict;
# ``re.sub(search, replace, stem)`` is applied in order. Stored as a JSON list
# under one option so the ordered pairs round-trip cleanly through configparser.
# ---------------------------------------------------------------------------
_NAME_PATTERNS_SECTION = "install_name_patterns"
_NAME_PATTERNS_OPTION = "patterns"
# One-shot marker: the built-in default rules are seeded into `patterns` exactly
# once (the first time the rules are read). Without this, a user who deletes all
# the default rows would get them re-added on the next launch.
_NAME_PATTERNS_SEEDED_OPTION = "seeded"
# Comma-separated ids of the default rules already introduced to this config.
# A default id not in this list is injected once (at its canonical position) so a
# NEW built-in rule shipped in an update reaches users who were seeded earlier -
# without re-adding a default the user deliberately deleted (its id is recorded
# here from the first seed, so it won't come back).
_NAME_PATTERNS_INTRODUCED_OPTION = "introduced"


def _read_install_name_patterns_raw(parser) -> list[dict] | None:
    """Parse the stored JSON list, or None if the option is absent/blank/bad."""
    import json
    raw = parser.get(_NAME_PATTERNS_SECTION, _NAME_PATTERNS_OPTION, fallback="").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    rules: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        search = str(item.get("search", ""))
        if not search:
            continue
        rule = {
            "search": search,
            "replace": str(item.get("replace", "")),
            "enabled": bool(item.get("enabled", True)),
        }
        # id/label are carried for built-in default rows so the editor can offer
        # a reset; user-added rows simply omit them.
        if item.get("id"):
            rule["id"] = str(item["id"])
        if item.get("label"):
            rule["label"] = str(item["label"])
        rules.append(rule)
    return rules


def load_install_name_patterns(*, persist: bool = True) -> list[dict]:
    """Return the install-name rules (built-in defaults + user rules), in order.

    Each item is ``{"search", "replace", "enabled"[, "id", "label"]}``. On the
    very first read the built-in defaults (``mod_name_utils.default_install_name_rules``)
    are seeded into the config, so callers and the editor always see the same
    list. Returns ``[]`` only when the config is unreadable.
    """
    path = get_ui_config_path()
    if not path.is_file():
        # Config not created yet - return defaults without writing (the ini is
        # written on first save/seed once load_ui_scale has created the file).
        try:
            from Utils.mods.names import default_install_name_rules
            return default_install_name_rules()
        except Exception:
            return []
    try:
        from Utils.mods.names import default_install_name_rules
        defaults = default_install_name_rules()
    except Exception:
        defaults = []
    try:
        parser = _read_ini(path)
        rules = _read_install_name_patterns_raw(parser)
        already_seeded = parser.getboolean(
            _NAME_PATTERNS_SECTION, _NAME_PATTERNS_SEEDED_OPTION, fallback=False)
        if rules is None and not already_seeded:
            # First run: seed the built-in defaults and persist them so they show
            # (editable) in the editor and run at install time.
            if persist:
                save_install_name_patterns(defaults)
            return defaults
        rules = rules or []
        # Migration: inject any default rule NOT yet introduced to this config
        # (a new built-in shipped in an update), at its canonical position, once.
        intro_raw = parser.get(
            _NAME_PATTERNS_SECTION, _NAME_PATTERNS_INTRODUCED_OPTION, fallback="")
        introduced = {x.strip() for x in intro_raw.split(",") if x.strip()}
        # Legacy configs seeded before the `introduced` marker existed: treat the
        # ids currently present as already-introduced so we don't re-add a rule
        # the user deleted from that original set.
        if not introduced:
            introduced = {str(r.get("id")) for r in rules if r.get("id")}
        new_defaults = [d for d in defaults
                        if d.get("id") and d["id"] not in introduced]
        if new_defaults:
            merged = _merge_new_defaults(rules, defaults, new_defaults)
            if persist:
                save_install_name_patterns(merged)
            return merged
        return rules
    except Exception:
        return []


def _merge_new_defaults(rules: list[dict], defaults: list[dict],
                        new_defaults: list[dict]) -> list[dict]:
    """Insert *new_defaults* into *rules* at their canonical position (relative
    to the other defaults in *defaults*), leaving existing rules and their order
    otherwise untouched."""
    default_order = [d.get("id") for d in defaults]
    merged = list(rules)
    for nd in new_defaults:
        nid = nd.get("id")
        try:
            di = default_order.index(nid)
        except ValueError:
            merged.append(dict(nd))
            continue
        # Find the insert point: after the last already-present default that
        # precedes this one in the canonical order.
        insert_at = len(merged)
        prior_ids = {default_order[j] for j in range(di)}
        last_prior = -1
        for idx, r in enumerate(merged):
            if r.get("id") in prior_ids:
                last_prior = idx
        if last_prior >= 0:
            insert_at = last_prior + 1
        else:
            # No preceding default present → put it before the first custom row
            # (i.e. before the first row without a known default id).
            default_ids = set(default_order)
            for idx, r in enumerate(merged):
                if r.get("id") not in default_ids:
                    insert_at = idx
                    break
        merged.insert(insert_at, dict(nd))
    return merged


def save_install_name_patterns(rules: list[dict]) -> None:
    """Persist the install-name rules to amethyst.ini as a JSON list.

    Rules with an empty ``search`` are dropped. Order is preserved (rules are
    applied top-to-bottom at install time). Carries the optional ``id``/``label``
    on built-in default rows so the editor can offer a reset. Always sets the
    ``seeded`` marker so defaults are seeded at most once (see load_*)."""
    import json
    cleaned = []
    for r in rules:
        if not str(r.get("search", "")).strip():
            continue
        item = {
            "search": str(r.get("search", "")),
            "replace": str(r.get("replace", "")),
            "enabled": bool(r.get("enabled", True)),
        }
        if r.get("id"):
            item["id"] = str(r["id"])
        if r.get("label"):
            item["label"] = str(r["label"])
        cleaned.append(item)
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _NAME_PATTERNS_SECTION not in parser:
        parser[_NAME_PATTERNS_SECTION] = {}
    parser[_NAME_PATTERNS_SECTION][_NAME_PATTERNS_OPTION] = json.dumps(cleaned).replace("%", "%%")
    parser[_NAME_PATTERNS_SECTION][_NAME_PATTERNS_SEEDED_OPTION] = "true"
    # Record every shipped default id as "introduced" (union with what's already
    # there), so a default remains introduced even after the user deletes it -
    # it won't be re-added by the load-time migration.
    try:
        from Utils.mods.names import default_install_name_rules
        default_ids = {str(d["id"]) for d in default_install_name_rules() if d.get("id")}
    except Exception:
        default_ids = set()
    prior_intro = {
        x.strip()
        for x in parser.get(_NAME_PATTERNS_SECTION,
                            _NAME_PATTERNS_INTRODUCED_OPTION, fallback="").split(",")
        if x.strip()
    }
    parser[_NAME_PATTERNS_SECTION][_NAME_PATTERNS_INTRODUCED_OPTION] = \
        ",".join(sorted(prior_intro | default_ids))
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# App environment variables (Settings ▸ Advanced) - applied to our OWN process
# at startup by Utils.environment.variables.apply_saved_env, so a change needs
# a restart.
#
# Stored as a JSON list under one option rather than one option per variable:
# configparser lower-cases option names, which would mangle PATH-style names,
# and JSON keeps order + the enabled flag. `%` is escaped to `%%` on write so
# BasicInterpolation round-trips a literal percent (a Wine-style value like
# %USERPROFILE% otherwise raises on save).
# ---------------------------------------------------------------------------
_APP_ENV_SECTION = "app_env"
_APP_ENV_OPTION = "vars"


def load_app_env_vars() -> list[dict]:
    """Return the saved app environment variables in order.

    Each item is ``{"name": str, "value": str, "enabled": bool}``. Returns []
    when nothing is configured or the config is unreadable.
    """
    import json
    path = get_ui_config_path()
    if not path.is_file():
        return []
    try:
        parser = _read_ini(path)
        raw = parser.get(_APP_ENV_SECTION, _APP_ENV_OPTION, fallback="").strip()
    except Exception:
        return []
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        if not name:
            continue
        out.append({
            "name": name,
            "value": str(item.get("value", "")),
            "enabled": bool(item.get("enabled", True)),
        })
    return out


def save_app_env_vars(entries: list[dict]) -> None:
    """Persist the app environment variables. Unnamed entries are dropped; a
    repeated name keeps its last occurrence (the environment can only hold one
    value per name, and that's what apply_saved_env would end up with)."""
    import json
    cleaned: list[dict] = []
    seen: dict[str, int] = {}
    for e in entries or []:
        name = str(e.get("name", "")).strip()
        if not name:
            continue
        item = {
            "name": name,
            "value": str(e.get("value", "")),
            "enabled": bool(e.get("enabled", True)),
        }
        if name in seen:
            cleaned[seen[name]] = item
        else:
            seen[name] = len(cleaned)
            cleaned.append(item)
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _read_for_write(path)
    if _APP_ENV_SECTION not in parser:
        parser[_APP_ENV_SECTION] = {}
    parser[_APP_ENV_SECTION][_APP_ENV_OPTION] = json.dumps(cleaned).replace("%", "%%")
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Theme colours
# ---------------------------------------------------------------------------
_THEME_SECTION = "theme"

THEME_DEFAULTS: dict[str, str] = {
    "conflict_higher":    "#108d00",
    "conflict_lower":     "#9a0e0e",
    "plugin_mod":         "#A45500",
    "plugin_separator":   "#A45500",
    "conflict_separator": "#5A5A5A",
    "separator_bg":       "#3E3E3E",
}

# Keys whose default should swap per appearance mode. Each non-dark theme
# contributes its own overrides via a THEME_DEFAULTS_OVERRIDE dict in its
# theme file (src/themes/<mode>.py); ui_config loads them lazily so the
# Utils package doesn't import the gui package at import time.
#
# User overrides in [theme] of amethyst.ini always win - except when a
# saved value exactly matches the dark default for a key that the current
# theme overrides; that's treated as legacy/uncustomised so existing ini
# files don't strand users with dark separators on a light or cyberpunk UI.
_theme_defaults_override_cache: dict[str, dict[str, str]] = {}


# Resolver that maps a theme *mode* name → {key: hex} overrides. Injected by
# the GUI (set_theme_override_resolver) so this module needn't import the GUI's
# theme package. Headless / non-GUI builds leave it unset → no overrides.
_theme_override_resolver: "callable | None" = None


def set_theme_override_resolver(fn: "callable | None") -> None:
    """Register a callable(mode: str) -> dict[str, str] of theme overrides.

    Clears the per-mode cache so a freshly-registered resolver takes effect.
    """
    global _theme_override_resolver
    _theme_override_resolver = fn
    _theme_defaults_override_cache.clear()


def _theme_defaults_override_for(mode: str) -> dict[str, str]:
    """Return {key: hex} overrides declared by the active theme.

    Delegates to the GUI-registered resolver (set_theme_override_resolver);
    yields {} when no resolver is attached or it fails. Results are cached per
    mode to keep the ini read path cheap.
    """
    if mode in _theme_defaults_override_cache:
        return _theme_defaults_override_cache[mode]
    result: dict[str, str] = {}
    if _theme_override_resolver is not None:
        try:
            raw = _theme_override_resolver(mode)
            if isinstance(raw, dict):
                result = {k: v for k, v in raw.items() if k in THEME_DEFAULTS and _valid_hex(v)}
        except Exception:
            pass
    _theme_defaults_override_cache[mode] = result
    return result

_HEX_RE = _re.compile(r"^#[0-9A-Fa-f]{6}$")

_theme_colors: dict[str, str] = dict(THEME_DEFAULTS)


def _valid_hex(s: str) -> bool:
    return isinstance(s, str) and bool(_HEX_RE.match(s.strip()))


def load_theme_colors() -> dict[str, str]:
    """Load [theme] from INI, falling back to defaults for missing/invalid values.

    Theme-aware: the active theme (from get_appearance_mode()) can declare
    THEME_DEFAULTS_OVERRIDE in its theme file to replace defaults for
    user-customisable keys. User overrides in [theme] always win - except
    when a saved value exactly matches the original dark default for a key
    the current theme overrides; that's treated as legacy/uncustomised, so
    existing ini files don't strand users with dark separators on a non-dark
    theme.
    """
    global _theme_colors
    mode = get_appearance_mode()
    overrides = _theme_defaults_override_for(mode)
    result = dict(THEME_DEFAULTS)
    result.update(overrides)
    path = get_ui_config_path()
    if path.is_file():
        try:
            parser = _read_ini(path)
            if parser.has_section(_THEME_SECTION):
                for key in THEME_DEFAULTS:
                    raw = parser.get(_THEME_SECTION, key, fallback="").strip()
                    if not _valid_hex(raw):
                        continue
                    if (key in overrides
                            and raw.lower() == THEME_DEFAULTS[key].lower()):
                        continue
                    result[key] = raw
        except Exception:
            pass
    _theme_colors = result
    return _theme_colors


# ---------------------------------------------------------------------------
# Appearance mode - persisted here; the Qt frontend can apply it live.
#
# Valid values are theme IDs (filenames) under src/themes/ (e.g. "dark",
# "light"). ui_config doesn't validate against that list to avoid importing
# the gui package; the Qt theme loader falls back to amethyst for unknown IDs.
# ---------------------------------------------------------------------------
_APPEARANCE_OPTION = "appearance_mode"
_APPEARANCE_DEFAULT = "amethyst"
# Theme IDs include custom:<slug> and plugin:<plugin_id>:<theme_id>.
_APPEARANCE_ID_RE = _re.compile(r"^[a-z0-9_][a-z0-9_.:-]*$")


def get_appearance_mode() -> str:
    """Return the saved appearance-mode theme ID, defaulting to 'amethyst'."""
    path = get_ui_config_path()
    if not path.is_file():
        return _APPEARANCE_DEFAULT
    try:
        parser = _read_ini(path)
        raw = parser.get(_INI_SECTION, _APPEARANCE_OPTION, fallback=_APPEARANCE_DEFAULT).strip().lower()
        return raw if _APPEARANCE_ID_RE.match(raw) else _APPEARANCE_DEFAULT
    except Exception:
        return _APPEARANCE_DEFAULT


def save_appearance_mode(mode: str) -> None:
    """Persist the appearance mode. Values are normalised to lowercase; any
    string that doesn't match the theme-id regex (lowercase word chars, digits,
    dots, colons, dashes, underscores) is silently rejected."""
    mode = mode.strip().lower()
    if not _APPEARANCE_ID_RE.match(mode):
        return
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _INI_SECTION not in parser:
        parser[_INI_SECTION] = {}
    parser[_INI_SECTION][_APPEARANCE_OPTION] = mode
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# Last session (game + profile) - restored at startup
# ---------------------------------------------------------------------------

def load_last_session() -> "tuple[str | None, str | None]":
    """Return (last_game, last_profile) from amethyst.ini, each None if unset."""
    path = get_ui_config_path()
    if not path.is_file():
        return (None, None)
    try:
        parser = _read_ini(path)
        g = parser.get(_SESSION_SECTION, "last_game", fallback="") or ""
        p = parser.get(_SESSION_SECTION, "last_profile", fallback="") or ""
        return (g or None, p or None)
    except Exception:
        return (None, None)


def save_last_session(game: "str | None", profile: "str | None") -> None:
    """Persist the last-used game + profile to amethyst.ini ([session])."""
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        parser = _new_parser()
        if path.is_file():
            parser.read(path)
        if _SESSION_SECTION not in parser:
            parser[_SESSION_SECTION] = {}
        parser[_SESSION_SECTION]["last_game"] = game or ""
        parser[_SESSION_SECTION]["last_profile"] = profile or ""
        _write_ini(parser, path)
    except Exception:
        pass


def load_install_mod_directory() -> str:
    try:
        parser = _read_ini(get_ui_config_path())
        return parser.get(_SESSION_SECTION, "install_mod_directory", fallback="")
    except Exception:
        return ""


def save_install_mod_directory(value: str) -> None:
    path = get_ui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = _new_parser()
    if path.is_file():
        parser.read(path)
    if _SESSION_SECTION not in parser:
        parser[_SESSION_SECTION] = {}
    parser[_SESSION_SECTION]["install_mod_directory"] = value.replace("%", "%%")
    _write_ini(parser, path)


# ---------------------------------------------------------------------------
# amethyst.ini schema version gate
# ---------------------------------------------------------------------------

def _backup_ini(path: Path) -> Path:
    data = path.read_bytes()
    number = 0
    while True:
        suffix = ".bak" if number == 0 else f".bak.{number}"
        backup = path.with_name(path.name + suffix)
        try:
            stream = backup.open("xb")
        except FileExistsError:
            number += 1
            continue
        try:
            with stream:
                stream.write(data)
        except BaseException:
            try:
                backup.unlink()
            except OSError:
                pass
            raise
        return backup


def ensure_ini_version(log_fn=None) -> None:
    """Validate the INI at startup, backing up existing data before any reset.

    Leave the original untouched if its backup cannot be saved.
    """
    if log_fn is None:
        try:
            from Utils.app_log import app_log
            log_fn = app_log
        except Exception:
            log_fn = lambda _message: None

    target_log = log_fn

    def log_fn(message):
        try:
            target_log(message)
        except Exception:
            pass

    path = get_ui_config_path()
    log_fn(f"Startup configuration: path={path}, expected schema={_APP_INI_VERSION}.")

    def reset_ini():
        try:
            if path.exists() or path.is_symlink():
                backup = _backup_ini(path)
                log_fn(f"Startup configuration: backed up existing INI to {backup}.")
        except Exception as exc:
            log_fn(f"Startup configuration: could not back up existing INI; "
                   f"leaving it untouched ({type(exc).__name__}: {exc}).")
            return
        try:
            parser = _new_parser()
            parser[_META_SECTION] = {"version": str(_APP_INI_VERSION)}
            parser[_INI_SECTION] = {_APPEARANCE_OPTION: _APPEARANCE_DEFAULT}
            _write_ini(parser, path)
            log_fn(f"Startup configuration: created schema {_APP_INI_VERSION} INI.")
        except Exception as exc:
            log_fn(f"Startup configuration: clean rewrite failed: "
                   f"{type(exc).__name__}: {exc}")

    try:
        needs_reset = False
        if path.is_file():
            try:
                parser = _new_parser()
                parser.read(path)
                ver = parser.getint(_META_SECTION, "version", fallback=0)
            except Exception as exc:
                ver = -1   # unreadable → treat as outdated
                log_fn(f"Startup configuration: could not parse existing INI; "
                       f"resetting it ({type(exc).__name__}: {exc}).")
            if ver != _APP_INI_VERSION:
                needs_reset = True
                if ver >= 0:
                    log_fn(f"Startup configuration: schema {ver} does not match "
                           f"{_APP_INI_VERSION}; resetting application UI settings.")
        if needs_reset or not path.is_file():
            reset_ini()
        else:
            # File is current but make sure the version key is present/correct.
            parser = _new_parser()
            parser.read(path)
            dirty = False
            if (not parser.has_section(_META_SECTION)
                    or parser.get(_META_SECTION, "version", fallback="")
                    != str(_APP_INI_VERSION)):
                if _META_SECTION not in parser:
                    parser[_META_SECTION] = {}
                parser[_META_SECTION]["version"] = str(_APP_INI_VERSION)
                dirty = True
            if not parser.has_option(_INI_SECTION, _APPEARANCE_OPTION):
                if _INI_SECTION not in parser:
                    parser[_INI_SECTION] = {}
                parser[_INI_SECTION][_APPEARANCE_OPTION] = _APPEARANCE_DEFAULT
                dirty = True
            if dirty:
                _write_ini(parser, path)
                log_fn("Startup configuration: filled missing schema/default fields.")
            else:
                log_fn("Startup configuration: existing INI is current.")
    except Exception as exc:
        log_fn(f"Startup configuration: validation failed; attempting a clean "
               f"rewrite ({type(exc).__name__}: {exc}).")
        reset_ini()
