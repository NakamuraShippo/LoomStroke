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
from loomstroke.core.transform_resample_kernel import ResampleKernel

from ..common.page_context import page_context
from .projective_gpu_display import ProjectiveGpuDisplay, create_gpu_display
from .projective_preview import publish_warped_selection, update_preview_mask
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
        kernel: ResampleKernel = ResampleKernel.BILINEAR,
    ) -> None:
        super().__init__()
        self.payload, self.quad = payload, quad
        self.kernel = kernel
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

    def retarget_before_start(self, quad: Quad, kernel: ResampleKernel) -> bool:
        with self._start_lock:
            if not self._retargetable:
                return False
            self.quad, self.kernel = quad, kernel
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
            kernel=self.kernel,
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
        # Corners, their sampled result and the kernel that sampled it.
        self._cached: tuple[Quad, Any, ResampleKernel] | None = None
        self._commit_requested = False
        self._display: ProjectiveLayerPreview | None = None
        self._display_canvas: Any | None = None
        self._duplicate = False
        # While set, drag positions are drawn by wgpu and only commits sample on the CPU.
        self._gpu: ProjectiveGpuDisplay | None = None

    def begin_display(self, canvas: Any, source: SelectionLayerFrame) -> None:
        self._display = ProjectiveLayerPreview(
            source,
            getattr(canvas, "_selection_mask", None),
            getattr(canvas, "_selection_bounds", None),
        )
        self._display_canvas = canvas
        self._gpu = create_gpu_display(self._tool, canvas, source, ProjectiveGpuDisplay)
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
        self._gpu = None
        if self._display is not None:
            self._display.clear(self._display_canvas)
            self._display = self._display_canvas = None

    def result(self, quad: Quad) -> Any | None:
        """The sample of ``quad``; once released, only one taken with the commit kernel."""
        cached = self._cached
        if cached is None or cached[0] != quad:
            return None
        if self._tool._transform_drag is None and cached[2] is not self._tool._commit_kernel():
            return None
        return cached[1]

    def request(self, quad: Quad) -> None:
        if self._tool._transform_drag is not None or self._requested != quad:
            self._resume_display()
        if self._duplicate != self._tool._transform_duplicate_latched:
            self._invalidate()
            self._duplicate = self._tool._transform_duplicate_latched
        self._requested = quad
        if self._show_gpu(quad) and self._tool._transform_drag is not None:
            # The shader already shows this position. Sample it for the commit
            # once the corner is released.
            return
        if self._running is None and self.result(quad) is None:
            self._start(quad)

    def _show_gpu(self, quad: Quad) -> bool:
        gpu, display, host = self._gpu, self._display, self._tool.host_api
        if gpu is None or display is None or host is None:
            return False
        try:
            frame = gpu.frame(quad, duplicate=self._duplicate)
        except RuntimeError:
            logger.warning("GPU four-corner preview failed; using CPU frames", exc_info=True)
            self._gpu = None
            return False
        if frame is None:
            # Crossed or collapsed corners keep the last valid frame on screen.
            return True
        canvas = host.canvas
        display.publish(canvas, frame)
        cached = self.result(quad)
        if cached is not None:
            display.outline = None
            update_preview_mask(canvas, cached[1], cached[2], *self._page_size(canvas))
        else:
            display.outline = gpu.outline(quad)
        self._tool._recompose_canvas()
        return True

    @staticmethod
    def _page_size(canvas: Any) -> tuple[int, int]:
        return UpdateSelectionMaskCommand._canvas_size(canvas)

    def commit_when_ready(self, quad: Quad) -> None:
        self.request(quad)
        self._commit_requested = True
        if self.result(quad) is not None:
            self._submit()

    def finish_drag(self, quad: Quad) -> None:
        """Schedule the released corner as soon as the superseded calculation ends."""
        running, worker = self._running, self._worker
        if running is None:
            # GPU frames, or a sample taken during the drag, showed this position;
            # sample it with the commit kernel.
            if self._requested == quad and self.result(quad) is None:
                self._start(quad)
            return
        if (
            running is None
            or worker is None
            or self._requested != quad
            or self.result(quad) is not None
        ):
            return
        if self._display is not None and self._gpu is None:
            self._display.hold_presented()
        if worker.quad != quad and running[0] == self._generation and running[2] == self._context():
            if worker.retarget_before_start(quad, self._tool._sampling_kernel()):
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
            (self._display.original if self._display is not None and self._gpu is None else None),
            self._duplicate,
            QRect(0, 0, *page) if expand else None,
            released=after is not None,
            kernel=self._tool._sampling_kernel(),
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
            self._follow_current(drag, current, quad, result, frame, worker.kernel)
            return
        failed = error is not None or result is None
        self._resume_display(repaint=failed)
        if failed:
            logger.error("Projective transform failed: %s", error)
            self._commit_requested = False
            self._tool._notify_message("Unable to apply selection.")
            return
        self._accept(quad, result, frame, worker.kernel)

    def _accept(
        self, quad: Quad, result: Any, frame: SelectionLayerFrame | None, kernel: ResampleKernel
    ) -> None:
        self._cached = (quad, result, kernel)
        # A sample taken during the drag shows the released corners until the commit
        # kernel has sampled them.
        refine = self.result(quad) is None
        if self._commit_requested and not refine:
            self._submit()
            return
        if self._gpu is not None:
            self._publish_selection(result)
        else:
            self._publish(result, frame)
        if refine:
            self._start(quad)

    def _follow_current(  # noqa: PLR0913 - the finished sample and the current corners
        self,
        drag: RasterTransformDragState | None,
        current: Quad,
        completed: Quad,
        result: Any,
        frame: SelectionLayerFrame | None,
        kernel: ResampleKernel,
    ) -> None:
        if self._commit_requested:
            self.commit_when_ready(current)
        elif self._gpu is not None:
            # GPU frames already show the corners; sample them once the drag ends.
            if self._tool._transform_drag is None and self.result(current) is None:
                self._start(current)
        else:
            self.request(current)
            self._show_drag_step(drag, current, completed, result, frame, kernel)

    def _show_drag_step(  # noqa: PLR0913 - the finished sample and the current corners
        self,
        drag: RasterTransformDragState | None,
        current: Quad,
        completed: Quad,
        result: Any,
        frame: SelectionLayerFrame | None,
        kernel: ResampleKernel,
    ) -> None:
        # The next position is calculating. Show this frame only for the gesture
        # that requested it and cache it under its own corners.
        if (
            drag is not None
            and drag is self._tool._transform_drag
            and result is not None
            and self.result(current) is None
        ):
            self._cached = (completed, result, kernel)
            self._publish(result, frame)

    def _publish(self, result: Any, frame: SelectionLayerFrame | None) -> None:
        host = self._tool.host_api
        if host is not None and publish_warped_selection(host.canvas, result, self._display, frame):
            self._tool._recompose_canvas()

    def _publish_selection(self, result: Any) -> None:
        """Replace the mapped outline with the sampled selection of the shown position."""
        host = self._tool.host_api
        if host is None:
            return
        if self._display is not None:
            self._display.outline = None
        update_preview_mask(host.canvas, result[1], result[2], *self._page_size(host.canvas))
        self._tool._recompose_canvas()

    def _submit(self) -> None:
        self._commit_requested = False
        command = self._tool._build_transform_commit_command()
        if command is None:
            return
        self._tool._submit_ready_transform_command(command)
