"""Unified task dispatch & handoff over Message Center with atomic ledger writes and UDS wake-up.

Eliminates the dual-track gap between `dispatch`/`handoff` (task ledger + `ext_ref` anti-collision)
and Message Center (`comm send` active wake-up + durable `mc_deliveries` queue):
  - Atomic single-transaction write of `tasks` + `events` + `state.md` projection + `mc_messages`/`mc_deliveries`
    without double-writing legacy `inbox`.
  - Prefers UDS `dev-lead.sock` (`comm_task_dispatch` / `comm_task_handoff`) to wake online Antigravity/Claude/Codex
    runtimes immediately; falls back locally ONLY on pre-connect offline errors (never after post-send timeouts).
  - Reuses the resident supervisor's `RuntimeManager`/`policy_override` or a lightweight non-discovering `RuntimeManager`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from core.errors import ERROR_DUPLICATE, ERROR_INVALID_ARGS, KernelError
from core.schema import bump_rev, open_db, schedule_projection, tx
from core.store import append_event, create_task, get_active_task_by_ext_ref, get_instance, get_task
from core.utils import TASK_TYPES, normalize_ext_ref, now_ms, resolve_home
from runtime.drivers.manager import RuntimeManager

from .center import MessageCenter
from .models import DEFAULT_CHAT_TTL_MS, ERR_CYCLE_DETECTED, ActorContext, SendRequest
from .rpc import MessageCenterSupervisor
from .store import find_active_invocation_for_session
from .task_dispatch_rpc import (
    ERR_UDS_RPC_UNCERTAIN,
    TASK_DISPATCH_TOOL_DEF,
    TASK_DISPATCH_TOOL_NAME,
    actor_to_dict,
    handle_task_dispatch_cli,
    handle_task_dispatch_mcp_tool,
    handle_task_dispatch_rpc,
    resolve_task_dispatch_actor,
    resolve_verified_actor,
    try_uds_task_rpc,
)


def _split_depends(items: list[str] | tuple[str, ...] | None) -> list[str]:
    return list(dict.fromkeys(p.strip() for raw in (items or ()) for p in str(raw).replace("，", ",").split(",") if p.strip()))


def _build_dispatch_text(
    title: str, body: str, *, task_id: str, code: str = "", ext_ref: str = "",
    parent_id: str = "", depends_on: list[str] | None = None,
) -> str:
    prefix = f"[总管派单 {ext_ref}]" if ext_ref else "[总管派单]"
    meta = [f"task_id={task_id}"]
    if parent_id:
        meta.append(f"parent_id={parent_id}")
    if code:
        meta.append(f"code={code}")
    if ext_ref:
        meta.append(f"ext_ref={ext_ref}")
    if depends_on:
        meta.append(f"depends_on={','.join(depends_on)}")
    claim_hint = (
        f"已预建 planned 任务 task_id={task_id}：开工请直接 `task update --task-id {task_id} --state working`"
        f"（可补 --code），完成后 `task complete --task-id {task_id}`，勿重复新建。"
    )
    lines = [f"{prefix} {title}", f"({' | '.join(meta)})", claim_hint]
    return "\n".join([*lines, body.strip()] if body.strip() else lines)


def _build_write_center(
    home_path: Path, *, supervisor: MessageCenterSupervisor | None = None, center: MessageCenter | None = None,
) -> MessageCenter:
    """Reuse an existing non-dispatching MessageCenter or build an isolated zero-listener local writer."""
    if center is not None and not center.dispatch_on_write:
        return center
    policy_override = (
        supervisor.center.policy_override
        if supervisor is not None
        else (center.policy_override if center is not None else None)
    )
    return MessageCenter(
        home_path,
        runtime_manager=RuntimeManager(auto_discover=False, drivers={}),
        policy_override=policy_override,
        dispatch_on_write=False,
    )


def _finalize_wake(
    conn: sqlite3.Connection, *, delivery_id: str, initial_state: str, initial_reason: str,
    wake: bool, supervisor: MessageCenterSupervisor | None,
) -> tuple[str, bool, str, str]:
    """Trigger immediate active wake or async service pump AFTER the DB transaction commits."""
    if not wake:
        return initial_state, False, "no_wake", initial_reason
    if supervisor is None:
        return initial_state, False, "offline_queued", initial_reason or "SERVICE_OFFLINE"
    if supervisor.center.dispatch_on_write:
        res = supervisor.center.dispatcher.dispatch_delivery(conn, delivery_id, worker_id="task-dispatch")
        st, reason = str(res.get("state") or initial_state), str(res.get("reason") or initial_reason)
        woke = st in ("accepted", "completed", "submitted")
        return st, woke, ("active_wake" if woke else "queued"), reason
    supervisor.trigger_dispatch()
    return initial_state, False, "service_async", initial_reason


def _mc_result_fields(receipt: Any, final_state: str, woke: bool, wake_mode: str, wake_reason: str) -> dict[str, Any]:
    return {
        "messageId": receipt.message_id, "deliveryId": receipt.delivery_id,
        "requestId": receipt.correlation_id, "correlationId": receipt.correlation_id,
        "threadId": receipt.thread_id, "rootId": receipt.root_id,
        "deliveryState": final_state, "wokeTarget": woke, "wakeMode": wake_mode, "wakeReason": wake_reason,
    }


def _ensure_dispatch_task(
    conn: sqlite3.Connection, home_path: Path, *, dst: str, title: str, body: str,
    code: str, task_type: str, norm_ref: str, raw_task_id: str, deps: list[str],
    parent_id: str = "", sort_order: int | None = None,
) -> tuple[str, str, dict[str, Any] | None]:
    if norm_ref:
        existing = get_active_task_by_ext_ref(conn, norm_ref)
        if existing is not None:
            if existing["lead_name"] != dst:
                return "", "", {
                    "ok": False, "collision": True, "deduped": False, "errorCode": ERROR_DUPLICATE,
                    "ext_ref": existing["ext_ref"] or norm_ref, "owner_lead": existing["lead_name"],
                    "task_id": existing["id"], "wokeTarget": False, "wakeMode": "skipped_collision",
                    "error": (
                        f"外部单号 {norm_ref} 当前正由 `{existing['lead_name']}` 活跃主责，"
                        f"禁止重复派给 `{dst}`；如需转移请使用 handoff"
                    ),
                }
            return "", "", {
                "ok": True, "deduped": True, "collision": False, "ext_ref": existing["ext_ref"] or norm_ref,
                "owner_lead": dst, "task_id": existing["id"], "wokeTarget": False, "wakeMode": "skipped_deduped",
            }
    elif raw_task_id:
        existing_task = get_task(conn, raw_task_id)
        if existing_task is not None and existing_task["lead_name"] == dst:
            return existing_task["id"], str(existing_task.get("code") or code), None

    created = create_task(
        conn, home_path, dst, title, parent_id=parent_id or None, sort_order=sort_order,
        code=code or raw_task_id, state="planned", task_type=task_type,
        ext_ref=norm_ref or None, depends_on=deps,
        raw_text=f"{title}\n{body}".strip(), bump=False, project=False,
    )
    return created["id"], str(created.get("code") or ""), None


def dispatch_task_with_wakeup(
    home: str | Path, *, to_lead: str, title: str, from_lead: str | None = None, body: str = "",
    ext_ref: str | None = None, task_id: str = "", parent_id: str = "", sort_order: int | None = None,
    code: str = "", task_type: str = "general",
    depends_on: list[str] | tuple[str, ...] | None = None, reply_expected: bool | None = None,
    wake: bool = True, session_id: str = "", harness: str = "", socket_path: str | Path | None = None,
    supervisor: MessageCenterSupervisor | None = None, center: MessageCenter | None = None,
    env: Mapping[str, str] | None = None, actor_override: dict[str, Any] | None = None,
    allow_anonymous_admin: bool = True,
) -> dict[str, Any]:
    """Create/reuse task with `ext_ref` anti-collision and wake target via Message Center (zero inbox double-write)."""
    home_path = resolve_home(home)
    dst, clean_title = str(to_lead or "").strip(), str(title or "").strip()
    clean_body, clean_code, raw_task_id = str(body or "").strip(), str(code or "").strip(), str(task_id or "").strip()
    clean_parent = str(parent_id or "").strip()
    clean_type, deps = str(task_type or "general").strip().lower(), _split_depends(depends_on)
    if not dst or not clean_title:
        raise KernelError(ERROR_INVALID_ARGS, "to_lead and title must not be empty.")
    if clean_type not in TASK_TYPES:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid task_type: {task_type!r}")
    norm_ref = normalize_ext_ref(ext_ref) if ext_ref else ""

    actor, src = resolve_verified_actor(
        home_path, requested_from=from_lead, session_id=session_id, harness=harness,
        env=env, actor_override=actor_override, operation="dispatch", allow_anonymous_admin=allow_anonymous_admin,
    )
    if src == dst:
        raise KernelError(ERR_CYCLE_DETECTED, f"Lead {src!r} cannot dispatch tasks to itself.")

    if wake and supervisor is None:
        uds_res = try_uds_task_rpc(
            home_path,
            {
                "op": "comm_task_dispatch", "actor": actor_to_dict(actor), "from_lead": src, "to_lead": dst,
                "title": clean_title, "body": clean_body, "ext_ref": norm_ref or None, "task_id": raw_task_id,
                "parent_id": clean_parent, "sort_order": sort_order,
                "code": clean_code, "task_type": clean_type, "depends_on": deps,
                "reply_expected": reply_expected, "wake": True,
            },
            socket_path=socket_path,
        )
        if uds_res is not None:
            return uds_res

    reply_policy = None if reply_expected is None else ("reply_expected" if bool(reply_expected) else "no_reply")
    write_center = _build_write_center(home_path, supervisor=supervisor, center=center)

    conn = open_db(home_path)
    try:
        with tx(conn):
            if get_instance(conn, dst) is None:
                raise FileNotFoundError(f"Target dev-lead instance not found: {dst}")
            created_task_id, created_task_code, early = _ensure_dispatch_task(
                conn, home_path, dst=dst, title=clean_title, body=clean_body, code=clean_code,
                task_type=clean_type, norm_ref=norm_ref, raw_task_id=raw_task_id, deps=deps,
                parent_id=clean_parent, sort_order=sort_order,
            )
            if early is not None:
                return early

            msg_text = _build_dispatch_text(
                clean_title, clean_body, task_id=created_task_id, code=created_task_code,
                ext_ref=norm_ref, parent_id=clean_parent, depends_on=deps,
            )
            receipt = write_center.send(
                actor,
                SendRequest(
                    to_lead=dst, kind="task.dispatch", text=msg_text, reply_policy=reply_policy,
                    task_id=created_task_id, expires_in_ms=DEFAULT_CHAT_TTL_MS,
                    metadata={
                        "source": "task_dispatch", "taskId": created_task_id, "parentId": clean_parent,
                        "taskCode": created_task_code, "taskType": clean_type, "extRef": norm_ref,
                        "title": clean_title, "body": clean_body, "dependsOn": deps, "fromLead": src,
                    },
                ),
                conn=conn,
            )
            append_event(
                conn, home_path, dst, "meta_dispatched",
                {
                    "id": receipt.message_id, "messageId": receipt.message_id, "deliveryId": receipt.delivery_id,
                    "requestId": receipt.correlation_id, "sender": src, "title": clean_title,
                    "taskId": created_task_id, "parentId": clean_parent, "extRef": norm_ref, "dependsOn": deps,
                },
                bump=False,
            )
            bump_rev(conn, home_path)
            schedule_projection(conn, home_path, dst)

        final_state, woke, wake_mode, wake_reason = _finalize_wake(
            conn, delivery_id=receipt.delivery_id, initial_state=receipt.state,
            initial_reason=receipt.reason, wake=wake, supervisor=supervisor,
        )
        return {
            "ok": True, "deduped": False, "collision": False, "id": receipt.message_id,
            "from_lead": src, "to_lead": dst, "title": clean_title, "task_id": created_task_id,
            "parent_id": clean_parent or None,
            "task_code": created_task_code, "task_type": clean_type, "ext_ref": norm_ref,
            **_mc_result_fields(receipt, final_state, woke, wake_mode, wake_reason),
        }
    finally:
        conn.close()


def handoff_task_with_wakeup(
    home: str | Path, *, ext_ref: str, from_lead: str, to_lead: str, note: str = "",
    wake: bool = True, session_id: str = "", harness: str = "", socket_path: str | Path | None = None,
    supervisor: MessageCenterSupervisor | None = None, center: MessageCenter | None = None,
    env: Mapping[str, str] | None = None, actor_override: dict[str, Any] | None = None,
    allow_anonymous_admin: bool = True,
) -> dict[str, Any]:
    """Transactionally transfer active task ownership and wake target via Message Center (zero inbox double-write)."""
    home_path = resolve_home(home)
    norm_ref = normalize_ext_ref(ext_ref)
    src, dst, clean_note = str(from_lead or "").strip(), str(to_lead or "").strip(), str(note or "").strip()
    if not norm_ref:
        raise ValueError("ext_ref must not be empty for handoff")
    if not src or not dst or src == dst:
        raise ValueError("handoff requires distinct non-empty from_lead and to_lead")

    actor, _ = resolve_verified_actor(
        home_path, requested_from=src, session_id=session_id, harness=harness,
        env=env, actor_override=actor_override, operation="handoff", allow_anonymous_admin=allow_anonymous_admin,
    )

    if wake and supervisor is None:
        uds_res = try_uds_task_rpc(
            home_path,
            {
                "op": "comm_task_handoff", "actor": actor_to_dict(actor), "ext_ref": norm_ref,
                "from_lead": src, "to_lead": dst, "note": clean_note, "wake": True,
            },
            socket_path=socket_path,
        )
        if uds_res is not None:
            return uds_res

    write_center = _build_write_center(home_path, supervisor=supervisor, center=center)
    conn = open_db(home_path)
    try:
        with tx(conn):
            if get_instance(conn, src) is None:
                raise FileNotFoundError(f"Source instance not found: {src}")
            if get_instance(conn, dst) is None:
                raise FileNotFoundError(f"Target instance not found: {dst}")
            active = get_active_task_by_ext_ref(conn, norm_ref)
            if active is None:
                raise FileNotFoundError(f"No active task found for ext_ref: {norm_ref}")
            if active["lead_name"] != src:
                raise ValueError(f"Active task {norm_ref} is owned by {active['lead_name']!r}, not {src!r}")

            ts = now_ms()
            conn.execute("UPDATE tasks SET lead_name = ?, updated_at_ms = ? WHERE id = ?", (dst, ts, active["id"]))
            conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name IN (?, ?)", (ts, src, dst))

            causation_id: str | None = None
            if actor.actor_type == "lead_session" and actor.session_id:
                sess_inv = find_active_invocation_for_session(
                    conn, session_id=actor.session_id, harness=actor.harness or None, lead_name=actor.lead_name or None,
                )
                row_msg = (
                    conn.execute(
                        "SELECT m.correlation_id FROM mc_deliveries d JOIN mc_messages m ON m.message_id = d.message_id "
                        "WHERE d.delivery_id = ? LIMIT 1",
                        (sess_inv.delivery_id,),
                    ).fetchone()
                    if sess_inv is not None
                    else None
                )
                causation_id = str(row_msg["correlation_id"]) if row_msg is not None else None

            # Verified ownership of `from_lead` + active task allows legitimate domain-to-domain handoff wake.
            send_actor = ActorContext(
                actor_type="system", authenticated=True, lead_name=src,
                harness=actor.harness, session_id=actor.session_id, invocation_id=actor.invocation_id,
            )
            msg_lines = [f"[任务交接 {norm_ref}] 来自 `{src}`：{active['title']}", f"(task_id={active['id']} | ext_ref={norm_ref})"]
            if clean_note:
                msg_lines.append(f"交接说明：{clean_note}")
            receipt = write_center.send(
                send_actor,
                SendRequest(
                    to_lead=dst, kind="task.handoff", text="\n".join(msg_lines), causation_id=causation_id,
                    task_id=active["id"], expires_in_ms=DEFAULT_CHAT_TTL_MS,
                    metadata={
                        "source": "task_handoff", "taskId": active["id"], "extRef": norm_ref,
                        "title": active["title"], "body": clean_note, "fromLead": src, "toLead": dst,
                    },
                ),
                conn=conn,
            )
            ev_payload = {
                "taskId": active["id"], "extRef": norm_ref, "fromLead": src, "toLead": dst, "note": clean_note,
                "messageId": receipt.message_id, "deliveryId": receipt.delivery_id, "requestId": receipt.correlation_id,
            }
            append_event(conn, home_path, src, "task_handed_off_out", ev_payload, ts_ms=ts, bump=False)
            append_event(conn, home_path, dst, "task_handed_off_in", ev_payload, ts_ms=ts, bump=False)
            bump_rev(conn, home_path)
            schedule_projection(conn, home_path, src)
            schedule_projection(conn, home_path, dst)

        final_state, woke, wake_mode, wake_reason = _finalize_wake(
            conn, delivery_id=receipt.delivery_id, initial_state=receipt.state,
            initial_reason=receipt.reason, wake=wake, supervisor=supervisor,
        )
        return {
            "ok": True, "ext_ref": norm_ref, "task_id": active["id"], "from_lead": src, "to_lead": dst,
            "title": active["title"], **_mc_result_fields(receipt, final_state, woke, wake_mode, wake_reason),
        }
    finally:
        conn.close()


__all__ = [
    "ERR_UDS_RPC_UNCERTAIN", "TASK_DISPATCH_TOOL_DEF", "TASK_DISPATCH_TOOL_NAME",
    "dispatch_task_with_wakeup", "handle_task_dispatch_cli", "handle_task_dispatch_mcp_tool",
    "handle_task_dispatch_rpc", "handoff_task_with_wakeup", "resolve_task_dispatch_actor",
]
