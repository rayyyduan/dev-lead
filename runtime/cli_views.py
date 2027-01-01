"""Compact CLI output projections for high-frequency read commands.

Used only at the CLI presentation boundary (`runtime/cli_handlers.py` and
`runtime/message_center/comm_shortcuts.py`, shared by UDS `_op_cli`).
Internal store, service, MCP, and panel APIs continue returning full objects.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

from typing import Any

_ATTACHMENT_COMPACT_KEYS = (
    "type", "name", "filename", "path", "url",
    "mime_type", "mimeType", "size", "file_id", "media_id",
    "error", "skipped", "skipped_reason",
)
_ATTACHMENT_SKIP_KEYS = frozenset({"raw", "data", "base64", "content_bytes"})
_NON_TEXT_MEDIA_KEYS = ("image", "file", "voice", "video", "mixed", "card", "url", "media_id")
_TIMESTAMP_KEYS = ("timestamp_ms", "timestampMs", "ts_ms", "create_time_ms", "created_at_ms", "timestamp")


def _s(val: Any) -> str:
    return "" if val is None else str(val).strip()


def _first_str(*vals: Any) -> str:
    return next((s for v in vals if (s := _s(v))), "")


def _is_empty(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return not val.strip()
    return isinstance(val, (list, dict, tuple, set)) and len(val) == 0


def _prune_empty_dict(data: dict[str, Any], *, drop_keys: frozenset[str] = frozenset()) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in data.items():
        if k in drop_keys:
            continue
        if isinstance(v, dict):
            if (nested := _prune_empty_dict(v)):
                out[k] = nested
        elif isinstance(v, list):
            cleaned = [
                c for item in v if not _is_empty(item)
                and not _is_empty(c := (_prune_empty_dict(item) if isinstance(item, dict) else item))
            ]
            if cleaned:
                out[k] = cleaned
        elif not _is_empty(v):
            out[k] = v
    return out


def _compact_child_stats(stats: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(stats, dict) or int(stats.get("total") or 0) <= 0:
        return None
    out: dict[str, Any] = {"done": int(stats.get("done") or 0), "total": int(stats.get("total") or 0)}
    for k in ("working", "waiting", "needs_you", "planned", "canceled"):
        if (cnt := int(stats.get(k) or 0)) > 0:
            out[k] = cnt
    if stats.get("has_stalled_or_failed"):
        out["has_stalled_or_failed"] = True
    return out


def compact_task_view(
    task: dict[str, Any],
    *,
    include_lead: bool = False,
    child_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Project a task record to the compact `task list` CLI view."""
    out: dict[str, Any] = {"id": _s(task.get("id"))}
    if include_lead:
        out["lead_name"] = _s(task.get("lead_name"))
    if (parent_id := _s(task.get("parent_id"))):
        out["parent_id"] = parent_id
    out.update({
        "code": _s(task.get("code")),
        "state": _s(task.get("state")),
        "version": int(task.get("version") or 1),
        "title": str(task.get("title") or ""),
        "agent_id": _s(task.get("agent_id")),
        "verification_level": _s(task.get("verification_level")),
        "summary_path": _s(task.get("summary_path")),
        "updated_at_ms": task.get("updated_at_ms"),
    })
    if (state_note := _s(task.get("state_note"))):
        out["state_note"] = state_note
    if (children := _compact_child_stats(child_stats or task.get("child_stats"))):
        out["children"] = children
    return out


