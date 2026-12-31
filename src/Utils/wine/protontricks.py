"""
Utils.wine.protontricks
Helpers for running protontricks commands (native or flatpak),
and winetricks via the bundled copy in the manager's tools folder.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path
from typing import Callable

from Utils.app_log import safe_log as _safe_log

from Utils.environment.appimage import in_appimage, strip_appimage_vars
from Utils.wine.diagnostics import (
    dependency_failure, dependency_process, dependency_process_context, dependency_stage, dependency_steam_runner,
    dependency_verification, report_dependency,
)


def strip_appimage_env(env: dict) -> dict:
    """Return *env* with AppImage-injected loader/bundle vars removed.

    No-op outside the AppImage (from-source / flatpak callers keep their env
    untouched). When bundled, these vars point into the AppImage's FUSE mount;
    passing them to a Proton subprocess makes it load the bundle's libraries
    and its blocked LD_LIBRARY_PATH sentinel instead of the host's, breaking
    Proton's Vulkan GPU probe on startup.

    The var list and strip logic live in :mod:`Utils.environment.appimage` - the
    single source of truth shared with ``xdg.host_env``.
    """
    if not in_appimage():
        return env
    return strip_appimage_vars(env)


_WINETRICKS_URL = "https://raw.githubusercontent.com/Winetricks/winetricks/master/src/winetricks"
_CABEXTRACT_URL = "https://archlinux.org/packages/extra/x86_64/cabextract/download/"

# d3dcompiler_47: prebuilt DLLs from Mozilla's fxc2 repo (Windows 8.1 SDK redist).
# The winetricks/protontricks d3dcompiler_47 verb installs an older Win7-era DLL
# that lacks SM5.x extended typed UAV loads, which makes Community Shaders / ENB
# fail to compile with "error X3676: typed UAV loads are only allowed for
# single-component 32-bit element types". The fxc2 8.1 build supports it.
_D3DCOMPILER_47_64_URL = "https://github.com/mozilla/fxc2/raw/master/dll/d3dcompiler_47.dll"
_D3DCOMPILER_47_64_SHA256 = "4432bbd1a390874f3f0a503d45cc48d346abc3a8c0213c289f4b615bf0ee84f3"
_D3DCOMPILER_47_32_URL = "https://github.com/mozilla/fxc2/raw/master/dll/d3dcompiler_47_32.dll"
_D3DCOMPILER_47_32_SHA256 = "2ad0d4987fc4624566b190e747c9d95038443956ed816abfd1e2d389b5ec0851"

_DEPS_FILE = "amethyst_deps.json"

D3D_DEP_KEY = "d3dcompiler_47"
VCREDIST_DEP_KEY = "vcredist_x64"


def dotnet_dep_key(version: str) -> str:
    """Marker key for a .NET WindowsDesktop runtime version (e.g. '8' → 'dotnet8_windowsdesktop')."""
    return f"dotnet{version}_windowsdesktop"


def winetricks_verb_dep_key(verb: str) -> str:
    """Marker key for a generic winetricks verb (e.g. 'fontsmooth=rgb' → 'wt_fontsmooth_rgb')."""
    return "wt_" + re.sub(r"\W+", "_", verb).strip("_")


# Marker key → the Utils.wine.health component token that can confirm it by
# reading the prefix. Deliberately mapped HERE rather than in wine.health, so
# the import stays one-way (protontricks → health, never the reverse)
# and is_dep_installed can never recurse into itself.
_DETECTABLE_DEPS: dict[str, str] = {
    winetricks_verb_dep_key("vcrun2012"): "vcrun2012",
    winetricks_verb_dep_key("dotnet48"): "dotnet48",
    VCREDIST_DEP_KEY: "vcredist",
    D3D_DEP_KEY: "d3dcompiler_47",
    winetricks_verb_dep_key("lavfilters"): "lavfilters",
    **{winetricks_verb_dep_key(_v): _v for _v in (
        "d3dx9_43", "d3dx11_43", "d3dcompiler_43",
        "d3dcompiler_42", "d3dcompiler_46", "d3dx10_43", "d3dx11_42",
        "d3dx9", "d3dx10", "quartz", "dx8vb",
    )},
}

# Tokens that are plain winetricks verbs - no bespoke installer, no ordering
# constraints. Used both by auto_install_deps and by the health overlay's Fix
# buttons, so the two can never disagree about how a component is installed.
#
# Deliberately excludes dxvk: Proton ships its own DXVK, and the winetricks
# verb overwrites it with an older bundled build. vcrun2022 is excluded too -
# it is the same runtime our vcredist installer already provides (vc_redist.x64).
WINETRICKS_VERB_DEPS: frozenset[str] = frozenset((
    "vcrun2012",
    "dotnet48",
    "d3dx9_43", "d3dx11_43", "d3dcompiler_43",
    "d3dcompiler_42", "d3dcompiler_46", "d3dx10_43", "d3dx11_42",
    "d3dx9", "d3dx10", "quartz", "dx8vb",
))


def _deps_file(prefix_path: Path) -> Path:
    from Utils.wine.registry import normalize_pfx
    pfx = normalize_pfx(Path(prefix_path))
    return (pfx.parent if pfx.name == "pfx" else pfx) / _DEPS_FILE


def read_installed_deps(prefix_path: Path) -> list[str]:
    """Return the list of components recorded as installed in *prefix_path*."""
    try:
        data = json.loads(_deps_file(prefix_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    installed = data.get("installed") if isinstance(data, dict) else None
    return [key for key in installed if isinstance(key, str)] if isinstance(installed, list) else []


def is_dep_installed(prefix_path: Path, key: str) -> bool:
    """True when the prefix or fallback marker confirms the dependency.

    For components that can be identified on disk, the live prefix is
    authoritative. The marker is used only when detection is unavailable.

    Read-only by design: self-healing the marker here would destroy its "did
    Amethyst install this?" meaning and race the background dependency worker.
    """
    marked = key in read_installed_deps(prefix_path)
    token = _DETECTABLE_DEPS.get(key)
    if token is None:
        match = re.fullmatch(r"dotnet(\d+)_windowsdesktop", key)
        if match:
            token = f"dotnet{match.group(1)}"
    if token is None:
        return marked
    try:
        from Utils.wine.health import detect_component
        detected = detect_component(token, Path(prefix_path))
        if detected is not None:
            return detected is True
    except Exception:
        pass
    return marked


def mark_dep_installed(prefix_path: Path, key: str) -> None:
    f = _deps_file(prefix_path)
    try:
        data: dict = {}
        if f.is_file():
            data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    installed: list = data.get("installed", [])
    if key not in installed:
        installed.append(key)
    data["installed"] = installed
    try:
        f.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


def _get_tools_dir() -> Path:
    from Utils.config_paths import get_tools_dir
    return get_tools_dir()


def _bundled_winetricks() -> Path:
    return _get_tools_dir() / "winetricks"


def _bundled_cabextract() -> Path:
    return _get_tools_dir() / "cabextract"


def winetricks_installed() -> bool:
    """Return True if winetricks is present in the manager's tools folder."""
    return _bundled_winetricks().is_file()


