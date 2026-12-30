"""Declarative extension entrypoint for `ext.harnesses` (4 host RuntimeDrivers + Antigravity Session PA)."""

from __future__ import annotations


def register_harness_extensions() -> None:
    from plugins.harnesses import register_harness_extensions as _register

    _register()
