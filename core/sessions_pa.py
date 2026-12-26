"""Unified session panorama & lifecycle PA over Antigravity `ConversationService` + SQLite.

Connects to the local Antigravity language server (`ANTIGRAVITY_LS_ADDRESS` +
`ANTIGRAVITY_CSRF_TOKEN`) over Connect HTTP+JSON (`product.v1.ConversationService`),
cross-aligning live conversations with SQLite `instances` / `tasks` / `decisions` /
`session_bindings`. Gracefully degrades to a pure SQLite perspective when host API
environment variables are absent or unreachable.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .context_builder import DEFAULT_TOKEN_BUDGET, build_recovery_context
from .errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError
from .store import (
    append_event,
    bind_session,
    claim_owner,
    get_instance,
    list_decisions,
    list_instances,
    list_tasks,
    mark_session_renamed,
)
from .utils import DEFAULT_HARNESS, ms_to_iso, now_ms, parse_timestamp_ms, resolve_home
from .watchdog import evaluate_instance_health, resolve_stall_threshold_ms

CONVERSATION_SERVICE_PREFIX = "/product.v1.ConversationService"
DEFAULT_IDLE_MINUTES = 30
DEFAULT_HTTP_TIMEOUT_SEC = 3.0
MAX_LIST_PAGES = 5

SESSION_CATEGORIES: tuple[str, ...] = (
    "running",
    "waiting_decision",
    "stalled",
    "archivable",
    "orphan",
)

_HEADER_EMOJI_RE = re.compile(r"^\s*>?\s*([^\s:：A-Za-z0-9\[\(]{1,4})\s*[:：]")


def _resolve_ls_config(
    ls_address: str | None = None,
    csrf_token: str | None = None,
) -> tuple[str, str]:
    addr = (ls_address if ls_address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
    token = (csrf_token if csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
    return addr, token


def _build_service_url(ls_address: str, method: str) -> str:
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
    addr, token = _resolve_ls_config(ls_address, csrf_token)
    if not addr:
        return None, "ANTIGRAVITY_LS_ADDRESS is not configured"

    url = _build_service_url(addr, method)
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


def _parse_iso_ms(raw: Any) -> int | None:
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


def _list_session_bindings(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT harness, session_id, lead_name, renamed_for, updated_at_ms "
        "FROM session_bindings ORDER BY updated_at_ms DESC"
    ).fetchall()
    return [
        {
            "harness": str(r["harness"] or DEFAULT_HARNESS),
            "session_id": str(r["session_id"] or "").strip(),
            "lead_name": str(r["lead_name"] or "").strip(),
            "renamed_for": str(r["renamed_for"] or "").strip(),
            "updated_at_ms": int(r["updated_at_ms"] or 0),
        }
        for r in rows
        if str(r["session_id"] or "").strip()
    ]


def _classify_session(
    *,
    lead_name: str | None,
    archived: bool,
    run_state: str,
    active_task_count: int,
    pending_decision_count: int,
    stalled_task_count: int,
    idle_ms: int,
    idle_threshold_ms: int,
    stall_threshold_ms: int,
) -> tuple[str, str]:
    if archived:
        return "archived", "会话已归档"
    if not lead_name:
        return "orphan", "未绑定任何 dev-lead 实例的活跃会话"
    if run_state in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"):
        return "running", f"客户端正在执行（{run_state}）"
    if pending_decision_count > 0:
        return "waiting_decision", f"存在 {pending_decision_count} 条待拍板"
    if stalled_task_count > 0:
        return "stalled", f"存在 {stalled_task_count} 条停滞活跃任务"
    if active_task_count > 0 and idle_ms >= stall_threshold_ms:
        return "stalled", f"存在 {active_task_count} 条活跃任务且空闲超过停滞阈值"
    if active_task_count > 0:
        return "running", f"存在 {active_task_count} 条在途活跃任务"
    if idle_ms >= idle_threshold_ms:
        return "archivable", f"无活跃任务/待拍板且已空闲 {idle_ms // 60000} 分钟，可归档"
    return "idle", "无活跃任务/待拍板，仍在近期活跃窗口内"


def _derive_lead_title(inst: dict[str, Any], lead_name: str) -> str:
    header = str(inst.get("header") or "").strip()
    match = _HEADER_EMOJI_RE.match(header)
    emoji = match.group(1) if match else "🐱"
    return f"{emoji} {lead_name}"


def list_sessions_panorama(
    conn: sqlite3.Connection,
    home: str | Path | None = None,
    *,
    lead_name: str = "",
    idle_minutes: int = DEFAULT_IDLE_MINUTES,
    stall_minutes: int | None = None,
    include_archived: bool = False,
    ls_address: str | None = None,
    csrf_token: str | None = None,
    now_ms_val: int | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Cross-align Antigravity `ListConversations` with SQLite state and classify sessions."""
    home_path = resolve_home(home)
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    clean_lead = str(lead_name or "").strip()
    eff_idle_min = max(0, int(idle_minutes))
    idle_threshold_ms = eff_idle_min * 60 * 1000
    stall_threshold_ms = (
        max(1, int(stall_minutes)) * 60 * 1000
        if stall_minutes is not None
        else resolve_stall_threshold_ms()
    )
    eff_stall_min = int(round(stall_threshold_ms / 60000.0))

    instances = list_instances(conn)
    inst_by_name: dict[str, dict[str, Any]] = {inst["name"]: inst for inst in instances}
    lead_stats: dict[str, dict[str, Any]] = {}
    for name in inst_by_name:
        active_tasks = list_tasks(conn, name, status="active")
        pending_decs = list_decisions(conn, name, status="pending")
        health = evaluate_instance_health(conn, home_path, name, now_ms_val=ref_ms) if active_tasks else {
            "stalledCount": 0,
            "readyToCollectCount": 0,
            "alertCount": 0,
        }
        lead_stats[name] = {
            "activeTaskCount": len(active_tasks),
            "pendingDecisionCount": len(pending_decs),
            "stalledTaskCount": int(health.get("stalledCount") or 0),
            "readyToCollectCount": int(health.get("readyToCollectCount") or 0),
            "alertCount": int(health.get("alertCount") or 0),
        }

    bindings_by_sid: dict[str, dict[str, Any]] = {}
    for b in _list_session_bindings(conn):
        sid = b["session_id"]
        if sid not in bindings_by_sid:
            bindings_by_sid[sid] = b

    owner_lead_by_sid: dict[str, str] = {}
    for name, inst in inst_by_name.items():
        owner_sid = str(inst.get("owner_session") or "").strip()
        if owner_sid:
            owner_lead_by_sid[owner_sid] = name
            if owner_sid not in bindings_by_sid:
                bindings_by_sid[owner_sid] = {
                    "harness": str(inst.get("owner_harness") or DEFAULT_HARNESS),
                    "session_id": owner_sid,
                    "lead_name": name,
                    "renamed_for": "",
                    "updated_at_ms": int(inst.get("owner_updated_at_ms") or inst.get("updated_at_ms") or 0),
                }

    host_convs, host_available, host_error = list_host_conversations(
        include_archived=include_archived,
        ls_address=ls_address,
        csrf_token=csrf_token,
        timeout=timeout,
    )
    host_by_sid: dict[str, dict[str, Any]] = {}
    for conv in host_convs:
        cid = str(conv.get("id") or "").strip()
        if cid:
            host_by_sid[cid] = conv

    all_sids: list[str] = []
    seen: set[str] = set()
    for cid in host_by_sid:
        if cid not in seen:
            seen.add(cid)
            all_sids.append(cid)
    for sid in bindings_by_sid:
        if sid not in seen:
            seen.add(sid)
            all_sids.append(sid)

    sessions: list[dict[str, Any]] = []
    for sid in all_sids:
        conv = host_by_sid.get(sid)
        binding = bindings_by_sid.get(sid)

        meta = conv.get("metadata") if isinstance(conv, dict) and isinstance(conv.get("metadata"), dict) else {}
        ann = conv.get("annotations") if isinstance(conv, dict) and isinstance(conv.get("annotations"), dict) else {}
        state = conv.get("state") if isinstance(conv, dict) and isinstance(conv.get("state"), dict) else {}

        parent_cid = str(meta.get("parentConversationId") or "").strip()
        if parent_cid and binding is None:
            # Skip unbound child subagent conversations in panorama noise.
            continue

        bound_lead = (binding["lead_name"] if binding else None) or owner_lead_by_sid.get(sid)
        if bound_lead and bound_lead not in inst_by_name:
            bound_lead = None
        if clean_lead and bound_lead != clean_lead:
            continue

        inst = inst_by_name.get(bound_lead) if bound_lead else None
        stats = lead_stats.get(bound_lead, {}) if bound_lead else {}
        is_owner = bool(inst and str(inst.get("owner_session") or "").strip() == sid)
        archived = bool(ann.get("archived")) if conv is not None else False
        if archived and not include_archived:
            continue

        run_state = str(state.get("runState") or ("RUN_STATE_UNKNOWN" if conv is None else "RUN_STATE_IDLE"))
        title = str(ann.get("title") or state.get("summary") or "").strip()
        if not title and bound_lead:
            title = _derive_lead_title(inst or {}, bound_lead)

        host_update_ms = _parse_iso_ms(state.get("updateTime")) or _parse_iso_ms(meta.get("createTime"))
        sqlite_update_ms = max(
            int(binding["updated_at_ms"]) if binding else 0,
            int(inst["updated_at_ms"]) if (inst and is_owner) else 0,
        )
        last_activity_ms = host_update_ms if host_update_ms is not None else (sqlite_update_ms or ref_ms)
        idle_ms = max(0, ref_ms - last_activity_ms)

        active_tasks = int(stats.get("activeTaskCount") or 0)
        pending_decs = int(stats.get("pendingDecisionCount") or 0)
        stalled_tasks = int(stats.get("stalledTaskCount") or 0)
        category, reason = _classify_session(
            lead_name=bound_lead,
            archived=archived,
            run_state=run_state,
            active_task_count=active_tasks,
            pending_decision_count=pending_decs,
            stalled_task_count=stalled_tasks,
            idle_ms=idle_ms,
            idle_threshold_ms=idle_threshold_ms,
            stall_threshold_ms=stall_threshold_ms,
        )

        harness = (
            str(binding["harness"])
            if binding and binding.get("harness")
            else (DEFAULT_HARNESS if conv is not None else DEFAULT_HARNESS)
        )
        sessions.append({
            "sessionId": sid,
            "leadName": bound_lead,
            "harness": harness,
            "isOwner": is_owner,
            "title": title,
            "summary": str(state.get("summary") or "").strip(),
            "runState": run_state,
            "archived": archived,
            "pinned": bool(ann.get("pinned")) if conv is not None else False,
            "starred": bool(ann.get("starred")) if conv is not None else False,
            "projectId": str(meta.get("projectId") or ""),
            "tags": list(ann.get("tags") or meta.get("tags") or []),
            "inHostApi": conv is not None,
            "inSqlite": binding is not None,
            "activeTaskCount": active_tasks,
            "pendingDecisionCount": pending_decs,
            "stalledTaskCount": stalled_tasks,
            "readyToCollectCount": int(stats.get("readyToCollectCount") or 0),
            "lastActivityMs": last_activity_ms,
            "lastActivityIso": ms_to_iso(last_activity_ms),
            "idleMinutes": round(idle_ms / 60000.0, 1),
            "category": category,
            "reason": reason,
        })

    category_rank = {
        "waiting_decision": 0,
        "stalled": 1,
        "running": 2,
        "archivable": 3,
        "orphan": 4,
        "idle": 5,
        "archived": 6,
    }
    sessions.sort(key=lambda s: (category_rank.get(s["category"], 9), -int(s["lastActivityMs"] or 0), s["sessionId"]))

    counts: dict[str, int] = {cat: 0 for cat in (*SESSION_CATEGORIES, "idle", "archived")}
    by_category: dict[str, list[dict[str, Any]]] = {cat: [] for cat in SESSION_CATEGORIES}
    for item in sessions:
        cat = item["category"]
        counts[cat] = counts.get(cat, 0) + 1
        if cat in by_category:
            by_category[cat].append(item)

    return {
        "ok": True,
        "action": "list",
        "hostApiAvailable": host_available,
        "hostApiError": host_error,
        "nowMs": ref_ms,
        "idleMinutes": eff_idle_min,
        "stallMinutes": eff_stall_min,
        "leadFilter": clean_lead or None,
        "total": len(sessions),
        "counts": counts,
        "sessions": sessions,
        "byCategory": by_category,
    }


