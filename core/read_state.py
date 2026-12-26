"""Optimistic-CAS cross-device read state tracking (`read_states` table).

Absorbs MiniMax Bunny's `read-state/` concurrency contract with tighter storage bounds:
  - Per-`(scope_key, reader_id)` state JSON object capped at 256 KiB (UTF-8).
  - Transactional `base_revision` CAS returning `REVISION_CONFLICT` with latest server
    state & revision on mismatch (never silent overwrite).
  - Monotonic `observed_through_ms` per reader (`max(old, new)`) and cross-device
    high-water mark `global_observed_through_ms = MAX(observed_through_ms)`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .errors import ERROR_INVALID_ARGS, KernelError
from .memory_guard import (
    ERROR_SECRET_DETECTED,
    detect_sensitive_in_obj,
    detect_sensitive_secret,
    redact_sensitive_obj,
)
from .schema import tx
from .utils import now_ms

MAX_ID_LENGTH = 512
MAX_STATE_BYTES = 256 * 1024
ERROR_REVISION_CONFLICT = "REVISION_CONFLICT"

__all__ = [
    "ERROR_REVISION_CONFLICT",
    "MAX_ID_LENGTH",
    "MAX_STATE_BYTES",
    "get_read_state",
    "list_read_states",
    "save_read_state",
]


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _validate_id(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise KernelError(ERROR_INVALID_ARGS, f"{field} must be a valid string")
    clean = value.strip()
    if not clean:
        if allow_empty:
            return ""
        raise KernelError(ERROR_INVALID_ARGS, f"{field} is required")
    if len(clean) > MAX_ID_LENGTH:
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"{field} exceeds maximum length of {MAX_ID_LENGTH} characters",
            details={"field": field, "maxLength": MAX_ID_LENGTH, "actualLength": len(clean)},
        )
    return clean


def _validate_non_negative_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise KernelError(ERROR_INVALID_ARGS, f"{field} must be a non-negative integer")
    return value


def _normalize_state(state: Any) -> tuple[dict[str, Any], str]:
    """Validate `state` as a finite JSON object whose UTF-8 encoding is <= `MAX_STATE_BYTES`."""
    if isinstance(state, str):
        raw_bytes = len(state.encode("utf-8"))
        if raw_bytes > MAX_STATE_BYTES:
            raise KernelError(
                ERROR_INVALID_ARGS,
                f"state exceeds maximum size of {MAX_STATE_BYTES} bytes",
                details={"maxBytes": MAX_STATE_BYTES, "actualBytes": raw_bytes},
            )
        try:
            parsed = json.loads(state, parse_constant=_reject_non_finite)
        except (ValueError, TypeError) as exc:
            raise KernelError(ERROR_INVALID_ARGS, f"state must be a valid JSON object: {exc}") from exc
    elif isinstance(state, dict):
        parsed = state
    else:
        raise KernelError(ERROR_INVALID_ARGS, "state must be a JSON object")

    if not isinstance(parsed, dict):
        raise KernelError(ERROR_INVALID_ARGS, "state must be a JSON object")
    try:
        encoded = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise KernelError(ERROR_INVALID_ARGS, f"state is not valid finite JSON: {exc}") from exc

    encoded_bytes = len(encoded.encode("utf-8"))
    if encoded_bytes > MAX_STATE_BYTES:
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"state exceeds maximum size of {MAX_STATE_BYTES} bytes",
            details={"maxBytes": MAX_STATE_BYTES, "actualBytes": encoded_bytes},
        )
    return json.loads(encoded), encoded


def _decode_stored_state(raw_json: str) -> tuple[dict[str, Any], str]:
    text = str(raw_json or "{}")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            clean = redact_sensitive_obj(parsed)
            return clean, json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
    except (ValueError, TypeError):
        pass
    return {}, "{}"


def _scope_high_water_mark(conn: sqlite3.Connection, scope_key: str) -> tuple[int, int]:
    row = conn.execute(
        "SELECT COALESCE(MAX(observed_through_ms), 0), COUNT(*) FROM read_states WHERE scope_key = ?",
        (scope_key,),
    ).fetchone()
    return (int(row[0] or 0), int(row[1] or 0)) if row is not None else (0, 0)


def get_read_state(conn: sqlite3.Connection, *, scope_key: str, reader_id: str = "") -> dict[str, Any]:
    """Read one reader's state plus the cross-device `global_observed_through_ms` high-water mark."""
    clean_scope = _validate_id(scope_key, "scope_key")
    clean_reader = _validate_id(reader_id, "reader_id", allow_empty=True)
    global_obs, reader_count = _scope_high_water_mark(conn, clean_scope)
    row = (
        conn.execute(
            "SELECT scope_key, reader_id, state_json, revision, observed_through_ms, updated_at_ms "
            "FROM read_states WHERE scope_key = ? AND reader_id = ?",
            (clean_scope, clean_reader),
        ).fetchone()
        if clean_reader
        else None
    )
    if row is None:
        return {
            "ok": True, "found": False, "scope_key": clean_scope, "reader_id": clean_reader,
            "state": {}, "state_json": "{}", "revision": 0, "observed_through_ms": 0,
            "updated_at_ms": 0, "global_observed_through_ms": global_obs, "reader_count": reader_count,
        }
    parsed_state, raw_json = _decode_stored_state(row[2])
    obs_ms = int(row[4] or 0)
    return {
        "ok": True, "found": True, "scope_key": str(row[0]), "reader_id": str(row[1]),
        "state": parsed_state, "state_json": raw_json, "revision": int(row[3] or 0),
        "observed_through_ms": obs_ms, "updated_at_ms": int(row[5] or 0),
        "global_observed_through_ms": max(global_obs, obs_ms), "reader_count": reader_count,
    }


