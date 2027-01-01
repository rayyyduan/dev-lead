"""Transactional decision, snooze, and pending-ack persistence over SQLite WAL."""

from __future__ import annotations

import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .errors import (
    ERROR_DECISION_CONFLICT,
    ERROR_INVALID_ARGS,
    ERROR_INVALID_STATE_TRANSITION,
    ERROR_LEASE_EXPIRED,
    ERROR_NOT_FOUND,
    KernelError,
)
from .schema import bump_rev, schedule_projection, tx
from .store_comms import append_event as _append_event_raw, enqueue_inbox, record_sync_tombstone
from .store_runs import append_outbox_event
from .utils import (
    DEFAULT_DELIVERY_CLAIM_TTL_MS,
    DEFAULT_UNDO_WINDOW_MS,
    PENDING_ACK_TTL_MS,
    compute_snooze_until_ms,
    format_decision_message,
    jdumps,
    jloads,
    ms_to_iso,
    normalize_harness,
    now_ms,
)


def row_to_decision(row: sqlite3.Row) -> dict[str, Any]:
    pending_ack = jloads(row["pending_ack_json"], None)
    keys = row.keys()
    return {
        "id": row["id"],
        "lead_name": row["lead_name"],
        "decision_id": row["decision_id"],
        "task_id": str(row["task_id"] or "") if "task_id" in keys else "",
        "key": f"{row['lead_name']}::{row['decision_id']}",
        "title": row["title"],
        "body": row["body"],
        "body_lines": jloads(row["body_lines_json"], []),
        "issue_id": row["issue_id"],
        "issue_url": row["issue_url"],
        "options": jloads(row["options_json"], []),
        "evidences": jloads(row["evidences_json"], []),
        "raw_markdown": row["raw_markdown"],
        "status": row["status"],
        "version": int(row["version"] or 1) if "version" in keys else 1,
        "delivery_state": str(row["delivery_state"] or "") if "delivery_state" in keys else "",
        "since_ms": int(row["since_ms"]),
        "since_iso": ms_to_iso(int(row["since_ms"])),
        "since_source": row["since_source"],
        "snoozed_until_ms": row["snoozed_until_ms"],
        "snooze_duration": row["snooze_duration"],
        "pending_ack": pending_ack if isinstance(pending_ack, dict) else None,
        "resolved_option": row["resolved_option"],
        "resolved_note": row["resolved_note"],
        "created_at_ms": int(row["created_at_ms"]),
        "updated_at_ms": int(row["updated_at_ms"]),
        "resolved_at_ms": row["resolved_at_ms"],
    }


def row_to_delivery(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "delivery_id": row["delivery_id"],
        "decision_uuid": row["decision_uuid"],
        "decision_key": row["decision_key"],
        "lead_name": row["lead_name"],
        "option_id": row["option_id"],
        "note": row["note"],
        "request_id": row["request_id"],
        "expected_version": int(row["expected_version"] or 1),
        "state": row["state"],
        "undo_until_ms": int(row["undo_until_ms"] or 0),
        "claimed_by": row["claimed_by"],
        "claim_expires_at_ms": row["claim_expires_at_ms"],
        "attempt_count": int(row["attempt_count"] or 0),
        "last_error": row["last_error"],
        "created_at_ms": int(row["created_at_ms"]),
        "updated_at_ms": int(row["updated_at_ms"]),
    }


def find_decision_row(conn: sqlite3.Connection, decision_ref: str, lead_name: str | None = None) -> sqlite3.Row | None:
    ref = str(decision_ref or "").strip()
    if not ref:
        return None
    row = conn.execute("SELECT * FROM decisions WHERE id = ?", (ref,)).fetchone()
    if row is not None:
        return row
    if "::" in ref:
        lead_part, dec_id = ref.split("::", 1)
        row = conn.execute(
            "SELECT * FROM decisions WHERE lead_name = ? AND decision_id = ?",
            (lead_part.strip(), dec_id.strip()),
        ).fetchone()
        if row is not None:
            return row
    if lead_name:
        return conn.execute(
            "SELECT * FROM decisions WHERE lead_name = ? AND decision_id = ?",
            (lead_name.strip(), ref),
        ).fetchone()
    return None