def compact_tasks_view(
    tasks: list[dict[str, Any]],
    *,
    include_lead: bool = False,
    stats_by_id: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    stats_map = stats_by_id or {}
    return [
        compact_task_view(t, include_lead=include_lead, child_stats=stats_map.get(_s(t.get("id"))))
        for t in tasks if isinstance(t, dict)
    ]


def compact_decision_option(option: Any) -> str:
    """Project a decision option into a concise readable label without dropping key/text."""
    if isinstance(option, str):
        return option.strip()
    if not isinstance(option, dict):
        return _s(option)
    key = _first_str(option.get("key"), option.get("id"))
    label = _first_str(option.get("label"), option.get("text"), option.get("title"), option.get("detail"))
    if bool(option.get("recommended", False)) and label and "推荐" not in label and "recommended" not in label.lower():
        label = f"{label}（推荐）"
    return f"{key}: {label}" if (key and label) else (label or key)


def compact_decision_view(decision: dict[str, Any], *, include_lead: bool = False) -> dict[str, Any]:
    """Project a decision record to the compact `decision list` CLI view."""
    raw_opts = decision.get("options") if isinstance(decision.get("options"), list) else []
    out: dict[str, Any] = {"decision_id": _s(decision.get("decision_id"))}
    if include_lead:
        out["lead_name"] = _s(decision.get("lead_name"))
    if (task_id := _s(decision.get("task_id"))):
        out["task_id"] = task_id
    out.update({
        "title": str(decision.get("title") or ""),
        "status": _s(decision.get("status")),
        "version": int(decision.get("version") or 1),
        "options": [lbl for opt in raw_opts if (lbl := compact_decision_option(opt))],
        "updated_at_ms": decision.get("updated_at_ms"),
    })
    return out


def compact_decisions_view(decisions: list[dict[str, Any]], *, include_lead: bool = False) -> list[dict[str, Any]]:
    return [compact_decision_view(d, include_lead=include_lead) for d in decisions if isinstance(d, dict)]


def compact_comm_chat_view(chat: dict[str, Any]) -> dict[str, Any]:
    """Project a `comm chats` entry into its compact CLI view."""
    out: dict[str, Any] = {
        "chat_id": _s(chat.get("chat_id")),
        "channel_id": _s(chat.get("channel_id") or chat.get("channelId")),
        "name": str(chat.get("name") or ""),
    }
    raw_mc = chat["member_count"] if "member_count" in chat else chat.get("memberCount")
    if raw_mc is not None and not isinstance(raw_mc, bool):
        out["member_count"] = raw_mc
    if (label := _s(chat.get("label") or chat.get("manualLabel") or chat.get("manual_label"))):
        out["label"] = label
    if (notes := _s(chat.get("notes") or chat.get("manualNotes") or chat.get("manual_notes"))):
        out["notes"] = notes
    return out


def compact_comm_chats_result(result: dict[str, Any]) -> dict[str, Any]:
    raw_chats = result.get("chats") if isinstance(result.get("chats"), list) else []
    chats = [compact_comm_chat_view(c) for c in raw_chats if isinstance(c, dict)]
    return {"ok": bool(result.get("ok", True)), "count": len(chats), "chats": chats}


def _compact_attachment(att: Any) -> Any:
    if isinstance(att, str):
        return att.strip() or None
    if not isinstance(att, dict):
        return None
    picked: dict[str, Any] = {}
    for k in _ATTACHMENT_COMPACT_KEYS:
        if k in att:
            v = att[k]
            if k == "skipped":
                if v is True:
                    picked["skipped"] = True
            elif not _is_empty(v):
                picked["mime_type" if k == "mimeType" else k] = v
    return picked or _prune_empty_dict(att, drop_keys=_ATTACHMENT_SKIP_KEYS) or None


def _extract_compact_attachments(msg: dict[str, Any], content_dict: dict[str, Any] | None) -> list[Any]:
    raw_msg_atts = msg.get("attachments") if isinstance(msg.get("attachments"), list) else []
    raw_items: list[Any] = list(raw_msg_atts)
    if content_dict is not None and isinstance(content_dict.get("attachments"), list):
        content_atts = content_dict["attachments"]
        if content_atts != raw_msg_atts:
            raw_items.extend(content_atts)
    out: list[Any] = []
    for att in raw_items:
        comp = _compact_attachment(att)
        if comp is not None and comp not in out:
            out.append(comp)
    return out


def compact_comm_history_message(msg: dict[str, Any]) -> dict[str, Any]:
    """Project a single `comm history` message into its compact CLI view."""
    out: dict[str, Any] = {}
    if (mid := _first_str(msg.get("message_id"), msg.get("messageId"), msg.get("id"))):
        out["message_id"] = mid

    sender_obj = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
    sid = _first_str(msg.get("sender_id"), msg.get("senderId"), msg.get("from_userid"), sender_obj.get("id"), sender_obj.get("sender_id"))
    sname = _first_str(msg.get("sender_name"), msg.get("senderName"), sender_obj.get("name"))
    if sid:
        out["sender_id"] = sid
    if sname and sname != sid:
        out["sender_name"] = sname

    raw_content = msg.get("content")
    content_dict = raw_content if isinstance(raw_content, dict) else None
    raw_text = msg.get("text")
    has_text = isinstance(raw_text, str) and bool(raw_text.strip())
    if not has_text and content_dict is not None:
        raw_text = content_dict.get("text")
    elif not has_text and isinstance(raw_content, str):
        raw_text = raw_content
    text = raw_text if isinstance(raw_text, str) and raw_text.strip() else ""
    if text:
        out["text"] = text

    compact_content: dict[str, Any] = {}
    if content_dict is not None:
        compact_content = _prune_empty_dict(content_dict, drop_keys=frozenset({"text", "attachments"}))
        if text and set(compact_content) == {"type"} and _s(compact_content.get("type")).lower() in ("text", "markdown"):
            compact_content = {}
    mtype = _first_str(msg.get("msgtype"), msg.get("type"))
    if mtype and mtype.lower() not in ("text", "markdown") and "type" not in compact_content:
        compact_content["type"] = mtype
    for mk in _NON_TEXT_MEDIA_KEYS:
        if mk in compact_content:
            continue
        mv = msg.get(mk)
        cleaned = _prune_empty_dict(mv) if isinstance(mv, dict) else mv
        if not _is_empty(cleaned):
            compact_content[mk] = cleaned
    if compact_content:
        out["content"] = compact_content
    if (atts := _extract_compact_attachments(msg, content_dict)):
        out["attachments"] = atts

    for tk in _TIMESTAMP_KEYS:
        tv = msg.get(tk)
        if tv is not None and not isinstance(tv, bool) and tv != "":
            out["timestamp_ms"] = tv
            break

    raw_mentioned = msg.get("mentioned") if "mentioned" in msg else (msg.get("is_mentioned") if "is_mentioned" in msg else msg.get("isMentioned"))
    if raw_mentioned is True:
        out["mentioned"] = True

    raw_reply = msg.get("reply_to") if "reply_to" in msg else (msg.get("replyTo") if "replyTo" in msg else msg.get("quote"))
    if isinstance(raw_reply, str) and raw_reply.strip():
        out["reply_to"] = raw_reply.strip()
    elif isinstance(raw_reply, dict) and (cleaned_reply := _prune_empty_dict(raw_reply)):
        out["reply_to"] = cleaned_reply
    return out


def compact_comm_history_result(result: dict[str, Any]) -> dict[str, Any]:
    raw_msgs = result.get("messages") if isinstance(result.get("messages"), list) else []
    msgs = [compact_comm_history_message(m) for m in raw_msgs if isinstance(m, dict)]
    out: dict[str, Any] = {"ok": bool(result.get("ok", True)), "chat_id": _s(result.get("chat_id")), "count": len(msgs), "messages": msgs}
    raw_next = result.get("next_cursor") if "next_cursor" in result else result.get("nextCursor")
    if isinstance(raw_next, str) and raw_next.strip():
        out["next_cursor"] = raw_next.strip()
    raw_end = result.get("is_end") if "is_end" in result else result.get("isEnd")
    out["is_end"] = bool(raw_end) if raw_end is not None else ("next_cursor" not in out)
    return out


__all__ = [
    "compact_comm_chat_view", "compact_comm_chats_result",
    "compact_comm_history_message", "compact_comm_history_result",
    "compact_decision_option", "compact_decision_view", "compact_decisions_view",
    "compact_task_view", "compact_tasks_view",
]
