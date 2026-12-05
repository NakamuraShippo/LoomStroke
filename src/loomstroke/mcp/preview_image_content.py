"""Crop and downscale a PNG for an inline MCP image block, keeping the coordinate mapping."""

from __future__ import annotations

import math
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, UnidentifiedImageError

DEFAULT_MAX_DIMENSION = 1024
MIN_MAX_DIMENSION = 64
MAX_MAX_DIMENSION = 4096


class PreviewImageError(ValueError):
    """The source image or the requested crop cannot produce a preview."""


@dataclass(frozen=True, slots=True)
class PreviewImage:
    """PNG bytes plus what a client needs to map its pixels back to the source."""

    png: bytes
    source_size: tuple[int, int]
    crop_rect: tuple[int, int, int, int]  # x, y, width, height in source pixels
    returned_size: tuple[int, int]

    def metadata(self) -> dict[str, object]:
        x, y, width, height = self.crop_rect
        return {
            "sourceDimensions": {"width": self.source_size[0], "height": self.source_size[1]},
            "cropRect": {"x": x, "y": y, "width": width, "height": height},
            "returnedDimensions": {
                "width": self.returned_size[0],
                "height": self.returned_size[1],
            },
            # source = cropRect.xy + returned pixel * scale
            "scale": {
                "x": width / self.returned_size[0],
                "y": height / self.returned_size[1],
            },
        }


def valid_max_dimension(value: object) -> bool:
    return type(value) is int and MIN_MAX_DIMENSION <= value <= MAX_MAX_DIMENSION


def pixel_crop_rect(
    bounds: tuple[float, float, float, float], source_size: tuple[int, int]
) -> tuple[int, int, int, int]:
    """Smallest whole-pixel rect covering `bounds`, clipped to the source image."""

    if not all(math.isfinite(value) for value in bounds):
        raise PreviewImageError("crop bounds must be finite")
    x, y, width, height = bounds
    left = max(0, math.floor(x))
    top = max(0, math.floor(y))
    right = min(source_size[0], math.ceil(x + width))
    bottom = min(source_size[1], math.ceil(y + height))
    if right <= left or bottom <= top:
        raise PreviewImageError("crop bounds do not overlap the image")
    return left, top, right - left, bottom - top


def preview_image(
    png_bytes: bytes,
    *,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    crop_bounds: tuple[float, float, float, float] | None = None,
) -> PreviewImage:
    """Crop (optional), then shrink so the long side fits `max_dimension`. Never enlarges."""

    if not valid_max_dimension(max_dimension):
        raise PreviewImageError(
            f"max dimension must be an integer from {MIN_MAX_DIMENSION} to {MAX_MAX_DIMENSION}"
        )
    try:
        with Image.open(BytesIO(png_bytes)) as opened:
            image = opened.convert("RGBA")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise PreviewImageError("image could not be decoded") from exc
    source_size = image.size
    crop = (0, 0, *source_size)
    if crop_bounds is not None:
        crop = pixel_crop_rect(crop_bounds, source_size)
        image = image.crop((crop[0], crop[1], crop[0] + crop[2], crop[1] + crop[3]))
    long_side = max(image.size)
    if long_side > max_dimension:
        ratio = max_dimension / long_side
        image = image.resize(
            (max(1, round(image.width * ratio)), max(1, round(image.height * ratio))),
            Image.Resampling.LANCZOS,
        )
    out = BytesIO()
    image.save(out, format="PNG")
    return PreviewImage(out.getvalue(), source_size, crop, image.size)


__all__ = [
    "DEFAULT_MAX_DIMENSION",
    "MAX_MAX_DIMENSION",
    "MIN_MAX_DIMENSION",
    "PreviewImage",
    "PreviewImageError",
    "pixel_crop_rect",
    "preview_image",
    "valid_max_dimension",
]