def list_read_states(conn: sqlite3.Connection, *, scope_key: str) -> list[dict[str, Any]]:
    """List all reader rows under `scope_key`, newest `observed_through_ms` first."""
    clean_scope = _validate_id(scope_key, "scope_key")
    rows = conn.execute(
        "SELECT scope_key, reader_id, state_json, revision, observed_through_ms, updated_at_ms "
        "FROM read_states WHERE scope_key = ? ORDER BY observed_through_ms DESC, reader_id ASC",
        (clean_scope,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        parsed_state, raw_json = _decode_stored_state(row[2])
        out.append({
            "scope_key": str(row[0]), "reader_id": str(row[1]), "state": parsed_state,
            "state_json": raw_json, "revision": int(row[3] or 0),
            "observed_through_ms": int(row[4] or 0), "updated_at_ms": int(row[5] or 0),
        })
    return out


def save_read_state(
    conn: sqlite3.Connection,
    *,
    scope_key: str,
    reader_id: str,
    state: dict[str, Any] | str,
    base_revision: int | None = None,
    observed_through_ms: int | None = None,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Atomically save reader state with optimistic `base_revision` CAS and monotonic `observed_through_ms`."""
    clean_scope = _validate_id(scope_key, "scope_key")
    clean_reader = _validate_id(reader_id, "reader_id")
    parsed_state, encoded_state = _normalize_state(state)
    secret_rule = detect_sensitive_in_obj(parsed_state) or detect_sensitive_secret(encoded_state)
    if secret_rule is not None:
        raise KernelError(
            ERROR_SECRET_DETECTED,
            f"Refused to store sensitive credential ({secret_rule}) in read_state.",
        )
    expected_rev = _validate_non_negative_int(base_revision, "base_revision") if base_revision is not None else None
    req_obs = _validate_non_negative_int(observed_through_ms, "observed_through_ms") if observed_through_ms is not None else 0
    ts = now_ms() if now_ms_val is None else int(now_ms_val)

    with tx(conn):
        row = conn.execute(
            "SELECT state_json, revision, observed_through_ms, updated_at_ms "
            "FROM read_states WHERE scope_key = ? AND reader_id = ?",
            (clean_scope, clean_reader),
        ).fetchone()
        cur_rev = int(row[1] or 0) if row is not None else 0
        cur_obs = int(row[2] or 0) if row is not None else 0
        cur_updated = int(row[3] or 0) if row is not None else 0

        if expected_rev is not None and cur_rev != expected_rev:
            cur_state, cur_json = _decode_stored_state(row[0]) if row is not None else ({}, "{}")
            global_obs, _ = _scope_high_water_mark(conn, clean_scope)
            return {
                "ok": False, "conflict": True, "error_code": ERROR_REVISION_CONFLICT,
                "message": f"Revision conflict for ({clean_scope}, {clean_reader}): expected {expected_rev}, current {cur_rev}",
                "scope_key": clean_scope, "reader_id": clean_reader, "expected_revision": expected_rev,
                "current_revision": cur_rev, "revision": cur_rev, "state": cur_state,
                "state_json": cur_json, "observed_through_ms": cur_obs, "updated_at_ms": cur_updated,
                "global_observed_through_ms": global_obs,
            }

        next_rev, next_obs = cur_rev + 1, max(cur_obs, req_obs)
        conn.execute(
            "INSERT INTO read_states(scope_key, reader_id, state_json, revision, observed_through_ms, updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(scope_key, reader_id) DO UPDATE SET "
            "state_json = excluded.state_json, revision = excluded.revision, "
            "observed_through_ms = excluded.observed_through_ms, updated_at_ms = excluded.updated_at_ms",
            (clean_scope, clean_reader, encoded_state, next_rev, next_obs, ts),
        )
        global_obs, _ = _scope_high_water_mark(conn, clean_scope)

    return {
        "ok": True, "conflict": False, "error_code": None, "scope_key": clean_scope,
        "reader_id": clean_reader, "state": parsed_state, "state_json": encoded_state,
        "revision": next_rev, "observed_through_ms": next_obs, "updated_at_ms": ts,
        "global_observed_through_ms": global_obs,
    }
