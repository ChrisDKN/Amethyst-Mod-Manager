"""A Nexus mod card using the shared card widgets.

`NexusModCard` mirrors the nexusmods.com browse card: cover image, title, author,
category, "updated X ago / uploaded date", a multi-line description, and a bottom
stats bar (endorsements / downloads / size), with View / Install buttons. It uses
the `#GameCard` chrome so it matches the rest of the Qt UI. Thumbnails are fetched
off the UI thread by the shared `ThumbnailLoader` and delivered back via a Qt signal (keyed by
mod_id), with a small in-memory LRU cache shared across the browser (mirrors the Tk
`IMG_CACHE_MAX`).

The gallery loads when a gallery arrow is used.
"""

from __future__ import annotations

from datetime import datetime, timezone

from PySide6.QtCore import Qt, QEvent, QCoreApplication, QSize
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QFrame, QCheckBox, QStyle, QToolButton, QToolTip,
)

from gui_qt.appearance.theme import active_palette, bind_theme_icon, _c, contrast_text
from Utils.ui import config as uc
from gui_qt.widgets.card_helpers import (
    CARD_W, CARD_H, IMG_W, IMG_H, _TwoLineLabel, _fmt_count, cap_summary, wrap_tooltip,
)


def _fmt_size_kb(kb: int) -> str:
    """File size in KB → human string (KB/MB/GB)."""
    kb = int(kb or 0)
    if kb <= 0:
        return ""
    if kb >= 1024 * 1024:
        return f"{kb / (1024 * 1024):.1f}GB"
    if kb >= 1024:
        return f"{kb / 1024:.1f}MB"
    return f"{kb}KB"


def _parse_iso(s: str):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def _ago(s: str) -> str:
    """ISO timestamp → '3 days ago' / '4 months ago' (matches the Nexus card)."""
    dt = _parse_iso(s)
    if dt is None:
        return ""
    now = datetime.now(timezone.utc)
    secs = max(0, (now - dt).total_seconds())
    mins = secs / 60
    hours = mins / 60
    days = hours / 24
    # Module-level fn (no QObject `self`), so translate via QCoreApplication.
    _t = lambda s: QCoreApplication.translate("nexus_mod_card", s)
    if days >= 365:
        v = int(days / 365)
        return (_t("{0} year ago") if v == 1 else _t("{0} years ago")).format(v)
    if days >= 30:
        v = int(days / 30)
        return (_t("{0} month ago") if v == 1 else _t("{0} months ago")).format(v)
    if days >= 1:
        v = int(days)
        return (_t("{0} day ago") if v == 1 else _t("{0} days ago")).format(v)
    if hours >= 1:
        v = int(hours)
        return (_t("{0} hour ago") if v == 1 else _t("{0} hours ago")).format(v)
    if mins >= 1:
        v = int(mins)
        return (_t("{0} minute ago") if v == 1 else _t("{0} minutes ago")).format(v)
    return _t("just now")


def _fmt_date(s: str) -> str:
    """Format a Nexus upload timestamp for display."""
    dt = _parse_iso(s)
    if dt is None:
        return ""
    return dt.strftime(uc.display_date_pattern())


