"""Pure read-only JSON snapshot builders 100% compatible with v0.4.0 panel frontend.

Builds `/api/decisions` (`build_decisions_snapshot`) and `/api/overview`
(`build_overview_snapshot`) directly from `dev-lead.db` + disk `reports/*.summary.md`.
NEVER writes to DB or disk during reads.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from core.schema import open_db
from core.store import TERMINAL_TASK_STATES, compute_subtree_stats, get_session_binding, list_decisions, list_events, list_instances, list_tasks
from core.task_titles import build_unified_instance_tasks, enrich_recent_summaries
from core.utils import (
    DEFAULT_HARNESS,
    collect_harness_specs,
    db_path_for,
    is_valid_instance_name,
    ms_to_iso,
    now_ms,
    resolve_home,
)
from .snapshot_tree import (
    build_decision_breadcrumb,
    build_tree_metadata,
    enrich_overview_task_tree_fields,
    load_all_task_nodes,
)
from .watchdog import evaluate_instance_health, read_recent_summaries


def _empty_plugin_slots() -> dict[str, Any]:
    return {"topbarBadges": [], "overviewCards": [], "decisionMetaByKey": {}, "drawerTabs": []}


def _resolve_current_lead(
    conn: sqlite3.Connection | None,
    instances: list[dict[str, Any]],
    conversation_id: str,
) -> tuple[str | None, str | None]:
    conv = str(conversation_id or "").strip()
    if not conv:
        return None, None
    for inst in instances:
        if inst["owner_session"] == conv:
            return inst["name"], "owner"
    if conn is not None:
        binding = get_session_binding(conn, conv)
        if binding and any(inst["name"] == binding["lead_name"] for inst in instances):
            return binding["lead_name"], "session"
    return None, None


def _resolve_scope(current_lead: str | None, scope_param: str, lead_param: str) -> tuple[str, str | None]:
    sp = str(scope_param or "").strip()
    lp = str(lead_param or "").strip()
    if sp in ("current", "all"):
        scope = sp
    elif lp and is_valid_instance_name(lp):
        scope = "lead"
    elif current_lead:
        scope = "current"
    else:
        scope = "all"

    if lp and is_valid_instance_name(lp):
        return scope, lp
    if scope == "current":
        return scope, current_lead
    return scope, None


def _matches_lead(lead_name: str, scope: str, active_filter: str | None, lead_param: str) -> bool:
    if lead_param and is_valid_instance_name(lead_param):
        return lead_name == lead_param
    if scope == "current":
        return bool(active_filter and lead_name == active_filter)
    return True


def _build_harness_specs(conn: sqlite3.Connection | None, home_path: Path) -> dict[str, dict[str, Any]]:
    """Read-only declarative harness metadata (`badge`, `transportSpec`, `aliases`) for panel & transport."""
    raw_specs = collect_harness_specs(home=home_path, conn=conn)
    out: dict[str, dict[str, Any]] = {}
    for hid, meta in raw_specs.items():
        out[hid] = {
            "harnessId": hid,
            "aliases": list(meta.get("aliases") or []),
            "detectPriority": int(meta.get("detectPriority", 50)),
            "badge": dict(meta.get("badge") or {}),
            "transportSpec": dict(meta.get("transportSpec") or {}),
        }
    return out


def _badge_for_harness(harness: str, harness_specs: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    key = str(harness or "").strip().lower()
    if not key:
        return None
    meta = harness_specs.get(key)
    if not isinstance(meta, dict):
        return None
    badge = meta.get("badge")
    if not isinstance(badge, dict):
        return None
    if badge.get("show") is False:
        return None
    label = str(badge.get("label") or "").strip()
    if not label:
        return None
    return {
        "id": str(badge.get("id") or key).strip().lower(),
        "label": label,
        "tone": str(badge.get("tone") or "custom").strip() or "custom",
    }


def _format_decision_item(
    dec: dict[str, Any],
    inst: dict[str, Any],
    ref_ms: int,
    harness_specs: dict[str, dict[str, Any]] | None = None,
    tasks_by_id: dict[str, dict[str, Any]] | None = None,
    all_nodes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    snooze_until = dec.get("snoozed_until_ms")
    is_snoozed = isinstance(snooze_until, int) and snooze_until > ref_ms
    raw_ack = dec.get("pending_ack")
    is_in_flight = isinstance(raw_ack, dict) and isinstance(raw_ack.get("expiresAtMs"), (int, float)) and raw_ack["expiresAtMs"] > ref_ms
    issue = {"id": dec["issue_id"], "url": dec["issue_url"] or None} if dec.get("issue_id") else None
    harness = inst["owner_harness"] or DEFAULT_HARNESS
    btid = str(dec.get("task_id") or "").strip()
    bound_task = (tasks_by_id or {}).get(btid) if btid else None
    task_code = str(bound_task.get("code") or "").strip() if bound_task else ""
    task_title = str(bound_task.get("title") or "").strip() if bound_task else ""
    breadcrumb = build_decision_breadcrumb(btid, all_nodes or {}) if btid else []
    return {
        "id": dec["id"],
        "key": dec["key"],
        "leadName": dec["lead_name"],
        "owner": inst["owner_session"] or "",
        "harness": harness,
        "harnessBadge": _badge_for_harness(harness, harness_specs or {}),
        "decisionId": dec["decision_id"],
        "taskId": btid,
        "taskCode": task_code,
        "taskTitle": task_title,
        "breadcrumb": breadcrumb,
        "title": dec["title"],
        "body": dec["body"],
        "bodyLines": dec["body_lines"],
        "issue": issue,
        "sinceMs": dec["since_ms"],
        "sinceIso": ms_to_iso(dec["since_ms"]),
        "sinceSource": dec["since_source"],
        "options": dec["options"],
        "evidences": dec["evidences"],
        "rawMarkdown": dec["raw_markdown"],
        "version": int(dec.get("version") or 1),
        "deliveryState": str(dec.get("delivery_state") or ""),
        "snoozedUntilMs": snooze_until if is_snoozed else None,
        "pendingAck": {
            "sentAtMs": int(raw_ack["sentAtMs"]),
            "expiresAtMs": int(raw_ack["expiresAtMs"]),
            "delivery": str(raw_ack.get("delivery") or ""),
            "deliveryId": str(raw_ack.get("deliveryId") or ""),
            "requestId": str(raw_ack.get("requestId") or ""),
            "undoUntilMs": int(raw_ack.get("undoUntilMs") or 0),
            "deliveryState": str(dec.get("delivery_state") or ""),
            "selectedOption": str(raw_ack.get("selectedOption") or ""),
            "note": str(raw_ack.get("note") or ""),
        } if is_in_flight else None,
    }


def _count_buckets(
    inst: dict[str, Any],
    decisions: list[dict[str, Any]],
    ref_ms: int,
    harness_specs: dict[str, dict[str, Any]] | None = None,
    tasks_by_id: dict[str, dict[str, Any]] | None = None,
    all_nodes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    pending_count = snoozed_count = in_flight_count = 0
    oldest_since: int | None = None
    enriched: list[dict[str, Any]] = []
    for dec in decisions:
        item = _format_decision_item(dec, inst, ref_ms, harness_specs, tasks_by_id, all_nodes)
        enriched.append(item)
        if item["pendingAck"]:
            in_flight_count += 1
        elif item["snoozedUntilMs"] and item["snoozedUntilMs"] > ref_ms:
            snoozed_count += 1
        else:
            pending_count += 1
            if oldest_since is None or item["sinceMs"] < oldest_since:
                oldest_since = item["sinceMs"]
    return {
        "pendingCount": pending_count,
        "snoozedCount": snoozed_count,
        "inFlightCount": in_flight_count,
        "oldestSinceMs": oldest_since,
        "enriched": enriched,
    }


def _sort_oldest_first(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda d: (d["sinceMs"], d["leadName"], d["decisionId"]))


def build_decisions_snapshot(
    home: str | Path,
    *,
    conversation_id: str = "",
    scope_param: str = "",
    lead_param: str = "",
    include_snoozed: bool = False,
    include_in_flight: bool = False,
    panel_url: str = "",
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Pure read builder matching v0.4.0 `GET /api/decisions` JSON contract 100%."""
    home_path = resolve_home(home)
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    conn: sqlite3.Connection | None = open_db(home_path) if db_path_for(home_path).is_file() else None
    try:
        instances = list_instances(conn) if conn is not None else []
        all_nodes = load_all_task_nodes(conn)
        harness_specs = _build_harness_specs(conn, home_path)
        current_lead, match_source = _resolve_current_lead(conn, instances, conversation_id)
        scope, active_filter = _resolve_scope(current_lead, scope_param, lead_param)

        all_decisions: list[dict[str, Any]] = []
        instances_meta: list[dict[str, Any]] = []

        for inst in instances:
            name = inst["name"]
            harness = inst["owner_harness"] or DEFAULT_HARNESS
            pending_rows = list_decisions(conn, name, status="pending") if conn is not None else []
            all_tasks = list_tasks(conn, name) if conn is not None else []
            active_tasks = [t for t in all_tasks if t.get("state") not in TERMINAL_TASK_STATES]
            tasks_by_id = {str(t["id"]): t for t in all_tasks}
            counts = _count_buckets(inst, pending_rows, ref_ms, harness_specs, tasks_by_id, all_nodes)
            all_decisions.extend(counts["enriched"])

            health = evaluate_instance_health(conn, home_path, name, now_ms_val=ref_ms) if (conn is not None and active_tasks) else None
            alert_count = int(health["alertCount"]) if health else 0

            instances_meta.append({
                "name": name,
                "owner": inst["owner_session"],
                "harness": harness,
                "harnessBadge": _badge_for_harness(harness, harness_specs),
                "header": inst["header"],
                "updatedAt": inst["updated_at_text"],
                "scope": inst["scope"],
                "role": inst["role"],
                "isCurrent": bool(current_lead and name == current_lead),
                "pendingCount": counts["pendingCount"],
                "snoozedCount": counts["snoozedCount"],
                "inFlightCount": counts["inFlightCount"],
                "oldestSinceMs": counts["oldestSinceMs"],
                "inProgressCount": len(active_tasks),
                "monitorCount": len(inst["monitors"]),
                "alertCount": alert_count,
            })

        scoped_decisions = [d for d in all_decisions if _matches_lead(d["leadName"], scope, active_filter, lead_param)]
        total_in_prog_all = sum(i["inProgressCount"] for i in instances_meta)
        total_in_prog = sum(i["inProgressCount"] for i in instances_meta if _matches_lead(i["name"], scope, active_filter, lead_param))
        total_alerts_all = sum(i["alertCount"] for i in instances_meta)
        total_alerts = sum(i["alertCount"] for i in instances_meta if _matches_lead(i["name"], scope, active_filter, lead_param))

        active_scope: list[dict[str, Any]] = []
        snoozed_scope: list[dict[str, Any]] = []
        in_flight_scope: list[dict[str, Any]] = []
        for dec in scoped_decisions:
            if dec["pendingAck"]:
                in_flight_scope.append(dec)
            elif dec["snoozedUntilMs"] and dec["snoozedUntilMs"] > ref_ms:
                snoozed_scope.append(dec)
            else:
                active_scope.append(dec)

        active_scope = _sort_oldest_first(active_scope)
        snoozed_scope.sort(key=lambda d: d["snoozedUntilMs"] or 0)
        in_flight_scope.sort(key=lambda d: (d["pendingAck"] or {}).get("sentAtMs", 0))

        visible = list(active_scope)
        if include_snoozed:
            visible.extend(snoozed_scope)
        if include_in_flight:
            visible.extend(in_flight_scope)
        if include_snoozed or include_in_flight:
            visible = _sort_oldest_first(visible)

        def _is_actionable(d: dict[str, Any]) -> bool:
            return not d["pendingAck"] and not (d["snoozedUntilMs"] and d["snoozedUntilMs"] > ref_ms)

        total_pending_all = sum(1 for d in all_decisions if _is_actionable(d))
        other_pending = (
            sum(1 for d in all_decisions if d["leadName"] != active_filter and _is_actionable(d))
            if (scope in ("current", "lead") and active_filter)
            else 0
        )

        return {
            "ok": True,
            "nowMs": ref_ms,
            "conversationId": conversation_id or None,
            "currentLead": current_lead,
            "matchSource": match_source,
            "scope": scope,
            "activeLeadFilter": active_filter,
            "panelUrl": panel_url or None,
            "harnesses": harness_specs,
            "pluginSlots": _empty_plugin_slots(),
            "instances": instances_meta,
            "decisions": visible,
            "snoozedCount": len(snoozed_scope),
            "snoozedItems": [
                {
                    "key": d["key"], "leadName": d["leadName"], "decisionId": d["decisionId"],
                    "title": d["title"], "harness": d["harness"], "harnessBadge": d["harnessBadge"],
                    "sinceMs": d["sinceMs"], "untilMs": d["snoozedUntilMs"],
                }
                for d in snoozed_scope
            ],
            "nextSnoozeUntilMs": snoozed_scope[0]["snoozedUntilMs"] if snoozed_scope else None,
            "inFlightCount": len(in_flight_scope),
            "inFlightItems": [
                {
                    "key": d["key"], "leadName": d["leadName"], "decisionId": d["decisionId"],
                    "title": d["title"], "owner": d["owner"], "harness": d["harness"],
                    "harnessBadge": d["harnessBadge"],
                    "delivery": d["pendingAck"]["delivery"], "sentAtMs": d["pendingAck"]["sentAtMs"],
                    "deliveryId": d["pendingAck"].get("deliveryId", ""),
                    "requestId": d["pendingAck"].get("requestId", ""),
                    "undoUntilMs": d["pendingAck"].get("undoUntilMs", 0),
                    "deliveryState": d["pendingAck"].get("deliveryState") or d.get("deliveryState", ""),
                    "expiresAtMs": d["pendingAck"]["expiresAtMs"],
                    "selectedOption": d["pendingAck"]["selectedOption"], "note": d["pendingAck"]["note"],
                }
                for d in in_flight_scope
            ],
            "totalPendingAll": total_pending_all,
            "otherInstancesPendingCount": other_pending,
            "totalInProgress": total_in_prog,
            "totalInProgressAll": total_in_prog_all,
            "totalAlerts": total_alerts,
            "totalAlertsAll": total_alerts_all,
        }
    finally:
        if conn is not None:
            conn.close()


