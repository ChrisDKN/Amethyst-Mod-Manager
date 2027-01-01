from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from Utils.environment.appimage import strip_appimage_vars
from Utils.environment.sandbox import in_flatpak


_ABI_ERROR = re.compile(r"version\s+[`'\"]?(?:GLIBC|GLIBCXX|CXXABI)_[\w.]+[`'\"]?\s+not found")


class NativeToolError(ValueError):
    pass


@dataclass(frozen=True)
class NativeToolLaunch:
    command: list[str]
    env: dict[str, str] | None = None


def _appimage_loader() -> Path | None:
    appdir_text = os.environ.get("APPDIR")
    if not appdir_text:
        return None
    try:
        appdir = Path(appdir_text).resolve()
        if not Path(__file__).resolve().is_relative_to(appdir):
            return None
        libdir = (appdir / "lib").resolve()
    except (OSError, RuntimeError):
        return None
    name = {
        "x86_64": "ld-linux-x86-64.so.2",
        "aarch64": "ld-linux-aarch64.so.1",
    }.get(platform.machine())
    if name is None:
        return None
    loader = libdir / name
    if libdir.is_relative_to(appdir) and loader.is_file() and (libdir / "libc.so.6").is_file():
        return loader
    return None


def _startup_error(launch: NativeToolLaunch, args: list[str], cwd: Path, cancel) -> str | None:
    if cancel is not None and cancel.is_set():
        raise InterruptedError("Native tool startup check cancelled.")
    try:
        result = subprocess.run(
            [*launch.command, *args], cwd=cwd, env=launch.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Native tool startup check cancelled.") from exc
        return str(exc)
    if cancel is not None and cancel.is_set():
        raise InterruptedError("Native tool startup check cancelled.")
    if result.returncode:
        return f"Exited with code {result.returncode}.\n{result.stdout.strip()}".rstrip()
    return None


def _host_command(command: list[str], cwd: Path) -> list[str]:
    return ["flatpak-spawn", "--host", "--watch-bus", f"--directory={cwd}", *command]


def resolve_native_tool(exe: Path, probe_args: list[str], *, cwd: Path | None = None,
                        wrap: Callable[[list[str], Path | None], list[str]] | None = None,
                        host=False, log_fn=None, cancel=None) -> NativeToolLaunch:
    exe = exe.absolute()
    cwd = (cwd or exe.parent).absolute()
    command = [str(exe)]
    if wrap is not None:
        command = wrap(command, None)
    elif host and in_flatpak():
        command = _host_command(command, cwd)
    launch = NativeToolLaunch(command)
    error = _startup_error(launch, probe_args, cwd, cancel)
    if error is None:
        return launch
    if not _ABI_ERROR.search(error):
        raise NativeToolError(f"{exe.name} could not start.\n{error}")

    loader = _appimage_loader()
    fallback = None
    if loader is not None:
        runtime = "AppImage libraries"
        command = [str(loader), "--library-path", str(loader.parent), str(exe)]
        fallback = NativeToolLaunch(
            wrap(command, loader.parent) if wrap else command,
            strip_appimage_vars(os.environ),
        )
    elif wrap is None and not host and in_flatpak() and shutil.which("flatpak-spawn"):
        runtime = "host runtime"
        fallback = NativeToolLaunch(_host_command([str(exe)], cwd))
    if fallback is not None:
        if log_fn:
            log_fn(f"{exe.name} requires a different library version. Trying {runtime}.\n{error}")
        fallback_error = _startup_error(fallback, probe_args, cwd, cancel)
        if fallback_error is None:
            if log_fn:
                log_fn(f"{exe.name} will run using {runtime}.")
            return fallback
        error += f"\n{runtime}:\n{fallback_error}"

    raise NativeToolError(
        f"{exe.name} requires a compatible Linux library version. "
        f"Install a compatible build of the tool and retry.\n{error}"
    )
