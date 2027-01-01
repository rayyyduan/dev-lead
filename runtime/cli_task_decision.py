"""Task & decision CLI and MCP orchestration helpers (keeps cli_handlers & mcp_server slim).

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from core.decision_binding import open_bound_decision, resolve_bound_decision
from core.errors import ERROR_NOT_FOUND, KernelError
from core.schema import open_db
from core.store import (
    ACTIVE_TASK_STATES, archive_task, complete_task, compute_subtree_stats, create_task, delete_decision,
    delete_task, get_instance, get_task, get_task_breadcrumb, get_task_tree, get_task_tree_config,
    list_decisions, list_tasks, set_task_tree_config, update_decision, update_task,
)
from core.utils import parse_timestamp_ms
from core.verification import build_task_receipt, compute_workspace_revision
from .cli_views import compact_decisions_view, compact_tasks_view
from .mcp_tools import normalize_decision_options

__all__ = [
    "handle_decision_cli", "handle_task_cli", "mcp_decision_open",
    "mcp_decision_resolve", "mcp_task_capture", "mcp_task_complete", "mcp_task_update",
]


def _jparse(raw: str | None, default: Any) -> Any:
    return default if (raw is None or not str(raw).strip()) else json.loads(raw)


def _split_csv(items: list[str] | None) -> list[str]:
    return [p.strip() for raw in (items or []) for p in str(raw).replace("，", ",").split(",") if p.strip()]


def handle_task_cli(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    """Execute `task <create|update|complete|deliver|archive|delete|get|list|receipt|tree|config>` CLI subcommands."""
    conn = open_db(home)
    try:
        act = args.action
        tid = (getattr(args, "task_id", "") or getattr(args, "target_id", "") or "").strip()
        if act == "config":
            cfg = set_task_tree_config(
                conn,
                max_task_depth=getattr(args, "max_task_depth", None),
                max_direct_children=getattr(args, "max_direct_children", None),
                max_tree_nodes=getattr(args, "max_tree_nodes", None),
            )
            return {"ok": True, "config": cfg}
        if act == "tree":
            tree = get_task_tree(conn, tid, compact=not bool(getattr(args, "full", False)))
            return {"ok": tree is not None, "tree": tree, "breadcrumb": get_task_breadcrumb(conn, tid) if tree else []}
        if act == "list":
            raw_state = str(getattr(args, "state", None) or "").strip()
            roots_only = bool(getattr(args, "roots_only", False))
            parent_filter = getattr(args, "parent_id", None)
            if raw_state:
                tasks = list_tasks(conn, args.lead or None, state=raw_state, parent_id=parent_filter, roots_only=roots_only)
            elif getattr(args, "all", False):
                tasks = list_tasks(conn, args.lead or None, parent_id=parent_filter, roots_only=roots_only)
            else:
                tasks = list_tasks(conn, args.lead or None, state=ACTIVE_TASK_STATES, parent_id=parent_filter, roots_only=roots_only)
            stats_by_id = compute_subtree_stats(conn, [str(t["id"]) for t in tasks]) if tasks else {}
            if getattr(args, "full", False):
                full_tasks = [({**t, "child_stats": stats_by_id[t["id"]]} if t["id"] in stats_by_id else t) for t in tasks]
                return {"ok": True, "tasks": full_tasks}
            return {
                "ok": True,
                "tasks": compact_tasks_view(
                    tasks, include_lead=not bool((args.lead or "").strip()), stats_by_id=stats_by_id,
                ),
            }
        if act == "get":
            task = get_task(conn, tid)
            return {"ok": task is not None, "task": task}
        if act == "delete":
            return {"ok": True, "deleted": delete_task(conn, home, tid)}
        if act == "receipt":
            cur_rev = (args.revision or "").strip() or (compute_workspace_revision(args.cwd) if args.cwd else "")
            return build_task_receipt(conn, tid, current_revision=cur_rev)
        if act == "archive":
            task = archive_task(conn, home, tid, expected_version=getattr(args, "expected_version", None))
            return {"ok": task is not None, "task": task}
        if act in ("complete", "deliver"):
            cur_rev = (args.revision or "").strip() or (compute_workspace_revision(args.cwd) if args.cwd else "")
            task = complete_task(
                conn, home, tid,
                state=getattr(args, "state", None) or "done", state_note=getattr(args, "state_note", None),
                expected_version=getattr(args, "expected_version", None),
                current_revision=cur_rev, force=bool(args.force), cascade=bool(getattr(args, "cascade", False)),
                lease_epoch=args.lease_epoch,
            )
            out: dict[str, Any] = {"ok": task is not None, "task": task}
            if task and task.get("remainingLeases"):
                out["remainingLeases"], out["teardownWarning"] = task["remainingLeases"], task.get("teardownWarning", "")
            if task and task.get("cascadeCanceled"):
                out["cascadeCanceled"] = task["cascadeCanceled"]
            return out
        started_ms = parse_timestamp_ms(args.started_at) if args.started_at else None
        if act == "create":
            task = create_task(
                conn, home, args.lead, args.title, task_id=tid or None,
                parent_id=getattr(args, "parent_id", None), sort_order=getattr(args, "sort_order", None),
                code=args.code or "", short_title=args.short_title or "", state=getattr(args, "state", None),
                state_note=getattr(args, "state_note", None) or "",
                task_type=args.task_type or "general",
                revision=(args.revision or "").strip() or (compute_workspace_revision(args.cwd) if args.cwd else ""),
                ext_ref=args.ext_ref or None, agent_id=args.agent_id or "", model_tier=args.model_tier or "",
                summary_path=args.summary_path or "", depends_on=_split_csv(args.depends_on),
                started_at_ms=started_ms, allow_duplicate=bool(getattr(args, "allow_duplicate", False)),
            )
            out_create: dict[str, Any] = {"ok": True, "task": task}
            if task.get("deduped"):
                out_create["deduped"] = True
                out_create["dedupReason"] = task.get("dedupReason", "")
            if task.get("claimed"):
                out_create["claimed"] = True
            if task.get("splitWarning"):
                out_create["splitWarning"] = task["splitWarning"]
            return out_create
        fields = {k: v for k in ("code", "title", "short_title", "task_type", "revision", "agent_id", "model_tier", "summary_path", "ext_ref") if (v := getattr(args, k, None)) is not None}
        if args.depends_on is not None:
            fields["depends_on"] = _split_csv(args.depends_on)
        if started_ms is not None:
            fields["started_at_ms"] = started_ms
        if getattr(args, "parent_id", None) is not None:
            fields["parent_id"] = args.parent_id
        if getattr(args, "sort_order", None) is not None:
            fields["sort_order"] = args.sort_order
        task = update_task(
            conn, home, tid, state=getattr(args, "state", None),
            state_note=getattr(args, "state_note", None), expected_version=getattr(args, "expected_version", None),
            reopen=bool(getattr(args, "reopen", False)),
            reopen_ancestors=bool(getattr(args, "reopen_ancestors", False)),
            cascade=bool(getattr(args, "cascade", False)), lease_epoch=args.lease_epoch, **fields,
        )
        return {"ok": task is not None, "task": task}
    finally:
        conn.close()


def handle_decision_cli(home: Path, args: argparse.Namespace, resolve_opts_fn: Callable[..., Any]) -> dict[str, Any]:
    """Execute `decision <create|update|resolve|delete|list>` CLI subcommands."""
    conn = open_db(home)
    try:
        act = args.action
        if act == "list":
            decs = list_decisions(conn, args.lead or None, status=args.status or None)
            return {"ok": True, "decisions": decs if getattr(args, "full", False) else compact_decisions_view(decs, include_lead=not bool((args.lead or "").strip()))}
        if act == "delete":
            return {"ok": True, "deleted": delete_decision(conn, home, args.decision_id, lead_name=args.lead or None)}
        if act == "resolve":
            res = resolve_bound_decision(
                conn, home, args.decision_id, lead_name=args.lead or None,
                selected_option=args.option or "", note=args.note or "",
                expected_version=getattr(args, "expected_version", None),
            )
            return res if res is not None else {"ok": False, "decision": None}
        if act == "create":
            return open_bound_decision(
                conn, home, args.lead, args.title, task_id=getattr(args, "task_id", "") or "",
                decision_id=args.decision_id or None, body=args.body or "",
                issue_id=args.issue_id or "", issue_url=args.issue_url or "",
                options=resolve_opts_fn(args, default=[]), evidences=_jparse(args.evidences_json, []),
                since_ms=args.since_ms, replace_pending=bool(getattr(args, "replace_pending", True)),
                allow_freeform=bool(getattr(args, "allow_freeform", False)),
            )
        fields = {k: v for k in ("title", "body", "issue_id", "issue_url", "status") if (v := getattr(args, k, None)) is not None}
        if (options := resolve_opts_fn(args, default=None)) is not None:
            fields["options"] = options
        if args.evidences_json is not None:
            fields["evidences"] = _jparse(args.evidences_json, [])
        dec = update_decision(conn, home, args.decision_id, lead_name=args.lead or None, **fields)
        return {"ok": dec is not None, "decision": dec}
    finally:
        conn.close()


def mcp_task_capture(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    lead, title = str(args["lead"]).strip(), str(args["title"]).strip()
    task_type = str(args.get("task_type") or "general").strip()
    state = str(args["state"]).strip() if args.get("state") is not None else None
    state_note, short_title, code = str(args.get("state_note") or "").strip(), str(args.get("short_title") or "").strip(), str(args.get("code") or "").strip()
    ext_ref = str(args.get("ext_ref") or "").strip() or None
    agent_id, model_tier, summary_path = str(args.get("agent_id") or "").strip(), str(args.get("model_tier") or "").strip(), str(args.get("summary_path") or "").strip()
    cwd, started_at = str(args.get("cwd") or "").strip(), str(args.get("started_at") or "").strip()
    parent_id = str(args.get("parent_id") or "").strip() or None
    sort_order = int(args["sort_order"]) if args.get("sort_order") is not None else None
    allow_duplicate = bool(args.get("allow_duplicate", False))
    depends_on = [str(d).strip() for d in (args.get("depends_on") or []) if str(d).strip()]

    cli_args = ["task", "create", "--lead", lead, "--title", title, "--type", task_type]
    for flag, val in (("--parent-id", parent_id or ""), ("--code", code), ("--short-title", short_title), ("--state", state or ""), ("--state-note", state_note), ("--ext-ref", ext_ref or ""), ("--agent-id", agent_id), ("--model-tier", model_tier), ("--summary-path", summary_path), ("--cwd", cwd), ("--started-at", started_at)):
        if val:
            cli_args.extend([flag, val])
    if sort_order is not None:
        cli_args.extend(["--sort-order", str(sort_order)])
    if allow_duplicate:
        cli_args.append("--allow-duplicate")
    for dep in depends_on:
        cli_args.extend(["--depends-on", dep])

    def _local() -> dict[str, Any]:
        conn = open_db(server.home)
        try:
            if get_instance(conn, lead) is None:
                raise KernelError(ERROR_NOT_FOUND, f"Instance not found: {lead}")
            task = create_task(conn, server.home, lead, title, parent_id=parent_id, sort_order=sort_order, code=code, short_title=short_title, state=state, state_note=state_note, task_type=task_type, revision=compute_workspace_revision(cwd) if cwd else "", ext_ref=ext_ref, agent_id=agent_id, model_tier=model_tier, summary_path=summary_path, depends_on=depends_on, started_at_ms=parse_timestamp_ms(started_at) if started_at else None, allow_duplicate=allow_duplicate)
            out: dict[str, Any] = {"ok": True, "task": task}
            if task.get("deduped"):
                out["deduped"] = True
                out["dedupReason"] = task.get("dedupReason", "")
            if task.get("claimed"):
                out["claimed"] = True
            if task.get("splitWarning"):
                out["splitWarning"] = task["splitWarning"]
            return out
        finally:
            conn.close()

    return server._cli_via_uds_or_local(cli_args, _local)


def mcp_task_update(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    task_id = str(args["task_id"]).strip()
    cli_args, fields = ["task", "update", "--task-id", task_id], {}
    for key, flag in (("parent_id", "--parent-id"), ("code", "--code"), ("title", "--title"), ("short_title", "--short-title"), ("state", "--state"), ("state_note", "--state-note"), ("task_type", "--type"), ("revision", "--revision"), ("agent_id", "--agent-id"), ("model_tier", "--model-tier"), ("summary_path", "--summary-path"), ("ext_ref", "--ext-ref")):
        if key in args and args[key] is not None:
            fields[key] = args[key]
            cli_args.extend([flag, str(args[key])])
    if args.get("sort_order") is not None:
        fields["sort_order"] = int(args["sort_order"])
        cli_args.extend(["--sort-order", str(int(args["sort_order"]))])
    if args.get("depends_on") is not None:
        fields["depends_on"] = [str(d).strip() for d in args["depends_on"] if str(d).strip()]
        for dep in fields["depends_on"]:
            cli_args.extend(["--depends-on", dep])
    if args.get("expected_version") is not None:
        fields["expected_version"] = int(args["expected_version"])
        cli_args.extend(["--expected-version", str(int(args["expected_version"]))])
    if args.get("reopen"):
        fields["reopen"] = True
        cli_args.append("--reopen")
    if args.get("reopen_ancestors"):
        fields["reopen_ancestors"] = True
        cli_args.append("--reopen-ancestors")
    if args.get("cascade"):
        fields["cascade"] = True
        cli_args.append("--cascade")
    lease_epoch = args.get("lease_epoch")
    if lease_epoch is not None:
        cli_args.extend(["--lease-epoch", str(int(lease_epoch))])

    def _local() -> dict[str, Any]:
        conn = open_db(server.home)
        try:
            task = update_task(conn, server.home, task_id, lease_epoch=lease_epoch, **fields)
            if task is None:
                raise KernelError(ERROR_NOT_FOUND, f"Task not found: {task_id}")
            return {"ok": True, "task": task}
        finally:
            conn.close()

    res = server._cli_via_uds_or_local(cli_args, _local)
    if not res.get("ok") and res.get("task") is None:
        raise KernelError(ERROR_NOT_FOUND, f"Task not found: {task_id}")
    return res


def mcp_task_complete(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    task_id = str(args["task_id"]).strip()
    state = str(args.get("state") or "done").strip()
    state_note = str(args["state_note"]).strip() if args.get("state_note") is not None else None
    expected_version = int(args["expected_version"]) if args.get("expected_version") is not None else None
    cwd, revision, force, cascade, lease_epoch = (
        str(args.get("cwd") or "").strip(), str(args.get("revision") or "").strip(),
        bool(args.get("force", False)), bool(args.get("cascade", False)), args.get("lease_epoch"),
    )

    cli_args = ["task", "complete", "--task-id", task_id, "--state", state]
    for flag, val in (("--cwd", cwd), ("--revision", revision)):
        if val:
            cli_args.extend([flag, val])
    if state_note is not None:
        cli_args.extend(["--state-note", state_note])
    if expected_version is not None:
        cli_args.extend(["--expected-version", str(expected_version)])
    if force:
        cli_args.append("--force")
    if cascade:
        cli_args.append("--cascade")
    if lease_epoch is not None:
        cli_args.extend(["--lease-epoch", str(int(lease_epoch))])

    uds_res = server._call_uds({"op": "cli", "args": cli_args})
    if uds_res is not None:
        if not uds_res.get("ok") and uds_res.get("task") is None:
            raise KernelError(ERROR_NOT_FOUND, f"Task not found: {task_id}")
        rec_args = ["task", "receipt", "--task-id", task_id, *(["--cwd", cwd] if cwd else []), *(["--revision", revision] if revision else [])]
        receipt = server._cli_via_uds_or_local(rec_args, lambda: server._build_local_receipt(task_id, cwd, revision))
        out: dict[str, Any] = {"ok": True, "task": uds_res.get("task"), "receipt": receipt}
        if uds_res.get("cascadeCanceled"):
            out["cascadeCanceled"] = uds_res["cascadeCanceled"]
        if receipt.get("remainingLeases"):
            out["remainingLeases"], out["teardownWarning"] = receipt["remainingLeases"], receipt.get("teardownWarning", "")
        return out

    conn = open_db(server.home)
    try:
        cur_rev = revision or (compute_workspace_revision(cwd) if cwd else "")
        task = complete_task(conn, server.home, task_id, state=state, state_note=state_note, expected_version=expected_version, current_revision=cur_rev, force=force, cascade=cascade, lease_epoch=lease_epoch)
        if task is None:
            raise KernelError(ERROR_NOT_FOUND, f"Task not found: {task_id}")
        receipt = build_task_receipt(conn, task_id, current_revision=cur_rev)
        out = {"ok": True, "task": task, "receipt": receipt}
        if task.get("cascadeCanceled"):
            out["cascadeCanceled"] = task["cascadeCanceled"]
        if receipt.get("remainingLeases"):
            out["remainingLeases"], out["teardownWarning"] = receipt["remainingLeases"], receipt.get("teardownWarning", "")
        return out
    finally:
        conn.close()


def mcp_decision_open(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    lead, title, task_id = str(args["lead"]).strip(), str(args["title"]).strip(), str(args.get("task_id") or "").strip()
    body, decision_id = str(args.get("body") or ""), str(args.get("decision_id") or "").strip() or None
    issue_id, issue_url = str(args.get("issue_id") or "").strip(), str(args.get("issue_url") or "").strip()
    options, evidences = normalize_decision_options(args.get("options")), list(args.get("evidences") or [])
    replace_pending, allow_freeform = bool(args.get("replace_pending", True)), bool(args.get("allow_freeform", False))

    cli_args = ["decision", "create", "--lead", lead, "--title", title]
    for flag, val in (("--task-id", task_id), ("--decision-id", decision_id or ""), ("--body", body), ("--issue-id", issue_id), ("--issue-url", issue_url)):
        if val:
            cli_args.extend([flag, val])
    if options:
        cli_args.extend(["--options-json", json.dumps(options, ensure_ascii=False)])
    if evidences:
        cli_args.extend(["--evidences-json", json.dumps(evidences, ensure_ascii=False)])
    if not replace_pending:
        cli_args.append("--no-replace-pending")
    if allow_freeform:
        cli_args.append("--allow-freeform")

    def _local() -> dict[str, Any]:
        conn = open_db(server.home)
        try:
            if get_instance(conn, lead) is None:
                raise KernelError(ERROR_NOT_FOUND, f"Instance not found: {lead}")
            return open_bound_decision(conn, server.home, lead, title, task_id=task_id, decision_id=decision_id, body=body, issue_id=issue_id, issue_url=issue_url, options=options, evidences=evidences, replace_pending=replace_pending, allow_freeform=allow_freeform)
        finally:
            conn.close()

    res = server._cli_via_uds_or_local(cli_args, _local)
    dec, warnings = res.get("decision") or {}, list(res.get("lintWarnings") or [])
    out: dict[str, Any] = {
        "ok": True, "action": res.get("action", "created"), "decision_id": dec.get("decision_id", ""),
        "key": dec.get("key", ""), "version": int(dec.get("version") or 1), "task_id": dec.get("task_id", ""),
        "lintWarnings": warnings, "lint_warnings": warnings, "decision": dec,
    }
    if "supersededVersion" in res:
        out["supersededVersion"] = res["supersededVersion"]
    if res.get("task") is not None:
        out["task"] = res["task"]
    return out


def mcp_decision_resolve(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    dec_id, lead = str(args["decision_id"]).strip(), str(args.get("lead") or "").strip()
    option, note = str(args.get("option") or "").strip(), str(args.get("note") or "").strip()
    expected_version = int(args["expected_version"]) if args.get("expected_version") is not None else None
    cli_args = ["decision", "resolve", "--decision-id", dec_id, *(["--lead", lead] if lead else []), *(["--option", option] if option else []), *(["--note", note] if note else []), *(["--expected-version", str(expected_version)] if expected_version is not None else [])]

    def _local() -> dict[str, Any]:
        conn = open_db(server.home)
        try:
            res = resolve_bound_decision(conn, server.home, dec_id, lead_name=lead or None, selected_option=option, note=note, expected_version=expected_version)
            if res is None:
                raise KernelError(ERROR_NOT_FOUND, f"Decision not found: {dec_id}")
            return res
        finally:
            conn.close()

    res = server._cli_via_uds_or_local(cli_args, _local)
    if not res.get("ok") and res.get("decision") is None:
        raise KernelError(ERROR_NOT_FOUND, f"Decision not found: {dec_id}")
    return res
