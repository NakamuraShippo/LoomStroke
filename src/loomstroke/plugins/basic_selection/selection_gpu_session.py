"""Inputs that a GPU-drawn selection drag keeps for its whole transform session.

The selected pixels and their coverage are uploaded once; the layer with the
selection cut out (or intact, for a duplicate) is the base every frame draws over.
Commits never use these: the CPU path samples and composes them, as before.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
from PySide6.QtCore import QRect

from loomstroke.core.canvas_layer_bounds_service import CanvasLayerBoundsService
from loomstroke.core.selection_clipboard import SelectionPayload
from loomstroke.core.selection_projective import read_selection_pixels
from loomstroke.core.selection_projective_composite import (
    clear_qimage_with_mask,
    selection_cut_mask,
)
from loomstroke.core.selection_projective_gpu import ProjectiveGpuSource, next_display_key

from .selection_layer_preview import SelectionLayerFrame

# Grow the base past a warp that leaves it, so a drag outward rebuilds it rarely.
_GROWTH_MARGIN = 256


class SelectionGpuSession:
    """Resident inputs of one transform session; subclasses map drag positions."""

    def __init__(
        self,
        source: SelectionLayerFrame,
        payload: SelectionPayload,
        *,
        mask_mode: str,
        page: tuple[int, int],
    ) -> None:
        binary = mask_mode == "binary"
        with read_selection_pixels(payload, premultiplied=True) as (pixels, mask):
            if pixels is None or mask is None or pixels.shape[:2] != mask.shape:
                raise ValueError("selection payload has no premultiplied pixels")
            self._pixels = ProjectiveGpuSource(
                next_display_key(),
                np.ascontiguousarray(pixels, dtype=np.uint8),
                np.ascontiguousarray(mask, dtype=np.uint8),
                binary,
            )
        self._source = source
        self._payload = payload
        self._binary = binary
        self._mask_mode = mask_mode
        self._page = QRect(0, 0, *page)
        self._bases: dict[bool, SelectionLayerFrame] = {}

    @property
    def source(self) -> SelectionLayerFrame:
        return self._source

    def _base(self, duplicate: bool, bounds: tuple[int, int, int, int]) -> SelectionLayerFrame:
        base = self._bases.get(duplicate)
        dest = QRect(bounds[0], bounds[1], bounds[2] - bounds[0], bounds[3] - bounds[1])
        if base is not None:
            covered = QRect(base.offset_x, base.offset_y, base.image.width(), base.image.height())
            if covered.contains(dest):
                return base
            required = covered.united(dest.adjusted(*(_GROWTH_MARGIN * v for v in (-1, -1, 1, 1))))
        else:
            required = self._page.united(QRect(*self._payload.bounds)).united(dest)
        base = self._build_base(duplicate, required)
        self._bases[duplicate] = base
        return base

    def _build_base(self, duplicate: bool, required: QRect) -> SelectionLayerFrame:
        from PySide6.QtGui import QImage  # noqa: PLC0415

        base = replace(self._source, image=QImage(self._source.image), key=None, projective=None)
        CanvasLayerBoundsService.expand_to_rect(base, required)
        if not duplicate:
            cut = selection_cut_mask(self._payload, binary=self._binary)
            x, y = self._payload.bounds[:2]
            if cut is None or not clear_qimage_with_mask(
                base.image, cut, x - base.offset_x, y - base.offset_y
            ):
                raise RuntimeError("Unable to cut the selection from the preview base")
        # A stable key lets the texture manager keep the uploaded base between frames.
        return replace(base, key=next_display_key())

    def _compose(self, result: tuple | None, duplicate: bool) -> SelectionLayerFrame | None:
        """Compose a CPU-sampled warp exactly as the CPU drag preview does."""
        if result is None:
            return None
        return self._source.compose(
            self._payload,
            *result,
            binary=self._binary,
            duplicate=duplicate,
            additive=False,
            page_bounds=self._page,
        )
