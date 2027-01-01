"""Channel-agnostic inbound context normalization, quote parsing, conversation metadata, and binding filters.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from core.errors import ERROR_INVALID_ARGS, KernelError
from core.schema import tx
from core.utils import jdumps, jloads, now_ms

from .models import (
    ERR_CHANNEL_NOT_FOUND, ERR_INVALID_MESSAGE, Binding, Channel, InboundEvent, ResolvedRoute,
    normalize_chat_type, normalize_inbound_attachments, sanitize_inbound_id,
)

MAX_QUOTE_TEXT_LEN, MAX_LABEL_LEN, MAX_NOTES_LEN = 500, 80, 240
MAX_QUOTE_ATTACHMENTS, MAX_QUOTE_SENDER_LEN, MAX_SENDER_NAME_LEN = 8, 64, 64

_QUOTE_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
_LINE_SEP_RE = re.compile(r"\r\n|[\r\n\u2028\u2029\x85]")
_UNSAFE_SINGLE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_UNSAFE_MULTI_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_SENDER_NAME_STRIP_RE = re.compile(r'[\[\]"`]+')
_MATCH_CONV_TYPE_ALIASES: dict[str, str] = {
    "direct": "direct", "single": "direct", "group": "group", "channel": "channel", "thread": "thread", "*": "*",
}
_QUOTE_MEDIA_LABELS: dict[str, str] = {
    "image": "[图片]", "file": "[文件]", "video": "[视频]", "voice": "[语音]", "location": "[位置]", "link": "[链接]",
}
VALID_INBOUND_TRIGGERS: frozenset[str] = frozenset({"passive_watch", "mention", "direct"})


def parse_inbound_trigger(raw_trigger: Any = None, raw_is_mention: Any = None) -> tuple[str, bool]:
    """Normalize optional inbound `(trigger, is_mention)` with strict bool typing and backward-compatible defaults."""
    norm_trigger = raw_trigger.strip().lower() if isinstance(raw_trigger, str) else ""
    if norm_trigger not in VALID_INBOUND_TRIGGERS:
        norm_trigger = ""
    if raw_is_mention is False or norm_trigger == "passive_watch":
        return "passive_watch", False
    return norm_trigger, True


def extract_inbound_trigger(primary: dict[str, Any] | None, fallback: dict[str, Any] | None = None) -> tuple[str, bool]:
    """Extract and normalize `(trigger, is_mention)` from primary payload and optional fallback metadata."""
    raw_is_mention: Any = None
    raw_trigger: str = ""
    for src in (primary, fallback):
        if not isinstance(src, dict):
            continue
        for mk in ("is_mention", "isMention"):
            if mk in src:
                val = src.get(mk)
                if val is False:
                    raw_is_mention = False
                elif raw_is_mention is None:
                    raw_is_mention = val
        if "trigger" in src:
            tv = src.get("trigger")
            cand = tv.strip().lower() if isinstance(tv, str) else ""
            if cand in VALID_INBOUND_TRIGGERS and (not raw_trigger or cand == "passive_watch"):
                raw_trigger = cand
    return parse_inbound_trigger(raw_trigger, raw_is_mention)


def is_passive_event(event: InboundEvent) -> bool:
    """Return True when an `InboundEvent` represents a passive-watch (non-mention) inbound message."""
    top: dict[str, Any] = {}
    if event.is_mention is not None:
        top["is_mention"] = event.is_mention
    if isinstance(event.trigger, str) and event.trigger.strip():
        top["trigger"] = event.trigger
    meta = event.metadata if isinstance(event.metadata, dict) else None
    _, is_mention = extract_inbound_trigger(top, meta)
    return not is_mention


def is_passive_inbound(envelope: Any) -> bool:
    """Return True when an `Envelope` represents a passive-watch inbound message (checks origin then metadata)."""
    origin = getattr(envelope, "origin", None)
    content = getattr(envelope, "content", None)
    meta = content.get("metadata") if isinstance(content, dict) and isinstance(content.get("metadata"), dict) else None
    _, is_mention = extract_inbound_trigger(origin if isinstance(origin, dict) else None, meta)
    return not is_mention


def _strip_ctrl_single_line(raw: Any, *, max_len: int) -> str:
    if not isinstance(raw, str):
        return ""
    norm = _LINE_SEP_RE.sub(" ", raw).replace("\t", " ")
    collapsed = re.sub(r"\s+", " ", _UNSAFE_SINGLE_RE.sub("", norm)).strip()
    if not collapsed:
        return ""
    return (collapsed[: max(1, max_len - 1)].rstrip() + "…") if len(collapsed) > max_len else collapsed


def _strip_ctrl_multiline(raw: Any, *, max_len: int) -> str:
    if not isinstance(raw, str):
        return ""
    norm = _LINE_SEP_RE.sub("\n", raw).replace("\t", " ")
    cleaned = _UNSAFE_MULTI_RE.sub("", norm)
    # Collapse blank lines so stored quote text can never embed raw `\n\n` paragraph breaks.
    text = "\n".join(line.strip() for line in cleaned.split("\n") if line.strip()).strip()
    if not text:
        return ""
    return (text[: max(1, max_len - 1)].rstrip() + "…") if len(text) > max_len else text


def sanitize_conversation_label(raw: Any) -> str:
    """Fail-Safe sanitize an optional conversation display label (single-line, bounded)."""
    return _strip_ctrl_single_line(raw, max_len=MAX_LABEL_LEN)


def sanitize_conversation_notes(raw: Any) -> str:
    """Fail-Safe sanitize optional conversation notes/instructions (single-line, bounded)."""
    return _strip_ctrl_single_line(raw, max_len=MAX_NOTES_LEN)


def sanitize_sender_name(raw: Any) -> str:
    """Fail-Safe sanitize an optional sender display name (single-line, bounded, no bracket/quote injection)."""
    return _strip_ctrl_single_line(_SENDER_NAME_STRIP_RE.sub("", raw), max_len=MAX_SENDER_NAME_LEN) if isinstance(raw, str) else ""


def normalize_conversation_type_token(raw: Any) -> str:
    """Normalize conversation type for routing matching (e.g. `single` -> `direct`, case-insensitive)."""
    return _MATCH_CONV_TYPE_ALIASES.get(raw.strip().lower(), "") if isinstance(raw, str) else ""


def _extract_nested_text(val: Any) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        for key in ("content", "text", "summary", "title", "description", "name"):
            v = val.get(key)
            if isinstance(v, str) and v.strip():
                return v
    return ""


def _summarize_mixed_items(raw_mixed: Any) -> str:
    items = raw_mixed.get("msg_item") if isinstance(raw_mixed, dict) else raw_mixed
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for item in items[:12]:
        if not isinstance(item, dict):
            continue
        itype = str(item.get("msgtype") or item.get("type") or "").strip().lower()
        t = _extract_nested_text(item.get("text")) or _extract_nested_text(item)
        if t.strip():
            parts.append(t.strip())
        elif itype in _QUOTE_MEDIA_LABELS:
            parts.append(_QUOTE_MEDIA_LABELS[itype])
        elif isinstance(item.get("image"), dict):
            parts.append(_QUOTE_MEDIA_LABELS["image"])
        elif isinstance(item.get("file"), dict):
            fname = _strip_ctrl_single_line(item["file"].get("filename") or item["file"].get("name"), max_len=64)
            parts.append(f"[文件: {fname}]" if fname else _QUOTE_MEDIA_LABELS["file"])
    return " ".join(parts)


def _normalize_quote_attachments(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[:MAX_QUOTE_ATTACHMENTS]:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {}
        for k in ("type", "msgtype", "name", "filename", "mime", "path", "url", "error", "skipped_reason"):
            cleaned = _strip_ctrl_single_line(item.get(k), max_len=256)
            if cleaned:
                entry[k] = cleaned
        if isinstance(item.get("size"), (int, float)) and not isinstance(item.get("size"), bool) and item["size"] >= 0:
            entry["size"] = int(item["size"])
        for bk in ("skipped", "from_owner", "from_quote"):
            if bk in item:
                entry[bk] = isinstance(item.get(bk), bool) and item.get(bk) is True
        if entry:
            out.append(entry)
    return out


def normalize_inbound_quote(
    raw: Any, *, fallback_attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Fail-Safe normalize structured or plain inbound quote into `{msgtype, text, ...}`."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        cleaned = _strip_ctrl_multiline(raw, max_len=MAX_QUOTE_TEXT_LEN)
        return {"msgtype": "text", "text": cleaned} if cleaned else None
    if not isinstance(raw, dict) or not raw:
        return None

    raw_type = raw.get("msgtype") if "msgtype" in raw else raw.get("type")
    cand = raw_type.strip().lower() if isinstance(raw_type, str) else ""
    msgtype = cand if _QUOTE_TYPE_RE.match(cand) else ""

    raw_text = (
        _extract_nested_text(raw.get("text")) or _extract_nested_text(raw.get("summary"))
        or _extract_nested_text(raw.get("markdown")) or _extract_nested_text(raw.get("voice"))
        or (_summarize_mixed_items(raw.get("mixed")) if "mixed" in raw else "")
    )
    if not raw_text and isinstance(raw.get("link"), dict):
        title = _strip_ctrl_single_line(raw["link"].get("title"), max_len=120)
        desc = _strip_ctrl_single_line(raw["link"].get("description"), max_len=200)
        raw_text = f"[链接] {title}" + (f" - {desc}" if desc else "") if title else _QUOTE_MEDIA_LABELS["link"]
    if not raw_text and isinstance(raw.get("location"), dict):
        loc = _strip_ctrl_single_line(raw["location"].get("name") or raw["location"].get("address"), max_len=160)
        raw_text = f"[位置] {loc}" if loc else _QUOTE_MEDIA_LABELS["location"]
    if not raw_text and isinstance(raw.get("file"), dict):
        fname = _strip_ctrl_single_line(raw["file"].get("filename") or raw["file"].get("name"), max_len=80)
        raw_text = f"[文件: {fname}]" if fname else _QUOTE_MEDIA_LABELS["file"]
    if not raw_text and isinstance(raw.get("image"), dict):
        iname = _strip_ctrl_single_line(raw["image"].get("name") or raw["image"].get("filename"), max_len=80)
        raw_text = f"[图片: {iname}]" if iname else _QUOTE_MEDIA_LABELS["image"]
    if not raw_text and isinstance(raw.get("video"), dict):
        raw_text = _QUOTE_MEDIA_LABELS["video"]

    clean_text = _strip_ctrl_multiline(raw_text, max_len=MAX_QUOTE_TEXT_LEN)
    attachments = _normalize_quote_attachments(raw.get("attachments"))
    if not attachments and fallback_attachments:
        attachments = _normalize_quote_attachments(fallback_attachments)
    if not clean_text and not attachments and msgtype in _QUOTE_MEDIA_LABELS:
        clean_text = _QUOTE_MEDIA_LABELS[msgtype]
    if not clean_text and not attachments:
        return None

    raw_inf = str(attachments[0].get("type") or attachments[0].get("msgtype") or "").strip().lower() if (not clean_text and attachments) else ""
    inferred_type = raw_inf if _QUOTE_TYPE_RE.match(raw_inf) else ""
    out: dict[str, Any] = {"msgtype": msgtype or inferred_type or ("text" if clean_text else "unknown"), "text": clean_text}
    for key, raw_val, lim in (
        ("sender", raw.get("sender") or raw.get("senderName"), MAX_QUOTE_SENDER_LEN),
        ("from_userid", raw.get("from_userid") or raw.get("fromUserId"), MAX_QUOTE_SENDER_LEN),
        ("msg_id", raw.get("msg_id") or raw.get("msgId"), 128),
    ):
        cleaned = _strip_ctrl_single_line(raw_val, max_len=lim)
        if cleaned:
            out[key] = cleaned
    if attachments:
        out["attachments"] = attachments
    return out


def lookup_channel_conversation_meta(channel_config: Any, conversation_id: str) -> tuple[str, str]:
    """Read `(label, notes)` for `conversation_id` from `mc_channels.config_json['conversations']`."""
    conv_id = str(conversation_id or "").strip()
    convs = channel_config.get("conversations") if (conv_id and isinstance(channel_config, dict)) else None
    entry = convs.get(conv_id) if isinstance(convs, dict) else None
    if isinstance(entry, str):
        return sanitize_conversation_label(entry), ""
    if isinstance(entry, dict):
        return sanitize_conversation_label(entry.get("label")), sanitize_conversation_notes(entry.get("notes"))
    return "", ""


def resolve_conversation_context(
    channel_config: Any, conversation_id: str, *, upstream_label: Any = None, binding_policy: Any = None,
) -> tuple[str, str]:
    """Resolve effective `(label, notes)`: local channel config > binding policy > upstream label."""
    local_label, local_notes = lookup_channel_conversation_meta(channel_config, conversation_id)
    policy_label = sanitize_conversation_label(binding_policy.get("conversationLabel")) if isinstance(binding_policy, dict) else ""
    policy_notes = sanitize_conversation_notes(binding_policy.get("conversationNotes")) if isinstance(binding_policy, dict) else ""
    return local_label or policy_label or sanitize_conversation_label(upstream_label), local_notes or policy_notes


def merge_channel_conversation_meta(
    config: Any, conversation_id: str, *, label: str | None = None, notes: str | None = None,
) -> dict[str, Any]:
    """Purely merge conversation `label`/`notes` into channel config without clobbering sibling keys."""
    conv_id = sanitize_inbound_id(conversation_id, field="conversation_id")
    if not conv_id:
        raise KernelError(ERROR_INVALID_ARGS, "conversation_id is required to set conversation metadata.")
    base: dict[str, Any] = dict(config) if isinstance(config, dict) else {}
    convs: dict[str, Any] = dict(base.get("conversations")) if isinstance(base.get("conversations"), dict) else {}
    prev = convs.get(conv_id)
    entry: dict[str, Any] = (
        {"label": sanitize_conversation_label(prev)} if isinstance(prev, str)
        else (dict(prev) if isinstance(prev, dict) else {})
    )
    for k, val, fn in (("label", label, sanitize_conversation_label), ("notes", notes, sanitize_conversation_notes)):
        if val is not None:
            cleaned = fn(val)
            if cleaned:
                entry[k] = cleaned
            else:
                entry.pop(k, None)
    if entry:
        convs[conv_id] = entry
    else:
        convs.pop(conv_id, None)
    base["conversations"] = convs
    return base


def set_channel_conversation_meta(
    conn: sqlite3.Connection, channel_id: str, conversation_id: str,
    *, label: str | None = None, notes: str | None = None, now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Atomically merge `label`/`notes` into `mc_channels.config_json` for `(channel_id, conversation_id)`."""
    cid = sanitize_inbound_id(channel_id, field="channel_id")
    conv_id = sanitize_inbound_id(conversation_id, field="conversation_id")
    if not cid or not conv_id:
        raise KernelError(ERROR_INVALID_ARGS, "channel_id and conversation_id are required.")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute("SELECT config_json FROM mc_channels WHERE channel_id = ?", (cid,)).fetchone()
        if row is None:
            raise KernelError(ERR_CHANNEL_NOT_FOUND, f"Channel not registered: {cid!r}")
        merged = merge_channel_conversation_meta(jloads(row["config_json"], {}), conv_id, label=label, notes=notes)
        conn.execute(
            "UPDATE mc_channels SET config_json = ?, revision = revision + 1, updated_at_ms = ? WHERE channel_id = ?",
            (jdumps(merged), ts, cid),
        )
    eff_label, eff_notes = lookup_channel_conversation_meta(merged, conv_id)
    return {"channelId": cid, "conversationId": conv_id, "label": eff_label, "notes": eff_notes}


