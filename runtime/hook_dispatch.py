"""Layer 2 hook handler registration (dependency inversion) and standalone PreToolUse fallback.

Allows Layer 3 (`hooks/service_runner.py` / `hooks/dev-lead-hook.py`) to inject the full
hook runtime into `runtime/service.py` without `runtime/` or `core/` ever statically
importing `hooks/`. When no hook handler is injected, provides a core-backed fallback
for `PreToolUse` gates and `PreInvocation` turn-budget resets using only `core/` primitives.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from core.errors import GateSecurityError
from core.gate import evaluate_pre_tool_use
from core.schema import open_db
from core.store import append_event, get_session_binding
from core.utils import DEFAULT_HARNESS, db_path_for, normalize_harness

_HOOK_HANDLER_LOCK = threading.Lock()
_REGISTERED_HOOK_HANDLER: Any = None


def register_hook_handler(handler: Any) -> None:
    """Register an upper-layer hook handler via dependency inversion (`hooks/` -> `runtime/`)."""
    global _REGISTERED_HOOK_HANDLER
    with _HOOK_HANDLER_LOCK:
        _REGISTERED_HOOK_HANDLER = handler


def get_registered_hook_handler() -> Any:
    with _HOOK_HANDLER_LOCK:
        return _REGISTERED_HOOK_HANDLER


def parse_hook_harness_arg(argv: list[str]) -> str | None:
    i = 0
    while i < len(argv):
        if argv[i] == "--harness" and i + 1 < len(argv):
            return argv[i + 1].strip() or None
        if argv[i].startswith("--harness="):
            return argv[i].split("=", 1)[1].strip() or None
        i += 1
    return None


def is_core_pre_tool_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    ev = str(payload.get("hookEventName") or payload.get("hook_event_name") or payload.get("event") or "").strip().lower()
    return ev in ("pretooluse", "pre_tool_use", "pre_tool") or ("toolCall" in payload) or ("tool_name" in payload)


def format_core_pre_tool_output(harness: str, decision: str, reason: str = "") -> dict[str, Any]:
    if str(decision or "").strip().upper() != "DENY" or not reason:
        return {}
    h = str(harness or DEFAULT_HARNESS).strip().lower()
    if h in ("claude", "codex"):
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}
    if h == "cursor":
        return {"permission": "deny", "user_message": reason, "agent_message": reason}
    return {"decision": "deny", "reason": reason}


def is_core_security_exception(exc: BaseException) -> bool:
    return isinstance(exc, GateSecurityError) or type(exc).__name__ == "WorkspaceTrustError"


def _extract_core_hook_fields(payload: dict[str, Any], harness: str | None) -> tuple[str, str, str, Any, str]:
    h = normalize_harness(harness or DEFAULT_HARNESS)
    sid = str(
        payload.get("conversationId") or payload.get("conversation_id")
        or payload.get("session_id") or payload.get("sessionId")
        or payload.get("thread_id") or payload.get("threadId")
        or os.environ.get("CODEX_THREAD_ID") or ""
    ).strip()
    cwd = str(payload.get("cwd") or payload.get("workspace") or "").strip()
    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tc.get("name") or payload.get("tool_name") or payload.get("toolName") or "").strip()
    tool_input = tc.get("args") if "args" in tc else (payload.get("tool_input") if "tool_input" in payload else payload.get("toolInput") or {})
    if isinstance(tool_input, str) and tool_input.strip().startswith(("{", "[")):
        try:
            tool_input = json.loads(tool_input)
        except json.JSONDecodeError:
            pass
    return h, sid, tool_name, tool_input, cwd


def handle_core_hook_fallback(
    payload: dict[str, Any],
    *,
    home: Path,
    harness: str | None,
    conn: sqlite3.Connection | None,
    db_pool: Any,
    turn_tracker: Any,
    is_pre_tool: bool,
    turn_guard_mode: str | None,
) -> dict[str, Any]:
    """Standalone core-backed fallback for `op=hook` when no `hooks/` runtime has been registered."""
    h, sid, tool_name, tool_input, cwd = _extract_core_hook_fields(payload, harness)
    if not sid or not db_path_for(home).is_file():
        return {}
    if is_pre_tool:
        res = evaluate_pre_tool_use(
            home, sid, h, tool_name, tool_input,
            conn=conn, cwd=cwd, turn_tracker=turn_tracker, turn_guard_mode=turn_guard_mode,
        )
        if res.get("decision") == "DENY":
            try:
                ev_conn = conn or open_db(home)
                try:
                    append_event(
                        ev_conn, home, str(res.get("lead_name") or "_global"), "pre_tool_denied",
                        {"rule": res.get("rule"), "tool": tool_name, "sessionId": sid, "harness": h},
                        bump=False,
                    )
                finally:
                    if conn is None:
                        ev_conn.close()
            except Exception:
                pass
            return format_core_pre_tool_output(h, "DENY", str(res.get("reason") or ""))
        return {}
    if payload.get("invocationNum", 0) not in (0, None):
        return {}
    with db_pool.acquire(home, create_if_missing=False) as rconn:
        if rconn is not None:
            sb = get_session_binding(rconn, sid, harness=h, home=home) or get_session_binding(rconn, sid)
            lead = str(sb["lead_name"]) if sb else ""
            if not lead:
                row = rconn.execute("SELECT name FROM instances WHERE owner_session = ? LIMIT 1", (sid,)).fetchone()
                lead = str(row["name"]) if row is not None else ""
            if lead and turn_tracker is not None:
                tk = str(payload.get("turn_id") or payload.get("lastUserInput") or payload.get("prompt") or "")[:64]
                turn_tracker.reset_turn(lead, sid, tk)
    return {}


__all__ = [
    "format_core_pre_tool_output",
    "get_registered_hook_handler",
    "handle_core_hook_fallback",
    "is_core_pre_tool_payload",
    "is_core_security_exception",
    "parse_hook_harness_arg",
    "register_hook_handler",
]
