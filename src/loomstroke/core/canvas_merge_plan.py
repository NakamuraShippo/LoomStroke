"""The composite of the merge paths in two steps: read the layers, then compute the pixels.

`plan` runs on the GUI thread. It reads every layer once, lets the canvas rasterise vectors
and text, refresh 3D layers and apply the effects a layer owns, and returns steps that hold
only images and numbers. The images are shared copies: a later edit of a layer detaches
the layer's own image and leaves the copy of the step as it was.

`Composite.run` computes the pixels from those steps and reads no layer, so it may run on
another thread. One step still needs the canvas while it runs, a filter layer between its
siblings; a plan that holds one is `gui_only`.

The order of the steps and their arithmetic are those of the wgpu compositor: a layer's own
content, its transform, its mask, then blend mode and opacity, with a clipping run blended
once as a whole.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter

from loomstroke.core import canvas_engine_blend
from loomstroke.core.canvas_blend_service import CanvasBlendService
from loomstroke.core.canvas_layer_query_service import CanvasLayerQueryService
from loomstroke.core.commands import BlendMode
from loomstroke.core.mask_coverage import mask_coverage_alpha8
from loomstroke.core.raster_affine_sampling import sample_affine_region

Extent = tuple[int, int]
Affine = tuple[float, float, float, float, float, float]
Placed = tuple[QImage, tuple[int, int]]

_FORMAT = QImage.Format.Format_ARGB32_Premultiplied


class Halted(Exception):
    """The composite was stopped between two steps."""


def blank(extent: Extent, region: QRect | None = None) -> QImage:
    """A transparent image of the canvas, or of `region` of it."""
    width, height = extent if region is None else (region.width(), region.height())
    image = QImage(width, height, _FORMAT)
    image.fill(Qt.GlobalColor.transparent)
    return image


@dataclass(frozen=True)
class Placement:
    """Where a layer-local image lies: at an offset, or through a transform.

    A transform replaces the offset. `inverse` is `None` for a transform that cannot be
    inverted, which draws nothing.
    """

    at: tuple[int, int] = (0, 0)
    transformed: bool = False
    inverse: Affine | None = None


def place(
    source: QImage, placement: Placement, extent: Extent, region: QRect | None = None
) -> QImage:
    """Draw a layer-local image into canvas space, or into `region` of it.

    A transform is resampled the way the blend shader does, not with
    ``QPainter.setTransform``: Qt and the shader disagree about which destination pixels
    a fractional offset covers. The shader maps each destination pixel centre back through
    the inverse and samples nearest, and so does `sample_affine_region`.
    """
    if placement.transformed:
        if placement.inverse is None:
            return blank(extent, region)
        return sample_affine_region(
            source, placement.inverse, QRect(0, 0, *extent) if region is None else region
        )
    image = blank(extent, region)
    if image.isNull():
        return image
    x, y = (region.x(), region.y()) if region is not None else (0, 0)
    painter = QPainter(image)
    painter.drawImage(placement.at[0] - x, placement.at[1] - y, source)
    painter.end()
    return image


def apply_mask(image: QImage, mask: QImage | None, offset: tuple[int, int] = (0, 0)) -> None:
    """Keep `image` where the canvas-space `mask` reveals it. `offset` is where `image` lies."""
    if image.isNull() or mask is None:
        return
    painter = QPainter(image)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
    painter.drawImage(-offset[0], -offset[1], mask_coverage_alpha8(mask))
    painter.end()


def _offset(region: QRect | None) -> tuple[int, int]:
    return (region.x(), region.y()) if region is not None else (0, 0)


@dataclass(frozen=True)
class Content:
    """The pixels of one layer before blending: its image, where it lies, and its mask."""

    image: QImage
    placement: Placement
    mask: QImage | None
    extent: Extent
    # `image` shares the buffer of the layer's image. This keeps an image that wraps
    # foreign memory alive for as long as the copy is read.
    origin: Any = field(default=None, repr=False, compare=False)

    def whole(self, region: QRect | None = None) -> QImage:
        """The layer on a canvas-sized image, or on `region` of the canvas."""
        image = place(self.image, self.placement, self.extent, region)
        apply_mask(image, self.mask, _offset(region))
        return image

    def placed(self) -> Placed:
        """The layer and where its first pixel lies on the canvas.

        An untransformed image of the canvas format is read where it lies. With a mask it
        is copied, but only where it meets the canvas.
        """
        if self.placement.transformed or self.image.format() != _FORMAT:
            return self.whole(), (0, 0)
        if self.mask is None:
            return self.image, self.placement.at
        extent = QRect(0, 0, *self.extent)
        region = QRect(*self.placement.at, self.image.width(), self.image.height()) & extent
        if region.isEmpty():
            # Nothing of the layer is on the canvas. The canvas is still blended (see the engine).
            return QImage(), (0, 0)
        return self.whole(region), (region.x(), region.y())


@dataclass(frozen=True)
class GroupContent:
    """A group layer: its visible children composited, then its mask."""

    children: Composite
    mask: QImage | None
    origin: Any = field(default=None, repr=False, compare=False)

    def whole(self, region: QRect | None = None) -> QImage:
        image = self.children.run(blank(self.children.extent))
        apply_mask(image, self.mask, _offset(region))
        return image

    def placed(self) -> Placed:
        return self.whole(), (0, 0)


@dataclass(frozen=True)
class Paint:
    """Blend one layer onto the target."""

    content: Content | GroupContent
    blend_mode: Any
    opacity: Any

    def run(self, target: QImage, extent: Extent) -> QImage:
        canvas_engine_blend.blend_placed(
            target, *self.content.placed(), extent, self.blend_mode, self.opacity
        )
        return target


@dataclass(frozen=True)
class Member:
    """A clipped layer: drawn atop the base of its run, inside the base's coverage."""

    content: Content | GroupContent
    blend_mode: BlendMode
    opacity: Any

    def run(self, base: QImage, extent: Extent) -> None:
        if self.blend_mode in (BlendMode.NORMAL, BlendMode.PASS_THROUGH):
            painter = QPainter(base)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
            painter.setOpacity(self.opacity)
            painter.drawImage(0, 0, self.content.whole())
            painter.end()
        else:
            # Blend-mode colour math with the clipping coverage kept: the atop composite
            # of the wgpu compositor is the parity counterpart.
            canvas_engine_blend.blend_atop_placed(
                base, *self.content.placed(), extent, self.blend_mode, self.opacity
            )


