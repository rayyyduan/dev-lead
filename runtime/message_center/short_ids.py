"""Monotonic short-ID formatting & resolution over `mc_short_ids` (`group_N`/`dm_N`, int `user_id`/`message_id`).

Reuses the existing append-only `mc_short_ids` table (`kind IN ('chat', 'user', 'req')`) with zero new tables.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from core.errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError
from core.utils import jloads

from .directory_store import allocate_short_id
from .models import Channel

_CHAT_SHORT_RE = re.compile(r"^(group|dm)_([1-9]\d*)$", re.IGNORECASE)
_LEGACY_CHAT_SHORT_RE = re.compile(r"^c([1-9]\d*)$", re.IGNORECASE)
_INT_ID_RE = re.compile(r"^[1-9]\d*$")
_LEGACY_REQ_SHORT_RE = re.compile(r"^r([1-9]\d*)$", re.IGNORECASE)
_LEGACY_USER_SHORT_RE = re.compile(r"^u([1-9]\d*)$", re.IGNORECASE)


def _extract_seq_from_short_id(short_id: str) -> int:
    clean = str(short_id or "").strip()
    if len(clean) >= 2 and clean[0].isalpha() and clean[1:].isdigit():
        return int(clean[1:])
    if clean.isdigit():
        return int(clean)
    raise ValueError(f"Cannot extract integer seq from short_id {short_id!r}")


def allocate_short_seq(
    conn: sqlite3.Connection,
    kind: str,
    channel_id: str,
    target_id: str,
    *,
    now_ms_val: int | None = None,
) -> int:
    """Allocate or fetch the monotonic, never-reused integer `seq` in `mc_short_ids`."""
    sid = allocate_short_id(conn, kind, channel_id, target_id, now_ms_val=now_ms_val)
    return _extract_seq_from_short_id(sid)


def format_chat_short_id(seq: int, *, is_group: bool) -> str:
    """Format a monotonic `kind='chat'` sequence number as `group_<N>` or `dm_<N>`."""
    return f"group_{int(seq)}" if is_group else f"dm_{int(seq)}"


def allocate_chat_short_id(
    conn: sqlite3.Connection,
    channel_id: str,
    raw_chat_id: str,
    *,
    is_group: bool,
    now_ms_val: int | None = None,
) -> tuple[str, int]:
    """Allocate/fetch `(formatted_chat_id, seq)` using the shared monotonic `kind='chat'` pool."""
    seq = allocate_short_seq(conn, "chat", channel_id, raw_chat_id, now_ms_val=now_ms_val)
    return format_chat_short_id(seq, is_group=is_group), seq


def allocate_user_short_id(
    conn: sqlite3.Connection,
    channel_id: str,
    raw_user_id: str,
    *,
    now_ms_val: int | None = None,
) -> int:
    """Allocate/fetch the monotonic integer `user_id` (`kind='user'`)."""
    return allocate_short_seq(conn, "user", channel_id, raw_user_id, now_ms_val=now_ms_val)


def allocate_message_short_id(
    conn: sqlite3.Connection,
    correlation_id: str,
    *,
    now_ms_val: int | None = None,
) -> int:
    """Allocate/fetch the monotonic integer `message_id` (`kind='req'`)."""
    return allocate_short_seq(conn, "req", "", correlation_id, now_ms_val=now_ms_val)


def parse_chat_short_ref(raw: str) -> tuple[str, int] | None:
    """Parse `group_N`, `dm_N`, or legacy `cN` into `(prefix_kind, seq)` or `None`."""
    clean = str(raw or "").strip()
    if not clean:
        return None
    if m := _CHAT_SHORT_RE.match(clean):
        return m.group(1).lower(), int(m.group(2))
    if m := _LEGACY_CHAT_SHORT_RE.match(clean):
        return "c", int(m.group(1))
    return None


def is_chat_short_syntax(raw: str) -> bool:
    return parse_chat_short_ref(raw) is not None


def resolve_chat_short_ref(conn: sqlite3.Connection, raw: str) -> tuple[str, str, int] | None:
    """Resolve `group_N`, `dm_N`, or legacy `cN` via `mc_short_ids(kind='chat', seq=N)` -> `(channel_id, raw_chat_id, seq)`."""
    parsed = parse_chat_short_ref(raw)
    if parsed is None:
        return None
    _prefix, seq = parsed
    row = conn.execute(
        "SELECT channel_id, target_id, seq FROM mc_short_ids WHERE kind = 'chat' AND seq = ?",
        (seq,),
    ).fetchone()
    if row is None:
        return None
    return str(row["channel_id"]), str(row["target_id"]), int(row["seq"])


def parse_message_short_seq(raw: int | str) -> int | None:
    """Parse integer `12`, numeric string `'12'`, or legacy `'r12'` into integer `seq`."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    clean = str(raw or "").strip()
    if not clean:
        return None
    if _INT_ID_RE.match(clean):
        return int(clean)
    if m := _LEGACY_REQ_SHORT_RE.match(clean):
        return int(m.group(1))
    return None