def handoff_session(
    conn: sqlite3.Connection,
    home: str | Path,
    *,
    lead_name: str,
    dry_run: bool = False,
    old_session_id: str = "",
    model: str = "",
    project_id: str = "",
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    ls_address: str | None = None,
    csrf_token: str | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Generate a <=2,500-token handoff capsule, open a clean `🐱 <lead>` session, and archive the old one."""
    home_path = resolve_home(home)
    clean_lead = str(lead_name or "").strip()
    if not clean_lead:
        raise KernelError(ERROR_INVALID_ARGS, "lead_name is required for session handoff")
    inst = get_instance(conn, clean_lead)
    if inst is None:
        raise KernelError(ERROR_NOT_FOUND, f"Instance not found: {clean_lead}")

    eff_budget = max(200, min(int(token_budget), DEFAULT_TOKEN_BUDGET))
    ctx = build_recovery_context(
        conn,
        home_path,
        lead_name=clean_lead,
        purpose="handoff",
        token_budget=eff_budget,
    )
    new_title = _derive_lead_title(inst, clean_lead)
    eff_old_sid = str(old_session_id or "").strip() or str(inst.get("owner_session") or "").strip()
    eff_project = str(project_id or "").strip() or os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    eff_model = str(model or "").strip()

    capsule = str(ctx.get("text") or "").strip()
    token_est = int(ctx.get("estimatedTokens") or 0)
    handoff_prompt = f"/dev-lead {clean_lead}\n\n[会话交接胶囊]\n{capsule}"
    create_payload: dict[str, Any] = {
        "title": new_title,
        "tags": ["dev-lead", f"lead:{clean_lead}"],
        "prompt": [{"text": handoff_prompt}],
    }
    if eff_project:
        create_payload["projectId"] = eff_project
    if eff_model:
        create_payload["model"] = eff_model

    addr, _ = _resolve_ls_config(ls_address, csrf_token)
    if dry_run:
        return {
            "ok": True,
            "action": "handoff",
            "dryRun": True,
            "hostApiAvailable": bool(addr),
            "leadName": clean_lead,
            "newTitle": new_title,
            "oldSessionId": eff_old_sid or None,
            "tokenEstimate": token_est,
            "tokenBudget": eff_budget,
            "wouldCreate": {
                "title": new_title,
                "projectId": eff_project or None,
                "model": eff_model or None,
                "tags": create_payload["tags"],
                "promptChars": len(handoff_prompt),
            },
            "wouldArchive": eff_old_sid or None,
            "contextPreview": capsule,
        }

    created_resp, create_err = call_conversation_service(
        "CreateConversation",
        create_payload,
        ls_address=ls_address,
        csrf_token=csrf_token,
        timeout=timeout,
    )
    if created_resp is None:
        return {
            "ok": False,
            "action": "handoff",
            "dryRun": False,
            "hostApiAvailable": False,
            "leadName": clean_lead,
            "oldSessionId": eff_old_sid or None,
            "tokenEstimate": token_est,
            "tokenBudget": eff_budget,
            "error": create_err,
        }

    conv = created_resp.get("conversation") if isinstance(created_resp.get("conversation"), dict) else created_resp
    new_sid = str((conv or {}).get("id") or "").strip()
    if not new_sid:
        return {
            "ok": False,
            "action": "handoff",
            "dryRun": False,
            "hostApiAvailable": True,
            "leadName": clean_lead,
            "error": "CreateConversation succeeded without returning conversation.id",
            "rawResponse": created_resp,
        }

    claim_owner(
        conn,
        home_path,
        clean_lead,
        new_sid,
        harness=DEFAULT_HARNESS,
        cwd=str(inst.get("workspace") or inst.get("owner_cwd") or ""),
    )
    bind_session(conn, home_path, new_sid, clean_lead, harness=DEFAULT_HARNESS)
    mark_session_renamed(conn, home_path, new_sid, clean_lead, harness=DEFAULT_HARNESS)

    old_archived = False
    archive_error = ""
    if eff_old_sid and eff_old_sid != new_sid:
        upd_resp, upd_err = call_conversation_service(
            "UpdateConversation",
            {"conversationId": eff_old_sid, "annotations": {"archived": True}},
            ls_address=ls_address,
            csrf_token=csrf_token,
            timeout=timeout,
        )
        if upd_resp is not None:
            old_archived = True
        else:
            archive_error = upd_err

    append_event(
        conn,
        home_path,
        clean_lead,
        "session_handoff",
        {
            "oldSessionId": eff_old_sid or None,
            "newSessionId": new_sid,
            "newTitle": new_title,
            "oldArchived": old_archived,
            "archiveError": archive_error or None,
            "tokenEstimate": token_est,
        },
    )

    return {
        "ok": True,
        "action": "handoff",
        "dryRun": False,
        "hostApiAvailable": True,
        "leadName": clean_lead,
        "newSessionId": new_sid,
        "newTitle": new_title,
        "oldSessionId": eff_old_sid or None,
        "oldArchived": old_archived,
        "archiveError": archive_error,
        "tokenEstimate": token_est,
        "tokenBudget": eff_budget,
        "conversation": conv,
    }


def archive_done_sessions(
    conn: sqlite3.Connection,
    home: str | Path | None = None,
    *,
    lead_name: str = "",
    idle_minutes: int = DEFAULT_IDLE_MINUTES,
    dry_run: bool = True,
    ls_address: str | None = None,
    csrf_token: str | None = None,
    now_ms_val: int | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Identify (and optionally archive) bound sessions with zero active tasks/decisions past `idle_minutes`."""
    home_path = resolve_home(home)
    panorama = list_sessions_panorama(
        conn,
        home_path,
        lead_name=lead_name,
        idle_minutes=idle_minutes,
        include_archived=False,
        ls_address=ls_address,
        csrf_token=csrf_token,
        now_ms_val=now_ms_val,
        timeout=timeout,
    )
    candidates = [
        item
        for item in panorama["sessions"]
        if item["category"] == "archivable" and item["leadName"] and not item["archived"]
    ]

    if dry_run:
        return {
            "ok": True,
            "action": "archive_done",
            "dryRun": True,
            "hostApiAvailable": panorama["hostApiAvailable"],
            "hostApiError": panorama["hostApiError"],
            "idleMinutes": panorama["idleMinutes"],
            "candidateCount": len(candidates),
            "candidates": candidates,
            "archivedCount": 0,
            "archived": [],
        }

    if not panorama["hostApiAvailable"]:
        return {
            "ok": False,
            "action": "archive_done",
            "dryRun": False,
            "hostApiAvailable": False,
            "hostApiError": panorama["hostApiError"],
            "error": panorama["hostApiError"] or "Antigravity ConversationService is unavailable",
            "idleMinutes": panorama["idleMinutes"],
            "candidateCount": len(candidates),
            "candidates": candidates,
            "archivedCount": 0,
            "archived": [],
        }

    archived: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for cand in candidates:
        sid = cand["sessionId"]
        if not cand.get("inHostApi"):
            continue
        upd_resp, upd_err = call_conversation_service(
            "UpdateConversation",
            {"conversationId": sid, "annotations": {"archived": True}},
            ls_address=ls_address,
            csrf_token=csrf_token,
            timeout=timeout,
        )
        if upd_resp is not None:
            archived.append({"sessionId": sid, "leadName": cand["leadName"], "title": cand["title"]})
            append_event(
                conn,
                home_path,
                cand["leadName"],
                "session_archived",
                {"sessionId": sid, "idleMinutes": cand["idleMinutes"]},
            )
        else:
            errors.append({"sessionId": sid, "leadName": cand["leadName"], "error": upd_err})

    return {
        "ok": len(errors) == 0,
        "action": "archive_done",
        "dryRun": False,
        "hostApiAvailable": True,
        "hostApiError": "",
        "idleMinutes": panorama["idleMinutes"],
        "candidateCount": len(candidates),
        "candidates": candidates,
        "archivedCount": len(archived),
        "archived": archived,
        "errors": errors,
    }


__all__ = [
    "CONVERSATION_SERVICE_PREFIX",
    "DEFAULT_IDLE_MINUTES",
    "SESSION_CATEGORIES",
    "archive_done_sessions",
    "call_conversation_service",
    "handoff_session",
    "list_host_conversations",
    "list_sessions_panorama",
]