def has_explicit_conversation_id(binding: Binding) -> bool:
    """Return True if binding restricts to at least one non-wildcard `conversationIds` entry."""
    convs = (binding.match or {}).get("conversationIds")
    return isinstance(convs, (list, tuple)) and any(str(c or "").strip() not in ("", "*") for c in convs)


def binding_matches_inbound(binding: Binding, event: InboundEvent) -> bool:
    """Evaluate `match_json` filters (`users`, `conversationIds`, `conversationTypes`) strictly Fail-Closed."""
    match = binding.match or {}
    for key, target in (("users", event.sender_id), ("conversationIds", event.conversation_id)):
        if key in match and match[key] is not None:
            items = match[key]
            if not isinstance(items, (list, tuple)):
                return False
            if items:
                allowed = {str(x).strip() for x in items if str(x).strip()}
                if "*" not in allowed and target not in allowed:
                    return False
    if "conversationTypes" in match and match["conversationTypes"] is not None:
        conv_types = match["conversationTypes"]
        if not isinstance(conv_types, (list, tuple)):
            return False
        if conv_types:
            allowed_t: set[str] = set()
            for raw_t in conv_types:
                norm = normalize_conversation_type_token(raw_t)
                if not norm:
                    return False
                allowed_t.add(norm)
            if "*" not in allowed_t:
                meta = event.metadata if isinstance(event.metadata, dict) else {}
                raw_eff = str(event.conversation_type or "").strip() or str(meta.get("chattype") or meta.get("chatType") or "").strip()
                ev_type = normalize_conversation_type_token(raw_eff) if raw_eff else "direct"
                if not ev_type or ev_type not in allowed_t:
                    return False
    return True


