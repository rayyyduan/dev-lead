"""Communication MCP tools for Message Center (strict Fail-Closed actor derivation).

Exposes 5 strongly-typed tools:
  - `devlead_message_send`
  - `devlead_message_reply`
  - `devlead_message_status`
  - `devlead_channel_bind`
  - `devlead_channel_list`

Security invariants:
  - Caller-supplied arguments NEVER specify `from_lead`, `session_id`, or `actor`.
  - `ActorContext` is derived strictly from trusted host/process environment variables
    verified against SQLite `session_bindings` / `instances` / `mc_invocations`,
    or (for `devlead_message_reply`) via a one-time cryptographic `reply_token`
    verified inside `MessageCenter.reply()`.
  - Anonymous callers NEVER receive `admin` privileges and are strictly blocked
    from `devlead_channel_bind`, `devlead_message_send`, and tokenless `devlead_message_reply`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Mapping

from core.errors import ERROR_INVALID_ARGS, KernelError
from .message_center.models import (
    ERR_FORBIDDEN_ACTOR,
    ERR_SESSION_MISMATCH,
    ERR_UNAUTHORIZED,
    MESSAGE_KINDS,
    ActorContext,
)
from .message_center.rpc import (
    MESSAGE_KIND_ALIASES,
    MessageCenterSupervisor,
    handle_comm_rpc,
    normalize_message_kind,
)
from core.schema import open_db
from core.store import get_instance
from core.store_comms import get_session_binding
from core.utils import DEFAULT_HARNESS, ROLE_META, normalize_harness, now_ms

MESSAGE_TOOL_NAMES: tuple[str, ...] = (
    "devlead_message_send",
    "devlead_message_reply",
    "devlead_message_status",
    "devlead_channel_bind",
    "devlead_channel_list",
)

_SEND_KIND_ENUM: list[str] = list(dict.fromkeys([*MESSAGE_KINDS, *MESSAGE_KIND_ALIASES.keys()]))


def build_message_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "devlead_message_send",
            "description": (
                "Send a durable Message Center message to another dev-lead instance. "
                "Sender identity is strictly derived from the verified session ActorContext (cannot be forged)."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["to_lead", "text"],
                "properties": {
                    "to_lead": {"type": "string", "minLength": 1, "description": "Target dev-lead instance name."},
                    "text": {"type": "string", "minLength": 1, "description": "Message body text."},
                    "kind": {
                        "type": "string",
                        "enum": _SEND_KIND_ENUM,
                        "default": "lead.consult",
                        "description": "Message kind (e.g. 'chat', 'lead.consult', 'task.dispatch', 'lead.report').",
                    },
                    "reply_expected": {
                        "type": "boolean",
                        "default": True,
                        "description": "Whether the target lead is expected to submit a formal reply.",
                    },
                    "reply_policy": {
                        "type": "string",
                        "enum": ["reply_expected", "no_reply"],
                        "description": "Explicit reply policy override.",
                    },
                    "causation_id": {
                        "type": "string",
                        "description": "Parent requestId/messageId to preserve causal rootId/hop budget.",
                    },
                    "thread_id": {"type": "string"},
                    "task_id": {"type": "string"},
                    "decision_id": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                    "expires_in_ms": {"type": "integer", "minimum": 1000},
                    "metadata": {"type": "object"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_message_reply",
            "description": (
                "Submit the single idempotent terminal reply for a Message Center requestId. "
                "Verifies either the bound host session (+ runtime epoch) or the one-time prompt `reply_token` "
                "before delivering back to the origin channel/peer."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["request_id", "text"],
                "properties": {
                    "request_id": {"type": ["string", "integer"], "description": "Original requestId or short integer message_id."},
                    "text": {"type": "string", "minLength": 1, "description": "Final reply text for the requester."},
                    "kind": {
                        "type": "string",
                        "enum": ["chat.reply", "task.result", "lead.report"],
                        "default": "chat.reply",
                    },
                    "reply_token": {
                        "type": "string",
                        "minLength": 1,
                        "description": "One-time cryptographic reply token delivered in the invocation prompt.",
                    },
                    "invocation_id": {"type": "string", "description": "Optional invocationId for strict correlation."},
                    "idempotency_key": {"type": "string"},
                    "metadata": {"type": "object"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_message_status",
            "description": "Inspect the durable Envelope, Deliveries, and Invocations for a Message Center messageId/requestId.",
            "inputSchema": {
                "type": "object",
                "required": ["message_id"],
                "properties": {
                    "message_id": {"type": ["string", "integer"], "description": "Short integer message_id, messageId, or correlation requestId."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_channel_bind",
            "description": (
                "Bind an external communication channel (e.g. WeCom) to a dev-lead instance with M:N routing rules. "
                "Requires explicit admin authorization or a verified meta-lead session (Fail-Closed for anonymous callers)."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["channel_id", "lead"],
                "properties": {
                    "channel_id": {"type": "string", "minLength": 1},
                    "lead": {"type": "string", "minLength": 1},
                    "binding_id": {"type": "string"},
                    "direction": {"type": "string", "enum": ["inbound", "outbound", "both"], "default": "both"},
                    "priority": {"type": "integer", "default": 100},
                    "match": {"type": "object"},
                    "policy": {"type": "object"},
                    "enabled": {"type": "boolean", "default": True},
                    "plugin_id": {"type": "string", "description": "Optional plugin ID to auto-register channel if absent."},
                    "account_ref": {"type": "string", "default": "default"},
                    "channel_config": {"type": "object"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "devlead_channel_list",
            "description": "List registered Message Center channels and M:N lead routing bindings.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string"},
                    "lead": {"type": "string"},
                    "include_disabled": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
    ]


def _extract_trusted_session_and_harness(env: Mapping[str, str]) -> tuple[str, str]:
    explicit_h = str(env.get("DEV_LEAD_HARNESS") or "").strip()
    candidates = (
        ("DEV_LEAD_SESSION_ID", explicit_h),
        ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
        ("CLAUDE_SESSION_ID", "claude_code"),
        ("CODEX_THREAD_ID", "codex"),
        ("CURSOR_SESSION_ID", "cursor"),
    )
    for key, inferred_h in candidates:
        val = str(env.get(key) or "").strip()
        if val:
            return val, explicit_h or inferred_h
    return "", explicit_h


def resolve_mcp_actor_context(
    conn: sqlite3.Connection,
    home: Path,
    *,
    env: Mapping[str, str] | None = None,
    operation: str = "send",
    reply_token: str = "",
) -> ActorContext:
    """Derive a trusted `ActorContext` from process env + SQLite bindings (Fail-Closed).

    Never reads caller-provided `from_lead` or `session_id` arguments.
    When `operation == "reply"` and host session env is absent, allows passing a non-empty
    `reply_token` with an unauthenticated `lead_session` placeholder so `MessageCenter.reply()`
    can perform cryptographic one-time token verification.
    """
    src_env = os.environ if env is None else env
    actor_type_env = str(src_env.get("DEV_LEAD_ACTOR_TYPE") or "").strip().lower()
    env_lead = str(src_env.get("DEV_LEAD_TRUSTED_LEAD") or src_env.get("DEV_LEAD_LEAD") or "").strip()
    env_inv_id = str(src_env.get("DEV_LEAD_INVOCATION_ID") or "").strip()
    clean_reply_token = str(reply_token or "").strip()
    raw_epoch = str(src_env.get("DEV_LEAD_RUNTIME_EPOCH") or "").strip()
    try:
        env_epoch = int(raw_epoch) if raw_epoch else 0
    except ValueError:
        env_epoch = 0

    session_id, harness = _extract_trusted_session_and_harness(src_env)

    # 1. Explicit local admin override (never allowed to spoof a lead session on reply without session binding).
    if actor_type_env == "admin" and operation not in ("reply",):
        return ActorContext(
            actor_type="admin",
            authenticated=True,
            lead_name=env_lead,
            harness=harness,
            session_id=session_id,
            invocation_id=env_inv_id,
            runtime_epoch=env_epoch,
        )

    # 2. Trusted host session ID -> verify binding in SQLite (authoritative source of `lead_name`).
    if session_id:
        norm_h = normalize_harness(harness or DEFAULT_HARNESS, home=home) if harness else None
        sb = get_session_binding(conn, session_id, harness=norm_h, home=home)
        bound_lead = ""
        bound_harness = harness
        if sb is not None:
            row = conn.execute(
                "SELECT binding_kind, grant_expires_at_ms FROM session_bindings WHERE harness = ? AND session_id = ?",
                (sb["harness"], session_id),
            ).fetchone()
            if row is not None and str(row["binding_kind"] or "owner") == "worker":
                exp = row["grant_expires_at_ms"]
                if exp is not None and int(exp) <= now_ms():
                    raise KernelError(
                        ERR_UNAUTHORIZED,
                        f"Temporary worker session grant expired for session {session_id!r}.",
                    )
            bound_lead = str(sb.get("lead_name") or "").strip()
            bound_harness = str(sb.get("harness") or harness)
        else:
            inst_row = conn.execute(
                "SELECT name, owner_harness FROM instances WHERE owner_session = ? LIMIT 1",
                (session_id,),
            ).fetchone()
            if inst_row is not None:
                bound_lead = str(inst_row["name"])
                bound_harness = bound_harness or str(inst_row["owner_harness"] or "")

        if not bound_lead:
            raise KernelError(
                ERR_SESSION_MISMATCH,
                f"Trusted session {session_id!r} is not bound to any dev-lead instance (Fail-Closed).",
                details={"sessionId": session_id},
            )
        if env_lead and env_lead != bound_lead:
            raise KernelError(
                ERR_SESSION_MISMATCH,
                f"Session {session_id!r} belongs to {bound_lead!r}, conflicting with env lead {env_lead!r}.",
                details={"sessionId": session_id, "boundLead": bound_lead, "envLead": env_lead},
            )

        # Meta lead may administer channel bindings; domain leads stay `lead_session`.
        if operation == "channel_bind":
            inst = get_instance(conn, bound_lead)
            if inst is not None and str(inst.get("role") or "").strip().lower() == ROLE_META:
                return ActorContext(
                    actor_type="admin",
                    authenticated=True,
                    lead_name=bound_lead,
                    harness=bound_harness,
                    session_id=session_id,
                    invocation_id=env_inv_id,
                    runtime_epoch=env_epoch,
                )

        return ActorContext(
            actor_type="lead_session",
            authenticated=True,
            lead_name=bound_lead,
            harness=bound_harness,
            session_id=session_id,
            invocation_id=env_inv_id,
            runtime_epoch=env_epoch,
        )

    # 3. Zero-trust cryptographic `reply_token` path when host MCP lacks per-session env.
    if operation == "reply" and clean_reply_token:
        return ActorContext(
            actor_type="lead_session",
            authenticated=False,
            harness=harness,
            invocation_id=env_inv_id,
            runtime_epoch=env_epoch,
        )

    # 4. Trusted process-level lead env without session (permitted for send/status; Fail-Closed on reply!).
    if env_lead:
        if operation == "reply":
            raise KernelError(
                ERR_SESSION_MISMATCH,
                "devlead_message_reply requires a verified host session binding or a valid one-time reply_token.",
            )
        inst = get_instance(conn, env_lead)
        if inst is None:
            raise KernelError(ERR_FORBIDDEN_ACTOR, f"Trusted lead instance not found: {env_lead!r}")
        if operation == "channel_bind" and str(inst.get("role") or "").strip().lower() == ROLE_META:
            return ActorContext(actor_type="admin", authenticated=True, lead_name=env_lead, harness=harness)
        return ActorContext(
            actor_type="lead_session",
            authenticated=True,
            lead_name=env_lead,
            harness=harness or str(inst.get("owner_harness") or DEFAULT_HARNESS),
            invocation_id=env_inv_id,
            runtime_epoch=env_epoch,
        )

    # 5. Standalone anonymous MCP caller without session/lead/admin env:
    #    - ONLY pure read-only `status` / `channel_list` permitted as non-privileged `readonly`
    #    - `channel_bind`, `send`, and tokenless `reply` are STRICTLY Fail-Closed!
    if operation in ("status", "channel_list"):
        return ActorContext(actor_type="readonly", authenticated=True)

    raise KernelError(
        ERR_UNAUTHORIZED,
        f"Cannot execute {operation} without a verified host session, meta/admin context, or reply_token (Fail-Closed).",
    )


def _actor_to_rpc_dict(actor: ActorContext) -> dict[str, Any]:
    return {
        "actor_type": actor.actor_type,
        "authenticated": actor.authenticated,
        "lead_name": actor.lead_name,
        "harness": actor.harness,
        "session_id": actor.session_id,
        "invocation_id": actor.invocation_id,
        "channel_id": actor.channel_id,
        "runtime_id": actor.runtime_id,
        "runtime_epoch": actor.runtime_epoch,
    }


def _dispatch_comm_via_uds_or_local(server: Any, rpc_req: dict[str, Any], *, timeout: float = 8.0) -> dict[str, Any]:
    uds_res = server._call_uds(rpc_req, timeout=timeout)
    if uds_res is not None:
        return uds_res
    local_sup = MessageCenterSupervisor(
        server.home,
        enable_transports=False,
        enable_wecom_http=False,
        dispatch_on_write=True,
    )
    resp = handle_comm_rpc(local_sup, rpc_req)
    if not resp.get("ok"):
        raise KernelError(
            str(resp.get("errorCode") or "INTERNAL_ERROR"),
            str(resp.get("error") or "Message Center operation failed"),
            details=resp.get("details") if isinstance(resp.get("details"), dict) else None,
        )
    return resp["result"]


def handle_message_tool(server: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Execute one of the 5 `devlead_message_*` / `devlead_channel_*` MCP tools."""
    env = getattr(server, "actor_env", None)

    if name == "devlead_channel_list":
        rpc_req: dict[str, Any] = {
            "op": "comm_channel_list",
            "channel_id": str(args.get("channel_id") or "").strip() or None,
            "lead_name": str(args.get("lead") or "").strip() or None,
            "include_disabled": bool(args.get("include_disabled", False)),
        }
        return _dispatch_comm_via_uds_or_local(server, rpc_req)

    op_kind = {
        "devlead_message_send": "send",
        "devlead_message_reply": "reply",
        "devlead_message_status": "status",
        "devlead_channel_bind": "channel_bind",
    }.get(name)
    if op_kind is None:
        raise KernelError(ERROR_INVALID_ARGS, f"Unsupported message tool: {name}")

    reply_token = str(args.get("reply_token") or "").strip() if name == "devlead_message_reply" else ""
    conn = open_db(server.home)
    try:
        actor = resolve_mcp_actor_context(
            conn,
            server.home,
            env=env,
            operation=op_kind,
            reply_token=reply_token,
        )
    finally:
        conn.close()

    actor_dict = _actor_to_rpc_dict(actor)

    if name == "devlead_message_send":
        kind = normalize_message_kind(args.get("kind"), default="lead.consult")
        reply_policy = args.get("reply_policy")
        if reply_policy is None and "reply_expected" in args and args["reply_expected"] is not None:
            reply_policy = "reply_expected" if bool(args["reply_expected"]) else "no_reply"
        return _dispatch_comm_via_uds_or_local(
            server,
            {
                "op": "comm_send",
                "actor": actor_dict,
                "to_lead": str(args["to_lead"]).strip(),
                "text": str(args["text"]).strip(),
                "kind": kind,
                "reply_policy": reply_policy,
                "causation_id": str(args.get("causation_id") or "").strip() or None,
                "thread_id": str(args.get("thread_id") or "").strip() or None,
                "task_id": str(args.get("task_id") or "").strip() or None,
                "decision_id": str(args.get("decision_id") or "").strip() or None,
                "idempotency_key": str(args.get("idempotency_key") or "").strip(),
                "expires_in_ms": args.get("expires_in_ms"),
                "metadata": args.get("metadata") if isinstance(args.get("metadata"), dict) else {},
            },
        )

    if name == "devlead_message_reply":
        return _dispatch_comm_via_uds_or_local(
            server,
            {
                "op": "comm_reply",
                "actor": actor_dict,
                "request_id": "" if isinstance(args["request_id"], bool) else str(args["request_id"]).strip(),
                "text": str(args["text"]).strip(),
                "kind": str(args.get("kind") or "chat.reply").strip(),
                "reply_token": reply_token,
                "invocation_id": str(args.get("invocation_id") or "").strip(),
                "idempotency_key": str(args.get("idempotency_key") or "").strip(),
                "metadata": args.get("metadata") if isinstance(args.get("metadata"), dict) else {},
            },
        )

    if name == "devlead_message_status":
        return _dispatch_comm_via_uds_or_local(
            server,
            {
                "op": "comm_status",
                "actor": actor_dict,
                "message_id": "" if isinstance(args["message_id"], bool) else str(args["message_id"]).strip(),
            },
        )

    if name == "devlead_channel_bind":
        return _dispatch_comm_via_uds_or_local(
            server,
            {
                "op": "comm_channel_bind",
                "actor": actor_dict,
                "channel_id": str(args["channel_id"]).strip(),
                "lead_name": str(args["lead"]).strip(),
                "binding_id": str(args.get("binding_id") or "").strip() or None,
                "direction": str(args.get("direction") or "both").strip(),
                "priority": int(args.get("priority") if args.get("priority") is not None else 100),
                "match": args.get("match") if isinstance(args.get("match"), dict) else {},
                "policy": args.get("policy") if isinstance(args.get("policy"), dict) else {},
                "enabled": bool(args.get("enabled", True)),
                "plugin_id": str(args.get("plugin_id") or "").strip(),
                "account_ref": str(args.get("account_ref") or "default").strip(),
                "channel_config": args.get("channel_config") if isinstance(args.get("channel_config"), dict) else None,
            },
        )

    raise KernelError(ERROR_INVALID_ARGS, f"Unsupported message tool: {name}")


__all__ = [
    "MESSAGE_TOOL_NAMES",
    "build_message_tool_definitions",
    "handle_message_tool",
    "resolve_mcp_actor_context",
]
