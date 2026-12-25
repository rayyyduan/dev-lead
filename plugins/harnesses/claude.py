"""Backward-compatibility facade re-exporting builtin `ClaudePlugin`."""

from __future__ import annotations

from .loader import load_builtin_harness_class

ClaudePlugin = load_builtin_harness_class("harness-claude", "ClaudePlugin")

__all__ = ["ClaudePlugin"]
