"""Layer 2 pluggable Harness adapter package (`antigravity`, `claude`, `codex`, `cursor`, + custom)."""

from __future__ import annotations

from .antigravity import AntigravityPlugin
from .base import EventKind, HarnessPlugin, NormalizedEvent
from .claude import ClaudePlugin
from .codex import CodexPlugin
from .cursor import CursorPlugin
from .registry import (
    DEFAULT_PLUGIN_NAME,
    detect_plugin,
    get_plugin,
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
    "detect_plugin",
    "get_plugin",
    "list_plugins",
    "register_plugin",
    "unregister_plugin",
]
