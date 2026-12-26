"""Transactional decision, snooze, and pending-ack persistence over SQLite WAL."""

from __future__ import annotations

import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .projection import render_state_md
from .schema import bump_rev, tx
from .store_comms import append_event as _append_event_raw, record_sync_tombstone
from .utils import (
    PENDING_ACK_TTL_MS,
    compute_snooze_until_ms,
    jdumps,
    jloads,
    ms_to_iso,
    normalize_harness,
    now_ms,
)


def row_to_decision(row: sqlite3.Row) -> dict[str, Any]:
    pending_ack = jloads(row["pending_ack_json"], None)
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
        bump_rev(conn, home)
        if project:
            render_state_md(conn, home, lead)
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
        bump_rev(conn, home)
        if project:
            render_state_md(conn, home, row["lead_name"])
        updated = conn.execute("SELECT * FROM decisions WHERE id = ?", (row["id"],)).fetchone()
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
        conn.execute(
            """
            UPDATE decisions
            SET status = ?, resolved_option = ?, resolved_note = ?, resolved_at_ms = ?,
                snoozed_until_ms = NULL, snooze_duration = '', pending_ack_json = NULL, updated_at_ms = ?
            WHERE id = ?
            """,
            (status, str(selected_option or "").strip(), str(note or "").strip(), ts, ts, row["id"]),
        )
        bump_rev(conn, home)
        if project:
            render_state_md(conn, home, row["lead_name"])
        updated = conn.execute("SELECT * FROM decisions WHERE id = ?", (row["id"],)).fetchone()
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
            render_state_md(conn, home, row["lead_name"])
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
