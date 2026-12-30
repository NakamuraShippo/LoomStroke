"""Which layers keep an 8-bit document from becoming 16-bit (Rust engine Step 5-7a).

Every layer of every page is looked at, hidden ones, those inside groups and switched-off
masks included: a 16-bit document cannot hold them yet, and showing one later would show
pixels the conversion did not convert.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from loomstroke.core.command_types import LayerTransform
from loomstroke.core.layer_transform_metadata import read_layer_transform

# Reason codes, each with the English source text the dialog translates.
REASONS = {
    "cmyk": "It is a CMYK layer.",
    "layer_mask": "It has a layer mask.",
    "filter": "It has a filter or an effect.",
    "layer_type": "Only raster layers and groups can be 16-bit.",
    "moved": "It is moved or transformed.",
    "size": "It is not the size of the page.",
}


@dataclass(frozen=True, slots=True)
class ConversionIssue:
    layer_name: str
    reason: str  # A key of REASONS.


class DeepColorConversionRefused(ValueError):
    """The document cannot be converted; `issues` names the layers that keep it from it."""

    def __init__(self, message: str, issues: Iterable[ConversionIssue] = ()) -> None:
        super().__init__(message)
        self.issues = tuple(issues)


def _reason(snapshot: Any, size: tuple[int, int]) -> str | None:
    """The first reason, in the order of REASONS, that keeps `snapshot` from 16 bits."""
    layer_type = getattr(snapshot, "layer_type", "raster")
    x, y = (int(value) for value in getattr(snapshot, "position", (0, 0)))
    transform = read_layer_transform(getattr(snapshot, "metadata", None), (x, y))
    found = {
        "cmyk": getattr(snapshot, "native_cmyk", None) is not None,
        "layer_mask": getattr(snapshot, "layer_mask_image", None) is not None,
        "filter": bool(getattr(snapshot, "effect_type", None))
        or getattr(snapshot, "effect_mask_image", None) is not None,
        "layer_type": layer_type not in ("raster", "group")
        or any(
            getattr(snapshot, name, None) for name in ("vector_objects", "ai_effect", "scene_3d")
        ),
        "moved": (x, y) != (0, 0) or transform != LayerTransform.identity(),
        "size": layer_type == "raster" and tuple(snapshot.image.shape[:2]) != (size[1], size[0]),
    }
    return next((reason for reason in REASONS if found[reason]), None)


def unconvertible_layers(
    pages: Iterable[Iterable[Any]], size: tuple[int, int]
) -> list[ConversionIssue]:
    """The layers, as `LayerSnapshot`s of each page, that 16 bits cannot hold yet."""
    issues = []
    stack = [layer for layers in pages for layer in reversed(list(layers))]
    while stack:
        snapshot = stack.pop()
        reason = _reason(snapshot, size)
        if reason is not None:
            issues.append(ConversionIssue(str(snapshot.name), reason))
        stack.extend(reversed(list(getattr(snapshot, "children", None) or ())))
    return issues
