"""Channel-agnostic ChannelPort v1.1 outbound adapter, capability negotiation, and placeholder lifecycle.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import hashlib, re, sqlite3, subprocess, threading, time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from core.schema import tx
from core.store_comms import append_event
from core.utils import jdumps, jloads, now_ms

from .inbound_context import _strip_ctrl_single_line, is_passive_inbound
from .models import Channel, Delivery, Envelope
from .store import get_channel, get_delivery, get_message

PORT_CAPABILITY_KEYS: tuple[str, ...] = ("update", "get_messages", "card")
DEFAULT_PORT_CAPABILITIES: dict[str, bool] = {key: False for key in PORT_CAPABILITY_KEYS}
_CAPABILITY_ALIASES: dict[str, str] = {
    "update": "update", "outbound.update": "update", "message.update": "update",
    "get_messages": "get_messages", "getMessages": "get_messages", "messages.get": "get_messages",
    "card": "card", "outbound.card": "card",
}
DEFAULT_CAPABILITIES_TTL_SEC = 30.0
MAX_FALLBACK_QUOTE_LEN = 120
PLACEHOLDER_TEXT = "收到，正在处理…"
PLACEHOLDER_FAILED_TEXT = "处理中断或超时，请重试。"
_INTERNAL_CHANNEL_CONFIG_KEYS = frozenset({"dedicated", "botId", "selfSenderIds", "allowedBotIds", "conversations"})
_PERMANENT_CHANNEL_ERRORS = frozenset({"EMPTY_CONTENT", "INVALID_DESTINATION", "NON_LOOPBACK_URL", "INVALID_IPC_URL", "DISABLED", "INVALID_MESSAGE_ID", "FILE_NOT_FOUND", "HTTP_401", "HTTP_403"})
_UPDATE_FALLBACK_ERRORS = frozenset({"UNSUPPORTED_OPERATION", "UNSUPPORTED_ACTION", "HTTP_404", "HTTP_405", "INVALID_MESSAGE_ID", "PLACEHOLDER_EXPIRED", "MESSAGE_NOT_FOUND"})
_BRACKET_CODE_RE = re.compile(r"^\[([A-Z0-9_]+)\]")

ChannelPortActionHandler = Callable[[Channel, str, dict[str, Any]], dict[str, Any]]
_CAPS_CACHE_LOCK = threading.RLock()
_CAPS_CACHE: dict[tuple[str, str, str, str], tuple[float, dict[str, bool]]] = {}


@dataclass(frozen=True)
class ChannelDeliveryReceipt:
    ok: bool
    state: str = "completed"  # completed | accepted | retry_wait | unknown | failed
    provider_message_id: str | None = None
    error_code: str = ""
    error: str = ""
    retry_after_ms: int | None = None


def clear_capabilities_cache() -> None:
    with _CAPS_CACHE_LOCK:
        _CAPS_CACHE.clear()


def _apply_cap_source(target: dict[str, bool], raw: Any) -> None:
    if isinstance(raw, dict):
        for raw_k, raw_v in raw.items():
            if isinstance(raw_v, bool) and (norm_k := _CAPABILITY_ALIASES.get(str(raw_k).strip())) is not None:
                target[norm_k] = raw_v
    elif isinstance(raw, (list, tuple, set, frozenset)):
        for item in raw:
            if isinstance(item, str) and (norm_k := _CAPABILITY_ALIASES.get(item.strip())) is not None:
                target[norm_k] = True


def normalize_port_capabilities(raw: Any) -> dict[str, bool]:
    """Normalize ChannelPort v1.1 boolean capabilities (`update`, `get_messages`, `card`)."""
    caps = dict(DEFAULT_PORT_CAPABILITIES)
    if raw is None or isinstance(raw, (list, tuple, set, frozenset)):
        _apply_cap_source(caps, raw)
        return caps
    if not isinstance(raw, dict):
        return caps
    contributes = raw.get("contributes")
    if isinstance(contributes, dict) and isinstance(contributes.get("channels"), list):
        for ch_entry in contributes["channels"]:
            if isinstance(ch_entry, dict):
                _apply_cap_source(caps, ch_entry.get("capabilities"))
                _apply_cap_source(caps, ch_entry.get("portCapabilities"))
        return caps
    for src in (raw.get("capabilities"), raw.get("portCapabilities"), raw):
        _apply_cap_source(caps, src)
    return caps


def merge_channel_plugin_config(record: dict[str, Any], channel_config: Any) -> dict[str, Any]:
    """Safely overlay schema-allowed non-empty channel config keys onto plugin record config."""
    if not isinstance(channel_config, dict) or not channel_config:
        return record
    base_cfg = dict(record.get("config") or {}) if isinstance(record.get("config"), dict) else {}
    manifest = record.get("manifest") if isinstance(record.get("manifest"), dict) else {}
    props = (manifest.get("configSchema") or {}).get("properties") if isinstance(manifest.get("configSchema"), dict) else None
    allowed_keys = set(props.keys()) if isinstance(props, dict) and props else None
    merged, changed = dict(base_cfg), False
    for key, val in channel_config.items():
        if (allowed_keys is not None and key not in allowed_keys) or (allowed_keys is None and key in _INTERNAL_CHANNEL_CONFIG_KEYS):
            continue
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        merged[key], changed = val, True
    return {**record, "config": merged} if changed else record


def build_channel_destination(route: dict[str, Any]) -> dict[str, Any]:
    """Build canonical outbound destination preserving group/single chat routing."""
    conv_id = str(route.get("destination") or "").strip() or str(route.get("conversationId") or "").strip()
    dest: dict[str, Any] = {
        "conversationId": conv_id,
        "recipientId": str(route.get("recipientId") or "").strip(),
        "replyToExternalId": route.get("replyToExternalId") or route.get("replyToMessageId"),
    }
    if conv_id:
        dest["chatId"] = conv_id
    chat_type = str(route.get("chatType") or route.get("chattype") or "").strip().lower()
    conv_type = str(route.get("conversationType") or "").strip().lower()
    if (eff_type := chat_type or (conv_type if conv_type in ("group", "single") else "")):
        dest["chatType"] = eff_type
    return dest


def resolve_channel_plugin_record(
    conn: sqlite3.Connection, home: Path, channel: Channel, *, allow_builtin_fallback: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """Resolve enabled plugin record (with optional builtin fallback) and merge channel config."""
    from runtime.plugins.store import get_plugin_record

    record = get_plugin_record(conn, channel.plugin_id)
    if record is not None:
        return (merge_channel_plugin_config(record, channel.config), "") if str(record.get("status") or "") in ("enabled", "enabled_degraded") else (None, "PLUGIN_DISABLED")
    if allow_builtin_fallback:
        from runtime.plugins.registry import discover_plugins

        entry = (discover_plugins(home).get("plugins") or {}).get(str(channel.plugin_id or "").strip())
        manifest, root_path = (entry.get("manifest"), entry.get("root_path")) if isinstance(entry, dict) and entry.get("layer") == "builtin" else (None, None)
        contributes = getattr(manifest, "contributes", None) or {}
        all_caps = set(getattr(manifest, "required_capabilities", ()) or ()) | set(getattr(manifest, "optional_capabilities", ()) or ())
        if manifest is not None and root_path is not None and getattr(manifest, "runtime_mode", "") == "subprocess_stdio" and (contributes.get("channels") or "channel.v1" in all_caps):
            builtin_rec = {"id": manifest.id, "version": manifest.version, "source_layer": "builtin", "root_path": str(root_path), "manifest": manifest.to_dict(), "config": {}, "permissions_approved": dict(manifest.permissions), "sha256": str(entry.get("sha256") or ""), "trusted_sha256": "", "status": "enabled"}
            return merge_channel_plugin_config(builtin_rec, channel.config), ""
    return None, "PLUGIN_NOT_INSTALLED"


def _deliverer_ctx(deliverer: Any, channel: Channel) -> tuple[ChannelPortActionHandler | None, bool, bool]:
    getter, checker = getattr(deliverer, "get_port_handler", None), getattr(deliverer, "has_legacy_handler", None)
    allow_builtin = bool(deliverer is not None and (getattr(deliverer, "allow_builtin_fallback", False) or type(deliverer).__name__ == "_DefaultChannelDeliverer"))
    return (getter(channel) if callable(getter) else None), bool(checker(channel)) if callable(checker) else False, allow_builtin


def _to_legacy_deliver_payload(channel: Channel, payload: dict[str, Any]) -> dict[str, Any]:
    raw_content = payload.get("content") if isinstance(payload.get("content"), dict) else {}
    dest = payload.get("destination") if isinstance(payload.get("destination"), dict) else {}
    if not dest:
        cid = str(payload.get("chat_id") or payload.get("chatId") or "").strip()
        dest = {"conversationId": cid, "recipientId": "", "replyToExternalId": payload.get("inbound_message_id"), **({"chatId": cid} if cid else {})}
    did = str(payload.get("deliveryId") or "").strip()
    return {
        "channelId": str(payload.get("channelId") or channel.channel_id), "accountRef": str(payload.get("accountRef") or channel.account_ref),
        "deliveryId": did, "idempotencyKey": str(payload.get("idempotencyKey") or did), "source": str(payload.get("source") or "dev-lead-channel"),
        "destination": dest, "content": {"type": str(raw_content.get("type") or "markdown"), "text": str(raw_content.get("text") or ""), "title": str(raw_content.get("title") or "")},
    }


def dispatch_channel_action(
    conn: sqlite3.Connection, home: Path, channel: Channel, action: str, payload: dict[str, Any],
    *, record: dict[str, Any] | None = None, fallback_deliver: bool = True,
    action_handler: ChannelPortActionHandler | None = None, allow_builtin_fallback: bool = False,
) -> dict[str, Any]:
    """Invoke a ChannelPort v1.1 operation (`channel.send`/`reply`/`update`/`describe`) with legacy fallback."""
    def _invoke(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if action_handler is not None:
            out = action_handler(channel, op, body)
            return out if isinstance(out, dict) else {"ok": True, "result": {}}
        from runtime.plugins.runner import run_subprocess_stdio

        eff_rec = record
        if eff_rec is None:
            eff_rec, err_code = resolve_channel_plugin_record(conn, home, channel, allow_builtin_fallback=allow_builtin_fallback)
            if eff_rec is None:
                raise RuntimeError(f"[{err_code}] Channel plugin unavailable: {channel.plugin_id}")
        return run_subprocess_stdio(conn, home, eff_rec, operation=op, apply_effects=False, payload=body)

    try:
        return _invoke(action, payload)
    except Exception as exc:
        code = str(getattr(exc, "error_code", "") or "").strip().upper()
        if fallback_deliver and action in ("channel.send", "channel.reply") and payload.get("done") is not False and (code == "UNSUPPORTED_OPERATION" or "UNSUPPORTED_OPERATION" in str(exc)):
            return _invoke("channel.deliver", _to_legacy_deliver_payload(channel, payload))
        raise


def resolve_channel_capabilities(
    conn: sqlite3.Connection, home: Path, channel: Channel,
    *, record: dict[str, Any] | None = None, action_handler: ChannelPortActionHandler | None = None,
    allow_builtin_fallback: bool = False, ttl_sec: float = DEFAULT_CAPABILITIES_TTL_SEC, force_refresh: bool = False,
) -> dict[str, bool]:
    """Resolve channel capabilities from static manifest + cached `channel.describe` (Fail-Open)."""
    eff_rec = record
    if eff_rec is None and action_handler is None:
        eff_rec, _ = resolve_channel_plugin_record(conn, home, channel, allow_builtin_fallback=allow_builtin_fallback)
    if eff_rec is None and action_handler is None:
        return dict(DEFAULT_PORT_CAPABILITIES)
    manifest = eff_rec.get("manifest") if isinstance(eff_rec, dict) and isinstance(eff_rec.get("manifest"), dict) else {}
    fp = hashlib.sha256(jdumps({
        "chConfig": channel.config if isinstance(channel.config, dict) else {}, "recSha": str((eff_rec or {}).get("sha256") or ""),
        "recConfig": (eff_rec or {}).get("config") if isinstance((eff_rec or {}).get("config"), dict) else {}, "custom": action_handler is not None,
    }).encode("utf-8")).hexdigest()[:16]
    cache_key, now_mono = (str(home), channel.channel_id, channel.plugin_id, fp), time.monotonic()
    if not force_refresh and ttl_sec > 0:
        with _CAPS_CACHE_LOCK:
            if (cached := _CAPS_CACHE.get(cache_key)) is not None and cached[0] > now_mono:
                return dict(cached[1])
    resolved = normalize_port_capabilities(manifest)
    try:
        out = dispatch_channel_action(
            conn, home, channel, "channel.describe", {"channelId": channel.channel_id},
            record=eff_rec, fallback_deliver=False, action_handler=action_handler, allow_builtin_fallback=allow_builtin_fallback,
        )
        res = out.get("result") if isinstance(out, dict) and isinstance(out.get("result"), dict) else (out if isinstance(out, dict) else {})
        if isinstance(res, dict) and (isinstance(res.get("portCapabilities"), dict) or isinstance(res.get("capabilities"), dict)):
            resolved.update(normalize_port_capabilities(res))
    except Exception:
        pass
    if ttl_sec > 0:
        with _CAPS_CACHE_LOCK:
            _CAPS_CACHE[cache_key] = (now_mono + float(ttl_sec), dict(resolved))
    return dict(resolved)


def _update_delivery_route_fields(
    conn: sqlite3.Connection, delivery_id: str, updates: dict[str, Any], *, expected_state: str | None = None, now_ms_val: int | None = None,
) -> dict[str, Any] | None:
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute("SELECT state, route_json FROM mc_deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
        if row is None or (expected_state is not None and str(row["state"] or "") != expected_state):
            return None
        loaded = jloads(row["route_json"], {})
        route = {**(loaded if isinstance(loaded, dict) else {}), **updates}
        where = "WHERE delivery_id = ? AND state = ?" if expected_state is not None else "WHERE delivery_id = ?"
        params = (jdumps(route), ts, delivery_id, expected_state) if expected_state is not None else (jdumps(route), ts, delivery_id)
        cur = conn.execute(f"UPDATE mc_deliveries SET route_json = ?, updated_at_ms = ? {where}", params)
        return route if cur.rowcount == 1 else None


def _resolve_inbound_message_id(envelope: Envelope, route: dict[str, Any]) -> str:
    origin = envelope.origin if isinstance(envelope.origin, dict) else {}
    for cand in (route.get("inboundMessageId"), route.get("replyToMessageId"), origin.get("providerMessageId"), origin.get("externalMessageId"), origin.get("messageId"), route.get("replyToExternalId")):
        if (clean := str(cand or "").strip()):
            return clean
    return ""


def _extract_quote_text(src: Any, *, max_len: int = MAX_FALLBACK_QUOTE_LEN) -> str:
    raw = src.get("text") if isinstance(src, dict) else (src if isinstance(src, str) else "")
    return _strip_ctrl_single_line(raw, max_len=max_len)


def _extract_reply_quote_summary(route: dict[str, Any], raw_content: dict[str, Any]) -> str:
    meta = raw_content.get("metadata") if isinstance(raw_content.get("metadata"), dict) else {}
    for src in (route, raw_content, meta):
        for k in ("replyTo", "reply_to", "replyToText", "reply_to_text", "quoteSummary", "quoteText", "quote"):
            if (summary := _extract_quote_text(src.get(k))):
                return summary
    return ""


def enrich_reply_outbound_route(out_route: dict[str, Any], original: Envelope, orig_delivery: Delivery | None) -> dict[str, Any]:
    """Attach external `inboundMessageId`/`replyToMessageId`, fallback quote summary, and any active placeholder."""
    if (inbound_id := _resolve_inbound_message_id(original, out_route)):
        out_route["inboundMessageId"] = inbound_id
        out_route["replyToMessageId"] = inbound_id
    elif not str(out_route.get("replyToText") or "").strip():
        orig_c = original.content if isinstance(original.content, dict) else {}
        if (q_sum := _extract_quote_text(orig_c.get("quote")) or _extract_quote_text(orig_c.get("reply_to")) or _extract_quote_text(orig_c.get("text"))):
            out_route["replyToText"] = q_sum
    if orig_delivery is not None and orig_delivery.state not in ("failed", "expired", "cancelled") and isinstance(orig_delivery.route, dict):
        ph_id = str(orig_delivery.route.get("placeholderMessageId") or "").strip()
        if ph_id and orig_delivery.route.get("placeholderClosed") is not True:
            out_route["placeholderMessageId"] = ph_id
            out_route["placeholderOriginDeliveryId"] = orig_delivery.delivery_id
    return out_route


def mark_placeholder_closed(conn: sqlite3.Connection, delivery_id: str, *, now_ms_val: int | None = None) -> bool:
    clean_id = str(delivery_id or "").strip()
    return bool(clean_id and _update_delivery_route_fields(conn, clean_id, {"placeholderClosed": True}, now_ms_val=now_ms_val) is not None)


def _safe_audit_event(conn: sqlite3.Connection, home: Path, lead_name: str, event_type: str, payload: dict[str, Any], ts: int) -> None:
    if lead_name:
        try:
            append_event(conn, home, lead_name, event_type, payload, ts_ms=ts, bump=False)
        except Exception:
            pass


def _resolve_update_channel_ctx(conn: sqlite3.Connection, home: Path, channel_id: str, deliverer: Any) -> tuple[Channel | None, ChannelPortActionHandler | None, bool, str]:
    channel = get_channel(conn, channel_id) if channel_id else None
    if channel is None or not channel.enabled:
        return None, None, False, "channel_unavailable"
    port_h, has_legacy, allow_builtin = _deliverer_ctx(deliverer, channel)
    if port_h is None and has_legacy:
        return None, None, False, "legacy_custom_handler"
    if resolve_channel_capabilities(conn, home, channel, action_handler=port_h, allow_builtin_fallback=allow_builtin).get("update") is not True:
        return None, None, False, "capability_unsupported"
    return channel, port_h, allow_builtin, ""


def emit_placeholder_frame(
    conn: sqlite3.Connection, home: Path, delivery: Delivery, envelope: Envelope, *, deliverer: Any = None, now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Emit a Fail-Open streaming placeholder frame (`channel.reply(done=False)`) when eligible."""
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    lead_name, channel_id = str((delivery.route or {}).get("leadName") or "").strip(), str((envelope.origin or {}).get("channelId") or "").strip()
    try:
        if not channel_id or envelope.kind != "chat.request" or envelope.reply_policy != "reply_expected":
            return {"emitted": False, "reason": "not_eligible"}
        if is_passive_inbound(envelope):
            return {"emitted": False, "reason": "passive_inbound"}
        fresh = get_delivery(conn, delivery.delivery_id)
        if fresh is None:
            return {"emitted": False, "reason": "delivery_missing"}
        if fresh.state != "accepted":
            return {"emitted": False, "reason": f"state_{fresh.state}"}
        if str((fresh.route or {}).get("placeholderMessageId") or "").strip():
            return {"emitted": False, "reason": "already_exists"}
        channel, port_h, allow_builtin, skip_reason = _resolve_update_channel_ctx(conn, home, channel_id, deliverer)
        if channel is None:
            return {"emitted": False, "reason": skip_reason}

        reply_route = dict(envelope.reply_route or {})
        dest = build_channel_destination(reply_route)
        chat_id = str(dest.get("chatId") or dest.get("conversationId") or dest.get("recipientId") or (envelope.origin or {}).get("conversationId") or (envelope.origin or {}).get("senderId") or "").strip()
        inbound_id = _resolve_inbound_message_id(envelope, reply_route)
        if not chat_id or not inbound_id:
            return {"emitted": False, "reason": "missing_chat_or_inbound_id"}
        out = dispatch_channel_action(
            conn, home, channel, "channel.reply",
            {"channelId": channel.channel_id, "accountRef": channel.account_ref, "deliveryId": delivery.delivery_id, "chat_id": chat_id, "chatId": chat_id, "inbound_message_id": inbound_id, "inboundMessageId": inbound_id, "destination": dest, "content": {"type": "markdown", "text": PLACEHOLDER_TEXT, "attachments": []}, "done": False},
            fallback_deliver=False, action_handler=port_h, allow_builtin_fallback=allow_builtin,
        )
        if not isinstance(out, dict) or out.get("ok") is False:
            return {"emitted": False, "reason": "action_not_ok"}
        res = out.get("result") if isinstance(out.get("result"), dict) else {}
        out_id = str(res.get("outbound_message_id") or res.get("outboundMessageId") or res.get("messageId") or res.get("message_id") or res.get("providerMessageId") or "").strip()
        mode = str(res.get("mode") or "").strip().lower()
        if not out_id or mode == "proactive_fallback":
            return {"emitted": False, "reason": mode or "empty_outbound_id"}
        saved = _update_delivery_route_fields(
            conn, delivery.delivery_id,
            {"placeholderMessageId": out_id, "placeholderChannelId": channel.channel_id, "placeholderChatId": chat_id, "placeholderClosed": False},
            expected_state="accepted", now_ms_val=ts,
        )
        if saved is None:
            return {"emitted": False, "reason": "state_changed"}
        _safe_audit_event(conn, home, lead_name, "mc_placeholder_emitted", {"deliveryId": delivery.delivery_id, "channelId": channel.channel_id, "placeholderMessageId": out_id, "mode": mode}, ts)
        return {"emitted": True, "placeholderMessageId": out_id, "mode": mode}
    except Exception as exc:
        _safe_audit_event(conn, home, lead_name, "mc_placeholder_failed", {"deliveryId": delivery.delivery_id, "channelId": channel_id, "error": str(exc)[:240]}, ts)
        return {"emitted": False, "reason": "error", "error": str(exc)}


