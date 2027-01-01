"""ChannelPort v1.1 outbound operations for `builtin.wecom-notifier`.

Implements `channel.describe`, `channel.send`, `channel.reply`, and `channel.update`
over local `wb-wecom` loopback IPC (`/v1/channels/*`) with HTTP 404/405 fallback to
`/v1/send/report` for legacy gateways. Zero external dependencies (Python 3.12 stdlib).
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from formatting import DEFAULT_MAX_BYTES, HARD_MAX_BYTES, format_channel_message, stamp_card_decision_version
from ipc import (
    DEFAULT_TIMEOUT_SEC, IpcError, get_ipc_json, is_wecom_disabled_by_env, load_wecom_config,
    post_ipc_json, post_wecom_report, probe_wecom_ipc_config, redact_secret, resolve_config_path, resolve_ipc_url,
)

CHANNEL_CAPABILITIES: tuple[str, ...] = ("inbound.text", "outbound.markdown", "outbound.owner")
STATIC_PORT_CAPABILITIES: dict[str, bool] = {"update": True, "get_messages": True, "card": True}
_MAX_ID_LEN = 256
_CAPABILITIES_PROBE_TIMEOUT_SEC = 1.5
_FALLBACK_HTTP_CODES = frozenset({404, 405})


def _fail_response(code: str, message: str, *, secret: str = "") -> dict[str, Any]:
    return {
        "protocolVersion": "1.0", "ok": False, "errorCode": code,
        "error": redact_secret(message, secret), "result": {"errorCode": code, "delivered": 0},
    }


def _resolve_runtime_limits(config: dict[str, Any]) -> tuple[float, int]:
    timeout_sec = float(max(1, min(int(config.get("timeoutSec") or DEFAULT_TIMEOUT_SEC), 15)))
    max_bytes = max(512, min(int(config.get("maxBytes") or DEFAULT_MAX_BYTES), HARD_MAX_BYTES))
    return timeout_sec, max_bytes


def _load_ready_ipc(config: dict[str, Any]) -> tuple[tuple[str, str] | None, dict[str, Any] | None]:
    if is_wecom_disabled_by_env():
        return None, _fail_response("DISABLED", "企微通知已通过 DEV_LEAD_WECOM_NOTIFY 关闭。")
    cfg_path = resolve_config_path(config)
    wecom_cfg, skip_reason = load_wecom_config(cfg_path)
    if wecom_cfg is None:
        return None, _fail_response("CONFIG_MISSING", f"未找到可用的企微配置文件：{cfg_path.name}（{skip_reason}）")
    ipc_token = str(wecom_cfg.get("ipc_token") or "").strip()
    if not ipc_token:
        return None, _fail_response("TOKEN_MISSING", "企微配置缺少 ipc_token，无法发送企微消息。")
    try:
        ipc_url = resolve_ipc_url(config, wecom_cfg)
    except IpcError as exc:
        return None, _fail_response(exc.code, str(exc), secret=ipc_token)
    return (ipc_url, ipc_token), None


def _clean_id(raw: Any, *, field_name: str, error_code: str = "INVALID_DESTINATION") -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise IpcError(error_code, f"{field_name} 必须为字符串。")
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if len(cleaned) > _MAX_ID_LEN or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise IpcError(error_code, f"{field_name} 超长或包含非法控制字符。")
    return cleaned


def _extract_chat_id(req: dict[str, Any], payload: dict[str, Any]) -> str:
    raw_dest = payload.get("destination") if "destination" in payload else req.get("destination")
    candidates: list[Any] = [payload.get("chat_id"), payload.get("chatId"), payload.get("chatid")]
    if isinstance(raw_dest, str):
        candidates.append(raw_dest)
    elif isinstance(raw_dest, dict):
        candidates.extend([
            raw_dest.get("chatId"), raw_dest.get("chat_id"), raw_dest.get("chatid"),
            raw_dest.get("conversationId"), raw_dest.get("conversation_id"),
            raw_dest.get("recipientId"), raw_dest.get("recipient_id"),
        ])
    elif raw_dest is not None:
        raise IpcError("INVALID_DESTINATION", "destination 必须为对象或字符串。")
    candidates.extend([req.get("chat_id"), req.get("chatId"), req.get("chatid")])
    for cand in candidates:
        cleaned = _clean_id(cand, field_name="chat_id")
        if cleaned:
            return cleaned
    return ""


def _extract_inbound_message_id(req: dict[str, Any], payload: dict[str, Any]) -> str:
    raw_dest = payload.get("destination") if "destination" in payload else req.get("destination")
    dest_dict = raw_dest if isinstance(raw_dest, dict) else {}
    for cand in (
        payload.get("inbound_message_id"), payload.get("inboundMessageId"),
        payload.get("reply_to_message_id"), payload.get("replyToMessageId"), payload.get("replyToExternalId"),
        dest_dict.get("replyToMessageId"), dest_dict.get("replyToExternalId"),
        req.get("inbound_message_id"), req.get("inboundMessageId"), req.get("reply_to_message_id"),
    ):
        cleaned = _clean_id(cand, field_name="inbound_message_id", error_code="INVALID_MESSAGE_ID")
        if cleaned:
            return cleaned
    return ""


def _extract_outbound_message_id(req: dict[str, Any], payload: dict[str, Any]) -> str:
    for cand in (
        payload.get("outbound_message_id"), payload.get("outboundMessageId"),
        payload.get("message_id"), payload.get("messageId"),
        req.get("outbound_message_id"), req.get("outboundMessageId"), req.get("message_id"), req.get("messageId"),
    ):
        cleaned = _clean_id(cand, field_name="outbound_message_id", error_code="INVALID_MESSAGE_ID")
        if cleaned:
            return cleaned
    return ""


def _extract_sender_id(req: dict[str, Any], payload: dict[str, Any]) -> str:
    for cand in (
        payload.get("sender_id"), payload.get("senderId"),
        payload.get("user_id"), payload.get("userId"),
        req.get("sender_id"), req.get("senderId"), req.get("user_id"), req.get("userId"),
    ):
        cleaned = _clean_id(cand, field_name="sender_id", error_code="INVALID_SENDER_ID")
        if cleaned:
            return cleaned
    return ""


def _extract_content(raw_content: Any, *, max_bytes: int) -> tuple[str, list[dict[str, Any]], dict[str, Any] | None]:
    markdown = format_channel_message(raw_content, max_bytes=max_bytes)
    attachments = [i for i in raw_content["attachments"] if isinstance(i, dict)] if isinstance(raw_content, dict) and isinstance(raw_content.get("attachments"), list) else []
    raw_card = raw_content.get("card") if isinstance(raw_content, dict) and isinstance(raw_content.get("card"), dict) else None
    card = stamp_card_decision_version(raw_card) if raw_card is not None else None
    return markdown, attachments, card


def _is_legacy_route_missing(exc: IpcError, *, has_text: bool) -> bool:
    """True only for legacy gateway missing-route 404/405 (no business `code` and has markdown text)."""
    return bool(has_text and (exc.status_code in _FALLBACK_HTTP_CODES or exc.code in ("HTTP_404", "HTTP_405")) and not exc.remote_code)


def _fallback_send_report(
    ipc_url: str, ipc_token: str, *, chat_id: str, markdown: str, channel_id: str,
    source: str, idempotency_key: str, timeout_sec: float,
) -> tuple[int, dict[str, Any], str]:
    dedupe_key = idempotency_key or f"dev-lead:channel:{hashlib.sha256(f'{channel_id}:{markdown}'.encode('utf-8')).hexdigest()[:16]}"
    body: dict[str, Any] = {"format": "markdown", "markdown": markdown, "source": source, "dedupe_key": dedupe_key, "chatid": chat_id}
    status, resp = post_wecom_report(ipc_url, ipc_token, body, chatid=chat_id, timeout_sec=timeout_sec)
    return status, resp, dedupe_key


def _build_success_result(
    *, delivery_id: str, channel_id: str, chat_id: str, http_status: int, ipc_resp: dict[str, Any],
    markdown: str, mode: str = "", done: bool | None = None, fallback: str = "", dedupe_key: str = "", fallback_outbound_id: str = "",
) -> dict[str, Any]:
    out_id = str(
        ipc_resp.get("outbound_message_id")
        or ipc_resp.get("message_id")
        or ipc_resp.get("stream_id")
        or ipc_resp.get("msgid")
        or ipc_resp.get("id")
        or fallback_outbound_id
        or ""
    ).strip()
    eff_mode = str(ipc_resp.get("mode") or mode or "").strip()
    result_doc: dict[str, Any] = {
        "deliveryId": delivery_id, "channelId": channel_id, "state": "accepted", "provider": "wecom",
        "outbound_message_id": out_id, "outboundMessageId": out_id, "messageId": out_id, "providerMessageId": out_id,
        "acceptedAtMs": int(datetime.now(timezone.utc).timestamp() * 1000),
        "httpStatus": http_status, "markdownBytes": len(markdown.encode("utf-8")), "ipcOk": bool(ipc_resp.get("ok", True)),
        "chatId": chat_id,
    }
    if eff_mode:
        result_doc["mode"] = eff_mode
    if done is not None:
        result_doc["done"] = done
    if fallback:
        result_doc["fallback"] = fallback
    if dedupe_key:
        result_doc["dedupeKey"] = dedupe_key
    return {"protocolVersion": "1.0", "ok": True, "result": result_doc}


def handle_channel_describe(config: dict[str, Any]) -> dict[str, Any]:
    """Report channel readiness, legacy capabilities, and dynamic-aligned 3-key `portCapabilities`."""
    probe = probe_wecom_ipc_config(config)
    port_caps, caps_source = dict(STATIC_PORT_CAPABILITIES), "static"

    if probe.get("ready"):
        ready, _ = _load_ready_ipc(config)
        if ready is not None:
            ipc_url, ipc_token = ready
            timeout_sec, _ = _resolve_runtime_limits(config)
            try:
                _, resp = get_ipc_json(ipc_url, "/v1/channels/capabilities", ipc_token, timeout_sec=min(timeout_sec, _CAPABILITIES_PROBE_TIMEOUT_SEC))
                remote_caps = resp.get("capabilities") if isinstance(resp, dict) else None
                if resp.get("ok") is not False and isinstance(remote_caps, dict):
                    for key in STATIC_PORT_CAPABILITIES:
                        if isinstance(remote_caps.get(key), bool):
                            port_caps[key] = remote_caps[key]
                    caps_source = "dynamic"
            except Exception:
                caps_source = "static_fallback"

    return {
        "protocolVersion": "1.0", "ok": True,
        "result": {
            "provider": "wecom", "channelType": "wecom", "protocol": "channel.v1",
            "ingress": "external_gateway", "egress": "subprocess_stdio",
            "ready": bool(probe["ready"]), "reason": str(probe["reason"]),
            "capabilities": list(CHANNEL_CAPABILITIES), "portCapabilities": port_caps,
            "capabilitiesSource": caps_source,
            "limits": {"maxBytes": HARD_MAX_BYTES, "defaultMaxBytes": DEFAULT_MAX_BYTES},
            "transport": {"kind": "wecom_ipc", "loopbackOnly": True},
        },
    }


def _common_meta(req: dict[str, Any], payload: dict[str, Any]) -> tuple[str, str, str, str, Any]:
    delivery_id = str(payload.get("deliveryId") or req.get("deliveryId") or "").strip()
    channel_id = str(payload.get("channelId") or req.get("channelId") or "wecom").strip()
    idem_key = str(payload.get("idempotencyKey") or req.get("idempotencyKey") or delivery_id).strip()
    source = str(payload.get("source") or req.get("source") or "dev-lead-channel").strip() or "dev-lead-channel"
    raw_content = payload.get("content") if "content" in payload else req.get("content")
    return delivery_id, channel_id, idem_key, source, raw_content


def handle_channel_send(req: dict[str, Any], config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Send proactive message via `POST /v1/channels/send` (requires `chat_id`; 404/405 falls back to `/v1/send/report`)."""
    ready, err_resp = _load_ready_ipc(config)
    if err_resp is not None or ready is None:
        return err_resp or _fail_response("CONFIG_MISSING", "企微配置不可用。")
    ipc_url, ipc_token = ready
    delivery_id, channel_id, idem_key, source, raw_content = _common_meta(req, payload)
    try:
        timeout_sec, max_bytes = _resolve_runtime_limits(config)
        chat_id = _extract_chat_id(req, payload)
        if not chat_id:
            return _fail_response("INVALID_DESTINATION", "channel.send 必须提供非空 chat_id。", secret=ipc_token)
        markdown, attachments, card = _extract_content(raw_content, max_bytes=max_bytes)
        if not markdown and not attachments and card is None:
            return _fail_response("EMPTY_CONTENT", "channel.send 缺少可投递的消息正文。", secret=ipc_token)
        ipc_body = {"chat_id": chat_id, "content": {"text": markdown, "attachments": attachments, **({"card": card} if card is not None else {})}}
        fallback, dedupe_key = "", ""
        try:
            http_status, ipc_resp = post_ipc_json(ipc_url, "/v1/channels/send", ipc_token, ipc_body, timeout_sec=timeout_sec)
        except IpcError as exc:
            if not _is_legacy_route_missing(exc, has_text=bool(markdown)):
                raise
            http_status, ipc_resp, dedupe_key = _fallback_send_report(
                ipc_url, ipc_token, chat_id=chat_id, markdown=markdown, channel_id=channel_id,
                source=source, idempotency_key=idem_key, timeout_sec=timeout_sec,
            )
            fallback = "send_report"
    except IpcError as exc:
        return _fail_response(exc.remote_code or exc.code, str(exc), secret=ipc_token)
    except Exception as exc:
        return _fail_response("INTERNAL_ERROR", f"企微 channel.send 异常：{exc}", secret=ipc_token)

    if ipc_resp.get("ok") is False:
        return _fail_response(str(ipc_resp.get("error_code") or ipc_resp.get("code") or "CHANNEL_IPC_ERROR"), str(ipc_resp.get("error") or "wb-wecom /v1/channels/send 返回失败"), secret=ipc_token)
    return _build_success_result(
        delivery_id=delivery_id, channel_id=channel_id, chat_id=chat_id, http_status=http_status,
        ipc_resp=ipc_resp, markdown=markdown, mode="proactive", fallback=fallback, dedupe_key=dedupe_key,
    )


