"""Translate the supported single-canvas CLIP layer tree into detached images."""

from __future__ import annotations

import math
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image

from .clip_balloon import ClipBalloonUnsupported, read_clip_balloon
from .clip_container import open_clip_container
from .clip_tiles import ClipPlaneUnsupported, read_clip_plane, read_clip_plane_size
from .psd_document_data import PsdDocumentData
from .psd_layer_node import PsdLayerNode

_MAX_CANVAS_PIXELS = 67_108_864
_MAX_LAYER_PIXELS = 128_000_000
_MAX_LAYERS = 2048
_MAX_DEPTH = 64

_BLEND = {
    0: "normal",
    1: "darken",
    2: "multiply",
    3: "color_burn",
    4: "linear_burn",
    5: "subtract",
    6: "darker_color",
    7: "lighten",
    8: "screen",
    9: "color_dodge",
    11: "linear_dodge",
    13: "lighter_color",
    14: "overlay",
    15: "soft_light",
    16: "hard_light",
    17: "vivid_light",
    18: "linear_light",
    19: "pin_light",
    20: "hard_mix",
    21: "difference",
    22: "exclusion",
    23: "hue",
    24: "saturation",
    25: "color",
    26: "luminosity",
    30: "pass_through",
    36: "divide",
}

_UNSUPPORTED_LAYER_OPTIONS = (
    "FilterLayerInfo",
    "FilterLayerV132",
    "LayerEffectInfo",
    "LayerEffectHas1_0_19",
    "LayerColorEnable",
    "ToneEnable",
    "DraftLayer",
)


class _UnsupportedLayers(ValueError):
    pass


@dataclass(frozen=True)
class ClipDocument:
    data: PsdDocumentData
    dpi: float
    composite_only: bool = False


def _integer(value, label: str, *, maximum: int = 2**31 - 1) -> int:
    if type(value) is not int or not -maximum <= value <= maximum:
        raise ValueError(f"Invalid CLIP {label}")
    return value


def _flag(row: dict, key: str) -> int:
    return _integer(row.get(key) or 0, key)


def _canvas(clip, path: Path, validate_image) -> tuple[dict, int, int, float]:
    rows = clip.db.execute("SELECT * FROM main.Canvas LIMIT 2").fetchall()
    if len(rows) != 1:
        raise ValueError("CLIP import requires one canvas")
    canvas = dict(rows[0])
    width, height = canvas.get("CanvasWidth"), canvas.get("CanvasHeight")
    if _flag(canvas, "CanvasUnit"):
        # Physical pages may store millimetres instead of pixels in Canvas.
        # The root's 100% offscreen still describes the document pixel grid.
        canvas_id, root_id = _flag(canvas, "MainId"), _flag(canvas, "CanvasRootFolder")
        roots = clip.db.execute(
            "SELECT LayerRenderMipmap FROM main.Layer WHERE CanvasId=? AND MainId=? LIMIT 2",
            (canvas_id, root_id),
        ).fetchall()
        if len(roots) != 1:
            raise ValueError("No pixel dimensions for the CLIP canvas")
        offscreen_id = _offscreen_id(clip, canvas_id, root_id, _integer(roots[0][0], "root mipmap"))
        width, height = read_clip_plane_size(clip, offscreen_id)
    dpi = canvas.get("CanvasResolution")
    if (
        not all(
            isinstance(value, (int, float)) and math.isfinite(value) and 0 < value <= 2**31 - 1
            for value in (width, height, dpi)
        )
        or width != int(width)
        or height != int(height)
    ):
        raise ValueError("Invalid CLIP canvas dimensions or resolution")
    width, height = int(width), int(height)
    if width * height > _MAX_CANVAS_PIXELS:
        raise ValueError("CLIP canvas exceeds the image import limit")
    if validate_image is not None:
        validate_image(path, width, height)
    return canvas, width, height, float(dpi)


def _composite(clip, size: tuple[int, int]) -> np.ndarray:
    png = clip.preview_png(max_pixels=_MAX_CANVAS_PIXELS, canvas_size=size)
    with Image.open(BytesIO(png)) as image:
        return np.asarray(image.convert("RGBA")).copy()


def read_clip_composite(path: Path, validate_image=None) -> tuple[np.ndarray, float]:
    with open_clip_container(path) as clip:
        _doc, width, height, dpi = _canvas(clip, path, validate_image)
        return _composite(clip, (width, height)), dpi


