"""Render changed embedded pixels through Photoshop's stored placement geometry."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import cv2
import numpy as np
from numpy.typing import NDArray
from psd_tools.constants import Tag
from psd_tools.psd.descriptor import Descriptor, List
from psd_tools.psd.tagged_blocks import TaggedBlock

from .psd_smart_object_warp import SmartObjectWarp, parse_smart_object_warp, warp_preview

if TYPE_CHECKING:
    from .psd_smart_object import PsdSmartObject

_CONFIG_TAGS = (Tag.SMART_OBJECT_LAYER_DATA1.value, Tag.SMART_OBJECT_LAYER_DATA2.value)
_MAX_SAMPLED_PIXELS = 16_777_216
_MAX_SAMPLED_DIMENSION = 32_766  # OpenCV remap uses signed 16-bit coordinates.
_MAX_ABSOLUTE_COORDINATE = 2**31 - 1
_UNIT_QUAD = np.array(((0, 0), (1, 0), (1, 1), (0, 1)), dtype=np.float32)
_UNSUPPORTED = "Unsupported Photoshop Smart Object transform."
_PREVIEW_TOO_LARGE = "The transformed Smart Object preview exceeds the supported size."


@dataclass(frozen=True, slots=True)
class SmartObjectTransform:
    quad: NDArray[np.float64]
    warp: SmartObjectWarp | None


def parse_smart_object_transform(config: Any, size: tuple[int, int]) -> SmartObjectTransform:
    """Read a supported transform without changing its original tagged bytes."""
    try:
        affine = _quad(config[b"Trnf"])
        non_affine = config.get(b"nonAffineTransform")
        quad = affine if non_affine is None else _quad(non_affine)
        warp = parse_smart_object_warp(config.get(b"warp"), config.get(b"quiltWarp"), size)
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError) as error:
        raise ValueError(_UNSUPPORTED) from error
    return SmartObjectTransform(quad, warp)


def _quad(items: Any) -> NDArray[np.float64]:
    if len(items) != 8:
        raise ValueError(_UNSUPPORTED)
    points = np.array([item.value for item in items], dtype=np.float64).reshape(4, 2)
    if not np.isfinite(points).all() or np.any(np.abs(points) > _MAX_ABSOLUTE_COORDINATE):
        raise ValueError(_UNSUPPORTED)
    edges = np.roll(points, -1, axis=0) - points
    following = np.roll(edges, -1, axis=0)
    crosses = edges[:, 0] * following[:, 1] - edges[:, 1] * following[:, 0]
    if not (np.all(crosses > 1e-6) or np.all(crosses < -1e-6)):
        raise ValueError(_UNSUPPORTED)
    return points


def _config(smart_object: PsdSmartObject) -> Any:
    configs = [raw for name, raw in smart_object.tags if name in _CONFIG_TAGS]
    if len(configs) != 1:
        raise ValueError(_UNSUPPORTED)
    block = TaggedBlock.frombytes(configs[0])
    if block is None or block.key.value not in _CONFIG_TAGS:
        raise ValueError(_UNSUPPORTED)
    return block.data.data


def _filter_disabled(effect: object) -> bool:
    return isinstance(effect, Descriptor) and getattr(effect.get(b"enab"), "value", None) is False


def _contains_active_smart_filters(config: Any) -> bool:
    if b"filterFX" not in config:
        return False
    filters = config[b"filterFX"]
    if _filter_disabled(filters):
        return False
    if isinstance(filters, Descriptor):
        entries = filters.get(b"filterFXList")
        if isinstance(entries, List) and all(_filter_disabled(entry) for entry in entries):
            return False
    return True


def smart_object_needs_photoshop(smart_object: PsdSmartObject) -> bool:
    """Identify native effects that need Photoshop to render the replacement."""
    config = _config(smart_object)
    if _contains_active_smart_filters(config):
        return True
    warp = config.get(b"quiltWarp") or config.get(b"warp")
    if not isinstance(warp, Descriptor):
        return False
    style = getattr(warp.get(b"warpStyle"), "enum", b"warpNone")
    return (
        isinstance(style, bytes)
        and style.startswith(b"warp")
        and style not in (b"warpNone", b"warpCustom")
    )


def render_smart_object_preview(
    smart_object: PsdSmartObject, rgba: NDArray[np.uint8]
) -> tuple[NDArray[np.uint8], tuple[int, int]]:
    """Return straight RGBA and a document-space origin for the new pixel cache.

    Keep the stored cache rectangle and grow it only for newly visible pixels.
    The original placement tags and the replacement source image are read-only.
    """
    width, height = smart_object.size
    if rgba.dtype != np.uint8 or rgba.shape != (height, width, 4):
        raise ValueError("The replacement pixels do not match the Smart Object canvas.")
    config = _config(smart_object)
    if _contains_active_smart_filters(config):
        raise ValueError(
            "Cannot update a Smart Object preview with active or unknown Smart Filters."
        )
    transform = parse_smart_object_transform(config, smart_object.size)
    left, top = smart_object.origin
    cache_width, cache_height = smart_object.cache_size or smart_object.size
    old_bounds = (left, top, left + cache_width, top + cache_height)
    expected = np.array(
        ((left, top), (left + width, top), (left + width, top + height), (left, top + height))
    )
    if (
        transform.warp is None
        and (cache_width, cache_height) == (width, height)
        and np.array_equal(transform.quad, expected)
    ):
        return rgba, (left, top)

    position = transform.quad.min(axis=0)
    extent = transform.quad.max(axis=0)
    x0, y0 = math.floor(position[0]), math.floor(position[1])
    x1, y1 = math.ceil(extent[0]), math.ceil(extent[1])
    preview_size = x1 - x0, y1 - y0
    _check_working_size(preview_size)
    _check_working_size((width, height))

    source = rgba.astype(np.float32)
    source[:, :, :3] *= source[:, :, 3:4] / 255.0
    local_quad = (transform.quad - (x0, y0)).astype(np.float32)
    forward = cv2.getPerspectiveTransform(_UNIT_QUAD, local_quad, cv2.DECOMP_SVD)
    try:
        inverse = np.linalg.inv(forward)
    except np.linalg.LinAlgError as error:
        raise ValueError(_UNSUPPORTED) from error
    if not np.isfinite(inverse).all():
        raise ValueError(_UNSUPPORTED)
    if transform.warp is None:
        # Photoshop's corner coordinates are pixel edges. OpenCV's sample
        # coordinates are pixel centers, at integer indices.
        center = np.array(((1, 0, 0.5), (0, 1, 0.5), (0, 0, 1)))
        source_indices = np.array(((width, 0, -0.5), (0, height, -0.5), (0, 0, 1)))
        preview = cv2.warpPerspective(
            source,
            source_indices @ inverse @ center,
            preview_size,
            flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
            borderMode=cv2.BORDER_CONSTANT,
        )
    else:
        preview = warp_preview(source, transform.warp, inverse, preview_size)
    return _cache_image(preview, (x0, y0), old_bounds)


def _check_working_size(size: tuple[int, int]) -> None:
    width, height = size
    if min(size) <= 0 or max(size) > _MAX_SAMPLED_DIMENSION or width * height > _MAX_SAMPLED_PIXELS:
        raise ValueError(_PREVIEW_TOO_LARGE)


def _cache_image(
    preview: NDArray[np.float32],
    origin: tuple[int, int],
    old_bounds: tuple[int, int, int, int],
) -> tuple[NDArray[np.uint8], tuple[int, int]]:
    x, y = origin
    left, top, right, bottom = old_bounds
    alpha = np.clip(preview[:, :, 3:4], 0, 255)
    coverage = alpha[:, :, 0] >= 0.5
    rows = np.flatnonzero(coverage.any(axis=1))
    columns = np.flatnonzero(coverage.any(axis=0))
    if not rows.size:
        _check_working_size((right - left, bottom - top))
        return np.zeros((bottom - top, right - left, 4), dtype=np.uint8), (left, top)

    near_x, far_x = int(columns[0]), int(columns[-1]) + 1
    near_y, far_y = int(rows[0]), int(rows[-1]) + 1
    left, top = min(left, x + near_x), min(top, y + near_y)
    right, bottom = max(right, x + far_x), max(bottom, y + far_y)
    _check_working_size((right - left, bottom - top))
    result = np.zeros((bottom - top, right - left, 4), dtype=np.uint8)
    crop = np.s_[near_y:far_y, near_x:far_x]
    selected_alpha = alpha[crop]
    selected_rgb = preview[crop][..., :3]
    straight_rgb = np.divide(
        selected_rgb * 255.0,
        selected_alpha,
        out=np.zeros_like(selected_rgb),
        where=selected_alpha >= 0.5,
    )
    target = result[y + near_y - top : y + far_y - top, x + near_x - left : x + far_x - left]
    target[:, :, :3] = np.rint(np.clip(straight_rgb, 0, 255)).astype(np.uint8)
    target[:, :, 3:4] = np.rint(selected_alpha).astype(np.uint8)
    return result, (left, top)
