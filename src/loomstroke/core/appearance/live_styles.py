"""Normalized live layer styles shared by snapshots and GPU cache keys."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from .appearance_codec import AppearanceLayerMetadataCodec
from .appearance_registry import AppearanceRegistry
from .layer_style_spec import LayerStyleSpec
from .layer_style_stack import LayerStyleStack
from .psd_stroke_coverage import PSD_STROKE_MAX_RADIUS, psd_stroke_rows

PSD_SHADOW_BLUR_PROFILE = "psd"
PSD_STROKE_EDGE_PROFILE = "psd"


def shadow_blur_sigma_factor(params: Mapping[str, Any]) -> float:
    """Return the measured PSD Gaussian factor, or zero for the native box blur."""
    return 0.45 if params.get("blur_profile") == PSD_SHADOW_BLUR_PROFILE else 0.0


def has_psd_stroke_edges(params: Mapping[str, Any]) -> bool:
    return params.get("stroke_profile") == PSD_STROKE_EDGE_PROFILE


def is_psd_stroke_underlay(style: LayerStyleSpec) -> bool:
    return (
        style.kind == "stroke"
        and style.blend_mode == "normal"
        and has_psd_stroke_edges(style.params)
    )


def style_render_order(stack: LayerStyleStack) -> tuple[LayerStyleSpec, ...]:
    """Apply PSD stroke underlays before any strokes drawn over the content."""
    ordered = stack.render_order()
    strokes = iter(
        sorted(
            (style for style in ordered if style.kind == "stroke"),
            key=lambda style: not is_psd_stroke_underlay(style),
        )
    )
    return tuple(next(strokes) if style.kind == "stroke" else style for style in ordered)


def layer_styles(layer: Any) -> LayerStyleStack:
    stack = getattr(layer, "style_stack", None)
    if isinstance(stack, LayerStyleStack):
        return stack
    return AppearanceLayerMetadataCodec().read_styles(getattr(layer, "metadata", None))


def style_signature(layer: Any) -> str:
    stack = layer_styles(layer)
    return repr(stack.to_dict()) if stack.enabled() else ""


def style_padding(stack: LayerStyleStack, *, stroke_scale: int = 1) -> int:
    registry = AppearanceRegistry(include_adjustments=False)
    padding = 0
    blur_padding = 0
    for style in stack.enabled():
        params, _ = registry.validate("style", style.kind, style.params)
        if style.kind in {"drop_shadow", "inner_shadow"}:
            padding = max(
                padding,
                math.ceil(max(abs(params["offset_x"]), abs(params["offset_y"]))) + params["blur"],
            )
        elif style.kind == "outer_glow":
            padding = max(padding, params["size"] + max(1, params["size"] // 2))
        elif style.kind == "stroke":
            size = params["size"]
            radius = size * stroke_scale
            extends = (
                has_psd_stroke_edges(params)
                and 1 <= radius <= PSD_STROKE_MAX_RADIUS
                and bool(psd_stroke_rows(radius)[-1][1])
            )
            padding = max(padding, size + int(extends))
        elif style.kind == "inner_glow":
            padding = max(padding, params["size"] + max(1, params["size"] // 2))
        elif style.kind in {"bevel_emboss", "three_d"}:
            padding = max(padding, params["size"] + params["soften"] + 1)
        elif style.kind == "gaussian_blur" and style.opacity * params["opacity"] > 0:
            blur_padding += params["radius"]
    return padding + blur_padding


def style_halos(layers: Any) -> dict[str, int]:
    result: dict[str, int] = {}
    for layer in layers:
        parent = getattr(layer, "parent_id", None)
        inherited = result.get(parent, 0) if isinstance(parent, str) else 0
        result[layer.id] = inherited + document_style_padding(layer)
    return result


def document_style_padding(layer: Any) -> int:
    stack = layer_styles(layer)
    if not stack.enabled():
        return 0
    padding = style_padding(stack) + 2
    transform = getattr(layer, "_preview_transform", None) or getattr(layer, "transform", None)
    to_affine = getattr(transform, "to_affine", None)
    if padding and callable(to_affine):
        affine = to_affine()
        scale = max(abs(affine.a) + abs(affine.b), abs(affine.c) + abs(affine.d))
        if math.isfinite(scale):
            padding = math.ceil(padding * scale) + 2
    return padding
