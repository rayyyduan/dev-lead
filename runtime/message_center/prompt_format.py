"""Agent prompt formatting for Message Center deliveries (quote block, notes, compact single-line JSON footer).

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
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
from .models import Channel, Endpoint, Envelope, extract_is_owner_flag
from .short_ids import (
    format_chat_short_id,
    parse_chat_short_ref,
    parse_message_short_seq,
    parse_user_short_seq,
    resolve_channel_name,
)

_QUOTE_MEDIA_FALLBACK: dict[str, str] = {
    "image": "[图片]",
    "file": "[文件]",
    "video": "[视频]",
    "voice": "[语音]",
    "location": "[位置]",
    "link": "[链接]",
}

_QUOTE_ATT_KINDS: dict[str, str] = {
    "image": "图片",
    "file": "文件",
    "video": "视频",
    "voice": "语音",
    "location": "位置",
    "link": "链接",
}

_WS_RE = re.compile(r"\s+")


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


def _resolve_chat_id_value(chat_short_id: str | int, *, is_group: bool, fallback_conv_id: str) -> str:
    if isinstance(chat_short_id, int) and not isinstance(chat_short_id, bool) and chat_short_id > 0:
        return format_chat_short_id(chat_short_id, is_group=is_group)
    raw = str(chat_short_id or "").strip()
    if raw:
        parsed = parse_chat_short_ref(raw)
        if parsed is not None:
            prefix, seq = parsed
            if prefix in ("group", "dm"):
                return f"{prefix}_{seq}"
            return format_chat_short_id(seq, is_group=is_group)
        if raw.isdigit() and int(raw) > 0:
            return format_chat_short_id(int(raw), is_group=is_group)
        return raw
    return fallback_conv_id


def _resolve_user_id_value(user_short_id: str | int, *, fallback_sender_id: str) -> int | str:
    seq = parse_user_short_seq(user_short_id)
    if seq is not None:
        return seq
    raw = str(user_short_id or "").strip()
    return raw or fallback_sender_id


def _resolve_message_id_value(req_short_id: str | int, *, fallback_correlation_id: str) -> int | str:
    seq = parse_message_short_seq(req_short_id)
    if seq is not None:
        return seq
    raw = str(req_short_id or "").strip()
    return raw or fallback_correlation_id


def _clean_single_line_label(raw: Any) -> str:
    cleaned = sanitize_conversation_label(raw)
    if not cleaned:
        return ""
    return _WS_RE.sub(" ", cleaned).strip()


def build_prompt_footer(
    envelope: Envelope,
    *,
    reply_token: str = "",
    channel: Channel | None = None,
    channel_name: str = "",
    channel_config: dict[str, Any] | None = None,
    chat_short_id: str | int = "",
    chat_name: str = "",
    user_short_id: str | int = "",
    user_name: str = "",
    req_short_id: str | int = "",
    chat_manual_label: str = "",
) -> dict[str, Any]:
    """Build the canonical compact JSON footer dict for external or internal deliveries."""
    origin = envelope.origin if isinstance(envelope.origin, dict) else {}
    content = envelope.content if isinstance(envelope.content, dict) else {}
    meta = content.get("metadata") if isinstance(content.get("metadata"), dict) else {}

    try:
        ep = Endpoint.parse(envelope.sender_endpoint)
    except ValueError:
        ep = None

    channel_id = str(origin.get("channelId") or "").strip()
    is_channel_inbound = bool(channel_id) or (ep is not None and ep.kind in ("user", "channel"))
    clean_tok = str(reply_token or "").strip()
    eff_msg_id = _resolve_message_id_value(req_short_id, fallback_correlation_id=str(envelope.correlation_id or "").strip())

    if not is_channel_inbound:
        chat_val = f"lead_{ep.identifier}" if (ep is not None and ep.kind == "lead") else str(envelope.sender_endpoint or "").strip()
        footer: dict[str, Any] = {"chat_id": chat_val}
        if eff_msg_id != "":
            footer["message_id"] = eff_msg_id
        if envelope.reply_policy == "reply_expected" and clean_tok:
            footer["reply_token"] = clean_tok
        return footer

    sender_id = str(origin.get("fromUserId") or origin.get("senderId") or meta.get("from_userid") or "").strip()
    if ep is not None and ep.kind == "user" and ":" in ep.identifier:
        ep_ch, ep_uid = ep.identifier.split(":", 1)
        channel_id = channel_id or ep_ch.strip()
        sender_id = sender_id or ep_uid.strip()
    elif ep is not None and ep.kind == "channel":
        channel_id = channel_id or ep.identifier

    eff_cfg = channel.config if (channel is not None and isinstance(channel.config, dict)) else channel_config
    is_group, conv_id, eff_label, _ = _resolve_envelope_conv_context(envelope, channel_config=eff_cfg)
    eff_channel = str(channel_name or "").strip() or resolve_channel_name(
        channel, channel_id=channel_id, origin=origin, channel_config=eff_cfg,
    )
    eff_chat_id = _resolve_chat_id_value(chat_short_id, is_group=is_group, fallback_conv_id=conv_id)
    eff_user_id = _resolve_user_id_value(user_short_id, fallback_sender_id=sender_id)

    raw_user_name = (
        str(user_name or "").strip()
        or str(origin.get("senderName") or origin.get("sender_name") or meta.get("sender_name") or meta.get("senderName") or "").strip()
        or sender_id
    )
    eff_user_name = sanitize_sender_name(raw_user_name) or sender_id

    is_owner = extract_is_owner_flag(origin, meta)
    is_passive = is_passive_inbound(envelope)

    footer = {"channel": eff_channel}
    if eff_chat_id:
        footer["chat_id"] = eff_chat_id
    if is_group:
        eff_chat_name = _clean_single_line_label(chat_manual_label) or _clean_single_line_label(chat_name) or _clean_single_line_label(eff_label)
        if eff_chat_name:
            footer["chat_name"] = eff_chat_name
    if eff_user_id != "":
        footer["user_id"] = eff_user_id
    if eff_user_name:
        footer["user_name"] = eff_user_name
    if is_owner:
        footer["owner"] = True
    if is_passive:
        footer["mention"] = False
    if eff_msg_id != "":
        footer["message_id"] = eff_msg_id
    if envelope.reply_policy == "reply_expected" and (not is_passive) and clean_tok:
        footer["reply_token"] = clean_tok
    return footer


def format_agent_prompt(
    envelope: Envelope,
    *,
    reply_token: str = "",
    channel: Channel | None = None,
    channel_name: str = "",
    channel_config: dict[str, Any] | None = None,
    chat_short_id: str | int = "",
    chat_name: str = "",
    user_short_id: str | int = "",
    user_name: str = "",
    req_short_id: str | int = "",
    chat_manual_label: str = "",
    chat_manual_notes: str = "",
) -> str:
    """Render an agent prompt with optional group notes, structured quote block, body, and single-line JSON footer."""
    content = envelope.content if isinstance(envelope.content, dict) else {}
    text = str(content.get("text") or "").strip()
    origin = envelope.origin if isinstance(envelope.origin, dict) else {}
    try:
        ep = Endpoint.parse(envelope.sender_endpoint)
    except ValueError:
        ep = None
    is_channel_inbound = bool(str(origin.get("channelId") or "").strip()) or (
        ep is not None and ep.kind in ("user", "channel")
    )

    sections: list[str] = []
    eff_cfg = channel.config if (channel is not None and isinstance(channel.config, dict)) else channel_config
    if is_channel_inbound:
        is_group, _, _, eff_notes = _resolve_envelope_conv_context(envelope, channel_config=eff_cfg)
        eff_notes = eff_notes or sanitize_conversation_notes(chat_manual_notes)
        if eff_notes:
            note_prefix = "群备注" if is_group else "会话备注"
            sections.append(f"[{note_prefix}: {eff_notes}]")

    quote_block = _format_quote_block(content)
    if quote_block and not text.startswith("[引用消息]"):
        sections.append(quote_block)
    if text:
        sections.append(text)

    footer_obj = build_prompt_footer(
        envelope,
        reply_token=reply_token,
        channel=channel,
        channel_name=channel_name,
        channel_config=eff_cfg,
        chat_short_id=chat_short_id,
        chat_name=chat_name,
        user_short_id=user_short_id,
        user_name=user_name,
        req_short_id=req_short_id,
        chat_manual_label=chat_manual_label,
    )
    sections.append(json.dumps(footer_obj, ensure_ascii=False, separators=(",", ":")))
    return "\n\n".join(sections)


__all__ = [
    "build_prompt_footer",
    "format_agent_prompt",
]