def read_clip_document(
    path: Path,
    validate_image=None,
    *,
    mask_canvas_size: tuple[int, int] | None = None,
    composite_only: bool = False,
) -> ClipDocument:
    with open_clip_container(path) as clip:
        canvas, width, height, dpi = _canvas(clip, path, validate_image)
        if not composite_only:
            try:
                layers = _ClipLayers(clip, canvas, (width, height), mask_canvas_size, dpi).read()
                return ClipDocument(PsdDocumentData(width, height, layers), dpi)
            except (_UnsupportedLayers, ClipPlaneUnsupported):
                pass
        preview = PsdLayerNode(
            f"{path.stem} (CLIP composite)", image=_composite(clip, (width, height))
        )
        return ClipDocument(PsdDocumentData(width, height, (preview,)), dpi, composite_only=True)


def _offscreen_id(clip, canvas_id: int, layer_id: int, mipmap: int) -> int:
    if not mipmap:
        raise _UnsupportedLayers("Missing CLIP layer bitmap")
    matches = clip.db.execute(
        """SELECT i.Offscreen FROM main.Mipmap AS m
           JOIN main.MipmapInfo AS i ON i.MainId = m.BaseMipmapInfo
           WHERE m.MainId = ? AND m.CanvasId = ? AND i.CanvasId = m.CanvasId
           AND m.LayerId = ? AND i.LayerId = m.LayerId AND i.ThisScale = 100 LIMIT 2""",
        (mipmap, canvas_id, layer_id),
    ).fetchall()
    if len(matches) != 1:
        raise _UnsupportedLayers("No CLIP bitmap at the document resolution")
    return _integer(matches[0][0], "bitmap ID")


