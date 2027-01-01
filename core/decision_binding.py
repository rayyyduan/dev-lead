"""Transactional task-decision strong binding, atomic resolve, 5s undo rollback, and completion gates.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .decision_lint import lint_decision, normalize_decision_title
from .errors import (
    ERROR_DECISION_CONFLICT, ERROR_DECISION_REQUIRED, ERROR_INVALID_ARGS,
    ERROR_INVALID_STATE_TRANSITION, ERROR_NOT_FOUND, ERROR_STATE_CONFLICT, KernelError,
)
from .schema import bump_rev, schedule_projection, tx
from .store_comms import append_event as _append_event_raw, enqueue_inbox
from .store_decisions import (
    _consume_compat_inbox_for_decision, _consume_compat_inbox_for_delivery,
    _next_decision_id, find_decision_row, row_to_decision, row_to_delivery,
)
from .store_runs import append_outbox_event
from .task_state import TERMINAL_TASK_STATES, normalize_task_state, validate_task_transition
from .utils import (
    DEFAULT_UNDO_WINDOW_MS, PENDING_ACK_TTL_MS, format_decision_message,
    jdumps, jloads, normalize_harness, now_ms,
)

__all__ = [
    "assert_no_pending_decisions_for_task", "cascade_cancel_task_decisions",
    "open_bound_decision", "resolve_bound_decision", "resume_bound_task_in_tx",
    "submit_and_resolve_decision", "undo_bound_decision",
]


def _ser_task(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    from .task_ops import row_to_task
    return row_to_task(row)


def _trigger_pump(home: str | Path, conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        from .extensions import trigger_async_pump_if_registered
        trigger_async_pump_if_registered(home, conn=conn)


def _invalidate_deliveries(conn: sqlite3.Connection, dec_uuid: str, lead: str, dec_code: str, reason: str, ts: int) -> None:
    for sr in conn.execute("SELECT delivery_id FROM decision_deliveries WHERE decision_uuid = ? AND state IN ('queued', 'claimed')", (dec_uuid,)).fetchall():
        conn.execute("UPDATE decision_deliveries SET state = 'undone', claim_expires_at_ms = NULL, last_error = ?, updated_at_ms = ? WHERE delivery_id = ?", (reason, ts, sr["delivery_id"]))
        _consume_compat_inbox_for_delivery(conn, str(sr["delivery_id"]), ts)
    _consume_compat_inbox_for_decision(conn, lead, dec_code, ts)


def _set_task_state_in_tx(conn: sqlite3.Connection, task_row: sqlite3.Row, next_state: str, ts: int) -> sqlite3.Row:
    tid = str(task_row["id"])
    extra = ", completed_at_ms = ?" if next_state == "canceled" else (", completed_at_ms = NULL" if next_state == "needs_you" else "")
    params: list[Any] = [next_state, ts, *([ts] if next_state == "canceled" else []), tid]
    conn.execute(f"UPDATE tasks SET state = ?, version = version + 1, updated_at_ms = ?{extra} WHERE id = ?", params)
    upd = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    append_outbox_event(conn, entity_type="task", entity_id=tid, op="updated", payload={"leadName": upd["lead_name"], "code": upd["code"], "title": upd["title"], "state": next_state, "version": int(upd["version"] or 1), "updatedAtMs": ts}, created_at_ms=ts)
    return upd


def resume_bound_task_in_tx(
    conn: sqlite3.Connection, task_id: str, ts: int, *,
    target_state: str = "working", home: str | Path | None = None, project: bool = True,
) -> tuple[str, sqlite3.Row | None, bool]:
    """Move a `needs_you` task to `target_state` (`working`/`canceled`) once zero pending decisions remain."""
    tid = str(task_id or "").strip()
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone() if tid else None
    if row is None:
        return "", None, False
    prev = normalize_task_state(row["state"])
    if prev != "needs_you" or conn.execute("SELECT 1 FROM decisions WHERE task_id = ? AND status = 'pending' LIMIT 1", (tid,)).fetchone() is not None:
        return prev, row, False
    norm_t = normalize_task_state(target_state)
    if norm_t not in ("working", "canceled"):
        raise KernelError(ERROR_INVALID_ARGS, f"Unsupported post-decision target task state: {target_state!r}")
    validate_task_transition("needs_you", norm_t, allow_system_transition=True, task_id=tid)
    updated = _set_task_state_in_tx(conn, row, norm_t, ts)
    if norm_t == "working" and home is not None:
        from .task_tree import promote_planned_ancestors_in_tx
        promote_planned_ancestors_in_tx(conn, home, tid, ts, project=project)
    return prev, updated, True


def open_bound_decision(
    conn: sqlite3.Connection, home: str | Path, lead_name: str, title: str, *,
    task_id: str = "", decision_id: str | None = None, id: str | None = None,
    body: str = "", body_lines: list[str] | None = None, issue_id: str = "", issue_url: str = "",
    options: list[dict[str, Any]] | None = None, evidences: list[dict[str, Any]] | None = None,
    raw_markdown: str = "", since_ms: int | None = None, since_source: str = "explicit",
    replace_pending: bool = True, allow_freeform: bool = False, project: bool = True,
) -> dict[str, Any]:
    """Lint, deduplicate/upsert, persist a decision, and move bound task to `needs_you` in one transaction."""
    lead, clean_title, tid = str(lead_name or "").strip(), str(title or "").strip(), str(task_id or "").strip()
    lines = body_lines if body_lines is not None else [ln.strip() for ln in str(body or "").splitlines() if ln.strip()]
    body_text = str(body) if str(body or "").strip() else "\n".join(lines)
    opts, evs = list(options or []), list(evidences or [])
    warnings = lint_decision(clean_title, body_text, opts, allow_freeform=allow_freeform)

    ts, iss_id, iss_url = now_ms(), str(issue_id or "").strip(), str(issue_url or "").strip()
    eff_since = int(since_ms) if since_ms is not None else ts
    action, superseded_ver, task_after = "created", None, None

    with tx(conn):
        if conn.execute("SELECT 1 FROM instances WHERE name = ?", (lead,)).fetchone() is None:
            raise KernelError(ERROR_NOT_FOUND, f"Instance not found: {lead}", details={"lead": lead})
        task_row, cur_t = None, ""
        if tid:
            task_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
            if task_row is None:
                raise KernelError(ERROR_NOT_FOUND, f"关联任务不存在：{tid}", details={"taskId": tid})
            if str(task_row["lead_name"] or "").strip() != lead:
                raise KernelError(ERROR_INVALID_ARGS, f"关联任务 {tid} 属于 {task_row['lead_name']}，与目标管家 {lead} 不一致", details={"taskId": tid, "taskLead": task_row["lead_name"], "lead": lead})
            cur_t = normalize_task_state(task_row["state"])
            if cur_t in TERMINAL_TASK_STATES:
                raise KernelError(ERROR_INVALID_STATE_TRANSITION, f"关联任务 {tid} 已处于终态 {cur_t}，禁止发起新拍板", details={"taskId": tid, "state": cur_t})
            existing = conn.execute("SELECT * FROM decisions WHERE task_id = ? AND status = 'pending'", (tid,)).fetchone()
        else:
            norm_t = normalize_decision_title(clean_title)
            cands = conn.execute("SELECT * FROM decisions WHERE lead_name = ? AND COALESCE(task_id, '') = '' AND status = 'pending' ORDER BY created_at_ms ASC, id ASC", (lead,)).fetchall()
            existing = next((r for r in cands if normalize_decision_title(r["title"]) == norm_t), None)

        if existing is not None:
            if not replace_pending:
                raise KernelError(ERROR_DECISION_CONFLICT, f"{'任务 ' + tid if tid else '实例 ' + lead} 已存在未决拍板 {existing['decision_id']}", details={"decisionId": existing["decision_id"], "id": existing["id"], "taskId": tid})
            dec_uuid, dec_code, superseded_ver = str(existing["id"]), str(existing["decision_id"]), int(existing["version"] or 1)
            next_ver, action = superseded_ver + 1, "updated"
            conn.execute("UPDATE decisions SET title = ?, body = ?, body_lines_json = ?, issue_id = ?, issue_url = ?, options_json = ?, evidences_json = ?, raw_markdown = ?, snoozed_until_ms = NULL, snooze_duration = '', pending_ack_json = NULL, delivery_state = '', version = ?, updated_at_ms = ? WHERE id = ?", (clean_title, body_text, jdumps(lines), iss_id, iss_url, jdumps(opts), jdumps(evs), str(raw_markdown or ""), next_ver, ts, dec_uuid))
            _invalidate_deliveries(conn, dec_uuid, lead, dec_code, "superseded", ts)
            _append_event_raw(conn, home, lead, "decision_superseded", {"id": dec_uuid, "decisionId": dec_code, "key": f"{lead}::{dec_code}", "taskId": tid, "title": clean_title, "previousTitle": existing["title"], "supersededVersion": superseded_ver, "version": next_ver, "optionCount": len(opts)}, ts_ms=ts, bump=False)
            append_outbox_event(conn, entity_type="decision", entity_id=dec_uuid, op="updated", payload={"leadName": lead, "decisionId": dec_code, "key": f"{lead}::{dec_code}", "taskId": tid, "title": clean_title, "body": body_text, "options": opts, "status": "pending", "version": next_ver, "supersededVersion": superseded_ver}, created_at_ms=ts)
        else:
            dec_uuid, dec_code = (id or "").strip() or f"dec-{uuid.uuid4().hex[:12]}", (decision_id or "").strip() or _next_decision_id(conn, lead)
            conn.execute("INSERT INTO decisions (id, lead_name, decision_id, task_id, title, body, body_lines_json, issue_id, issue_url, options_json, evidences_json, raw_markdown, status, version, since_ms, since_source, created_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 1, ?, ?, ?, ?)", (dec_uuid, lead, dec_code, tid, clean_title, body_text, jdumps(lines), iss_id, iss_url, jdumps(opts), jdumps(evs), str(raw_markdown or ""), eff_since, since_source, ts, ts))
            _append_event_raw(conn, home, lead, "decision_created", {"id": dec_uuid, "decisionId": dec_code, "key": f"{lead}::{dec_code}", "taskId": tid, "title": clean_title, "issueId": iss_id, "optionCount": len(opts)}, ts_ms=ts, bump=False)
            append_outbox_event(conn, entity_type="decision", entity_id=dec_uuid, op="created", payload={"leadName": lead, "decisionId": dec_code, "key": f"{lead}::{dec_code}", "taskId": tid, "title": clean_title, "body": body_text, "bodyLines": lines, "issueId": iss_id, "issueUrl": iss_url, "options": opts, "evidences": evs, "status": "pending", "version": 1, "sinceMs": eff_since}, created_at_ms=ts)

        if task_row is not None:
            validate_task_transition(cur_t, "needs_you", allow_system_transition=True, task_id=tid)
            task_after = _set_task_state_in_tx(conn, task_row, "needs_you", ts)
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, lead))
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, lead)
        dec_row = conn.execute("SELECT * FROM decisions WHERE id = ?", (dec_uuid,)).fetchone()

    _trigger_pump(home, conn)
    dec_dict = row_to_decision(dec_row)
    res: dict[str, Any] = {"ok": True, "action": action, "decision_id": dec_dict["decision_id"], "key": dec_dict["key"], "version": dec_dict["version"], "task_id": dec_dict["task_id"], "lintWarnings": warnings, "decision": dec_dict, "task": _ser_task(task_after)}
    if superseded_ver is not None:
        res["supersededVersion"] = superseded_ver
    return res


def submit_and_resolve_decision(
    conn: sqlite3.Connection, home: str | Path, decision_ref: str, *,
    lead_name: str | None = None, option_id: str = "", note: str = "",
    request_id: str | None = None, expected_version: int | None = None,
    undo_window_ms: int = DEFAULT_UNDO_WINDOW_MS, delivery: str = "inbox_queued",
    owner: str = "", harness: str = "", message: str = "",
    enqueue_inbox_compat: bool = True, resolve: bool = True, target_task_state: str = "working",
    now_ms_val: int | None = None, project: bool = True,
) -> dict[str, Any]:
    """Single-tx submit with optimistic lock, atomic resolve, bound-task pushback, and 5s undo window."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    opt, clean_note = str(option_id or "").strip(), str(note or "").strip()
    req_id = str(request_id or "").strip() or f"req-{uuid.uuid4().hex[:14]}"
    del_mode, eff_undo = str(delivery or "inbox_queued").strip() or "inbox_queued", max(0, int(undo_window_ms))

    with tx(conn):
        existing_del = conn.execute("SELECT * FROM decision_deliveries WHERE request_id = ?", (req_id,)).fetchone()
        if existing_del is not None:
            dec_row = conn.execute("SELECT * FROM decisions WHERE id = ?", (existing_del["decision_uuid"],)).fetchone()
            btid = str(dec_row["task_id"] or "") if (dec_row is not None and "task_id" in dec_row.keys()) else ""
            t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (btid,)).fetchone() if btid else None
            return {"ok": True, "idempotent": True, "decision": row_to_decision(dec_row) if dec_row is not None else None, "delivery": row_to_delivery(existing_del), "task": _ser_task(t_row), "inbox_id": None}

        row = find_decision_row(conn, decision_ref, lead_name=lead_name)
        if row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Decision not found: {decision_ref}")
        cur_ver, dec_key = int(row["version"] or 1), f"{row['lead_name']}::{row['decision_id']}"
        if row["status"] != "pending":
            raise KernelError(ERROR_DECISION_CONFLICT, f"决策 {dec_key} 当前状态为 {row['status']}，不可再次提交", details={"decisionKey": dec_key, "status": row["status"], "currentVersion": cur_ver})
        if expected_version is not None and int(expected_version) != cur_ver:
            raise KernelError(ERROR_DECISION_CONFLICT, f"决策 {dec_key} 版本冲突（期望 v{expected_version}，当前 v{cur_ver}）", details={"decisionKey": dec_key, "expectedVersion": int(expected_version), "currentVersion": cur_ver})
        final_msg = str(message or "").strip() or format_decision_message(row["decision_id"], row["title"], opt, clean_note)
        if not final_msg:
            raise KernelError(ERROR_INVALID_ARGS, "Decision option, note, or message must not be empty")

        _invalidate_deliveries(conn, str(row["id"]), str(row["lead_name"]), str(row["decision_id"]), "superseded", ref_ms)
        del_id, next_ver, undo_until = f"del-{uuid.uuid4().hex[:12]}", cur_ver + 1, ref_ms + eff_undo
        init_state = "queued" if (not resolve or eff_undo > 0 or del_mode != "direct") else "applied"
        norm_h = normalize_harness(harness, home=home) if harness else ""
        conn.execute("INSERT INTO decision_deliveries (delivery_id, decision_uuid, decision_key, lead_name, option_id, note, request_id, expected_version, state, undo_until_ms, claimed_by, claim_expires_at_ms, attempt_count, last_error, created_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', NULL, 0, '', ?, ?)", (del_id, row["id"], dec_key, row["lead_name"], opt, clean_note, req_id, cur_ver, init_state, undo_until, ref_ms, ref_ms))

        btid = str(row["task_id"] or "") if "task_id" in row.keys() else ""
        prev_t, task_after, t_moved = "", None, False
        if resolve:
            conn.execute("UPDATE decisions SET status = 'resolved', resolved_option = ?, resolved_note = ?, resolved_at_ms = ?, snoozed_until_ms = NULL, snooze_duration = '', pending_ack_json = NULL, version = ?, delivery_state = ?, updated_at_ms = ? WHERE id = ?", (opt, clean_note, ref_ms, next_ver, init_state, ref_ms, row["id"]))
            prev_t, task_after, t_moved = resume_bound_task_in_tx(conn, btid, ref_ms, target_state=target_task_state, home=home, project=project)
            append_outbox_event(conn, entity_type="decision", entity_id=str(row["id"]), op="resolved", payload={"leadName": row["lead_name"], "decisionId": row["decision_id"], "key": dec_key, "taskId": btid, "status": "resolved", "version": next_ver, "resolvedOption": opt, "resolvedNote": clean_note}, created_at_ms=ref_ms)
        else:
            ack = {"sentAtMs": ref_ms, "expiresAtMs": ref_ms + PENDING_ACK_TTL_MS, "delivery": del_mode, "deliveryId": del_id, "requestId": req_id, "undoUntilMs": undo_until, "selectedOption": opt, "note": clean_note, "owner": str(owner or "").strip(), "harness": norm_h}
            conn.execute("UPDATE decisions SET pending_ack_json = ?, snoozed_until_ms = NULL, snooze_duration = '', version = ?, delivery_state = 'queued', updated_at_ms = ? WHERE id = ?", (jdumps(ack), next_ver, ref_ms, row["id"]))
            if btid:
                task_after = conn.execute("SELECT * FROM tasks WHERE id = ?", (btid,)).fetchone()
                prev_t = normalize_task_state(task_after["state"]) if task_after is not None else ""

        inbox_id = enqueue_inbox(conn, home, row["lead_name"], final_msg, source="panel", title=row["title"], decision_id=row["decision_id"], meta={"selectedOption": opt, "note": clean_note, "delivery": del_mode, "deliveryId": del_id, "requestId": req_id}, created_at_ms=ref_ms, bump=False)["id"] if enqueue_inbox_compat else None
        _append_event_raw(conn, home, row["lead_name"], "decision_sent", {"decisionId": row["decision_id"], "key": dec_key, "taskId": btid, "deliveryId": del_id, "requestId": req_id, "version": next_ver, "title": row["title"], "selectedOption": opt, "note": clean_note, "conversationId": str(owner or "").strip(), "harness": norm_h, "delivery": del_mode, "undoUntilMs": undo_until, "resolved": bool(resolve), "prevTaskState": prev_t}, ts_ms=ref_ms, bump=False)
        append_outbox_event(conn, entity_type="decision_delivery", entity_id=del_id, op=init_state, payload={"decisionUuid": row["id"], "decisionKey": dec_key, "leadName": row["lead_name"], "taskId": btid, "optionId": opt, "requestId": req_id, "version": next_ver, "undoUntilMs": undo_until, "resolved": bool(resolve), "prevTaskState": prev_t, "taskTransitioned": t_moved}, created_at_ms=ref_ms)
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, row["lead_name"])
        dec_after = conn.execute("SELECT * FROM decisions WHERE id = ?", (row["id"],)).fetchone()
        del_after = conn.execute("SELECT * FROM decision_deliveries WHERE delivery_id = ?", (del_id,)).fetchone()

    _trigger_pump(home, conn)
    return {"ok": True, "idempotent": False, "decision": row_to_decision(dec_after), "delivery": row_to_delivery(del_after) | {"prev_task_state": prev_t}, "task": _ser_task(task_after), "prev_task_state": prev_t, "inbox_id": inbox_id, "message": final_msg}


