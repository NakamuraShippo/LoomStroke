"""Clear, cut, copy, paste and move of the selection on a deep colour layer (Steps 5-6c, 5-6d).

A copy or a cut keeps the 16-bit pixels of the selection beside the 8-bit image, which is
what the system clipboard gets. A paste into a deep colour layer uses the 16-bit pixels when
the payload has them, and otherwise widens the 8-bit image (from the system clipboard, or from
an 8-bit document). The selection follows the pasted pixels, as in the 8-bit paste. A paste to a
new layer adds the layer in the same Undo step.

A move by whole pixels (the move tool, or a free transform that only moves) takes the selected
16-bit pixels where they are and lays them at the new place; the 8-bit payload of the tool's
drag only gives the mask and the bounds. A free transform that scales, turns or flips samples
them with the kernel of the 8-bit transform (Step 5-7d-2, `affine_resample`); four corners,
mesh, warp and liquify stay refused (design F4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect

from loomstroke.core.command_layer_access import _layer_allows_edit, _resolve_target_layer
from loomstroke.core.command_types import Command, DirtyRegion
from loomstroke.core.commands_selection_mask import (
    UpdateSelectionMaskCommand,
    _set_selection_full_bounds,
    _set_selection_full_mask,
)
from loomstroke.core.layer_creation_history import CreatedLayerHistory
from loomstroke.core.raster_history_commit import record_raster_history
from loomstroke.core.selection_clipboard import SelectionPayload

from .affine_resample import shifted, transform_pixels
from .edit_guard import refuse
from .fill import lay_ink
from .placement import lies_on_page, local
from .tile_edit import DeepColorTileCommand

_FULL = 65535
# The selection as `_set_selection` and the full extent take it: mask, bounds, full ones.
_SelectionState = tuple[Any, Any, Any, Any]


@dataclass(slots=True)
class DeepColorSelectionPayload(SelectionPayload):
    """`image` is the 8-bit display copy; `deep` the premultiplied RGBA16 of the same pixels."""

    deep: NDArray[Any] | None = None


class DeepColorSelectionCommand(Command):
    """The 16-bit pixels a cut or a paste changed, and the selection a paste moved.

    A paste to a new layer keeps the layer, its pixels in it, in `created` instead of `pixels`.
    """

    def __init__(
        self,
        pixels: DeepColorTileCommand | None,
        selection: tuple[_SelectionState, _SelectionState] | None,
        dirty: DirtyRegion,
        created: CreatedLayerHistory | None = None,
    ) -> None:
        super().__init__()
        self.pixels = pixels
        self.selection = selection
        self.created = created
        self._dirty_region = dirty
        self._executed = True

    @property
    def retained_bytes(self) -> int:
        size = self.pixels.retained_bytes if self.pixels is not None else 0
        if self.created is not None:
            size += self.created.retained_bytes
        for state in self.selection or ():
            mask = state[0]
            size += int(mask.sizeInBytes()) if hasattr(mask, "sizeInBytes") else 0
        return size

    def apply(self, canvas: Any) -> bool:
        if self._executed or (self.created is not None and not self.created.restore(canvas)):
            return False
        if self.pixels is not None and not self.pixels.apply(canvas):
            return False
        if self.selection is not None:
            _set_state(canvas, self.selection[1])
        self._executed = True
        return True

    def revert(self, canvas: Any) -> bool:
        if not self._executed or (self.pixels is not None and not self.pixels.revert(canvas)):
            return False
        if self.created is not None and not self.created.remove(canvas):
            return False
        if self.selection is not None:
            _set_state(canvas, self.selection[0])
        self._executed = False
        return True


def submit(canvas: Any, command: Any, *, cut: bool) -> bool:
    """Run a cut (or clear) or a paste on a deep colour layer as one Undo step."""
    layer = _target(canvas, command, "Cut" if cut else "Paste")
    if layer is None:
        return False
    edit = _cut(canvas, command, layer) if cut else _paste(canvas, command, layer)
    return edit is not None and _record(canvas, "Cut Selection" if cut else "Paste Selection", edit)


def submit_move(canvas: Any, command: Any) -> bool:
    """Move, scale, turn or flip the selected pixels as one Undo step.

    `TransformSelectionCommand` with an affine transform only; the other forms are refused.
    """
    if not _affine(command):
        refuse(canvas, "Transform of the selection")
        return False
    layer = _target(canvas, command, "Move")
    if layer is None:
        return False
    edit = _move(canvas, command, layer, _whole_move(command))
    return edit is not None and _record(canvas, "Transform Selection", edit)


def _target(canvas: Any, command: Any, operation: str) -> Any | None:
    """The deep colour layer the command edits, or None (said aloud when it is moved)."""
    layer: Any = _resolve_target_layer(canvas, command.layer_id)
    if getattr(layer, "deep_color", None) is None or not _layer_allows_edit(layer):
        return None
    if not lies_on_page(layer, (int(canvas._width), int(canvas._height))) or layer.mask_edit_mode:
        refuse(canvas, f"{operation} on a moved layer")
        return None
    return layer


def _affine(command: Any) -> bool:
    """The command carries a payload and an affine transform, and nothing it prepared."""
    prepared = (
        "projective_corners",
        "prepared_projective",
        "mesh_points",
        "prepared_mesh",
        "liquify_raster",
        "prepared_warp",
        "prepared_layer_image",
    )
    return command.payload is not None and not any(
        getattr(command, name) is not None for name in prepared
    )


def _whole_move(command: Any) -> tuple[int, int] | None:
    """Where the payload's corner goes, when the command only moves it by whole pixels."""
    t = command.transform
    if (t.a, t.b, t.c, t.d) != (1.0, 0.0, 0.0, 1.0):
        return None
    if not (float(t.tx).is_integer() and float(t.ty).is_integer()):
        return None
    return int(t.tx), int(t.ty)


