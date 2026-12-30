"""Public entry to the Rust pixel engine.

Core modules and bundled plugins reach the engine through this package only. The engine
is required: nothing here falls back to a Python implementation.
"""

from .blend import (
    blend_atop,
    blend_atop_placed,
    blend_dissolve,
    blend_dissolve_placed,
    blend_modes,
    blend_over,
    blend_over_placed,
)
from .files import float_image_kind, read_float_image, write_float_image, write_view_png
from .loading import ENGINE_API_VERSION, EngineUnavailableError, load_engine
from .mask import mask_coverage, mask_normalize
from .pieces import AFTER_HOLDS, BEFORE_HOLDS, DIFFERENT, copy_pieces, piece_flags
from .pixel_format import PixelFormat
from .selection import selection_feather, selection_spread
from .straight import straight_rgba
from .tiles import new_tile_layer, tile_size

__all__ = [
    "AFTER_HOLDS",
    "BEFORE_HOLDS",
    "DIFFERENT",
    "ENGINE_API_VERSION",
    "EngineUnavailableError",
    "PixelFormat",
    "blend_atop",
    "blend_atop_placed",
    "blend_dissolve",
    "blend_dissolve_placed",
    "blend_modes",
    "blend_over",
    "blend_over_placed",
    "copy_pieces",
    "float_image_kind",
    "load_engine",
    "mask_coverage",
    "mask_normalize",
    "new_tile_layer",
    "piece_flags",
    "read_float_image",
    "selection_feather",
    "selection_spread",
    "straight_rgba",
    "tile_size",
    "write_float_image",
    "write_view_png",
]
