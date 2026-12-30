"""Layer blending in the engine, on planes of premultiplied BGRA8 pixels.

A plane is a buffer plus the distance of its rows in bytes; `QImage.bits()` with
`bytesPerLine()` is one. The functions write the bytes that `CanvasBlendService` writes
(`custom_blend`, `custom_blend_atop`), for every blend mode. They release the interpreter
and use the workers of the engine, so the buffers must not change while a call runs.
"""

from __future__ import annotations

from typing import Any

from .loading import load_engine


def blend_modes() -> tuple[str, ...]:
    """The blend mode names the engine knows: the values of `BlendMode`."""
    return tuple(load_engine().BLEND_MODES)


def blend_over(
    dest: Any,
    dest_stride: int,
    source: Any,
    source_stride: int,
    width: int,
    height: int,
    mode: str,
    opacity: float,
) -> None:
    """Composite `source` over `dest` in place. Dissolve needs `blend_dissolve`."""
    load_engine().blend_over(dest, dest_stride, source, source_stride, width, height, mode, opacity)


def blend_atop(
    dest: Any,
    dest_stride: int,
    source: Any,
    source_stride: int,
    width: int,
    height: int,
    mode: str,
    opacity: float,
) -> None:
    """Composite `source` atop `dest` in place: the alpha of `dest` is kept."""
    load_engine().blend_atop(dest, dest_stride, source, source_stride, width, height, mode, opacity)


def blend_dissolve(
    dest: Any,
    dest_stride: int,
    source: Any,
    source_stride: int,
    width: int,
    height: int,
    origin_x: int,
    origin_y: int,
    opacity: float,
) -> None:
    """Dissolve `source` into `dest` in place.

    The dots are a fixed pattern of canvas positions (`CanvasBlendService.dissolve_noise`);
    (`origin_x`, `origin_y`) is the canvas position of the first pixel of `dest`.
    """
    load_engine().blend_dissolve(
        dest, dest_stride, source, source_stride, width, height, origin_x, origin_y, opacity
    )


def blend_over_placed(
    dest: Any,
    dest_stride: int,
    width: int,
    height: int,
    source: Any,
    source_stride: int,
    source_width: int,
    source_height: int,
    x: int,
    y: int,
    mode: str,
    opacity: float,
) -> None:
    """`blend_over` with a source whose first pixel lies at (`x`, `y`) of `dest`.

    The result is that of drawing the source on a clear plane of `width` x `height`
    pixels and blending that plane: the source may reach or lie outside, and the whole
    of `dest` is blended.
    """
    load_engine().blend_over_placed(
        dest,
        dest_stride,
        width,
        height,
        source,
        source_stride,
        source_width,
        source_height,
        x,
        y,
        mode,
        opacity,
    )


def blend_atop_placed(
    dest: Any,
    dest_stride: int,
    width: int,
    height: int,
    source: Any,
    source_stride: int,
    source_width: int,
    source_height: int,
    x: int,
    y: int,
    mode: str,
    opacity: float,
) -> None:
    """`blend_atop` with a placed source: see `blend_over_placed`."""
    load_engine().blend_atop_placed(
        dest,
        dest_stride,
        width,
        height,
        source,
        source_stride,
        source_width,
        source_height,
        x,
        y,
        mode,
        opacity,
    )


def blend_dissolve_placed(
    dest: Any,
    dest_stride: int,
    width: int,
    height: int,
    source: Any,
    source_stride: int,
    source_width: int,
    source_height: int,
    x: int,
    y: int,
    origin_x: int,
    origin_y: int,
    opacity: float,
) -> None:
    """`blend_dissolve` with a placed source: see `blend_over_placed` and `blend_dissolve`."""
    load_engine().blend_dissolve_placed(
        dest,
        dest_stride,
        width,
        height,
        source,
        source_stride,
        source_width,
        source_height,
        x,
        y,
        origin_x,
        origin_y,
        opacity,
    )
