"""Context-menu actions linking raster layers to a depth surface for direct painting."""

from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import QMenu

from loomstroke.core.commands_layer_tree import AddLayerCommand
from loomstroke.core.depth_surface import (
    clear_layer_depth_link,
    get_default_depth_source,
    get_layer_depth_link,
    resolve_depth_layer,
    set_default_depth_source,
    set_layer_depth_link,
)
from loomstroke.ui.translations import translated_literal_domain


def _ts(text: str) -> str:
    return translated_literal_domain("BasicSelectionRectTool", text, use_fallback=True)


def _notify(panel: Any, text: str) -> None:
    host = getattr(panel, "_host_api", None)
    ui = getattr(host, "ui", None) if host is not None else None
    show = getattr(ui, "show_notification", None)
    if callable(show):
        show(_ts(text))


def add_depth_surface_actions(panel: Any, menu: QMenu, layer_id: str, layer: Any) -> None:
    """Attach Depth Surface submenu actions for standard RGB raster layers."""
    if layer is None or getattr(layer, "layer_type", "") != "raster":
        return
    if getattr(layer, "native_cmyk", None) is not None:
        return
    host = getattr(panel, "_host_api", None)
    canvas = getattr(host, "canvas", None) if host is not None else None
    if canvas is None:
        return

    submenu = QMenu(_ts("Depth Surface"), menu)
    menu.addMenu(submenu)
    menu._depth_surface_menu = submenu  # type: ignore[attr-defined]

    act_set = submenu.addAction(_ts("Set Depth Source"))
    act_set.triggered.connect(lambda: _set_depth_source(panel, canvas, layer_id))

    act_create = submenu.addAction(_ts("Create Depth Paint Layer"))
    act_create.triggered.connect(lambda: _create_depth_paint_layer(panel, canvas, layer_id, layer))

    linked_id = get_layer_depth_link(canvas, layer_id)
    default_id = get_default_depth_source(canvas)
    can_link = linked_id is not None or (default_id is not None and default_id != layer_id)
    if can_link:
        act_link = submenu.addAction(_ts("Paint on Depth Surface"))
        act_link.setCheckable(True)
        act_link.setChecked(linked_id is not None)
        act_link.triggered.connect(
            lambda checked: _toggle_layer_link(panel, canvas, layer_id, bool(checked))
        )


def _set_depth_source(panel: Any, canvas: Any, layer_id: str) -> None:
    try:
        resolve_depth_layer(canvas, layer_id)
    except ValueError as reason:
        _notify(panel, str(reason))
        return
    set_default_depth_source(canvas, layer_id)
    _notify(panel, "Depth source set to the active layer.")


def _create_depth_paint_layer(
    panel: Any, canvas: Any, depth_layer_id: str, depth_layer: Any
) -> None:
    try:
        resolve_depth_layer(canvas, depth_layer_id)
    except ValueError as reason:
        _notify(panel, str(reason))
        return
    set_default_depth_source(canvas, depth_layer_id)
    base_name = getattr(depth_layer, "name", "") or "Depth"
    new_name = f"{base_name} (Depth Paint)"
    cmd = AddLayerCommand(new_name, layer_type="raster")
    submitted = False
    if hasattr(canvas, "submit"):
        submitted = bool(canvas.submit(cmd))
    if not submitted:
        return
    created_id = getattr(cmd, "_layer_id", None)
    if not created_id:
        active = getattr(canvas, "_get_active_layer", lambda: None)()
        created_id = getattr(active, "id", None)
    if isinstance(created_id, str) and created_id and created_id != depth_layer_id:
        set_layer_depth_link(canvas, created_id, depth_layer_id)
        if hasattr(canvas, "set_active_layer"):
            canvas.set_active_layer(created_id)
        _notify(panel, "Depth paint layer created and linked to the depth source.")
    refresh = getattr(panel, "_refresh", None)
    if callable(refresh):
        refresh()


def _toggle_layer_link(panel: Any, canvas: Any, target_layer_id: str, enabled: bool) -> None:
    if not enabled:
        clear_layer_depth_link(canvas, target_layer_id)
        _notify(panel, "Unlinked layer from the depth surface.")
        return
    source_id = get_default_depth_source(canvas)
    try:
        target = getattr(canvas, "_get_layer_by_id", lambda _id: None)(target_layer_id)
        resolve_depth_layer(canvas, source_id, target=target)
    except ValueError as reason:
        _notify(panel, str(reason))
        return
    assert source_id is not None
    set_layer_depth_link(canvas, target_layer_id, source_id)
    _notify(panel, "Layer linked to the depth surface for painting.")
