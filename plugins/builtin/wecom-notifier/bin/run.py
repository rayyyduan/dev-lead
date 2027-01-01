#!/usr/bin/env python3
"""Unified WeCom Channel (`channel.v1`) & legacy async notifier plugin entrypoint.

Supports:
  - `channel.describe` : report provider, capabilities, limits, and local readiness
  - `channel.deliver`  : fail-closed outbound message/reply delivery via wb-wecom IPC
  - `notifier.deliver` : legacy cursor-driven async event notifications (fail-open skip)
  - `panel.action`     : panel manual connectivity probe (`test_ping`)

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_BIN_DIR = str(Path(__file__).resolve().parent)
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

from channel_ops import (  # noqa: E402
    CHANNEL_CAPABILITIES,
    handle_channel_describe,
    handle_channel_get_chat,
    handle_channel_get_messages,
    handle_channel_get_user,
    handle_channel_list_owners,
    handle_channel_reply,
    handle_channel_send,
    handle_channel_update,
)
from formatting import (  # noqa: E402
    DEFAULT_MAX_BYTES,
    HARD_MAX_BYTES,
    format_channel_message,
    format_events_markdown,
)
from ipc import (  # noqa: E402
    DEFAULT_TIMEOUT_SEC,
    IpcError,
    is_wecom_disabled_by_env,
    load_wecom_config,
    post_wecom_report,
    redact_secret,
    resolve_config_path,
    resolve_ipc_url,
)

_MAX_CHATID_LEN = 256


def _clean_chatid_candidate(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise IpcError("INVALID_DESTINATION", "channel.deliver destination 标识必须为字符串。")
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if len(cleaned) > _MAX_CHATID_LEN or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise IpcError("INVALID_DESTINATION", "channel.deliver destination chatid 超长或包含非法控制字符。")
    return cleaned


def _resolve_channel_chatid(req: dict[str, Any], payload: dict[str, Any]) -> str:
    raw_dest = payload.get("destination") if "destination" in payload else req.get("destination")
    candidates: list[Any] = []
    if isinstance(raw_dest, str):
        candidates.append(raw_dest)
    elif isinstance(raw_dest, dict):
        # Prefer explicit chatId/conversationId (group chatid in group chats), then recipientId (single chat).
        candidates.extend(
            [
                raw_dest.get("chatId"),
                raw_dest.get("chatid"),
                raw_dest.get("conversationId"),
                raw_dest.get("conversation_id"),
                raw_dest.get("recipientId"),
                raw_dest.get("recipient_id"),
            ]
        )
    elif raw_dest is not None:
        raise IpcError("INVALID_DESTINATION", "channel.deliver destination 必须为对象或字符串。")

    candidates.extend([payload.get("chatid"), payload.get("chatId"), req.get("chatid"), req.get("chatId")])
    for cand in candidates:
        cleaned = _clean_chatid_candidate(cand)
        if cleaned:
            return cleaned
    return ""


def _fail_response(code: str, message: str, *, secret: str = "") -> dict[str, Any]:
    return {
        "protocolVersion": "1.0",
        "ok": False,
        "errorCode": code,
        "error": redact_secret(message, secret),
        "result": {"errorCode": code, "delivered": 0},
    }


def _skip_or_fail(op: str, skip_reason: str, fail_code: str, fail_msg: str) -> dict[str, Any]:
    if op in ("panel.action", "channel.deliver"):
        return _fail_response(fail_code, fail_msg)
    return {"protocolVersion": "1.0", "ok": True, "result": {"skipped": skip_reason, "delivered": 0}}


def _resolve_runtime_limits(config: dict[str, Any]) -> tuple[float, int]:
    timeout_sec = float(max(1, min(int(config.get("timeoutSec") or DEFAULT_TIMEOUT_SEC), 15)))
    max_bytes = max(512, min(int(config.get("maxBytes") or DEFAULT_MAX_BYTES), HARD_MAX_BYTES))
    return timeout_sec, max_bytes


def _load_ready_ipc(op: str, config: dict[str, Any]) -> tuple[tuple[str, str] | None, dict[str, Any] | None]:
    if is_wecom_disabled_by_env():
        return None, _skip_or_fail(op, "disabled_by_env", "DISABLED", "企微通知已通过 DEV_LEAD_WECOM_NOTIFY 关闭。")
    cfg_path = resolve_config_path(config)
    wecom_cfg, skip_reason = load_wecom_config(cfg_path)
    if wecom_cfg is None:
        return None, _skip_or_fail(
            op,
            skip_reason or "config_not_found",
            "CONFIG_MISSING",
            f"未找到可用的企微配置文件：{cfg_path.name}（{skip_reason}）",
        )
    ipc_token = str(wecom_cfg.get("ipc_token") or "").strip()
    if not ipc_token:
        return None, _skip_or_fail(op, "no_ipc_token", "TOKEN_MISSING", "企微配置缺少 ipc_token，无法发送企微消息。")
    try:
        ipc_url = resolve_ipc_url(config, wecom_cfg)
    except IpcError as exc:
        return None, _fail_response(exc.code, str(exc), secret=ipc_token)
    return (ipc_url, ipc_token), None


def _build_notifier_dedupe_key(op: str, payload: dict[str, Any], events: list[dict[str, Any]]) -> str:
    if op == "panel.action":
        ts_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        return f"dev-lead:wecom:ping:{ts_ms}"
    from_c = str(payload.get("fromCursor") or 0)
    to_c = str(payload.get("toCursor") or 0)
    ids = [str(ev.get("id") or idx) for idx, ev in enumerate(events)]
    digest = hashlib.sha256(f"{from_c}:{to_c}:{','.join(ids)}".encode("utf-8")).hexdigest()[:12]
    return f"dev-lead:wecom:events:{from_c}-{to_c}-{digest}"


def _handle_channel_describe(config: dict[str, Any]) -> dict[str, Any]:
    return handle_channel_describe(config)


def _handle_channel_deliver(req: dict[str, Any], config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    ready, err_resp = _load_ready_ipc("channel.deliver", config)
    if err_resp is not None or ready is None:
        return err_resp or _fail_response("CONFIG_MISSING", "企微配置不可用。")
    ipc_url, ipc_token = ready

    delivery_id = str(payload.get("deliveryId") or req.get("deliveryId") or "").strip()
    channel_id = str(payload.get("channelId") or req.get("channelId") or "wecom").strip()
    idempotency_key = str(payload.get("idempotencyKey") or req.get("idempotencyKey") or delivery_id).strip()
    source = str(payload.get("source") or req.get("source") or "dev-lead-channel").strip() or "dev-lead-channel"
    raw_content = payload.get("content") if "content" in payload else req.get("content")

    try:
        timeout_sec, max_bytes = _resolve_runtime_limits(config)
        chatid = _resolve_channel_chatid(req, payload)
        markdown = format_channel_message(raw_content, max_bytes=max_bytes)
        if not markdown:
            return _fail_response("EMPTY_CONTENT", "channel.deliver 缺少可投递的消息正文。", secret=ipc_token)
        if idempotency_key:
            dedupe_key = idempotency_key
        else:
            digest = hashlib.sha256(f"{channel_id}:{markdown}".encode("utf-8")).hexdigest()[:16]
            dedupe_key = f"dev-lead:channel:{digest}"
        body: dict[str, Any] = {
            "format": "markdown",
            "markdown": markdown,
            "source": source,
            "dedupe_key": dedupe_key,
        }
        if chatid:
            body["chatid"] = chatid
        http_status, ipc_resp = post_wecom_report(ipc_url, ipc_token, body, chatid=chatid or None, timeout_sec=timeout_sec)
    except IpcError as exc:
        return _fail_response(exc.code, str(exc), secret=ipc_token)
    except Exception as exc:
        return _fail_response("INTERNAL_ERROR", f"企微通道投递异常：{exc}", secret=ipc_token)

    accepted_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    provider_msg_id = str(
        ipc_resp.get("msgid") or ipc_resp.get("message_id") or ipc_resp.get("id") or ""
    ).strip()
    result_doc: dict[str, Any] = {
        "deliveryId": delivery_id,
        "channelId": channel_id,
        "state": "accepted",
        "provider": "wecom",
        "providerMessageId": provider_msg_id,
        "acceptedAtMs": accepted_at_ms,
        "httpStatus": http_status,
        "dedupeKey": dedupe_key,
        "markdownBytes": len(markdown.encode("utf-8")),
        "ipcOk": bool(ipc_resp.get("ok", True)),
    }
    if chatid:
        result_doc["chatId"] = chatid
    return {
        "protocolVersion": "1.0",
        "ok": True,
        "result": result_doc,
    }


def _handle_notifier_or_ping(
    op: str, config: dict[str, Any], payload: dict[str, Any], kv: dict[str, Any],
) -> dict[str, Any]:
    ready, err_resp = _load_ready_ipc(op, config)
    if err_resp is not None or ready is None:
        return err_resp or _fail_response("CONFIG_MISSING", "企微配置不可用。")
    ipc_url, ipc_token = ready

    try:
        timeout_sec, max_bytes = _resolve_runtime_limits(config)
        is_ping = op == "panel.action"
        if is_ping:
            events: list[dict[str, Any]] = [
                {"id": 0, "leadName": "_global", "eventType": "wecom_test_ping", "payload": {"title": "面板手动测试连通性"}}
            ]
        else:
            raw_events = payload.get("events")
            events = [e for e in raw_events if isinstance(e, dict)] if isinstance(raw_events, list) else []
            if not events:
                return {"protocolVersion": "1.0", "ok": True, "result": {"delivered": 0}}

        markdown = format_events_markdown(events, is_ping=is_ping, max_bytes=max_bytes)
        dedupe_key = _build_notifier_dedupe_key(op, payload, events)
        body = {"format": "markdown", "markdown": markdown, "source": "dev-lead", "dedupe_key": dedupe_key}
        http_status, ipc_resp = post_wecom_report(ipc_url, ipc_token, body, timeout_sec=timeout_sec)
    except IpcError as exc:
        return _fail_response(exc.code, str(exc), secret=ipc_token)
    except Exception as exc:
        return _fail_response("INTERNAL_ERROR", f"企微通知执行异常：{exc}", secret=ipc_token)

    prev_stats = kv.get("delivery_stats") if isinstance(kv.get("delivery_stats"), dict) else {}
    total_delivered = int(prev_stats.get("totalDelivered") or 0) + len(events)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fallback = f"企微 IPC 投递正常：本次送达 {len(events)} 条，累计 {total_delivered} 条（HTTP {http_status}）。"

    return {
        "protocolVersion": "1.0",
        "ok": True,
        "result": {
            "channel": "wecom_ipc",
            "httpStatus": http_status,
            "delivered": len(events),
            "totalDelivered": total_delivered,
            "dedupeKey": dedupe_key,
            "markdownBytes": len(markdown.encode("utf-8")),
            "ipcOk": bool(ipc_resp.get("ok", True)),
            "deliveredAt": now_iso,
        },
        "effects": {
            "uiSlots": [
                {
                    "slot": "overview_card",
                    "cardId": "wecom-notifier-health",
                    "schemaVersion": 1,
                    "kind": "stat_row",
                    "title": f"企微通知健康（累计 {total_delivered} 条）",
                    "fallbackText": fallback,
                    "severity": "info",
                    "ttlSec": 86400,
                    "data": {
                        "channel": "wecom_ipc",
                        "httpStatus": http_status,
                        "lastDelivered": len(events),
                        "totalDelivered": total_delivered,
                        "deliveredAt": now_iso,
                        "stats": [
                            {"label": "本次送达", "value": str(len(events))},
                            {"label": "累计送达", "value": str(total_delivered)},
                            {"label": "通道", "value": "wb-wecom IPC"},
                            {"label": "状态", "value": f"HTTP {http_status}"},
                        ],
                    },
                }
            ],
            "kvPut": [
                {
                    "key": "delivery_stats",
                    "schemaVersion": 1,
                    "value": {"totalDelivered": total_delivered, "lastStatus": http_status, "deliveredAt": now_iso},
                }
            ],
        },
    }


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    op = str(req.get("operation") or req.get("op") or "notifier.deliver").strip()
    config = req.get("config") if isinstance(req.get("config"), dict) else {}
    payload = req.get("payload") if isinstance(req.get("payload"), dict) else {}
    kv = req.get("kvSnapshot") if isinstance(req.get("kvSnapshot"), dict) else {}

    if op == "channel.describe":
        return _handle_channel_describe(config)
    if op == "channel.send":
        return handle_channel_send(req, config, payload)
    if op == "channel.reply":
        return handle_channel_reply(req, config, payload)
    if op == "channel.update":
        return handle_channel_update(req, config, payload)
    if op == "channel.get_chat":
        return handle_channel_get_chat(req, config, payload)
    if op == "channel.get_user":
        return handle_channel_get_user(req, config, payload)
    if op == "channel.list_owners":
        return handle_channel_list_owners(req, config, payload)
    if op == "channel.get_messages":
        return handle_channel_get_messages(req, config, payload)
    if op == "channel.deliver":
        return _handle_channel_deliver(req, config, payload)
    if op in ("notifier.deliver", "panel.action"):
        return _handle_notifier_or_ping(op, config, payload, kv)
    return _fail_response("UNSUPPORTED_OPERATION", f"不支持的企微插件操作：{op}")


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        raw = sys.stdin.read()
        req = json.loads(raw) if raw.strip() else {}
        resp = handle_request(req if isinstance(req, dict) else {})
    except Exception as exc:
        resp = _fail_response("INVALID_REQUEST", f"插件请求解析失败：{exc}")
    print(json.dumps(resp, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
