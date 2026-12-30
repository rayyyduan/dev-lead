"""Read-only harness manifest + SQLite metadata reader facade.

Delegates to `core.utils` so Layer 1 never reverse-imports `plugins.harnesses`.
"""

from __future__ import annotations

from core.utils import (
    DEFAULT_HARNESS as DEFAULT_HARNESS_ID,
    collect_harness_specs_disk_and_db,
    normalize_harness_meta,
)

__all__ = [
    "DEFAULT_HARNESS_ID",
    "collect_harness_specs_disk_and_db",
    "normalize_harness_meta",
]
