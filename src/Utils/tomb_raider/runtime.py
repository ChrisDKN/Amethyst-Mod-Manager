from __future__ import annotations

import contextlib
import errno
import fcntl
import functools
import hashlib
import json
import os
import re
import selectors
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from Utils.atomic_write import write_atomic_text
from Utils.deployment.shared import (DeploymentValidationError, RestoreIncompleteError,
                                     _do_link, _resolve_root_path)
from Utils.deployment.vortex import FLAG_VORTEX_ROUTE
from Utils.filegraph.constants import (FLAG_INTERNAL_RESOURCE_CONFLICT,
                                      FLAG_RESOURCE_SCAN_FAILED, OVERWRITE_NAME)
from Utils.filegraph.models import FileGraphCancelled
from Utils.tomb_raider.helper import REVISION, helper_argv, helper_path

INPUT_TARGET = "tomb_raider_input"
# Bump only when a helper release changes what resourceusage.bin contains.
USAGE_CACHE_REVISION = 1
STATE_DIR = "trreboot-deployment"
PREBUILT_STATE_DIR = "trreboot-prebuilt-deployment"
ARCHIVE_SUFFIXES = (".tiger", ".nfo", ".nfo.disabled", ".specmasks.toc")


def _timing(log_fn, label, started):
    now = time.perf_counter()
    if log_fn:
        log_fn(f"[TR-DEPLOY-TIMING] {label}: {now - started:.3f}s")
    return now


def is_archive(path: str) -> bool:
    return path.lower().endswith(ARCHIVE_SUFFIXES)


def validate_resource_formats(game, paths) -> None:
    expected = {"Tr2013": "9", "Rise": "10", "Shadow": "11"}[game.tr_game]
    for path in paths:
        match = re.search(r"\.tr(9|10|11)[a-z]+$", path, re.IGNORECASE)
        if match and match.group(1) != expected:
            raise RuntimeError(f"Resource {path} is for a different Tomb Raider game.")



def _relative(value: str) -> Path:
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts or "\\" in value or path == Path("."):
        raise RestoreIncompleteError(f"Unsafe Tomb Raider file path: {value}")
    return path


def _destination(root: Path, relative: str) -> Path:
    path = root / _relative(relative)
    if not path.parent.resolve().is_relative_to(root.resolve()):
        raise RestoreIncompleteError(f"Tomb Raider file escapes the game folder: {relative}")
    return path


def _state_dir(game, name=STATE_DIR) -> Path:
    context = game.get_deployment_context()
    state_root = (context.get("staging_root") or {}).get("path")
    return Path(state_root or game.get_profile_root()) / name


def _read_state(directory: Path) -> dict | None:
    path = directory / "state.json"
    if directory.is_symlink() or path.is_symlink():
        raise RestoreIncompleteError(f"Unsafe Tomb Raider recovery directory: {directory}")
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text())
        if value["version"] != 1 or not isinstance(value["files"], list):
            raise ValueError("unsupported journal format")
        seen = set()
        for entry in value["files"]:
            relative = _relative(entry["path"])
            temporary = _relative(entry["temporary"])
            if (temporary.parent != relative.parent
                    or not temporary.name.startswith(".amethyst-tr-")
                    or not temporary.name.endswith(".tmp")):
                raise ValueError("unsafe temporary file")
            if not is_archive(entry["path"]) or relative in seen:
                raise ValueError("unexpected or duplicate journal path")
            if any(signature is not None and not isinstance(signature, str)
                   for signature in (entry["original"], entry["generated"])):
                raise ValueError("invalid archive identity")
            seen.add(relative)
        return value
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RestoreIncompleteError(f"Cannot read Tomb Raider recovery journal: {exc}") from exc


def _archive_files(root: Path) -> dict[str, Path]:
    files = {}
    for directory, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if not name.startswith(".")]
        for name in names:
            if is_archive(name):
                path = Path(directory) / name
                if path.is_file():
                    files[path.relative_to(root).as_posix()] = path
    return files


def _baseline(game, root: Path, *, include_prebuilt=False) -> dict[str, Path]:
    files = _archive_files(root)
    directories = [_state_dir(game)]
    if not include_prebuilt:
        directories.append(_state_dir(game, PREBUILT_STATE_DIR))
    for state_dir in directories:
        state = _read_state(state_dir)
        if not state or state["root"] != str(root) or state.get("phase") == "backing_up":
            continue
        for entry in state["files"]:
            relative = entry["path"]
            if entry["original"] is None:
                files.pop(relative, None)
            else:
                backup = _destination(state_dir / "originals", relative)
                if not backup.exists() and not backup.is_symlink():
                    if _signature(root / relative) == entry["original"]:
                        continue
                    raise RestoreIncompleteError(f"Missing archive backup: {backup}")
                # Relative symlinks were backed up as links. Resolve against the
                # original parent when the backup is used as an input.
                if backup.is_symlink():
                    backup = (root / relative).parent / os.readlink(backup)
                files[relative] = backup
    return files