class _ClipLayers:
    def __init__(self, clip, canvas: dict, size: tuple[int, int], mask_size, dpi: float) -> None:
        self._clip = clip
        self._canvas = canvas
        self._canvas_id = _flag(canvas, "MainId")
        self._size = size
        self._mask_size = mask_size or size
        self._dpi = dpi
        self._remaining = _MAX_LAYER_PIXELS
        self._rows: dict[int, dict] = {}
        self._seen: set[int] = set()

    def read(self) -> tuple[PsdLayerNode, ...]:
        canvas = self._canvas
        profile = canvas.get("CanvasSrcProfileName")
        if (
            canvas.get("CanvasChannelBytes") != 1
            or canvas.get("CanvasDefaultChannelOrder") != 33
            or canvas.get("CanvasUseColorAdjustment")
            or canvas.get("CanvasDoSimulateColor")
            or (
                profile and (not isinstance(profile, str) or not profile.lower().startswith("srgb"))
            )
        ):
            raise _UnsupportedLayers("Unsupported CLIP canvas color settings")
        rows = self._clip.db.execute(
            "SELECT * FROM main.Layer WHERE CanvasId = ? LIMIT ?",
            (self._canvas_id, _MAX_LAYERS + 1),
        ).fetchall()
        if len(rows) > _MAX_LAYERS:
            raise ValueError("CLIP layer count exceeds the import limit")
        for row in map(dict, rows):
            identifier = _flag(row, "MainId")
            if identifier <= 0 or identifier in self._rows:
                raise ValueError("Invalid CLIP layer ID")
            self._rows[identifier] = row
        extra_borders = sum(bool(row.get("ComicFrameLineMipmap")) for row in self._rows.values())
        if len(self._rows) + extra_borders > _MAX_LAYERS:
            raise ValueError("CLIP layer count exceeds the import limit")
        root_id = _flag(canvas, "CanvasRootFolder")
        root = self._rows.get(root_id)
        if root is None or not _flag(root, "LayerFolder") & 1:
            raise _UnsupportedLayers("No supported CLIP layer tree")
        self._seen.add(root_id)
        layers = self._siblings(_flag(root, "LayerFirstChildIndex"), 0)
        if not layers or self._seen != self._rows.keys():
            raise _UnsupportedLayers("Some CLIP layers are outside the canvas layer tree")
        return layers

    def _siblings(
        self, identifier: int, depth: int, *, frame_children: bool = False
    ) -> tuple[PsdLayerNode, ...]:
        result = []
        while identifier:
            if depth >= _MAX_DEPTH or identifier in self._seen or identifier not in self._rows:
                raise ValueError("Invalid CLIP layer tree")
            self._seen.add(identifier)
            row = self._rows[identifier]
            result.append(self._node(row, depth, frame_children=frame_children))
            identifier = _flag(row, "LayerNextIndex")
        return tuple(result)

    def _node(self, row: dict, depth: int, *, frame_children: bool) -> PsdLayerNode:
        group = bool(_flag(row, "LayerFolder") & 1)
        blend = _BLEND.get(_flag(row, "LayerComposite"))
        opacity = _flag(row, "LayerOpacity")
        visibility = _flag(row, "LayerVisibility")
        lock = _flag(row, "LayerLock")
        name = row.get("LayerName")
        if not isinstance(name, str) or len(name) > 1024 or not 0 <= opacity <= 256:
            raise ValueError("Invalid CLIP layer attributes")
        if blend is None or (blend == "pass_through" and not group):
            raise _UnsupportedLayers("Unsupported CLIP layer blend mode")
        values = dict(
            name=name,
            blend_mode=blend,
            opacity=opacity / 256,
            visible=bool(visibility & 1),
            clipping=bool(_flag(row, "LayerClip")),
            locked=bool(lock & 1),
            alpha_lock=bool(lock & 16),
        )
        if group and _flag(row, "ComicFrameLineMipmap"):
            return self._frame(row, depth, values, visibility)
        if not group and _flag(row, "VectorNormalBalloonIndex"):
            return self._balloon_node(row, values, visibility, depth=depth)
        if not group and row.get("TextLayerString"):
            return self._text_node(row, values, visibility)
        self._check_layer_type(row, group, frame_children=frame_children)
        mask = self._mask(row)
        values.update(mask=mask, mask_enabled=mask is None or bool(visibility & 2))
        child_id = _flag(row, "LayerFirstChildIndex")
        if group:
            return PsdLayerNode(**values, group=True, children=self._siblings(child_id, depth + 1))
        if child_id:
            raise ValueError("CLIP raster layer has children")
        image, _default = self._plane(row, _flag(row, "LayerRenderMipmap"))
        if _flag(row, "LayerType") == 0 and (image.min() != 255 or not frame_children):
            raise _UnsupportedLayers("Unsupported CLIP frame fill")
        offset = self._offset(row, "LayerRenderOffscrOffset")
        return PsdLayerNode(**values, image=image, offset=offset)

    def _balloon_node(
        self, row: dict, values: dict, visibility: int, *, depth: int
    ) -> PsdLayerNode:
        from .clip_text import read_clip_text  # noqa: PLC0415

        if (
            _flag(row, "VectorNormalType") != 1
            or _flag(row, "MaterialContentType") != 110
            or self._offset(row) != (0, 0)
            or any(row.get(key) for key in _UNSUPPORTED_LAYER_OPTIONS)
            or any(
                row.get(key)
                for key in (
                    "TextLayerStringArray",
                    "TextLayerAttributesArray",
                    "LayerEffectAttached",
                    "LayerFirstChildIndex",
                    "SpecialRenderType",
                )
            )
        ):
            raise _UnsupportedLayers("Unsupported CLIP balloon appearance")
        try:
            balloon = read_clip_balloon(
                self._clip,
                _flag(row, "VectorNormalBalloonIndex"),
                canvas_id=self._canvas_id,
                layer_id=_flag(row, "MainId"),
            )
        except ClipBalloonUnsupported as error:
            raise _UnsupportedLayers("CLIP balloon needs its stored appearance") from error
        text = None
        if row.get("TextLayerString"):
            x, y, width, height = balloon.rect
            text = read_clip_text(
                row, dpi=self._dpi, balloon_center=(x + width / 2, y + height / 2)
            )
            if text is None or depth >= 8:
                raise _UnsupportedLayers("Unsupported CLIP dialogue in a balloon")
        mask = self._mask(row)
        return PsdLayerNode(
            **values,
            group=text is not None,
            mask=mask,
            mask_enabled=mask is None or bool(visibility & 2),
            text=text,
            clip_point_text=text is not None,
            clip_oval_balloon=balloon,
        )

    def _text_node(self, row: dict, values: dict, visibility: int) -> PsdLayerNode:
        from .clip_text import read_clip_text  # noqa: PLC0415

        if any(row.get(key) for key in _UNSUPPORTED_LAYER_OPTIONS):
            raise _UnsupportedLayers("Unsupported CLIP text appearance")
        if any(
            row.get(key)
            for key in ("LayerFirstChildIndex", "SpecialRenderType", "VectorNormalType")
        ):
            raise _UnsupportedLayers("Unsupported CLIP text layer")
        offset = self._offset(row, "LayerRenderOffscrOffset")
        try:
            image, _default = self._plane(row, _flag(row, "LayerRenderMipmap"))
        except (ClipPlaneUnsupported, _UnsupportedLayers):
            image = None
        bounds = None
        if image is not None:
            alpha = image[..., 3]
            rows, columns = np.flatnonzero(alpha.max(axis=1)), np.flatnonzero(alpha.max(axis=0))
            if rows.size and columns.size:
                x, y = offset
                bounds = (
                    x + int(columns[0]),
                    y + int(rows[0]),
                    x + int(columns[-1]) + 1,
                    y + int(rows[-1]) + 1,
                )
            else:
                image = None
        text = read_clip_text(row, dpi=self._dpi, raster_bounds=bounds)
        if text is None and image is None:
            raise _UnsupportedLayers("CLIP text needs its stored appearance")
        mask = self._mask(row)
        return PsdLayerNode(
            **values,
            image=image,
            offset=offset,
            mask=mask,
            mask_enabled=mask is None or bool(visibility & 2),
            text=text,
            clip_point_text=text is not None,
        )

    @staticmethod
    def _check_layer_type(row: dict, group: bool, *, frame_children: bool) -> None:
        if _flag(row, "LayerType") == 1584 and _flag(row, "SpecialRenderType") in (0, 20):
            return
        if any(
            row.get(key)
            for key in (
                *_UNSUPPORTED_LAYER_OPTIONS,
                "SpecialRenderType",
                "TextLayerType",
                "VectorNormalType",
            )
        ):
            raise _UnsupportedLayers("Unsupported CLIP layer appearance")
        if frame_children and _flag(row, "MaterialContentType") == 160:
            return
        if not group and _flag(row, "LayerType") not in (1, 3):
            raise _UnsupportedLayers("Unsupported CLIP layer type")

    def _frame(self, row: dict, depth: int, values: dict, visibility: int) -> PsdLayerNode:
        from .clip_frame_layers import frame_images  # noqa: PLC0415
        from .clip_frames import ClipFrameUnsupported, read_clip_frame  # noqa: PLC0415

        if (
            _flag(row, "SpecialRenderType") != 14
            or self._offset(row) != (0, 0)
            or any(row.get(key) for key in _UNSUPPORTED_LAYER_OPTIONS)
            or row.get("TextLayerType")
            or values["blend_mode"] != "normal"
        ):
            raise _UnsupportedLayers("Unsupported CLIP frame appearance")
        try:
            rects = read_clip_frame(
                self._clip,
                _flag(row, "VectorNormalBalloonIndex"),
                canvas_id=self._canvas_id,
                layer_id=_flag(row, "MainId"),
            )
        except ClipFrameUnsupported as exc:
            raise _UnsupportedLayers(str(exc)) from exc
        self._consume(math.prod(self._size) + math.prod(self._mask_size))
        mask, outline = frame_images(rects, self._size, self._mask_size)
        children = self._siblings(
            _flag(row, "LayerFirstChildIndex"), depth + 1, frame_children=True
        )
        border = PsdLayerNode(f'{values["name"]} (frame)', image=outline)
        return PsdLayerNode(
            **values,
            group=True,
            children=(*children, border),
            mask=mask,
            mask_enabled=bool(visibility & 2),
            clip_frame_rects=rects,
        )

    @staticmethod
    def _offset(row: dict, *prefixes: str) -> tuple[int, int]:
        x = sum(_flag(row, prefix + "X") for prefix in ("LayerOffset", *prefixes))
        y = sum(_flag(row, prefix + "Y") for prefix in ("LayerOffset", *prefixes))
        if max(abs(x), abs(y)) > 1_000_000:
            raise ValueError("CLIP layer offset exceeds the import limit")
        return x, y

    def _mask(self, row: dict) -> np.ndarray | None:
        mipmap = _flag(row, "LayerLayerMaskMipmap")
        if not mipmap:
            return None
        source, default = self._plane(row, mipmap, mask=True)
        x, y = self._offset(row, "LayerMaskOffset", "LayerMaskOffscrOffset")
        width, height = self._mask_size
        self._consume(width * height)
        target = np.full((height, width), default, dtype=np.uint8)
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(width, x + source.shape[1]), min(height, y + source.shape[0])
        if x0 < x1 and y0 < y1:
            target[y0:y1, x0:x1] = source[y0 - y : y1 - y, x0 - x : x1 - x]
        return target

    def _plane(self, row: dict, mipmap: int, *, mask: bool = False) -> tuple[np.ndarray, int]:
        offscreen_id = _offscreen_id(self._clip, self._canvas_id, _flag(row, "MainId"), mipmap)
        image, default = read_clip_plane(
            self._clip, offscreen_id, max_pixels=self._remaining, mask=mask
        )
        if not mask:
            self._consume(image.shape[0] * image.shape[1])
        return image, default

    def _consume(self, pixels: int) -> None:
        self._remaining -= pixels
        if self._remaining < 0:
            raise ValueError("CLIP layers exceed the import pixel budget")
