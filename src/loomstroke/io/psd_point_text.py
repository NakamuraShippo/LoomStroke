"""Encode Photoshop point text separately from its cached pixel channels."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PsdPointText:
    content: str
    postscript_name: str
    font_size_px: float
    color: tuple[int, int, int, int]
    origin: tuple[float, float]
    bounds: tuple[float, float, float, float]
    glyph_bounds: tuple[float, float, float, float]
    east_asian: bool = False
    postscript_outlines: bool = False
    vertical: bool = False
    line_spacing: float = 1.25


def _encode_value(value, engine):
    if isinstance(value, dict):
        result = engine.Dict()
        for key, item in value.items():
            result[key] = _encode_value(item, engine)
        return result
    if isinstance(value, (tuple, list)):
        return engine.List([_encode_value(item, engine) for item in value])
    element = {bool: engine.Bool, float: engine.Float, int: engine.Integer, str: engine.String}
    return element[type(value)](value)


def _engine_data(text: PsdPointText, engine) -> Any:
    content = text.content + "\r"
    length = len(content.encode("utf-16-be")) // 2
    r, g, b, a = text.color
    style = {
        "Font": 0,
        "FontSize": text.font_size_px,
        "FauxBold": False,
        "FauxItalic": False,
        "AutoLeading": True,
        "HorizontalScale": 1.0,
        "VerticalScale": 1.0,
        "Tracking": 0,
        "AutoKerning": True,
        "Kerning": 0,
        "BaselineShift": 0.0,
        "Ligatures": True,
        "FillColor": {"Type": 1, "Values": [a / 255, r / 255, g / 255, b / 255]},
        "FillFlag": True,
        "StrokeFlag": False,
        "BaselineDirection": 2,
        "StyleRunAlignment": 2,
        "Language": 0,
    }
    paragraph = {
        "Justification": 0,
        "AutoHyphenate": False,
        "AutoLeading": 1.2,
        "WordSpacing": [0.8, 1.0, 1.33],
        "LetterSpacing": [0.0, 0.0, 0.0],
        "GlyphSpacing": [1.0, 1.0, 1.0],
    }
    paragraph_run = {
        "ParagraphSheet": {"DefaultStyleSheet": 0, "Properties": paragraph},
        "Adjustments": {"Axis": [1.0, 0.0, 1.0], "XY": [0.0, 0.0]},
    }
    style_array = [{"StyleSheet": {"StyleSheetData": style}}]
    shape = {
        "ShapeType": 0,
        "Procession": 0,
        "Lines": {"WritingDirection": 0, "Children": []},
        "Cookie": {
            "Photoshop": {
                "ShapeType": 0,
                "PointBase": [0.0, 0.0],
                "Base": {
                    "ShapeType": 0,
                    "TransformPoint0": [1.0, 0.0],
                    "TransformPoint1": [0.0, 1.0],
                    "TransformPoint2": [0.0, 0.0],
                },
            }
        },
    }
    run = {
        "Editor": {"Text": content},
        "ParagraphRun": {
            "DefaultRunData": {
                "ParagraphSheet": {"DefaultStyleSheet": 0, "Properties": {}},
                "Adjustments": paragraph_run["Adjustments"],
            },
            "RunArray": [paragraph_run],
            "RunLengthArray": [length],
            "IsJoinable": 1,
        },
        "StyleRun": {
            "DefaultRunData": {"StyleSheet": {"StyleSheetData": {}}},
            "RunArray": style_array,
            "RunLengthArray": [length],
            "IsJoinable": 2,
        },
        "AntiAlias": 3,
        "UseFractionalGlyphWidths": True,
        "Rendered": {"Version": 1, "Shapes": {"WritingDirection": 0, "Children": [shape]}},
    }
    resources = {
        "TheNormalStyleSheet": 0,
        "TheNormalParagraphSheet": 0,
        "ParagraphSheetSet": [
            {"Name": "Normal RGB", "DefaultStyleSheet": 0, "Properties": paragraph}
        ],
        "StyleSheetSet": [{"Name": "Normal RGB", "StyleSheetData": style}],
        "FontSet": [
            {
                "Name": text.postscript_name,
                "Script": int(text.east_asian),
                "FontType": 2 if text.postscript_outlines else 1,
                "Synthetic": 0,
            },
            {"Name": "AdobeInvisFont", "Script": 0, "FontType": 0, "Synthetic": 0},
        ],
        "SuperscriptSize": 0.583,
        "SuperscriptPosition": 0.333,
        "SubscriptSize": 0.583,
        "SubscriptPosition": 0.333,
        "SmallCapSize": 0.7,
    }
    data = _encode_value(
        {"EngineDict": run, "ResourceDict": resources, "DocumentResources": resources}, engine
    )
    return engine.EngineData(data)


def attach_point_text(layer: Any, text: PsdPointText, text_index: int) -> None:
    """Write a TySh record matching Adobe's horizontal point-text layout."""
    from psd_tools.constants import Tag  # noqa: PLC0415
    from psd_tools.psd import descriptor, engine_data  # noqa: PLC0415
    from psd_tools.terminology import Unit  # noqa: PLC0415

    def bounds(kind, coords):
        return descriptor.Descriptor(
            {
                name: descriptor.UnitFloat(value, Unit.Pixels)
                for name, value in zip((b"Left", b"Top ", b"Rght", b"Btom"), coords, strict=True)
            },
            name="\0",
            classID=kind,
        )

    data = descriptor.DescriptorBlock(
        {
            b"Txt ": descriptor.String(text.content + "\0"),
            b"textGridding": descriptor.Enumerated(b"textGridding", b"None"),
            b"Ornt": descriptor.Enumerated(b"Ornt", b"Hrzn"),
            b"AntA": descriptor.Enumerated(b"Annt", b"AnSm"),
            b"bounds": bounds(b"bounds", text.bounds),
            b"boundingBox": bounds(b"boundingBox", text.glyph_bounds),
            b"TextIndex": descriptor.Integer(text_index),
            b"EngineData": descriptor.RawData(_engine_data(text, engine_data)),
        },
        name="\0",
        classID=b"TxLr",
    )
    warp = descriptor.DescriptorBlock(
        {
            b"warpStyle": descriptor.Enumerated(b"warpStyle", b"warpNone"),
            b"warpValue": descriptor.Double(0.0),
            b"warpPerspective": descriptor.Double(0.0),
            b"warpPerspectiveOther": descriptor.Double(0.0),
            b"warpRotate": descriptor.Enumerated(b"Ornt", b"Hrzn"),
        },
        name="\0",
        classID=b"warp",
    )
    layer.tagged_blocks.set_data(
        Tag.TYPE_TOOL_OBJECT_SETTING,
        transform=(1.0, 0.0, 0.0, 1.0, *text.origin),
        text_version=50,
        text_data=data,
        warp=warp,
    )