def _inspection_files(game, root: Path, prebuilt) -> dict[str, Path]:
    files = _baseline(game, root)
    spelling = {relative.lower(): relative for relative in files}
    case_cache = {}
    for relative, source in (prebuilt or {}).items():
        destination = spelling.get(relative.lower())
        if destination is None:
            destination = _prebuilt_destination(root, relative, case_cache).relative_to(root).as_posix()
        files[destination] = source
    return files


def _copy(source: Path, destination: Path, *, follow_symlinks: bool = True) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not follow_symlinks and source.is_symlink():
        shutil.copy2(source, destination, follow_symlinks=False)
        return
    with source.open("rb") as src, destination.open("wb") as dst:
        try:
            fcntl.ioctl(dst.fileno(), 0x40049409, src.fileno())  # FICLONE
        except OSError:
            dst.seek(0)
            dst.truncate()
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        dst.flush()
        os.fsync(dst.fileno())
    shutil.copystat(source, destination)


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@functools.lru_cache(maxsize=128)
def prebuilt_digest(path: Path, _size: int, _mtime_ns: int, _ctime_ns: int) -> str:
    return _digest(path)


def _signature(path: Path) -> str | None:
    if path.is_symlink():
        return "link:" + os.readlink(path)
    if path.is_file():
        return "file:" + _digest(path)
    if path.exists():
        raise RestoreIncompleteError(f"Expected an archive file at {path}")
    return None


def _replace(source: Path, dest: Path, temporary: Path, *, follow_symlinks: bool = True,
             consume_source: bool = False) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if consume_source and source.stat().st_dev == dest.parent.stat().st_dev:
        with source.open("rb") as stream:
            os.fsync(stream.fileno())
        try:
            os.replace(source, dest)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
        else:
            return True
    try:
        temporary.unlink(missing_ok=True)
        _copy(source, temporary, follow_symlinks=follow_symlinks)
        os.replace(temporary, dest)
    finally:
        temporary.unlink(missing_ok=True)
    return False


def _usage_cache_key(root: Path, files: dict[str, Path], language: str, baseline_key: str = "") -> str:
    """Key the slow usage cache on the archives alone, so helper updates keep it."""
    return _fingerprint(root, files, None, language, baseline_key)


def _fingerprint(root: Path, files: dict[str, Path], helper: Path | None, language: str,
                 baseline_key: str = "") -> str:
    digest = hashlib.sha256()
    if helper is None:
        identity = f"usage-cache-{USAGE_CACHE_REVISION}"
    else:
        stat = helper.stat()
        identity = f"{stat.st_size}\0{stat.st_mtime_ns}"
    digest.update(f"{REVISION}\0{root}\0{language}\0{identity}".encode())
    if baseline_key:
        digest.update(baseline_key.encode() + b"\0")
    for relative, path in sorted(files.items()):
        stat = path.stat()
        digest.update(os.fsencode(relative))
        digest.update(f"\0{stat.st_size}\0{stat.st_mtime_ns}\0".encode())
    return digest.hexdigest()


def _language(game, files: dict[str, Path]) -> str:
    if game.tr_game != "Tr2013":
        return ""
    # If a Japanese patch is already managed by the upstream tool, its
    # original backup identifies the correct archive independently of locale.
    names = {Path(name).name.lower() for name in files}
    from Utils.launchers.steam import installed_game_language
    language = installed_game_language(game.get_game_path())
    if language == "japanese" and "jcontent.000.tiger" in names:
        return "ja-JP"
    if language is not None and "patch2.000.tiger" in names:
        return ""
    if "bigfile._orig.jcontent.000.tiger" in names:
        return "ja-JP"
    if "jcontent.000.tiger" in names and "patch2.000.tiger" not in names:
        return "ja-JP"
    return ""


def _mutable_archive(relative: str, mod_prefixes: set[str]) -> bool:
    name = Path(relative).name.lower()
    return (not name.endswith(".tiger")
            or name.startswith(("bigfile._mod.", "patch2.", "jcontent."))
            or any(name.startswith(prefix) for prefix in mod_prefixes))


