from __future__ import annotations

import configparser
import csv
import html
from io import StringIO
from pathlib import Path
import re
from urllib.parse import urlsplit, urlunsplit

from Nexus.nexus_meta import NexusModMeta, normalise_game_domain, read_meta as read_nexus_meta
from Thunderstore.repositories import package_url
from Thunderstore.thunderstore_meta import parse_full_name, read_meta as read_package_meta
from Utils.downloads.core import fmt_size
from Utils.mods.metadata import read_meta_ini
from Utils.mods.modlist import read_modlist


def _read_optional(reader, path, **kwargs):
    try:
        return reader(path, **kwargs)
    except (OSError, ValueError, configparser.Error):
        return None


def _public_page(url, host):
    try:
        page = urlsplit(url)
        if (page.scheme in {"http", "https"}
                and page.hostname in {host, f"www.{host}"}
                and not (page.username or page.password)):
            return urlunsplit((page.scheme, page.hostname, page.path, "", ""))
    except ValueError:
        pass
    return ""


def _nexus_meta(path, cp):
    meta = _read_optional(read_nexus_meta, path)
    if meta is not None:
        return meta

    def value(key):
        try:
            return cp.get("General", key, fallback="") or ""
        except configparser.InterpolationError:
            return cp.get("General", key, fallback="", raw=True) or ""

    def number(key):
        try:
            return int(value(key))
        except ValueError:
            return 0

    return NexusModMeta(mod_id=number("modId"), file_id=number("fileId"),
                        version=value("version"), description=value("description"),
                        game_domain=value("gameName"), nexus_url=value("nexusUrl"),
                        author=value("author"), uploaded_by=value("uploadedBy"),
                        file_size=number("fileSize"))


def _metadata(path: Path, nexus_domain: str) -> dict:
    data = _read_optional(read_meta_ini, path)
    if data is None:
        return {}
    _, cp, _ = data
    row = {}
    sources = []
    urls = []
    file_size = 0

    if cp.has_section("General"):
        meta = _nexus_meta(path, cp)
        row["version"] = meta.version.strip()
        row["description"] = meta.description.strip()
        row["author"] = meta.author.strip() or meta.uploaded_by.strip()
        file_size = max(0, meta.file_size)
        if meta.mod_id > 0:
            row["nexus_mod_id"] = meta.mod_id
        if meta.file_id > 0:
            row["nexus_file_id"] = meta.file_id
        url = _public_page(meta.nexus_page_url if meta.mod_id > 0 else meta.nexus_url,
                           "nexusmods.com")
        match = re.fullmatch(r"/[a-zA-Z0-9_-]+/mods/([1-9][0-9]*)/?", urlsplit(url).path)
        if match is None or (meta.mod_id > 0 and int(match[1]) != meta.mod_id):
            url = ""
        if not url and meta.mod_id > 0:
            domain = normalise_game_domain(nexus_domain, preserve_case=True)
            if re.fullmatch(r"[a-zA-Z0-9_-]+", domain):
                url = f"https://www.nexusmods.com/{domain}/mods/{meta.mod_id}"
        if meta.mod_id > 0 or meta.file_id > 0 or url:
            sources.append("Nexus")
        if url:
            urls.append(url)

    if cp.has_section("modio") or any(cp.has_option("General", key) for key in (
            "modioModId", "modioFileId", "modioVersion", "modioProfileUrl")):
        from Utils.bg3.modio_loader import load_modio_module

        meta = _read_optional(load_modio_module("modio_meta").read_modio_meta, path)
        if meta is not None:
            if meta.mod_id > 0:
                row["modio_mod_id"] = meta.mod_id
            if meta.file_id > 0:
                row["modio_file_id"] = meta.file_id
            url = _public_page(meta.profile_url, "mod.io")
            if meta.mod_id > 0 or meta.file_id > 0 or url or meta.version:
                sources.append("mod.io")
                row["version"] = row.get("version") or meta.version.strip()
            if url:
                urls.append(url)

    for source, label in (("hexium", "Hexium"), ("thunderstore", "Thunderstore")):
        if not cp.has_section(source):
            continue
        meta = _read_optional(read_package_meta, path, source=source)
        if meta is None or not meta.package_id:
            continue
        sources.append(label)
        version = meta.version.strip() or parse_full_name(meta.full_name)[2]
        row[f"{source}_package"] = (
            f"{meta.package_id}-{version}" if version else meta.package_id)
        row["version"] = row.get("version") or version
        row["description"] = row.get("description") or meta.description.strip()
        row["author"] = row.get("author") or meta.namespace.strip()
        file_size = file_size or max(0, meta.file_size)
        if meta.community:
            try:
                urls.append(package_url(meta.community, meta.namespace, meta.name, source=source))
            except ValueError:
                pass

    if cp.has_section("ManagerPluginSource"):
        from amethyst_plugins.repositories import installed, source_key

        provider = _read_optional(installed, path)
        if provider is not None:
            sources.append(source_key(provider))
            values = provider["metadata"]
            row["version"] = row.get("version") or values.get("version", "")
            row["description"] = row.get("description") or values.get("description", "")
            row["author"] = row.get("author") or values.get("author", "").strip()
            file_size = file_size or max(0, provider["size_bytes"])

    if file_size:
        row["file_size"] = fmt_size(file_size)
    row["source"] = ", ".join(sources)
    row["source_urls"] = "\n".join(dict.fromkeys(urls))
    return row


def load_rows(modlist_path: Path, staging_dir: Path | None, *, nexus_domain: str = "") -> list[dict]:
    entries = [entry for entry in read_modlist(modlist_path)
               if not entry.is_separator and not entry.is_group_header]
    rows = []
    for index, entry in enumerate(entries):
        row = {"name": entry.name, "enabled": entry.enabled,
               "priority": len(entries) - 1 - index}
        if (staging_dir is not None and Path(entry.name).name == entry.name
                and entry.name not in {".", ".."}):
            path = staging_dir / entry.name / "meta.ini"
            if path.is_file():
                row.update(_metadata(path, nexus_domain))
        rows.append(row)
    return rows


def _display_text(value) -> str:
    return re.sub(r"[\ud800-\udfff\x00]", "\ufffd", str(value))


def _markdown_cell(value: str) -> str:
    value = html.escape(value, quote=False)
    value = re.sub(r"([\\|`*_~\[\]])", r"\\\1", value)
    return "<br>".join(value.splitlines())


def render(rows, fields, format_key, *, enabled_label="Enabled", disabled_label="Disabled") -> str:
    if not fields or not rows:
        return ""
    labels = [label for _, label in fields]
    values = []
    for row in rows:
        values.append([
            (enabled_label if row["enabled"] else disabled_label)
            if key == "enabled" else _display_text(row.get(key, ""))
            for key, _ in fields
        ])

    if format_key == "csv":
        stream = StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(labels)
        writer.writerows(values)
        return stream.getvalue()
    if format_key == "md":
        table = [labels, ["---"] * len(labels), *values]
        return "".join("| " + " | ".join(map(_markdown_cell, line)) + " |\n" for line in table)
    if format_key == "txt":
        if len(fields) == 1:
            return "\n".join(line[0] for line in values) + "\n"
        return "\n\n".join(
            "\n".join(f"{label}: " + value.replace("\n", "\n  ")
                      for label, value in zip(labels, line))
            for line in values
        ) + "\n"
    raise ValueError(f"Unknown mod list export format: {format_key}")
