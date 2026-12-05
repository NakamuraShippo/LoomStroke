"""Headless wgpu renderer for ``RenderSceneSnapshot`` inputs."""

from __future__ import annotations

import time
from dataclasses import replace

from PySide6.QtCore import QRect

from loomstroke.core.canvas_invalidation import RenderInvalidation
from loomstroke.gpu.runtime import GpuRuntime
from loomstroke.ui.canvas.render_scene import RenderSceneSnapshot

from .compositor import WgpuCompositor
from .device_manager import WgpuDeviceManager
from .readback import WgpuReadback
from .types import WgpuRenderError, WgpuRenderResult, WgpuRenderTargetHandle


class WgpuOffscreenRenderer:
    """Render simple raster scenes offscreen with wgpu."""

    backend_name = "wgpu-offscreen"

    def __init__(
        self,
        device_manager: WgpuDeviceManager | None = None,
        *,
        runtime: GpuRuntime | None = None,
    ) -> None:
        self._owns_manager = device_manager is None
        self.device_manager = (
            device_manager if device_manager is not None else WgpuDeviceManager(runtime=runtime)
        )
        self._bundle = self.device_manager.get_bundle()
        self._compositor: WgpuCompositor | None = None
        self._readback: WgpuReadback | None = None
        try:
            self._compositor = WgpuCompositor(self._bundle)
            self._readback = WgpuReadback(self._bundle)
        except Exception:
            self.release()
            raise

    def render_scene(
        self,
        scene: RenderSceneSnapshot,
        invalidation: RenderInvalidation | None = None,
        *,
        readback_rect: QRect | None = None,
        three_d_display_scale: float = 1.0,
    ) -> WgpuRenderResult:
        compositor, readback = self._compositor, self._readback
        if compositor is None or readback is None:
            raise WgpuRenderError("wgpu offscreen renderer has been released")
        render_start = time.perf_counter()
        from loomstroke.ui.canvas.native_cmyk_projection import (  # noqa: PLC0415
            NativeCmykProjection,
        )

        scene = NativeCmykProjection.prepare(self, scene)
        previous_three_d_display_scale = compositor.three_d_display_scale
        compositor.set_three_d_display_scale(three_d_display_scale)
        try:
            target, warnings, metrics = compositor.render(
                scene,
                invalidation=invalidation,
            )
        finally:
            compositor.set_three_d_display_scale(previous_three_d_display_scale)
        render_frame_ms = (time.perf_counter() - render_start) * 1000.0
        readback_start = time.perf_counter()
        readback_rect_tuple: tuple[int, int, int, int] | None = None
        try:
            if readback_rect is not None:
                partial = readback.read_rgba_region(target, readback_rect)
            else:
                partial = None
            if partial is not None:
                rgba, clipped = partial
                readback_rect_tuple = (
                    int(clipped.x()),
                    int(clipped.y()),
                    int(clipped.width()),
                    int(clipped.height()),
                )
            else:
                rgba = readback.read_rgba(target)
        finally:
            self._destroy_target(target)
        readback_ms = (time.perf_counter() - readback_start) * 1000.0
        metrics = replace(
            metrics,
            render_frame_ms=render_frame_ms,
            readback_ms=readback_ms,
        )
        return WgpuRenderResult(
            width=target.width,
            height=target.height,
            rgba=rgba,
            backend_name=self.backend_name,
            warnings=warnings,
            metrics=metrics,
            readback_rect=readback_rect_tuple,
        )

    def release(self) -> None:
        bundle, self._bundle = self._bundle, None
        if bundle is None:
            return
        compositor, self._compositor = self._compositor, None
        self._readback = None
        try:
            projection = getattr(self, "_native_cmyk_projection", None)
            if projection is not None:
                self._native_cmyk_projection = None
                projection.release()
        finally:
            try:
                if compositor is not None:
                    compositor.release()
            finally:
                if self._owns_manager:
                    self.device_manager.release()

    @staticmethod
    def _destroy_target(target: WgpuRenderTargetHandle) -> None:
        destroy = getattr(target.texture, "destroy", None)
        if callable(destroy):
            destroy()
