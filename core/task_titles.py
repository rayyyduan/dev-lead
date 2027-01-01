"""Pure structural task short-title normalization, Markdown stripping, 6-state presentation, and summary-task join.

Zero external dependencies, zero natural-language word lists or heuristic text slicing.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from .task_state import TERMINAL_TASK_STATES, normalize_task_state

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

# Authoritative 6-state display order, Chinese labels, and visual tones (single source of truth).
TASK_STATE_META: dict[str, tuple[str, str, int]] = {
    "needs_you": ("待拍板", "amber", 0),
    "working": ("进行中", "active", 1),
    "waiting": ("等待中", "amber", 2),
    "planned": ("待办", "muted", 3),
    "done": ("已完成", "done", 4),
    "canceled": ("已取消", "muted", 5),
}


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


def _resolve_authoritative_state(task: dict[str, Any]) -> str:
    raw_state = str(task.get("state") or "").strip()
    if raw_state:
        return normalize_task_state(raw_state)
    return normalize_task_state(
        lifecycle_state=str(task.get("lifecycle_state") or "").strip() or None,
        status=str(task.get("status") or "active").strip() or "active",
        queued=bool(task.get("queued")),
    )


def _task_priority_key(task: dict[str, Any]) -> tuple[int, int, str]:
    st = _resolve_authoritative_state(task)
    bucket = 0 if st not in TERMINAL_TASK_STATES else (1 if st == "done" else 2)
    return (bucket, -int(task.get("updated_at_ms") or 0), str(task.get("id") or ""))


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


def _extract_signals(health_item: dict[str, Any] | None) -> dict[str, Any]:
    h = health_item or {}
    raw_sig = h.get("signals") if isinstance(h.get("signals"), dict) else {}
    obs_status = str(h.get("healthStatus") or "").strip().lower()
    has_fresh = bool(raw_sig.get("hasFreshSummary") or h.get("hasFreshSummary") or obs_status == "ready_to_collect")
    blocking = [str(d).strip() for d in (raw_sig.get("blockingDeps") or h.get("blockingDeps") or []) if str(d).strip()]
    is_stalled = bool(raw_sig.get("isStalled") or h.get("isStalled") or obs_status == "stalled")
    run_health = str(raw_sig.get("runHealth") or h.get("runHealth") or h.get("healthObservation") or "unknown").strip().lower()
    latest_run_status = str(raw_sig.get("latestRunStatus") or "").strip().lower()
    consec_err = int(raw_sig.get("consecutiveErrors") or h.get("consecutiveErrors") or 0)
    is_next_ready = bool(raw_sig.get("isNextReady") or obs_status == "next_ready")
    ready_file = raw_sig.get("readySummaryFile") or h.get("readySummaryFile") or None
    ready_mtime = raw_sig.get("readySummaryMtimeMs") if "readySummaryMtimeMs" in raw_sig else h.get("readySummaryMtimeMs")
    return {
        "hasFreshSummary": has_fresh,
        "blockingDeps": blocking,
        "isStalled": is_stalled,
        "runHealth": run_health,
        "latestRunStatus": latest_run_status,
        "consecutiveErrors": consec_err,
        "isNextReady": is_next_ready,
        "readySummaryFile": ready_file,
        "readySummaryMtimeMs": ready_mtime,
    }


def derive_task_badges(
    task: dict[str, Any],
    signals: dict[str, Any],
    *,
    pending_decision_id: str | None = None,
) -> list[dict[str, str]]:
    """Derive pure observation light badges without ever mutating or overriding authoritative 6-state."""
    state = _resolve_authoritative_state(task)
    state_note = str(task.get("state_note") or "").strip()
    vlevel = str(task.get("verification_level") or "UNVERIFIED").strip().upper()
    badges: list[dict[str, str]] = []

    if state == "needs_you":
        if pending_decision_id:
            badges.append({"kind": "pending_decision", "label": f"拍板 {pending_decision_id}", "tone": "amber"})
        return badges

    if state == "working":
        consec_err = int(signals.get("consecutiveErrors") or 0)
        latest_run_status = str(signals.get("latestRunStatus") or "")
        if consec_err >= 2:
            badges.append({"kind": "consecutive_errors", "label": f"连败 {consec_err} 次", "tone": "danger"})
        elif latest_run_status == "failed":
            badges.append({"kind": "run_failed", "label": "最近失败", "tone": "danger"})
        if signals.get("hasFreshSummary") or (latest_run_status == "succeeded" and vlevel != "ACCEPTED"):
            badges.append({"kind": "ready_to_collect", "label": "待核收", "tone": "ready"})
        elif signals.get("isStalled"):
            badges.append({"kind": "stalled", "label": "疑似停滞", "tone": "amber"})
        blocking = signals.get("blockingDeps") or []
        if blocking:
            badges.append({"kind": "blocked", "label": f"等 {', '.join(blocking)}", "tone": "amber"})
        return badges

    if state == "waiting":
        if state_note:
            badges.append({"kind": "state_note", "label": state_note, "tone": "amber"})
        blocking = signals.get("blockingDeps") or []
        if blocking:
            dep_label = f"等 {', '.join(blocking)}"
            if not state_note or dep_label not in state_note:
                badges.append({"kind": "blocked", "label": dep_label, "tone": "amber"})
        return badges

    if state == "planned":
        blocking = signals.get("blockingDeps") or []
        if blocking:
            badges.append({"kind": "blocked", "label": f"等 {', '.join(blocking)}", "tone": "muted"})
        elif signals.get("isNextReady"):
            badges.append({"kind": "next_ready", "label": "可启动", "tone": "accent"})
        return badges

    if state == "canceled" and state_note:
        badges.append({"kind": "state_note", "label": state_note, "tone": "muted"})
    return badges


def resolve_task_display_status(
    task: dict[str, Any],
    health_item: dict[str, Any] | None = None,
    *,
    pending_decision_id: str | None = None,
) -> tuple[str, str, str, str]:
    """Map authoritative 6-state + observation signals to `(state, label, tone, primary_badge_detail)`."""
    state = _resolve_authoritative_state(task)
    label, tone, _ = TASK_STATE_META[state]
    signals = _extract_signals(health_item)
    badges = derive_task_badges(task, signals, pending_decision_id=pending_decision_id)
    detail = badges[0]["label"] if badges else ""
    return state, label, tone, detail


def build_unified_instance_tasks(
    all_tasks: list[dict[str, Any]],
    health_tasks: list[dict[str, Any]],
    scanned_summaries: list[dict[str, Any]],
    *,
    pending_dec_by_task: dict[str, str] | None = None,
    terminal_limit: int = 5,
    orphan_limit: int = 4,
) -> dict[str, Any]:
    """Build task-centric overview `tasks[]`, `completedTaskCount`, and `orphanSummaries[]`."""
    health_by_id = {str(h.get("id") or ""): h for h in health_tasks if h.get("id")}
    dec_map = pending_dec_by_task or {}
    completed_count = sum(1 for t in all_tasks if _resolve_authoritative_state(t) == "done")

    active_rows = [t for t in all_tasks if _resolve_authoritative_state(t) not in TERMINAL_TASK_STATES]
    terminal_rows = [t for t in all_tasks if _resolve_authoritative_state(t) in TERMINAL_TASK_STATES]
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

        state = _resolve_authoritative_state(task)
        state_label, state_tone, _ = TASK_STATE_META[state]
        state_note = str(task.get("state_note") or "").strip()
        pending_dec_id = str(dec_map.get(tid) or "").strip() or None
        health_item = health_by_id.get(tid)
        signals = _extract_signals(health_item)
        badges = derive_task_badges(task, signals, pending_decision_id=pending_dec_id)
        disp_detail = badges[0]["label"] if badges else ""

        task_reports = reports_by_task_id.get(tid) or []
        task_reports.sort(key=lambda r: (-int(r.get("mtimeMs") or 0), str(r.get("file") or "")))
        latest_summary = task_reports[0] if task_reports else None

        ready_sum = str(signals.get("readySummaryFile") or "").strip()
        if ready_sum:
            summary_file: str | None = ready_sum
        elif latest_summary and latest_summary.get("file"):
            summary_file = f"reports/{latest_summary['file']}"
        elif str(task.get("summary_path") or "").strip():
            summary_file = str(task.get("summary_path") or "").strip()
        else:
            summary_file = None

        raw_status = str(task.get("status") or ("done" if state == "done" else ("cancelled" if state == "canceled" else "active")))
        lifecycle = str(task.get("lifecycle_state") or "")
        tasks_out.append({
            "id": tid,
            "taskId": task_id,
            "title": display_title,
            "fullTitle": full_title,
            "state": state,
            "stateLabel": state_label,
            "stateTone": state_tone,
            "stateNote": state_note,
            "version": int(task.get("version") or 1),
            "pendingDecisionId": pending_dec_id,
            "signals": signals,
            "badges": badges,
            "displayStatus": state,
            "displayStatusLabel": state_label,
            "displayStatusTone": state_tone,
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
            TASK_STATE_META.get(item["state"], ("", "", 9))[2],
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
    "TASK_STATE_META",
    "build_unified_instance_tasks",
    "derive_task_badges",
    "enrich_recent_summaries",
    "normalize_short_title",
    "resolve_task_display_status",
    "strip_markdown_inline",
]
