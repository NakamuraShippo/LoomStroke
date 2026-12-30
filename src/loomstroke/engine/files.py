"""Picture files of 32-bit floating point numbers, read and written by the engine.

The engine opens, converts and writes the file itself, from its path:
no pixel passes through Python.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .loading import load_engine


def float_image_kind(path: Path) -> str | None:
    """`exr`, `hdr` or `tiff` (of floating point numbers), by the contents of the file."""
    kind = load_engine().float_image_kind(str(path))
    return None if kind is None else str(kind)


def read_float_image(path: Path, max_pixels: int) -> Any:
    """The picture as an "rgba32f" engine layer: premultiplied linear light.

    Raises OSError when the file cannot be read and ValueError when it is damaged, too
    large or of a kind the engine does not read.
    """
    return load_engine().read_float_image(str(path), int(max_pixels))


def write_float_image(
    path: Path, layer: Any, kind: str, *, dpi: tuple[float, float] | None = None
) -> None:
    """Write the values of an "rgba32f" engine layer as `exr`, `hdr` or `tiff`.

    EXR and TIFF keep every value. An HDR holds about three digits and no alpha. Only the
    TIFF stores the resolution. Raises OSError when the file cannot be written.
    """
    load_engine().write_float_image(str(path), layer, kind, dpi)


def write_view_png(
    path: Path,
    layer: Any,
    bits: int,
    *,
    exposure: float = 0.0,
    dpi: tuple[float, float] | None = None,
) -> None:
    """Write an "rgba32f" engine layer as it is looked at, `exposure` stops brighter.

    A PNG of 8 or 16 bits a channel on the curve of sRGB. Raises OSError as above.
    """
    load_engine().write_view_png(str(path), layer, bits, 2.0**exposure, dpi)
