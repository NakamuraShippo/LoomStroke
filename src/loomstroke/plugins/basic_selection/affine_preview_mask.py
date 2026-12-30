"""Place an affine-transformed selection mask on the canvas.

Shared by the CPU drag preview and by the GPU drag preview once a position settles.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from PySide6.QtGui import QColor, QImage, QPainter, QTransform

from loomstroke.core.commands import (
    UpdateSelectionMaskCommand,
    _affine_bounds,
    _clip_bounds_to_canvas,
    _set_selection_full_bounds,
)
from loomstroke.core.geometry import Affine2D


def affine_selection_mask(  # noqa: PLR0913 - the mask, its placement and its coverage
    canvas: Any,
    mask_source: QImage,
    transform: Affine2D,
    width: int,
    height: int,
    *,
    soft: bool,
    coverage: int | None,
) -> QImage:
    """The canvas-sized selection mask of ``mask_source`` placed by ``transform``."""
    mask_full = None
    # Retired GPU hook: the canvas returns None and the QPainter path below runs.
    warp_gpu = getattr(canvas, "warp_qimage_gpu", None)
    if callable(warp_gpu):
        mask_argb = mask_source.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        warped_argb = warp_gpu(
            mask_argb,
            width,
            height,
            (transform.a, transform.b, transform.c, transform.d, transform.tx, transform.ty),
            soft,
        )
        if warped_argb is not None:
            warped_argb = warped_argb.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
            mbpl = warped_argb.bytesPerLine()
            mptr = warped_argb.bits()
            if mptr is not None:
                if hasattr(mptr, "setsize"):
                    mptr.setsize(mbpl * height)
                argb_arr = (
                    np.frombuffer(bytes(mptr), dtype=np.uint8)
                    .reshape(height, mbpl)[:, : width * 4]
                    .reshape(height, width, 4)
                )
                # Format_ARGB32_Premultiplied on little-endian: B,G,R,A
                alpha_arr = np.ascontiguousarray(argb_arr[:, :, 3])
                if not soft:
                    alpha_arr = np.where(alpha_arr > 127, 255, 0).astype(np.uint8)
                mask_full = QImage(
                    alpha_arr.data,
                    width,
                    height,
                    width,
                    QImage.Format.Format_Alpha8,
                ).copy()
    if mask_full is None:
        mask_full = QImage(width, height, QImage.Format.Format_Alpha8)
        mask_full.fill(0)
        painter = QPainter(mask_full)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, soft)
        painter.setTransform(
            QTransform(
                transform.a, transform.c, transform.b, transform.d, transform.tx, transform.ty
            )
        )
        if coverage is not None and mask_source.devicePixelRatio() == 1:
            painter.fillRect(mask_source.rect(), QColor(0, 0, 0, coverage))
        else:
            painter.drawImage(0, 0, mask_source)
        painter.end()
    return mask_full


def place_affine_selection(  # noqa: PLR0913 - the mask, its placement and its coverage
    canvas: Any,
    mask_source: QImage,
    transform: Affine2D,
    width: int,
    height: int,
    *,
    soft: bool,
    coverage: int | None,
) -> None:
    """Set the canvas selection to ``mask_source`` placed by ``transform``."""
    bounds = _affine_bounds(transform, mask_source.width(), mask_source.height())
    clipped = _clip_bounds_to_canvas(canvas, bounds) if bounds is not None else None
    if bounds is None or clipped is None:
        UpdateSelectionMaskCommand._set_selection(canvas, None, None)
        _set_selection_full_bounds(canvas, None)
        return
    mask_full = affine_selection_mask(
        canvas, mask_source, transform, width, height, soft=soft, coverage=coverage
    )
    UpdateSelectionMaskCommand._set_selection(canvas, mask_full, clipped)
    _set_selection_full_bounds(canvas, bounds)