def undo_bound_decision(
    conn: sqlite3.Connection, home: str | Path, *,
    delivery_id: str = "", decision_ref: str = "", lead_name: str | None = None,
    reason: str = "", now_ms_val: int | None = None, project: bool = True,
) -> dict[str, Any]:
    """Single-tx undo within 5s window before `executing`: rollback decision to `pending` and task to `needs_you`."""
    ref_ms, did, clean_reason = (now_ms() if now_ms_val is None else int(now_ms_val)), str(delivery_id or "").strip(), str(reason or "").strip()
    with tx(conn):
        del_row = conn.execute("SELECT * FROM decision_deliveries WHERE delivery_id = ?", (did,)).fetchone() if did else None
        if del_row is None and decision_ref:
            dec_found = find_decision_row(conn, decision_ref, lead_name=lead_name)
            if dec_found is not None:
                del_row = conn.execute("SELECT * FROM decision_deliveries WHERE decision_uuid = ? ORDER BY created_at_ms DESC, delivery_id DESC LIMIT 1", (dec_found["id"],)).fetchone()
        if del_row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Decision delivery not found: {did or decision_ref}")

        dec_row = conn.execute("SELECT * FROM decisions WHERE id = ?", (del_row["decision_uuid"],)).fetchone()
        btid = str(dec_row["task_id"] or "") if (dec_row is not None and "task_id" in dec_row.keys()) else ""
        cur_state = str(del_row["state"])
        if cur_state == "undone":
            t_cur = conn.execute("SELECT * FROM tasks WHERE id = ?", (btid,)).fetchone() if btid else None
            return {"ok": True, "alreadyUndone": True, "delivery": row_to_delivery(del_row), "decision": row_to_decision(dec_row) if dec_row is not None else None, "task": _ser_task(t_cur)}
        if cur_state in ("executing", "applied", "failed"):
            raise KernelError(ERROR_DECISION_CONFLICT, f"决策投递 {del_row['delivery_id']} 已进入 {cur_state} 状态，无法撤回", details={"deliveryId": del_row["delivery_id"], "state": cur_state})
        undo_until = int(del_row["undo_until_ms"] or 0)
        if undo_until > 0 and ref_ms > undo_until:
            raise KernelError(ERROR_DECISION_CONFLICT, f"决策投递 {del_row['delivery_id']} 已超过服务端撤销窗口，无法撤回", details={"deliveryId": del_row["delivery_id"], "undoUntilMs": undo_until, "nowMs": ref_ms})
        if btid and dec_row is not None:
            other = conn.execute("SELECT decision_id FROM decisions WHERE task_id = ? AND status = 'pending' AND id != ?", (btid, dec_row["id"])).fetchone()
            if other is not None:
                raise KernelError(ERROR_DECISION_CONFLICT, f"任务 {btid} 已有新未决拍板 {other['decision_id']}，无法撤回旧拍板", details={"taskId": btid, "blockingDecisionId": other["decision_id"]})

        ob_row = conn.execute("SELECT payload_json FROM outbox_events WHERE entity_type = 'decision_delivery' AND entity_id = ? ORDER BY seq ASC LIMIT 1", (del_row["delivery_id"],)).fetchone()
        ob_p = jloads(ob_row["payload_json"], {}) if ob_row is not None else {}
        task_after = conn.execute("SELECT * FROM tasks WHERE id = ?", (btid,)).fetchone() if btid else None
        if task_after is not None:
            cur_t = normalize_task_state(task_after["state"])
            if (bool(ob_p.get("taskTransitioned")) and str(ob_p.get("prevTaskState") or "") == "needs_you") or (dec_row is not None and dec_row["status"] == "resolved" and cur_t == "working"):
                if cur_t in TERMINAL_TASK_STATES:
                    raise KernelError(ERROR_STATE_CONFLICT, f"关联任务 {btid} 已处于终态（{cur_t}），无法撤回拍板并复活任务", details={"taskId": btid, "taskState": cur_t})
                validate_task_transition(cur_t, "needs_you", allow_system_transition=True, task_id=btid)
                task_after = _set_task_state_in_tx(conn, task_after, "needs_you", ref_ms)

        conn.execute("UPDATE decision_deliveries SET state = 'undone', claim_expires_at_ms = NULL, last_error = ?, updated_at_ms = ? WHERE delivery_id = ?", (clean_reason or "user_undo", ref_ms, del_row["delivery_id"]))
        _consume_compat_inbox_for_delivery(conn, str(del_row["delivery_id"]), ref_ms)
        conn.execute("UPDATE decisions SET status = 'pending', pending_ack_json = NULL, delivery_state = 'undone', resolved_option = '', resolved_note = '', resolved_at_ms = NULL, version = version + 1, updated_at_ms = ? WHERE id = ?", (ref_ms, del_row["decision_uuid"]))
        _append_event_raw(conn, home, del_row["lead_name"], "decision_undone", {"deliveryId": del_row["delivery_id"], "decisionKey": del_row["decision_key"], "taskId": btid, "reason": clean_reason}, ts_ms=ref_ms, bump=False)
        append_outbox_event(conn, entity_type="decision_delivery", entity_id=str(del_row["delivery_id"]), op="undone", payload={"decisionUuid": del_row["decision_uuid"], "decisionKey": del_row["decision_key"], "taskId": btid, "reason": clean_reason}, created_at_ms=ref_ms)
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, str(del_row["lead_name"]))
        dec_after = conn.execute("SELECT * FROM decisions WHERE id = ?", (del_row["decision_uuid"],)).fetchone()
        del_after = conn.execute("SELECT * FROM decision_deliveries WHERE delivery_id = ?", (del_row["delivery_id"],)).fetchone()

    return {"ok": True, "alreadyUndone": False, "delivery": row_to_delivery(del_after), "decision": row_to_decision(dec_after) if dec_after is not None else None, "task": _ser_task(task_after)}


