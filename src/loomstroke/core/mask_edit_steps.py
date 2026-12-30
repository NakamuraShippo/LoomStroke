"""Where the last edits changed a mask, for caches that hold an earlier state of it.

A mask edit that knows the rectangle it wrote records it here with the `QImage.cacheKey`
of the mask before and after. A cache that holds the mask as it was at one key asks for
the rectangle that leads to the key of today; when the chain does not reach back that far
it gets None and reads the whole mask, as it always has.
"""

from __future__ import annotations

import threading
from collections import OrderedDict

from PySide6.QtCore import QRect

_LIMIT = 256
# key after the edit -> (key before it, x, y, width, height)
_steps: OrderedDict[int, tuple[int, int, int, int, int]] = OrderedDict()
_lock = threading.Lock()


def record(before: int, after: int, rect: QRect) -> None:
    """Note that the image at `after` is the image at `before` but for pixels in `rect`."""
    if before == after:
        return
    with _lock:
        _steps[after] = (before, rect.x(), rect.y(), rect.width(), rect.height())
        _steps.move_to_end(after)
        while len(_steps) > _LIMIT:
            _steps.popitem(last=False)


def changed_between(old: int, new: int) -> QRect | None:
    """The rectangle outside which the images at `old` and `new` are equal; None: unknown."""
    changed = QRect()
    key = new
    with _lock:
        for _ in range(_LIMIT):
            if key == old:
                return changed
            step = _steps.get(key)
            if step is None:
                return None
            key, x, y, width, height = step
            changed = changed.united(QRect(x, y, width, height))
    return None