def prepare_inbound_event(event: InboundEvent) -> tuple[InboundEvent, str]:
    """Validate and normalize an `InboundEvent` for `MessageCenter.ingest()`; returns `(norm_event, chat_type)`."""
    ext_msg_id = sanitize_inbound_id(event.external_message_id, field="external_message_id")
    sender_id = sanitize_inbound_id(event.sender_id, field="sender_id")
    if not ext_msg_id or not sender_id:
        raise KernelError(ERR_INVALID_MESSAGE, "InboundEvent requires external_message_id and sender_id.")
    meta = dict(event.metadata or {})
    conv_id = (
        sanitize_inbound_id(event.conversation_id, field="conversation_id")
        or sanitize_inbound_id(meta.get("chatid") if "chatid" in meta else meta.get("chatId"), field="chatid")
        or sender_id
    )
    conv_type = normalize_chat_type(event.conversation_type, field="conversation_type") or "direct"
    chat_type = normalize_chat_type(meta.get("chattype") if "chattype" in meta else meta.get("chatType"), field="chattype")
    if chat_type and conv_type in ("group", "single") and (chat_type == "group") != (conv_type == "group"):
        raise KernelError(ERR_INVALID_MESSAGE, "Conflicting chattype and conversation_type.")
    if not chat_type and conv_type in ("group", "single"):
        chat_type = conv_type
    elif chat_type == "group" and conv_type == "direct":
        conv_type = "group"
    # Ownership is resolved authoritatively by `owner_resolver.resolve_channel_owner`; never trust inbound claims.
    is_owner = False
    attachments = normalize_inbound_attachments(event.attachments if event.attachments else meta.get("attachments"))
    top_q_atts = [a for a in attachments if a.get("from_quote") is True]
    norm_quote = normalize_inbound_quote(event.quote if event.quote is not None else meta.get("quote"), fallback_attachments=top_q_atts or None)
    norm_label = sanitize_conversation_label(event.conversation_label or meta.get("conversationLabel") or meta.get("conversation_label"))
    norm_sender_name = sanitize_sender_name(event.sender_name or meta.get("senderName") or meta.get("sender_name"))
    top_trigger_src: dict[str, Any] = {}
    if event.is_mention is not None:
        top_trigger_src["is_mention"] = event.is_mention
    if isinstance(event.trigger, str) and event.trigger.strip():
        top_trigger_src["trigger"] = event.trigger
    norm_trigger, norm_is_mention = extract_inbound_trigger(top_trigger_src, meta)
    meta["is_owner"], meta["from_userid"] = is_owner, sender_id
    for stale_k in ("isOwner", "isMention", "senderName", "quote"):
        meta.pop(stale_k, None)
    if norm_sender_name:
        meta["sender_name"] = norm_sender_name
    else:
        meta.pop("sender_name", None)
    if not norm_is_mention or norm_trigger:
        meta["is_mention"], meta["trigger"] = norm_is_mention, norm_trigger
    else:
        meta.pop("is_mention", None)
        meta.pop("trigger", None)
    if attachments:
        meta["attachments"] = attachments
    else:
        meta.pop("attachments", None)
    return InboundEvent(
        channel_id=event.channel_id, external_message_id=ext_msg_id, conversation_id=conv_id, sender_id=sender_id,
        text=event.text, sender_type=event.sender_type, conversation_type=conv_type,
        external_thread_id=sanitize_inbound_id(event.external_thread_id, field="external_thread_id") or None,
        reply_to_external_id=sanitize_inbound_id(event.reply_to_external_id, field="reply_to_external_id") or None,
        event_type=event.event_type, account_id=event.account_id, explicit_lead=event.explicit_lead,
        timestamp_ms=event.timestamp_ms, metadata=meta, is_owner=is_owner, attachments=tuple(attachments),
        quote=norm_quote, conversation_label=norm_label, is_mention=norm_is_mention, trigger=norm_trigger,
        sender_name=norm_sender_name, schema_version=event.schema_version,
    ), chat_type


