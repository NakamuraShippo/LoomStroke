"""Keep provisional selection work on the history state where it started."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from loomstroke.core.selection_edit_boundary import bind_selection_edit

if TYPE_CHECKING:
    from .rect_tool import BasicSelectionRectTool


class RectEditLifecycle:
    def __init__(self, tool: BasicSelectionRectTool) -> None:
        self._tool = tool
        self._unbind: Callable[[], None] | None = None

    def bind(self, canvas: Any) -> None:
        self.unbind()
        self._unbind = bind_selection_edit(canvas, self.interrupt)

    def unbind(self) -> None:
        if self._unbind is not None:
            self._unbind()
            self._unbind = None

    def interrupt(self) -> bool:
        tool = self._tool
        layer_work = tool._layer_transform.cancel_pending()
        raster = tool._raster_controller
        state = raster.state
        vector_transform = tool._vector_drag_mode in {"move", "scale", "rotate"}
        if not (
            layer_work
            or tool._transform_active
            or state.base_captured
            or raster.assist.preparation.busy
            or tool._free_selection_controller.has_pending_edit
            or tool._vector_drag_mode != "none"
            or tool._pending_commands
        ):
            return True

        tool._cancel_transform_session()
        if tool._transform_active:
            return False
        if vector_transform:
            tool._cancel_vector_transform()
            if tool._vector_drag_mode in {"move", "scale", "rotate"}:
                return False
        if state.preview_queued:
            tool._restore_base_selection(recompose=True)
        tool._pending_commands.clear()
        tool._finish_pointer()
        return True
