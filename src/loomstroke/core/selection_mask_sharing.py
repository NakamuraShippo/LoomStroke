"""Selection masks and undo images handed over by sharing their pixels.

A ``QImage(image)`` shares the pixels of ``image`` until one of the two is written; Qt
copies them at that write. The selection commands use this in place of ``copy()`` for
images whose pixels nobody else can reach. The rules:

1. Share only an image that owns its pixels: the result of ``get_selection_mask()``, a
   mask the command built itself, or an image rebuilt from the history. An image that
   wraps a caller's buffer is not one of them, so the public ``set_selection_mask``
   keeps copying and only commands use ``hand_over_selection``.
2. Write through ``bits()`` or a ``QPainter`` taken right before the write. Both end
   the sharing first.
3. Never keep a writable array made from ``bits()`` across a call that may share the
   image: a write through it reaches every image that shares the pixels.
4. NumPy masks are copied, as before.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QImage

    from .canvas import Canvas
    from .command_types import SelectionRect


def _qimage_type() -> type[QImage] | None:
    try:
        from PySide6.QtGui import QImage  # noqa: PLC0415
    except ImportError:
        return None
    return QImage


def shared_mask(mask: Any | None) -> Any | None:
    """A snapshot of *mask*: shared pixels for a QImage, a copy for a NumPy array."""
    if mask is None:
        return None
    if isinstance(mask, np.ndarray):
        return mask.copy()
    image_type = _qimage_type()
    if image_type is not None and isinstance(mask, image_type):
        return image_type(mask)
    return None


def hand_over_selection(canvas: Canvas, mask: Any | None, bounds: SelectionRect | None) -> None:
    """Make *mask* the selection of *canvas* without copying an image it owns.

    For commands only. A canvas without the entry, and any mask that is not a QImage,
    goes through ``set_selection_mask`` as before.
    """
    from .commands_selection_mask import _set_selection  # noqa: PLC0415

    adopt = getattr(canvas, "_adopt_selection_mask", None)
    image_type = _qimage_type()
    if callable(adopt) and image_type is not None and isinstance(mask, image_type):
        adopt(mask, bounds)
        return
    _set_selection(canvas, mask, bounds)


def page_snapshot_image(
    mask: Any | None, width: int, height: int, fallback: Callable[[Any | None], QImage]
) -> QImage:
    """The page-sized Alpha8 image of a selection snapshot, shared when it already is one."""
    image_type = _qimage_type()
    if (
        image_type is not None
        and isinstance(mask, image_type)
        and mask.format() == image_type.Format.Format_Alpha8
        and (mask.width(), mask.height()) == (width, height)
    ):
        return image_type(mask)
    return fallback(mask)


def page_mask_holds(page_mask: QImage, bounds: SelectionRect, expected: np.ndarray) -> bool:
    """Whether *bounds* of the Alpha8 *page_mask* holds exactly the bytes of *expected*.

    *bounds* must lie inside the image.
    """
    x, y, width, height = (int(value) for value in bounds)
    rows = np.frombuffer(page_mask.constBits(), dtype=np.uint8).reshape(
        page_mask.height(), page_mask.bytesPerLine()
    )
    return bool(np.array_equal(rows[y : y + height, x : x + width], expected))


def image_after_edit(image: QImage, rect: QRect) -> QImage:
    """The pixels of *rect* after an edit, for the history.

    A rect that is the whole image shares its pixels. The history reads them at once and
    drops the image with the command, so the layer is not copied for it.
    """
    if rect == image.rect():
        return type(image)(image)
    return image.copy(rect)
