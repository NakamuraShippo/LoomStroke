"""Document-space inverse maps between a straight strip and an open annulus."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from .selection_inverse_warp import Bounds


@dataclass(frozen=True)
class PolarWarp:
    source_bounds: Bounds
    strip_bounds: Bounds
    center: tuple[float, float]
    inner_radius: float
    outer_radius: float
    start_degrees: float = 0.0
    sweep_degrees: float = 360.0
    vertical: bool = False
    unwrap: bool = False

    @classmethod
    def from_bounds(
        cls, bounds: Bounds, *, unwrap: bool = False, vertical: bool = False
    ) -> PolarWarp:
        x, y, w, h = bounds
        cx, cy = x + w / 2, y + h / 2
        if unwrap:
            outer = min(w, h) / 2
            inner = outer / 2
            length = max(1, round(math.pi * (inner + outer)))
            depth = max(1, round(outer - inner))
            sw, sh = (depth, length) if vertical else (length, depth)
            strip = round(cx - sw / 2), round(cy - sh / 2), sw, sh
        else:
            length, depth = (h, w) if vertical else (w, h)
            inner = max(0.5, length / math.tau - depth / 2)
            outer = inner + depth
            strip = bounds
        return cls(bounds, strip, (cx, cy), inner, outer, vertical=vertical, unwrap=unwrap)

    @property
    def valid(self) -> bool:
        return (
            all(
                math.isfinite(v)
                for v in (
                    *self.center,
                    self.inner_radius,
                    self.outer_radius,
                    self.start_degrees,
                    self.sweep_degrees,
                )
            )
            and 0 < self.inner_radius < self.outer_radius
            and 0 < self.sweep_degrees <= 360
            and min(*self.source_bounds[2:], *self.strip_bounds[2:]) > 0
        )

    @property
    def periodic_axis(self) -> str | None:
        if not self.unwrap and self.sweep_degrees == 360:
            return "y" if self.vertical else "x"
        return None

    def _sampling_extent(self) -> tuple[float, float, float, float]:
        """Include the half source pixel where bilinear filtering touches an open edge."""
        w, h = self.source_bounds[2:]
        length, depth = (h, w) if self.vertical else (w, h)
        radial = (self.outer_radius - self.inner_radius) / (2 * depth)
        angular = min(self.sweep_degrees / (2 * length), (360 - self.sweep_degrees) / 2)
        start = self.start_degrees % 360
        return (
            max(0, self.inner_radius - radial),
            self.outer_radius + radial,
            start - angular,
            start + self.sweep_degrees + angular,
        )

    @property
    def bounds(self) -> Bounds:
        if self.unwrap:
            return self.strip_bounds
        cx, cy = self.center
        inner, outer, start, end = self._sampling_extent()
        if end - start >= 360:
            x0, y0 = math.floor(cx - outer), math.floor(cy - outer)
            x1, y1 = math.ceil(cx + outer), math.ceil(cy + outer)
        else:
            angles = [start, end, *range(90 * math.ceil(start / 90), math.ceil(end), 90)]
            points = [
                (cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a)))
                for a in angles
                for r in (inner, outer)
            ]
            x, y = zip(*points, strict=True)
            x0, y0, x1, y1 = (
                math.floor(min(x)),
                math.floor(min(y)),
                math.ceil(max(x)),
                math.ceil(max(y)),
            )
        return x0, y0, x1 - x0, y1 - y0

    def inverse_map(
        self, bounds: Bounds
    ) -> tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_]]:
        left, top, width, height = bounds
        x = np.arange(width, dtype=np.float64)[None, :] + left + 0.5
        y = np.arange(height, dtype=np.float64)[:, None] + top + 0.5
        cx, cy = self.center
        start = math.radians(self.start_degrees % 360)
        sweep = math.radians(self.sweep_degrees)
        thickness = self.outer_radius - self.inner_radius
        sx, sy, sw, sh = self.source_bounds
        if self.unwrap:
            left, top, width, height = self.strip_bounds
            a, b = (x - left) / width, (y - top) / height
            u, v = (b, 1 - a) if self.vertical else (a, b)
            angle = start + u * sweep
            radius = self.outer_radius - v * thickness
            mx = (cx - sx - 0.5) + radius * np.cos(angle)
            my = (cy - sy - 0.5) + radius * np.sin(angle)
            inside = (a >= 0) & (a <= 1) & (b >= 0) & (b <= 1)
        else:
            dx, dy = x - cx, y - cy
            angle = np.mod(np.arctan2(dy, dx) - start, math.tau)
            if self.sweep_degrees < 360:
                # In the gap between cuts, sample the nearer open end against zero.
                angle = np.where(angle > (sweep + math.tau) / 2, angle - math.tau, angle)
            # Values farther than one source pixel beyond a cut have zero weight.
            # Clamp before converting to pixel indices for very narrow sectors.
            u = np.clip(angle / sweep, -1, 2)
            radius = np.hypot(dx, dy)
            v = (self.outer_radius - radius) / thickness
            inner, outer, _, _ = self._sampling_extent()
            inside = (radius > 0) & (radius >= inner) & (radius <= outer)
            a, b = (1 - v, u) if self.vertical else (u, v)
            mx, my = a * sw - 0.5, b * sh - 0.5
        mx = np.clip(mx, -2, sw + 1)
        my = np.clip(my, -2, sh + 1)
        return mx.astype(np.float32), my.astype(np.float32), inside
