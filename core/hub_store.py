"""SQLite WAL state store for the private shared coordination Hub (`hub.db`).

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
import queue
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Any

from .errors import ERROR_INVALID_ARGS, ERROR_LEASE_EXPIRED, KernelError
from .hub_mobile import (
    build_hub_mobile_overview,
    submit_hub_mobile_decision,
    undo_hub_mobile_decision,
)
from .notifications import (
    ensure_notification_schema,
    list_notifications,
    process_hub_event_for_notifications,
)
from .utils import (
    DEFAULT_LEASE_TTL_MS,
    KERNEL_VERSION,
    LEASE_RESOURCE_TYPES,
    atomic_write_text,
    chmod_private,
    jdumps,
    jloads,
    now_ms,
)

HUB_DB_FILENAME = "hub.db"
HUB_PID_FILENAME = ".hub.pid"
HUB_TOKEN_FILENAME = ".hub.token"

_HUB_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS hub_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        host_id TEXT NOT NULL,
        domain TEXT NOT NULL CHECK(domain IN ('metadata_only', 'shared')),
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        op TEXT NOT NULL,
        epoch INTEGER NOT NULL DEFAULT 0,
        expected_revision TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at_ms INTEGER NOT NULL,
        received_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hub_events_seq_host ON hub_events(seq, host_id)",
    """
    CREATE TABLE IF NOT EXISTS hub_leases (
        resource_type TEXT NOT NULL CHECK(resource_type IN ('task', 'device', 'worktree')),
        resource_id TEXT NOT NULL,
        owner_host TEXT NOT NULL DEFAULT '',
        owner_session TEXT NOT NULL DEFAULT '',
        owner_lead TEXT NOT NULL DEFAULT '',
        epoch INTEGER NOT NULL DEFAULT 1,
        acquired_at_ms INTEGER NOT NULL,
        expires_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY (resource_type, resource_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hub_leases_exp ON hub_leases(expires_at_ms)",
    """
    CREATE TABLE IF NOT EXISTS hub_instances (
        name TEXT PRIMARY KEY,
        role TEXT NOT NULL DEFAULT 'lead',
        scope TEXT NOT NULL DEFAULT '',
        header TEXT NOT NULL DEFAULT '',
        domain TEXT NOT NULL DEFAULT 'metadata_only',
        source_host_id TEXT NOT NULL DEFAULT '',
        updated_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hub_tasks (
        id TEXT PRIMARY KEY,
        lead_name TEXT NOT NULL DEFAULT '',
        code TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active',
        lifecycle_state TEXT NOT NULL DEFAULT 'running',
        task_type TEXT NOT NULL DEFAULT 'general',
        verification_level TEXT NOT NULL DEFAULT 'UNVERIFIED',
        health_observation TEXT NOT NULL DEFAULT 'unknown',
        last_error TEXT NOT NULL DEFAULT '',
        summary_path TEXT NOT NULL DEFAULT '',
        domain TEXT NOT NULL DEFAULT 'metadata_only',
        source_host_id TEXT NOT NULL DEFAULT '',
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hub_tasks_lead ON hub_tasks(lead_name, status)",
    """
    CREATE TABLE IF NOT EXISTS hub_decisions (
        id TEXT PRIMARY KEY,
        lead_name TEXT NOT NULL DEFAULT '',
        decision_id TEXT NOT NULL DEFAULT '',
        decision_key TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        body TEXT NOT NULL DEFAULT '',
        body_lines_json TEXT NOT NULL DEFAULT '[]',
        issue_id TEXT NOT NULL DEFAULT '',
        issue_url TEXT NOT NULL DEFAULT '',
        options_json TEXT NOT NULL DEFAULT '[]',
        evidences_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'pending',
        version INTEGER NOT NULL DEFAULT 1,
        delivery_state TEXT NOT NULL DEFAULT '',
        resolved_option TEXT NOT NULL DEFAULT '',
        resolved_note TEXT NOT NULL DEFAULT '',
        domain TEXT NOT NULL DEFAULT 'metadata_only',
        since_ms INTEGER NOT NULL DEFAULT 0,
        source_host_id TEXT NOT NULL DEFAULT '',
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hub_decisions_status ON hub_decisions(status, updated_at_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS hub_deliveries (
        delivery_id TEXT PRIMARY KEY,
        decision_uuid TEXT NOT NULL DEFAULT '',
        decision_key TEXT NOT NULL DEFAULT '',
        lead_name TEXT NOT NULL DEFAULT '',
        option_id TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        request_id TEXT NOT NULL UNIQUE,
        expected_version INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL DEFAULT 'queued'
            CHECK(state IN ('queued', 'claimed', 'executing', 'applied', 'failed', 'undone')),
        undo_until_ms INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '',
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hub_deliveries_dec ON hub_deliveries(decision_uuid, created_at_ms DESC)",
)


def open_hub_db(data_dir: str | Path) -> sqlite3.Connection:
    """Open `<data_dir>/hub.db` in 0600 WAL mode and initialize all hub tables."""
    root = Path(data_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / HUB_DB_FILENAME
    if not db_path.exists():
        try:
            os.close(os.open(str(db_path), os.O_CREAT | os.O_RDWR, 0o600))
        except OSError:
            pass
    chmod_private(db_path, 0o600)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for stmt in _HUB_DDL:
            conn.execute(stmt)
        ensure_notification_schema(conn)
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()
        raise
    chmod_private(db_path, 0o600)
    return conn


def ensure_hub_token(data_dir: str | Path, explicit_token: str = "") -> str:
    """Resolve explicit token, env `DEV_LEAD_HUB_TOKEN`, or persist a 0600 generated token."""
    clean = str(explicit_token or "").strip() or os.environ.get("DEV_LEAD_HUB_TOKEN", "").strip()
    if clean:
        return clean
    root = Path(data_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    tok_path = root / HUB_TOKEN_FILENAME
    if tok_path.is_file():
        existing = tok_path.read_text(encoding="utf-8", errors="ignore").strip()
        if existing:
            return existing
    generated = f"dlhub_{secrets.token_urlsafe(32)}"
    atomic_write_text(tok_path, f"{generated}\n", mode=0o600)
    return generated


class HubStateStore:
    """Thread-safe SQLite WAL backend for Hub events, leases, mobile view, and notifications."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self._lock = threading.Lock()
        self._conn = open_hub_db(self.data_dir)
        self._started_ms = now_ms()
        self._sse_lock = threading.Lock()
        self._sse_clients: list[queue.Queue[tuple[str, dict[str, Any]]]] = []

    def close(self) -> None:
        with self._sse_lock:
            for q in list(self._sse_clients):
                try:
                    q.put_nowait(("__close__", {}))
                except queue.Full:
                    pass
            self._sse_clients.clear()
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def subscribe_sse(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=128)
        with self._sse_lock:
            self._sse_clients.append(q)
        return q

    def unsubscribe_sse(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._sse_lock:
            if q in self._sse_clients:
                self._sse_clients.remove(q)

    def _broadcast(self, event_name: str, data: dict[str, Any]) -> None:
        with self._sse_lock:
            clients = list(self._sse_clients)
        for q in clients:
            try:
                q.put_nowait((event_name, data))
            except queue.Full:
                pass

    def _cursor(self) -> int:
        row = self._conn.execute("SELECT COALESCE(MAX(seq), 0) AS c FROM hub_events").fetchone()
        return int(row["c"]) if row else 0

    def health(self) -> dict[str, Any]:
        ts = now_ms()
        with self._lock:
            cursor = self._cursor()
            ev_count = int(self._conn.execute("SELECT COUNT(*) FROM hub_events").fetchone()[0])
            active_leases = int(self._conn.execute("SELECT COUNT(*) FROM hub_leases WHERE expires_at_ms > ?", (ts,)).fetchone()[0])
            unread_notifs = int(self._conn.execute("SELECT COUNT(*) FROM hub_notifications WHERE status = 'unread'").fetchone()[0])
        return {
            "ok": True,
            "service": "dev-lead-hub",
            "version": KERNEL_VERSION,
            "pid": os.getpid(),
            "cursor": cursor,
            "eventCount": ev_count,
            "activeLeases": active_leases,
            "unreadNotifications": unread_notifs,
            "uptimeMs": max(0, ts - self._started_ms),
            "nowMs": ts,
        }

    def _check_event_epoch_fence(self, ev: dict[str, Any]) -> None:
        ev_epoch = int(ev.get("epoch") or 0)
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if ev_epoch <= 0 and payload.get("leaseEpoch") is not None:
            ev_epoch = int(payload.get("leaseEpoch") or 0)
        if ev_epoch <= 0:
            return
        etype = str(ev.get("entity_type") or "").strip().lower()
        eid = str(ev.get("entity_id") or "").strip()
        rtype, rid = "", ""
        if etype in LEASE_RESOURCE_TYPES:
            rtype, rid = etype, eid
        elif etype == "lease" and ":" in eid:
            rtype, rid = eid.split(":", 1)
        elif payload.get("leaseResourceType") and payload.get("leaseResourceId"):
            rtype = str(payload["leaseResourceType"]).strip().lower()
            rid = str(payload["leaseResourceId"]).strip()
        if not rtype or not rid:
            return
        row = self._conn.execute("SELECT * FROM hub_leases WHERE resource_type = ? AND resource_id = ?", (rtype, rid)).fetchone()
        if row is not None and ev_epoch < int(row["epoch"]):
            cur_epoch = int(row["epoch"])
            raise KernelError(
                ERROR_LEASE_EXPIRED,
                f"Stale epoch {ev_epoch} for {rtype}:{rid} (current epoch {cur_epoch})",
                details={"resourceType": rtype, "resourceId": rid, "eventEpoch": ev_epoch, "currentEpoch": cur_epoch, "ownerHost": row["owner_host"]},
            )

    def _materialize_event_in_tx(self, ev: dict[str, Any], ts: int) -> None:
        etype = str(ev["entity_type"]).strip().lower()
        eid = str(ev["entity_id"]).strip()
        op = str(ev["op"]).strip().lower()
        host_id = str(ev["host_id"]).strip()
        domain = str(ev["domain"]).strip().lower()
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        lead = str(payload.get("leadName") or payload.get("lead_name") or "").strip()
        ev_ts = int(ev.get("created_at_ms") or ts)

        if etype == "instance":
            name = str(payload.get("name") or eid).strip()
            if name:
                self._conn.execute(
                    """
                    INSERT INTO hub_instances(name, role, scope, header, domain, source_host_id, updated_at_ms)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        role = COALESCE(NULLIF(excluded.role, ''), hub_instances.role),
                        scope = CASE WHEN excluded.scope != '' THEN excluded.scope ELSE hub_instances.scope END,
                        header = CASE WHEN excluded.header != '' THEN excluded.header ELSE hub_instances.header END,
                        domain = excluded.domain, source_host_id = excluded.source_host_id,
                        updated_at_ms = MAX(hub_instances.updated_at_ms, excluded.updated_at_ms)
                    """,
                    (name, str(payload.get("role") or "lead"), str(payload.get("scope") or ""), str(payload.get("header") or ""), domain, host_id, ev_ts),
                )
        elif etype == "task" and eid:
            if lead:
                self._conn.execute(
                    "INSERT OR IGNORE INTO hub_instances(name, role, scope, header, domain, source_host_id, updated_at_ms) VALUES (?, 'lead', '', '', ?, ?, ?)",
                    (lead, domain, host_id, ev_ts),
                )
            life = str(payload.get("lifecycleState") or payload.get("lifecycle_state") or "").strip()
            status = str(payload.get("status") or "").strip()
            if not status:
                status = "done" if (life in ("delivered", "archived") or op in ("delivered", "archived")) else ("cancelled" if (life == "cancelled" or op == "cancelled") else "active")
            if not life:
                life = "delivered" if status == "done" else ("cancelled" if status == "cancelled" else "running")
            self._conn.execute(
                """
                INSERT INTO hub_tasks(
                    id, lead_name, code, title, status, lifecycle_state, task_type,
                    verification_level, health_observation, last_error, summary_path,
                    domain, source_host_id, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    lead_name = CASE WHEN excluded.lead_name != '' THEN excluded.lead_name ELSE hub_tasks.lead_name END,
                    code = CASE WHEN excluded.code != '' THEN excluded.code ELSE hub_tasks.code END,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE hub_tasks.title END,
                    status = excluded.status, lifecycle_state = excluded.lifecycle_state,
                    task_type = CASE WHEN excluded.task_type != '' THEN excluded.task_type ELSE hub_tasks.task_type END,
                    verification_level = CASE WHEN excluded.verification_level != '' THEN excluded.verification_level ELSE hub_tasks.verification_level END,
                    health_observation = CASE WHEN excluded.health_observation != '' THEN excluded.health_observation ELSE hub_tasks.health_observation END,
                    last_error = CASE WHEN excluded.last_error != '' THEN excluded.last_error ELSE hub_tasks.last_error END,
                    summary_path = CASE WHEN excluded.summary_path != '' THEN excluded.summary_path ELSE hub_tasks.summary_path END,
                    domain = excluded.domain, source_host_id = excluded.source_host_id,
                    updated_at_ms = MAX(hub_tasks.updated_at_ms, excluded.updated_at_ms)
                """,
                (
                    eid, lead, str(payload.get("code") or ""), str(payload.get("title") or eid), status, life,
                    str(payload.get("taskType") or payload.get("task_type") or "general"),
                    str(payload.get("verificationLevel") or payload.get("verification_level") or "UNVERIFIED"),
                    str(payload.get("healthObservation") or payload.get("health_observation") or "unknown"),
                    str(payload.get("lastError") or payload.get("error") or ""),
                    str(payload.get("summaryPath") or payload.get("summary_path") or ""), domain, host_id, ev_ts,
                ),
            )
        elif etype == "run" and eid:
            task_id = str(payload.get("taskId") or payload.get("task_id") or "").strip()
            if task_id:
                run_st = str(payload.get("status") or "").strip().lower()
                if op == "finished:failed" or run_st == "failed":
                    self._conn.execute(
                        "UPDATE hub_tasks SET lifecycle_state = 'failed', health_observation = 'unreachable', last_error = ?, updated_at_ms = MAX(updated_at_ms, ?) WHERE id = ?",
                        (str(payload.get("error") or "run failed"), ev_ts, task_id),
                    )
                elif op == "finished:succeeded" or run_st == "succeeded":
                    self._conn.execute(
                        "UPDATE hub_tasks SET lifecycle_state = 'awaiting_review', last_error = '', updated_at_ms = MAX(updated_at_ms, ?) WHERE id = ?",
                        (ev_ts, task_id),
                    )
        elif etype == "decision" and eid:
            if lead:
                self._conn.execute(
                    "INSERT OR IGNORE INTO hub_instances(name, role, scope, header, domain, source_host_id, updated_at_ms) VALUES (?, 'lead', '', '', ?, ?, ?)",
                    (lead, domain, host_id, ev_ts),
                )
            dec_id = str(payload.get("decisionId") or payload.get("decision_id") or "").strip()
            dec_key = str(payload.get("key") or (f"{lead}::{dec_id}" if lead and dec_id else eid)).strip()
            status = str(payload.get("status") or ("resolved" if op == "resolved" else ("cancelled" if op == "cancelled" else "pending"))).strip()
            ver = int(payload.get("version") or 1)
            body = str(payload.get("body") or "")
            body_lines = payload.get("bodyLines") if isinstance(payload.get("bodyLines"), list) else [ln.strip() for ln in body.splitlines() if ln.strip()]
            options = payload.get("options") if isinstance(payload.get("options"), list) else []
            evidences = payload.get("evidences") if isinstance(payload.get("evidences"), list) else []
            self._conn.execute(
                """
                INSERT INTO hub_decisions(
                    id, lead_name, decision_id, decision_key, title, body, body_lines_json,
                    issue_id, issue_url, options_json, evidences_json, status, version,
                    delivery_state, resolved_option, resolved_note, domain, since_ms, source_host_id, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    lead_name = CASE WHEN excluded.lead_name != '' THEN excluded.lead_name ELSE hub_decisions.lead_name END,
                    decision_id = CASE WHEN excluded.decision_id != '' THEN excluded.decision_id ELSE hub_decisions.decision_id END,
                    decision_key = CASE WHEN excluded.decision_key != '' THEN excluded.decision_key ELSE hub_decisions.decision_key END,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE hub_decisions.title END,
                    body = CASE WHEN excluded.body != '' THEN excluded.body ELSE hub_decisions.body END,
                    body_lines_json = CASE WHEN excluded.body_lines_json != '[]' THEN excluded.body_lines_json ELSE hub_decisions.body_lines_json END,
                    options_json = CASE WHEN excluded.options_json != '[]' THEN excluded.options_json ELSE hub_decisions.options_json END,
                    evidences_json = CASE WHEN excluded.evidences_json != '[]' THEN excluded.evidences_json ELSE hub_decisions.evidences_json END,
                    status = excluded.status, version = MAX(hub_decisions.version, excluded.version),
                    delivery_state = CASE WHEN excluded.delivery_state != '' THEN excluded.delivery_state ELSE hub_decisions.delivery_state END,
                    resolved_option = CASE WHEN excluded.resolved_option != '' THEN excluded.resolved_option ELSE hub_decisions.resolved_option END,
                    resolved_note = CASE WHEN excluded.resolved_note != '' THEN excluded.resolved_note ELSE hub_decisions.resolved_note END,
                    domain = excluded.domain, updated_at_ms = MAX(hub_decisions.updated_at_ms, excluded.updated_at_ms)
                """,
                (
                    eid, lead, dec_id, dec_key, str(payload.get("title") or dec_key), body, jdumps(body_lines),
                    str(payload.get("issueId") or ""), str(payload.get("issueUrl") or ""),
                    jdumps(options), jdumps(evidences), status, ver, str(payload.get("deliveryState") or ""),
                    str(payload.get("resolvedOption") or ""), str(payload.get("resolvedNote") or ""),
                    domain, int(payload.get("sinceMs") or ev_ts), host_id, ev_ts,
                ),
            )
        elif etype == "decision_delivery" and eid:
            dec_uuid = str(payload.get("decisionUuid") or "").strip()
            dec_key = str(payload.get("decisionKey") or "").strip()
            req_id = str(payload.get("requestId") or f"req-{eid}").strip()
            state = op if op in ("queued", "claimed", "executing", "applied", "failed", "undone") else "queued"
            ver = int(payload.get("version") or 1)
            self._conn.execute(
                """
                INSERT INTO hub_deliveries(
                    delivery_id, decision_uuid, decision_key, lead_name, option_id, note,
                    request_id, expected_version, state, undo_until_ms, last_error, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(delivery_id) DO UPDATE SET
                    state = excluded.state,
                    last_error = CASE WHEN excluded.last_error != '' THEN excluded.last_error ELSE hub_deliveries.last_error END,
                    updated_at_ms = MAX(hub_deliveries.updated_at_ms, excluded.updated_at_ms)
                """,
                (
                    eid, dec_uuid, dec_key, lead, str(payload.get("optionId") or payload.get("selectedOption") or ""),
                    str(payload.get("note") or ""), req_id, max(1, ver - 1), state, int(payload.get("undoUntilMs") or 0),
                    str(payload.get("error") or payload.get("reason") or ""), ev_ts, ev_ts,
                ),
            )
            if dec_uuid:
                if state == "undone":
                    self._conn.execute(
                        "UPDATE hub_decisions SET status = 'pending', delivery_state = 'undone', version = MAX(version, ?), updated_at_ms = MAX(updated_at_ms, ?) WHERE id = ?",
                        (ver, ev_ts, dec_uuid),
                    )
                else:
                    self._conn.execute(
                        "UPDATE hub_decisions SET delivery_state = ?, version = MAX(version, ?), updated_at_ms = MAX(updated_at_ms, ?) WHERE id = ?",
                        (state, ver, ev_ts, dec_uuid),
                    )
        process_hub_event_for_notifications(self._conn, entity_type=etype, entity_id=eid, op=op, payload=payload, now_ms_val=ev_ts)

    def push_events(self, host_id: str, events: list[dict[str, Any]]) -> dict[str, Any]:
        clean_host = str(host_id or "").strip()
        if not clean_host:
            raise KernelError(ERROR_INVALID_ARGS, "hostId is required")
        if not isinstance(events, list):
            raise KernelError(ERROR_INVALID_ARGS, "events must be a list")

        ts = now_ms()
        accepted = deduped = 0
        results: list[dict[str, Any]] = []
        broadcast_items: list[dict[str, Any]] = []

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for raw_ev in events:
                    if not isinstance(raw_ev, dict):
                        raise KernelError(ERROR_INVALID_ARGS, "Each event must be an object")
                    eid = str(raw_ev.get("event_id") or raw_ev.get("eventId") or "").strip()
                    if not eid:
                        raise KernelError(ERROR_INVALID_ARGS, "Event missing event_id")
                    domain = str(raw_ev.get("domain") or "metadata_only").strip().lower()
                    if domain == "local_only" or domain not in ("metadata_only", "shared"):
                        raise KernelError(ERROR_INVALID_ARGS, f"Invalid or forbidden event domain: {domain!r}")
                    etype = str(raw_ev.get("entity_type") or raw_ev.get("entityType") or "").strip()
                    ent_id = str(raw_ev.get("entity_id") or raw_ev.get("entityId") or "").strip()
                    op = str(raw_ev.get("op") or "").strip()
                    if not etype or not ent_id or not op:
                        raise KernelError(ERROR_INVALID_ARGS, f"Event {eid} missing entity_type/entity_id/op")

                    existing = self._conn.execute("SELECT seq FROM hub_events WHERE event_id = ?", (eid,)).fetchone()
                    if existing is not None:
                        deduped += 1
                        results.append({"event_id": eid, "status": "deduplicated", "seq": int(existing["seq"])})
                        continue

                    ev_norm = {
                        "event_id": eid,
                        "host_id": str(raw_ev.get("host_id") or raw_ev.get("hostId") or clean_host).strip(),
                        "domain": domain,
                        "entity_type": etype,
                        "entity_id": ent_id,
                        "op": op,
                        "epoch": int(raw_ev.get("epoch") or 0),
                        "expected_revision": str(raw_ev.get("expected_revision") or raw_ev.get("expectedRevision") or "").strip(),
                        "payload": raw_ev.get("payload") if isinstance(raw_ev.get("payload"), dict) else {},
                        "created_at_ms": int(raw_ev.get("created_at_ms") or raw_ev.get("createdAtMs") or ts),
                    }
                    self._check_event_epoch_fence(ev_norm)
                    cur = self._conn.execute(
                        "INSERT INTO hub_events(event_id, host_id, domain, entity_type, entity_id, op, epoch, expected_revision, payload_json, created_at_ms, received_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            ev_norm["event_id"], ev_norm["host_id"], ev_norm["domain"], ev_norm["entity_type"],
                            ev_norm["entity_id"], ev_norm["op"], ev_norm["epoch"], ev_norm["expected_revision"],
                            jdumps(ev_norm["payload"]), ev_norm["created_at_ms"], ts,
                        ),
                    )
                    seq = int(cur.lastrowid)
                    self._materialize_event_in_tx(ev_norm, ts)
                    accepted += 1
                    results.append({"event_id": eid, "status": "accepted", "seq": seq})
                    broadcast_items.append({"seq": seq, "event_id": eid, "entity_type": etype, "op": op})
                cursor = self._cursor()
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        if broadcast_items:
            self._broadcast("hub_event", {"cursor": cursor, "count": len(broadcast_items), "ts": ts})
        return {"ok": True, "cursor": cursor, "acceptedCount": accepted, "deduplicatedCount": deduped, "results": results}

    def pull_events(self, *, since: int = 0, host_id: str = "", domain: str = "", include_self: bool = False, limit: int = 200) -> dict[str, Any]:
        safe_since, safe_limit = max(0, int(since)), max(1, min(int(limit), 500))
        clauses, params = ["seq > ?"], [safe_since]
        if host_id and not include_self:
            clauses.append("host_id != ?")
            params.append(host_id.strip())
        if domain:
            doms = [d.strip().lower() for d in domain.split(",") if d.strip().lower() in ("metadata_only", "shared")]
            if doms:
                clauses.append(f"domain IN ({','.join('?' for _ in doms)})")
                params.extend(doms)
        with self._lock:
            rows = self._conn.execute(f"SELECT * FROM hub_events WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?", [*params, safe_limit + 1]).fetchall()
            latest_cursor = self._cursor()
        has_more = len(rows) > safe_limit
        events = [
            {
                "seq": int(r["seq"]), "event_id": r["event_id"], "host_id": r["host_id"], "domain": r["domain"],
                "entity_type": r["entity_type"], "entity_id": r["entity_id"], "op": r["op"],
                "epoch": int(r["epoch"] or 0), "expected_revision": r["expected_revision"],
                "payload": jloads(r["payload_json"], {}), "created_at_ms": int(r["created_at_ms"]),
                "received_at_ms": int(r["received_at_ms"]),
            }
            for r in rows[:safe_limit]
        ]
        next_cursor = int(events[-1]["seq"]) if events else max(safe_since, latest_cursor)
        return {"ok": True, "since": safe_since, "cursor": next_cursor, "hasMore": has_more, "events": events}

    def _row_to_lease(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "resource_type": row["resource_type"], "resource_id": row["resource_id"],
            "owner_host": row["owner_host"], "owner_session": row["owner_session"],
            "owner_lead": row["owner_lead"], "epoch": int(row["epoch"]),
            "acquired_at_ms": int(row["acquired_at_ms"]), "expires_at_ms": int(row["expires_at_ms"]),
            "updated_at_ms": int(row["updated_at_ms"]),
        }

    def list_leases(self, *, resource_type: str = "", owner_lead: str = "", active_only: bool = True) -> dict[str, Any]:
        ts, clauses, params = now_ms(), [], []
        if resource_type:
            clauses.append("resource_type = ?")
            params.append(resource_type.strip().lower())
        if owner_lead:
            clauses.append("owner_lead = ?")
            params.append(owner_lead.strip())
        if active_only:
            clauses.append("expires_at_ms > ?")
            params.append(ts)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(f"SELECT * FROM hub_leases {where} ORDER BY resource_type, resource_id", params).fetchall()
        return {"ok": True, "leases": [self._row_to_lease(r) for r in rows]}

    def acquire_lease(self, body: dict[str, Any]) -> dict[str, Any]:
        rtype = str(body.get("resourceType") or body.get("resource_type") or "").strip().lower()
        rid = str(body.get("resourceId") or body.get("resource_id") or "").strip()
        if rtype not in LEASE_RESOURCE_TYPES or not rid:
            raise KernelError(ERROR_INVALID_ARGS, "Valid resourceType and resourceId are required")
        host = str(body.get("ownerHost") or body.get("owner_host") or "").strip() or "unknown"
        sess = str(body.get("ownerSession") or body.get("owner_session") or "").strip()
        lead = str(body.get("ownerLead") or body.get("owner_lead") or "").strip()
        ttl_ms = max(1, int(body.get("ttlMs") or body.get("ttl_ms") or DEFAULT_LEASE_TTL_MS))
        expected_epoch = body.get("expectedEpoch") if "expectedEpoch" in body else body.get("expected_epoch")
        force, ts = bool(body.get("force", False)), now_ms()

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT * FROM hub_leases WHERE resource_type = ? AND resource_id = ?", (rtype, rid)).fetchone()
                if row is None:
                    if expected_epoch is not None and int(expected_epoch) != 0:
                        raise KernelError(ERROR_LEASE_EXPIRED, f"Lease {rtype}:{rid} does not exist (expected epoch {expected_epoch})", details={"resourceType": rtype, "resourceId": rid, "currentEpoch": 0, "expectedEpoch": int(expected_epoch)})
                    self._conn.execute(
                        "INSERT INTO hub_leases(resource_type, resource_id, owner_host, owner_session, owner_lead, epoch, acquired_at_ms, expires_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
                        (rtype, rid, host, sess, lead, ts, ts + ttl_ms, ts),
                    )
                else:
                    cur_epoch = int(row["epoch"])
                    is_expired = int(row["expires_at_ms"]) <= ts
                    same_owner = str(row["owner_host"]) == host and str(row["owner_session"]) == sess
                    if expected_epoch is not None and int(expected_epoch) != cur_epoch:
                        raise KernelError(ERROR_LEASE_EXPIRED, f"Lease epoch mismatch for {rtype}:{rid}", details={"resourceType": rtype, "resourceId": rid, "currentEpoch": cur_epoch, "expectedEpoch": int(expected_epoch)})
                    if not is_expired and not same_owner and not force:
                        raise KernelError(ERROR_LEASE_EXPIRED, f"Resource {rtype}:{rid} is held by {row['owner_host']} (epoch {cur_epoch})", details={"resourceType": rtype, "resourceId": rid, "currentEpoch": cur_epoch, "ownerHost": row["owner_host"]})
                    new_epoch = cur_epoch if (same_owner and not is_expired and not force) else (cur_epoch + 1)
                    self._conn.execute(
                        "UPDATE hub_leases SET owner_host = ?, owner_session = ?, owner_lead = ?, epoch = ?, acquired_at_ms = ?, expires_at_ms = ?, updated_at_ms = ? WHERE resource_type = ? AND resource_id = ?",
                        (host, sess, lead, new_epoch, ts, ts + ttl_ms, ts, rtype, rid),
                    )
                updated = self._conn.execute("SELECT * FROM hub_leases WHERE resource_type = ? AND resource_id = ?", (rtype, rid)).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
        return {"ok": True, "lease": self._row_to_lease(updated)}

    def renew_lease(self, body: dict[str, Any]) -> dict[str, Any]:
        rtype = str(body.get("resourceType") or body.get("resource_type") or "").strip().lower()
        rid = str(body.get("resourceId") or body.get("resource_id") or "").strip()
        epoch = body.get("epoch")
        if rtype not in LEASE_RESOURCE_TYPES or not rid or epoch is None:
            raise KernelError(ERROR_INVALID_ARGS, "resourceType, resourceId, and epoch are required")
        ttl_ms = max(1, int(body.get("ttlMs") or body.get("ttl_ms") or DEFAULT_LEASE_TTL_MS))
        owner_host = str(body.get("ownerHost") or body.get("owner_host") or "").strip()
        owner_session = str(body.get("ownerSession") or body.get("owner_session") or "").strip()
        ts = now_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT * FROM hub_leases WHERE resource_type = ? AND resource_id = ?", (rtype, rid)).fetchone()
                if row is None or int(row["epoch"]) != int(epoch) or int(row["expires_at_ms"]) <= ts:
                    cur_ep = int(row["epoch"]) if row else 0
                    raise KernelError(ERROR_LEASE_EXPIRED, f"Cannot renew lease {rtype}:{rid} at epoch {epoch} (current {cur_ep})", details={"resourceType": rtype, "resourceId": rid, "expectedEpoch": int(epoch), "currentEpoch": cur_ep})
                if (owner_host and row["owner_host"] != owner_host) or (owner_session and row["owner_session"] != owner_session):
                    raise KernelError(ERROR_LEASE_EXPIRED, f"Lease owner mismatch for {rtype}:{rid}")
                self._conn.execute("UPDATE hub_leases SET expires_at_ms = ?, updated_at_ms = ? WHERE resource_type = ? AND resource_id = ?", (ts + ttl_ms, ts, rtype, rid))
                updated = self._conn.execute("SELECT * FROM hub_leases WHERE resource_type = ? AND resource_id = ?", (rtype, rid)).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
        return {"ok": True, "lease": self._row_to_lease(updated)}

    def release_lease(self, body: dict[str, Any]) -> dict[str, Any]:
        rtype = str(body.get("resourceType") or body.get("resource_type") or "").strip().lower()
        rid = str(body.get("resourceId") or body.get("resource_id") or "").strip()
        if rtype not in LEASE_RESOURCE_TYPES or not rid:
            raise KernelError(ERROR_INVALID_ARGS, "resourceType and resourceId are required")
        epoch, force, ts = body.get("epoch"), bool(body.get("force", False)), now_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT * FROM hub_leases WHERE resource_type = ? AND resource_id = ?", (rtype, rid)).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return {"ok": True, "released": False}
                cur_ep = int(row["epoch"])
                if not force and epoch is not None and int(epoch) != cur_ep:
                    raise KernelError(ERROR_LEASE_EXPIRED, f"Cannot release lease {rtype}:{rid} with stale epoch {epoch} (current {cur_ep})", details={"resourceType": rtype, "resourceId": rid, "expectedEpoch": int(epoch), "currentEpoch": cur_ep})
                self._conn.execute("UPDATE hub_leases SET expires_at_ms = 0, owner_session = '', updated_at_ms = ? WHERE resource_type = ? AND resource_id = ?", (ts, rtype, rid))
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
        return {"ok": True, "released": True, "epoch": cur_ep}

    def mobile_overview(self) -> dict[str, Any]:
        with self._lock:
            return build_hub_mobile_overview(self._conn)

    def mobile_submit_decision(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            res, broadcast_payload = submit_hub_mobile_decision(self._conn, body)
        if broadcast_payload:
            self._broadcast("mobile_decision", broadcast_payload)
        return res

    def mobile_undo_decision(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            res, broadcast_payload = undo_hub_mobile_decision(self._conn, body)
        if broadcast_payload:
            self._broadcast("mobile_decision", broadcast_payload)
        return res

    def notifications(self, *, include_withdrawn: bool = False, fold: bool = True, limit: int = 100) -> dict[str, Any]:
        with self._lock:
            return list_notifications(self._conn, include_withdrawn=include_withdrawn, fold=fold, limit=limit)


__all__ = [
    "HUB_DB_FILENAME",
    "HUB_PID_FILENAME",
    "HUB_TOKEN_FILENAME",
    "HubStateStore",
    "ensure_hub_token",
    "open_hub_db",
]
