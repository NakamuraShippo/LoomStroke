"""Prepare a single new layer or duplicate payload before publishing it."""

from __future__ import annotations

import copy
from dataclasses import asdict
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from .deep_color.display import share_shown
from .deep_color.edit_guard import require_editable, require_not_view_only
from .deep_color.page_pixels import DeepColorPagePixels
from .unique_time import unique_time_ns


def prepare_layer(
    canvas: Any, make_layer: Any, name: str, layer_type: str, vector_kind: str
) -> Any:
    require_not_view_only(canvas, "Add Layer")
    if layer_type == "group":
        # A group holds no pixels of its own, in every colour mode.
        return make_layer(
            id=f"group-{len(canvas._layers)}-{unique_time_ns()}",
            name=name,
            layer_type="group",
            image=None,
        )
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
    if kind != "raster":
        require_editable(canvas, f"Add {kind} layer")
    image = None
    if kind != "vector":
        image = QImage(canvas._width, canvas._height, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
    layer = make_layer(
        id=f"layer-{len(canvas._layers)}-{unique_time_ns()}",
        name=name,
        visible=True,
        opacity=1.0,
        image=image,
        layer_type=kind,
        vector_kind=vector_kind if kind == "vector" else "draw",
    )
    if native is not None:
        native.initialize_layer(layer)
    DeepColorPagePixels.initialize_layer(canvas, layer)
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
    deep = getattr(source, "deep_color", None)
    if deep is not None:
        values["deep_color"] = deep.copy()
        if "image" in values:
            share_shown(image, values["image"])
    vectors = getattr(source, "vector_objects", None)
    if vectors:
        values["vector_objects"] = copy.deepcopy(vectors)
    metadata = getattr(source, "metadata", None)
    if isinstance(metadata, dict):
        values["metadata"] = copy.deepcopy(metadata)
    values.update(duplicate_3d_payload(source, canvas))
    return values


def duplicate_children(canvas: Any, source: Any, default_blend_mode: Any) -> list[Any]:
    """Independent copies of a group's children, nested groups included, keeping their names.

    The copies are not attached yet; their `parent_id` is set by whoever adopts them.
    """
    tree = canvas._layer_tree()
    taken = {layer.id for layer in tree.flatten_layers()}

    def copy_children(parent: Any) -> list[Any]:
        children = []
        for child in getattr(parent, "children", None) or ():
            layer = tree._prepare_layer_for_history(child.name, layer_type=child.layer_type)
            for key, value in duplicate_payload(child, default_blend_mode, canvas).items():
                setattr(layer, key, value)
            while layer.id in taken:
                layer.id = f"{layer.id}-{len(taken)}"
            taken.add(layer.id)
            for grandchild in copy_children(child):
                grandchild.parent_id = layer.id
                layer.children.append(grandchild)
            children.append(layer)
        return children

    return copy_children(source)