def submit_to_new_layer(canvas: Any, command: Any) -> bool:
    """Add a deep colour layer and paste into it, as one Undo step (`PasteToNewLayerCommand`)."""
    created = CreatedLayerHistory()
    if not created.create(canvas, command._name, "raster"):
        return False
    layer: Any = created.layer
    edit = _paste(canvas, command, layer) if layer.deep_color is not None else None
    if edit is None:
        created.remove(canvas)
        return False
    command.layer_id = layer.id
    edit.created = created
    # The pixels leave and come back with their layer.
    edit.pixels = None
    return _record(canvas, "Paste Selection", edit)


def _record(canvas: Any, label: str, edit: DeepColorSelectionCommand) -> bool:
    def restore() -> None:
        if edit._executed and not edit.revert(canvas):
            raise RuntimeError("Could not restore a rejected deep colour selection edit")

    return record_raster_history(
        canvas, lambda: canvas._record_history_command(label, edit), restore
    )


def capture(canvas: Any, layer: Any) -> DeepColorSelectionPayload | None:
    """The selected pixels of the layer, in 8 and in 16 bits. None: nothing is selected."""
    found = _selected(canvas)
    if found is None:
        return None
    mask, (x, y, width, height) = found
    # The selection is on the page; a moved layer holds those pixels elsewhere.
    lx, ly = local(layer, x, y)
    pixels = layer.deep_color.snapshot().read(lx, ly, width, height)
    return DeepColorSelectionPayload(
        image=layer.image.copy(lx, ly, width, height),
        mask=UpdateSelectionMaskCommand._numpy_to_qimage(mask, width, height),
        bounds=(x, y, width, height),
        source_layer_id=layer.id,
        dpi=getattr(canvas, "_dpi", None),
        deep=pixels,
    )


def _selected(canvas: Any) -> tuple[NDArray[Any], tuple[int, int, int, int]] | None:
    """The selection mask over its bounds on the page, and those bounds."""
    width, height = UpdateSelectionMaskCommand._canvas_size(canvas)
    mask, bounds = UpdateSelectionMaskCommand._read_selection(canvas)
    values = UpdateSelectionMaskCommand._mask_to_numpy(mask, width, height)
    rect = QRect(*bounds) if bounds is not None else None
    if rect is None:
        found = UpdateSelectionMaskCommand._mask_bounds(values)
        rect = QRect(*found) if found is not None else QRect()
    rect = rect.intersected(QRect(0, 0, width, height))
    if rect.isEmpty():
        return None
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    patch = values[y : y + h, x : x + w]
    if not patch.any():
        return None
    return np.ascontiguousarray(patch), (x, y, w, h)


