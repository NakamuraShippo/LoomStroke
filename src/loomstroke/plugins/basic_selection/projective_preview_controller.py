"""Calculate four-corner raster selection previews away from the UI thread."""

from __future__ import annotations

import logging
from concurrent.futures import Future
from threading import Event, Lock
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QRect, QRunnable, Qt, QThreadPool, Slot

from loomstroke.core.commands import (
    UpdateSelectionMaskCommand,
    _is_qimage_layer,
    _resolve_target_layer,
)
from loomstroke.core.selection_projective import Quad, warp_selection_payload

from ..common.page_context import page_context
from .projective_preview import publish_warped_selection
from .selection_layer_preview import ProjectiveLayerPreview, SelectionLayerFrame
from .selection_worker_signals import SelectionWorkerSignals

if TYPE_CHECKING:
    from .rect_raster_controller import RasterTransformDragState
    from .rect_tool import BasicSelectionRectTool

logger = logging.getLogger(__name__)


class _ProjectiveWorker(QRunnable):
    def __init__(
        self,
        payload: Any,
        quad: Quad,
        mask_mode: str,
        premultiplied: bool,
        canvas_size: tuple[int, int] | None,
        source: SelectionLayerFrame | None,
        duplicate: bool,
        expand_to_page: QRect | None,
        *,
        released: bool,
    ) -> None:
        super().__init__()
        self.payload, self.quad = payload, quad
        self.mask_mode, self.premultiplied = mask_mode, premultiplied
        self.canvas_size = canvas_size
        self.source = source
        self.duplicate = duplicate
        self.expand_to_page = expand_to_page
        self.result: Any | None = None
        self.frame: SelectionLayerFrame | None = None
        self.signals = SelectionWorkerSignals()
        self.calculated: Future[None] = Future()
        self.obsolete = Event()
        self._start_lock = Lock()
        self._retargetable = released

    def retarget_before_start(self, quad: Quad) -> bool:
        with self._start_lock:
            if not self._retargetable:
                return False
            self.quad = quad
            return True

    def discard(self) -> None:
        self.obsolete.set()
        self.frame = self.result = None

    def run(self) -> None:
        with self._start_lock:
            self._retargetable = False
        error = None
        try:
            if not self.obsolete.is_set():
                self._calculate()
        except Exception as exc:
            error = str(exc)
        if self.obsolete.is_set():
            self.frame = self.result = None
        self.calculated.set_result(None)
        self.signals.finished.emit(self, error)

    def _calculate(self) -> None:
        result = warp_selection_payload(
            self.payload,
            self.quad,
            premultiplied=self.premultiplied,
            mask_mode=self.mask_mode,
            canvas_size=self.canvas_size,
        )
        if result is not None and self.source is not None and not self.obsolete.is_set():
            self.frame = self.source.compose(
                self.payload,
                *result,
                binary=self.mask_mode == "binary",
                duplicate=self.duplicate,
                additive=False,
                page_bounds=self.expand_to_page,
            )
        self.result = result


