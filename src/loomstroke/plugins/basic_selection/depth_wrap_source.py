"""Capture the depth surface layer for a Depth Wrap selection session."""

from __future__ import annotations

from typing import Any

from loomstroke.core.commands import UpdateSelectionMaskCommand
from loomstroke.core.depth_surface import (
    DepthSurfaceField,
    capture_depth_surface_field,
    get_default_depth_source,
    get_layer_depth_link,
    resolve_depth_layer,
)


def resolve_depth_wrap_field(
    canvas: Any,
    explicit_source_id: str | None,
    target: Any,
) -> DepthSurfaceField:
    """Resolve the depth layer (explicit, layer-linked, or canvas default) and capture its field."""
    target_id = getattr(target, "id", None)
    source_id = (
        get_layer_depth_link(canvas, target_id)
        or explicit_source_id
        or get_default_depth_source(canvas)
    )
    layer, offset = resolve_depth_layer(canvas, source_id, target=target)
    width, height = UpdateSelectionMaskCommand._canvas_size(canvas)
    if width <= 0 or height <= 0:
        raise ValueError("Unable to apply selection.")
    return capture_depth_surface_field(layer, offset, (0, 0, width, height))
