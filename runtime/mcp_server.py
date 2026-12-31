#!/usr/bin/env python3
"""Zero-dependency local MCP Server for `dev-lead` (JSON-RPC 2.0 over stdio).

Supports both newline-delimited JSON (NDJSON) and `Content-Length` framing,
protocol version negotiation (`2024-11-05` / `2025-03-26` / `2025-06-18`),
18 strongly-typed tools, and 2 native resources (`devlead://overview` and
`devlead://lead/{lead}/context`).

Prefers the local resident UDS `dev-lead-service` when available and falls back
seamlessly to direct `core/` SQLite WAL calls when the daemon is not running.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from pathlib import Path
from typing import Any, BinaryIO, Callable

if __package__ in (None, ""):
    _runtime_dir = str(Path(__file__).resolve().parent)
    _repo_root = str(Path(__file__).resolve().parent.parent)
    sys.path[:] = [p for p in sys.path if p != _runtime_dir]
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    __package__ = "runtime"

from .cli_handlers import _cmd_doctor
from core.context_builder import DEFAULT_TOKEN_BUDGET, build_recovery_context
from core.errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError, classify_error_code
from core.extensions import DEFAULT_IDLE_MINUTES, require_session_provider
from .mcp_message_tools import MESSAGE_TOOL_NAMES, handle_message_tool
from .mcp_recall_tools import RECALL_TOOL_NAMES, handle_recall_tool
from .mcp_tools import (
    LEAD_CONTEXT_URI_TEMPLATE, OVERVIEW_URI, RESOURCE_TEMPLATES, STATIC_RESOURCES,
    TOOLS as _BASE_TOOLS, normalize_decision_options, validate_args_against_schema,
)
from .message_center.task_dispatch import (
    TASK_DISPATCH_TOOL_DEF, TASK_DISPATCH_TOOL_NAME, handle_task_dispatch_mcp_tool,
)
from core.memory import DEFAULT_MEMORY_TOKEN_BUDGET, add_memory, search_memories, supersede_memory
from core.schema import open_db
from .service import send_service_request, socket_path_for
from .snapshots import build_decisions_snapshot, build_overview_snapshot
from core.store import complete_task, create_decision, create_task, get_instance, resolve_decision, update_task
from core.utils import KERNEL_VERSION, parse_timestamp_ms, resolve_home
from core.verification import build_task_receipt, compute_workspace_revision, run_and_record_evidence

TOOLS: list[dict[str, Any]] = [*_BASE_TOOLS, TASK_DISPATCH_TOOL_DEF]
TOOLS_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in TOOLS}

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
SERVER_NAME = "dev-lead"
_LEAD_CONTEXT_PREFIX = "devlead://lead/"
_LEAD_CONTEXT_SUFFIX = "/context"

_JSONRPC_PARSE_ERROR = -32700
_JSONRPC_INVALID_REQUEST = -32600
_JSONRPC_METHOD_NOT_FOUND = -32601
_JSONRPC_INVALID_PARAMS = -32602
_JSONRPC_INTERNAL_ERROR = -32603
_MCP_RESOURCE_NOT_FOUND = -32002


class DevLeadMCPServer:
    """In-process MCP JSON-RPC 2.0 dispatcher with UDS-preferred, local-fallback execution."""

    def __init__(
        self,
        home: str | Path | None = None,
        *,
        socket_path: str | Path | None = None,
        prefer_uds: bool = True,
        actor_env: dict[str, str] | None = None,
    ) -> None:
        self.home = resolve_home(home)
        self.socket_path = socket_path
        self.prefer_uds = prefer_uds
        self.actor_env = dict(actor_env) if actor_env is not None else None
        self.protocol_version = SUPPORTED_PROTOCOL_VERSIONS[0]

    def _call_uds(self, payload: dict[str, Any], *, timeout: float = 4.0) -> dict[str, Any] | None:
        if not self.prefer_uds:
            return None
        sock_p = socket_path_for(self.home, self.socket_path)
        if not sock_p.exists():
            return None
        req = dict(payload)
        req.setdefault("home", str(self.home))
        try:
            resp = send_service_request(self.home, req, socket_path=sock_p, timeout=timeout)
        except Exception:
            return None
        if resp.get("ok"):
            result = resp.get("result")
            return result if isinstance(result, dict) else resp
        err_code = str(resp.get("errorCode") or "INTERNAL_ERROR")
        err_msg = str(resp.get("error") or "UDS service error")
        details = resp.get("details") if isinstance(resp.get("details"), dict) else None
        raise KernelError(err_code, err_msg, details=details)

    def _cli_via_uds_or_local(
        self,
        cli_args: list[str],
        local_fn: Callable[[], dict[str, Any]],
        *,
        timeout: float = 4.0,
    ) -> dict[str, Any]:
        uds_res = self._call_uds({"op": "cli", "args": cli_args}, timeout=timeout)
        if uds_res is not None:
            return uds_res
        return local_fn()

    # -- Tool handlers -----------------------------------------------------

    def _tool_overview(self, args: dict[str, Any]) -> dict[str, Any]:
        lead = str(args.get("lead") or "").strip()
        conv_id = str(args.get("conversation_id") or "").strip()
        include_doctor = bool(args.get("include_doctor", True))

        ov_cli = ["overview-snapshot"]
        dec_cli = ["decisions-snapshot"]
        if lead:
            ov_cli.extend(["--lead", lead])
            dec_cli.extend(["--lead", lead])
        if conv_id:
            ov_cli.extend(["--conversation-id", conv_id])
            dec_cli.extend(["--conversation-id", conv_id])

        overview = self._cli_via_uds_or_local(
            ov_cli,
            lambda: build_overview_snapshot(self.home, conversation_id=conv_id, lead_param=lead),
        )
        decisions = self._cli_via_uds_or_local(
            dec_cli,
            lambda: build_decisions_snapshot(self.home, conversation_id=conv_id, lead_param=lead),
        )

        result: dict[str, Any] = {
            "ok": True,
            "scope": overview.get("scope"),
            "currentLead": overview.get("currentLead"),
            "instances": overview.get("instances", []),
            "pendingDecisions": decisions.get("decisions", []),
            "totals": {
                "instances": len(overview.get("instances", [])),
                "activeTasks": overview.get("totalInProgress", 0),
                "activeTasksAll": overview.get("totalInProgressAll", 0),
                "pendingDecisions": len(decisions.get("decisions", [])),
                "pendingDecisionsAll": decisions.get("totalPendingAll", 0),
                "alerts": overview.get("totalAlerts", 0),
                "alertsAll": overview.get("totalAlertsAll", 0),
            },
        }
        if include_doctor:
            doc = self._cli_via_uds_or_local(
                ["doctor"],
                lambda: _cmd_doctor(self.home, argparse.Namespace(socket=self.socket_path)),
            )
            result["doctor"] = {
                "healthy": doc.get("healthy"),
                "summary": doc.get("summary"),
                "contextBill": doc.get("contextBill"),
                "database": doc.get("database"),
                "service": doc.get("service"),
                "comm": doc.get("comm"),
            }
        return result

    def _tool_task_capture(self, args: dict[str, Any]) -> dict[str, Any]:
        lead = str(args["lead"]).strip()
        title = str(args["title"]).strip()
        short_title = str(args.get("short_title") or "").strip()
        code = str(args.get("code") or "").strip()
        task_type = str(args.get("task_type") or "general").strip()
        ext_ref = str(args.get("ext_ref") or "").strip() or None
        agent_id = str(args.get("agent_id") or "").strip()
        model_tier = str(args.get("model_tier") or "").strip()
        summary_path = str(args.get("summary_path") or "").strip()
        cwd = str(args.get("cwd") or "").strip()
        started_at = str(args.get("started_at") or "").strip()
        queued = bool(args.get("queued", False))
        depends_on = [str(d).strip() for d in (args.get("depends_on") or []) if str(d).strip()]

        cli_args = ["task", "create", "--lead", lead, "--title", title, "--type", task_type]
        for flag, val in (
            ("--code", code),
            ("--short-title", short_title),
            ("--ext-ref", ext_ref or ""),
            ("--agent-id", agent_id),
            ("--model-tier", model_tier),
            ("--summary-path", summary_path),
            ("--cwd", cwd),
            ("--started-at", started_at),
        ):
            if val:
                cli_args.extend([flag, val])
        if queued:
            cli_args.append("--queued")
        for dep in depends_on:
            cli_args.extend(["--depends-on", dep])

        def _local() -> dict[str, Any]:
            conn = open_db(self.home)
            try:
                if get_instance(conn, lead) is None:
                    raise KernelError(ERROR_NOT_FOUND, f"Instance not found: {lead}")
                rev = compute_workspace_revision(cwd) if cwd else ""
                started_ms = parse_timestamp_ms(started_at) if started_at else None
                task = create_task(
                    conn,
                    self.home,
                    lead,
                    title,
                    code=code,
                    short_title=short_title,
                    task_type=task_type,
                    revision=rev,
                    ext_ref=ext_ref,
                    agent_id=agent_id,
                    model_tier=model_tier,
                    summary_path=summary_path,
                    depends_on=depends_on,
                    queued=queued,
                    started_at_ms=started_ms,
                )
                return {"ok": True, "task": task}
            finally:
                conn.close()

        return self._cli_via_uds_or_local(cli_args, _local)

    def _tool_task_update(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = str(args["task_id"]).strip()
        cli_args = ["task", "update", "--task-id", task_id]
        fields: dict[str, Any] = {}
        for key, flag in (
            ("code", "--code"),
            ("title", "--title"),
            ("short_title", "--short-title"),
            ("status", "--status"),
            ("task_type", "--type"),
            ("lifecycle_state", "--lifecycle-state"),
            ("revision", "--revision"),
            ("agent_id", "--agent-id"),
            ("model_tier", "--model-tier"),
            ("summary_path", "--summary-path"),
            ("ext_ref", "--ext-ref"),
        ):
            if key in args and args[key] is not None:
                fields[key] = args[key]
                cli_args.extend([flag, str(args[key])])
        if "depends_on" in args and args["depends_on"] is not None:
            deps = [str(d).strip() for d in args["depends_on"] if str(d).strip()]
            fields["depends_on"] = deps
            for dep in deps:
                cli_args.extend(["--depends-on", dep])
        if "sublines" in args and args["sublines"] is not None:
            subs = [str(s) for s in args["sublines"]]
            fields["sublines"] = subs
            for sub in subs:
                cli_args.extend(["--subline", sub])
        if "queued" in args and args["queued"] is not None:
            fields["queued"] = bool(args["queued"])
            cli_args.append("--queued" if args["queued"] else "--no-queued")
        lease_epoch = args.get("lease_epoch")
        if lease_epoch is not None:
            cli_args.extend(["--lease-epoch", str(int(lease_epoch))])

        def _local() -> dict[str, Any]:
            conn = open_db(self.home)
            try:
                task = update_task(conn, self.home, task_id, lease_epoch=lease_epoch, **fields)
                if task is None:
                    raise KernelError(ERROR_NOT_FOUND, f"Task not found: {task_id}")
                return {"ok": True, "task": task}
            finally:
                conn.close()

        res = self._cli_via_uds_or_local(cli_args, _local)
        if not res.get("ok") and res.get("task") is None:
            raise KernelError(ERROR_NOT_FOUND, f"Task not found: {task_id}")
        return res

    def _tool_task_complete(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = str(args["task_id"]).strip()
        status = str(args.get("status") or "done").strip()
        cwd = str(args.get("cwd") or "").strip()
        revision = str(args.get("revision") or "").strip()
        force = bool(args.get("force", False))
        lease_epoch = args.get("lease_epoch")

        cli_args = ["task", "complete", "--task-id", task_id, "--status", status]
        if cwd:
            cli_args.extend(["--cwd", cwd])
        if revision:
            cli_args.extend(["--revision", revision])
        if force:
            cli_args.append("--force")
        if lease_epoch is not None:
            cli_args.extend(["--lease-epoch", str(int(lease_epoch))])

        uds_res = self._call_uds({"op": "cli", "args": cli_args})
        if uds_res is not None:
            if not uds_res.get("ok") and uds_res.get("task") is None:
                raise KernelError(ERROR_NOT_FOUND, f"Task not found: {task_id}")
            rec_args = ["task", "receipt", "--task-id", task_id]
            if cwd:
                rec_args.extend(["--cwd", cwd])
            if revision:
                rec_args.extend(["--revision", revision])
            receipt = self._cli_via_uds_or_local(rec_args, lambda: self._build_local_receipt(task_id, cwd, revision))
            out: dict[str, Any] = {"ok": True, "task": uds_res.get("task"), "receipt": receipt}
            if receipt.get("remainingLeases"):
                out["remainingLeases"] = receipt["remainingLeases"]
                out["teardownWarning"] = receipt.get("teardownWarning", "")
            return out

        conn = open_db(self.home)
        try:
            cur_rev = revision or (compute_workspace_revision(cwd) if cwd else "")
            task = complete_task(
                conn,
                self.home,
                task_id,
                status=status,
                current_revision=cur_rev,
                force=force,
                lease_epoch=lease_epoch,
            )
            if task is None:
                raise KernelError(ERROR_NOT_FOUND, f"Task not found: {task_id}")
            receipt = build_task_receipt(conn, task_id, current_revision=cur_rev)
            out = {"ok": True, "task": task, "receipt": receipt}
            if receipt.get("remainingLeases"):
                out["remainingLeases"] = receipt["remainingLeases"]
                out["teardownWarning"] = receipt.get("teardownWarning", "")
            return out
        finally:
            conn.close()

    def _build_local_receipt(self, task_id: str, cwd: str, revision: str) -> dict[str, Any]:
        conn = open_db(self.home)
        try:
            cur_rev = revision or (compute_workspace_revision(cwd) if cwd else "")
            return build_task_receipt(conn, task_id, current_revision=cur_rev)
        finally:
            conn.close()

    def _tool_decision_open(self, args: dict[str, Any]) -> dict[str, Any]:
        lead = str(args["lead"]).strip()
        title = str(args["title"]).strip()
        body = str(args.get("body") or "")
        decision_id = str(args.get("decision_id") or "").strip() or None
        issue_id = str(args.get("issue_id") or "").strip()
        issue_url = str(args.get("issue_url") or "").strip()
        options = normalize_decision_options(args.get("options"))
        evidences = list(args.get("evidences") or [])

        cli_args = ["decision", "create", "--lead", lead, "--title", title]
        if decision_id:
            cli_args.extend(["--decision-id", decision_id])
        if body:
            cli_args.extend(["--body", body])
        if issue_id:
            cli_args.extend(["--issue-id", issue_id])
        if issue_url:
            cli_args.extend(["--issue-url", issue_url])
        if options:
            cli_args.extend(["--options-json", json.dumps(options, ensure_ascii=False)])
        if evidences:
            cli_args.extend(["--evidences-json", json.dumps(evidences, ensure_ascii=False)])

        def _local() -> dict[str, Any]:
            conn = open_db(self.home)
            try:
                if get_instance(conn, lead) is None:
                    raise KernelError(ERROR_NOT_FOUND, f"Instance not found: {lead}")
                dec = create_decision(
                    conn,
                    self.home,
                    lead,
                    title,
                    decision_id=decision_id,
                    body=body,
                    issue_id=issue_id,
                    issue_url=issue_url,
                    options=options,
                    evidences=evidences,
                )
                return {"ok": True, "decision": dec}
            finally:
                conn.close()

        res = self._cli_via_uds_or_local(cli_args, _local)
        dec = res.get("decision") or {}
        return {
            "ok": True,
            "decision_id": dec.get("decision_id", ""),
            "key": dec.get("key", ""),
            "decision": dec,
        }

    def _tool_decision_resolve(self, args: dict[str, Any]) -> dict[str, Any]:
        dec_id = str(args["decision_id"]).strip()
        lead = str(args.get("lead") or "").strip()
        option = str(args.get("option") or "").strip()
        note = str(args.get("note") or "").strip()

        cli_args = ["decision", "resolve", "--decision-id", dec_id]
        if lead:
            cli_args.extend(["--lead", lead])
        if option:
            cli_args.extend(["--option", option])
        if note:
            cli_args.extend(["--note", note])

        def _local() -> dict[str, Any]:
            conn = open_db(self.home)
            try:
                dec = resolve_decision(conn, self.home, dec_id, lead_name=lead or None, selected_option=option, note=note)
                if dec is None:
                    raise KernelError(ERROR_NOT_FOUND, f"Decision not found: {dec_id}")
                return {"ok": True, "decision": dec}
            finally:
                conn.close()

        res = self._cli_via_uds_or_local(cli_args, _local)
        if not res.get("ok") and res.get("decision") is None:
            raise KernelError(ERROR_NOT_FOUND, f"Decision not found: {dec_id}")
        return res

    def _tool_run_evidence(self, args: dict[str, Any]) -> dict[str, Any]:
        conn = open_db(self.home)
        try:
            return run_and_record_evidence(
                conn,
                self.home,
                lead_name=str(args["lead"]).strip(),
                command=[str(tok) for tok in args["command"]],
                task_id=str(args.get("task_id") or "").strip(),
                run_id=str(args.get("run_id") or "").strip(),
                kind=str(args.get("kind") or "check").strip(),
                cwd=str(args.get("cwd") or "").strip() or None,
                timeout_sec=int(args.get("timeout") or 600),
            )
        finally:
            conn.close()

    def _tool_memory_search(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args["query"]).strip()
        lead = str(args.get("lead") or "").strip()
        scope = str(args.get("scope") or "").strip()
        project_id = str(args.get("project_id") or "").strip()
        kind = str(args.get("kind") or "").strip()
        limit = int(args.get("limit") or 8)
        budget = min(max(50, int(args.get("budget") or DEFAULT_MEMORY_TOKEN_BUDGET)), DEFAULT_MEMORY_TOKEN_BUDGET)
        include_candidates = bool(args.get("include_candidates", False))

        cli_args = ["memory", "search", "--query", query, "--limit", str(limit), "--budget", str(budget)]
        for flag, val in (("--lead", lead), ("--scope", scope), ("--project-id", project_id), ("--kind", kind)):
            if val:
                cli_args.extend([flag, val])
        if include_candidates:
            cli_args.append("--include-candidates")

        def _local() -> dict[str, Any]:
            conn = open_db(self.home)
            try:
                return search_memories(
                    conn, query, scope=scope, project_id=project_id, lead_name=lead,
                    kind=kind, limit=limit, token_budget=budget, include_candidates=include_candidates,
                )
            finally:
                conn.close()

        return self._cli_via_uds_or_local(cli_args, _local)

    def _tool_memory_add(self, args: dict[str, Any]) -> dict[str, Any]:
        title = str(args["title"]).strip()
        content = str(args["content"]).strip()
        source_ref = str(args["source_ref"]).strip()
        lead = str(args.get("lead") or "").strip()
        scope = str(args.get("scope") or "lead").strip()
        project_id = str(args.get("project_id") or "").strip()
        kind = str(args.get("kind") or "lesson").strip()
        tags = [str(t).strip() for t in (args.get("tags") or []) if str(t).strip()]
        valid_until = str(args.get("valid_until") or "").strip()
        supersede_id = str(args.get("supersede_id") or "").strip()
        candidate = bool(args.get("candidate", False))
        domain = str(args.get("domain") or "").strip() or None

        if candidate and supersede_id:
            raise KernelError(ERROR_INVALID_ARGS, "candidate cannot be combined with supersede_id")
        target_status = "candidate" if candidate else "active"

        if supersede_id:
            cli_args = [
                "memory", "supersede", "--old-id", supersede_id,
                "--title", title, "--content", content, "--source-ref", source_ref,
                "--scope", scope, "--kind", kind,
            ]
        else:
            cli_args = [
                "memory", "add", "--title", title, "--content", content,
                "--source-ref", source_ref, "--scope", scope, "--kind", kind,
                "--status", target_status,
            ]
        for flag, val in (
            ("--lead", lead), ("--project-id", project_id),
            ("--valid-until", valid_until), ("--domain", domain or ""),
        ):
            if val:
                cli_args.extend([flag, val])
        for tag in tags:
            cli_args.extend(["--tag", tag])

        def _local() -> dict[str, Any]:
            conn = open_db(self.home)
            try:
                valid_ms = parse_timestamp_ms(valid_until) if valid_until else None
                if supersede_id:
                    res = supersede_memory(
                        conn, supersede_id, home=self.home, title=title, content=content,
                        source_ref=source_ref, scope=scope, project_id=project_id,
                        lead_name=lead, kind=kind, tags=tags, valid_until_ms=valid_ms, domain=domain,
                    )
                    return {"ok": True, "old": res["old"], "new": res["new"], "memory": res["new"]}
                mem = add_memory(
                    conn, home=self.home, scope=scope, project_id=project_id, lead_name=lead,
                    kind=kind, title=title, content=content, source_ref=source_ref,
                    tags=tags, valid_until_ms=valid_ms, status=target_status, domain=domain,
                )
                return {"ok": True, "memory": mem}
            finally:
                conn.close()

        res = self._cli_via_uds_or_local(cli_args, _local)
        if supersede_id and "new" in res and "memory" not in res:
            res = {**res, "memory": res["new"]}
        return res

    def _tool_sessions(self, args: dict[str, Any]) -> dict[str, Any]:
        provider = require_session_provider()
        action = str(args["action"]).strip()
        lead = str(args.get("lead") or "").strip()
        dry_run = bool(args.get("dry_run", True))
        idle_minutes = int(args.get("idle_minutes") if args.get("idle_minutes") is not None else DEFAULT_IDLE_MINUTES)
        stall_minutes = int(args["stall_minutes"]) if args.get("stall_minutes") is not None else None
        include_archived = bool(args.get("include_archived", False))

        conn = open_db(self.home)
        try:
            if action == "list":
                return provider.list_sessions_panorama(
                    conn, self.home, lead_name=lead, idle_minutes=idle_minutes,
                    stall_minutes=stall_minutes, include_archived=include_archived,
                )
            if action == "handoff":
                return provider.handoff_session(
                    conn, self.home, lead_name=lead, dry_run=dry_run,
                    old_session_id=str(args.get("old_session_id") or "").strip(),
                    model=str(args.get("model") or "").strip(),
                    project_id=str(args.get("project_id") or "").strip(),
                    token_budget=int(args.get("budget") or DEFAULT_TOKEN_BUDGET),
                )
            return provider.archive_done_sessions(conn, self.home, lead_name=lead, idle_minutes=idle_minutes, dry_run=dry_run)
        finally:
            conn.close()

    def call_tool(self, name: str, arguments: Any) -> dict[str, Any]:
        tool_def = TOOLS_BY_NAME.get(name)
        if tool_def is None:
            raise KernelError(ERROR_NOT_FOUND, f"Unknown tool: {name}")
        validated = validate_args_against_schema(arguments, tool_def["inputSchema"])
        if name == TASK_DISPATCH_TOOL_NAME:
            return handle_task_dispatch_mcp_tool(self, validated)
        if name in MESSAGE_TOOL_NAMES:
            return handle_message_tool(self, name, validated)
        if name in RECALL_TOOL_NAMES:
            return handle_recall_tool(self, name, validated)
        dispatch: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "devlead_overview": self._tool_overview,
            "devlead_task_capture": self._tool_task_capture,
            "devlead_task_update": self._tool_task_update,
            "devlead_task_complete": self._tool_task_complete,
            "devlead_decision_open": self._tool_decision_open,
            "devlead_decision_resolve": self._tool_decision_resolve,
            "devlead_run_evidence": self._tool_run_evidence,
            "devlead_memory_search": self._tool_memory_search,
            "devlead_memory_add": self._tool_memory_add,
            "devlead_sessions": self._tool_sessions,
        }
        return dispatch[name](validated)

    # -- Resource handlers -------------------------------------------------

    def read_resource(self, uri: str) -> dict[str, Any]:
        raw_uri = str(uri or "").strip()
        parsed = urllib.parse.urlsplit(raw_uri)
        base_uri = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

        if base_uri == OVERVIEW_URI:
            payload = self._tool_overview({"include_doctor": True})
            return {"contents": [{"uri": raw_uri, "mimeType": "application/json", "text": json.dumps(payload, ensure_ascii=False)}]}

        if base_uri.startswith(_LEAD_CONTEXT_PREFIX) and base_uri.endswith(_LEAD_CONTEXT_SUFFIX):
            raw_lead = base_uri[len(_LEAD_CONTEXT_PREFIX): -len(_LEAD_CONTEXT_SUFFIX)]
            lead_name = urllib.parse.unquote(raw_lead).strip()
            if not lead_name or "/" in lead_name:
                raise KernelError(ERROR_NOT_FOUND, f"Invalid lead context resource URI: {raw_uri}")
            qs = urllib.parse.parse_qs(parsed.query)
            budget = DEFAULT_TOKEN_BUDGET
            if "budget" in qs and qs["budget"]:
                try:
                    budget = max(200, min(int(qs["budget"][0]), DEFAULT_TOKEN_BUDGET))
                except ValueError:
                    pass
            query = qs.get("query", [""])[0]

            uds_res = self._call_uds({"op": "context_build", "lead_name": lead_name, "token_budget": budget, "query": query})
            if uds_res is not None:
                ctx = uds_res
            else:
                conn = open_db(self.home)
                try:
                    ctx = build_recovery_context(conn, self.home, lead_name=lead_name, token_budget=budget, query=query)
                finally:
                    conn.close()
            return {"contents": [{"uri": raw_uri, "mimeType": "application/json", "text": json.dumps(ctx, ensure_ascii=False)}]}

        raise KernelError(ERROR_NOT_FOUND, f"Resource not found: {raw_uri}")

    # -- JSON-RPC 2.0 router -----------------------------------------------

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return self._error(None, _JSONRPC_INVALID_REQUEST, "JSON-RPC message must be an object")

        msg_id = msg.get("id")
        has_id = "id" in msg and msg_id is not None
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if not isinstance(method, str) or not method:
            return self._error(msg_id, _JSONRPC_INVALID_REQUEST, "Missing method") if has_id else None
        if method.startswith("notifications/") or not has_id:
            return None

        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or "").strip()
            negotiated = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            self.protocol_version = negotiated
            return self._result(
                msg_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": SERVER_NAME, "version": KERNEL_VERSION},
                    "instructions": (
                        "Native dev-lead local control plane: prefer devlead_* tools for tasks, "
                        "decisions, evidence runs, FTS5 memory, and session PA over raw shell CLI."
                    ),
                },
            )
        if method == "ping":
            return self._result(msg_id, {})
        if method == "tools/list":
            return self._result(msg_id, {"tools": TOOLS})
        if method == "tools/call":
            tool_name = str(params.get("name") or "").strip()
            if not tool_name or tool_name not in TOOLS_BY_NAME:
                return self._error(msg_id, _JSONRPC_INVALID_PARAMS, f"Unknown tool: {tool_name}")
            try:
                payload = self.call_tool(tool_name, params.get("arguments"))
                return self._result(
                    msg_id,
                    {
                        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                        "structuredContent": payload,
                        "isError": False,
                    },
                )
            except Exception as exc:
                err_obj: dict[str, Any] = {"ok": False, "errorCode": classify_error_code(exc), "error": str(exc)}
                details = getattr(exc, "details", None)
                if isinstance(details, dict) and details:
                    err_obj["details"] = details
                return self._result(
                    msg_id,
                    {
                        "content": [{"type": "text", "text": json.dumps(err_obj, ensure_ascii=False)}],
                        "structuredContent": err_obj,
                        "isError": True,
                    },
                )
        if method == "resources/list":
            return self._result(msg_id, {"resources": STATIC_RESOURCES})
        if method == "resources/templates/list":
            return self._result(msg_id, {"resourceTemplates": RESOURCE_TEMPLATES})
        if method == "resources/read":
            uri = str(params.get("uri") or "").strip()
            if not uri:
                return self._error(msg_id, _JSONRPC_INVALID_PARAMS, "resources/read requires params.uri")
            try:
                return self._result(msg_id, self.read_resource(uri))
            except KernelError as exc:
                code = _MCP_RESOURCE_NOT_FOUND if exc.code == ERROR_NOT_FOUND else _JSONRPC_INTERNAL_ERROR
                return self._error(msg_id, code, str(exc))
            except Exception as exc:
                return self._error(msg_id, _JSONRPC_INTERNAL_ERROR, str(exc))

        return self._error(msg_id, _JSONRPC_METHOD_NOT_FOUND, f"Method not found: {method}")

    @staticmethod
    def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _read_framed_message(stream: BinaryIO) -> tuple[Any, str] | None:
    """Read one JSON-RPC message in either NDJSON or `Content-Length` framing."""
    while True:
        first_line = stream.readline()
        if not first_line:
            return None
        stripped = first_line.strip()
        if not stripped:
            continue
        if stripped.startswith((b"{", b"[")):
            return json.loads(stripped.decode("utf-8")), "ndjson"

        headers: dict[str, str] = {}
        line = first_line
        while True:
            text = line.decode("ascii", errors="replace").strip()
            if not text:
                break
            if ":" in text:
                k, v = text.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            line = stream.readline()
            if not line:
                return None

        raw_len = headers.get("content-length")
        if raw_len is None:
            raise ValueError("Missing Content-Length header")
        content_len = int(raw_len)
        if content_len < 0:
            raise ValueError(f"Invalid Content-Length: {content_len}")
        body = stream.read(content_len)
        if len(body) < content_len:
            return None
        return json.loads(body.decode("utf-8")), "content-length"


def _write_framed_message(stream: BinaryIO, payload: dict[str, Any], mode: str) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if mode == "content-length":
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def serve_stdio(
    server: DevLeadMCPServer,
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> int:
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    out_stream = stdout if stdout is not None else sys.stdout.buffer
    last_mode = "ndjson"

    while True:
        try:
            read_res = _read_framed_message(in_stream)
        except (ValueError, json.JSONDecodeError) as exc:
            _write_framed_message(out_stream, DevLeadMCPServer._error(None, _JSONRPC_PARSE_ERROR, f"Parse error: {exc}"), last_mode)
            continue
        if read_res is None:
            return 0
        msg, mode = read_res
        last_mode = mode
        response = server.handle_message(msg)
        if response is not None:
            _write_framed_message(out_stream, response, mode)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="runtime/mcp_server.py", description="dev-lead local MCP Server (stdio)")
    parser.add_argument("--home", default=None, help="Override DEV_LEAD_HOME directory.")
    parser.add_argument("--socket", default=None, help="Override dev-lead-service UDS socket path.")
    parser.add_argument("--no-uds", action="store_true", help="Always access SQLite directly without UDS.")
    args = parser.parse_args(argv)
    server = DevLeadMCPServer(home=args.home, socket_path=args.socket, prefer_uds=not args.no_uds)
    return serve_stdio(server)


__all__ = [
    "DevLeadMCPServer",
    "LEAD_CONTEXT_URI_TEMPLATE",
    "OVERVIEW_URI",
    "RESOURCE_TEMPLATES",
    "SERVER_NAME",
    "STATIC_RESOURCES",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "TOOLS",
    "main",
    "serve_stdio",
]


if __name__ == "__main__":
    raise SystemExit(main())