def build_overview_snapshot(
    home: str | Path,
    *,
    conversation_id: str = "",
    scope_param: str = "",
    lead_param: str = "",
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Pure read builder matching v0.4.0 `GET /api/overview` JSON contract 100%."""
    home_path = resolve_home(home)
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    conn: sqlite3.Connection | None = open_db(home_path) if db_path_for(home_path).is_file() else None
    try:
        instances = list_instances(conn) if conn is not None else []
        subtree_stats = compute_subtree_stats(conn) if conn is not None else {}
        all_nodes = load_all_task_nodes(conn)
        harness_specs = _build_harness_specs(conn, home_path)
        current_lead, match_source = _resolve_current_lead(conn, instances, conversation_id)
        scope, active_filter = _resolve_scope(current_lead, scope_param, lead_param)

        tot_ip = tot_ip_all = tot_mon = tot_mon_all = tot_al = tot_al_all = 0
        health_by_lead: dict[str, dict[str, Any]] = {}
        health_tasks_by_id: dict[str, dict[str, Any]] = {}
        for inst in instances:
            name = inst["name"]
            health = evaluate_instance_health(conn, home_path, name, now_ms_val=ref_ms) if conn is not None else {
                "tasks": [], "readyToCollectCount": 0, "stalledCount": 0, "blockedCount": 0,
                "nextReadyCount": 0, "activeCount": 0, "needsAttention": False, "alerts": [], "alertCount": 0,
            }
            health_by_lead[name] = health
            for ht in health["tasks"]:
                if ht.get("id"):
                    health_tasks_by_id[str(ht["id"])] = ht
        tree_meta = build_tree_metadata(all_nodes, health_tasks_by_id)
        scoped_instances: list[dict[str, Any]] = []

        for inst in instances:
            name = inst["name"]
            harness = inst["owner_harness"] or DEFAULT_HARNESS
            health = health_by_lead[name]
            ip_count = len(health["tasks"])
            mon_count = len(inst["monitors"])
            al_count = int(health["alertCount"])
            tot_ip_all += ip_count
            tot_mon_all += mon_count
            tot_al_all += al_count

            if not _matches_lead(name, scope, active_filter, lead_param):
                continue
            tot_ip += ip_count
            tot_mon += mon_count
            tot_al += al_count

            pending_rows = list_decisions(conn, name, status="pending") if conn is not None else []
            all_tasks = list_tasks(conn, name) if conn is not None else []
            tasks_by_id = {str(t["id"]): t for t in all_tasks}
            counts = _count_buckets(inst, pending_rows, ref_ms, harness_specs, tasks_by_id, all_nodes)
            pending_dec_by_task = {
                str(d["task_id"]): str(d["decision_id"])
                for d in pending_rows
                if str(d.get("task_id") or "").strip()
            }
            for h_task in health["tasks"]:
                h_task["pendingDecisionId"] = pending_dec_by_task.get(str(h_task.get("id") or "")) or None
            enrich_overview_task_tree_fields(health["tasks"], tree_meta, lead_name=name)
            scanned_summaries = read_recent_summaries(home_path, name, limit=30)
            unified = build_unified_instance_tasks(
                all_tasks, health["tasks"], scanned_summaries, pending_dec_by_task=pending_dec_by_task,
                subtree_stats=subtree_stats,
            )
            enrich_overview_task_tree_fields(unified["tasks"], tree_meta, lead_name=name)
            scoped_instances.append({
                "name": name,
                "owner": inst["owner_session"],
                "harness": harness,
                "harnessBadge": _badge_for_harness(harness, harness_specs),
                "header": inst["header"],
                "updatedAt": inst["updated_at_text"],
                "scope": inst["scope"],
                "role": inst["role"],
                "hasRules": bool(str(inst.get("rules_md") or "").strip()),
                "stateMtimeMs": inst["updated_at_ms"],
                "isCurrent": bool(current_lead and name == current_lead),
                "pendingCount": counts["pendingCount"],
                "inFlightCount": counts["inFlightCount"],
                "snoozedCount": counts["snoozedCount"],
                "workspace": inst["workspace"],
                "monitors": inst["monitors"],
                "tasks": unified["tasks"],
                "completedTaskCount": unified["completedTaskCount"],
                "orphanSummaries": unified["orphanSummaries"],
                "inProgress": health["tasks"],
                "recentSummaries": enrich_recent_summaries(
                    conn, name, scanned_summaries[:4], tasks=all_tasks
                ),
                "health": {
                    "readyToCollectCount": health["readyToCollectCount"],
                    "stalledCount": health["stalledCount"],
                    "blockedCount": health["blockedCount"],
                    "nextReadyCount": health["nextReadyCount"],
                    "activeCount": health["activeCount"],
                    "needsAttention": health["needsAttention"],
                    "alerts": health["alerts"],
                },
                "recentEvents": list_events(conn, name, limit=6) if conn is not None else [],
            })

        scoped_instances.sort(key=lambda item: (0 if item["isCurrent"] else 1, item["name"]))
        return {
            "ok": True,
            "nowMs": ref_ms,
            "conversationId": conversation_id or None,
            "currentLead": current_lead,
            "matchSource": match_source,
            "scope": scope,
            "activeLeadFilter": active_filter,
            "harnesses": harness_specs,
            "pluginSlots": _empty_plugin_slots(),
            "instances": scoped_instances,
            "totalInProgress": tot_ip,
            "totalInProgressAll": tot_ip_all,
            "totalMonitors": tot_mon,
            "totalMonitorsAll": tot_mon_all,
            "totalAlerts": tot_al,
            "totalAlertsAll": tot_al_all,
        }
    finally:
        if conn is not None:
            conn.close()
