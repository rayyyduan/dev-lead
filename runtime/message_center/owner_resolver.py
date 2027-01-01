"""Channel-agnostic Fail-Closed owner resolution with adapter query & TTL cache sync.

Queries channel adapters on demand (`channel.list_owners` with fallback to
`channel.get_user`), atomically syncs `note='adapter_cache'` rows in `mc_owners`
without disturbing manual rows, and strictly enforces Fail-Closed semantics when
adapters are offline, unsupported, or return malformed values. Zero external deps.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

from core.schema import tx
from core.utils import now_ms, resolve_home

from .channel_port import ChannelPortActionHandler, dispatch_channel_action
from .directory_store import ensure_user_cached
from .models import Channel

DEFAULT_OWNER_TTL_MS = 300_000
ADAPTER_CACHE_NOTE = "adapter_cache"
_MAX_OWNER_ID_LEN = 256

_CACHE_LOCK = threading.RLock()
# (home_str, channel_id) -> last successful `channel.list_owners` sync timestamp (ms)
_LIST_SYNC_CACHE: dict[tuple[str, str], int] = {}
# (home_str, channel_id, sender_id) -> last explicit `is_owner=False` timestamp (ms) from `channel.get_user`
_USER_NEG_CACHE: dict[tuple[str, str, str], int] = {}


def _s(val: Any) -> str:
    return str(val or "").strip()


def clear_owner_resolver_cache(channel_id: str | None = None) -> None:
    """Clear in-memory owner sync TTL caches (globally or for one `channel_id`)."""
    clean_ch = _s(channel_id)
    with _CACHE_LOCK:
        if not clean_ch:
            _LIST_SYNC_CACHE.clear()
            _USER_NEG_CACHE.clear()
            return
        for key in [k for k in _LIST_SYNC_CACHE if k[1] == clean_ch]:
            _LIST_SYNC_CACHE.pop(key, None)
        for key in [k for k in _USER_NEG_CACHE if k[1] == clean_ch]:
            _USER_NEG_CACHE.pop(key, None)


def _is_within_ttl(ts: int, cached_at_ms: int, ttl_ms: int) -> bool:
    return ttl_ms > 0 and 0 <= (ts - cached_at_ms) < ttl_ms


def _resolve_action_ctx(
    deliverer: Any,
    channel: Channel,
    *,
    action_handler: ChannelPortActionHandler | None = None,
    allow_builtin_fallback: bool | None = None,
) -> tuple[ChannelPortActionHandler | None, bool, bool]:
    port_h = action_handler
    if port_h is None and deliverer is not None:
        getter = getattr(deliverer, "get_port_handler", None)
        if callable(getter):
            port_h = getter(channel)
    checker = getattr(deliverer, "has_legacy_handler", None) if deliverer is not None else None
    has_legacy = bool(port_h is None and callable(checker) and checker(channel))
    if allow_builtin_fallback is not None:
        allow_builtin = bool(allow_builtin_fallback)
    else:
        allow_builtin = bool(
            deliverer is not None
            and (getattr(deliverer, "allow_builtin_fallback", False) or type(deliverer).__name__ == "_DefaultChannelDeliverer")
        )
    return port_h, has_legacy, allow_builtin


def _parse_list_owners_response(out: Any) -> list[str] | None:
    """Parse `channel.list_owners` response strictly (`owner_ids` primary, `owners` fallback); None on invalid."""
    if not isinstance(out, dict) or out.get("ok") is False:
        return None
    res = out.get("result") if isinstance(out.get("result"), dict) else out
    if not isinstance(res, dict) or res.get("ok") is False:
        return None
    raw_list = res.get("owner_ids") if res.get("owner_ids") is not None else res.get("owners")
    if not isinstance(raw_list, list):
        return None
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, str):
            return None
        val = item.strip()
        if not val:
            continue
        if len(val) > _MAX_OWNER_ID_LEN or any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
            return None
        if val not in seen:
            seen.add(val)
            cleaned.append(val)
    return cleaned


def _sync_adapter_cached_owners(
    conn: sqlite3.Connection, channel_id: str, owner_ids: list[str], *, now_ms_val: int,
) -> None:
    """Atomically sync `note='adapter_cache'` rows for `channel_id` without touching manual rows."""
    target_set = set(owner_ids)
    with tx(conn):
        rows = conn.execute("SELECT sender_id, note FROM mc_owners WHERE channel_id = ?", (channel_id,)).fetchall()
        existing: dict[str, str] = {str(r["sender_id"]): str(r["note"] or "") for r in rows}
        for sid, note in existing.items():
            if note == ADAPTER_CACHE_NOTE and sid not in target_set:
                conn.execute(
                    "DELETE FROM mc_owners WHERE channel_id = ? AND sender_id = ? AND note = ?",
                    (channel_id, sid, ADAPTER_CACHE_NOTE),
                )
        for sid in owner_ids:
            if sid not in existing:
                conn.execute(
                    "INSERT INTO mc_owners(channel_id, sender_id, display_name, note, created_at_ms, updated_at_ms) VALUES (?, ?, '', ?, ?, ?)",
                    (channel_id, sid, ADAPTER_CACHE_NOTE, now_ms_val, now_ms_val),
                )
            elif existing[sid] == ADAPTER_CACHE_NOTE:
                conn.execute(
                    "UPDATE mc_owners SET updated_at_ms = ? WHERE channel_id = ? AND sender_id = ? AND note = ?",
                    (now_ms_val, channel_id, sid, ADAPTER_CACHE_NOTE),
                )


def _upsert_adapter_cached_owner(
    conn: sqlite3.Connection, channel_id: str, sender_id: str, *, display_name: str = "", now_ms_val: int,
) -> None:
    """Insert or refresh a single `adapter_cache` owner row without altering manual rows."""
    dname = _s(display_name)
    with tx(conn):
        ex = conn.execute(
            "SELECT display_name, note FROM mc_owners WHERE channel_id = ? AND sender_id = ?",
            (channel_id, sender_id),
        ).fetchone()
        if ex is None:
            conn.execute(
                "INSERT INTO mc_owners(channel_id, sender_id, display_name, note, created_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?)",
                (channel_id, sender_id, dname, ADAPTER_CACHE_NOTE, now_ms_val, now_ms_val),
            )
        elif str(ex["note"] or "") == ADAPTER_CACHE_NOTE:
            conn.execute(
                "UPDATE mc_owners SET display_name = ?, updated_at_ms = ? WHERE channel_id = ? AND sender_id = ? AND note = ?",
                (dname or str(ex["display_name"] or ""), now_ms_val, channel_id, sender_id, ADAPTER_CACHE_NOTE),
            )


def _remove_adapter_cached_owner(conn: sqlite3.Connection, channel_id: str, sender_id: str) -> None:
    with tx(conn):
        conn.execute(
            "DELETE FROM mc_owners WHERE channel_id = ? AND sender_id = ? AND note = ?",
            (channel_id, sender_id, ADAPTER_CACHE_NOTE),
        )


def _has_valid_channel_owners(conn: sqlite3.Connection, channel_id: str, *, ts: int, ttl_ms: int) -> bool:
    rows = conn.execute("SELECT note, updated_at_ms FROM mc_owners WHERE channel_id = ?", (channel_id,)).fetchall()
    for row in rows:
        if str(row["note"] or "") != ADAPTER_CACHE_NOTE:
            return True
        if _is_within_ttl(ts, int(row["updated_at_ms"] or 0), ttl_ms):
            return True
    return False


def resolve_channel_owner_status(
    conn: sqlite3.Connection,
    home: str | Path,
    channel: Channel,
    sender_id: str,
    *,
    deliverer: Any = None,
    ttl_ms: int = DEFAULT_OWNER_TTL_MS,
    now_ms_val: int | None = None,
    action_handler: ChannelPortActionHandler | None = None,
    allow_builtin_fallback: bool | None = None,
) -> tuple[bool, bool]:
    """Return `(is_owner, authoritative)` using `mc_owners` + on-demand adapter query (strict Fail-Closed)."""
    ch_id, sid = _s(channel.channel_id), _s(sender_id)
    if not ch_id or not sid:
        return False, True
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    eff_ttl = max(0, int(ttl_ms))
    eff_home = resolve_home(home)
    home_key = str(eff_home)

    # 1. Check `mc_owners(channel_id, sender_id)` for manual row or unexpired adapter_cache row.
    row = conn.execute(
        "SELECT note, updated_at_ms FROM mc_owners WHERE channel_id = ? AND sender_id = ? LIMIT 1",
        (ch_id, sid),
    ).fetchone()
    if row is not None:
        if str(row["note"] or "") != ADAPTER_CACHE_NOTE:
            return True, True
        if _is_within_ttl(ts, int(row["updated_at_ms"] or 0), eff_ttl):
            return True, True

    # 2. Check in-memory TTL caches when no existing row matched (avoid redundant adapter RPCs).
    if row is None and eff_ttl > 0:
        with _CACHE_LOCK:
            last_sync = _LIST_SYNC_CACHE.get((home_key, ch_id))
            if last_sync is not None and _is_within_ttl(ts, last_sync, eff_ttl):
                return False, True
            neg_ts = _USER_NEG_CACHE.get((home_key, ch_id, sid))
            if neg_ts is not None and _is_within_ttl(ts, neg_ts, eff_ttl):
                return False, True

    # 3. Query channel adapter on demand: `channel.list_owners` first, then `channel.get_user` fallback.
    port_h, has_legacy, allow_builtin = _resolve_action_ctx(
        deliverer, channel, action_handler=action_handler, allow_builtin_fallback=allow_builtin_fallback,
    )
    if not has_legacy:
        owners_list: list[str] | None = None
        try:
            out = dispatch_channel_action(
                conn, eff_home, channel, "channel.list_owners", {"channelId": ch_id},
                fallback_deliver=False, action_handler=port_h, allow_builtin_fallback=allow_builtin,
            )
            owners_list = _parse_list_owners_response(out)
        except Exception:
            owners_list = None

        if owners_list is not None:
            _sync_adapter_cached_owners(conn, ch_id, owners_list, now_ms_val=ts)
            with _CACHE_LOCK:
                _LIST_SYNC_CACHE[(home_key, ch_id)] = ts
                for key in [k for k in _USER_NEG_CACHE if k[0] == home_key and k[1] == ch_id]:
                    _USER_NEG_CACHE.pop(key, None)
            return (sid in owners_list), True

        # Fallback: `channel.get_user(sender_id)` via `ensure_user_cached` so `mc_users` is warmed once.
        try:
            user_rec = ensure_user_cached(
                conn, deliverer, ch_id, channel.plugin_id, sid,
                ttl_ms=eff_ttl, home=eff_home, deliverer=deliverer,
                action_handler=port_h, allow_builtin_fallback=allow_builtin,
                now_ms_val=ts, force_refresh=True,
            )
        except Exception:
            user_rec = None

        if isinstance(user_rec, dict) and not user_rec.get("stale") and isinstance(user_rec.get("is_owner"), bool):
            if user_rec["is_owner"] is True:
                _upsert_adapter_cached_owner(conn, ch_id, sid, display_name=_s(user_rec.get("name")), now_ms_val=ts)
                with _CACHE_LOCK:
                    _USER_NEG_CACHE.pop((home_key, ch_id, sid), None)
                return True, True
            _remove_adapter_cached_owner(conn, ch_id, sid)
            with _CACHE_LOCK:
                _USER_NEG_CACHE[(home_key, ch_id, sid)] = ts
            return False, True

    # 4. Strict Fail-Closed: adapter unavailable/malformed and no unexpired cache hit -> False.
    return False, _has_valid_channel_owners(conn, ch_id, ts=ts, ttl_ms=eff_ttl)


def resolve_channel_owner(
    conn: sqlite3.Connection,
    home: str | Path,
    channel: Channel,
    sender_id: str,
    *,
    deliverer: Any = None,
    ttl_ms: int = DEFAULT_OWNER_TTL_MS,
    now_ms_val: int | None = None,
    action_handler: ChannelPortActionHandler | None = None,
    allow_builtin_fallback: bool | None = None,
) -> bool:
    """Resolve whether `(channel.channel_id, sender_id)` is a channel owner (strict Fail-Closed)."""
    is_owner, _ = resolve_channel_owner_status(
        conn, home, channel, sender_id,
        deliverer=deliverer, ttl_ms=ttl_ms, now_ms_val=now_ms_val,
        action_handler=action_handler, allow_builtin_fallback=allow_builtin_fallback,
    )
    return is_owner


def resolve_inbound_is_owner(
    conn: sqlite3.Connection,
    home: str | Path,
    channel: Channel,
    sender_id: str,
    *,
    is_v1: bool,
    legacy_is_owner: bool = False,
    deliverer: Any = None,
    ttl_ms: int = DEFAULT_OWNER_TTL_MS,
    now_ms_val: int | None = None,
) -> bool:
    """Resolve inbound `is_owner`: strict Fail-Closed for v1/card_action, guarded transition for legacy."""
    is_owner, authoritative = resolve_channel_owner_status(
        conn, home, channel, sender_id, deliverer=deliverer, ttl_ms=ttl_ms, now_ms_val=now_ms_val,
    )
    if is_v1 or authoritative:
        return is_owner
    return bool(legacy_is_owner)


__all__ = [
    "ADAPTER_CACHE_NOTE",
    "DEFAULT_OWNER_TTL_MS",
    "clear_owner_resolver_cache",
    "resolve_channel_owner",
    "resolve_channel_owner_status",
    "resolve_inbound_is_owner",
]