_AUTO_DECISION_ID_RE = re.compile(r"^P([1-9]\d*)$")


def _next_decision_id(conn: sqlite3.Connection, lead_name: str) -> str:
    rows = conn.execute(
        "SELECT decision_id FROM decisions WHERE lead_name = ?",
        (lead_name,),
    ).fetchall()
    max_n = 0
    for row in rows:
        match = _AUTO_DECISION_ID_RE.match(str(row["decision_id"] or "").strip())
        if match:
            max_n = max(max_n, int(match.group(1)))
    return f"P{max_n + 1}"


def open_decision(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    title: str,
    *,
    task_id: str = "",
    decision_id: str | None = None,
    id: str | None = None,
    body: str = "",
    body_lines: list[str] | None = None,
    issue_id: str = "",
    issue_url: str = "",
    options: list[dict[str, Any]] | None = None,
    evidences: list[dict[str, Any]] | None = None,
    raw_markdown: str = "",
    since_ms: int | None = None,
    since_source: str = "explicit",
    replace_pending: bool = True,
    allow_freeform: bool = False,
    project: bool = True,
) -> dict[str, Any]:
    """Open (or upsert) a linted decision bound optionally to `task_id`."""
    from .decision_binding import open_bound_decision

    return open_bound_decision(
        conn, home, lead_name, title,
        task_id=task_id, decision_id=decision_id, id=id, body=body, body_lines=body_lines,
        issue_id=issue_id, issue_url=issue_url, options=options, evidences=evidences,
        raw_markdown=raw_markdown, since_ms=since_ms, since_source=since_source,
        replace_pending=replace_pending, allow_freeform=allow_freeform, project=project,
    )


def create_decision(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    title: str,
    *,
    task_id: str = "",
    decision_id: str | None = None,
    id: str | None = None,
    body: str = "",
    body_lines: list[str] | None = None,
    issue_id: str = "",
    issue_url: str = "",
    options: list[dict[str, Any]] | None = None,
    evidences: list[dict[str, Any]] | None = None,
    raw_markdown: str = "",
    since_ms: int | None = None,
    since_source: str = "explicit",
    replace_pending: bool = True,
    allow_freeform: bool = False,
    project: bool = True,
) -> dict[str, Any]:
    """Create (or upsert) a linted decision and return the decision record."""
    res = open_decision(
        conn, home, lead_name, title,
        task_id=task_id, decision_id=decision_id, id=id, body=body, body_lines=body_lines,
        issue_id=issue_id, issue_url=issue_url, options=options, evidences=evidences,
        raw_markdown=raw_markdown, since_ms=since_ms, since_source=since_source,
        replace_pending=replace_pending, allow_freeform=allow_freeform, project=project,
    )
    return res["decision"]


