"""Declarative extension entrypoint for `ext.recall`."""

from __future__ import annotations


def register_recall_extension() -> None:
    from plugins.extensions.recall import register_recall_extension as _register

    _register()
