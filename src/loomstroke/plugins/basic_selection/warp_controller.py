"""Selection-session controls and generation-checked publication of raster warps."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING

import numpy as np
from PySide6.QtCore import QObject, Qt, QThreadPool, Slot

from loomstroke.core.command_layer_access import _layer_allows_edit
from loomstroke.core.commands import (
    UpdateSelectionMaskCommand,
    _is_qimage_layer,
    _resolve_target_layer,
)
from loomstroke.core.depth_surface import (
    DepthSurfaceField,
    get_default_depth_source,
    get_layer_depth_link,
    set_default_depth_source,
)
from loomstroke.core.events import Events
from loomstroke.core.geometry import Affine2D
from loomstroke.core.raster_edit_geometry import RasterEditGeometry
from loomstroke.core.selection_cage import Cage, parse_cage_mapping
from loomstroke.core.selection_clipboard import SelectionPayload
from loomstroke.core.selection_depth_wrap import DepthWrap
from loomstroke.core.selection_polar import PolarWarp
from loomstroke.core.selection_projective import read_selection_pixels
from loomstroke.core.selection_spine import Spine, straight_spine
from loomstroke.core.transform_resample import prepare_gpu_resampling
from loomstroke.core.transform_resample_kernel import ResampleKernel
from loomstroke.ui.translations import translated_literal_domain

from ..common.page_context import page_context
from .depth_wrap_draft_history import DepthWrapDraftHistory, DepthWrapStep
from .depth_wrap_source import resolve_depth_wrap_field
from .projective_gpu_display import create_gpu_display
from .projective_preview import publish_warped_selection, update_preview_mask
from .selection_layer_preview import SelectionLayerFrame, SelectionLayerPreview
from .surface_gpu_display import SurfaceGpuDisplay
from .warp_gpu_display import CageGpuDisplay
from .warp_handles import (
    WarpShape,
    dragged_shape,
    placed_cage,
    placed_spine,
    unchanged_mapping,
    warp_handles,
)
from .warp_preview_worker import WarpPreviewWorker, warm_cage_kernel

if TYPE_CHECKING:
    from .rect_tool import BasicSelectionRectTool

logger = logging.getLogger(__name__)
WARP_MODES = {"ribbon", "polar_wrap", "polar_unwrap", "cage", "depth_wrap"}
# Modes whose drag positions the GPU can draw; a depth wrap samples on the CPU.
_GPU_DISPLAYS = {
    "cage": CageGpuDisplay,
    "ribbon": SurfaceGpuDisplay,
    "polar_wrap": SurfaceGpuDisplay,
    "polar_unwrap": SurfaceGpuDisplay,
}
_POSITION_ERRORS = {
    "cage": (
        "Cage Warp requires an RGB raster layer at integer coordinates, "
        "with no rotation or scaling."
    ),
    "depth_wrap": (
        "Depth Wrap requires an RGB raster layer at integer coordinates, "
        "with no rotation or scaling."
    ),
}


def _ts(text: str) -> str:
    return translated_literal_domain("BasicSelectionRectTool", text, use_fallback=True)


def _source_state(layer):
    if not _is_qimage_layer(layer) or not _layer_allows_edit(layer):
        return None
    return (
        id(layer),
        layer.id,
        layer.image.cacheKey(),
        layer.offset_x,
        layer.offset_y,
        layer.transform,
        getattr(layer, "_preview_transform", None),
    )


def _depth_source_page(host):
    context = page_context(host)
    return context if context is not None else id(host.canvas)


class WarpController(QObject):
    def __init__(self, tool: BasicSelectionRectTool) -> None:
        super().__init__()
        self.tool = tool
        self.shape: WarpShape | None = None
        self.drag_origin: WarpShape | None = None
        self.geometry = None
        self.result = None
        # The kernel that sampled ``result``; a commit needs the tool's commit kernel.
        self._result_kernel = ResampleKernel.BILINEAR
        self.failed = False
        self._warned = False
        self._warned_cages: set[Cage] = set()
        self._commit = False
        self._generation = 0
        self._worker: WarpPreviewWorker | None = None
        self._worker_drag = None
        self._display: SelectionLayerPreview | None = None
        # While set, cage drags are drawn by wgpu and only the release samples on the CPU.
        self._gpu: CageGpuDisplay | None = None
        # The GPU display has cut its base: an unchanged shape is drawn by it too.
        self._gpu_prepared = False
        self._canvas = None
        self._page = None
        self._source_state = None
        self._identity: Spine | None = None
        self._depth_source_id: str | None = None
        self._depth_source_page = None
        self._depth_draft_history = DepthWrapDraftHistory()
        self._page_events = None
        self._page_token = None
        self._page_handler = self._on_depth_page_changed

    def bind(self, host) -> None:
        self.unbind()
        events = getattr(host, "events", None)
        subscribe = getattr(events, "on", None)
        if callable(subscribe):
            self._page_events = events
            self._page_token = subscribe(Events.ACTIVE_PAGE_CHANGED, self._page_handler)

    def unbind(self) -> None:
        if self._page_events is not None and self._page_token is not None:
            self._page_events.off(Events.ACTIVE_PAGE_CHANGED, self._page_token)
        self._page_events = self._page_token = None

    def _on_depth_page_changed(self, _payload) -> None:
        if self.depth_active and not self.same_page():
            self.tool._cancel_transform_session()

    @property
    def active(self) -> bool:
        return self.shape is not None

    @property
    def depth_active(self) -> bool:
        return isinstance(self.shape, DepthWrap)

    @property
    def identity(self) -> bool:
        if self.tool._transform_duplicate_latched:
            return False
        if isinstance(self.shape, (Cage, DepthWrap)):
            return self.shape.identity
        return (
            isinstance(self.shape, Spine)
            and self._identity is not None
            and unchanged_mapping(self.shape, self._identity)
        )

    @property
    def stretch(self) -> float | None:
        if self.identity:
            return 1.0
        return getattr(self.geometry, "stretch", None)

    def _notify(self, text: str) -> None:
        self.tool._notify_message(_ts(text))

    def same_page(self) -> bool:
        host = self.tool.host_api
        return host is not None and host.canvas is self._canvas and page_context(host) == self._page

    def _context_valid(self) -> bool:
        return (
            self.same_page()
            and self._display is not None
            and _source_state(_resolve_target_layer(self._canvas, None)) == self._source_state
        )

    def _start_error(self, layer, mode: str) -> str | None:
        tool = self.tool
        matrix = tool._transform_matrix
        incompatible_affine = (
            matrix is not None
            and mode not in {"ribbon", "cage"}
            and matrix != Affine2D.translation(matrix.tx, matrix.ty)
        )
        if (
            self.active
            or incompatible_affine
            or tool._transform_quad is not None
            or tool._transform_mesh is not None
            or tool._liquify.active
            or tool._layer_transform.active
        ):
            return "Apply the current transform before changing mode."
        if (
            tool._is_vector_mode()
            or not _is_qimage_layer(layer)
            or getattr(layer, "native_cmyk", None) is not None
            or getattr(layer, "layer_type", "raster") != "raster"
        ):
            return "This transform requires an RGB raster selection."
        if not _layer_allows_edit(layer):
            return "Unable to apply selection."
        try:
            placement = RasterEditGeometry.capture(layer).mapping
        except ValueError:
            placement = None
        if placement != Affine2D.translation(layer.offset_x, layer.offset_y):
            return _POSITION_ERRORS.get(
                mode,
                "Ribbon and polar warps require an RGB raster layer at integer coordinates, "
                "with no rotation or scaling.",
            )
        return None

    def begin(self, mode: str) -> None:
        tool = self.tool
        host = tool.host_api
        if host is None or (self.active and mode == tool._transform_mode_override):
            return
        layer = _resolve_target_layer(host.canvas, None)
        if (
            tool._transform_active
            and tool._transform_payload is not None
            and (tool._transform_payload.source_layer_id != getattr(layer, "id", None))
        ):
            self._notify("Apply the current transform before changing mode.")
            return
        error = self._start_error(layer, mode)
        if error is not None:
            self._notify(error)
            return
        try:
            depth_field = self._depth_field_for(host, layer) if mode == "depth_wrap" else None
        except ValueError as reason:
            self._notify(str(reason))
            return
        if tool._transform_cut_command is not None and not tool._restore_preview_cut():
            return
        # A detached layer frame composes the cut and paste together. Keeping the
        # source intact also makes an identity edit exact for fractional masks.
        if not tool._ensure_transform_session(preview=False, cut=False):
            return
        payload, matrix = tool._transform_payload, tool._transform_matrix
        assert payload is not None and matrix is not None
        self._canvas = host.canvas
        self._page = page_context(host)
        self._display = SelectionLayerPreview(SelectionLayerFrame.capture(layer))
        self._source_state = _source_state(layer)
        if tool._transform_mask_mode == "binary":
            with read_selection_pixels(payload, premultiplied=True) as (_, mask):
                if mask is not None and np.any((mask != 0) & (mask != 255)):
                    tool._transform_mask_mode = "soft"
        factory = _GPU_DISPLAYS.get(mode)
        original = self._display.original
        self._gpu = (
            None if factory is None else create_gpu_display(tool, self._canvas, original, factory)
        )
        self._display.publish(self._canvas, self._display.original)
        self._gpu_prepared = False
        tool._transform_mode_override = mode
        self._start_shape(mode, payload, matrix, depth_field)
        self._prepare_gpu()

    def _prepare_gpu(self) -> None:
        """Cut the base and seed the outline now rather than on the first drag move."""
        prepare_gpu_resampling(self.tool._commit_kernel())
        gpu, shape = self._gpu, self.shape
        if gpu is None or shape is None or not gpu.draws(shape):
            return
        try:
            gpu.prepare(shape, duplicate=self.tool._transform_duplicate_latched)
        except RuntimeError:
            logger.warning("GPU warp preview failed; using CPU frames", exc_info=True)
            self._gpu = None
            return
        gpu.outline(shape)
        self._gpu_prepared = True
        if self.identity:
            # Upload the inputs with the mode, not on the first drag move.
            self._show_identity()

    def _start_shape(
        self,
        mode: str,
        payload: SelectionPayload,
        matrix: Affine2D,
        depth_field: DepthSurfaceField | None,
    ) -> None:
        if mode == "ribbon":
            self._start_ribbon()
        elif mode == "cage":
            warm_cage_kernel()
            mapping = parse_cage_mapping(self.tool.settings.cage_mapping)
            self._set_shape(replace(placed_cage(payload.bounds, matrix), mapping=mapping))
        elif depth_field is not None:
            self._start_depth_wrap(depth_field, payload, matrix)
        else:
            x, y, w, h = payload.bounds
            polar = PolarWarp.from_bounds(
                payload.bounds,
                unwrap=mode == "polar_unwrap",
                vertical=mode == "polar_wrap" and h > w,
            )
            if polar.unwrap:
                sx, sy, sw, sh = polar.strip_bounds
                polar = replace(
                    polar,
                    strip_bounds=(round(sx + matrix.tx - x), round(sy + matrix.ty - y), sw, sh),
                )
            else:
                cx, cy = polar.center
                polar = replace(polar, center=(cx + matrix.tx - x, cy + matrix.ty - y))
            self._set_shape(polar)

    def _depth_field_for(self, host, layer) -> DepthSurfaceField:
        linked = get_layer_depth_link(host.canvas, getattr(layer, "id", None))
        if linked is not None:
            return resolve_depth_wrap_field(host.canvas, linked, layer)
        source_id = self._depth_source_id
        if source_id is not None and self._depth_source_page != _depth_source_page(host):
            if get_default_depth_source(host.canvas) is None:
                raise ValueError("The height layer is not on this page.")
            source_id = None
        return resolve_depth_wrap_field(host.canvas, source_id, layer)

    def _start_depth_wrap(
        self, field: DepthSurfaceField, payload: SelectionPayload, matrix: Affine2D
    ) -> None:
        x, y, _, _ = payload.bounds
        settings = self.tool.settings
        shape = DepthWrap.initial(
            payload.bounds,
            field,
            translation=(matrix.tx - x, matrix.ty - y),
            strength=settings.depth_wrap_strength,
            perspective=settings.depth_wrap_perspective,
            clip_zero=settings.depth_wrap_clip_zero,
            tile=settings.depth_wrap_tile,
        )
        self._set_shape(shape)
        self._record_depth_step()

    def _start_ribbon(self, vertical: bool | None = None) -> None:
        payload, matrix = self.tool._transform_payload, self.tool._transform_matrix
        assert payload is not None and matrix is not None
        self._identity = straight_spine(payload.bounds, vertical)
        self._set_shape(placed_spine(payload.bounds, matrix, vertical))

    def rotate_axis(self) -> None:
        if isinstance(self.shape, Spine):
            self._start_ribbon(not self.shape.vertical)

    def set_depth_source(self) -> None:
        host = self.tool.host_api
        layer = _resolve_target_layer(host.canvas, None) if host is not None else None
        if layer is None:
            self._notify("Choose a layer to use as the depth source.")
            return
        self._depth_source_id = layer.id
        self._depth_source_page = _depth_source_page(host)
        set_default_depth_source(host.canvas, layer.id)
        self._notify("Depth source set to the active layer.")

    def set_cage_mapping(self, value) -> None:
        mapping = parse_cage_mapping(value)
        self.tool.settings.cage_mapping = mapping.value
        if isinstance(self.shape, Cage) and self.shape.mapping != mapping:
            if self.tool._transform_drag is not None:
                self.tool._finish_transform_drag()
            self._set_shape(replace(self.shape, mapping=mapping))

    def set_depth_wrap_strength(self, value: int) -> None:
        strength = max(0, min(500, int(value)))
        self.tool.settings.depth_wrap_strength = strength
        if isinstance(self.shape, DepthWrap) and self.shape.strength != strength:
            self._change_depth_draft(replace(self.shape, strength=strength))

    def set_depth_wrap_perspective(self, value: int) -> None:
        perspective = max(0, min(100, int(value)))
        self.tool.settings.depth_wrap_perspective = perspective
        if isinstance(self.shape, DepthWrap) and self.shape.perspective != perspective:
            self._change_depth_draft(replace(self.shape, perspective=perspective))

    def set_depth_wrap_clip_zero(self, value: bool) -> None:
        clip_zero = bool(value)
        self.tool.settings.depth_wrap_clip_zero = clip_zero
        if isinstance(self.shape, DepthWrap) and self.shape.clip_zero != clip_zero:
            self._change_depth_draft(replace(self.shape, clip_zero=clip_zero))

    def set_depth_wrap_tile(self, value: bool) -> None:
        tile = bool(value)
        self.tool.settings.depth_wrap_tile = tile
        if isinstance(self.shape, DepthWrap) and self.shape.tile != tile:
            self._change_depth_draft(replace(self.shape, tile=tile))

    def toggle_depth_wrap_clip_zero(self) -> None:
        new_value = not self.tool.settings.depth_wrap_clip_zero
        self.set_depth_wrap_clip_zero(new_value)
        self._sync_setting("depth_wrap_clip_zero", new_value)

    def toggle_depth_wrap_tile(self) -> None:
        new_value = not self.tool.settings.depth_wrap_tile
        self.set_depth_wrap_tile(new_value)
        self._sync_setting("depth_wrap_tile", new_value)

    def _change_depth_draft(self, shape: DepthWrap) -> None:
        if self.tool._transform_drag is not None:
            self.tool._finish_transform_drag()
        self._set_shape(shape)
        self._record_depth_step()

    def finish_drag(self) -> None:
        self.drag_origin = None
        self._record_depth_step()
        if (self._gpu is not None and self.result is None) or self._stale_result():
            # GPU frames, or a sample taken during the drag, showed the released shape;
            # sample it with the commit kernel. A running sample does so when it ends.
            self._launch()

    def _stale_result(self) -> bool:
        return (
            self.result is not None
            and self.tool._transform_drag is None
            and self._result_kernel is not self.tool._commit_kernel()
        )

    def _record_depth_step(self) -> None:
        if isinstance(self.shape, DepthWrap):
            self._depth_draft_history.record(
                DepthWrapStep(self.shape, self.tool._transform_duplicate_latched)
            )
            self._refresh_tool_history()

    def can_step_depth_draft(self, delta: int) -> bool:
        return (
            self.depth_active
            and self.tool._transform_drag is None
            and self._depth_draft_history.can_step(delta)
        )

    def step_depth_draft(self, delta: int) -> bool:
        if not self.can_step_depth_draft(delta):
            return False
        if not self._context_valid():
            self.tool._cancel_transform_session()
            return True
        step = self._depth_draft_history.step(delta)
        assert step is not None
        self.tool._transform_duplicate_latched = step.duplicate
        settings = self.tool.settings
        for key, value in (
            ("depth_wrap_strength", step.shape.strength),
            ("depth_wrap_perspective", step.shape.perspective),
            ("depth_wrap_clip_zero", step.shape.clip_zero),
            ("depth_wrap_tile", step.shape.tile),
        ):
            if getattr(settings, key) != value:
                setattr(settings, key, value)
                self._sync_setting(key, value)
        self._set_shape(step.shape)
        self._refresh_tool_history()
        return True

    def _tool_manager(self):
        return getattr(self.tool.host_api, "_tool_manager", None)

    def _sync_setting(self, key: str, value) -> None:
        sync = getattr(self._tool_manager(), "sync_tool_setting", None)
        if callable(sync):
            sync(self.tool.descriptor().id, key, value)

    def _refresh_tool_history(self) -> None:
        refresh = getattr(self._tool_manager(), "refresh_tool_history_state", None)
        if callable(refresh):
            refresh()

    def handles(self):
        return warp_handles(self.shape) if self.shape is not None else {}

    def drag(self, handle: str, dx: float, dy: float) -> None:
        if self.drag_origin is not None:
            shape = dragged_shape(self.drag_origin, handle, dx, dy)
            if shape != self.shape:
                self._set_shape(shape)

    def _set_shape(self, shape: WarpShape) -> None:
        self.shape = shape
        self.refresh()

    def refresh(self) -> None:
        self._generation += 1
        self._commit = self.failed = False
        self.result = self.geometry = None
        if not self._context_valid():
            self.tool._cancel_transform_session()
            return
        if self.identity:
            self._warned = False
            self._show_identity()
            self.tool._restore_transform_base_selection()
        elif isinstance(self.shape, Cage) and not self.shape.valid:
            self.failed = True
            self._warn_cage(self.shape, "Cage edges must not cross or collapse.")
        elif self._show_gpu() and self.tool._transform_drag is not None:
            # The shader already shows this shape. Sample it once the drag ends.
            self.tool._selection_overlay.refresh()
            return
        self._launch()
        self.tool._selection_overlay.refresh()

    def _show_identity(self) -> None:
        """Show the unchanged shape: drawn by the GPU display once it is prepared.

        Drawing it there from the start of the mode moves the uploads of the layer and
        the selection, and their release, out of the first drag frame (as the affine
        display does). Without a prepared GPU display, the original pixels show.
        """
        frame = None
        gpu, shape = self._gpu, self.shape
        if self._gpu_prepared and gpu is not None and shape is not None and gpu.draws(shape):
            try:
                frame = gpu.frame(shape, duplicate=self.tool._transform_duplicate_latched)
            except RuntimeError:
                logger.warning("GPU warp preview failed; using CPU frames", exc_info=True)
                self._gpu = None
        self._display.outline = None
        self._display.publish(self._canvas, self._display.original if frame is None else frame)
        if frame is not None:
            self.tool._recompose_canvas()

    def _show_gpu(self) -> bool:
        gpu, shape = self._gpu, self.shape
        if gpu is None or shape is None or self._display is None or not gpu.draws(shape):
            return False
        try:
            frame = gpu.frame(shape, duplicate=self.tool._transform_duplicate_latched)
        except RuntimeError:
            logger.warning("GPU warp preview failed; using CPU frames", exc_info=True)
            self._gpu = None
            return False
        if frame is None:
            # A cage beyond the sampler's limits keeps the last frame on screen.
            return True
        self._display.publish(self._canvas, frame)
        self._display.outline = gpu.outline(shape)
        self.tool._recompose_canvas()
        return True

    def _launch(self) -> None:
        if self._worker is not None or self.shape is None or self._display is None:
            return
        identity = self.identity
        if (isinstance(self.shape, (Cage, DepthWrap)) and identity) or (
            isinstance(self.shape, Cage) and self.failed
        ):
            return
        if identity and self.shape == self._identity:
            return
        payload = self.tool._transform_payload
        assert payload is not None
        worker = WarpPreviewWorker(
            self._generation,
            self.shape,
            self._display.original,
            payload,
            UpdateSelectionMaskCommand._canvas_size(self._canvas),
            self.tool._transform_mask_mode,
            self.tool._transform_duplicate_latched,
            guides_only=identity,
            # A shape the GPU does not draw, such as a folded ribbon, composes on the CPU.
            compose=self._gpu is None or not self._gpu.draws(self.shape),
            kernel=self.tool._sampling_kernel(),
        )
        self._worker = worker
        self._worker_drag = self.tool._transform_drag
        worker.signals.fold_warning.connect(self._fold_warning, Qt.ConnectionType.QueuedConnection)
        worker.signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(worker)

    @Slot(int, object)
    def _fold_warning(self, generation, geometry) -> None:
        if generation != self._generation or not self._context_valid():
            return
        self.geometry = geometry
        if isinstance(self.shape, Cage):
            self._warn_cage(
                self.shape,
                "The cage reads outside the original rectangle, folds, "
                "or compresses part of the selection.",
            )
        else:
            if not self._warned:
                self._notify("The ribbon folds or overlaps itself.")
            self._warned = True
        self.tool._selection_overlay.refresh()

    def _warn_cage(self, shape: Cage, text: str) -> None:
        if shape not in self._warned_cages:
            self._warned_cages.add(shape)
            self._notify(text)

    def _report_failure(self, error) -> None:
        self._commit = False
        self.failed = True
        if error:
            logger.warning("Selection warp failed: %s", error)
        if getattr(self.geometry, "unsolved", False):
            self._warn_cage(
                self.shape,
                "The fold-free map cannot reach this cage. "
                "Ease the cage, or set Cage Mapping to Mean Value.",
            )
        else:
            self._notify("Unable to apply selection.")
        self.tool._selection_overlay.refresh()

    @Slot(object, object)
    def _finished(self, result, error) -> None:
        worker, self._worker = self._worker, None
        gesture, self._worker_drag = self._worker_drag, None
        if not self.active or self._display is None or worker is None:
            return
        if not self._context_valid():
            self.tool._cancel_transform_session()
            return
        if worker.generation != self._generation:
            if self._gpu is not None and not worker.compose:
                # GPU frames show the drag; sample only the shape it ends on.
                if self.tool._transform_drag is None:
                    self._launch()
                return
            if (
                not self.identity
                and not self.failed
                and gesture is not None
                and self.tool._transform_drag is gesture
                and worker.source is self._display.original
                and worker.duplicate == self.tool._transform_duplicate_latched
                and result is not None
            ):
                self._publish(result, worker)
            self._launch()
            return
        self.geometry = worker.geometry
        if not getattr(self.geometry, "invalid_segments", ()):
            self._warned = False
        if worker.guides_only:
            return
        if result is None:
            self._report_failure(error)
            return
        self.result, self._result_kernel = result, worker.kernel
        self._publish(result, worker)
        if self._commit:
            self.apply()
        elif self._stale_result():
            self._launch()

    def apply(self) -> None:
        command = self.tool._build_transform_commit_command()
        if command is None:
            return
        self.tool._submit_ready_transform_command(command)

    def _publish(self, result, worker: WarpPreviewWorker) -> None:
        if self._gpu is not None and worker.frame is None:
            # Keep the GPU frame; replace its mapped outline with the sampled selection.
            self._display.outline = None
            update_preview_mask(
                self._canvas,
                result[1],
                result[2],
                *UpdateSelectionMaskCommand._canvas_size(self._canvas),
            )
            self.tool._recompose_canvas()
            return
        if worker.frame is not None:
            # A CPU frame replaces any GPU frame together with its mapped outline.
            self._display.outline = None
        if publish_warped_selection(self._canvas, result, self._display, worker.frame):
            self.tool._recompose_canvas()

    def for_commit(self):
        if not self._context_valid() or self.identity:
            self.tool._cancel_transform_session()
            return None
        stale = self._stale_result()
        self._commit = (self.result is None or stale) and not self.failed
        if self._commit:
            # A GPU-drawn drag samples only after it ends, and a drag samples bilinearly;
            # start the commit's sample now.
            self._launch()
        return None if stale else self.result

    def cancel(self) -> None:
        depth_active = self.depth_active
        if self.active and self.tool._transform_drag is not None and self.tool.host_api:
            self.tool.host_api.input.release_capture(self.tool.descriptor().id)
        self._generation += 1
        self._commit = self.failed = False
        self._warned = False
        self._warned_cages.clear()
        if self._display is not None:
            self._display.clear(self._canvas)
        self._gpu = None
        self._gpu_prepared = False
        self._display = self._canvas = self._page = self._source_state = None
        self.result = self.geometry = None
        self.shape = self.drag_origin = self._identity = None
        if depth_active:
            self._depth_draft_history.clear()
            self._refresh_tool_history()
