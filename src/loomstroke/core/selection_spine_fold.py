"""Inverse branches of a folded bilinear ribbon cell, in source order."""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np
from numpy.typing import NDArray

CellMap = tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_]]


def folded_cell_maps(
    corners: NDArray[np.float64], x: NDArray[np.float32], y: NDArray[np.float32]
) -> Iterator[CellMap]:
    """Solve p = a + b*u + (c + d*u)*v, retaining both sheets at a fold."""
    a = corners[0]
    b, c = corners[1] - a, corners[3] - a
    d = a - corners[1] + corners[2] - corners[3]
    qx, qy = x.astype(np.float64) - a[0], y.astype(np.float64) - a[1]
    # Eliminate v by taking the cross product with c + d*u.
    aa = b[1] * d[0] - b[0] * d[1]
    bb = qx * d[1] - qy * d[0] - (b[0] * c[1] - b[1] * c[0])
    cc = qx * c[1] - qy * c[0]
    roots: tuple[NDArray[np.float64], ...]
    if abs(aa) <= 1e-13:
        roots = (np.divide(-cc, bb, out=np.full_like(bb, -1), where=np.abs(bb) > 1e-13),)
    else:
        discriminant = bb * bb - 4 * aa * cc
        # A stable quadratic solve also keeps the smaller of two unequal roots.
        q = -0.5 * (bb + np.copysign(np.sqrt(np.maximum(0, discriminant)), bb))
        first = np.where(discriminant >= 0, q / aa, -1)
        second = np.divide(cc, q, out=first.copy(), where=(discriminant >= 0) & (q != 0))
        roots = (np.minimum(first, second), np.maximum(first, second))
    for u in roots:
        cx, cy = c[0] + u * d[0], c[1] + u * d[1]
        rx, ry = qx - u * b[0], qy - u * b[1]
        length2 = cx * cx + cy * cy
        # At a collapsed cross-section all transverse coordinates coincide.
        # Use its midpoint only for the pixel that actually meets that section.
        singular = length2 <= 1e-20
        v = np.divide(rx * cx + ry * cy, length2, out=np.full_like(u, 0.5), where=~singular)
        present = (u >= -1e-6) & (u <= 1.000001) & (v >= -1e-6) & (v <= 1.000001)
        present &= ~singular | (rx * rx + ry * ry <= 1e-16)
        yield u.astype(np.float32), v.astype(np.float32), present
