"""Native edit targets and command-backed tile commits, separate from UI."""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect

from loomstroke.core.deep_color.edit_guard import refused
from loomstroke.core.fill.flood_fill import (
    _bounds_from_spans,
    _close_gaps,
    _photoshop_similar_pixels,
    _scanline_fill,
)
from loomstroke.core.stroke_coverage import stroke_state

from .affine import placement
from .buffer import NativeCmykBuffer
from .color_transform import CmykColorTransform
from .convert_command import ConvertNativeCmykCommand
from .edit_history import commit_native_raster_command
from .fill_spans import fill_reference, pattern_source_paint
from .ink_stroke import NativeInkStroke
from .patch_command import NativeCmykPatchCommand
from .pixel_operations import NativeCmykPixelOperations
from .pixels import NativeCmykPixels
from .tool_space import is_placed, selection_local


class CanvasNativeCmykService:
    def __init__(self, canvas) -> None:
        self.canvas = canvas
        self._foreground: tuple[int, int, int, int] | None = None
        self.selected = (0, 1, 2, 3)
        self._color_cache: dict[tuple, tuple[int, int, int, int]] = {}

    def profile(self) -> bytes | None:
        for layer in self.canvas._layer_tree().flatten_layers():
            if layer.native_cmyk is not None:
                return layer.native_cmyk.profile
        return None

    def convert(self, profile: bytes, *, source_profile: bytes | None = None) -> bool:
        if refused(self.canvas, "Convert to CMYK"):
            return False
        filter_pen = getattr(self.canvas, "_filter_pen_service", None)
        if filter_pen is not None:
            filter_pen.finalize()
        return self.canvas._simple_layer_command_submit().submit(
            ConvertNativeCmykCommand(profile, source_profile=source_profile), "Convert to CMYK"
        )

    @property
    def foreground_percentages(self):
        return (
            tuple(value * 100 / 65535 for value in self._foreground)
            if self._foreground is not None
            else None
        )

    def set_foreground(self, percentages: tuple[float, float, float, float] | None) -> None:
        if percentages is None:
            self._foreground = None
            return
        values = np.asarray(percentages, dtype=float)
        if (
            values.shape != (4,)
            or not np.isfinite(values).all()
            or np.any((values < 0) | (values > 100))
        ):
            raise ValueError("CMYK percentages must be between 0 and 100")
        self._foreground = tuple(int(value) for value in np.rint(values * 65535 / 100))

    def convert_document(self, pages, profile, *, bits=8, source_profile=None):
        if refused(self.canvas, "Convert to CMYK"):
            return False
        from .document_convert_command import (  # noqa: PLC0415
            DocumentCmykConvertCommand,
        )

        command = DocumentCmykConvertCommand(profile, bits=bits, source_profile=source_profile)
        return pages._book_history.execute(command)

    def clear(self, layer_id=None):
        layer = self._target(layer_id)
        if layer is None:
            return False
        if layer.alpha_lock:
            return False
        height, width = layer.native_cmyk.alpha.shape
        before = layer.native_cmyk.region((0, 0, width, height))
        after = NativeCmykPixels(before.inks, np.zeros_like(before.alpha), before.profile)
        return self._submit(layer, (0, 0, width, height), before, after, "Clear CMYK Layer")

    def color(self, rgb, layer, *, use_foreground=True) -> tuple[int, int, int, int]:
        if use_foreground and self._foreground is not None:
            maximum = np.iinfo(layer.native_cmyk.inks.dtype).max
            return tuple((v * maximum + 32767) // 65535 for v in self._foreground)
        values = np.zeros((1, 1, 4), np.uint8)
        values[0, 0] = (*np.rint(tuple(rgb)[:3]).astype(np.uint8), 255)
        key = (layer.native_cmyk.profile, layer.native_cmyk.inks.dtype.str, tuple(values[0, 0, :3]))
        if key in self._color_cache:
            return self._color_cache[key]
        inks, _ = CmykColorTransform.from_rgb(values, layer.native_cmyk.profile)
        scale = 257 if layer.native_cmyk.inks.dtype == np.uint16 else 1
        result = tuple(int(v) * scale for v in inks[0, 0])
        if len(self._color_cache) >= 128:
            del self._color_cache[next(iter(self._color_cache))]
        self._color_cache[key] = result
        return result

    def initialize_layer(self, layer) -> None:
        profile = self.profile()
        if profile is None or layer.layer_type != "raster" or layer.native_cmyk is not None:
            return
        height, width = layer.image.height(), layer.image.width()
        dtype = next(
            candidate.native_cmyk.inks.dtype
            for candidate in self.canvas._layer_tree().flatten_layers()
            if candidate.native_cmyk is not None
        )
        layer.native_cmyk = NativeCmykBuffer(
            NativeCmykPixels(
                np.zeros((height, width, 4), dtype), np.zeros((height, width), dtype), profile
            )
        )

    def paint(self, command, *, erase=False) -> bool:
        layer = self._target(getattr(command, "layer_id", None))
        if layer is None:
            return False
        if getattr(command.brush.blend_mode, "value", command.brush.blend_mode) != "normal":
            return False
        if getattr(command.brush, "color_mixing", 0.0) != 0:
            return False
        command._native_ink_color = self.color(command.brush.color, layer)
        command._native_plates = tuple(self.selected)
        key = (
            "native_cmyk",
            layer.native_cmyk,
            command._native_ink_color,
            command._native_plates,
            layer.alpha_lock,
            erase,
            NativeInkStroke.opacity(command, erase),
        )
        stroke = stroke_state(
            self.canvas,
            key,
            lambda: NativeInkStroke(retain=self.canvas._in_transaction or is_placed(layer)),
        )
        try:
            rendered = stroke.render(self.canvas, command, layer, erase=erase)
            if rendered is None:
                return False
            return self._commit_local(
                layer, *rendered, erase=erase, label="CMYK Stroke", stroke=stroke, command=command
            )
        except Exception:
            self.canvas._stroke_coverage = None
            raise

    def fill(self, command) -> bool:
        layer = self._target()
        if (
            layer is None
            or command.reference_layer_id not in (None, layer.id)
            or command.connectivity not in (4, 8)
        ):
            return False
        native = layer.native_cmyk
        x, y = command.seed_x - layer.offset_x, command.seed_y - layer.offset_y
        if is_placed(layer):
            inverse = placement(layer).inverse()
            if inverse is None:
                return False
            sx, sy = inverse.apply(command.seed_x + 0.5, command.seed_y + 0.5)
            x, y = int(np.floor(sx)), int(np.floor(sy))
        height, width = native.alpha.shape
        if not (0 <= x < width and 0 <= y < height):
            return False
        # Photoshop compares a colour made from the inks alone, not that of the profile.
        reference = fill_reference(native)
        similar = _photoshop_similar_pixels(reference, reference[y, x], command.color_tolerance)
        if command.gap_close_px:
            similar = _close_gaps(similar, command.gap_close_px)
        spans = _scanline_fill(similar, x, y, command.connectivity)
        rect = _bounds_from_spans(spans)
        if rect is None:
            return False
        rx, ry, rw, rh = rect
        coverage = np.zeros((rh, rw), np.uint8)
        for sy, sx0, sx1 in spans:
            coverage[sy - ry, sx0 - rx : sx1 - rx + 1] = command.fill_rgba[3]
        bounds = QRect(rx, ry, rw, rh)
        from loomstroke.core.fill.commands_fill import (  # noqa: PLC0415
            PatternFillCommand,
        )

        if isinstance(command, PatternFillCommand):
            paint = pattern_source_paint(command, self.canvas, layer, bounds, coverage)
            if paint is None:
                return False
            color, coverage = paint
        else:
            color = self.color(command.fill_rgba, layer)
            coverage = selection_local(self.canvas, layer, bounds, coverage)
        return self._commit_local(
            layer, bounds, color, coverage, label="CMYK Fill", guard_history=True
        )

    def gradient(self, command) -> bool:
        layer = self._target(command._layer_id)
        if layer is None:
            return False
        height, width = layer.native_cmyk.alpha.shape
        yy, xx = np.mgrid[:height, :width]
        dx, dy = command._x1 - command._x0, command._y1 - command._y0
        px, py = xx + layer.offset_x - command._x0, yy + layer.offset_y - command._y0
        if is_placed(layer):
            mapping = placement(layer)
            px, py = (
                mapping.a * (xx + 0.5) + mapping.b * (yy + 0.5) + mapping.tx - command._x0,
                mapping.c * (xx + 0.5) + mapping.d * (yy + 0.5) + mapping.ty - command._y0,
            )
        if command._gradient_type == "radial":
            amount = np.hypot(px, py) / max(np.hypot(dx, dy), 1e-10)
        elif command._gradient_type == "linear":
            amount = (px * dx + py * dy) / max(dx * dx + dy * dy, 1e-10)
        else:
            return False
        amount = np.clip(amount, 0, 1)
        if command._dither:
            amount = np.clip(
                amount + np.random.default_rng(42).uniform(-0.5, 0.5, amount.shape) / 255.0, 0, 1
            )
        stops = [(0.0, command._color_a), *(command._stops or []), (1.0, command._color_b)]
        stops.sort(key=lambda stop: stop[0])
        positions = np.asarray([s[0] for s in stops])
        samples = np.asarray(
            [
                (*self.color(rgba, layer, use_foreground=index == 0), rgba[3])
                for index, (_position, rgba) in enumerate(stops)
            ]
        )
        if np.any(np.diff(positions) <= 0) or positions[0] != 0 or positions[-1] != 1:
            raise ValueError("CMYK gradient stops must have distinct positions between 0 and 1")
        color = np.stack([np.interp(amount, positions, samples[:, c]) for c in range(4)], axis=2)
        color = np.rint(color).astype(layer.native_cmyk.inks.dtype)
        coverage = np.rint(np.interp(amount, positions, samples[:, 4])).astype(np.uint8)
        bounds = QRect(0, 0, width, height)
        return self._commit_local(
            layer,
            bounds,
            color,
            selection_local(self.canvas, layer, bounds, coverage),
            label="CMYK Gradient",
        )

    def invert(self) -> bool:
        layer = self._target()
        if layer is None:
            return False
        height, width = layer.native_cmyk.alpha.shape
        before = layer.native_cmyk.region((0, 0, width, height))
        inks = before.inks.copy()
        maximum = np.iinfo(inks.dtype).max
        coverage = selection_local(
            self.canvas,
            layer,
            QRect(0, 0, width, height),
            np.full((height, width), 255, np.uint8),
        ).astype(np.uint64)
        for channel in self.selected:
            original = before.inks[:, :, channel].astype(np.uint64)
            inks[:, :, channel] = (
                (original * (255 - coverage) + (maximum - original) * coverage + 127) // 255
            ).astype(inks.dtype)
        after = NativeCmykPixels(inks, before.alpha, before.profile)
        return self._submit(layer, (0, 0, width, height), before, after, "Invert CMYK")

    def _target(self, layer_id=None):
        layer = (
            self.canvas._get_layer_by_id(layer_id) if layer_id else self.canvas._get_active_layer()
        )
        if (
            layer is None
            or layer.native_cmyk is None
            or layer.locked
            or self.canvas._mask_edit_flag
        ):
            return None
        return layer

    def _selection_coverage(self, bounds, coverage):
        selection, _ = self.canvas._selection_clip_state()
        if selection is None:
            return coverage
        patch = selection.copy(bounds).convertToFormat(selection.Format.Format_Alpha8)
        rows = np.frombuffer(patch.constBits(), np.uint8).reshape(
            patch.height(), patch.bytesPerLine()
        )
        return ((coverage.astype(np.uint16) * rows[:, : bounds.width()] + 127) // 255).astype(
            np.uint8
        )

    def _commit_local(
        self,
        layer: Any,
        bounds: QRect,
        color: Any,
        coverage: NDArray[Any],
        *,
        erase: bool = False,
        label: str,
        guard_history: bool = False,
        stroke: NativeInkStroke | None = None,
        command: Any = None,
    ) -> bool:
        if not np.any(coverage):
            return False
        rect = bounds.x(), bounds.y(), bounds.width(), bounds.height()
        before = layer.native_cmyk.region(rect)
        if stroke is None:
            after = NativeCmykPixelOperations.paint(
                before, color, coverage, self.selected, erase=erase, alpha_lock=layer.alpha_lock
            )
        else:
            after = stroke.apply(
                command, bounds, before, color, coverage, erase=erase, alpha_lock=layer.alpha_lock
            )
        if np.array_equal(before.inks, after.inks) and np.array_equal(before.alpha, after.alpha):
            return False
        committed = self._submit(layer, rect, before, after, label, guard_history=guard_history)
        if stroke is not None and not committed:
            self.canvas._stroke_coverage = None
        return committed

    def _submit(
        self,
        layer: Any,
        rect: tuple[int, int, int, int],
        before: NativeCmykPixels,
        after: NativeCmykPixels,
        label: str,
        *,
        guard_history: bool = False,
    ) -> bool:
        command = NativeCmykPatchCommand(layer.id, rect, before, after)
        if guard_history:
            return commit_native_raster_command(self.canvas, command, label)
        if not command.apply(self.canvas):
            return False
        self.canvas._record_history_command(label, command)
        return True
