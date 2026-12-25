"""Backward-compatibility facade re-exporting builtin `CursorPlugin`."""

from __future__ import annotations

from .loader import load_builtin_harness_class

CursorPlugin = load_builtin_harness_class("harness-cursor", "CursorPlugin")

__all__ = ["CursorPlugin"]
