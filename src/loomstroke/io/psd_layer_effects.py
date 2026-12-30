"""Translate supported PSD effect descriptors into editable layer styles."""

from __future__ import annotations

import math
from functools import cache
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from loomstroke.core.appearance import AppearanceRegistry, LayerStyleSpec, LayerStyleStack
from loomstroke.core.appearance.live_styles import (
    PSD_SHADOW_BLUR_PROFILE,
    PSD_STROKE_EDGE_PROFILE,
    is_psd_stroke_underlay,
)
from loomstroke.core.appearance.style_blending import STYLE_BLEND_MODES

from .psd_color import psd_color_to_srgb

if TYPE_CHECKING:
    from PIL import Image

_STYLE_REGISTRY = AppearanceRegistry(include_adjustments=False)
_BAKEABLE_EFFECTS = frozenset({"ColorOverlay", "GradientOverlay", "PatternOverlay", "Stroke"})
_BLEND_ALIASES = {b"blenddivide": "divide", b"blendsubtraction": "subtract"}
_PSD_STYLE_KINDS = {
    "ColorOverlay": "color_overlay",
    "DropShadow": "drop_shadow",
    "InnerShadow": "inner_shadow",
    "Stroke": "stroke",
}


class UsePsdMergedAppearance(ValueError):
    """The stored composite is needed to retain an unsupported visible effect."""


def _number(descriptor: Any, key: bytes) -> float:
    return float(descriptor[key].value)


@cache
def _blend_names() -> dict[bytes, str]:
    from psd_tools.constants import BlendMode  # noqa: PLC0415
    from psd_tools.terminology import Enum  # noqa: PLC0415

    result = dict(_BLEND_ALIASES)
    for mode in STYLE_BLEND_MODES:
        result[mode.replace("_", "").encode("ascii")] = mode
        result[BlendMode[mode.upper()].value.lower()] = mode
        descriptor_code = getattr(Enum, "".join(word.title() for word in mode.split("_")), None)
        if descriptor_code is not None:
            result[descriptor_code.value.lower()] = mode
    return result


def _linear_contour(contour: Any) -> bool:
    if contour is None:
        return True
    return [(_number(point, b"Hrzn"), _number(point, b"Vrtc")) for point in contour[b"Crv "]] == [
        (0.0, 0.0),
        (255.0, 255.0),
    ]


def _pixel_offset(value: float) -> float:
    # Photoshop rounds half-pixel offsets away from zero. The trigonometry
    # can produce 1.4999999999999993 for an exact 1.5 px displacement.
    return math.copysign(math.floor(round(abs(value), 10) + 0.5), value)


def _shadow_parameters(effect: Any, scale: float) -> dict[str, Any] | None:
    if (
        scale != 100
        or not effect.size.is_integer()
        or effect.choke != 0
        or effect.noise != 0
        or effect.anti_aliased
        or (
            effect.name == "DropShadow"
            and b"layerConceals" in effect.descriptor
            and not effect.layer_knocks_out
        )
        or not _linear_contour(effect.contour)
    ):
        return None
    angle = math.radians(effect.angle)
    distance = effect.distance
    if not (math.isfinite(distance) and math.isfinite(angle) and distance >= 0):
        return None
    return {
        "offset_x": _pixel_offset(-distance * math.cos(angle)),
        "offset_y": _pixel_offset(distance * math.sin(angle)),
        "blur": effect.size,
    }


def _stroke_parameters(effect: Any, scale: float) -> dict[str, Any] | None:
    if (
        scale != 100
        or effect.position != b"OutF"
        or effect.fill_type != b"SClr"
        or effect.overprint
        or not effect.size.is_integer()
    ):
        return None
    return {"size": effect.size}


def _style(effect: Any, index: int, *, stack: Any, layer: Any) -> LayerStyleSpec | None:
    kind = _PSD_STYLE_KINDS.get(effect.name)
    if kind is None:
        return None
    color = effect.color
    if color is None or color.classID != b"RGBC":
        return None
    if kind == "color_overlay":
        params = {}
    elif layer.opacity != 255 or (kind in {"inner_shadow", "stroke"} and layer.is_group()):
        params = None
    elif kind == "stroke":
        params = _stroke_parameters(effect, stack.scale)
    else:
        params = _shadow_parameters(effect, stack.scale)
    if params is None:
        return None
    blend_mode = _blend_names().get(effect.blend_mode.lower())
    channels = [_number(color, key) for key in (b"Rd  ", b"Grn ", b"Bl  ")]
    if blend_mode is None or not all(0 <= channel <= 255 for channel in channels):
        return None
    red, green, blue = (round(channel) for channel in channels)
    rgb = psd_color_to_srgb(layer, (red, green, blue))
    params.update(color=[*rgb, 255], opacity=effect.opacity / 100)
    clean, issues = _STYLE_REGISTRY.validate("style", kind, params)
    if issues:
        return None
    if kind in {"drop_shadow", "inner_shadow"}:
        clean["blur_profile"] = PSD_SHADOW_BLUR_PROFILE
    elif kind == "stroke":
        clean["stroke_profile"] = PSD_STROKE_EDGE_PROFILE
    return LayerStyleSpec(
        f"psd-{kind}-{index}",
        kind,
        clean,
        enabled=bool(stack.enabled and effect.enabled),
        blend_mode=blend_mode,
    )


