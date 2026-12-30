"""Bucket and pattern fills on a deep colour layer, painted in 16 bits (Step 5-6a).

The filled area is the one the 8-bit fill finds: like Photoshop, which compares colours
rounded to 256 steps in a 16-bit document too, its spans come from the layer rounded as
Photoshop rounds it (`fill_reference`), or from the merged image. Only the colour is laid in
16 bits, over the pixels as they are.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray

from loomstroke.core.command_types import DirtyRegion
from loomstroke.engine.tiles import new_tile_layer

from .display import refresh_display
from .edit_guard import refuse
from .placement import lies_on_page, local
from .tile_edit import DeepColorTileCommand

_FULL = 65535


def apply_spans(command: Any, canvas: Any, layer: Any) -> bool:
    """Fill `command._spans` on `layer` and keep the change as the command's patch.

    `layer` may not be in the document yet (a fill to a new layer). False: nothing changed.
    """
    if not lies_on_page(layer, (int(canvas._width), int(canvas._height))) or layer.mask_edit_mode:
        refuse(canvas, "Fill on a moved layer")
        return False
    x, y, width, height = command._bounds
    if width <= 0 or height <= 0:
        return False
    color, coverage = _ink(command, x, y, width, height)
    if not np.any(coverage > 0):
        return False
    delta = lay_ink(layer, (x, y, width, height), _premultiplied(color, coverage))
    if delta is None:
        return False
    command._native_fill_patch = DeepColorTileCommand(layer.id, delta)
    command._target_layer_id = layer.id
    command._dirty_region = DirtyRegion(x, y, width, height)
    return True


def lay_ink(
    layer: Any, rect: tuple[int, int, int, int], ink: NDArray[Any], *, erase: bool = False
) -> Any:
    """Lay premultiplied RGBA16 ink over a rectangle of the page in one transaction.

    The rectangle is where the ink goes on the page; a moved layer takes it where it lies.

    Keeps the alpha of a layer with its alpha locked, and remakes the display of the changed
    tiles. With `erase`, the alpha of the ink takes that share of the pixels away instead.
    Returns the delta of the transaction, or None when no pixel changed.
    """
    deep = layer.deep_color
    x, y, width, height = rect
    x, y = local(layer, x, y)
    source = new_tile_layer(deep.pixel_format, deep.width, deep.height)
    source.write(x, y, width, height, ink.tobytes())
    tiles = deep.tiles
    before = tiles.snapshot()
    tiles.begin()
    try:
        tiles.apply_coverage(
            before,
            source,
            [x, y, width, height],
            1.0,
            erase=erase,
            keep_alpha=bool(layer.alpha_lock),
        )
    except BaseException:
        tiles.rollback()
        raise
    delta = tiles.commit()
    if not delta:
        return None
    refresh_display(layer.image, tiles, delta.tiles)
    layer.texture_version += 1
    return delta


def _ink(command: Any, x: int, y: int, width: int, height: int) -> tuple[Any, NDArray[Any]]:
    """The straight colour (0..65535) and the coverage (0..1) of the pixels of the bounds.

    The colour is three numbers for a solid fill, or one row of three for each pixel.
    """
    from loomstroke.core.fill.commands_fill import (  # noqa: PLC0415
        _fill_alpha_for_segment,
    )

    coverage = np.zeros((height, width), np.float32)
    for row, x0, x1 in command._spans:
        if not y <= row < y + height:
            continue
        left, right = max(x0, x), min(x1, x + width - 1)
        if right < left:
            continue
        alpha = _fill_alpha_for_segment(command, row, left, right)
        coverage[row - y, left - x : right - x + 1] = 1.0 if alpha is None else alpha
    if hasattr(command, "_scaled_pattern"):
        pattern = command._scaled_pattern()
        offset_x, offset_y = command._pattern_offset
        rows = (np.arange(y, y + height) + offset_y) % pattern.shape[0]
        columns = (np.arange(x, x + width) + offset_x) % pattern.shape[1]
        rgba = pattern[rows[:, None], columns[None, :]]
        coverage *= rgba[..., 3] * np.float32(1 / 255)
        return rgba[..., :3].astype(np.float32) * np.float32(257), coverage
    red, green, blue, alpha = command.fill_rgba
    coverage *= np.float32(alpha / 255)
    return np.array([red, green, blue], np.float32) * np.float32(257), coverage


def fill_reference(deep: Any) -> NDArray[Any]:
    """The layer as the straight RGBA8 that Photoshop compares in a 16-bit document.

    The colour is made straight in 16 bits, then rounded as Photoshop rounds (`photoshop_8bit`).
    """
    from loomstroke.core.fill.flood_fill import photoshop_8bit  # noqa: PLC0415

    values = deep.snapshot().read(0, 0, deep.width, deep.height)
    alpha = values[:, :, 3]
    # An opaque or clear pixel is straight already; only the others are divided.
    partial = (alpha > 0) & (alpha < _FULL)
    if partial.any():
        share = alpha[partial].astype(np.uint32)[:, None]
        colour = values[partial, :3].astype(np.uint32)
        values[partial, :3] = np.minimum((colour * _FULL + share // 2) // share, _FULL)
    return np.ascontiguousarray(photoshop_8bit(values))


def _premultiplied(color: NDArray[Any], coverage: NDArray[Any]) -> NDArray[Any]:
    """RGBA16 ink whose alpha is the coverage, rounded once."""
    out = np.empty((*coverage.shape, 4), np.uint16)
    alpha = np.rint(coverage * np.float32(_FULL))
    out[..., 3] = alpha
    channel = np.empty_like(coverage)
    for index in range(3):
        np.multiply(color[..., index], coverage, out=channel)
        np.rint(channel, out=channel)
        np.minimum(channel, alpha, out=channel)
        out[..., index] = channel
    return out
