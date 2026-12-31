"""Transitional legacy inbound payload adapter (removable in Phase 3B once all gateways speak ChannelPort v1.1).

Converts pre-v1.1 flat HTTP bridge payloads (`from_userid`, `msg_id`, `chattype`, `chatid`, `text`, ...)
into `InboundEvent` without coupling legacy field names into `inbound_v1.py` or `transports.py`.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

from typing import Any

from core.errors import KernelError

from .inbound_context import (
    extract_inbound_trigger,
    normalize_inbound_quote,
    sanitize_conversation_label,
    sanitize_sender_name,
)
from .models import (
    ERR_INVALID_MESSAGE,
    VALID_HTTP_BRIDGE_CHAT_TYPES,
    InboundEvent,
    extract_is_owner_flag,
    normalize_chat_type,
    normalize_inbound_attachments,
    sanitize_inbound_id,
)

_LEGACY_KEYS: frozenset[str] = frozenset({"from_userid", "msg_id", "chattype", "chatid"})


def is_legacy_inbound_payload(payload: Any) -> bool:
    """Return True iff `payload` looks like a pre-v1.1 flat inbound payload (no `content` dict)."""
    if not isinstance(payload, dict):
        return False
    if isinstance(payload.get("content"), dict):
        return False
    return any(k in payload for k in _LEGACY_KEYS)


def parse_legacy_inbound_payload(
    payload: dict[str, Any],
    channel_id: str,
    *,
    allowed_chat_types: frozenset[str] = VALID_HTTP_BRIDGE_CHAT_TYPES,
    default_source: str = "http_bridge",
) -> InboundEvent:
    """Parse a legacy flat HTTP bridge inbound payload into a compatible `InboundEvent`."""
    external_msg_id = sanitize_inbound_id(payload.get("msg_id"), field="msg_id")
    sender_id = sanitize_inbound_id(payload.get("from_userid"), field="from_userid")
    explicit_conv_id = sanitize_inbound_id(payload.get("conversation_id"), field="conversation_id")
    explicit_chatid = sanitize_inbound_id(payload.get("chatid"), field="chatid")
    raw_chattype = normalize_chat_type(payload.get("chattype"), field="chattype", allowed=allowed_chat_types)
    raw_conv_type = normalize_chat_type(
        payload.get("conversation_type"), field="conversation_type", allowed=allowed_chat_types,
    )
    if raw_chattype and raw_conv_type and (raw_chattype == "group") != (raw_conv_type == "group"):
        raise KernelError(ERR_INVALID_MESSAGE, "Conflicting chattype and conversation_type.")

    eff_chat_type = raw_chattype or raw_conv_type
    if not eff_chat_type and explicit_chatid and explicit_chatid != sender_id:
        eff_chat_type = "group"

    is_owner = extract_is_owner_flag(payload)
    attachments = normalize_inbound_attachments(payload.get("attachments"))
    source_val = str(payload.get("source") or default_source).strip() or default_source
    meta: dict[str, Any] = {"source": source_val, "is_owner": is_owner}
    if sender_id:
        meta["from_userid"] = sender_id
    if eff_chat_type:
        meta["chattype"] = "single" if eff_chat_type == "direct" else eff_chat_type
    if explicit_chatid:
        meta["chatid"] = explicit_chatid
    if attachments:
        meta["attachments"] = attachments

    raw_label = payload.get("conversation_label") if "conversation_label" in payload else payload.get("conversationLabel")
    raw_sender_name = payload.get("sender_name") if "sender_name" in payload else payload.get("senderName")
    ev_trigger, ev_is_mention = extract_inbound_trigger(payload)
    top_q_atts = [a for a in attachments if a.get("from_quote") is True]

    return InboundEvent(
        channel_id=channel_id,
        external_message_id=external_msg_id,
        conversation_id=explicit_conv_id or explicit_chatid or sender_id,
        sender_id=sender_id,
        text=str(payload.get("text") or ""),
        conversation_type=eff_chat_type or "direct",
        external_thread_id=sanitize_inbound_id(payload.get("external_thread_id"), field="external_thread_id") or None,
        reply_to_external_id=sanitize_inbound_id(payload.get("reply_to_external_id"), field="reply_to_external_id") or None,
        explicit_lead=str(payload.get("lead") or "").strip(),
        timestamp_ms=payload.get("timestamp_ms"),
        metadata=meta,
        is_owner=is_owner,
        attachments=tuple(attachments),
        quote=normalize_inbound_quote(payload.get("quote"), fallback_attachments=top_q_atts or None),
        conversation_label=sanitize_conversation_label(raw_label),
        is_mention=ev_is_mention,
        trigger=ev_trigger,
        sender_name=sanitize_sender_name(raw_sender_name),
    )


__all__ = [
    "is_legacy_inbound_payload",
    "parse_legacy_inbound_payload",
]
