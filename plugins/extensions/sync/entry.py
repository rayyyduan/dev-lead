"""Declarative extension entrypoint for `ext.sync`."""

from __future__ import annotations


def register_sync_extension() -> None:
    from plugins.extensions.sync import register_sync_extension as _register

    _register()
