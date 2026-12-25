#!/usr/bin/env python3
"""Async webhook notifier plugin (`subprocess_stdio` + stdlib `urllib.request`).

Supports Feishu, Slack, and generic JSON webhooks with health card updates.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from typing import Any


def _detect_kind(url: str, configured: str) -> str:
    clean = str(configured or "auto").strip().lower()
    if clean in ("feishu", "slack", "generic"):
        return clean
    low_url = url.lower()
    if "feishu.cn" in low_url or "larksuite.com" in low_url:
        return "feishu"
    if "hooks.slack.com" in low_url:
        return "slack"
    return "generic"


def _format_summary(events: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for ev in events[:5]:
        ev_type = str(ev.get("eventType") or "event")
        lead = str(ev.get("leadName") or "_global")
        p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        title = str(p.get("title") or p.get("message") or p.get("summary") or ev_type).strip()
        lines.append(f"[{lead}] {ev_type}: {title}")
    if len(events) > 5:
        lines.append(f"... 另有 {len(events) - 5} 条事件")
    return "\n".join(lines) if lines else "[dev-lead] Webhook 连通性测试"


def _build_body(kind: str, events: list[dict[str, Any]], summary: str) -> dict[str, Any]:
    if kind == "feishu":
        return {"msg_type": "text", "content": {"text": f"[dev-lead 通知]\n{summary}"}}
    if kind == "slack":
        return {"text": f"*dev-lead 通知*\n{summary}"}
    return {"source": "dev-lead", "count": len(events), "summary": summary, "events": events}


def _post_json(url: str, body: dict[str, Any], *, timeout_sec: float = 5.0) -> int:
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"Webhook URL 必须使用 http:// 或 https://：{url!r}")
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "dev-lead-webhook-notifier/1.0"}
    secret = os.environ.get("DEV_LEAD_WEBHOOK_SECRET", "").strip()
    if secret:
        headers["X-Dev-Lead-Secret"] = secret
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        status = int(getattr(resp, "status", 200))
        if status < 200 or status >= 300:
            raise RuntimeError(f"Webhook 返回非 2xx 状态码：{status}")
        return status


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    op = str(req.get("operation") or "notifier.deliver")
    config = req.get("config") if isinstance(req.get("config"), dict) else {}
    payload = req.get("payload") if isinstance(req.get("payload"), dict) else {}
    kv = req.get("kvSnapshot") if isinstance(req.get("kvSnapshot"), dict) else {}

    url = os.environ.get("DEV_LEAD_WEBHOOK_URL", "").strip() or str(config.get("url") or "").strip()
    if not url:
        if op == "panel.action":
            raise ValueError("未配置 DEV_LEAD_WEBHOOK_URL，无法发送测试通知。")
        return {"protocolVersion": "1.0", "ok": True, "result": {"skipped": "no_webhook_url", "delivered": 0}}

    kind = _detect_kind(url, os.environ.get("DEV_LEAD_WEBHOOK_KIND", "") or str(config.get("kind") or "auto"))
    timeout_sec = float(max(1, min(int(config.get("timeoutSec") or 5), 30)))

    if op == "panel.action":
        events = [{"id": 0, "leadName": "_global", "eventType": "webhook_test_ping", "payload": {"title": "面板手动测试连通性"}}]
    else:
        raw_events = payload.get("events")
        events = [e for e in raw_events if isinstance(e, dict)] if isinstance(raw_events, list) else []
        if not events:
            return {"protocolVersion": "1.0", "ok": True, "result": {"delivered": 0}}

    summary = _format_summary(events)
    body = _build_body(kind, events, summary)
    http_status = _post_json(url, body, timeout_sec=timeout_sec)

    prev_stats = kv.get("delivery_stats") if isinstance(kv.get("delivery_stats"), dict) else {}
    total_delivered = int(prev_stats.get("totalDelivered") or 0) + len(events)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fallback = f"Webhook({kind}) 投递正常：本次送达 {len(events)} 条，累计 {total_delivered} 条（HTTP {http_status}）。"

    return {
        "protocolVersion": "1.0",
        "ok": True,
        "result": {
            "kind": kind, "httpStatus": http_status,
            "delivered": len(events), "totalDelivered": total_delivered, "deliveredAt": now_iso,
        },
        "effects": {
            "uiSlots": [
                {
                    "slot": "overview_card",
                    "cardId": "webhook-notifier-health",
                    "schemaVersion": 1,
                    "kind": "stat_row",
                    "title": f"外部通知健康（累计 {total_delivered} 条）",
                    "fallbackText": fallback,
                    "severity": "info",
                    "ttlSec": 86400,
                    "data": {
                        "kind": kind, "httpStatus": http_status,
                        "lastDelivered": len(events), "totalDelivered": total_delivered, "deliveredAt": now_iso,
                        "stats": [
                            {"label": "本次送达", "value": str(len(events))},
                            {"label": "累计送达", "value": str(total_delivered)},
                            {"label": "通道", "value": kind},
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


def main() -> int:
    for s in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    raw = sys.stdin.read()
    req = json.loads(raw) if raw.strip() else {}
    print(json.dumps(handle_request(req if isinstance(req, dict) else {}), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
