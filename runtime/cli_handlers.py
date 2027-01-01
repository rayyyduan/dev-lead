"""CLI subcommand execution handlers for the Layer 1 SQLite WAL kernel."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from core.gate import evaluate_pre_tool_use
from .cli_views import compact_decisions_view, compact_tasks_view
from .router import intake
from core.schema import open_db
from .snapshots import build_decisions_snapshot, build_overview_snapshot
from core.store import (
    ack_delivery, acquire_lease, append_event, archive_task, bind_session, claim_deliveries,
    claim_owner, clear_pending_ack, complete_task, create_decision, create_task,
    delete_decision, delete_instance, delete_task, drain_inbox, enqueue_inbox,
    finish_delivery, get_decision, get_instance, get_owner, get_task, list_decisions,
    list_deliveries, list_events, list_instances, list_leases, list_tasks,
    mark_session_renamed, release_lease, renew_lease, resolve_decision,
    retry_expired_deliveries, set_pending_ack, snooze_decision, submit_decision_delivery,
    undo_decision_delivery, unsnooze_decision, update_decision, update_task,
    upsert_instance, verify_lease,
)
from core.utils import DEFAULT_HARNESS, DEFAULT_UNDO_WINDOW_MS, format_decision_message, parse_timestamp_ms
from core.verification import build_task_receipt, compute_workspace_revision, run_and_record_evidence


def _jparse(raw: str | None, default: Any) -> Any:
    if raw is None or not str(raw).strip():
        return default
    return json.loads(raw)


def _split_csv(items: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in items or []:
        for part in str(raw).replace("，", ",").split(","):
            if part.strip():
                out.append(part.strip())
    return out


def _cmd_decision_submit(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        ref = args.key or args.decision_id or ""
        lead = (args.lead or "").strip()
        if not lead and "::" in ref:
            lead = ref.split("::", 1)[0].strip()
        dec = get_decision(conn, ref, lead_name=lead or None)
        dec_id = dec["decision_id"] if dec else (args.decision_id or (ref.split("::", 1)[1] if "::" in ref else ""))
        lead_name = dec["lead_name"] if dec else lead
        title = args.title or (dec["title"] if dec else "")
        msg = (args.message or "").strip() or format_decision_message(dec_id, title, args.option or "", args.note or "")
        if not msg:
            raise ValueError("Decision message, option, or note must not be empty")
        owner_info = get_owner(conn, lead_name) if lead_name else None
        owner_sid = args.owner or (owner_info["owner_session"] if owner_info else "")
        harness = args.harness or (owner_info["owner_harness"] if owner_info else DEFAULT_HARNESS)
        delivery = args.delivery or ("inbox_queued" if args.enqueue_inbox else "direct")
        want_inbox = bool(args.enqueue_inbox or delivery == "inbox_queued")

        if dec is not None:
            res = submit_decision_delivery(
                conn,
                home,
                dec["id"],
                option_id=args.option or "",
                note=args.note or "",
                request_id=getattr(args, "request_id", "") or None,
                expected_version=getattr(args, "expected_version", None),
                undo_window_ms=int(getattr(args, "undo_window_ms", DEFAULT_UNDO_WINDOW_MS)),
                delivery=delivery,
                owner=owner_sid,
                harness=harness,
                message=msg,
                enqueue_inbox_compat=want_inbox,
                resolve=bool(args.resolve),
            )
            del_rec = res["delivery"]
            dec_rec = res["decision"] or dec
            return {
                "ok": True,
                "idempotent": bool(res.get("idempotent")),
                "leadName": lead_name or None,
                "decisionId": dec_id or None,
                "key": f"{lead_name}::{dec_id}" if (lead_name and dec_id) else (ref or None),
                "message": res.get("message") or msg,
                "delivery": delivery,
                "deliveryId": del_rec["delivery_id"],
                "requestId": del_rec["request_id"],
                "version": int(dec_rec.get("version") or 1),
                "deliveryState": del_rec["state"],
                "undoUntilMs": int(del_rec.get("undo_until_ms") or 0),
                "inboxId": res.get("inbox_id"),
            }

        inbox_id = None
        if want_inbox and lead_name:
            item = enqueue_inbox(
                conn, home, lead_name, msg, source="panel", title=title, decision_id=dec_id,
                meta={"selectedOption": args.option or "", "note": args.note or "", "delivery": delivery},
            )
            inbox_id = item["id"]
        if lead_name:
            append_event(
                conn, home, lead_name, "decision_sent",
                {
                    "decisionId": dec_id or None, "title": title, "selectedOption": args.option or "",
                    "note": args.note or "", "conversationId": owner_sid, "harness": harness, "delivery": delivery,
                },
            )
        return {
            "ok": True, "leadName": lead_name or None, "decisionId": dec_id or None,
            "key": f"{lead_name}::{dec_id}" if (lead_name and dec_id) else (ref or None),
            "message": msg, "delivery": delivery, "inboxId": inbox_id,
        }
    finally:
        conn.close()


def _cmd_decision_undo(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        ref = args.key or args.decision_id or ""
        res = undo_decision_delivery(
            conn,
            home,
            delivery_id=args.delivery_id or "",
            decision_ref=ref,
            lead_name=args.lead or None,
            reason=args.reason or "",
        )
        return {
            "ok": True,
            "alreadyUndone": bool(res.get("alreadyUndone")),
            "delivery": res["delivery"],
            "decision": res["decision"],
        }
    finally:
        conn.close()


def _cmd_delivery(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        act = args.action
        if act == "list":
            items = list_deliveries(
                conn,
                lead_name=args.lead or None,
                state=args.state if args.state and args.state != "applied" else None,
                limit=args.limit,
            )
            return {"ok": True, "deliveries": items}
        if act == "claim":
            items = claim_deliveries(
                conn, home, args.lead, claimed_by=args.session_id or "cli", ttl_ms=args.ttl_ms, limit=args.limit,
            )
            return {"ok": True, "count": len(items), "deliveries": items}
        if act == "ack":
            item = ack_delivery(conn, home, args.delivery_id, claimed_by=args.session_id or None)
            return {"ok": True, "delivery": item}
        if act == "finish":
            item = finish_delivery(
                conn, home, args.delivery_id, state=args.state or "applied", error=args.error or "", resolve=bool(args.resolve),
            )
            return {"ok": True, "delivery": item}
        requeued = retry_expired_deliveries(conn, home, lead_name=args.lead or None)
        return {"ok": True, "requeuedCount": len(requeued), "deliveries": requeued}
    finally:
        conn.close()


def _cmd_run(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    raw_cmd = list(args.cmd or [])
    if raw_cmd and raw_cmd[0] == "--":
        raw_cmd = raw_cmd[1:]
    conn = open_db(home)
    try:
        return run_and_record_evidence(
            conn,
            home,
            lead_name=args.lead,
            command=raw_cmd,
            task_id=args.task_id or "",
            run_id=args.run_id or "",
            kind=args.kind or "check",
            cwd=args.cwd or None,
            timeout_sec=args.timeout,
        )
    finally:
        conn.close()


def _cmd_lease(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        act = args.action
        if act == "list":
            items = list_leases(
                conn,
                resource_type=args.resource_type,
                owner_lead=args.owner_lead or None,
                active_only=not bool(args.all),
            )
            return {"ok": True, "leases": items}
        if not args.resource_type or not args.resource_id:
            raise ValueError("--resource-type and --resource-id are required")
        if act == "acquire":
            lease = acquire_lease(
                conn, home, args.resource_type, args.resource_id,
                owner_host=args.owner_host, owner_session=args.owner_session, owner_lead=args.owner_lead,
                ttl_ms=args.ttl_ms, expected_epoch=args.expected_epoch, force=bool(args.force),
            )
            return {"ok": True, "lease": lease}
        if act == "renew":
            if args.epoch is None:
                raise ValueError("--epoch is required for lease renew")
            lease = renew_lease(
                conn, home, args.resource_type, args.resource_id,
                epoch=args.epoch, owner_session=args.owner_session or None,
                owner_host=args.owner_host or None, ttl_ms=args.ttl_ms,
            )
            return {"ok": True, "lease": lease}
        if act == "verify":
            if args.epoch is None:
                raise ValueError("--epoch is required for lease verify")
            lease = verify_lease(
                conn, args.resource_type, args.resource_id,
                epoch=args.epoch, owner_session=args.owner_session or None, owner_host=args.owner_host or None,
            )
            return {"ok": True, "lease": lease}
        released = release_lease(
            conn, home, args.resource_type, args.resource_id,
            epoch=args.epoch, owner_session=args.owner_session or None, force=bool(args.force),
        )
        return {"ok": True, "released": released}
    finally:
        conn.close()


def _cmd_decision_snooze(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        ref = args.key or args.decision_id or ""
        if args.unsnooze:
            restored = unsnooze_decision(conn, home, ref or None, lead_name=args.lead or None, all_items=args.all)
            return {"ok": True, "restoredCount": restored}
        updated = snooze_decision(conn, home, ref, lead_name=args.lead or None, duration=args.duration, until_ms=args.until_ms)
        if updated is None:
            raise FileNotFoundError(f"Decision not found: {ref}")
        append_event(
            conn, home, updated["lead_name"], "decision_snoozed",
            {"key": updated["key"], "decisionId": updated["decision_id"], "duration": args.duration or "custom", "untilMs": updated["snoozed_until_ms"]},
        )
        return {"ok": True, "key": updated["key"], "untilMs": updated["snoozed_until_ms"]}
    finally:
        conn.close()


def _cmd_pending_ack_clear(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        ref = args.key or args.decision_id or ""
        cleared = clear_pending_ack(conn, home, ref or None, lead_name=args.lead or None, all_items=args.all)
        target_lead = (args.lead or (ref.split("::", 1)[0] if "::" in ref else "")).strip()
        if cleared > 0 and target_lead:
            append_event(
                conn, home, target_lead, "ack_cleared",
                {"key": ref or None, "all": bool(args.all), "clearedCount": cleared},
            )
        return {"ok": True, "clearedCount": cleared}
    finally:
        conn.close()


def _cmd_instance(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        act = args.action
        if act == "list":
            return {"ok": True, "instances": list_instances(conn)}
        if act == "get":
            inst = get_instance(conn, args.name)
            return {"ok": inst is not None, "instance": inst}
        if act == "delete":
            return {"ok": True, "deleted": delete_instance(conn, home, args.name)}
        if act == "claim-owner":
            return {"ok": True, "owner": claim_owner(conn, home, args.name, args.session_id, harness=args.harness, cwd=args.cwd or "")}
        if act == "get-owner":
            owner = get_owner(conn, args.name)
            return {"ok": owner is not None, "owner": owner}
        if act == "bind-session":
            return {"ok": True, "binding": bind_session(conn, home, args.session_id, args.name, harness=args.harness)}
        if act == "mark-renamed":
            res = mark_session_renamed(conn, home, args.session_id, args.name, harness=args.harness)
            return {"ok": res is not None, "binding": res}
        rules_arg = getattr(args, "rules", None)
        rules_file = getattr(args, "rules_file", None)
        if rules_arg is not None and rules_file is not None:
            raise ValueError("--rules and --rules-file are mutually exclusive")
        rules_md: str | None = None
        if rules_arg is not None:
            rules_md = rules_arg
        elif rules_file is not None:
            if rules_file == "-":
                import sys
                rules_md = sys.stdin.read()
            else:
                rules_md = Path(rules_file).expanduser().read_text(encoding="utf-8")
        replace_kd = bool(getattr(args, "replace_key_decisions", False))
        add_kd_args = getattr(args, "add_key_decision", None)
        kd_args = getattr(args, "key_decision", None)
        if replace_kd and add_kd_args is not None:
            raise ValueError("--add-key-decision and --replace-key-decisions are mutually exclusive")
        key_decisions_param: list[str] | None = None
        add_key_decisions_param: list[str] | None = None
        if replace_kd:
            key_decisions_param = list(kd_args) if kd_args is not None else []
        elif add_kd_args is not None or kd_args is not None:
            add_key_decisions_param = [*(add_kd_args or []), *(kd_args or [])]
        inst = upsert_instance(
            conn, home, args.name, role=args.role, scope=args.scope,
            repos=_split_csv(args.repo) if args.repo is not None else None,
            keywords=_split_csv(args.keyword) if args.keyword is not None else None,
            header=args.header, workspace=args.workspace,
            monitors=args.monitor if args.monitor is not None else None,
            key_decisions=key_decisions_param,
            add_key_decisions=add_key_decisions_param,
            rules_md=rules_md,
        )
        return {"ok": True, "instance": inst}
    finally:
        conn.close()


def _cmd_task(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        act = args.action
        if act == "list":
            eff_status = (args.status or "").strip() or (None if getattr(args, "all", False) else "active")
            tasks = list_tasks(conn, args.lead or None, status=eff_status)
            return {"ok": True, "tasks": tasks if getattr(args, "full", False) else compact_tasks_view(tasks, include_lead=not bool((args.lead or "").strip()))}
        if act == "get":
            task = get_task(conn, args.task_id)
            return {"ok": task is not None, "task": task}
        if act == "delete":
            return {"ok": True, "deleted": delete_task(conn, home, args.task_id)}
        if act == "receipt":
            cur_rev = (args.revision or "").strip() or (compute_workspace_revision(args.cwd) if args.cwd else "")
            return build_task_receipt(conn, args.task_id, current_revision=cur_rev)
        if act == "archive":
            task = archive_task(conn, home, args.task_id)
            return {"ok": task is not None, "task": task}
        if act in ("complete", "deliver"):
            cur_rev = (args.revision or "").strip() or (compute_workspace_revision(args.cwd) if args.cwd else "")
            task = complete_task(
                conn, home, args.task_id, status=args.status or "done",
                current_revision=cur_rev, force=bool(args.force), lease_epoch=args.lease_epoch,
            )
            out: dict[str, Any] = {"ok": task is not None, "task": task}
            if task and task.get("remainingLeases"):
                out["remainingLeases"] = task["remainingLeases"]
                out["teardownWarning"] = task.get("teardownWarning", "")
            return out
        started_ms = parse_timestamp_ms(args.started_at) if args.started_at else None
        if act == "create":
            task = create_task(
                conn, home, args.lead, args.title, task_id=args.task_id or None, code=args.code or "",
                short_title=args.short_title or "",
                task_type=args.task_type or "general", lifecycle_state=args.lifecycle_state,
                revision=(args.revision or "").strip() or (compute_workspace_revision(args.cwd) if args.cwd else ""),
                ext_ref=args.ext_ref or None, agent_id=args.agent_id or "", model_tier=args.model_tier or "",
                summary_path=args.summary_path or "", depends_on=_split_csv(args.depends_on),
                sublines=args.subline or [], queued=bool(args.queued), started_at_ms=started_ms,
            )
            return {"ok": True, "task": task}
        fields: dict[str, Any] = {}
        for k in ("code", "title", "short_title", "status", "task_type", "lifecycle_state", "revision", "agent_id", "model_tier", "summary_path", "ext_ref"):
            v = getattr(args, k, None)
            if v is not None:
                fields[k] = v
        if args.depends_on is not None:
            fields["depends_on"] = _split_csv(args.depends_on)
        if args.subline is not None:
            fields["sublines"] = args.subline
        if args.queued is not None:
            fields["queued"] = bool(args.queued)
        if started_ms is not None:
            fields["started_at_ms"] = started_ms
        task = update_task(conn, home, args.task_id, lease_epoch=args.lease_epoch, **fields)
        return {"ok": task is not None, "task": task}
    finally:
        conn.close()


_OPT_KEY_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9_-]{0,15})\s*(\*|[（(]\s*(?:推荐|recommended)\s*[)）])?\s*[:：](?!//)\s*(.*)$",
    re.IGNORECASE,
)
_OPT_REC_PREFIX_RE = re.compile(r"^(?:[（(]\s*(?:推荐|recommended)\s*[)）]\s*)+", re.IGNORECASE)
_OPT_REC_SUFFIX_RE = re.compile(r"(?:\s*[（(]\s*(?:推荐|recommended)\s*[)）])+$", re.IGNORECASE)


def _next_opt_key(used_keys: set[str]) -> str:
    idx = 0
    while True:
        candidate = chr(ord("A") + idx) if idx < 26 else f"OPT{idx + 1}"
        if candidate not in used_keys:
            used_keys.add(candidate)
            return candidate
        idx += 1


def parse_decision_opts(raw_opts: list[str]) -> list[dict[str, Any]]:
    """Parse `--opt` shorthand items (`KEY*: label | detail`) into option dicts."""
    staged: list[tuple[str | None, bool, str, str]] = []
    used_keys: set[str] = set()
    for raw in raw_opts:
        text = str(raw or "").strip()
        if not text:
            raise ValueError("--opt value must not be empty")
        head, sep, tail = text.partition("|")
        head = head.strip()
        detail = tail.strip() if sep else ""
        key: str | None = None
        recommended = False
        match = _OPT_KEY_RE.match(head)
        if match:
            key = match.group(1)
            used_keys.add(key)
            recommended = bool(match.group(2))
            label_part = match.group(3).strip()
        else:
            label_part = head
        if label_part.startswith("*"):
            recommended = True
            label_part = label_part[1:].strip()
        while True:
            next_label = _OPT_REC_PREFIX_RE.sub("", label_part).strip()
            if next_label != label_part:
                recommended = True
                label_part = next_label
                continue
            next_label = _OPT_REC_SUFFIX_RE.sub("", label_part).strip()
            if next_label != label_part:
                recommended = True
                label_part = next_label
                continue
            break
        if not label_part:
            raise ValueError(f"Invalid --opt {raw!r}: option label must not be empty")
        staged.append((key, recommended, label_part, detail))
    return [
        {"key": k or _next_opt_key(used_keys), "label": lbl, "detail": det, "recommended": rec}
        for k, rec, lbl, det in staged
    ]


def _resolve_decision_options(args: argparse.Namespace, *, default: Any) -> Any:
    raw_opts = getattr(args, "opt", None)
    options_json = getattr(args, "options_json", None)
    if raw_opts is not None and options_json is not None:
        raise ValueError("--opt and --options-json are mutually exclusive")
    if raw_opts is not None:
        return parse_decision_opts(raw_opts)
    if options_json is not None:
        return _jparse(options_json, [])
    return default


def _cmd_decision(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        act = args.action
        if act == "list":
            decs = list_decisions(conn, args.lead or None, status=args.status or None)
            return {"ok": True, "decisions": decs if getattr(args, "full", False) else compact_decisions_view(decs, include_lead=not bool((args.lead or "").strip()))}
        if act == "delete":
            return {"ok": True, "deleted": delete_decision(conn, home, args.decision_id, lead_name=args.lead or None)}
        if act == "resolve":
            dec = resolve_decision(conn, home, args.decision_id, lead_name=args.lead or None, selected_option=args.option or "", note=args.note or "")
            return {"ok": dec is not None, "decision": dec}
        if act == "create":
            options = _resolve_decision_options(args, default=[])
            dec = create_decision(
                conn, home, args.lead, args.title, decision_id=args.decision_id or None,
                body=args.body or "", issue_id=args.issue_id or "", issue_url=args.issue_url or "",
                options=options, evidences=_jparse(args.evidences_json, []),
                since_ms=args.since_ms,
            )
            return {"ok": True, "decision": dec}
        fields: dict[str, Any] = {}
        for k in ("title", "body", "issue_id", "issue_url", "status"):
            v = getattr(args, k, None)
            if v is not None:
                fields[k] = v
        options = _resolve_decision_options(args, default=None)
        if options is not None:
            fields["options"] = options
        if args.evidences_json is not None:
            fields["evidences"] = _jparse(args.evidences_json, [])
        dec = update_decision(conn, home, args.decision_id, lead_name=args.lead or None, **fields)
        return {"ok": dec is not None, "decision": dec}
    finally:
        conn.close()


def _cmd_events(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        if args.action == "append":
            ev = append_event(conn, home, args.lead, args.event_type, _jparse(args.payload_json, {}), ts_ms=args.ts_ms)
            return {"ok": True, "event": ev}
        return {"ok": True, "events": list_events(conn, args.lead or None, limit=args.limit)}
    finally:
        conn.close()


def _cmd_service(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    from .service import query_service_status, serve_forever, stop_service

    if args.action == "status":
        return query_service_status(home, socket_path=args.socket)
    if args.action == "stop":
        return stop_service(home, socket_path=args.socket)
    serve_forever(home, socket_path=args.socket)
    return {"ok": True, "stopped": True}


def _cmd_context(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    from core.context_builder import build_recovery_context

    conn = open_db(home)
    try:
        return build_recovery_context(
            conn,
            home,
            lead_name=args.lead,
            session_id=args.session_id or "",
            cwd=args.cwd or "",
            purpose=args.purpose or "recovery",
            token_budget=args.budget,
            query=getattr(args, "query", "") or "",
            memory_budget=int(getattr(args, "memory_budget", 500)),
        )
    finally:
        conn.close()


def _cmd_policy(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    from core.policy import evaluate_policy
    from core.utils import db_path_for

    conn = open_db(home) if db_path_for(home).is_file() else None
    try:
        return evaluate_policy(
            conn,
            home,
            action=args.policy_action,
            project_id=args.project_id or "",
            lead_name=args.lead or "",
            host_id=args.host_id or "",
            resource_id=args.resource_id or "",
            tool_name=args.tool_name or "",
            command=args.command or "",
            target_paths=tuple(args.target_path or ()),
            session_id=args.session_id or "",
            cwd=args.cwd or "",
        )
    finally:
        if conn is not None:
            conn.close()


def _cmd_doctor(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    from .context_bill import build_context_bill
    from .plugins.doctor import doctor_plugins
    from .service import query_service_status
    from core.utils import (
        KERNEL_VERSION, MIN_READER_SCHEMA_VERSION, SCHEMA_VERSION,
        collect_harness_specs, db_path_for, now_ms,
    )

    plugin_report = doctor_plugins(home)
    svc_status = query_service_status(home, socket_path=getattr(args, "socket", None))
    context_bill = build_context_bill(home)

    install_meta: dict[str, Any] = {}
    meta_path = home / ".install-meta.json"
    if meta_path.is_file():
        try:
            parsed = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                install_meta = parsed
        except (OSError, json.JSONDecodeError):
            install_meta = {}

    db_path = db_path_for(home)
    conn = open_db(home)
    try:
        harnesses: dict[str, dict[str, Any]] = {}
        for hid, meta in collect_harness_specs(home=home, conn=conn).items():
            caps = meta.get("capabilities")
            if isinstance(caps, dict):
                harnesses[hid] = dict(caps)
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0] or "").lower()
        db_user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        min_row = conn.execute("SELECT value FROM meta_kv WHERE key = 'min_reader_schema_version'").fetchone()
        min_reader = int(min_row["value"]) if min_row else MIN_READER_SCHEMA_VERSION
        inst_cnt = int(conn.execute("SELECT COUNT(*) FROM instances").fetchone()[0])
        active_tasks = int(conn.execute("SELECT COUNT(*) FROM tasks WHERE status = 'active'").fetchone()[0])
        pending_dec = int(conn.execute("SELECT COUNT(*) FROM decisions WHERE status = 'pending'").fetchone()[0])
        active_leases = int(conn.execute("SELECT COUNT(*) FROM leases WHERE expires_at_ms > ?", (now_ms(),)).fetchone()[0])
        try:
            active_memories = int(conn.execute("SELECT COUNT(*) FROM memories WHERE status = 'active'").fetchone()[0])
        except Exception:
            active_memories = 0
        from .message_center.rpc import build_comm_doctor_status
        comm_status = build_comm_doctor_status(home, svc_status=svc_status, conn=conn)
    finally:
        conn.close()

    db_healthy = journal_mode == "wal" and db_user_ver >= SCHEMA_VERSION
    overall_healthy = bool(plugin_report.get("healthy")) and db_healthy and bool(harnesses)
    svc_label = f"运行中 ({svc_status.get('latencyMs')}ms)" if svc_status.get("running") else "未启动（Hook 将自动回退 Python）"
    bridge_name = str(comm_status.get("httpBridgeFilename") or "channel-bridge")
    bridge_label = "已发布" if comm_status.get("httpBridgePublished") else "未发布"
    summary = (
        f"系统体检{'健康' if overall_healthy else '存在异常'}："
        f"SQLite WAL v{db_user_ver}（{inst_cnt} 实例 / {active_tasks} 活跃任务 / {pending_dec} 待拍板 / {active_leases} 活跃租约 / {active_memories} 长期记忆），"
        f"UDS 服务{svc_label}，"
        f"通信中心（{comm_status['onlineRuntimes']} 在线 runtime / {comm_status['channels']} 通道 / {comm_status['bindings']} 绑定 / "
        f"{comm_status['pendingDeliveries']} 待投递 / {comm_status['unknownDeliveries']} unknown / {bridge_name} {bridge_label}），"
        f"已识别 {len(harnesses)} 端能力台账，{context_bill['summary']}，{plugin_report.get('summary', '')}"
    )
    return {
        "ok": True,
        "healthy": overall_healthy,
        "summary": summary,
        "harnesses": harnesses,
        "contextBill": context_bill,
        "database": {
            "path": str(db_path),
            "exists": db_path.is_file(),
            "healthy": db_healthy,
            "journalMode": journal_mode,
            "kernelVersion": KERNEL_VERSION,
            "schemaVersion": SCHEMA_VERSION,
            "dbUserVersion": db_user_ver,
            "minReaderSchemaVersion": min_reader,
            "counts": {
                "instances": inst_cnt,
                "activeTasks": active_tasks,
                "pendingDecisions": pending_dec,
                "activeLeases": active_leases,
                "activeMemories": active_memories,
            },
        },
        "service": {
            **svc_status,
            "nativeHook": bool(install_meta.get("nativeHook", False)),
            "nativeHookBin": str(install_meta.get("nativeHookBin") or ""),
        },
        "comm": comm_status,
        "plugins": plugin_report,
    }


def dispatch_cli_command(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    cmd = args.subcmd
    if cmd == "decisions-snapshot":
        return build_decisions_snapshot(
            home, conversation_id=args.conversation_id, scope_param=args.scope, lead_param=args.lead,
            include_snoozed=args.include_snoozed, include_in_flight=args.include_in_flight,
            panel_url=args.panel_url, now_ms_val=args.now_ms,
        )
    if cmd == "overview-snapshot":
        return build_overview_snapshot(
            home, conversation_id=args.conversation_id, scope_param=args.scope,
            lead_param=args.lead, now_ms_val=args.now_ms,
        )
    if cmd == "decision-submit":
        return _cmd_decision_submit(home, args)
    if cmd == "decision-undo":
        return _cmd_decision_undo(home, args)
    if cmd == "delivery":
        return _cmd_delivery(home, args)
    if cmd == "run":
        return _cmd_run(home, args)
    if cmd == "lease":
        return _cmd_lease(home, args)
    if cmd == "decision-snooze":
        return _cmd_decision_snooze(home, args)
    if cmd == "pending-ack-clear":
        return _cmd_pending_ack_clear(home, args)
    if cmd == "instance":
        return _cmd_instance(home, args)
    if cmd == "task":
        return _cmd_task(home, args)
    if cmd == "decision":
        return _cmd_decision(home, args)
    if cmd == "intake":
        return intake(
            home, args.ext_ref, args.title, target_lead=args.target_lead, body=args.body,
            source=args.source, meta=_jparse(args.meta_json, None), cwd=args.cwd, code=args.code,
        )
    if cmd in ("dispatch", "handoff"):
        from .message_center.task_dispatch import handle_task_dispatch_cli
        return handle_task_dispatch_cli(home, args)
    if cmd == "inbox-drain":
        conn = open_db(home)
        try:
            items = drain_inbox(conn, home, args.lead)
        finally:
            conn.close()
        return {"ok": True, "lead": args.lead, "count": len(items), "items": items}
    if cmd == "events":
        return _cmd_events(home, args)
    if cmd == "gate":
        if args.tool_input_json is not None:
            tool_input = _jparse(args.tool_input_json, {})
        else:
            import sys
            raw_stdin = "" if sys.stdin.isatty() else sys.stdin.read()
            tool_input = _jparse(raw_stdin, {}) if raw_stdin.strip() else {}
        return evaluate_pre_tool_use(home, args.session_id, args.harness, args.tool_name, tool_input)
    if cmd == "service":
        return _cmd_service(home, args)
    if cmd == "context":
        return _cmd_context(home, args)
    if cmd == "policy":
        return _cmd_policy(home, args)
    if cmd == "doctor":
        return _cmd_doctor(home, args)
    if cmd == "memory":
        from .cli_memory_handlers import handle_memory_command
        return handle_memory_command(home, args)
    if cmd == "plugin":
        from .cli_plugin_handlers import handle_plugin_command
        return handle_plugin_command(home, args)
    if cmd == "session":
        from .cli_session_handlers import handle_session_command
        return handle_session_command(home, args)
    if cmd == "sync":
        from .cli_sync_handlers import handle_sync_command
        return handle_sync_command(home, args)
    if cmd == "transcript":
        from .cli_recall_handlers import handle_recall_command
        return handle_recall_command(home, args)
    if cmd == "comm":
        from .message_center.comm_shortcuts import handle_comm_cli_entry
        return handle_comm_cli_entry(home, args)
    raise ValueError(f"Unknown subcommand: {cmd}")
