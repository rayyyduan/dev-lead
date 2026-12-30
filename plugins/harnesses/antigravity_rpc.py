"""Antigravity Connect HTTP+JSON RPC client (`product.v1.ConversationService`).

Connects to the local Antigravity language server (`ANTIGRAVITY_LS_ADDRESS` +
`ANTIGRAVITY_CSRF_TOKEN`), bypassing system HTTP proxies for loopback calls.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

from core.utils import parse_timestamp_ms

CONVERSATION_SERVICE_PREFIX = "/product.v1.ConversationService"
DEFAULT_HTTP_TIMEOUT_SEC = 3.0
MAX_LIST_PAGES = 5


def resolve_ls_config(
    ls_address: str | None = None,
    csrf_token: str | None = None,
) -> tuple[str, str]:
    addr = (ls_address if ls_address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
    token = (csrf_token if csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
    return addr, token


def build_service_url(ls_address: str, method: str) -> str:
    base = ls_address.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = f"http://{base}"
    return f"{base}{CONVERSATION_SERVICE_PREFIX}/{method}"


def call_conversation_service(
    method: str,
    payload: dict[str, Any] | None = None,
    *,
    ls_address: str | None = None,
    csrf_token: str | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
) -> tuple[dict[str, Any] | None, str]:
    """Invoke a `product.v1.ConversationService/<method>` Connect HTTP+JSON RPC."""
    addr, token = resolve_ls_config(ls_address, csrf_token)
    if not addr:
        return None, "ANTIGRAVITY_LS_ADDRESS is not configured"

    url = build_service_url(addr, method)
    body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
    }
    if token:
        headers["x-antigravity-csrf-token"] = token

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    # Bypass system HTTP proxies for local language server calls.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=max(0.2, float(timeout))) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return {}, ""
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                return None, f"Unexpected non-object response from {method}"
            return parsed, ""
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()[:240]
        except Exception:
            pass
        return None, f"HTTP {exc.code} from {method}: {detail or exc.reason}"
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return None, f"{method} unreachable: {exc}"


def list_host_conversations(
    *,
    include_archived: bool = False,
    project_id: str | None = None,
    tags: list[str] | None = None,
    page_size: int = 100,
    ls_address: str | None = None,
    csrf_token: str | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
) -> tuple[list[dict[str, Any]], bool, str]:
    """Fetch local Antigravity conversations via `ListConversations` with pagination."""
    all_items: list[dict[str, Any]] = []
    page_token = ""
    eff_page_size = max(1, min(int(page_size), 100))

    for _ in range(MAX_LIST_PAGES):
        req_body: dict[str, Any] = {
            "pageSize": eff_page_size,
            "includeArchived": bool(include_archived),
        }
        if project_id:
            req_body["projectId"] = str(project_id).strip()
        if tags:
            req_body["tags"] = [str(t).strip() for t in tags if str(t).strip()]
        if page_token:
            req_body["pageToken"] = page_token

        data, err = call_conversation_service(
            "ListConversations",
            req_body,
            ls_address=ls_address,
            csrf_token=csrf_token,
            timeout=timeout,
        )
        if data is None:
            return [], False, err

        batch = data.get("conversations")
        if isinstance(batch, list):
            for item in batch:
                if isinstance(item, dict) and str(item.get("id") or "").strip():
                    all_items.append(item)

        next_token = str(data.get("nextPageToken") or "").strip()
        if not next_token or next_token == page_token:
            break
        page_token = next_token

    return all_items, True, ""


def parse_iso_ms(raw: Any) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    parsed = parse_timestamp_ms(text)
    if parsed is not None:
        return parsed
    try:
        norm = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(round(dt.timestamp() * 1000))
    except ValueError:
        return None


__all__ = [
    "CONVERSATION_SERVICE_PREFIX",
    "DEFAULT_HTTP_TIMEOUT_SEC",
    "MAX_LIST_PAGES",
    "build_service_url",
    "call_conversation_service",
    "list_host_conversations",
    "parse_iso_ms",
    "resolve_ls_config",
]
