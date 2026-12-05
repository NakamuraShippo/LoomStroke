"""An opt-in zero-width pen for vectors originating in fill-only shapes."""

from collections.abc import Mapping

NO_PEN_AT_ZERO_WIDTH = "loomstroke:no_pen_at_zero_width"


def is_fill_only(style, meta) -> bool:
    return (
        isinstance(meta, Mapping)
        and meta.get(NO_PEN_AT_ZERO_WIDTH) is True
        and getattr(style, "stroke_width", None) == 0
    )
