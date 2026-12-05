"""Build editable rows for the channel records stored on an imported Levels layer."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from PySide6.QtWidgets import QFormLayout, QGroupBox, QWidget

from loomstroke.core.filters import FilterParamSchema
from loomstroke.ui.translations import translated_literal_domain

_CHANNELS = (("red", "Red"), ("green", "Green"), ("blue", "Blue"))
_LEVEL_KEYS = ("in_black", "in_white", "gamma", "out_black", "out_white")


def levels_channel_keys(filter_type: str, params: Mapping[str, Any]) -> tuple[str, ...]:
    if filter_type != "levels":
        return ()
    return tuple(
        key
        for channel, _ in _CHANNELS
        for field in _LEVEL_KEYS
        if (key := f"{channel}_{field}") in params
    )


def add_levels_channel_rows(
    form: QFormLayout,
    schemas: list[FilterParamSchema],
    keys: tuple[str, ...],
    create_widget: Callable[[FilterParamSchema], QWidget | None],
    translate_label: Callable[[str], str],
) -> dict[str, QWidget]:
    widgets = {}
    for channel, title in _CHANNELS:
        rows = [(key, schema) for schema in schemas if (key := f"{channel}_{schema.key}") in keys]
        if not rows:
            continue
        group = QGroupBox(translated_literal_domain("ChannelsPanel", title, use_fallback=True))
        channel_form = QFormLayout(group)
        channel_form.setRowWrapPolicy(form.rowWrapPolicy())
        channel_form.setFieldGrowthPolicy(form.fieldGrowthPolicy())
        for key, schema in rows:
            minimum = 0.1 if schema.key == "gamma" else schema.min_val
            widget = create_widget(replace(schema, key=key, min_val=minimum))
            if widget is not None:
                channel_form.addRow(translate_label(schema.label), widget)
                widgets[key] = widget
        form.addRow(group)
    return widgets
