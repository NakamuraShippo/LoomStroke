"""Promote an imported rectangular CLIP page to ordinary comic-tool panels."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from PySide6.QtGui import QImage

from .canvas_layer_model import _Layer
from .comic_panels.membership import balloon_objects_for_panel
from .comic_panels.models import PanelFrameError, Rect

if TYPE_CHECKING:
    from loomstroke.io.clip_frames import FrameRect
    from loomstroke.io.psd_layer_node import PsdLayerNode

_MAX_GROUP_DEPTH = 8


def _aligned(value: float, quantum: float) -> float:
    snapped = round(value / quantum) * quantum
    if abs(value - snapped) > 0.005:
        raise PanelFrameError("CLIP frame is outside the pixel-aligned conversion range")
    return snapped


def _frame_geometry(frame: FrameRect, size: tuple[int, int]) -> tuple[Rect, float]:
    radius = _aligned(frame.radius, 0.5)
    left, top = (_aligned(value, 0.5) for value in (frame.left, frame.top))
    right, bottom = (_aligned(value, 0.5) for value in (frame.right, frame.bottom))
    if (
        radius <= 0
        or min(right - left, bottom - top) <= max(2 * radius, 16)
        or left < radius
        or top < radius
        or right + radius > size[0]
        or bottom + radius > size[1]
        or any(
            value % 1 for value in (left - radius, right + radius, top - radius, bottom + radius)
        )
    ):
        raise PanelFrameError("CLIP frame cannot be rebuilt on the page pixel grid")
    return (left, top, right - left, bottom - top), 2 * radius


def _contains_nested_frames(node: PsdLayerNode) -> bool:
    return any(child.clip_frame_rects or _contains_nested_frames(child) for child in node.children)


def _group_depth(node: PsdLayerNode) -> int:
    return int(node.group) + max((_group_depth(child) for child in node.children), default=0)


def _inside_panel(layer: _Layer, parent_id: str, panel_id: str) -> _Layer:
    return replace(
        layer,
        parent_id=parent_id,
        vector_objects=balloon_objects_for_panel(layer.vector_objects, panel_id),
        children=[_inside_panel(child, layer.id, panel_id) for child in layer.children],
    )


def allows_clip_panel_import(canvas) -> bool:
    """One page has one comic layout, so an append cannot replace an existing layout."""
    from loomstroke.plugins.comic_tools.model import (  # noqa: PLC0415
        LAYER_ROLE_FRAMES,
        layer_comic_role,
    )

    return canvas.native_cmyk().profile() is None and not any(
        layer_comic_role(layer) == LAYER_ROLE_FRAMES for layer in canvas._flatten_layers()
    )


def build_clip_panel_layers(
    nodes: tuple[PsdLayerNode, ...],
    layers: list[_Layer],
    page_size: tuple[int, int],
    *,
    source_size: tuple[int, int] | None = None,
) -> list[_Layer]:
    """Return a complete replacement tree, or preserve the original import."""
    frames = [(index, node) for index, node in enumerate(nodes) if node.clip_frame_rects]
    if not frames or any(_contains_nested_frames(node) for node in nodes):
        return layers
    if any(
        len(node.clip_frame_rects) != 1
        or not node.mask_enabled
        or node.opacity != 1.0
        or node.clipping
        or node.locked
        or _group_depth(node) + 1 > _MAX_GROUP_DEPTH
        for _, node in frames
    ):
        return layers
    source_width, source_height = source_size or page_size
    frame_limit = min(source_width, page_size[0]), min(source_height, page_size[1])
    try:
        geometry = [_frame_geometry(node.clip_frame_rects[0], frame_limit) for _, node in frames]
        return _build_native_frames(frames, geometry, layers, page_size)
    except PanelFrameError:
        return layers


def _build_native_frames(frames, geometry, layers, page_size):
    from loomstroke.plugins.comic_tools import layout_tree as layout_model  # noqa: PLC0415
    from loomstroke.plugins.comic_tools.balloon_objects import (  # noqa: PLC0415
        PANEL_STYLE,
        build_panel_object,
    )
    from loomstroke.plugins.comic_tools.clip_rect_layout import recover_clip_layout  # noqa: PLC0415
    from loomstroke.plugins.comic_tools.model import (  # noqa: PLC0415
        LAYER_ROLE_FRAMES,
        PanelRecord,
        layer_role_marker,
        merged_layer_metadata_with_layout,
    )
    from loomstroke.plugins.comic_tools.panel_frame_conversion import (  # noqa: PLC0415
        prepare_panel_frame_conversion,
    )
    from loomstroke.plugins.comic_tools.panel_frame_layout_adapter import (  # noqa: PLC0415
        layout_snapshot,
    )
    from loomstroke.plugins.comic_tools.service import FRAMES_LAYER_NAME  # noqa: PLC0415

    layout = recover_clip_layout(tuple(rect for rect, _ in geometry))
    if layout is None:
        return layers
    snapshot = layout_snapshot(layout, page_size, {})
    region_by_id = {region.panel_id: region for region in snapshot.regions}
    refs_by_id: dict[str, dict] = {panel_id: {} for panel_id in region_by_id}
    for panel_id, side, ref in snapshot.boundaries:
        refs_by_id[panel_id][side] = ref

    placeholder = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
    placeholder.fill(0)
    registry = _Layer(
        id=f"comic-frames-{uuid4().hex}",
        name=FRAMES_LAYER_NAME,
        layer_type="vector",
        vector_kind="shape",
        image=placeholder,
        metadata=merged_layer_metadata_with_layout(
            layer_role_marker(LAYER_ROLE_FRAMES), layout_model.layout_to_payload(layout)
        ),
    )
    order = {panel_id: index for index, panel_id in enumerate(layout.reading_order)}
    replacements = list(layers)
    for number, ((index, _node), (_, stroke_width)) in enumerate(
        zip(frames, geometry, strict=True), 1
    ):
        panel_id = f"panel-{number}"
        region = region_by_id[panel_id]
        record = PanelRecord(panel_id, reading_order=order[panel_id], gutter_px=layout.gutter_px)
        style = replace(PANEL_STYLE, stroke_color=(0, 0, 0), stroke_width=stroke_width)
        obj = build_panel_object(record, region.rect, style=style)
        conversion = prepare_panel_frame_conversion(
            source_layer_id=registry.id,
            source_object=obj,
            record=record,
            rect=region.rect,
            boundaries=refs_by_id[panel_id],
            page_size=page_size,
            max_group_depth=_MAX_GROUP_DEPTH,
            layout_leaf_ids=region.layout_leaf_ids,
        )
        source = layers[index]
        group = conversion.build_detached_group(registry)
        group.name, group.visible = source.name, source.visible
        group.alpha_lock = source.alpha_lock
        content, *frame_parts = group.children
        content.children = [
            _inside_panel(child, content.id, panel_id) for child in source.children[:-1]
        ]
        for part in frame_parts:
            part.image = QImage(placeholder)
        replacements[index] = group
    return [registry, *replacements]