def finalize_failed_placeholder(
    conn: sqlite3.Connection, home: Path, delivery: Delivery, *, err_code: str = "", deliverer: Any = None, now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Fail-Open terminal update for an unclosed placeholder when an invocation fails or times out."""
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    lead_name = str((delivery.route or {}).get("leadName") or "").strip()
    try:
        fresh = get_delivery(conn, delivery.delivery_id)
        if fresh is None or not isinstance(fresh.route, dict):
            return {"closed": False, "reason": "delivery_missing"}
        if fresh.state == "completed":
            return {"closed": False, "reason": "already_completed"}
        ph_id = str(fresh.route.get("placeholderMessageId") or "").strip()
        if not ph_id or fresh.route.get("placeholderClosed") is True:
            return {"closed": False, "reason": "no_open_placeholder"}
        env = get_message(conn, fresh.message_id)
        channel_id = str(fresh.route.get("placeholderChannelId") or ((env.origin or {}).get("channelId") if env is not None else "") or "").strip()
        channel, port_h, allow_builtin, skip_reason = _resolve_update_channel_ctx(conn, home, channel_id, deliverer)
        if channel is None:
            return {"closed": False, "reason": skip_reason}

        dest = build_channel_destination(dict(env.reply_route or {}) if env is not None else {})
        chat_id = str(fresh.route.get("placeholderChatId") or dest.get("chatId") or dest.get("conversationId") or dest.get("recipientId") or "").strip()
        if not chat_id:
            return {"closed": False, "reason": "missing_chat_id"}
        out = dispatch_channel_action(
            conn, home, channel, "channel.update",
            {"channelId": channel.channel_id, "accountRef": channel.account_ref, "deliveryId": fresh.delivery_id, "chat_id": chat_id, "chatId": chat_id, "outbound_message_id": ph_id, "outboundMessageId": ph_id, "destination": dest, "content": {"type": "markdown", "text": PLACEHOLDER_FAILED_TEXT, "attachments": []}, "done": True},
            fallback_deliver=False, action_handler=port_h, allow_builtin_fallback=allow_builtin,
        )
        if isinstance(out, dict) and out.get("ok") is not False:
            mark_placeholder_closed(conn, fresh.delivery_id, now_ms_val=ts)
            _safe_audit_event(conn, home, lead_name, "mc_placeholder_finalized", {"deliveryId": fresh.delivery_id, "channelId": channel.channel_id, "placeholderMessageId": ph_id, "errorCode": err_code}, ts)
            return {"closed": True, "placeholderMessageId": ph_id}
        return {"closed": False, "reason": "action_not_ok"}
    except Exception as exc:
        _safe_audit_event(conn, home, lead_name, "mc_placeholder_finalize_failed", {"deliveryId": delivery.delivery_id, "errorCode": err_code, "error": str(exc)[:240]}, ts)
        return {"closed": False, "reason": "error", "error": str(exc)}


def _classify_channel_exception(exc: Exception) -> ChannelDeliveryReceipt:
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return ChannelDeliveryReceipt(ok=False, state="unknown", error_code="CHANNEL_TIMEOUT", error=str(exc))
    err_text = str(exc)
    err_code = str(getattr(exc, "error_code", "") or "").strip()
    if not err_code and (m := _BRACKET_CODE_RE.match(err_text.strip())):
        err_code = m.group(1)
    if err_code == "IPC_TIMEOUT" or "IPC_TIMEOUT" in err_text or "TIMEOUT" in err_text.upper():
        return ChannelDeliveryReceipt(ok=False, state="unknown", error_code="IPC_TIMEOUT", error=err_text)
    for perm_code in _PERMANENT_CHANNEL_ERRORS:
        if err_code == perm_code or perm_code in err_text:
            return ChannelDeliveryReceipt(ok=False, state="failed", error_code=perm_code, error=err_text)
    return ChannelDeliveryReceipt(ok=False, state="retry_wait", error_code=err_code or "CHANNEL_ERROR", error=err_text)


def _receipt_from_action_output(out: dict[str, Any], delivery_id: str) -> ChannelDeliveryReceipt:
    if isinstance(out, dict) and out.get("ok") is False:
        err_code = str(out.get("errorCode") or "CHANNEL_ERROR").strip()
        return ChannelDeliveryReceipt(ok=False, state="failed" if err_code in _PERMANENT_CHANNEL_ERRORS else "retry_wait", error_code=err_code, error=str(out.get("error") or "Channel action returned ok=false").strip())
    res = out.get("result") if isinstance(out, dict) and isinstance(out.get("result"), dict) else {}
    if res.get("skipped"):
        return ChannelDeliveryReceipt(ok=False, state="retry_wait", error_code="CHANNEL_SKIPPED", error=f"Channel plugin skipped delivery: {res.get('skipped')}")
    prov_id = str(res.get("outbound_message_id") or res.get("outboundMessageId") or res.get("providerMessageId") or res.get("messageId") or res.get("message_id") or res.get("dedupeKey") or f"out-{delivery_id}").strip()
    return ChannelDeliveryReceipt(ok=True, state="accepted" if str(res.get("state") or "").strip().lower() == "accepted" else "completed", provider_message_id=prov_id)


def deliver_outbound_via_port(
    conn: sqlite3.Connection, home: Path, record: dict[str, Any] | None, channel: Channel,
    delivery: Delivery, envelope: Envelope, route: dict[str, Any],
    *, action_handler: ChannelPortActionHandler | None = None, allow_builtin_fallback: bool = False,
) -> ChannelDeliveryReceipt:
    """Deliver outbound reply/message via ChannelPort v1.1 (`update` -> fallback `reply`/`send` -> legacy `deliver`)."""
    raw_content = envelope.content if isinstance(envelope.content, dict) else {}
    raw_atts = raw_content.get("attachments")
    dest = build_channel_destination(route)
    chat_id = str(dest.get("chatId") or dest.get("conversationId") or dest.get("recipientId") or "").strip()
    base_payload: dict[str, Any] = {
        "channelId": channel.channel_id, "accountRef": channel.account_ref, "deliveryId": delivery.delivery_id,
        "idempotencyKey": delivery.delivery_id, "source": str(route.get("source") or "dev-lead-channel"),
        "chat_id": chat_id, "chatId": chat_id, "destination": dest,
        "content": {"type": "markdown", "text": str(raw_content.get("text") or "").strip(), "title": str(raw_content.get("title") or "").strip(), "attachments": [a for a in raw_atts if isinstance(a, dict)] if isinstance(raw_atts, list) else []},
    }
    placeholder_id = str(route.get("placeholderMessageId") or "").strip()
    origin_delivery_id = str(route.get("placeholderOriginDeliveryId") or "").strip()
    reply_to_obj = route.get("replyTo") if isinstance(route.get("replyTo"), dict) else (route.get("reply_to") if isinstance(route.get("reply_to"), dict) else {})
    inbound_id = str(route.get("inboundMessageId") or route.get("replyToMessageId") or route.get("replyToExternalId") or reply_to_obj.get("message_id") or "").strip()

    if placeholder_id and chat_id and resolve_channel_capabilities(conn, home, channel, record=record, action_handler=action_handler, allow_builtin_fallback=allow_builtin_fallback).get("update") is True:
        try:
            upd_out = dispatch_channel_action(
                conn, home, channel, "channel.update", {**base_payload, "outbound_message_id": placeholder_id, "outboundMessageId": placeholder_id, "done": True},
                record=record, fallback_deliver=False, action_handler=action_handler, allow_builtin_fallback=allow_builtin_fallback,
            )
            upd_receipt = _receipt_from_action_output(upd_out, delivery.delivery_id)
        except Exception as exc:
            upd_receipt = _classify_channel_exception(exc)
        if upd_receipt.ok:
            if origin_delivery_id:
                mark_placeholder_closed(conn, origin_delivery_id)
            return upd_receipt
        # Never swallow timeouts, transient 5xx/network errors, or auth/content failures into duplicate reply sends.
        if upd_receipt.state == "unknown" or upd_receipt.error_code not in _UPDATE_FALLBACK_ERRORS:
            return upd_receipt

    action = "channel.reply" if inbound_id else "channel.send"
    send_payload = {**base_payload, "inbound_message_id": inbound_id, "inboundMessageId": inbound_id, "done": True} if inbound_id else base_payload
    if not inbound_id and (q_sum := _extract_reply_quote_summary(route, raw_content)):
        body_text = str(base_payload["content"].get("text") or "")
        if not body_text.startswith(f"> {q_sum}"):
            send_payload = {**base_payload, "content": {**base_payload["content"], "text": f"> {q_sum}\n\n{body_text}" if body_text else f"> {q_sum}"}}
    try:
        out = dispatch_channel_action(conn, home, channel, action, send_payload, record=record, fallback_deliver=True, action_handler=action_handler, allow_builtin_fallback=allow_builtin_fallback)
    except Exception as exc:
        return _classify_channel_exception(exc)
    receipt = _receipt_from_action_output(out, delivery.delivery_id)
    if receipt.ok and origin_delivery_id:
        mark_placeholder_closed(conn, origin_delivery_id)
    return receipt


__all__ = [
    "ChannelDeliveryReceipt", "ChannelPortActionHandler", "DEFAULT_CAPABILITIES_TTL_SEC", "DEFAULT_PORT_CAPABILITIES",
    "PLACEHOLDER_FAILED_TEXT", "PLACEHOLDER_TEXT", "PORT_CAPABILITY_KEYS", "build_channel_destination",
    "clear_capabilities_cache", "deliver_outbound_via_port", "dispatch_channel_action", "emit_placeholder_frame",
    "enrich_reply_outbound_route", "finalize_failed_placeholder", "mark_placeholder_closed", "merge_channel_plugin_config",
    "normalize_port_capabilities", "resolve_channel_capabilities", "resolve_channel_plugin_record",
]
