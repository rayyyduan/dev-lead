"""Transactional inbox, unified millisecond audit events, session bindings, and meta KV."""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .schema import bump_rev, tx
from .utils import DEFAULT_HARNESS, jdumps, jloads, ms_to_iso, normalize_ext_ref, normalize_harness, now_ms


def _row_to_inbox(row: sqlite3.Row) -> dict[str, Any]:
    created_ms = int(row["created_at_ms"])
    return {
        "id": row["id"],
        "lead_name": row["lead_name"],
        "source": row["source"],
        "sender": row["sender"],
        "title": row["title"],
        "message": row["message"],
        "decision_id": row["decision_id"],
        "task_id": row["task_id"],
        "ext_ref": row["ext_ref"],
        "depends_on": jloads(row["depends_on_json"], []),
        "meta": jloads(row["meta_json"], {}),
        "created_at_ms": created_ms,
        "createdAt": ms_to_iso(created_ms),
        "consumed_at_ms": row["consumed_at_ms"],
    }


SYNC_TOMBSTONES_META_KEY = "sync.tombstones"
SYNC_TOMBSTONE_TTL_MS = 90 * 24 * 60 * 60 * 1000
_VALID_TOMBSTONE_KINDS = frozenset({"instance", "task", "decision"})


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta_kv WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    ts = now_ms()
    with tx(conn):
        conn.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at_ms = excluded.updated_at_ms",
            (key, str(value), ts),
        )


def prune_sync_tombstones(entries: Any, *, now_ms_val: int | None = None) -> list[dict[str, Any]]:
    """Deduplicate tombstones by `(kind, key)` keeping newest `deletedAtMs` and drop entries > 90 days old."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    cutoff = ref_ms - SYNC_TOMBSTONE_TTL_MS
    merged: dict[tuple[str, str], int] = {}
    if isinstance(entries, list):
        for item in entries:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            key = str(item.get("key") or "").strip()
            raw_ts = item.get("deletedAtMs")
            if raw_ts is None:
                raw_ts = item.get("deleted_at_ms")
            if kind not in _VALID_TOMBSTONE_KINDS or not key or isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
                continue
            ts = int(raw_ts)
            if ts <= 0 or ts < cutoff:
                continue
            pair = (kind, key)
            if ts > merged.get(pair, 0):
                merged[pair] = ts
    return [
        {"kind": kind, "key": key, "deletedAtMs": ts}
        for (kind, key), ts in sorted(merged.items())
    ]


def list_sync_tombstones(conn: sqlite3.Connection, *, now_ms_val: int | None = None) -> list[dict[str, Any]]:
    """Pure read of pruned `meta_kv['sync.tombstones']` records."""
    raw = get_meta(conn, SYNC_TOMBSTONES_META_KEY, "[]")
    return prune_sync_tombstones(jloads(raw, []), now_ms_val=now_ms_val)


def save_sync_tombstones(
    conn: sqlite3.Connection,
    entries: list[dict[str, Any]],
    *,
    now_ms_val: int | None = None,
) -> list[dict[str, Any]]:
    """Persist pruned tombstones to `meta_kv['sync.tombstones']` inside a write transaction."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    cleaned = prune_sync_tombstones(entries, now_ms_val=ref_ms)
    with tx(conn):
        conn.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at_ms = excluded.updated_at_ms",
            (SYNC_TOMBSTONES_META_KEY, jdumps(cleaned), ref_ms),
        )
    return cleaned


def record_sync_tombstones(
    conn: sqlite3.Connection,
    entries: list[tuple[str, str, int]],
    *,
    now_ms_val: int | None = None,
) -> list[dict[str, Any]]:
    """Batch-append `(kind, key, deleted_at_ms)` tombstones in one transaction with 90-day pruning."""
    normalized: list[dict[str, Any]] = []
    max_ts = now_ms() if now_ms_val is None else int(now_ms_val)
    for kind, key, del_ts in entries:
        clean_kind = str(kind or "").strip().lower()
        clean_key = str(key or "").strip()
        ts = int(del_ts)
        if clean_kind not in _VALID_TOMBSTONE_KINDS or not clean_key or ts <= 0:
            raise ValueError(f"Invalid tombstone target: kind={kind!r}, key={key!r}, ts={del_ts!r}")
        if ts > max_ts:
            max_ts = ts
        normalized.append({"kind": clean_kind, "key": clean_key, "deletedAtMs": ts})
    if not normalized:
        return []
    with tx(conn):
        existing = list_sync_tombstones(conn, now_ms_val=max_ts)
        existing.extend(normalized)
        save_sync_tombstones(conn, existing, now_ms_val=max_ts)
    return normalized


