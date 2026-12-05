"""Convert detached Photoshop shape paths to native editable vector geometry."""

from __future__ import annotations

from loomstroke.io.psd_solid_shape import PsdShapeKnot, PsdSolidShape

from .canvas_layer_model import _Layer
from .comic_panels.membership import PART_KEY
from .comic_panels.vector_page_basis import BASIS_KEY
from .vector_stroke_visibility import NO_PEN_AT_ZERO_WIDTH, is_fill_only


def apply_imported_solid_shape(layer: _Layer, shape: PsdSolidShape) -> None:
    from loomstroke.plugins.vector_tools.common import (  # noqa: PLC0415
        Anchor,
        VectorPath,
        VectorStyle,
        make_vector_object,
    )

    anchors = []
    for knot in shape.knots:
        x, y = knot.anchor
        anchors.append(
            Anchor(
                pos=knot.anchor,
                kind="smooth" if knot.linked else "corner",
                h_in=(knot.entering[0] - x, knot.entering[1] - y),
                h_out=(knot.leaving[0] - x, knot.leaving[1] - y),
            )
        )
    layer.layer_type = "vector"
    layer.vector_kind = "shape"
    layer.vector_objects = [
        make_vector_object(
            [VectorPath(anchors, closed=True)],
            VectorStyle(stroke_width=0, fill_enabled=True, fill_color=shape.color),
            {NO_PEN_AT_ZERO_WIDTH: True},
        )
    ]


def capture_solid_shape(
    canvas, layer: _Layer, width: int, height: int, offset: tuple[int, int]
) -> PsdSolidShape | None:
    if (
        layer.vector_kind != "shape"
        or len(layer.vector_objects) != 1
        or (layer.metadata or {}).get(PART_KEY, {}).get(BASIS_KEY)
        or getattr(canvas, "_vector_preview", None) is not None
    ):
        return None
    mask = layer.layer_mask
    if mask is not None and (mask.width(), mask.height()) != (width, height):
        return None
    (obj,) = layer.vector_objects
    color = obj.style.fill_color
    if (
        not is_fill_only(obj.style, obj.meta)
        or not obj.style.fill_enabled
        or color is None
        or obj.preview
        or len(obj.paths) != 1
        or not obj.paths[0].closed
    ):
        return None

    def absolute(pos, handle=None):
        dx, dy = handle or (0, 0)
        return pos[0] + dx + offset[0], pos[1] + dy + offset[1]

    knots = tuple(
        PsdShapeKnot(
            absolute(anchor.pos),
            absolute(anchor.pos, anchor.h_in),
            absolute(anchor.pos, anchor.h_out),
            anchor.kind == "smooth",
        )
        for anchor in obj.paths[0].anchors
    )
    shape = PsdSolidShape(color, knots)
    return shape if shape.fits(width, height) else None