def _prepare_workspace(files: dict[str, Path], workspace: Path, *, build: bool,
                       language: str, timing_log=None) -> dict[str, str]:
    mod_prefixes = set()
    for relative, source in files.items():
        name = Path(relative).name.lower()
        if name.endswith((".nfo", ".nfo.disabled")):
            if any(line.startswith("custom mod:") for line in source.read_text(errors="replace").splitlines()):
                mod_prefixes.add(name.split(".nfo")[0].split(".000")[0] + ".")
    before = {}
    copied_bytes = 0
    copy_time = hash_time = 0.0
    for relative, source in files.items():
        dest = _destination(workspace, relative)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if build and _mutable_archive(relative, mod_prefixes):
            started = time.perf_counter()
            _copy(source, dest)
            copy_time += time.perf_counter() - started
            started = time.perf_counter()
            before[relative] = _digest(dest)
            hash_time += time.perf_counter() - started
            if timing_log:
                copied_bytes += dest.stat().st_size
        else:
            dest.symlink_to(source.resolve(strict=True))
    if not build:
        target = "jcontent.000.tiger" if language == "ja-JP" else "patch2.000.tiger"
        original = workspace / ("bigfile._orig." + target)
        if (workspace / target).is_file() and not original.exists():
            prefix = target.removesuffix("000.tiger")
            for path in workspace.glob(prefix + "[0-9][0-9][0-9].tiger"):
                (workspace / ("bigfile._orig." + path.name)).symlink_to(path.resolve())
    if timing_log:
        timing_log(f"[TR-DEPLOY-TIMING] Copied {len(before)} mutable archives "
                   f"({copied_bytes / 1024**2:.1f} MiB): {copy_time:.3f}s; "
                   f"hashed: {hash_time:.3f}s; linked {len(files) - len(before)} read-only archives.")
    return before


def _check_cancel(cancel) -> None:
    fn = getattr(cancel, "is_cancelled", None)
    if (fn() if callable(fn) else getattr(cancel, "cancelled", False)):
        raise FileGraphCancelled("Tomb Raider archive inspection cancelled")


def _run_helper(helper: Path, command: str, request: dict, *, log_fn=None,
                progress_fn=None, cancel=None, lock_fd=None) -> dict:
    result = None
    failure = None
    labels = {mod["name"]: mod.get("display_name", mod["name"]) for mod in request["mods"]}
    message = "Inspecting Tomb Raider resources" if command == "inspect" else "Building Tomb Raider archives"
    started = last_report = time.monotonic()
    timing_started = time.perf_counter()
    timing_label = "Helper startup"
    percent = 0
    if log_fn:
        log_fn(f"Tomb Raider: starting {command} helper for {len(labels)} mod(s).")

    def display(text):
        for identifier, label in labels.items():
            text = text.replace(identifier, label)
        return text

    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen([*helper_argv(helper), command], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=errors,
                                pass_fds=(lock_fd,) if lock_fd is not None else ())
        try:
            proc.stdin.write(json.dumps(request).encode())
            proc.stdin.close()
            buffer = b""
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    _check_cancel(cancel)
                    now = time.monotonic()
                    if log_fn and now - last_report >= 10:
                        progress = f" ({percent}%)" if percent else ""
                        log_fn(f"Tomb Raider: {message}{progress} - still working after {now - started:.0f}s.")
                        last_report = now
                    if not selector.select(0.2):
                        continue
                    data = os.read(proc.stdout.fileno(), 65536)
                    if not data:
                        break
                    buffer += data
                    lines = buffer.split(b"\n")
                    buffer = lines.pop()
                    for line in lines:
                        if not line.strip():
                            continue
                        event = json.loads(line)
                        kind = event.get("kind")
                        if kind == "progress":
                            percent = round(event.get("progress", 0) * 100)
                            status = event.get("message")
                            if status:
                                message = display(status)
                                if command == "build":
                                    timing_started = _timing(log_fn, timing_label, timing_started)
                                    timing_label = message.rstrip(".")
                                if log_fn:
                                    log_fn(f"Tomb Raider: {message}")
                                last_report = time.monotonic()
                            if progress_fn:
                                if command == "build" and "overall_progress" in event:
                                    overall = event["overall_progress"]
                                    mod_number = event.get("mod_number", 0)
                                    total_mods = event.get("total_mods", 0)
                                    label = f"Mod {mod_number}/{total_mods}: {message}" if mod_number else message
                                    if overall is None:
                                        progress_fn(0, 0, label)
                                    else:
                                        progress_fn(round(overall * 95), 100, label)
                                else:
                                    progress_fn(percent, 100, message)
                        elif kind == "result":
                            result = event
                        elif kind == "error":
                            failure = display(event.get("message") or "")
            if proc.wait() or result is None:
                errors.seek(0)
                detail = errors.read().decode(errors="replace").strip()
                if detail and log_fn:
                    log_fn(detail)
                raise RuntimeError(f"Tomb Raider archive helper failed: {failure or detail or 'no result'}")
            if command == "build":
                _timing(log_fn, timing_label, timing_started)
            if log_fn:
                log_fn(f"Tomb Raider: {command} helper completed in {time.monotonic() - started:.1f}s.")
            return result
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            proc.stdout.close()


