"""Transactional execution runs (`task_runs`), monotonic `Lease(epoch)`, and `outbox_events`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .errors import ERROR_INVALID_ARGS, ERROR_LEASE_EXPIRED, ERROR_NOT_FOUND, KernelError
from .schema import bump_rev, schedule_projection, tx
from .store_comms import get_meta
from .utils import (
    DEFAULT_HARNESS,
    DEFAULT_LEASE_TTL_MS,
    LEASE_RESOURCE_TYPES,
    OUTBOX_DOMAINS,
    RUN_STATUSES,
    jdumps,
    jloads,
    normalize_harness,
    now_ms,
)

__all__ = [
    "acquire_lease",
    "append_outbox_event",
    "check_remaining_teardown_leases",
    "finish_run",
    "get_lease",
    "get_run",
    "heartbeat_run",
    "list_leases",
    "list_outbox_events",
    "list_runs",
    "release_lease",
    "renew_lease",
    "start_run",
    "verify_lease",
]

_FINISH_RUN_STATUSES = frozenset({"succeeded", "failed", "cancelled", "superseded"})


def _resolve_host_id(conn: sqlite3.Connection, host_id: str = "") -> str:
    clean = str(host_id or "").strip()
    if clean:
        return clean
    existing = str(get_meta(conn, "sync.host_id", "") or "").strip()
    return existing or "local"


def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "run_id": row["run_id"],
        "task_id": row["task_id"],
        "lead_name": row["lead_name"],
        "session_id": row["session_id"],
        "host_id": row["host_id"],
        "harness": row["harness"],
        "revision": row["revision"],
        "status": row["status"],
        "started_at_ms": int(row["started_at_ms"]),
        "ended_at_ms": row["ended_at_ms"],
        "last_seen_ms": int(row["last_seen_ms"]),
        "last_activity_ms": int(row["last_activity_ms"]),
        "last_progress_ms": int(row["last_progress_ms"]),
        "next_check_ms": row["next_check_ms"],
        "consecutive_errors": int(row["consecutive_errors"] or 0),
        "last_error": row["last_error"],
        "summary_path": row["summary_path"],
        "created_at_ms": int(row["created_at_ms"]),
        "updated_at_ms": int(row["updated_at_ms"]),
    }


def _row_to_lease(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "resource_type": row["resource_type"],
        "resource_id": row["resource_id"],
        "owner_host": row["owner_host"],
        "owner_session": row["owner_session"],
        "owner_lead": row["owner_lead"],
        "epoch": int(row["epoch"]),
        "acquired_at_ms": int(row["acquired_at_ms"]),
        "expires_at_ms": int(row["expires_at_ms"]),
        "updated_at_ms": int(row["updated_at_ms"]),
    }


def _row_to_outbox(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "seq": int(row["seq"]),
        "event_id": row["event_id"],
        "host_id": row["host_id"],
        "domain": row["domain"],
        "entity_type": row["entity_type"],
        "entity_id": row["entity_id"],
        "op": row["op"],
        "epoch": int(row["epoch"] or 0),
        "expected_revision": row["expected_revision"],
        "payload": jloads(row["payload_json"], {}),
        "created_at_ms": int(row["created_at_ms"]),
        "synced_at_ms": row["synced_at_ms"],
    }


def append_outbox_event(
    conn: sqlite3.Connection,
    *,
    entity_type: str,
    entity_id: str,
    op: str,
    payload: dict[str, Any] | None = None,
    domain: str = "metadata_only",
    epoch: int = 0,
    expected_revision: str = "",
    host_id: str = "",
    event_id: str | None = None,
    created_at_ms: int | None = None,
) -> dict[str, Any]:
    """Append a durable transactional outbox event inside the caller's write transaction."""
    clean_domain = str(domain or "metadata_only").strip().lower()
    if clean_domain not in OUTBOX_DOMAINS:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid outbox domain: {domain!r}")
    clean_type = str(entity_type or "").strip()
    clean_id = str(entity_id or "").strip()
    clean_op = str(op or "").strip()
    if not clean_type or not clean_id or not clean_op:
        raise KernelError(ERROR_INVALID_ARGS, "Outbox event requires entity_type, entity_id, and op")
    ts = now_ms() if created_at_ms is None else int(created_at_ms)
    eid = str(event_id or "").strip() or f"obx-{ts}-{uuid.uuid4().hex[:10]}"
    eff_host = _resolve_host_id(conn, host_id)
    with tx(conn):
        cur = conn.execute(
            """
            INSERT INTO outbox_events (
                event_id, host_id, domain, entity_type, entity_id, op,
                epoch, expected_revision, payload_json, created_at_ms, synced_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                eid,
                eff_host,
                clean_domain,
                clean_type,
                clean_id,
                clean_op,
                int(epoch),
                str(expected_revision or "").strip(),
                jdumps(payload or {}),
                ts,
            ),
        )
        row = conn.execute("SELECT * FROM outbox_events WHERE seq = ?", (cur.lastrowid,)).fetchone()
    return _row_to_outbox(row)


def list_outbox_events(
    conn: sqlite3.Connection,
    *,
    unsynced_only: bool = False,
    domain: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if unsynced_only:
        clauses.append("synced_at_ms IS NULL")
    if domain:
        clauses.append("domain = ?")
        params.append(str(domain).strip().lower())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(int(limit), 1000))
    rows = conn.execute(
        f"SELECT * FROM outbox_events {where} ORDER BY seq ASC LIMIT ?",
        [*params, safe_limit],
    ).fetchall()
    return [_row_to_outbox(r) for r in rows]


def start_run(
    conn: sqlite3.Connection,
    home: str | Path,
    task_id: str,
    *,
    lead_name: str | None = None,
    session_id: str = "",
    host_id: str = "",
    harness: str = DEFAULT_HARNESS,
    revision: str = "",
    summary_path: str = "",
    next_check_ms: int | None = None,
    run_id: str | None = None,
    now_ms_val: int | None = None,
    project: bool = True,
) -> dict[str, Any]:
    """Start a new execution `Run` for `task_id`, superseding any prior running run."""
    tid = str(task_id or "").strip()
    if not tid:
        raise KernelError(ERROR_INVALID_ARGS, "task_id must not be empty")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    rid = str(run_id or "").strip() or f"run-{uuid.uuid4().hex[:10]}"
    norm_harness = normalize_harness(harness, home=home)
    with tx(conn):
        task_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        if task_row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Task not found: {tid}")
        eff_lead = str(lead_name or task_row["lead_name"]).strip()
        eff_host = _resolve_host_id(conn, host_id)
        eff_rev = str(revision or "").strip() or str(task_row["revision"] or "")
        eff_summary = str(summary_path or "").strip() or str(task_row["summary_path"] or "")

        prev_run = conn.execute(
            "SELECT status, consecutive_errors FROM task_runs WHERE task_id = ? "
            "ORDER BY started_at_ms DESC, run_id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        inherited_errors = (
            int(prev_run["consecutive_errors"] or 0)
            if prev_run is not None and str(prev_run["status"] or "") == "failed"
            else 0
        )

        conn.execute(
            "UPDATE task_runs SET status = 'superseded', ended_at_ms = COALESCE(ended_at_ms, ?), "
            "updated_at_ms = ? WHERE task_id = ? AND status = 'running'",
            (ts, ts, tid),
        )
        conn.execute(
            """
            INSERT INTO task_runs (
                run_id, task_id, lead_name, session_id, host_id, harness, revision, status,
                started_at_ms, ended_at_ms, last_seen_ms, last_activity_ms, last_progress_ms,
                next_check_ms, consecutive_errors, last_error, summary_path, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, NULL, ?, ?, ?, ?, ?, '', ?, ?, ?)
            """,
            (
                rid, tid, eff_lead, str(session_id or "").strip(), eff_host, norm_harness, eff_rev,
                ts, ts, ts, ts, next_check_ms, inherited_errors, eff_summary, ts, ts,
            ),
        )
        conn.execute(
            """
            UPDATE tasks
            SET state = CASE WHEN state IN ('', 'planned', 'waiting') THEN 'working' ELSE state END,
                status = CASE WHEN state IN ('', 'planned', 'waiting', 'working', 'needs_you') THEN 'active' ELSE status END,
                queued = CASE WHEN state IN ('', 'planned', 'waiting') THEN 0 ELSE queued END,
                lifecycle_state = CASE WHEN state IN ('', 'planned', 'waiting', 'working') THEN 'running' ELSE lifecycle_state END,
                version = version + 1, current_run_id = ?,
                revision = CASE WHEN ? != '' THEN ? ELSE revision END,
                started_at_ms = ?, started_source = 'run', updated_at_ms = ?
            WHERE id = ?
            """,
            (rid, eff_rev, eff_rev, ts, ts, tid),
        )
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, eff_lead))
        append_outbox_event(
            conn,
            entity_type="run",
            entity_id=rid,
            op="started",
            payload={"taskId": tid, "leadName": eff_lead, "harness": norm_harness, "revision": eff_rev},
            expected_revision=eff_rev,
            host_id=eff_host,
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, eff_lead)
        row = conn.execute("SELECT * FROM task_runs WHERE run_id = ?", (rid,)).fetchone()
    return _row_to_run(row)


def heartbeat_run(
    conn: sqlite3.Connection,
    home: str | Path,
    run_id: str,
    *,
    seen: bool = True,
    activity: bool = False,
    progress: bool = False,
    error: str | None = None,
    clear_errors: bool = False,
    next_check_ms: int | None = None,
    revision: str | None = None,
    summary_path: str | None = None,
    now_ms_val: int | None = None,
) -> dict[str, Any] | None:
    """Record live execution observation timestamps and error counters for a `Run`."""
    rid = str(run_id or "").strip()
    if not rid:
        return None
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute("SELECT * FROM task_runs WHERE run_id = ?", (rid,)).fetchone()
        if row is None:
            return None
        sets = ["updated_at_ms = ?"]
        vals: list[Any] = [ts]
        if seen or activity or progress:
            sets.append("last_seen_ms = ?")
            vals.append(ts)
        if activity or progress:
            sets.append("last_activity_ms = ?")
            vals.append(ts)
        if progress:
            sets.append("last_progress_ms = ?")
            vals.append(ts)
        if error is not None:
            sets.append("consecutive_errors = consecutive_errors + 1")
            sets.append("last_error = ?")
            vals.append(str(error)[:1000])
        elif clear_errors or progress:
            sets.append("consecutive_errors = 0")
            sets.append("last_error = ''")
        if next_check_ms is not None:
            sets.append("next_check_ms = ?")
            vals.append(int(next_check_ms))
        if revision is not None:
            sets.append("revision = ?")
            vals.append(str(revision).strip())
        if summary_path is not None:
            sets.append("summary_path = ?")
            vals.append(str(summary_path).strip())
        vals.append(rid)
        conn.execute(f"UPDATE task_runs SET {', '.join(sets)} WHERE run_id = ?", vals)
        bump_rev(conn, home)
        updated = conn.execute("SELECT * FROM task_runs WHERE run_id = ?", (rid,)).fetchone()
    return _row_to_run(updated)


def finish_run(
    conn: sqlite3.Connection,
    home: str | Path,
    run_id: str,
    *,
    status: str = "succeeded",
    error: str = "",
    summary_path: str | None = None,
    revision: str | None = None,
    now_ms_val: int | None = None,
    project: bool = True,
) -> dict[str, Any] | None:
    """Finish a `Run` without clobbering parent task state (task remains `working`; failures live on `task_runs`)."""
    rid = str(run_id or "").strip()
    clean_status = str(status or "succeeded").strip().lower()
    if clean_status not in _FINISH_RUN_STATUSES:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid finish_run status: {status!r}")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute("SELECT * FROM task_runs WHERE run_id = ?", (rid,)).fetchone()
        if row is None:
            return None
        next_summary = str(summary_path).strip() if summary_path is not None else str(row["summary_path"] or "")
        next_rev = str(revision).strip() if revision is not None else str(row["revision"] or "")
        cur_err_count = int(row["consecutive_errors"] or 0)
        had_run_error = bool(str(row["last_error"] or "").strip())
        if clean_status == "succeeded":
            next_err_count = 0
            next_last_err = ""
        elif clean_status == "failed":
            next_err_count = cur_err_count if had_run_error else (cur_err_count + 1)
            next_last_err = str(error or "")[:1000] or str(row["last_error"] or "")[:1000]
        else:
            next_err_count = cur_err_count
            next_last_err = str(error or "")[:1000]
        conn.execute(
            """
            UPDATE task_runs
            SET status = ?, ended_at_ms = ?, last_seen_ms = ?, last_activity_ms = ?,
                consecutive_errors = ?, last_error = ?, summary_path = ?, revision = ?, updated_at_ms = ?
            WHERE run_id = ?
            """,
            (clean_status, ts, ts, ts, next_err_count, next_last_err, next_summary, next_rev, ts, rid),
        )
        task_row = conn.execute("SELECT status, state FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
        if task_row is not None and task_row["status"] == "active":
            conn.execute(
                """
                UPDATE tasks
                SET state = CASE WHEN COALESCE(state, '') = '' THEN 'working' ELSE state END,
                    lifecycle_state = CASE WHEN COALESCE(state, 'working') IN ('', 'working') THEN 'running' ELSE lifecycle_state END,
                    version = version + 1,
                    summary_path = CASE WHEN ? != '' THEN ? ELSE summary_path END,
                    revision = CASE WHEN ? != '' THEN ? ELSE revision END,
                    updated_at_ms = ?
                WHERE id = ?
                """,
                (next_summary, next_summary, next_rev, next_rev, ts, row["task_id"]),
            )
        append_outbox_event(
            conn,
            entity_type="run",
            entity_id=rid,
            op=f"finished:{clean_status}",
            payload={"taskId": row["task_id"], "status": clean_status, "error": str(error or "")[:300]},
            expected_revision=next_rev,
            host_id=str(row["host_id"] or ""),
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        if project:
            schedule_projection(conn, home, str(row["lead_name"]))
        updated = conn.execute("SELECT * FROM task_runs WHERE run_id = ?", (rid,)).fetchone()
    return _row_to_run(updated)


def get_run(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM task_runs WHERE run_id = ?", (str(run_id or "").strip(),)).fetchone()
    return _row_to_run(row) if row is not None else None


def list_runs(
    conn: sqlite3.Connection,
    *,
    task_id: str | None = None,
    lead_name: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if task_id:
        clauses.append("task_id = ?")
        params.append(str(task_id).strip())
    if lead_name:
        clauses.append("lead_name = ?")
        params.append(str(lead_name).strip())
    if status:
        clean_st = str(status).strip().lower()
        if clean_st not in RUN_STATUSES:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid run status filter: {status!r}")
        clauses.append("status = ?")
        params.append(clean_st)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(int(limit), 500))
    rows = conn.execute(
        f"SELECT * FROM task_runs {where} ORDER BY started_at_ms DESC, run_id DESC LIMIT ?",
        [*params, safe_limit],
    ).fetchall()
    return [_row_to_run(r) for r in rows]


def _validate_lease_target(resource_type: str, resource_id: str) -> tuple[str, str]:
    rtype = str(resource_type or "").strip().lower()
    rid = str(resource_id or "").strip()
    if rtype not in LEASE_RESOURCE_TYPES:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid lease resource_type: {resource_type!r}")
    if not rid:
        raise KernelError(ERROR_INVALID_ARGS, "lease resource_id must not be empty")
    return rtype, rid


def get_lease(conn: sqlite3.Connection, resource_type: str, resource_id: str) -> dict[str, Any] | None:
    rtype, rid = _validate_lease_target(resource_type, resource_id)
    row = conn.execute(
        "SELECT * FROM leases WHERE resource_type = ? AND resource_id = ?",
        (rtype, rid),
    ).fetchone()
    return _row_to_lease(row) if row is not None else None


def acquire_lease(
    conn: sqlite3.Connection,
    home: str | Path,
    resource_type: str,
    resource_id: str,
    *,
    owner_host: str = "",
    owner_session: str = "",
    owner_lead: str = "",
    ttl_ms: int = DEFAULT_LEASE_TTL_MS,
    expected_epoch: int | None = None,
    force: bool = False,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Acquire or take over an exclusive lease with strictly monotonic `epoch`."""
    rtype, rid = _validate_lease_target(resource_type, resource_id)
    eff_ttl = max(1, int(ttl_ms))
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    sess = str(owner_session or "").strip()
    lead = str(owner_lead or "").strip()

    with tx(conn):
        host = _resolve_host_id(conn, owner_host)
        row = conn.execute(
            "SELECT * FROM leases WHERE resource_type = ? AND resource_id = ?",
            (rtype, rid),
        ).fetchone()
        if row is None:
            if expected_epoch is not None and int(expected_epoch) != 0:
                raise KernelError(
                    ERROR_LEASE_EXPIRED,
                    f"Lease {rtype}:{rid} does not exist (expected epoch {expected_epoch})",
                    details={"resourceType": rtype, "resourceId": rid, "expectedEpoch": int(expected_epoch), "currentEpoch": 0},
                )
            new_epoch = 1
            conn.execute(
                """
                INSERT INTO leases (
                    resource_type, resource_id, owner_host, owner_session, owner_lead,
                    epoch, acquired_at_ms, expires_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (rtype, rid, host, sess, lead, new_epoch, ts, ts + eff_ttl, ts),
            )
        else:
            cur_epoch = int(row["epoch"])
            is_expired = int(row["expires_at_ms"]) <= ts
            same_owner = (
                str(row["owner_host"]) == host
                and str(row["owner_session"]) == sess
                and (not lead or str(row["owner_lead"]) == lead)
            )
            if expected_epoch is not None and int(expected_epoch) != cur_epoch:
                raise KernelError(
                    ERROR_LEASE_EXPIRED,
                    f"Lease epoch mismatch for {rtype}:{rid}: expected {expected_epoch}, current {cur_epoch}",
                    details={"resourceType": rtype, "resourceId": rid, "expectedEpoch": int(expected_epoch), "currentEpoch": cur_epoch},
                )
            if not is_expired and not same_owner and not force:
                raise KernelError(
                    ERROR_LEASE_EXPIRED,
                    f"Resource {rtype}:{rid} is currently leased by {row['owner_host']}/{row['owner_session']} (epoch {cur_epoch})",
                    details={
                        "resourceType": rtype,
                        "resourceId": rid,
                        "currentEpoch": cur_epoch,
                        "ownerHost": row["owner_host"],
                        "ownerSession": row["owner_session"],
                        "expiresAtMs": int(row["expires_at_ms"]),
                    },
                )
            # Every takeover, expired re-acquire, or forced re-acquire monotonically bumps epoch.
            new_epoch = cur_epoch if (same_owner and not is_expired and not force) else (cur_epoch + 1)
            conn.execute(
                """
                UPDATE leases
                SET owner_host = ?, owner_session = ?, owner_lead = ?,
                    epoch = ?, acquired_at_ms = ?, expires_at_ms = ?, updated_at_ms = ?
                WHERE resource_type = ? AND resource_id = ?
                """,
                (host, sess, lead, new_epoch, ts, ts + eff_ttl, ts, rtype, rid),
            )
        append_outbox_event(
            conn,
            entity_type="lease",
            entity_id=f"{rtype}:{rid}",
            op="acquired",
            epoch=new_epoch,
            host_id=host,
            payload={"ownerSession": sess, "ownerLead": lead, "expiresAtMs": ts + eff_ttl},
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        updated = conn.execute(
            "SELECT * FROM leases WHERE resource_type = ? AND resource_id = ?",
            (rtype, rid),
        ).fetchone()
    return _row_to_lease(updated)


def verify_lease(
    conn: sqlite3.Connection,
    resource_type: str,
    resource_id: str,
    *,
    epoch: int,
    owner_session: str | None = None,
    owner_host: str | None = None,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Verify that `(resource_type, resource_id)` is actively leased at exact `epoch`."""
    rtype, rid = _validate_lease_target(resource_type, resource_id)
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    row = conn.execute(
        "SELECT * FROM leases WHERE resource_type = ? AND resource_id = ?",
        (rtype, rid),
    ).fetchone()
    if row is None:
        raise KernelError(
            ERROR_LEASE_EXPIRED,
            f"No active lease for {rtype}:{rid}",
            details={"resourceType": rtype, "resourceId": rid, "expectedEpoch": int(epoch), "currentEpoch": 0},
        )
    cur_epoch = int(row["epoch"])
    if cur_epoch != int(epoch):
        raise KernelError(
            ERROR_LEASE_EXPIRED,
            f"Stale lease epoch for {rtype}:{rid}: caller epoch {epoch} != current epoch {cur_epoch}",
            details={"resourceType": rtype, "resourceId": rid, "expectedEpoch": int(epoch), "currentEpoch": cur_epoch},
        )
    if int(row["expires_at_ms"]) <= ts:
        raise KernelError(
            ERROR_LEASE_EXPIRED,
            f"Lease expired for {rtype}:{rid} (epoch {cur_epoch})",
            details={"resourceType": rtype, "resourceId": rid, "currentEpoch": cur_epoch, "expiresAtMs": int(row["expires_at_ms"])},
        )
    if owner_session is not None and str(owner_session).strip() and row["owner_session"] != str(owner_session).strip():
        raise KernelError(
            ERROR_LEASE_EXPIRED,
            f"Lease owner_session mismatch for {rtype}:{rid}",
            details={"resourceType": rtype, "resourceId": rid, "currentEpoch": cur_epoch},
        )
    if owner_host is not None and str(owner_host).strip() and row["owner_host"] != str(owner_host).strip():
        raise KernelError(
            ERROR_LEASE_EXPIRED,
            f"Lease owner_host mismatch for {rtype}:{rid}",
            details={"resourceType": rtype, "resourceId": rid, "currentEpoch": cur_epoch},
        )
    return _row_to_lease(row)


def renew_lease(
    conn: sqlite3.Connection,
    home: str | Path,
    resource_type: str,
    resource_id: str,
    *,
    epoch: int,
    owner_session: str | None = None,
    owner_host: str | None = None,
    ttl_ms: int = DEFAULT_LEASE_TTL_MS,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Extend lease expiry if and only if caller holds the current unexpired `epoch`."""
    rtype, rid = _validate_lease_target(resource_type, resource_id)
    eff_ttl = max(1, int(ttl_ms))
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        verify_lease(
            conn,
            rtype,
            rid,
            epoch=int(epoch),
            owner_session=owner_session,
            owner_host=owner_host,
            now_ms_val=ts,
        )
        conn.execute(
            "UPDATE leases SET expires_at_ms = ?, updated_at_ms = ? WHERE resource_type = ? AND resource_id = ?",
            (ts + eff_ttl, ts, rtype, rid),
        )
        bump_rev(conn, home)
        updated = conn.execute(
            "SELECT * FROM leases WHERE resource_type = ? AND resource_id = ?",
            (rtype, rid),
        ).fetchone()
    return _row_to_lease(updated)


def release_lease(
    conn: sqlite3.Connection,
    home: str | Path,
    resource_type: str,
    resource_id: str,
    *,
    epoch: int | None = None,
    owner_session: str | None = None,
    force: bool = False,
    now_ms_val: int | None = None,
) -> bool:
    """Release an active lease while preserving the row's high-water `epoch` counter."""
    rtype, rid = _validate_lease_target(resource_type, resource_id)
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute(
            "SELECT * FROM leases WHERE resource_type = ? AND resource_id = ?",
            (rtype, rid),
        ).fetchone()
        if row is None:
            return False
        cur_epoch = int(row["epoch"])
        if not force:
            if epoch is not None and cur_epoch != int(epoch):
                raise KernelError(
                    ERROR_LEASE_EXPIRED,
                    f"Cannot release lease {rtype}:{rid} with stale epoch {epoch} (current {cur_epoch})",
                    details={"resourceType": rtype, "resourceId": rid, "expectedEpoch": int(epoch), "currentEpoch": cur_epoch},
                )
            if owner_session and row["owner_session"] and row["owner_session"] != str(owner_session).strip():
                raise KernelError(
                    ERROR_LEASE_EXPIRED,
                    f"Cannot release lease {rtype}:{rid} owned by {row['owner_session']}",
                    details={"resourceType": rtype, "resourceId": rid, "currentEpoch": cur_epoch},
                )
        conn.execute(
            "UPDATE leases SET expires_at_ms = 0, owner_session = '', updated_at_ms = ? "
            "WHERE resource_type = ? AND resource_id = ?",
            (ts, rtype, rid),
        )
        append_outbox_event(
            conn,
            entity_type="lease",
            entity_id=f"{rtype}:{rid}",
            op="released",
            epoch=cur_epoch,
            host_id=str(row["owner_host"] or ""),
            created_at_ms=ts,
        )
        bump_rev(conn, home)
        return True


def list_leases(
    conn: sqlite3.Connection,
    *,
    resource_type: str | None = None,
    owner_lead: str | None = None,
    active_only: bool = True,
    now_ms_val: int | None = None,
) -> list[dict[str, Any]]:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    clauses: list[str] = []
    params: list[Any] = []
    if resource_type:
        rtype = str(resource_type).strip().lower()
        if rtype not in LEASE_RESOURCE_TYPES:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid resource_type filter: {resource_type!r}")
        clauses.append("resource_type = ?")
        params.append(rtype)
    if owner_lead:
        clauses.append("owner_lead = ?")
        params.append(str(owner_lead).strip())
    if active_only:
        clauses.append("expires_at_ms > ?")
        params.append(ts)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM leases {where} ORDER BY resource_type ASC, resource_id ASC",
        params,
    ).fetchall()
    return [_row_to_lease(r) for r in rows]


def check_remaining_teardown_leases(
    conn: sqlite3.Connection,
    lead_name: str,
    *,
    now_ms_val: int | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Return active `device`/`worktree` leases still held by `lead_name` plus a concise warning."""
    clean_lead = str(lead_name or "").strip()
    if not clean_lead:
        return [], ""
    try:
        active = list_leases(conn, owner_lead=clean_lead, active_only=True, now_ms_val=now_ms_val)
    except sqlite3.OperationalError:
        return [], ""
    remaining = [ls for ls in active if ls["resource_type"] in ("device", "worktree")]
    if not remaining:
        return [], ""
    items_desc = "、".join(
        f"{ls['resource_type']}:{ls['resource_id']} (epoch={ls['epoch']})" for ls in remaining
    )
    warning = (
        f"实例 {clean_lead} 仍有 {len(remaining)} 个未释放的 device/worktree 租约：{items_desc}，"
        "请及时执行 `core/cli.py lease release` 或对应设备释放流程。"
    )
    return remaining, warning
