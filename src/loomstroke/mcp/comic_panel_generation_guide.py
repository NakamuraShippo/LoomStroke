"""Client-facing instructions for generating one image per comic panel."""

from __future__ import annotations

from typing import Any


def panel_image_generation_guide() -> dict[str, Any]:
    return {
        "tool": "loomstroke_generate_panel_images",
        "usesExternalService": True,
        "changesDocument": False,
        "jobTools": ["loomstroke_wait_job", "loomstroke_get_job_status", "loomstroke_cancel_job"],
        "presetTools": [
            "loomstroke_list_ai_effect_presets",
            "loomstroke_get_ai_effect_preset_detail",
        ],
        "instructions": [
            "Use this when the user wants artwork generated for the panels instead of "
            "supplying images. It sends one request per panel to an external image service "
            "and may cost money. It needs privacy/allow_external_services and asks the user "
            "once, stating how many requests the approval covers.",
            "Pick the preset from the presetTools results; never invent presetId. "
            "promptParameterId is the preset parameter that takes the prompt text. Shared "
            "settings go in generation.parameters; a panel's own parameters override them.",
            "Write one prompt per panel describing only that panel's scene. Put what must "
            "stay the same across panels (characters, art style, no lettering) in "
            "stylePrompt; it is appended to every panel prompt. Give each panel the "
            "templateSlot it will occupy and optionally a planPanelId.",
            "Call with dryRun:true first to validate the preset and every panel without "
            "sending anything or asking for approval.",
            "Before choosing size parameters, preview compose_page without any assetId and "
            "read each panel's bounds in panelMap. Generate each image at an aspect ratio "
            "close to its panel so little of it is cropped.",
            "For more than one panel pass waitForCompletion:false. The call returns a jobId "
            "at once; then call loomstroke_wait_job with that jobId and timeoutMs around "
            "20000, and repeat while timedOut is true. The job's result holds the same "
            "panels, composePanels, failed, and retryArguments, filled in as panels finish. "
            "A request that waits for every panel can outlast a client timeout of 30 "
            "seconds; the batch still finishes, so collect it by jobId and never send the "
            "same batch again.",
            "Every result carries jobId, also when the call waited. Stop a running batch "
            "with loomstroke_cancel_job; panels already finished keep their assets.",
            "A panel may carry its own slotAssets (reference images), merged over "
            "generation.slotAssets. A panel without templateSlot is given the smallest free "
            "slot in input order, and that slot is kept in retryArguments.",
            "Every panel is validated before the first request, so a bad parameter stops "
            "the batch with nothing sent. Panels are generated in order.",
            "A panel the service cancelled or rejected for credentials is not sent again "
            "within the call; it is returned as cancelled or failed after one attempt.",
            "A panel that fails is returned with status failed and no assetId. Nothing is "
            "substituted for it. maxAttempts (1 to 3) retries inside the call; "
            "retryArguments in the result repeats only the failed panels in a new call.",
            "Merge composePanels into the panels of a compose_page preview by templateSlot "
            "and add balloons there. For a page that already has panels, pass the assetId "
            "values to place_images instead. Then look at the page with "
            "loomstroke_inspect_image before reporting it finished.",
            "Do not report artwork as generated for a failed panel, and do not start "
            "another paid batch without telling the user what failed.",
        ],
        "example": {
            "tool": "loomstroke_generate_panel_images",
            "arguments": {
                "generation": {"presetId": "preset_from_list", "promptParameterId": "prompt"},
                "stylePrompt": "Black and white manga, same two characters, no text.",
                "maxAttempts": 2,
                "dryRun": True,
                "waitForCompletion": False,
                "panels": [
                    {
                        "planPanelId": "opening",
                        "templateSlot": 1,
                        "prompt": "A quiet street at dawn, wide shot.",
                    },
                    {
                        "planPanelId": "greeting",
                        "templateSlot": 2,
                        "prompt": "Two friends meet at the corner, medium shot.",
                    },
                ],
            },
        },
        "resultFields": [
            "structuredContent.jobId",
            "structuredContent.status",
            "structuredContent.allCompleted",
            "structuredContent.panels",
            "structuredContent.failed",
            "structuredContent.composePanels",
            "structuredContent.retryArguments",
        ],
    }


__all__ = ["panel_image_generation_guide"]
