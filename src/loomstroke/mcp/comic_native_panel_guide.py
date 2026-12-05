"""Client-facing instructions for building an editable manuscript with native panels."""

from __future__ import annotations

from typing import Any


def native_panel_page_guide() -> dict[str, Any]:
    return {
        "requiresConfirmationCallback": True,
        "requiresLiveCanvas": True,
        "includesArtworkPixels": True,
        "steps": [
            {
                "tool": "loomstroke_get_capabilities",
                "instructions": "Continue only when features.comicPanelEditing is true. "
                "It needs an open document connected to a canvas.",
            },
            {
                "tool": "loomstroke_new_document",
                "instructions": "Prepare the page. Create a document with the page's "
                "width, height, and dpi, or keep the open document and select the target "
                "page. Register artwork with loomstroke_import_asset or find it with "
                "loomstroke_list_assets. To generate the artwork instead, see "
                "panelImageGeneration.",
            },
            {
                "tool": "loomstroke_get_panels",
                "instructions": "Read the current panels, templates, and revision. If the "
                "page already has panels, follow existingPageSteps instead of composing.",
            },
            {
                "tool": "loomstroke_preview_panel_edit",
                "instructions": "On a page without panels, plan everything at once with "
                "action compose_page: a templateId, readingDirection, and panels addressed "
                "by templateSlot with an assetId and balloons each. See composePage. Nothing "
                "changes yet; check panelMap, proposedPanels, and proposedBalloons.",
            },
            {
                "tool": "loomstroke_apply_panel_edit",
                "instructions": "Pass the unchanged changeset and approvalTicket. The whole "
                "page lands as one Undo entry. Keep panelMap (the real panelId, "
                "imageLayerId, and balloonIds per templateSlot) and revision.",
            },
            {
                "tool": "loomstroke_get_panels",
                "instructions": "Confirm each panel's contents and balloons. textFits false "
                "on a balloon means part of its text is not drawn.",
            },
            {
                "tool": "loomstroke_inspect_image",
                "instructions": "Look at the result. Call with no arguments for the active "
                "page, or with panelId for one panel. Compare what you see with the script "
                "before reporting the page as finished.",
            },
            {
                "tool": "loomstroke_preview_panel_edit",
                "instructions": "Fix what looked wrong with update_balloon, delete_balloon, "
                "add_balloons, or place_images, using panelId and balloonId from "
                "loomstroke_get_panels; then apply and look again. Only the fields you pass "
                "change.",
            },
            {
                "tool": "loomstroke_save_document",
                "instructions": "Save the manuscript as .lstroke under allowed roots.",
            },
        ],
        "existingPageSteps": [
            {
                "tool": "loomstroke_get_panels",
                "instructions": "Read the panels the page already has: their panelId, "
                "bounds, contents, balloons, and the revision. Pass revision as "
                "expectedRevision to the next preview. These steps change a page that "
                "already has panels; a page without panels is composed with steps instead.",
            },
            {
                "tool": "loomstroke_preview_panel_edit",
                "instructions": "Place all artwork at once with action place_images: "
                "placements lists a real panelId and a registered assetId per image, with "
                "fitPolicy cover or contain. Each image is clipped by its panel and stays "
                "a movable layer inside it. Use place_image for a single image. An image goes "
                "behind the balloons already in the panel, so dialogue stays readable; pass "
                "belowBalloons:false only for artwork that must cover them. For replacement, "
                "use replaceExisting:true and check panelFramePreview.replacedLayerIds. "
                "Use focal {x:1,y:0.5} to keep the right edge of a wide cover image.",
            },
            {
                "tool": "loomstroke_apply_panel_edit",
                "instructions": "Apply the placement. All images land as one Undo entry; "
                "operationRecords[0].placements lists the created layerId per panel. If "
                "any image is missing or cannot be decoded, nothing is placed.",
            },
            {
                "tool": "loomstroke_preview_panel_edit",
                "instructions": "Add dialogue with action add_balloons. Each entry needs "
                "panelId and text; see balloons for position, tail, and speaker options. A "
                "silent panel simply gets no entry. Inspect proposedBalloons and its "
                "warnings before applying.",
            },
            {
                "tool": "loomstroke_apply_panel_edit",
                "instructions": "Apply the balloons as one Undo entry. "
                "operationRecords[0].balloons lists the created balloonId values.",
            },
            {
                "tool": "loomstroke_get_panels",
                "instructions": "Confirm each panel's contents and balloons after applying.",
            },
            {
                "tool": "loomstroke_inspect_image",
                "instructions": "Look at the result. Call with no arguments for the active "
                "page, or with panelId for one panel. Compare what you see with the script "
                "before reporting the page as finished.",
            },
            {
                "tool": "loomstroke_preview_panel_edit",
                "instructions": "Fix what looked wrong with action update_balloon or "
                "delete_balloon, using panelId and balloonId from loomstroke_get_panels, "
                "then apply and look again. Only the fields you pass change.",
            },
        ],
        "instructions": [
            "Use the panelId values returned by the server. Template order and reading "
            "order can differ; never assume panel-1 is the first panel the reader sees.",
            "A stale or edited changeset is rejected. Preview again after any change to "
            "the document.",
            "To revert, use normal Undo. Each applied panel edit is one history entry.",
        ],
        "historyTools": ["loomstroke_get_history_state", "loomstroke_undo", "loomstroke_redo"],
    }


