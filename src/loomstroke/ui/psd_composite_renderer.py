"""Capture the document's committed layer projection for PSD/PSB output."""

from dataclasses import replace
from typing import Any

import numpy as np
from PySide6.QtGui import QColor

from .canvas.render_scene import build_render_scene_snapshot
from .canvas.wgpu_backend import WgpuOffscreenRenderer


def render_psd_composite(canvas: Any) -> np.ndarray:
    scene = build_render_scene_snapshot(canvas, rasterize_vector_layers=True)
    # The canvas paper is not a PSD layer. Preserve the transparency of the
    # exported layer stack, including the edges of its styles.
    scene = replace(
        scene,
        canvas_state=replace(scene.canvas_state, background=QColor(0, 0, 0, 0)),
        channel_view=None,
    )
    renderer = WgpuOffscreenRenderer()
    try:
        result = renderer.render_scene(scene)
        if result.warnings:
            raise ValueError("Canvas composite is not available.")
        return result.rgba
    finally:
        renderer.release()
