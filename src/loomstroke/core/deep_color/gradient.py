"""Gradients on a deep colour layer, drawn in 16 bits (Step 5-6b).

The colours are worked out in float and rounded to 16 bits once, so a gradient has 65536
steps a channel instead of 256; the dither moves a pixel by up to half of one 16-bit step.
It is drawn only inside the selection, like Photoshop (design 5-6, E2). The drag preview is
drawn on the 8-bit display copy as before; the preview owner puts that copy back before this
runs, and the display is then remade from the 16-bit pixels.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from PySide6.QtCore import QRect

from loomstroke.core.command_types import DirtyRegion
from loomstroke.core.geometry import Affine2D
from loomstroke.core.native_cmyk.tool_space import selection_local
from loomstroke.plugins.basic_gradient.gradient_command import _render_gradient

from .edit_guard import refuse
from .fill import _premultiplied, lay_ink
from .placement import lies_on_page
from .tile_edit import DeepColorTileCommand

_FULL = 65535


def apply_gradient(command: Any, canvas: Any, layer: Any) -> bool:
    """Draw the gradient of `command` on `layer` and keep the change as its patch.

    False: nothing changed, or the layer is one this step cannot draw on.
    """
    page = (int(canvas._width), int(canvas._height))
    if not lies_on_page(layer, page) or layer.mask_edit_mode:
        refuse(canvas, "Gradient on a moved layer")
        return False
    rect = QRect(0, 0, *page)
    selection, bounds = canvas._selection_clip_state()
    if selection is not None and bounds is not None:
        rect = rect.intersected(bounds)
    if rect.isEmpty():
        return False
    x, y, width, height = rect.x(), rect.y(), rect.width(), rect.height()
    gradient = _render_gradient(
        width,
        height,
        command._x0,
        command._y0,
        command._x1,
        command._y1,
        command._color_a,
        command._color_b,
        command._gradient_type,
        command._dither,
        stops=command._stops,
        pixel_transform=Affine2D.translation(x, y),
        dither_steps=_FULL,
    )
    coverage = gradient[..., 3] * np.float32(1 / 255)
    if selection is not None:
        inside = rect.translated(-int(layer.offset_x), -int(layer.offset_y))
        mask = selection_local(canvas, layer, inside, np.full((height, width), 255, np.uint8))
        coverage *= mask.astype(np.float32) * np.float32(1 / 255)
    if not np.any(coverage > 0):
        return False
    color = gradient[..., :3]
    color *= np.float32(257)
    delta = lay_ink(layer, (x, y, width, height), _premultiplied(color, coverage))
    if delta is None:
        return False
    command._native_patch = DeepColorTileCommand(layer.id, delta)
    # Undo puts the tiles back; the 8-bit copy of the whole layer is not needed.
    command._backup = None
    command._dirty_region = DirtyRegion(x, y, width, height)
    command._executed = True
    return True
