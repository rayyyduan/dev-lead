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
    """Match a summary purely by `summary_path`, exact `code`/`id`, or longest `code` prefix (never cross-binding siblings)."""
    fname_low, base_low = fname.strip().lower(), base_id.strip().lower()
    for task in tasks_sorted:
        sp = str(task.get("summary_path") or "").strip()
        if sp and Path(sp).name.lower() == fname_low:
            return task
    for task in tasks_sorted:
        code = str(task.get("code") or "").strip().lower()
        tid = str(task.get("id") or "").strip().lower()
        if (code and code == base_low) or (tid and tid == base_low):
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
    *,
    tasks: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Attach structural `shortTitle`, `taskCode`, `taskTitle`, and `cleanPreview` to each summary."""
    if not summaries:
        return []
    if tasks is not None:
        raw_tasks = tasks
    elif conn is not None:
        from .store import list_tasks
        raw_tasks = list_tasks(conn, lead_name)
    else:
        raw_tasks = []

    tasks_sorted = sorted(raw_tasks, key=_task_priority_key)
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


_DISPLAY_STATUS_ORDER: dict[str, int] = {
    "needs_attention": 0,
    "in_progress": 1,
    "todo": 2,
    "failed": 3,
    "done": 4,
    "cancelled": 5,
}


def _resolve_effective_lifecycle(task: dict[str, Any]) -> tuple[str, str]:
    raw_status = str(task.get("status") or "active").strip().lower()
    lifecycle = str(task.get("lifecycle_state") or "").strip().lower()
    if not lifecycle:
        if raw_status == "done":
            lifecycle = "delivered"
        elif raw_status == "cancelled":
            lifecycle = "cancelled"
        elif task.get("queued"):
            lifecycle = "queued"
        else:
            lifecycle = "running"
    return raw_status, lifecycle


def _is_completed_task(task: dict[str, Any]) -> bool:
    raw_status, lifecycle = _resolve_effective_lifecycle(task)
    return raw_status == "done" or lifecycle in ("delivered", "archived")


def _is_terminal_task(task: dict[str, Any]) -> bool:
    raw_status, lifecycle = _resolve_effective_lifecycle(task)
    return raw_status in ("done", "cancelled") or lifecycle in ("delivered", "archived", "cancelled")


def resolve_task_display_status(
    task: dict[str, Any],
    health_item: dict[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    """Deterministically map DB task state + Watchdog health to `(status, label, tone, detail)`."""
    raw_status, lifecycle = _resolve_effective_lifecycle(task)
    if lifecycle == "failed":
        return "failed", "失败", "danger", ""
    if raw_status == "cancelled" or lifecycle == "cancelled":
        return "cancelled", "已取消", "muted", ""
    if raw_status == "done" or lifecycle in ("delivered", "archived"):
        return "done", "已完成", "done", ""

    health_status = str((health_item or {}).get("healthStatus") or "").strip().lower()
    if health_status == "ready_to_collect" or lifecycle == "awaiting_review":
        return "needs_attention", "待确认", "ready", "待验收"
    if health_status == "blocked":
        deps = [str(d).strip() for d in ((health_item or {}).get("blockingDeps") or []) if str(d).strip()]
        detail = f"等 {', '.join(deps)}" if deps else "等待前置"
        return "needs_attention", "待确认", "amber", detail
    if lifecycle == "waiting_decision":
        return "needs_attention", "待确认", "amber", "待拍板"
    if lifecycle == "waiting_external":
        return "needs_attention", "待确认", "amber", "等外部回复"
    if lifecycle in ("captured", "queued"):
        detail = "可启动" if health_status == "next_ready" else ""
        return "todo", "未处理", "muted", detail
    if health_status == "stalled":
        return "needs_attention", "待确认", "amber", "疑似停滞"
    return "in_progress", "处理中", "active", ""


def build_unified_instance_tasks(
    all_tasks: list[dict[str, Any]],
    health_tasks: list[dict[str, Any]],
    scanned_summaries: list[dict[str, Any]],
    *,
    terminal_limit: int = 5,
    orphan_limit: int = 4,
) -> dict[str, Any]:
    """Build task-centric overview `tasks[]`, `completedTaskCount`, and `orphanSummaries[]`."""
    health_by_id = {str(h.get("id") or ""): h for h in health_tasks if h.get("id")}
    completed_count = sum(1 for t in all_tasks if _is_completed_task(t))

    active_rows = [t for t in all_tasks if not _is_terminal_task(t)]
    terminal_rows = [t for t in all_tasks if _is_terminal_task(t)]
    terminal_rows.sort(
        key=lambda t: (
            -int(t.get("updated_at_ms") or 0),
            -int(t.get("completed_at_ms") or 0),
            str(t.get("id") or ""),
        )
    )
    selected_rows = active_rows + terminal_rows[: max(0, int(terminal_limit))]
    selected_ids = {str(t.get("id") or "") for t in selected_rows}

    tasks_sorted = sorted(all_tasks, key=_task_priority_key)
    reports_by_task_id: dict[str, list[dict[str, Any]]] = {}
    orphan_summaries: list[dict[str, Any]] = []

    for item in scanned_summaries:
        fname = str(item.get("file") or "").strip()
        if not fname:
            continue
        base_id = fname[: -len(".summary.md")] if fname.endswith(".summary.md") else Path(fname).stem
        heading_title, clean_preview = _extract_heading_and_preview(str(item.get("preview") or ""))
        matched = _match_task_for_summary(fname, base_id, tasks_sorted)
        if matched is not None:
            mid = str(matched.get("id") or "")
            if mid in selected_ids:
                reports_by_task_id.setdefault(mid, []).append({
                    "file": fname,
                    "reportFile": item.get("reportFile"),
                    "preview": str(item.get("preview") or ""),
                    "cleanPreview": clean_preview,
                    "mtimeMs": item.get("mtimeMs"),
                })
        elif len(orphan_summaries) < max(0, int(orphan_limit)):
            orphan_summaries.append({
                **item,
                "shortTitle": "",
                "taskCode": None,
                "taskTitle": heading_title,
                "cleanPreview": clean_preview,
            })

    tasks_out: list[dict[str, Any]] = []
    for task in selected_rows:
        tid = str(task.get("id") or "")
        code = str(task.get("code") or "").strip()
        task_id = code or tid
        raw_title = str(task.get("title") or "").strip() or task_id
        short_title = normalize_short_title(task.get("short_title"))
        display_title = short_title or raw_title
        full_title = raw_title if (short_title and raw_title != short_title) else None

        health_item = health_by_id.get(tid)
        disp_status, disp_label, disp_tone, disp_detail = resolve_task_display_status(task, health_item)
        raw_status, lifecycle = _resolve_effective_lifecycle(task)

        task_reports = reports_by_task_id.get(tid) or []
        task_reports.sort(key=lambda r: (-int(r.get("mtimeMs") or 0), str(r.get("file") or "")))
        latest_summary = task_reports[0] if task_reports else None

        ready_sum = str((health_item or {}).get("readySummaryFile") or "").strip()
        if ready_sum:
            summary_file: str | None = ready_sum
        elif latest_summary and latest_summary.get("file"):
            summary_file = f"reports/{latest_summary['file']}"
        elif str(task.get("summary_path") or "").strip():
            summary_file = str(task.get("summary_path") or "").strip()
        else:
            summary_file = None

        tasks_out.append({
            "id": tid,
            "taskId": task_id,
            "title": display_title,
            "fullTitle": full_title,
            "displayStatus": disp_status,
            "displayStatusLabel": disp_label,
            "displayStatusTone": disp_tone,
            "displayStatusDetail": disp_detail,
            "status": raw_status,
            "lifecycleState": lifecycle,
            "updatedAtMs": int(task.get("updated_at_ms") or 0),
            "completedAtMs": task.get("completed_at_ms"),
            "modelTier": task.get("model_tier") or None,
            "sublines": list(task.get("sublines") or []),
            "summaryFile": summary_file,
            "latestSummary": latest_summary,
            "reports": task_reports,
        })

    tasks_out.sort(
        key=lambda item: (
            _DISPLAY_STATUS_ORDER.get(item["displayStatus"], 9),
            -int(item["updatedAtMs"] or 0),
            str(item["id"] or ""),
        )
    )
    return {
        "tasks": tasks_out,
        "completedTaskCount": completed_count,
        "orphanSummaries": orphan_summaries,
    }


__all__ = [
    "MAX_SHORT_TITLE_CHARS",
    "build_unified_instance_tasks",
    "enrich_recent_summaries",
    "normalize_short_title",
    "resolve_task_display_status",
    "strip_markdown_inline",
]
