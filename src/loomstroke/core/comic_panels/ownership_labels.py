"""Exact float64 ownership classification, fused into a bounded tile kernel."""

import numpy as np


def numpy_labels(width, top, bottom, points, owners, corner_radius):
    xs = np.arange(width, dtype=np.float64)[None, :] + 0.5
    ys = np.arange(top, bottom, dtype=np.float64)[:, None] + 0.5
    best = np.full((bottom - top, width), np.inf)
    labels = np.zeros((bottom - top, width), dtype=np.int16)
    for index in range(len(points)):
        a, b = points[index], points[(index + 1) % len(points)]
        dx, dy = b[0] - a[0], b[1] - a[1]
        t = np.clip(((xs - a[0]) * dx + (ys - a[1]) * dy) / (dx * dx + dy * dy), 0, 1)
        distance = (xs - a[0] - t * dx) ** 2 + (ys - a[1] - t * dy) ** 2
        labels[distance < best] = index
        np.minimum(best, distance, out=best)
    for vertex, owner in zip(points, owners, strict=True):
        near = (xs - vertex[0]) ** 2 + (ys - vertex[1]) ** 2 <= corner_radius**2
        labels[near] = owner
    return labels


def _native_labels(width, top, bottom, points, owners, corner_radius):
    """Return the labels from the packaged extension, or None when NumPy has to classify."""
    from ..paint_media.native import native_kernel  # noqa: PLC0415 - imports the stroke engines

    kernel = native_kernel("ownership_labels")
    if kernel is None:
        return None
    # Squared here as numpy_labels squares it: Python's ** is not always the rounded product.
    return kernel(width, top, bottom, points, owners, corner_radius**2)


def ownership_labels(width, top, bottom, points, owners, corner_radius):
    """Classify one tile with the native kernel, which returns the labels of numpy_labels."""
    source = np.ascontiguousarray(points, dtype=np.float64)
    owners = np.ascontiguousarray(owners, dtype=np.int16)
    arguments = (width, top, bottom, source, owners, float(corner_radius))
    labels = _native_labels(*arguments)
    # The extension declines polygons and sizes that it does not take.
    return numpy_labels(*arguments) if labels is None else labels
