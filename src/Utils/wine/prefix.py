"""Proton/Wine prefix helpers - toolkit-neutral.

Resolving a Steam/Heroic ``compatdata`` path from a user-selected ``pfx/``
folder, and reading the Proton runner name out of ``config_info``. These are
pure path/file operations with no GUI dependency; they live here so both the
GUI panels and backend (protontricks, wizards) share one implementation.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path

_HIVES = ("system.reg", "user.reg", "userdef.reg")
_UNFINISHED_SUFFIX = ".amethyst-unfinished"
# Prefixes whose setup ran but whose files can't be seen from here.
_setup_done: set[str] = set()


def resolve_compat_data(prefix_path: Path) -> Path:
    """Return the STEAM_COMPAT_DATA_PATH for a given user-selected pfx/ folder.

    Steam layout: compatdata/<id>/pfx/ → compat_data = prefix_path.parent.
    Heroic layout: <prefix>/pfx is a symlink to "." → compat_data = prefix_path
    itself (config_info lives alongside the pfx symlink, not one level up).
    Lutris layout: the prefix root IS the compat data - marked by lutris.json
    (present even before the first run writes config_info), or by the same
    self-referencing pfx symlink umu creates.
    Faugus layout: umu-made like Lutris's, but with no marker file at all -
    a fresh, never-launched prefix has neither config_info nor the pfx
    symlink, so it is identified by its games.json entry instead (checked
    last; the common cases short-circuit without reading games.json).
    Any other folder is its own compat data: Proton would build a prefix in the
    parent's pfx/, which this game never uses."""
    if (prefix_path / "bottle.yml").is_file():
        return prefix_path
    if (prefix_path / "config_info").is_file():
        return prefix_path
    parent = prefix_path.parent
    if (parent / "config_info").is_file():
        return parent
    if (prefix_path / "lutris.json").is_file():
        return prefix_path
    pfx = prefix_path / "pfx"
    try:
        if pfx.is_symlink() and pfx.resolve() == prefix_path.resolve():
            return prefix_path
    except OSError:
        pass
    try:
        from Utils.launchers.faugus import is_faugus_prefix
        if is_faugus_prefix(prefix_path):
            return prefix_path
    except Exception:
        pass
    if prefix_path.name == "pfx" or (prefix_path / "drive_c").is_dir():
        return parent
    return prefix_path


def normalize_prefix_path(prefix_path: Path) -> Path:
    """Return the pfx/ folder for a hand-typed prefix path.

    Callers store the prefix root (the folder holding drive_c/), and derive
    compat_data from it via resolve_compat_data. Typing the compatdata/<id>
    parent instead is an easy mistake: the launch env still works (Proton
    appends pfx itself), but every drive_c-relative path built off the stored
    value silently loses the pfx/ segment - plugins.txt then lands outside the
    prefix, where the game never reads it.

    Only rewrites when the answer is unambiguous: no drive_c here, a real
    pfx/drive_c one level down, a folder inside a prefix's drive_c, or a Steam
    compatdata/<id> whose pfx Proton hasn't made yet. Heroic/Lutris/Faugus
    prefixes - where pfx is a self-referencing symlink, or absent - are left
    exactly as given.
    """
    try:
        if (prefix_path / "drive_c").is_dir():
            return prefix_path
        for folder in (prefix_path, *prefix_path.parents):
            if folder.name == "drive_c" and (folder.parent / "user.reg").is_file():
                return folder.parent
        if (prefix_path.parent.name == "compatdata" and prefix_path.name.isdigit()
                and prefix_path.is_dir() and not (prefix_path / "pfx").is_symlink()):
            return prefix_path / "pfx"
        pfx = prefix_path / "pfx"
        if pfx.is_symlink() or not (pfx / "drive_c").is_dir():
            return prefix_path
        return pfx
    except OSError:
        return prefix_path


def can_be_prefix(path: Path) -> bool:
    """False for an existing folder that is neither a prefix nor empty."""
    if path.name == "pfx" or any((path / name).exists() for name in (
            "drive_c", "pfx", "config_info", "version", "pfx.lock",
            "lutris.json", "bottle.yml")):
        return True
    try:
        return next(path.iterdir(), None) is None
    except OSError:
        return True                     # missing or hidden from this sandbox


def read_prefix_runner(compat_data: Path) -> str:
    """Read the Proton runner name from <compat_data>/config_info (first line).
    Returns an empty string if the file is absent or unreadable."""
    try:
        return (compat_data / "config_info").read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return ""


def read_prefix_proton(compat_data: Path) -> Path | None:
    """Find the installed Proton recorded in the prefix's config_info."""
    try:
        lines = (compat_data / "config_info").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        path = Path(line.strip())
        if not path.is_absolute():
            continue
        candidates = [path]
        if str(path).startswith("/run/host/"):
            candidates.append(Path(str(path)[len("/run/host"):]))
        elif path.parts[1:2] == ("usr",) and Path("/.flatpak-info").is_file():
            candidates.insert(0, Path("/run/host") / path.relative_to("/"))
        for candidate in candidates:
            for parent in candidate.parents:
                script = parent / "proton"
                if script.is_file():
                    return script
    return None


