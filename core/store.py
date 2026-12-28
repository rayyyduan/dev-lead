"""Unified transactional domain store facade (`instances`, `tasks`, `decisions`, `inbox`, `events`, `sessions`).

Pure read APIs NEVER write to disk; write APIs run inside `BEGIN IMMEDIATE`,
call `bump_rev`, and trigger one-way `projection.render_state_md` as needed.
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .errors import ERROR_INVALID_ARGS, ERROR_INVALID_STATE_TRANSITION, KernelError
from .schema import bump_rev, schedule_projection, tx
from .store_comms import (
    append_event as _append_event_raw, bind_session, drain_inbox, enqueue_inbox, get_meta,
    get_session_binding, list_events, list_inbox, list_sync_tombstones, mark_session_renamed,
    record_sync_tombstone, record_sync_tombstones, set_meta,
)
from .store_decisions import (
    ack_delivery, claim_deliveries, clear_pending_ack, create_decision, delete_decision,
    finish_delivery, get_decision, list_decisions, list_deliveries, resolve_decision,
    retry_expired_deliveries, set_pending_ack, snooze_decision, submit_decision_delivery,
    undo_decision_delivery, unsnooze_decision, update_decision,
)
from .store_runs import (
    acquire_lease, append_outbox_event, check_remaining_teardown_leases, finish_run, get_lease,
    get_run, heartbeat_run, list_leases, list_outbox_events, list_runs, release_lease,
    renew_lease, start_run, verify_lease,
)
from .task_titles import normalize_short_title
from .utils import (
    DEFAULT_HARNESS, ROLE_LEAD, TASK_LIFECYCLE_STATES, TASK_TYPES, ext_refs_match,
    is_valid_instance_name, jdumps, jloads, ms_to_local_minute, normalize_ext_ref,
    normalize_harness, normalize_role, now_ms,
)
from .verification import enforce_completion_gate

__all__ = [
    "ALLOWED_LIFECYCLE_TRANSITIONS", "ack_delivery", "acquire_lease", "append_event",
    "append_outbox_event", "archive_task", "bind_session", "claim_deliveries",
    "claim_owner", "clear_pending_ack", "complete_task", "create_decision", "create_task",
    "delete_decision", "delete_instance", "delete_task", "drain_inbox", "enqueue_inbox",
    "finish_delivery", "finish_run", "get_active_task_by_ext_ref", "get_decision",
    "get_instance", "get_lease", "get_meta", "get_owner", "get_run", "get_session_binding",
    "get_task", "heartbeat_run", "list_decisions", "list_deliveries", "list_events",
    "list_inbox", "list_instances", "list_leases", "list_outbox_events", "list_runs",
    "list_tasks", "mark_session_renamed", "release_lease", "renew_lease",
    "resolve_decision", "retry_expired_deliveries", "set_meta", "set_pending_ack",
    "snooze_decision", "start_run", "submit_decision_delivery", "undo_decision_delivery",
    "unsnooze_decision", "update_decision", "update_task", "upsert_instance", "verify_lease",
]

ALLOWED_LIFECYCLE_TRANSITIONS: dict[str, frozenset[str]] = {
    "captured": frozenset({"captured", "queued", "running", "waiting_decision", "waiting_external", "awaiting_review", "delivered", "cancelled"}),
    "queued": frozenset({"queued", "running", "waiting_decision", "waiting_external", "awaiting_review", "delivered", "cancelled"}),
    "running": frozenset({"running", "queued", "waiting_decision", "waiting_external", "failed", "awaiting_review", "delivered", "cancelled"}),
    "waiting_decision": frozenset({"waiting_decision", "queued", "running", "awaiting_review", "delivered", "cancelled"}),
    "waiting_external": frozenset({"waiting_external", "running", "queued", "failed", "awaiting_review", "delivered", "cancelled"}),
    "failed": frozenset({"failed", "queued", "running", "cancelled"}),
    "awaiting_review": frozenset({"awaiting_review", "running", "queued", "failed", "delivered", "cancelled"}),
    "delivered": frozenset({"delivered", "archived", "running"}),
    "archived": frozenset({"archived"}),
    "cancelled": frozenset({"cancelled"}),
}


def _lifecycle_to_legacy_status(lifecycle_state: str) -> str:
    if lifecycle_state in ("delivered", "archived"):
        return "done"
    if lifecycle_state == "cancelled":
        return "cancelled"
    return "active"


def _default_lifecycle_for(status: str, queued: bool) -> str:
    if status == "done":
        return "delivered"
    if status == "cancelled":
        return "cancelled"
    return "queued" if queued else "running"


def append_event(
    conn: sqlite3.Connection, home: str | Path, lead_name: str, event_type: str,
    payload: dict[str, Any] | None = None, *, ts_ms: int | None = None, bump: bool = True,
) -> dict[str, Any]:
    ev = _append_event_raw(conn, home, lead_name, event_type, payload, ts_ms=ts_ms, bump=bump)
    if not conn.in_transaction:
        try:
            from .plugins.pump import trigger_async_pump
            trigger_async_pump(home, conn=conn)
        except Exception:
            pass
    return ev


def _row_to_instance(row: sqlite3.Row) -> dict[str, Any]:
    updated_ms = int(row["updated_at_ms"])
    keys = row.keys()
    return {
        "name": row["name"],
        "role": row["role"],
        "scope": row["scope"],
        "repos": jloads(row["repos_json"], []),
        "keywords": jloads(row["keywords_json"], []),
        "header": row["header"],
        "workspace": row["workspace"],
        "monitors": jloads(row["monitors_json"], []),
        "key_decisions": jloads(row["key_decisions_json"], []),
        "rules_md": str(row["rules_md"] or "") if "rules_md" in keys else "",
        "owner_session": row["owner_session"],
        "owner_harness": row["owner_harness"],
        "owner_cwd": row["owner_cwd"],
        "owner_updated_at_ms": int(row["owner_updated_at_ms"] or 0),
        "updated_at_text": row["updated_at_text"] or (ms_to_local_minute(updated_ms) if updated_ms else ""),
        "created_at_ms": int(row["created_at_ms"]),
        "updated_at_ms": updated_ms,
    }


def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    status = str(row["status"])
    queued = bool(row["queued"])
    lifecycle = (
        str(row["lifecycle_state"] or "").strip()
        if "lifecycle_state" in keys
        else ""
    ) or _default_lifecycle_for(status, queued)
    return {
        "id": row["id"],
        "lead_name": row["lead_name"],
        "code": row["code"],
        "title": row["title"],
        "short_title": str(row["short_title"] or "") if "short_title" in keys else "",
        "status": status,
        "lifecycle_state": lifecycle,
        "task_type": str(row["task_type"] or "general") if "task_type" in keys else "general",
        "verification_level": str(row["verification_level"] or "UNVERIFIED") if "verification_level" in keys else "UNVERIFIED",
        "current_run_id": str(row["current_run_id"] or "") if "current_run_id" in keys else "",
        "revision": str(row["revision"] or "") if "revision" in keys else "",
        "ext_ref": row["ext_ref"] or "",
        "agent_id": row["agent_id"],
        "model_tier": row["model_tier"],
        "summary_path": row["summary_path"],
        "depends_on": jloads(row["depends_on_json"], []),
        "sublines": jloads(row["sublines_json"], []),
        "raw_text": row["raw_text"],
        "queued": queued,
        "started_at_ms": row["started_at_ms"],
        "started_source": row["started_source"],
        "created_at_ms": int(row["created_at_ms"]),
        "updated_at_ms": int(row["updated_at_ms"]),
        "completed_at_ms": row["completed_at_ms"],
    }


def _merge_key_decisions(existing: list[str], additions: list[str]) -> list[str]:
    """Prepend new key decisions and deduplicate while preserving existing history."""
    merged: list[str] = []
    seen: set[str] = set()
    for raw in (*additions, *existing):
        clean = str(raw or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            merged.append(clean)
    return merged


def upsert_instance(
    conn: sqlite3.Connection,
    home: str | Path,
    name: str,
    *,
    role: str | None = None,
    scope: str | None = None,
    repos: list[str] | None = None,
    keywords: list[str] | None = None,
    header: str | None = None,
    workspace: str | None = None,
    monitors: list[str] | None = None,
    key_decisions: list[str] | None = None,
    add_key_decisions: list[str] | None = None,
    rules_md: str | None = None,
    updated_at_text: str | None = None,
    updated_at_ms: int | None = None,
    project: bool = True,
) -> dict[str, Any]:
    clean_name = str(name or "").strip()
    if not is_valid_instance_name(clean_name):
        raise ValueError(f"Invalid instance name: {name!r}")
    if key_decisions is not None and add_key_decisions is not None:
        raise ValueError("key_decisions and add_key_decisions cannot be passed together")
    ts = now_ms() if updated_at_ms is None else int(updated_at_ms)
    with tx(conn):
        existing = conn.execute("SELECT * FROM instances WHERE name = ?", (clean_name,)).fetchone()
        if existing is None:
            initial_kd = (
                _merge_key_decisions([], add_key_decisions)
                if add_key_decisions is not None
                else [str(x).strip() for x in (key_decisions or []) if str(x).strip()]
            )
            conn.execute(
                """
                INSERT INTO instances (
                    name, role, scope, repos_json, keywords_json, header, workspace,
                    monitors_json, key_decisions_json, rules_md, updated_at_text, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_name,
                    normalize_role(role) if role is not None else ROLE_LEAD,
                    (scope or "").strip(),
                    jdumps(repos or []),
                    jdumps(keywords or []),
                    (header or "").strip(),
                    (workspace or "").strip(),
                    jdumps(monitors or []),
                    jdumps(initial_kd),
                    (rules_md or "").strip(),
                    (updated_at_text or ms_to_local_minute(ts)).strip(),
                    ts,
                    ts,
                ),
            )
        else:
            existing_rules = str(existing["rules_md"] or "") if "rules_md" in existing.keys() else ""
            if key_decisions is not None:
                next_kd_json = jdumps([str(x).strip() for x in key_decisions if str(x).strip()])
            elif add_key_decisions is not None:
                cur_kd = jloads(existing["key_decisions_json"], [])
                cur_list = [str(x) for x in cur_kd] if isinstance(cur_kd, list) else []
                next_kd_json = jdumps(_merge_key_decisions(cur_list, add_key_decisions))
            else:
                next_kd_json = existing["key_decisions_json"]
            conn.execute(
                """
                UPDATE instances SET
                    role = ?, scope = ?, repos_json = ?, keywords_json = ?, header = ?,
                    workspace = ?, monitors_json = ?, key_decisions_json = ?, rules_md = ?,
                    updated_at_text = ?, updated_at_ms = ?
                WHERE name = ?
                """,
                (
                    normalize_role(role) if role is not None else existing["role"],
                    scope.strip() if scope is not None else existing["scope"],
                    jdumps(repos) if repos is not None else existing["repos_json"],
                    jdumps(keywords) if keywords is not None else existing["keywords_json"],
                    header.strip() if header is not None else existing["header"],
                    workspace.strip() if workspace is not None else existing["workspace"],
                    jdumps(monitors) if monitors is not None else existing["monitors_json"],
                    next_kd_json,
                    rules_md.strip() if rules_md is not None else existing_rules,
                    updated_at_text.strip() if updated_at_text is not None else ms_to_local_minute(ts),
                    ts,
                    clean_name,
                ),
            )
        row = conn.execute("SELECT * FROM instances WHERE name = ?", (clean_name,)).fetchone()
        append_outbox_event(
            conn,
            entity_type="instance",
            entity_id=clean_name,
            op="upserted",
            payload={
                "leadName": clean_name,
                "name": clean_name,
                "role": row["role"],
                "scope": row["scope"],
                "header": row["header"],
                "updatedAtMs": ts,
            },
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, clean_name)
    return _row_to_instance(row)


