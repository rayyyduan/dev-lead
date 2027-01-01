"""High-SNR merged notification engine for `dev-lead` Hub & mobile decision console.

Only emits notifications for 3 actionable event categories:
  1. `decision_waiting` — Pending decision requiring user approval
  2. `run_exception`    — Failed, overdue, stalled, or unreachable task run
  3. `ready_for_review` — Task awaiting user acceptance / summary review

Routine progress events are silently ignored. Notifications are deduplicated by
`(task_id, event_type, state_version)`, folded by `(lead_name, event_type)`,
and automatically withdrawn when the underlying task recovers or decision resolves.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from core.task_state import normalize_task_state
from core.utils import jdumps, jloads, now_ms

NOTIFICATION_EVENT_TYPES: tuple[str, ...] = (
    "decision_waiting",
    "run_exception",
    "ready_for_review",
)
_VALID_EVENT_TYPES = frozenset(NOTIFICATION_EVENT_TYPES)

NOTIFICATION_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS hub_notifications (
        notif_key TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        lead_name TEXT NOT NULL DEFAULT '',
        event_type TEXT NOT NULL
            CHECK(event_type IN ('decision_waiting', 'run_exception', 'ready_for_review')),
        state_version TEXT NOT NULL DEFAULT '1',
        severity TEXT NOT NULL DEFAULT 'warn',
        title TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        occurrence_count INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'unread'
            CHECK(status IN ('unread', 'withdrawn', 'read')),
        withdraw_reason TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}',
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        withdrawn_at_ms INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hub_notif_status ON hub_notifications(status, updated_at_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_hub_notif_target ON hub_notifications(task_id, event_type, status)",
)


def ensure_notification_schema(conn: sqlite3.Connection) -> None:
    """Create the `hub_notifications` table and indexes idempotently."""
    for stmt in NOTIFICATION_DDL_STATEMENTS:
        conn.execute(stmt)


def make_notification_key(task_id: str, event_type: str, state_version: str | int = 1) -> str:
    """Build deterministic deduplication key `task_id::event_type::state_version`."""
    return f"{str(task_id or '').strip()}::{str(event_type or '').strip()}::{str(state_version or '1').strip()}"


def _row_to_notification(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "notifKey": row["notif_key"],
        "taskId": row["task_id"],
        "leadName": row["lead_name"],
        "eventType": row["event_type"],
        "stateVersion": row["state_version"],
        "severity": row["severity"],
        "title": row["title"],
        "summary": row["summary"],
        "occurrenceCount": int(row["occurrence_count"] or 1),
        "status": row["status"],
        "withdrawReason": row["withdraw_reason"],
        "meta": jloads(row["meta_json"], {}),
        "createdAtMs": int(row["created_at_ms"]),
        "updatedAtMs": int(row["updated_at_ms"]),
        "withdrawnAtMs": row["withdrawn_at_ms"],
    }


def record_notification(
    conn: sqlite3.Connection,
    *,
    event_type: str,
    task_id: str,
    lead_name: str = "",
    title: str = "",
    summary: str = "",
    state_version: str | int = 1,
    severity: str = "warn",
    meta: dict[str, Any] | None = None,
    now_ms_val: int | None = None,
) -> dict[str, Any] | None:
    """Upsert an actionable notification with `(task_id, event_type, state_version)` dedup.

    Returns `None` silently for non-actionable event types (routine progress).
    """
    etype = str(event_type or "").strip().lower()
    if etype not in _VALID_EVENT_TYPES:
        return None
    tid = str(task_id or "").strip()
    if not tid:
        return None
    ensure_notification_schema(conn)
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    ver = str(state_version if state_version is not None else "1").strip() or "1"
    lead = str(lead_name or "").strip()
    sev = str(severity or ("error" if etype == "run_exception" else "warn")).strip().lower()
    if sev not in ("info", "warn", "error"):
        sev = "warn"
    key = make_notification_key(tid, etype, ver)

    # Supersede older state_versions of the same (task_id, event_type) so only latest version stays unread.
    conn.execute(
        """
        UPDATE hub_notifications
        SET status = 'withdrawn', withdraw_reason = 'superseded',
            withdrawn_at_ms = COALESCE(withdrawn_at_ms, ?), updated_at_ms = ?
        WHERE task_id = ? AND event_type = ? AND notif_key != ? AND status = 'unread'
        """,
        (ts, ts, tid, etype, key),
    )

    existing = conn.execute(
        "SELECT * FROM hub_notifications WHERE notif_key = ?",
        (key,),
    ).fetchone()
    if existing is not None:
        next_count = int(existing["occurrence_count"] or 1) + 1
        conn.execute(
            """
            UPDATE hub_notifications
            SET lead_name = CASE WHEN ? != '' THEN ? ELSE lead_name END,
                title = CASE WHEN ? != '' THEN ? ELSE title END,
                summary = CASE WHEN ? != '' THEN ? ELSE summary END,
                severity = ?,
                occurrence_count = ?,
                status = 'unread',
                withdraw_reason = '',
                withdrawn_at_ms = NULL,
                meta_json = ?,
                updated_at_ms = ?
            WHERE notif_key = ?
            """,
            (
                lead, lead,
                str(title or "").strip(), str(title or "").strip(),
                str(summary or "").strip(), str(summary or "").strip(),
                sev, next_count, jdumps(meta or jloads(existing["meta_json"], {})), ts, key,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO hub_notifications (
                notif_key, task_id, lead_name, event_type, state_version, severity,
                title, summary, occurrence_count, status, withdraw_reason, meta_json,
                created_at_ms, updated_at_ms, withdrawn_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'unread', '', ?, ?, ?, NULL)
            """,
            (
                key, tid, lead, etype, ver, sev,
                str(title or "").strip(), str(summary or "").strip(),
                jdumps(meta or {}), ts, ts,
            ),
        )
    row = conn.execute("SELECT * FROM hub_notifications WHERE notif_key = ?", (key,)).fetchone()
    return _row_to_notification(row) if row is not None else None


