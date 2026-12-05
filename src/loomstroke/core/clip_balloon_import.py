"""Stage a CLIP balloon in the editable comic model, with its linked dialogue."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from .canvas_layer_model import _Layer
from .comic_panels.membership import TEXT_KEY, UNIT_KEY
from .psd_text_import import PsdTextFonts, apply_imported_point_text
from .vector_text_layout import TextLayoutCalculator

if TYPE_CHECKING:
    from loomstroke.io.clip_balloon import ClipOvalBalloon
    from loomstroke.io.psd_point_text import PsdPointText


def apply_imported_balloon(
    layer: _Layer, balloon: ClipOvalBalloon, dialogue: PsdPointText | None, fonts: PsdTextFonts
) -> bool:
    from loomstroke.plugins.comic_tools.balloon_objects import (  # noqa: PLC0415
        CLIP_STROKE_WIDTH_KEY,
        build_balloon_object,
    )
    from loomstroke.plugins.comic_tools.model import BalloonRecord, BalloonTail  # noqa: PLC0415

    tail = BalloonTail(enabled=False)
    offset = 0.0
    metadata: dict[str, object] = {CLIP_STROKE_WIDTH_KEY: balloon.stroke_width}
    if balloon.tail is not None:
        from loomstroke.plugins.comic_tools.clip_balloon_outline import (  # noqa: PLC0415
            CLIP_TAIL_CURVE_KEY,
            imported_tail_parameters,
        )

        params = imported_tail_parameters(
            balloon.rect, balloon.tail.base, balloon.tail.tip, balloon.tail.curve
        )
        if params is None:
            return False
        width, offset, curve = params
        if curve is not None:
            metadata[CLIP_TAIL_CURVE_KEY] = [[list(point) for point in side] for side in curve]
        tail = BalloonTail(enabled=True, target=balloon.tail.tip, width_ratio=width)
    record = BalloonRecord(
        balloon_id=layer.id,
        body_rect=balloon.rect,
        tail=tail,
        tail_base_offset=offset,
        auto_size=False,
        metadata=metadata,
    )
    body = layer
    if dialogue is not None:
        text = _Layer(id=f"{layer.id}-text", name="text", parent_id=layer.id)
        apply_imported_point_text(text, dialogue, fonts, align_clip_text=True)
        if not text.vector_objects:
            return False
        (text_obj,) = text.vector_objects
        payload = TextLayoutCalculator.extract_text_payload(text_obj)
        assert payload is not None
        frame = payload["frame"]
        x, y, width, height = balloon.rect
        record = replace(
            record,
            text_object_id=text_obj.id,
            text_frame_rel=(
                (frame["x"] - x) / width,
                (frame["y"] - y) / height,
                frame["width"] / width,
                frame["height"] / height,
            ),
        )
        text_obj.meta.update(
            layer_id=text.id,
            **{TEXT_KEY: {"schema_version": 1, "balloon_id": layer.id, "panel_id": ""}},
        )
        body = _Layer(id=f"{layer.id}-body", name="body", parent_id=layer.id)
        layer.layer_type = "group"
        layer.metadata = {UNIT_KEY: {"version": 1, "balloon_id": layer.id}}
        layer.children = [body, text]

    obj = build_balloon_object(record)
    if obj is None:
        return False
    obj.meta["layer_id"] = body.id
    body.image = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
    body.image.fill(Qt.GlobalColor.transparent)
    body.layer_type = "vector"
    body.vector_kind = "shape"
    body.vector_objects = [obj]
    return True