def update_decision(
    conn: sqlite3.Connection,
    home: str | Path,
    decision_ref: str,
    *,
    lead_name: str | None = None,
    allow_freeform: bool | None = None,
    project: bool = True,
    **fields: Any,
) -> dict[str, Any] | None:
    from .decision_lint import lint_decision

    ts = now_ms()
    with tx(conn):
        row = find_decision_row(conn, decision_ref, lead_name=lead_name)
        if row is None:
            return None
        if "status" in fields and fields["status"] is not None:
            req_st = str(fields["status"]).strip().lower()
            if req_st and req_st != str(row["status"] or "").strip().lower():
                raise KernelError(
                    ERROR_INVALID_STATE_TRANSITION,
                    "禁止通过 update_decision 直接修改决策状态，请改用 resolve_decision / submit_decision_delivery 走原子状态流转",
                    details={"decisionId": row["decision_id"], "from": row["status"], "to": req_st},
                )
        if any(k in fields and fields[k] is not None for k in ("title", "body", "body_lines", "options")):
            eff_title = str(fields["title"] if fields.get("title") is not None else row["title"])
            if fields.get("body") is not None:
                eff_body = str(fields["body"])
            elif fields.get("body_lines") is not None:
                eff_body = "\n".join(str(x).strip() for x in fields["body_lines"] if str(x).strip())
            else:
                eff_body = str(row["body"] or "")
            existing_opts = jloads(row["options_json"], [])
            eff_opts = fields["options"] if fields.get("options") is not None else existing_opts
            eff_freeform = (len(existing_opts) < 2 if fields.get("options") is None else False) if allow_freeform is None else bool(allow_freeform)
            lint_decision(eff_title, eff_body, eff_opts, allow_freeform=eff_freeform)
        sets, vals = ["version = version + 1", "updated_at_ms = ?"], [ts]
        for key in ("title", "body", "issue_id", "issue_url", "raw_markdown"):
            if key in fields and fields[key] is not None:
                sets.append(f"{key} = ?")
                vals.append(fields[key])
        for key, col in (("body_lines", "body_lines_json"), ("options", "options_json"), ("evidences", "evidences_json")):
            if key in fields and fields[key] is not None:
                sets.append(f"{col} = ?")
                vals.append(jdumps(fields[key]))
        vals.append(row["id"])
        conn.execute(f"UPDATE decisions SET {', '.join(sets)} WHERE id = ?", vals)
        updated = conn.execute("SELECT * FROM decisions WHERE id = ?", (row["id"],)).fetchone()
        append_outbox_event(
            conn,
            entity_type="decision",
            entity_id=str(row["id"]),
            op="updated",
            payload={
                "leadName": updated["lead_name"],
                "decisionId": updated["decision_id"],
                "key": f"{updated['lead_name']}::{updated['decision_id']}",
                "title": updated["title"],
                "body": updated["body"],
                "bodyLines": jloads(updated["body_lines_json"], []),
                "options": jloads(updated["options_json"], []),
                "status": updated["status"],
                "version": int(updated["version"] or 1),
            },
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, row["lead_name"])
    return row_to_decision(updated)


def resolve_decision(
    conn: sqlite3.Connection,
    home: str | Path,
    decision_ref: str,
    *,
    lead_name: str | None = None,
    selected_option: str = "",
    note: str = "",
    status: str = "resolved",
    expected_version: int | None = None,
    target_task_state: str = "working",
    project: bool = True,
) -> dict[str, Any] | None:
    """Resolve a decision (with optional version lock and bound-task pushback) and return the decision record."""
    from .decision_binding import resolve_bound_decision

    res = resolve_bound_decision(
        conn, home, decision_ref, lead_name=lead_name, selected_option=selected_option,
        note=note, status=status, expected_version=expected_version,
        target_task_state=target_task_state, project=project,
    )
    return res["decision"] if res is not None else None


def delete_decision(
    conn: sqlite3.Connection,
    home: str | Path,
    decision_ref: str,
    *,
    lead_name: str | None = None,
    project: bool = True,
) -> bool:
    with tx(conn):
        row = find_decision_row(conn, decision_ref, lead_name=lead_name)
        if row is None:
            return False
        del_ts = max(now_ms(), int(row["updated_at_ms"] or 0))
        conn.execute("DELETE FROM decisions WHERE id = ?", (row["id"],))
        record_sync_tombstone(conn, "decision", str(row["id"]), deleted_at_ms=del_ts)
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, row["lead_name"])
    return True


def get_decision(conn: sqlite3.Connection, decision_ref: str, *, lead_name: str | None = None) -> dict[str, Any] | None:
    row = find_decision_row(conn, decision_ref, lead_name=lead_name)
    return row_to_decision(row) if row is not None else None