def withdraw_notifications(
    conn: sqlite3.Connection,
    *,
    task_id: str | None = None,
    lead_name: str | None = None,
    event_type: str | None = None,
    reason: str = "resolved",
    now_ms_val: int | None = None,
) -> int:
    """Automatically withdraw unread notifications when an issue heals or decision resolves."""
    ensure_notification_schema(conn)
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    clauses = ["status = 'unread'"]
    params: list[Any] = [str(reason or "resolved").strip(), ts, ts]
    if task_id:
        clauses.append("task_id = ?")
        params.append(str(task_id).strip())
    if lead_name:
        clauses.append("lead_name = ?")
        params.append(str(lead_name).strip())
    if event_type:
        clauses.append("event_type = ?")
        params.append(str(event_type).strip().lower())
    if len(clauses) == 1:
        return 0
    cur = conn.execute(
        f"""
        UPDATE hub_notifications
        SET status = 'withdrawn', withdraw_reason = ?, withdrawn_at_ms = ?, updated_at_ms = ?
        WHERE {' AND '.join(clauses)}
        """,
        params,
    )
    return int(cur.rowcount or 0)


def _is_child_task(conn: sqlite3.Connection, task_id: str, payload: dict[str, Any]) -> bool:
    if str(payload.get("parentId") or payload.get("parent_id") or "").strip():
        return True
    try:
        row = conn.execute("SELECT parent_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return bool(row is not None and row["parent_id"])
    except sqlite3.OperationalError:
        return False


def process_hub_event_for_notifications(
    conn: sqlite3.Connection,
    *,
    entity_type: str,
    entity_id: str,
    op: str,
    payload: dict[str, Any],
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Translate a Hub outbox event into high-SNR notification upsert or auto-withdrawal."""
    ensure_notification_schema(conn)
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    etype = str(entity_type or "").strip().lower()
    eid = str(entity_id or "").strip()
    op_low = str(op or "").strip().lower()
    lead = str(payload.get("leadName") or payload.get("lead_name") or "").strip()

    if etype == "decision":
        dec_key = str(payload.get("key") or payload.get("decisionKey") or eid).strip()
        status = str(payload.get("status") or ("pending" if op_low == "created" else op_low)).strip().lower()
        ver = payload.get("version") or 1
        title = str(payload.get("title") or dec_key).strip()
        if status == "pending":
            rec = record_notification(
                conn, event_type="decision_waiting", task_id=dec_key, lead_name=lead, title=title,
                summary=f"待拍板：{title}", state_version=ver, severity="warn",
                meta={"decisionUuid": eid, "decisionKey": dec_key, "version": ver}, now_ms_val=ts,
            )
            return {"action": "upserted", "notification": rec}
        if status in ("resolved", "cancelled"):
            cnt = withdraw_notifications(conn, task_id=dec_key, event_type="decision_waiting", reason=f"decision_{status}", now_ms_val=ts)
            if eid and eid != dec_key:
                cnt += withdraw_notifications(conn, task_id=eid, event_type="decision_waiting", reason=f"decision_{status}", now_ms_val=ts)
            return {"action": "withdrawn", "count": cnt}
        return {"action": "ignored"}

    if etype == "decision_delivery":
        dec_key = str(payload.get("decisionKey") or payload.get("decisionUuid") or "").strip()
        if op_low in ("applied", "executing", "claimed", "queued") and dec_key:
            cnt = withdraw_notifications(conn, task_id=dec_key, event_type="decision_waiting", reason=f"delivery_{op_low}", now_ms_val=ts)
            return {"action": "withdrawn", "count": cnt}
        if op_low == "undone" and dec_key:
            title = str(payload.get("title") or dec_key).strip()
            rec = record_notification(
                conn, event_type="decision_waiting", task_id=dec_key, lead_name=lead, title=title,
                summary=f"已撤回，等待重新拍板：{title}", state_version=payload.get("version") or ts,
                severity="warn", meta={"decisionKey": dec_key, "deliveryId": eid}, now_ms_val=ts,
            )
            return {"action": "upserted", "notification": rec}
        if op_low == "failed" and dec_key:
            err = str(payload.get("error") or "决策投递失败").strip()
            rec = record_notification(
                conn, event_type="run_exception", task_id=dec_key, lead_name=lead,
                title=f"决策投递失败：{dec_key}", summary=err, state_version=payload.get("version") or eid,
                severity="error", meta={"deliveryId": eid, "decisionKey": dec_key}, now_ms_val=ts,
            )
            return {"action": "upserted", "notification": rec}
        return {"action": "ignored"}

    if etype == "task_children_completed" or (etype == "task" and op_low == "task_children_completed"):
        pid = str(payload.get("taskId") or eid).strip()
        done_cnt = int(payload.get("done") or 0)
        total_cnt = int(payload.get("total") or 0)
        all_canceled = bool(payload.get("allCanceled"))
        p_label = str(payload.get("title") or payload.get("parentCode") or pid).strip()
        summary = (
            f"全部 {total_cnt} 个子任务已取消，请确认父任务是否同步取消或重拆"
            if all_canceled
            else f"子单全齐（{done_cnt}/{total_cnt}），待父单总验收：{p_label}"
        )
        rec = record_notification(
            conn, event_type="ready_for_review", task_id=pid, lead_name=lead,
            title=f"子单全齐，待父单总验收：{p_label}", summary=summary,
            state_version=f"children_done:{done_cnt}:{total_cnt}:{payload.get('childTaskId') or ts}",
            severity="info", meta={"kind": "task_children_completed", **payload}, now_ms_val=ts,
        )
        return {"action": "upserted", "notification": rec}

    if etype == "task":
        raw_state = str(payload.get("state") or "").strip().lower()
        if raw_state:
            try:
                task_state = normalize_task_state(raw_state)
            except Exception:
                task_state = ""
        else:
            task_state = ""
        health_obs = str(payload.get("runHealth") or payload.get("healthObservation") or payload.get("health_observation") or "").strip().lower()
        is_stalled = bool(payload.get("isStalled") or payload.get("is_stalled"))
        has_fresh_summary = bool(payload.get("hasFreshSummary") or payload.get("has_fresh_summary"))
        consec_err = int(payload.get("consecutiveErrors") or payload.get("consecutive_errors") or 0)
        title = str(payload.get("title") or payload.get("code") or eid).strip()
        ver = payload.get("version") or payload.get("stateVersion") or payload.get("revision") or payload.get("updatedAtMs") or 1
        if task_state in ("done", "canceled") or op_low in ("archived", "done", "canceled"):
            reason_tag = f"task_{task_state or op_low}"
            total = (
                withdraw_notifications(conn, task_id=eid, event_type="decision_waiting", reason=reason_tag, now_ms_val=ts)
                + withdraw_notifications(conn, task_id=eid, event_type="run_exception", reason=reason_tag, now_ms_val=ts)
                + withdraw_notifications(conn, task_id=eid, event_type="ready_for_review", reason=reason_tag, now_ms_val=ts)
            )
            return {"action": "withdrawn", "count": total} if total > 0 else {"action": "ignored"}
        if task_state == "needs_you":
            withdraw_notifications(conn, task_id=eid, event_type="run_exception", reason="task_needs_you", now_ms_val=ts)
            rec = record_notification(
                conn, event_type="decision_waiting", task_id=eid, lead_name=lead, title=title,
                summary=f"待拍板：{title}", state_version=f"needs_you:{ver}", severity="warn",
                meta={"state": "needs_you"}, now_ms_val=ts,
            )
            return {"action": "upserted", "notification": rec}
        if health_obs in ("overdue", "unreachable") or is_stalled or consec_err >= 2:
            err_kind = health_obs if health_obs in ("overdue", "unreachable") else ("stalled" if is_stalled else f"errors_{consec_err}")
            reason = str(payload.get("lastError") or payload.get("error") or f"任务异常（{err_kind}）").strip()
            rec = record_notification(
                conn, event_type="run_exception", task_id=eid, lead_name=lead, title=title, summary=reason,
                state_version=f"{err_kind}:{ver}", severity="error",
                meta={"state": task_state, "healthObservation": health_obs}, now_ms_val=ts,
            )
            return {"action": "upserted", "notification": rec}
        if task_state == "working" and has_fresh_summary:
            if _is_child_task(conn, eid, payload) and not payload.get("forceReviewNotify"):
                return {"action": "ignored", "reason": "child_task_suppressed"}
            withdraw_notifications(conn, task_id=eid, event_type="run_exception", reason="entered_review", now_ms_val=ts)
            vlevel = str(payload.get("verificationLevel") or payload.get("verification_level") or "UNVERIFIED").strip()
            rec = record_notification(
                conn, event_type="ready_for_review", task_id=eid, lead_name=lead, title=title,
                summary=f"待核收（{vlevel}）：{title}", state_version=f"review:{ver}", severity="info",
                meta={"state": task_state, "verificationLevel": vlevel}, now_ms_val=ts,
            )
            return {"action": "upserted", "notification": rec}
        if task_state in ("working", "planned", "waiting"):
            reason_tag = f"task_{task_state}"
            total = (
                withdraw_notifications(conn, task_id=eid, event_type="decision_waiting", reason=reason_tag, now_ms_val=ts)
                + withdraw_notifications(conn, task_id=eid, event_type="run_exception", reason=reason_tag, now_ms_val=ts)
            )
            return {"action": "withdrawn", "count": total} if total > 0 else {"action": "ignored"}
        return {"action": "ignored"}

    if etype == "run":
        task_id = str(payload.get("taskId") or payload.get("task_id") or eid).strip()
        run_status = str(payload.get("status") or "").strip().lower()
        if op_low == "finished:failed" or run_status == "failed":
            err = str(payload.get("error") or "执行运行失败").strip()
            rec = record_notification(
                conn,
                event_type="run_exception",
                task_id=task_id,
                lead_name=lead,
                title=f"运行失败：{task_id}",
                summary=err,
                state_version=f"run_failed:{eid}",
                severity="error",
                meta={"runId": eid},
                now_ms_val=ts,
            )
            return {"action": "upserted", "notification": rec}
        if op_low == "finished:succeeded" or run_status == "succeeded":
            withdraw_notifications(conn, task_id=task_id, event_type="run_exception", reason="run_succeeded", now_ms_val=ts)
            if _is_child_task(conn, task_id, payload) and not payload.get("forceReviewNotify"):
                return {"action": "ignored", "reason": "child_task_suppressed"}
            rec = record_notification(
                conn,
                event_type="ready_for_review",
                task_id=task_id,
                lead_name=lead,
                title=f"待验收：{task_id}",
                summary="执行已完成，等待验收",
                state_version=f"run_ok:{eid}",
                severity="info",
                meta={"runId": eid},
                now_ms_val=ts,
            )
            return {"action": "upserted", "notification": rec}
        if op_low == "started":
            cnt = withdraw_notifications(conn, task_id=task_id, event_type="run_exception", reason="run_restarted", now_ms_val=ts)
            return {"action": "withdrawn", "count": cnt}
        return {"action": "ignored"}

    return {"action": "ignored"}


def list_notifications(
    conn: sqlite3.Connection,
    *,
    include_withdrawn: bool = False,
    fold: bool = True,
    limit: int = 100,
) -> dict[str, Any]:
    """Return high-SNR notifications with category folding & unread counts."""
    ensure_notification_schema(conn)
    safe_limit = max(1, min(int(limit), 500))
    where = "" if include_withdrawn else "WHERE status = 'unread'"
    rows = conn.execute(
        f"SELECT * FROM hub_notifications {where} ORDER BY updated_at_ms DESC, notif_key ASC LIMIT ?",
        (safe_limit,),
    ).fetchall()
    items = [_row_to_notification(r) for r in rows]
    unread = [it for it in items if it["status"] == "unread"]

    groups: list[dict[str, Any]] = []
    if fold:
        buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for it in unread:
            bkey = (it["eventType"], it["leadName"] or "_global")
            buckets.setdefault(bkey, []).append(it)
        for (etype, lead), members in buckets.items():
            total_occ = sum(int(m.get("occurrenceCount") or 1) for m in members)
            groups.append({
                "eventType": etype,
                "leadName": "" if lead == "_global" else lead,
                "itemCount": len(members),
                "foldedOccurrences": total_occ,
                "latestUpdatedAtMs": max(int(m["updatedAtMs"]) for m in members),
                "items": members,
            })
        groups.sort(key=lambda g: (-int(g["latestUpdatedAtMs"]), g["eventType"], g["leadName"]))

    counts_by_type = {t: 0 for t in NOTIFICATION_EVENT_TYPES}
    for it in unread:
        if it["eventType"] in counts_by_type:
            counts_by_type[it["eventType"]] += 1

    return {
        "ok": True,
        "unreadCount": len(unread),
        "countsByType": counts_by_type,
        "groups": groups,
        "notifications": items,
    }


__all__ = [
    "NOTIFICATION_DDL_STATEMENTS",
    "NOTIFICATION_EVENT_TYPES",
    "ensure_notification_schema",
    "list_notifications",
    "make_notification_key",
    "process_hub_event_for_notifications",
    "record_notification",
    "withdraw_notifications",
]