def handle_channel_reply(req: dict[str, Any], config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Reply via `POST /v1/channels/reply` (`chat_id` + `inbound_message_id` + `done`; missing `inbound_message_id` degrades to send)."""
    ready, err_resp = _load_ready_ipc(config)
    if err_resp is not None or ready is None:
        return err_resp or _fail_response("CONFIG_MISSING", "企微配置不可用。")
    ipc_url, ipc_token = ready
    delivery_id, channel_id, idem_key, source, raw_content = _common_meta(req, payload)
    done = True if ("done" not in payload or payload["done"] is None) else bool(payload["done"])
    try:
        timeout_sec, max_bytes = _resolve_runtime_limits(config)
        chat_id = _extract_chat_id(req, payload)
        if not chat_id:
            return _fail_response("INVALID_DESTINATION", "channel.reply 必须提供非空 chat_id。", secret=ipc_token)
        inbound_id = _extract_inbound_message_id(req, payload)
        if not inbound_id:
            if done:
                return handle_channel_send(req, config, payload)
            return _fail_response("INVALID_MESSAGE_ID", "channel.reply(done=false) 缺少有效的 inbound_message_id。", secret=ipc_token)
        markdown, attachments, card = _extract_content(raw_content, max_bytes=max_bytes)
        if not markdown and not attachments and card is None:
            return _fail_response("EMPTY_CONTENT", "channel.reply 缺少可投递的消息正文。", secret=ipc_token)
        ipc_body = {"chat_id": chat_id, "inbound_message_id": inbound_id, "content": {"text": markdown, "attachments": attachments, **({"card": card} if card is not None else {})}, "done": done}
        fallback, dedupe_key = "", ""
        try:
            http_status, ipc_resp = post_ipc_json(ipc_url, "/v1/channels/reply", ipc_token, ipc_body, timeout_sec=timeout_sec)
        except IpcError as exc:
            if not (done and _is_legacy_route_missing(exc, has_text=bool(markdown))):
                raise
            http_status, ipc_resp, dedupe_key = _fallback_send_report(
                ipc_url, ipc_token, chat_id=chat_id, markdown=markdown, channel_id=channel_id,
                source=source, idempotency_key=idem_key, timeout_sec=timeout_sec,
            )
            fallback = "send_report"
    except IpcError as exc:
        return _fail_response(exc.remote_code or exc.code, str(exc), secret=ipc_token)
    except Exception as exc:
        return _fail_response("INTERNAL_ERROR", f"企微 channel.reply 异常：{exc}", secret=ipc_token)

    if ipc_resp.get("ok") is False:
        return _fail_response(str(ipc_resp.get("error_code") or ipc_resp.get("code") or "CHANNEL_IPC_ERROR"), str(ipc_resp.get("error") or "wb-wecom /v1/channels/reply 返回失败"), secret=ipc_token)
    return _build_success_result(
        delivery_id=delivery_id, channel_id=channel_id, chat_id=chat_id, http_status=http_status,
        ipc_resp=ipc_resp, markdown=markdown, mode="legacy_send_report" if fallback else "", done=done, fallback=fallback, dedupe_key=dedupe_key,
    )


def handle_channel_update(req: dict[str, Any], config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Update an existing streaming placeholder/message via `POST /v1/channels/update` (`chat_id` + `outbound_message_id` + `done`)."""
    ready, err_resp = _load_ready_ipc(config)
    if err_resp is not None or ready is None:
        return err_resp or _fail_response("CONFIG_MISSING", "企微配置不可用。")
    ipc_url, ipc_token = ready
    delivery_id, channel_id, _, _, raw_content = _common_meta(req, payload)
    done = True if ("done" not in payload or payload["done"] is None) else bool(payload["done"])
    try:
        timeout_sec, max_bytes = _resolve_runtime_limits(config)
        chat_id = _extract_chat_id(req, payload)
        if not chat_id:
            return _fail_response("INVALID_DESTINATION", "channel.update 必须提供非空 chat_id。", secret=ipc_token)
        outbound_id = _extract_outbound_message_id(req, payload)
        if not outbound_id:
            return _fail_response("INVALID_MESSAGE_ID", "channel.update 缺少有效的 outbound_message_id。", secret=ipc_token)
        markdown, attachments, _ = _extract_content(raw_content, max_bytes=max_bytes)
        if not markdown and not attachments:
            return _fail_response("EMPTY_CONTENT", "channel.update 缺少可投递的消息正文。", secret=ipc_token)
        ipc_body = {"chat_id": chat_id, "outbound_message_id": outbound_id, "content": {"text": markdown, "attachments": attachments}, "done": done}
        http_status, ipc_resp = post_ipc_json(ipc_url, "/v1/channels/update", ipc_token, ipc_body, timeout_sec=timeout_sec)
    except IpcError as exc:
        return _fail_response(exc.remote_code or exc.code, str(exc), secret=ipc_token)
    except Exception as exc:
        return _fail_response("INTERNAL_ERROR", f"企微 channel.update 异常：{exc}", secret=ipc_token)

    if ipc_resp.get("ok") is False:
        return _fail_response(str(ipc_resp.get("error_code") or ipc_resp.get("code") or "CHANNEL_IPC_ERROR"), str(ipc_resp.get("error") or "wb-wecom /v1/channels/update 返回失败"), secret=ipc_token)
    return _build_success_result(
        delivery_id=delivery_id, channel_id=channel_id, chat_id=chat_id, http_status=http_status,
        ipc_resp=ipc_resp, markdown=markdown, mode="stream", done=done, fallback_outbound_id=outbound_id,
    )


def handle_channel_get_chat(req: dict[str, Any], config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Query chat metadata via `POST /v1/channels/get_chat` (`{chat_id}` -> `{ok, chat_id, name, member_count?}`)."""
    ready, err_resp = _load_ready_ipc(config)
    if err_resp is not None or ready is None:
        return err_resp or _fail_response("CONFIG_MISSING", "企微配置不可用。")
    ipc_url, ipc_token = ready
    try:
        timeout_sec, _ = _resolve_runtime_limits(config)
        chat_id = _extract_chat_id(req, payload)
        if not chat_id:
            return _fail_response("INVALID_DESTINATION", "channel.get_chat 必须提供非空 chat_id。", secret=ipc_token)
        http_status, ipc_resp = post_ipc_json(ipc_url, "/v1/channels/get_chat", ipc_token, {"chat_id": chat_id}, timeout_sec=timeout_sec)
    except IpcError as exc:
        return _fail_response(exc.remote_code or exc.code, str(exc), secret=ipc_token)
    except Exception as exc:
        return _fail_response("INTERNAL_ERROR", f"企微 channel.get_chat 异常：{exc}", secret=ipc_token)

    if ipc_resp.get("ok") is False:
        return _fail_response(str(ipc_resp.get("error_code") or ipc_resp.get("code") or "CHANNEL_IPC_ERROR"), str(ipc_resp.get("error") or "wb-wecom /v1/channels/get_chat 返回失败"), secret=ipc_token)
    result_doc: dict[str, Any] = {
        "ok": True,
        "chat_id": str(ipc_resp.get("chat_id") or ipc_resp.get("chatId") or chat_id).strip(),
        "name": str(ipc_resp.get("name") or "").strip(),
        "httpStatus": http_status,
    }
    raw_mc = ipc_resp.get("member_count") if "member_count" in ipc_resp else ipc_resp.get("memberCount")
    if raw_mc is not None and not isinstance(raw_mc, bool):
        try:
            result_doc["member_count"] = int(raw_mc)
        except (TypeError, ValueError):
            pass
    return {"protocolVersion": "1.0", "ok": True, "result": result_doc}


def handle_channel_get_user(req: dict[str, Any], config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Query user display name (and optional strict bool `is_owner`) via `POST /v1/channels/get_user` (no `avatar`)."""
    ready, err_resp = _load_ready_ipc(config)
    if err_resp is not None or ready is None:
        return err_resp or _fail_response("CONFIG_MISSING", "企微配置不可用。")
    ipc_url, ipc_token = ready
    try:
        timeout_sec, _ = _resolve_runtime_limits(config)
        sender_id = _extract_sender_id(req, payload)
        if not sender_id:
            return _fail_response("INVALID_SENDER_ID", "channel.get_user 必须提供非空 sender_id。", secret=ipc_token)
        http_status, ipc_resp = post_ipc_json(ipc_url, "/v1/channels/get_user", ipc_token, {"sender_id": sender_id}, timeout_sec=timeout_sec)
    except IpcError as exc:
        return _fail_response(exc.remote_code or exc.code, str(exc), secret=ipc_token)
    except Exception as exc:
        return _fail_response("INTERNAL_ERROR", f"企微 channel.get_user 异常：{exc}", secret=ipc_token)

    if ipc_resp.get("ok") is False:
        return _fail_response(str(ipc_resp.get("error_code") or ipc_resp.get("code") or "CHANNEL_IPC_ERROR"), str(ipc_resp.get("error") or "wb-wecom /v1/channels/get_user 返回失败"), secret=ipc_token)
    result_doc: dict[str, Any] = {"ok": True, "sender_id": str(ipc_resp.get("sender_id") or ipc_resp.get("senderId") or sender_id).strip(), "name": str(ipc_resp.get("name") or "").strip(), "httpStatus": http_status}
    if isinstance(ipc_resp.get("is_owner"), bool):
        result_doc["is_owner"] = ipc_resp["is_owner"]
    return {"protocolVersion": "1.0", "ok": True, "result": result_doc}


def handle_channel_list_owners(req: dict[str, Any], config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Query channel owner IDs via `POST /v1/channels/list_owners` (404/405 fallback `GET /v1/channels/owners`)."""
    del req, payload
    ready, err_resp = _load_ready_ipc(config)
    if err_resp is not None or ready is None:
        return err_resp or _fail_response("CONFIG_MISSING", "企微配置不可用。")
    ipc_url, ipc_token = ready
    try:
        timeout_sec, _ = _resolve_runtime_limits(config)
        try:
            http_status, ipc_resp = post_ipc_json(ipc_url, "/v1/channels/list_owners", ipc_token, {}, timeout_sec=timeout_sec)
        except IpcError as exc:
            if exc.status_code not in _FALLBACK_HTTP_CODES and exc.code not in ("HTTP_404", "HTTP_405"):
                raise
            http_status, ipc_resp = get_ipc_json(ipc_url, "/v1/channels/owners", ipc_token, timeout_sec=timeout_sec)
    except IpcError as exc:
        return _fail_response(exc.remote_code or exc.code, str(exc), secret=ipc_token)
    except Exception as exc:
        return _fail_response("INTERNAL_ERROR", f"企微 channel.list_owners 异常：{exc}", secret=ipc_token)

    raw_owners = ipc_resp.get("owner_ids") if ipc_resp.get("owner_ids") is not None else ipc_resp.get("owners")
    if ipc_resp.get("ok") is not True or not isinstance(raw_owners, list):
        return _fail_response(str(ipc_resp.get("error_code") or ipc_resp.get("code") or "INVALID_IPC_RESPONSE"), str(ipc_resp.get("error") or "wb-wecom owners 返回无效载荷"), secret=ipc_token)
    owners: list[str] = []
    seen: set[str] = set()
    try:
        for item in raw_owners:
            if not isinstance(item, str):
                raise IpcError("INVALID_IPC_RESPONSE", "wb-wecom owners 列表必须全为字符串。")
            if (cleaned := _clean_id(item, field_name="owner_id", error_code="INVALID_IPC_RESPONSE")) and cleaned not in seen:
                seen.add(cleaned)
                owners.append(cleaned)
    except IpcError as exc:
        return _fail_response(exc.code, str(exc), secret=ipc_token)
    return {"protocolVersion": "1.0", "ok": True, "result": {"ok": True, "owners": owners, "owner_ids": list(owners), "httpStatus": http_status}}


def handle_channel_get_messages(req: dict[str, Any], config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Fetch paginated chat history via `POST /v1/channels/get_messages` using opaque cursor (never exposes integer `seq`)."""
    ready, err_resp = _load_ready_ipc(config)
    if err_resp is not None or ready is None:
        return err_resp or _fail_response("CONFIG_MISSING", "企微配置不可用。")
    ipc_url, ipc_token = ready
    try:
        timeout_sec, _ = _resolve_runtime_limits(config)
        chat_id = _extract_chat_id(req, payload)
        if not chat_id:
            return _fail_response("INVALID_DESTINATION", "channel.get_messages 必须提供非空 chat_id。", secret=ipc_token)
        raw_cursor = payload.get("cursor") if "cursor" in payload else req.get("cursor")
        cursor = str(raw_cursor).strip() if isinstance(raw_cursor, str) and raw_cursor.strip() else ""
        raw_limit = payload.get("limit") if "limit" in payload else req.get("limit")
        limit = 20 if (raw_limit is None or isinstance(raw_limit, bool)) else max(1, min(int(raw_limit), 100))
        ipc_body: dict[str, Any] = {"chat_id": chat_id, "limit": limit, **({"cursor": cursor} if cursor else {})}
        http_status, ipc_resp = post_ipc_json(ipc_url, "/v1/channels/get_messages", ipc_token, ipc_body, timeout_sec=timeout_sec, max_bytes=2 * 1024 * 1024)
    except IpcError as exc:
        return _fail_response(exc.remote_code or exc.code, str(exc), secret=ipc_token)
    except Exception as exc:
        return _fail_response("INTERNAL_ERROR", f"企微 channel.get_messages 异常：{exc}", secret=ipc_token)

    if ipc_resp.get("ok") is not True or not isinstance(ipc_resp.get("messages"), list):
        return _fail_response(str(ipc_resp.get("error_code") or ipc_resp.get("code") or "INVALID_IPC_RESPONSE"), str(ipc_resp.get("error") or "wb-wecom /v1/channels/get_messages 返回无效载荷"), secret=ipc_token)
    raw_msgs = ipc_resp.get("messages")
    messages = [{k: v for k, v in m.items() if k != "seq"} for m in raw_msgs if isinstance(m, dict)] if isinstance(raw_msgs, list) else []
    raw_next = ipc_resp.get("next_cursor") if "next_cursor" in ipc_resp else ipc_resp.get("nextCursor")
    next_cursor = str(raw_next).strip() if isinstance(raw_next, str) and raw_next.strip() else None
    raw_end = ipc_resp.get("is_end") if "is_end" in ipc_resp else ipc_resp.get("isEnd")
    is_end = bool(raw_end) if raw_end is not None else (next_cursor is None)
    return {"protocolVersion": "1.0", "ok": True, "result": {"ok": True, "chat_id": str(ipc_resp.get("chat_id") or ipc_resp.get("chatId") or chat_id).strip(), "messages": messages, "next_cursor": next_cursor, "is_end": is_end, "httpStatus": http_status}}


__all__ = [
    "CHANNEL_CAPABILITIES", "STATIC_PORT_CAPABILITIES",
    "handle_channel_describe", "handle_channel_get_chat", "handle_channel_get_messages",
    "handle_channel_get_user", "handle_channel_list_owners", "handle_channel_reply",
    "handle_channel_send", "handle_channel_update",
]