def _stage_inputs(directory: Path, groups: list[tuple[str, Path, list[tuple[str, str]]]], existing: set[str]) -> list[dict]:
    mods = []
    for name, root, files in groups:
        if not files:
            continue
        display_name = name
        identity = hashlib.sha256(os.fsencode(name)).hexdigest()[:24]
        name = "amm_" + identity
        suffix = 1
        while any(f"bigfile._mod.{name}." in path for path in existing):
            name = f"amm_{identity}_{suffix}"
            suffix += 1
        target = directory / name
        target.mkdir(parents=True)
        for source, relative in files:
            source_path = root / _relative(source)
            if not source_path.is_file() or source_path.is_symlink() or not source_path.resolve().is_relative_to(root.resolve()):
                raise RuntimeError(f"Missing or unsafe Tomb Raider mod file: {source_path}")
            if is_archive(relative):
                raise RuntimeError(f"{display_name}: prebuilt TIGER archives cannot be installed as resources")
            dest = _destination(target, relative)
            if dest.exists():
                raise RuntimeError(f"{display_name}: duplicate mod file {relative}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(source_path.resolve())
        mods.append({"name": target.name, "display_name": display_name, "path": str(target)})
    return mods


@contextlib.contextmanager
def _workspace_lock(owner: Path, *, exclusive: bool, cancel=None, log_fn=None):
    owner.mkdir(parents=True, exist_ok=True)
    path = owner / ".trreboot.lock"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb+") as lock:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        wait_started = time.monotonic()
        next_report = wait_started
        while True:
            _check_cancel(cancel)
            try:
                fcntl.flock(lock, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                now = time.monotonic()
                if log_fn and now >= next_report:
                    log_fn(f"Tomb Raider: waiting for the archive workspace lock ({now - wait_started:.0f}s).")
                    next_report = now + 10
                time.sleep(0.2)
        if exclusive:
            for old in owner.glob(".trreboot-build-*"):
                if old.is_dir() and not old.is_symlink() and (old / ".amethyst-workspace").is_file():
                    shutil.rmtree(old)
        yield lock.fileno()


@contextlib.contextmanager
def _workspace(game, groups, *, build=False, cancel=None, log_fn=None, view_root=None,
               prebuilt=None, baseline_key=""):
    validate_resource_formats(game, (relative for _, _, paths in groups for _, relative in paths))
    root = game.get_game_path()
    if root is None or not root.is_dir():
        raise RuntimeError("Configure the Windows game installation before inspecting Tomb Raider resources.")
    root = root.resolve()
    helper = helper_path(download=True, log_fn=log_fn)
    owner = game.get_profile_root()
    timing_log = log_fn if build else None
    phase_started = time.perf_counter()
    with _workspace_lock(owner, exclusive=build, cancel=cancel, log_fn=log_fn) as lock_fd:
        phase_started = _timing(timing_log, "Acquire archive workspace lock and clean old workspaces", phase_started)
        started = time.monotonic()
        if log_fn:
            log_fn("Tomb Raider: locating original game archives.")
        if view_root is not None:
            files = _archive_files(view_root)
        elif build:
            files = _baseline(game, root, include_prebuilt=True)
        else:
            files = _inspection_files(game, root, prebuilt)
        if not files:
            raise RuntimeError("No Windows TIGER archives found. Select the Windows game edition in your launcher.")
        language = _language(game, files)
        cache = owner / "trreboot-cache" / _usage_cache_key(root, files, language, baseline_key)
        phase_started = _timing(timing_log, "Find and fingerprint original archives", phase_started)
        if log_fn:
            cache_status = "available" if (cache / "resourceusage.bin").is_file() else "missing"
            log_fn(f"Tomb Raider: preparing {len(files)} archive files; resource usage cache {cache_status}.")
        with tempfile.TemporaryDirectory(prefix=".trreboot-build-", dir=owner) as temp:
            temp = Path(temp)
            (temp / ".amethyst-workspace").touch()
            workspace = temp / "game"
            workspace.mkdir()
            before = _prepare_workspace(files, workspace, build=build, language=language, timing_log=timing_log)
            phase_started = _timing(timing_log, "Prepare isolated archive workspace", phase_started)
            mods = _stage_inputs(temp / "mods", groups, {p.lower() for p in files})
            _timing(timing_log, "Stage mod inputs", phase_started)
            if log_fn:
                count = sum(len(paths) for _, _, paths in groups)
                log_fn(f"Tomb Raider: prepared {count} mod files in {time.monotonic() - started:.1f}s.")
            request = {"game": game.tr_game, "workspace": str(workspace),
                       "cache": str(cache), "language": language, "mods": mods}
            yield root, files, workspace, before, helper, request, lock_fd


def manifest_context(game, *, prebuilt=None, baseline_key="") -> str:
    root = game.get_game_path()
    if root is None or not root.is_dir():
        return "unconfigured"
    try:
        files = _inspection_files(game, root.resolve(), prebuilt)
        return _fingerprint(root.resolve(), files, helper_path(), _language(game, files), baseline_key)
    except (OSError, RuntimeError):
        return "unavailable"


def inspect_mod(game, name, root, paths, *, cancel=None, log_fn=None,
                prebuilt=None, baseline_key="") -> list[tuple[str, str, bool]]:
    if not paths:
        return []
    with _workspace(game, [(name, root, paths)], cancel=cancel, log_fn=log_fn,
                    prebuilt=prebuilt, baseline_key=baseline_key) as (_, _, _, _, helper, request, lock_fd):
        result = _run_helper(helper, "inspect", request, cancel=cancel, lock_fd=lock_fd, log_fn=log_fn)
    source_for = {relative: source for source, relative in paths}
    return [(source_for[claim["source"]], claim["key"], bool(claim.get("conflict")))
            for mod in result["mods"] for claim in mod["claims"]
            if claim["source"] in source_for]


def resource_conflicts(snapshot, mod_name, *, enabled_only=False) -> dict[str, tuple[str, ...]]:
    groups: dict[str, set[str]] = {}
    for row in snapshot.archive_files(mod_name):
        if row.flags & FLAG_INTERNAL_RESOURCE_CONFLICT and (not enabled_only or row.enabled):
            groups.setdefault(row.destination, set()).add(row.source_display)
    conflicts = {}
    seen = set()
    for resource, paths in sorted(groups.items()):
        sources = tuple(sorted(paths))
        if len(sources) > 1 and sources not in seen:
            conflicts[resource] = sources
            seen.add(sources)
    return conflicts


def validate_deployment_snapshot(snapshot, plan, adapter) -> None:
    capabilities = snapshot.conflict_state().capability_flags
    failed = []
    for name in sorted(capabilities):
        root = adapter.overwrite if name == OVERWRITE_NAME else adapter.staging / name
        resolved_root = root.resolve()
        for row in snapshot.mod_files(name):
            if not row.enabled or row.target != INPUT_TARGET:
                continue
            try:
                path = root / _relative(row.source_display)
                valid = (path.is_file() and not path.is_symlink()
                         and path.resolve().is_relative_to(resolved_root))
            except (OSError, RuntimeError):
                valid = False
            if not valid:
                raise DeploymentValidationError(
                    f"{name}: missing or unsafe Tomb Raider mod file {row.source_display}. "
                    "Refresh the modlist and deploy again.")
            if row.flags & FLAG_RESOURCE_SCAN_FAILED:
                failed.append(name)
                break
    if failed:
        raise DeploymentValidationError(
            "Tomb Raider could not inspect the resource files for:\n\n"
            + "\n".join(failed)
            + "\n\nCheck the log for the inspection error, then Refresh or disable the affected mods.")
    conflicts = []
    for name, flags in sorted(capabilities.items()):
        if not flags & FLAG_INTERNAL_RESOURCE_CONFLICT:
            continue
        groups = resource_conflicts(snapshot, name, enabled_only=True)
        if groups:
            conflicts.append(name + "\n" + "\n\n".join(
                resource + "\n" + "\n".join(f"  {path}" for path in paths)
                for resource, paths in groups.items()))
    if conflicts:
        raise DeploymentValidationError(
            "Resolve conflicting Tomb Raider resource replacements before deploying.\n\n"
            + "\n\n".join(conflicts)
            + "\n\nOpen Show Conflicts for the affected mod and choose a replacement to keep.")
    prebuilt = prebuilt_archive_entries(plan)
    for name in sorted({entry.mod_name for entry in prebuilt}):
        archives = {}
        for row in snapshot.mod_files(name):
            if row.enabled and row.deployable and row.target == "game" and is_archive(row.destination):
                archives.setdefault(row.destination.lower(), set()).add(row.source_display)
        for destination, sources in archives.items():
            if len(sources) > 1:
                raise DeploymentValidationError(
                    f"{name}: multiple enabled archive files target {destination}.\n\n"
                    + "\n".join(sorted(sources))
                    + "\n\nUse Mod Files to enable only the intended archive variant.")
    expected = {relative.lower(): source.resolve() for relative, source in adapter.resource_prebuilt.items()}
    selected = {entry.destination.lower(): entry.source_path.resolve()
                for entry in prebuilt if entry.source_path is not None}
    if selected != expected:
        raise DeploymentValidationError(
            "The selected Tomb Raider prebuilt archives changed during inspection. Refresh and deploy again.")


def _deployment_groups(game, active) -> list[tuple[str, Path, list[tuple[str, str]]]]:
    session = active.profile_session
    snapshot = session.snapshot()
    if snapshot.generation != active.plan.generation:
        raise RuntimeError("Tomb Raider deployment input changed; build the profile again.")
    adapter = session.adapter
    ordered = [name for name in sorted(adapter._mod_low_rank, key=adapter._mod_low_rank.get)
               if name != OVERWRITE_NAME]
    ordered.append(OVERWRITE_NAME)
    groups = []
    for name in ordered:
        paths = [(row.source_display, row.legacy_rel)
                 for row in snapshot.mod_files(name)
                 if row.enabled and row.candidate_id and row.target == INPUT_TARGET]
        if paths:
            root = adapter.overwrite if name == OVERWRITE_NAME else adapter.staging / name
            groups.append((name, root, paths))
    return groups


def _begin_archive_deployment(root: Path, directory: Path, changes: list[dict]) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    state = {"version": 1, "root": str(root), "phase": "backing_up", "files": changes}
    write_atomic_text(directory / "state.json", json.dumps(state, indent=2))
    for entry in changes:
        if entry["original"] is not None:
            relative = entry["path"]
            backup = _destination(directory / "originals", relative)
            _copy(root / relative, backup, follow_symlinks=False)
            if _signature(backup) != entry["original"]:
                raise RestoreIncompleteError(f"Original archive changed while backing up: {relative}")
    state["phase"] = "deploying"
    write_atomic_text(directory / "state.json", json.dumps(state, indent=2))
    return state


def prebuilt_archive_entries(plan):
    return [entry for entry in plan.entries
            if entry.target == "game" and is_archive(entry.destination)
            and not entry.legacy_root and entry.provider_kind != "root"
            and not entry.flags & FLAG_VORTEX_ROUTE]


def _prebuilt_destination(root, relative, case_cache):
    destination = _resolve_root_path(root, _relative(relative), case_cache)
    if destination.parent.is_dir():
        matches = [path for path in destination.parent.iterdir()
                   if path.name.lower() == destination.name.lower()]
        if len(matches) > 1:
            raise RuntimeError(f"Ambiguous game archive name: {relative}")
        if matches:
            destination = matches[0]
    return _destination(root, destination.relative_to(root).as_posix())


def normalize_prebuilt_view(game, plan, view_root, *, log_fn):
    root = game.get_game_path().resolve()
    case_cache = {}
    view_cache = {}
    for entry in prebuilt_archive_entries(plan):
        destination = _prebuilt_destination(root, entry.destination, case_cache)
        expected = _resolve_root_path(view_root, destination.relative_to(root), view_cache)
        placed = _resolve_root_path(view_root, _relative(entry.destination), view_cache)
        expected = _destination(view_root, expected.relative_to(view_root).as_posix())
        placed = _destination(view_root, placed.relative_to(view_root).as_posix())
        if not placed.is_file():
            raise RuntimeError(f"{entry.mod_name}: missing prebuilt archive in VFS: {entry.destination}")
        if placed != expected:
            os.replace(placed, expected)
            placed.unlink(missing_ok=True)
        log_fn(f"Tomb Raider VFS: {entry.mod_name}: {entry.source_display} -> {expected.relative_to(view_root)}")


def deploy_prebuilt(game, active, mode, *, log_fn, progress_fn=None) -> set[str]:
    entries = prebuilt_archive_entries(active.plan)
    if not entries:
        return set()
    started = time.perf_counter()
    directory = _state_dir(game, PREBUILT_STATE_DIR)
    root = game.get_game_path().resolve()
    if progress_fn:
        progress_fn(0, 0, "Deploying prebuilt Tomb Raider archives…")
    with _workspace_lock(directory.parent, exclusive=True, log_fn=log_fn):
        if _read_state(directory) is not None or _read_state(_state_dir(game)) is not None:
            raise RestoreIncompleteError("Restore the previous Tomb Raider archives first.")
        changes = []
        sources = {}
        case_cache = {}
        for entry in entries:
            destination = _prebuilt_destination(root, entry.destination, case_cache)
            relative = destination.relative_to(root).as_posix()
            source = entry.source_path
            if source is None or not source.is_file() or source.is_symlink():
                raise RuntimeError(f"{entry.mod_name}: missing or unsafe archive source {entry.source_display}")
            if relative in sources:
                raise RuntimeError(f"Multiple prebuilt archives target {relative}.")
            log_fn(f"Tomb Raider: {entry.mod_name}: {entry.source_display} -> {relative}")
            sources[relative] = (source.resolve(), source.stat())
            temporary = _relative(relative).with_name(f".amethyst-tr-{uuid.uuid4().hex}.tmp")
            changes.append({"path": relative, "original": _signature(destination),
                            "generated": None, "temporary": temporary.as_posix()})
        state = _begin_archive_deployment(root, directory, changes)
        for entry in changes:
            relative = entry["path"]
            source, original_source = sources[relative]
            destination = _destination(root, relative)
            temporary = _destination(root, entry["temporary"])
            destination.parent.mkdir(parents=True, exist_ok=True)
            error = _do_link(str(source), str(temporary), mode)
            if error is not None:
                raise error
            if not temporary.is_symlink():
                with temporary.open("rb") as stream:
                    os.fsync(stream.fileno())
            current_source = source.stat()
            if (current_source.st_dev, current_source.st_ino, current_source.st_size, current_source.st_mtime_ns) != (
                    original_source.st_dev, original_source.st_ino, original_source.st_size, original_source.st_mtime_ns):
                raise RuntimeError(f"Prebuilt archive changed while deploying: {source.name}")
            if _signature(destination) != entry["original"]:
                raise RestoreIncompleteError(f"Game archive changed during deployment: {relative}")
            entry["generated"] = _signature(temporary)
            write_atomic_text(directory / "state.json", json.dumps(state, indent=2))
            os.replace(temporary, destination)
        state["phase"] = "deployed"
        write_atomic_text(directory / "state.json", json.dumps(state, indent=2))
    log_fn(f"Tomb Raider: deployed {len(changes)} prebuilt archive file(s).")
    _timing(log_fn, "Total prebuilt Tomb Raider archive deployment", started)
    return {entry.legacy_rel.lower() for entry in entries}


def deploy(game, active, *, log_fn, progress_fn=None, view_root=None) -> int | None:
    started = time.perf_counter()
    groups = _deployment_groups(game, active)
    _timing(log_fn, "Select enabled archive mod files", started)
    directory = _state_dir(game)
    if _read_state(directory) is not None:
        raise RestoreIncompleteError("Restore the previous Tomb Raider deployment first.")
    if view_root is not None and _read_state(_state_dir(game, PREBUILT_STATE_DIR)) is not None:
        raise RestoreIncompleteError("Restore the previous Tomb Raider prebuilt archives first.")
    if not groups:
        return None
    if progress_fn:
        progress_fn(0, 0, "Preparing Tomb Raider archive deployment…")
    baseline_key = active.profile_session.adapter.resource_baseline_key
    with _workspace(game, groups, build=True, log_fn=log_fn, view_root=view_root,
                    baseline_key=baseline_key) as (
            root, baseline, workspace, before, helper, request, lock_fd):
        phase_started = time.perf_counter()
        destination_root = view_root if view_root is not None else root
        # Capture mutable original signatures before the archive builder starts.
        originals = {relative: _signature(destination_root / relative) for relative in before}
        for relative, digest in before.items():
            if originals[relative] is None or (originals[relative].startswith("file:")
                                               and originals[relative] != "file:" + digest):
                raise RestoreIncompleteError(f"Game archive changed while copying: {relative}")
        fingerprint = _fingerprint(root, baseline, helper, request["language"], baseline_key)
        sources = {source_root / source: (source_root / source).stat()
                   for _, source_root, paths in groups for source, _ in paths}
        phase_started = _timing(log_fn, "Fingerprint inputs and verify original archive copies", phase_started)
        result = _run_helper(helper, "build", request, log_fn=log_fn, progress_fn=progress_fn, lock_fd=lock_fd)
        phase_started = _timing(log_fn, "Native archive generation total", phase_started)
        if result.get("installed") == 0:
            return 0
        if progress_fn:
            progress_fn(96, 100, "Checking generated Tomb Raider archives…")
        if _fingerprint(root, _archive_files(destination_root), helper, request["language"], baseline_key) != fingerprint:
            raise RestoreIncompleteError("The game archives changed during generation. Deploy again.")
        for path, original in sources.items():
            current = path.stat()
            if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns) != (
                    original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns, original.st_ctime_ns):
                raise RuntimeError(f"Mod file changed during archive generation: {path}. Deploy again.")
        phase_started = _timing(log_fn, "Revalidate game and mod inputs", phase_started)
        generated = _archive_files(workspace)
        changes = []
        for relative in sorted(set(before) | set(generated)):
            path = generated.get(relative)
            if path is not None and path.is_symlink():
                continue
            output = _digest(path) if path is not None else None
            if relative in before and output == before[relative]:
                continue
            original = originals.get(relative)
            destination = _destination(destination_root, relative)
            if _signature(destination) != original:
                raise RestoreIncompleteError(f"Game archive changed during generation: {relative}")
            temporary = _relative(relative).with_name(f".amethyst-tr-{uuid.uuid4().hex}.tmp")
            changes.append({"path": relative, "original": original,
                            "generated": "file:" + output if output is not None else None,
                            "temporary": temporary.as_posix()})
        output_bytes = sum(generated[entry["path"]].stat().st_size for entry in changes
                           if entry["generated"] is not None)
        phase_started = _timing(log_fn, f"Hash outputs and identify {len(changes)} archive changes ({output_bytes / 1024**2:.1f} MiB)", phase_started)
        if not changes:
            return 0
        state = None
        if view_root is None:
            if progress_fn:
                progress_fn(97, 100, "Backing up original Tomb Raider archives…")
            state = _begin_archive_deployment(root, directory, changes)
            phase_started = _timing(log_fn, "Back up and verify original archives", phase_started)
        if progress_fn:
            progress_fn(98, 100, "Publishing generated Tomb Raider archives…")
        renamed = copied = 0
        for entry in changes:
            relative = entry["path"]
            destination = _destination(destination_root, relative)
            if _signature(destination) != entry["original"]:
                raise RestoreIncompleteError(f"Game archive changed during deployment: {relative}")
            if entry["generated"] is None:
                destination.unlink()
            else:
                if _replace(generated[relative], destination, _destination(destination_root, entry["temporary"]),
                            consume_source=True):
                    renamed += 1
                else:
                    copied += 1
        if state is not None:
            state["phase"] = "deployed"
            write_atomic_text(directory / "state.json", json.dumps(state, indent=2))
        phase_started = _timing(log_fn, f"Verify originals and publish archives ({renamed} renamed, {copied} copied)", phase_started)
        log_fn(f"Tomb Raider: deployed {len(changes)} generated archive files.")
    _timing(log_fn, "Remove temporary archive workspace", phase_started)
    _timing(log_fn, "Total Tomb Raider archive deployment", started)
    if progress_fn:
        progress_fn(99, 100, "Tomb Raider archives deployed")
    prebuilt_paths = {entry.destination.lower() for entry in prebuilt_archive_entries(active.plan)}
    added = sum(entry["generated"] is not None and entry["path"].lower() not in prebuilt_paths
                for entry in changes)
    removed = sum(entry["generated"] is None and entry["path"].lower() in prebuilt_paths
                  for entry in changes)
    return added - removed


def restore(game, log_fn) -> None:
    directory = _state_dir(game)
    if not directory.parent.is_dir():
        return
    with _workspace_lock(directory.parent, exclusive=True):
        _restore_locked(game, directory, log_fn)
        _restore_locked(game, _state_dir(game, PREBUILT_STATE_DIR), log_fn)


def _restore_locked(game, directory, log_fn):
    started = time.perf_counter()
    state = _read_state(directory)
    if state is None:
        return
    root = game.get_game_path()
    from Utils.deployment.missing_installation import archive_if_missing
    if archive_if_missing(root, directory):
        return
    if root is None or not root.is_dir() or str(root.resolve()) != state["root"]:
        raise RestoreIncompleteError("The Tomb Raider archive backup belongs to another or unavailable game installation.")
    root = root.resolve()
    verified_time = restore_time = 0.0
    restored_bytes = 0
    for entry in state["files"]:
        phase_started = time.perf_counter()
        relative = entry["path"]
        dest = _destination(root, relative)
        temporary = _destination(root, entry["temporary"])
        temporary.unlink(missing_ok=True)
        current = _signature(dest)
        verified_time += time.perf_counter() - phase_started
        if current == entry["original"]:
            continue
        if current != entry["generated"]:
            raise RestoreIncompleteError(f"Archive changed outside Amethyst: {relative}. Recovery files retained at {directory}")
        if entry["original"] is None:
            phase_started = time.perf_counter()
            dest.unlink(missing_ok=True)
            restore_time += time.perf_counter() - phase_started
        else:
            backup = _destination(directory / "originals", relative)
            phase_started = time.perf_counter()
            if _signature(backup) != entry["original"]:
                raise RestoreIncompleteError(f"Missing or changed original archive backup: {backup}")
            verified_time += time.perf_counter() - phase_started
            restored_bytes += backup.lstat().st_size
            phase_started = time.perf_counter()
            _replace(backup, dest, temporary, follow_symlinks=False)
            restore_time += time.perf_counter() - phase_started
    log_fn(f"[TR-DEPLOY-TIMING] Restore: verify {len(state['files'])} archive identities: {verified_time:.3f}s; "
           f"restore originals ({restored_bytes / 1024**2:.1f} MiB) and remove outputs: {restore_time:.3f}s")
    phase_started = time.perf_counter()
    shutil.rmtree(directory)
    _timing(log_fn, "Remove archive recovery data", phase_started)
    _timing(log_fn, "Total Tomb Raider archive restore", started)
    log_fn("Tomb Raider: restored original archives and external mods.")
