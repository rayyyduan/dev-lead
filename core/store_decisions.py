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


def create_decision(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    title: str,
    *,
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
    project: bool = True,
) -> dict[str, Any]:
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("Decision title must not be empty")
    ts = now_ms()
    stable_id = (id or "").strip() or f"dec-{uuid.uuid4().hex[:12]}"
    lines = body_lines if body_lines is not None else [ln.strip() for ln in str(body or "").splitlines() if ln.strip()]
    body_text = body if body else "\n".join(lines)
    lead = lead_name.strip()
    with tx(conn):
        dec_code = (decision_id or "").strip() or _next_decision_id(conn, lead)
        conn.execute(
            """
            INSERT INTO decisions (
                id, lead_name, decision_id, title, body, body_lines_json, issue_id, issue_url,
                options_json, evidences_json, raw_markdown, status, since_ms, since_source,
                created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
            """,
            (
                stable_id, lead, dec_code, clean_title, body_text, jdumps(lines),
                str(issue_id or "").strip(), str(issue_url or "").strip(), jdumps(options or []),
                jdumps(evidences or []), str(raw_markdown or ""),
                int(since_ms) if since_ms is not None else ts, since_source, ts, ts,
            ),
        )
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, lead))
        _append_event_raw(
            conn,
            home,
            lead,
            "decision_created",
            {
                "id": stable_id,
                "decisionId": dec_code,
                "key": f"{lead}::{dec_code}",
                "title": clean_title,
                "issueId": str(issue_id or "").strip(),
                "optionCount": len(options or []),
            },
            ts_ms=ts,
            bump=False,
        )
        append_outbox_event(
            conn,
            entity_type="decision",
            entity_id=stable_id,
            op="created",
            payload={
                "leadName": lead,
                "decisionId": dec_code,
                "key": f"{lead}::{dec_code}",
                "title": clean_title,
                "body": body_text,
                "bodyLines": lines,
                "issueId": str(issue_id or "").strip(),
                "issueUrl": str(issue_url or "").strip(),
                "options": options or [],
                "evidences": evidences or [],
                "status": "pending",
                "version": 1,
                "sinceMs": int(since_ms) if since_ms is not None else ts,
            },
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, lead)
        row = conn.execute("SELECT * FROM decisions WHERE id = ?", (stable_id,)).fetchone()
    if not conn.in_transaction:
        try:
            from .plugins.pump import trigger_async_pump
            trigger_async_pump(home, conn=conn)
        except Exception:
            pass
    return row_to_decision(row)


