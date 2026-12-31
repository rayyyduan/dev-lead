"""Agent prompt formatting for Message Center deliveries (quote block, conversation context, identity tags).

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import re
from typing import Any

from .inbound_context import (
    is_passive_inbound,
    normalize_inbound_quote,
    resolve_conversation_context,
    sanitize_conversation_label,
    sanitize_conversation_notes,
    sanitize_sender_name,
)
from .models import Endpoint, Envelope, extract_is_owner_flag

PASSIVE_WATCH_PROMPT_HINT = "[旁听消息 · 未@机器人，默认静默记录，仅需介入时再回复]"
_SHORT_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_CHAT_NAME_STRIP_RE = re.compile(r'[\[\]"`]+')

_QUOTE_MEDIA_FALLBACK: dict[str, str] = {
    "image": "[图片]",
    "file": "[文件]",
    "video": "[视频]",
    "voice": "[语音]",
    "location": "[位置]",
    "link": "[链接]",
}


def _format_kv_attr(key: str, value: str) -> str:
    if not value:
        return ""
    if any(ch.isspace() or ch in ('"', "]", "[", "=") for ch in value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'{key}="{escaped}"'
    return f"{key}={value}"


def _resolve_envelope_conv_context(
    envelope: Envelope,
    *,
    channel_config: dict[str, Any] | None = None,
) -> tuple[bool, str, str, str]:
    """Return `(is_group, conversation_id, effective_label, effective_notes)` for channel inbound envelopes."""
    origin = envelope.origin if isinstance(envelope.origin, dict) else {}
    content = envelope.content if isinstance(envelope.content, dict) else {}
    meta = content.get("metadata") if isinstance(content.get("metadata"), dict) else {}
    reply_route = envelope.reply_route if isinstance(envelope.reply_route, dict) else {}

    chat_type = str(
        origin.get("chatType") or origin.get("chattype") or reply_route.get("chatType") or meta.get("chattype") or ""
    ).strip().lower()
    conv_type = str(origin.get("conversationType") or reply_route.get("conversationType") or "").strip().lower()
    is_group = (chat_type == "group") or (conv_type == "group")

    conv_id = str(
        origin.get("conversationId")
        or reply_route.get("conversationId")
        or meta.get("chatid")
        or ""
    ).strip()

    stored_label = origin.get("conversationLabel") or meta.get("conversationLabel") or meta.get("conversation_label")
    eff_label, local_notes = resolve_conversation_context(
        channel_config, conv_id, upstream_label=stored_label,
    )
    eff_notes = local_notes or sanitize_conversation_notes(origin.get("conversationNotes"))
    return is_group, conv_id, eff_label, eff_notes


def _format_prompt_sender(
    envelope: Envelope,
    *,
    channel_config: dict[str, Any] | None = None,
) -> str:
    """Format concise sender identity & conversation context; preserves strict owner vs non-owner tags."""
    origin = envelope.origin if isinstance(envelope.origin, dict) else {}
    content = envelope.content if isinstance(envelope.content, dict) else {}
    meta = content.get("metadata") if isinstance(content.get("metadata"), dict) else {}

    try:
        ep = Endpoint.parse(envelope.sender_endpoint)
    except ValueError:
        ep = None

    channel_id = str(origin.get("channelId") or "").strip()
    is_channel_inbound = bool(channel_id) or (ep is not None and ep.kind in ("user", "channel"))
    if not is_channel_inbound:
        return f"from={envelope.sender_endpoint}"

    sender_id = str(origin.get("fromUserId") or origin.get("senderId") or meta.get("from_userid") or "").strip()
    if ep is not None and ep.kind == "user" and ":" in ep.identifier:
        ep_ch, ep_uid = ep.identifier.split(":", 1)
        channel_id = channel_id or ep_ch.strip()
        sender_id = sender_id or ep_uid.strip()
    elif ep is not None and ep.kind == "channel":
        channel_id = channel_id or ep.identifier

    ch_label = channel_id or "channel"
    uid_label = sender_id or "unknown"
    is_owner = extract_is_owner_flag(origin, meta)
    is_group, conv_id, eff_label, _ = _resolve_envelope_conv_context(envelope, channel_config=channel_config)

    if is_owner:
        group_tag = " chat=group" if is_group else ""
        base = f"from=channel:{ch_label}/owner:{uid_label} is_owner=true{group_tag}"
    else:
        role_tag = "group-member" if is_group else "member"
        base = f"from=channel:{ch_label}/{role_tag}:{uid_label} is_owner=false (非owner)"

    extras: list[str] = []
    sender_name = sanitize_sender_name(
        origin.get("senderName") or origin.get("sender_name") or meta.get("sender_name") or meta.get("senderName")
    )
    if sender_name and sender_name != uid_label:
        extras.append(_format_kv_attr("sender", sender_name))
    if conv_id and (is_group or bool(eff_label)):
        extras.append(f"conv={conv_id}")
    if eff_label:
        extras.append(_format_kv_attr("label", eff_label))
    if is_passive_inbound(envelope):
        extras.append("trigger=passive_watch is_mention=false")
    if extras:
        return f"{base} {' '.join(extras)}"
    return base


_QUOTE_ATT_KINDS: dict[str, str] = {
    "image": "图片",
    "file": "文件",
    "video": "视频",
    "voice": "语音",
    "location": "位置",
    "link": "链接",
}


def _summarize_quote_attachments(attachments: Any, *, existing_text: str = "") -> str:
    if not isinstance(attachments, list) or not attachments:
        return ""
    parts: list[str] = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        raw_kind = str(att.get("type") or att.get("msgtype") or "").strip().lower()
        kind_label = _QUOTE_ATT_KINDS.get(raw_kind, "附件")
        name = str(att.get("name") or att.get("filename") or "").strip()
        path = str(att.get("path") or "").strip()
        err = str(att.get("error") or "").strip()
        skipped = att.get("skipped") is True
        if path and path in existing_text:
            continue
        if not path and err and err in existing_text and (not name or name in existing_text):
            continue
        if not path and skipped and name and name in existing_text and ("跳过" in existing_text or "skipped" in existing_text.lower()):
            continue
        if name and path:
            detail = path if (path == name or path.endswith(f"/{name}") or path.endswith(f"\\{name}")) else f"{name} ({path})"
        elif path:
            detail = path
        elif name:
            detail = name
        else:
            detail = ""
        if err and not path:
            detail = f"{detail} ({err})" if detail else err
        elif skipped and not path:
            detail = f"{detail} (已跳过)" if detail else "已跳过"
        parts.append(f"[{kind_label}: {detail}]" if detail else f"[{kind_label}]")
    return " ".join(parts)


def _format_quote_block(content: dict[str, Any]) -> str:
    top_atts = content.get("attachments") if isinstance(content.get("attachments"), list) else []
    fallback_atts = [a for a in top_atts if isinstance(a, dict) and a.get("from_quote") is True]
    quote = normalize_inbound_quote(content.get("quote"), fallback_attachments=fallback_atts or None)
    if quote is None:
        return ""
    q_text = str(quote.get("text") or "").strip()
    q_type = str(quote.get("msgtype") or "text").strip().lower()
    att_summary = _summarize_quote_attachments(quote.get("attachments"), existing_text=q_text)
    if q_text and att_summary and q_text != _QUOTE_MEDIA_FALLBACK.get(q_type):
        q_body = f"{q_text} {att_summary}"
    elif att_summary and (not q_text or q_text == _QUOTE_MEDIA_FALLBACK.get(q_type)):
        q_body = att_summary
    elif q_text:
        q_body = q_text
    else:
        q_body = _QUOTE_MEDIA_FALLBACK.get(q_type, f"[{q_type}]")
    q_sender = str(quote.get("sender") or quote.get("from_userid") or "").strip()
    body = f"{q_sender}: {q_body}" if q_sender else q_body
    # Strictly prefix every continuation line with `> ` so quote content can never escape into raw metadata/body paragraphs.
    lines = [ln.strip() for ln in body.split("\n") if ln.strip()]
    if not lines:
        return ""
    if len(lines) == 1:
        return f"[引用消息] {lines[0]}"
    return "\n".join([f"[引用消息] {lines[0]}", *(f"> {ln}" for ln in lines[1:])])


def _clean_short_id(raw: Any) -> str:
    val = str(raw or "").strip()
    return val if _SHORT_ID_SAFE_RE.match(val) else ""


def _sanitize_chat_display_text(raw: Any) -> str:
    base = sanitize_conversation_label(raw)
    if not base:
        return ""
    return re.sub(r"\s+", " ", _CHAT_NAME_STRIP_RE.sub("", base)).strip()


def _format_directory_footer(
    *,
    req_short_id: str = "",
    chat_short_id: str = "",
    chat_name: str = "",
    chat_manual_label: str = "",
    user_short_id: str = "",
    user_name: str = "",
) -> str:
    """Format compact injection-safe directory line (`req=r1 chat="[c1] 群名" user="[u1] 昵称"`)."""
    req_sid = _clean_short_id(req_short_id)
    chat_sid = _clean_short_id(chat_short_id)
    user_sid = _clean_short_id(user_short_id)
    clean_chat = _sanitize_chat_display_text(chat_name)
    clean_manual = _sanitize_chat_display_text(chat_manual_label)
    clean_user = sanitize_sender_name(user_name)

    if clean_manual and clean_chat and clean_manual != clean_chat:
        eff_chat_label = f"{clean_manual} ({clean_chat})"
    else:
        eff_chat_label = clean_manual or clean_chat

    if chat_sid and eff_chat_label:
        chat_val = f"[{chat_sid}] {eff_chat_label}"
    elif chat_sid:
        chat_val = f"[{chat_sid}]"
    else:
        chat_val = eff_chat_label

    if user_sid and clean_user:
        user_val = f"[{user_sid}] {clean_user}"
    elif user_sid:
        user_val = f"[{user_sid}]"
    else:
        user_val = clean_user

    parts: list[str] = []
    if req_sid:
        parts.append(f"req={req_sid}")
    if chat_val:
        parts.append(_format_kv_attr("chat", chat_val))
    if user_val:
        parts.append(_format_kv_attr("user", user_val))
    return f"[{' '.join(parts)}]" if parts else ""


def format_agent_prompt(
    envelope: Envelope,
    *,
    reply_token: str = "",
    channel_config: dict[str, Any] | None = None,
    chat_short_id: str = "",
    chat_name: str = "",
    user_short_id: str = "",
    user_name: str = "",
    req_short_id: str = "",
    chat_manual_label: str = "",
    chat_manual_notes: str = "",
) -> str:
    """Render an agent prompt with optional group notes, structured quote block, body, and compact footer."""
    content = envelope.content if isinstance(envelope.content, dict) else {}
    text = str(content.get("text") or "").strip()
    sender_tag = _format_prompt_sender(envelope, channel_config=channel_config)
    tail_lines = [f"[{sender_tag} requestId: {envelope.correlation_id}]"]
    has_directory_hint = any((req_short_id, chat_short_id, chat_name, user_short_id, user_name, chat_manual_label))

    sections: list[str] = []
    origin = envelope.origin if isinstance(envelope.origin, dict) else {}
    try:
        ep = Endpoint.parse(envelope.sender_endpoint)
    except ValueError:
        ep = None
    is_channel_inbound = bool(str(origin.get("channelId") or "").strip()) or (
        ep is not None and ep.kind in ("user", "channel")
    )
    resolved_manual_label = chat_manual_label
    if is_channel_inbound:
        is_group, _, eff_label, eff_notes = _resolve_envelope_conv_context(envelope, channel_config=channel_config)
        if not resolved_manual_label and eff_label:
            resolved_manual_label = eff_label
        eff_notes = eff_notes or sanitize_conversation_notes(chat_manual_notes)
        if eff_notes:
            note_prefix = "群备注" if is_group else "会话备注"
            sections.append(f"[{note_prefix}: {eff_notes}]")
        if is_passive_inbound(envelope):
            sections.append(PASSIVE_WATCH_PROMPT_HINT)

    if has_directory_hint:
        dir_line = _format_directory_footer(
            req_short_id=req_short_id,
            chat_short_id=chat_short_id,
            chat_name=chat_name,
            chat_manual_label=resolved_manual_label,
            user_short_id=user_short_id,
            user_name=user_name,
        )
        if dir_line:
            tail_lines.append(dir_line)
    if envelope.reply_policy == "reply_expected" and reply_token:
        tail_lines.append(f"replyToken: {reply_token}")

    quote_block = _format_quote_block(content)
    if quote_block and not text.startswith("[引用消息]"):
        sections.append(quote_block)
    if text:
        sections.append(text)
    sections.append("\n".join(tail_lines))
    return "\n\n".join(sections)


__all__ = [
    "PASSIVE_WATCH_PROMPT_HINT",
    "_format_prompt_sender",
    "format_agent_prompt",
]
