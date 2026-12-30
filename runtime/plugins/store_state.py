"""Plugin UI state TTL/slot queries, event cursors, and fail_closed-safe circuit breaker.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from core.schema import tx
from core.utils import jdumps, jloads, now_ms

CIRCUIT_FAILURE_THRESHOLD = 3
CIRCUIT_BASE_COOLDOWN_MS = 10 * 60 * 1000  # 10 minutes
CIRCUIT_MAX_COOLDOWN_MS = 60 * 60 * 1000  # 60 minutes


# ---- plugin_ui_state (TTL cleanup & read-only slot query) ----

def put_plugin_ui_state(
    conn: sqlite3.Connection,
    plugin_id: str,
    slot_id: str,
    card_id: str,
    *,
    kind: str,
    title: str,
    fallback_text: str = "",
    payload: dict[str, Any] | None = None,
    severity: str = "info",
    schema_version: int = 1,
    ttl_sec: int | None = None,
    expires_at_ms: int | None = None,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("plugin_ui_state.title 不能为空")
    clean_fallback = str(fallback_text or "").strip() or clean_title
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    exp = expires_at_ms if expires_at_ms is not None else (ts + int(ttl_sec) * 1000 if ttl_sec is not None else None)
    with tx(conn):
        conn.execute(
            """
            INSERT INTO plugin_ui_state(
                plugin_id, slot_id, card_id, schema_version, kind, title,
                fallback_text, payload_json, severity, updated_at_ms, expires_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(plugin_id, slot_id, card_id) DO UPDATE SET
                schema_version = excluded.schema_version, kind = excluded.kind,
                title = excluded.title, fallback_text = excluded.fallback_text,
                payload_json = excluded.payload_json, severity = excluded.severity,
                updated_at_ms = excluded.updated_at_ms, expires_at_ms = excluded.expires_at_ms
            """,
            (
                plugin_id, slot_id, card_id, int(schema_version), kind, clean_title,
                clean_fallback, jdumps(payload or {}), severity, ts, exp,
            ),
        )
    return {
        "plugin_id": plugin_id, "slot_id": slot_id, "card_id": card_id,
        "schema_version": int(schema_version), "kind": kind, "title": clean_title,
        "fallback_text": clean_fallback, "payload": payload or {},
        "severity": severity, "updated_at_ms": ts, "expires_at_ms": exp,
    }


def query_ui_state_by_slot(
    conn: sqlite3.Connection,
    slot_id: str | None = None,
    *,
    plugin_id: str | None = None,
    only_enabled: bool = False,
    now_ms_val: int | None = None,
) -> list[dict[str, Any]]:
    """Pure read-only SQL query for active (non-expired) UI slot items."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    clauses = ["(u.expires_at_ms IS NULL OR u.expires_at_ms > ?)"]
    params: list[Any] = [ref_ms]
    join_sql = ""
    if only_enabled:
        join_sql = "JOIN plugins p ON p.id = u.plugin_id"
        clauses.append("p.status IN ('enabled', 'enabled_degraded')")
    if slot_id:
        clauses.append("u.slot_id = ?")
        params.append(slot_id)
    if plugin_id:
        clauses.append("u.plugin_id = ?")
        params.append(plugin_id)
    rows = conn.execute(
        f"SELECT u.* FROM plugin_ui_state u {join_sql} "
        f"WHERE {' AND '.join(clauses)} ORDER BY u.slot_id, u.updated_at_ms DESC, u.card_id",
        params,
    ).fetchall()
    return [
        {
            "plugin_id": r["plugin_id"], "slot_id": r["slot_id"], "card_id": r["card_id"],
            "schema_version": int(r["schema_version"]), "kind": r["kind"],
            "title": r["title"], "fallback_text": r["fallback_text"],
            "payload": jloads(r["payload_json"], {}), "severity": r["severity"],
            "updated_at_ms": int(r["updated_at_ms"]), "expires_at_ms": r["expires_at_ms"],
        }
        for r in rows
    ]


def purge_expired_ui_state(conn: sqlite3.Connection, *, now_ms_val: int | None = None) -> int:
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        return conn.execute(
            "DELETE FROM plugin_ui_state WHERE expires_at_ms IS NOT NULL AND expires_at_ms <= ?",
            (ref_ms,),
        ).rowcount


def clear_plugin_ui_state(conn: sqlite3.Connection, plugin_id: str) -> int:
    with tx(conn):
        return conn.execute("DELETE FROM plugin_ui_state WHERE plugin_id = ?", (plugin_id,)).rowcount


# ---- plugin_cursors ----

def get_plugin_cursor(conn: sqlite3.Connection, plugin_id: str, stream_name: str) -> str | None:
    row = conn.execute(
        "SELECT cursor_value FROM plugin_cursors WHERE plugin_id = ? AND stream_name = ?",
        (plugin_id, stream_name),
    ).fetchone()
    return str(row["cursor_value"]) if row else None


def set_plugin_cursor(
    conn: sqlite3.Connection,
    plugin_id: str,
    stream_name: str,
    cursor_value: str,
    *,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        conn.execute(
            """
            INSERT INTO plugin_cursors(plugin_id, stream_name, cursor_value, updated_at_ms)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(plugin_id, stream_name) DO UPDATE SET
                cursor_value = excluded.cursor_value, updated_at_ms = excluded.updated_at_ms
            """,
            (plugin_id, stream_name, str(cursor_value), ts),
        )
    return {"plugin_id": plugin_id, "stream_name": stream_name, "cursor_value": str(cursor_value), "updated_at_ms": ts}


def list_plugin_cursors(conn: sqlite3.Connection, plugin_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM plugin_cursors WHERE plugin_id = ? ORDER BY stream_name",
        (plugin_id,),
    ).fetchall()
    return [
        {
            "plugin_id": r["plugin_id"], "stream_name": r["stream_name"],
            "cursor_value": r["cursor_value"], "updated_at_ms": int(r["updated_at_ms"]),
        }
        for r in rows
    ]


# ---- Circuit breaker (IRON RULE: fail_closed NEVER auto-trips) ----

def is_plugin_circuit_open(record: dict[str, Any], *, now_ms_val: int | None = None) -> bool:
    if record.get("failure_policy") == "fail_closed" or record.get("status") != "tripped":
        return False
    until = record.get("tripped_until_ms")
    if until is None:
        return False
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    return ref_ms < int(until)


def record_plugin_failure(
    conn: sqlite3.Connection,
    plugin_id: str,
    error_msg: str,
    *,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Record failure; trip `fail_open` at 3 errors (10m..60m backoff); NEVER trip `fail_closed`."""
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    clean_err = str(error_msg or "").strip()[:1000]
    with tx(conn):
        row = conn.execute(
            "SELECT failure_policy, consecutive_failures, trip_count, tripped_until_ms, status FROM plugins WHERE id = ?",
            (plugin_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"未找到插件记录：{plugin_id}")
        failures = int(row["consecutive_failures"]) + 1
        policy = str(row["failure_policy"])
        if policy == "fail_closed":
            conn.execute(
                "UPDATE plugins SET consecutive_failures = ?, last_error = ?, "
                "tripped_until_ms = NULL, updated_at_ms = ? WHERE id = ?",
                (failures, clean_err, ts, plugin_id),
            )
            return {
                "plugin_id": plugin_id, "failure_policy": "fail_closed",
                "consecutive_failures": failures, "tripped": False,
                "tripped_until_ms": None, "status": row["status"],
                "hint": (
                    f"安全闸门插件 {plugin_id} 执行异常，已按 fail_closed 策略拒绝放行（永不自动熔断绕过）；"
                    f"如需排查或临时停用，请运行：python3 runtime/cli.py plugin disable {plugin_id}"
                ),
            }

        trip_count = int(row["trip_count"])
        tripped = False
        tripped_until = row["tripped_until_ms"]
        next_status = str(row["status"])
        cooldown_ms = 0
        if failures >= CIRCUIT_FAILURE_THRESHOLD:
            trip_count += 1
            cooldown_ms = min(CIRCUIT_BASE_COOLDOWN_MS * (2 ** (trip_count - 1)), CIRCUIT_MAX_COOLDOWN_MS)
            tripped_until = ts + cooldown_ms
            next_status = "tripped"
            tripped = True
        conn.execute(
            "UPDATE plugins SET consecutive_failures = ?, trip_count = ?, tripped_until_ms = ?, "
            "status = ?, last_error = ?, updated_at_ms = ? WHERE id = ?",
            (failures, trip_count, tripped_until, next_status, clean_err, ts, plugin_id),
        )
        return {
            "plugin_id": plugin_id, "failure_policy": "fail_open",
            "consecutive_failures": failures, "trip_count": trip_count,
            "tripped": tripped, "tripped_until_ms": tripped_until,
            "cooldown_ms": cooldown_ms, "status": next_status,
        }


def record_plugin_success(
    conn: sqlite3.Connection,
    plugin_id: str,
    *,
    restored_status: str = "enabled",
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute("SELECT status FROM plugins WHERE id = ?", (plugin_id,)).fetchone()
        if row is None:
            raise KeyError(f"未找到插件记录：{plugin_id}")
        next_status = restored_status if row["status"] == "tripped" else str(row["status"])
        conn.execute(
            "UPDATE plugins SET consecutive_failures = 0, trip_count = 0, tripped_until_ms = NULL, "
            "last_error = '', status = ?, updated_at_ms = ? WHERE id = ?",
            (next_status, ts, plugin_id),
        )
    return {"plugin_id": plugin_id, "status": next_status, "consecutive_failures": 0, "tripped_until_ms": None}


__all__ = [
    "CIRCUIT_BASE_COOLDOWN_MS", "CIRCUIT_FAILURE_THRESHOLD", "CIRCUIT_MAX_COOLDOWN_MS",
    "clear_plugin_ui_state", "get_plugin_cursor", "is_plugin_circuit_open",
    "list_plugin_cursors", "purge_expired_ui_state", "put_plugin_ui_state",
    "query_ui_state_by_slot", "record_plugin_failure", "record_plugin_success",
    "set_plugin_cursor",
]
