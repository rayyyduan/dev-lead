#!/usr/bin/env python3
"""Example subprocess_stdio plugin (`x daily-brief`) that summarizes active work and writes an overview card.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from typing import Any


def _parse_lead_filter(args: list[str]) -> str:
    for idx, tok in enumerate(args):
        if tok == "--lead" and idx + 1 < len(args):
            return str(args[idx + 1]).strip()
        if tok.startswith("--lead="):
            return tok.split("=", 1)[1].strip()
    return ""


def _build_brief(payload: dict[str, Any]) -> dict[str, Any]:
    raw_args = [str(x) for x in (payload.get("args") or [])]
    lead_filter = _parse_lead_filter(raw_args)

    instances = payload.get("instances") if isinstance(payload.get("instances"), list) else []
    tasks = payload.get("tasks") if isinstance(payload.get("tasks"), list) else []
    decisions = payload.get("decisions") if isinstance(payload.get("decisions"), list) else []

    if lead_filter:
        instances = [i for i in instances if i.get("name") == lead_filter]
        tasks = [t for t in tasks if t.get("lead_name") == lead_filter]
        decisions = [d for d in decisions if d.get("lead_name") == lead_filter]

    active_tasks = [t for t in tasks if t.get("state") not in ("done", "canceled")]
    pending_decisions = [d for d in decisions if d.get("status") == "pending"]
    scope_label = f"实例 {lead_filter}" if lead_filter else f"全部 {len(instances)} 个实例"

    summary = f"{scope_label}：在途任务 {len(active_tasks)} 项，待拍板 {len(pending_decisions)} 项。"
    lines = [f"- **{summary}**"]
    for task in active_tasks[:5]:
        code = task.get("code") or task.get("id") or ""
        lines.append(f"- [任务 {code}] ({task.get('lead_name', '')}) {task.get('title', '')}")
    for dec in pending_decisions[:5]:
        lines.append(f"- [待拍板 {dec.get('decision_id', '')}] ({dec.get('lead_name', '')}) {dec.get('title', '')}")

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    markdown = "\n".join(lines)
    return {
        "protocolVersion": "1.0",
        "ok": True,
        "result": {
            "summary": summary,
            "leadFilter": lead_filter or None,
            "instanceCount": len(instances),
            "activeTaskCount": len(active_tasks),
            "pendingDecisionCount": len(pending_decisions),
            "lines": lines,
            "generatedAt": generated_at,
        },
        "effects": {
            "uiSlots": [
                {
                    "slot": "overview_card",
                    "cardId": "local-daily-brief",
                    "schemaVersion": 1,
                    "kind": "markdown_card",
                    "title": f"今日研发简报（{len(active_tasks)} 在途 / {len(pending_decisions)} 待拍板）",
                    "fallbackText": summary,
                    "severity": "warn" if pending_decisions else "info",
                    "ttlSec": 86400,
                    "data": {
                        "markdown": markdown,
                        "activeTaskCount": len(active_tasks),
                        "pendingDecisionCount": len(pending_decisions),
                        "generatedAt": generated_at,
                    },
                }
            ],
            "kvPut": [
                {
                    "key": "last_brief",
                    "schemaVersion": 1,
                    "value": {
                        "summary": summary,
                        "activeTaskCount": len(active_tasks),
                        "pendingDecisionCount": len(pending_decisions),
                        "generatedAt": generated_at,
                    },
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
    payload = req.get("payload") if isinstance(req, dict) and isinstance(req.get("payload"), dict) else {}
    resp = _build_brief(payload)
    print(json.dumps(resp, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
