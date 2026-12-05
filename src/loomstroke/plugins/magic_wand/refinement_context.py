"""Freshness of a wand selection or a pending assisted click."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from PySide6.QtGui import QImage

from ..common.page_context import page_context

if TYPE_CHECKING:
    from ...host_api import HostAPI


def selection_key(canvas: Any) -> int | None:
    getter = getattr(canvas, "get_selection_mask", None)
    mask = getter() if callable(getter) else None
    return mask.cacheKey() if isinstance(mask, QImage) and not mask.isNull() else None


@dataclass(frozen=True, slots=True)
class WandRefinementContext:
    canvas_id: int
    document_id: str
    page: tuple[int, str] | None
    layer_id: str
    undo_count: int
    redo_count: int
    selection_key: int | None

    @classmethod
    def capture(cls, host: HostAPI) -> WandRefinementContext:
        canvas = host.canvas
        return cls(
            id(canvas),
            canvas.current_document().id,
            page_context(host),
            canvas.current_layer().id,
            host.history.get_undo_stack_size(),
            host.history.get_redo_stack_size(),
            selection_key(canvas),
        )
