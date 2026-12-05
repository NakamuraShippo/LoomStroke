"""Configure the native DX12 presentation instance on Windows."""

from __future__ import annotations

import importlib
import logging
import os
import sys
from threading import Lock

from .adapter_policy import RENDER_BACKEND_ENV

logger = logging.getLogger(__name__)
_instance_lock = Lock()


def prefer_direct_composition() -> None:
    """Select a visual before wgpu initializes its shared native instance."""
    if sys.platform != "win32":
        return
    adapter_backend = os.environ.get("WGPU_BACKEND_TYPE", "").strip().lower()
    render_backend = os.environ.get(RENDER_BACKEND_ENV, "").strip().lower().replace("-", "_")
    if adapter_backend not in {"", "d3d12"} or render_backend in {
        "bitmap",
        "wgpu_bitmap",
        "webgpu_bitmap",
    }:
        return

    with _instance_lock:
        try:
            # The pinned wgpu-py exposes this native descriptor through CFFI.
            native = importlib.import_module("wgpu.backends.wgpu_native")
            if native._helpers._the_instance is not None:
                return
            extras = native.ffi.new("WGPUInstanceExtras *")
            extras.chain.sType = native.lib.WGPUSType_InstanceExtras
            extras.backends = native.lib.WGPUInstanceBackend_All
            extras.flags = native.lib.WGPUInstanceFlag_Default
            # A visual clips the previous frame when the HWND changes size.
            extras.dx12PresentationSystem = native.lib.WGPUDx12SwapchainKind_DxgiFromVisual
            native._helpers.get_wgpu_instance(extras=extras)
        except Exception:  # pragma: no cover - depends on the installed native backend
            logger.debug("DirectComposition instance setup unavailable", exc_info=True)
