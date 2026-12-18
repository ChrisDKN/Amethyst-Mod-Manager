"""Cached Qt icons with plugin asset overrides."""

from __future__ import annotations

from PySide6.QtGui import QIcon, QPixmap, QTransform, QPainter, QColor
from PySide6.QtCore import QSize, Qt

from amethyst_plugins.icons import icon_path

_cache: dict[tuple[str, int], QIcon] = {}
_ICON_CACHE_LIMIT = 256


def _cache_set(cache, key, value, limit):
    """Insert with FIFO eviction so icon variants cannot grow without bound."""
    if key not in cache and len(cache) >= limit:
        cache.pop(next(iter(cache)))
    cache[key] = value


def icon(name: str, size: int = 18, color: str | None = None) -> QIcon:
    """Return a QIcon for icons/<name> scaled to *size* px (square).

    When *color* is given the opaque pixels are recoloured to it (alpha shape
    preserved), so a mono glyph like the gear can follow the theme foreground
    and stay visible in both light and dark modes.

    Missing files yield an empty QIcon (button shows text only).
    """
    path = icon_path(name)
    key = (f"{path}#{color or ''}", size)
    cached = _cache.get(key)
    if cached is not None:
        return cached
    if not path.is_file():
        ic = QIcon()
    else:
        pm = QPixmap(str(path))
        if not pm.isNull():
            pm = pm.scaled(QSize(size, size), Qt.KeepAspectRatio,
                           Qt.SmoothTransformation)
            if color:
                tinted = QPixmap(pm.size())
                tinted.fill(Qt.transparent)
                p = QPainter(tinted)
                p.drawPixmap(0, 0, pm)          # original (for its alpha shape)
                p.setCompositionMode(QPainter.CompositionMode_SourceIn)
                p.fillRect(tinted.rect(), QColor(color))
                p.end()
                pm = tinted
        ic = QIcon(pm)
    _cache_set(_cache, key, ic, _ICON_CACHE_LIMIT)
    return ic


_exe_icon_cache: dict[tuple[str, float], "QIcon | None"] = {}
_EXE_ICON_CACHE_LIMIT = 128


def launcher_provider_icon(path, size: int = 18) -> QIcon:
    image = QIcon(str(path)) if path else QIcon()
    return image if not image.pixmap(size, size).isNull() else icon("plugins.png", size)


def exe_icon(path, size: int = 18) -> "QIcon | None":
    """Return the QIcon embedded in a Windows .exe, or None.

    Parses the PE icon resource (Utils.executables.icon) into .ico bytes and loads them
    via QImage so the exe entries in the play-bar dropdown carry their own icon.
    Cached by (path, mtime); None is cached too so a bad exe isn't reparsed.
    """
    from pathlib import Path as _Path
    p = _Path(path)
    try:
        key = (str(p), p.stat().st_mtime)
    except OSError:
        return None
    if key in _exe_icon_cache:
        return _exe_icon_cache[key]
    ic: "QIcon | None" = None
    try:
        from Utils.executables.icon import extract_exe_icon
        from PySide6.QtGui import QImage
        blob = extract_exe_icon(p)
        if blob:
            img = QImage.fromData(blob, "ICO")
            if not img.isNull():
                pm = QPixmap.fromImage(img).scaled(
                    QSize(size, size), Qt.KeepAspectRatio,
                    Qt.SmoothTransformation)
                if not pm.isNull():
                    ic = QIcon(pm)
    except Exception:
        ic = None
    _cache_set(_exe_icon_cache, key, ic, _EXE_ICON_CACHE_LIMIT)
    return ic


def hamburger_icon(size: int = 18, color: str = "#ffffff") -> QIcon:
    """Return a drawn 3-bar 'hamburger' menu QIcon tinted to *color*.

    No PNG asset exists for this; drawing it keeps the glyph crisp at any size
    and theme-tintable. Used for the play-bar exe-menu button so it reads as a
    menu of run-exe actions rather than a second settings gear."""
    key = (f"__hamburger#{color}", size)
    cached = _cache.get(key)
    if cached is not None:
        return cached
    pm = QPixmap(QSize(size, size))
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, False)
    thickness = max(1, round(size / 9))
    inset = round(size * 0.22)
    width = size - inset * 2
    col = QColor(color)
    # Three evenly spaced bars at ~28% / 50% / 72% of the height.
    for frac in (0.28, 0.5, 0.72):
        y = round(size * frac - thickness / 2)
        p.fillRect(inset, y, width, thickness, col)
    p.end()
    ic = QIcon(pm)
    _cache_set(_cache, key, ic, _ICON_CACHE_LIMIT)
    return ic


def icon_rotated(name: str, degrees: int, size: int = 18,
                 color: str | None = None) -> QIcon:
    """Return a QIcon for icons/<name> rotated *degrees* clockwise, scaled to
    *size* px, optionally recoloured to *color* (tints the opaque pixels while
    keeping the alpha shape). Used e.g. for up/down chevrons from arrow.png."""
    path = icon_path(name)
    key = (f"{path}@{degrees}#{color or ''}", size)
    cached = _cache.get(key)
    if cached is not None:
        return cached
    if not path.is_file():
        ic = QIcon()
    else:
        pm = QPixmap(str(path))
        if not pm.isNull():
            if degrees:
                pm = pm.transformed(QTransform().rotate(degrees),
                                    Qt.SmoothTransformation)
            pm = pm.scaled(QSize(size, size), Qt.KeepAspectRatio,
                           Qt.SmoothTransformation)
            if color:
                tinted = QPixmap(pm.size())
                tinted.fill(Qt.transparent)
                p = QPainter(tinted)
                p.drawPixmap(0, 0, pm)          # original (for its alpha shape)
                p.setCompositionMode(QPainter.CompositionMode_SourceIn)
                p.fillRect(tinted.rect(), QColor(color))
                p.end()
                pm = tinted
        ic = QIcon(pm)
    _cache_set(_cache, key, ic, _ICON_CACHE_LIMIT)
    return ic
