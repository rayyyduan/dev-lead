"""Lightweight Fail-Open PreToolUse bridge for `core.dispatch_guard`.

Pure Python 3.12 stdlib, zero external dependencies. Never denies or blocks tool execution.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import core

__all__ = ["format_soft_allow_reminder", "run_pre_tool_dispatch_guard"]


def format_soft_allow_reminder(plugin: Any, reminder: str) -> dict[str, Any]:
    """Format a strictly non-blocking (ALLOW) 1-line reminder for the active harness plugin."""
    text = str(reminder or "").strip()
    if not text:
        return plugin.format_pre_tool_use_output("ALLOW", "")
    name = str(getattr(plugin, "name", "") or "").strip().lower()
    if name in ("claude", "codex"):
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "additionalContext": text,
            }
        }
    if name == "cursor":
        return {"permission": "allow", "agent_message": text}
    return {"decision": "allow", "reason": text}


def run_pre_tool_dispatch_guard(
    plugin: Any,
    ev: Any,
    home: Path,
    *,
    conn: sqlite3.Connection | None = None,
    gate_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run `core.handle_subagent_dispatch` on allowed PreToolUse calls (100% Fail-Open)."""
    default_out = plugin.format_pre_tool_use_output("ALLOW", "")
    try:
        if not core.is_subagent_dispatch_tool(getattr(ev, "tool_name", "")):
            return default_out
        lead = str((gate_result or {}).get("lead_name") or "").strip()
        owns_conn = conn is None
        c = conn if conn is not None else core.open_db(home)
        try:
            if not lead:
                binding = core.get_session_binding(c, ev.session_id, harness=ev.harness)
                lead = str((binding or {}).get("lead_name") or "").strip()
            if not lead:
                return default_out
            owner = str((core.get_owner(c, lead) or {}).get("owner_session") or "").strip()
            if owner and owner != ev.session_id:
                return default_out
            guard_res = core.handle_subagent_dispatch(c, home, lead, ev.tool_name, ev.tool_input)
            reminder = str(guard_res.get("reminder") or "").strip()
            if reminder:
                return format_soft_allow_reminder(plugin, reminder)
            return default_out
        finally:
            if owns_conn:
                c.close()
    except Exception:
        return default_out