def get_instance(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM instances WHERE name = ?", (str(name or "").strip(),)).fetchone()
    return _row_to_instance(row) if row is not None else None


def list_instances(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM instances ORDER BY name ASC").fetchall()
    return [_row_to_instance(r) for r in rows]


def delete_instance(conn: sqlite3.Connection, home: str | Path, name: str) -> bool:
    clean_name = str(name or "").strip()
    with tx(conn):
        inst_row = conn.execute("SELECT updated_at_ms FROM instances WHERE name = ?", (clean_name,)).fetchone()
        if inst_row is None:
            return False
        base_now = now_ms()
        task_rows = conn.execute("SELECT id, updated_at_ms FROM tasks WHERE lead_name = ?", (clean_name,)).fetchall()
        dec_rows = conn.execute("SELECT id, decision_id, updated_at_ms FROM decisions WHERE lead_name = ?", (clean_name,)).fetchall()
        inbox_max = conn.execute("SELECT COALESCE(MAX(created_at_ms), 0) FROM inbox WHERE lead_name = ?", (clean_name,)).fetchone()[0]
        child_entries: list[tuple[str, str, int]] = [
            ("task", str(r["id"]), max(base_now, int(r["updated_at_ms"] or 0))) for r in task_rows
        ]
        child_entries.extend(
            ("decision", str(r["id"]), max(base_now, int(r["updated_at_ms"] or 0))) for r in dec_rows
        )
        inst_ts = max(
            base_now,
            int(inst_row["updated_at_ms"] or 0),
            int(inbox_max or 0),
            *(ts for _, _, ts in child_entries),
        )
        conn.execute("DELETE FROM instances WHERE name = ?", (clean_name,))
        record_sync_tombstones(conn, [("instance", clean_name, inst_ts), *child_entries], now_ms_val=inst_ts)
        bump_rev(conn, home)
        return True


def claim_owner(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    session_id: str,
    *,
    harness: str = DEFAULT_HARNESS,
    cwd: str = "",
    updated_at_ms: int | None = None,
    bind: bool = True,
) -> dict[str, Any]:
    clean_lead = str(lead_name or "").strip()
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        raise ValueError("session_id must not be empty")
    norm_harness = normalize_harness(harness, home=home)
    ts = now_ms() if updated_at_ms is None else int(updated_at_ms)
    with tx(conn):
        cur = conn.execute(
            """
            UPDATE instances
            SET owner_session = ?, owner_harness = ?, owner_cwd = ?, owner_updated_at_ms = ?
            WHERE name = ?
            """,
            (clean_sid, norm_harness, str(cwd or "").strip(), ts, clean_lead),
        )
        if cur.rowcount == 0:
            raise FileNotFoundError(f"Instance not found: {clean_lead}")
        if bind:
            conn.execute(
                """
                INSERT INTO session_bindings(harness, session_id, lead_name, updated_at_ms)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(harness, session_id) DO UPDATE SET
                    lead_name = excluded.lead_name, updated_at_ms = excluded.updated_at_ms
                """,
                (norm_harness, clean_sid, clean_lead, ts),
            )
        bump_rev(conn, home)
    return get_owner(conn, clean_lead) or {}


def get_owner(conn: sqlite3.Connection, lead_name: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT name, owner_session, owner_harness, owner_cwd, owner_updated_at_ms FROM instances WHERE name = ?",
        (str(lead_name or "").strip(),),
    ).fetchone()
    if row is None:
        return None
    return {
        "lead_name": row["name"],
        "owner_session": row["owner_session"],
        "owner_harness": row["owner_harness"],
        "owner_cwd": row["owner_cwd"],
        "owner_updated_at_ms": int(row["owner_updated_at_ms"] or 0),
    }


def create_task(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    title: str,
    *,
    task_id: str | None = None,
    code: str = "",
    short_title: str = "",
    status: str = "active",
    lifecycle_state: str | None = None,
    task_type: str = "general",
    verification_level: str = "UNVERIFIED",
    current_run_id: str = "",
    revision: str = "",
    ext_ref: str | None = None,
    agent_id: str = "",
    model_tier: str = "",
    summary_path: str = "",
    depends_on: list[str] | None = None,
    sublines: list[str] | None = None,
    raw_text: str = "",
    queued: bool = False,
    started_at_ms: int | None = None,
    started_source: str = "unknown",
    created_at_ms: int | None = None,
    repo: str | None = None,
    bump: bool = True,
    project: bool = True,
) -> dict[str, Any]:
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("Task title must not be empty")
    clean_short_title = normalize_short_title(short_title)
    clean_type = str(task_type or "general").strip().lower()
    if clean_type not in TASK_TYPES:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid task_type: {task_type!r}")
    if lifecycle_state is not None:
        eff_life = str(lifecycle_state).strip().lower()
        if eff_life not in TASK_LIFECYCLE_STATES:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid lifecycle_state: {lifecycle_state!r}")
        eff_status = _lifecycle_to_legacy_status(eff_life)
    else:
        eff_status = status
        eff_life = _default_lifecycle_for(eff_status, bool(queued))
    tid = (task_id or "").strip() or f"t-{uuid.uuid4().hex[:10]}"
    norm_ref = normalize_ext_ref(ext_ref, repo=repo) if ext_ref else None
    ts = now_ms() if created_at_ms is None else int(created_at_ms)
    eff_source = started_source if started_at_ms is None else (started_source if started_source != "unknown" else "explicit")
    lead = lead_name.strip()
    with tx(conn):
        conn.execute(
            """
            INSERT INTO tasks (
                id, lead_name, code, title, short_title, status, lifecycle_state, task_type,
                verification_level, current_run_id, revision, ext_ref, agent_id, model_tier,
                summary_path, depends_on_json, sublines_json, raw_text, queued,
                started_at_ms, started_source, created_at_ms, updated_at_ms, completed_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid, lead, str(code or "").strip(), clean_title, clean_short_title, eff_status, eff_life, clean_type,
                str(verification_level or "UNVERIFIED").strip(), str(current_run_id or "").strip(),
                str(revision or "").strip(), norm_ref or None,
                str(agent_id or "").strip(), str(model_tier or "").strip(), str(summary_path or "").strip(),
                jdumps(depends_on or []), jdumps(sublines or []), str(raw_text or ""),
                1 if (queued or eff_life == "queued") else 0, started_at_ms, eff_source, ts, ts,
                ts if eff_status != "active" else None,
            ),
        )
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, lead))
        append_outbox_event(
            conn,
            entity_type="task",
            entity_id=tid,
            op="created",
            expected_revision=str(revision or "").strip(),
            payload={"leadName": lead, "code": str(code or "").strip(), "title": clean_title, "shortTitle": clean_short_title, "taskType": clean_type, "lifecycleState": eff_life},
            created_at_ms=ts,
        )
        if bump:
            bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, lead)
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    return _row_to_task(row)


def update_task(
    conn: sqlite3.Connection,
    home: str | Path,
    task_id: str,
    *,
    lease_epoch: int | None = None,
    project: bool = True,
    **fields: Any,
) -> dict[str, Any] | None:
    req_status = fields.get("status")
    req_life = fields.get("lifecycle_state")
    if req_status == "done" or req_life in ("delivered", "archived"):
        raise KernelError(
            ERROR_INVALID_STATE_TRANSITION,
            "禁止通过通用 update_task 直接将任务设为完成态（done/delivered/archived），"
            "请改用 complete_task / `task complete` / `task deliver` 走状态机与证据验收门禁。",
            details={"taskId": task_id, "requestedStatus": req_status, "requestedLifecycleState": req_life},
        )
    if "task_type" in fields and fields["task_type"] is not None:
        clean_type = str(fields["task_type"]).strip().lower()
        if clean_type not in TASK_TYPES:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid task_type: {fields['task_type']!r}")
        fields["task_type"] = clean_type
    if req_life is not None:
        clean_life = str(req_life).strip().lower()
        if clean_life not in TASK_LIFECYCLE_STATES:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid lifecycle_state: {req_life!r}")
        fields["lifecycle_state"] = clean_life

    if "short_title" in fields and fields["short_title"] is not None:
        fields["short_title"] = normalize_short_title(fields["short_title"])

    col_map = {
        "code": "code", "title": "title", "short_title": "short_title", "agent_id": "agent_id",
        "model_tier": "model_tier", "summary_path": "summary_path", "raw_text": "raw_text",
        "started_at_ms": "started_at_ms", "started_source": "started_source",
        "task_type": "task_type", "revision": "revision", "current_run_id": "current_run_id",
    }
    ts = now_ms()
    with tx(conn):
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        if lease_epoch is not None:
            verify_lease(conn, "task", task_id, epoch=int(lease_epoch), now_ms_val=ts)

        cur_life = str(row["lifecycle_state"] or "") if "lifecycle_state" in row.keys() else _default_lifecycle_for(row["status"], bool(row["queued"]))
        next_life: str | None = fields.get("lifecycle_state")
        next_status: str | None = req_status
        if next_life is not None:
            allowed = ALLOWED_LIFECYCLE_TRANSITIONS.get(cur_life, frozenset())
            if next_life not in allowed:
                raise KernelError(
                    ERROR_INVALID_STATE_TRANSITION,
                    f"非法任务状态迁移：{cur_life} -> {next_life}",
                    details={"taskId": task_id, "from": cur_life, "to": next_life},
                )
            next_status = _lifecycle_to_legacy_status(next_life)
        elif next_status is not None:
            if next_status == "cancelled":
                next_life = "cancelled"
            elif next_status == "active":
                next_life = "queued" if fields.get("queued") else ("running" if cur_life in ("delivered", "cancelled", "archived") else cur_life)
            if next_life is not None and next_life not in ALLOWED_LIFECYCLE_TRANSITIONS.get(cur_life, frozenset()):
                raise KernelError(
                    ERROR_INVALID_STATE_TRANSITION,
                    f"非法任务状态迁移：{cur_life} -> {next_life}",
                    details={"taskId": task_id, "from": cur_life, "to": next_life},
                )

        sets, vals = ["updated_at_ms = ?"], [ts]
        for key, col in col_map.items():
            if key in fields and fields[key] is not None:
                sets.append(f"{col} = ?")
                vals.append(fields[key])
        if next_status is not None:
            sets.append("status = ?")
            vals.append(next_status)
        if next_life is not None:
            sets.append("lifecycle_state = ?")
            vals.append(next_life)
        if "ext_ref" in fields:
            sets.append("ext_ref = ?")
            vals.append(normalize_ext_ref(fields["ext_ref"]) or None)
        if "depends_on" in fields and fields["depends_on"] is not None:
            sets.append("depends_on_json = ?")
            vals.append(jdumps(fields["depends_on"]))
        if "sublines" in fields and fields["sublines"] is not None:
            sets.append("sublines_json = ?")
            vals.append(jdumps(fields["sublines"]))
        if "queued" in fields and fields["queued"] is not None:
            sets.append("queued = ?")
            vals.append(1 if fields["queued"] else 0)
        if next_status == "cancelled":
            sets.append("completed_at_ms = ?")
            vals.append(ts)
        vals.append(task_id)
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", vals)
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, row["lead_name"]))
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        append_outbox_event(
            conn,
            entity_type="task",
            entity_id=task_id,
            op="updated",
            epoch=int(lease_epoch or 0),
            expected_revision=str(updated["revision"] or ""),
            payload={
                "leadName": updated["lead_name"],
                "code": updated["code"],
                "title": updated["title"],
                "shortTitle": str(updated["short_title"] or "") if "short_title" in updated.keys() else "",
                "status": updated["status"],
                "lifecycleState": updated["lifecycle_state"],
                "taskType": updated["task_type"],
                "verificationLevel": updated["verification_level"],
                "summaryPath": updated["summary_path"],
                "updatedAtMs": ts,
            },
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, row["lead_name"])
    return _row_to_task(updated)


def complete_task(
    conn: sqlite3.Connection,
    home: str | Path,
    task_id: str,
    *,
    status: str = "done",
    current_revision: str = "",
    force: bool = False,
    lease_epoch: int | None = None,
    project: bool = True,
) -> dict[str, Any] | None:
    """Complete (`done` -> `delivered`) or cancel a task through state-machine & evidence gate."""
    clean_status = str(status or "done").strip().lower()
    if clean_status not in ("done", "cancelled"):
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid completion status: {status!r} (expected done or cancelled)")
    target_life = "delivered" if clean_status == "done" else "cancelled"
    ts = now_ms()
    updated_dict: dict[str, Any] | None = None
    with tx(conn):
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        if lease_epoch is not None:
            verify_lease(conn, "task", task_id, epoch=int(lease_epoch), now_ms_val=ts)

        cur_life = str(row["lifecycle_state"] or "") if "lifecycle_state" in row.keys() else _default_lifecycle_for(row["status"], bool(row["queued"]))
        if target_life not in ALLOWED_LIFECYCLE_TRANSITIONS.get(cur_life, frozenset()):
            raise KernelError(
                ERROR_INVALID_STATE_TRANSITION,
                f"非法终态迁移：{cur_life} -> {target_life}",
                details={"taskId": task_id, "from": cur_life, "to": target_life},
            )

        next_level = str(row["verification_level"] or "UNVERIFIED") if "verification_level" in row.keys() else "UNVERIFIED"
        eff_rev = str(current_revision or "").strip() or (str(row["revision"] or "") if "revision" in row.keys() else "")
        if clean_status == "done":
            gate = enforce_completion_gate(
                conn,
                task_id,
                home=home,
                current_revision=str(current_revision or "").strip(),
                force=force,
            )
            next_level = "ACCEPTED" if (gate["level"] in ("TEST_VERIFIED", "RUNTIME_VERIFIED", "ACCEPTED") and not gate["bypassed"]) else gate["level"]

        conn.execute(
            """
            UPDATE tasks
            SET status = ?, lifecycle_state = ?, verification_level = ?,
                revision = CASE WHEN ? != '' THEN ? ELSE revision END,
                completed_at_ms = ?, updated_at_ms = ?
            WHERE id = ?
            """,
            (clean_status, target_life, next_level, eff_rev, eff_rev, ts, ts, task_id),
        )
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, row["lead_name"]))
        # Teardown: auto-release this task's own active lease and surface remaining device/worktree leases.
        task_lease = get_lease(conn, "task", task_id)
        if task_lease is not None and int(task_lease["expires_at_ms"]) > ts:
            release_lease(
                conn,
                home,
                "task",
                task_id,
                epoch=lease_epoch,
                force=(lease_epoch is None),
                now_ms_val=ts,
            )
        remaining_leases, teardown_warning = check_remaining_teardown_leases(
            conn, str(row["lead_name"] or ""), now_ms_val=ts,
        )
        updated_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        updated_dict = _row_to_task(updated_row)
        if remaining_leases:
            updated_dict["remainingLeases"] = remaining_leases
            updated_dict["teardownWarning"] = teardown_warning
        _append_event_raw(
            conn,
            home,
            updated_dict["lead_name"],
            "task_completed",
            {
                "taskId": updated_dict["id"],
                "code": updated_dict["code"],
                "title": updated_dict["title"],
                "status": updated_dict["status"],
                "lifecycleState": updated_dict["lifecycle_state"],
                "verificationLevel": updated_dict["verification_level"],
                "extRef": updated_dict["ext_ref"],
            },
            ts_ms=ts,
            bump=False,
        )
        append_outbox_event(
            conn,
            entity_type="task",
            entity_id=updated_dict["id"],
            op=target_life,
            expected_revision=eff_rev,
            payload={
                "leadName": updated_dict["lead_name"],
                "status": updated_dict["status"],
                "lifecycleState": target_life,
                "verificationLevel": updated_dict["verification_level"],
            },
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, updated_dict["lead_name"])
    if updated_dict is not None and not conn.in_transaction:
        try:
            from .plugins.pump import trigger_async_pump
            trigger_async_pump(home, conn=conn)
        except Exception:
            pass
    return updated_dict


def archive_task(
    conn: sqlite3.Connection,
    home: str | Path,
    task_id: str,
    *,
    project: bool = True,
) -> dict[str, Any] | None:
    """Archive a delivered task (`delivered -> archived`), preserving all history & evidences."""
    ts = now_ms()
    with tx(conn):
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        cur_life = str(row["lifecycle_state"] or "") if "lifecycle_state" in row.keys() else _default_lifecycle_for(row["status"], bool(row["queued"]))
        if "archived" not in ALLOWED_LIFECYCLE_TRANSITIONS.get(cur_life, frozenset()):
            raise KernelError(
                ERROR_INVALID_STATE_TRANSITION,
                f"仅允许将已交付（delivered）任务归档，当前状态：{cur_life}",
                details={"taskId": task_id, "from": cur_life, "to": "archived"},
            )
        conn.execute(
            "UPDATE tasks SET status = 'done', lifecycle_state = 'archived', updated_at_ms = ? WHERE id = ?",
            (ts, task_id),
        )
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, row["lead_name"]))
        append_outbox_event(
            conn,
            entity_type="task",
            entity_id=task_id,
            op="archived",
            payload={"leadName": row["lead_name"]},
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, row["lead_name"])
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_task(updated)


def delete_task(conn: sqlite3.Connection, home: str | Path, task_id: str, *, project: bool = True) -> bool:
    clean_id = str(task_id or "").strip()
    with tx(conn):
        row = conn.execute("SELECT lead_name, updated_at_ms FROM tasks WHERE id = ?", (clean_id,)).fetchone()
        if row is None:
            return False
        del_ts = max(now_ms(), int(row["updated_at_ms"] or 0))
        conn.execute("DELETE FROM tasks WHERE id = ?", (clean_id,))
        record_sync_tombstone(conn, "task", clean_id, deleted_at_ms=del_ts)
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, row["lead_name"])
    return True


def get_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_task(row) if row is not None else None


def get_active_task_by_ext_ref(
    conn: sqlite3.Connection,
    ext_ref: str,
    *,
    repo: str | None = None,
) -> dict[str, Any] | None:
    norm = normalize_ext_ref(ext_ref, repo=repo)
    if not norm:
        return None
    row = conn.execute("SELECT * FROM tasks WHERE ext_ref = ? AND status = 'active'", (norm,)).fetchone()
    if row is not None:
        return _row_to_task(row)
    # Backward compatibility for legacy unprefixed rows (e.g. `owner/repo#123` stored prior to canonicalization).
    rows = conn.execute(
        "SELECT * FROM tasks WHERE status = 'active' AND ext_ref IS NOT NULL AND ext_ref != ''"
    ).fetchall()
    for cand in rows:
        if ext_refs_match(norm, str(cand["ext_ref"] or "")):
            return _row_to_task(cand)
    return None


def list_tasks(conn: sqlite3.Connection, lead_name: str | None = None, *, status: str | None = None) -> list[dict[str, Any]]:
    clauses, params = [], []
    if lead_name:
        clauses.append("lead_name = ?")
        params.append(lead_name.strip())
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM tasks {where} ORDER BY created_at_ms ASC, id ASC", params).fetchall()
    return [_row_to_task(r) for r in rows]
