"""Backward-compatibility facade re-exporting builtin `AntigravityPlugin`."""

from __future__ import annotations

from .loader import load_builtin_harness_class

AntigravityPlugin = load_builtin_harness_class("harness-antigravity", "AntigravityPlugin")

__all__ = ["AntigravityPlugin"]
