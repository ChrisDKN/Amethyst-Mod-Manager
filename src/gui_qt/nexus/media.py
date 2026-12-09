from __future__ import annotations

from collections import OrderedDict

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QListView, QListWidget, QListWidgetItem, QPushButton,
    QSizePolicy, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

from gui_qt.appearance.theme import _c, active_palette, bind_theme_icon
from gui_qt.previews.image_view import ImageView
from gui_qt.runtime.worker import run_in_worker
from gui_qt.widgets.card_helpers import ThumbnailLoader, wrap_tooltip
from gui_qt.widgets.eliding_label import ElidingLabel


class NexusGalleryLoader(QObject):
    ready = Signal(object, object)
    invalidated = Signal(bool)
    _loaded = Signal(object, object, object)

    def __init__(self, api, parent=None):
        super().__init__(parent)
        self._api = api
        self._show_adult = False
        self._pending = {}
        self._cache = OrderedDict()
        self.thumbnails = ThumbnailLoader(self)
        self.previews = ThumbnailLoader(self, crop_w=1280, crop_h=960,
                                        fit=True, cache_size=8)
        self._loaded.connect(self._on_loaded)
        app = QGuiApplication.instance()
        if isinstance(app, QGuiApplication):
            app.applicationStateChanged.connect(self._on_application_state)

    @property
    def show_adult(self) -> bool:
        return self._show_adult

    def set_show_adult(self, show_adult: bool) -> None:
        if show_adult != self._show_adult:
            self._show_adult = show_adult
            self._invalidate()

    def set_api(self, api) -> None:
        if api is not self._api:
            self._api = api
            self._cache.clear()
            self._invalidate(all_galleries=True)

    def _on_application_state(self, state) -> None:
        if state == Qt.ApplicationActive and self._show_adult:
            self._invalidate()

    def _invalidate(self, *, all_galleries: bool = False) -> None:
        self._pending.clear()
        self.invalidated.emit(all_galleries)

    def request(self, key: tuple[str, int]) -> None:
        if key in self._cache:
            self._cache.move_to_end(key)
            self.ready.emit(key, self._cache[key])
        elif self._api is None:
            self.ready.emit(key, None)
        elif key not in self._pending:
            token = object()
            self._pending[key] = token
            api = self._api
            show_adult = self._show_adult
            run_in_worker(
                lambda: (key, token, api.get_mod_gallery(*key, show_adult=show_adult)),
                self._loaded, name="nexus-mod-gallery", unpack=True, error_result=(key, token, None))

    def _on_loaded(self, key, token, gallery) -> None:
        if self._pending.get(key) is not token:
            return
        self._pending.pop(key)
        if gallery is not None and not gallery.adult_content:
            self._cache[key] = gallery
            if len(self._cache) > 64:
                self._cache.popitem(last=False)
        self.ready.emit(key, gallery)


class _ImagePreview(QLabel):
    def __init__(self):
        super().__init__()
        self._source = None
        self.setAlignment(Qt.AlignCenter)
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)

    def show_message(self, message: str) -> None:
        self._source = None
        self.setText(message)

    def show_image(self, pixmap) -> None:
        self._source = pixmap
        self._fit_image()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_image()

    def _fit_image(self) -> None:
        if self._source is not None:
            self.setPixmap(self._source.scaled(
                self.contentsRect().size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))


