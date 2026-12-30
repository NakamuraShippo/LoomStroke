"""Which pixels a layer mask holds, as one number for the caches of the renderer."""

from __future__ import annotations

from typing import Any

from PySide6.QtGui import QImage

# All of the cacheKey that fits: its high half is the serial number of the image, so the
# low 31 bits alone are the same for two images that were just created.
_KEY_BITS = 63
_KEY_MASK = (1 << _KEY_BITS) - 1


def layer_mask_identity(layer: Any, mask: QImage) -> int:
    """Return a number that changes whenever the coverage of `mask` may have changed.

    Two things say so, and either is enough. Qt's `cacheKey` moves with every write to
    the image and with every new image: a brush segment, an undo, a mask added again.
    The version counter of the layer is for writers Qt cannot see; it advances when a
    mask stroke is committed, not while it is drawn, so on its own it keeps the coverage
    of the last commit on screen. With the counter at zero the number is the `cacheKey`
    alone, as it has always been.
    """
    counter = int(
        getattr(
            layer,
            "filter_mask_texture_version",
            getattr(
                layer,
                "effect_mask_texture_version",
                getattr(layer, "filter_mask_version", getattr(layer, "effect_mask_version", 0)),
            ),
        )
    )
    return (max(counter, 0) << _KEY_BITS) | (int(mask.cacheKey()) & _KEY_MASK)


def split_layer_mask_identity(identity: int) -> tuple[int, int]:
    """The counter and the `cacheKey` bits that `layer_mask_identity` joined."""
    return identity >> _KEY_BITS, identity & _KEY_MASK