def update_decision(
    conn: sqlite3.Connection,
    home: str | Path,
    decision_ref: str,
    *,
    lead_name: str | None = None,
    project: bool = True,
    **fields: Any,
) -> dict[str, Any] | None:
    ts = now_ms()
    with tx(conn):
        row = find_decision_row(conn, decision_ref, lead_name=lead_name)
        if row is None:
            return None
        sets, vals = ["updated_at_ms = ?"], [ts]
        for key in ("title", "body", "issue_id", "issue_url", "raw_markdown", "status"):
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
    project: bool = True,
) -> dict[str, Any] | None:
    ts = now_ms()
    with tx(conn):
        row = find_decision_row(conn, decision_ref, lead_name=lead_name)
        if row is None:
            return None
        next_delivery_state = "applied" if status == "resolved" else "undone"
        conn.execute(
            """
            UPDATE decisions
            SET status = ?, resolved_option = ?, resolved_note = ?, resolved_at_ms = ?,
                snoozed_until_ms = NULL, snooze_duration = '', pending_ack_json = NULL,
                delivery_state = ?, version = version + 1, updated_at_ms = ?
            WHERE id = ?
            """,
            (status, str(selected_option or "").strip(), str(note or "").strip(), ts, next_delivery_state, ts, row["id"]),
        )
        conn.execute(
            """
            UPDATE decision_deliveries
            SET state = ?, claim_expires_at_ms = NULL, updated_at_ms = ?
            WHERE decision_uuid = ? AND state IN ('queued', 'claimed', 'executing')
            """,
            (next_delivery_state, ts, row["id"]),
        )
        _consume_compat_inbox_for_decision(conn, row["lead_name"], row["decision_id"], ts)
        updated = conn.execute("SELECT * FROM decisions WHERE id = ?", (row["id"],)).fetchone()
        append_outbox_event(
            conn,
            entity_type="decision",
            entity_id=str(row["id"]),
            op=status,
            payload={
                "leadName": updated["lead_name"],
                "decisionId": updated["decision_id"],
                "key": f"{updated['lead_name']}::{updated['decision_id']}",
                "title": updated["title"],
                "status": updated["status"],
                "version": int(updated["version"] or 1),
                "deliveryState": updated["delivery_state"],
                "resolvedOption": updated["resolved_option"],
                "resolvedNote": updated["resolved_note"],
            },
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, row["lead_name"])
    return row_to_decision(updated)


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
    now_ms_val: int | None = None, project: bool = True,
) -> dict[str, Any]:
    """Atomically record a two-state decision submission with optimistic lock, idempotency, and server undo window."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    clean_opt, clean_note = str(option_id or "").strip(), str(note or "").strip()
    clean_req_id = str(request_id or "").strip() or f"req-{uuid.uuid4().hex[:14]}"
    clean_delivery_mode = str(delivery or "inbox_queued").strip() or "inbox_queued"
    eff_undo_ms = max(0, int(undo_window_ms))

    with tx(conn):
        existing_del = conn.execute("SELECT * FROM decision_deliveries WHERE request_id = ?", (clean_req_id,)).fetchone()
        if existing_del is not None:
            dec_row = conn.execute("SELECT * FROM decisions WHERE id = ?", (existing_del["decision_uuid"],)).fetchone()
            return {
                "ok": True, "idempotent": True,
                "decision": row_to_decision(dec_row) if dec_row is not None else None,
                "delivery": row_to_delivery(existing_del), "inbox_id": None,
            }

        row = find_decision_row(conn, decision_ref, lead_name=lead_name)
        if row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Decision not found: {decision_ref}")

        cur_version = int(row["version"] or 1)
        dec_key = f"{row['lead_name']}::{row['decision_id']}"
        if row["status"] != "pending":
            raise KernelError(
                ERROR_DECISION_CONFLICT,
                f"决策 {dec_key} 当前状态为 {row['status']}，不可再次提交",
                details={"decisionKey": dec_key, "status": row["status"], "currentVersion": cur_version},
            )
        if expected_version is not None and int(expected_version) != cur_version:
            raise KernelError(
                ERROR_DECISION_CONFLICT,
                f"决策 {dec_key} 版本冲突（期望 v{expected_version}，当前 v{cur_version}）",
                details={"decisionKey": dec_key, "expectedVersion": int(expected_version), "currentVersion": cur_version},
            )

        final_msg = str(message or "").strip() or format_decision_message(row["decision_id"], row["title"], clean_opt, clean_note)
        if not final_msg:
            raise KernelError(ERROR_INVALID_ARGS, "Decision option, note, or message must not be empty")

        # Supersede any prior queued/claimed deliveries for the same decision so A->B changes are never lost.
        prior_rows = conn.execute(
            "SELECT delivery_id FROM decision_deliveries WHERE decision_uuid = ? AND state IN ('queued', 'claimed')",
            (row["id"],),
        ).fetchall()
        for pr in prior_rows:
            conn.execute(
                "UPDATE decision_deliveries SET state = 'undone', last_error = 'superseded', updated_at_ms = ? WHERE delivery_id = ?",
                (ref_ms, pr["delivery_id"]),
            )
            _consume_compat_inbox_for_delivery(conn, str(pr["delivery_id"]), ref_ms)

        delivery_id = f"del-{uuid.uuid4().hex[:12]}"
        next_version, undo_until = cur_version + 1, ref_ms + eff_undo_ms
        initial_state = "applied" if resolve else "queued"
        norm_h = normalize_harness(harness, home=home) if harness else ""
        conn.execute(
            "INSERT INTO decision_deliveries (delivery_id, decision_uuid, decision_key, lead_name, option_id, note, "
            "request_id, expected_version, state, undo_until_ms, claimed_by, claim_expires_at_ms, attempt_count, "
            "last_error, created_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', NULL, 0, '', ?, ?)",
            (delivery_id, row["id"], dec_key, row["lead_name"], clean_opt, clean_note, clean_req_id, cur_version, initial_state, undo_until, ref_ms, ref_ms),
        )

        if resolve:
            conn.execute(
                "UPDATE decisions SET status = 'resolved', resolved_option = ?, resolved_note = ?, resolved_at_ms = ?, "
                "snoozed_until_ms = NULL, snooze_duration = '', pending_ack_json = NULL, version = ?, "
                "delivery_state = 'applied', updated_at_ms = ? WHERE id = ?",
                (clean_opt, clean_note, ref_ms, next_version, ref_ms, row["id"]),
            )
        else:
            ack = {
                "sentAtMs": ref_ms, "expiresAtMs": ref_ms + PENDING_ACK_TTL_MS,
                "delivery": clean_delivery_mode, "deliveryId": delivery_id, "requestId": clean_req_id,
                "undoUntilMs": undo_until, "selectedOption": clean_opt, "note": clean_note,
                "owner": str(owner or "").strip(), "harness": norm_h,
            }
            conn.execute(
                "UPDATE decisions SET pending_ack_json = ?, snoozed_until_ms = NULL, snooze_duration = '', "
                "version = ?, delivery_state = 'queued', updated_at_ms = ? WHERE id = ?",
                (jdumps(ack), next_version, ref_ms, row["id"]),
            )

        inbox_id: str | None = None
        if enqueue_inbox_compat:
            item = enqueue_inbox(
                conn, home, row["lead_name"], final_msg, source="panel", title=row["title"],
                decision_id=row["decision_id"],
                meta={"selectedOption": clean_opt, "note": clean_note, "delivery": clean_delivery_mode, "deliveryId": delivery_id, "requestId": clean_req_id},
                created_at_ms=ref_ms, bump=False,
            )
            inbox_id = item["id"]

        _append_event_raw(
            conn, home, row["lead_name"], "decision_sent",
            {
                "decisionId": row["decision_id"], "key": dec_key, "deliveryId": delivery_id,
                "requestId": clean_req_id, "version": next_version, "title": row["title"],
                "selectedOption": clean_opt, "note": clean_note, "conversationId": str(owner or "").strip(),
                "harness": norm_h, "delivery": clean_delivery_mode, "undoUntilMs": undo_until,
            },
            ts_ms=ref_ms, bump=False,
        )
        append_outbox_event(
            conn, entity_type="decision_delivery", entity_id=delivery_id,
            op="queued" if not resolve else "applied",
            payload={"decisionUuid": row["id"], "decisionKey": dec_key, "leadName": row["lead_name"], "optionId": clean_opt, "requestId": clean_req_id, "version": next_version, "undoUntilMs": undo_until},
            created_at_ms=ref_ms,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, row["lead_name"])
        dec_after = conn.execute("SELECT * FROM decisions WHERE id = ?", (row["id"],)).fetchone()
        del_after = conn.execute("SELECT * FROM decision_deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()

    if not conn.in_transaction:
        try:
            from .plugins.pump import trigger_async_pump
            trigger_async_pump(home, conn=conn)
        except Exception:
            pass
    return {
        "ok": True, "idempotent": False, "decision": row_to_decision(dec_after),
        "delivery": row_to_delivery(del_after), "inbox_id": inbox_id, "message": final_msg,
    }


def undo_decision_delivery(
    conn: sqlite3.Connection, home: str | Path, *,
    delivery_id: str = "", decision_ref: str = "", lead_name: str | None = None,
    reason: str = "", now_ms_val: int | None = None, project: bool = True,
) -> dict[str, Any]:
    """Atomically undo a queued/claimed decision delivery within its server-side `undo_until_ms` window."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    clean_did, clean_reason = str(delivery_id or "").strip(), str(reason or "").strip()

    with tx(conn):
        del_row: sqlite3.Row | None = None
        if clean_did:
            del_row = conn.execute("SELECT * FROM decision_deliveries WHERE delivery_id = ?", (clean_did,)).fetchone()
        elif decision_ref:
            dec_row = find_decision_row(conn, decision_ref, lead_name=lead_name)
            if dec_row is not None:
                del_row = conn.execute(
                    "SELECT * FROM decision_deliveries WHERE decision_uuid = ? ORDER BY created_at_ms DESC, delivery_id DESC LIMIT 1",
                    (dec_row["id"],),
                ).fetchone()
        if del_row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Decision delivery not found: {clean_did or decision_ref}")

        cur_state = str(del_row["state"])
        if cur_state == "undone":
            dec_row = conn.execute("SELECT * FROM decisions WHERE id = ?", (del_row["decision_uuid"],)).fetchone()
            return {"ok": True, "alreadyUndone": True, "delivery": row_to_delivery(del_row), "decision": row_to_decision(dec_row) if dec_row is not None else None}
        if cur_state in ("executing", "applied"):
            raise KernelError(
                ERROR_DECISION_CONFLICT,
                f"决策投递 {del_row['delivery_id']} 已进入 {cur_state} 状态，无法撤回",
                details={"deliveryId": del_row["delivery_id"], "state": cur_state},
            )
        undo_until = int(del_row["undo_until_ms"] or 0)
        if undo_until > 0 and ref_ms > undo_until:
            raise KernelError(
                ERROR_DECISION_CONFLICT,
                f"决策投递 {del_row['delivery_id']} 已超过服务端撤销窗口，无法撤回",
                details={"deliveryId": del_row["delivery_id"], "undoUntilMs": undo_until, "nowMs": ref_ms},
            )

        conn.execute(
            "UPDATE decision_deliveries SET state = 'undone', claim_expires_at_ms = NULL, last_error = ?, updated_at_ms = ? WHERE delivery_id = ?",
            (clean_reason or "user_undo", ref_ms, del_row["delivery_id"]),
        )
        _consume_compat_inbox_for_delivery(conn, str(del_row["delivery_id"]), ref_ms)
        conn.execute(
            "UPDATE decisions SET status = 'pending', pending_ack_json = NULL, delivery_state = 'undone', "
            "resolved_option = '', resolved_note = '', resolved_at_ms = NULL, version = version + 1, updated_at_ms = ? WHERE id = ?",
            (ref_ms, del_row["decision_uuid"]),
        )
        _append_event_raw(
            conn, home, del_row["lead_name"], "decision_undone",
            {"deliveryId": del_row["delivery_id"], "decisionKey": del_row["decision_key"], "reason": clean_reason},
            ts_ms=ref_ms, bump=False,
        )
        append_outbox_event(
            conn, entity_type="decision_delivery", entity_id=str(del_row["delivery_id"]), op="undone",
            payload={"decisionUuid": del_row["decision_uuid"], "decisionKey": del_row["decision_key"], "reason": clean_reason},
            created_at_ms=ref_ms,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, str(del_row["lead_name"]))
        dec_after = conn.execute("SELECT * FROM decisions WHERE id = ?", (del_row["decision_uuid"],)).fetchone()
        del_after = conn.execute("SELECT * FROM decision_deliveries WHERE delivery_id = ?", (del_row["delivery_id"],)).fetchone()

    return {
        "ok": True, "alreadyUndone": False, "delivery": row_to_delivery(del_after),
        "decision": row_to_decision(dec_after) if dec_after is not None else None,
    }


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
        if clean_state == "applied" and resolve:
            conn.execute(
                "UPDATE decisions SET status = 'resolved', resolved_option = ?, resolved_note = ?, resolved_at_ms = ?, "
                "pending_ack_json = NULL, snoozed_until_ms = NULL, snooze_duration = '', delivery_state = 'applied', "
                "version = version + 1, updated_at_ms = ? WHERE id = ?",
                (row["option_id"], row["note"], ref_ms, ref_ms, row["decision_uuid"]),
            )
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
