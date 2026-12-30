"""Selection history helpers for ``SimpleCanvasService``."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, NamedTuple, cast

from numpy.typing import NDArray
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from .command_types import SelectionRect
from .selection_mask_sharing import page_mask_holds, page_snapshot_image

HistoryPatchFactory = Callable[
    [str, QRect, QImage, QImage, dict[str, Any] | None],
    Any,
]
SelectionContentDamage = tuple[Any, QRect, dict[str, Any] | None]


class _SelectionExtent(NamedTuple):
    """Selection bounds, including any mask pixels outside the page patch."""

    bounds: SelectionRect | None
    full_bounds: SelectionRect | None
    use_page_mask: bool
    full_mask: NDArray[Any] | None

    @classmethod
    def capture(
        cls,
        canvas: Any,
        bounds: SelectionRect | None,
        full_bounds: SelectionRect | None,
        full_mask: NDArray[Any] | None,
        page_mask: QImage,
    ) -> _SelectionExtent:
        if full_mask is None:
            return cls(bounds, full_bounds, False, None)
        if (
            full_bounds
            and page_mask.rect().contains(QRect(*full_bounds))
            and page_mask_holds(page_mask, full_bounds, full_mask)
        ):
            return cls(bounds, full_bounds, True, None)
        return cls(bounds, full_bounds, False, full_mask.copy())

    def restore(self, canvas: Any, page_mask: QImage) -> None:
        mask = self.full_mask
        if self.use_page_mask and self.full_bounds is not None:
            mask = canvas._selection_mask_to_numpy(page_mask.copy(*self.full_bounds))
        elif mask is not None:
            mask = mask.copy()
        if self.bounds is not None:
            # Rebuilt from the history for this call, so the canvas can keep it as it is.
            canvas._adopt_selection_mask(page_mask, self.bounds)
        else:
            canvas.set_selection_mask(None, None)
        canvas._selection_bounds_full = self.full_bounds
        canvas._selection_mask_full = mask


class CanvasSelectionHistoryService:
    """Build and record history patches for selection snapshots."""

    def __init__(
        self,
        owner: Any,
        *,
        patch_factory: HistoryPatchFactory,
        content_layer_type: type[Any] | tuple[type[Any], ...] | None = None,
    ) -> None:
        self._owner = owner
        self._patch_factory = patch_factory
        self._content_layer_type = content_layer_type

    def record_selection_history(self, cmd: Any) -> None:
        before = getattr(cmd, "_before", None)
        after = getattr(cmd, "_after", None)
        self.record_snapshot_history(before, after, command=cmd)

    def record_snapshot_history(
        self,
        before: Any | None,
        after: Any | None,
        *,
        command: Any | None = None,
    ) -> None:
        if before is None or after is None:
            return

        size = (self._owner._width, self._owner._height)
        # Read by the patch below and then dropped, so a page-sized mask is not copied.
        before_img = page_snapshot_image(
            getattr(before, "mask", None), *size, self.selection_snapshot_image
        )
        after_img = page_snapshot_image(
            getattr(after, "mask", None), *size, self.selection_snapshot_image
        )
        rect = QRect(0, 0, self._owner._width, self._owner._height)
        metadata: dict[str, Any] = {"command": "selection"}
        if command is not None:
            metadata["before_extent"] = _SelectionExtent.capture(
                self._owner,
                before.bounds,
                getattr(command, "_before_full_bounds", None),
                getattr(command, "_before_full_mask", None),
                before_img,
            )
            metadata["after_extent"] = _SelectionExtent.capture(
                self._owner,
                after.bounds,
                getattr(self._owner, "_selection_bounds_full", None),
                getattr(self._owner, "_selection_mask_full", None),
                after_img,
            )
        patch = self._patch_factory(
            self._owner._selection_id, rect, before_img, after_img, metadata
        )
        self._owner._record_history_patch("Selection", patch)

    def record_content_command_history(
        self, cmd: Any, *, label: str
    ) -> SelectionContentDamage | None:
        prepared_patch = getattr(cmd, "_prepared_history_patch", None)
        if prepared_patch is not None:
            self._owner._record_history_patch(label, prepared_patch)
            return self._content_changed(
                getattr(cmd, "_layer_ref", None), prepared_patch.rect, prepared_patch.metadata
            )
        damage = None
        bounds = getattr(cmd, "_bounds", None)
        before_layer = getattr(cmd, "_before_layer", None)
        after_layer = getattr(cmd, "_after_layer", None)
        layer = getattr(cmd, "_layer_ref", None)
        if (
            isinstance(bounds, tuple)
            and len(bounds) == 4
            and layer is not None
            and hasattr(layer, "id")
            and isinstance(before_layer, QImage)
            and isinstance(after_layer, QImage)
        ):
            x, y, w, h = bounds
            rect = QRect(int(x), int(y), int(w), int(h))
            metadata = {"command": label.lower().replace(" ", "_")}
            patch = self._patch_factory(
                layer.id,
                rect,
                before_layer,
                after_layer,
                metadata,
            )
            expansion = getattr(cmd, "_backing_expansion", None)
            if expansion is not None:
                patch.backing_expansion = expansion
            self._owner._record_history_patch(label, patch)
            damage = self._content_changed(layer, rect, metadata)
        before_selection = getattr(cmd, "_before_selection", None)
        after_selection = getattr(cmd, "_after_selection", None)
        if (
            getattr(cmd, "clear_selection_after", False)
            and getattr(before_selection, "mask", None) is None
            and getattr(after_selection, "mask", None) is None
        ):
            return damage
        self.record_snapshot_history(
            before_selection,
            after_selection,
            command=cmd,
        )
        return damage

    def _content_changed(
        self, layer: Any, rect: QRect, metadata: dict[str, Any] | None
    ) -> SelectionContentDamage | None:
        if self._content_layer_type is None or not isinstance(layer, self._content_layer_type):
            return None
        layer.texture_version += 1
        if self._owner._in_transaction:
            return layer, rect, metadata
        self._owner._emit_layer_content_changed(layer, rect, metadata)
        return None

    def selection_snapshot_image(self, mask: Any | None) -> QImage:
        return cast(QImage, self._owner._selection_state().selection_snapshot_image(mask))

    def empty_selection_mask(self) -> QImage:
        return cast(QImage, self._owner._selection_state().empty_selection_mask())

    def fit_selection_mask(self, mask: QImage) -> QImage:
        return cast(QImage, self._owner._selection_state().fit_selection_mask(mask))

    def numpy_to_selection_mask(self, mask: NDArray[Any]) -> QImage:
        return cast(QImage, self._owner._selection_state().numpy_to_selection_mask(mask))
