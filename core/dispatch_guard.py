"""Structured subagent dispatch guard: deterministic `task_id` auto-activation and 0-task soft reminder.

Zero external dependencies — Python 3.12 standard library only.
Layer 1 (`core/`): strictly zero imports from `plugins`, `hooks`, or `runtime`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .schema import bump_rev, schedule_projection, tx
from .store_comms import append_event as _append_event_raw
from .store_runs import append_outbox_event
from .task_state import derive_legacy_mirrors, resolve_row_state
from .utils import now_ms

__all__ = [
    "SUBAGENT_DISPATCH_TOOLS",
    "extract_structured_task_id",
    "handle_subagent_dispatch",
    "is_subagent_dispatch_tool",
]

SUBAGENT_DISPATCH_TOOLS: frozenset[str] = frozenset({
    "invoke_subagent",
    "agent",
    "task",
    "spawn_agent",
    "subagent",
    "dispatch_subagent",
    "run_subagent",
})

_EXACT_TASK_ID_RE = re.compile(r"^t-[0-9a-f]{10}$", re.IGNORECASE)
_PROMPT_TASK_ID_KV_RE = re.compile(r"(?<![A-Za-z0-9_])task_id\s*=\s*(t-[0-9a-f]{10})(?![A-Za-z0-9_])", re.IGNORECASE)
_FIRST_PARAGRAPH_SPLIT_RE = re.compile(r"\r?\n[ \t]*\r?\n")
_PROMPT_FIELDS: tuple[str, ...] = ("prompt", "Prompt", "brief", "Brief", "message", "Message", "task", "Task")
_FIRST_PARAGRAPH_MAX_CHARS = 600


def is_subagent_dispatch_tool(tool_name: str) -> bool:
    """Return True iff `tool_name` is `invoke_subagent` or an equivalent subagent invocation tool."""
    raw = str(tool_name or "").strip().lower()
    if not raw:
        return False
    base = raw.rsplit(":", 1)[-1].strip()
    return base in SUBAGENT_DISPATCH_TOOLS


def extract_structured_task_id(tool_input: Any) -> str:
    """Extract a canonical `t-[0-9a-f]{10}` strictly from structured fields or prompt header KV.

    Never performs natural-language guessing from task titles or codes.
    """
    data = tool_input
    if isinstance(data, str):
        text = data.strip()
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except Exception:
                return ""
        else:
            return ""
    if not isinstance(data, dict):
        return ""

    for key in ("task_id", "taskId"):
        raw_val = data.get(key)
        if isinstance(raw_val, str):
            clean = raw_val.strip()
            if _EXACT_TASK_ID_RE.match(clean):
                return clean.lower()

    for field in _PROMPT_FIELDS:
        raw_prompt = data.get(field)
        if not isinstance(raw_prompt, str) or not raw_prompt.strip():
            continue
        first_para = _FIRST_PARAGRAPH_SPLIT_RE.split(raw_prompt.lstrip(), maxsplit=1)[0][:_FIRST_PARAGRAPH_MAX_CHARS]
        match = _PROMPT_TASK_ID_KV_RE.search(first_para)
        if match:
            return match.group(1).lower()

    return ""


def handle_subagent_dispatch(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    tool_name: str,
    tool_input: Any,
) -> dict[str, Any]:
    """Handle subagent dispatch hook checks (Fail-Open, never blocks execution).

    - Structured `task_id` owned by `lead_name` and currently `planned`: atomically promotes to
      `working`, stamps `started_at_ms` if empty, increments `version`, and records an audit event.
    - Cross-lead or nonexistent `task_id`: safely ignored with zero mutation.
    - Missing `task_id` when `lead_name` has 0 active tasks: returns a 1-line non-blocking reminder.
    - Missing `task_id` when `lead_name` already has active tasks: stays silent.
    """
    clean_lead = str(lead_name or "").strip()
    clean_tool = str(tool_name or "").strip()
    if not clean_lead or not is_subagent_dispatch_tool(clean_tool):
        return {"handled": False, "matched": False, "task_id": "", "transitioned": False, "reminder": ""}

    tid = extract_structured_task_id(tool_input)
    if tid:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        if row is None:
            return {
                "handled": True, "matched": False, "ignored_reason": "not_found",
                "task_id": tid, "transitioned": False, "reminder": "",
            }
        if str(row["lead_name"] or "").strip() != clean_lead:
            return {
                "handled": True, "matched": False, "ignored_reason": "cross_lead",
                "task_id": tid, "transitioned": False, "reminder": "",
            }
        cur_state = resolve_row_state(row)
        if cur_state != "planned":
            return {
                "handled": True, "matched": True, "task_id": tid,
                "transitioned": False, "state": cur_state, "reminder": "",
            }

        ts = now_ms()
        mirrors = derive_legacy_mirrors("working", None)
        with tx(conn):
            locked = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
            if locked is None or str(locked["lead_name"] or "").strip() != clean_lead:
                return {
                    "handled": True, "matched": False, "ignored_reason": "changed",
                    "task_id": tid, "transitioned": False, "reminder": "",
                }
            locked_state = resolve_row_state(locked)
            if locked_state != "planned":
                return {
                    "handled": True, "matched": True, "task_id": tid,
                    "transitioned": False, "state": locked_state, "reminder": "",
                }
            conn.execute(
                "UPDATE tasks SET state = 'working', status = ?, lifecycle_state = ?, queued = ?, "
                "version = version + 1, started_at_ms = COALESCE(started_at_ms, ?), "
                "started_source = CASE WHEN started_at_ms IS NULL AND (started_source IS NULL OR started_source = '' OR started_source = 'unknown') "
                "THEN 'dispatch_guard' ELSE started_source END, updated_at_ms = ? WHERE id = ?",
                (mirrors["status"], mirrors["lifecycle_state"], mirrors["queued"], ts, ts, tid),
            )
            conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, clean_lead))
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
            new_ver = int(updated["version"] or 1)
            _append_event_raw(
                conn, home, clean_lead, "task_dispatch_started",
                {"taskId": tid, "fromState": "planned", "toState": "working", "version": new_ver, "tool": clean_tool},
                ts_ms=ts, bump=False,
            )
            append_outbox_event(
                conn, entity_type="task", entity_id=tid, op="updated",
                expected_revision=str(updated["revision"] or ""),
                payload={
                    "leadName": clean_lead, "code": updated["code"], "title": updated["title"],
                    "state": "working", "version": new_ver, "status": updated["status"],
                    "lifecycleState": updated["lifecycle_state"], "updatedAtMs": ts,
                },
                created_at_ms=ts,
            )
            bump_rev(conn, home)
            schedule_projection(conn, home, clean_lead)
        return {
            "handled": True, "matched": True, "task_id": tid, "transitioned": True,
            "from_state": "planned", "to_state": "working", "version": new_ver,
            "started_at_ms": updated["started_at_ms"], "reminder": "",
        }

    active_count = int(
        conn.execute(
            "SELECT COUNT(1) FROM tasks WHERE lead_name = ? AND state NOT IN ('done', 'canceled')",
            (clean_lead,),
        ).fetchone()[0]
    )
    if active_count == 0:
        reminder = (
            f"[dev-lead 派单提醒 | 实例={clean_lead}] 当前实例尚无活跃任务且派单未带 task_id；"
            "如属正式任务请先调用 devlead_task_capture 建单并在派单首行附 task_id=t-xxxxxxxxxx。"
        )
        return {
            "handled": True, "matched": False, "task_id": "", "transitioned": False,
            "active_task_count": 0, "reminder": reminder,
        }
    return {
        "handled": True, "matched": False, "task_id": "", "transitioned": False,
        "active_task_count": active_count, "reminder": "",
    }
