"""Atomic SQLite storage for `plugins` registry rows, `plugin_kv` quotas, and table purge.

Re-exports UI state, cursor, and circuit breaker helpers from `store_state.py`.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from core.schema import tx
from core.utils import jdumps, jloads, now_ms

from .store_state import (
    CIRCUIT_BASE_COOLDOWN_MS, CIRCUIT_FAILURE_THRESHOLD, CIRCUIT_MAX_COOLDOWN_MS,
    clear_plugin_ui_state, get_plugin_cursor, is_plugin_circuit_open,
    list_plugin_cursors, purge_expired_ui_state, put_plugin_ui_state,
    query_ui_state_by_slot, record_plugin_failure, record_plugin_success,
    set_plugin_cursor,
)

MAX_KV_VALUE_BYTES = 64 * 1024  # 64 KiB per single KV entry
MAX_KV_PLUGIN_BYTES = 4 * 1024 * 1024  # 4 MiB total KV storage per plugin


class PluginQuotaError(ValueError):
    """Raised when a plugin exceeds `plugin_kv` single-value or total storage quotas."""


def _row_to_plugin(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row["id"], "version": row["version"], "source_layer": row["source_layer"],
        "root_path": row["root_path"], "manifest": jloads(row["manifest_json"], {}),
        "config": jloads(row["config_json"], {}),
        "pre_tool_filter": jloads(row["pre_tool_filter_json"], {}),
        "failure_policy": row["failure_policy"], "sha256": row["sha256"],
        "trusted_sha256": row["trusted_sha256"],
        "data_schema_version": int(row["data_schema_version"]),
        "status": row["status"],
        "permissions_approved": jloads(row["permissions_approved_json"], {}),
        "diagnostics": jloads(row["diagnostics_json"], []),
        "consecutive_failures": int(row["consecutive_failures"]),
        "trip_count": int(row["trip_count"]), "tripped_until_ms": row["tripped_until_ms"],
        "last_error": row["last_error"], "installed_at_ms": int(row["installed_at_ms"]),
        "updated_at_ms": int(row["updated_at_ms"]),
    }


def get_plugin_record(conn: sqlite3.Connection, plugin_id: str) -> dict[str, Any] | None:
    return _row_to_plugin(conn.execute("SELECT * FROM plugins WHERE id = ?", (plugin_id,)).fetchone())


def list_plugin_records(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    source_layer: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if source_layer:
        clauses.append("source_layer = ?")
        params.append(source_layer)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM plugins {where} ORDER BY source_layer, id", params).fetchall()
    return [item for item in (_row_to_plugin(r) for r in rows) if item is not None]


def upsert_plugin_record(conn: sqlite3.Connection, record: dict[str, Any]) -> dict[str, Any]:
    ts = int(record.get("updated_at_ms") or now_ms())
    installed_at = int(record.get("installed_at_ms") or ts)
    with tx(conn):
        conn.execute(
            """
            INSERT INTO plugins(
                id, version, source_layer, root_path, manifest_json, config_json,
                pre_tool_filter_json, failure_policy, sha256, trusted_sha256,
                data_schema_version, status, permissions_approved_json, diagnostics_json,
                consecutive_failures, trip_count, tripped_until_ms, last_error,
                installed_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                version = excluded.version, source_layer = excluded.source_layer,
                root_path = excluded.root_path, manifest_json = excluded.manifest_json,
                config_json = excluded.config_json,
                pre_tool_filter_json = excluded.pre_tool_filter_json,
                failure_policy = excluded.failure_policy, sha256 = excluded.sha256,
                trusted_sha256 = excluded.trusted_sha256,
                data_schema_version = excluded.data_schema_version, status = excluded.status,
                permissions_approved_json = excluded.permissions_approved_json,
                diagnostics_json = excluded.diagnostics_json,
                consecutive_failures = excluded.consecutive_failures,
                trip_count = excluded.trip_count, tripped_until_ms = excluded.tripped_until_ms,
                last_error = excluded.last_error, updated_at_ms = excluded.updated_at_ms
            """,
            (
                record["id"], record["version"], record["source_layer"], record["root_path"],
                jdumps(record.get("manifest", {})), jdumps(record.get("config", {})),
                jdumps(record.get("pre_tool_filter", {})), record.get("failure_policy", "fail_open"),
                record.get("sha256", ""), record.get("trusted_sha256", ""),
                int(record.get("data_schema_version", 1)), record["status"],
                jdumps(record.get("permissions_approved", {})), jdumps(record.get("diagnostics", [])),
                int(record.get("consecutive_failures", 0)), int(record.get("trip_count", 0)),
                record.get("tripped_until_ms"), str(record.get("last_error", "")),
                installed_at, ts,
            ),
        )
    out = get_plugin_record(conn, record["id"])
    assert out is not None
    return out


def delete_plugin_record(conn: sqlite3.Connection, plugin_id: str) -> bool:
    with tx(conn):
        return conn.execute("DELETE FROM plugins WHERE id = ?", (plugin_id,)).rowcount > 0


# ---- plugin_kv (64 KiB value cap, 4 MiB plugin cap) ----

def get_plugin_kv_usage_bytes(conn: sqlite3.Connection, plugin_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(LENGTH(CAST(value_json AS BLOB))), 0) AS total FROM plugin_kv WHERE plugin_id = ?",
        (plugin_id,),
    ).fetchone()
    return int(row["total"]) if row else 0


def get_plugin_kv_max_schema_version(conn: sqlite3.Connection, plugin_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(schema_version), 0) AS max_ver FROM plugin_kv WHERE plugin_id = ?",
        (plugin_id,),
    ).fetchone()
    return int(row["max_ver"]) if row else 0


def put_plugin_kv(
    conn: sqlite3.Connection,
    plugin_id: str,
    key: str,
    value: Any,
    *,
    scope: str = "_global",
    schema_version: int = 1,
    expires_at_ms: int | None = None,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    if not plugin_id or not key:
        raise ValueError("plugin_id 与 key 不能为空")
    value_json = jdumps(value)
    val_bytes = len(value_json.encode("utf-8"))
    if val_bytes > MAX_KV_VALUE_BYTES:
        raise PluginQuotaError(f"插件 {plugin_id} 单条 KV ({scope}/{key}) 体积 {val_bytes} 字节超过 64 KiB 上限。")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(CAST(value_json AS BLOB))), 0) AS other_bytes "
            "FROM plugin_kv WHERE plugin_id = ? AND NOT (scope = ? AND key = ?)",
            (plugin_id, scope, key),
        ).fetchone()
        other_bytes = int(row["other_bytes"]) if row else 0
        if other_bytes + val_bytes > MAX_KV_PLUGIN_BYTES:
            raise PluginQuotaError(
                f"插件 {plugin_id} KV 总容量将达 {other_bytes + val_bytes} 字节，超过 4 MiB 配额上限。"
            )
        conn.execute(
            """
            INSERT INTO plugin_kv(plugin_id, scope, key, value_json, schema_version, updated_at_ms, expires_at_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(plugin_id, scope, key) DO UPDATE SET
                value_json = excluded.value_json, schema_version = excluded.schema_version,
                updated_at_ms = excluded.updated_at_ms, expires_at_ms = excluded.expires_at_ms
            """,
            (plugin_id, scope, key, value_json, int(schema_version), ts, expires_at_ms),
        )
    return {
        "plugin_id": plugin_id, "scope": scope, "key": key, "value": value,
        "schema_version": int(schema_version), "updated_at_ms": ts, "expires_at_ms": expires_at_ms,
    }


def get_plugin_kv(
    conn: sqlite3.Connection,
    plugin_id: str,
    key: str,
    *,
    scope: str = "_global",
    now_ms_val: int | None = None,
) -> dict[str, Any] | None:
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    row = conn.execute(
        "SELECT * FROM plugin_kv WHERE plugin_id = ? AND scope = ? AND key = ? "
        "AND (expires_at_ms IS NULL OR expires_at_ms > ?)",
        (plugin_id, scope, key, ref_ms),
    ).fetchone()
    if row is None:
        return None
    return {
        "plugin_id": row["plugin_id"], "scope": row["scope"], "key": row["key"],
        "value": jloads(row["value_json"], None), "schema_version": int(row["schema_version"]),
        "updated_at_ms": int(row["updated_at_ms"]), "expires_at_ms": row["expires_at_ms"],
    }


def list_plugin_kv(
    conn: sqlite3.Connection,
    plugin_id: str,
    *,
    scope: str | None = None,
    include_expired: bool = False,
    now_ms_val: int | None = None,
) -> list[dict[str, Any]]:
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    clauses, params = ["plugin_id = ?"], [plugin_id]
    if scope is not None:
        clauses.append("scope = ?")
        params.append(scope)
    if not include_expired:
        clauses.append("(expires_at_ms IS NULL OR expires_at_ms > ?)")
        params.append(ref_ms)
    rows = conn.execute(
        f"SELECT * FROM plugin_kv WHERE {' AND '.join(clauses)} ORDER BY scope, key",
        params,
    ).fetchall()
    return [
        {
            "plugin_id": r["plugin_id"], "scope": r["scope"], "key": r["key"],
            "value": jloads(r["value_json"], None), "schema_version": int(r["schema_version"]),
            "updated_at_ms": int(r["updated_at_ms"]), "expires_at_ms": r["expires_at_ms"],
        }
        for r in rows
    ]


def delete_plugin_kv(conn: sqlite3.Connection, plugin_id: str, key: str, *, scope: str = "_global") -> bool:
    with tx(conn):
        return conn.execute(
            "DELETE FROM plugin_kv WHERE plugin_id = ? AND scope = ? AND key = ?",
            (plugin_id, scope, key),
        ).rowcount > 0


def purge_plugin_tables(conn: sqlite3.Connection, plugin_id: str, *, purge_kv: bool = True) -> dict[str, int]:
    """Atomically remove plugin records from the 4 plugin tables only (never touches core 7 tables)."""
    with tx(conn):
        ui_del = conn.execute("DELETE FROM plugin_ui_state WHERE plugin_id = ?", (plugin_id,)).rowcount
        cur_del = conn.execute("DELETE FROM plugin_cursors WHERE plugin_id = ?", (plugin_id,)).rowcount
        kv_del = conn.execute("DELETE FROM plugin_kv WHERE plugin_id = ?", (plugin_id,)).rowcount if purge_kv else 0
        plug_del = conn.execute("DELETE FROM plugins WHERE id = ?", (plugin_id,)).rowcount
    return {"plugins": plug_del, "plugin_kv": kv_del, "plugin_ui_state": ui_del, "plugin_cursors": cur_del}


__all__ = [
    "CIRCUIT_BASE_COOLDOWN_MS", "CIRCUIT_FAILURE_THRESHOLD", "CIRCUIT_MAX_COOLDOWN_MS",
    "MAX_KV_PLUGIN_BYTES", "MAX_KV_VALUE_BYTES", "PluginQuotaError",
    "clear_plugin_ui_state", "delete_plugin_kv", "delete_plugin_record",
    "get_plugin_cursor", "get_plugin_kv",
    "get_plugin_kv_max_schema_version", "get_plugin_kv_usage_bytes", "get_plugin_record",
    "is_plugin_circuit_open", "list_plugin_cursors", "list_plugin_kv",
    "list_plugin_records", "purge_expired_ui_state", "purge_plugin_tables",
    "put_plugin_kv", "put_plugin_ui_state", "query_ui_state_by_slot",
    "record_plugin_failure", "record_plugin_success",
    "set_plugin_cursor", "upsert_plugin_record",
]
