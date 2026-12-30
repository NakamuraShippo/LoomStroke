"""The `deep_color` section of a `.lstroke 2.1.0` manifest; the rest uses the v1 validator."""

from __future__ import annotations

import json
from typing import Any

_SCHEMA = r"""
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "LoomStroke deep colour v2.1 envelope",
  "type": "object",
  "required": ["format", "format_version", "pages", "deep_color"],
  "properties": {
    "format": {"const": "LoomStrokeDocument"},
    "format_version": {"const": "2.1.0"},
    "deep_color": {
      "type": "object",
      "additionalProperties": false,
      "required": ["mode", "layers"],
      "properties": {
        "mode": {"enum": ["rgba16"]},
        "layers": {
          "type": "array", "minItems": 1, "maxItems": 10000,
          "items": {
            "type": "object", "additionalProperties": false,
            "required": ["page_id", "layer_id", "width", "height"],
            "properties": {
              "page_id": {"type": "string", "minLength": 1, "maxLength": 64},
              "layer_id": {"type": "string", "minLength": 1, "maxLength": 256},
              "width": {"$ref": "#/$defs/side"},
              "height": {"$ref": "#/$defs/side"},
              "content": {
                "type": "object", "additionalProperties": false,
                "required": ["x", "y", "width", "height", "planes"],
                "properties": {
                  "x": {"type": "integer", "minimum": 0, "maximum": 67108864},
                  "y": {"type": "integer", "minimum": 0, "maximum": 67108864},
                  "width": {"$ref": "#/$defs/side"},
                  "height": {"$ref": "#/$defs/side"},
                  "planes": {
                    "type": "array", "minItems": 4, "maxItems": 4,
                    "items": {
                      "type": "object", "additionalProperties": false,
                      "required": ["channel", "member", "sha256"],
                      "properties": {
                        "channel": {"enum": ["r", "g", "b", "a"]},
                        "member": {
                          "type": "string",
                          "pattern": "^pages/[A-Za-z0-9_-]{1,64}/deep/[a-f0-9]{32}_[rgba]\\.png$"
                        },
                        "sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"}
                      }
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
  },
  "$defs": {"side": {"type": "integer", "minimum": 1, "maximum": 67108864}}
}
"""


class DeepColorManifestSchema:
    @staticmethod
    def load() -> dict[str, Any]:
        schema: dict[str, Any] = json.loads(_SCHEMA)
        return schema
