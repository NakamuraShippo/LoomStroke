"""Resolve visible raster ink footprints in detached worker preparation only."""

import math
import sys
from dataclasses import replace

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from loomstroke.core.alpha_content_bounds import alpha_content_bounds
from loomstroke.core.comic_panels.models import ContentBounds
from loomstroke.core.command_types import LayerTransform
from loomstroke.core.mask_coverage import mask_visible_pixels


def _alpha_rect(image, mask=None, *, mask_offset=(0, 0)):
    if image is None or image.isNull():
        return None
    ox, oy = mask_offset
    x0, y0, x1, y1 = 0, 0, image.width(), image.height()
    if mask is not None:
        x0, y0 = max(x0, -ox), max(y0, -oy)
        x1, y1 = min(x1, mask.width() - ox), min(y1, mask.height() - oy)
    if x0 >= x1 or y0 >= y1:
        return None
    # A masked ARGB32 source can be read one band at a time without first
    # allocating a page-sized Alpha8 copy.
    if mask is not None and image.format() in (
        QImage.Format.Format_ARGB32,
        QImage.Format.Format_ARGB32_Premultiplied,
    ):
        coverage, stride = image, 4
        alpha_offset = 3 if sys.byteorder == "little" else 0
    else:
        coverage, stride, alpha_offset = image.convertToFormat(QImage.Format.Format_Alpha8), 1, 0
    pixels = np.frombuffer(coverage.constBits(), np.uint8).reshape(
        coverage.height(), coverage.bytesPerLine()
    )[:, alpha_offset : coverage.width() * stride : stride]
    left, top, right, bottom = x1, y1, -1, -1
    for start in range(y0, y1, 128):
        stop = min(start + 128, y1)
        band = pixels[start:stop, x0:x1]
        if mask is not None:
            mask_rect = QRect(x0 + ox, start + oy, x1 - x0, stop - start)
            visible = mask_visible_pixels(mask, mask_rect)
            if not np.any(visible):
                continue
            band = np.logical_and(band, visible)
        bounds = alpha_content_bounds(band)
        if bounds is None:
            continue
        x, y, w, h = bounds
        left, right = min(left, x0 + x), max(right, x0 + x + w - 1)
        top, bottom = min(top, start + y), max(bottom, start + y + h - 1)
    return (left, top, right - left + 1, bottom - top + 1) if right >= left else None


def _aligned_mask(values, affine, page_size):
    mask = values["layer_mask"]
    if not values["mask_enabled"] or mask is None:
        return None, (0, 0)
    if (mask.width(), mask.height()) != page_size:
        # Like the renderer, a non-page-sized mask matching the image
        # follows the raster. Intersect in source space before placement.
        image = values["image"]
        return (mask if image is not None and mask.size() == image.size() else None), (0, 0)

    # Prefer the page basis when the page, raster, and mask all match.
    # Exact overlap with the page mask requires an integer translation.
    if (
        (affine.a, affine.b, affine.c, affine.d) != (1, 0, 0, 1)
        or not float(affine.tx).is_integer()
        or not float(affine.ty).is_integer()
    ):
        return None, (0, 0)
    return mask, (int(affine.tx), int(affine.ty))


def _part_bounds(state, layer_id, page_size, seen=frozenset()):  # noqa: PLR0911 - unknown bounds
    if layer_id in seen:
        return None
    part = state.panel_parts.get(layer_id)
    if part is None:
        return None
    values = part.values
    if values["effect_type"]:
        return None
    if values["layer_type"] == "group":
        if (
            values["transform"] != LayerTransform.identity()
            or values["offset_x"]
            or values["offset_y"]
        ):
            return None
        rects = [
            _part_bounds(state, child, page_size, seen | {layer_id}) for child in part.children
        ]
        if not rects or any(rect is None for rect in rects):
            return None
        points = [(r[0], r[1]) for r in rects] + [(r[0] + r[2], r[1] + r[3]) for r in rects]
    elif values["layer_type"] == "raster":
        transform = values["transform"]
        if transform == LayerTransform.identity():
            transform = transform.with_translation(values["offset_x"], values["offset_y"])
        affine = transform.to_affine()
        mask, offset = _aligned_mask(values, affine, page_size)
        rect = _alpha_rect(values["image"], mask, mask_offset=offset)
        if rect is None:
            return None
        x, y, w, h = rect
        points = [
            affine.apply(*point) for point in ((x, y), (x + w, y), (x + w, y + h), (x, y + h))
        ]
    else:
        points = [
            a.pos for obj in values["vector_objects"] for path in obj.paths for a in path.anchors
        ]
    if not points or not all(math.isfinite(value) for point in points for value in point):
        return None
    xs, ys = zip(*points, strict=True)
    bounds = min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
    return bounds if min(bounds[2:]) > 0 else None


def state_with_raster_bounds(state, *, page_size):
    return replace(
        state,
        panel_contents={
            group_id: tuple(
                (
                    unit
                    if unit.bounds.bounds is not None
                    else replace(
                        unit,
                        bounds=ContentBounds(
                            unit.layer_id, _part_bounds(state, unit.layer_id, page_size)
                        ),
                    )
                )
                for unit in units
            )
            for group_id, units in state.panel_contents.items()
        },
    )