@dataclass(frozen=True)
class ClippingRun:
    """A base layer and the layers clipped to it, blended onto the target as one."""

    base: Paint | None
    members: tuple[Member, ...]
    blend_mode: Any

    def run(self, target: QImage, extent: Extent) -> QImage:
        together = blank(extent)
        if self.base is not None:
            self.base.run(together, extent)
        for member in self.members:
            member.run(together, extent)
        canvas_engine_blend.blend(target, together, self.blend_mode, 1.0)
        return target


@dataclass(frozen=True)
class Filter:
    """A filter layer between its siblings: it replaces everything composited so far.

    It calls into the effect pipeline of the canvas, so it runs on the GUI thread.
    """

    apply: Callable[[QImage], QImage]

    def run(self, target: QImage, extent: Extent) -> QImage:
        return self.apply(target)


@dataclass(frozen=True)
class Composite:
    """The steps of one sibling list, bottom layer first."""

    steps: tuple[Paint | ClippingRun | Filter, ...]
    extent: Extent
    gui_only: bool

    def run(self, target: QImage, halted: Callable[[], bool] | None = None) -> QImage:
        """Composite onto `target` and return the outcome (a filter returns a new image).

        `halted` is asked before each step of this list; a true answer raises `Halted`.
        """
        for step in self.steps:
            if halted is not None and halted():
                raise Halted
            target = step.run(target, self.extent)
        return target


def compose(
    composite: Composite, paper: QColor | None = None, halted: Callable[[], bool] | None = None
) -> QImage:
    """Run `composite` on a new canvas: transparent, or filled with the colour of the paper.

    The paper is not a layer. The compositor clears its target to the canvas background
    before it draws, so a stack that blends with what is below it (multiply, overlay,
    screen, difference) lands on another colour over transparency than on screen.
    """
    target = blank(composite.extent)
    if paper is not None:
        painter = QPainter(target)
        painter.fillRect(0, 0, *composite.extent, paper)
        painter.end()
    return composite.run(target, halted)


def _shared(image: QImage | None) -> QImage | None:
    return None if image is None else QImage(image)


def content_of(merge: Any, layer: Any) -> Content | GroupContent | None:
    """Read what `layer` contributes; `None` when it contributes nothing. GUI thread."""
    if not getattr(layer, "visible", True):
        return None
    mask = layer.layer_mask if merge.layer_mask_applies(layer) else None
    if str(getattr(layer, "layer_type", "raster")) == "group":
        children = CanvasLayerQueryService.collect_visible_content_layers(
            getattr(layer, "children", []) or []
        )
        if not children:
            return None
        return GroupContent(plan(merge, children), _shared(mask), origin=mask)
    source = merge.get_filtered_image(layer)
    if source is None:
        return None
    return Content(
        QImage(source),
        merge.placement(layer),
        _shared(mask),
        merge.canvas_extent(),
        origin=(source, mask),
    )


def _needs_gui(content: Content | GroupContent | None) -> bool:
    return isinstance(content, GroupContent) and content.children.gui_only


def plan(merge: Any, visible: Sequence[tuple[int, Any]]) -> Composite:
    """Read one sibling list (`collect_visible_content_layers`) into steps. GUI thread."""
    steps: list[Paint | ClippingRun | Filter] = []
    gui_only = False
    start = 0
    while start < len(visible):
        layer = visible[start][1]
        if layer.layer_type == "effect" and layer.filter_type:

            def apply(image: QImage, layer: Any = layer) -> QImage:
                return merge.apply_filter_to_image(image, layer)  # type: ignore[no-any-return]

            steps.append(Filter(apply))
            gui_only = True
            start += 1
            continue

        end = start + 1
        while end < len(visible) and visible[end][1].clipping:
            end += 1

        content = content_of(merge, layer)
        gui_only = gui_only or _needs_gui(content)
        base = None if content is None else Paint(content, layer.blend_mode, layer.opacity)
        if end == start + 1:
            if base is not None:
                steps.append(base)
        else:
            members = []
            for _, clipped in visible[start + 1 : end]:
                mode = CanvasBlendService.normalize_blend_mode(clipped.blend_mode)
                clipped_content = content_of(merge, clipped)
                gui_only = gui_only or _needs_gui(clipped_content)
                if clipped_content is not None:
                    members.append(Member(clipped_content, mode, clipped.opacity))
            steps.append(ClippingRun(base, tuple(members), layer.blend_mode))
        start = end
    return Composite(tuple(steps), merge.canvas_extent(), gui_only)
