"""Levels adjustment live-filter filter."""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from loomstroke.core.command_image_utils import _qimage_to_numpy_view

from . import BaseFilter, FilterParamSchema
from ._photoshop_levels_gamma import photoshop_gamma_lut

_RGB_LEVEL_PREFIXES = ("red_", "green_", "blue_")
_IDENTITY_LEVELS = (0, 255, 1.0, 0, 255)


def _level_values(params: dict[str, Any], prefix: str = "") -> tuple[int, int, float, int, int]:
    return (
        int(params.get(prefix + "in_black", 0)),
        int(params.get(prefix + "in_white", 255)),
        float(params.get(prefix + "gamma", 1.0)),
        int(params.get(prefix + "out_black", 0)),
        int(params.get(prefix + "out_white", 255)),
    )


def has_channel_levels(params: dict[str, Any]) -> bool:
    # PSD stores neutral records for unused channels and cannot distinguish
    # them from channels the user explicitly reset before exporting.
    return any(_level_values(params, prefix) != _IDENTITY_LEVELS for prefix in _RGB_LEVEL_PREFIXES)


def build_channel_levels_lut(params: dict[str, Any]) -> NDArray[np.uint8]:
    """Build RGB tables by applying individual channel levels before the master levels."""
    values = np.arange(256, dtype=np.float64)

    def byte_lut(prefix: str) -> NDArray[np.uint8]:
        output = _evaluate_levels(values, *_level_values(params, prefix), quantize_steps=True)
        return np.floor(output + 0.5).astype(np.uint8)

    master = byte_lut("")
    return np.column_stack([master[byte_lut(prefix)] for prefix in _RGB_LEVEL_PREFIXES])


def _evaluate_levels(
    values: NDArray[np.float64],
    in_black: int,
    in_white: int,
    gamma: float,
    out_black: int,
    out_white: int,
    *,
    quantize_steps: bool = False,
) -> NDArray[np.float64]:
    in_black = max(0, min(254, in_black))
    in_white = max(in_black + 1, min(255, in_white))
    gamma = max(0.01, min(9.99, gamma))
    out_black = max(0, min(255, out_black))
    out_white = max(0, min(255, out_white))
    normalized = np.clip((values - in_black) / (in_white - in_black), 0.0, 1.0)
    if quantize_steps and gamma != 1.0:
        indices = np.floor(normalized * 255.0 + 0.5).astype(np.uint8)
        corrected = photoshop_gamma_lut(gamma)[indices] / 255.0
    else:
        # With identity gamma, Photoshop rounds only the final range remapping.
        corrected = np.power(normalized, 1.0 / gamma)
    return np.clip(out_black + corrected * (out_white - out_black), 0, 255)


