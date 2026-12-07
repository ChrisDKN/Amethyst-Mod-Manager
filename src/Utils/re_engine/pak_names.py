"""Map RE Engine PAK hash members to real file names.

PAK conflict members are opaque keys ``"pak:<16 hex>"`` (a Murmur3 hash pair
of the file path, from Utils.re_engine.pak.read_re_pak_hashes).  The
filegraph calls an optional game hook ``archive_member_path(archive, member)``
and uses its result as the conflict key and display.  This module maps known
hashes to ``"pak:<real path>"``.  The ``"pak:"`` prefix MUST stay: without it
the key would equal a loose file's deploy path and could suppress deploying
that loose file.

Name source: an optional path list (one game path per line, REE.PAK.Tool
style) at ``<config dir>/re_engine/<game_id>.list``, e.g.
``~/.config/AmethystModManager/re_engine/dragons_dogma_2.list``.  It is not
bundled: the user either places it there or downloads it on demand from the
game's ``pak_names_list_url`` (:func:`download_list`, offered by the PAK load
method wizard).

GUI-free.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from Utils.config_paths import get_config_dir
from Utils.re_engine.pak import hash_filepath

# Entries packing tools add to every mod PAK; not game files, never conflicts.
IGNORED_MEMBER_PATHS = ("__MANIFEST/MANIFEST.TXT", "modinfo.ini")
IGNORED_MEMBERS = frozenset(
    "pak:%08x%08x" % hash_filepath(p) for p in IGNORED_MEMBER_PATHS)


def list_path(game_id: str) -> Path:
    return get_config_dir(create=False) / "re_engine" / f"{game_id}.list"


# Cache keyed by (str(path), variants signature): (st_mtime_ns, st_size,
# table).  Reused when the file's mtime and size are unchanged, reloaded
# otherwise.
_cache: dict[tuple[str, str], tuple[int, int, dict[str, str]]] = {}

# On-disk cache next to the list: str(path) + ".<sig>.hashes" where sig is a
# short hash of the variants argument, UTF-8 text, first line
# f"AMM-PAKNAMES 2 {st_mtime_ns} {st_size} {sig}" (stat of the LIST file),
# then one f"{key}\t{path}" line per entry.  Rebuilt whenever the header does
# not match the list's current stat, so a stale cache is never used.  Old
# version-1 caches (str(path) + ".hashes") have a different name and are
# simply ignored.


def variants_signature(variants) -> str:
    """Short stable hash of a suffix-variants mapping (cache and revision key)."""
    return hashlib.sha1(
        repr(sorted((k, tuple(v)) for k, v in (variants or {}).items())).encode()
    ).hexdigest()[:12]


def load_names(path, variants=None) -> dict[str, str]:
    """Return ``{"pak:%08x%08x" % hash_filepath(p): p}`` for each path in *path*.

    *variants* maps a CURRENT file version suffix (e.g. ``".tex.251211553"``)
    to a tuple of OLD suffixes (e.g. ``(".tex.760230703",)``): for every
    listed path ending in a current suffix, the key of the path with that
    suffix replaced by an old one maps to the CURRENT listed path, so mods
    made before a game update conflict with current ones.  Listed paths
    always win: variant keys are only added when not already in the table.
    None or {} gives the plain path table.

    Missing/unreadable file -> {}.  Read as UTF-8 with errors="replace";
    empty lines and lines starting with "#" are skipped; backslashes become
    "/" and leading "/" is stripped.  The first path for a given key wins.

    The expensive hash build is done once per list version and variants
    argument: a valid ``.<sig>.hashes`` sidecar (header matching the list's
    mtime_ns, size and signature) is parsed instead, and is (re)written
    atomically after a build.  Errors while writing the sidecar are ignored;
    the table is still returned.
    """
    path = Path(path)
    sig = variants_signature(variants)
    key = (str(path), sig)
    try:
        st = path.stat()
    except OSError:
        return {}
    cached = _cache.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    cache_path = Path(str(path) + f".{sig}.hashes")
    header = f"AMM-PAKNAMES 2 {st.st_mtime_ns} {st.st_size} {sig}"
    table: dict[str, str] | None = None
    if cache_path.exists():
        try:
            with open(cache_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            lines = None
        if lines is not None and lines and lines[0] == header:
            table = {}
            for line in lines[1:]:
                if "\t" not in line:
                    continue
                member, p = line.split("\t", 1)
                if member not in table:
                    table[member] = p
    if table is None:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            return {}
        table = {}
        listed: list[str] = []
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            p = line.replace("\\", "/").lstrip("/")
            listed.append(p)
            hl, hu = hash_filepath(p)
            member = "pak:%08x%08x" % (hl, hu)
            if member not in table:
                table[member] = p
        for p in listed:
            p_lower = p.lower()
            for new, olds in (variants or {}).items():
                if not p_lower.endswith(new.lower()):
                    continue
                for old in olds:
                    hl, hu = hash_filepath(p[:-len(new)] + old)
                    member = "pak:%08x%08x" % (hl, hu)
                    if member not in table:
                        table[member] = p
        tmp_path = Path(str(cache_path) + ".tmp")
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(header + "\n")
                for member, p in table.items():
                    f.write("%s\t%s\n" % (member, p))
            os.replace(tmp_path, cache_path)
        except OSError:
            try:
                tmp_path.unlink()
            except OSError:
                pass
    _cache[key] = (st.st_mtime_ns, st.st_size, table)
    return table


def display_member(member: str, names: dict[str, str]) -> str:
    return "pak:" + names[member] if member in names else member


def download_list(url: str, dest: Path, log_fn=None) -> int:
    """Download a path list from *url* to *dest*.  Returns the number of
    non-empty lines.  Raises ValueError if the download does not look like a
    path list; OSError/URLError propagate.  *dest* is replaced only on
    success."""
    log = log_fn or (lambda _m: None)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(dest) + ".download")
    from Utils.ca_bundle import download_file
    try:
        download_file(url, tmp, timeout=120)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    with open(tmp, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or "/" not in lines[0] or lines[0].startswith("<"):
        tmp.unlink(missing_ok=True)
        raise ValueError("not a path list")
    os.replace(tmp, dest)
    for key in [k for k in _cache if k[0] == str(dest)]:
        del _cache[key]
    log(f"Downloaded {len(lines)} file names.")
    return len(lines)
