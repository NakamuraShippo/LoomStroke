"""Fit V5 Precise Reference images to the API's aspect ratio buckets."""

from __future__ import annotations

import io
import math

from PIL import Image, ImageOps

# Dimensions used by the official client, stored from portrait through square.
_PORTRAIT_BUCKETS = (
    (256, 4096),
    (256, 4032),
    (256, 3968),
    (256, 3904),
    (256, 3840),
    (256, 3776),
    (256, 3712),
    (256, 3648),
    (256, 3584),
    (256, 3520),
    (256, 3456),
    (256, 3392),
    (256, 3328),
    (320, 3264),
    (320, 3200),
    (320, 3136),
    (320, 3072),
    (320, 3008),
    (320, 2944),
    (320, 2880),
    (320, 2816),
    (320, 2752),
    (384, 2688),
    (384, 2624),
    (384, 2560),
    (384, 2496),
    (384, 2432),
    (384, 2368),
    (448, 2304),
    (448, 2240),
    (448, 2176),
    (448, 2112),
    (512, 2048),
    (512, 1984),
    (512, 1920),
    (512, 1856),
    (576, 1792),
    (576, 1728),
    (576, 1664),
    (640, 1600),
    (640, 1536),
    (704, 1472),
    (704, 1408),
    (768, 1344),
    (768, 1280),
    (832, 1216),
    (896, 1152),
    (960, 1088),
    (1024, 1024),
)


def v5_reference_png(image_bytes: bytes) -> bytes:
    with Image.open(io.BytesIO(image_bytes)) as image:
        ratio = math.log(min(image.size) / max(image.size))
        width, height = min(
            _PORTRAIT_BUCKETS, key=lambda size: abs(ratio - math.log(size[0] / size[1]))
        )
        size = (height, width) if image.width > image.height else (width, height)
        if image.size == size and image.format == "PNG":
            return image_bytes
        fitted = ImageOps.fit(image.convert("RGBA"), size, Image.Resampling.LANCZOS)
        output = io.BytesIO()
        fitted.save(output, format="PNG")
        return output.getvalue()
