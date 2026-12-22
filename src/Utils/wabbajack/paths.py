from __future__ import annotations

import os
import re
import stat
import uuid
from functools import lru_cache
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path


class WabbajackError(ValueError):
    def __init__(self, *args, **diagnostics):
        super().__init__(*args)
        self.__dict__.update(diagnostics)


def managed_roots(profile_root: Path) -> tuple[Path, ...]:
    return tuple(Path(profile_root) / name for name in (".wj", ".wabbajack"))


def is_managed_installation(directory: Path, profile_root: Path) -> bool:
    directory = Path(directory)
    return (not directory.is_symlink() and not directory.parent.is_symlink()
            and directory.resolve().parent in managed_roots(Path(profile_root).resolve()))


def new_installation_directory(profile_root: Path) -> Path:
    root = managed_roots(profile_root)[0]
    while True:
        directory = root / uuid.uuid4().hex[:8]
        if not directory.exists() and not directory.is_symlink():
            return directory


_source_index = ContextVar("wabbajack_source_index", default=None)


@contextmanager
def source_lookup_scope():
    token = _source_index.set({})
    try:
        yield
    finally:
        _source_index.reset(token)


def _matching_children(base, name):
    index = _source_index.get()
    if index is None:
        return [path for path in base.iterdir() if path.name.casefold() == name]
    info = base.stat()
    stamp = info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns
    cached = index.get(base)
    if cached is None or cached[0] != stamp:
        children = {}
        for path in base.iterdir():
            children.setdefault(path.name.casefold(), []).append(path)
        cached = index[base] = stamp, children
    return cached[1].get(name, ())


def relative_path(value: str) -> str:
    value = str(value).replace("\\", "/")
    parts = value.split("/")
    if (not value or value.startswith("/") or any(
            p in ("", ".", "..") or ":" in p or "\x00" in p for p in parts)):
        raise WabbajackError(f"Unsafe relative path: {value!r}")
    return value


def _has_symlink(root: Path, target: Path) -> bool:
    boundary, path = os.fspath(root), os.fspath(target)
    while path and path != boundary:
        try:
            if stat.S_ISLNK(os.lstat(path).st_mode):
                return True
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            return True
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return False


def within(root: Path, relative: str) -> Path:
    target = root / relative_path(relative)
    if _has_symlink(root, target) and not target.resolve().is_relative_to(root.resolve()):
        raise WabbajackError(f"Path leaves its managed directory: {relative}")
    return target


def source_path(root: Path, relative: str, *, expected="", size=None, stop=None, aliases=None) -> Path:
    direct = within(root, relative)
    from .hashes import file_hash, canonical_hash
    if expected:
        expected = canonical_hash(expected)
    def info(path):
        try:
            return path.stat()
        except (FileNotFoundError, NotADirectoryError):
            return None
    checked_files = size_matches = 0
    def matches(path, found):
        nonlocal checked_files, size_matches
        if found is None or not stat.S_ISREG(found.st_mode):
            return False
        checked_files += 1
        if size is not None and found.st_size != size:
            return False
        size_matches += 1
        return file_hash(path, stop) == expected
    found = info(direct)
    if found is not None and (not expected or matches(direct, found)):
        return direct
    candidates = source_candidates(root, relative, aliases=aliases)
    if expected:
        for candidate in sorted(candidates):
            if candidate != direct and matches(candidate, info(candidate)):
                return candidate
        reason = ("source_hash_mismatch" if size_matches else
                  "source_size_mismatch" if checked_files else "source_not_file")
        raise WabbajackError(f"No source matches the required hash: {relative}",
                             verification_reason=reason,
                             source_candidate_count=len(candidates), source_file_count=checked_files,
                             source_size_matches=size_matches, expected_size=size)
    if len(candidates) != 1:
        raise WabbajackError(f"Ambiguous source: {relative}", verification_reason="ambiguous_source",
                             source_candidate_count=len(candidates))
    return candidates[0]


def source_candidates(root: Path, relative: str, *, aliases=None) -> list[Path]:
    relative = relative_path(relative)
    names = [relative, *(aliases or {}).get(relative.casefold(), ())]
    found = set()
    for name in dict.fromkeys(names):
        candidates = [root]
        for part in relative_path(name).split("/"):
            matches = []
            for base in candidates:
                if not base.is_dir():
                    continue
                matches.extend(_matching_children(base, part.casefold()))
                if len(matches) > 256:
                    raise WabbajackError(f"Too many case variants for source: {relative}")
            candidates = matches
            if not candidates:
                break
            if any(not p.resolve().is_relative_to(root.resolve()) for p in candidates):
                raise WabbajackError(f"Source leaves its directory: {relative}")
        found.update(candidates)
        if len(found) > 256:
            raise WabbajackError(f"Too many matching sources: {relative}")
    if not found:
        raise WabbajackError(f"Missing or ambiguous source: {relative}",
                             verification_reason="source_missing", source_candidate_count=0)
    return sorted(found)


def cache_path(directory: Path, identity: str, name: str) -> Path:
    from Utils.atomic_write import filename_limit
    name = relative_path(name)
    if "/" in name:
        raise WabbajackError(f"Invalid archive filename: {name}")
    limit = filename_limit(directory) - len(identity) - 1 - len(".chunks")
    if len(os.fsencode(name)) > limit:
        suffix = Path(name).suffix
        if len(os.fsencode(suffix)) > 16:
            suffix = ""
        raw = os.fsencode(name)[:max(0, limit - len(os.fsencode(suffix)))]
        name = raw.decode("utf-8", "ignore") + suffix
    return directory / f"{identity}-{name}"


def auxiliary_path(path: Path, suffix: str) -> Path:
    import hashlib
    from Utils.atomic_write import filename_limit
    name = path.name + suffix
    if len(os.fsencode(name)) > filename_limit(path.parent):
        name = ".wj-" + hashlib.sha256(os.fsencode(path.name)).hexdigest()[:32] + suffix
    return path.with_name(name)


def path_limits(root: Path) -> tuple[int, int]:
    from Utils.atomic_write import filename_limit
    try:
        length = os.pathconf(existing_parent(root), "PC_PATH_MAX")
    except (OSError, ValueError):
        length = -1
    return filename_limit(root), length


@lru_cache(maxsize=8192)
def _component_lengths(relative):
    return tuple(len(os.fsencode(component)) for component in relative.split("/"))


def check_path_length(root: Path, relative: str, limits=None):
    name_max, path_max = limits or path_limits(root)
    relative = relative_path(relative)
    counts = _component_lengths(relative)
    for count in counts:
        if count > name_max:
            raise WabbajackError(f"{relative}: filename component needs {count} bytes; the filesystem at {existing_parent(root)} allows {name_max}. Choose a filesystem with longer filename support.")
    base = os.fsencode(root)
    length = sum(counts) + len(counts) - 1
    if base and base != b".":
        length += len(base) + int(not base.endswith(b"/"))
    if path_max > 0 and length >= path_max:
        raise WabbajackError(f"{root / relative}: path exceeds the filesystem's {path_max - 1}-byte limit. Choose a shorter installation path.")


def safe_name(name: str, limit=160) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    return name.encode("utf-8")[:limit].decode("utf-8", "ignore").rstrip(" .") or "Modlist"


def existing_parent(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def check_tree(root: Path) -> None:
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            if path.is_symlink():
                raise WabbajackError(f"Archive contains a symbolic link: {path.relative_to(root)}")
            within(root, path.relative_to(root).as_posix())