def native_balloon_guide() -> dict[str, Any]:
    return {
        "readTool": "loomstroke_get_panels",
        "instructions": [
            "Balloons made here are native: a body shape with a tail and a linked text "
            "object, grouped inside the panel. They stay editable in the app.",
            "Text is vertical by default, as in Japanese manga, with columns advancing "
            "right to left. Pass vertical:false for horizontal text, or columnFlow:ltr for "
            "left-to-right columns. fontSizePt defaults to 20.",
            "fontFamily selects the typeface. paddingPx is uniform inner padding in page "
            "pixels (initially 18) for the native inscribed text frame. A manually set "
            "text frame keeps its geometry. Auto-sizing uses the selected font and padding.",
            "A body sized from its text (anchor, center, or no position) is measured with "
            "the canvas text layout, wraps into more columns to stay inside its panel, and "
            "always shows the whole text. loomstroke_get_panels reports textFits per "
            "balloon.",
            "Choose at most one position: anchor (a corner or side of the panel, sized "
            "from the text), center (sized from the text around a point), or bodyRect (an "
            "exact body that is kept as given). With none, balloons take the panel's "
            "corners in order starting top-right.",
            "Coordinates are page pixels. Pass space:panel to give them as fractions of "
            "the panel bounds instead, where 0,0 is the panel's top-left and 1,1 its "
            "bottom-right. space applies to bodyRect, center, and tailTarget alike.",
            "tailTarget is where the tail tip points, usually the speaker's mouth. Without "
            "it, a balloon sized from its text points toward the panel centre from just "
            "outside its body.",
            "Pass tailEnabled:false to hide the tail. Its target is remembered for a later "
            "tailEnabled:true. Setting a new tailTarget shows the tail unless tailEnabled:false "
            "is also passed. The native spiky shape does not draw a separate tail.",
            "speaker records who is talking. Give a panel one entry per utterance when the "
            "speaker changes.",
            "A proposed balloon with the balloon_text_may_not_fit warning has a body too "
            "small for its text. Enlarge bodyRect, lower fontSizePt, or shorten the text.",
            "The panel clips its balloons. A body sized from text is shifted just enough to "
            "stay inside the panel, also when update_balloon makes it grow. An exact "
            "bodyRect is not moved: the balloon_extends_outside_panel warning and "
            "insidePanel false in loomstroke_get_panels mean part of it is cut off.",
            "For clouds and spikes, insidePanel checks the actual body curves and stroke "
            "against the panel's inset content boundary, including inclined edges. A "
            "balloon near an inclined edge may need to be moved. The tail is excluded.",
            "update_balloon changes only the fields passed. A text-only update keeps the "
            "balloon's tail, speaker, and text formatting; other balloons are untouched. An "
            "auto-sized body (autoSize true) is re-fitted to the new text around the same "
            "centre; an exact bodyRect is kept and reports the warning if the text no "
            "longer fits.",
        ],
        "examples": [
            {
                "tool": "loomstroke_preview_panel_edit",
                "arguments": {
                    "action": "add_balloons",
                    "balloons": [
                        {
                            "panelId": "panel-2",
                            "text": "Good morning.",
                            "speaker": "Aki",
                            "anchor": "top-right",
                            "tailTarget": {"x": 0.6, "y": 0.7},
                            "space": "panel",
                        },
                        {
                            "panelId": "panel-2",
                            "text": "You are early.",
                            "speaker": "Ben",
                            "bodyRect": {"x": 0.05, "y": 0.1, "width": 0.3, "height": 0.5},
                            "space": "panel",
                        },
                    ],
                },
            },
            {
                "tool": "loomstroke_preview_panel_edit",
                "arguments": {
                    "action": "update_balloon",
                    "panelId": "panel-2",
                    "balloonId": "b0123abcd",
                    "text": "Good morning!",
                },
            },
            {
                "tool": "loomstroke_preview_panel_edit",
                "arguments": {
                    "action": "place_images",
                    "fitPolicy": "cover",
                    "placements": [
                        {"panelId": "panel-1", "assetId": "asset_first"},
                        {"panelId": "panel-2", "assetId": "asset_second"},
                    ],
                },
            },
        ],
    }


