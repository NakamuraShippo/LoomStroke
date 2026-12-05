"""Client-facing instructions for composing a whole comic page in one approved edit."""

from __future__ import annotations

from typing import Any


def compose_page_guide() -> dict[str, Any]:
    return {
        "tool": "loomstroke_preview_panel_edit",
        "action": "compose_page",
        "requiresEmptyPage": True,
        "instructions": [
            "compose_page fills a page that has no panels yet: it creates the panels, "
            "places one image per listed panel, and adds native balloons. It is one "
            "preview, one approval, and one Undo entry.",
            "Give templateId (single, 2v, 2h, 3, 4, yonkoma, 6) or a layout, optional "
            "gutterPx and marginPx, readingDirection (rtl by default, as in Japanese manga), "
            "and panels.",
            "Address panels by templateSlot, the 1-based position in reading order: slot 1 "
            "is the panel read first. With rtl on a 2x2 layout that is the top-right panel. "
            "Do not guess panelId values; the order of the panels array does not matter.",
            "Each panels entry may carry planPanelId (your own label, echoed back), assetId "
            "with fitPolicy and name, and balloons. A balloon here takes the same fields as "
            "add_balloons except panelId. Leave balloons out for a silent panel; panels you "
            "do not list are created empty.",
            "The preview changes nothing. panelFramePreview.panelMap shows, per templateSlot, "
            "the real panelId, bounds, readingOrder, and what will be placed; "
            "proposedBalloons shows each balloon's body and any warnings. Layer and balloon "
            "ids are assigned when the edit is applied, so the preview does not list them.",
            "Pass the unchanged changeset and approvalTicket to loomstroke_apply_panel_edit. "
            "The result's panelMap adds contentGroupId, imageLayerId, and balloonIds per "
            "slot, and revision is the document revision after the edit.",
            "It is all or nothing. A missing or undecodable image, a templateSlot the layout "
            "does not have, or a balloon outside its panel is reported before anything "
            "changes; a failure while applying rolls the whole page back.",
            "The ticket is bound to the document, page, and revision it was previewed on. "
            "After a page switch, another edit, or a successful apply it is rejected; "
            "preview again.",
            "On a page that already has panels compose_page is blocked. Use place_images, "
            "add_balloons, update_balloon, delete_balloon, and the panel actions there.",
        ],
        "example": {
            "tool": "loomstroke_preview_panel_edit",
            "arguments": {
                "action": "compose_page",
                "templateId": "4",
                "readingDirection": "rtl",
                "panels": [
                    {"planPanelId": "opening", "templateSlot": 1, "assetId": "asset_first"},
                    {
                        "planPanelId": "greeting",
                        "templateSlot": 2,
                        "assetId": "asset_second",
                        "balloons": [
                            {
                                "text": "Good morning.",
                                "speaker": "Aki",
                                "anchor": "top-right",
                                "tailTarget": {"x": 0.6, "y": 0.7},
                                "space": "panel",
                            },
                            {"text": "You are early.", "speaker": "Ben", "anchor": "top-left"},
                        ],
                    },
                    {"planPanelId": "silence", "templateSlot": 3, "assetId": "asset_third"},
                    {"planPanelId": "ending", "templateSlot": 4, "assetId": "asset_fourth"},
                ],
            },
        },
        "resultFields": [
            "structuredContent.panelMap",
            "structuredContent.revision",
            "structuredContent.panelFrames",
            "structuredContent.operationRecords",
        ],
    }


__all__ = ["compose_page_guide"]
