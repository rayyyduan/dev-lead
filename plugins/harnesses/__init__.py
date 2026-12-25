"""Layer 2 pluggable Harness adapter facade backed by builtin & user plugin manifests."""

from __future__ import annotations

from .antigravity import AntigravityPlugin
from .base import EventKind, HarnessPlugin, NormalizedEvent, default_badge_spec, render_hook_config_spec
from .claude import ClaudePlugin
from .codex import CodexPlugin
from .cursor import CursorPlugin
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
    "register_plugin",
    "render_hook_config_spec",
    "unregister_plugin",
]
