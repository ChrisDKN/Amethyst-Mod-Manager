"""Toolkit-neutral Proton tools - env resolution, wine-tool launching and the
dependency installers (VC++, d3dcompiler_47, .NET).

Single source of truth for both the Tk Proton-tools panel
(gui/dialogs.py:ProtonToolsPanel) and the Qt Proton dropdown
(gui_qt/app.py). All functions take a ``game`` object and a ``log_fn``; none
touch any GUI toolkit. Ported verbatim from the Tk panel so behaviour stays
identical across both front-ends.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from Utils.launchers.steam import proton_run_command
from Utils.wine.diagnostics import (
    dependency_failure, dependency_process, dependency_stage,
    dependency_verification, report_dependency,
)

LogFn = Callable[[str], None]


# --- .NET desktop-runtime versions offered by the installer ----------------
# (label shown in the menu → exact runtime version → download URL).
DOTNET_VERSIONS: list[str] = ["5", "6", "7", "8", "9", "10"]

DOTNET_URLS: dict[str, str] = {
    "5":  "https://builds.dotnet.microsoft.com/dotnet/WindowsDesktop/5.0.17/windowsdesktop-runtime-5.0.17-win-x64.exe",
    "6":  "https://builds.dotnet.microsoft.com/dotnet/WindowsDesktop/6.0.36/windowsdesktop-runtime-6.0.36-win-x64.exe",
    "7":  "https://builds.dotnet.microsoft.com/dotnet/WindowsDesktop/7.0.20/windowsdesktop-runtime-7.0.20-win-x64.exe",
    "8":  "https://builds.dotnet.microsoft.com/dotnet/WindowsDesktop/8.0.25/windowsdesktop-runtime-8.0.25-win-x64.exe",
    "9":  "https://builds.dotnet.microsoft.com/dotnet/WindowsDesktop/9.0.14/windowsdesktop-runtime-9.0.14-win-x64.exe",
    "10": "https://builds.dotnet.microsoft.com/dotnet/WindowsDesktop/10.0.5/windowsdesktop-runtime-10.0.5-win-x64.exe",
}


def _noop(_msg: str) -> None:
    pass


@dataclass(frozen=True)
class PrefixToolsTarget:
    """A prepared prefix and runner shared by tools and component installers."""

    name: str
    _prefix_path: Path
    proton_script: Path
    env: dict
    reporting_game: object | None = field(default=None, repr=False, compare=False)

    def get_prefix_path(self) -> Path:
        return self._prefix_path


# --- shared .NET desktop-runtime installer ---------------------------------
# Exit codes from Microsoft's windowsdesktop-runtime bundle under proton/wine:
#   0    = installed successfully
#   102  = already installed / no-op
#   1638 = another (newer) version already present
#   3010 = installed, reboot required
#   1    = ambiguous under Wine; accept only when the runtime is verified.
DOTNET_OK_CODES: frozenset[int] = frozenset({0, 102, 1638, 3010, 1})


@report_dependency(lambda args: f"dotnet{args['version']}")
def install_dotnet_runtime(
    version: str,
    proton_script: "Path",
    env: dict,
    prefix_path: "Path | None",
    *,
    log_fn: LogFn = _noop,
    status_fn: "Callable[[str], None] | None" = None,
    dep_key: "str | None" = None,
    game=None,
    wizard=None,
    source: str = "",
) -> bool:
    """Download (cached) + silently install the .NET desktop runtime *version*
    into the prefix behind *proton_script*/*env*.

    Single source of truth shared by the Proton dropdown and every wizard that
    needs .NET: given an already-resolved proton script + env + target prefix,
    it caches the official installer, runs it via ``proton run`` and records
    success in the prefix's dep marker. Returns ``True`` on success (including
    the already-installed exit codes in :data:`DOTNET_OK_CODES`).

    *status_fn* (optional) receives short user-facing status strings; *log_fn*
    receives detailed log lines.
    """
    from Utils.ca_bundle import download_file
    from Utils.config_paths import get_dotnet_cache_dir
    from Utils.wine.protontricks import (
        PREFIX_INSTALLER_TIMEOUT_S, dotnet_dep_key, mark_dep_installed, prefix_downgrade_warning,
        run_prefix_installer,
    )

    _status = status_fn or (lambda _m: None)

    dl_url = DOTNET_URLS.get(version)
    dependency_stage("preflight", method="silent_installer", version=version)
    if dl_url is None:
        log_fn(f"no download URL known for .NET {version}.")
        dependency_failure("unsupported_version")
        return False
    dependency_stage("preflight", version=dl_url.rpartition("/")[0].rpartition("/")[2])

    # Older Proton driving a newer prefix hangs under runinprefix - refuse with
    # the fix instead of sitting on a dead progress bar (GH#333).
    compat_data = env.get("STEAM_COMPAT_DATA_PATH")
    stale_prefix = prefix_downgrade_warning(proton_script, compat_data)
    if stale_prefix:
        _status(f".NET {version}: prefix needs a downgrade first.")
        log_fn(f".NET {version}: {stale_prefix}")
        dependency_failure("prefix_downgrade_required")
        return False

    dependency_stage("download")
    cache_path = get_dotnet_cache_dir() / f"windowsdesktop-runtime-{version}-win-x64.exe"
    if not cache_path.is_file():
        _status(f"Downloading .NET {version} runtime…")
        log_fn(f"downloading .NET {version} runtime …")
        download_file(dl_url, cache_path)
        log_fn(f".NET {version} download complete.")
    else:
        log_fn(f"using cached .NET {version} installer.")

    _status(f"Installing .NET {version} (silent)…\n(this can take a minute or two)")
    log_fn(f"installing .NET {version} in prefix (silent) …")
    dependency_stage("install")
    rc, output = run_prefix_installer(
        # runinprefix: no steam.exe shim, so the silent install doesn't show
        # the game as "Running" in Steam (the prefix already exists here).
        proton_run_command(proton_script, "runinprefix",
                           str(cache_path), "/quiet", "/norestart",
                           env=env, readable_files=(cache_path,)),
        env, cache_path.parent,
        label=f".NET {version}", log_fn=log_fn,
        proton_script=proton_script, compat_data=compat_data,
    )
    dependency_process(rc, output, PREFIX_INSTALLER_TIMEOUT_S)
    if rc is None:
        _status(f".NET {version} install timed out - see log.")
        return False                    # run_prefix_installer logged the abort
    if rc not in DOTNET_OK_CODES:
        dependency_failure("installer_exit")
        log_fn(f".NET {version} installer exited with code {rc}.")
        if output:
            log_fn(f".NET {version} output:\n{output}")
        return False

    dependency_stage("verify")
    from Utils.wine.health import detect_component
    try:
        verified = detect_component(f"dotnet{version}", Path(prefix_path)) if prefix_path else None
    except (OSError, ValueError) as exc:
        dependency_verification(None)
        dependency_failure("verification_failed", exc)
        log_fn(f".NET {version}: runtime verification failed: {exc}")
        return False
    dependency_verification(verified)
    if verified is not True:
        dependency_failure("verification_failed")
        log_fn(f".NET {version} installer exited with code {rc}, but the Windows Desktop runtime could not be verified.")
        _status(f".NET {version} installation could not be verified.")
        return False
    mark_dep_installed(Path(prefix_path), dep_key or dotnet_dep_key(version))

    if rc == 1:
        _status(f".NET {version} already installed - continuing.")
        log_fn(f".NET {version} already installed (installer exit 1) - marking done.")
    else:
        _status(f".NET {version} installed successfully.")
        log_fn(f".NET {version} installed (exit {rc}).")
    return True


# ---------------------------------------------------------------------------
# Proton environment resolution
# ---------------------------------------------------------------------------
def _resolve_lutris_wine_env(prefix_path, log_fn: LogFn = _noop):
    """``(wine_binary, env)`` for a classic lutris-wine prefix, or
    ``(None, None)``.

    Only fires when *prefix_path* is Lutris-managed AND the game's configured
    runner is a lutris-wine build on disk. Proton/umu-managed Lutris games
    return ``(None, None)`` so callers use the normal Proton machinery (their
    prefixes are Proton-shaped). The wine binary rides in the proton_script
    slot - ``proton_run_command`` recognises it and builds a bare wine
    invocation.
    """
    try:
        from Utils.launchers.lutris import (
            is_lutris_prefix, find_lutris_wine_for_prefix, lutris_wine_env)
        if not is_lutris_prefix(prefix_path):
            return None, None
        wine_bin = find_lutris_wine_for_prefix(prefix_path)
    except Exception:
        return None, None
    if wine_bin is None:
        return None, None
    from Utils.wine.protontricks import strip_appimage_env
    env = strip_appimage_env(os.environ.copy())
    env.update(lutris_wine_env(wine_bin, prefix_path))
    log_fn(f"Proton Tools: Lutris prefix - using Lutris wine runner "
           f"{wine_bin.parent.parent.name}.")
    return wine_bin, env


def _resolve_bottles_wine_env(prefix_path, log_fn: LogFn = _noop, *, read_only=False):
    from Utils.launchers.bottles import is_bottles_prefix
    if not is_bottles_prefix(prefix_path):
        return None, None
    from Utils.launchers.bottles_runtime import bottles_tool_runner
    from Utils.wine.protontricks import strip_appimage_env
    env = strip_appimage_env(os.environ.copy())
    try:
        runner = bottles_tool_runner(prefix_path, env, read_only=read_only)
    except (OSError, RuntimeError) as exc:
        log_fn(f"Proton Tools: could not prepare Bottles: {exc}")
        return None, None
    log_fn("Proton Tools: using the bottle's configured runner and Bottles runtime.")
    return runner, env


def resolve_proton_env(game, log_fn: LogFn = _noop, *, allow_fallback: bool = True, read_only: bool = False):
    """Resolve ``(proton_script, env)`` for *game*'s configured prefix.

    Returns ``(None, None)`` (after logging why) if no prefix / Proton tool /
    Steam root can be found. Mirrors the Tk panel's ``_get_proton_env``.
    For classic lutris-wine prefixes the first element is the runner's wine
    *binary* instead of a proton script (see ``_resolve_lutris_wine_env``).
    ``read_only`` skips UMU setup and registry edits.
    """
    if isinstance(game, PrefixToolsTarget):
        if not (game.get_prefix_path() / "drive_c").is_dir():
            log_fn("Proton Tools: the selected prefix is unavailable.")
            return None, None
        return game.proton_script, game.env.copy()

    from amethyst_plugins.launchers import selected_entry
    entry = selected_entry(game, log=log_fn)
    if entry is not None:
        from amethyst_plugins.launcher_runtime import prefix_environment
        runner, compat, env = prefix_environment(entry, log_fn, read_only=read_only)
        return runner, env

    from Utils.launchers.steam import (
        find_any_installed_proton,
        find_proton_for_game,
        game_steam_id,
        find_steam_root_for_proton_script,
    )
    from Utils.launchers.umu import ensure_umu_run

    prefix_path = game.get_prefix_path()
    if prefix_path is None or not prefix_path.is_dir():
        log_fn("Proton Tools: prefix not configured for this game.")
        return None, None

    # winecfg's "Show dot files", so anything we run in this prefix (Run EXE,
    # winecfg, winetricks, dependency installers) can browse to the manager's
    # dot-dirs from a Wine file dialog. A cheap user.reg edit - this resolver is
    # called on the UI thread - applied before the prefix has a live wineserver
    # that would rewrite user.reg from memory and drop the edit.
    if not read_only:
        from Utils.deployment.wine_dll import set_show_dot_files
        set_show_dot_files(prefix_path, log_fn=lambda m: log_fn(f"Proton Tools: {m}"))

    from Utils.launchers.bottles import is_bottles_prefix
    if is_bottles_prefix(prefix_path):
        return _resolve_bottles_wine_env(prefix_path, log_fn, read_only=read_only)
    wine_bin, wenv = _resolve_lutris_wine_env(prefix_path, log_fn)
    if wine_bin is not None:
        return wine_bin, wenv
    if not read_only:
        ensure_umu_run(log_fn)
    steam_id = game_steam_id(game)
    proton_script = find_proton_for_game(steam_id) if steam_id else None

    from Utils.wine.prefix import resolve_compat_data, read_prefix_runner, read_prefix_proton
    compat_data = resolve_compat_data(prefix_path)

    if proton_script is None:
        # Heroic-managed prefixes have no Steam CompatToolMapping, but the
        # exact Proton build is recorded in GamesConfig/<app>.json - use it.
        try:
            from Utils.launchers.heroic import find_heroic_proton_for_prefix
            proton_script = find_heroic_proton_for_prefix(prefix_path)
        except Exception:
            proton_script = None
        if proton_script is not None:
            log_fn(f"Proton Tools: using Heroic-configured Proton "
                   f"{proton_script.parent.name}.")

    if proton_script is None:
        # Lutris umu/Proton games record the runner in the prefix's
        # config_info after the first run, or in the game's yml before that.
        try:
            from Utils.launchers.lutris import find_lutris_proton_name_for_prefix
            lutris_runner = find_lutris_proton_name_for_prefix(prefix_path)
        except Exception:
            lutris_runner = None
        if lutris_runner:
            proton_script = find_any_installed_proton(lutris_runner)
            if (not allow_fallback and proton_script is not None
                    and proton_script.parent.name != lutris_runner):
                proton_script = None
            if proton_script is not None:
                log_fn(f"Proton Tools: using Lutris-configured Proton "
                       f"{proton_script.parent.name}.")

    if proton_script is None:
        # Faugus records the game's runner in games.json.
        try:
            from Utils.launchers.faugus import find_faugus_proton_for_prefix
            proton_script = find_faugus_proton_for_prefix(prefix_path)
        except Exception:
            proton_script = None
        if proton_script is not None:
            log_fn(f"Proton Tools: using Faugus-configured Proton "
                   f"{proton_script.parent.name}.")

    if proton_script is None:
        proton_script = read_prefix_proton(compat_data)

    if proton_script is None:
        preferred_runner = read_prefix_runner(compat_data)
        proton_script = find_any_installed_proton(preferred_runner)
        if (not allow_fallback and proton_script is not None
                and proton_script.parent.name != preferred_runner):
            proton_script = None
        if proton_script is None:
            if not allow_fallback:
                log_fn("Proton Tools: could not identify the prefix's Proton runner; "
                       "launch the game once with its configured Proton and retry.")
                return None, None
            if steam_id:
                log_fn(f"Proton Tools: could not find Proton version for app {steam_id}, "
                       "and no installed Proton tool was found.")
            else:
                log_fn("Proton Tools: no Steam ID and no installed Proton tool was found.")
            return None, None
        log_fn(f"Proton Tools: using fallback Proton tool {proton_script.parent.name} "
               "(no per-game Steam mapping found).")

    steam_root = find_steam_root_for_proton_script(proton_script)
    if steam_root is None:
        from Utils.launchers.steam import steamless_launch_error
        reason = steamless_launch_error()
        log_fn(f"Proton Tools: {reason}" if reason else
               "Proton Tools: could not determine Steam root for the "
               "selected Proton tool.")
        return None, None

    from Utils.wine.protontricks import strip_appimage_env
    env = strip_appimage_env(os.environ.copy())
    env["STEAM_COMPAT_DATA_PATH"] = str(compat_data)
    env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(steam_root)
    game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
    if game_path:
        env["STEAM_COMPAT_INSTALL_PATH"] = str(game_path)
    if steam_id:
        env["SteamAppId"] = steam_id
        env["SteamGameId"] = steam_id
        env["SteamOverlayGameId"] = steam_id
        env["STEAM_COMPAT_APP_ID"] = steam_id
    return proton_script, env


def _host_forward(cmd: list[str], env: dict, log_fn: LogFn) -> list[str]:
    """When running inside our own Flatpak sandbox, forward *cmd* to the host
    via ``flatpak-spawn --host`` so it runs against the host's Proton runtime
    and library stack (not the flatpak runtime, which lacks them).

    Returns *cmd* unchanged outside the sandbox. flatpak-spawn does not inherit
    the caller's environment, so explicit overrides, saved user variables and
    Proton/Wine runtime values are re-exported with ``--env=`` flags.
    ``--directory=/`` avoids inheriting a sandbox-only cwd.
    """
    import shutil

    if env.get("_AMM_BOTTLES_PREFIX"):
        return cmd
    if not os.path.exists("/.flatpak-info"):
        return cmd
    if cmd and cmd[0] == "flatpak-spawn":
        # proton_run_command already host-forwarded (Steam-flatpak Proton) -
        # don't wrap it twice.
        return cmd
    if not shutil.which("flatpak-spawn"):
        log_fn("Proton Tools: WARNING - inside a Flatpak sandbox but "
               "flatpak-spawn is unavailable; running on the sandbox runtime, "
               "which will likely fail.")
        return cmd
    from Utils.flatpak.env import flatpak_forward_env_args
    fwd = flatpak_forward_env_args(env)
    log_fn("Proton Tools: forwarding launch to the host via flatpak-spawn.")
    return ["flatpak-spawn", "--host", "--directory=/", *fwd, *cmd]


def wine_tool_command(game, proton_script, env, tool: str, log_fn: LogFn = _noop):
    """Build a launch command for a wine tool (winecfg/regedit).

    Uses Proton's ``runinprefix`` verb, which runs the tool inside Proton's own
    runtime container (soldier/sniper) - the environment its bundled wine binary
    needs - *without* booting the steam.exe shim (``run``) that aborts when it
    can't reach a Steam client. Running the raw ``files/bin/wine`` binary
    directly (as we used to) core-dumps on modern GE-Proton, which ships wine
    only as a container-launched binary. Mutates *env* (sets WINEPREFIX) and,
    inside our own Flatpak sandbox, forwards the launch to the host.
    """
    proton_dir = Path(proton_script).parent
    log_fn(f"Proton Tools: resolving Proton under {proton_dir}")
    if not proton_dir.is_dir():
        log_fn(f"Proton Tools: WARNING - Proton dir does not exist: {proton_dir}")

    prefix_path = game.get_prefix_path()
    if prefix_path is not None:
        env["WINEPREFIX"] = str(prefix_path)
        log_fn(f"Proton Tools: WINEPREFIX set to {prefix_path}")
        if not prefix_path.is_dir():
            log_fn(f"Proton Tools: WARNING - WINEPREFIX path does not exist: {prefix_path}")
    else:
        log_fn("Proton Tools: WARNING - no prefix path for this game; "
               "wine will use its default prefix (~/.wine).")

    log_fn(f"Proton Tools: launching {tool} via 'proton runinprefix'.")
    cmd = proton_run_command(proton_script, "runinprefix", tool, env=env)
    return _host_forward(cmd, env, log_fn)


# ---------------------------------------------------------------------------
# Prefix tool launchers (fire-and-forget GUIs)
# ---------------------------------------------------------------------------
def launch_wine_tool(game, tool: str, log_fn: LogFn = _noop) -> bool:
    """Launch a bundled wine tool (``winecfg`` / ``regedit``). Returns False if
    the prefix/Proton couldn't be resolved."""
    proton_script, env = resolve_proton_env(game, log_fn)
    if proton_script is None:
        return False
    cmd = wine_tool_command(game, proton_script, env, tool, log_fn)
    log_fn(f"Proton Tools: launching {tool} …")
    from Utils.processes.watch import spawn_process_logged
    return spawn_process_logged(
        cmd, env=env, label=f"Proton Tools {tool}", log_fn=log_fn)


def launch_winetricks(game, log_fn: LogFn = _noop) -> bool:
    """Download winetricks/cabextract if needed, then launch the winetricks GUI
    against the game's prefix. Blocking on the (small) downloads - call from a
    worker thread."""
    from Utils.wine.winetricks import build_winetricks_command

    prefix_path = game.get_prefix_path()
    if prefix_path is None or not prefix_path.is_dir():
        log_fn("Proton Tools: prefix not configured for this game - cannot launch winetricks.")
        return False

    cmd, env = build_winetricks_command(prefix_path, "--gui", game=game, log_fn=log_fn)
    if cmd is None:
        return False
    log_fn(f"Proton Tools: launching winetricks GUI against {prefix_path} …")
    from Utils.processes.watch import spawn_process_logged
    return spawn_process_logged(
        cmd, env=env,
        label="Proton Tools winetricks", log_fn=log_fn)


def launch_exe_in_prefix(game, exe_path, log_fn: LogFn = _noop) -> bool:
    """Run an arbitrary .exe inside the game's prefix via ``proton run``."""
    proton_script, env = resolve_proton_env(game, log_fn)
    if proton_script is None:
        return False
    exe_path = Path(exe_path)
    if not exe_path.is_file():
        log_fn(f"Proton Tools: file not found: {exe_path}")
        return False
    log_fn(f"Proton Tools: launching {exe_path.name} via {proton_script.parent.name} …")
    from Utils.processes.watch import spawn_process_logged
    return spawn_process_logged(
        proton_run_command(proton_script, "run", str(exe_path), env=env),
        env=env, cwd=exe_path.parent,
        label=f"Proton Tools {exe_path.name}", log_fn=log_fn)


# ---------------------------------------------------------------------------
# Installers (run on a worker thread; return True on success)
# ---------------------------------------------------------------------------
@report_dependency("vcredist")
def install_vcredist(game, log_fn: LogFn = _noop) -> bool:
    dependency_stage("resolve_runner", method="silent_installer")
    proton_script, env = resolve_proton_env(game, log_fn)
    if proton_script is None:
        dependency_failure("runner_unavailable")
        return False
    get_prefix = getattr(game, "get_prefix_path", None)
    prefix_path = (get_prefix() if callable(get_prefix)
                   else getattr(game, "_prefix_path", None))
    from Utils.wine.protontricks import install_vcredist as _impl
    return bool(_impl(proton_script, env, log_fn=log_fn, prefix_path=prefix_path))


@report_dependency("d3dcompiler_47")
def install_d3dcompiler_47(game, log_fn: LogFn = _noop, *, strict_prefix: bool = False,
                          wizard=None) -> bool:
    from Utils.wine.protontricks import install_d3dcompiler_47 as _impl
    from Utils.launchers.steam import game_steam_id
    steam_id = game_steam_id(game)
    prefix_path = game.get_prefix_path()
    return bool(_impl(steam_id, log_fn=log_fn, prefix_path=prefix_path,
                      strict_prefix=strict_prefix, game=game, wizard=wizard))


def install_xact(game, log_fn: LogFn = _noop, *, strict_prefix: bool = False) -> bool:
    """Install the native XAudio2/XACT audio DLLs (winetricks ``xact`` +
    ``xact_x64``) into the game's prefix, replacing Proton's built-in FAudio
    for games/mods that hit its edge cases (crackling, silent voices/effects,
    audio crashes). Unattended; each verb is skip-if-recorded, so re-running
    is instant."""
    from Utils.wine.protontricks import install_winetricks_verb
    ok = True
    for verb in ("xact", "xact_x64"):
        ok = install_winetricks_verb(game, verb, log_fn=log_fn,
                                   strict_prefix=strict_prefix) and ok
    return ok


def install_lavfilters(game, log_fn: LogFn = _noop, *, strict_prefix: bool = False,
                       source: str = "") -> bool:
    """Install LAV Filters (winetricks ``lavfilters``) into the game's prefix.

    Registers real DirectShow decoders so games that stream their radio/music
    through DirectShow (Fallout 3 / New Vegas) play it instead of running
    silent. Unattended and skip-if-recorded, so re-running is instant.
    The verb runs a Windows installer under Wine - allow it longer than the
    300 s default the DLL-drop verbs get."""
    from Utils.wine.protontricks import install_winetricks_verb
    return install_winetricks_verb(game, "lavfilters", log_fn=log_fn, timeout=600,
                                  strict_prefix=strict_prefix, source=source)


@report_dependency("lavfilters")
def repair_lavfilters(game, log_fn: LogFn = _noop, *, strict_prefix: bool = False) -> bool:
    """Repair an unhealthy LAV Filters installation.

    The normal installer is intentionally skip-if-installed.  That makes it
    the wrong operation for the prefix-health warning where all three ``.ax``
    files exist but their COM registrations have disappeared: both Amethyst
    and winetricks see the files and return success without changing the
    prefix.  Re-register the existing 32-bit filters directly in that case.
    Missing/incomplete installs still go through the normal installer.
    """
    from Utils.wine import registry as wine_reg

    try:
        prefix_path = game.get_prefix_path()
    except Exception as exc:
        log_fn(f"LAV Filters: could not read the prefix path: {exc}")
        dependency_failure("prefix_unavailable", exc)
        return False
    if prefix_path is None:
        log_fn("LAV Filters: no prefix is configured for this game.")
        dependency_failure("prefix_unavailable")
        return False

    pfx = wine_reg.normalize_pfx(Path(prefix_path))
    lav_dir = pfx / "drive_c" / "Program Files (x86)" / "LAV Filters" / "x86"
    filter_names = ("LAVSplitter.ax", "LAVAudio.ax", "LAVVideo.ax")
    if not all((lav_dir / name).is_file() for name in filter_names):
        log_fn("LAV Filters: files are missing or incomplete; running the installer.")
        return install_lavfilters(game, log_fn=log_fn, strict_prefix=strict_prefix)

    dependency_stage("resolve_runner", method="register_filters")
    proton_script, resolved_env = resolve_proton_env(game, log_fn)
    if proton_script is None:
        dependency_failure("runner_unavailable")
        return False
    dependency_stage("preflight", runner=proton_script)
    env = dict(resolved_env or {})
    env.setdefault("WINEDEBUG", "-all")

    from Utils.wine.prefix import resolve_compat_data
    from Utils.wine.protontricks import prefix_downgrade_warning, run_prefix_installer

    compat_data = resolve_compat_data(pfx)
    stale_prefix = prefix_downgrade_warning(proton_script, compat_data)
    if stale_prefix:
        log_fn(f"LAV Filters: {stale_prefix}")
        dependency_failure("prefix_downgrade_required")
        return False

    log_fn("LAV Filters: files are present; repairing DirectShow registrations …")
    dependency_stage("install")
    all_ok = True
    for name in filter_names:
        win_filter = rf"C:\Program Files (x86)\LAV Filters\x86\{name}"
        cmd = proton_run_command(
            proton_script,
            "runinprefix",
            r"C:\windows\syswow64\regsvr32.exe",
            "/s",
            win_filter,
            env=env,
            host_cwd=lav_dir,
        )
        rc, output = run_prefix_installer(
            cmd,
            env,
            lav_dir,
            label=f"LAV Filters ({name})",
            log_fn=log_fn,
            timeout=60,
            proton_script=proton_script,
            compat_data=compat_data,
        )
        if rc == 0:
            log_fn(f"LAV Filters: registered {name}.")
            continue
        all_ok = False
        dependency_process(rc, output, 60)
        if rc is not None:
            dependency_failure("installer_exit")
        if rc is not None:
            detail = f": {output}" if output else ""
            log_fn(f"LAV Filters: regsvr32 failed for {name} (exit {rc}){detail}")

    if not all_ok:
        return False

    # Do not claim success merely because regsvr32 returned zero.  The same
    # registry-backed check that raised the warning is the source of truth.
    from Utils.wine.health import HealthStatus, check_lavfilters
    dependency_stage("verify")
    check = check_lavfilters(pfx)
    dependency_verification(check.status is HealthStatus.OK)
    if check.status is not HealthStatus.OK:
        dependency_failure("verification_failed")
        log_fn("LAV Filters: registration commands completed, but the DirectShow "
               "registrations are still not visible in the prefix.")
        return False
    log_fn("LAV Filters: DirectShow registrations repaired successfully.")
    return True


@report_dependency(lambda args: "dotnet" + str(args["version"]).replace(".", ""))
def install_dotnet(game, version: str, log_fn: LogFn = _noop) -> bool:
    """Download (cached) + silently install the .NET desktop runtime *version*
    into the game's prefix. Mirrors the Tk panel's ``_run_install_dotnet``
    worker. Thin wrapper over :func:`install_dotnet_runtime`."""
    if version == "4.8":
        return install_dotnet48(game, log_fn)
    dependency_stage("resolve_runner", method="silent_installer", version=version)
    proton_script, env = resolve_proton_env(game, log_fn)
    if proton_script is None:
        dependency_failure("runner_unavailable")
        return False
    prefix_path = game.get_prefix_path()
    try:
        return install_dotnet_runtime(
            version, proton_script, env, prefix_path, log_fn=log_fn)
    except Exception as e:
        log_fn(f"Error: {e}")
        dependency_failure("", e)
        return False


@report_dependency("dotnet48")
def install_dotnet48(game, log_fn: LogFn = _noop) -> bool:
    from Utils.wine.framework import install_framework_runtime
    dependency_stage("resolve_runner", method="framework_installer", version="4.8")
    proton_script, env = resolve_proton_env(game, log_fn)
    if proton_script is None:
        dependency_failure("runner_unavailable")
        return False
    return install_framework_runtime(proton_script, env, game.get_prefix_path(), log_fn)
