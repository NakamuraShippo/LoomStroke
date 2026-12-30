"""Refuse the edits a deep colour document does not support yet.

Every tool still writes 8-bit pixels, and in a deep colour document `layer.image` is only
the display copy. An edit that is not refused would change that copy and leave the 16-bit
pixels as they were. Commands are refused in `command_dispatcher`; the operations that do
not pass through it ask here.

A 32-bit document (an EXR, HDR or float TIFF, Step 5-9) is for viewing only: it refuses
every edit, those a 16-bit document supports too.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from loomstroke.engine.pixel_format import PixelFormat

logger = logging.getLogger(__name__)


class DeepColorEditRefused(ValueError):
    """The operation is not available in this 16-bit or 32-bit document."""


def is_deep_color_document(canvas: Any) -> bool:
    """False for every canvas that cannot hold deep colour layers (legacy owners, stand-ins)."""
    return any(getattr(layer, "deep_color", None) is not None for layer in _layers(canvas))


def is_view_only_document(canvas: Any) -> bool:
    """A 32-bit document: it can be looked at and exported, and nothing in it changes."""
    return view_only_buffer(canvas) is not None


def view_only_buffer(canvas: Any) -> Any:
    """The pixels that make this a 32-bit document; None for every other document."""
    return next(_view_only_buffers(canvas), None)


def view_only_picture(canvas: Any) -> Any:
    """The buffer of a 32-bit document that holds the opened picture.

    The other layers are empty and stay so, and no layer can be hidden or made transparent:
    this one is what is seen.
    """
    buffers = list(_view_only_buffers(canvas))
    filled = [buffer for buffer in buffers if buffer.tiles.stored_tiles]
    return (filled or buffers)[0]


def _view_only_buffers(canvas: Any) -> Iterator[Any]:
    for layer in _layers(canvas):
        buffer = getattr(layer, "deep_color", None)
        if getattr(buffer, "pixel_format", None) is PixelFormat.RGBA32F:
            yield buffer


def _layers(canvas: Any) -> Iterable[Any]:
    tree = getattr(canvas, "_layer_tree", None)
    flatten = tree().flatten_layers if callable(tree) else getattr(canvas, "_flatten_layers", None)
    return flatten() if callable(flatten) else ()


def refuse(canvas: Any, operation: str) -> None:
    """Say that `operation` is not available; the window shows it in the status bar."""
    logger.warning("%s", _reason(canvas, operation))
    listener = getattr(canvas, "deep_color_refusal_listener", None)
    if callable(listener):
        listener(operation)


def _reason(canvas: Any, operation: str) -> str:
    if is_view_only_document(canvas):
        return f"{operation} is not available: a 32-bit document is for viewing only"
    return f"{operation} is not available in a 16-bit document yet"


@contextmanager
def replacing_document(canvas: Any) -> Iterator[None]:
    """While the layers are about to be replaced (load, page switch), nothing is refused.

    Loading sets the canvas size while the previous document's layers are still there.
    """
    depth = getattr(canvas, "_deep_color_replacing", 0)
    canvas._deep_color_replacing = depth + 1
    try:
        yield
    finally:
        canvas._deep_color_replacing = depth


def refused(canvas: Any, operation: str) -> bool:
    """True, after saying so, when `operation` must not run on this document."""
    if getattr(canvas, "_deep_color_replacing", 0) or not is_deep_color_document(canvas):
        return False
    refuse(canvas, operation)
    return True


def require_editable(canvas: Any, operation: str) -> None:
    """For operations whose callers report a failure from an exception."""
    if refused(canvas, operation):
        raise DeepColorEditRefused(_reason(canvas, operation))


def view_only_refused(canvas: Any, operation: str) -> bool:
    """`refused` for an operation a 16-bit document supports and a 32-bit one does not."""
    if getattr(canvas, "_deep_color_replacing", 0) or not is_view_only_document(canvas):
        return False
    refuse(canvas, operation)
    return True


def require_not_view_only(canvas: Any, operation: str) -> None:
    """`view_only_refused` for operations whose callers report a failure from an exception."""
    if view_only_refused(canvas, operation):
        raise DeepColorEditRefused(_reason(canvas, operation))
