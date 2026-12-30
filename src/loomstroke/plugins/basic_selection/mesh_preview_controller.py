"""Calculate mesh previews away from Qt's paint and pointer event thread."""

from __future__ import annotations

import logging
from threading import Event
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QRect, QRunnable, Qt, QThreadPool, Slot

from loomstroke.core.commands import (
    UpdateSelectionMaskCommand,
    _is_qimage_layer,
    _resolve_target_layer,
)
from loomstroke.core.selection_mesh import Mesh, prepare_mesh_sampler, warp_mesh_payload
from loomstroke.core.transform_resample_kernel import ResampleKernel

from ..common.page_context import page_context
from .projective_gpu_display import create_gpu_display
from .projective_preview import publish_warped_selection, update_preview_mask
from .selection_layer_preview import SelectionLayerFrame, SelectionLayerPreview
from .selection_worker_signals import SelectionWorkerSignals
from .warp_gpu_display import MeshGpuDisplay

if TYPE_CHECKING:
    from .rect_raster_controller import RasterTransformDragState
    from .rect_tool import BasicSelectionRectTool

logger = logging.getLogger(__name__)


class _MeshWorker(QRunnable):
    def __init__(
        self,
        payload: Any,
        mesh: Mesh,
        mask_mode: str,
        premultiplied: bool,
        canvas_size: tuple[int, int] | None,
        original: SelectionLayerFrame | None,
        duplicate: bool,
        expand_to_page: QRect | None,
        large_sample: Event,
        kernel: ResampleKernel = ResampleKernel.BILINEAR,
    ) -> None:
        super().__init__()
        self.payload = payload
        self.kernel = kernel
        self.mesh = mesh
        self.mask_mode = mask_mode
        self.premultiplied = premultiplied
        self.canvas_size = canvas_size
        self.original = original
        self.duplicate = duplicate
        self.expand_to_page = expand_to_page
        self.large_sample = large_sample
        self.frame: SelectionLayerFrame | None = None
        self.signals = SelectionWorkerSignals()

    def run(self) -> None:
        try:
            result = warp_mesh_payload(
                self.payload,
                self.mesh,
                premultiplied=self.premultiplied,
                mask_mode=self.mask_mode,
                canvas_size=self.canvas_size,
                on_large_sample=self.large_sample.set,
                kernel=self.kernel,
            )
            if result is not None and self.original is not None:
                self.frame = self.original.compose(
                    self.payload,
                    *result,
                    binary=self.mask_mode == "binary",
                    duplicate=self.duplicate,
                    additive=False,
                    page_bounds=self.expand_to_page,
                )
            self.signals.finished.emit(result, None)
        except Exception as error:
            self.signals.finished.emit(None, str(error))


