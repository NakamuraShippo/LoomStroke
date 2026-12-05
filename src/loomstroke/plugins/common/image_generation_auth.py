"""Authentication failures shared by the paid image generation services."""

AUTH_ERROR_CLASS = "auth"


class ImageGenerationAuthenticationError(RuntimeError):
    """An absent credential or rejected provider request with a safe diagnostic."""