def record_sync_tombstone(
    conn: sqlite3.Connection,
    kind: str,
    key: str,
    *,
    deleted_at_ms: int | None = None,
) -> dict[str, Any]:
    """Append a deletion tombstone (`instance`/`task`/`decision`) with 90-day retention pruning."""
    ts = now_ms() if deleted_at_ms is None else int(deleted_at_ms)
    return record_sync_tombstones(conn, [(kind, key, ts)], now_ms_val=ts)[0]


def enqueue_inbox(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    message: str,
    *,
    source: str = "panel",
    sender: str = "",
    title: str = "",
    decision_id: str = "",
    task_id: str = "",
    ext_ref: str = "",
    depends_on: list[str] | None = None,
    meta: dict[str, Any] | None = None,
    entry_id: str | None = None,
    created_at_ms: int | None = None,
    bump: bool = True,
) -> dict[str, Any]:
    clean_msg = str(message or "").strip()
    if not clean_msg:
        raise ValueError("Inbox message must not be empty")
    ts = now_ms() if created_at_ms is None else int(created_at_ms)
    eid = (entry_id or "").strip() or f"inb-{ts}-{uuid.uuid4().hex[:8]}"
    with tx(conn):
        conn.execute(
            """
            INSERT INTO inbox (
                id, lead_name, source, sender, title, message, decision_id, task_id,
                ext_ref, depends_on_json, meta_json, created_at_ms, consumed_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                eid, lead_name.strip(), str(source or "panel").strip(), str(sender or "").strip(),
                str(title or "").strip(), clean_msg, str(decision_id or "").strip(),
                str(task_id or "").strip(), normalize_ext_ref(ext_ref) if ext_ref else "",
                jdumps(depends_on or []), jdumps(meta or {}), ts,
            ),
        )
        if bump:
            bump_rev(conn, home)
        row = conn.execute("SELECT * FROM inbox WHERE id = ?", (eid,)).fetchone()
    return _row_to_inbox(row)


def drain_inbox(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    *,
    now_ms_val: int | None = None,
    exclude_delivery_backed: bool = False,
) -> list[dict[str, Any]]:
    """Atomically fetch and mark unread inbox entries consumed inside `BEGIN IMMEDIATE`."""
    clean_lead = lead_name.strip()
    # Read-only fast path: skip opening a `BEGIN IMMEDIATE` write transaction when inbox is empty.
    has_unread = conn.execute(
        "SELECT 1 FROM inbox WHERE lead_name = ? AND consumed_at_ms IS NULL LIMIT 1",
        (clean_lead,),
    ).fetchone()
    if has_unread is None:
        return []
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        rows = conn.execute(
            "SELECT * FROM inbox WHERE lead_name = ? AND consumed_at_ms IS NULL ORDER BY created_at_ms ASC, rowid ASC",
            (clean_lead,),
        ).fetchall()
        if exclude_delivery_backed:
            rows = [
                r for r in rows
                if not (isinstance(jloads(r["meta_json"], {}), dict) and jloads(r["meta_json"], {}).get("deliveryId"))
            ]
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(f"UPDATE inbox SET consumed_at_ms = ? WHERE id IN ({placeholders})", [ts, *ids])
        bump_rev(conn, home)
    return [_row_to_inbox(r) | {"consumed_at_ms": ts} for r in rows]


def list_inbox(conn: sqlite3.Connection, lead_name: str, *, unread_only: bool = True) -> list[dict[str, Any]]:
    sql = "SELECT * FROM inbox WHERE lead_name = ?" + (" AND consumed_at_ms IS NULL" if unread_only else "")
    rows = conn.execute(sql + " ORDER BY created_at_ms ASC, rowid ASC", (lead_name.strip(),)).fetchall()
    return [_row_to_inbox(r) for r in rows]


def append_event(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    ts_ms: int | None = None,
    bump: bool = True,
) -> dict[str, Any]:
    ts = now_ms() if ts_ms is None else int(ts_ms)
    iso = ms_to_iso(ts)
    body = dict(payload or {})
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO events(lead_name, ts_ms, iso, event_type, payload_json) VALUES (?, ?, ?, ?, ?)",
            (lead_name.strip(), ts, iso, str(event_type or "").strip(), jdumps(body)),
        )
        if bump:
            bump_rev(conn, home)
    return {**body, "id": cur.lastrowid, "leadName": lead_name.strip(), "type": event_type, "ts": ts, "iso": iso}


def list_events(conn: sqlite3.Connection, lead_name: str | None = None, *, limit: int = 20) -> list[dict[str, Any]]:
    safe_limit = max(0, min(int(limit), 500))
    if safe_limit == 0:
        return []
    if lead_name:
        rows = conn.execute(
            "SELECT * FROM events WHERE lead_name = ? ORDER BY ts_ms DESC, id DESC LIMIT ?",
            (lead_name.strip(), safe_limit),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM events ORDER BY ts_ms DESC, id DESC LIMIT ?", (safe_limit,)).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        payload = jloads(r["payload_json"], {})
        rec = dict(payload) if isinstance(payload, dict) else {}
        rec.update({"id": r["id"], "leadName": r["lead_name"], "type": r["event_type"], "ts": int(r["ts_ms"]), "iso": r["iso"]})
        out.append(rec)
    return out


def bind_session(
    conn: sqlite3.Connection,
    home: str | Path,
    session_id: str,
    lead_name: str,
    *,
    harness: str = DEFAULT_HARNESS,
    hook_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    norm_h = normalize_harness(harness, home=home)
    ts = now_ms()
    with tx(conn):
        existing = conn.execute(
            "SELECT * FROM session_bindings WHERE harness = ? AND session_id = ?", (norm_h, session_id.strip())
        ).fetchone()
        state_json = jdumps(hook_state) if hook_state is not None else (existing["hook_state_json"] if existing else "{}")
        conn.execute(
            """
            INSERT INTO session_bindings(harness, session_id, lead_name, hook_state_json, updated_at_ms)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(harness, session_id) DO UPDATE SET
                lead_name = excluded.lead_name, hook_state_json = excluded.hook_state_json, updated_at_ms = excluded.updated_at_ms
            """,
            (norm_h, session_id.strip(), lead_name.strip(), state_json, ts),
        )
        bump_rev(conn, home)
    return get_session_binding(conn, session_id, harness=norm_h, home=home) or {}


def get_session_binding(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    harness: str | None = None,
    home: str | Path | None = None,
) -> dict[str, Any] | None:
    sid = str(session_id or "").strip()
    if not sid:
        return None
    if harness:
        row = conn.execute(
            "SELECT * FROM session_bindings WHERE harness = ? AND session_id = ?",
            (normalize_harness(harness, home=home), sid),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM session_bindings WHERE session_id = ? ORDER BY updated_at_ms DESC LIMIT 1", (sid,)
        ).fetchone()
    if row is None:
        return None
    return {
        "harness": row["harness"],
        "session_id": row["session_id"],
        "lead_name": row["lead_name"],
        "renamed_for": row["renamed_for"],
        "hook_state": jloads(row["hook_state_json"], {}),
        "updated_at_ms": int(row["updated_at_ms"]),
    }


def mark_session_renamed(
    conn: sqlite3.Connection,
    home: str | Path,
    session_id: str,
    lead_name: str,
    *,
    harness: str = DEFAULT_HARNESS,
) -> dict[str, Any] | None:
    norm_h = normalize_harness(harness, home=home)
    ts = now_ms()
    with tx(conn):
        cur = conn.execute(
            "UPDATE session_bindings SET renamed_for = ?, updated_at_ms = ? WHERE harness = ? AND session_id = ?",
            (lead_name.strip(), ts, norm_h, session_id.strip()),
        )
        if cur.rowcount == 0:
            return None
        bump_rev(conn, home)
    return get_session_binding(conn, session_id, harness=norm_h, home=home)
