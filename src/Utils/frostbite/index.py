"""Cached index of which bundles hold each resource of an installed game.

A current-format .fbmod names the resources it changes but not the bundles
they live in, so a merge has to look every resource up. Scanning the game
takes many seconds, so the result is kept in an SQLite file and rebuilt only
when the game's index files change.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Callable

from .binary import FormatError
from .bundle import read_bundle
from .game import GameData

_SCHEMA_VERSION = "6"
_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE superbundle (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
    catalogue_backed INTEGER NOT NULL, patched INTEGER NOT NULL);
CREATE TABLE bundle (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
    superbundle INTEGER NOT NULL REFERENCES superbundle(id));
CREATE TABLE resource (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL);
CREATE TABLE member (
    resource INTEGER NOT NULL, bundle INTEGER NOT NULL,
    PRIMARY KEY (resource, bundle)) WITHOUT ROWID;
CREATE TABLE toc_chunk (
    name TEXT NOT NULL, superbundle INTEGER NOT NULL, in_base INTEGER NOT NULL);
"""
_INDEXES = """
CREATE UNIQUE INDEX resource_name ON resource (kind, name);
CREATE INDEX bundle_name ON bundle (name);
CREATE INDEX toc_chunk_name ON toc_chunk (name);
"""
ProgressFn = Callable[[int, int], None]


