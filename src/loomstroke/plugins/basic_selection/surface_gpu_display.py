"""GPU-resident display frames for ribbon and polar RGB raster selection drags.

As for a cage, the selected pixels and the cut layer are uploaded once per session.
A drag position carries a triangle mesh placed by the warp's forward map, whose
vertices hold their source positions (``selection_surface_gpu``). A ribbon whose cells
fold or overlap, and a shape the CPU sampler would refuse, stay on the CPU path, which
then composes its frames as before. The outline follows the same forward map.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import cv2
from numpy.typing import NDArray
from PySide6.QtCore import QRect, QRectF
from PySide6.QtGui import QPainterPath

from loomstroke.core.selection_clipboard import SelectionPayload
from loomstroke.core.selection_inverse_warp import warp_backing_fits, warp_inverse_payload
from loomstroke.core.selection_polar import PolarWarp
from loomstroke.core.selection_spine import Spine, prepare_spine
from loomstroke.core.selection_surface_gpu import (
    polar_gpu_warp,
    polar_outline_grid,
    spine_gpu_warp,
    spine_outline_grid,
)
from loomstroke.core.selection_warp_gpu import TriangleGpuWarp, WarpGpuFrame

from .selection_layer_preview import SelectionLayerFrame
from .warp_gpu_display import _WarpGpuSession

_Entry = tuple[TriangleGpuWarp, Callable[[], Any], Callable[[], NDArray | None]]


class SurfaceGpuDisplay(_WarpGpuSession):
    """Ribbon and polar frames: the GPU draws the warp's triangle mesh."""

    def __init__(
        self,
        source: SelectionLayerFrame,
        payload: SelectionPayload,
        *,
        mask_mode: str,
        page: tuple[int, int],
    ) -> None:
        super().__init__(source, payload, mask_mode=mask_mode, page=page)
        mask = self._pixels.mask
        # warp_inverse_payload uses cv2.remap only for a fully selected source.
        self._opaque = max(mask.shape) < 32767 and cv2.minMaxLoc(mask)[0] == 255
        self._backing = (
            (source.offset_x, source.offset_y, source.image.width(), source.image.height()),
            (0, 0, *page),
            payload.bounds,
        )
        self._last: tuple[Any, _Entry | None] | None = None

    def _entry(self, shape: Any) -> _Entry | None:
        if self._last is None or self._last[0] != shape:
            self._last = (shape, self._build(shape))
        return self._last[1]

    def _build(self, shape: Any) -> _Entry | None:
        if isinstance(shape, Spine):
            try:
                geometry = prepare_spine(shape)
            except ValueError:
                return None
            warp = spine_gpu_warp(geometry, opaque_source=self._opaque)
            entry = (warp, lambda: geometry, lambda: spine_outline_grid(geometry))
        elif isinstance(shape, PolarWarp):
            warp = polar_gpu_warp(shape, opaque_source=self._opaque)
            entry = (warp, lambda: shape, lambda: polar_outline_grid(shape))
        else:
            return None
        if warp is None:
            return None
        x0, y0, x1, y1 = warp.bounds
        if not warp_backing_fits(*self._backing, (x0, y0, x1 - x0, y1 - y0)):
            return None
        return entry

    def draws(self, shape: Any) -> bool:
        """Whether the GPU draws ``shape``; otherwise the CPU samples and composes it."""
        return self._entry(shape) is not None

    def prepare(self, shape: Any, *, duplicate: bool) -> None:
        """Cut the base before the drag rather than on its first move."""
        entry = self._entry(shape)
        if entry is not None:
            self._base(duplicate, entry[0].bounds)

    def frame(self, shape: Any, *, duplicate: bool) -> SelectionLayerFrame | None:
        entry = self._entry(shape)
        if entry is None:
            return None
        warp, geometry = entry[0], entry[1]
        return self._frame(
            warp.bounds,
            duplicate,
            lambda key: WarpGpuFrame(
                self._pixels,
                key,
                warp,
                warp.bounds,
                lambda: self._compose(
                    warp_inverse_payload(
                        self._payload, geometry(), premultiplied=True, mask_mode=self._mask_mode
                    ),
                    duplicate,
                ),
            ),
        )

    def outline(self, shape: Any) -> QPainterPath | None:
        entry = self._entry(shape)
        if entry is None:
            return None
        if isinstance(shape, PolarWarp) and shape.unwrap:
            # The strip is the image of the annulus.
            path = QPainterPath()
            path.addRect(QRectF(*shape.strip_bounds))
            return path
        grid = entry[2]()
        return None if grid is None else self._outline_through(grid)

    def _base(self, duplicate: bool, bounds: tuple[int, int, int, int]) -> SelectionLayerFrame:
        # Keep the base on the page: the compositor draws only the page, and a drag
        # past it would otherwise rebuild the layer copy.
        visible = self._page.united(QRect(*self._payload.bounds))
        dest = QRect(bounds[0], bounds[1], bounds[2] - bounds[0], bounds[3] - bounds[1])
        dest = dest.intersected(visible)
        if dest.isEmpty():
            dest = QRect(*self._payload.bounds)
        return super()._base(duplicate, (dest.x(), dest.y(), dest.right() + 1, dest.bottom() + 1))
