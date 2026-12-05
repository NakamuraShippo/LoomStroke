"""Strict, discoverable inputs for current-format comic panel edits."""

from .panel_balloon_edit import BALLOON_PROPERTIES, BALLOONS_SCHEMA
from .panel_compose_page import PANELS_SCHEMA, READING_DIRECTIONS
from .panel_image_focal import FOCAL_SCHEMA
from .vector_editing import ID, schema

ACTIONS = (
    "create",
    "template",
    "split",
    "merge",
    "delete",
    "resize",
    "incline",
    "assign_content",
    "place_image",
    "fit_content",
    "rasterize_edge",
    "restore_edge",
    "place_images",
    "add_balloons",
    "update_balloon",
    "delete_balloon",
    "compose_page",
)
MAX_PLACEMENTS = 32
PLACEMENTS_SCHEMA = {
    "type": "array",
    "minItems": 1,
    "maxItems": MAX_PLACEMENTS,
    "items": {
        "type": "object",
        "required": ["panelId", "assetId"],
        "properties": {
            "panelId": ID,
            "assetId": ID,
            "name": {"type": "string", "minLength": 1, "maxLength": 256},
            "focal": FOCAL_SCHEMA,
        },
        "additionalProperties": False,
    },
}
OBJECT = {"type": "object", "additionalProperties": True}
PROPERTIES = {
    "action": {"enum": list(ACTIONS)},
    "panelId": ID,
    "secondaryPanelId": ID,
    "templateId": {"enum": ["single", "2v", "2h", "3", "4", "yonkoma", "6"]},
    "layout": OBJECT,
    "gutterPx": {"type": "number", "minimum": 0},
    "marginPx": {"type": "number", "minimum": 0},
    "orientation": {"enum": ["vertical", "horizontal"]},
    "ratio": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1},
    "count": {"type": "integer", "minimum": 2, "maximum": 8},
    "allocations": {"type": "object", "additionalProperties": ID},
    "imagePolicies": {
        "type": "object",
        "additionalProperties": {"enum": ["move", "copy", "shared"]},
    },
    "disposition": {"enum": ["keep", "delete"]},
    "edgeId": ID,
    "skew": {"type": "number", "minimum": -0.9, "maximum": 0.9},
    "layerId": ID,
    "assetId": ID,
    "name": {"type": "string", "minLength": 1, "maxLength": 256},
    "fitPolicy": {"enum": ["cover", "contain"]},
    "focal": FOCAL_SCHEMA,
    "replaceExisting": {
        "type": "boolean",
        "default": False,
        "description": "Replace inserted artwork directly in each target panel once, preserving "
        "drawings, groups and dialogue. AI Effect inputs follow a one-to-one replacement; "
        "ambiguous bindings block the edit. The preview lists replacedLayerIds.",
    },
    "belowBalloons": {
        "type": "boolean",
        "default": True,
        "description": "place_image / place_images: put the image behind the panel's "
        "existing balloons so dialogue stays visible. false puts it in front of everything.",
    },
    "placements": PLACEMENTS_SCHEMA,
    "balloons": BALLOONS_SCHEMA,
    "balloonId": ID,
    **BALLOON_PROPERTIES,
    "readingDirection": {"enum": list(READING_DIRECTIONS), "default": "rtl"},
    "panels": PANELS_SCHEMA,
}
FIELDS = {
    "create": {"templateId", "layout", "gutterPx", "marginPx"},
    "template": {"templateId", "layout", "gutterPx", "marginPx", "allocations"},
    "split": {"panelId", "orientation", "ratio", "count", "allocations", "imagePolicies"},
    "merge": {"panelId", "secondaryPanelId"},
    "delete": {"panelId", "disposition"},
    "resize": {"panelId", "layout", "ratio", "gutterPx", "marginPx"},
    "incline": {"panelId", "edgeId", "skew"},
    "assign_content": {"panelId", "layerId", "fitPolicy"},
    "place_image": {
        "panelId",
        "assetId",
        "fitPolicy",
        "name",
        "belowBalloons",
        "focal",
        "replaceExisting",
    },
    "fit_content": {"panelId", "layerId", "fitPolicy", "focal"},
    "rasterize_edge": {"panelId", "edgeId"},
    "restore_edge": {"panelId", "edgeId"},
    "place_images": {"placements", "fitPolicy", "belowBalloons", "focal", "replaceExisting"},
    "add_balloons": {"balloons"},
    "update_balloon": {"panelId", "balloonId", *BALLOON_PROPERTIES},
    "delete_balloon": {"panelId", "balloonId"},
    "compose_page": {
        "templateId",
        "layout",
        "gutterPx",
        "marginPx",
        "readingDirection",
        "panels",
    },
}
REQUIRED = {
    "create": (),
    "template": (),
    "split": ("panelId", "orientation"),
    "merge": ("panelId", "secondaryPanelId"),
    "delete": ("panelId", "disposition"),
    "resize": ("panelId",),
    "incline": ("panelId", "edgeId", "skew"),
    "assign_content": ("panelId", "layerId"),
    "place_image": ("panelId", "assetId"),
    "fit_content": ("panelId", "layerId", "fitPolicy"),
    "rasterize_edge": ("panelId", "edgeId"),
    "restore_edge": ("panelId", "edgeId"),
    "place_images": ("placements",),
    "add_balloons": ("balloons",),
    "update_balloon": ("panelId", "balloonId"),
    "delete_balloon": ("panelId", "balloonId"),
    "compose_page": ("panels",),
}
PREVIEW_SCHEMA = schema(PROPERTIES, ["action"])


def input_error(arguments):  # noqa: PLR0911 - one actionable rejection per input condition
    action = arguments.get("action")
    if action not in FIELDS:
        return "unsupported panel action"
    if set(arguments) - FIELDS[action] - {"action", "expectedRevision"}:
        return "arguments do not belong to this panel action"
    if any(key not in arguments for key in REQUIRED[action]):
        return "required panel action argument is missing"
    if "layout" in arguments and {"templateId", "ratio"} & arguments.keys():
        return "choose a layout payload or a template/ratio, not both"
    if action in {"template", "compose_page"} and not {"templateId", "layout"} & arguments.keys():
        return f"{action} requires templateId or layout"
    if action == "resize" and not {"layout", "ratio", "gutterPx", "marginPx"} & arguments.keys():
        return "resize requires a layout, ratio, gutter, or margin"
    return ""