class ProjectivePreviewController(QObject):
    def __init__(self, tool: BasicSelectionRectTool) -> None:
        super().__init__()
        self._tool = tool
        self._generation = 0
        self._running: tuple[int, Quad, tuple[Any, ...], RasterTransformDragState | None] | None = (
            None
        )
        self._worker: _ProjectiveWorker | None = None
        self._requested: Quad | None = None
        self._cached: tuple[Quad, Any] | None = None
        self._commit_requested = False
        self._display: ProjectiveLayerPreview | None = None
        self._display_canvas: Any | None = None
        self._duplicate = False

    def begin_display(self, canvas: Any, source: SelectionLayerFrame) -> None:
        self._display = ProjectiveLayerPreview(
            source,
            getattr(canvas, "_selection_mask", None),
            getattr(canvas, "_selection_bounds", None),
        )
        self._display_canvas = canvas
        self._display.publish(canvas, source)

    def _resume_display(self, *, repaint: bool = False) -> None:
        if self._display is not None and self._display.held is not None:
            self._display.held = None
            if repaint:
                self._tool._recompose_canvas()

    def _invalidate(self) -> None:
        self._resume_display()
        if self._worker is not None:
            self._worker.discard()
        self._generation += 1
        self._requested = None
        self._cached = None
        self._commit_requested = False

    def cancel(self) -> None:
        self._invalidate()
        if self._display is not None:
            self._display.clear(self._display_canvas)
            self._display = self._display_canvas = None

    def result(self, quad: Quad) -> Any | None:
        return self._cached[1] if self._cached is not None and self._cached[0] == quad else None

    def request(self, quad: Quad) -> None:
        if self._tool._transform_drag is not None or self._requested != quad:
            self._resume_display()
        if self._duplicate != self._tool._transform_duplicate_latched:
            self._invalidate()
            self._duplicate = self._tool._transform_duplicate_latched
        self._requested = quad
        if self._running is None and self.result(quad) is None:
            self._start(quad)

    def commit_when_ready(self, quad: Quad) -> None:
        self.request(quad)
        self._commit_requested = True
        if self.result(quad) is not None:
            self._submit()

    def finish_drag(self, quad: Quad) -> None:
        """Schedule the released corner as soon as the superseded calculation ends."""
        running, worker = self._running, self._worker
        if (
            running is None
            or worker is None
            or self._requested != quad
            or self.result(quad) is not None
        ):
            return
        if self._display is not None:
            self._display.hold_presented()
        if worker.quad != quad and running[0] == self._generation and running[2] == self._context():
            if worker.retarget_before_start(quad):
                self._running = (running[0], quad, running[2], None)
            else:
                self._start(quad, after=worker)

    def _context(self) -> tuple[Any, ...] | None:
        host = self._tool.host_api
        payload = self._tool._transform_payload
        if host is None or payload is None:
            return None
        layer = _resolve_target_layer(host.canvas, None)
        return (
            id(host.canvas),
            page_context(host),
            id(payload),
            getattr(layer, "id", None),
            self._tool._transform_mask_mode,
        )

    def _start(self, quad: Quad, *, after: _ProjectiveWorker | None = None) -> None:
        context = self._context()
        payload = self._tool._transform_payload
        host = self._tool.host_api
        if context is None or payload is None or host is None:
            return
        layer = _resolve_target_layer(host.canvas, None)
        premultiplied = _is_qimage_layer(layer)
        page = UpdateSelectionMaskCommand._canvas_size(host.canvas)
        expand = premultiplied and not self._tool._layer_transform.active
        worker = _ProjectiveWorker(
            payload,
            quad,
            self._tool._transform_mask_mode,
            premultiplied,
            None if expand else page,
            self._display.original if self._display is not None else None,
            self._duplicate,
            QRect(0, 0, *page) if expand else None,
            released=after is not None,
        )
        worker.signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self._worker = worker
        self._running = (self._generation, quad, context, self._tool._transform_drag)
        pool = QThreadPool.globalInstance()
        if after is None:
            pool.start(worker)
        else:
            after.obsolete.set()
            # Register on the GUI thread. If the old job already finished, start
            # before freeing its large buffers. Otherwise it schedules us, in series.
            after.calculated.add_done_callback(lambda _: pool.start(worker))
            after.frame = after.result = None

    @Slot(object, object)
    def _finished(self, worker: _ProjectiveWorker, error: Any) -> None:  # noqa: PLR0911
        running = self._running
        if running is None or worker is not self._worker:
            return
        self._running, self._worker = None, None
        generation, quad, context, drag = running
        if generation != self._generation:
            if self._requested is not None and self._requested == self._tool._transform_quad:
                self.request(self._requested)
            return
        if context != self._context():
            host = self._tool.host_api
            if host is not None and (id(host.canvas), page_context(host)) == context[:2]:
                self._tool._cancel_transform_session()
            else:
                self.cancel()
            return
        current = self._tool._transform_quad
        if current is None:
            return
        result, frame = worker.result, worker.frame
        if current != quad:
            if self._commit_requested:
                self.commit_when_ready(current)
            else:
                self.request(current)
                self._show_drag_step(drag, current, quad, result, frame)
            return
        failed = error is not None or result is None
        self._resume_display(repaint=failed)
        if failed:
            logger.error("Projective transform failed: %s", error)
            self._commit_requested = False
            self._tool._notify_message("Unable to apply selection.")
            return
        self._cached = (quad, result)
        if self._commit_requested:
            self._submit()
            return
        self._publish(result, frame)

    def _show_drag_step(
        self,
        drag: RasterTransformDragState | None,
        current: Quad,
        completed: Quad,
        result: Any,
        frame: SelectionLayerFrame | None,
    ) -> None:
        # The next position is calculating. Show this frame only for the gesture
        # that requested it and cache it under its own corners.
        if (
            drag is not None
            and drag is self._tool._transform_drag
            and result is not None
            and self.result(current) is None
        ):
            self._cached = (completed, result)
            self._publish(result, frame)

    def _publish(self, result: Any, frame: SelectionLayerFrame | None) -> None:
        host = self._tool.host_api
        if host is not None and publish_warped_selection(host.canvas, result, self._display, frame):
            self._tool._recompose_canvas()

    def _submit(self) -> None:
        self._commit_requested = False
        command = self._tool._build_transform_commit_command()
        if command is None:
            return
        self._tool._submit_ready_transform_command(command)