def _cut(canvas: Any, command: Any, layer: Any) -> DeepColorSelectionCommand | None:
    payload = capture(canvas, layer)
    if payload is None:
        return None
    mask = UpdateSelectionMaskCommand._mask_to_numpy(payload.mask, *payload.bounds[2:])
    ink = np.zeros((*mask.shape, 4), np.uint16)
    ink[..., 3] = mask.astype(np.uint16) * 257
    command.payload = payload
    delta = lay_ink(layer, payload.bounds, ink, erase=True)
    pixels = _shown(canvas, layer, delta, payload.bounds)
    return DeepColorSelectionCommand(pixels, None, DirtyRegion(*payload.bounds))


def _paste(canvas: Any, command: Any, layer: Any) -> DeepColorSelectionCommand | None:
    from loomstroke.core.command_image_utils import (  # noqa: PLC0415
        _place_mask_on_canvas,
    )
    from loomstroke.core.commands_selection_content import (  # noqa: PLC0415
        _selection_payload_mask_numpy,
    )

    payload = command.payload
    mask = _selection_payload_mask_numpy(payload) if payload is not None else None
    source = _source(payload) if mask is not None else None
    if mask is None or source is None or source.shape != (*mask.shape, 4) or not mask.size:
        return None
    width, height = UpdateSelectionMaskCommand._canvas_size(canvas)
    dest_x, dest_y = (int(value) for value in (command.position or payload.bounds[:2]))
    placed, bounds, src = _place_mask_on_canvas(
        mask, position=(dest_x, dest_y), width=width, height=height
    )
    if bounds is None or src is None:
        return None
    sx, sy, sw, sh = src
    coverage = mask[sy : sy + sh, sx : sx + sw].astype(np.uint32)[..., None]
    part = source[sy : sy + sh, sx : sx + sw].astype(np.uint32)
    ink = ((part * coverage + 127) // 255).astype(np.uint16)
    before = _state(canvas)
    delta = lay_ink(layer, bounds, ink)
    pixels = _shown(canvas, layer, delta, bounds)
    selection = UpdateSelectionMaskCommand._convert_mask_for_canvas(canvas, placed, width, height)
    after = (selection, bounds, (dest_x, dest_y, mask.shape[1], mask.shape[0]), None)
    _set_state(canvas, after)
    return DeepColorSelectionCommand(pixels, (before, after), DirtyRegion(*bounds))


def _move(
    canvas: Any, command: Any, layer: Any, offset: tuple[int, int] | None
) -> DeepColorSelectionCommand | None:
    """Carry the selected pixels by `offset`, or by the command's transform when it is None."""
    from loomstroke.core.commands_selection_content import (  # noqa: PLC0415
        _selection_payload_mask_numpy,
    )

    payload = command.payload
    mask = _selection_payload_mask_numpy(payload)
    if mask is None or mask.ndim != 2 or not mask.size:  # noqa: PLR2004
        return None
    if command.mask_mode == "binary":
        mask = np.where(mask > 127, 255, 0).astype(np.uint8)  # noqa: PLR2004
    width, height = UpdateSelectionMaskCommand._canvas_size(canvas)
    px, py = (int(value) for value in payload.bounds[:2])
    page = QRect(px, py, mask.shape[1], mask.shape[0]).intersected(QRect(0, 0, width, height))
    if page.isEmpty():
        return None
    sx, sy, sw, sh = page.x(), page.y(), page.width(), page.height()
    mask = np.ascontiguousarray(mask[sy - py : sy - py + sh, sx - px : sx - px + sw])
    if not mask.any():
        return None
    # Read before the erase: the pixels that are carried.
    source = layer.deep_color.snapshot().read(*local(layer, sx, sy), sw, sh)
    if offset is not None:
        position = (offset[0] + sx - px, offset[1] + sy - py)
        placed, bounds, ink = _carried(source, mask, position, (width, height))
    else:
        placed, bounds, ink = _turned(command, source, mask, (sx - px, sy - py), (width, height))
    before = _state(canvas)
    deltas = []
    if not command.duplicate:
        erase = np.zeros((sh, sw, 4), np.uint16)
        erase[..., 3] = mask.astype(np.uint16) * 257
        deltas.append(lay_ink(layer, (sx, sy, sw, sh), erase, erase=True))
    changed = QRect(sx, sy, sw, sh)
    if bounds is not None and ink is not None:
        deltas.append(lay_ink(layer, bounds, ink))
        changed = changed.united(QRect(*bounds))
    delta = None
    for later in deltas:
        if later is not None:
            delta = later if delta is None else delta.followed_by(later)
    rect = (changed.x(), changed.y(), changed.width(), changed.height())
    pixels = _shown(canvas, layer, delta, rect)
    if command.clear_selection_after or bounds is None:
        after: _SelectionState = (None, None, None, None)
    else:
        selection = UpdateSelectionMaskCommand._convert_mask_for_canvas(
            canvas, placed, width, height
        )
        after = (selection, bounds, bounds, None)
    _set_state(canvas, after)
    return DeepColorSelectionCommand(pixels, (before, after), DirtyRegion(*rect))


def _carried(
    source: NDArray[Any], mask: NDArray[Any], position: tuple[int, int], page: tuple[int, int]
) -> tuple[Any, Any, NDArray[Any] | None]:
    """The page mask, bounds and ink of the pixels moved by whole pixels to `position`."""
    from loomstroke.core.command_image_utils import (  # noqa: PLC0415
        _place_mask_on_canvas,
    )

    placed, bounds, src = _place_mask_on_canvas(
        mask, position=position, width=page[0], height=page[1]
    )
    if bounds is None or src is None:
        return placed, None, None
    cx, cy, cw, ch = src
    coverage = mask[cy : cy + ch, cx : cx + cw].astype(np.uint32)[..., None]
    part = source[cy : cy + ch, cx : cx + cw].astype(np.uint32)
    return placed, bounds, ((part * coverage + 127) // 255).astype(np.uint16)


def _turned(
    command: Any,
    source: NDArray[Any],
    mask: NDArray[Any],
    corner: tuple[int, int],
    page: tuple[int, int],
) -> tuple[Any, Any, NDArray[Any] | None]:
    """The page mask, bounds and ink of the pixels the transform scales, turns or flips."""
    from loomstroke.core.command_image_utils import (  # noqa: PLC0415
        _place_mask_on_canvas,
    )

    sampled = transform_pixels(
        source,
        mask,
        shifted(command.transform, *corner),
        kernel=command.resample_kernel,
        binary=command.mask_mode == "binary",
        page=page,
    )
    if sampled is None:
        return None, None, None
    colour, selection, (x, y, _, _) = sampled
    placed, bounds, _ = _place_mask_on_canvas(
        selection, position=(x, y), width=page[0], height=page[1]
    )
    coverage = selection.astype(np.uint32)[..., None]
    ink = ((colour.astype(np.uint32) * coverage + 127) // 255).astype(np.uint16)
    return placed, bounds, ink


def _source(payload: Any) -> NDArray[Any] | None:
    """The premultiplied RGBA16 of a payload: its own, or its 8-bit image widened."""
    from loomstroke.core.commands_selection_content import (  # noqa: PLC0415
        _selection_payload_image_numpy,
    )

    deep = getattr(payload, "deep", None)
    if deep is not None:
        return np.asarray(deep, np.uint16)
    bgra = _selection_payload_image_numpy(payload, premultiplied=True)
    if bgra is None or bgra.ndim != 3:  # noqa: PLR2004
        return None
    return bgra[..., [2, 1, 0, 3]].astype(np.uint16) * np.uint16(257)


def _shown(
    canvas: Any, layer: Any, delta: Any, bounds: tuple[int, int, int, int]
) -> DeepColorTileCommand | None:
    """The Undo step of the tiles `lay_ink` changed, after telling the canvas of them."""
    if delta is None:
        return None
    pixels = DeepColorTileCommand(layer.id, delta)
    rect = QRect(*bounds)
    pixels.cover(rect)
    canvas._emit_layer_content_changed(layer, rect, {"command": "deep_color_tiles"})
    canvas._recompose_region(rect)
    return pixels


def _state(canvas: Any) -> _SelectionState:
    mask, bounds = UpdateSelectionMaskCommand._read_selection(canvas)
    full_mask = getattr(canvas, "_selection_mask_full", None)
    return (
        mask.copy() if mask is not None else None,
        bounds,
        getattr(canvas, "_selection_bounds_full", None),
        full_mask.copy() if full_mask is not None else None,
    )


def _set_state(canvas: Any, state: _SelectionState) -> None:
    mask, bounds, full_bounds, full_mask = state
    UpdateSelectionMaskCommand._set_selection(canvas, mask, bounds)
    _set_selection_full_bounds(canvas, full_bounds)
    _set_selection_full_mask(canvas, full_mask)
