"""Persisted page-local references from raster guides to drawing figures."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

GuideKind = Literal["openpose", "depth"]
GUIDE_LINK_KEY = "loomstroke:drawing_figure_guide"


def guide_metadata(source_id: str, kind: GuideKind) -> dict[str, Any]:
    return {
        GUIDE_LINK_KEY: {"source_layer_id": source_id, "kind": kind},
        "source": f"drawing_figure_{kind}",
        "source_layer_id": source_id,
        "guide_kind": kind,
    }


def guide_link(layer: Any) -> tuple[str, GuideKind] | None:
    if getattr(layer, "layer_type", None) != "raster":
        return None
    metadata = getattr(layer, "metadata", None)
    payload = metadata.get(GUIDE_LINK_KEY) if isinstance(metadata, dict) else None
    if not isinstance(payload, dict):
        return None
    source_id, kind = payload.get("source_layer_id"), payload.get("kind")
    if not isinstance(source_id, str) or not source_id:
        return None
    if kind in ("openpose", "depth"):
        return source_id, kind
    return None


def remap_guide_source(layer: Any, layer_ids: Mapping[str, str]) -> None:
    """Keep a guide with its cloned figure when both layers are copied."""
    link = guide_link(layer)
    source_id = layer_ids.get(link[0]) if link is not None else None
    if source_id is not None:
        metadata = layer.metadata
        layer.metadata = {
            **metadata,
            GUIDE_LINK_KEY: {**metadata[GUIDE_LINK_KEY], "source_layer_id": source_id},
            "source_layer_id": source_id,
        }
