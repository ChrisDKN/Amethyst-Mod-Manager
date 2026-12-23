from __future__ import annotations

import fcntl
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path, PurePosixPath

from Utils.app_log import safe_log
from Utils.ca_bundle import get_ssl_context
from Utils.config_paths import get_tools_dir

REVISION = "a79c48b75f1ffaaf623dc73a625211bf98ff0504"
VERSION = "1.0.6"
_BASE_URL = "https://raw.githubusercontent.com/ChrisDKN/Amethyst-Mod-Manager/Resources/Tools/TombRaider"
_PACKAGES = {
    "linux-x64": (34174546, "39f0a6a290643496033e610627a2ca5a1ebd50cfb5ea65522fee34acfd67fd89"),
    "linux-arm64": (32404006, "a4216e1d0b833e49dce326492e57aebe7c8e3e19a29a4998bbf25bbf05eac52d"),
}
_FILES = {
    "amethyst-trreboot", "TR2013_PC_Release.list.gz", "ROTR_PC_Release.list.gz",
    "SOTR_PC_Release.list.gz", "LICENSE.TrRebootModTools", "LICENSE.dotnet",
    "ThirdPartyNotices.dotnet",
}


def _rid() -> str:
    rid = {"x86_64": "linux-x64", "aarch64": "linux-arm64"}.get(platform.machine())
    if rid is None:
        raise RuntimeError("The Tomb Raider archive helper supports x86-64 and ARM64 Linux.")
    return rid


def _override() -> Path | None:
    value = os.environ.get("AMM_TRREBOOT_HELPER")
    if not value:
        return None
    path = Path(value).expanduser().resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise RuntimeError(f"Tomb Raider helper override is unavailable: {path}")
    return path


def _target(rid: str) -> Path:
    return get_tools_dir() / "trreboot" / VERSION / rid


def _installed(target: Path, digest: str, *, verify=False) -> Path | None:
    try:
        marker = target / "installed.json"
        if target.is_symlink() or marker.is_symlink():
            return None
        state = json.loads(marker.read_text())
        files = state["files"]
        if state["sha256"] != digest or not isinstance(files, dict) or set(files) != _FILES:
            return None
        for name, info in files.items():
            path = target / name
            if path.is_symlink() or not path.is_file() or path.stat().st_size != info["size"]:
                return None
            if verify:
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != info["sha256"]:
                        return None
        helper = target / "amethyst-trreboot"
        return helper if os.access(helper, os.X_OK) else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def helper_path(*, download=False, log_fn=None) -> Path:
    override = _override()
    if override is not None:
        return override
    rid = _rid()
    helper = _installed(_target(rid), _PACKAGES[rid][1])
    if helper is None:
        if download:
            return ensure_helper(log_fn=log_fn)
        raise RuntimeError("The Tomb Raider archive helper is missing. Save the game configuration or Deploy to download it.")
    return helper


def is_installed() -> bool:
    """Whether a usable helper is present, without downloading one."""
    try:
        return helper_path().is_file()
    except RuntimeError:
        return False


def helper_argv(helper: Path) -> list[str]:
    command = [str(helper)]
    if not Path("/.flatpak-info").exists():
        try:
            if platform.freedesktop_os_release().get("ID") in {"nixos", "glfos"}:
                from Utils.launchers.host import find_host_program
                steam_run = find_host_program("steam-run")
                if steam_run:
                    command.insert(0, steam_run)
        except OSError:
            pass
    return command


def _download(url: str, dest: Path, size: int, expected: str, progress_fn) -> None:
    digest = hashlib.sha256()
    downloaded = 0
    request = urllib.request.Request(url, headers={"User-Agent": "Amethyst-Mod-Manager"})
    with urllib.request.urlopen(request, timeout=60, context=get_ssl_context()) as response, dest.open("wb") as output:
        while chunk := response.read(1024 * 256):
            downloaded += len(chunk)
            if downloaded > size:
                raise RuntimeError("Tomb Raider helper download exceeds its expected size.")
            digest.update(chunk)
            output.write(chunk)
            if progress_fn:
                progress_fn(downloaded, size, "Downloading Tomb Raider archive helper…")
    if downloaded != size or digest.hexdigest() != expected:
        raise RuntimeError("Tomb Raider helper download failed its integrity check.")


def _extract(archive: Path, payload: Path) -> dict[str, dict]:
    files = {}
    total = 0
    with tarfile.open(archive, "r:gz") as source:
        for member in source:
            name = PurePosixPath(member.name).as_posix()
            if name == "." and member.isdir():
                continue
            if name not in _FILES or name in files or not member.isfile():
                raise RuntimeError(f"Unexpected Tomb Raider helper package member: {member.name}")
            total += member.size
            if member.size <= 0 or total > 128 * 1024 * 1024:
                raise RuntimeError("Tomb Raider helper package exceeds its expected size.")
            with source.extractfile(member) as stream, (payload / name).open("xb") as output:
                shutil.copyfileobj(stream, output)
            (payload / name).chmod(0o755 if name == "amethyst-trreboot" else 0o644)
            path = payload / name
            with path.open("rb") as stream:
                files[name] = {"size": member.size, "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}
    if set(files) != _FILES:
        raise RuntimeError("Tomb Raider helper package is incomplete.")
    return files


def ensure_helper(log_fn=None, progress_fn=None) -> Path:
    override = _override()
    if override is not None:
        return override
    log = safe_log(log_fn)
    rid = _rid()
    size, digest = _PACKAGES[rid]
    target = _target(rid)
    if (helper := _installed(target, digest, verify=True)) is not None:
        return helper
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / ".install.lock"
    with os.fdopen(os.open(lock_path, os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600), "rb+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (helper := _installed(target, digest, verify=True)) is not None:
            return helper
        log(f"Downloading Tomb Raider archive helper {VERSION} ({size / 1024**2:.0f} MiB)…")
        with tempfile.TemporaryDirectory(prefix=".download-", dir=target.parent) as directory:
            temporary = Path(directory)
            archive = temporary / "helper.tar.gz"
            payload = temporary / "payload"
            payload.mkdir()
            try:
                _download(f"{_BASE_URL}/{VERSION}/{rid}.tar.gz", archive, size, digest, progress_fn)
                files = _extract(archive, payload)
                if progress_fn:
                    progress_fn(0, 0, "Checking Tomb Raider archive helper…")
                result = subprocess.run([*helper_argv(payload / "amethyst-trreboot"), "version"],
                                        capture_output=True, text=True, check=True, timeout=30)
                version = json.loads(result.stdout)
                if version.get("protocol") != 1 or version.get("upstream") != REVISION:
                    raise RuntimeError("The Tomb Raider archive helper has an incompatible version.")
                (payload / "installed.json").write_text(json.dumps({"sha256": digest, "files": files}))
                # Publish the complete, verified directory in one rename.
                previous = temporary / "previous"
                if os.path.lexists(target):
                    target.rename(previous)
                try:
                    payload.rename(target)
                except OSError:
                    if os.path.lexists(previous):
                        previous.rename(target)
                    raise
            except Exception as exc:
                raise RuntimeError(f"Could not install the Tomb Raider archive helper: {exc}. Retry game setup or Deploy.") from exc
        log("Tomb Raider archive helper installed.")
        return target / "amethyst-trreboot"
