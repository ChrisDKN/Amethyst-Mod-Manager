"""Deployment of RE Engine mods shipped as ``.pak`` archives.

Two load methods exist, and the mod's own layout selects one (the same
convention Fluffy Mod Manager uses):

* ``<mod>/Foo.pak`` (mod root) -> **native patch**: deployed as
  ``re_chunk_000.pak.patch_NNN.pak`` after the game's own patch chain.  The
  engine loads these with no plugin.
* ``<mod>/pak_mods/Foo.pak`` -> **REFramework**: deployed as
  ``pak_mods/xNNNN-Foo.pak``.  REFramework injects ``pak_mods`` archives in
  alphabetical order, so the ``xNNNN-`` prefix carries the load order.

Both chains load later archives over earlier ones, so the highest-priority mod
receives the highest number.  Every placed file is recorded in an ownership
manifest so restore removes exactly those files and never one that a game
update has since replaced.

This module is GUI-free.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Iterable

from Utils.app_log import app_log
from Utils.atomic_write import write_atomic_text

LogFn = Callable[[str], None]

METHOD_PATCH = "patch"
METHOD_PAK_MODS = "pak_mods"

PAK_MODS_DIR = "pak_mods"
MAIN_PAK = "re_chunk_000.pak"
PATCH_RE = re.compile(r"^re_chunk_000\.pak\.patch_(\d+)\.pak$", re.IGNORECASE)
PAK_MODS_PREFIX_RE = re.compile(r"^x\d{4,}-", re.IGNORECASE)
# Empty KPKA v4 archive (0 entries) - the reserve placeholder Fluffy writes.
EMPTY_PAK = bytes.fromhex("4b504b41040000000000000000000000")
MANIFEST_NAME = ".mm_pak_mods.json"
MANIFEST_VERSION = 1
FLUFFY_MARKER = "ModdedByFluffyModManager.txt"
# pak_mods files a runtime plugin rewrites under a fixed name (DD2 Pak Bridge).
FIXED_PAK_MODS_NAMES = frozenset({"zz-dd2pakbridge-loose-textures.pak"})

_SKIP_TOP_LEVEL = {"natives", "reframework"}
_BUNDLE_LIB_DIR = ".mm_bundle"


def is_fixed_pak(name) -> bool:
    """True when *name* is a plugin-managed PAK that must keep its name."""
    return Path(str(name)).name.lower() in FIXED_PAK_MODS_NAMES


def _noop(_msg: str) -> None:
    return None


def patch_name(number: int) -> str:
    return f"re_chunk_000.pak.patch_{number:03d}.pak"


def classify(relative: str) -> str | None:
    """Load method for a game-relative path, or None when it is not a PAK mod."""
    parts = [p for p in relative.replace("\\", "/").split("/") if p]
    if not parts or not parts[-1].lower().endswith(".pak"):
        return None
    if len(parts) == 1:
        return None if parts[0].lower() == MAIN_PAK else METHOD_PATCH
    if len(parts) == 2 and parts[0].lower() == PAK_MODS_DIR:
        return METHOD_PAK_MODS
    return None


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PakSource:
    mod: str
    legacy_rel: str
    source: Path
    method: str


@dataclass(frozen=True)
class Placement:
    dest_rel: str
    source: Path | None
    method: str
    mod: str = ""
    placeholder: bool = False
    copy: bool = False


def _find_staged(mod_dir: Path, relative: str) -> Path | None:
    """Case-insensitive lookup of *relative* (``Foo.pak`` or ``pak_mods/Foo.pak``)."""
    current = mod_dir
    for part in [p for p in relative.replace("\\", "/").split("/") if p]:
        try:
            names = os.listdir(current)
        except OSError:
            return None
        match = next((n for n in names if n.lower() == part.lower()), None)
        if match is None:
            return None
        current = current / match
    return current if current.is_file() else None


def collect_sources(entries: Iterable, modlist_order: list[str], *,
                    skip_lower: set[str] | None = None,
                    staging_root: Path | None = None,
                    enabled: Iterable[str] | None = None) -> list[PakSource]:
    """Every PAK mod source, lowest priority first.

    ``entries`` are filegraph deploy winners.  ``modlist_order`` is
    modlist.txt order (index 0 = highest priority).  ``[Overwrite]`` ranks
    above every mod; mods missing from the list rank below every listed mod.

    Same-named PAKs from different mods are separate archives that all load,
    but the filegraph keeps only the winner of each destination.  With
    ``staging_root`` and ``enabled``, every other enabled mod that stages a
    file at a winner's destination becomes its own source too.
    """
    rank = {name: index for index, name in enumerate(modlist_order)}
    lowest = len(modlist_order)
    skip = skip_lower or set()
    enabled_mods = [m for m in modlist_order if m in set(enabled or ())]
    found: list[tuple[int, str, PakSource]] = []
    for entry in entries:
        legacy = getattr(entry, "legacy_rel", "") or ""
        if not legacy or legacy.lower() in skip:
            continue
        if getattr(entry, "target", "game") != "game":
            continue
        relative = getattr(entry, "destination", "") or legacy
        method = classify(relative)
        source = getattr(entry, "source_path", None)
        if method is None or source is None:
            continue
        mod = entry.mod_name
        priority = -1 if mod == "[Overwrite]" else rank.get(mod, lowest)
        name = Path(relative).name.lower()
        found.append((priority, name,
                      PakSource(mod, legacy, Path(source), method)))
        if staging_root is None or is_fixed_pak(relative):
            continue
        for other in enabled_mods:
            if other == mod:
                continue
            shadowed = _find_staged(Path(staging_root) / other, relative)
            if shadowed is not None:
                found.append((rank[other], name, PakSource(
                    other, shadowed.relative_to(
                        Path(staging_root) / other).as_posix(),
                    shadowed, method)))
    # Highest priority number = lowest priority -> placed first.
    found.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in found]


def vanilla_patch_numbers(game_root: Path, owned_names: set[str] = frozenset()
                          ) -> list[int]:
    """Native patch numbers present on disk that Amethyst does not own."""
    numbers = []
    try:
        names = os.listdir(game_root)
    except OSError:
        return []
    owned = {name.lower() for name in owned_names}
    for name in names:
        match = PATCH_RE.match(name)
        if match and name.lower() not in owned:
            numbers.append(int(match.group(1)))
    return sorted(numbers)


def plan_layout(sources: list[PakSource], vanilla_max: int, reserve: int
                ) -> list[Placement]:
    """Assign destination names. ``sources`` must be lowest priority first."""
    placements: list[Placement] = []
    patch_sources = [s for s in sources if s.method == METHOD_PATCH
                     and not is_fixed_pak(s.legacy_rel)]
    number = vanilla_max
    if patch_sources:
        for _ in range(max(0, reserve)):
            number += 1
            placements.append(Placement(
                patch_name(number), None, METHOD_PATCH, placeholder=True))
        for source in patch_sources:
            number += 1
            placements.append(Placement(
                patch_name(number), source.source, METHOD_PATCH, source.mod))
    index = 0
    fixed: dict[str, PakSource] = {}
    for source in sources:
        if is_fixed_pak(source.legacy_rel):
            # Plugin-managed PAK: keeps its name, is copied (never linked),
            # and takes no xNNNN index.  The last source with a given name
            # wins (highest priority).
            fixed[Path(source.legacy_rel).name.lower()] = source
            continue
        if source.method != METHOD_PAK_MODS:
            continue
        base = PAK_MODS_PREFIX_RE.sub("", Path(source.legacy_rel).name)
        placements.append(Placement(
            f"{PAK_MODS_DIR}/x{index:04d}-{base}", source.source,
            METHOD_PAK_MODS, source.mod))
        index += 1
    for source in fixed.values():
        placements.append(Placement(
            f"{PAK_MODS_DIR}/{Path(source.legacy_rel).name}", source.source,
            METHOD_PAK_MODS, source.mod, copy=True))
    return placements


# ---------------------------------------------------------------------------
# Ownership manifest
# ---------------------------------------------------------------------------

@dataclass
class OwnedFile:
    name: str
    mod: str
    method: str
    placeholder: bool
    dev: int
    ino: int
    link_mode: str
    target: str = ""


def manifest_path(root: Path) -> Path:
    return Path(root) / MANIFEST_NAME


def read_manifest(root: Path) -> tuple[list[OwnedFile], list[str]]:
    path = manifest_path(root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    if not isinstance(payload, dict):
        return [], []
    if payload.get("version") != MANIFEST_VERSION:
        app_log(f"Ignoring {path}: unknown manifest version "
                f"{payload.get('version')!r}.")
        return [], []
    raw_files = payload.get("files", [])
    raw_dirs = payload.get("dirs", [])
    files: list[OwnedFile] = []
    for raw in raw_files if isinstance(raw_files, list) else []:
        try:
            files.append(OwnedFile(**raw))
        except TypeError:
            continue
    dirs = [d for d in (raw_dirs if isinstance(raw_dirs, list) else [])
            if isinstance(d, str)]
    return files, dirs


def write_manifest(root: Path, files: list[OwnedFile], dirs: list[str]) -> None:
    path = manifest_path(root)
    if not files and not dirs:
        path.unlink(missing_ok=True)
        return
    write_atomic_text(path, json.dumps({
        "version": MANIFEST_VERSION,
        "files": [asdict(f) for f in files],
        "dirs": dirs,
    }, indent=1))


def owned_names(root: Path) -> set[str]:
    files, _dirs = read_manifest(root)
    return {f.name for f in files}


def _identity(path: Path, link_mode: str) -> tuple[int, int, str]:
    st = path.lstat()
    target = os.readlink(path) if link_mode == "SYMLINK" else ""
    return st.st_dev, st.st_ino, target


def owned_file_matches(root: Path, entry: OwnedFile) -> bool:
    path = Path(root) / entry.name
    try:
        dev, ino, target = _identity(path, entry.link_mode)
    except OSError:
        return False
    return (dev, ino, target) == (entry.dev, entry.ino, entry.target)


def remove_owned(root: Path, log_fn: LogFn | None = None) -> tuple[int, int]:
    """Delete files this module placed under *root*; returns (removed, kept)."""
    _log = log_fn or _noop
    files, dirs = read_manifest(root)
    if not files and not dirs:
        return 0, 0
    removed = kept = 0
    for entry in files:
        path = Path(root) / entry.name
        if not os.path.lexists(path):
            continue
        if not owned_file_matches(root, entry):
            kept += 1
            _log(f"  [WARN] {entry.name} was replaced since deploy "
                 "(game update?) - keeping it.")
            continue
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            kept += 1
            _log(f"  [WARN] Could not remove {entry.name}: {exc}")
    for rel in sorted(dirs, key=lambda d: d.count("/"), reverse=True):
        try:
            (Path(root) / rel).rmdir()
        except OSError:
            pass
    if kept:
        survivors = [e for e in files
                     if os.path.lexists(Path(root) / e.name)
                     and owned_file_matches(root, e)]
        # Directories still holding a kept file stay recorded, so a later
        # restore removes them once they are empty.
        remaining = [d for d in dirs if (Path(root) / d).is_dir()]
        write_manifest(root, survivors, remaining)
    else:
        write_manifest(root, [], [])
    if removed:
        _log(f"  Removed {removed} deployed PAK mod file(s).")
    return removed, kept


# ---------------------------------------------------------------------------
# Placement
# ---------------------------------------------------------------------------

def place(root: Path, placements: list[Placement], mode, *,
          log_fn: LogFn | None = None, record: bool = True) -> list[OwnedFile]:
    """Link/write every placement under *root*.

    Refuses to overwrite a file it does not own.  On any failure, everything
    created by this call is removed again before the error propagates.  With
    ``record`` the ownership manifest is updated after every file so a crash
    part-way through remains restorable.
    """
    from Utils.deployment.shared import _do_link_ex

    _log = log_fn or _noop
    root = Path(root)
    created: list[OwnedFile] = []
    created_dirs: list[str] = []
    prior_files, prior_dirs = read_manifest(root) if record else ([], [])

    def _persist() -> None:
        if record:
            write_manifest(root, prior_files + created,
                           list(dict.fromkeys(prior_dirs + created_dirs)))

    try:
        for item in placements:
            dest = root / item.dest_rel
            if os.path.lexists(dest):
                raise RuntimeError(
                    f"Cannot deploy PAK mod: {item.dest_rel} already exists "
                    "and was not placed by Amethyst. Remove it (or verify the "
                    "game files) and deploy again.")
            parent_rel = str(Path(item.dest_rel).parent.as_posix())
            if parent_rel not in (".", "") and not dest.parent.exists():
                dest.parent.mkdir(parents=True)
                created_dirs.append(parent_rel)
            if item.placeholder:
                dest.write_bytes(EMPTY_PAK)
                link_mode = "COPY"
            elif item.copy:
                # Plugin-managed PAK: the runtime plugin rewrites this file
                # under its fixed name, so it must be a real copy.
                shutil.copyfile(str(item.source), str(dest))
                link_mode = "COPY"
            else:
                effective, error = _do_link_ex(str(item.source), str(dest), mode)
                if error is not None:
                    raise RuntimeError(
                        f"Failed to deploy {item.source} -> {item.dest_rel}: "
                        f"{error}") from error
                link_mode = effective.name if effective is not None else "COPY"
            dev, ino, target = _identity(dest, link_mode)
            created.append(OwnedFile(
                name=item.dest_rel, mod=item.mod, method=item.method,
                placeholder=item.placeholder, dev=dev, ino=ino,
                link_mode=link_mode, target=target))
            _persist()
            if item.placeholder:
                _log(f"  {item.dest_rel}  (reserved placeholder)")
            else:
                _log(f"  {item.dest_rel}  <-  {item.mod}/{Path(item.source).name}")
    except BaseException:
        for owned in reversed(created):
            try:
                (root / owned.name).unlink()
            except OSError:
                pass
        for rel in reversed(created_dirs):
            try:
                (root / rel).rmdir()
            except OSError:
                pass
        if record:
            write_manifest(root, prior_files, prior_dirs)
        raise
    return created


def foreign_pak_mods(root: Path, owned: set[str]) -> list[str]:
    """``pak_mods/*.pak`` files present that Amethyst does not own."""
    folder = Path(root) / PAK_MODS_DIR
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    return [f"{PAK_MODS_DIR}/{n}" for n in names
            if n.lower().endswith(".pak") and f"{PAK_MODS_DIR}/{n}" not in owned]


# ---------------------------------------------------------------------------
# Staging helpers (install hook + method wizard)
# ---------------------------------------------------------------------------

def _slug(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return slug or "mod"


def _free_name(folder: Path, name: str) -> Path:
    candidate = folder / name
    stem, suffix = os.path.splitext(name)
    counter = 2
    while os.path.lexists(candidate):
        candidate = folder / f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


def prune_empty_parents(path: Path, stop: Path) -> None:
    """Remove *path* and its empty parent folders up to (not incl.) *stop*."""
    current = path
    while current != stop and stop in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def normalize_mod_paks(mod_dir: Path, mod_name: str,
                       log_fn: LogFn | None = None) -> None:
    """Install hook: put a freshly staged mod's PAKs where deploy expects them.

    * ``.pak`` under ``natives/`` or ``reframework/`` is left alone.
    * Any other nested ``.pak`` moves to the mod root, unless it sits in a
      ``pak_mods`` folder, in which case it moves to the top-level ``pak_mods/``.
    * A plugin-managed PAK (``FIXED_PAK_MODS_NAMES``) always moves to the
      top-level ``pak_mods/`` and keeps its name.
    * Generic ``re_chunk_000.pak.patch_NNN.pak`` names become ``<mod>.pak`` so
      two mods never collide on the same filename.
    Bundle mods are skipped: their option library is materialised elsewhere.
    """
    _log = log_fn or _noop
    mod_dir = Path(mod_dir)
    if not mod_dir.is_dir() or (mod_dir / _BUNDLE_LIB_DIR).is_dir():
        return
    for pak in sorted(mod_dir.rglob("*")):
        if not pak.is_file() or not pak.name.lower().endswith(".pak"):
            continue
        rel = pak.relative_to(mod_dir)
        parts = [p.lower() for p in rel.parts]
        if parts[0] in _SKIP_TOP_LEVEL or parts[0] == _BUNDLE_LIB_DIR:
            continue
        fixed = is_fixed_pak(pak.name)
        if fixed:
            folder = mod_dir / PAK_MODS_DIR
        else:
            in_pak_mods = PAK_MODS_DIR in parts[:-1]
            folder = mod_dir / PAK_MODS_DIR if in_pak_mods else mod_dir
        name = pak.name
        if not fixed and (PATCH_RE.match(name) or name.lower() == MAIN_PAK):
            name = f"{_slug(mod_name)}.pak"
        if pak.parent == folder and name == pak.name:
            continue
        folder.mkdir(parents=True, exist_ok=True)
        dest = _free_name(folder, name)
        old_parent = pak.parent
        pak.rename(dest)
        prune_empty_parents(old_parent, mod_dir)
        _log(f"  PAK mod: {rel.as_posix()} -> "
             f"{dest.relative_to(mod_dir).as_posix()}")


def mod_paks(mod_dir: Path) -> dict[str, list[Path]]:
    """PAK files in a staged mod, grouped by the load method they select."""
    mod_dir = Path(mod_dir)
    result: dict[str, list[Path]] = {METHOD_PATCH: [], METHOD_PAK_MODS: []}
    try:
        for child in mod_dir.iterdir():
            if not child.is_file():
                continue
            if is_fixed_pak(child.name):
                # Plugin-managed PAK: REFramework loads it from pak_mods.
                result[METHOD_PAK_MODS].append(child)
            elif classify(child.name) == METHOD_PATCH:
                result[METHOD_PATCH].append(child)
        sub = mod_dir / PAK_MODS_DIR
        if sub.is_dir():
            for child in sub.iterdir():
                if child.is_file() and child.name.lower().endswith(".pak"):
                    result[METHOD_PAK_MODS].append(child)
    except OSError:
        pass
    return result


def misplaced_paks(mod_dir: Path) -> list[Path]:
    """PAK files deploy cannot use: not at the mod root, not directly in the
    top-level pak_mods/, and not under natives/, reframework/ or .mm_bundle/.
    Empty for bundle mods. Sorted."""
    mod_dir = Path(mod_dir)
    if is_bundle_mod(mod_dir):
        return []
    misplaced: list[Path] = []
    try:
        for pak in mod_dir.rglob("*"):
            if not pak.is_file() or not pak.name.lower().endswith(".pak"):
                continue
            parts = pak.relative_to(mod_dir).parts
            if parts[0].lower() in _SKIP_TOP_LEVEL \
                    or parts[0].lower() == _BUNDLE_LIB_DIR:
                continue
            if len(parts) == 1:
                continue
            if len(parts) == 2 and parts[0].lower() == PAK_MODS_DIR:
                continue
            misplaced.append(pak)
    except OSError:
        return []
    return sorted(misplaced)


def mod_pak_method(mod_dir: Path) -> str | None:
    """``patch``, ``pak_mods``, ``mixed`` or None when the mod has no PAKs."""
    paks = mod_paks(mod_dir)
    has_patch, has_pak_mods = bool(paks[METHOD_PATCH]), bool(paks[METHOD_PAK_MODS])
    if has_patch and has_pak_mods:
        return "mixed"
    if has_patch:
        return METHOD_PATCH
    if has_pak_mods:
        return METHOD_PAK_MODS
    return None


def is_bundle_mod(mod_dir: Path) -> bool:
    return (Path(mod_dir) / _BUNDLE_LIB_DIR).is_dir()


def set_mod_pak_method(mod_dir: Path, method: str) -> int:
    """Move a staged mod's PAKs so they use *method*; returns files moved.

    Plugin-managed PAKs (``FIXED_PAK_MODS_NAMES``) are never moved and do not
    count in the returned number.
    """
    if method not in (METHOD_PATCH, METHOD_PAK_MODS):
        raise ValueError(f"Unknown PAK load method: {method}")
    mod_dir = Path(mod_dir)
    if is_bundle_mod(mod_dir):
        raise ValueError("Bundle mods are regenerated from their options; "
                         "their PAK layout cannot be changed here.")
    paks = mod_paks(mod_dir)
    other = METHOD_PAK_MODS if method == METHOD_PATCH else METHOD_PATCH
    folder = mod_dir if method == METHOD_PATCH else mod_dir / PAK_MODS_DIR
    moved = 0
    for pak in paks[other]:
        if is_fixed_pak(pak.name):
            # Plugin-managed PAK: its load method cannot be switched.
            continue
        folder.mkdir(parents=True, exist_ok=True)
        pak.rename(_free_name(folder, pak.name))
        moved += 1
    if method == METHOD_PATCH:
        try:
            (mod_dir / PAK_MODS_DIR).rmdir()
        except OSError:
            pass
    return moved


def fluffy_marker(root: Path) -> Path | None:
    marker = Path(root) / FLUFFY_MARKER
    return marker if marker.exists() else None


__all__ = [
    "EMPTY_PAK", "FIXED_PAK_MODS_NAMES", "FLUFFY_MARKER", "MANIFEST_NAME",
    "METHOD_PAK_MODS", "METHOD_PATCH", "OwnedFile", "PAK_MODS_DIR",
    "PakSource", "Placement", "classify", "collect_sources", "fluffy_marker",
    "foreign_pak_mods", "is_bundle_mod", "is_fixed_pak", "misplaced_paks",
    "mod_pak_method", "mod_paks",
    "normalize_mod_paks",
    "owned_file_matches", "owned_names", "patch_name", "place", "plan_layout",
    "prune_empty_parents",
    "read_manifest", "remove_owned", "set_mod_pak_method",
    "vanilla_patch_numbers", "write_manifest",
]
