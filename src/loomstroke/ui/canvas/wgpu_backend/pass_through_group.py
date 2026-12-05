"""Prepare the initial pixels of an RGB offscreen group."""

from collections.abc import Callable
from typing import Any

from loomstroke.core.appearance.live_styles import style_signature


def uses_parent_backdrop(
    layer: Any, blend_name: Callable[[Any], str], *, remaining_depth: int
) -> bool:
    if (
        remaining_depth <= 0
        or blend_name(getattr(layer, "blend_mode", "normal")) != "pass_through"
        or getattr(layer, "wgpu_atop_composite", False)
        or style_signature(layer)
    ):
        return False
    children = tuple(
        child
        for child in (getattr(layer, "children", ()) or ())
        if getattr(child, "visible", True) and float(getattr(child, "opacity", 1.0)) > 0.0
    )
    # Sibling filters retain their existing group-local inputs.
    if any(getattr(child, "layer_type", "") == "effect" for child in children):
        return False
    # Normal source-over gives the same result over a transparent intermediate.
    return any(
        blend_name(getattr(child, "blend_mode", "normal")) not in ("normal", "pass_through")
        or (
            getattr(child, "layer_type", "") == "group"
            and uses_parent_backdrop(child, blend_name, remaining_depth=remaining_depth - 1)
        )
        for child in children
    )


def initialize_group_target(
    compositor: Any,
    encoder: Any,
    parent_target: Any,
    region: tuple[int, int, int, int],
    *,
    use_backdrop: bool,
) -> Any:
    x, y, width, height = region
    target = compositor.create_target(width, height)
    try:
        if use_backdrop:
            encoder.copy_texture_to_texture(
                {"texture": parent_target.texture, "origin": (x, y, 0)},
                {"texture": target.texture},
                (width, height, 1),
            )
        else:
            compositor._clear_target(encoder, target, (0, 0, 0, 0))
    except Exception:
        compositor._destroy_target(target)
        raise
    return target
