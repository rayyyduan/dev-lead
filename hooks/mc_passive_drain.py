"""Atomic passive Hook drain for pending Message Center `mc_deliveries`.

Closes the passive delivery loop for:
  - `PASSIVE_RECEIVE_ONLY` harnesses (e.g. Cursor) where active wake is unavailable
  - Offline / restarted Antigravity / Claude / Codex sessions whose deliveries remained queued
  - Tasks dispatched or handed off while `dev-lead-service` was offline

Concurrency, Causal Chain & Reconcile Safety:
  - Read-only fast-path mirrors eligibility predicates (`NON_WAKE_KINDS`, expiry, due time, passive reasons)
    so empty/non-due turns acquire zero SQLite write locks.
  - Inside `BEGIN IMMEDIATE`, each candidate delivery is claimed via conditional CAS
    (`WHERE delivery_id = ? AND claim_epoch = ? AND state IN ('queued', 'retry_wait')`).
  - Records `harness = f"{norm_h}#passive:{delivery_id}"` + real `session_id` + `runtime_id = "hook.passive:<harness>"`
    on `mc_invocations` so passive Hook deliveries NEVER occupy the active-runtime `(norm_h, session_id)` unique
    slot in `idx_mc_active_session` (preventing `SESSION_BUSY` deadlocks on subsequent active wake-ups), while
    `store.find_active_invocation_for_session` preserves `rootId`/`hop`/cycle detection and
    `dispatcher.reconcile_stale()` protects passive invocations until `envelope.expires_at_ms`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

from core.schema import tx
from core.store import append_event
from core.utils import DEFAULT_HARNESS, normalize_harness, now_ms

PASSIVE_HOOK_RUNTIME_PREFIX = "hook.passive"

_PASSIVE_IMMEDIATE_REASONS: tuple[str, ...] = (
    "PASSIVE_RECEIVE_ONLY",
    "RUNTIME_OFFLINE",
    "RUNTIME_DISABLED",
)


def _fallback_format_prompt(envelope: Any, *, reply_token: str = "") -> str:
    import json
    content = envelope.content if isinstance(envelope.content, dict) else {}
    text = str(content.get("text") or "").strip()
    sender = str(getattr(envelope, "sender_endpoint", "") or "unknown").strip()
    corr_id = str(getattr(envelope, "correlation_id", "") or getattr(envelope, "message_id", ""))
    chat_val = f"lead_{sender[5:].strip()}" if sender.startswith("lead:") else (sender if ":" in sender else f"lead_{sender}")
    footer: dict[str, Any] = {"chat_id": chat_val, "message_id": corr_id}
    if getattr(envelope, "reply_policy", "") == "reply_expected" and reply_token:
        footer["reply_token"] = reply_token
    footer_line = json.dumps(footer, ensure_ascii=False, separators=(",", ":"))
    return f"{text}\n\n{footer_line}" if text else footer_line


def _render_envelope_prompt(
    conn: sqlite3.Connection,
    home: Path,
    envelope: Any,
    *,
    reply_token: str = "",
    now_ms_val: int | None = None,
) -> str:
    try:
        from runtime.message_center.directory_store import resolve_prompt_directory_context
        from runtime.message_center.prompt_format import format_agent_prompt
        from runtime.message_center.store import get_channel

        origin = envelope.origin if isinstance(envelope.origin, dict) else {}
        ch_id = str(origin.get("channelId") or "").strip()
        ch = get_channel(conn, ch_id) if ch_id else None
        dir_ctx = resolve_prompt_directory_context(conn, home, ch, envelope, now_ms_val=now_ms_val)
        return format_agent_prompt(
            envelope,
            reply_token=reply_token,
            channel=ch,
            channel_config=ch.config if ch is not None else None,
            **dir_ctx,
        )
    except Exception:
        return _fallback_format_prompt(envelope, reply_token=reply_token)


def _insert_passive_invocation(
    conn: sqlite3.Connection,
    *,
    inv_id: str,
    delivery_id: str,
    next_att: int,
    norm_h: str,
    clean_lead: str,
    eff_sid: str,
    final_inv_state: str,
    expects_reply: bool,
    ts: int,
    reply_token_hash: str,
) -> None:
    """Insert passive Hook invocation using isolated `f"{norm_h}#passive:{delivery_id}"` slot (never blocks active wake)."""
    runtime_id = f"{PASSIVE_HOOK_RUNTIME_PREFIX}:{norm_h}"
    finished_at = None if expects_reply else ts
    conn.execute(
        "INSERT INTO mc_invocations("
        "  invocation_id, delivery_id, attempt, runtime_id, runtime_epoch, "
        "  lead_name, harness, session_id, host_turn_id, state, result_message_id, "
        "  started_at_ms, heartbeat_at_ms, finished_at_ms, reply_token_hash"
        ") VALUES (?, ?, ?, ?, 1, ?, ?, ?, NULL, ?, NULL, ?, ?, ?, ?)",
        (
            inv_id, delivery_id, next_att, runtime_id, clean_lead,
            f"{norm_h}#passive:{delivery_id}", eff_sid, final_inv_state, ts, ts, finished_at, reply_token_hash,
        ),
    )


def drain_pending_mc_deliveries(
    conn: sqlite3.Connection,
    home: Path,
    lead_name: str,
    *,
    session_id: str = "",
    harness: str = "",
    limit: int = 8,
    now_ms_val: int | None = None,
) -> list[dict[str, Any]]:
    """Atomically claim and transition pending `mc_deliveries` for `lead_name` via conditional CAS."""
    clean_lead = str(lead_name or "").strip()
    if not clean_lead:
        return []
    target_ep = f"lead:{clean_lead}"

    from runtime.message_center.inbound_context import is_passive_inbound
    from runtime.message_center.models import NON_WAKE_KINDS, generate_reply_token
    from runtime.message_center.store import expire_overdue_deliveries, get_message

    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    non_wake_sorted = sorted(NON_WAKE_KINDS)
    non_wake_placeholders = ",".join("?" for _ in non_wake_sorted)
    reason_placeholders = ",".join("?" for _ in _PASSIVE_IMMEDIATE_REASONS)
    eligible_where = (
        f"FROM mc_deliveries d "
        f"JOIN mc_messages m ON m.message_id = d.message_id "
        f"WHERE d.target_endpoint = ? "
        f"  AND m.kind NOT IN ({non_wake_placeholders}) "
        f"  AND (m.expires_at_ms IS NULL OR m.expires_at_ms > ?) "
        f"  AND ("
        f"    (d.state = 'queued' AND (d.next_attempt_at_ms <= ? OR COALESCE(d.last_error_code, '') IN ({reason_placeholders}))) "
        f"    OR (d.state = 'retry_wait' AND d.next_attempt_at_ms <= ?)"
        f"  ) "
    )
    eligible_params = (target_ep, *non_wake_sorted, ts, ts, *_PASSIVE_IMMEDIATE_REASONS, ts)

    # Read-only fast path mirroring exact eligibility predicates (zero write lock on non-due/NON_WAKE turns).
    try:
        has_pending = conn.execute(f"SELECT 1 {eligible_where} LIMIT 1", eligible_params).fetchone()
    except sqlite3.OperationalError:
        return []
    if has_pending is None:
        return []

    eff_limit = max(1, min(int(limit), 32))
    norm_h = normalize_harness(harness or DEFAULT_HARNESS, home=home) if harness else DEFAULT_HARNESS
    eff_sid = str(session_id or "").strip() or f"lead:{clean_lead}"
    worker_id = f"hook:{norm_h}:{eff_sid[:24]}"

    claimed_pairs: list[tuple[dict[str, Any], Any]] = []
    with tx(conn):
        expire_overdue_deliveries(conn, now_ms_val=ts)
        rows = conn.execute(
            f"SELECT d.delivery_id, d.message_id, d.claim_epoch {eligible_where}"
            f"ORDER BY d.created_at_ms ASC, d.delivery_id ASC LIMIT ?",
            (*eligible_params, eff_limit),
        ).fetchall()

        for row in rows:
            did = str(row["delivery_id"])
            mid = str(row["message_id"])
            old_epoch = int(row["claim_epoch"])
            env = get_message(conn, mid)
            if env is None:
                continue

            expects_reply = env.reply_policy == "reply_expected"
            needs_reply_token = expects_reply and (not is_passive_inbound(env))
            final_del_state = "accepted" if expects_reply else "completed"
            final_inv_state = "running" if expects_reply else "completed"
            reply_token_plain, reply_token_hash = generate_reply_token() if needs_reply_token else ("", "")

            cur = conn.execute(
                "UPDATE mc_deliveries "
                "SET state = ?, claimed_by = ?, claim_epoch = claim_epoch + 1, "
                "    claim_expires_at_ms = NULL, attempt_count = attempt_count + 1, "
                "    last_error_code = NULL, updated_at_ms = ? "
                "WHERE delivery_id = ? AND claim_epoch = ? AND state IN ('queued', 'retry_wait')",
                (final_del_state, worker_id, ts, did, old_epoch),
            )
            if cur.rowcount != 1:
                continue

            inv_id = f"inv-{uuid.uuid4().hex[:12]}"
            att_row = conn.execute(
                "SELECT COALESCE(MAX(attempt), 0) AS max_att FROM mc_invocations WHERE delivery_id = ?",
                (did,),
            ).fetchone()
            next_att = int(att_row["max_att"] or 0) + 1
            _insert_passive_invocation(
                conn,
                inv_id=inv_id,
                delivery_id=did,
                next_att=next_att,
                norm_h=norm_h,
                clean_lead=clean_lead,
                eff_sid=eff_sid,
                final_inv_state=final_inv_state,
                expects_reply=expects_reply,
                ts=ts,
                reply_token_hash=reply_token_hash,
            )
            claimed_pairs.append(
                (
                    {
                        "deliveryId": did,
                        "messageId": env.message_id,
                        "requestId": env.correlation_id,
                        "threadId": env.thread_id,
                        "kind": env.kind,
                        "senderEndpoint": env.sender_endpoint,
                        "replyPolicy": env.reply_policy,
                        "replyToken": reply_token_plain,
                        "invocationId": inv_id,
                        "deliveryState": final_del_state,
                        "taskId": env.task_id or "",
                    },
                    env,
                )
            )

        if claimed_pairs:
            append_event(
                conn,
                home,
                clean_lead,
                "mc_passive_delivered",
                {
                    "count": len(claimed_pairs),
                    "deliveryIds": [item["deliveryId"] for item, _ in claimed_pairs],
                    "messageIds": [item["messageId"] for item, _ in claimed_pairs],
                    "requestIds": [item["requestId"] for item, _ in claimed_pairs],
                    "sessionId": eff_sid,
                    "harness": norm_h,
                },
                ts_ms=ts,
                bump=False,
            )

    results: list[dict[str, Any]] = []
    for item, env in claimed_pairs:
        item["prompt"] = _render_envelope_prompt(conn, home, env, reply_token=item["replyToken"], now_ms_val=ts)
        results.append(item)
    return results


def format_passive_mc_deliveries(lead_name: str, items: list[dict[str, Any]]) -> str:
    """Format drained Message Center deliveries as a concise Hook injection block."""
    if not items:
        return ""
    header = f"[dev-lead 通信中心消息 | 实例={lead_name} | 共 {len(items)} 条]"
    blocks = [str(item.get("prompt") or "").strip() for item in items if str(item.get("prompt") or "").strip()]
    if not blocks:
        return ""
    return f"{header}\n\n" + "\n\n---\n\n".join(blocks)


def drain_pending_mc_deliveries_text(
    conn: sqlite3.Connection,
    home: Path,
    lead_name: str,
    *,
    session_id: str = "",
    harness: str = "",
    limit: int = 8,
    now_ms_val: int | None = None,
) -> str | None:
    """Fail-Open helper for Hook `_drain_inbox_msg` returning formatted text or `None`."""
    try:
        items = drain_pending_mc_deliveries(
            conn,
            home,
            lead_name,
            session_id=session_id,
            harness=harness,
            limit=limit,
            now_ms_val=now_ms_val,
        )
        rendered = format_passive_mc_deliveries(lead_name, items)
        return rendered or None
    except Exception:
        return None


__all__ = [
    "PASSIVE_HOOK_RUNTIME_PREFIX",
    "drain_pending_mc_deliveries",
    "drain_pending_mc_deliveries_text",
    "format_passive_mc_deliveries",
]