def resolve_bound_decision(
    conn: sqlite3.Connection, home: str | Path, decision_ref: str, *,
    lead_name: str | None = None, selected_option: str = "", note: str = "",
    status: str = "resolved", expected_version: int | None = None,
    target_task_state: str = "working", project: bool = True,
) -> dict[str, Any] | None:
    """Resolve a decision with optional optimistic lock, idempotent alreadyResolved, and bound-task pushback."""
    ts, opt, clean_note = now_ms(), str(selected_option or "").strip(), str(note or "").strip()
    norm_st = "cancelled" if str(status or "resolved").strip().lower() == "canceled" else str(status or "resolved").strip().lower()
    if norm_st not in ("resolved", "cancelled"):
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid decision resolve status: {status!r} (expected resolved or cancelled)")
    with tx(conn):
        row = find_decision_row(conn, decision_ref, lead_name=lead_name)
        if row is None:
            return None
        cur_st, cur_ver = str(row["status"] or ""), int(row["version"] or 1)
        dec_key, btid = f"{row['lead_name']}::{row['decision_id']}", (str(row["task_id"] or "") if "task_id" in row.keys() else "")
        if expected_version is not None and int(expected_version) != cur_ver:
            raise KernelError(ERROR_DECISION_CONFLICT, f"决策 {dec_key} 版本冲突（期望 v{expected_version}，当前 v{cur_ver}，状态 {cur_st}）", details={"decisionKey": dec_key, "expectedVersion": int(expected_version), "currentVersion": cur_ver, "status": cur_st})
        if cur_st == "resolved" and norm_st == "resolved":
            ext_opt, ext_note = str(row["resolved_option"] or "").strip(), str(row["resolved_note"] or "").strip()
            if (opt and opt != ext_opt) or (not opt and clean_note and ext_note and clean_note != ext_note):
                raise KernelError(ERROR_DECISION_CONFLICT, f"决策 {dec_key} 已按选项 {ext_opt!r} 结单，与请求选项 {opt!r} 冲突", details={"decisionKey": dec_key, "resolvedOption": ext_opt, "requestedOption": opt, "currentVersion": cur_ver})
            t_cur = conn.execute("SELECT * FROM tasks WHERE id = ?", (btid,)).fetchone() if btid else None
            return {"ok": True, "alreadyResolved": True, "decision": row_to_decision(row), "task": _ser_task(t_cur)}
        if cur_st != "pending":
            raise KernelError(ERROR_DECISION_CONFLICT, f"决策 {dec_key} 当前状态为 {cur_st}，不可流转到 {norm_st}", details={"decisionKey": dec_key, "status": cur_st, "currentVersion": cur_ver})

        next_del = "applied" if norm_st == "resolved" else "undone"
        conn.execute("UPDATE decisions SET status = ?, resolved_option = ?, resolved_note = ?, resolved_at_ms = ?, snoozed_until_ms = NULL, snooze_duration = '', pending_ack_json = NULL, delivery_state = ?, version = version + 1, updated_at_ms = ? WHERE id = ?", (norm_st, opt, clean_note, ts, next_del, ts, row["id"]))
        conn.execute("UPDATE decision_deliveries SET state = ?, claim_expires_at_ms = NULL, updated_at_ms = ? WHERE decision_uuid = ? AND state IN ('queued', 'claimed', 'executing')", (next_del, ts, row["id"]))
        _consume_compat_inbox_for_decision(conn, row["lead_name"], row["decision_id"], ts)
        task_after = resume_bound_task_in_tx(conn, btid, ts, target_state=target_task_state, home=home, project=project)[1] if btid else None
        upd = conn.execute("SELECT * FROM decisions WHERE id = ?", (row["id"],)).fetchone()
        append_outbox_event(conn, entity_type="decision", entity_id=str(row["id"]), op=norm_st, payload={"leadName": upd["lead_name"], "decisionId": upd["decision_id"], "key": dec_key, "taskId": btid, "title": upd["title"], "status": upd["status"], "version": int(upd["version"] or 1), "deliveryState": upd["delivery_state"], "resolvedOption": upd["resolved_option"], "resolvedNote": upd["resolved_note"]}, created_at_ms=ts)
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, row["lead_name"])
    return {"ok": True, "alreadyResolved": False, "decision": row_to_decision(upd), "task": _ser_task(task_after)}


