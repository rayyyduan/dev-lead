"""Version-guarded interactive decision card encoding, parsing, and atomic callback handling.

Encodes `decision_version` (`v<n>`) into interactive card button `event_key` / `task_id`,
verifies `expected_version` via kernel `submit_decision_delivery(..., resolve=True)`,
and politely rejects stale clicks (`ERROR_DECISION_CONFLICT`) without mutating state.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

from core.errors import ERROR_DECISION_CONFLICT, ERROR_NOT_FOUND, KernelError
from core.store import append_event, get_decision, submit_decision_delivery
from core.utils import now_ms

from .channel_port import dispatch_channel_action
from .models import Channel, InboundEvent, IngestReceipt

STALE_DECISION_CARD_REPLY = "该拍板已更新或已处理，请看最新卡片。"
UNAUTHORIZED_DECISION_CARD_REPLY = "仅管理员可操作拍板卡片。"

_EVENT_KEY_RE = re.compile(r"^(?:dec|decision):([A-Za-z0-9._-]+):([A-Za-z0-9._-]+):v(\d+):(.+)$", re.IGNORECASE)
_TASK_ID_RE = re.compile(r"^(?:dec|decision):([A-Za-z0-9._-]+):([A-Za-z0-9._-]+):v(\d+)$", re.IGNORECASE)
_VER_STR_RE = re.compile(r"^v?(\d+)$", re.IGNORECASE)


def _safe_version(raw: Any, default: int = 1) -> int:
    parsed = _parse_version_val(raw)
    return parsed if parsed is not None else default


def encode_decision_card_event_key(lead_name: str, decision_id: str, option_key: str, *, version: Any = 1) -> str:
    """Encode `(lead_name, decision_id, version, option_key)` into a versioned card `event_key`."""
    lead = str(lead_name or "").strip()
    dec_id = str(decision_id or "").strip()
    opt = str(option_key or "").strip()
    while (m_nested := _EVENT_KEY_RE.match(opt)):
        opt = m_nested.group(4).strip()
    ver = _safe_version(version, default=1)
    return f"dec:{lead}:{dec_id}:v{ver}:{opt}"


def build_decision_card(decision: dict[str, Any]) -> dict[str, Any]:
    """Build a versioned interactive card payload embedding `v<n>` into `task_id` and every button `event_key`."""
    lead = str(decision.get("lead_name") or decision.get("leadName") or "").strip()
    dec_id = str(decision.get("decision_id") or decision.get("decisionId") or "").strip()
    ver = _safe_version(decision.get("version"), default=1)
    title = str(decision.get("title") or dec_id).strip()
    body = str(decision.get("body") or "").strip()
    task_id = f"dec:{lead}:{dec_id}:v{ver}"
    buttons: list[dict[str, Any]] = []
    for idx, opt in enumerate((decision.get("options") or [])[:4]):
        if isinstance(opt, dict):
            opt_key = str(opt.get("key") or opt.get("id") or chr(65 + idx)).strip()
            label = str(opt.get("label") or opt.get("title") or opt_key).strip()
            recommended = bool(opt.get("recommended"))
        else:
            opt_key = chr(65 + idx)
            label = str(opt or "").strip()
            recommended = False
        if not label:
            continue
        buttons.append({
            "key": opt_key,
            "label": label,
            "recommended": recommended,
            "version": ver,
            "event_key": encode_decision_card_event_key(lead, dec_id, opt_key, version=ver),
        })
    return {
        "kind": "decision_card",
        "leadName": lead,
        "decisionId": dec_id,
        "version": ver,
        "task_id": task_id,
        "title": title,
        "body": body,
        "buttons": buttons,
    }


def _parse_version_val(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        m = _VER_STR_RE.match(raw.strip())
        if m:
            val = int(m.group(1))
            return val if val >= 1 else None
    return None


def parse_decision_card_action(card_action: dict[str, Any] | None, *, default_lead: str = "") -> dict[str, Any] | None:
    """Extract decision target, option, and `expected_version` from a `card_action` callback payload.

    Returns `None` for generic non-decision card actions so standard callbacks remain untouched.
    """
    if not isinstance(card_action, dict) or not card_action:
        return None
    event_key = str(card_action.get("event_key") or "").strip()
    task_id = str(card_action.get("task_id") or "").strip()
    note = str(card_action.get("note") or "").strip()

    m_ev = _EVENT_KEY_RE.match(event_key)
    if m_ev:
        return {
            "lead_name": m_ev.group(1).strip(),
            "decision_id": m_ev.group(2).strip(),
            "expected_version": int(m_ev.group(3)),
            "option_key": m_ev.group(4).strip(),
            "note": note,
        }

    lead = str(card_action.get("lead_name") or card_action.get("leadName") or default_lead or "").strip()
    dec_id = str(card_action.get("decision_id") or card_action.get("decisionId") or "").strip()
    dec_key = str(card_action.get("decision_key") or card_action.get("decisionKey") or "").strip()
    if dec_key and "::" in dec_key:
        k_lead, k_dec = dec_key.split("::", 1)
        lead = lead or k_lead.strip()
        dec_id = dec_id or k_dec.strip()

    ver: int | None = None
    for cand in (
        card_action.get("expected_version"),
        card_action.get("expectedVersion"),
        card_action.get("decision_version"),
        card_action.get("decisionVersion"),
        card_action.get("version"),
    ):
        ver = _parse_version_val(cand)
        if ver is not None:
            break

    m_tid = _TASK_ID_RE.match(task_id)
    if m_tid:
        lead = lead or m_tid.group(1).strip()
        dec_id = dec_id or m_tid.group(2).strip()
        if ver is None:
            ver = int(m_tid.group(3))

    if not dec_id:
        return None
    option_key = str(
        card_action.get("option_id")
        or card_action.get("optionId")
        or card_action.get("option")
        or card_action.get("selected_option")
        or event_key
        or ""
    ).strip()
    return {
        "lead_name": lead,
        "decision_id": dec_id,
        "expected_version": ver,
        "option_key": option_key,
        "note": note,
    }


def _resolve_option_label(dec: dict[str, Any] | None, option_key: str) -> str:
    clean = str(option_key or "").strip()
    if not clean or dec is None:
        return clean
    low = clean.lower()
    for idx, opt in enumerate(dec.get("options") or []):
        if isinstance(opt, dict):
            k = str(opt.get("key") or opt.get("id") or chr(65 + idx)).strip()
            lbl = str(opt.get("label") or opt.get("title") or "").strip()
            if k.lower() == low or (lbl and lbl.lower() == low):
                return lbl or k
    return clean


def _send_card_feedback(
    conn: sqlite3.Connection,
    home: Path,
    channel: Channel,
    event: InboundEvent,
    text: str,
    *,
    deliverer: Any = None,
) -> bool:
    """Best-effort polite reply back to the originating chat when a stale/unauthorized card click is rejected."""
    chat_id = str(event.conversation_id or event.sender_id or "").strip()
    if not chat_id:
        return False
    inbound_id = "" if event.metadata.get("syntheticMessageId") is True else str(event.external_message_id or "").strip()
    action = "channel.reply" if inbound_id else "channel.send"
    payload: dict[str, Any] = {
        "channelId": channel.channel_id,
        "accountRef": channel.account_ref,
        "chat_id": chat_id,
        "chatId": chat_id,
        "destination": {"chatId": chat_id, "conversationId": chat_id, "recipientId": event.sender_id},
        "content": {"type": "markdown", "text": text, "attachments": []},
        "done": True,
    }
    if inbound_id:
        payload["inbound_message_id"] = inbound_id
        payload["inboundMessageId"] = inbound_id
    get_handler = getattr(deliverer, "get_port_handler", None) if deliverer is not None else None
    action_handler = get_handler(channel) if callable(get_handler) else (getattr(deliverer, "action_handler", None) if deliverer is not None else None)
    allow_builtin = bool(getattr(deliverer, "allow_builtin_fallback", False)) if deliverer is not None else False
    try:
        dispatch_channel_action(
            conn, home, channel, action, payload,
            fallback_deliver=True, action_handler=action_handler, allow_builtin_fallback=allow_builtin,
        )
        return True
    except Exception:
        return False


def handle_inbound_decision_card(
    conn: sqlite3.Connection,
    home: Path,
    *,
    channel: Channel,
    event: InboundEvent,
    is_owner: bool,
    deliverer: Any = None,
    now_ms_val: int | None = None,
) -> tuple[InboundEvent, IngestReceipt | None]:
    """Intercept decision `card.action` callbacks, enforce `expected_version`, and atomically resolve."""
    if event.event_type != "card.action":
        return event, None
    card_action = event.metadata.get("cardAction") if isinstance(event.metadata, dict) else None
    parsed = parse_decision_card_action(card_action)
    if parsed is None:
        return event, None

    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    lead_name = parsed["lead_name"]
    dec_id = parsed["decision_id"]
    expected_ver = parsed["expected_version"]
    option_key = parsed["option_key"]
    note = parsed["note"]

    if not is_owner:
        _send_card_feedback(conn, home, channel, event, UNAUTHORIZED_DECISION_CARD_REPLY, deliverer=deliverer)
        return event, IngestReceipt(
            ok=False, message_id="", thread_id="", delivery_id="", correlation_id="",
            lead_name=lead_name, state="rejected_unauthorized", deduplicated=False,
            route_reason="decision_card_unauthorized",
        )

    ref = f"{lead_name}::{dec_id}" if lead_name else dec_id
    existing = get_decision(conn, ref, lead_name=lead_name or None)
    eff_lead = str(existing["lead_name"]) if existing is not None else lead_name
    option_label = _resolve_option_label(existing, option_key)
    req_id = f"card:{channel.channel_id}:{event.external_message_id}"

    try:
        res = submit_decision_delivery(
            conn,
            home,
            existing["id"] if existing is not None else ref,
            lead_name=eff_lead or None,
            option_id=option_label,
            note=note,
            request_id=req_id,
            expected_version=expected_ver,
            delivery="wecom_card",
            owner=event.sender_id,
            enqueue_inbox_compat=True,
            resolve=True,
            now_ms_val=ts,
        )
    except KernelError as exc:
        if exc.error_code in (ERROR_DECISION_CONFLICT, ERROR_NOT_FOUND):
            if eff_lead:
                try:
                    append_event(
                        conn, home, eff_lead, "decision_card_stale_rejected",
                        {
                            "decisionId": dec_id,
                            "leadName": eff_lead,
                            "expectedVersion": expected_ver,
                            "errorCode": exc.error_code,
                            "details": exc.details,
                            "senderId": event.sender_id,
                            "channelId": channel.channel_id,
                        },
                        ts_ms=ts, bump=False,
                    )
                except Exception:
                    pass
            _send_card_feedback(conn, home, channel, event, STALE_DECISION_CARD_REPLY, deliverer=deliverer)
            return event, IngestReceipt(
                ok=False, message_id="", thread_id="", delivery_id="", correlation_id="",
                lead_name=eff_lead, state="rejected_stale", deduplicated=False,
                route_reason="decision_card_conflict",
            )
        raise

    dec_after = res.get("decision") or {}
    task_after = res.get("task") or {}
    new_meta = dict(event.metadata)
    new_meta["decisionCardResolved"] = {
        "decisionId": dec_after.get("decision_id") or dec_id,
        "leadName": dec_after.get("lead_name") or eff_lead,
        "version": int(dec_after.get("version") or 1),
        "option": option_label,
        "note": note,
        "taskId": task_after.get("id") or dec_after.get("task_id") or "",
        "taskState": task_after.get("state") or "",
    }
    choice_text = option_label or note or option_key
    ver_tag = f"v{expected_ver}" if expected_ver is not None else f"v{dec_after.get('version', 1)}"
    agent_text = f"[卡片拍板已结单 {dec_id} · {ver_tag}] 已选：{choice_text}"
    if note and option_label:
        agent_text += f"；补充：{note}"
    target_lead = str(dec_after.get("lead_name") or eff_lead or event.explicit_lead or "").strip()
    return replace(event, text=agent_text, explicit_lead=target_lead, metadata=new_meta), None


__all__ = [
    "STALE_DECISION_CARD_REPLY",
    "UNAUTHORIZED_DECISION_CARD_REPLY",
    "build_decision_card",
    "encode_decision_card_event_key",
    "handle_inbound_decision_card",
    "parse_decision_card_action",
]
