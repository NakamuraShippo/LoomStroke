"""The pixels of one deep colour layer at one moment. Safe to read on a save thread."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from loomstroke.engine.pixel_format import PixelFormat
from loomstroke.engine.tiles import new_tile_layer, tile_size

# The format of each document mode a document can be created or read in.
_FORMATS = {"rgba16": PixelFormat.RGBA16}
# A 32-bit document only comes from an image file (Step 5-9): none is created or saved.
MODE_IDS = {PixelFormat.RGBA16: "rgba16", PixelFormat.RGBA32F: "rgba32f"}
_DTYPES = {PixelFormat.RGBA16: np.dtype(np.uint16), PixelFormat.RGBA32F: np.dtype(np.float32)}


def format_of_mode(mode_id: str) -> PixelFormat:
    try:
        return _FORMATS[mode_id]
    except KeyError:
        raise ValueError(f"Not a deep colour mode: {mode_id!r}") from None


@dataclass(frozen=True, slots=True, eq=False)
class DeepColorPixels:
    """Premultiplied pixels held as an engine snapshot, which shares tiles and copies none."""

    pixel_format: PixelFormat
    width: int
    height: int
    tiles: Any  # _loomstroke_engine.TileSnapshot

    def __post_init__(self) -> None:
        if self.pixel_format not in MODE_IDS:
            raise ValueError(f"Deep colour layers cannot hold {self.pixel_format.value}")

    def __copy__(self) -> DeepColorPixels:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> DeepColorPixels:
        # Immutable, and the engine snapshot cannot be pickled: a copied page shares it.
        return self

    @classmethod
    def transparent(cls, pixel_format: PixelFormat, width: int, height: int) -> DeepColorPixels:
        layer = new_tile_layer(pixel_format, int(width), int(height))
        return cls(pixel_format, layer.width, layer.height, layer.snapshot())

    @classmethod
    def from_array(
        cls,
        values: np.ndarray,
        *,
        width: int | None = None,
        height: int | None = None,
        origin: tuple[int, int] = (0, 0),
    ) -> DeepColorPixels:
        """Pixels of a `width` x `height` layer that holds `values` at `origin`.

        `values` is rows x columns x 4 premultiplied uint16, red first.
        """
        values = np.ascontiguousarray(values)
        if values.ndim != 3 or values.shape[2] != 4 or values.dtype != np.uint16:
            raise ValueError("Deep colour pixels are rows x columns x 4 uint16")
        if np.any(values[:, :, :3] > values[:, :, 3:]):
            raise ValueError("Deep colour pixels are premultiplied: no colour above its alpha")
        rows, columns = values.shape[:2]
        x, y = origin
        layer = new_tile_layer(
            PixelFormat.RGBA16,
            columns + x if width is None else int(width),
            rows + y if height is None else int(height),
        )
        if rows and columns:
            layer.write(x, y, columns, rows, values.view(np.uint8))
        return cls(PixelFormat.RGBA16, layer.width, layer.height, layer.snapshot())

    @property
    def mode_id(self) -> str:
        return MODE_IDS[self.pixel_format]

    def layer(self) -> Any:
        """A new engine layer with these pixels; writing to it leaves this object as it is."""
        layer = new_tile_layer(self.pixel_format, self.width, self.height)
        layer.restore(self.tiles)
        return layer

    def read(self, x: int, y: int, width: int, height: int) -> np.ndarray:
        """Rows x columns x 4 of the rectangle, as a new array."""
        return _read(self.layer(), self.pixel_format, x, y, width, height)

    def content_bounds(self) -> tuple[int, int, int, int] | None:
        """The smallest (x, y, width, height) that holds every pixel that is not zero."""
        layer = self.layer()
        if layer.stored_tiles == 0:
            return None
        step = tile_size()
        columns = np.zeros(self.width, bool)
        rows = np.zeros(self.height, bool)
        for top in range(0, self.height, step):
            band_height = min(step, self.height - top)
            band = _read(layer, self.pixel_format, 0, top, self.width, band_height)
            filled = np.any(band, axis=2)
            columns |= np.any(filled, axis=0)
            rows[top : top + band_height] = np.any(filled, axis=1)
        xs, ys = np.flatnonzero(columns), np.flatnonzero(rows)
        if not xs.size:
            return None
        return int(xs[0]), int(ys[0]), int(xs[-1] - xs[0] + 1), int(ys[-1] - ys[0] + 1)


def _read(
    layer: Any, pixel_format: PixelFormat, x: int, y: int, width: int, height: int
) -> np.ndarray:
    values = np.empty((height, width, 4), _DTYPES[pixel_format])
    if width and height:
        layer.read_into(x, y, width, height, values.view(np.uint8))
    return values
