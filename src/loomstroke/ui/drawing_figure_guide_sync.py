"""Refresh linked figure guides off the GUI thread, with page-local publication."""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from typing import Any

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QImage

from loomstroke.core.commands_layer_image_replace import ReplaceLayerImageCommand
from loomstroke.core.document_capture_guard import (
    DocumentCaptureDeferred,
    is_document_capture_blocked,
)
from loomstroke.core.drawing_figures.guide_links import GuideKind, guide_link

from .drawing_figure_guide_renderer import (
    FigureGuideProjection,
    figure_guide_projection,
    render_figure_guide,
)
from .three_d_preview_renderer import ThreeDPreviewRenderer

logger = logging.getLogger(__name__)

# The layer ID distinguishes figures even when their geometry or names match.
GuideKey = tuple[str, GuideKind, tuple]
GuideRequests = dict[GuideKey, FigureGuideProjection]


class DrawingFigureGuideSync(QObject):
    """Keep one outstanding render batch and only apply frames still in scope."""

    _render_finished = Signal()

    def __init__(self, canvas: Any, owner: QObject) -> None:
        super().__init__(owner)
        self.canvas = canvas
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="figure-guides")
        self._depth = ThreeDPreviewRenderer()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._refresh)
        self._render_finished.connect(self._render_completed, Qt.ConnectionType.QueuedConnection)
        self._observed_version = -1
        self._requests: GuideRequests = {}
        self._future: Future | None = None
        self._applied: dict[str, tuple[Any, GuideKey, FigureGuideProjection, int]] = {}
        self._failed: set[GuideKey] = set()
        self._closed = False
        canvas.composited_changed.connect(self._canvas_changed)
        canvas._figure_guide_sync = self
        owner.destroyed.connect(self.close)
        self.request()

    def _canvas_changed(self, _pixmap: Any) -> None:
        version = self.canvas._layer_cache_version
        if self._observed_version != version:
            self._observed_version = version
            self.request()

    def request(self) -> None:
        if not self._closed and not self._timer.isActive():
            self._timer.start()

    def _blocked(self) -> bool:
        return (
            self.canvas._in_transaction
            or self.canvas._active_history_group is not None
            or is_document_capture_blocked(self.canvas)
        )

    @staticmethod
    def _link(layer: Any) -> tuple[str, GuideKind] | None:
        if not getattr(layer, "locked", False) or getattr(layer, "native_cmyk", None) is not None:
            return None
        return guide_link(layer)

    def _plan(self) -> tuple[GuideRequests, dict[GuideKey, list[Any]]]:
        layers = {layer.id: layer for layer in self.canvas._flatten_layers()}
        requests: GuideRequests = {}
        targets: dict[GuideKey, list[Any]] = {}
        projections: dict[str, FigureGuideProjection | None] = {}
        for layer in layers.values():
            link = self._link(layer)
            if link is None or link[0] not in layers:
                continue
            source_id, kind = link
            if source_id not in projections:
                projections[source_id] = figure_guide_projection(self.canvas, layers[source_id])
            projection = projections[source_id]
            if projection is not None:
                key = (source_id, kind, projection.key)
                requests[key] = projection
                targets.setdefault(key, []).append(layer)
        return requests, targets

    def remember_created(
        self, layer: Any, source_id: str, kind: GuideKind, projection: FigureGuideProjection
    ) -> None:
        self._remember(layer, (source_id, kind, projection.key), projection)

    def _remember(self, layer: Any, key: GuideKey, projection: FigureGuideProjection) -> None:
        self._applied[layer.id] = layer, key, projection, layer.image.cacheKey()

    def _is_current(self, layer: Any, key: GuideKey) -> bool:
        frame = self._applied.get(layer.id)
        return (
            frame is not None
            and frame[0] is layer
            and frame[1] == key
            and frame[3] == layer.image.cacheKey()
        )

    def _render(self, requests: GuideRequests) -> dict[GuideKey, QImage | None]:
        images: dict[GuideKey, QImage | None] = {}
        for key, projection in requests.items():
            try:
                image = render_figure_guide(projection, key[1], self._depth)
                if image.isNull():
                    raise ValueError("Figure guide renderer returned an empty image")
                images[key] = image
            except (RuntimeError, ValueError, MemoryError):
                logger.exception("Could not refresh the %s figure guide", key[1])
                images[key] = None
        return images

    def _refresh(self) -> None:
        if self._blocked():
            self.request()
            return
        if self._future is not None and not self._future.done():
            return
        requests, targets = self._plan()
        active = {layer.id for layers in targets.values() for layer in layers}
        self._applied = {lid: frame for lid, frame in self._applied.items() if lid in active}
        self._failed.intersection_update(requests)
        if self._future is not None:
            future, self._future = self._future, None
            rendered, self._requests = self._requests, {}
            self._publish(future.result(), rendered, requests, targets)
        remaining = {
            key: request
            for key, request in requests.items()
            if key not in self._failed
            and any(not self._is_current(layer, key) for layer in targets[key])
        }
        if remaining:
            self._requests = remaining
            self._future = self._executor.submit(self._render, remaining)
            self._future.add_done_callback(self._notify_render_finished)

    def _notify_render_finished(self, _future: Future) -> None:
        if not self._closed:
            # The owner can be destroyed between the worker check and signal delivery.
            with suppress(RuntimeError):
                self._render_finished.emit()

    @Slot()
    def _render_completed(self) -> None:
        if not self._closed:
            self._timer.stop()
            self._refresh()

    def _publish(
        self,
        images: dict[GuideKey, QImage | None],
        rendered: GuideRequests,
        requests: GuideRequests,
        targets: dict[GuideKey, list[Any]],
    ) -> None:
        updates: list[tuple[Any, QImage]] = []
        latest = {key[:2]: key for key in requests}
        for key, image in images.items():
            current_key = latest.get(key[:2])
            if current_key is None:
                continue
            projection = rendered[key]
            if key != current_key and not projection.precedes_live_frame(requests[current_key]):
                continue
            if image is None:
                if key == current_key:
                    self._failed.add(key)
                continue
            for layer in targets[current_key]:
                saved = self._applied.get(layer.id)
                would_rewind_live = saved is not None and projection.precedes_live_frame(saved[2])
                if would_rewind_live or self._is_current(layer, key):
                    continue
                self._applied[layer.id] = layer, key, projection, image.cacheKey()
                updates.append((layer, image))
        ReplaceLayerImageCommand.refresh_derived_images(self.canvas, updates)

    async def capture(self, layers: list[Any]) -> dict[str, QImage]:
        """Use the same pose for all inputs, even before their display refresh."""
        linked = [(layer, link) for layer in layers if (link := self._link(layer)) is not None]
        if self._closed or not linked:
            return {}
        if self._blocked():
            raise DocumentCaptureDeferred()
        snapshots: dict[str, QImage] = {}
        requests: GuideRequests = {}
        targets: dict[str, GuideKey] = {}
        for layer, link in linked:
            source_id, kind = link
            source = self.canvas._get_layer_by_id(source_id)
            projection = figure_guide_projection(self.canvas, source)
            if projection is None:
                continue
            key = (source_id, kind, projection.key)
            if self._is_current(layer, key):
                snapshots[layer.id] = layer.image
            else:
                requests[key] = projection
                targets[layer.id] = key
        if not requests:
            return snapshots
        future = self._future
        if future is None or not requests.keys() <= self._requests.keys():
            future = self._executor.submit(self._render, requests)
        images = await asyncio.shield(asyncio.wrap_future(future))
        if self._closed or any(
            self.canvas._get_layer_by_id(layer.id) is not layer for layer in layers
        ):
            raise ValueError("The input layers changed during figure guide capture")
        for layer_id, key in targets.items():
            image = images[key]
            if image is None:
                raise ValueError(f"Could not render the linked {key[1]} guide")
            snapshots[layer_id] = image
        return snapshots

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._timer.stop()
        self.canvas.composited_changed.disconnect(self._canvas_changed)
        if getattr(self.canvas, "_figure_guide_sync", None) is self:
            del self.canvas._figure_guide_sync
        self._requests.clear()
        self._applied.clear()
        self._future = None
        try:
            self._executor.submit(self._depth.release)
        except RuntimeError:
            # During interpreter teardown the executor has already joined its workers.
            self._depth.release()
        self._executor.shutdown(wait=False)


def bind_figure_guide_sync(canvas: Any, owner: QObject) -> DrawingFigureGuideSync | None:
    if not callable(getattr(canvas, "_flatten_layers", None)) or not hasattr(
        canvas, "composited_changed"
    ):
        return None
    binding = getattr(canvas, "_figure_guide_sync", None)
    return binding if binding is not None else DrawingFigureGuideSync(canvas, owner)
