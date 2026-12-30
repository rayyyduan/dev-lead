"""MCP recall tools for `core/mcp_server.py`.

Exposes 2 strongly-typed tools:
  - `devlead_transcript_search`
  - `devlead_transcript_read`

Security invariants:
  - Strict schema validation + fail-closed argument bounds.
  - Sensitive credentials in transcript excerpts/bodies are redacted before leaving the server.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
from typing import Any, Mapping

from core.errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError
from core.extensions import require_recall_provider
from core.memory_guard import redact_sensitive_text
from core.schema import open_db

RECALL_TOOL_NAMES: tuple[str, ...] = (
    "devlead_transcript_search",
    "devlead_transcript_read",
)


def build_recall_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "devlead_transcript_search",
            "description": (
                "Stage-1 search over indexed cross-session transcripts (FTS5 with automatic LIKE fallback). "
                "Supports date windows (`since`/`until`), role/lead/session filtering, cursor pagination, "
                "and automatic exclusion of the active session when `exclude_current` is true."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "default": "", "description": "Search query (supports CJK/EN and OR)."},
                    "lead": {"type": "string", "description": "Optional dev-lead instance name filter."},
                    "session_id": {"type": "string", "description": "Optional target session ID filter."},
                    "harness": {"type": "string", "description": "Optional harness filter (e.g. antigravity, claude, codex)."},
                    "role": {"type": "string", "enum": ["user", "assistant", "report"], "description": "Optional speaker role filter."},
                    "since": {"type": "string", "description": "Local start date/timestamp (e.g. YYYY-MM-DD, 昨天, 3 days ago)."},
                    "until": {"type": "string", "description": "Local end date/timestamp (inclusive end of day for YYYY-MM-DD)."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
                    "cursor": {"type": "string", "description": "Opaque pagination cursor from previous search result."},
                    "exclude_current": {
                        "type": "boolean",
                        "default": True,
                        "description": "Exclude the current session ID (from `current_session_id` or host env) unless `session_id` is explicitly set.",
                    },
                    "current_session_id": {"type": "string", "description": "Optional explicit current session ID to exclude."},
                    "snippet_chars": {"type": "integer", "minimum": 32, "maximum": 1000, "default": 160},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_transcript_read",
            "description": (
                "Stage-2 exact reader for an indexed transcript message (`session_id`, `seq`) "
                "plus optional `around` neighbor context and `offset` pagination for long messages."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["session_id", "seq"],
                "properties": {
                    "session_id": {"type": "string", "minLength": 1, "description": "Indexed transcript session ID."},
                    "seq": {"type": "integer", "minimum": 1, "description": "1-based message sequence number within the session."},
                    "around": {"type": "integer", "minimum": 0, "maximum": 10, "default": 2},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "max_chars": {"type": "integer", "minimum": 64, "maximum": 16000, "default": 2400},
                    "harness": {"type": "string", "description": "Optional harness disambiguator."},
                },
                "additionalProperties": False,
            },
        },
    ]


def _resolve_current_session_id(server: Any, args: dict[str, Any]) -> str:
    explicit = str(args.get("current_session_id") or "").strip()
    if explicit:
        return explicit
    env: Mapping[str, str] = getattr(server, "actor_env", None) or os.environ
    for key in (
        "DEV_LEAD_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "CLAUDE_SESSION_ID",
        "CODEX_THREAD_ID",
        "CURSOR_SESSION_ID",
    ):
        val = str(env.get(key) or "").strip()
        if val:
            return val
    return ""


def _redact_search_result(res: dict[str, Any]) -> dict[str, Any]:
    items = []
    for item in res.get("items") or []:
        clean = dict(item)
        if isinstance(clean.get("snippet"), str):
            clean["snippet"] = redact_sensitive_text(clean["snippet"])
        if isinstance(clean.get("body"), str):
            clean["body"] = redact_sensitive_text(clean["body"])
        items.append(clean)
    return {**res, "items": items}


def _redact_read_result(res: dict[str, Any]) -> dict[str, Any]:
    def _clean_msg(msg: dict[str, Any] | None) -> dict[str, Any] | None:
        if msg is None:
            return None
        out = dict(msg)
        if isinstance(out.get("body"), str):
            out["body"] = redact_sensitive_text(out["body"])
        return out

    return {
        **res,
        "target": _clean_msg(res.get("target")),
        "before": [_clean_msg(m) for m in (res.get("before") or [])],
        "after": [_clean_msg(m) for m in (res.get("after") or [])],
        "messages": [_clean_msg(m) for m in (res.get("messages") or [])],
    }


def _strict_bool_arg(args: dict[str, Any], key: str, *, default: bool) -> bool:
    if key not in args or args[key] is None:
        return default
    val = args[key]
    if not isinstance(val, bool):
        raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must be a boolean")
    return val


def _handle_transcript_search(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    session_id = str(args.get("session_id") or "").strip()
    exclude_current = _strict_bool_arg(args, "exclude_current", default=True)
    exclude_sid = ""
    if exclude_current and not session_id:
        exclude_sid = _resolve_current_session_id(server, args)

    recall = require_recall_provider()
    conn = open_db(server.home)
    try:
        try:
            res = recall.search_transcripts(
                conn,
                query=str(args.get("query") or ""),
                lead_name=str(args.get("lead") or "").strip(),
                session_id=session_id,
                harness=str(args.get("harness") or "").strip(),
                role=str(args.get("role") or "").strip(),
                since=str(args.get("since") or "").strip() or None,
                until=str(args.get("until") or "").strip() or None,
                exclude_session_id=exclude_sid,
                limit=int(args.get("limit") if args.get("limit") is not None else 10),
                cursor=str(args.get("cursor") or "").strip() or None,
                snippet_chars=int(args.get("snippet_chars") if args.get("snippet_chars") is not None else 160),
            )
        except ValueError as exc:
            raise KernelError(ERROR_INVALID_ARGS, str(exc)) from exc
        return _redact_search_result(res)
    finally:
        conn.close()


def _handle_transcript_read(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    session_id = str(args["session_id"]).strip()
    seq = int(args["seq"])
    around = int(args.get("around") if args.get("around") is not None else 2)
    offset = int(args.get("offset") if args.get("offset") is not None else 0)
    max_chars = int(args.get("max_chars") if args.get("max_chars") is not None else 2400)
    harness = str(args.get("harness") or "").strip() or None

    recall = require_recall_provider()
    conn = open_db(server.home)
    try:
        res = recall.read_transcript_context(
            conn,
            session_id=session_id,
            seq=seq,
            around=around,
            offset=offset,
            max_chars=max_chars,
            harness=harness,
        )
        if not res.get("found"):
            raise KernelError(ERROR_NOT_FOUND, f"Transcript message not found: {session_id}#{seq}")
        return _redact_read_result(res)
    finally:
        conn.close()


def handle_recall_tool(server: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one of the 2 transcript recall MCP tools."""
    if name == "devlead_transcript_search":
        return _handle_transcript_search(server, args)
    if name == "devlead_transcript_read":
        return _handle_transcript_read(server, args)
    raise KernelError(ERROR_INVALID_ARGS, f"Unsupported recall tool: {name}")


__all__ = [
    "RECALL_TOOL_NAMES",
    "build_recall_tool_definitions",
    "handle_recall_tool",
]
