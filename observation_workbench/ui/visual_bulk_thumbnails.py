"""Bounded, asynchronous thumbnail loading for the Visual Bulk Identify grid.

Downloads go through the shared disk ``ImageCache`` (so thumbnails are reused
across sessions and by other windows) and are decoded and downscaled on a
private worker pool.  Only small/medium renditions are fetched; the grid never
pulls originals.  Decoded pixmaps live in a byte-bounded LRU, and requests for
thumbnails that have scrolled out of view are dropped before they start.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Callable, Optional

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QImage, QPixmap

from observation_workbench.api.client import INatClient
from observation_workbench.models import StudyPhoto
from observation_workbench.services.image_cache import ImageCache
from observation_workbench.ui.bulk_disagree_dialogs import (
    _detect_image_ext,
    _photo_fetch_target,
)

log = logging.getLogger(__name__)

# iNaturalist renditions: small is 240 px on the long edge, medium 500 px.
BUCKET_SMALL = "small"
BUCKET_MEDIUM = "medium"
_BUCKET_MAX_EDGE = {BUCKET_SMALL: 240, BUCKET_MEDIUM: 500}
_MAX_THREADS = 6


def bucket_for_pixels(device_pixels: int) -> str:
    return BUCKET_SMALL if device_pixels <= 260 else BUCKET_MEDIUM


# Pools of closed windows, kept alive until their running jobs finish so
# destroying them never blocks the GUI thread waiting on network I/O.
_RETIRED_POOLS: list[QThreadPool] = []


def retire_pool(pool: QThreadPool) -> None:
    """Drop queued jobs and keep ``pool`` alive until its running jobs end."""
    pool.clear()
    _RETIRED_POOLS[:] = [p for p in _RETIRED_POOLS if p.activeThreadCount() > 0]
    if pool.activeThreadCount() > 0:
        _RETIRED_POOLS.append(pool)


class _ThumbSignals(QObject):
    done = Signal(int, int, str, object)  # generation, photo_id, bucket, QImage|None


class _ThumbWorker(QRunnable):
    def __init__(
        self,
        generation: int,
        photo: StudyPhoto,
        bucket: str,
        client: INatClient,
        cache: ImageCache,
        is_current: Callable[[int], bool],
    ) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self.generation = generation
        self.photo = photo
        self.bucket = bucket
        self.client = client
        self.cache = cache
        self.is_current = is_current
        self.signals = _ThumbSignals()

    def run(self) -> None:
        image: Optional[QImage] = None
        try:
            if self.is_current(self.generation):
                image = self._load()
        except Exception as exc:  # network/decoding errors are per-thumbnail
            log.debug(
                "Thumbnail photo=%s failed: %s", self.photo.photo_id, type(exc).__name__
            )
            image = None
        self.signals.done.emit(self.generation, self.photo.photo_id, self.bucket, image)

    def _load(self) -> Optional[QImage]:
        target = _photo_fetch_target(self.photo, self.bucket)
        if target is None:
            return None
        size, url = target
        data = self.cache.get(self.photo.photo_id, size)
        if data is None:
            data = self.client.download_image(url)
            if not data:
                return None
            self.cache.put(self.photo.photo_id, size, data, _detect_image_ext(data))
        image = QImage.fromData(data)
        if image.isNull():
            self.cache.remove(self.photo.photo_id, size)
            return None
        edge = _BUCKET_MAX_EDGE.get(self.bucket, 500)
        if max(image.width(), image.height()) > edge:
            image = image.scaled(
                edge,
                edge,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        return image


class ThumbnailLoader(QObject):
    """Per-window thumbnail cache with drop-when-scrolled-away requests."""

    ready = Signal(int)  # photo_id

    def __init__(
        self,
        client: INatClient,
        cache: ImageCache,
        *,
        max_bytes: int = 192 * 1024 * 1024,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._client = client
        self._cache = cache
        self._max_bytes = max(8 * 1024 * 1024, int(max_bytes))
        # Unparented and retired on shutdown (see retire_pool).
        self._pool = QThreadPool()
        self._pool.setMaxThreadCount(_MAX_THREADS)
        self._generation = 0
        self._pixmaps: OrderedDict[tuple[int, str], QPixmap] = OrderedDict()
        self._bytes = 0
        self._pending: dict[tuple[int, str], _ThumbWorker] = {}
        self._failed: set[tuple[int, str]] = set()

    def shutdown(self) -> None:
        self._generation += 1
        self._pending.clear()
        retire_pool(self._pool)

    def pixmap(self, photo_id: int, bucket: str) -> Optional[QPixmap]:
        """Best decoded thumbnail; falls back to the other rendition if loaded."""
        for key in ((photo_id, bucket), (photo_id, _other(bucket))):
            pixmap = self._pixmaps.get(key)
            if pixmap is not None:
                self._pixmaps.move_to_end(key)
                return pixmap
        return None

    def has_exact(self, photo_id: int, bucket: str) -> bool:
        return (photo_id, bucket) in self._pixmaps

    def failed(self, photo_id: int, bucket: str) -> bool:
        return (photo_id, bucket) in self._failed

    def request(self, photo: StudyPhoto, bucket: str, priority: int = 0) -> None:
        key = (photo.photo_id, bucket)
        if key in self._pixmaps or key in self._pending or key in self._failed:
            return
        worker = _ThumbWorker(
            self._generation,
            photo,
            bucket,
            self._client,
            self._cache,
            lambda generation: generation == self._generation,
        )
        worker.signals.done.connect(self._on_done)
        self._pending[key] = worker
        self._pool.start(worker, priority)

    def retain(self, wanted: set[tuple[int, str]]) -> None:
        """Drop queued (not yet running) requests that are no longer wanted."""
        for key in [key for key in self._pending if key not in wanted]:
            worker = self._pending[key]
            try:
                taken = self._pool.tryTake(worker)
            except RuntimeError:  # already ran; its result is on the way
                taken = False
            if taken:
                del self._pending[key]

    def retry_failed(self) -> None:
        self._failed.clear()

    def _on_done(self, generation: int, photo_id: int, bucket: str, image) -> None:
        key = (photo_id, bucket)
        self._pending.pop(key, None)
        if generation != self._generation:
            return
        if not isinstance(image, QImage) or image.isNull():
            self._failed.add(key)
            self.ready.emit(photo_id)
            return
        pixmap = QPixmap.fromImage(image)
        old = self._pixmaps.pop(key, None)
        if old is not None:
            self._bytes -= _pixmap_bytes(old)
        self._pixmaps[key] = pixmap
        self._bytes += _pixmap_bytes(pixmap)
        while self._bytes > self._max_bytes and len(self._pixmaps) > 1:
            _evicted_key, evicted = self._pixmaps.popitem(last=False)
            self._bytes -= _pixmap_bytes(evicted)
        self.ready.emit(photo_id)


def _other(bucket: str) -> str:
    return BUCKET_MEDIUM if bucket == BUCKET_SMALL else BUCKET_SMALL


def _pixmap_bytes(pixmap: QPixmap) -> int:
    return max(1, pixmap.width() * pixmap.height() * 4)
