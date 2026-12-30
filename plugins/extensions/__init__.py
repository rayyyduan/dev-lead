"""Unified Layer 2 bootstrap registering optional extensions & builtin host harnesses into `core/`."""

from __future__ import annotations


def register_all_extensions() -> None:
    """Idempotently register all builtin harness drivers, session PA, sync, recall, and turn guard."""
    from plugins.harnesses import register_harness_extensions
    from plugins.extensions.recall import register_recall_extension
    from plugins.extensions.sync import register_sync_extension

    register_harness_extensions()
    register_sync_extension()
    register_recall_extension()


__all__ = ["register_all_extensions"]
