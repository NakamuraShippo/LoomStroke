"""GPU frames for a move, scale or rotate of an RGB raster selection.

An affine matrix is a homography, so each position is drawn by the four-corner GPU
display from the corners the matrix places. The display starts with the transform
mode, so a drag only moves it. Only the selection outline follows a drag; the
selection mask is placed on the CPU once the position settles.
Commits never read these frames: ``TransformSelectionCommand`` samples the matrix.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QRect

from loomstroke.core.commands import UpdateSelectionMaskCommand, _resolve_target_layer
from loomstroke.core.geometry import Affine2D
from loomstroke.core.selection_projective import Quad
from loomstroke.core.selection_projective_gpu import (
    ProjectiveGpuFrame,
    next_display_key,
    projective_geometry,
)

from ..common.page_context import page_context
from .affine_preview_mask import place_affine_selection
from .projective_gpu_display import ProjectiveGpuDisplay, create_gpu_display
from .selection_layer_preview import ProjectiveLayerPreview, SelectionLayerFrame

if TYPE_CHECKING:
    from .rect_tool import BasicSelectionRectTool

logger = logging.getLogger(__name__)


def affine_quad(matrix: Affine2D, width: float, height: float) -> Quad:
    """The canvas corners of a ``width`` x ``height`` payload placed by ``matrix``."""
    return tuple(  # type: ignore[return-value]
        matrix.apply(x, y) for x, y in ((0.0, 0.0), (width, 0.0), (width, height), (0.0, height))
    )


class _PageBaseGpuDisplay(ProjectiveGpuDisplay):
    """Keep the base on the page: a move or rotate past it would rebuild the layer copy.

    The compositor draws only the page, and the frame renderer clips the warped
    pixels to the base, so the shown pixels are the same.
    """

    def _base(self, duplicate: bool, bounds: tuple[int, int, int, int]) -> SelectionLayerFrame:
        visible = self._page.united(QRect(*self._payload.bounds))
        dest = QRect(bounds[0], bounds[1], bounds[2] - bounds[0], bounds[3] - bounds[1])
        dest = dest.intersected(visible)
        if dest.isEmpty():
            dest = QRect(*self._payload.bounds)
        return super()._base(duplicate, (dest.x(), dest.y(), dest.right() + 1, dest.bottom() + 1))


class _ResidentGpuDisplay(ProjectiveGpuDisplay):
    """Draw over the layer's resident texture: no copy, cut or upload of the layer.

    The texture manager still holds the layer as it was before the provisional cut
    (``version``), so the shader cuts the selection itself and a duplicate keeps it.
    Without that texture the renderer uploads the uncut layer instead.
    """

    def __init__(
        self,
        source: SelectionLayerFrame,
        payload: Any,
        *,
        mask_mode: str,
        page: tuple[int, int],
        version: int,
        uncut: Any,
    ) -> None:
        super().__init__(source, payload, mask_mode=mask_mode, page=page)
        self._version = version
        self._capture_uncut = uncut
        self._uncut: SelectionLayerFrame | None = None
        self._base_key = next_display_key()

    def frame(self, quad: Quad, *, duplicate: bool) -> SelectionLayerFrame | None:
        width, height = self._pixels.size
        geometry = projective_geometry(width, height, quad)
        if geometry is None:
            return None
        gpu = ProjectiveGpuFrame(
            source=self._pixels,
            base_key=self._base_key,
            inverse=geometry.inverse,
            bounds=geometry.bounds,
            materialize=lambda: self._compose_on_cpu(quad, duplicate),
            resident_version=self._version,
            uncut_base=lambda: self._uncut_source().image,
            hole=None if duplicate else (self._payload.bounds[0], self._payload.bounds[1]),
        )
        return replace(self._source, key=next_display_key(), projective=gpu)

    def _uncut_source(self) -> SelectionLayerFrame:
        if self._uncut is None:
            self._uncut = self._capture_uncut()
        return self._uncut

    def _compose(self, result: tuple | None, duplicate: bool) -> SelectionLayerFrame | None:
        if result is None:
            return None
        return self._uncut_source().compose(
            self._payload,
            *result,
            binary=self._binary,
            duplicate=duplicate,
            additive=False,
            page_bounds=self._page,
        )


def _resident_display(tool: Any, canvas: Any, layer: Any) -> tuple[Any, Any] | None:
    """The layer itself as the frame and a resident-base factory, when it covers the page."""
    payload = tool._transform_payload
    image = getattr(layer, "image", None)
    if payload is None or image is None or image.isNull():
        return None
    offset_x, offset_y = int(layer.offset_x), int(layer.offset_y)
    width, height = UpdateSelectionMaskCommand._canvas_size(canvas)
    needed = QRect(0, 0, width, height).united(QRect(*payload.bounds))
    if not QRect(offset_x, offset_y, image.width(), image.height()).contains(needed):
        return None
    cut = tool._transform_cut_command
    version = int(getattr(layer, "texture_version", 0)) - (1 if cut is not None else 0)
    source = SelectionLayerFrame(layer.id, image, offset_x, offset_y, layer.transform)
    factory = partial(
        _ResidentGpuDisplay,
        version=version,
        uncut=partial(SelectionLayerFrame.capture, layer, provisional_cut=cut),
    )
    return source, factory


class AffineGpuPreview:
    """Draw affine drag positions on the GPU for one transform session."""

    def __init__(self, tool: BasicSelectionRectTool) -> None:
        self._tool = tool
        self._gpu: ProjectiveGpuDisplay | None = None
        self._display: ProjectiveLayerPreview | None = None
        self._canvas: Any | None = None
        self._context: tuple[Any, ...] | None = None
        # A context the GPU could not draw stays on the CPU path until it changes.
        self._refused: tuple[Any, ...] | None = None

    @property
    def active(self) -> bool:
        return self._display is not None

    def show(self, canvas: Any) -> bool:
        """Draw the tool's matrix on the GPU; ``False`` leaves it to the CPU path."""
        tool = self._tool
        payload, matrix = tool._transform_payload, tool._transform_matrix
        context = self._context_for(canvas)
        if payload is None or matrix is None or context is None:
            self.cancel()
            return False
        if self._display is not None and context != self._context:
            self.cancel()
        if self._display is None and not self._begin(canvas, context):
            return False
        gpu, display = self._gpu, self._display
        assert gpu is not None and display is not None
        quad = affine_quad(matrix, payload.bounds[2], payload.bounds[3])
        try:
            frame = gpu.frame(quad, duplicate=tool._transform_duplicate_latched)
        except RuntimeError:
            logger.warning("GPU affine preview failed; using CPU frames", exc_info=True)
            self._refused = context
            self.cancel()
            return False
        if frame is None:
            # A collapsed matrix: the CPU path shows what it shows for it.
            self.cancel()
            return False
        display.publish(canvas, frame)
        if tool._transform_drag is not None:
            display.outline = gpu.outline(quad)
        else:
            self._settle(canvas)
        tool._recompose_canvas()
        return True

    def finish_drag(self) -> None:
        """Place the selection of the released position."""
        if self._display is None or self._canvas is None:
            return
        self._settle(self._canvas)
        self._tool._recompose_canvas()

    def cancel(self) -> None:
        if self._display is not None:
            self._display.clear(self._canvas)
        self._gpu = self._display = self._canvas = None
        self._context = None

    def _begin(self, canvas: Any, context: tuple[Any, ...]) -> bool:
        tool = self._tool
        # Entering the mode starts the session, so the first drag only moves it.
        if context == self._refused:
            return False
        layer = _resolve_target_layer(canvas, None)
        resident = _resident_display(tool, canvas, layer)
        if resident is not None:
            source, factory = resident
        else:
            try:
                source = SelectionLayerFrame.capture(
                    layer, provisional_cut=tool._transform_cut_command
                )
            except Exception:  # noqa: BLE001 - the CPU path previews any layer it can read
                logger.debug("GPU affine preview could not capture the layer", exc_info=True)
                self._refused = context
                return False
            factory = _PageBaseGpuDisplay
        gpu = create_gpu_display(tool, canvas, source, factory)
        if gpu is None:
            self._refused = context
            return False
        gpu.prepare_outline()
        self._gpu, self._canvas, self._context = gpu, canvas, context
        self._display = ProjectiveLayerPreview(
            source,
            getattr(canvas, "_selection_mask", None),
            getattr(canvas, "_selection_bounds", None),
        )
        return True

    def _settle(self, canvas: Any) -> None:
        tool = self._tool
        payload, matrix = tool._transform_payload, tool._transform_matrix
        if self._display is None or payload is None or matrix is None:
            return
        self._display.outline = None
        width, height = UpdateSelectionMaskCommand._canvas_size(canvas)
        if width <= 0 or height <= 0:
            return
        mask_source = tool._affine_preview_source.coverage(payload)
        place_affine_selection(
            canvas,
            mask_source,
            matrix,
            width,
            height,
            soft=tool._transform_mask_mode == "soft",
            coverage=tool._affine_preview_source.uniform_coverage,
        )

    def _context_for(self, canvas: Any) -> tuple[Any, ...] | None:
        tool = self._tool
        host, payload = tool.host_api, tool._transform_payload
        if host is None or payload is None:
            return None
        layer = _resolve_target_layer(canvas, None)
        return (
            id(canvas),
            page_context(host),
            id(payload),
            getattr(layer, "id", None),
            tool._transform_mask_mode,
        )