def list_decisions(conn: sqlite3.Connection, lead_name: str | None = None, *, status: str | None = "pending") -> list[dict[str, Any]]:
    clauses, params = [], []
    if lead_name:
        clauses.append("lead_name = ?")
        params.append(lead_name.strip())
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM decisions {where} ORDER BY since_ms ASC, lead_name ASC, decision_id ASC",
        params,
    ).fetchall()
    return [row_to_decision(r) for r in rows]


def snooze_decision(
    conn: sqlite3.Connection,
    home: str | Path,
    decision_ref: str,
    *,
    lead_name: str | None = None,
    duration: str | None = None,
    until_ms: int | None = None,
    now_ms_val: int | None = None,
) -> dict[str, Any] | None:
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    target_until = compute_snooze_until_ms(duration=duration, until_ms=until_ms, now_ms_val=ref_ms)
    if target_until is None:
        raise ValueError("Invalid snooze duration (expected 15m, 1h, tomorrow, or future until_ms)")
    with tx(conn):
        row = find_decision_row(conn, decision_ref, lead_name=lead_name)
        if row is None:
            return None
        conn.execute(
            "UPDATE decisions SET snoozed_until_ms = ?, snooze_duration = ?, updated_at_ms = ? WHERE id = ?",
            (target_until, str(duration or "custom").strip(), ref_ms, row["id"]),
        )
        bump_rev(conn, home)
        updated = conn.execute("SELECT * FROM decisions WHERE id = ?", (row["id"],)).fetchone()
    return row_to_decision(updated)


def unsnooze_decision(
    conn: sqlite3.Connection,
    home: str | Path,
    decision_ref: str | None = None,
    *,
    lead_name: str | None = None,
    all_items: bool = False,
) -> int:
    ts = now_ms()
    with tx(conn):
        if all_items:
            if lead_name:
                cur = conn.execute(
                    "UPDATE decisions SET snoozed_until_ms = NULL, snooze_duration = '', updated_at_ms = ? "
                    "WHERE lead_name = ? AND snoozed_until_ms IS NOT NULL",
                    (ts, lead_name.strip()),
                )
            else:
                cur = conn.execute(
                    "UPDATE decisions SET snoozed_until_ms = NULL, snooze_duration = '', updated_at_ms = ? "
                    "WHERE snoozed_until_ms IS NOT NULL",
                    (ts,),
                )
            count = cur.rowcount
        else:
            row = find_decision_row(conn, decision_ref or "", lead_name=lead_name)
            if row is None or row["snoozed_until_ms"] is None:
                return 0
            conn.execute(
                "UPDATE decisions SET snoozed_until_ms = NULL, snooze_duration = '', updated_at_ms = ? WHERE id = ?",
                (ts, row["id"]),
            )
            count = 1
        if count > 0:
            bump_rev(conn, home)
    return count


def set_pending_ack(
    conn: sqlite3.Connection,
    home: str | Path,
    decision_ref: str,
    *,
    lead_name: str | None = None,
    delivery: str = "",
    selected_option: str = "",
    note: str = "",
    owner: str = "",
    harness: str = "",
    ttl_ms: int = PENDING_ACK_TTL_MS,
    now_ms_val: int | None = None,
) -> dict[str, Any] | None:
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    ack = {
        "sentAtMs": ref_ms,
        "expiresAtMs": ref_ms + int(ttl_ms),
        "delivery": str(delivery or "").strip(),
        "selectedOption": str(selected_option or "").strip(),
        "note": str(note or "").strip(),
        "owner": str(owner or "").strip(),
        "harness": normalize_harness(harness, home=home) if harness else "",
    }
    with tx(conn):
        row = find_decision_row(conn, decision_ref, lead_name=lead_name)
        if row is None:
            return None
        conn.execute(
            "UPDATE decisions SET pending_ack_json = ?, snoozed_until_ms = NULL, snooze_duration = '', updated_at_ms = ? WHERE id = ?",
            (jdumps(ack), ref_ms, row["id"]),
        )
        bump_rev(conn, home)
        updated = conn.execute("SELECT * FROM decisions WHERE id = ?", (row["id"],)).fetchone()
    return row_to_decision(updated)


