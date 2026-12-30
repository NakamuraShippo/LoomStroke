"""Canvas size, flip, rotation and Image Size of 16-bit layers.

Canvas size, flip and rotation move whole pixels and resample none; Image Size filters the
premultiplied channels with the 8-bit kernels.

The engine has no operation that flips or turns tiles, so each layer is read a band of rows
at a time, moved with NumPy and written into a new engine layer. A band costs one tile row
of memory, and bands without a pixel are not written (they keep no tiles).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np
from PIL import Image

from loomstroke.engine.tiles import new_tile_layer, tile_size

from .buffer import DeepColorBuffer
from .display import display_image
from .edit_guard import is_deep_color_document, require_editable, require_not_view_only
from .pixels import DeepColorPixels
from .placement import lies_on_page

# Where a band of source rows goes: (band, top row) -> (moved band, x, y) in the new layer.
_Place = Callable[[np.ndarray, int], tuple[np.ndarray, int, int]]


def require_plain_layers(canvas: Any, operation: str) -> None:
    """Refuse when a layer of a 16-bit document does not lie on the page by whole pixels.

    A layer moved by whole pixels turns, is cut and is scaled with the page (Steps 5-7c,
    5-7d); a scaled or turned layer and comic frames keep their pixels behind a placement
    this module does not carry along.
    """
    if not is_deep_color_document(canvas) or getattr(canvas, "_deep_color_replacing", 0):
        return
    require_not_view_only(canvas, operation)
    from loomstroke.core.comic_panels.canvas_crop_plan import (  # noqa: PLC0415
        has_managed_frames,
    )
    from loomstroke.core.comic_panels.membership import PART_KEY  # noqa: PLC0415

    page = (int(canvas._width), int(canvas._height))
    for layer in canvas._flatten_layers():
        deep = getattr(layer, "deep_color", None)
        if (layer.metadata or {}).get(PART_KEY) or (
            deep is not None and not lies_on_page(layer, page)
        ):
            require_editable(canvas, f"{operation} with a moved layer")
    if has_managed_frames(canvas):
        require_editable(canvas, f"{operation} with comic frames")


class DeepColorGeometry:
    """The 16-bit side of `CanvasGeometryService`, next to `NativeCmykGeometry`."""

    @staticmethod
    def capture(layers: Any) -> dict[str, DeepColorPixels]:
        return {
            layer.id: layer.deep_color.snapshot()
            for layer in layers
            if getattr(layer, "deep_color", None) is not None
        }

    @staticmethod
    def restore(layer: Any, snapshot: Any) -> None:
        """Undo and redo build the buffer from the pixels the history holds, every time."""
        pixels = getattr(snapshot, "deep_layers", {}).get(layer.id)
        if pixels is not None:
            layer.deep_color = DeepColorBuffer(pixels)

    @staticmethod
    def flip(layer: Any, horizontal: bool, vertical: bool) -> None:
        deep = getattr(layer, "deep_color", None)
        if deep is None:
            return
        height = deep.height

        def place(band: np.ndarray, top: int) -> tuple[np.ndarray, int, int]:
            if horizontal:
                band = band[:, ::-1]
            if vertical:
                return band[::-1], 0, height - top - band.shape[0]
            return band, 0, top

        _replace(layer, _moved(deep.snapshot(), deep.width, height, place))

    @staticmethod
    def rotate(layer: Any, angle: int) -> None:
        """Turn by 90 (clockwise), -90 or 180 degrees, as `QTransform.rotate` does on screen."""
        deep = getattr(layer, "deep_color", None)
        if deep is None:
            return
        width, height = deep.width, deep.height
        if angle == 180:
            DeepColorGeometry.flip(layer, True, True)
            return

        def place(band: np.ndarray, top: int) -> tuple[np.ndarray, int, int]:
            rows = band.shape[0]
            if angle == 90:
                return np.rot90(band, -1), height - top - rows, 0
            return np.rot90(band, 1), top, 0

        _replace(layer, _moved(deep.snapshot(), height, width, place))

    @staticmethod
    def resize(layer: Any, width: int, height: int, shift_x: int, shift_y: int) -> None:
        """Extend with transparency or cut to `width` x `height`; old origin moves by the shift."""
        deep = getattr(layer, "deep_color", None)
        if deep is None:
            return
        _replace(layer, reframe(deep.snapshot(), width, height, shift_x, shift_y))

    @staticmethod
    def resample(layer: Any, width: int, height: int, mode: Any) -> None:
        """Image Size: scale to `width` x `height`; the display copy is made from the result."""
        deep = getattr(layer, "deep_color", None)
        if deep is None:
            return
        _replace(layer, resampled(deep.snapshot(), int(width), int(height), mode))


def resampled(source: DeepColorPixels, width: int, height: int, mode: Any) -> DeepColorPixels:
    """`source` scaled to `width` x `height` with the kernel 8-bit Image Size uses (design F3).

    Pillow filters each premultiplied channel in 32-bit floats, as it filters the 8-bit
    premultiplied channels; a colour that a negative lobe lifts above its alpha is cut to it.
    """
    from loomstroke.core.image_size.interpolation import InterpolationMode  # noqa: PLC0415
    from loomstroke.core.image_size.raster_resample_service import (  # noqa: PLC0415
        RasterResampleService,
    )

    normalized = InterpolationMode.normalize(mode)
    if normalized is None:
        raise ValueError(f"unsupported interpolation mode: {mode!r}")
    kernel = RasterResampleService._FILTERS[normalized]
    if source.layer().stored_tiles == 0:
        return DeepColorPixels.transparent(source.pixel_format, width, height)
    values = source.read(0, 0, source.width, source.height)
    scaled = np.empty((height, width, 4), np.uint16)
    for channel in range(4):
        plane = Image.fromarray(values[:, :, channel].astype(np.float32), "F")
        filtered = np.asarray(plane.resize((width, height), kernel), np.float32)
        scaled[:, :, channel] = np.rint(np.clip(filtered, 0, 65535)).astype(np.uint16)
    np.minimum(scaled[:, :, :3], scaled[:, :, 3:], out=scaled[:, :, :3])
    return DeepColorPixels.from_array(scaled)


def reframe(
    source: DeepColorPixels, width: int, height: int, shift_x: int, shift_y: int
) -> DeepColorPixels:
    """`source` in a new `width` x `height` layer, its corner at (shift_x, shift_y).

    What falls outside is cut away; what the source does not reach is transparent.
    """
    left, top = max(0, shift_x), max(0, shift_y)
    right = min(width, shift_x + source.width)
    bottom = min(height, shift_y + source.height)
    if left >= right or top >= bottom:
        return DeepColorPixels.transparent(source.pixel_format, width, height)
    # Read only the rows that stay, and only their columns that stay.
    first, last = top - shift_y, bottom - shift_y
    x, columns = left - shift_x, right - left

    def place(band: np.ndarray, row: int) -> tuple[np.ndarray, int, int]:
        return band, left, row + shift_y

    return _moved(source, width, height, place, rows=(first, last), columns=(x, columns))


def _moved(
    source: DeepColorPixels,
    width: int,
    height: int,
    place: _Place,
    *,
    rows: tuple[int, int] | None = None,
    columns: tuple[int, int] | None = None,
) -> DeepColorPixels:
    first, last = rows if rows is not None else (0, source.height)
    x, span = columns if columns is not None else (0, source.width)
    reader = source.layer()
    target = new_tile_layer(source.pixel_format, int(width), int(height))
    step = tile_size()
    for top in range(first, last, step):
        count = min(step, last - top)
        band = np.empty((count, span, 4), np.uint16)
        reader.read_into(x, top, span, count, band.view(np.uint8))
        if not band.any():
            continue  # Nothing to keep: the new layer holds no tile for it.
        moved, to_x, to_y = place(band, top)
        moved = np.ascontiguousarray(moved)
        target.write(to_x, to_y, moved.shape[1], moved.shape[0], moved.view(np.uint8))
    return DeepColorPixels(source.pixel_format, target.width, target.height, target.snapshot())


def _replace(layer: Any, pixels: DeepColorPixels) -> None:
    """New 16-bit pixels and the display copy made from them, so the two always agree."""
    layer.deep_color = DeepColorBuffer(pixels)
    layer.image = display_image(pixels)