def build_inbound_envelope_docs(
    channel: Channel, norm_event: InboundEvent, resolved: ResolvedRoute, *, origin_ep: str, chat_type: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build `(content, origin_doc, reply_route)` for an ingested channel message."""
    content: dict[str, Any] = {"text": resolved.clean_text, "rawText": norm_event.text, "metadata": dict(norm_event.metadata)}
    if norm_event.attachments:
        content["attachments"] = list(norm_event.attachments)
    if norm_event.quote is not None:
        content["quote"] = dict(norm_event.quote) if isinstance(norm_event.quote, dict) else norm_event.quote

    eff_label, eff_notes = resolve_conversation_context(
        channel.config, norm_event.conversation_id,
        upstream_label=norm_event.conversation_label, binding_policy=resolved.binding.policy,
    )
    reply_route: dict[str, Any] = {
        "targetEndpoint": origin_ep, "channelId": channel.channel_id, "conversationId": norm_event.conversation_id,
        "destination": norm_event.conversation_id, "conversationType": norm_event.conversation_type,
        "recipientId": norm_event.sender_id, "replyToExternalId": norm_event.external_message_id,
        "bindingId": resolved.binding.binding_id, "bindingRevision": resolved.binding.revision,
        "replyMode": str((resolved.binding.policy or {}).get("replyMode") or "origin"),
    }
    origin_doc: dict[str, Any] = {
        "channelId": channel.channel_id, "externalMessageId": norm_event.external_message_id,
        "conversationId": norm_event.conversation_id, "conversationType": norm_event.conversation_type,
        "senderId": norm_event.sender_id, "fromUserId": norm_event.sender_id, "isOwner": bool(norm_event.is_owner),
    }
    if chat_type:
        reply_route["chatType"] = origin_doc["chatType"] = chat_type
    if eff_label:
        origin_doc["conversationLabel"] = eff_label
    if eff_notes:
        origin_doc["conversationNotes"] = eff_notes
    if norm_event.sender_name:
        origin_doc["senderName"] = norm_event.sender_name
    norm_trigger, norm_is_mention = parse_inbound_trigger(norm_event.trigger, norm_event.is_mention)
    if not norm_is_mention or norm_trigger:
        origin_doc["isMention"] = norm_is_mention
        origin_doc["trigger"] = norm_trigger
    return content, origin_doc, reply_route


__all__ = [
    "MAX_LABEL_LEN", "MAX_NOTES_LEN", "MAX_QUOTE_TEXT_LEN", "MAX_SENDER_NAME_LEN", "VALID_INBOUND_TRIGGERS",
    "binding_matches_inbound", "build_inbound_envelope_docs", "extract_inbound_trigger",
    "has_explicit_conversation_id", "is_passive_event", "is_passive_inbound",
    "lookup_channel_conversation_meta", "merge_channel_conversation_meta", "normalize_conversation_type_token",
    "normalize_inbound_quote", "parse_inbound_trigger", "prepare_inbound_event", "resolve_conversation_context",
    "sanitize_conversation_label", "sanitize_conversation_notes", "sanitize_sender_name",
    "set_channel_conversation_meta",
]
