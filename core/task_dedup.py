"""Task creation deduplication and atomic in-place claiming of uncoded `planned` shell tasks.

Zero external dependencies — Python 3.12 standard library only.
Layer 1 (`core/`): strictly zero imports from `plugins`, `hooks`, or `runtime`.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Callable

from .store_comms import append_event as _append_event_raw
from .task_state import normalize_task_state, validate_task_transition
from .utils import ext_refs_match, extract_ext_refs, jdumps, jloads

__all__ = [
    "RECENT_TITLE_DEDUP_WINDOW_MS",
    "claim_planned_shell",
    "find_duplicate_or_claimable_task",
    "is_uncoded_planned_shell",
    "normalize_dedup_title",
]

RECENT_TITLE_DEDUP_WINDOW_MS = 10 * 60 * 1000

_DISPATCH_PREFIX_RE = re.compile(r"^(?:\[(?:总管派单|新单接入|任务交接)[^\]]*\]\s*)+")
_PUNCT_TRANS = str.maketrans({"（": "(", "）": ")", "：": ":", "　": " "})


def normalize_dedup_title(title: str) -> str:
    """Normalize a task title for deduplication, stripping dispatch/intake tag prefixes."""
    text = str(title or "").strip().translate(_PUNCT_TRANS)
    text = _DISPATCH_PREFIX_RE.sub("", text).strip()
    text = re.sub(r"\s*([():])\s*", r"\1", text)
    return re.sub(r"\s+", " ", text).lower()


def is_uncoded_planned_shell(row: sqlite3.Row) -> bool:
    """Return True iff `row` is an uncoded `planned` shell task eligible for in-place claim."""
    return normalize_task_state(row["state"]) == "planned" and not str(row["code"] or "").strip()


def _ext_refs_conflict(existing_ref: str | None, incoming_ref: str | None) -> bool:
    a, b = str(existing_ref or "").strip(), str(incoming_ref or "").strip()
    return bool(a and b and not ext_refs_match(a, b))


def _merge_str_lists(existing: list[Any], incoming: list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for item in (*existing, *incoming):
        clean = str(item or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            merged.append(clean)
    return merged


def _shell_matches_ext_ref(row: sqlite3.Row, norm_ref: str) -> bool:
    row_ref = str(row["ext_ref"] or "").strip()
    if row_ref:
        return ext_refs_match(row_ref, norm_ref)
    title_refs = extract_ext_refs(str(row["title"] or ""))
    return len(title_refs) == 1 and ext_refs_match(title_refs[0], norm_ref)


def _row_parent(row: sqlite3.Row) -> str | None:
    raw = row["parent_id"] if "parent_id" in row.keys() else None
    return str(raw).strip() if (raw is not None and str(raw).strip()) else None


def find_duplicate_or_claimable_task(
    conn: sqlite3.Connection,
    lead: str,
    clean_code: str,
    clean_title: str,
    norm_ref: str | None,
    explicit_task_id: str,
    eff_state: str,
    ts: int,
    *,
    parent_id: str | None = None,
) -> tuple[sqlite3.Row, str, bool] | None:
    """Locate a same-lead active duplicate or claimable uncoded `planned` shell.

    Returns `(row, reason, should_claim)` or `None`. Never matches across leads.
    Title/code deduplication is scoped by `parent_id` so sibling trees stay isolated.
    """
    clean_parent = str(parent_id).strip() if (parent_id is not None and str(parent_id).strip()) else None
    if norm_ref:
        ext_owner = conn.execute(
            "SELECT id, lead_name FROM tasks WHERE ext_ref = ? AND state NOT IN ('done', 'canceled') LIMIT 1",
            (norm_ref,),
        ).fetchone()
        if ext_owner is not None and str(ext_owner["lead_name"] or "") != lead:
            return None

    # 1. Exact active code match on the same lead & parent (preserves coded-task dedup semantics).
    if clean_code:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE lead_name = ? AND state NOT IN ('done', 'canceled') "
            "AND LOWER(TRIM(code)) = LOWER(?) ORDER BY updated_at_ms DESC, created_at_ms DESC",
            (lead, clean_code),
        ).fetchall()
        for row in rows:
            if _row_parent(row) != clean_parent:
                continue
            if not (norm_ref and (row["ext_ref"] or "") != norm_ref):
                return row, "active_code", False

    # 2. Explicit task_id targeting an uncoded `planned` shell of the same lead.
    if explicit_task_id:
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND lead_name = ? LIMIT 1",
            (explicit_task_id, lead),
        ).fetchone()
        if row is not None and is_uncoded_planned_shell(row) and not _ext_refs_conflict(row["ext_ref"], norm_ref):
            return row, "planned_shell_task_id", True

    # 3. Same-lead uncoded `planned` shell matching `ext_ref` (column or unambiguous title ref).
    if norm_ref:
        shells = conn.execute(
            "SELECT * FROM tasks WHERE lead_name = ? AND state = 'planned' "
            "AND TRIM(COALESCE(code, '')) = '' ORDER BY updated_at_ms DESC, created_at_ms DESC, id DESC",
            (lead,),
        ).fetchall()
        for row in shells:
            if _shell_matches_ext_ref(row, norm_ref):
                return row, "planned_shell_ext_ref", True

    # 4. Recent 10-minute normalized title match (upgrades uncoded planned shells in-place).
    norm_title = normalize_dedup_title(clean_title)
    if norm_title:
        recent_rows = conn.execute(
            "SELECT * FROM tasks WHERE lead_name = ? AND state NOT IN ('done', 'canceled') "
            "AND created_at_ms >= ? AND created_at_ms <= ? ORDER BY created_at_ms DESC, id DESC",
            (lead, ts - RECENT_TITLE_DEDUP_WINDOW_MS, ts),
        ).fetchall()
        for row in recent_rows:
            if normalize_dedup_title(str(row["title"] or "")) != norm_title:
                continue
            rp = _row_parent(row)
            if rp != clean_parent:
                continue
            if is_uncoded_planned_shell(row):
                if _ext_refs_conflict(row["ext_ref"], norm_ref):
                    continue
                return row, "recent_title", True
            row_code = str(row["code"] or "").strip()
            if clean_code and row_code and clean_code.lower() != row_code.lower():
                continue
            if norm_ref and (row["ext_ref"] or "") != norm_ref:
                continue
            return row, "recent_title", False

        # 5. Older uncoded `planned` shell on the same lead when caller is claiming/upgrading it.
        if clean_code or norm_ref or eff_state == "working":
            shells = conn.execute(
                "SELECT * FROM tasks WHERE lead_name = ? AND state = 'planned' "
                "AND TRIM(COALESCE(code, '')) = '' ORDER BY updated_at_ms DESC, created_at_ms DESC, id DESC",
                (lead,),
            ).fetchall()
            for row in shells:
                if normalize_dedup_title(str(row["title"] or "")) != norm_title:
                    continue
                if _row_parent(row) != clean_parent:
                    continue
                if _ext_refs_conflict(row["ext_ref"], norm_ref):
                    continue
                return row, "planned_shell_title", True

    return None


def claim_planned_shell(
    conn: sqlite3.Connection,
    home: str | Path,
    row: sqlite3.Row,
    *,
    clean_code: str,
    clean_short_title: str,
    clean_type: str,
    eff_state: str,
    eff_note: str,
    norm_ref: str | None,
    agent_id: str,
    model_tier: str,
    summary_path: str,
    clean_deps: list[str],
    clean_rev: str,
    current_run_id: str,
    started_at_ms: int | None,
    eff_source: str,
    allow_system_transition: bool,
    ts: int,
    bump: bool,
    project: bool,
    row_to_task_fn: Callable[[sqlite3.Row], dict[str, Any]],
    emit_fn: Callable[..., None],
) -> tuple[dict[str, Any], bool]:
    """Atomically claim and upgrade a same-lead uncoded `planned` shell inside caller's tx."""
    shell_id = str(row["id"])
    lead = str(row["lead_name"])
    cur_deps = jloads(row["depends_on_json"], [])
    merged_deps = _merge_str_lists(cur_deps, clean_deps) if clean_deps else cur_deps

    sets: list[str] = []
    vals: list[Any] = []

    if clean_code:
        sets.append("code = ?"); vals.append(clean_code)
    if clean_short_title and clean_short_title != str(row["short_title"] or ""):
        sets.append("short_title = ?"); vals.append(clean_short_title)
    cur_type = str(row["task_type"] or "general")
    if clean_type and clean_type != cur_type and (clean_type != "general" or cur_type == "general"):
        sets.append("task_type = ?"); vals.append(clean_type)
    if norm_ref and not str(row["ext_ref"] or "").strip():
        sets.append("ext_ref = ?"); vals.append(norm_ref)
    for col, raw in (
        ("agent_id", agent_id), ("model_tier", model_tier), ("summary_path", summary_path),
        ("revision", clean_rev), ("current_run_id", current_run_id),
    ):
        val = str(raw or "").strip()
        if val and val != str(row[col] or "").strip():
            sets.append(f"{col} = ?"); vals.append(val)
    if clean_deps and merged_deps != cur_deps:
        sets.append("depends_on_json = ?"); vals.append(jdumps(merged_deps))

    next_state = "planned"
    if eff_state != "planned":
        next_state = validate_task_transition(
            "planned", eff_state, state_note=eff_note, depends_on=merged_deps,
            allow_system_transition=allow_system_transition, allow_complete=False, task_id=shell_id,
        )
        sets.append("state = ?")
        vals.append(next_state)
        if eff_note:
            sets.append("state_note = ?"); vals.append(eff_note)
        if next_state == "working":
            eff_started = started_at_ms if started_at_ms is not None else ts
            sets.append("started_at_ms = COALESCE(started_at_ms, ?)"); vals.append(eff_started)
            src_label = eff_source if eff_source and eff_source != "unknown" else "claim"
            sets.append(
                "started_source = CASE WHEN started_at_ms IS NULL AND "
                "(started_source IS NULL OR started_source = '' OR started_source = 'unknown') "
                "THEN ? ELSE started_source END"
            )
            vals.append(src_label)
    elif eff_note and eff_note != str(row["state_note"] or ""):
        sets.append("state_note = ?"); vals.append(eff_note)

    if not sets:
        return row_to_task_fn(row), False

    sets.extend(["version = version + 1", "updated_at_ms = ?"])
    vals.extend([ts, shell_id])
    conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", vals)
    updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (shell_id,)).fetchone()
    _append_event_raw(
        conn, home, lead, "task_shell_claimed",
        {
            "taskId": shell_id, "code": updated["code"], "fromState": "planned",
            "toState": next_state, "version": int(updated["version"] or 1), "extRef": updated["ext_ref"] or "",
        },
        ts_ms=ts, bump=False,
    )
    emit_fn(
        conn, home, lead, shell_id, "updated",
        {
            "leadName": lead, "code": updated["code"], "title": updated["title"],
            "shortTitle": str(updated["short_title"] or ""), "state": next_state,
            "version": int(updated["version"] or 1), "taskType": updated["task_type"],
            "verificationLevel": updated["verification_level"], "summaryPath": updated["summary_path"],
            "updatedAtMs": ts,
        },
        ts, expected_revision=str(updated["revision"] or ""), bump=bump, project=project,
    )
    return row_to_task_fn(updated), True
