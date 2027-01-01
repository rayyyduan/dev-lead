"""Auth, UDS transport guard, CLI/RPC/MCP adapters, and schema for unified task dispatch & handoff.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import errno
import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from core.errors import ERROR_INVALID_ARGS, KernelError
from core.schema import open_db
from core.store import get_instance
from core.utils import DEFAULT_HARNESS, ROLE_META, TASK_TYPES

from .models import ERR_FORBIDDEN_ACTOR, ERR_SESSION_MISMATCH, ERR_UNAUTHORIZED, ActorContext
from .rpc import MessageCenterSupervisor, _extract_env_session, _lookup_verified_session_binding

TASK_DISPATCH_TOOL_NAME = "devlead_task_dispatch"
ERR_UDS_RPC_UNCERTAIN = "UDS_RPC_UNCERTAIN"

_PRE_CONNECT_ERRNOS: frozenset[int] = frozenset(
    c for c in (getattr(errno, n, None) for n in ("ENOENT", "ECONNREFUSED", "EACCES", "ENOTSOCK")) if c is not None
)

TASK_DISPATCH_TOOL_DEF: dict[str, Any] = {
    "name": TASK_DISPATCH_TOOL_NAME,
    "description": (
        "Dispatch a task to a target dev-lead instance with active `ext_ref` anti-collision, "
        "atomic SQLite task/projection write, and unified Message Center wake-up "
        "(immediately wakes online Antigravity/Claude/Codex runtimes, or durably queues for Hook pickup). "
        "Requires a verified host session, trusted lead, or explicit admin context (Fail-Closed)."
    ),
    "inputSchema": {
        "type": "object",
        "required": ["to_lead", "title"],
        "properties": {
            "from_lead": {"type": "string", "description": "Source lead name (must match verified host session if bound)."},
            "to_lead": {"type": "string", "minLength": 1, "description": "Target dev-lead instance name."},
            "title": {"type": "string", "minLength": 1, "description": "6–14 字一眼看懂的人话短标题。"},
            "body": {"type": "string", "default": "", "description": "Task details and acceptance criteria."},
            "ext_ref": {"type": "string", "description": "Optional external issue/PR reference for anti-collision."},
            "depends_on": {"type": "array", "items": {"type": "string"}},
            "code": {"type": "string", "description": "Optional short task code (e.g. T31)."},
            "task_type": {"type": "string", "enum": list(TASK_TYPES), "default": "general"},
            "task_id": {"type": "string", "description": "Optional existing task ID on target lead to reuse."},
            "parent_id": {"type": "string", "description": "Optional parent task ID (supports cross-lead parent-child tree linkage)."},
            "sort_order": {"type": "integer", "description": "Optional sibling sort order integer."},
            "reply_expected": {"type": "boolean", "default": True},
        },
        "additionalProperties": False,
    },
}


def actor_to_dict(actor: ActorContext) -> dict[str, Any]:
    return {
        "actor_type": actor.actor_type, "authenticated": actor.authenticated, "lead_name": actor.lead_name,
        "harness": actor.harness, "session_id": actor.session_id, "invocation_id": actor.invocation_id,
        "channel_id": actor.channel_id, "runtime_id": actor.runtime_id, "runtime_epoch": actor.runtime_epoch,
    }


def is_meta_instance(conn: sqlite3.Connection, lead_name: str) -> bool:
    inst = get_instance(conn, lead_name)
    return bool(inst and str(inst.get("role") or "").strip().lower() == ROLE_META)


def actor_from_dict(conn: sqlite3.Connection, home: Path, raw: dict[str, Any]) -> ActorContext:
    actor_type = str(raw.get("actor_type") or raw.get("actorType") or "").strip()
    if not bool(raw.get("authenticated", False)) or actor_type not in ("lead_session", "admin", "system"):
        raise KernelError(ERR_FORBIDDEN_ACTOR, f"Invalid authenticated actor for task dispatch: {actor_type!r}")
    lead_name = str(raw.get("lead_name") or raw.get("leadName") or "").strip()
    harness = str(raw.get("harness") or "").strip()
    session_id = str(raw.get("session_id") or raw.get("sessionId") or "").strip()
    if actor_type == "lead_session":
        if session_id:
            bound_lead, bound_h = _lookup_verified_session_binding(conn, home, session_id, harness=harness)
            if lead_name and lead_name != bound_lead:
                raise KernelError(ERR_SESSION_MISMATCH, f"Session {session_id!r} is bound to {bound_lead!r}, not {lead_name!r}.")
            lead_name, harness = bound_lead, harness or bound_h
        if not lead_name:
            raise KernelError(ERR_UNAUTHORIZED, "lead_session actor requires a verified lead_name (Fail-Closed).")
        if get_instance(conn, lead_name) is None:
            raise KernelError(ERR_FORBIDDEN_ACTOR, f"Lead instance not found for actor: {lead_name!r}")
    return ActorContext(
        actor_type=actor_type, authenticated=True, lead_name=lead_name, harness=harness, session_id=session_id,
        invocation_id=str(raw.get("invocation_id") or raw.get("invocationId") or "").strip(),
        runtime_epoch=int(raw.get("runtime_epoch") or raw.get("runtimeEpoch") or 0),
    )


def resolve_task_dispatch_actor(
    conn: sqlite3.Connection, home: Path, *, requested_from: str | None = None,
    session_id: str = "", harness: str = "", env: Mapping[str, str] | None = None,
    operation: str = "dispatch", allow_anonymous_admin: bool = True,
) -> tuple[ActorContext, str]:
    """Resolve verified `(ActorContext, effective_from_lead)` (Fail-Closed on host session or MCP)."""
    src_env = os.environ if env is None else env
    env_sid, env_harness = _extract_env_session(src_env)
    arg_sid, arg_harness = str(session_id or "").strip(), str(harness or "").strip()
    env_lead = str(src_env.get("DEV_LEAD_TRUSTED_LEAD") or src_env.get("DEV_LEAD_LEAD") or "").strip()
    env_actor_type = str(src_env.get("DEV_LEAD_ACTOR_TYPE") or "").strip().lower()
    env_inv_id = str(src_env.get("DEV_LEAD_INVOCATION_ID") or "").strip()
    raw_from = "" if requested_from is None else str(requested_from).strip()

    if env_sid and arg_sid and arg_sid != env_sid:
        raise KernelError(ERR_SESSION_MISMATCH, f"Cannot override active host session {env_sid!r} with --session-id {arg_sid!r}.")
    eff_sid, eff_harness = env_sid or arg_sid, env_harness or arg_harness

    if eff_sid:
        bound_lead, bound_h = _lookup_verified_session_binding(conn, home, eff_sid, harness=eff_harness)
        if env_lead and env_lead != bound_lead:
            raise KernelError(ERR_SESSION_MISMATCH, f"Session {eff_sid!r} belongs to {bound_lead!r}, conflicting with env lead {env_lead!r}.")
        if raw_from and raw_from != bound_lead and not (operation == "handoff" and is_meta_instance(conn, bound_lead)):
            raise KernelError(
                ERR_FORBIDDEN_ACTOR,
                f"Cannot impersonate --from {raw_from!r}: session {eff_sid!r} is bound to {bound_lead!r}.",
                details={"sessionId": eff_sid, "boundLead": bound_lead, "requestedFrom": raw_from},
            )
        eff_from = raw_from if (operation == "handoff" and raw_from) else bound_lead
        return ActorContext(
            actor_type="lead_session", authenticated=True, lead_name=bound_lead,
            harness=bound_h, session_id=eff_sid, invocation_id=env_inv_id,
        ), eff_from

    if env_actor_type == "admin":
        eff_from = raw_from or env_lead or "meta"
        return ActorContext(actor_type="admin", authenticated=True, lead_name=eff_from, harness=eff_harness, invocation_id=env_inv_id), eff_from

    if env_lead:
        inst = get_instance(conn, env_lead)
        if inst is None:
            raise KernelError(ERR_FORBIDDEN_ACTOR, f"Trusted lead instance not found: {env_lead!r}")
        if raw_from and raw_from != env_lead and not (
            operation == "handoff" and str(inst.get("role") or "").strip().lower() == ROLE_META
        ):
            raise KernelError(ERR_FORBIDDEN_ACTOR, f"Cannot impersonate --from {raw_from!r} under trusted lead {env_lead!r}.")
        eff_from = raw_from if (operation == "handoff" and raw_from) else env_lead
        return ActorContext(
            actor_type="lead_session", authenticated=True, lead_name=env_lead,
            harness=eff_harness or str(inst.get("owner_harness") or DEFAULT_HARNESS), invocation_id=env_inv_id,
        ), eff_from

    if not allow_anonymous_admin:
        raise KernelError(
            ERR_UNAUTHORIZED,
            f"Cannot execute {operation} without a verified host session, trusted lead, or explicit admin context (Fail-Closed).",
        )

    eff_from = raw_from or "meta"
    return ActorContext(actor_type="admin", authenticated=True, lead_name=eff_from, harness=eff_harness, invocation_id=env_inv_id), eff_from


def resolve_verified_actor(
    home_path: Path, *, requested_from: str | None, session_id: str, harness: str,
    env: Mapping[str, str] | None, actor_override: dict[str, Any] | None,
    operation: str, allow_anonymous_admin: bool = True,
) -> tuple[ActorContext, str]:
    conn = open_db(home_path)
    try:
        if actor_override is not None:
            actor = actor_from_dict(conn, home_path, actor_override)
            src = str(requested_from or actor.lead_name or "meta").strip() or "meta"
            if actor.actor_type == "lead_session":
                if not actor.lead_name:
                    raise KernelError(ERR_UNAUTHORIZED, "lead_session actor requires a verified lead_name (Fail-Closed).")
                if src != actor.lead_name and not (operation == "handoff" and is_meta_instance(conn, actor.lead_name)):
                    raise KernelError(
                        ERR_FORBIDDEN_ACTOR,
                        f"Cannot impersonate from_lead={src!r} for session bound to {actor.lead_name!r}.",
                    )
            return actor, src
        return resolve_task_dispatch_actor(
            conn, home_path, requested_from=requested_from, session_id=session_id,
            harness=harness, env=env, operation=operation, allow_anonymous_admin=allow_anonymous_admin,
        )
    finally:
        conn.close()


def _is_pre_connect_offline_error(exc: BaseException) -> bool:
    if isinstance(exc, (FileNotFoundError, ConnectionRefusedError, PermissionError, NotADirectoryError)):
        return True
    return isinstance(exc, OSError) and getattr(exc, "errno", None) in _PRE_CONNECT_ERRNOS


def try_uds_task_rpc(
    home: Path, payload: dict[str, Any], *, socket_path: str | Path | None = None, timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Send RPC to `dev-lead-service`; fall back locally ONLY on pre-connect offline errors."""
    from runtime.service import send_service_request, socket_path_for

    sock_p = socket_path_for(home, socket_path)
    if not sock_p.exists():
        return None
    req = dict(payload)
    req.setdefault("home", str(home))
    op = str(req.get("op") or "task_rpc")
    try:
        resp = send_service_request(home, req, socket_path=sock_p, timeout=timeout)
    except Exception as exc:
        if _is_pre_connect_offline_error(exc):
            return None
        raise KernelError(
            ERR_UDS_RPC_UNCERTAIN,
            f"UDS RPC '{op}' failed after connecting to dev-lead-service ({type(exc).__name__}: {exc}); "
            "refusing silent local retry to prevent duplicate tasks or deliveries.",
            details={"op": op, "errorType": type(exc).__name__, "socket": str(sock_p)},
        ) from exc
    if resp.get("ok"):
        res = resp.get("result")
        return res if isinstance(res, dict) else resp
    raise KernelError(
        str(resp.get("errorCode") or "INTERNAL_ERROR"),
        str(resp.get("error") or "Message Center RPC error"),
        details=resp.get("details") if isinstance(resp.get("details"), dict) else None,
    )


