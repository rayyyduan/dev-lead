"""Backward-compatibility facade re-exporting builtin `CodexPlugin`."""

from __future__ import annotations

from .loader import load_builtin_harness_class

CodexPlugin = load_builtin_harness_class("harness-codex", "CodexPlugin")

__all__ = ["CodexPlugin"]
