"""Mask stroke preview helpers for ``SimpleCanvasService``."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import numpy as np
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QImage, QPainter

from loomstroke.core import mask_edit_steps
from loomstroke.core.mask_coverage import (
    mask_coverage_alpha8,
    normalize_mask_image,
    normalize_mask_rect,
)

# Backwards-compatible alias: the coverage helpers live in the generic
# ``loomstroke.core.mask_coverage`` module.
layer_mask_to_alpha8 = mask_coverage_alpha8


# Pixels around the rectangle a paint reports that are normalized with it.
_MARGIN = 2


class MaskEdit:
    """What the caller of `mask_edit_swap` tells about the paint it did on the mask."""

    __slots__ = ("rect", "told")

    def __init__(self) -> None:
        self.rect: QRect | None = None
        self.told = False

    def painted(self, rect: QRect | None) -> None:
        """Report the canvas rectangle that holds every pixel the paint wrote; None: none."""
        self.told = True
        self.rect = QRect(rect) if rect is not None else None


@dataclass(slots=True)
class _Settled:
    """A mask after a normalizing pass: only the pixels of `pending` can still change.

    A pass is not the identity on what it wrote itself: a painted pixel becomes an opaque
    grey, and 13 of the 256 greys lose one level in the pass after that. From then on a
    pixel stands. The whole-mask pass after every edit gave each painted pixel that second
    pass with the next edit, and the bytes of stored masks and undo patches are those.
    """

    layer_id: str
    key: int
    counter: int
    size: tuple[int, int]
    # None: any pixel of the mask may still change.
    pending: QRect | None


class CanvasMaskStrokeService:
    """Coordinate mask-edit swap and runtime mask stroke preview drawing."""

    def __init__(self, owner: Any) -> None:
        self._owner = owner
        self._settled: _Settled | None = None
        # Off: every edit is followed by a pass over the whole mask (the reference).
        self.pass_changed_pixels_only = True

    @contextlib.contextmanager
    def mask_edit_swap(self, layer: Any | None) -> Iterator[MaskEdit | None]:
        """Temporarily swap image and layer_mask when mask edit mode is active.

        The mask is normalized on the way out. A caller that reports what it painted
        (`MaskEdit.painted`) has only those pixels passed, with the ones the pass before
        left pending; the bytes are those of a pass over the whole mask.
        """

        if layer is not None and layer.mask_edit_mode and layer.layer_mask is not None:
            edit = MaskEdit()
            mask = layer.layer_mask
            known = self._known(layer, mask)
            key = mask.cacheKey()
            saved_tex_ver = layer.texture_version
            layer.image, layer.layer_mask = layer.layer_mask, layer.image
            try:
                yield edit
            finally:
                layer.image, layer.layer_mask = layer.layer_mask, layer.image
                layer.texture_version = saved_tex_ver
                self._normalize_edited(layer, mask, known, edit, key)
        else:
            yield None

    def _known(self, layer: Any, mask: QImage) -> _Settled | None:
        """The state left by the last pass, if nothing has written the mask since."""
        settled: _Settled | None = getattr(self, "_settled", None)
        if (
            settled is None
            or not getattr(self, "pass_changed_pixels_only", False)
            or settled.layer_id != layer.id
            or settled.key != mask.cacheKey()
            or settled.counter != int(getattr(layer, "filter_mask_version", 0))
            or settled.size != (mask.width(), mask.height())
        ):
            return None
        return settled

    def _normalize_edited(
        self, layer: Any, before: QImage, known: _Settled | None, edit: MaskEdit, key: int
    ) -> None:
        mask = layer.layer_mask
        self._settled = None
        # A paint that replaced the image, or one that did not report, can have written
        # anywhere.
        painted = self._painted(layer, mask, edit) if mask is before and edit.told else None
        pending = known.pending if known is not None and mask is before else None
        region = None
        if painted is not None and pending is not None:
            if painted.isEmpty() or pending.isEmpty():
                region = pending if painted.isEmpty() else painted
            else:
                region = pending.united(painted)
            if region.width() * region.height() * 2 >= mask.width() * mask.height():
                region = None
        if region is None or not normalize_mask_rect(mask, region):
            self.normalize_mask_to_grayscale(mask)
        else:
            # For the renderer: the mask is the one of `key` outside this rectangle.
            mask_edit_steps.record(key, mask.cacheKey(), region)
        if not getattr(self, "pass_changed_pixels_only", False):
            return
        self._settled = _Settled(
            layer.id,
            mask.cacheKey(),
            int(getattr(layer, "filter_mask_version", 0)),
            (mask.width(), mask.height()),
            # With a known state every other pixel has now had its second pass.
            painted if known is not None and mask is before else None,
        )

    def _painted(self, layer: Any, mask: QImage, edit: MaskEdit) -> QRect | None:
        """The reported rectangle with a margin, in pixels of the mask; None: not known.

        A report is clipped to the canvas, but a paint writes wherever its stroke meets
        the image. Only a mask that lies exactly on the canvas has every written pixel
        inside the report.
        """
        owner = self._owner
        on_canvas = (int(layer.offset_x), int(layer.offset_y)) == (0, 0) and (
            mask.width(),
            mask.height(),
        ) == (getattr(owner, "_width", None), getattr(owner, "_height", None))
        if not on_canvas:
            return None
        if edit.rect is None or edit.rect.isEmpty():
            return QRect()
        return edit.rect.adjusted(-_MARGIN, -_MARGIN, _MARGIN, _MARGIN).intersected(mask.rect())

    @staticmethod
    def normalize_mask_to_grayscale(mask: QImage) -> None:
        """Normalize an edited mask to the canonical coverage form in place.

        Brush strokes lower luminance and eraser strokes lower alpha; both
        edits are folded into coverage (RGB = coverage, A = 255) so the stored
        mask never relies on premultiplied-alpha side effects.
        """

        normalize_mask_image(mask)

    def draw_mask_stroke_preview(self, dirty: QRect, layer: Any) -> None:
        """Draw semi-transparent red overlay for a dirty mask stroke region."""

        owner = self._owner
        if owner._composited is None or layer.layer_mask is None:
            return
        canvas_rect = QRect(0, 0, owner._width, owner._height)
        region = dirty.intersected(canvas_rect)
        if region.isEmpty():
            return
        x, y, rw, rh = region.x(), region.y(), region.width(), region.height()

        fmt = QImage.Format.Format_ARGB32_Premultiplied
        mask_region = layer.layer_mask.copy(region).convertToFormat(fmt)
        overlay = QImage(rw, rh, fmt)
        overlay.fill(Qt.GlobalColor.transparent)

        mask_bits = mask_region.bits()
        mask_arr = np.frombuffer(mask_bits, dtype=np.uint8).reshape(rh, rw, 4)
        ov_bits = overlay.bits()
        ov_arr = np.frombuffer(ov_bits, dtype=np.uint8).reshape(rh, rw, 4)

        inv_lum = 255 - mask_arr[:, :, 1]
        alpha = (inv_lum.astype(np.float32) * 0.5).astype(np.uint8)
        ov_arr[:, :, 0] = 0
        ov_arr[:, :, 1] = 0
        ov_arr[:, :, 2] = alpha
        ov_arr[:, :, 3] = alpha

        painter = QPainter(owner._composited)
        painter.drawImage(x, y, overlay)
        painter.end()
        owner.composited_changed.emit(owner._composited)