def handle_task_dispatch_cli(
    home: Path, args: argparse.Namespace, *, supervisor: MessageCenterSupervisor | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Unified handler for CLI `dispatch` and `handoff` (local CLI and UDS `_op_cli`)."""
    from .task_dispatch import dispatch_task_with_wakeup, handoff_task_with_wakeup

    cmd = str(getattr(args, "subcmd", "") or "").strip()
    common = dict(
        wake=not bool(getattr(args, "no_wake", False)),
        session_id=str(getattr(args, "session_id", "") or "").strip(),
        harness=str(getattr(args, "harness", "") or "").strip(),
        socket_path=getattr(args, "socket", None),
        supervisor=supervisor,
        env=env,
        allow_anonymous_admin=True,
    )
    if cmd == "dispatch":
        return dispatch_task_with_wakeup(
            home, from_lead=getattr(args, "from_lead", None), to_lead=args.to_lead, title=args.title,
            body=getattr(args, "body", "") or "", ext_ref=getattr(args, "ext_ref", None),
            task_id=getattr(args, "task_id", "") or "", parent_id=getattr(args, "parent_id", "") or "",
            sort_order=getattr(args, "sort_order", None), code=getattr(args, "code", "") or "",
            task_type=getattr(args, "task_type", "general") or "general",
            depends_on=getattr(args, "depends_on", None), reply_expected=getattr(args, "reply_expected", None),
            **common,
        )
    if cmd == "handoff":
        return handoff_task_with_wakeup(
            home, ext_ref=args.ext_ref, from_lead=args.from_lead, to_lead=args.to_lead,
            note=getattr(args, "note", "") or "", **common,
        )
    raise KernelError(ERROR_INVALID_ARGS, f"Unsupported task dispatch CLI subcmd: {cmd!r}")


def handle_task_dispatch_rpc(supervisor: MessageCenterSupervisor, req: dict[str, Any]) -> dict[str, Any]:
    """Handle UDS `comm_task_dispatch` and `comm_task_handoff` inside `dev-lead-service`."""
    from .task_dispatch import dispatch_task_with_wakeup, handoff_task_with_wakeup

    op = str(req.get("op") or "").strip().lower()
    common = dict(
        wake=bool(req.get("wake", True)),
        supervisor=supervisor,
        env=req.get("env") if isinstance(req.get("env"), dict) else {},
        actor_override=req.get("actor") if isinstance(req.get("actor"), dict) else None,
        allow_anonymous_admin=False,
    )
    if op == "comm_task_dispatch":
        return {
            "ok": True,
            "result": dispatch_task_with_wakeup(
                supervisor.home, from_lead=req.get("from_lead"), to_lead=str(req.get("to_lead") or ""),
                title=str(req.get("title") or ""), body=str(req.get("body") or ""), ext_ref=req.get("ext_ref"),
                task_id=str(req.get("task_id") or ""), parent_id=str(req.get("parent_id") or ""),
                sort_order=req.get("sort_order"), code=str(req.get("code") or ""),
                task_type=str(req.get("task_type") or "general"), depends_on=req.get("depends_on"),
                reply_expected=req.get("reply_expected"), **common,
            ),
        }
    if op == "comm_task_handoff":
        return {
            "ok": True,
            "result": handoff_task_with_wakeup(
                supervisor.home, ext_ref=str(req.get("ext_ref") or ""), from_lead=str(req.get("from_lead") or ""),
                to_lead=str(req.get("to_lead") or ""), note=str(req.get("note") or ""), **common,
            ),
        }
    return {"ok": False, "errorCode": ERROR_INVALID_ARGS, "error": f"Unknown task dispatch RPC op: {op!r}"}


def handle_task_dispatch_mcp_tool(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Execute MCP `devlead_task_dispatch` with strict Fail-Closed auth (aligned with `devlead_message_send`)."""
    from .task_dispatch import dispatch_task_with_wakeup

    return dispatch_task_with_wakeup(
        server.home, from_lead=args.get("from_lead"), to_lead=str(args["to_lead"]).strip(),
        title=str(args["title"]).strip(), body=str(args.get("body") or ""),
        ext_ref=str(args.get("ext_ref") or "").strip() or None, task_id=str(args.get("task_id") or "").strip(),
        parent_id=str(args.get("parent_id") or "").strip(), sort_order=args.get("sort_order"),
        code=str(args.get("code") or "").strip(), task_type=str(args.get("task_type") or "general").strip(),
        depends_on=args.get("depends_on"), reply_expected=args.get("reply_expected"),
        wake=bool(getattr(server, "prefer_uds", True)), socket_path=getattr(server, "socket_path", None),
        env=getattr(server, "actor_env", None), allow_anonymous_admin=False,
    )


__all__ = [
    "ERR_UDS_RPC_UNCERTAIN", "TASK_DISPATCH_TOOL_DEF", "TASK_DISPATCH_TOOL_NAME",
    "actor_from_dict", "actor_to_dict", "handle_task_dispatch_cli", "handle_task_dispatch_mcp_tool",
    "handle_task_dispatch_rpc", "is_meta_instance", "resolve_task_dispatch_actor",
    "resolve_verified_actor", "try_uds_task_rpc",
]