class MeshPreviewController(QObject):
    def __init__(self, tool: BasicSelectionRectTool) -> None:
        super().__init__()
        self._tool = tool
        self._generation = 0
        self._running: tuple[int, Mesh, tuple[Any, ...], RasterTransformDragState | None] | None = (
            None
        )
        self._worker: _MeshWorker | None = None
        self._requested: Mesh | None = None
        # The mesh, its sampled result and the kernel that sampled it.
        self._cached: tuple[Mesh, Any, ResampleKernel] | None = None
        self._commit_requested = False
        self._display: SelectionLayerPreview | None = None
        self._display_canvas: Any | None = None
        self._duplicate = False
        self._large_sample = Event()
        self._prepare_when_idle = False
        # While set, drag positions are drawn by wgpu and only commits sample on the CPU.
        self._gpu: MeshGpuDisplay | None = None

    def begin_display(self, canvas: Any, source: SelectionLayerFrame) -> None:
        self._display = SelectionLayerPreview(source)
        self._display_canvas = canvas
        self._gpu = create_gpu_display(self._tool, canvas, source, MeshGpuDisplay)
        self._display.publish(canvas, source)

    def invalidate(self) -> None:
        self._generation += 1
        self._requested = None
        self._cached = None
        self._commit_requested = False

    def cancel(self) -> None:
        self.invalidate()
        self._gpu = None
        if self._display is not None:
            self._display.clear(self._display_canvas)
            self._display = self._display_canvas = None
        self.prepare_after_drag()

    def prepare_after_drag(self) -> None:
        """Spend the one-time compilation cost after the final worker and pointer release."""
        self._prepare_when_idle = True
        self._prepare_if_idle()

    def _prepare_if_idle(self) -> None:
        if self._running is not None or not self._prepare_when_idle:
            return
        self._prepare_when_idle = False
        if self._large_sample.is_set():
            self._large_sample.clear()
            prepare_mesh_sampler()

    def result(self, mesh: Mesh) -> Any | None:
        """The sample of ``mesh``; once released, only one taken with the commit kernel."""
        cached = self._cached
        if cached is None or cached[0] != mesh:
            return None
        if self._tool._transform_drag is None and cached[2] is not self._tool._commit_kernel():
            return None
        return cached[1]

    def request(self, mesh: Mesh) -> None:
        if self._duplicate != self._tool._transform_duplicate_latched:
            self.invalidate()
            self._duplicate = self._tool._transform_duplicate_latched
        self._requested = mesh
        if self._show_gpu(mesh) and self._tool._transform_drag is not None:
            # The shader already shows this position. Sample it for the commit
            # once the handle is released.
            return
        if self._running is None and self.result(mesh) is None:
            self._start(mesh)

    def finish_drag(self, mesh: Mesh) -> None:
        """Sample the released mesh with the commit kernel.

        GPU frames, or a sample taken during the drag, showed it. A calculation still
        running for the drag samples it again once it ends.
        """
        if self._running is None and self._requested == mesh and self.result(mesh) is None:
            self._start(mesh)

    def _show_gpu(self, mesh: Mesh) -> bool:
        gpu, display, host = self._gpu, self._display, self._tool.host_api
        if gpu is None or display is None or host is None:
            return False
        try:
            frame = gpu.frame(mesh, duplicate=self._duplicate)
        except RuntimeError:
            logger.warning("GPU mesh preview failed; using CPU frames", exc_info=True)
            self._gpu = None
            return False
        if frame is None:
            # An invalid mesh keeps the last valid frame on screen.
            return True
        canvas = host.canvas
        display.publish(canvas, frame)
        cached = self.result(mesh)
        if cached is not None:
            display.outline = None
            update_preview_mask(canvas, cached[1], cached[2], *self._page_size(canvas))
        else:
            display.outline = gpu.outline(mesh)
        self._tool._recompose_canvas()
        return True

    @staticmethod
    def _page_size(canvas: Any) -> tuple[int, int]:
        return UpdateSelectionMaskCommand._canvas_size(canvas)

    def commit_when_ready(self, mesh: Mesh) -> None:
        self.request(mesh)
        self._commit_requested = True
        if self.result(mesh) is not None:
            self._submit()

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

    def _start(self, mesh: Mesh) -> None:
        context = self._context()
        payload = self._tool._transform_payload
        host = self._tool.host_api
        if context is None or payload is None or host is None:
            return
        layer = _resolve_target_layer(host.canvas, None)
        premultiplied = _is_qimage_layer(layer)
        page = UpdateSelectionMaskCommand._canvas_size(host.canvas)
        expand = premultiplied and not self._tool._layer_transform.active
        worker = _MeshWorker(
            payload,
            mesh,
            self._tool._transform_mask_mode,
            premultiplied,
            None if expand else page,
            self._display.original if self._display is not None else None,
            self._duplicate,
            QRect(0, 0, *page) if expand else None,
            self._large_sample,
            self._tool._sampling_kernel(),
        )
        if self._gpu is not None:
            # The GPU shows the pixels; the worker samples for the selection and commit.
            worker.original = None
        worker.signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self._worker = worker
        self._running = (self._generation, mesh, context, self._tool._transform_drag)
        QThreadPool.globalInstance().start(worker)

    @Slot(object, object)
    def _finished(self, result: Any, error: Any) -> None:
        self._finish_preview(result, error)
        if self._tool._transform_drag is None:
            self._prepare_if_idle()

    def _finish_preview(self, result: Any, error: Any) -> None:  # noqa: PLR0911
        running = self._running
        worker = self._worker
        self._running, self._worker = None, None
        if running is None:
            return
        generation, mesh, context, drag = running
        if generation != self._generation:
            if self._requested is not None and self._requested == self._tool._transform_mesh:
                self.request(self._requested)
            return
        if context != self._context():
            host = self._tool.host_api
            if host is not None and (id(host.canvas), page_context(host)) == context[:2]:
                self._tool._cancel_transform_session()
            else:
                self.cancel()
            return
        current = self._tool._transform_mesh
        if current is None:
            return
        frame = worker.frame if worker is not None else None
        kernel = worker.kernel if worker is not None else ResampleKernel.BILINEAR
        if current != mesh:
            self._follow_current(drag, current, mesh, result, frame, kernel)
            return
        if error is not None or result is None:
            logger.error("Mesh transform failed: %s", error)
            self._commit_requested = False
            self._tool._notify_message("Unable to apply selection.")
            return
        self._accept(mesh, result, frame, kernel)

    def _accept(
        self, mesh: Mesh, result: Any, frame: SelectionLayerFrame | None, kernel: ResampleKernel
    ) -> None:
        self._cached = (mesh, result, kernel)
        # A sample taken during the drag shows the released mesh until the commit
        # kernel has sampled it.
        refine = self.result(mesh) is None
        if self._commit_requested and not refine:
            self._submit()
            return
        if self._gpu is not None:
            self._publish_selection(result)
        else:
            self._publish(result, frame)
        if refine:
            self._start(mesh)

    def _follow_current(  # noqa: PLR0913 - the finished sample and the current mesh
        self,
        drag: RasterTransformDragState | None,
        current: Mesh,
        completed: Mesh,
        result: Any,
        frame: SelectionLayerFrame | None,
        kernel: ResampleKernel,
    ) -> None:
        if self._commit_requested:
            self.commit_when_ready(current)
        elif self._gpu is not None:
            # GPU frames already show the handles; sample them once the drag ends.
            if self._tool._transform_drag is None and self.result(current) is None:
                self._start(current)
        else:
            self.request(current)
            self._show_drag_step(drag, current, completed, result, frame, kernel)

    def _show_drag_step(  # noqa: PLR0913 - the finished sample and the current mesh
        self,
        drag: RasterTransformDragState | None,
        current: Mesh,
        completed: Mesh,
        result: Any,
        frame: SelectionLayerFrame | None,
        kernel: ResampleKernel,
    ) -> None:
        # While the pointer keeps moving, a complete frame can be shown as the
        # next one is calculated. Only its own handle position can use it to commit.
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
        """Replace the mapped outline with the sampled selection of the shown mesh."""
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
