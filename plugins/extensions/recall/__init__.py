"""Optional cross-session transcript recall & in-memory turn guard extension (`plugins/extensions/recall/`).

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

from core.extensions import register_recall_provider, register_turn_guard_provider

from . import transcript_search as _transcript_search
from .transcript_search import (
    DEFAULT_MAX_BYTES,
    DEFAULT_TIME_BUDGET_MS,
    POINTER_TOKEN_BUDGET,
    RARE_MAX_SESSIONS,
    VERY_RARE_MAX_SESSIONS,
    QueryTerm,
    extract_date_window,
    extract_query_terms,
    parse_local_date_ms,
    precheck_recall,
    read_transcript_context,
    render_recall_pointers,
    search_transcripts,
    sync_transcript_file,
)
from .turn_guard import (
    DEFAULT_HARD_BLOCK_AT,
    DEFAULT_MAX_SESSIONS,
    DEFAULT_REVIEW_WARN_AT,
    DEFAULT_SOFT_WARN_AT,
    ENV_TURN_GUARD_MODE,
    SAME_ERROR_PIVOT_THRESHOLD,
    TOTAL_ERROR_PIVOT_THRESHOLD,
    TurnBudgetTracker,
    _DEFAULT_TRACKER,
    check_silent_close,
    classify_first_lookup,
    is_counted_tool,
    register_first_lookup_rule,
)


def register_recall_extension() -> None:
    """Register transcript recall & turn guard providers with Layer 1 `core.extensions`."""
    register_recall_provider(_transcript_search)
    register_turn_guard_provider(TurnBudgetTracker, default_tracker=_DEFAULT_TRACKER)


register_recall_extension()

__all__ = [
    "DEFAULT_HARD_BLOCK_AT",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_SESSIONS",
    "DEFAULT_REVIEW_WARN_AT",
    "DEFAULT_SOFT_WARN_AT",
    "DEFAULT_TIME_BUDGET_MS",
    "ENV_TURN_GUARD_MODE",
    "POINTER_TOKEN_BUDGET",
    "QueryTerm",
    "RARE_MAX_SESSIONS",
    "SAME_ERROR_PIVOT_THRESHOLD",
    "TOTAL_ERROR_PIVOT_THRESHOLD",
    "TurnBudgetTracker",
    "VERY_RARE_MAX_SESSIONS",
    "_DEFAULT_TRACKER",
    "check_silent_close",
    "classify_first_lookup",
    "extract_date_window",
    "extract_query_terms",
    "is_counted_tool",
    "parse_local_date_ms",
    "precheck_recall",
    "read_transcript_context",
    "register_first_lookup_rule",
    "register_recall_extension",
    "render_recall_pointers",
    "search_transcripts",
    "sync_transcript_file",
]