def pfx_folder(compat_data: Path) -> Path:
    """The folder holding drive_c: ``pfx``, or *compat_data* itself for Bottles and Lutris Wine."""
    compat_data = Path(compat_data)
    pfx = compat_data / "pfx"
    # Older versions could leave a stray pfx with no registry inside a bottle.
    if (compat_data / "drive_c").is_dir() and not (pfx / "user.reg").is_file():
        return compat_data
    return pfx


def _dll_available(path: Path, compat_data: Path) -> bool:
    """True if a prefix DLL exists; Proton links most of them to its own folder."""
    if path.exists():
        return True
    try:
        target = os.readlink(path)
    except OSError:
        return False
    # The link may only resolve inside Flatpak Steam or on the Flatpak host.
    if target.startswith("/usr/") and os.path.exists("/run/host" + target):
        return True
    parts = compat_data.parts
    if "com.valvesoftware.Steam" in parts:
        sandbox_home = Path(*parts[:parts.index("com.valvesoftware.Steam") + 1])
        try:
            return (sandbox_home / Path(target).relative_to(Path.home())).exists()
        except ValueError:
            pass
    return False


def _core_dlls_available(compat_data: Path) -> bool:
    from Utils.wine.registry import prefix_architecture
    pfx = pfx_folder(compat_data)
    windows = pfx / "drive_c" / "windows"
    if not _dll_available(windows / "system32" / "kernel32.dll", compat_data):
        return False
    return (_dll_available(windows / "syswow64" / "kernel32.dll", compat_data)
            or prefix_architecture(pfx) == "win32")


def prefix_needs_setup(compat_data: Path) -> bool:
    """True if Wine can't start here: never set up, half built, or its Proton is gone."""
    compat_data = Path(compat_data)
    pfx = pfx_folder(compat_data)
    return (not _core_dlls_available(compat_data)
            or not all((pfx / hive).is_file() for hive in _HIVES[:2]))


def _allow_full_setup(compat_data: Path) -> None:
    """Undo what makes Proton's setup keep a broken prefix as it is.

    It never replaces an existing registry, even a half-written one, and only
    relinks its DLLs when ``config_info`` differs from what it would write.
    """
    lock_fd = None
    try:
        try:
            lock_fd = os.open(compat_data / "pfx.lock", os.O_RDWR | os.O_CREAT, 0o644)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return                      # Proton is setting this prefix up now
        except OSError:
            pass
        pfx = pfx_folder(compat_data)
        if _core_dlls_available(compat_data):
            return
        if ((compat_data / "version").exists()
                or (pfx / "creation_sync_guard").exists()):
            config = compat_data / "config_info"
            if config.is_file():
                with config.open("a", encoding="utf-8") as stream:
                    stream.write("\n")
            return
        for hive in _HIVES:
            try:
                os.replace(pfx / hive, pfx / (hive + _UNFINISHED_SUFFIX))
            except FileNotFoundError:
                pass
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def ensure_prefix_ready(proton_script, env: dict, *, log_fn=None, cancel=None) -> bool:
    """Run Proton's own setup if the prefix needs it; False if that never finished.

    ``runinprefix`` skips this setup, so without it a new or broken prefix fails
    with "could not load kernel32.dll" or hangs. Call from a worker thread.
    """
    from Utils.app_log import safe_log
    log = safe_log(log_fn)
    compat = env.get("STEAM_COMPAT_DATA_PATH")
    script = Path(proton_script)
    if (not compat or script.name in ("wine", "wine64")
            or env.get("_AMM_BOTTLES_PREFIX") or compat in _setup_done):
        return True
    compat_data = Path(compat)
    if not compat_data.is_dir() or not prefix_needs_setup(compat_data):
        return True
    from Utils.launchers.steam import proton_run_command, steam_client_installed
    from Utils.processes.game import matching_pids, prefix_markers
    from Utils.wine.protontricks import prefix_downgrade_warning, run_prefix_installer
    if prefix_downgrade_warning(script, compat_data):
        return True
    if matching_pids(prefix_markers(compat_data)) != set():
        log("Proton prefix: needs setting up, but it is in use - leaving it alone.")
        return True

    log("Proton prefix: not set up yet, or its Proton version is gone - "
        "running Proton's setup …")
    _allow_full_setup(compat_data)
    # App 0 keeps Steam from showing the game as running during setup.
    setup_env = dict(env, SteamAppId="0", SteamGameId="0", SteamOverlayGameId="0",
                     STEAM_COMPAT_APP_ID="0", PROTON_USE_XALIA="0",
                     PROTON_DISABLE_XALIA="1")
    setup_env.pop("WINEDLLOVERRIDES", None)
    rc, output = run_prefix_installer(
        proton_run_command(script, "run", "wineboot", "--init", env=setup_env,
                           host_cwd=compat_data),
        setup_env, compat_data, label="Proton prefix setup", log_fn=log_fn,
        # umu's first run downloads the Steam Linux Runtime.
        timeout=300 if steam_client_installed() else 600,
        proton_script=script, compat_data=compat_data, cancel=cancel,
        prepare_prefix=False)
    if rc is None:
        return False
    if rc != 0:
        log(f"Proton prefix: setup exited with code {rc}.\n{output}")
    else:
        if prefix_needs_setup(compat_data):
            _setup_done.add(compat)
        log("Proton prefix: setup finished.")
    return True