class LevelsFilter(BaseFilter):
    """Levels adjustment (input black/white point, gamma, output range)."""

    def name(self) -> str:
        return "Levels"

    def category(self) -> str:
        return "adjustment"

    def param_schema(self) -> list[FilterParamSchema]:
        return [
            FilterParamSchema(
                key="in_black",
                label="Input Black",
                param_type="int",
                default=0,
                min_val=0,
                max_val=255,
                step=1,
            ),
            FilterParamSchema(
                key="in_white",
                label="Input White",
                param_type="int",
                default=255,
                min_val=0,
                max_val=255,
                step=1,
            ),
            FilterParamSchema(
                key="gamma",
                label="Gamma",
                param_type="float",
                default=1.0,
                min_val=0.01,
                max_val=9.99,
                step=0.01,
            ),
            FilterParamSchema(
                key="out_black",
                label="Output Black",
                param_type="int",
                default=0,
                min_val=0,
                max_val=255,
                step=1,
            ),
            FilterParamSchema(
                key="out_white",
                label="Output White",
                param_type="int",
                default=255,
                min_val=0,
                max_val=255,
                step=1,
            ),
        ]

    def apply(
        self,
        source: QImage,
        params: dict[str, Any],
        mask: QImage | None = None,
    ) -> QImage:
        if has_channel_levels(params):
            return self._apply_channel_levels(source, params, mask)
        levels = _level_values(params)

        src = source.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        w, h = src.width(), src.height()
        if w == 0 or h == 0:
            return src.copy()

        byte_count = src.bytesPerLine() * h
        buf = src.bits()
        if hasattr(buf, "setsize"):
            buf.setsize(byte_count)
        arr = (
            np.frombuffer(buf, dtype=np.uint8, count=byte_count)
            .reshape(h, src.bytesPerLine())[:, : w * 4]
            .reshape(h, w, 4)
            .copy()
        )

        # Build LUT (256 entries)
        lut = self._build_lut(*levels)

        # Apply LUT to straight (un-premultiplied) RGB, then re-premultiply.
        # Channel order in memory (BGRA): B=0, G=1, R=2, A=3
        alpha = arr[:, :, 3].astype(np.float32)
        has_alpha = alpha > 0.0
        adjusted = arr.copy()

        # Un-premultiply: straight = premul / alpha  (skip where alpha == 0)
        straight = np.zeros_like(arr[:, :, :3], dtype=np.float32)
        for ch in range(3):
            np.divide(
                arr[:, :, ch].astype(np.float32) * 255.0,
                alpha,
                out=straight[:, :, ch],
                where=has_alpha,
            )
        straight = np.clip(straight, 0, 255).astype(np.uint8)

        # Apply LUT to straight RGB
        for ch in range(3):
            straight[:, :, ch] = lut[straight[:, :, ch]]

        # Re-premultiply: premul = straight * alpha / 255
        for ch in range(3):
            adjusted[:, :, ch] = np.where(
                has_alpha,
                (straight[:, :, ch].astype(np.float32) * alpha / 255.0 + 0.5).astype(np.uint8),
                np.uint8(0),
            )

        if mask is not None:
            adjusted = self._apply_mask(arr, adjusted, mask, w, h)

        result = QImage(adjusted.data, w, h, w * 4, QImage.Format.Format_ARGB32_Premultiplied)
        return result.copy()

    @staticmethod
    def _build_lut(
        in_black: int,
        in_white: int,
        gamma: float,
        out_black: int,
        out_white: int,
    ) -> NDArray[Any]:
        """Build a 256-entry uint8 lookup table for levels adjustment."""
        values = np.arange(256, dtype=np.float64)
        return _evaluate_levels(values, in_black, in_white, gamma, out_black, out_white).astype(
            np.uint8
        )

    def _apply_channel_levels(
        self, source: QImage, params: dict[str, Any], mask: QImage | None
    ) -> QImage:
        straight = source.convertToFormat(QImage.Format.Format_RGBA8888)
        premultiplied = QImage.Format.Format_ARGB32_Premultiplied
        if straight.isNull():
            return straight.convertToFormat(premultiplied)
        pixels = _qimage_to_numpy_view(straight)
        assert pixels is not None
        lut = build_channel_levels_lut(params)
        for channel in range(3):
            pixels[..., channel] = lut[pixels[..., channel], channel]
        adjusted = straight.convertToFormat(premultiplied)
        if mask is None:
            return adjusted
        original = source.convertToFormat(premultiplied)
        original_pixels = _qimage_to_numpy_view(original)
        adjusted_pixels = _qimage_to_numpy_view(adjusted)
        assert original_pixels is not None and adjusted_pixels is not None
        width, height = adjusted.width(), adjusted.height()
        blended = self._apply_mask(original_pixels, adjusted_pixels, mask, width, height)
        return QImage(blended.data, width, height, width * 4, premultiplied).copy()

    @staticmethod
    def _apply_mask(
        original: NDArray[Any],
        adjusted: NDArray[Any],
        mask: QImage,
        w: int,
        h: int,
    ) -> NDArray[Any]:
        scaled_mask = mask.scaled(w, h, Qt.AspectRatioMode.IgnoreAspectRatio).convertToFormat(
            QImage.Format.Format_Grayscale8
        )
        bc = scaled_mask.bytesPerLine() * scaled_mask.height()
        b = scaled_mask.bits()
        if hasattr(b, "setsize"):
            b.setsize(bc)
        mask_arr = (
            np.frombuffer(b, dtype=np.uint8, count=bc)
            .reshape(h, scaled_mask.bytesPerLine())[:, :w]
            .copy()
            .astype(np.float32)
            / 255.0
        )
        mask_3d = mask_arr[:, :, np.newaxis]
        blended = (
            original.astype(np.float32) * (1.0 - mask_3d) + adjusted.astype(np.float32) * mask_3d
        )
        return np.clip(blended, 0, 255).astype(np.uint8)


LevelsEffect = LevelsFilter  # Legacy class import compatibility.
BaseEffect = BaseFilter
EffectParamSchema = FilterParamSchema