def _layer_supports_live_styles(layer: Any, rgb8: bool) -> bool:
    from psd_tools.constants import Tag  # noqa: PLC0415

    tags = layer.tagged_blocks
    return (
        rgb8
        and layer.blend_mode.name == "NORMAL"
        and layer.fill_opacity == 255
        and not (layer.has_mask() or layer.has_vector_mask() or layer.clipping)
        and not bool(tags.get_data(Tag.KNOCKOUT_SETTING, 0))
        and Tag.CHANNEL_BLENDING_RESTRICTIONS_SETTING not in tags
        and _has_default_blending_ranges(layer)
    )


def _has_default_blending_ranges(layer: Any) -> bool:
    ranges = layer._record.blending_ranges  # psd-tools has no layer-level accessor.
    return all(
        pair == (0, 65535)
        for group in ((ranges.composite_ranges or ()), *(ranges.channel_ranges or ()))
        for pair in group
    )


def _legacy_effects_enabled(layer: Any) -> bool:
    from psd_tools.constants import EffectOSType, Tag  # noqa: PLC0415

    get_data = getattr(layer.tagged_blocks, "get_data", None)
    legacy = get_data(Tag.EFFECTS_LAYER) if get_data is not None else None
    return (
        legacy is not None
        and bool(getattr(legacy.get(EffectOSType.COMMON_STATE), "visible", True))
        and any(getattr(item, "enabled", False) for item in legacy.values())
    )


def _with_present_flag(item: Any) -> Any:
    from psd_tools.psd.descriptor import Bool, Descriptor  # noqa: PLC0415

    if isinstance(item, Descriptor) and b"enab" in item and b"present" not in item:
        fields = dict(item.items())
        fields[b"present"] = Bool(True)
        return Descriptor(fields, name=item.name, classID=item.classID)
    return item


def _effects_with_presence(layer: Any) -> tuple[Any, bool]:
    from psd_tools.api.effects import Effects  # noqa: PLC0415
    from psd_tools.constants import Tag  # noqa: PLC0415
    from psd_tools.psd.descriptor import Descriptor, List  # noqa: PLC0415
    from psd_tools.psd.tagged_blocks import TaggedBlock, TaggedBlocks  # noqa: PLC0415

    tags = layer.tagged_blocks
    tag = next(
        candidate
        for candidate in (
            Tag.OBJECT_BASED_EFFECTS_LAYER_INFO,
            Tag.OBJECT_BASED_EFFECTS_LAYER_INFO_V0,
            Tag.OBJECT_BASED_EFFECTS_LAYER_INFO_V1,
        )
        if candidate in tags
    )
    block = tags.get_data(tag)
    if not isinstance(block, Descriptor):
        return layer.effects, False

    # Krita writes the enabled state but omits presence. psd-tools ignores
    # such effects. Normalize only the descriptors we hand to the parser.
    updated = {}
    for key, value in block.items():
        if isinstance(value, List):
            items = [_with_present_flag(item) for item in value]
            if any(item is not original for item, original in zip(items, value, strict=True)):
                updated[key] = List(items)
        else:
            item = _with_present_flag(value)
            if item is not value:
                updated[key] = item
    if not updated:
        return layer.effects, False
    payload = Descriptor({**dict(block.items()), **updated}, name=block.name, classID=block.classID)
    normalized = TaggedBlocks({tag: TaggedBlock(key=tag, data=payload)})
    return Effects(SimpleNamespace(tagged_blocks=normalized, _psd=layer._psd)), True


def read_psd_layer_styles(layer: Any, *, rgb8: bool) -> tuple[LayerStyleSpec, ...] | None:
    """Read a complete live stack, or use an existing raster appearance path."""
    fallback = UsePsdMergedAppearance("The PSD has layer effects that need the stored composite")
    if not layer.has_effects(enabled=False):
        if _legacy_effects_enabled(layer):
            raise fallback
        return ()
    try:
        stack, restored_presence = _effects_with_presence(layer)
    except ValueError as exc:
        raise fallback from exc
    styles = []
    active = [effect for effect in stack if stack.enabled and effect.enabled]
    layer_supported = _layer_supports_live_styles(layer, rgb8)
    for index, effect in enumerate(stack):
        try:
            style = _style(effect, index, stack=stack, layer=layer) if layer_supported else None
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            style = None
        if style is not None and len(styles) < LayerStyleStack.MAX_STYLES:
            styles.append(style)
        elif stack.enabled and effect.enabled:
            if (
                restored_presence
                or layer.is_group()
                or any(e.name not in _BAKEABLE_EFFECTS for e in active)
            ):
                raise fallback
            return None
    return tuple(styles)


def _requires_binary_alpha(styles: tuple[LayerStyleSpec, ...]) -> bool:
    enabled = [style for style in styles if style.enabled]
    if any(style.kind == "stroke" and not is_psd_stroke_underlay(style) for style in enabled):
        return True
    kinds = {style.kind for style in enabled}
    # The Photoshop stroke shape knocks out the drop shadow independently of
    # the stroke's opacity. The live stack cannot reproduce that overlap yet.
    return "inner_shadow" in kinds or {"stroke", "drop_shadow"} <= kinds


def validate_psd_style_pixels(
    styles: tuple[LayerStyleSpec, ...] | None, image: Image.Image | None
) -> None:
    """Keep Photoshop's composite when a live style assumes binary alpha."""
    if (
        styles
        and _requires_binary_alpha(styles)
        and image is not None
        and "A" in image.getbands()
        and any(image.getchannel("A").histogram()[1:255])
    ):
        raise UsePsdMergedAppearance(
            "The PSD has layer effects on partially transparent pixels "
            "that need the stored composite"
        )
