"""Public normalized point for alignment of an image in its panel."""

_COORDINATE = {"type": "number", "minimum": 0, "maximum": 1}
FOCAL_SCHEMA = {
    "type": "object",
    "properties": {"x": _COORDINATE, "y": _COORDINATE},
    "required": ["x", "y"],
    "additionalProperties": False,
    "description": "Align excess image or empty space from left/top (0) to right/bottom "
    "(1). Defaults to the center (0.5, 0.5). A placement can override the batch focal.",
}


def focal_xy(point):
    return (point["x"], point["y"]) if point is not None else (0.5, 0.5)