def visual_inspection_guide() -> dict[str, Any]:
    return {
        "tool": "loomstroke_inspect_image",
        "fallbackTool": "loomstroke_export_asset",
        "changesDocument": False,
        "instructions": [
            "The tool returns two content blocks: JSON metadata, then a PNG image block. "
            "Pass assetId for a registered asset, pageId for a page (omit it for the active "
            "page), and optionally panelId to crop the active page to one panel.",
            "The image is shrunk so its long side fits maxDimension (default 1024, allowed "
            "64 to 4096) and is never enlarged. To turn a pixel in the returned image into "
            "page coordinates, compute cropRect.x + px * scale.x and cropRect.y + py * "
            "scale.y. sourceDimensions is the full source size.",
            "Page and panel results carry revision. Pass it as expectedRevision to "
            "loomstroke_preview_panel_edit so an edit made from what you saw is rejected if "
            "the document changed meanwhile.",
            "The call registers no asset or job and does not touch the document or Undo "
            "history.",
            "If the client cannot display image content blocks, write the pixels to a file "
            "instead: pass assetId, outputPath under allowed roots, and overwrite:false to "
            "loomstroke_export_asset, then open the file with the client's image viewer. If "
            "neither works, report results without claiming visual verification.",
        ],
        "examples": [
            {"tool": "loomstroke_inspect_image", "arguments": {}},
            {
                "tool": "loomstroke_inspect_image",
                "arguments": {"panelId": "panel-1", "maxDimension": 768},
            },
        ],
    }


def native_panel_limitations() -> dict[str, Any]:
    return {
        "panelEditingConnected": True,
        "projectPanelsConnected": False,
        "panels": ["Comic Assets", "Comic Project", "Comic Workflow"],
        "instructions": "Native clipped panels are available through nativePanelPage: "
        "create, split, merge, resize, delete, image placement, and native balloons with "
        "dialogue all work over MCP. "
        "What is not connected is the app's Comic Assets library, Comic Project "
        "management, and Comic Workflow progress tracking. Separately, objects made by "
        "the Comic PCT changeset in the editable section are plain vector and text "
        "objects; they are not native panels and the native Comic controller is not "
        "guaranteed to edit them.",
    }


__all__ = [
    "native_balloon_guide",
    "native_panel_limitations",
    "native_panel_page_guide",
    "visual_inspection_guide",
]
