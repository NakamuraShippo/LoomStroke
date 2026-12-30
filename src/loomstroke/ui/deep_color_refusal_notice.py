"""Say that an operation is not available in a 16-bit or 32-bit document."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from loomstroke.core.deep_color.edit_guard import is_view_only_document
from loomstroke.ui.translations import translate_with_fallback

MESSAGE = "This operation is not available in 16-bit documents yet."
VIEW_ONLY_MESSAGE = "A 32-bit image can only be viewed and exported. It cannot be edited."
SAVE_MESSAGE = "A 32-bit image cannot be saved as a LoomStroke project. Export it instead."


def install_deep_color_refusal_notice(window: Any) -> None:
    canvas = getattr(getattr(window, "host", None), "canvas", None)
    if canvas is None:
        return

    def show(_operation: str) -> None:
        bar = window.statusBar() if callable(getattr(window, "statusBar", None)) else None
        if bar is not None:
            message = VIEW_ONLY_MESSAGE if is_view_only_document(canvas) else MESSAGE
            bar.showMessage(translate_with_fallback("NewDocumentColor", message), 5000)

    canvas.deep_color_refusal_listener = show


def refuse_view_only_save(window: Any, inform: Callable[[str], object]) -> bool:
    """True, after saying so, when the open document cannot be saved as a project."""
    canvas = getattr(getattr(window, "host", None), "canvas", None)
    if not is_view_only_document(canvas):
        return False
    inform(translate_with_fallback("NewDocumentColor", SAVE_MESSAGE))
    return True
