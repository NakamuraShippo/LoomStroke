"""Composite a 16-bit document's display through ``rgba16float`` targets (Step 5-8a).

An ``rgba8unorm`` target rounds every intermediate result to 1/255: each semi-transparent
layer, group and clipping run of the display composite. For a 16-bit document the display
composite keeps those results in ``rgba16float`` instead. The layer textures are still the
8-bit display copies (5-8b sends the 16-bit pixels); the screen is still 8-bit.

Only the display asks for this (``WgpuCompositor.render(float_intermediates=True)``); export,
the eyedropper, the navigator and every 8-bit document keep ``rgba8unorm`` and the unchanged
blend shader. Scenes holding a layer whose own renderer writes ``rgba8unorm`` targets (vector,
3D, filters, layer styles, AI effects) stay on ``rgba8unorm``: a 16-bit document refuses
those layers, so they reach here only through a stand-in.
"""

from __future__ import annotations

from typing import Any

BYTE_TARGET_FORMAT = "rgba8unorm"
FLOAT_TARGET_FORMAT = "rgba16float"

_PLAIN_LAYER_TYPES = frozenset({"raster", "group"})

_FRAGMENT = "@fragment\nfn fs_main(in: VertexOut) -> @location(0) vec4<f32> {"
_BLEND_FRAGMENT = "fn blend_fragment(in: VertexOut) -> vec4<f32> {"
_SRC_UNPREMULTIPLY = (
    "    if (params.src_premultiplied > 0.5 && src.a > 0.001) {\n"
    "        src_rgb = src.rgb / src.a;\n"
    "    }"
)
_DST_UNPREMULTIPLY = "    if (dst.a > 0.001) {\n        dst_rgb = dst.rgb / dst.a;\n    }"
_SAMPLED = "    var alpha_factor = params.opacity;"
# A 32-bit layer's texels are linear light (``linear_light``). They become display colour
# here, after the mips and the filtering, which so average light; the cut at 1.0 is last.
_LINEAR_TO_DISPLAY = """    if (params.linear_scale > 0.0) {
        let light = clamp(src.rgb * params.linear_scale, vec3<f32>(0.0), vec3<f32>(1.0));
        src = vec4<f32>(select(
            1.055 * pow(light, vec3<f32>(1.0 / 2.4)) - 0.055,
            light * 12.92,
            light <= vec3<f32>(0.0031308),
        ), src.a);
    }
"""
# Written to a float target, a result is not cut to 0..1 and its colour may pass its alpha
# by a rounding step; the next pass would carry that on. The wrapper keeps each result what
# an ``rgba8unorm`` write keeps it (premultiplied, colour within alpha), without the rounding.
_CLAMPED_FRAGMENT = """
@fragment
fn fs_main(in: VertexOut) -> @location(0) vec4<f32> {
    let blended = blend_fragment(in);
    let alpha = clamp(blended.a, 0.0, 1.0);
    return vec4<f32>(clamp(blended.rgb, vec3<f32>(0.0), vec3<f32>(alpha)), alpha);
}
"""


def float_composite_supported(scene: Any) -> bool:
    """Every layer is drawn by the blend shader alone, so every target can be float."""
    return all(_plain(layer) for layer in scene.flat_layers)


def _plain(layer: Any) -> bool:
    styles = getattr(layer, "style_stack", None)
    enabled = getattr(styles, "enabled", None)
    return (
        str(getattr(layer, "layer_type", "raster")) in _PLAIN_LAYER_TYPES
        and not getattr(layer, "effect_type", None)
        and getattr(layer, "ai_effect", None) is None
        and getattr(layer, "native_cmyk", None) is None
        and getattr(layer, "projective_preview", None) is None
        and not (callable(enabled) and enabled())
    )


def float_target_wgsl(source: str) -> str:
    """The layer blend shader for a float target.

    The 8-bit shader treats an alpha below 0.001 as transparent; 1/255 is the smallest
    alpha it ever reads, so the threshold never applies there. A float target holds smaller
    alphas, whose colour this shader keeps. Unpremultiplied colours are cut to 0..1, as
    they are by construction in ``rgba8unorm``.
    """
    for old, new in (
        (
            _SRC_UNPREMULTIPLY,
            "    if (params.src_premultiplied > 0.5 && src.a > 0.0) {\n"
            "        src_rgb = clamp(src.rgb / src.a, vec3<f32>(0.0), vec3<f32>(1.0));\n"
            "    }",
        ),
        (
            _DST_UNPREMULTIPLY,
            "    if (dst.a > 0.0) {\n"
            "        dst_rgb = clamp(dst.rgb / dst.a, vec3<f32>(0.0), vec3<f32>(1.0));\n"
            "    }",
        ),
        (_SAMPLED, _LINEAR_TO_DISPLAY + _SAMPLED),
        (_FRAGMENT, _BLEND_FRAGMENT),
    ):
        if source.count(old) != 1:
            raise ValueError(f"blend shader changed; float variant cannot find {old!r}")
        source = source.replace(old, new)
    return source + _CLAMPED_FRAGMENT
