"""One document-space mask and the native samples first touched by a stroke."""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect

from loomstroke.core.commands import StampBrushCommand
from loomstroke.core.stroke_coverage import StrokeCoverage, stroke_opacity
from loomstroke.engine.stroke import composite_cmyk

from .affine import document_rect, placement, source_rect
from .pixels import NativeCmykPixels
from .stroke_coverage import NativeCmykStrokeCoverage
from .tool_space import is_placed, local_paint, validate_coverage_size


class NativeInkStroke:
    """Live painting and detached taper/contour replay use separate instances."""

    def __init__(self, *, retain: bool = True) -> None:
        self.coverage = StrokeCoverage(retain=retain)
        self.preimage = StrokeCoverage(retain=retain)

    @staticmethod
    def opacity(command: Any, erase: bool) -> float:
        if erase or isinstance(command, StampBrushCommand):
            return max(0.0, min(1.0, float(command.brush.opacity)))
        return stroke_opacity(command.brush)

    def render(
        self,
        canvas: Any,
        command: Any,
        layer: Any,
        *,
        erase: bool = False,
        tips: dict[Any, Any] | None = None,
    ) -> tuple[QRect, NDArray[Any], NDArray[Any]] | None:
        rendered = NativeCmykStrokeCoverage.render(
            canvas, command, layer, erase=erase, tips=tips, tiles=self.coverage
        )
        if rendered is None:
            return None
        bounds, coverage, strength = rendered
        target = None
        if is_placed(layer):
            # The inverse transform includes bilinear neighbours and the empty
            # corners of a rotated rectangle. Reapply *all* earlier dabs there
            # or the preimage would overwrite pixels just outside this segment.
            affine = placement(layer)
            target = source_rect(layer.native_cmyk, bounds, affine)
            if target.isEmpty():
                return None
            extent = document_rect(target, affine)
            validate_coverage_size(extent)
            (view,) = self.coverage.read(extent)
            selection, _ = canvas._selection_clip_state()
            gathered = NativeCmykStrokeCoverage.selected(canvas, view, extent, selection)
            if gathered is None:
                return None
            bounds, coverage, strength = gathered
        sample = getattr(command, "_native_ink_color", None)
        if sample is None:
            raise ValueError("Native stroke ink sample was not captured")
        values = np.asarray(sample, np.uint32)
        color = ((values * strength[:, :, None] + 127) // 255).astype(layer.native_cmyk.inks.dtype)
        return local_paint(layer, bounds, color, coverage, target=target)

    def apply(
        self,
        command: Any,
        rect: QRect,
        before: NativeCmykPixels,
        color: NDArray[Any],
        coverage: NDArray[Any],
        *,
        alpha_lock: bool,
        erase: bool = False,
    ) -> NativeCmykPixels:
        selected = getattr(command, "_native_plates", (0, 1, 2, 3))
        if not selected or any(c not in (0, 1, 2, 3) for c in selected):
            raise ValueError("Select one or more CMYK plates")
        inks, alpha = self.preimage.originals(rect, before.inks, before.alpha)
        composite_cmyk(
            inks,
            alpha,
            np.ascontiguousarray(color),
            np.ascontiguousarray(coverage),
            self.opacity(command, erase),
            plate_mask=sum(1 << c for c in set(selected)),
            erase=erase,
            alpha_lock=alpha_lock,
        )
        return NativeCmykPixels(inks, alpha, before.profile)
