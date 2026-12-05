"""Recover a native split tree when imported CLIP rectangles fit it exactly."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from functools import cache
from itertools import count, pairwise

from loomstroke.core.comic_panels.models import PanelFrameError, Rect, validate_rect

from . import layout_tree as lt
from .layout_geometry_space import SPACE_KEY

_TOLERANCE = 1e-7
_MAX_PANELS = 256
_MAX_DEPTH = 32
_MAX_SEARCH_STATES = 4096


@dataclass(frozen=True, slots=True)
class _Split:
    orientation: lt.Orientation
    weights: tuple[float, ...]
    children: tuple[_Split | int, ...]


def _same(a: float, b: float) -> bool:
    return math.isclose(a, b, abs_tol=_TOLERANCE, rel_tol=0)


def _bounds(rects: tuple[Rect, ...], indices: tuple[int, ...]) -> Rect:
    selected = [rects[index] for index in indices]
    left, top = min(rect[0] for rect in selected), min(rect[1] for rect in selected)
    right = max(x + width for x, _, width, _ in selected)
    bottom = max(y + height for _, y, _, height in selected)
    return left, top, right - left, bottom - top


def _projection(
    rects: tuple[Rect, ...], indices: tuple[int, ...], axis: int
) -> tuple[list[int], list[tuple[int, float]]]:
    """Find all clear cuts across the perpendicular axis via interval sorting."""
    order = sorted(indices, key=lambda index: (rects[index][axis], index))
    end = rects[order[0]][axis] + rects[order[0]][axis + 2]
    cuts = []
    for position, index in enumerate(order[1:], 1):
        rect = rects[index]
        start = rect[axis]
        if start >= end - _TOLERANCE:
            cuts.append((position, max(0.0, start - end)))
        end = max(end, start + rect[axis + 2])
    return order, cuts


def _groups(rects: tuple[Rect, ...], indices: tuple[int, ...], axis: int, gutter: float):
    order, cuts = _projection(rects, indices, axis)
    separators = [0, *(position for position, gap in cuts if _same(gap, gutter)), len(order)]
    return tuple(tuple(sorted(order[start:stop])) for start, stop in pairwise(separators))


def _recover_tree(
    rects: tuple[Rect, ...], indices: tuple[int, ...]
) -> tuple[_Split | int, float] | None:
    if len(indices) == 1:
        return indices[0], lt.DEFAULT_GUTTER_PX
    remaining = _MAX_SEARCH_STATES

    @cache
    def recover(current: tuple[int, ...], gutter: float, depth: int) -> _Split | int | None:
        nonlocal remaining
        if remaining <= 0 or depth > _MAX_DEPTH:
            return None
        remaining -= 1
        if len(current) == 1:
            return current[0]
        outer = _bounds(rects, current)
        for axis, orientation in ((1, "horizontal"), (0, "vertical")):
            groups = _groups(rects, current, axis, gutter)
            if len(groups) < 2:
                continue
            extents = tuple(_bounds(rects, group) for group in groups)
            other = 1 - axis
            if any(
                not _same(extent[other], outer[other])
                or not _same(extent[other + 2], outer[other + 2])
                for extent in extents
            ):
                continue
            weights = tuple(extent[axis + 2] for extent in extents)
            # Layout payload round-trips clamp weights below 0.01.
            if min(weights) < 0.01:
                continue
            children = []
            for group in groups:
                child = recover(group, gutter, depth + 1)
                if child is None:
                    break
                children.append(child)
            else:
                return _Split(orientation, weights, tuple(children))
        return None

    candidates = sorted({gap for axis in (0, 1) for _, gap in _projection(rects, indices, axis)[1]})
    for gutter in candidates:
        if remaining <= 0:
            break
        result = recover(indices, gutter, 0)
        if result is not None:
            return result, gutter
    return None


def recover_clip_layout(rects: tuple[Rect, ...]) -> lt.ComicPageLayout | None:
    """Return native layout for a rectangular partition with one common gap.

    Leaf identities match input order. The layout basis preserves the imported
    panels' outer bounds, which need not reach or be centred on the canvas.
    """
    if not 0 < len(rects) <= _MAX_PANELS:
        return None
    try:
        for rect in rects:
            validate_rect(rect)
    except (PanelFrameError, TypeError, OverflowError):
        return None
    indices = tuple(range(len(rects)))
    outer = _bounds(rects, indices)
    if not all(math.isfinite(value) for value in outer):
        return None
    recovered = _recover_tree(rects, indices)
    if recovered is None:
        return None
    tree, gutter = recovered
    node_numbers = count(1)

    def node(part: _Split | int) -> lt.LayoutNode:
        identifier = f"n{next(node_numbers)}"
        if isinstance(part, int):
            return lt.LayoutNode(identifier, panel_id=f"panel-{part + 1}")
        return lt.LayoutNode(
            identifier,
            orientation=part.orientation,
            weights=part.weights,
            children=tuple(node(child) for child in part.children),
        )

    layout = lt.ComicPageLayout(
        root=node(tree),
        gutter_px=gutter,
        next_panel_number=len(rects) + 1,
        next_node_number=next(node_numbers),
        metadata={
            SPACE_KEY: {
                "version": 1,
                "origin": list(outer[:2]),
                "reference_size": list(outer[2:]),
            }
        },
    )
    derived = lt.compute_panel_rects(layout, *outer[2:])
    if any(
        not all(_same(a, b) for a, b in zip(derived[f"panel-{i}"], rect, strict=True))
        for i, rect in enumerate(rects, 1)
    ):
        return None
    return replace(layout, reading_order=lt.normalized_reading_order(layout, derived))
