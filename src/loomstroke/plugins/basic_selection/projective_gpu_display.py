"""GPU-resident display frames for a four-corner RGB raster selection drag.

The selected pixels, their coverage, and the layer with its hole are prepared once.
Each drag position becomes a frame that only carries a new inverse homography; the
wgpu texture manager draws it. Committing still samples on the CPU, as before.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any, TypeVar

from PySide6.QtGui import QPainterPath, QTransform

from loomstroke.core.commands import (
    UpdateSelectionMaskCommand,
    _is_qimage_layer,
    _resolve_target_layer,
)
from loomstroke.core.selection_projective import Quad, warp_selection_payload
from loomstroke.core.selection_projective_gpu import (
    ProjectiveGpuFrame,
    edge_homography,
    next_display_key,
    projective_geometry,
)
from loomstroke.ui.canvas.selection_outline import selection_outline_path

from .selection_gpu_session import SelectionGpuSession
from .selection_layer_preview import SelectionLayerFrame

logger = logging.getLogger(__name__)
_Session = TypeVar("_Session", bound=SelectionGpuSession)

GPU_PREVIEW_ENABLED = True
"""Benchmarks and diagnostics can switch back to the CPU drag preview."""


def gpu_display_available(tool: Any, layer: Any) -> bool:
    """Only a wgpu-presented RGB raster layer can draw the frame on the GPU."""
    if not GPU_PREVIEW_ENABLED or getattr(layer, "native_cmyk", None) is not None:
        return False
    host = getattr(tool, "host_api", None)
    ui = getattr(host, "ui", None)
    getter = getattr(ui, "get_main_window", None)
    window = getter() if callable(getter) else None
    check = getattr(getattr(window, "canvas", None), "is_gpu_enabled", None)
    try:
        return bool(callable(check) and check())
    except Exception:  # noqa: BLE001 - a closing window leaves the CPU path in charge
        return False


def create_gpu_display(
    tool: Any, canvas: Any, source: SelectionLayerFrame, factory: Callable[..., _Session]
) -> _Session | None:
    """Start a GPU session for the selection tool's RGB raster transform, if it can draw."""
    payload = tool._transform_payload
    layer = _resolve_target_layer(canvas, None)
    if (
        payload is None
        or tool._layer_transform.active
        or not _is_qimage_layer(layer)
        or not gpu_display_available(tool, layer)
    ):
        return None
    try:
        return factory(
            source,
            payload,
            mask_mode=tool._transform_mask_mode,
            page=UpdateSelectionMaskCommand._canvas_size(canvas),
        )
    except (RuntimeError, ValueError):
        logger.debug("GPU selection preview unavailable", exc_info=True)
        return None


class ProjectiveGpuDisplay(SelectionGpuSession):
    """Build GPU frames for one transform session; the CPU path keeps commits."""

    _outline: QPainterPath | None = None
    _outline_ready = False

    def frame(self, quad: Quad, *, duplicate: bool) -> SelectionLayerFrame | None:
        width, height = self._pixels.size
        geometry = projective_geometry(width, height, quad)
        if geometry is None:
            return None
        base = self._base(duplicate, geometry.bounds)
        gpu = ProjectiveGpuFrame(
            source=self._pixels,
            base_key=base.display_key,
            inverse=geometry.inverse,
            bounds=geometry.bounds,
            materialize=lambda: self._compose_on_cpu(quad, duplicate),
        )
        return replace(base, key=next_display_key(), projective=gpu)

    def outline(self, quad: Quad) -> QPainterPath | None:
        """Map the starting selection outline through the drag's homography."""
        source = self._source_outline()
        if source is None:
            return None
        width, height = self._pixels.size
        h = edge_homography(width, height, quad)
        x, y = self._payload.bounds[:2]
        transform = QTransform(
            h[0, 0], h[1, 0], h[2, 0], h[0, 1], h[1, 1], h[2, 1], h[0, 2], h[1, 2], h[2, 2]
        )
        return (QTransform.fromTranslate(-x, -y) * transform).map(source)

    def prepare_outline(self) -> None:
        """Trace the starting outline now rather than on the first drag position."""
        self._source_outline()

    def _source_outline(self) -> QPainterPath | None:
        if not self._outline_ready:
            x, y = self._payload.bounds[:2]
            self._outline = selection_outline_path(self._pixels.mask > 127, x, y)
            self._outline_ready = True
        return self._outline

    def _compose_on_cpu(self, quad: Quad, duplicate: bool) -> Any | None:
        result = warp_selection_payload(
            self._payload,
            quad,
            premultiplied=True,
            mask_mode=self._mask_mode,
        )
        return self._compose(result, duplicate)