def clear_pending_ack(
    conn: sqlite3.Connection,
    home: str | Path,
    decision_ref: str | None = None,
    *,
    lead_name: str | None = None,
    all_items: bool = False,
) -> int:
    ts = now_ms()
    with tx(conn):
        if all_items:
            if lead_name:
                cur = conn.execute(
                    "UPDATE decisions SET pending_ack_json = NULL, updated_at_ms = ? "
                    "WHERE lead_name = ? AND pending_ack_json IS NOT NULL",
                    (ts, lead_name.strip()),
                )
            else:
                cur = conn.execute(
                    "UPDATE decisions SET pending_ack_json = NULL, updated_at_ms = ? WHERE pending_ack_json IS NOT NULL",
                    (ts,),
                )
            count = cur.rowcount
        else:
            row = find_decision_row(conn, decision_ref or "", lead_name=lead_name)
            if row is None or row["pending_ack_json"] is None:
                return 0
            conn.execute("UPDATE decisions SET pending_ack_json = NULL, updated_at_ms = ? WHERE id = ?", (ts, row["id"]))
            count = 1
        if count > 0:
            bump_rev(conn, home)
    return count


def _consume_compat_inbox_for_delivery(conn: sqlite3.Connection, delivery_id: str, ts: int) -> None:
    if not delivery_id:
        return
    rows = conn.execute(
        "SELECT id, meta_json FROM inbox WHERE consumed_at_ms IS NULL AND meta_json LIKE ?",
        (f"%{delivery_id}%",),
    ).fetchall()
    matched = [r["id"] for r in rows if jloads(r["meta_json"], {}).get("deliveryId") == delivery_id]
    if matched:
        placeholders = ",".join("?" for _ in matched)
        conn.execute(f"UPDATE inbox SET consumed_at_ms = ? WHERE id IN ({placeholders})", [ts, *matched])


def _consume_compat_inbox_for_decision(conn: sqlite3.Connection, lead_name: str, decision_id: str, ts: int) -> None:
    if not lead_name or not decision_id:
        return
    rows = conn.execute(
        "SELECT id, meta_json FROM inbox WHERE lead_name = ? AND decision_id = ? AND consumed_at_ms IS NULL",
        (lead_name, decision_id),
    ).fetchall()
    matched = [r["id"] for r in rows if isinstance(jloads(r["meta_json"], {}), dict) and jloads(r["meta_json"], {}).get("deliveryId")]
    if matched:
        placeholders = ",".join("?" for _ in matched)
        conn.execute(f"UPDATE inbox SET consumed_at_ms = ? WHERE id IN ({placeholders})", [ts, *matched])


def submit_decision_delivery(
    conn: sqlite3.Connection, home: str | Path, decision_ref: str, *,
    lead_name: str | None = None, option_id: str = "", note: str = "",
    request_id: str | None = None, expected_version: int | None = None,
    undo_window_ms: int = DEFAULT_UNDO_WINDOW_MS, delivery: str = "inbox_queued",
    owner: str = "", harness: str = "", message: str = "",
    enqueue_inbox_compat: bool = True, resolve: bool = False,
    target_task_state: str = "working",
    now_ms_val: int | None = None, project: bool = True,
) -> dict[str, Any]:
    """Atomically record a decision submission with optimistic lock, idempotency, optional atomic resolve, and 5s undo."""
    from .decision_binding import submit_and_resolve_decision

    return submit_and_resolve_decision(
        conn, home, decision_ref, lead_name=lead_name, option_id=option_id, note=note,
        request_id=request_id, expected_version=expected_version, undo_window_ms=undo_window_ms,
        delivery=delivery, owner=owner, harness=harness, message=message,
        enqueue_inbox_compat=enqueue_inbox_compat, resolve=resolve,
        target_task_state=target_task_state, now_ms_val=now_ms_val, project=project,
    )


