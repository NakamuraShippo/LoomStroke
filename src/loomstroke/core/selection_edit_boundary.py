"""Interrupt transient selection work before a new history or document owner."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from weakref import WeakMethod

from .canvas_history_clear_continuation import _HistoryClearContinuation, _stored_state

logger = logging.getLogger(__name__)


def bind_selection_edit(canvas: Any, interrupt: Callable[[], bool]) -> Callable[[], None] | None:
    if not hasattr(canvas, "__dict__"):
        return None
    state = _stored_state(canvas)
    callbacks = state.setdefault("_selection_edit_interrupters", {})
    key = object()
    callbacks[key] = WeakMethod(interrupt)

    def unbind() -> None:
        callbacks.pop(key, None)

    return unbind


def interrupt_selection_edit(canvas: Any) -> bool:
    """Restore the original selection and pixels before leaving their owner."""
    state = _stored_state(canvas)
    callbacks = state.get("_selection_edit_interrupters")
    if not callbacks:
        return True
    if state.get("_interrupting_selection_edit"):
        return False
    continuation = _HistoryClearContinuation(canvas)
    state["_interrupting_selection_edit"] = True
    try:
        for key, reference in tuple(callbacks.items()):
            interrupt = reference()
            if interrupt is None:
                callbacks.pop(key, None)
            elif not interrupt() or not continuation.is_current():
                return False
        return True
    except Exception:
        logger.exception("Could not restore the interrupted selection edit")
        return False
    finally:
        del state["_interrupting_selection_edit"]
