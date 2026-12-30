"""The exposure a 32-bit document is looked at with (Step 5-9b).

A view state like the zoom: it changes no pixel, is not saved, and is not undone. It belongs
to the pixels it was set for, so another document opened in the same canvas starts at 0.
"""

from __future__ import annotations

import weakref
from typing import Any

from .edit_guard import view_only_buffer

MIN_STOPS = -10.0
MAX_STOPS = 10.0
_ATTRIBUTE = "_deep_color_view_exposure"


def view_exposure(canvas: Any) -> float:
    """The exposure in stops; 0 for every document that is not 32-bit."""
    state = getattr(canvas, _ATTRIBUTE, None)
    if not isinstance(state, tuple):
        return 0.0
    owner, stops = state
    buffer = view_only_buffer(canvas)
    return stops if buffer is not None and owner() is buffer else 0.0


def set_view_exposure(canvas: Any, stops: float) -> float:
    """Keep `stops`, cut to the range, for the open 32-bit document; returns what is kept."""
    buffer = view_only_buffer(canvas)
    if buffer is None:
        return 0.0
    kept = min(MAX_STOPS, max(MIN_STOPS, float(stops)))
    setattr(canvas, _ATTRIBUTE, (weakref.ref(buffer), kept))
    return kept