def undo_decision_delivery(
    conn: sqlite3.Connection, home: str | Path, *,
    delivery_id: str = "", decision_ref: str = "", lead_name: str | None = None,
    reason: str = "", now_ms_val: int | None = None, project: bool = True,
) -> dict[str, Any]:
    """Atomically undo a queued/claimed decision delivery within its `undo_until_ms` window (rolling back task if needed)."""
    from .decision_binding import undo_bound_decision

    return undo_bound_decision(
        conn, home, delivery_id=delivery_id, decision_ref=decision_ref, lead_name=lead_name,
        reason=reason, now_ms_val=now_ms_val, project=project,
    )


def retry_expired_deliveries(
    conn: sqlite3.Connection, home: str | Path, *, lead_name: str | None = None, now_ms_val: int | None = None,
) -> list[dict[str, Any]]:
    """Release expired `claimed` deliveries back to `queued` so crashed consumers never drop instructions."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    clean_lead = str(lead_name or "").strip()
    check_sql = "SELECT delivery_id FROM decision_deliveries WHERE state = 'claimed' AND claim_expires_at_ms IS NOT NULL AND claim_expires_at_ms <= ?"
    check_params: list[Any] = [ref_ms]
    if clean_lead:
        check_sql += " AND lead_name = ?"
        check_params.append(clean_lead)
    if conn.execute(check_sql + " LIMIT 1", check_params).fetchone() is None:
        return []

    requeued: list[dict[str, Any]] = []
    with tx(conn):
        rows = conn.execute(check_sql.replace("SELECT delivery_id", "SELECT *") + " ORDER BY created_at_ms ASC", check_params).fetchall()
        if not rows:
            return []
        for r in rows:
            conn.execute("UPDATE decision_deliveries SET state = 'queued', claimed_by = '', claim_expires_at_ms = NULL, updated_at_ms = ? WHERE delivery_id = ?", (ref_ms, r["delivery_id"]))
            conn.execute("UPDATE decisions SET delivery_state = 'queued', updated_at_ms = ? WHERE id = ?", (ref_ms, r["decision_uuid"]))
            requeued.append(row_to_delivery(r) | {"state": "queued", "claimed_by": "", "claim_expires_at_ms": None, "updated_at_ms": ref_ms})
        bump_rev(conn, home)
    return requeued


def claim_deliveries(
    conn: sqlite3.Connection, home: str | Path, lead_name: str, *,
    claimed_by: str, ttl_ms: int = DEFAULT_DELIVERY_CLAIM_TTL_MS, limit: int = 20,
    respect_undo_window: bool = False, now_ms_val: int | None = None,
) -> list[dict[str, Any]]:
    """Lease-claim queued decision deliveries (reclaiming expired claims first) without permanent read-consume."""
    clean_lead, claimer = str(lead_name or "").strip(), str(claimed_by or "").strip()
    if not clean_lead or not claimer:
        raise KernelError(ERROR_INVALID_ARGS, "claim_deliveries requires lead_name and claimed_by")
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    eff_ttl, safe_limit = max(1, int(ttl_ms)), max(1, min(int(limit), 100))

    has_candidate = conn.execute(
        "SELECT 1 FROM decision_deliveries WHERE lead_name = ? AND ("
        "state = 'queued' OR (state = 'claimed' AND claim_expires_at_ms IS NOT NULL AND claim_expires_at_ms <= ?)) LIMIT 1",
        (clean_lead, ref_ms),
    ).fetchone()
    if has_candidate is None:
        return []

    claimed_items: list[dict[str, Any]] = []
    with tx(conn):
        conn.execute(
            "UPDATE decision_deliveries SET state = 'queued', claimed_by = '', claim_expires_at_ms = NULL, updated_at_ms = ? "
            "WHERE lead_name = ? AND state = 'claimed' AND claim_expires_at_ms IS NOT NULL AND claim_expires_at_ms <= ?",
            (ref_ms, clean_lead, ref_ms),
        )
        sql = (
            "SELECT d.*, dec.decision_id AS dec_code, dec.title AS dec_title "
            "FROM decision_deliveries d LEFT JOIN decisions dec ON dec.id = d.decision_uuid "
            "WHERE d.lead_name = ? AND d.state = 'queued'"
        )
        params: list[Any] = [clean_lead]
        if respect_undo_window:
            sql += " AND d.undo_until_ms <= ?"
            params.append(ref_ms)
        rows = conn.execute(sql + " ORDER BY d.created_at_ms ASC, d.delivery_id ASC LIMIT ?", [*params, safe_limit]).fetchall()
        if not rows:
            return []
        expires_at = ref_ms + eff_ttl
        for r in rows:
            next_attempt = int(r["attempt_count"] or 0) + 1
            conn.execute(
                "UPDATE decision_deliveries SET state = 'claimed', claimed_by = ?, claim_expires_at_ms = ?, "
                "attempt_count = ?, updated_at_ms = ? WHERE delivery_id = ?",
                (claimer, expires_at, next_attempt, ref_ms, r["delivery_id"]),
            )
            conn.execute("UPDATE decisions SET delivery_state = 'claimed', updated_at_ms = ? WHERE id = ?", (ref_ms, r["decision_uuid"]))
            dec_code = str(r["dec_code"] or (r["decision_key"].split("::", 1)[1] if "::" in r["decision_key"] else ""))
            dec_title = str(r["dec_title"] or "")
            claimed_items.append(row_to_delivery(r) | {
                "state": "claimed", "claimed_by": claimer, "claim_expires_at_ms": expires_at,
                "attempt_count": next_attempt, "updated_at_ms": ref_ms, "decision_id": dec_code,
                "title": dec_title, "message": format_decision_message(dec_code, dec_title, r["option_id"], r["note"]),
            })
        bump_rev(conn, home)
    return claimed_items


def ack_delivery(
    conn: sqlite3.Connection, home: str | Path, delivery_id: str, *,
    claimed_by: str | None = None, now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Acknowledge receipt of a claimed delivery and mark it `executing`."""
    clean_did = str(delivery_id or "").strip()
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute("SELECT * FROM decision_deliveries WHERE delivery_id = ?", (clean_did,)).fetchone()
        if row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Decision delivery not found: {clean_did}")
        cur_state = str(row["state"])
        if cur_state in ("undone", "applied", "failed"):
            raise KernelError(ERROR_DECISION_CONFLICT, f"无法确认已终态的投递 {clean_did}（当前状态：{cur_state}）", details={"deliveryId": clean_did, "state": cur_state})
        if claimed_by and row["claimed_by"] and row["claimed_by"] != str(claimed_by).strip():
            if row["claim_expires_at_ms"] is not None and int(row["claim_expires_at_ms"]) > ref_ms:
                raise KernelError(ERROR_LEASE_EXPIRED, f"投递 {clean_did} 当前由 {row['claimed_by']} 持有租约", details={"deliveryId": clean_did, "claimedBy": row["claimed_by"]})
        eff_claimer = str(claimed_by or row["claimed_by"] or "").strip()
        conn.execute("UPDATE decision_deliveries SET state = 'executing', claimed_by = ?, updated_at_ms = ? WHERE delivery_id = ?", (eff_claimer, ref_ms, clean_did))
        conn.execute("UPDATE decisions SET delivery_state = 'executing', updated_at_ms = ? WHERE id = ?", (ref_ms, row["decision_uuid"]))
        append_outbox_event(conn, entity_type="decision_delivery", entity_id=clean_did, op="executing", payload={"decisionUuid": row["decision_uuid"], "claimedBy": eff_claimer}, created_at_ms=ref_ms)
        bump_rev(conn, home)
        updated = conn.execute("SELECT * FROM decision_deliveries WHERE delivery_id = ?", (clean_did,)).fetchone()
    return row_to_delivery(updated)