def assert_no_pending_decisions_for_task(conn: sqlite3.Connection, task_id: str) -> None:
    """Fail-closed gate: block `complete_task(..., state='done')` whenever pending decisions remain."""
    tid = str(task_id or "").strip()
    rows = conn.execute("SELECT id, decision_id, title FROM decisions WHERE task_id = ? AND status = 'pending' ORDER BY since_ms ASC, decision_id ASC", (tid,)).fetchall() if tid else []
    if not rows:
        return
    labels = [f"{r['decision_id']}（{r['title']}）" for r in rows]
    raise KernelError(ERROR_DECISION_REQUIRED, f"任务 {tid} 尚有 {len(rows)} 条未决拍板，禁止关单（done），请先完成拍板：{', '.join(labels)}", details={"taskId": tid, "pendingDecisions": [{"id": str(r["id"]), "decisionId": str(r["decision_id"]), "title": str(r["title"])} for r in rows]})


def cascade_cancel_task_decisions(conn: sqlite3.Connection, task_id: str, now_ms_val: int) -> list[dict[str, Any]]:
    """Cancel all pending decisions bound to `task_id` and invalidate queued deliveries inside caller tx."""
    tid, ts = str(task_id or "").strip(), int(now_ms_val)
    rows = conn.execute("SELECT * FROM decisions WHERE task_id = ? AND status = 'pending' ORDER BY since_ms ASC, id ASC", (tid,)).fetchall() if tid else []
    cancelled: list[dict[str, Any]] = []
    for r in rows:
        conn.execute("UPDATE decisions SET status = 'cancelled', resolved_option = '', resolved_note = '关联任务已取消', resolved_at_ms = ?, snoozed_until_ms = NULL, snooze_duration = '', pending_ack_json = NULL, delivery_state = 'undone', version = version + 1, updated_at_ms = ? WHERE id = ?", (ts, ts, r["id"]))
        conn.execute("UPDATE decision_deliveries SET state = 'undone', claim_expires_at_ms = NULL, last_error = 'task_canceled', updated_at_ms = ? WHERE decision_uuid = ? AND state IN ('queued', 'claimed', 'executing')", (ts, r["id"]))
        _consume_compat_inbox_for_decision(conn, str(r["lead_name"]), str(r["decision_id"]), ts)
        nver = int(r["version"] or 1) + 1
        append_outbox_event(conn, entity_type="decision", entity_id=str(r["id"]), op="cancelled", payload={"leadName": r["lead_name"], "decisionId": r["decision_id"], "taskId": tid, "status": "cancelled", "version": nver, "resolvedNote": "关联任务已取消"}, created_at_ms=ts)
        cancelled.append({"id": str(r["id"]), "decision_id": str(r["decision_id"]), "title": str(r["title"]), "version": nver})
    return cancelled