class NexusMediaTab(QWidget):
    def __init__(self, loader: NexusGalleryLoader, key: tuple[str, int], *,
                 expanded: bool = False):
        super().__init__()
        self._loader = loader
        self._key = key
        self._images = None
        self._adult_content = False
        self._loading = False
        self._started = False
        self._thumb_items = {}
        self._preview_url = ""
        self._opening_row = 0

        layout = QVBoxLayout(self)
        preview_row = QHBoxLayout()
        self._previous = self._arrow("left.png", self.tr("Previous image"), -1)
        preview_row.addWidget(self._previous, 0, Qt.AlignVCenter)
        self._preview = _ImagePreview()
        palette = active_palette()
        self._preview.setStyleSheet(
            f"background:{_c(palette, 'BG_DEEP')}; border-radius:6px;")
        self._image_view = ImageView() if expanded else None
        if self._image_view is not None:
            self._preview_stack = QStackedWidget()
            self._preview_stack.addWidget(self._preview)
            self._preview_stack.addWidget(self._image_view)
            preview_row.addWidget(self._preview_stack, 1)
            self._originals = ThumbnailLoader(self, crop_w=3840, crop_h=3840,
                                              fit=True, cache_size=1, upscale=False,
                                              max_workers=1)
            self._originals.finished.connect(self._on_original)
        else:
            self._originals = None
            preview_row.addWidget(self._preview, 1)
        self._next = self._arrow("right.png", self.tr("Next image"), 1)
        preview_row.addWidget(self._next, 0, Qt.AlignVCenter)
        layout.addLayout(preview_row, 1)

        self._caption = ElidingLabel()
        self._caption.setTextFormat(Qt.PlainText)
        self._caption.setAlignment(Qt.AlignCenter)
        self._caption.hide()
        layout.addWidget(self._caption)

        self._strip = QListWidget()
        self._strip.setAccessibleName(self.tr("Gallery thumbnails"))
        self._strip.setViewMode(QListView.IconMode)
        self._strip.setFlow(QListView.LeftToRight)
        self._strip.setWrapping(False)
        self._strip.setMovement(QListView.Static)
        self._strip.setResizeMode(QListView.Adjust)
        self._strip.setIconSize(QSize(92, 46))
        self._strip.setHorizontalScrollMode(QListView.ScrollPerPixel)
        self._strip.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._strip.setFixedHeight(68 + self._strip.horizontalScrollBar().sizeHint().height())
        self._strip.currentRowChanged.connect(self._select_image)
        self._thumbnail_timer = QTimer(self)
        self._thumbnail_timer.setSingleShot(True)
        self._thumbnail_timer.timeout.connect(self._load_visible_thumbnails)
        self._strip.viewport().installEventFilter(self)
        self._strip.horizontalScrollBar().valueChanged.connect(self._schedule_thumbnails)
        self._strip.hide()
        layout.addWidget(self._strip)

        self._retry = QPushButton(self.tr("Retry"))
        self._retry.clicked.connect(self._retry_load)
        self._retry.hide()
        layout.addWidget(self._retry, 0, Qt.AlignHCenter)

        loader.ready.connect(self._on_gallery)
        loader.invalidated.connect(self._on_invalidated)
        loader.thumbnails.finished.connect(self._on_thumbnail)
        loader.previews.finished.connect(self._on_preview)

    def _arrow(self, icon_name: str, label: str, step: int) -> QToolButton:
        button = QToolButton()
        button.setIconSize(QSize(16, 16))
        button.setFixedSize(30, 44)
        bind_theme_icon(button, icon_name, 16, "DROPDOWN_ARROW")
        button.setToolTip(label)
        button.setAccessibleName(label)
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(lambda: self._step(step))
        button.hide()
        return button

    def uses_gallery(self, loader: NexusGalleryLoader, key: tuple[str, int]) -> bool:
        return self._loader is loader and self._key == key

    def open_at(self, row: int) -> None:
        self._opening_row = row
        if self._images:
            self._set_row(min(row, len(self._images) - 1))
        else:
            self.load()

    def load(self) -> None:
        self._started = True
        if self._images is not None or self._loading:
            return
        if self._adult_content and not self._loader.show_adult:
            self._images = ()
            self._preview.show_message(self.tr("Adult images hidden"))
            return
        self._loading = True
        self._retry.hide()
        self._preview.show_message(self.tr("Loading gallery…"))
        self._loader.request(self._key)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._started:
            if self._adult_content and self._images is not None:
                self._on_invalidated(False)
            else:
                self.load()
            self._schedule_thumbnails()

    def eventFilter(self, obj, event):
        if obj is self._strip.viewport() and event.type() == QEvent.Resize:
            self._schedule_thumbnails()
        return super().eventFilter(obj, event)

    def _on_invalidated(self, all_galleries: bool) -> None:
        if not self._started or not (all_galleries or self._adult_content or self._loading):
            return
        if self._strip.currentRow() >= 0:
            self._opening_row = self._strip.currentRow()
        self._images = None
        self._loading = False
        self._preview_url = ""
        self._thumb_items.clear()
        self._strip.clear()
        self._strip.hide()
        self._previous.hide()
        self._next.hide()
        self._caption.hide()
        self._retry.hide()
        self._show_loading_image()
        if self.isVisible():
            self.load()

    def _retry_load(self) -> None:
        if self._images:
            self._select_image(self._strip.currentRow())
        else:
            self.load()

    def _on_gallery(self, key, gallery) -> None:
        if key != self._key or not self._loading:
            return
        self._loading = False
        if gallery is None:
            self._preview.show_message(self.tr("Could not load the gallery."))
            self._retry.show()
            return
        self._adult_content = gallery.adult_content
        images = self._images = gallery.images
        if not images:
            message = (self.tr("Adult images hidden") if self._adult_content and not self._loader.show_adult
                       else self.tr("No gallery images available."))
            self._preview.show_message(message)
            return

        for row, image in enumerate(images):
            item = QListWidgetItem(str(row + 1), self._strip)
            item.setSizeHint(QSize(104, 66))
            item.setTextAlignment(Qt.AlignCenter)
            if image.title:
                item.setToolTip(wrap_tooltip(image.title))
            self._thumb_items.setdefault(image.thumbnail_url, []).append(item)

        multiple = len(images) > 1
        self._strip.setVisible(multiple)
        self._previous.setVisible(multiple)
        self._next.setVisible(multiple)
        self._caption.show()
        self._set_row(min(self._opening_row, len(images) - 1))
        self._schedule_thumbnails()

    def _schedule_thumbnails(self) -> None:
        self._thumbnail_timer.start(0)

    def _load_visible_thumbnails(self) -> None:
        if not self._strip.isVisible() or not self._images:
            return
        viewport = self._strip.viewport().rect()
        for row, image in enumerate(self._images):
            item = self._strip.item(row)
            if item.icon().isNull() and self._strip.visualItemRect(item).intersects(viewport):
                self._loader.thumbnails.request(0, image.thumbnail_url)

    def _step(self, step: int) -> None:
        self._set_row((self._strip.currentRow() + step) % len(self._images))

    def _set_row(self, row: int) -> None:
        self._strip.setCurrentRow(row)
        self._strip.scrollToItem(self._strip.currentItem())

    def _select_image(self, row: int) -> None:
        if row < 0 or not self._images:
            return
        image = self._images[row]
        count = self.tr("{0} of {1}").format(row + 1, len(self._images))
        caption = f"{count}  •  {image.title}" if image.title else count
        self._caption.setText(caption)
        self._caption.setToolTip(wrap_tooltip(caption))
        self._retry.hide()
        self._show_loading_image()
        if self._originals is not None and image.full_url and image.full_url != image.preview_url:
            self._preview_url = image.full_url
            self._originals.request(0, self._preview_url)
            return
        self._preview_url = image.preview_url
        self._loader.previews.request(0, self._preview_url)

    def _show_loading_image(self) -> None:
        self._preview.show_message(self.tr("Loading image…"))
        if self._originals is not None:
            self._originals.discard_pending()
            self._preview_stack.setCurrentWidget(self._preview)
            self._image_view.set_image(None)

    def _on_thumbnail(self, url: str, pixmap) -> None:
        if pixmap is not None:
            for item in self._thumb_items.get(url, ()):
                item.setIcon(QIcon(pixmap))

    def _on_preview(self, url: str, pixmap) -> None:
        if url != self._preview_url:
            return
        if pixmap is None:
            self._preview.show_message(self.tr("Could not load this image."))
            self._retry.show()
        elif self._image_view is not None:
            self._image_view.set_image(pixmap)
            self._preview_stack.setCurrentWidget(self._image_view)
        else:
            self._preview.show_image(pixmap)

    def _on_original(self, url: str, pixmap) -> None:
        if url != self._preview_url:
            return
        if pixmap is None:
            image = self._images[self._strip.currentRow()]
            self._preview_url = image.preview_url
            self._loader.previews.request(0, self._preview_url)
        else:
            self._on_preview(url, pixmap)
