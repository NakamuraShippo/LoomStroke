"""Load the required Rust engine, or say plainly why the application cannot run."""

from __future__ import annotations

from functools import cache
from importlib import import_module
from types import ModuleType

_EXTENSION = "_loomstroke_engine"
# Raise this together with ENGINE_API_VERSION in native/loomstroke-engine/src/lib.rs whenever
# a signature or the arithmetic of the engine changes, so sources never drive another binary.
ENGINE_API_VERSION = 18
_REPAIR = (
    "Update or reinstall LoomStroke so that its files match, "
    "or build the engine with scripts/build_engine_extension.py."
)


class EngineUnavailableError(RuntimeError):
    """The engine extension is absent, broken or of another API version."""


@cache
def load_engine() -> ModuleType:
    """Return the engine extension. A failure is raised on every call and never hidden."""
    qualified_name = f"{__package__}.{_EXTENSION}"
    try:
        module = import_module(qualified_name)
    except (ImportError, OSError) as exc:
        if isinstance(exc, ModuleNotFoundError) and exc.name == qualified_name:
            reason = f"The LoomStroke engine ({_EXTENSION}) is missing for this Python."
        else:
            reason = f"The LoomStroke engine ({_EXTENSION}) failed to load: {exc}."
        raise EngineUnavailableError(f"{reason} {_REPAIR}") from exc
    found = getattr(module, "ENGINE_API_VERSION", None)
    if found != ENGINE_API_VERSION:
        raise EngineUnavailableError(
            f"The LoomStroke engine ({_EXTENSION}) has API version {found} "
            f"but {ENGINE_API_VERSION} is required. {_REPAIR}"
        )
    return module
