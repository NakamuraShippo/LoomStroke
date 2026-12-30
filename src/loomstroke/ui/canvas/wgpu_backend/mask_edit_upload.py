"""Send only the edited rectangle of a layer mask: its coverage and its texels."""

from __future__ import annotations

from typing import Any

from PySide6.QtGui import QImage

from loomstroke.core import mask_edit_steps
from loomstroke.core.mask_coverage import update_mask_coverage_alpha8
from loomstroke.ui.canvas.layer_mask_identity import split_layer_mask_identity


def sync_edited_mask(
    coverage_cache: dict[str, tuple[int, QImage]],
    textures: Any,
    mask_id: str,
    mask: QImage,
    version: int,
) -> tuple[Any, Any] | None:
    """Bring the cached coverage and the texture of `mask_id` up to `version`.

    Works when the cache holds the coverage of an earlier state of this very image and the
    recorded edits lead from that state to the present one. Returns None, with nothing
    changed, when they do not; the caller then reads and sends the whole mask.
    """
    cached = coverage_cache.get(mask_id)
    if cached is None:
        return None
    held_version, coverage = cached
    held_counter, held_key = split_layer_mask_identity(held_version)
    counter, key = split_layer_mask_identity(version)
    if held_counter != counter or coverage is mask:
        # A counter that moved announces writes the cacheKey did not see.
        return None
    changed = mask_edit_steps.changed_between(held_key, key)
    if changed is None:
        return None
    changed = changed.intersected(mask.rect())
    if not update_mask_coverage_alpha8(coverage, mask, changed):
        return None
    coverage_cache[mask_id] = (version, coverage)
    sent: tuple[Any, Any] | None = textures.sync_rect(mask_id, coverage, version, changed.getRect())
    if sent is None:
        sent = textures.sync(mask_id, coverage, version, region=None)
    return sent
