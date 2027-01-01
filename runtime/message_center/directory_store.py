"""Channel-agnostic directory caches (`mc_owners`, `mc_chats`, `mc_users`) and monotonic short IDs (`mc_short_ids`).

Provides TTL-backed Fail-Open caching over ChannelPort v1.1 query operations
(`channel.get_chat`, `channel.get_user`, `channel.get_messages`) and persistent
append-only short identifiers (`c#`, `u#`, `r#`). Zero external dependencies.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from core.schema import tx
from core.utils import jloads, now_ms, resolve_home

from .channel_port import ChannelPortActionHandler, dispatch_channel_action, resolve_channel_capabilities
from .models import Channel, Envelope
from .store import get_channel

DEFAULT_DIRECTORY_TTL_MS = 600_000
_SHORT_ID_PREFIXES: dict[str, str] = {"chat": "c", "user": "u", "req": "r"}
_UNSET = object()


def _s(val: Any) -> str:
    return str(val or "").strip()


def _row_to_owner(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "channel_id": str(row["channel_id"]), "sender_id": str(row["sender_id"]),
        "display_name": str(row["display_name"] or ""), "note": str(row["note"] or ""),
        "created_at_ms": int(row["created_at_ms"]), "updated_at_ms": int(row["updated_at_ms"]),
    }


def _row_to_chat(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "channel_id": str(row["channel_id"]), "chat_id": str(row["chat_id"]),
        "name": str(row["name"] or ""),
        "member_count": int(row["member_count"]) if row["member_count"] is not None else None,
        "manual_label": str(row["manual_label"] or ""), "manual_notes": str(row["manual_notes"] or ""),
        "fetched_at_ms": int(row["fetched_at_ms"] or 0), "updated_at_ms": int(row["updated_at_ms"]),
    }


def _row_to_user(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "channel_id": str(row["channel_id"]), "sender_id": str(row["sender_id"]),
        "name": str(row["name"] or ""), "fetched_at_ms": int(row["fetched_at_ms"] or 0),
        "updated_at_ms": int(row["updated_at_ms"]),
    }


# --- Composite-key Owners (`mc_owners`) ---


def upsert_owner(
    conn: sqlite3.Connection, channel_id: str, sender_id: str,
    *, display_name: str = "", note: str = "", now_ms_val: int | None = None,
) -> dict[str, Any]:
    ch, sid = _s(channel_id), _s(sender_id)
    if not ch or not sid:
        raise ValueError("channel_id and sender_id must not be empty.")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    dname, clean_note = _s(display_name), _s(note)
    with tx(conn):
        ex = conn.execute("SELECT * FROM mc_owners WHERE channel_id = ? AND sender_id = ?", (ch, sid)).fetchone()
        if ex is None:
            conn.execute(
                "INSERT INTO mc_owners(channel_id, sender_id, display_name, note, created_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?)",
                (ch, sid, dname, clean_note, ts, ts),
            )
        else:
            ex_note = str(ex["note"] or "")
            eff_note = clean_note if clean_note else ("" if ex_note == "adapter_cache" else ex_note)
            conn.execute(
                "UPDATE mc_owners SET display_name = ?, note = ?, updated_at_ms = ? WHERE channel_id = ? AND sender_id = ?",
                (dname or str(ex["display_name"] or ""), eff_note, ts, ch, sid),
            )
        row = conn.execute("SELECT * FROM mc_owners WHERE channel_id = ? AND sender_id = ?", (ch, sid)).fetchone()
    assert row is not None
    return _row_to_owner(row)


def remove_owner(conn: sqlite3.Connection, channel_id: str, sender_id: str) -> bool:
    ch, sid = _s(channel_id), _s(sender_id)
    if not ch or not sid:
        return False
    with tx(conn):
        cur = conn.execute("DELETE FROM mc_owners WHERE channel_id = ? AND sender_id = ?", (ch, sid))
    return cur.rowcount > 0


def list_owners(conn: sqlite3.Connection, channel_id: str | None = None) -> list[dict[str, Any]]:
    ch = _s(channel_id)
    if ch:
        rows = conn.execute("SELECT * FROM mc_owners WHERE channel_id = ? ORDER BY created_at_ms ASC, sender_id ASC", (ch,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM mc_owners ORDER BY channel_id ASC, created_at_ms ASC, sender_id ASC").fetchall()
    return [_row_to_owner(r) for r in rows]


def is_channel_owner(conn: sqlite3.Connection, channel_id: str, sender_id: str) -> bool:
    """Fail-Closed composite-key ownership lookup (`(channel_id, sender_id)`)."""
    ch, sid = _s(channel_id), _s(sender_id)
    if not ch or not sid:
        return False
    return conn.execute("SELECT 1 FROM mc_owners WHERE channel_id = ? AND sender_id = ? LIMIT 1", (ch, sid)).fetchone() is not None


def has_channel_owners(conn: sqlite3.Connection, channel_id: str) -> bool:
    """Return True iff `mc_owners` has at least one configured owner row for `channel_id`."""
    ch = _s(channel_id)
    if not ch:
        return False
    return conn.execute("SELECT 1 FROM mc_owners WHERE channel_id = ? LIMIT 1", (ch,)).fetchone() is not None


def resolve_channel_is_owner(
    conn: sqlite3.Connection, channel_id: str, sender_id: str, *, is_v1: bool, legacy_is_owner: bool = False,
) -> bool:
    """Fail-Closed ownership decision using `mc_owners(channel_id, sender_id)` as authoritative source."""
    if is_v1 or has_channel_owners(conn, channel_id):
        return is_channel_owner(conn, channel_id, sender_id)
    return bool(legacy_is_owner)


# --- Chat & User Caches (`mc_chats`, `mc_users`) ---


def upsert_chat(
    conn: sqlite3.Connection, channel_id: str, chat_id: str,
    *, name: Any = _UNSET, member_count: Any = _UNSET, manual_label: Any = _UNSET,
    manual_notes: Any = _UNSET, fetched_at_ms: Any = _UNSET, now_ms_val: int | None = None,
) -> dict[str, Any]:
    ch, cid = _s(channel_id), _s(chat_id)
    if not ch or not cid:
        raise ValueError("channel_id and chat_id must not be empty.")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        ex = conn.execute("SELECT * FROM mc_chats WHERE channel_id = ? AND chat_id = ?", (ch, cid)).fetchone()
        eff_name = _s(name) if name is not _UNSET else (str(ex["name"] or "") if ex else "")
        if member_count is _UNSET:
            eff_mc = int(ex["member_count"]) if (ex and ex["member_count"] is not None) else None
        else:
            eff_mc = None if (member_count is None or isinstance(member_count, bool)) else int(member_count)
        eff_ml = _s(manual_label) if manual_label is not _UNSET else (str(ex["manual_label"] or "") if ex else "")
        eff_mn = _s(manual_notes) if manual_notes is not _UNSET else (str(ex["manual_notes"] or "") if ex else "")
        eff_ft = int(fetched_at_ms) if fetched_at_ms is not _UNSET else (int(ex["fetched_at_ms"] or 0) if ex else 0)
        if ex is None:
            conn.execute(
                "INSERT INTO mc_chats(channel_id, chat_id, name, member_count, manual_label, manual_notes, fetched_at_ms, updated_at_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ch, cid, eff_name, eff_mc, eff_ml, eff_mn, eff_ft, ts),
            )
        else:
            conn.execute(
                "UPDATE mc_chats SET name = ?, member_count = ?, manual_label = ?, manual_notes = ?, fetched_at_ms = ?, updated_at_ms = ? "
                "WHERE channel_id = ? AND chat_id = ?",
                (eff_name, eff_mc, eff_ml, eff_mn, eff_ft, ts, ch, cid),
            )
        row = conn.execute("SELECT * FROM mc_chats WHERE channel_id = ? AND chat_id = ?", (ch, cid)).fetchone()
    assert row is not None
    return _row_to_chat(row)


def get_chat_record(conn: sqlite3.Connection, channel_id: str, chat_id: str) -> dict[str, Any] | None:
    ch, cid = _s(channel_id), _s(chat_id)
    if not ch or not cid:
        return None
    row = conn.execute("SELECT * FROM mc_chats WHERE channel_id = ? AND chat_id = ?", (ch, cid)).fetchone()
    return _row_to_chat(row) if row is not None else None


def list_chats(conn: sqlite3.Connection, *, channel_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    lim, ch = max(1, min(int(limit), 1000)), _s(channel_id)
    if ch:
        rows = conn.execute("SELECT * FROM mc_chats WHERE channel_id = ? ORDER BY updated_at_ms DESC, chat_id ASC LIMIT ?", (ch, lim)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM mc_chats ORDER BY channel_id ASC, updated_at_ms DESC, chat_id ASC LIMIT ?", (lim,)).fetchall()
    return [_row_to_chat(r) for r in rows]


def backfill_chats_from_channel_config(conn: sqlite3.Connection, *, now_ms_val: int | None = None) -> int:
    """Idempotently backfill legacy `mc_channels.config_json['conversations']` manual labels/notes into `mc_chats`."""
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    rows = conn.execute("SELECT channel_id, config_json FROM mc_channels").fetchall()
    touched = 0
    with tx(conn):
        for row in rows:
            ch, cfg = _s(row["channel_id"]), jloads(row["config_json"], {})
            convs = cfg.get("conversations") if isinstance(cfg, dict) else None
            if not ch or not isinstance(convs, dict):
                continue
            for raw_cid, raw_meta in convs.items():
                cid = _s(raw_cid)
                if not cid or not isinstance(raw_meta, dict):
                    continue
                lbl, notes = _s(raw_meta.get("label")), _s(raw_meta.get("notes"))
                if not lbl and not notes:
                    continue
                ex = conn.execute("SELECT manual_label, manual_notes FROM mc_chats WHERE channel_id = ? AND chat_id = ?", (ch, cid)).fetchone()
                if ex is None:
                    conn.execute(
                        "INSERT INTO mc_chats(channel_id, chat_id, name, member_count, manual_label, manual_notes, fetched_at_ms, updated_at_ms) "
                        "VALUES (?, ?, '', NULL, ?, ?, 0, ?)",
                        (ch, cid, lbl, notes, ts),
                    )
                    touched += 1
                else:
                    nl, nn = _s(ex["manual_label"]) or lbl, _s(ex["manual_notes"]) or notes
                    if nl != str(ex["manual_label"] or "") or nn != str(ex["manual_notes"] or ""):
                        conn.execute(
                            "UPDATE mc_chats SET manual_label = ?, manual_notes = ?, updated_at_ms = ? WHERE channel_id = ? AND chat_id = ?",
                            (nl, nn, ts, ch, cid),
                        )
                        touched += 1
    return touched


def upsert_user(
    conn: sqlite3.Connection, channel_id: str, sender_id: str,
    *, name: Any = _UNSET, fetched_at_ms: Any = _UNSET, now_ms_val: int | None = None,
) -> dict[str, Any]:
    ch, sid = _s(channel_id), _s(sender_id)
    if not ch or not sid:
        raise ValueError("channel_id and sender_id must not be empty.")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        ex = conn.execute("SELECT * FROM mc_users WHERE channel_id = ? AND sender_id = ?", (ch, sid)).fetchone()
        eff_name = _s(name) if name is not _UNSET else (str(ex["name"] or "") if ex else "")
        eff_ft = int(fetched_at_ms) if fetched_at_ms is not _UNSET else (int(ex["fetched_at_ms"] or 0) if ex else 0)
        if ex is None:
            conn.execute("INSERT INTO mc_users(channel_id, sender_id, name, fetched_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?)", (ch, sid, eff_name, eff_ft, ts))
        else:
            conn.execute("UPDATE mc_users SET name = ?, fetched_at_ms = ?, updated_at_ms = ? WHERE channel_id = ? AND sender_id = ?", (eff_name, eff_ft, ts, ch, sid))
        row = conn.execute("SELECT * FROM mc_users WHERE channel_id = ? AND sender_id = ?", (ch, sid)).fetchone()
    assert row is not None
    return _row_to_user(row)


def get_user_record(conn: sqlite3.Connection, channel_id: str, sender_id: str) -> dict[str, Any] | None:
    ch, sid = _s(channel_id), _s(sender_id)
    if not ch or not sid:
        return None
    row = conn.execute("SELECT * FROM mc_users WHERE channel_id = ? AND sender_id = ?", (ch, sid)).fetchone()
    return _row_to_user(row) if row is not None else None


# --- Persistent Monotonic Short IDs (`mc_short_ids`) ---


def allocate_short_id(conn: sqlite3.Connection, kind: str, channel_id: str, target_id: str, *, now_ms_val: int | None = None) -> str:
    """Allocate or return an append-only, never-reused short ID (`c#`, `u#`, `r#`)."""
    nk = _s(kind).lower()
    prefix = _SHORT_ID_PREFIXES.get(nk)
    if prefix is None:
        raise ValueError(f"Invalid short_id kind: {kind!r} (expected 'chat', 'user', or 'req').")
    eff_ch, tid = ("" if nk == "req" else _s(channel_id)), _s(target_id)
    if not tid:
        raise ValueError("target_id must not be empty.")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    for _ in range(5):
        try:
            with tx(conn):
                ex = conn.execute("SELECT short_id FROM mc_short_ids WHERE kind = ? AND channel_id = ? AND target_id = ?", (nk, eff_ch, tid)).fetchone()
                if ex is not None:
                    return str(ex["short_id"])
                nxt = int(conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM mc_short_ids WHERE kind = ?", (nk,)).fetchone()[0])
                sid = f"{prefix}{nxt}"
                conn.execute("INSERT INTO mc_short_ids(kind, seq, short_id, channel_id, target_id, created_at_ms) VALUES (?, ?, ?, ?, ?, ?)", (nk, nxt, sid, eff_ch, tid, ts))
                return sid
        except sqlite3.IntegrityError:
            row = conn.execute("SELECT short_id FROM mc_short_ids WHERE kind = ? AND channel_id = ? AND target_id = ?", (nk, eff_ch, tid)).fetchone()
            if row is not None:
                return str(row["short_id"])
    raise RuntimeError(f"Failed to allocate short_id for ({nk}, {eff_ch}, {tid})")


def resolve_short_id(conn: sqlite3.Connection, short_id: str) -> tuple[str, str, str] | None:
    """Resolve `c#`/`u#`/`r#` back to `(kind, channel_id, target_id)` or `None`."""
    sid = _s(short_id).lower()
    if not sid:
        return None
    row = conn.execute("SELECT kind, channel_id, target_id FROM mc_short_ids WHERE short_id = ?", (sid,)).fetchone()
    return (str(row["kind"]), str(row["channel_id"]), str(row["target_id"])) if row is not None else None


def lookup_short_id(conn: sqlite3.Connection, kind: str, channel_id: str, target_id: str) -> str | None:
    nk, tid = _s(kind).lower(), _s(target_id)
    if nk not in _SHORT_ID_PREFIXES or not tid:
        return None
    eff_ch = "" if nk == "req" else _s(channel_id)
    row = conn.execute("SELECT short_id FROM mc_short_ids WHERE kind = ? AND channel_id = ? AND target_id = ?", (nk, eff_ch, tid)).fetchone()
    return str(row["short_id"]) if row is not None else None


# --- ChannelPort v1.1 Query Adapters & TTL Caching ---


def _resolve_port_runtime(
    conn: sqlite3.Connection, plugin_manager: Any, channel_id: str, plugin_id: str,
    *, home: Path | None = None, deliverer: Any = None, action_handler: ChannelPortActionHandler | None = None,
) -> tuple[Path, Channel, ChannelPortActionHandler | None, bool]:
    if home is not None:
        eff_home = home
    elif isinstance(plugin_manager, (Path, str)):
        eff_home = resolve_home(plugin_manager)
    elif hasattr(plugin_manager, "home") and plugin_manager.home is not None:
        eff_home = resolve_home(plugin_manager.home)
    else:
        eff_home = resolve_home(None)

    channel = get_channel(conn, channel_id) or Channel(channel_id=_s(channel_id), plugin_id=_s(plugin_id), account_ref="default", enabled=True, config={})
    eff_dlv = deliverer or getattr(plugin_manager, "channel_deliverer", None)
    if eff_dlv is None and plugin_manager is not None and hasattr(plugin_manager, "get_port_handler"):
        eff_dlv = plugin_manager

    eff_h = action_handler
    if eff_h is None and callable(plugin_manager):
        eff_h = plugin_manager
    if eff_h is None and eff_dlv is not None and hasattr(eff_dlv, "get_port_handler"):
        eff_h = eff_dlv.get_port_handler(channel)
    if eff_h is None and plugin_manager is not None and hasattr(plugin_manager, "invoke"):
        inv_fn = plugin_manager.invoke
        eff_h = lambda ch, op, payload: inv_fn(ch.plugin_id, op, payload)

    has_legacy = bool(eff_h is None and eff_dlv is not None and hasattr(eff_dlv, "has_legacy_handler") and eff_dlv.has_legacy_handler(channel))
    return eff_home, channel, eff_h, has_legacy


def _config_conv_meta(channel: Channel, chat_id: str) -> tuple[str, str]:
    convs = channel.config.get("conversations") if isinstance(channel.config, dict) else None
    entry = convs.get(chat_id) if isinstance(convs, dict) else None
    return (_s(entry.get("label")), _s(entry.get("notes"))) if isinstance(entry, dict) else ("", "")


def ensure_chat_cached(
    conn: sqlite3.Connection, plugin_manager: Any, channel_id: str, plugin_id: str, chat_id: str,
    ttl_ms: int = DEFAULT_DIRECTORY_TTL_MS, *, home: Path | None = None, deliverer: Any = None,
    action_handler: ChannelPortActionHandler | None = None, allow_builtin_fallback: bool = True,
    now_ms_val: int | None = None, force_refresh: bool = False,
) -> dict[str, Any] | None:
    """Return cached `mc_chats` record, refreshing via `channel.get_chat` on miss/expiry (Fail-Open)."""
    ch, cid = _s(channel_id), _s(chat_id)
    if not ch or not cid:
        return None
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    eff_home, channel, eff_h, has_legacy = _resolve_port_runtime(conn, plugin_manager, ch, plugin_id, home=home, deliverer=deliverer, action_handler=action_handler)
    ex = get_chat_record(conn, ch, cid)
    cfg_lbl, cfg_notes = _config_conv_meta(channel, cid)
    if ex is None and (cfg_lbl or cfg_notes):
        ex = upsert_chat(conn, ch, cid, manual_label=cfg_lbl, manual_notes=cfg_notes, fetched_at_ms=0, now_ms_val=ts)
    if not force_refresh and ex is not None and ex["fetched_at_ms"] > 0 and (ts - ex["fetched_at_ms"]) < int(ttl_ms):
        return ex
    if not has_legacy:
        try:
            out = dispatch_channel_action(conn, eff_home, channel, "channel.get_chat", {"channelId": ch, "chat_id": cid, "chatId": cid}, fallback_deliver=False, action_handler=eff_h, allow_builtin_fallback=allow_builtin_fallback)
            res = out.get("result") if (isinstance(out, dict) and isinstance(out.get("result"), dict)) else out
            if isinstance(out, dict) and out.get("ok") is not False and isinstance(res, dict) and res.get("ok") is not False:
                rname = _s(res.get("name"))
                raw_mc = res.get("member_count") if "member_count" in res else res.get("memberCount")
                mc_arg = raw_mc if (raw_mc is not None and not isinstance(raw_mc, bool)) else _UNSET
                return upsert_chat(
                    conn, ch, cid, name=rname or (ex["name"] if ex else ""), member_count=mc_arg,
                    manual_label=cfg_lbl if (ex is None and cfg_lbl) else _UNSET,
                    manual_notes=cfg_notes if (ex is None and cfg_notes) else _UNSET, fetched_at_ms=ts, now_ms_val=ts,
                )
        except Exception:
            pass
    return ({**ex, "stale": True} if ex is not None else {"channel_id": ch, "chat_id": cid, "name": "", "member_count": None, "manual_label": cfg_lbl, "manual_notes": cfg_notes, "fetched_at_ms": 0, "updated_at_ms": ts, "stale": True})


def ensure_user_cached(
    conn: sqlite3.Connection, plugin_manager: Any, channel_id: str, plugin_id: str, sender_id: str,
    ttl_ms: int = DEFAULT_DIRECTORY_TTL_MS, *, home: Path | None = None, deliverer: Any = None,
    action_handler: ChannelPortActionHandler | None = None, allow_builtin_fallback: bool = True,
    now_ms_val: int | None = None, force_refresh: bool = False,
) -> dict[str, Any] | None:
    """Return cached `mc_users` record, refreshing via `channel.get_user` on miss/expiry (Fail-Open, no `avatar`)."""
    ch, sid = _s(channel_id), _s(sender_id)
    if not ch or not sid:
        return None
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    eff_home, channel, eff_h, has_legacy = _resolve_port_runtime(conn, plugin_manager, ch, plugin_id, home=home, deliverer=deliverer, action_handler=action_handler)
    ex = get_user_record(conn, ch, sid)
    if not force_refresh and ex is not None and ex["fetched_at_ms"] > 0 and (ts - ex["fetched_at_ms"]) < int(ttl_ms):
        return ex
    if not has_legacy:
        try:
            out = dispatch_channel_action(conn, eff_home, channel, "channel.get_user", {"channelId": ch, "sender_id": sid, "senderId": sid}, fallback_deliver=False, action_handler=eff_h, allow_builtin_fallback=allow_builtin_fallback)
            res = out.get("result") if (isinstance(out, dict) and isinstance(out.get("result"), dict)) else out
            if isinstance(out, dict) and out.get("ok") is not False and isinstance(res, dict) and res.get("ok") is not False:
                rname = _s(res.get("name"))
                rec = upsert_user(conn, ch, sid, name=rname or (ex["name"] if ex else ""), fetched_at_ms=ts, now_ms_val=ts)
                if isinstance(res.get("is_owner"), bool):
                    rec["is_owner"] = res["is_owner"]
                return rec
        except Exception:
            pass
    return ({**ex, "stale": True} if ex is not None else {"channel_id": ch, "sender_id": sid, "name": "", "fetched_at_ms": 0, "updated_at_ms": ts, "stale": True})


def fetch_channel_messages(
    conn: sqlite3.Connection, plugin_manager: Any, channel_id: str, plugin_id: str, chat_id: str,
    cursor: str | None = None, limit: int = 20, *, home: Path | None = None, deliverer: Any = None,
    action_handler: ChannelPortActionHandler | None = None, allow_builtin_fallback: bool = True,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Check `portCapabilities['get_messages']`, fetch opaque-cursor history, and opportunistically warm caches."""
    ch, cid = _s(channel_id), _s(chat_id)
    if not ch or not cid:
        return {"ok": False, "errorCode": "INVALID_ARGS", "error": "channel_id and chat_id are required."}
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    eff_home, channel, eff_h, has_legacy = _resolve_port_runtime(conn, plugin_manager, ch, plugin_id, home=home, deliverer=deliverer, action_handler=action_handler)
    if has_legacy or resolve_channel_capabilities(conn, eff_home, channel, action_handler=eff_h, allow_builtin_fallback=allow_builtin_fallback, force_refresh=(eff_h is not None)).get("get_messages") is not True:
        return {"ok": False, "errorCode": "CAPABILITY_UNSUPPORTED", "error": f"Channel {ch!r} does not advertise get_messages capability."}
    payload: dict[str, Any] = {"channelId": ch, "chat_id": cid, "chatId": cid, "limit": max(1, min(int(limit), 100))}
    if (clean_cursor := _s(cursor)):
        payload["cursor"] = clean_cursor
    try:
        out = dispatch_channel_action(conn, eff_home, channel, "channel.get_messages", payload, fallback_deliver=False, action_handler=eff_h, allow_builtin_fallback=allow_builtin_fallback)
    except Exception as exc:
        return {"ok": False, "errorCode": _s(getattr(exc, "error_code", "")) or "CHANNEL_ERROR", "error": str(exc)}
    res = out.get("result") if (isinstance(out, dict) and isinstance(out.get("result"), dict)) else out
    if not isinstance(out, dict) or out.get("ok") is False or not isinstance(res, dict) or res.get("ok") is False:
        err_src = res if (isinstance(res, dict) and res.get("ok") is False) else (out if isinstance(out, dict) else {})
        return {"ok": False, "errorCode": _s(err_src.get("errorCode")) or "CHANNEL_ERROR", "error": _s(err_src.get("error")) or "channel.get_messages failed"}

    raw_msgs = res.get("messages") if isinstance(res.get("messages"), list) else []
    sanitized_msgs = [{k: v for k, v in m.items() if k != "seq"} for m in raw_msgs if isinstance(m, dict)]
    raw_next = res.get("next_cursor") if "next_cursor" in res else res.get("nextCursor")
    next_cursor = _s(raw_next) if isinstance(raw_next, str) and _s(raw_next) else None
    raw_end = res.get("is_end") if "is_end" in res else res.get("isEnd")
    is_end = bool(raw_end) if raw_end is not None else (next_cursor is None)
    try:
        chat_meta = res.get("chat") if isinstance(res.get("chat"), dict) else {}
        if (chat_name := _s(res.get("chat_name") or res.get("chatName") or chat_meta.get("name"))):
            upsert_chat(conn, ch, cid, name=chat_name, fetched_at_ms=ts, now_ms_val=ts)
        for msg in sanitized_msgs:
            msid = _s(msg.get("sender_id") or msg.get("senderId") or msg.get("from_userid"))
            mname = _s(msg.get("sender_name") or msg.get("senderName")) or (_s(msg["sender"].get("name")) if isinstance(msg.get("sender"), dict) else "")
            if msid and mname:
                upsert_user(conn, ch, msid, name=mname, fetched_at_ms=ts, now_ms_val=ts)
    except Exception:
        pass
    return {"ok": True, "channel_id": ch, "chat_id": cid, "messages": sanitized_msgs, "next_cursor": next_cursor, "is_end": is_end}


