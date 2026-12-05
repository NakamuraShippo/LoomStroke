"""Read and write single-path, solid RGB shape layers in Photoshop files."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from psd_tools.constants import Tag
from psd_tools.psd.descriptor import Descriptor, Double
from psd_tools.psd.vector import (
    ClosedKnotLinked,
    ClosedKnotUnlinked,
    ClosedPath,
    InitialFillRule,
    Path,
    PathFillRule,
)

from .psd_color import psd_color_to_srgb

Point = tuple[float, float]
_MAX_COORDINATE = 1_000_000
_RGB_KEYS = (b"Rd  ", b"Grn ", b"Bl  ")


@dataclass(frozen=True)
class PsdShapeKnot:
    anchor: Point
    entering: Point
    leaving: Point
    linked: bool


@dataclass(frozen=True)
class PsdSolidShape:
    color: tuple[int, int, int]
    knots: tuple[PsdShapeKnot, ...]

    def fits(self, width: int, height: int) -> bool:
        if not 2 <= len(self.knots) <= 65535:
            return False
        limit = 128 - 2**-24  # Largest signed 8.24 coordinate.
        return all(
            -128 <= x / width <= limit and -128 <= y / height <= limit
            for knot in self.knots
            for x, y in (knot.anchor, knot.entering, knot.leaving)
        )


def _rgb_components(blocks) -> tuple[int, int, int] | None:
    modern = blocks.get_data(Tag.VECTOR_STROKE_CONTENT_DATA)
    if modern is not None and modern.key != b"SoCo":
        return None
    fill = modern if modern is not None else blocks.get_data(Tag.SOLID_COLOR_SHEET_SETTING)
    color = fill.get(b"Clr ") if fill is not None else None
    if not isinstance(color, Descriptor) or color.classID != b"RGBC":
        return None
    components = []
    for key in _RGB_KEYS:
        value = getattr(color.get(key), "value", None)
        # Photoshop can write a number within a few millionths of an integer.
        if (
            not isinstance(value, (float, int))
            or not isfinite(value)
            or not -0.001 <= value <= 255.001
        ):
            return None
        components.append(min(255, max(0, round(value))))
    return components[0], components[1], components[2]


def _shape_knots(mask, width: int, height: int) -> tuple[PsdShapeKnot, ...]:
    if (
        mask is None
        or mask.disabled
        or mask.inverted
        or mask.not_linked
        or mask.initial_fill_rule != 0
        or len(mask.paths) != 1
    ):
        return ()
    (path,) = mask.paths
    if not path.is_closed() or path.operation not in (0, 1) or len(path) < 2:
        return ()

    def point(yx) -> Point:
        y, x = yx
        return x * width, y * height

    knots = []
    for knot in path:
        anchor, entering, leaving = map(point, (knot.anchor, knot.preceding, knot.leaving))
        if not all(
            abs(value) <= _MAX_COORDINATE for pair in (anchor, entering, leaving) for value in pair
        ):
            return ()
        knots.append(PsdShapeKnot(anchor, entering, leaving, isinstance(knot, ClosedKnotLinked)))
    return tuple(knots)


def read_solid_shape(layer, width: int, height: int) -> PsdSolidShape | None:
    if layer.kind != "shape" or layer.fill_opacity != 255:
        return None
    blocks = layer.tagged_blocks
    stroke = blocks.get_data(Tag.VECTOR_STROKE_DATA)
    if stroke is not None and (
        getattr(stroke.get(b"strokeEnabled"), "value", None) is not False
        or getattr(stroke.get(b"fillEnabled"), "value", None) is not True
    ):
        return None
    color = _rgb_components(blocks)
    if color is None:
        return None
    knots = _shape_knots(layer.vector_mask, width, height)
    if not knots:
        return None
    return PsdSolidShape(psd_color_to_srgb(layer, color), knots)


def attach_solid_shape(layer, shape: PsdSolidShape, width: int, height: int) -> None:
    def normalized(point: Point) -> Point:
        x, y = point
        return y / height, x / width

    knots = []
    for knot in shape.knots:
        record = ClosedKnotLinked if knot.linked else ClosedKnotUnlinked
        knots.append(record(*map(normalized, (knot.entering, knot.anchor, knot.leaving))))
    color = Descriptor(
        {key: Double(value) for key, value in zip(_RGB_KEYS, shape.color, strict=True)},
        classID=b"RGBC",
    )
    layer.tagged_blocks.set_data(Tag.SOLID_COLOR_SHEET_SETTING, {b"Clr ": color})
    layer.tagged_blocks.set_data(
        Tag.VECTOR_MASK_SETTING1,
        path=Path([PathFillRule(), InitialFillRule(0), ClosedPath(knots)]),
    )
    layer._record.flags.pixel_data_irrelevant = True
