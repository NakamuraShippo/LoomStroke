"""Prepare a single new layer or duplicate payload before publishing it."""

from __future__ import annotations

import copy
import time
from dataclasses import asdict
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage


def prepare_layer(
    canvas: Any, make_layer: Any, name: str, layer_type: str, vector_kind: str
) -> Any:
    kind = layer_type if layer_type in {"raster", "vector", "mask", "3d"} else "raster"
    native = getattr(canvas, "_native_cmyk_service", None)
    if native is None and any(
        getattr(layer, "native_cmyk", None) is not None
        for layer in canvas._layer_tree().flatten_layers()
    ):
        native = canvas.native_cmyk()
    if (
        native is not None
        and native.profile() is not None
        and kind not in ("raster", "mask", "vector")
    ):
        raise ValueError("Native CMYK requires raster layers")
    image = None
    if kind != "vector":
        image = QImage(canvas._width, canvas._height, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
    layer = make_layer(
        id=f"layer-{len(canvas._layers)}-{time.time_ns()}",
        name=name,
        visible=True,
        opacity=1.0,
        image=image,
        layer_type=kind,
        vector_kind=vector_kind if kind == "vector" else "draw",
    )
    if native is not None:
        native.initialize_layer(layer)
    return layer


def duplicate_3d_payload(source: Any, canvas: Any) -> dict[str, Any]:
    """Copy editable 3D data, including a figure pose displayed during live sync."""
    if getattr(source, "layer_type", None) != "3d":
        return {}
    values = {
        "scene_3d": getattr(source, "scene_3d", None),
        "camera_3d": getattr(source, "camera_3d", None),
        "lighting_3d": getattr(source, "lighting_3d", None),
        "display_mode_3d": getattr(source, "display_mode_3d", "solid"),
        "gen_3d": getattr(source, "gen_3d", None),
    }
    preview = getattr(canvas, "_cascadeur_pose_preview", None)
    pose = preview.pose_for(source) if preview is not None else None
    if pose is not None and (projection := preview.projection_for(source)) is not None:
        scene, camera = projection
        camera_payload = asdict(camera)
        camera_payload["target"] = list(camera.target)
        values.update(
            scene_3d=scene,
            camera_3d=camera_payload,
            gen_3d={**(values["gen_3d"] or {}), "drawing_figure": pose.to_dict()},
        )
    return copy.deepcopy(values)


def duplicate_payload(source: Any, default_blend_mode: Any, canvas: Any) -> dict[str, Any]:
    """Preserve the standard duplicate's existing fields; all copies happen first."""
    values = {
        "visible": getattr(source, "visible", True),
        "opacity": float(getattr(source, "opacity", 1.0)),
        "locked": bool(getattr(source, "locked", False)),
        "blend_mode": getattr(source, "blend_mode", default_blend_mode),
        "offset_x": int(getattr(source, "offset_x", 0)),
        "offset_y": int(getattr(source, "offset_y", 0)),
    }
    for name in ("alpha_lock", "clipping", "transform", "mask_enabled", "vector_kind"):
        if hasattr(source, name):
            values[name] = getattr(source, name)
    image = getattr(source, "image", None)
    if image is not None and hasattr(image, "copy"):
        values["image"] = image.copy()
    mask = getattr(source, "layer_mask", None)
    if mask is not None:
        values["layer_mask"] = mask.copy()
    native = getattr(source, "native_cmyk", None)
    if native is not None:
        values["native_cmyk"] = native.copy()
    vectors = getattr(source, "vector_objects", None)
    if vectors:
        values["vector_objects"] = copy.deepcopy(vectors)
    metadata = getattr(source, "metadata", None)
    if isinstance(metadata, dict):
        values["metadata"] = copy.deepcopy(metadata)
    values.update(duplicate_3d_payload(source, canvas))
    return values
