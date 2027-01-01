"""SQLite v6 transactional storage for Message Center entities, claim_epoch CAS, and budgets.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
import uuid
from typing import Any

from core.errors import ERROR_INVALID_ARGS, KernelError
from core.schema import tx
from core.utils import DEFAULT_HARNESS, jdumps, jloads, normalize_harness, now_ms

from .models import (
    BINDING_DIRECTIONS, DELIVERY_STATES, ERR_BUDGET_EXCEEDED, ERR_EPOCH_MISMATCH,
    INVOCATION_STATES, Binding, Channel, Delivery, Envelope, Invocation, Thread,
    compute_payload_hash,
)


def _row_to_channel(r: sqlite3.Row) -> Channel:
    return Channel(
        channel_id=str(r["channel_id"]), plugin_id=str(r["plugin_id"]), account_ref=str(r["account_ref"]),
        enabled=bool(r["enabled"]), config=jloads(r["config_json"], {}), revision=int(r["revision"]),
        created_at_ms=int(r["created_at_ms"]), updated_at_ms=int(r["updated_at_ms"]),
    )


def _row_to_binding(r: sqlite3.Row) -> Binding:
    return Binding(
        binding_id=str(r["binding_id"]), channel_id=str(r["channel_id"]), lead_name=str(r["lead_name"]),
        direction=str(r["direction"]), priority=int(r["priority"]), match=jloads(r["match_json"], {}),
        policy=jloads(r["policy_json"], {}), enabled=bool(r["enabled"]), revision=int(r["revision"]),
        created_at_ms=int(r["created_at_ms"]), updated_at_ms=int(r["updated_at_ms"]),
    )


def _row_to_thread(r: sqlite3.Row) -> Thread:
    return Thread(
        thread_id=str(r["thread_id"]), lead_name=str(r["lead_name"]), origin_endpoint=str(r["origin_endpoint"]),
        channel_id=str(r["channel_id"]) if r["channel_id"] is not None else None,
        conversation_key=str(r["conversation_key"]), participant_key=str(r["participant_key"]),
        harness=str(r["harness"]) if r["harness"] is not None else None,
        session_id=str(r["session_id"]) if r["session_id"] is not None else None,
        state=str(r["state"]), created_at_ms=int(r["created_at_ms"]), updated_at_ms=int(r["updated_at_ms"]),
    )


def _row_to_envelope(r: sqlite3.Row) -> Envelope:
    return Envelope(
        message_id=str(r["message_id"]), thread_id=str(r["thread_id"]), root_id=str(r["root_id"]),
        correlation_id=str(r["correlation_id"]),
        causation_id=str(r["causation_id"]) if r["causation_id"] is not None else None,
        in_reply_to=str(r["in_reply_to"]) if r["in_reply_to"] is not None else None,
        kind=str(r["kind"]), sender_endpoint=str(r["sender_endpoint"]), target_endpoint=str(r["target_endpoint"]),
        content=jloads(r["content_json"], {}), origin=jloads(r["origin_json"], {}),
        reply_route=jloads(r["reply_route_json"], {}), source_namespace=str(r["source_namespace"]),
        idempotency_key=str(r["idempotency_key"]), payload_hash=str(r["payload_hash"]),
        reply_policy=str(r["reply_policy"]), hop=int(r["hop"]),
        task_id=str(r["task_id"]) if r["task_id"] is not None else None,
        decision_id=str(r["decision_id"]) if r["decision_id"] is not None else None,
        created_at_ms=int(r["created_at_ms"]),
        expires_at_ms=int(r["expires_at_ms"]) if r["expires_at_ms"] is not None else None,
    )


def _row_to_delivery(r: sqlite3.Row) -> Delivery:
    return Delivery(
        delivery_id=str(r["delivery_id"]), message_id=str(r["message_id"]),
        target_endpoint=str(r["target_endpoint"]), destination_key=str(r["destination_key"]),
        binding_id=str(r["binding_id"]) if r["binding_id"] is not None else None,
        binding_revision=int(r["binding_revision"]) if r["binding_revision"] is not None else None,
        route=jloads(r["route_json"], {}), state=str(r["state"]), attempt_count=int(r["attempt_count"]),
        next_attempt_at_ms=int(r["next_attempt_at_ms"]),
        claimed_by=str(r["claimed_by"]) if r["claimed_by"] is not None else None,
        claim_epoch=int(r["claim_epoch"]),
        claim_expires_at_ms=int(r["claim_expires_at_ms"]) if r["claim_expires_at_ms"] is not None else None,
        provider_message_id=str(r["provider_message_id"]) if r["provider_message_id"] is not None else None,
        last_error_code=str(r["last_error_code"]) if r["last_error_code"] is not None else None,
        created_at_ms=int(r["created_at_ms"]), updated_at_ms=int(r["updated_at_ms"]),
    )


def _row_to_invocation(r: sqlite3.Row) -> Invocation:
    return Invocation(
        invocation_id=str(r["invocation_id"]), delivery_id=str(r["delivery_id"]), attempt=int(r["attempt"]),
        runtime_id=str(r["runtime_id"]), runtime_epoch=int(r["runtime_epoch"]), lead_name=str(r["lead_name"]),
        harness=str(r["harness"]), session_id=str(r["session_id"]),
        host_turn_id=str(r["host_turn_id"]) if r["host_turn_id"] is not None else None,
        state=str(r["state"]),
        result_message_id=str(r["result_message_id"]) if r["result_message_id"] is not None else None,
        started_at_ms=int(r["started_at_ms"]),
        heartbeat_at_ms=int(r["heartbeat_at_ms"]) if r["heartbeat_at_ms"] is not None else None,
        finished_at_ms=int(r["finished_at_ms"]) if r["finished_at_ms"] is not None else None,
        reply_token_hash=str(r["reply_token_hash"] or "") if "reply_token_hash" in r.keys() else "",
        token_fail_count=int(r["token_fail_count"] or 0) if "token_fail_count" in r.keys() else 0,
    )


# --- Channels & Bindings ---

def upsert_channel(
    conn: sqlite3.Connection, *, channel_id: str, plugin_id: str, account_ref: str,
    enabled: bool = True, config: dict[str, Any] | None = None, now_ms_val: int | None = None,
) -> Channel:
    cid, pid, acc = str(channel_id or "").strip(), str(plugin_id or "").strip(), str(account_ref or "").strip()
    if not cid or not pid or not acc:
        raise KernelError(ERROR_INVALID_ARGS, "channel_id, plugin_id, and account_ref are required")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        existing = conn.execute("SELECT * FROM mc_channels WHERE channel_id = ?", (cid,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO mc_channels(channel_id, plugin_id, account_ref, enabled, config_json, revision, created_at_ms, updated_at_ms) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                (cid, pid, acc, 1 if enabled else 0, jdumps(config or {}), ts, ts),
            )
        else:
            cfg_json = jdumps(config if config is not None else jloads(existing["config_json"], {}))
            conn.execute(
                "UPDATE mc_channels SET plugin_id = ?, account_ref = ?, enabled = ?, config_json = ?, "
                "revision = revision + 1, updated_at_ms = ? WHERE channel_id = ?",
                (pid, acc, 1 if enabled else 0, cfg_json, ts, cid),
            )
        row = conn.execute("SELECT * FROM mc_channels WHERE channel_id = ?", (cid,)).fetchone()
    return _row_to_channel(row)


def get_channel(conn: sqlite3.Connection, channel_id: str) -> Channel | None:
    row = conn.execute("SELECT * FROM mc_channels WHERE channel_id = ?", (str(channel_id or "").strip(),)).fetchone()
    return _row_to_channel(row) if row is not None else None


def list_channels(conn: sqlite3.Connection, *, enabled_only: bool = False) -> list[Channel]:
    sql = "SELECT * FROM mc_channels" + (" WHERE enabled = 1" if enabled_only else "") + " ORDER BY channel_id ASC"
    return [_row_to_channel(r) for r in conn.execute(sql).fetchall()]


def upsert_binding(
    conn: sqlite3.Connection, *, channel_id: str, lead_name: str, binding_id: str | None = None,
    direction: str = "both", priority: int = 100, match: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None, enabled: bool = True, now_ms_val: int | None = None,
) -> Binding:
    cid, lead = str(channel_id or "").strip(), str(lead_name or "").strip()
    clean_dir = str(direction or "both").strip().lower()
    if not cid or not lead:
        raise KernelError(ERROR_INVALID_ARGS, "channel_id and lead_name are required")
    if clean_dir not in BINDING_DIRECTIONS:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid binding direction: {direction!r}")
    bid = str(binding_id or "").strip() or f"bind-{uuid.uuid4().hex[:10]}"
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        existing = conn.execute("SELECT * FROM mc_bindings WHERE binding_id = ?", (bid,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO mc_bindings(binding_id, channel_id, lead_name, direction, priority, match_json, "
                "policy_json, enabled, revision, created_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (bid, cid, lead, clean_dir, int(priority), jdumps(match or {}), jdumps(policy or {}), 1 if enabled else 0, ts, ts),
            )
        else:
            m_json = jdumps(match if match is not None else jloads(existing["match_json"], {}))
            p_json = jdumps(policy if policy is not None else jloads(existing["policy_json"], {}))
            conn.execute(
                "UPDATE mc_bindings SET channel_id = ?, lead_name = ?, direction = ?, priority = ?, match_json = ?, "
                "policy_json = ?, enabled = ?, revision = revision + 1, updated_at_ms = ? WHERE binding_id = ?",
                (cid, lead, clean_dir, int(priority), m_json, p_json, 1 if enabled else 0, ts, bid),
            )
        row = conn.execute("SELECT * FROM mc_bindings WHERE binding_id = ?", (bid,)).fetchone()
    return _row_to_binding(row)


def get_binding(conn: sqlite3.Connection, binding_id: str) -> Binding | None:
    row = conn.execute("SELECT * FROM mc_bindings WHERE binding_id = ?", (str(binding_id or "").strip(),)).fetchone()
    return _row_to_binding(row) if row is not None else None


def delete_binding(conn: sqlite3.Connection, binding_id: str) -> bool:
    bid = str(binding_id or "").strip()
    if not bid:
        return False
    with tx(conn):
        cur = conn.execute("DELETE FROM mc_bindings WHERE binding_id = ?", (bid,))
    return cur.rowcount > 0


def list_bindings(
    conn: sqlite3.Connection, *, channel_id: str | None = None, lead_name: str | None = None, enabled_only: bool = True,
) -> list[Binding]:
    clauses: list[str] = []
    params: list[Any] = []
    if channel_id:
        clauses.append("channel_id = ?")
        params.append(str(channel_id).strip())
    if lead_name:
        clauses.append("lead_name = ?")
        params.append(str(lead_name).strip())
    if enabled_only:
        clauses.append("enabled = 1")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return [_row_to_binding(r) for r in conn.execute(f"SELECT * FROM mc_bindings {where} ORDER BY priority DESC, binding_id ASC", params).fetchall()]


# --- Threads ---

def get_thread(conn: sqlite3.Connection, thread_id: str) -> Thread | None:
    row = conn.execute("SELECT * FROM mc_threads WHERE thread_id = ?", (str(thread_id or "").strip(),)).fetchone()
    return _row_to_thread(row) if row is not None else None


def find_or_create_thread(
    conn: sqlite3.Connection, *, lead_name: str, origin_endpoint: str, channel_id: str | None,
    conversation_key: str, participant_key: str, harness: str | None = None,
    session_id: str | None = None, now_ms_val: int | None = None,
) -> Thread:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute(
            "SELECT * FROM mc_threads WHERE lead_name = ? AND origin_endpoint = ? "
            "AND conversation_key = ? AND participant_key = ? AND state = 'open' LIMIT 1",
            (lead_name, origin_endpoint, conversation_key, participant_key),
        ).fetchone()
        if row is not None:
            conn.execute("UPDATE mc_threads SET updated_at_ms = ? WHERE thread_id = ?", (ts, row["thread_id"]))
            updated = conn.execute("SELECT * FROM mc_threads WHERE thread_id = ?", (row["thread_id"],)).fetchone()
            return _row_to_thread(updated)
        tid = f"thr-{uuid.uuid4().hex[:12]}"
        conn.execute(
            "INSERT INTO mc_threads(thread_id, lead_name, origin_endpoint, channel_id, conversation_key, "
            "participant_key, harness, session_id, state, created_at_ms, updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
            (tid, lead_name, origin_endpoint, channel_id, conversation_key, participant_key, harness, session_id, ts, ts),
        )
        created = conn.execute("SELECT * FROM mc_threads WHERE thread_id = ?", (tid,)).fetchone()
    return _row_to_thread(created)


def find_latest_channel_thread(
    conn: sqlite3.Connection, *, channel_id: str, conversation_key: str, participant_key: str | None = None,
) -> Thread | None:
    if participant_key:
        row = conn.execute(
            "SELECT * FROM mc_threads WHERE channel_id = ? AND conversation_key = ? AND participant_key = ? "
            "AND state = 'open' ORDER BY updated_at_ms DESC LIMIT 1",
            (channel_id, conversation_key, participant_key),
        ).fetchone()
        if row is not None:
            return _row_to_thread(row)
    row = conn.execute(
        "SELECT * FROM mc_threads WHERE channel_id = ? AND conversation_key = ? "
        "AND state = 'open' ORDER BY updated_at_ms DESC LIMIT 1",
        (channel_id, conversation_key),
    ).fetchone()
    return _row_to_thread(row) if row is not None else None


def find_thread_by_external_message(
    conn: sqlite3.Connection, *, channel_id: str, external_message_id: str,
) -> Thread | None:
    ext = str(external_message_id or "").strip()
    if not ext:
        return None
    del_row = conn.execute(
        "SELECT m.thread_id FROM mc_deliveries d JOIN mc_messages m ON m.message_id = d.message_id "
        "WHERE d.provider_message_id = ? ORDER BY d.created_at_ms DESC LIMIT 1",
        (ext,),
    ).fetchone()
    if del_row is not None:
        thr = get_thread(conn, str(del_row["thread_id"]))
        if thr is not None and thr.state == "open":
            return thr
    rows = conn.execute(
        "SELECT thread_id, origin_json FROM mc_messages WHERE source_namespace LIKE ? ORDER BY created_at_ms DESC LIMIT 200",
        (f"channel:{channel_id}%",),
    ).fetchall()
    for r in rows:
        origin = jloads(r["origin_json"], {})
        if isinstance(origin, dict) and str(origin.get("externalMessageId") or "") == ext:
            thr = get_thread(conn, str(r["thread_id"]))
            if thr is not None and thr.state == "open":
                return thr
    return None


def update_thread_session(
    conn: sqlite3.Connection, thread_id: str, *, harness: str, session_id: str, now_ms_val: int | None = None,
) -> Thread | None:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        cur = conn.execute(
            "UPDATE mc_threads SET harness = ?, session_id = ?, updated_at_ms = ? WHERE thread_id = ?",
            (normalize_harness(harness), str(session_id).strip(), ts, thread_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM mc_threads WHERE thread_id = ?", (thread_id,)).fetchone()
    return _row_to_thread(row)


# --- Messages (Immutable Envelopes) ---

def get_message(conn: sqlite3.Connection, message_id: str) -> Envelope | None:
    row = conn.execute("SELECT * FROM mc_messages WHERE message_id = ?", (str(message_id or "").strip(),)).fetchone()
    return _row_to_envelope(row) if row is not None else None


def find_message_by_correlation(conn: sqlite3.Connection, request_id: str) -> Envelope | None:
    rid = str(request_id or "").strip()
    if not rid:
        return None
    row = conn.execute(
        "SELECT * FROM mc_messages WHERE message_id = ? OR correlation_id = ? ORDER BY created_at_ms ASC LIMIT 1",
        (rid, rid),
    ).fetchone()
    return _row_to_envelope(row) if row is not None else None


def find_message_by_idempotency(conn: sqlite3.Connection, source_namespace: str, idempotency_key: str) -> Envelope | None:
    row = conn.execute(
        "SELECT * FROM mc_messages WHERE source_namespace = ? AND idempotency_key = ?",
        (source_namespace, idempotency_key),
    ).fetchone()
    return _row_to_envelope(row) if row is not None else None


def insert_message_idempotent(conn: sqlite3.Connection, envelope: Envelope) -> tuple[Envelope, bool]:
    payload_hash = envelope.payload_hash or compute_payload_hash(envelope.content)
    with tx(conn):
        existing = find_message_by_idempotency(conn, envelope.source_namespace, envelope.idempotency_key)
        if existing is not None:
            return existing, False
        conn.execute(
            "INSERT INTO mc_messages(message_id, thread_id, root_id, correlation_id, causation_id, in_reply_to, "
            "kind, sender_endpoint, target_endpoint, content_json, origin_json, reply_route_json, "
            "source_namespace, idempotency_key, payload_hash, reply_policy, hop, task_id, decision_id, "
            "created_at_ms, expires_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                envelope.message_id, envelope.thread_id, envelope.root_id, envelope.correlation_id,
                envelope.causation_id, envelope.in_reply_to, envelope.kind, envelope.sender_endpoint,
                envelope.target_endpoint, jdumps(envelope.content), jdumps(envelope.origin),
                jdumps(envelope.reply_route), envelope.source_namespace, envelope.idempotency_key,
                payload_hash, envelope.reply_policy, int(envelope.hop), envelope.task_id,
                envelope.decision_id, int(envelope.created_at_ms), envelope.expires_at_ms,
            ),
        )
        row = conn.execute("SELECT * FROM mc_messages WHERE message_id = ?", (envelope.message_id,)).fetchone()
    return _row_to_envelope(row), True


def find_reply_for_message(conn: sqlite3.Connection, original_message_id: str) -> Envelope | None:
    row = conn.execute(
        "SELECT * FROM mc_messages WHERE in_reply_to = ? ORDER BY created_at_ms ASC LIMIT 1",
        (original_message_id,),
    ).fetchone()
    return _row_to_envelope(row) if row is not None else None


def _build_where(filters: list[tuple[str, Any]]) -> tuple[str, list[Any]]:
    clauses = [f"{col} = ?" for col, val in filters if val]
    params = [val for _, val in filters if val]
    return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), params


def list_messages(
    conn: sqlite3.Connection, *, thread_id: str | None = None, root_id: str | None = None,
    target_endpoint: str | None = None, limit: int = 50,
) -> list[Envelope]:
    where, params = _build_where([("thread_id", thread_id), ("root_id", root_id), ("target_endpoint", target_endpoint)])
    rows = conn.execute(
        f"SELECT * FROM mc_messages {where} ORDER BY created_at_ms DESC, message_id DESC LIMIT ?",
        [*params, max(1, min(int(limit), 500))],
    ).fetchall()
    return [_row_to_envelope(r) for r in rows]


def get_root_chain_edges(conn: sqlite3.Connection, root_id: str) -> list[tuple[str, str, str]]:
    rows = conn.execute(
        "SELECT sender_endpoint, target_endpoint, kind FROM mc_messages WHERE root_id = ? ORDER BY created_at_ms ASC",
        (root_id,),
    ).fetchall()
    return [(str(r["sender_endpoint"]), str(r["target_endpoint"]), str(r["kind"])) for r in rows]


# --- Deliveries (Conditional CAS on `claim_epoch`) ---

def create_delivery(conn: sqlite3.Connection, delivery: Delivery) -> tuple[Delivery, bool]:
    with tx(conn):
        existing = conn.execute(
            "SELECT * FROM mc_deliveries WHERE message_id = ? AND destination_key = ?",
            (delivery.message_id, delivery.destination_key),
        ).fetchone()
        if existing is not None:
            return _row_to_delivery(existing), False
        conn.execute(
            "INSERT INTO mc_deliveries(delivery_id, message_id, target_endpoint, destination_key, binding_id, "
            "binding_revision, route_json, state, attempt_count, next_attempt_at_ms, claimed_by, claim_epoch, "
            "claim_expires_at_ms, provider_message_id, last_error_code, created_at_ms, updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                delivery.delivery_id, delivery.message_id, delivery.target_endpoint, delivery.destination_key,
                delivery.binding_id, delivery.binding_revision, jdumps(delivery.route), delivery.state,
                int(delivery.attempt_count), int(delivery.next_attempt_at_ms), delivery.claimed_by,
                int(delivery.claim_epoch), delivery.claim_expires_at_ms, delivery.provider_message_id,
                delivery.last_error_code, int(delivery.created_at_ms), int(delivery.updated_at_ms),
            ),
        )
        row = conn.execute("SELECT * FROM mc_deliveries WHERE delivery_id = ?", (delivery.delivery_id,)).fetchone()
    return _row_to_delivery(row), True


def get_delivery(conn: sqlite3.Connection, delivery_id: str) -> Delivery | None:
    row = conn.execute("SELECT * FROM mc_deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
    return _row_to_delivery(row) if row is not None else None


def list_deliveries(
    conn: sqlite3.Connection, *, message_id: str | None = None, target_endpoint: str | None = None,
    state: str | None = None, limit: int = 100,
) -> list[Delivery]:
    where, params = _build_where([("message_id", message_id), ("target_endpoint", target_endpoint), ("state", state)])
    rows = conn.execute(
        f"SELECT * FROM mc_deliveries {where} ORDER BY created_at_ms ASC, delivery_id ASC LIMIT ?",
        [*params, max(1, min(int(limit), 500))],
    ).fetchall()
    return [_row_to_delivery(r) for r in rows]


def has_provider_message_id(conn: sqlite3.Connection, provider_message_id: str) -> bool:
    pid = str(provider_message_id or "").strip()
    if not pid:
        return False
    return conn.execute("SELECT 1 FROM mc_deliveries WHERE provider_message_id = ? LIMIT 1", (pid,)).fetchone() is not None


def claim_due_deliveries(
    conn: sqlite3.Connection, *, worker_id: str, limit: int = 16, ttl_ms: int = 30_000, now_ms_val: int | None = None,
) -> list[Delivery]:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    eff_ttl = max(1000, int(ttl_ms))
    claimed: list[Delivery] = []
    with tx(conn):
        rows = conn.execute(
            "SELECT delivery_id, claim_epoch FROM mc_deliveries "
            "WHERE (state = 'queued' AND next_attempt_at_ms <= ?) "
            "   OR (state = 'retry_wait' AND next_attempt_at_ms <= ?) "
            "   OR (state = 'claimed' AND claim_expires_at_ms IS NOT NULL AND claim_expires_at_ms <= ?) "
            "ORDER BY next_attempt_at_ms ASC, created_at_ms ASC LIMIT ?",
            (ts, ts, ts, max(1, min(int(limit), 128))),
        ).fetchall()
        for r in rows:
            did, old_ep = str(r["delivery_id"]), int(r["claim_epoch"])
            cur = conn.execute(
                "UPDATE mc_deliveries SET state = 'claimed', claimed_by = ?, claim_epoch = claim_epoch + 1, "
                "claim_expires_at_ms = ?, attempt_count = attempt_count + 1, updated_at_ms = ? "
                "WHERE delivery_id = ? AND claim_epoch = ? AND ("
                "  (state IN ('queued', 'retry_wait') AND next_attempt_at_ms <= ?) "
                "  OR (state = 'claimed' AND claim_expires_at_ms IS NOT NULL AND claim_expires_at_ms <= ?)"
                ")",
                (worker_id, ts + eff_ttl, ts, did, old_ep, ts, ts),
            )
            if cur.rowcount == 1:
                updated = conn.execute("SELECT * FROM mc_deliveries WHERE delivery_id = ?", (did,)).fetchone()
                if updated is not None:
                    claimed.append(_row_to_delivery(updated))
    return claimed


def claim_delivery_by_id(
    conn: sqlite3.Connection, delivery_id: str, *, worker_id: str, ttl_ms: int = 30_000, now_ms_val: int | None = None,
) -> Delivery | None:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    eff_ttl = max(1000, int(ttl_ms))
    with tx(conn):
        row = conn.execute("SELECT claim_epoch FROM mc_deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
        if row is None:
            return None
        cur = conn.execute(
            "UPDATE mc_deliveries SET state = 'claimed', claimed_by = ?, claim_epoch = claim_epoch + 1, "
            "claim_expires_at_ms = ?, attempt_count = attempt_count + 1, updated_at_ms = ? "
            "WHERE delivery_id = ? AND claim_epoch = ? AND ("
            "  state IN ('queued', 'retry_wait') "
            "  OR (state = 'claimed' AND claim_expires_at_ms IS NOT NULL AND claim_expires_at_ms <= ?)"
            ")",
            (worker_id, ts + eff_ttl, ts, delivery_id, int(row["claim_epoch"]), ts),
        )
        if cur.rowcount != 1:
            return None
        updated = conn.execute("SELECT * FROM mc_deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
    return _row_to_delivery(updated) if updated is not None else None


def transition_delivery(
    conn: sqlite3.Connection, delivery_id: str, *, expected_states: tuple[str, ...] | set[str],
    target_state: str, claimed_by: str | None = None, claim_epoch: int | None = None,
    require_unexpired_claim: bool = False, provider_message_id: str | None = None,
    last_error_code: str | None = None, next_attempt_at_ms: int | None = None,
    decrement_attempt: bool = False, now_ms_val: int | None = None,
) -> Delivery:
    if target_state not in DELIVERY_STATES:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid target delivery state: {target_state!r}")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    exp = tuple(expected_states)
    sets = ["state = ?", "updated_at_ms = ?"]
    set_params: list[Any] = [target_state, ts]
    if provider_message_id is not None:
        sets.append("provider_message_id = ?")
        set_params.append(provider_message_id)
    if last_error_code is not None:
        sets.append("last_error_code = ?")
        set_params.append(last_error_code)
    if next_attempt_at_ms is not None:
        sets.append("next_attempt_at_ms = ?")
        set_params.append(int(next_attempt_at_ms))
    if decrement_attempt:
        sets.append("attempt_count = CASE WHEN attempt_count > 0 THEN attempt_count - 1 ELSE 0 END")
    if target_state in ("queued", "retry_wait", "completed", "failed", "expired", "cancelled"):
        sets.append("claim_expires_at_ms = NULL")

    where = ["delivery_id = ?", f"state IN ({','.join('?' for _ in exp)})"]
    where_params: list[Any] = [delivery_id, *exp]
    if claimed_by is not None:
        where.append("claimed_by = ?")
        where_params.append(claimed_by)
    if claim_epoch is not None:
        where.append("claim_epoch = ?")
        where_params.append(int(claim_epoch))
    if require_unexpired_claim:
        where.append("claim_expires_at_ms IS NOT NULL AND claim_expires_at_ms > ?")
        where_params.append(ts)

    with tx(conn):
        cur = conn.execute(f"UPDATE mc_deliveries SET {', '.join(sets)} WHERE {' AND '.join(where)}", [*set_params, *where_params])
        if cur.rowcount != 1:
            raise KernelError(
                ERR_EPOCH_MISMATCH,
                f"Delivery {delivery_id} CAS transition to {target_state} failed (stale claim_epoch or state changed).",
                details={"deliveryId": delivery_id, "targetState": target_state, "claimEpoch": claim_epoch},
            )
        row = conn.execute("SELECT * FROM mc_deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
    return _row_to_delivery(row)


def expire_overdue_deliveries(conn: sqlite3.Connection, *, now_ms_val: int | None = None) -> int:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        cur = conn.execute(
            "UPDATE mc_deliveries SET state = 'expired', claim_expires_at_ms = NULL, last_error_code = 'EXPIRED', "
            "updated_at_ms = ? WHERE state IN ('queued', 'retry_wait') AND message_id IN ("
            "  SELECT message_id FROM mc_messages WHERE expires_at_ms IS NOT NULL AND expires_at_ms <= ?"
            ")",
            (ts, ts),
        )
    return cur.rowcount


# --- Invocations & Worker Session Grants ---

def allocate_invocation(
    conn: sqlite3.Connection, *, delivery_id: str, runtime_id: str, runtime_epoch: int,
    lead_name: str, harness: str, session_id: str, host_turn_id: str | None = None,
    invocation_id: str | None = None, reply_token_hash: str = "", now_ms_val: int | None = None,
) -> Invocation:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    inv_id = str(invocation_id or "").strip() or f"inv-{uuid.uuid4().hex[:12]}"
    norm_h = normalize_harness(harness or DEFAULT_HARNESS)
    with tx(conn):
        row_att = conn.execute("SELECT COALESCE(MAX(attempt), 0) AS max_att FROM mc_invocations WHERE delivery_id = ?", (delivery_id,)).fetchone()
        next_att = int(row_att["max_att"] or 0) + 1
        conn.execute(
            "INSERT INTO mc_invocations(invocation_id, delivery_id, attempt, runtime_id, runtime_epoch, "
            "lead_name, harness, session_id, host_turn_id, state, result_message_id, started_at_ms, "
            "heartbeat_at_ms, finished_at_ms, reply_token_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'allocated', NULL, ?, ?, NULL, ?)",
            (inv_id, delivery_id, next_att, runtime_id, int(runtime_epoch), lead_name, norm_h, session_id, host_turn_id, ts, ts, str(reply_token_hash or "")),
        )
        row = conn.execute("SELECT * FROM mc_invocations WHERE invocation_id = ?", (inv_id,)).fetchone()
    return _row_to_invocation(row)


def get_invocation(conn: sqlite3.Connection, invocation_id: str) -> Invocation | None:
    row = conn.execute("SELECT * FROM mc_invocations WHERE invocation_id = ?", (invocation_id,)).fetchone()
    return _row_to_invocation(row) if row is not None else None


def list_invocations(
    conn: sqlite3.Connection, *, delivery_id: str | None = None, lead_name: str | None = None,
    state: str | None = None, limit: int = 100,
) -> list[Invocation]:
    where, params = _build_where([("delivery_id", delivery_id), ("lead_name", lead_name), ("state", state)])
    rows = conn.execute(
        f"SELECT * FROM mc_invocations {where} ORDER BY started_at_ms DESC, attempt DESC LIMIT ?",
        [*params, max(1, min(int(limit), 500))],
    ).fetchall()
    return [_row_to_invocation(r) for r in rows]


def find_active_invocation_for_delivery(conn: sqlite3.Connection, delivery_id: str) -> Invocation | None:
    row = conn.execute(
        "SELECT * FROM mc_invocations WHERE delivery_id = ? AND state IN ('allocated', 'submitted', 'running', 'unknown') "
        "ORDER BY attempt DESC LIMIT 1",
        (delivery_id,),
    ).fetchone()
    return _row_to_invocation(row) if row is not None else None


def find_active_invocation_for_session(
    conn: sqlite3.Connection, *, session_id: str, harness: str | None = None, lead_name: str | None = None,
) -> Invocation | None:
    if not (sid := str(session_id or "").strip()):
        return None
    clauses = ["session_id = ?", "state IN ('allocated', 'submitted', 'running', 'unknown')"]
    params: list[Any] = [sid]
    if harness:
        nh = normalize_harness(harness)
        clauses.append("(harness = ? OR (runtime_id = ? AND harness LIKE ?))")
        params.extend((nh, f"hook.passive:{nh}", f"{nh}#passive:%"))
    if lead_name:
        clauses.append("lead_name = ?")
        params.append(str(lead_name).strip())
    row = conn.execute(
        f"SELECT * FROM mc_invocations WHERE {' AND '.join(clauses)} ORDER BY started_at_ms DESC LIMIT 1", params
    ).fetchone()
    return _row_to_invocation(row) if row is not None else None


def update_invocation_state(
    conn: sqlite3.Connection, invocation_id: str, *, expected_states: tuple[str, ...] | set[str],
    target_state: str, runtime_epoch: int | None = None, host_turn_id: str | None = None,
    result_message_id: str | None = None, now_ms_val: int | None = None,
) -> Invocation:
    if target_state not in INVOCATION_STATES:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid invocation state: {target_state!r}")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    exp = tuple(expected_states)
    sets = ["state = ?", "heartbeat_at_ms = ?"]
    set_params: list[Any] = [target_state, ts]
    if host_turn_id is not None:
        sets.append("host_turn_id = ?")
        set_params.append(host_turn_id)
    if result_message_id is not None:
        sets.append("result_message_id = ?")
        set_params.append(result_message_id)
    if target_state in ("completed", "failed", "cancelled"):
        sets.append("finished_at_ms = ?")
        set_params.append(ts)
    where = ["invocation_id = ?", f"state IN ({','.join('?' for _ in exp)})"]
    where_params: list[Any] = [invocation_id, *exp]
    if runtime_epoch is not None:
        where.append("runtime_epoch = ?")
        where_params.append(int(runtime_epoch))
    with tx(conn):
        cur = conn.execute(f"UPDATE mc_invocations SET {', '.join(sets)} WHERE {' AND '.join(where)}", [*set_params, *where_params])
        if cur.rowcount != 1:
            raise KernelError(
                ERR_EPOCH_MISMATCH,
                f"Invocation {invocation_id} transition to {target_state} failed (stale state or runtime_epoch).",
                details={"invocationId": invocation_id, "targetState": target_state},
            )
        row = conn.execute("SELECT * FROM mc_invocations WHERE invocation_id = ?", (invocation_id,)).fetchone()
    return _row_to_invocation(row)


def grant_worker_session(
    conn: sqlite3.Connection, *, harness: str, session_id: str, lead_name: str,
    invocation_id: str, expires_at_ms: int, now_ms_val: int | None = None,
) -> None:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    norm_h = normalize_harness(harness or DEFAULT_HARNESS)
    with tx(conn):
        existing = conn.execute(
            "SELECT binding_kind FROM session_bindings WHERE harness = ? AND session_id = ?", (norm_h, session_id)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO session_bindings(harness, session_id, lead_name, renamed_for, hook_state_json, "
                "updated_at_ms, binding_kind, invocation_id, grant_expires_at_ms) VALUES (?, ?, ?, '', '{}', ?, 'worker', ?, ?)",
                (norm_h, session_id, lead_name, ts, invocation_id, int(expires_at_ms)),
            )
        elif str(existing["binding_kind"] or "owner") != "owner":
            conn.execute(
                "UPDATE session_bindings SET lead_name = ?, invocation_id = ?, grant_expires_at_ms = ?, updated_at_ms = ? "
                "WHERE harness = ? AND session_id = ?",
                (lead_name, invocation_id, int(expires_at_ms), ts, norm_h, session_id),
            )


def revoke_worker_session(conn: sqlite3.Connection, invocation_id: str) -> int:
    with tx(conn):
        cur = conn.execute("DELETE FROM session_bindings WHERE binding_kind = 'worker' AND invocation_id = ?", (invocation_id,))
    return cur.rowcount


# --- Budgets & Runtime Metadata ---

def check_and_increment_budget(
    conn: sqlite3.Connection, *, scope: str, scope_key: str, window_start_ms: int = 0,
    delta_messages: int = 0, delta_invocations: int = 0, max_messages: int | None = None,
    max_invocations: int | None = None, now_ms_val: int | None = None,
) -> dict[str, int]:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute(
            "SELECT message_count, invocation_count FROM mc_budgets WHERE scope = ? AND scope_key = ? AND window_start_ms = ?",
            (scope, scope_key, int(window_start_ms)),
        ).fetchone()
        cur_msg, cur_inv = (int(row["message_count"]), int(row["invocation_count"])) if row is not None else (0, 0)
        next_msg, next_inv = cur_msg + int(delta_messages), cur_inv + int(delta_invocations)
        if max_messages is not None and next_msg > int(max_messages):
            raise KernelError(
                ERR_BUDGET_EXCEEDED, f"Budget exceeded for {scope}:{scope_key} (messages {next_msg} > {max_messages}).",
                details={"scope": scope, "scopeKey": scope_key, "current": cur_msg, "limit": int(max_messages)},
            )
        if max_invocations is not None and next_inv > int(max_invocations):
            raise KernelError(
                ERR_BUDGET_EXCEEDED, f"Budget exceeded for {scope}:{scope_key} (invocations {next_inv} > {max_invocations}).",
                details={"scope": scope, "scopeKey": scope_key, "current": cur_inv, "limit": int(max_invocations)},
            )
        conn.execute(
            "INSERT INTO mc_budgets(scope, scope_key, window_start_ms, message_count, invocation_count, token_count, updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?, 0, ?) ON CONFLICT(scope, scope_key, window_start_ms) DO UPDATE SET "
            "message_count = excluded.message_count, invocation_count = excluded.invocation_count, updated_at_ms = excluded.updated_at_ms",
            (scope, scope_key, int(window_start_ms), next_msg, next_inv, ts),
        )
    return {"message_count": next_msg, "invocation_count": next_inv}


def upsert_runtime_record(
    conn: sqlite3.Connection, *, runtime_id: str, harness: str, boot_id: str, window_id: str,
    pid: int, runtime_epoch: int, project_ids: list[str] | tuple[str, ...],
    capabilities: list[str] | tuple[str, ...], sessions: list[dict[str, Any]], max_concurrency: int,
    state: str, last_heartbeat_ms: int, lease_expires_at_ms: int, now_ms_val: int | None = None,
) -> None:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        conn.execute(
            "INSERT INTO mc_runtimes(runtime_id, harness, boot_id, window_id, pid, runtime_epoch, project_ids_json, "
            "capabilities_json, sessions_json, max_concurrency, state, last_heartbeat_ms, lease_expires_at_ms, "
            "created_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(runtime_id) DO UPDATE SET harness = excluded.harness, boot_id = excluded.boot_id, "
            "window_id = excluded.window_id, pid = excluded.pid, runtime_epoch = excluded.runtime_epoch, "
            "project_ids_json = excluded.project_ids_json, capabilities_json = excluded.capabilities_json, "
            "sessions_json = excluded.sessions_json, max_concurrency = excluded.max_concurrency, state = excluded.state, "
            "last_heartbeat_ms = excluded.last_heartbeat_ms, lease_expires_at_ms = excluded.lease_expires_at_ms, "
            "updated_at_ms = excluded.updated_at_ms",
            (
                runtime_id, normalize_harness(harness), boot_id, window_id, int(pid), int(runtime_epoch),
                jdumps(list(project_ids)), jdumps(list(capabilities)), jdumps(list(sessions)),
                int(max_concurrency), state, int(last_heartbeat_ms), int(lease_expires_at_ms), ts, ts,
            ),
        )


def mark_runtime_state(conn: sqlite3.Connection, runtime_id: str, state: str, *, now_ms_val: int | None = None) -> None:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        conn.execute("UPDATE mc_runtimes SET state = ?, updated_at_ms = ? WHERE runtime_id = ?", (state, ts, runtime_id))


def list_runtime_records(conn: sqlite3.Connection, *, state: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM mc_runtimes" + (" WHERE state = ?" if state else "") + " ORDER BY updated_at_ms DESC"
    rows = conn.execute(sql, (state,) if state else ()).fetchall()
    return [
        {
            "runtimeId": str(r["runtime_id"]), "harness": str(r["harness"]), "bootId": str(r["boot_id"]),
            "windowId": str(r["window_id"]), "pid": int(r["pid"]), "runtimeEpoch": int(r["runtime_epoch"]),
            "projectIds": jloads(r["project_ids_json"], []), "capabilities": jloads(r["capabilities_json"], []),
            "sessions": jloads(r["sessions_json"], []), "maxConcurrency": int(r["max_concurrency"]),
            "state": str(r["state"]), "lastHeartbeatMs": int(r["last_heartbeat_ms"]),
            "leaseExpiresAtMs": int(r["lease_expires_at_ms"]),
        }
        for r in rows
    ]


__all__ = [
    "allocate_invocation", "check_and_increment_budget", "claim_delivery_by_id", "claim_due_deliveries",
    "create_delivery", "delete_binding", "expire_overdue_deliveries", "find_active_invocation_for_delivery",
    "find_active_invocation_for_session", "find_latest_channel_thread", "find_message_by_correlation", "find_message_by_idempotency",
    "find_or_create_thread", "find_reply_for_message", "find_thread_by_external_message",
    "get_binding", "get_channel", "get_delivery", "get_invocation", "get_message", "get_root_chain_edges",
    "get_thread", "grant_worker_session", "has_provider_message_id", "insert_message_idempotent",
    "list_bindings", "list_channels", "list_deliveries", "list_invocations", "list_messages",
    "list_runtime_records", "mark_runtime_state", "revoke_worker_session", "transition_delivery",
    "update_invocation_state", "update_thread_session", "upsert_binding", "upsert_channel", "upsert_runtime_record",
]