def parse_user_short_seq(raw: int | str) -> int | None:
    """Parse integer `7`, numeric string `'7'`, or legacy `'u7'` into integer `seq`."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    clean = str(raw or "").strip()
    if not clean:
        return None
    if _INT_ID_RE.match(clean):
        return int(clean)
    if m := _LEGACY_USER_SHORT_RE.match(clean):
        return int(m.group(1))
    return None


def resolve_message_ref(conn: sqlite3.Connection, raw_ref: int | str) -> str:
    """Resolve integer `12`, `'12'`, legacy `'r12'`, or raw `'req-...'`/`'msg-...'` to correlation/message ID."""
    if isinstance(raw_ref, bool):
        raise KernelError(ERROR_INVALID_ARGS, "Invalid message_id: boolean is not allowed.")
    clean = str(raw_ref or "").strip()
    if not clean:
        return ""
    seq = parse_message_short_seq(raw_ref)
    if seq is not None:
        row = conn.execute(
            "SELECT target_id FROM mc_short_ids WHERE kind = 'req' AND seq = ?",
            (seq,),
        ).fetchone()
        if row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Unknown message_id short reference: {clean!r}")
        return str(row["target_id"])
    # Reject non-req short IDs like `c1` / `u1` / `group_1` / `dm_1` explicitly.
    if parse_chat_short_ref(clean) is not None or _LEGACY_USER_SHORT_RE.match(clean):
        raise KernelError(ERROR_INVALID_ARGS, f"Short ID {clean!r} does not refer to a message/request.")
    return clean


def infer_chat_is_group(
    conn: sqlite3.Connection,
    channel_id: str,
    raw_chat_id: str,
    *,
    chat_record: dict[str, Any] | None = None,
) -> bool:
    """Infer whether `(channel_id, raw_chat_id)` is a group chat from recent messages, bindings, or chat metadata."""
    ch, cid = str(channel_id or "").strip(), str(raw_chat_id or "").strip()
    if ch and cid:
        row = conn.execute(
            "SELECT m.origin_json, m.reply_route_json "
            "FROM mc_messages m "
            "JOIN mc_threads t ON t.thread_id = m.thread_id "
            "WHERE t.channel_id = ? AND t.conversation_key = ? "
            "ORDER BY m.created_at_ms DESC LIMIT 1",
            (ch, cid),
        ).fetchone()
        if row is not None:
            origin = jloads(row["origin_json"], {})
            route = jloads(row["reply_route_json"], {})
            if isinstance(origin, dict) or isinstance(route, dict):
                ct = str(
                    (origin.get("chatType") if isinstance(origin, dict) else "")
                    or (origin.get("chattype") if isinstance(origin, dict) else "")
                    or (origin.get("conversationType") if isinstance(origin, dict) else "")
                    or (route.get("chatType") if isinstance(route, dict) else "")
                    or (route.get("conversationType") if isinstance(route, dict) else "")
                    or ""
                ).strip().lower()
                if ct == "group":
                    return True
                if ct in ("direct", "single"):
                    return False

        bind_rows = conn.execute(
            "SELECT match_json FROM mc_bindings WHERE channel_id = ? AND enabled = 1",
            (ch,),
        ).fetchall()
        for br in bind_rows:
            match_obj = jloads(br["match_json"], {})
            if not isinstance(match_obj, dict):
                continue
            conv_ids = match_obj.get("conversationIds")
            conv_types = [str(x).strip().lower() for x in (match_obj.get("conversationTypes") or [])]
            if isinstance(conv_ids, list) and cid in conv_ids:
                if "group" in conv_types and not any(t in conv_types for t in ("direct", "single")):
                    return True
                if any(t in conv_types for t in ("direct", "single")) and "group" not in conv_types:
                    return False

    rec = chat_record
    if rec is None and ch and cid:
        r = conn.execute(
            "SELECT name, member_count, manual_label FROM mc_chats WHERE channel_id = ? AND chat_id = ?",
            (ch, cid),
        ).fetchone()
        if r is not None:
            rec = {"name": r["name"], "member_count": r["member_count"], "manual_label": r["manual_label"]}
    if isinstance(rec, dict):
        mc = rec.get("member_count")
        if isinstance(mc, int) and not isinstance(mc, bool):
            return mc > 2
        if str(rec.get("name") or "").strip() or str(rec.get("manual_label") or "").strip():
            return True
    return False


def resolve_channel_name(
    channel: Channel | None = None,
    *,
    channel_id: str = "",
    origin: dict[str, Any] | None = None,
    channel_config: dict[str, Any] | None = None,
) -> str:
    """Resolve concise channel name (`provider` first, else strip `-default` suffix from `channel_id`)."""
    orig = origin if isinstance(origin, dict) else {}
    cfg = channel.config if (channel is not None and isinstance(channel.config, dict)) else (
        channel_config if isinstance(channel_config, dict) else {}
    )
    for cand in (
        orig.get("provider"),
        getattr(channel, "provider", None) if channel is not None else None,
        cfg.get("provider"),
    ):
        clean = str(cand or "").strip()
        if clean:
            return clean
    eff_id = str((channel.channel_id if channel is not None else "") or channel_id or orig.get("channelId") or "").strip()
    if eff_id.endswith("-default") and len(eff_id) > len("-default"):
        return eff_id[: -len("-default")]
    return eff_id or "channel"


__all__ = [
    "allocate_chat_short_id",
    "allocate_message_short_id",
    "allocate_short_seq",
    "allocate_user_short_id",
    "format_chat_short_id",
    "infer_chat_is_group",
    "is_chat_short_syntax",
    "parse_chat_short_ref",
    "parse_message_short_seq",
    "parse_user_short_seq",
    "resolve_channel_name",
    "resolve_chat_short_ref",
    "resolve_message_ref",
]
