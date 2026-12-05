"""NovelAI capabilities shared by the panel and the request builder."""

V5_FULL = "nai-diffusion-5-full"
V5_CURATED = "nai-diffusion-5-curated"
V5_MEDIUM = "nai-diffusion-5-full-medium"
V5_MODELS = frozenset({V5_FULL, V5_CURATED, V5_MEDIUM})
V45_MODELS = frozenset({"nai-diffusion-4-5-full", "nai-diffusion-4-5-curated"})
MEDIUM_STEPS = 14
MEDIUM_SAMPLER = "k_euler_ancestral"
IMAGE_GENERATION_KINDS = frozenset({"generate", "img2img", "inpaint"})
PRECISE_REFERENCE_TYPES = (
    ("Character Reference", "character"),
    ("Style Reference", "style"),
    ("Character and Style", "character&style"),
    ("Outfit Reference", "costume"),
)
_LEGACY_REFERENCE_TYPES = frozenset(value for _, value in PRECISE_REFERENCE_TYPES[:-1])
OUTFIT_PREFERENCE_TYPES = frozenset({"character", "character&style"})


def base_model(model: str) -> str:
    return model.removesuffix("-inpainting")


def supports_reference(model: str, kind: str, reference_type: str) -> bool:
    if kind not in IMAGE_GENERATION_KINDS:
        return False
    model = base_model(model)
    if model in V45_MODELS:
        return reference_type == "vibe" or reference_type in _LEGACY_REFERENCE_TYPES
    # The public image endpoint rejects director references on Medium Effort.
    return (
        model in {V5_FULL, V5_CURATED}
        and kind != "inpaint"
        and (reference_type == "costume" or reference_type in _LEGACY_REFERENCE_TYPES)
    )


def supports_transparency(model: str, kind: str) -> bool:
    model = base_model(model)
    return (
        model in V5_MODELS
        and kind in IMAGE_GENERATION_KINDS
        and (model != V5_CURATED or kind != "inpaint")
    )


def v5_reference_caption(reference_type: str, same_outfit: bool) -> str:
    if reference_type == "character" and same_outfit:
        return "character_mainoutfit"
    if reference_type == "character&style" and not same_outfit:
        return "character&style_anyoutfit"
    return reference_type
