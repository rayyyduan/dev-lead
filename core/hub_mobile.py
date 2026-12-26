"""Mobile 4-zone overview, idempotent decision submission, and 5s server undo for Hub."""

from __future__ import annotations

import sqlite3
import uuid
from typing import Any

from .errors import ERROR_DECISION_CONFLICT, ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError
from .notifications import list_notifications, process_hub_event_for_notifications
from .utils import DEFAULT_UNDO_WINDOW_MS, jdumps, jloads, now_ms


def _hub_cursor(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS c FROM hub_events").fetchone()
    return int(row["c"]) if row else 0


def build_hub_mobile_overview(conn: sqlite3.Connection) -> dict[str, Any]:
    """Assemble the 4-zone mobile view directly from Hub SQLite materialized tables."""
    ts = now_ms()
    dec_rows = conn.execute(
        "SELECT * FROM hub_decisions WHERE status = 'pending' ORDER BY since_ms ASC, updated_at_ms DESC"
    ).fetchall()
    del_rows = conn.execute(
        "SELECT * FROM hub_deliveries ORDER BY created_at_ms DESC LIMIT 50"
    ).fetchall()
    task_rows = conn.execute(
        "SELECT * FROM hub_tasks WHERE status = 'active' ORDER BY updated_at_ms DESC"
    ).fetchall()
    inst_rows = conn.execute("SELECT * FROM hub_instances ORDER BY name ASC").fetchall()
    notifs = list_notifications(conn, include_withdrawn=False, fold=True, limit=100)
    cursor = _hub_cursor(conn)

    latest_del_by_dec: dict[str, dict[str, Any]] = {}
    deliveries_out: list[dict[str, Any]] = []
    for r in del_rows:
        rec = {
            "deliveryId": r["delivery_id"],
            "decisionUuid": r["decision_uuid"],
            "decisionKey": r["decision_key"],
            "leadName": r["lead_name"],
            "optionId": r["option_id"],
            "note": r["note"],
            "requestId": r["request_id"],
            "state": r["state"],
            "undoUntilMs": int(r["undo_until_ms"] or 0),
            "lastError": r["last_error"],
            "createdAtMs": int(r["created_at_ms"]),
            "updatedAtMs": int(r["updated_at_ms"]),
        }
        deliveries_out.append(rec)
        if r["decision_uuid"] and r["decision_uuid"] not in latest_del_by_dec:
            latest_del_by_dec[r["decision_uuid"]] = rec

    decisions_waiting: list[dict[str, Any]] = []
    for r in dec_rows:
        lines = jloads(r["body_lines_json"], [])
        if not lines and r["body"]:
            lines = [ln.strip() for ln in str(r["body"]).splitlines() if ln.strip()]
        options = jloads(r["options_json"], [])
        recommended = next((o for o in options if isinstance(o, dict) and o.get("recommended")), None)
        decisions_waiting.append({
            "id": r["id"],
            "key": r["decision_key"] or f"{r['lead_name']}::{r['decision_id']}",
            "leadName": r["lead_name"],
            "decisionId": r["decision_id"],
            "title": r["title"],
            "briefLines": lines[:3],
            "options": options,
            "recommendedOption": recommended,
            "issueId": r["issue_id"],
            "version": int(r["version"] or 1),
            "deliveryState": r["delivery_state"],
            "latestDelivery": latest_del_by_dec.get(r["id"]),
            "sinceMs": int(r["since_ms"] or r["updated_at_ms"]),
            "domain": r["domain"],
        })

    exceptions: list[dict[str, Any]] = []
    awaiting_review: list[dict[str, Any]] = []
    by_instance: dict[str, list[dict[str, Any]]] = {str(i["name"]): [] for i in inst_rows}
    for r in task_rows:
        item = {
            "id": r["id"],
            "leadName": r["lead_name"],
            "code": r["code"],
            "title": r["title"],
            "status": r["status"],
            "lifecycleState": r["lifecycle_state"],
            "taskType": r["task_type"],
            "verificationLevel": r["verification_level"],
            "healthObservation": r["health_observation"],
            "lastError": r["last_error"],
            "summaryPath": r["summary_path"],
            "updatedAtMs": int(r["updated_at_ms"]),
        }
        by_instance.setdefault(r["lead_name"] or "_default", []).append(item)
        if r["lifecycle_state"] == "failed" or r["health_observation"] in ("overdue", "unreachable"):
            exceptions.append(item)
        elif r["lifecycle_state"] == "awaiting_review":
            awaiting_review.append(item)

    return {
        "ok": True,
        "nowMs": ts,
        "cursor": cursor,
        "decisionsWaiting": decisions_waiting,
        "exceptions": exceptions,
        "awaitingReview": awaiting_review,
        "allTasksByInstance": [
            {"leadName": k, "tasks": v, "count": len(v)}
            for k, v in sorted(by_instance.items())
        ],
        "deliveries": deliveries_out,
        "notifications": notifs,
    }


def submit_hub_mobile_decision(conn: sqlite3.Connection, body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Record an idempotent mobile decision delivery with optimistic lock & 5s undo window."""
    lead = str(body.get("leadName") or body.get("lead_name") or "").strip()
    dec_id = str(body.get("decisionId") or body.get("decision_id") or "").strip()
    dec_uuid = str(body.get("decisionUuid") or body.get("decision_uuid") or "").strip()
    dec_key = str(body.get("key") or (f"{lead}::{dec_id}" if lead and dec_id else "")).strip()
    opt = str(body.get("optionId") or body.get("selectedOption") or body.get("option") or "").strip()
    note = str(body.get("note") or "").strip()
    req_id = str(body.get("requestId") or body.get("request_id") or "").strip() or f"req-{uuid.uuid4().hex[:14]}"
    expected_ver = body.get("expectedVersion") if "expectedVersion" in body else body.get("expected_version")
    undo_ms = max(0, int(body.get("undoWindowMs") if body.get("undoWindowMs") is not None else DEFAULT_UNDO_WINDOW_MS))
    if not opt and not note:
        raise KernelError(ERROR_INVALID_ARGS, "selectedOption or note must not be empty")
    ts = now_ms()

    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute("SELECT * FROM hub_deliveries WHERE request_id = ?", (req_id,)).fetchone()
        if existing is not None:
            dec_row = conn.execute("SELECT * FROM hub_decisions WHERE id = ?", (existing["decision_uuid"],)).fetchone()
            cursor = _hub_cursor(conn)
            conn.execute("COMMIT")
            return (
                {
                    "ok": True,
                    "idempotent": True,
                    "deliveryId": existing["delivery_id"],
                    "requestId": existing["request_id"],
                    "deliveryState": existing["state"],
                    "version": int(dec_row["version"]) if dec_row else int(existing["expected_version"]) + 1,
                    "undoUntilMs": int(existing["undo_until_ms"] or 0),
                    "cursor": cursor,
                },
                None,
            )

        dec_row = None
        if dec_uuid:
            dec_row = conn.execute("SELECT * FROM hub_decisions WHERE id = ?", (dec_uuid,)).fetchone()
        if dec_row is None and dec_key:
            dec_row = conn.execute("SELECT * FROM hub_decisions WHERE decision_key = ?", (dec_key,)).fetchone()
        if dec_row is None and lead and dec_id:
            dec_row = conn.execute(
                "SELECT * FROM hub_decisions WHERE lead_name = ? AND decision_id = ?",
                (lead, dec_id),
            ).fetchone()
        if dec_row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Decision not found in hub: {dec_uuid or dec_key or dec_id}")

        cur_ver = int(dec_row["version"] or 1)
        if dec_row["status"] != "pending":
            raise KernelError(ERROR_DECISION_CONFLICT, f"Decision {dec_row['decision_key']} is already {dec_row['status']}")
        if expected_ver is not None and int(expected_ver) != cur_ver:
            raise KernelError(
                ERROR_DECISION_CONFLICT,
                f"Decision version conflict: expected v{expected_ver}, current v{cur_ver}",
                details={"expectedVersion": int(expected_ver), "currentVersion": cur_ver},
            )

        delivery_id = f"del-{uuid.uuid4().hex[:12]}"
        next_ver = cur_ver + 1
        undo_until = ts + undo_ms
        eff_lead = str(dec_row["lead_name"] or lead)
        eff_key = str(dec_row["decision_key"] or f"{eff_lead}::{dec_row['decision_id']}")
        conn.execute(
            """
            INSERT INTO hub_deliveries(
                delivery_id, decision_uuid, decision_key, lead_name, option_id, note,
                request_id, expected_version, state, undo_until_ms, last_error, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, '', ?, ?)
            """,
            (delivery_id, dec_row["id"], eff_key, eff_lead, opt, note, req_id, cur_ver, undo_until, ts, ts),
        )
        conn.execute(
            "UPDATE hub_decisions SET version = ?, delivery_state = 'queued', updated_at_ms = ? WHERE id = ?",
            (next_ver, ts, dec_row["id"]),
        )
        ev_id = f"obx-hub-{ts}-{uuid.uuid4().hex[:10]}"
        ev_payload = {
            "decisionUuid": dec_row["id"],
            "decisionKey": eff_key,
            "leadName": eff_lead,
            "optionId": opt,
            "note": note,
            "requestId": req_id,
            "version": next_ver,
            "undoUntilMs": undo_until,
        }
        conn.execute(
            """
            INSERT INTO hub_events(
                event_id, host_id, domain, entity_type, entity_id, op,
                epoch, expected_revision, payload_json, created_at_ms, received_at_ms
            ) VALUES (?, 'hub-mobile', 'shared', 'decision_delivery', ?, 'queued', 0, '', ?, ?, ?)
            """,
            (ev_id, delivery_id, jdumps(ev_payload), ts, ts),
        )
        process_hub_event_for_notifications(
            conn, entity_type="decision_delivery", entity_id=delivery_id, op="queued", payload=ev_payload, now_ms_val=ts,
        )
        cursor = _hub_cursor(conn)
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    return (
        {
            "ok": True,
            "idempotent": False,
            "deliveryId": delivery_id,
            "requestId": req_id,
            "deliveryState": "queued",
            "version": next_ver,
            "undoUntilMs": undo_until,
            "cursor": cursor,
        },
        {"deliveryId": delivery_id, "state": "queued", "cursor": cursor},
    )


def undo_hub_mobile_decision(conn: sqlite3.Connection, body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Undo a queued/claimed mobile delivery inside its server undo window."""
    delivery_id = str(body.get("deliveryId") or body.get("delivery_id") or "").strip()
    dec_key = str(body.get("key") or "").strip()
    reason = str(body.get("reason") or "mobile_undo").strip()
    ts = now_ms()

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = None
        if delivery_id:
            row = conn.execute("SELECT * FROM hub_deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
        elif dec_key:
            row = conn.execute(
                "SELECT * FROM hub_deliveries WHERE decision_key = ? ORDER BY created_at_ms DESC LIMIT 1",
                (dec_key,),
            ).fetchone()
        if row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Delivery not found: {delivery_id or dec_key}")
        if row["state"] == "undone":
            cursor = _hub_cursor(conn)
            conn.execute("COMMIT")
            return ({"ok": True, "alreadyUndone": True, "deliveryId": row["delivery_id"], "deliveryState": "undone", "cursor": cursor}, None)
        if row["state"] in ("executing", "applied"):
            raise KernelError(ERROR_DECISION_CONFLICT, f"Delivery {row['delivery_id']} is already {row['state']}")
        if int(row["undo_until_ms"] or 0) > 0 and ts > int(row["undo_until_ms"]):
            raise KernelError(ERROR_DECISION_CONFLICT, f"Delivery {row['delivery_id']} undo window expired")

        conn.execute(
            "UPDATE hub_deliveries SET state = 'undone', last_error = ?, updated_at_ms = ? WHERE delivery_id = ?",
            (reason, ts, row["delivery_id"]),
        )
        conn.execute(
            "UPDATE hub_decisions SET status = 'pending', delivery_state = 'undone', version = version + 1, updated_at_ms = ? WHERE id = ?",
            (ts, row["decision_uuid"]),
        )
        dec_after = conn.execute("SELECT * FROM hub_decisions WHERE id = ?", (row["decision_uuid"],)).fetchone()
        next_ver = int(dec_after["version"]) if dec_after else 1
        ev_id = f"obx-hub-{ts}-{uuid.uuid4().hex[:10]}"
        ev_payload = {
            "decisionUuid": row["decision_uuid"],
            "decisionKey": row["decision_key"],
            "leadName": row["lead_name"],
            "title": dec_after["title"] if dec_after else row["decision_key"],
            "version": next_ver,
            "reason": reason,
        }
        conn.execute(
            """
            INSERT INTO hub_events(
                event_id, host_id, domain, entity_type, entity_id, op,
                epoch, expected_revision, payload_json, created_at_ms, received_at_ms
            ) VALUES (?, 'hub-mobile', 'shared', 'decision_delivery', ?, 'undone', 0, '', ?, ?, ?)
            """,
            (ev_id, row["delivery_id"], jdumps(ev_payload), ts, ts),
        )
        process_hub_event_for_notifications(
            conn, entity_type="decision_delivery", entity_id=row["delivery_id"], op="undone", payload=ev_payload, now_ms_val=ts,
        )
        cursor = _hub_cursor(conn)
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    return (
        {
            "ok": True,
            "alreadyUndone": False,
            "deliveryId": row["delivery_id"],
            "deliveryState": "undone",
            "version": next_ver,
            "cursor": cursor,
        },
        {"deliveryId": row["delivery_id"], "state": "undone", "cursor": cursor},
    )


__all__ = [
    "build_hub_mobile_overview",
    "submit_hub_mobile_decision",
    "undo_hub_mobile_decision",
]
