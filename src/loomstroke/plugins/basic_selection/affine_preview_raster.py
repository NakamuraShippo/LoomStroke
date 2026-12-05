"""Qt raster shortcuts for an affine preview with unchanged sampling."""

from PySide6.QtGui import QImage

from loomstroke.core.command_types import SelectionRect
from loomstroke.core.geometry import Affine2D


def integer_translation_patch(
    source: QImage, transform: Affine2D, bounds: SelectionRect
) -> QImage | None:
    """Keep identical, fully visible source pixels shared across integer moves."""
    if (
        (transform.a, transform.b, transform.c, transform.d) != (1, 0, 0, 1)
        or bounds != (transform.tx, transform.ty, source.width(), source.height())
        or source.devicePixelRatio() != 1
    ):
        return None
    # A painted temporary has default metadata. Retain that behavior for tagged
    # or imported images that carry their own color space, resolution or origin.
    default = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
    if (
        source.colorSpace().isValid()
        or source.colorCount()
        or source.dotsPerMeterX() != default.dotsPerMeterX()
        or source.dotsPerMeterY() != default.dotsPerMeterY()
        or not source.offset().isNull()
        or source.textKeys()
    ):
        return None
    return QImage(source)
