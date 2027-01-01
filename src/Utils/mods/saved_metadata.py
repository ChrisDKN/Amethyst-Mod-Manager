"""Parsed ``meta.ini`` contents kept on disk, so launches can skip parsing them."""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path


_FORMAT = 1
# A file edited again within one timestamp tick would look unchanged, so only
# files that have been left alone for this long are saved.
_SETTLE_NS = 3_000_000_000
_UNSET = object()
_active = threading.local()


class PercentEscapes(configparser.Interpolation):
    """Read ``%%`` as ``%`` and keep any other ``%``, as other tools do not escape it."""

    def before_get(self, parser, section, option, value, defaults):
        return value.replace("%%", "%")


class IniSections:
    """Read-only stand-in for a ``meta.ini`` parser."""

    __slots__ = ("_data", "_parser")

    def __init__(self, data: dict[str, dict[str, str | None]]):
        self._data = data
        self._parser = None

    @classmethod
    def from_parser(cls, parser) -> "IniSections | None":
        """Copy *parser*, or return None if it relies on defaults."""
        if parser.defaults():
            return None
        return cls({name: dict(parser.items(name, raw=True)) for name in parser.sections()})

    @property
    def data(self) -> dict[str, dict[str, str | None]]:
        return self._data

    def _full(self):
        """Build a real parser for anything the fast paths do not cover."""
        if self._parser is None:
            parser = configparser.ConfigParser(
                allow_no_value=True, strict=False, interpolation=PercentEscapes())
            parser.read_dict(self._data)
            self._parser = parser
        return self._parser

    def sections(self) -> list[str]:
        return list(self._data)

    def has_section(self, section) -> bool:
        return section in self._data

    def has_option(self, section, option) -> bool:
        return option.lower() in self._data.get(section, ())

    def options(self, section) -> list[str]:
        values = self._data.get(section)
        return self._full().options(section) if values is None else list(values)

    def get(self, section, option, *, raw=False, vars=None, fallback=_UNSET):
        if vars is None:
            values = self._data.get(section, {})
            key = option.lower()
            if key in values:
                value = values[key]
                return value if raw or value is None else value.replace("%%", "%")
            if fallback is not _UNSET:
                return fallback
        extra = {} if fallback is _UNSET else {"fallback": fallback}
        return self._full().get(section, option, raw=raw, vars=vars, **extra)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._full(), name)

    def __getitem__(self, section):
        return self._full()[section]

    def __contains__(self, section):
        return section in self._full()

    def __iter__(self):
        return iter(self._full())

    def __len__(self):
        return len(self._full())


def _stamp(signature) -> list[int]:
    # Device numbers can change between boots, so they are left out.
    mtime, ctime, size, _device, inode = signature
    return [mtime, ctime, size, inode]


def _valid_sections(data) -> bool:
    return isinstance(data, dict) and all(
        isinstance(values, dict) and all(
            value is None or isinstance(value, str) for value in values.values())
        for values in data.values())


class SavedMetadata:
    """The saved metadata of one staging folder, used by one reading thread."""

    def __init__(self, staging):
        self._staging = os.path.abspath(staging)
        self._entries = None
        self._new = {}

    def _file(self) -> Path:
        from Utils.config_paths import get_application_cache_dir
        name = hashlib.sha256(os.fsencode(self._staging)).hexdigest()[:32]
        return get_application_cache_dir("mod_metadata") / f"{name}.json"

    def _load(self) -> dict:
        try:
            saved = json.loads(self._file().read_bytes())
            if saved["format"] == _FORMAT and isinstance(saved["mods"], dict):
                return saved["mods"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            pass
        return {}

    def _mod_name(self, path: str) -> str | None:
        folder, name = os.path.split(path)
        parent, mod = os.path.split(folder)
        return mod if name == "meta.ini" and parent == self._staging else None

    @contextmanager
    def reading(self):
        """Let metadata reads on this thread use and extend the saved copy."""
        previous = getattr(_active, "saved", None)
        _active.saved = self
        try:
            yield self
        finally:
            _active.saved = previous
            self._entries = None

    def lookup(self, path: str, signature) -> IniSections | None:
        mod = self._mod_name(path)
        if mod is None:
            return None
        if self._entries is None:
            self._entries = self._load()
        entry = self._entries.get(mod)
        if (isinstance(entry, list) and len(entry) == 2
                and entry[0] == _stamp(signature) and _valid_sections(entry[1])):
            return IniSections(entry[1])
        return None

    def record(self, path: str, signature, sections: IniSections) -> None:
        mod = self._mod_name(path)
        if mod is not None and time.time_ns() - signature[1] >= _SETTLE_NS:
            self._new[mod] = [_stamp(signature), sections.data]

    def save(self) -> None:
        """Write newly parsed files, dropping mods that no longer exist."""
        if not self._new:
            return
        from Utils.atomic_write import write_atomic
        mods = self._load() | self._new
        self._new = {}
        mods = {name: entry for name, entry in mods.items()
                if os.path.exists(os.path.join(self._staging, name, "meta.ini"))}
        try:
            write_atomic(self._file(), json.dumps(
                {"format": _FORMAT, "mods": mods}, separators=(",", ":")).encode("ascii"))
        except OSError as exc:
            from Utils.app_log import app_log
            app_log(f"Could not save the mod metadata cache: {exc}")


def active_saved_metadata() -> SavedMetadata | None:
    return getattr(_active, "saved", None)
