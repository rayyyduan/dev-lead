"""Layer 2 pluggable Harness adapter facade backed by builtin & user plugin manifests."""

from __future__ import annotations

import importlib
from typing import Any

from .base import EventKind, HarnessPlugin, NormalizedEvent, default_badge_spec, render_hook_config_spec
from .loader import discover_harness_manifests
from .registry import (
    DEFAULT_PLUGIN_NAME,
    detect_plugin,
    get_harness_aliases,
    get_harness_metadata,
    get_plugin,
    list_harness_specs,
    list_plugins,
    register_plugin,
    unregister_plugin,
)

_LAZY_PLUGIN_CLASSES: dict[str, tuple[str, str]] = {
    "AntigravityPlugin": (".antigravity", "AntigravityPlugin"),
    "ClaudePlugin": (".claude", "ClaudePlugin"),
    "CodexPlugin": (".codex", "CodexPlugin"),
    "CursorPlugin": (".cursor", "CursorPlugin"),
}


def register_harness_extensions() -> None:
    """Register builtin host RuntimeDrivers and Antigravity Session PA with Layer 1 `core/`."""
    from .antigravity_sessions import register_antigravity_session_provider
    from .runtime_drivers import register_builtin_runtime_drivers

    register_builtin_runtime_drivers()
    register_antigravity_session_provider()


def __getattr__(name: str) -> Any:
    target = _LAZY_PLUGIN_CLASSES.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    val = getattr(importlib.import_module(mod_name, __name__), attr_name)
    globals()[name] = val
    return val


__all__ = [
    "AntigravityPlugin",
    "ClaudePlugin",
    "CodexPlugin",
    "CursorPlugin",
    "DEFAULT_PLUGIN_NAME",
    "EventKind",
    "HarnessPlugin",
    "NormalizedEvent",
    "default_badge_spec",
    "detect_plugin",
    "discover_harness_manifests",
    "get_harness_aliases",
    "get_harness_metadata",
    "get_plugin",
    "list_harness_specs",
    "list_plugins",
    "register_harness_extensions",
    "register_plugin",
    "render_hook_config_spec",
    "unregister_plugin",
]
