"""Unified transactional domain store facade (`instances`, `tasks`, `decisions`, `inbox`, `events`, `sessions`).

Pure read APIs NEVER write to disk; write APIs run inside `BEGIN IMMEDIATE`,
call `bump_rev`, and trigger one-way `projection.render_state_md` as needed.
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .projection import render_state_md
from .schema import bump_rev, tx
from .store_comms import (
    append_event as _append_event_raw, bind_session, drain_inbox, enqueue_inbox, get_meta,
    get_session_binding, list_events, list_inbox, list_sync_tombstones, mark_session_renamed,
    record_sync_tombstone, record_sync_tombstones, set_meta,
)
from .store_decisions import (
    clear_pending_ack, create_decision, delete_decision, get_decision, list_decisions,
    resolve_decision, set_pending_ack, snooze_decision, unsnooze_decision, update_decision,
)
from .utils import (
    DEFAULT_HARNESS, ROLE_LEAD, ext_refs_match, is_valid_instance_name, jdumps, jloads,
    ms_to_local_minute, normalize_ext_ref, normalize_harness, normalize_role, now_ms,
)

__all__ = [
    "append_event", "bind_session", "claim_owner", "clear_pending_ack", "complete_task",
    "create_decision", "create_task", "delete_decision", "delete_instance", "delete_task",
    "drain_inbox", "enqueue_inbox", "get_active_task_by_ext_ref", "get_decision",
    "get_instance", "get_meta", "get_owner", "get_session_binding", "get_task",
    "list_decisions", "list_events", "list_inbox", "list_instances", "list_tasks",
    "mark_session_renamed", "resolve_decision", "set_meta", "set_pending_ack",
    "snooze_decision", "unsnooze_decision", "update_decision", "update_task", "upsert_instance",
]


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
    return {
        "id": row["id"],
        "lead_name": row["lead_name"],
        "code": row["code"],
        "title": row["title"],
        "status": row["status"],
        "ext_ref": row["ext_ref"] or "",
        "agent_id": row["agent_id"],
        "model_tier": row["model_tier"],
        "summary_path": row["summary_path"],
        "depends_on": jloads(row["depends_on_json"], []),
        "sublines": jloads(row["sublines_json"], []),
        "raw_text": row["raw_text"],
        "queued": bool(row["queued"]),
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
        bump_rev(conn, home)
        if project:
            render_state_md(conn, home, clean_name)
        row = conn.execute("SELECT * FROM instances WHERE name = ?", (clean_name,)).fetchone()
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
    status: str = "active",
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
    tid = (task_id or "").strip() or f"t-{uuid.uuid4().hex[:10]}"
    norm_ref = normalize_ext_ref(ext_ref, repo=repo) if ext_ref else None
    ts = now_ms() if created_at_ms is None else int(created_at_ms)
    eff_source = started_source if started_at_ms is None else (started_source if started_source != "unknown" else "explicit")
    lead = lead_name.strip()
    with tx(conn):
        conn.execute(
            """
            INSERT INTO tasks (
                id, lead_name, code, title, status, ext_ref, agent_id, model_tier,
                summary_path, depends_on_json, sublines_json, raw_text, queued,
                started_at_ms, started_source, created_at_ms, updated_at_ms, completed_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid, lead, str(code or "").strip(), clean_title, status, norm_ref or None,
                str(agent_id or "").strip(), str(model_tier or "").strip(), str(summary_path or "").strip(),
                jdumps(depends_on or []), jdumps(sublines or []), str(raw_text or ""),
                1 if queued else 0, started_at_ms, eff_source, ts, ts, ts if status != "active" else None,
            ),
        )
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, lead))
        if bump:
            bump_rev(conn, home)
        if project:
            render_state_md(conn, home, lead)
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    return _row_to_task(row)


def update_task(conn: sqlite3.Connection, home: str | Path, task_id: str, *, project: bool = True, **fields: Any) -> dict[str, Any] | None:
    col_map = {
        "code": "code", "title": "title", "status": "status", "agent_id": "agent_id",
        "model_tier": "model_tier", "summary_path": "summary_path", "raw_text": "raw_text",
        "started_at_ms": "started_at_ms", "started_source": "started_source",
    }
    ts = now_ms()
    with tx(conn):
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        sets, vals = ["updated_at_ms = ?"], [ts]
        for key, col in col_map.items():
            if key in fields and fields[key] is not None:
                sets.append(f"{col} = ?")
                vals.append(fields[key])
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
        if fields.get("status") in ("done", "cancelled"):
            sets.append("completed_at_ms = ?")
            vals.append(ts)
        vals.append(task_id)
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", vals)
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, row["lead_name"]))
        bump_rev(conn, home)
        if project:
            render_state_md(conn, home, row["lead_name"])
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_task(updated)


def complete_task(conn: sqlite3.Connection, home: str | Path, task_id: str, *, status: str = "done", project: bool = True) -> dict[str, Any] | None:
    updated: dict[str, Any] | None = None
    with tx(conn):
        updated = update_task(conn, home, task_id, status=status, project=project)
        if updated is not None:
            _append_event_raw(
                conn,
                home,
                updated["lead_name"],
                "task_completed",
                {
                    "taskId": updated["id"],
                    "code": updated["code"],
                    "title": updated["title"],
                    "status": updated["status"],
                    "extRef": updated["ext_ref"],
                },
                ts_ms=updated["updated_at_ms"],
                bump=False,
            )
    if updated is not None and not conn.in_transaction:
        try:
            from .plugins.pump import trigger_async_pump
            trigger_async_pump(home, conn=conn)
        except Exception:
            pass
    return updated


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
            render_state_md(conn, home, row["lead_name"])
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
