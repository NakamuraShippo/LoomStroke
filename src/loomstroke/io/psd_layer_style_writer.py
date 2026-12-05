"""Encode editable Photoshop object-based layer styles."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from loomstroke.core.appearance import AppearanceRegistry
from loomstroke.core.appearance.live_styles import PSD_SHADOW_BLUR_PROFILE, has_psd_stroke_edges
from loomstroke.core.appearance.style_blending import STYLE_BLEND_MODES

if TYPE_CHECKING:
    from loomstroke.core.appearance import LayerStyleSpec

STYLE_EXPORT_ERROR = (
    "PSD export cannot preserve layer styles. " "Save as LoomStroke or export a flattened image."
)
STYLE_KEYS = {
    "drop_shadow": b"DrSh",
    "inner_shadow": b"IrSh",
    "color_overlay": b"SoFi",
    "stroke": b"FrFX",
}
SHADOW_KINDS = frozenset({"drop_shadow", "inner_shadow"})
_STYLE_REGISTRY = AppearanceRegistry(include_adjustments=False)
_BLEND_OVERRIDES = {"subtract": b"blendSubtraction", "divide": b"blendDivide"}


def attach_layer_styles(layer: Any, styles: tuple[LayerStyleSpec, ...]) -> None:
    """Write an lfx2 stack with one descriptor per supported effect."""
    from psd_tools.constants import Tag  # noqa: PLC0415
    from psd_tools.psd import descriptor  # noqa: PLC0415
    from psd_tools.terminology import Unit  # noqa: PLC0415

    values: dict[bytes, Any] = {
        b"Scl ": descriptor.UnitFloat(100.0, Unit.Percent),
        b"masterFXSwitch": descriptor.Bool(True),
    }
    for style in styles:
        if style.kind not in STYLE_KEYS or STYLE_KEYS[style.kind] in values:
            raise ValueError(STYLE_EXPORT_ERROR)
        supplied = dict(style.params)
        if style.kind in SHADOW_KINDS and supplied.get("blur_profile") == PSD_SHADOW_BLUR_PROFILE:
            del supplied["blur_profile"]
        if style.kind == "stroke" and has_psd_stroke_edges(supplied):
            del supplied["stroke_profile"]
        params, issues = _STYLE_REGISTRY.validate("style", style.kind, supplied)
        if issues or style.blend_mode not in STYLE_BLEND_MODES or not 0 <= style.opacity <= 1:
            raise ValueError(STYLE_EXPORT_ERROR)
        key = STYLE_KEYS[style.kind]
        values[key] = _style_descriptor(key, style, params, descriptor, Unit)
    layer.tagged_blocks.set_data(Tag.OBJECT_BASED_EFFECTS_LAYER_INFO, values, name="\0", version=0)


def _style_descriptor(key, style, params, descriptor, unit):
    color = params["color"]
    opacity = style.opacity * params["opacity"] * color[3] / 255
    first, *rest = style.blend_mode.split("_")
    blend_mode = _BLEND_OVERRIDES.get(
        style.blend_mode, (first + "".join(word.title() for word in rest)).encode("ascii")
    )
    values = {
        b"enab": descriptor.Bool(style.enabled),
        b"present": descriptor.Bool(True),
        b"showInDialog": descriptor.Bool(True),
        b"Md  ": descriptor.Enumerated(b"BlnM", blend_mode),
        b"Clr ": descriptor.Descriptor(
            {
                channel: descriptor.Double(float(value))
                for channel, value in zip((b"Rd  ", b"Grn ", b"Bl  "), color[:3], strict=True)
            },
            name="\0",
            classID=b"RGBC",
        ),
        b"Opct": descriptor.UnitFloat(100 * opacity, unit.Percent),
    }
    if style.kind in SHADOW_KINDS:
        values.update(_shadow_values(params, descriptor, unit))
        if style.kind == "drop_shadow":
            values[b"layerConceals"] = descriptor.Bool(True)
    if style.kind == "stroke":
        values.update(
            {
                b"Styl": descriptor.Enumerated(b"FStl", b"OutF"),
                b"PntT": descriptor.Enumerated(b"FrFl", b"SClr"),
                b"Sz  ": descriptor.UnitFloat(float(params["size"]), unit.Pixels),
                b"overprint": descriptor.Bool(False),
            }
        )
    return descriptor.Descriptor(values, name="\0", classID=key)


def _shadow_values(params, descriptor, unit):
    x, y = round(params["offset_x"]), round(params["offset_y"])
    angle = math.degrees(math.atan2(y, -x)) if x or y else 0.0
    return {
        b"uglg": descriptor.Bool(False),
        b"lagl": descriptor.UnitFloat(angle, unit.Angle),
        b"Dstn": descriptor.UnitFloat(math.hypot(x, y), unit.Pixels),
        b"Ckmt": descriptor.UnitFloat(0.0, unit.Pixels),
        b"blur": descriptor.UnitFloat(float(params["blur"]), unit.Pixels),
        b"Nose": descriptor.UnitFloat(0.0, unit.Percent),
        b"AntA": descriptor.Bool(False),
        b"TrnS": descriptor.Descriptor(
            {
                b"Nm  ": descriptor.String("Linear\0"),
                b"Crv ": descriptor.List(
                    [
                        descriptor.Descriptor(
                            {key: descriptor.Double(point) for key in (b"Hrzn", b"Vrtc")},
                            name="\0",
                            classID=b"CrPt",
                        )
                        for point in (0.0, 255.0)
                    ]
                ),
            },
            name="\0",
            classID=b"ShpC",
        ),
    }
