"""Layer blending of the merge paths, computed by the engine.

Flatten All, Merge Visible and Merge Down blend through this module. Every function
leaves the bytes of its reference in `CanvasBlendService` (`custom_blend`,
`custom_blend_atop`): `tests/unit/test_canvas_engine_blend.py` compares them.

`blend_placed` hands an untransformed raster layer to the engine at its own extent. The
reference blends a copy of the layer drawn on a canvas-sized image; the engine reads the
layer where it lies and blends the rest of the canvas with transparent pixels, which gives
the same bytes without that copy.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter

from loomstroke import engine
from loomstroke.core.canvas_blend_service import CanvasBlendService
from loomstroke.core.commands import BlendMode

_FORMAT = QImage.Format.Format_ARGB32_Premultiplied


def _engine_computes(dst: QImage, src: QImage, blend_mode: Any, opacity: Any) -> bool:
    """Whether the engine reproduces the reference for these arguments.

    The reference converts other source formats, ignores other destinations and blend
    modes that are not `BlendMode`, and NumPy widens its float32 arithmetic to float64 for
    a float64 scalar (a Python number does not). Those calls stay with the reference.
    """
    return (
        isinstance(blend_mode, BlendMode)
        and dst.format() == _FORMAT
        and src.format() == _FORMAT
        and (type(opacity) in (float, int, bool) or isinstance(opacity, np.float32))
    )


def _run(
    dst: QImage,
    width: int,
    height: int,
    src: QImage,
    x: int,
    y: int,
    blend_mode: BlendMode,
    opacity: float,
    *,
    atop: bool,
    origin: tuple[int, int],
) -> None:
    """Blend `src` at (`x`, `y`) into the top-left `width` x `height` pixels of `dst`.

    `origin` is the canvas position of the first pixel of `dst`, where dissolve looks up
    its dots.
    """
    arguments = (
        dst.bits(),
        dst.bytesPerLine(),
        width,
        height,
        src.constBits(),
        src.bytesPerLine(),
        src.width(),
        src.height(),
        x,
        y,
    )
    if atop:
        engine.blend_atop_placed(*arguments, blend_mode.value, float(opacity))
    elif blend_mode == BlendMode.DISSOLVE:
        engine.blend_dissolve_placed(*arguments, origin[0], origin[1], float(opacity))
    else:
        engine.blend_over_placed(*arguments, blend_mode.value, float(opacity))


def _blend(
    dst: QImage,
    src: QImage,
    blend_mode: Any,
    opacity: Any,
    *,
    atop: bool,
    origin: tuple[int, int] = (0, 0),
) -> None:
    if not _engine_computes(dst, src, blend_mode, opacity):
        if atop:
            CanvasBlendService.custom_blend_atop(dst, src, blend_mode, opacity)
        else:
            CanvasBlendService.custom_blend(dst, src, blend_mode, opacity, origin)
        return
    width, height = min(dst.width(), src.width()), min(dst.height(), src.height())
    if width > 0 and height > 0:
        _run(dst, width, height, src, 0, 0, blend_mode, opacity, atop=atop, origin=origin)


def blend(
    dst: QImage,
    src: QImage,
    blend_mode: Any,
    opacity: Any,
    origin: tuple[int, int] = (0, 0),
) -> None:
    """Composite `src` onto `dst` in place: `CanvasBlendService.custom_blend`.

    `origin` is the canvas position of the first pixel of `dst` (dissolve only).
    """
    _blend(dst, src, blend_mode, opacity, atop=False, origin=origin)


def blend_atop(dst: QImage, src: QImage, blend_mode: Any, opacity: Any) -> None:
    """Composite `src` atop `dst` in place: `CanvasBlendService.custom_blend_atop`."""
    _blend(dst, src, blend_mode, opacity, atop=True)


def _drawn(src: QImage, x: int, y: int, extent: tuple[int, int]) -> QImage:
    """`src` drawn at (`x`, `y`) on a clear image of `extent`: what the reference blends."""
    image = QImage(extent[0], extent[1], _FORMAT)
    if image.isNull():
        return image
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.drawImage(x, y, src)
    painter.end()
    return image


def _blend_placed(
    dst: QImage,
    src: QImage,
    at: tuple[int, int],
    extent: tuple[int, int],
    blend_mode: Any,
    opacity: Any,
    *,
    atop: bool,
) -> None:
    whole = at == (0, 0) and (src.width(), src.height()) == extent
    if whole or not _engine_computes(dst, src, blend_mode, opacity):
        _blend(dst, src if whole else _drawn(src, *at, extent), blend_mode, opacity, atop=atop)
        return
    width, height = min(dst.width(), extent[0]), min(dst.height(), extent[1])
    if width > 0 and height > 0:
        _run(dst, width, height, src, *at, blend_mode, opacity, atop=atop, origin=(0, 0))


def blend_placed(
    dst: QImage,
    src: QImage,
    at: tuple[int, int],
    extent: tuple[int, int],
    blend_mode: Any,
    opacity: Any,
) -> None:
    """`blend` of `src` drawn at `at` on a clear image of `extent`, without that image.

    `src` is premultiplied ARGB32, or the whole image that the reference would blend.
    """
    _blend_placed(dst, src, at, extent, blend_mode, opacity, atop=False)


def blend_atop_placed(
    dst: QImage,
    src: QImage,
    at: tuple[int, int],
    extent: tuple[int, int],
    blend_mode: Any,
    opacity: Any,
) -> None:
    """`blend_atop` of a placed image: see `blend_placed`."""
    _blend_placed(dst, src, at, extent, blend_mode, opacity, atop=True)
