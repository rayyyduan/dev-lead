"""Pure structural task short-title normalization, Markdown stripping, and summary-task join.

Zero external dependencies, zero natural-language word lists or heuristic text slicing.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

MAX_SHORT_TITLE_CHARS = 32

_MD_HEADING_RE = re.compile(r"^#{1,6}\s+")
_LEADING_BLOCK_RE = re.compile(r"^(?:#{1,6}\s+|>\s*|[-*•▸►]\s+|\d+[.)]\s+|\[[ xX]\]\s+)")
_MD_INLINE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"!\[([^\]]*)\]\([^)]+\)"), r"\1"),
    (re.compile(r"\[([^\]]+)\]\([^)]+\)"), r"\1"),
    (re.compile(r"\*\*([^*]+)\*\*"), r"\1"),
    (re.compile(r"(?<!\w)__([^_]+)__(?!\w)"), r"\1"),
    (re.compile(r"~~([^~]+)~~"), r"\1"),
    (re.compile(r"`([^`]+)`"), r"\1"),
    (re.compile(r"(?<!\*)\*([^\s*](?:[^*]*?[^\s*])?)\*(?!\*)"), r"\1"),
)


def normalize_short_title(raw: str | None, *, max_len: int = MAX_SHORT_TITLE_CHARS) -> str:
    """Trim, collapse whitespace, and bound an explicit task `short_title`."""
    cleaned = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not cleaned:
        return ""
    return cleaned[:max_len].strip() if max_len > 0 and len(cleaned) > max_len else cleaned


def strip_markdown_inline(text: str | None) -> str:
    """Strip Markdown syntax markers into plain text without touching identifier underscores."""
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not s:
        return ""
    for _ in range(4):
        nxt = _LEADING_BLOCK_RE.sub("", s).strip()
        if nxt == s:
            break
        s = nxt
    for pattern, repl in _MD_INLINE_PATTERNS:
        s = pattern.sub(repl, s)
    return re.sub(r"\s+", " ", s.replace("**", "").replace("`", "")).strip()


def _task_priority_key(task: dict[str, Any]) -> tuple[int, int, str]:
    status = str(task.get("status") or "").lower()
    return (0 if status == "active" else (1 if status == "done" else 2), -int(task.get("updated_at_ms") or 0), str(task.get("id") or ""))


def _match_task_for_summary(fname: str, base_id: str, tasks_sorted: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Match a summary purely by `summary_path`, exact `code`, or longest `code` prefix (never cross-binding siblings)."""
    fname_low, base_low = fname.strip().lower(), base_id.strip().lower()
    for task in tasks_sorted:
        sp = str(task.get("summary_path") or "").strip()
        if sp and Path(sp).name.lower() == fname_low:
            return task
    for task in tasks_sorted:
        code = str(task.get("code") or "").strip().lower()
        if code and code == base_low:
            return task
    best_prefix: dict[str, Any] | None = None
    best_len = 0
    for task in tasks_sorted:
        code = str(task.get("code") or "").strip().lower()
        if code and (base_low.startswith(f"{code}-") or base_low.startswith(f"{code}_")) and len(code) > best_len:
            best_len, best_prefix = len(code), task
    return best_prefix


def _extract_heading_and_preview(preview: str) -> tuple[str | None, str]:
    raw_lines = [ln.strip() for ln in str(preview or "").splitlines() if ln.strip()]
    if not raw_lines:
        return None, ""
    first_clean = strip_markdown_inline(raw_lines[0])
    if _MD_HEADING_RE.match(raw_lines[0]):
        return (first_clean or None), (strip_markdown_inline(raw_lines[1]) if len(raw_lines) > 1 else first_clean)
    return None, first_clean


def enrich_recent_summaries(
    conn: sqlite3.Connection | None,
    lead_name: str,
    summaries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach structural `shortTitle`, `taskCode`, `taskTitle`, and `cleanPreview` to each summary."""
    if not summaries:
        return []
    from .store import list_tasks

    tasks_sorted = sorted(list_tasks(conn, lead_name), key=_task_priority_key) if conn is not None else []
    enriched: list[dict[str, Any]] = []
    for item in summaries:
        fname = str(item.get("file") or "").strip()
        base_id = fname[: -len(".summary.md")] if fname.endswith(".summary.md") else Path(fname).stem
        heading_title, clean_preview = _extract_heading_and_preview(str(item.get("preview") or ""))
        matched = _match_task_for_summary(fname, base_id, tasks_sorted)
        if matched is not None:
            short_title = normalize_short_title(matched.get("short_title"))
            task_code = str(matched.get("code") or "").strip() or str(matched.get("id") or "") or None
            task_title = str(matched.get("title") or "").strip() or None
        else:
            short_title, task_code, task_title = "", None, heading_title
        enriched.append({
            **item,
            "shortTitle": short_title,
            "taskCode": task_code,
            "taskTitle": task_title,
            "cleanPreview": clean_preview,
        })
    return enriched


__all__ = ["MAX_SHORT_TITLE_CHARS", "enrich_recent_summaries", "normalize_short_title", "strip_markdown_inline"]