class NexusModCard(QFrame):
    """One mod in the grid. *entry* is a NexusModInfo. Callbacks:
        on_view(entry)     - show the mod's details
        on_install(entry)  - download + install
        on_context(entry, global_pos) - show a right-click menu (optional)
    """

    def __init__(self, entry, on_view, on_install, on_context=None,
                 is_installed: bool = False, download_only: bool = False,
                 on_select=None, selected: bool = False, parent=None, *,
                 gallery_loader=None, gallery_key=None, on_expand=None):
        super().__init__(parent)
        self.setObjectName("GameCard")
        self.setFixedSize(CARD_W, CARD_H)
        self.entry = entry
        self._on_context = on_context
        self._installed = bool(is_installed)
        self._watching = False
        self._download_only = bool(download_only)
        self._gallery_loader = gallery_loader
        self._gallery_key = gallery_key
        self._gallery = None
        self._gallery_adult = bool(getattr(entry, "contains_adult_content", False))
        self._gallery_index = 0
        self._shown_gallery_index = 0
        self._gallery_step = None
        self._gallery_image_url = ""
        p = active_palette()
        self._pal = p

        v = QVBoxLayout(self)
        # QFrame's styled 1px border already insets the layout's content rect.
        # IMG_W matches that inner width so the cover cannot paint over it.
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        # --- cover image (full-bleed top) ----------------------------------
        self._img = QLabel()
        self._img.setObjectName("NexusCardImage")
        self._img.setAlignment(Qt.AlignCenter)
        self._img.setFixedSize(IMG_W, IMG_H)
        self._img.setText("…")
        v.addWidget(self._img)
        if gallery_loader is not None:
            self._gallery_arrows = (
                self._gallery_arrow("left.png", self.tr("Previous image"), -1),
                self._gallery_arrow("right.png", self.tr("Next image"), 1),
            )
            gallery_loader.ready.connect(self._on_gallery_ready)
            gallery_loader.invalidated.connect(self._on_gallery_invalidated)
            gallery_loader.thumbnails.finished.connect(self._on_gallery_image)
        if on_expand is not None:
            expand = self._image_button(self.tr("Open image viewer"), 30, 30)
            expand.move(IMG_W - expand.width() - 8, 8)
            expand.setIcon(QIcon.fromTheme(
                "view-fullscreen", expand.style().standardIcon(QStyle.SP_TitleBarMaxButton)))
            expand.clicked.connect(lambda: on_expand(entry, self._shown_gallery_index))
        self._select_cb = None
        self._select_press_pos = None
        if on_select is not None:
            cb = QCheckBox(self._img)
            cb.setObjectName("CardSelect")
            cb.setToolTip(self.tr("Select for Download selected"))
            cb.setAccessibleName(self.tr("Select {0} for Download selected").format(
                entry.name or f"Mod {entry.mod_id}"))
            cb.setCursor(Qt.PointingHandCursor)
            cb.setChecked(selected)
            cb.toggled.connect(lambda on: on_select(entry, on))
            cb.move(8, 8)
            self._select_cb = cb

        # --- body ----------------------------------------------------------
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(10, 8, 10, 8)
        bl.setSpacing(3)

        title = _TwoLineLabel(entry.name or f"Mod {entry.mod_id}")
        title.setObjectName("NexusCardTitle")
        title.setFixedHeight(36)
        bl.addWidget(title)

        if entry.author:
            author = QLabel(self.tr("by {0}").format(entry.author))
            author.setObjectName("NexusCardAuthor")
            author.setMaximumWidth(CARD_W - 20)
            bl.addWidget(author)

        if entry.category_name:
            cat = QLabel(entry.category_name)
            cat.setObjectName("NexusCardCategory")
            bl.addWidget(cat)

        # "updated X ago · uploaded date" (only the parts we have).
        ago = _ago(entry.updated_at)
        up = _fmt_date(entry.created_at)
        date_bits = []
        if ago:
            date_bits.append(f"⟳ {ago}")
        if up:
            date_bits.append(f"⬆ {up}")
        self._dates_label = None
        if date_bits:
            dates = QLabel("   ".join(date_bits))
            dates.setObjectName("NexusCardDates")
            bl.addWidget(dates)
            self._dates_label = dates

        # Description (the summary) - fills the remaining space, length-capped
        # (Nexus-style) with the full text word-wrapped in the tooltip.
        _summary = (entry.summary or "").strip()
        desc = QLabel(cap_summary(_summary))
        desc.setObjectName("NexusCardSummary")
        desc.setWordWrap(True)
        desc.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        if _summary:
            desc.setToolTip(wrap_tooltip(_summary))
        desc.setSizePolicy(desc.sizePolicy().horizontalPolicy(),
                           desc.sizePolicy().Policy.Ignored)
        bl.addWidget(desc, 1)

        # Stats bar: ♥ endorsements · ↓ downloads · ▢ size.
        sbits = [f"♥ {_fmt_count(entry.endorsement_count)}",
                 f"↓ {_fmt_count(entry.downloads_total)}"]
        size = _fmt_size_kb(getattr(entry, "file_size_kb", 0))
        if size:
            sbits.append(f"▢ {size}")
        stats = QLabel("    ".join(sbits))
        stats.setObjectName("NexusCardStats")
        bl.addWidget(stats)

        # Buttons: View (blue) + Install (green).
        row = QHBoxLayout()
        row.setSpacing(6)
        view = QPushButton(self.tr("View"))
        view.setObjectName("GameAddBtn")          # blue accent
        view.setCursor(Qt.PointingHandCursor)
        view.clicked.connect(lambda: on_view(entry))
        row.addWidget(view, 1)
        self._install_btn = QPushButton()
        self._install_btn.setObjectName("GameSelectBtn")    # green base style
        self._install_btn.setCursor(Qt.PointingHandCursor)
        self._install_btn.clicked.connect(lambda: on_install(entry))
        row.addWidget(self._install_btn, 1)
        bl.addLayout(row)
        self._apply_install_style()

        v.addWidget(body, 1)
        if on_select is not None:
            self.setCursor(Qt.PointingHandCursor)
            for child in self.findChildren(QWidget):
                if not isinstance(child, QAbstractButton):
                    child.installEventFilter(self)

    def refresh_date_format(self):
        if self._dates_label is None:
            return
        bits = []
        ago = _ago(self.entry.updated_at)
        uploaded = _fmt_date(self.entry.created_at)
        if ago:
            bits.append(f"⟳ {ago}")
        if uploaded:
            bits.append(f"⬆ {uploaded}")
        self._dates_label.setText("   ".join(bits))

    def set_selected(self, selected: bool) -> None:
        if self._select_cb is None:
            return
        blocked = self._select_cb.blockSignals(True)
        self._select_cb.setChecked(selected)
        self._select_cb.blockSignals(blocked)

    def _toggle_selected(self):
        if self._select_cb is not None:
            self._select_cb.toggle()

    def _finish_select_click(self, event):
        start = self._select_press_pos
        self._select_press_pos = None
        if (start is not None and
                (event.globalPosition().toPoint() - start).manhattanLength()
                <= QApplication.startDragDistance()):
            self._toggle_selected()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._select_cb is not None:
            self._select_press_pos = event.globalPosition().toPoint()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._select_cb is not None:
            self._finish_select_click(event)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def eventFilter(self, obj, event):
        if (self._select_cb is not None
                and event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease)
                and event.button() == Qt.LeftButton):
            if event.type() == QEvent.MouseButtonPress:
                self._select_press_pos = event.globalPosition().toPoint()
            elif event.type() == QEvent.MouseButtonRelease:
                self._finish_select_click(event)
                return True
        return super().eventFilter(obj, event)

    def set_installed(self, installed: bool) -> None:
        if bool(installed) == self._installed:
            return
        self._installed = bool(installed)
        self._apply_install_style()

    def set_download_only(self, on: bool) -> None:
        """Install/Reinstall become Download/Redownload."""
        if bool(on) == self._download_only:
            return
        self._download_only = bool(on)
        self._apply_install_style()

    def set_watching(self, watching: bool) -> None:
        """A non-premium install is waiting for this mod's browser download -
        the Install button becomes a red Cancel (the click toggles the watch)."""
        if bool(watching) == self._watching:
            return
        self._watching = bool(watching)
        self._apply_install_style()

    def _apply_install_style(self):
        if self._watching:
            danger = _c(self._pal, "BTN_DANGER")
            self._install_btn.setText(self.tr("Cancel"))
            self._install_btn.setStyleSheet(
                f"QPushButton{{background:{danger}; color:{contrast_text(danger)}; font-weight:600;"
                f" border:none; border-radius:4px; padding:5px 0;}}"
                f"QPushButton:hover{{background:{danger};}}")
        elif self._installed:
            # Reinstall - orange (BTN_WARN), like the Downloads tab.
            warn = _c(self._pal, "BTN_WARN")
            self._install_btn.setText(self.tr("Redownload") if self._download_only
                                      else self.tr("Reinstall"))
            self._install_btn.setStyleSheet(
                f"QPushButton{{background:{warn}; color:{contrast_text(warn)}; font-weight:600;"
                f" border:none; border-radius:4px; padding:5px 0;}}"
                f"QPushButton:hover{{background:{warn};}}")
        else:
            # Install - clear the inline style so the green #GameSelectBtn QSS shows.
            self._install_btn.setText(self.tr("Download") if self._download_only
                                      else self.tr("Install"))
            if self._install_btn.styleSheet():
                self._install_btn.setStyleSheet("")

    def set_thumbnail(self, pm: QPixmap) -> None:
        if self._gallery_loader is not None and self._gallery_adult and not self._gallery_loader.show_adult:
            self._img.setText(self.tr("Adult images hidden"))
            return
        if not self._gallery_image_url and pm is not None and not pm.isNull():
            self._img.setPixmap(pm)

    def _image_button(self, label: str, width: int, height: int) -> QToolButton:
        button = QToolButton(self._img)
        button.setObjectName("NexusCardImageButton")
        button.setToolTip(label)
        button.setAccessibleName(label)
        button.setCursor(Qt.PointingHandCursor)
        button.setIconSize(QSize(16, 16))
        button.setFixedSize(width, height)
        return button

    def _gallery_arrow(self, icon_name: str, label: str, step: int) -> QToolButton:
        button = self._image_button(label, 30, 54)
        bind_theme_icon(button, icon_name, 16, "DROPDOWN_ARROW")
        x = 6 if step < 0 else IMG_W - button.width() - 6
        button.move(x, (IMG_H - button.height()) // 2)
        button.clicked.connect(lambda: self._cycle_gallery(step))
        return button

    def _cycle_gallery(self, step: int) -> None:
        if self._gallery is None:
            self._request_gallery(step)
        elif self._gallery:
            self._show_gallery_image((self._gallery_index + step) % len(self._gallery))

    def _request_gallery(self, step: int) -> None:
        self._gallery_step = step
        for button in self._gallery_arrows:
            button.setEnabled(False)
        self._gallery_loader.request(self._gallery_key)

    def _on_gallery_invalidated(self, all_galleries: bool) -> None:
        pending = self._gallery_step
        if not (all_galleries or self._gallery_adult or pending is not None):
            return
        had_gallery = self._gallery is not None
        if self._gallery_image_url:
            self._img.setText(self.tr("Loading image…"))
            self._gallery_image_url = ""
        self._gallery = None
        self._gallery_step = None
        hidden = self._gallery_adult and not self._gallery_loader.show_adult
        if hidden:
            self._img.setText(self.tr("Adult images hidden"))
        for button in self._gallery_arrows:
            button.setVisible(not hidden)
            button.setEnabled(True)
        if not hidden and self.isVisible() and (had_gallery or pending is not None):
            self._request_gallery(pending or 0)

    def _on_gallery_ready(self, key, gallery) -> None:
        if key != self._gallery_key or self._gallery_step is None:
            return
        step, self._gallery_step = self._gallery_step, None
        images = gallery.images if gallery is not None else None
        self._gallery = images
        if gallery is not None:
            self._gallery_adult = gallery.adult_content
        for button in self._gallery_arrows:
            button.setEnabled(True)
            button.setVisible(images is None or len(images) > 1)
        if images is None:
            self._show_gallery_error(self.tr("Could not load the gallery."))
        elif step == 0 and images:
            self._show_gallery_image(min(self._gallery_index, len(images) - 1))
        elif images and not getattr(self.entry, "picture_url", ""):
            self._show_gallery_image(0)
        elif images and len(images) > 1:
            self._cycle_gallery(step)
        elif self._gallery_adult and not images:
            self._img.setText(self.tr("No gallery images available."))

    def _show_gallery_image(self, index: int) -> None:
        self._gallery_index = index
        self._gallery_image_url = self._gallery[index].preview_url
        self._gallery_loader.thumbnails.request(0, self._gallery_image_url)

    def _on_gallery_image(self, url: str, pixmap) -> None:
        if url != self._gallery_image_url:
            return
        if pixmap is None:
            self._show_gallery_error(self.tr("Could not load this image."))
        else:
            self._shown_gallery_index = self._gallery_index
            self._img.setPixmap(pixmap)

    def _show_gallery_error(self, message: str) -> None:
        if self._img.isVisible():
            QToolTip.showText(self._img.mapToGlobal(self._img.rect().center()), message, self._img)

    def contextMenuEvent(self, event):
        if self._on_context is not None:
            self._on_context(self.entry, event.globalPos())
        else:
            super().contextMenuEvent(event)
