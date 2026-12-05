"""Size-specific vector draw resources retained through encoder submission."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any

_UNIFORM_BYTES = 16
_RETAINED_SIZES = 2


@dataclass(slots=True)
class _VectorFrame:
    uniform: Any
    bind_group: Any
    msaa_texture: Any = None
    msaa_view: Any = None

    def release(self) -> None:
        if self.msaa_texture is not None:
            self.msaa_texture.destroy()
        self.uniform.destroy()


class VectorFrameResources:
    def __init__(self, bundle: Any, samples: int) -> None:
        self._device = bundle.device
        self._wgpu = bundle.wgpu
        self._samples = samples
        self._layout: Any = None
        self._frames: dict[tuple[int, int], _VectorFrame] = {}

    def layout(self) -> Any:
        if self._layout is None:
            self._layout = self._device.create_bind_group_layout(
                entries=[
                    {
                        "binding": 0,
                        "visibility": self._wgpu.ShaderStage.VERTEX,
                        "buffer": {"type": self._wgpu.BufferBindingType.uniform},
                    }
                ]
            )
        return self._layout

    def bind_group(self, width: int, height: int) -> Any:
        return self._frame(width, height).bind_group

    def msaa_view(self, width: int, height: int) -> Any:
        frame = self._frame(width, height)
        if frame.msaa_texture is None:
            texture = self._device.create_texture(
                size=(width, height, 1),
                sample_count=self._samples,
                usage=self._wgpu.TextureUsage.RENDER_ATTACHMENT,
                format=self._wgpu.TextureFormat.rgba8unorm,
            )
            try:
                frame.msaa_view = texture.create_view()
            except Exception:
                texture.destroy()
                raise
            frame.msaa_texture = texture
        return frame.msaa_view

    def finish_frame(self) -> None:
        # Two extents cover the normal document/view pair. Other extents
        # stay alive while the encoder records them and leave at submit.
        while len(self._frames) > _RETAINED_SIZES:
            self._frames.pop(next(iter(self._frames))).release()

    def release(self) -> None:
        for frame in self._frames.values():
            frame.release()
        self._frames.clear()
        self._layout = None

    def _frame(self, width: int, height: int) -> _VectorFrame:
        key = (width, height)
        frame = self._frames.pop(key, None)
        if frame is None:
            # The uniform is immutable. A queue write to a shared buffer
            # would affect every pass in the encoder before it was submitted.
            uniform = self._device.create_buffer_with_data(
                data=struct.pack("<4f", float(max(1, width)), float(max(1, height)), 0.0, 0.0),
                usage=self._wgpu.BufferUsage.UNIFORM,
            )
            try:
                group = self._device.create_bind_group(
                    layout=self.layout(),
                    entries=[
                        {
                            "binding": 0,
                            "resource": {"buffer": uniform, "offset": 0, "size": _UNIFORM_BYTES},
                        }
                    ],
                )
            except Exception:
                uniform.destroy()
                raise
            frame = _VectorFrame(uniform, group)
        self._frames[key] = frame
        return frame