def resolve_prompt_directory_context(
    conn: sqlite3.Connection, home: Path, channel: Channel | None, envelope: Envelope,
    *, deliverer: Any = None, ttl_ms: int = DEFAULT_DIRECTORY_TTL_MS, now_ms_val: int | None = None,
) -> dict[str, str]:
    """Fail-Open enrichment of chat name, user nickname, and monotonic short IDs for external & internal prompts."""
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    out: dict[str, str] = {}
    if channel is None:
        try:
            if _s(envelope.correlation_id):
                out["req_short_id"] = allocate_short_id(conn, "req", "", envelope.correlation_id, now_ms_val=ts)
        except Exception:
            pass
        return out
    origin = envelope.origin if isinstance(envelope.origin, dict) else {}
    reply_route = envelope.reply_route if isinstance(envelope.reply_route, dict) else {}
    meta = (envelope.content or {}).get("metadata") if isinstance(envelope.content, dict) else {}
    meta = meta if isinstance(meta, dict) else {}
    chat_id = _s(origin.get("conversationId") or reply_route.get("conversationId") or reply_route.get("destination") or meta.get("chatid"))
    sender_id = _s(origin.get("fromUserId") or origin.get("senderId") or meta.get("from_userid"))
    out: dict[str, str] = {}
    try:
        if chat_id:
            chat_rec = ensure_chat_cached(conn, deliverer, channel.channel_id, channel.plugin_id, chat_id, ttl_ms=ttl_ms, home=home, deliverer=deliverer, now_ms_val=ts)
            out["chat_short_id"] = allocate_short_id(conn, "chat", channel.channel_id, chat_id, now_ms_val=ts)
            if isinstance(chat_rec, dict):
                out["chat_name"], out["chat_manual_label"], out["chat_manual_notes"] = _s(chat_rec.get("name")), _s(chat_rec.get("manual_label")), _s(chat_rec.get("manual_notes"))
        if sender_id:
            user_rec = ensure_user_cached(conn, deliverer, channel.channel_id, channel.plugin_id, sender_id, ttl_ms=ttl_ms, home=home, deliverer=deliverer, now_ms_val=ts)
            out["user_short_id"] = allocate_short_id(conn, "user", channel.channel_id, sender_id, now_ms_val=ts)
            out["user_name"] = (_s(user_rec.get("name")) if isinstance(user_rec, dict) else "") or _s(origin.get("senderName") or origin.get("sender_name") or meta.get("sender_name"))
        if _s(envelope.correlation_id):
            out["req_short_id"] = allocate_short_id(conn, "req", "", envelope.correlation_id, now_ms_val=ts)
    except Exception:
        pass
    return out


__all__ = [
    "DEFAULT_DIRECTORY_TTL_MS", "allocate_short_id", "backfill_chats_from_channel_config",
    "ensure_chat_cached", "ensure_user_cached", "fetch_channel_messages", "get_chat_record",
    "get_user_record", "has_channel_owners", "is_channel_owner", "list_chats", "list_owners", "lookup_short_id",
    "remove_owner", "resolve_channel_is_owner", "resolve_prompt_directory_context", "resolve_short_id", "upsert_chat",
    "upsert_owner", "upsert_user",
]
