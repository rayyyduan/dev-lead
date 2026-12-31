"""Pure ChannelPort v1.1 inbound parser (strict 7-field on_message, zero `meta`) and card_action callback parser.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from core.errors import ERROR_INVALID_ARGS, KernelError
from core.utils import jdumps

from .inbound_context import normalize_inbound_quote
from .models import (
    MAX_INBOUND_ID_LENGTH,
    InboundEvent,
    normalize_inbound_attachments,
)

CHANNEL_PORT_V1_SCHEMA = "channel_port.v1"
V1_ALLOWED_CHAT_TYPES: frozenset[str] = frozenset({"direct", "group"})

# Back-reference alias for ChannelPort v1.1 inbound events.
ChannelInboundEvent = InboundEvent

_LEGACY_INBOUND_KEYS: frozenset[str] = frozenset({"from_userid", "msg_id", "chattype", "chatid"})
_V1_INBOUND_KEYS: frozenset[str] = frozenset({"chat_id", "chat_type", "message_id", "sender_id", "mentioned", "reply_to", "meta"})
_CTRL_SPACE_RE = re.compile(r"[\r\n\t\u2028\u2029\x85]+")
_UNSAFE_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_MAX_CARD_ACTION_TEXT_LEN = 400


def _require_id(raw: Any, field: str, *, max_len: int = MAX_INBOUND_ID_LENGTH) -> str:
    if not isinstance(raw, str):
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid {field}: expected non-empty string.")
    cleaned = raw.strip()
    if not cleaned:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid {field}: must not be empty.")
    if len(cleaned) > max_len or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"Invalid {field}: exceeds length limit ({max_len}) or contains control characters.",
        )
    return cleaned


def _optional_id(raw: Any, field: str, *, max_len: int = MAX_INBOUND_ID_LENGTH) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid {field}: expected string.")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"Invalid {field}: exceeds length limit ({max_len}) or contains control characters.",
        )
    return cleaned


def _sanitize_single_line(raw: Any, *, max_len: int = 128) -> str:
    if not isinstance(raw, str):
        return ""
    norm = _CTRL_SPACE_RE.sub(" ", raw)
    cleaned = re.sub(r"\s+", " ", _UNSAFE_CTRL_RE.sub("", norm)).strip()
    if not cleaned:
        return ""
    return (cleaned[: max(1, max_len - 1)].rstrip() + "…") if len(cleaned) > max_len else cleaned


def _normalize_v1_attachments(raw: Any, field: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid {field}: expected a list of attachment objects.")
    for item in raw:
        if not isinstance(item, dict) or not item:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid {field}: each attachment must be a non-empty object.")
    normalized = normalize_inbound_attachments(raw)
    # Never trust inbound `from_owner` claims inside v1 attachments.
    for entry in normalized:
        entry.pop("from_owner", None)
    return normalized


def is_v1_inbound_payload(payload: Any) -> bool:
    """Return True iff `payload` follows (or attempts) the ChannelPort v1.1 7-field inbound contract."""
    if not isinstance(payload, dict):
        return False
    if isinstance(payload.get("content"), dict):
        return True
    has_legacy = any(k in payload for k in _LEGACY_INBOUND_KEYS)
    if has_legacy:
        return False
    return any(k in payload for k in _V1_INBOUND_KEYS)


def parse_v1_inbound_payload(payload: Any, channel_id: str) -> ChannelInboundEvent:
    """Strictly parse and validate a ChannelPort v1.1 7-field inbound payload (zero `meta`, zero spoofed fields)."""
    clean_channel_id = _require_id(channel_id, "channel_id")
    if not isinstance(payload, dict):
        raise KernelError(ERROR_INVALID_ARGS, "ChannelPort v1.1 inbound payload must be a JSON object.")
    if "meta" in payload:
        raise KernelError(ERROR_INVALID_ARGS, "meta field is forbidden in ChannelPort v1.1")

    chat_id = _require_id(payload.get("chat_id"), "chat_id")
    raw_chat_type = payload.get("chat_type")
    if not isinstance(raw_chat_type, str) or raw_chat_type.strip() not in V1_ALLOWED_CHAT_TYPES:
        raise KernelError(ERROR_INVALID_ARGS, "Invalid chat_type: must be 'direct' or 'group'.")
    chat_type = raw_chat_type.strip()

    message_id = _require_id(payload.get("message_id"), "message_id")
    sender_id = _require_id(payload.get("sender_id"), "sender_id")

    raw_mentioned = payload.get("mentioned")
    if not isinstance(raw_mentioned, bool):
        raise KernelError(ERROR_INVALID_ARGS, "Invalid mentioned: must be a strict boolean.")
    mentioned = raw_mentioned

    raw_content = payload.get("content")
    if not isinstance(raw_content, dict):
        raise KernelError(ERROR_INVALID_ARGS, "Invalid content: must be an object with text and/or attachments.")
    if "meta" in raw_content:
        raise KernelError(ERROR_INVALID_ARGS, "meta field is forbidden in ChannelPort v1.1")
    raw_text = raw_content.get("text")
    if raw_text is None:
        text = ""
    elif isinstance(raw_text, str):
        text = raw_text
    else:
        raise KernelError(ERROR_INVALID_ARGS, "Invalid content.text: must be a string.")
    attachments = _normalize_v1_attachments(raw_content.get("attachments"), "content.attachments")
    if not text.strip() and not attachments:
        raise KernelError(ERROR_INVALID_ARGS, "Invalid content: requires non-empty text or at least one attachment.")

    raw_reply_to = payload.get("reply_to")
    reply_to_msg_id: str | None = None
    norm_quote: dict[str, Any] | None = None
    if raw_reply_to is not None:
        if not isinstance(raw_reply_to, dict):
            raise KernelError(ERROR_INVALID_ARGS, "Invalid reply_to: must be an object.")
        if "meta" in raw_reply_to:
            raise KernelError(ERROR_INVALID_ARGS, "meta field is forbidden in ChannelPort v1.1")
        reply_to_msg_id = _optional_id(raw_reply_to.get("message_id"), "reply_to.message_id")
        raw_rt_text = raw_reply_to.get("text")
        if raw_rt_text is not None and not isinstance(raw_rt_text, str):
            raise KernelError(ERROR_INVALID_ARGS, "Invalid reply_to.text: must be a string.")
        rt_text = raw_rt_text if isinstance(raw_rt_text, str) else ""
        rt_atts = _normalize_v1_attachments(raw_reply_to.get("attachments"), "reply_to.attachments")
        quote_src: dict[str, Any] = {}
        if reply_to_msg_id:
            quote_src["msg_id"] = reply_to_msg_id
        if rt_text:
            quote_src["text"] = rt_text
        if rt_atts:
            quote_src["attachments"] = rt_atts
        if quote_src:
            norm_quote = normalize_inbound_quote(quote_src)

    return ChannelInboundEvent(
        channel_id=clean_channel_id,
        external_message_id=message_id,
        conversation_id=chat_id,
        sender_id=sender_id,
        text=text,
        conversation_type=chat_type,
        reply_to_external_id=reply_to_msg_id,
        event_type="message",
        metadata={
            "schemaVersion": CHANNEL_PORT_V1_SCHEMA,
            "providerMessageId": message_id,
        },
        is_owner=None,
        attachments=tuple(attachments),
        quote=norm_quote,
        conversation_label="",
        is_mention=mentioned,
        trigger="" if mentioned else "passive_watch",
        sender_name="",
        schema_version=CHANNEL_PORT_V1_SCHEMA,
    )


def _format_card_action_text(card_action: dict[str, Any]) -> str:
    parts: list[str] = []
    event_key = _sanitize_single_line(card_action.get("event_key"), max_len=96)
    task_id = _sanitize_single_line(card_action.get("task_id"), max_len=96)
    if event_key:
        parts.append(f"event_key={event_key}")
    if task_id:
        parts.append(f"task_id={task_id}")
    if "selected_items" in card_action and card_action["selected_items"] is not None:
        sel_json = _sanitize_single_line(jdumps(card_action["selected_items"]), max_len=200)
        if sel_json:
            parts.append(f"selected_items={sel_json}")
    extras = {k: v for k, v in card_action.items() if k not in ("event_key", "task_id", "selected_items")}
    if extras:
        extra_json = _sanitize_single_line(jdumps(extras), max_len=160)
        if extra_json:
            parts.append(f"extra={extra_json}")
    summary = " ".join(parts) if parts else _sanitize_single_line(jdumps(card_action), max_len=240)
    full = f"[卡片交互] {summary}".strip()
    if len(full) > _MAX_CARD_ACTION_TEXT_LEN:
        return full[: _MAX_CARD_ACTION_TEXT_LEN - 1].rstrip() + "…"
    return full


def parse_card_action_payload(payload: Any, channel_id: str) -> ChannelInboundEvent:
    """Strictly parse a ChannelPort v1.1 interactive card_action callback payload."""
    clean_channel_id = _require_id(channel_id, "channel_id")
    if not isinstance(payload, dict):
        raise KernelError(ERROR_INVALID_ARGS, "card_action callback payload must be a JSON object.")
    if "meta" in payload:
        raise KernelError(ERROR_INVALID_ARGS, "meta field is forbidden in ChannelPort v1.1")

    chat_id = _require_id(payload.get("chat_id"), "chat_id")
    sender_id = _require_id(payload.get("sender_id"), "sender_id")

    raw_chat_type = payload.get("chat_type")
    if raw_chat_type is None:
        chat_type = "direct"
    elif isinstance(raw_chat_type, str) and raw_chat_type.strip() in V1_ALLOWED_CHAT_TYPES:
        chat_type = raw_chat_type.strip()
    else:
        raise KernelError(ERROR_INVALID_ARGS, "Invalid chat_type: must be 'direct' or 'group'.")

    real_msg_id = _optional_id(payload.get("message_id"), "message_id")
    raw_action = payload.get("card_action")
    if not isinstance(raw_action, dict) or not raw_action:
        raise KernelError(ERROR_INVALID_ARGS, "Invalid card_action: must be a non-empty object.")
    if "meta" in raw_action:
        raise KernelError(ERROR_INVALID_ARGS, "meta field is forbidden in ChannelPort v1.1")

    clean_action: dict[str, Any] = {}
    for k, v in raw_action.items():
        if not isinstance(k, str) or not k.strip():
            continue
        key = k.strip()
        if key in ("task_id", "event_key"):
            if v is not None and not isinstance(v, str):
                raise KernelError(ERROR_INVALID_ARGS, f"Invalid card_action.{key}: must be a string.")
            if isinstance(v, str) and v.strip():
                clean_action[key] = _sanitize_single_line(v, max_len=128)
        elif key == "selected_items":
            if v is not None and not isinstance(v, (list, dict)):
                raise KernelError(ERROR_INVALID_ARGS, "Invalid card_action.selected_items: must be a list or object.")
            if v is not None:
                clean_action[key] = v
        elif key not in ("is_owner", "isOwner"):
            clean_action[key] = v
    if not clean_action:
        raise KernelError(ERROR_INVALID_ARGS, "Invalid card_action: contains no valid action fields.")

    ext_msg_id = real_msg_id or f"card-{uuid.uuid4().hex[:12]}"
    meta: dict[str, Any] = {
        "schemaVersion": CHANNEL_PORT_V1_SCHEMA,
        "cardAction": clean_action,
    }
    if real_msg_id:
        meta["providerMessageId"] = real_msg_id
    else:
        meta["syntheticMessageId"] = True

    return ChannelInboundEvent(
        channel_id=clean_channel_id,
        external_message_id=ext_msg_id,
        conversation_id=chat_id,
        sender_id=sender_id,
        text=_format_card_action_text(clean_action),
        conversation_type=chat_type,
        event_type="card.action",
        metadata=meta,
        is_owner=None,
        attachments=(),
        quote=None,
        conversation_label="",
        is_mention=True,
        trigger="",
        sender_name="",
        schema_version=CHANNEL_PORT_V1_SCHEMA,
    )


__all__ = [
    "CHANNEL_PORT_V1_SCHEMA",
    "ChannelInboundEvent",
    "V1_ALLOWED_CHAT_TYPES",
    "is_v1_inbound_payload",
    "parse_card_action_payload",
    "parse_v1_inbound_payload",
]
