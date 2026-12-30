"""Render an immutable selection warp and its layer frame off the UI thread."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QRect, QRunnable, Signal

from loomstroke.core import selection_cage_maps
from loomstroke.core.selection_cage import Cage
from loomstroke.core.selection_clipboard import SelectionPayload
from loomstroke.core.selection_depth_wrap import DepthWrap, prepare_depth_wrap
from loomstroke.core.selection_inverse_warp import warp_backing_fits, warp_inverse_payload
from loomstroke.core.selection_spine import Spine, prepare_spine
from loomstroke.core.transform_resample_kernel import ResampleKernel

from .selection_layer_preview import SelectionLayerFrame
from .selection_worker_signals import SelectionWorkerSignals
from .warp_handles import WarpShape

_WARP_KERNEL_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="selection-warp-compile")


def warm_cage_kernel() -> None:
    selection_cage_maps.prepare_map_kernel(_WARP_KERNEL_POOL)


class _WarpSignals(SelectionWorkerSignals):
    fold_warning = Signal(int, object)


class WarpPreviewWorker(QRunnable):
    def __init__(
        self,
        generation: int,
        shape: WarpShape,
        source: SelectionLayerFrame,
        payload: SelectionPayload,
        page_size: tuple[int, int],
        mask_mode: str,
        duplicate: bool,
        *,
        guides_only: bool,
        compose: bool = True,
        kernel: ResampleKernel = ResampleKernel.BILINEAR,
    ) -> None:
        super().__init__()
        self.generation = generation
        self.kernel = kernel
        self.shape = shape
        self.source = source
        self.payload = payload
        self.page_size = page_size
        self.mask_mode = mask_mode
        self.duplicate = duplicate
        self.guides_only = guides_only
        # A GPU-drawn session needs the sampled selection, not a composed layer.
        self.compose = compose
        self.signals = _WarpSignals()
        self.geometry = None
        self.frame = None

    def run(self) -> None:
        try:
            backing_bounds = (
                (
                    self.source.offset_x,
                    self.source.offset_y,
                    self.source.image.width(),
                    self.source.image.height(),
                ),
                (0, 0, *self.page_size),
                self.payload.bounds,
            )
            if isinstance(self.shape, Spine):
                geometry = prepare_spine(self.shape)
            elif isinstance(self.shape, Cage):
                geometry = self.shape.prepare()
            elif isinstance(self.shape, DepthWrap):
                if not warp_backing_fits(*backing_bounds, self.shape.bounds):
                    self.signals.finished.emit(None, None)
                    return
                geometry = prepare_depth_wrap(self.shape)
            else:
                geometry = self.shape
            self.geometry = geometry
            if isinstance(self.shape, Spine) and geometry.invalid_segments:
                self.signals.fold_warning.emit(self.generation, geometry)
            if self.guides_only:
                self.signals.finished.emit(None, None)
                return
            result = None
            if geometry.valid and warp_backing_fits(*backing_bounds, geometry.bounds):
                result = warp_inverse_payload(
                    self.payload,
                    geometry,
                    premultiplied=True,
                    mask_mode=self.mask_mode,
                    kernel=self.kernel,
                )
                if isinstance(self.shape, Cage) and geometry.warning:
                    self.signals.fold_warning.emit(self.generation, geometry)
            if result is not None and self.compose:
                self.frame = self.source.compose(
                    self.payload,
                    *result,
                    binary=self.mask_mode == "binary",
                    duplicate=self.duplicate,
                    additive=False,
                    page_bounds=QRect(0, 0, *self.page_size),
                )
            self.signals.finished.emit(result, None)
        except Exception as error:
            self.signals.finished.emit(None, str(error))
