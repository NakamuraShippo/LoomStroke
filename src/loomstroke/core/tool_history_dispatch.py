"""Internal routing for tools that temporarily own Undo and Redo."""

from __future__ import annotations

import logging
from inspect import getattr_static
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from loomstroke.plugins.sdk.tool import ToolPlugin

logger = logging.getLogger("loomstroke.core.tool_manager")

HistoryDirection = Literal["undo", "redo"]
ToolHistoryState = tuple[bool, bool, bool]


def _history_flag(tool: ToolPlugin | None, method: str) -> bool:
    try:
        checker = getattr(tool, method, None)
        return callable(checker) and bool(checker())
    except Exception:
        logger.debug("Tool %s failed", method, exc_info=True)
        return False


def _owns_history(tool: ToolPlugin | None) -> bool:
    # An optional capability is explicit; dynamically fabricated methods should
    # not take control of the document's history.
    return getattr_static(tool, "owns_history", None) is not None and _history_flag(
        tool, "owns_history"
    )


def tool_history_state(tool: ToolPlugin | None) -> ToolHistoryState:
    owns = _owns_history(tool)
    return owns, _history_flag(tool, "can_undo"), owns and _history_flag(tool, "can_redo")


def dispatch_tool_history(tool: ToolPlugin | None, direction: HistoryDirection) -> bool:
    """Return whether the request was consumed, including the end of local history."""
    owns = _owns_history(tool)
    if direction == "redo" and not owns:
        return False
    handler = getattr(tool, f"on_{direction}", None)
    if callable(handler) and _history_flag(tool, f"can_{direction}"):
        try:
            handled = bool(handler())
        except Exception:
            logger.debug("Tool %s failed", direction, exc_info=True)
        else:
            return owns or handled
    return owns