def fingerprint(game: GameData) -> str:
    """Changes whenever an index file of the game is replaced."""
    digest = hashlib.sha1(_SCHEMA_VERSION.encode())
    for path in game.index_sources():
        if path.suffix.lower() != ".toc":
            continue
        stat = path.stat()
        digest.update(f"{path}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


class GameIndex:
    """Lookups over a built index. Chunk names are canonical GUID strings."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._db = connection

    @classmethod
    def open(cls, game: GameData, cache_path: Path,
             progress_fn: ProgressFn | None = None) -> "GameIndex":
        """Open the cached index at *cache_path*, rebuilding it when stale."""
        cache_path = Path(cache_path)
        wanted = fingerprint(game)
        if cache_path.is_file():
            try:
                connection = sqlite3.connect(cache_path)
                row = connection.execute(
                    "SELECT value FROM meta WHERE key = 'fingerprint'").fetchone()
                if row and row[0] == wanted:
                    return cls(connection)
                connection.close()
            except sqlite3.Error:
                pass
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        scratch = cache_path.with_name(cache_path.name + ".tmp")
        scratch.unlink(missing_ok=True)
        connection = sqlite3.connect(scratch)
        try:
            _build(connection, game, wanted, progress_fn)
        except BaseException:
            connection.close()
            scratch.unlink(missing_ok=True)
            raise
        connection.close()
        scratch.replace(cache_path)
        return cls(sqlite3.connect(cache_path))

    def close(self) -> None:
        self._db.close()

    def bundles_of(self, kind: str, name: str) -> list[str]:
        """Names of the bundles holding the ebx, res or chunk *name*."""
        rows = self._db.execute(
            "SELECT bundle.name FROM resource "
            "JOIN member ON member.resource = resource.id "
            "JOIN bundle ON bundle.id = member.bundle "
            "WHERE resource.kind = ? AND resource.name = ? ORDER BY bundle.id",
            (kind, name.lower()))
        return [row[0] for row in rows]

    def superbundles_of_bundle(self, bundle: str) -> list[str]:
        rows = self._db.execute(
            "SELECT superbundle.name FROM bundle JOIN superbundle "
            "ON superbundle.id = bundle.superbundle WHERE bundle.name = ? "
            "ORDER BY superbundle.id", (bundle.lower(),))
        return [row[0] for row in rows]

    def superbundles_listing_chunk(self, guid: str) -> list[str]:
        """Superbundles whose own chunk list (not a bundle) holds *guid*."""
        rows = self._db.execute(
            "SELECT superbundle.name FROM toc_chunk JOIN superbundle "
            "ON superbundle.id = toc_chunk.superbundle WHERE toc_chunk.name = ? "
            "ORDER BY superbundle.id", (guid.lower(),))
        return [row[0] for row in rows]

    def base_lists_chunk(self, guid: str) -> bool:
        """Whether a chunk list of the base game, not only the patch, holds *guid*."""
        row = self._db.execute(
            "SELECT 1 FROM toc_chunk WHERE name = ? AND in_base = 1 LIMIT 1",
            (guid.lower(),)).fetchone()
        return row is not None

    def bundle_names(self) -> list[str]:
        return [row[0] for row in self._db.execute("SELECT DISTINCT name FROM bundle")]

    def unreadable_bundles(self) -> int:
        """How many bundles the build had to leave out."""
        row = self._db.execute(
            "SELECT value FROM meta WHERE key = 'unreadable_bundles'").fetchone()
        return int(row[0]) if row else 0

    def binary_superbundles(self) -> list[str]:
        """Superbundles whose bundles carry their payloads themselves."""
        rows = self._db.execute(
            "SELECT name FROM superbundle WHERE catalogue_backed = 0 ORDER BY id")
        return [row[0] for row in rows]

    def counts(self) -> dict[str, int]:
        counts = {kind: count for kind, count in self._db.execute(
            "SELECT kind, COUNT(*) FROM resource GROUP BY kind")}
        counts["bundles"] = self._db.execute("SELECT COUNT(*) FROM bundle").fetchone()[0]
        counts["superbundles"] = self._db.execute(
            "SELECT COUNT(*) FROM superbundle").fetchone()[0]
        return counts


def _build(connection: sqlite3.Connection, game: GameData, stamp: str,
           progress_fn: ProgressFn | None) -> None:
    connection.executescript(_SCHEMA)
    superbundles = list(game.superbundles())
    bundle_id = unreadable = 0
    resources: dict[tuple[str, str], int] = {}

    def resource_id(kind: str, name: str) -> int:
        return resources.setdefault((kind, name), len(resources) + 1)

    for number, superbundle in enumerate(superbundles, 1):
        connection.execute(
            "INSERT INTO superbundle VALUES (?, ?, ?, ?)",
            (number, superbundle.name, int(superbundle.catalogue_backed),
             int(superbundle.patched)))
        in_base = superbundle.base_chunk_ids()
        connection.executemany(
            "INSERT INTO toc_chunk VALUES (?, ?, ?)",
            [(str(guid), number, int(guid in in_base)) for guid in superbundle.chunk_ids()])
        if superbundle.catalogue_backed:
            members: list[tuple[int, int]] = []
            bundles: list[tuple[int, str, int]] = []
            for entry, names in game.bundle_members(superbundle):
                bundle_id += 1
                bundles.append((bundle_id, entry["id"].lower(), number))
                members += [(resource_id(*key), bundle_id) for key in names]
            connection.executemany("INSERT INTO bundle VALUES (?, ?, ?)", bundles)
            connection.executemany("INSERT OR IGNORE INTO member VALUES (?, ?)", members)
        else:
            for entry, base, delta in game.binary_bundles(superbundle, headers_only=True):
                bundle_id += 1
                connection.execute("INSERT INTO bundle VALUES (?, ?, ?)",
                                   (bundle_id, entry["id"].lower(), number))
                if base is None and delta is None:
                    continue  # not installed, listed by name only
                try:
                    found = read_bundle(base, delta, payloads=False)
                except FormatError:
                    unreadable += 1
                    continue
                connection.executemany(
                    "INSERT OR IGNORE INTO member VALUES (?, ?)",
                    [(resource_id(*member.key), bundle_id) for member in found.members])
        if progress_fn is not None:
            progress_fn(number, len(superbundles))
    connection.executemany(
        "INSERT INTO resource VALUES (?, ?, ?)",
        ((number, kind, name) for (kind, name), number in resources.items()))
    connection.executescript(_INDEXES)
    connection.executemany("INSERT INTO meta VALUES (?, ?)", [
        ("fingerprint", stamp), ("unreadable_bundles", str(unreadable))])
    connection.commit()
