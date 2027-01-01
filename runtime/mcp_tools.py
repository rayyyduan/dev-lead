"""MCP tool JSON Schemas, resource descriptors, and argument validation for `core/mcp_server.py`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

from typing import Any

from core.context_builder import DEFAULT_TOKEN_BUDGET
from core.errors import ERROR_INVALID_ARGS, KernelError
from core.extensions import DEFAULT_IDLE_MINUTES
from .mcp_message_tools import build_message_tool_definitions
from .mcp_recall_tools import build_recall_tool_definitions
from core.memory import DEFAULT_MEMORY_TOKEN_BUDGET
from core.task_state import TASK_STATES
from core.utils import (
    EVIDENCE_KINDS,
    MEMORY_KINDS,
    MEMORY_SCOPES,
    OUTBOX_DOMAINS,
    TASK_TYPES,
)

OVERVIEW_URI = "devlead://overview"
LEAD_CONTEXT_URI_TEMPLATE = "devlead://lead/{lead}/context"


def build_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "devlead_overview",
            "description": (
                "Inspect global or single-lead dev-lead overview: instances, active tasks, "
                "pending decisions, Watchdog health alerts, and `doctor` diagnostics."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "lead": {"type": "string", "description": "Optional lead instance name filter."},
                    "conversation_id": {"type": "string", "description": "Optional conversation/session ID."},
                    "include_doctor": {"type": "boolean", "default": True, "description": "Include system doctor status."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_task_capture",
            "description": (
                "Capture a task into the dev-lead SQLite WAL kernel. "
                "Do NOT capture pure Q&A, casual chat, or trivial single-turn read-only lookups; "
                "DO capture work with concrete deliverables (code/bugfix/plan/MR), subagent dispatches, "
                "multi-turn tracking, pending decisions, or external issue refs (`ext_ref`). "
                "Deduplicates active same-code or recent (10m) same-title tasks unless `allow_duplicate=true`."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["lead", "title"],
                "properties": {
                    "lead": {"type": "string", "minLength": 1, "description": "Target dev-lead instance name."},
                    "title": {"type": "string", "minLength": 1, "description": "6–14 字一眼看懂的人话短标题（例如：总览重构为任务状态清单、侧栏面板白屏修复），长背景请写入简报/详报。"},
                    "short_title": {"type": "string", "description": "可选覆盖短标题（≤32 字符；推荐直接把 title 写简短）。"},
                    "code": {"type": "string", "description": "Short task code (e.g. T17-1, W7)."},
                    "parent_id": {"type": "string", "description": "Optional parent task ID (supports nested and cross-lead subtasks)."},
                    "sort_order": {"type": "integer", "description": "Optional sibling sort order integer."},
                    "state": {"type": "string", "enum": list(TASK_STATES), "description": "Authoritative 6-state task state (planned/working/waiting/done/canceled)."},
                    "state_note": {"type": "string", "description": "Single-line reason required for waiting state (<=200 chars)."},
                    "task_type": {"type": "string", "enum": list(TASK_TYPES), "default": "general"},
                    "ext_ref": {"type": "string", "description": "External issue/PR reference for collision protection."},
                    "agent_id": {"type": "string", "description": "Assigned subagent conversation ID."},
                    "model_tier": {"type": "string", "description": "Optional model tier (e.g. flash, inherit)."},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                    "summary_path": {"type": "string", "description": "Relative summary report path."},
                    "cwd": {"type": "string", "description": "Optional git workspace path for revision fingerprint."},
                    "started_at": {"type": "string", "description": "Optional start timestamp."},
                    "allow_duplicate": {"type": "boolean", "default": False, "description": "Bypass active code / 10-minute same-title deduplication when explicitly intended."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_task_update",
            "description": (
                "Update an in-flight task via strict 6-state machine validation. "
                "Directly setting state=`done` is forbidden; use `devlead_task_complete`."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["task_id"],
                "properties": {
                    "task_id": {"type": "string", "minLength": 1},
                    "parent_id": {"type": "string", "description": "Reparent to another task ID, or pass empty string '' to detach to top-level root."},
                    "sort_order": {"type": "integer", "description": "Update sibling sort order integer."},
                    "code": {"type": "string"},
                    "title": {"type": "string", "description": "6–14 字一眼看懂的人话短标题。"},
                    "short_title": {"type": "string", "description": "可选覆盖短标题（≤32 字符；传空串可清空）。"},
                    "state": {"type": "string", "enum": list(TASK_STATES)},
                    "state_note": {"type": "string"},
                    "expected_version": {"type": "integer", "minimum": 1},
                    "reopen": {"type": "boolean", "default": False},
                    "reopen_ancestors": {"type": "boolean", "default": False, "description": "Reopen done ancestors atomically when reopening a done child task."},
                    "cascade": {"type": "boolean", "default": False, "description": "Atomically cascade-cancel open descendants when setting state='canceled'."},
                    "task_type": {"type": "string", "enum": list(TASK_TYPES)},
                    "revision": {"type": "string"},
                    "agent_id": {"type": "string"},
                    "model_tier": {"type": "string"},
                    "summary_path": {"type": "string"},
                    "ext_ref": {"type": "string"},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                    "lease_epoch": {"type": "integer"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_task_complete",
            "description": "Complete a task through the `core/verification.py` evidence gate and return a structured receipt.",
            "inputSchema": {
                "type": "object",
                "required": ["task_id"],
                "properties": {
                    "task_id": {"type": "string", "minLength": 1},
                    "state": {"type": "string", "enum": ["done", "canceled"], "default": "done"},
                    "state_note": {"type": "string"},
                    "expected_version": {"type": "integer", "minimum": 1},
                    "cwd": {"type": "string"},
                    "revision": {"type": "string"},
                    "force": {"type": "boolean", "default": False},
                    "cascade": {"type": "boolean", "default": False, "description": "Atomically cascade-cancel open descendants when state='canceled'."},
                    "lease_epoch": {"type": "integer"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_decision_open",
            "description": (
                "Open a strongly-typed pending decision before asking the user. "
                "Omitting `decision_id` auto-assigns the next sequential `P#` ID and returns it."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["lead", "title"],
                "properties": {
                    "lead": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "task_id": {"type": "string", "default": "", "description": "Optional bound task ID; automatically moves the task into needs_you."},
                    "body": {"type": "string", "default": ""},
                    "decision_id": {"type": "string"},
                    "issue_id": {"type": "string"},
                    "issue_url": {"type": "string"},
                    "replace_pending": {"type": "boolean", "default": True, "description": "Replace existing pending decision on same task (or standalone title) in-place."},
                    "allow_freeform": {"type": "boolean", "default": False, "description": "Exempt 2-4 options linter check when freeform user input is needed."},
                    "options": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["label"],
                            "properties": {
                                "key": {"type": "string"},
                                "label": {"type": "string", "minLength": 1},
                                "recommended": {"type": "boolean", "default": False},
                                "detail": {"type": "string", "default": ""},
                            },
                            "additionalProperties": False,
                        },
                    },
                    "evidences": {"type": "array", "items": {"type": "object"}},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_decision_resolve",
            "description": "Resolve an existing pending decision with the selected option and note.",
            "inputSchema": {
                "type": "object",
                "required": ["decision_id"],
                "properties": {
                    "decision_id": {"type": "string", "minLength": 1},
                    "lead": {"type": "string"},
                    "option": {"type": "string", "default": ""},
                    "note": {"type": "string", "default": ""},
                    "expected_version": {"type": "integer", "minimum": 1},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_run_evidence",
            "description": (
                "Deterministically execute a command, persist full stdout/stderr to a SHA-256 log file (0600) "
                "and SQLite `evidences`, and return only a compact <=10-line summary + `evidence_id`."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["lead", "command"],
                "properties": {
                    "lead": {"type": "string", "minLength": 1},
                    "command": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                    "task_id": {"type": "string"},
                    "run_id": {"type": "string"},
                    "kind": {"type": "string", "enum": list(EVIDENCE_KINDS), "default": "check"},
                    "cwd": {"type": "string"},
                    "timeout": {"type": "integer", "minimum": 1, "maximum": 3600, "default": 600},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_memory_search",
            "description": "On-demand CJK/EN FTS5 recall from long-term `memories` with a hard <=500 token cap.",
            "inputSchema": {
                "type": "object",
                "required": ["query"],
                "properties": {
                    "query": {"type": "string", "minLength": 1},
                    "lead": {"type": "string"},
                    "scope": {"type": "string", "enum": list(MEMORY_SCOPES)},
                    "project_id": {"type": "string"},
                    "kind": {"type": "string", "enum": list(MEMORY_KINDS)},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8},
                    "budget": {"type": "integer", "minimum": 50, "maximum": DEFAULT_MEMORY_TOKEN_BUDGET, "default": DEFAULT_MEMORY_TOKEN_BUDGET},
                    "include_candidates": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_memory_add",
            "description": (
                "Persist a structured long-term memory with mandatory `source_ref` provenance. "
                "Provide `supersede_id` to atomically replace an outdated memory."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["title", "content", "source_ref"],
                "properties": {
                    "title": {"type": "string", "minLength": 1},
                    "content": {"type": "string", "minLength": 1},
                    "source_ref": {"type": "string", "minLength": 1},
                    "lead": {"type": "string", "default": ""},
                    "scope": {"type": "string", "enum": list(MEMORY_SCOPES), "default": "lead"},
                    "project_id": {"type": "string", "default": ""},
                    "kind": {"type": "string", "enum": list(MEMORY_KINDS), "default": "lesson"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "valid_until": {"type": "string"},
                    "supersede_id": {"type": "string"},
                    "candidate": {"type": "boolean", "default": False, "description": "Persist as candidate memory requiring explicit promotion before default recall."},
                    "domain": {"type": "string", "enum": list(OUTBOX_DOMAINS)},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_sessions",
            "description": (
                "Unified session PA across Antigravity `ConversationService` and SQLite bindings: "
                "`list`, `handoff`, or `archive_done`. Defaults to `dry_run: true` for safety."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list", "handoff", "archive_done"]},
                    "lead": {"type": "string"},
                    "dry_run": {"type": "boolean", "default": True},
                    "idle_minutes": {"type": "integer", "minimum": 0, "default": DEFAULT_IDLE_MINUTES},
                    "stall_minutes": {"type": "integer", "minimum": 1},
                    "include_archived": {"type": "boolean", "default": False},
                    "old_session_id": {"type": "string"},
                    "model": {"type": "string"},
                    "project_id": {"type": "string"},
                    "budget": {"type": "integer", "minimum": 200, "maximum": DEFAULT_TOKEN_BUDGET, "default": DEFAULT_TOKEN_BUDGET},
                },
                "additionalProperties": False,
            },
        },
        *build_message_tool_definitions(),
        *build_recall_tool_definitions(),
    ]


TOOLS: list[dict[str, Any]] = build_tool_definitions()
TOOLS_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in TOOLS}

STATIC_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": OVERVIEW_URI,
        "name": "dev-lead Global Overview",
        "description": "Real-time global dev-lead overview JSON (instances, active tasks, pending decisions, alerts).",
        "mimeType": "application/json",
    },
]

RESOURCE_TEMPLATES: list[dict[str, Any]] = [
    {
        "uriTemplate": LEAD_CONTEXT_URI_TEMPLATE,
        "name": "dev-lead Recovery Context",
        "description": "Hard-budgeted (<=2,500 tokens) recovery context built by `context.build()` for a specific lead.",
        "mimeType": "application/json",
    },
]


def validate_args_against_schema(args: Any, schema: dict[str, Any]) -> dict[str, Any]:
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise KernelError(ERROR_INVALID_ARGS, "Tool arguments must be a JSON object")

    props = schema.get("properties") or {}
    for req_key in schema.get("required") or []:
        if req_key not in args or args[req_key] is None:
            raise KernelError(ERROR_INVALID_ARGS, f"Missing required argument: {req_key}")

    if schema.get("additionalProperties") is False:
        unknown = [k for k in args if k not in props]
        if unknown:
            raise KernelError(ERROR_INVALID_ARGS, f"Unknown argument(s): {', '.join(sorted(unknown))}")

    for key, val in args.items():
        if val is None or key not in props:
            continue
        spec = props[key]
        expected = spec.get("type")
        if expected == "string":
            if not isinstance(val, str):
                raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must be a string")
            if spec.get("minLength") and len(val.strip()) < int(spec["minLength"]):
                raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must not be empty")
        elif expected == "boolean":
            if not isinstance(val, bool):
                raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must be a boolean")
        elif expected == "integer":
            if isinstance(val, bool) or not isinstance(val, int):
                raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must be an integer")
            if "minimum" in spec and val < int(spec["minimum"]):
                raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must be >= {spec['minimum']}")
            if "maximum" in spec and val > int(spec["maximum"]):
                raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must be <= {spec['maximum']}")
        elif expected == "array":
            if not isinstance(val, list):
                raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must be an array")
            if spec.get("minItems") and len(val) < int(spec["minItems"]):
                raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must contain at least {spec['minItems']} item(s)")
        elif expected == "object":
            if not isinstance(val, dict):
                raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must be an object")
        if "enum" in spec and val not in spec["enum"]:
            raise KernelError(ERROR_INVALID_ARGS, f"Argument '{key}' must be one of {spec['enum']}")
    return args


def normalize_decision_options(raw_options: list[Any] | None) -> list[dict[str, Any]]:
    if not raw_options:
        return []
    used: set[str] = set()
    staged: list[tuple[str | None, str, bool, str]] = []
    for idx, item in enumerate(raw_options):
        if not isinstance(item, dict):
            raise KernelError(ERROR_INVALID_ARGS, f"options[{idx}] must be an object")
        label = str(item.get("label") or "").strip()
        if not label:
            raise KernelError(ERROR_INVALID_ARGS, f"options[{idx}].label must not be empty")
        raw_key = str(item.get("key") or "").strip()
        if raw_key:
            used.add(raw_key.lower())
        staged.append((
            raw_key or None,
            label,
            bool(item.get("recommended", False)),
            str(item.get("detail") or "").strip(),
        ))

    def _next_key() -> str:
        n = 0
        while True:
            cand = chr(ord("A") + n) if n < 26 else f"OPT{n + 1}"
            if cand.lower() not in used:
                used.add(cand.lower())
                return cand
            n += 1

    return [
        {"key": k or _next_key(), "label": lbl, "recommended": rec, "detail": det}
        for k, lbl, rec, det in staged
    ]


__all__ = [
    "LEAD_CONTEXT_URI_TEMPLATE",
    "OVERVIEW_URI",
    "RESOURCE_TEMPLATES",
    "STATIC_RESOURCES",
    "TOOLS",
    "TOOLS_BY_NAME",
    "build_tool_definitions",
    "normalize_decision_options",
    "validate_args_against_schema",
]