def finish_delivery(
    conn: sqlite3.Connection, home: str | Path, delivery_id: str, *,
    state: str = "applied", error: str = "", resolve: bool = False,
    now_ms_val: int | None = None, project: bool = True,
) -> dict[str, Any]:
    """Complete a delivery as `applied` or `failed` (optionally resolving parent decision)."""
    clean_did, clean_state = str(delivery_id or "").strip(), str(state or "applied").strip().lower()
    if clean_state not in ("applied", "failed"):
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid finish_delivery state: {state!r}")
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute("SELECT * FROM decision_deliveries WHERE delivery_id = ?", (clean_did,)).fetchone()
        if row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Decision delivery not found: {clean_did}")
        conn.execute("UPDATE decision_deliveries SET state = ?, claim_expires_at_ms = NULL, last_error = ?, updated_at_ms = ? WHERE delivery_id = ?", (clean_state, str(error or "")[:1000], ref_ms, clean_did))
        _consume_compat_inbox_for_delivery(conn, clean_did, ref_ms)
        dec_row = conn.execute("SELECT * FROM decisions WHERE id = ?", (row["decision_uuid"],)).fetchone()
        if clean_state == "applied" and resolve and dec_row is not None and dec_row["status"] == "pending":
            conn.execute(
                "UPDATE decisions SET status = 'resolved', resolved_option = ?, resolved_note = ?, resolved_at_ms = ?, "
                "pending_ack_json = NULL, snoozed_until_ms = NULL, snooze_duration = '', delivery_state = 'applied', "
                "version = version + 1, updated_at_ms = ? WHERE id = ?",
                (row["option_id"], row["note"], ref_ms, ref_ms, row["decision_uuid"]),
            )
            bound_tid = str(dec_row["task_id"] or "") if "task_id" in dec_row.keys() else ""
            if bound_tid:
                from .decision_binding import resume_bound_task_in_tx

                resume_bound_task_in_tx(conn, bound_tid, ref_ms, target_state="working", home=home, project=project)
            if project:
                schedule_projection(conn, home, str(row["lead_name"]))
        else:
            conn.execute("UPDATE decisions SET delivery_state = ?, updated_at_ms = ? WHERE id = ?", (clean_state, ref_ms, row["decision_uuid"]))
        append_outbox_event(conn, entity_type="decision_delivery", entity_id=clean_did, op=clean_state, payload={"decisionUuid": row["decision_uuid"], "error": str(error or "")[:300]}, created_at_ms=ref_ms)
        bump_rev(conn, home)
        updated = conn.execute("SELECT * FROM decision_deliveries WHERE delivery_id = ?", (clean_did,)).fetchone()
    return row_to_delivery(updated)


def list_deliveries(
    conn: sqlite3.Connection, *, lead_name: str | None = None,
    decision_uuid: str | None = None, state: str | None = None, limit: int = 50,
) -> list[dict[str, Any]]:
    clauses, params = [], []
    if lead_name:
        clauses.append("lead_name = ?")
        params.append(str(lead_name).strip())
    if decision_uuid:
        clauses.append("decision_uuid = ?")
        params.append(str(decision_uuid).strip())
    if state:
        clauses.append("state = ?")
        params.append(str(state).strip().lower())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM decision_deliveries {where} ORDER BY created_at_ms DESC, delivery_id DESC LIMIT ?", [*params, max(1, min(int(limit), 500))]).fetchall()
    return [row_to_delivery(r) for r in rows]
