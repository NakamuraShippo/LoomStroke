"""Restore committed layers before presenter export readback."""

from dataclasses import replace

from .projection_state import compute_active_flat_idx
from .render_scene import _flatten_layers_with_parents


def _committed_paint_layers(layers, layer):
    """Preserve the document version of the painted layer in the presenter's export inputs."""

    def restore(item):
        if item.id == layer.id:
            return replace(
                item,
                image=layer.image,
                texture_version=layer.texture_version,
                paint_upload=None,
                paint_upload_key=None,
            )
        if item.children:
            return replace(item, children=[restore(child) for child in item.children])
        return item

    return tuple(restore(item) for item in layers)


def viewport_preview_layers(
    canvas, layers, scale, *, paint_enabled, frame_enabled, selection_enabled, held_selection=None
):
    paint = getattr(canvas, "_paint_tool_session", None) if paint_enabled else None
    source = None
    if paint is not None and paint.preview.image is not None:
        source = _committed_paint_layers(layers, paint.layer)
    selection = active_selection_layer_preview(canvas)
    if selection is not None:
        committed = selection.original.apply_to_layers(source if source is not None else layers)
        if paint_enabled or selection_enabled:
            frame = held_selection[0] if held_selection is not None else selection.current
            layers = frame.apply_to_layers(layers, for_display=True)
            source = committed
        else:
            layers = committed
    frame = getattr(canvas, "_panel_frame_render_preview", None) if frame_enabled else None
    if frame is not None:
        if source is None:
            source = layers
        layers = frame.apply_to_layers(layers, scale=scale)
    pose_scene = None
    pose = getattr(canvas, "_cascadeur_pose_preview", None) if frame_enabled else None
    if pose is not None:
        displayed = pose.apply_to_layers(layers)
        if displayed is not layers:
            if source is None:
                source = layers
            layers = displayed
            pose_scene = pose.scene
    return layers, source, pose_scene


def active_selection_layer_preview(canvas):
    preview = getattr(canvas, "_selection_layer_preview", None)
    if preview is not None and preview.current.image is getattr(
        canvas, "_selection_preview_image", None
    ):
        return preview
    return None


def preview_selection_outline(canvas):
    """Outline mapped through a GPU four-corner frame, shown instead of the stored mask."""
    return getattr(active_selection_layer_preview(canvas), "outline", None)


def acknowledge_presented_selection(canvas, scene, presenter, previous_serial):
    """Only a newly submitted, complete projection identifies the visible preview."""
    preview = active_selection_layer_preview(canvas)
    acknowledge = getattr(preview, "mark_presented", None)
    if (
        acknowledge is None
        or presenter.last_warnings
        or previous_serial == getattr(presenter, "_present_serial", None)
        or getattr(getattr(presenter, "_projection_cache", None), "pending", False)
        or getattr(getattr(presenter, "diagnostics", None), "full_frame_fallback_count", 0)
    ):
        return
    frame = preview.current
    if any(
        layer.id == frame.layer_id and layer.selection_preview_image_key == frame.display_key
        for layer in scene.flat_layers
    ):
        acknowledge(frame, canvas._selection_mask, canvas._selection_bounds)


def without_frame_preview(scene):
    if scene.frame_preview_source_layers is None:
        return scene
    layers = scene.frame_preview_source_layers
    flat, parents = _flatten_layers_with_parents(list(layers))
    return replace(
        scene,
        layers=layers,
        flat_layers=tuple(flat),
        parent_ids=tuple(parents),
        active_flat_index=compute_active_flat_idx(flat, scene.active_layer_id),
        frame_preview_source_layers=None,
        cascadeur_pose_preview_scene=None,
    )
