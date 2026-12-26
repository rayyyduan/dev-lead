"""MCP recall, deliverable library, and read-state tools for `core/mcp_server.py`.

Exposes 4 strongly-typed tools:
  - `devlead_transcript_search`
  - `devlead_transcript_read`
  - `devlead_library` (defaults `dry_run=True` for safe tidy previews)
  - `devlead_read_state` (optimistic `base_revision` CAS + cross-device high-water mark)

Security invariants:
  - Strict schema validation + fail-closed argument bounds.
  - Sensitive credentials in transcript excerpts/bodies are redacted before leaving the server.
  - Secrets are rejected from being persisted into `read_states`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping

from .errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError
from .library import (
    DEFAULT_BUDGET_MS,
    DEFAULT_DIAGNOSTIC_DAYS,
    DEFAULT_MAX_BYTES,
    DEFAULT_RETENTION_DAYS,
    collect_diagnostic_bundle,
    list_library_items,
    tidy_workspace,
)
from .memory_guard import redact_sensitive_obj, redact_sensitive_text
from .read_state import get_read_state, list_read_states, save_read_state
from .schema import open_db
from .transcript_search import read_transcript_context, search_transcripts

RECALL_TOOL_NAMES: tuple[str, ...] = (
    "devlead_transcript_search",
    "devlead_transcript_read",
    "devlead_library",
    "devlead_read_state",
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
        {
            "name": "devlead_library",
            "description": (
                "Unified deliverable index (`list`), read-only 7-day tiered diagnostic bundle (`bundle`), "
                "and safe workspace cleanup (`tidy`). Always defaults to `dry_run: true` for safety."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list", "bundle", "tidy"]},
                    "lead": {"type": "string", "description": "Optional dev-lead instance name filter."},
                    "kind": {"type": "string", "description": "Optional deliverable kind/media filter for `list`."},
                    "query": {"type": "string", "description": "Optional keyword filter for `list`."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
                    "days": {"type": "integer", "minimum": 1, "maximum": 365, "default": DEFAULT_DIAGNOSTIC_DAYS},
                    "budget_ms": {"type": "integer", "minimum": 0, "maximum": 120000, "default": DEFAULT_BUDGET_MS},
                    "max_bytes": {"type": "integer", "minimum": 256, "maximum": 4194304, "default": DEFAULT_MAX_BYTES},
                    "retention_days": {"type": "integer", "minimum": 0, "maximum": 3650, "default": DEFAULT_RETENTION_DAYS},
                    "dry_run": {
                        "type": "boolean",
                        "default": True,
                        "description": "Preview only when true (default). Must pass `dry_run: false` to execute `tidy` deletions.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_read_state",
            "description": (
                "Optimistic-CAS cross-device read state (`get`, `save`, or `list`). "
                "Supports `base_revision` conflict detection and returns `global_observed_through_ms` high-water mark."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["action", "scope_key"],
                "properties": {
                    "action": {"type": "string", "enum": ["get", "save", "list"]},
                    "scope_key": {"type": "string", "minLength": 1, "description": "Namespaced scope key (e.g. lead:core:reports)."},
                    "reader_id": {"type": "string", "description": "Reader/client identifier (required for `save`)."},
                    "state": {"type": "object", "description": "Finite JSON state object for `save` (<=256 KiB)."},
                    "state_json": {"type": "string", "description": "Alternative JSON object string for `save` (<=256 KiB)."},
                    "base_revision": {"type": "integer", "minimum": 0, "description": "Expected current revision for optimistic CAS."},
                    "observed_through_ms": {"type": "integer", "minimum": 0, "description": "Monotonic high-water timestamp in epoch ms."},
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


def _redact_read_state_entry(res: dict[str, Any]) -> dict[str, Any]:
    out = dict(res)
    if isinstance(out.get("state"), dict):
        clean_state = redact_sensitive_obj(out["state"])
        out["state"] = clean_state
        out["state_json"] = json.dumps(clean_state, ensure_ascii=False, separators=(",", ":"))
    elif isinstance(out.get("state_json"), str):
        out["state_json"] = redact_sensitive_text(out["state_json"])
    return out


def _handle_transcript_search(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    session_id = str(args.get("session_id") or "").strip()
    exclude_current = _strict_bool_arg(args, "exclude_current", default=True)
    exclude_sid = ""
    if exclude_current and not session_id:
        exclude_sid = _resolve_current_session_id(server, args)

    conn = open_db(server.home)
    try:
        try:
            res = search_transcripts(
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

    conn = open_db(server.home)
    try:
        res = read_transcript_context(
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


def _handle_library(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args["action"]).strip()
    lead = str(args.get("lead") or "").strip()
    conn = open_db(server.home)
    try:
        if action == "list":
            return list_library_items(
                server.home,
                conn,
                lead_name=lead,
                kind=str(args.get("kind") or "").strip(),
                query=str(args.get("query") or "").strip(),
                limit=int(args.get("limit") if args.get("limit") is not None else 50),
            )
        if action == "bundle":
            return collect_diagnostic_bundle(
                server.home,
                conn,
                lead_name=lead,
                days=int(args.get("days") if args.get("days") is not None else DEFAULT_DIAGNOSTIC_DAYS),
                budget_ms=int(args.get("budget_ms") if args.get("budget_ms") is not None else DEFAULT_BUDGET_MS),
                max_bytes=int(args.get("max_bytes") if args.get("max_bytes") is not None else DEFAULT_MAX_BYTES),
            )
        return tidy_workspace(
            server.home,
            conn,
            lead_name=lead,
            retention_days=int(args.get("retention_days") if args.get("retention_days") is not None else DEFAULT_RETENTION_DAYS),
            dry_run=_strict_bool_arg(args, "dry_run", default=True),
        )
    finally:
        conn.close()


def _handle_read_state(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args["action"]).strip()
    scope_key = str(args["scope_key"]).strip()
    reader_id = str(args.get("reader_id") or "").strip()

    conn = open_db(server.home)
    try:
        if action == "get":
            return _redact_read_state_entry(get_read_state(conn, scope_key=scope_key, reader_id=reader_id))
        if action == "list":
            items = [_redact_read_state_entry(it) for it in list_read_states(conn, scope_key=scope_key)]
            return {"ok": True, "scope_key": scope_key, "count": len(items), "items": items}
        if not reader_id:
            raise KernelError(ERROR_INVALID_ARGS, "reader_id is required for read_state save")
        has_obj = args.get("state") is not None
        has_str = args.get("state_json") is not None
        if has_obj and has_str:
            raise KernelError(ERROR_INVALID_ARGS, "Specify either `state` or `state_json`, not both")
        if not has_obj and not has_str:
            raise KernelError(ERROR_INVALID_ARGS, "Either `state` or `state_json` is required for read_state save")
        raw_state: dict[str, Any] | str = args["state"] if has_obj else str(args["state_json"])
        res = save_read_state(
            conn,
            scope_key=scope_key,
            reader_id=reader_id,
            state=raw_state,
            base_revision=args.get("base_revision"),
            observed_through_ms=args.get("observed_through_ms"),
        )
        return _redact_read_state_entry(res)
    finally:
        conn.close()


def handle_recall_tool(server: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one of the 4 recall/library/read-state MCP tools."""
    if name == "devlead_transcript_search":
        return _handle_transcript_search(server, args)
    if name == "devlead_transcript_read":
        return _handle_transcript_read(server, args)
    if name == "devlead_library":
        return _handle_library(server, args)
    if name == "devlead_read_state":
        return _handle_read_state(server, args)
    raise KernelError(ERROR_INVALID_ARGS, f"Unsupported recall tool: {name}")


__all__ = [
    "RECALL_TOOL_NAMES",
    "build_recall_tool_definitions",
    "handle_recall_tool",
]