def cabextract_installed() -> bool:
    """Return True if cabextract is available (system PATH or bundled)."""
    return shutil.which("cabextract") is not None or _bundled_cabextract().is_file()


def install_cabextract(log_fn: Callable[[str], None] | None = None) -> bool:
    """Download a portable cabextract binary into the manager's tools folder."""
    _log = _safe_log(log_fn)
    dest = _bundled_cabextract()
    _log("Downloading cabextract …")
    try:
        import zstandard
    except ImportError as exc:
        _log(f"cabextract install needs the 'zstandard' Python module: {exc}")
        return False
    try:
        req = urllib.request.Request(
            _CABEXTRACT_URL,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        from Utils.ca_bundle import get_ssl_context
        with urllib.request.urlopen(req, timeout=60, context=get_ssl_context()) as resp:
            pkg_bytes = resp.read()
        dctx = zstandard.ZstdDecompressor()
        raw = dctx.stream_reader(io.BytesIO(pkg_bytes))
        with tarfile.open(fileobj=raw, mode="r|") as tf:
            for member in tf:
                if member.name == "usr/bin/cabextract" and member.isfile():
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        continue
                    dest.write_bytes(extracted.read())
                    break
            else:
                _log("cabextract binary not found inside the downloaded package.")
                return False
        dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        _log(f"cabextract installed to {dest}.")
        return True
    except Exception as exc:
        _log(f"cabextract download failed: {exc}")
        return False


def install_winetricks(log_fn: Callable[[str], None] | None = None) -> bool:
    """Download winetricks into the manager's tools folder.

    Returns True on success, False on failure.
    """
    _log = _safe_log(log_fn)
    dest = _bundled_winetricks()
    _log("Downloading winetricks …")
    try:
        req = urllib.request.Request(
            _WINETRICKS_URL,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        from Utils.ca_bundle import get_ssl_context
        with urllib.request.urlopen(req, timeout=30, context=get_ssl_context()) as resp:
            data = resp.read()
        dest.write_bytes(data)
        dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        _log(f"winetricks installed to {dest}.")
        return True
    except Exception as exc:
        _log(f"winetricks download failed: {exc}")
        return False


def _get_proton_bin() -> str | None:
    """Return the bin/ path of the newest available Proton installation, or None.

    Uses the Steam launcher's discovery so non-standard layouts (~/.steam/steam,
    Snap, extra libraries, compatibilitytools.d) all work. Flatpak-Steam
    Protons are skipped: their wine binaries need the Steam sandbox's runtime
    libraries and break when run bare (winetricks runs wine directly).
    """
    from Utils.launchers.steam import (
        list_installed_proton,
        _proton_script_in_steam_flatpak,
    )
    for script in list_installed_proton():
        if _proton_script_in_steam_flatpak(script):
            continue
        for sub in ("files/bin", "dist/bin"):
            cand = script.parent / sub
            if (cand / "wine").is_file():
                return str(cand)
    return None


def wine_bin_dir_for_prefix(prefix_path, env: dict | None = None) -> str | None:
    """bin/ dir of the lutris-wine runner when *prefix_path* is a Lutris
    classic-wine prefix, else None (callers fall back to ``_get_proton_bin``).

    winetricks runs ``wine`` off PATH, so the runner whose libraries built the
    prefix must come first. When *env* is given, the runner's lib dirs are
    also prepended to its LD_LIBRARY_PATH (Lutris injects those itself when
    it launches the runner).
    """
    try:
        from Utils.launchers.lutris import (
            is_lutris_prefix, find_lutris_wine_for_prefix, lutris_wine_env)
        from Utils.launchers.bottles import is_bottles_prefix
        if is_bottles_prefix(prefix_path):
            from Utils.launchers.bottles_runtime import bottles_tool_runner
            wine_bin = bottles_tool_runner(prefix_path, env if env is not None else {})
            return str(wine_bin.parent)
        elif is_lutris_prefix(prefix_path):
            wine_bin = find_lutris_wine_for_prefix(prefix_path)
            runner_env = lutris_wine_env
        else:
            return None
        if wine_bin is None:
            return None
        if env is not None:
            extra = runner_env(wine_bin, prefix_path)
            if "LD_LIBRARY_PATH" in extra:
                env["LD_LIBRARY_PATH"] = extra["LD_LIBRARY_PATH"]
        return str(wine_bin.parent)
    except Exception:
        return None


def _host_spawn_prefix() -> list[str] | None:
    """Command prefix to run a program on the host system.

    Returns ``[]`` outside a Flatpak sandbox (run directly), the
    ``flatpak-spawn --host`` prefix inside one, or None when the host is
    unreachable (sandboxed without flatpak-spawn / the Flatpak portal).
    ``--directory=/`` avoids inheriting a sandbox-only cwd on the host.
    """
    if not os.path.exists("/.flatpak-info"):
        return []
    if shutil.which("flatpak-spawn"):
        return ["flatpak-spawn", "--host", "--directory=/"]
    return None


def _resolve_protontricks() -> list[str] | None:
    """Command prefix to invoke protontricks (native or flatpak), or None.

    Inside our own Flatpak sandbox neither ``shutil.which("protontricks")``
    nor the ``flatpak`` CLI can see the host, so both probes go through
    ``flatpak-spawn --host`` (flatpak-spawn exits 127 when the host binary
    is missing, which the ``!= 0`` checks treat as unavailable).
    """
    host = _host_spawn_prefix()
    if host is None:
        return None
    if not host:
        if shutil.which("protontricks") is not None:
            return ["protontricks"]
        if shutil.which("flatpak") is not None and subprocess.run(
            ["flatpak", "info", "com.github.Matoking.protontricks"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ).returncode == 0:
            return ["flatpak", "run", "com.github.Matoking.protontricks"]
        return None
    if subprocess.run(
        [*host, "sh", "-c", "command -v protontricks"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0:
        return [*host, "protontricks"]
    if subprocess.run(
        [*host, "flatpak", "info", "com.github.Matoking.protontricks"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0:
        return [*host, "flatpak", "run", "com.github.Matoking.protontricks"]
    return None


def _get_protontricks_cmd(steam_id: str) -> list[str] | None:
    """Return the protontricks command prefix for *steam_id*, or None if not found."""
    base = _resolve_protontricks()
    return [*base, steam_id] if base else None


@report_dependency(lambda args: args["component"])
def _install_via_winetricks(
    prefix_path: Path,
    component: str,
    log_fn: Callable[[str], None],
    timeout: int | None = None,
    *,
    game=None,
    wizard=None,
    source: str = "",
) -> bool:
    """Install *component* directly via the bundled winetricks using WINEPREFIX."""
    from Utils.wine.winetricks import build_winetricks_command
    dependency_stage("prepare_winetricks", method="winetricks")
    cmd, env = build_winetricks_command(prefix_path, "-q", component,
                                       game=game, log_fn=log_fn)
    if cmd is None:
        return False

    log_fn(f"Installing {component} via winetricks (this may take a few minutes) …")
    dependency_stage("winetricks_install")
    # -q = unattended: suppresses the per-DLL regsvr32 success dialogs
    # (xact alone pops ~a dozen) and makes verb installers run silent.
    return _run_component_installer(cmd, env, component, prefix_path, log_fn, timeout)


def _run_component_installer(cmd, env, component, prefix_path, log_fn, timeout) -> bool:
    timeout = timeout or WINETRICKS_TIMEOUT_S
    try:
        rc, output = run_prefix_installer(
            cmd, env, Path.home(), label=component, log_fn=log_fn, timeout=timeout)
        dependency_process(rc, output, timeout)
        if rc is None:
            # Wine processes outlive winetricks and would hold up the next attempt.
            if env.get("WINESERVER"):
                subprocess.run([env["WINESERVER"], "-k"], env=env, timeout=15,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return False                # run_prefix_installer logged the abort
        if rc == 0:
            dependency_stage("verify")
            if not _verify_installed_component(component, prefix_path, log_fn):
                return False
            log_fn(f"{component} installed successfully.")
            return True
        installer_exit_failure(component, output, log_fn)
        log_fn(f"{component} install failed: {output or 'unknown error'}")
        return False
    except Exception as exc:
        dependency_failure("installer_error", exc)
        log_fn(f"{component} error: {exc}")
        return False


@report_dependency(lambda args: args["component"])
def _install_via_protontricks(
    steam_id: str,
    component: str,
    log_fn: Callable[[str], None],
    timeout: int | None = None,
    *,
    prefix_path: Path | None = None,
) -> bool:
    """Install *component* via system protontricks against *steam_id*."""
    dependency_stage("prepare_protontricks", method="protontricks")
    cmd = _get_protontricks_cmd(steam_id)
    if cmd is None:
        dependency_failure("protontricks_unavailable")
        return False
    dependency_steam_runner(steam_id)
    # -q = unattended (forwarded to winetricks inside the prefix) - no
    # regsvr32 popups, silent verb installers.
    cmd = cmd + ["-q", component]
    log_fn(f"Installing {component} via protontricks (this may take a few minutes) …")
    dependency_stage("protontricks_install")
    return _run_component_installer(
        cmd, os.environ.copy(), component, prefix_path, log_fn, timeout)


def _verify_installed_component(component, prefix_path, log_fn):
    from Utils.wine.health import detect_component

    try:
        detected = detect_component(component, Path(prefix_path)) if prefix_path else None
    except (OSError, ValueError) as exc:
        log_fn(f"{component}: could not verify the installed dependency: {exc}")
        detected = None
    dependency_verification(detected)
    if detected is False:
        dependency_failure("verification_failed")
        log_fn(f"{component}: installation completed, but the dependency was not detected in the prefix.")
        return False
    return True


@report_dependency(lambda args: args["verb"])
def install_winetricks_verb(
    game,
    verb: str,
    log_fn: Callable[[str], None] | None = None,
    *,
    timeout: int | None = None,
    strict_prefix: bool = False,
    source: str = "",
) -> bool:
    """Install a generic winetricks *verb* into *game*'s Proton prefix.

    Uses the bundled winetricks with WINEPREFIX first (self-contained - no
    protontricks needed on the system), falling back to system protontricks
    against the game's Steam ID when winetricks fails or no prefix path is
    configured. Success is recorded in the prefix's amethyst_deps.json so
    repeat calls skip instantly. *timeout* is per attempt - pass a large
    value for slow verbs like dotnet48.
    """
    if verb == "dotnet48":
        from Utils.wine.proton import install_dotnet48
        return install_dotnet48(game, log_fn=_safe_log(log_fn))
    _log = _safe_log(log_fn)
    get_prefix = getattr(game, "get_prefix_path", None)
    prefix = get_prefix() if callable(get_prefix) else None
    if prefix is not None and not Path(prefix).is_dir():
        prefix = None
    if strict_prefix and prefix is None:
        dependency_failure("prefix_unavailable")
        _log(f"{verb}: the selected prefix is unavailable.")
        return False

    key = winetricks_verb_dep_key(verb)
    if prefix is not None and is_dep_installed(Path(prefix), key):
        _log(f"{verb} already installed in this prefix - skipping.")
        return True

    def _mark():
        if prefix is not None:
            mark_dep_installed(Path(prefix), key)

    if prefix is not None:
        if _install_via_winetricks(Path(prefix), verb, _log, timeout, game=game):
            _mark()
            return True
        if strict_prefix:
            return False
        _log("Falling back to protontricks …")

    from Utils.launchers.steam import game_steam_id
    steam_id = game_steam_id(game)
    if steam_id and _get_protontricks_cmd(steam_id) is not None:
        if _install_via_protontricks(steam_id, verb, _log, timeout,
                                     prefix_path=prefix):
            _mark()
            return True
        return False

    if prefix is None:
        dependency_failure("prefix_or_runner_unavailable")
        _log(f"{verb}: no prefix path or working protontricks available - cannot install.")
    return False


def _download_verified(url: str, sha256: str, log_fn: Callable[[str], None]) -> bytes | None:
    """Download *url* and return its bytes if the SHA-256 matches, else None."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        from Utils.ca_bundle import get_ssl_context
        with urllib.request.urlopen(req, timeout=60, context=get_ssl_context()) as resp:
            data = resp.read()
    except Exception as exc:
        dependency_failure("download_failed", exc)
        log_fn(f"Download failed for {url}: {exc}")
        return None
    digest = hashlib.sha256(data).hexdigest()
    if digest != sha256:
        dependency_failure("checksum_mismatch")
        log_fn(f"Checksum mismatch for {url} (got {digest}).")
        return None
    return data


def _install_d3dcompiler_47_fxc2(prefix_path: Path, log_fn: Callable[[str], None]) -> bool:
    """Install verified fxc2 DLLs for the prefix's architecture."""
    from Utils.atomic_write import write_atomic
    from Utils.wine.registry import normalize_pfx, prefix_architecture

    prefix_path = normalize_pfx(prefix_path)
    win = prefix_path / "drive_c" / "windows"
    sys32 = win / "system32"
    syswow64 = win / "syswow64"
    if not sys32.is_dir():
        dependency_failure("prefix_unavailable")
        log_fn(f"Prefix has no system32 dir at {sys32}.")
        return False

    arch = prefix_architecture(prefix_path)
    if arch is None:
        dependency_failure("prefix_architecture_unknown")
        log_fn("Cannot determine the prefix architecture from system.reg.")
        return False
    sources = [(sys32, _D3DCOMPILER_47_32_URL, _D3DCOMPILER_47_32_SHA256)] if arch == "win32" else [
        (sys32, _D3DCOMPILER_47_64_URL, _D3DCOMPILER_47_64_SHA256)]
    if arch == "win64" and syswow64.is_dir():
        sources.append((syswow64, _D3DCOMPILER_47_32_URL, _D3DCOMPILER_47_32_SHA256))

    log_fn("Installing d3dcompiler_47 (Mozilla fxc2, Win 8.1 SDK) …")
    dependency_stage("download")
    payloads = []
    for directory, url, digest in sources:
        data = _download_verified(url, digest, log_fn)
        if data is None:
            return False
        payloads.append((directory / "d3dcompiler_47.dll", data))
    dependency_stage("install")
    for path, data in payloads:
        try:
            write_atomic(path, data)
        except OSError as exc:
            dependency_failure("write_failed", exc)
            log_fn(f"Failed to write {path}: {exc}")
            return False

    from Utils.deployment.wine_dll import apply_wine_dll_overrides
    if not apply_wine_dll_overrides(prefix_path, {"d3dcompiler_47": "native"}, log_fn=log_fn):
        dependency_failure("dll_override_failed")
        log_fn("Failed to apply the d3dcompiler_47 native DLL override.")
        return False
    log_fn("d3dcompiler_47 installed (fxc2).")
    return True


@report_dependency("d3dcompiler_47")
def install_d3dcompiler_47(
    steam_id: str,
    log_fn: Callable[[str], None] | None = None,
    prefix_path: "Path | None" = None,
    *,
    strict_prefix: bool = False,
    game=None,
    wizard=None,
    source: str = "",
    report_game=None,
) -> bool:
    """Install d3dcompiler_47 into the game's Proton prefix.

    Prefers dropping the Mozilla fxc2 (Win 8.1 SDK) DLL directly, which supports
    SM5.x extended typed UAV loads (the winetricks verb installs an older DLL
    that fails to compile Community Shaders / ENB with error X3676). Falls back
    to protontricks/winetricks only if the direct install can't run. Records
    success in the prefix's amethyst_deps.json so other wizards can skip it.
    """
    _log = _safe_log(log_fn)
    prefix = Path(prefix_path) if prefix_path else None
    if strict_prefix and (prefix is None or not prefix.is_dir()):
        dependency_failure("prefix_unavailable")
        _log("d3dcompiler_47: the selected prefix is unavailable.")
        return False

    def _mark():
        if prefix and prefix.is_dir():
            mark_dep_installed(prefix, D3D_DEP_KEY)

    if prefix and prefix.is_dir():
        dependency_stage("prepare_fxc2", method="fxc2")
        if _install_d3dcompiler_47_fxc2(prefix, _log):
            dependency_stage("verify")
            if _verify_installed_component("d3dcompiler_47", prefix, _log):
                _mark()
                return True
        _log("fxc2 install failed - falling back to protontricks/winetricks "
             "(note: that DLL may not support Community Shaders / ENB).")

    if not strict_prefix and steam_id and _get_protontricks_cmd(steam_id) is not None:
        if _install_via_protontricks(steam_id, "d3dcompiler_47", _log,
                                     prefix_path=prefix):
            _mark()
            return True
        _log("Falling back to bundled winetricks …")

    if prefix and prefix.is_dir():
        if _install_via_winetricks(prefix, "d3dcompiler_47", _log, game=game):
            _mark()
            return True
        return False

    dependency_failure("prefix_or_runner_unavailable")
    _log("d3dcompiler_47: no prefix path or working protontricks available - cannot install.")
    return False


# --- shared silent-installer runner ----------------------------------------
# Silent in-prefix installers run under ``proton runinprefix``, which never
# returns if wine wedges - the app then sits on a dead progress bar forever
# (GH#333). Cap them: on a healthy prefix these finish in seconds, so two
# minutes is already generous.
PREFIX_INSTALLER_TIMEOUT_S = 120
# Winetricks starts Wine afresh for every DLL it registers, at several seconds
# each. xact registers about 30.
WINETRICKS_TIMEOUT_S = 900
_HEARTBEAT_S = 20


# 0 = success, 1638 = a newer version is installed, 1641/3010 = reboot needed.
# Proton only passes on the low byte, so 1638 arrives as 102.
INSTALLER_OK_CODES = frozenset(
    code for full in (0, 1638, 1641, 3010) for code in (full, full & 0xFF))


def wine_version_conflict(output: str) -> bool:
    """True when Wine refused to start because another version is using the prefix."""
    return "wine client error" in output and "version mismatch" in output


def installer_exit_failure(label: str, output: str, log_fn: Callable[[str], None]) -> None:
    """Record why an installer failed, explaining the cause the user can fix."""
    if wine_version_conflict(output):
        dependency_failure("prefix_in_use")
        log_fn(f"{label}: a different Wine or Proton version is still running in this "
               "prefix. Close the game and any tools using it, then try again.")
    else:
        dependency_failure("installer_exit")


def _kill_installer(proc: "subprocess.Popen") -> None:
    """Kill a wedged installer's whole process group - Proton spawns children."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def run_prefix_installer(
    cmd: list[str],
    env: dict,
    cwd: "str | Path",
    *,
    label: str,
    log_fn: Callable[[str], None] | None = None,
    timeout: int = PREFIX_INSTALLER_TIMEOUT_S,
    proton_script: "Path | str | None" = None,
    compat_data: "Path | str | None" = None,
    cancel=None,
    prepare_prefix: bool = True,
) -> "tuple[int | None, str]":
    """Run a silent in-prefix installer under a hard timeout.

    Returns ``(exit_code, captured_output)``, or ``(None, output)`` when
    *timeout* elapsed - in that case the process group is killed and the
    prefix's wineserver shut down, so a wedged run can't block the next
    attempt. Wine's chatter is captured rather than leaking into the app's
    stdout; callers log the tail when the exit code says something went wrong.
    A heartbeat line every :data:`_HEARTBEAT_S` keeps a slow-but-working
    install from looking dead in the log.

    A prefix that can't run anything yet gets Proton's own setup first, outside
    *timeout*, unless *prepare_prefix* is False.
    """
    _log = _safe_log(log_fn)
    if prepare_prefix and proton_script is not None and compat_data is not None:
        from Utils.wine.prefix import ensure_prefix_ready
        if not ensure_prefix_ready(proton_script, env, log_fn=log_fn, cancel=cancel):
            return None, ""
    dependency_process_context(cmd, env, proton_script)
    proc = subprocess.Popen(
        cmd, env=env, cwd=str(cwd), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", start_new_session=True,
    )
    started = time.monotonic()
    next_beat = started + _HEARTBEAT_S
    rc: "int | None" = None
    output = ""
    while True:
        try:
            output, _ = proc.communicate(timeout=0.2 if cancel is not None else 2)
            rc = proc.returncode
            break
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        if (cancel is not None and cancel.is_set()) or now - started >= timeout:
            break
        if now >= next_beat:
            next_beat = now + _HEARTBEAT_S
            _log(f"{label}: still working ({int(now - started)}s elapsed) …")
    if rc is None:
        reason = "cancelled" if cancel is not None and cancel.is_set() else f"no response after {timeout}s"
        _log(f"{label}: {reason} - aborting and shutting down the prefix's wine processes.")
        _kill_installer(proc)
        try:
            output, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired as exc:
            output = exc.output or ""
        if proton_script is not None and compat_data is not None:
            try:
                from Utils.executables.launch import shutdown_prefix_wineserver
                shutdown_prefix_wineserver(Path(proton_script), Path(compat_data))
            except Exception:
                pass
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    return rc, output[-4000:].strip()


def run_silent_installer(
    proton_script: "Path | str", env: dict, installer: Path, *args: str,
    label: str, log_fn: Callable[[str], None],
) -> "tuple[int | None, str]":
    """Run a Microsoft installer unattended in the prefix *env* points at."""
    from Utils.launchers.steam import proton_run_command
    # runinprefix skips the steam.exe shim, so Steam doesn't show the game as running.
    rc, output = run_prefix_installer(
        proton_run_command(proton_script, "runinprefix", str(installer), *args,
                           "/quiet", "/norestart", env=env, readable_files=(installer,)),
        env, installer.parent, label=label, log_fn=log_fn,
        proton_script=proton_script, compat_data=env.get("STEAM_COMPAT_DATA_PATH"),
    )
    dependency_process(rc, output, PREFIX_INSTALLER_TIMEOUT_S)
    return rc, output


# --- prefix / Proton version mismatch preflight ----------------------------
_PREFIX_VER_RE = re.compile(r'^CURRENT_PREFIX_VERSION\s*=\s*"([^"]+)"', re.M)


def _proton_prefix_version(proton_script: "Path | str") -> "str | None":
    """The ``CURRENT_PREFIX_VERSION`` *proton_script* declares, e.g. '9.0-203'."""
    script = Path(proton_script)
    if script.name in ("wine", "wine64"):
        return None                     # classic lutris-wine: no proton script
    try:
        text = script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = _PREFIX_VER_RE.search(text)
    return m.group(1) if m else None


def _numeric_prefix_version(ver: str) -> "tuple[int, int] | None":
    """``(major, minor)`` of a stock Proton prefix version ('9.0-203' → (9, 0)).

    None for GE-Proton-style versions ('GE-Proton10-33'), which Proton's own
    ``upgrade_pfx`` cannot order either - those skip the mismatch check.
    """
    head, sep, _build = ver.partition("-")
    if not sep or "." not in head:
        return None
    maj, _, minor = head.partition(".")
    try:
        return int(maj), int(minor)
    except ValueError:
        return None


def prefix_downgrade_warning(
    proton_script: "Path | str", compat_data: "Path | str | None",
) -> "str | None":
    """Explain why a silent install would hang here, or None when it's safe.

    ``proton runinprefix`` is dispatched with ``init_session(False)``, and that
    flag is the only thing gating ``setup_prefix()`` - the sole caller of
    ``upgrade_pfx()``. So when a prefix built by a NEWER Proton is driven by an
    OLDER one, the "Removing newer prefix" downgrade Proton normally performs
    on a version change never runs for our silent installers, and the old wine
    executes against the newer build's drive_c and registry. That combination
    hangs forever instead of failing (GH#333: Proton 9.0-4 on a Proton 10
    prefix). Launching the game once under the older Proton does the downgrade.
    """
    if not compat_data:
        return None
    try:
        old_ver = (Path(compat_data) / "version").read_text(
            encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    new_ver = _proton_prefix_version(proton_script)
    if not new_ver or old_ver == new_ver:
        return None
    old = _numeric_prefix_version(old_ver)
    new = _numeric_prefix_version(new_ver)
    if old is None or new is None or new >= old:
        return None
    # Report the major only - Proton's minor is an internal prefix-schema
    # number ("10.1000"), meaningless to users; the raw strings disambiguate.
    return (
        f"this prefix was built by Proton {old[0]} ({old_ver}) but the game is "
        f"set to Proton {new[0]} ({new_ver}). Proton only downgrades a prefix "
        "when the game itself launches, so a silent install here would hang. "
        f"Launch the game once under Proton {new[0]} (or reset the prefix), "
        "then run this again."
    )


_VCREDIST_URL = "https://aka.ms/vc14/vc_redist.x64.exe"
_VCREDIST_CACHE_MAX_AGE = 30 * 24 * 60 * 60


def _vcredist_installer_version(path: Path) -> "tuple[int, int, int, int] | None":
    from Utils.executables.icon import extract_exe_version
    from Utils.wine.health import parse_vcredist_version
    return parse_vcredist_version(extract_exe_version(path))


def _vcredist_cache_needs_refresh(cache_path: Path) -> bool:
    try:
        age = time.time() - cache_path.stat().st_mtime
    except OSError:
        return True
    from Utils.wine.health import VCREDIST_MIN_VERSION
    version = _vcredist_installer_version(cache_path)
    if version is not None:
        dependency_stage("download", version=".".join(map(str, version)))
    return version is None or version < VCREDIST_MIN_VERSION or age > _VCREDIST_CACHE_MAX_AGE


def _download_vcredist(cache_path: Path, log_fn: Callable[[str], None]) -> None:
    from Utils.ca_bundle import download_file
    from Utils.wine.health import VCREDIST_MIN_VERSION

    pending = cache_path.with_name(cache_path.stem + ".download" + cache_path.suffix)
    try:
        download_file(_VCREDIST_URL, pending)
        version = _vcredist_installer_version(pending)
        if version is None or version < VCREDIST_MIN_VERSION:
            dependency_failure("invalid_installer_version")
            raise RuntimeError("downloaded VC++ Redistributable has an invalid version")
        pending.replace(cache_path)
        dependency_stage("download", version=".".join(map(str, version)))
        log_fn("Download complete (version " + ".".join(map(str, version)) + ").")
    finally:
        try:
            pending.unlink()
        except OSError:
            pass


def build_proton_env_for_game(game, *, read_only=False) -> "tuple[Path, dict] | tuple[None, None]":
    """Resolve the Proton script + environment for running an installer in a
    game's prefix, mirroring the Proton Tools menu (gui.dialogs._get_proton_env).

    Returns (proton_script, env) on success or (None, None) when no usable
    Proton install / prefix can be found. The env is suitable for
    ``python3 <proton_script> run <installer.exe> …``.
    ``read_only`` skips registry edits and Bottles setup.
    """
    from Utils.launchers.steam import (
        find_any_installed_proton,
        find_proton_for_game,
        find_steam_root_for_proton_script,
        game_steam_id,
    )

    get_prefix = getattr(game, "get_prefix_path", None)
    prefix_path = get_prefix() if callable(get_prefix) else None
    if prefix_path is None or not prefix_path.is_dir():
        return None, None

    # winecfg's "Show dot files", matching the other prefix-env resolvers so
    # installers run from here get file dialogs that can see the manager's
    # dot-dirs. Applied before anything is launched into the prefix.
    if not read_only:
        from Utils.deployment.wine_dll import set_show_dot_files
        set_show_dot_files(prefix_path)

    # Classic lutris-wine prefixes run the installer with the Lutris runner's
    # own wine binary (proton_run_command handles the wine-binary form).
    from Utils.wine.proton import _resolve_lutris_wine_env
    wine_bin, wenv = _resolve_lutris_wine_env(prefix_path)
    if wine_bin is not None:
        return wine_bin, wenv

    from Utils.launchers.bottles import is_bottles_prefix
    if is_bottles_prefix(prefix_path):
        from Utils.wine.proton import resolve_proton_env
        return resolve_proton_env(game, allow_fallback=False, read_only=read_only)

    steam_id = game_steam_id(game)
    proton_script = find_proton_for_game(steam_id) if steam_id else None

    from Utils.wine.prefix import read_prefix_runner as _read_prefix_runner, \
        resolve_compat_data as _resolve_compat_data
    compat_data = _resolve_compat_data(prefix_path)

    if proton_script is None:
        try:
            from Utils.launchers.heroic import find_heroic_proton_for_prefix
            proton_script = find_heroic_proton_for_prefix(prefix_path)
        except Exception:
            proton_script = None

    if proton_script is None:
        try:
            from Utils.launchers.lutris import find_lutris_proton_name_for_prefix
            lutris_runner = find_lutris_proton_name_for_prefix(prefix_path)
        except Exception:
            lutris_runner = None
        if lutris_runner:
            proton_script = find_any_installed_proton(lutris_runner)

    if proton_script is None:
        try:
            from Utils.launchers.faugus import find_faugus_proton_for_prefix
            proton_script = find_faugus_proton_for_prefix(prefix_path)
        except Exception:
            proton_script = None

    if proton_script is None:
        proton_script = find_any_installed_proton(_read_prefix_runner(compat_data))
        if proton_script is None:
            return None, None

    steam_root = find_steam_root_for_proton_script(proton_script)
    if steam_root is None:
        return None, None

    env = strip_appimage_env(os.environ.copy())
    env["STEAM_COMPAT_DATA_PATH"] = str(compat_data)
    env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(steam_root)
    game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
    if game_path:
        env["STEAM_COMPAT_INSTALL_PATH"] = str(game_path)
    if steam_id:
        env.setdefault("SteamAppId", steam_id)
        env.setdefault("SteamGameId", steam_id)
    return proton_script, env


@report_dependency("vcredist")
def install_vcredist(
    proton_script: "Path",
    env: dict,
    log_fn: Callable[[str], None] | None = None,
    prefix_path: "Path | None" = None,
    *,
    game=None,
    wizard=None,
    source: str = "",
) -> bool:
    """Install the VC++ Redistributable silently into the prefix via Proton.

    Downloads (and caches) Microsoft's official ``vc_redist.x64.exe`` and runs
    it with ``/install /quiet /norestart`` through ``proton runinprefix`` - the
    exact mechanism the Proton Tools menu uses (runinprefix skips the steam.exe
    shim, so the silent install doesn't show the game as "Running" in Steam).
    Records success in the prefix's amethyst_deps.json so other callers can
    skip a re-install.
    """
    _log = _safe_log(log_fn)
    from Utils.config_paths import get_vcredist_cache_path
    dependency_stage("preflight", method="silent_installer", version="14")

    # Flatpak without the Compat.i386 extension: wine would die with the
    # cryptic "/lib/ld-linux.so.2: could not open" - fail with the fix instead.
    from Utils.flatpak.i386 import preflight_i386_error
    i386_err = preflight_i386_error(proton_script)
    if i386_err:
        _log(f"VC++ Redistributable: {i386_err}")
        dependency_failure("missing_i386_runtime")
        return False

    # Older Proton driving a newer prefix hangs under runinprefix - refuse with
    # the fix instead of sitting on a dead progress bar (GH#333).
    compat_data = env.get("STEAM_COMPAT_DATA_PATH")
    stale_prefix = prefix_downgrade_warning(proton_script, compat_data)
    if stale_prefix:
        _log(f"VC++ Redistributable: {stale_prefix}")
        dependency_failure("prefix_downgrade_required")
        return False

    dependency_stage("download")
    cache_path = get_vcredist_cache_path()
    try:
        refresh_cache = _vcredist_cache_needs_refresh(cache_path)
        if refresh_cache:
            _log("Downloading the latest VC++ Redistributable …")
            try:
                _download_vcredist(cache_path, _log)
            except Exception:
                if not cache_path.is_file():
                    raise
                from Utils.wine.health import VCREDIST_MIN_VERSION
                cached = _vcredist_installer_version(cache_path)
                if cached is None or cached < VCREDIST_MIN_VERSION:
                    raise
                dependency_stage("download", version=".".join(map(str, cached)))
                _log("Download failed; using the compatible cached installer.")
        else:
            _log("Using cached VC++ Redistributable installer.")
        _log("Installing VC++ Redistributable in game prefix (silent) - please wait …")
        dependency_stage("install")
        rc, output = run_silent_installer(
            proton_script, env, cache_path, "/install",
            label="VC++ Redistributable", log_fn=_log)
        if rc is None:
            return False                # run_prefix_installer logged the abort
        if rc in INSTALLER_OK_CODES:
            dependency_stage("verify")
            dependency_verification(None)
            if prefix_path and Path(prefix_path).is_dir():
                from Utils.wine.health import (
                    detect_vcredist, registered_vcredist_installer, vcredist_x64_version)
                detected = detect_vcredist(Path(prefix_path))
                if detected is False:
                    # Proton can put its own DLLs back over the installed ones.
                    # /install then sees nothing to do; only /repair restores them,
                    # and only when run from the version that is registered.
                    _log("VC++ Redistributable files are still missing after "
                         "the install - repairing …")
                    dependency_stage("repair")
                    rc, output = run_silent_installer(
                        proton_script, env,
                        registered_vcredist_installer(Path(prefix_path)) or cache_path,
                        "/repair", label="VC++ Redistributable repair", log_fn=_log)
                    if rc is None:
                        return False
                    dependency_stage("verify")
                    detected = detect_vcredist(Path(prefix_path))
                dependency_verification(detected)
                if detected is not True:
                    dependency_failure("verification_failed")
                    version = vcredist_x64_version(Path(prefix_path))
                    detail = ".".join(map(str, version)) if version else "unknown"
                    _log("VC++ Redistributable installer completed, but the "
                         f"required x64 runtime was not verified (version {detail}).")
                    return False
                mark_dep_installed(Path(prefix_path), VCREDIST_DEP_KEY)
            _log(f"VC++ Redistributable installed (exit {rc}).")
            return True
        _log(f"VC++ Redistributable installer exited with code {rc}.")
        installer_exit_failure("VC++ Redistributable", output, _log)
        if output:
            _log(f"VC++ Redistributable output:\n{output}")
        return False
    except Exception as exc:
        _log(f"VC++ Redistributable install error: {exc}")
        dependency_failure("", exc)
        return False
