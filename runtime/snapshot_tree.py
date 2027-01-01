"""Tree metadata, descendant rollup stats, alert bubbling, and breadcrumbs for panel snapshots.

Pure read-only helpers used by `runtime/snapshots.py` to enrich `/api/overview`
and `/api/decisions` with cross-lead task-tree metadata.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from core.task_state import TERMINAL_TASK_STATES, normalize_task_state
from core.task_titles import normalize_short_title

__all__ = [
    "build_decision_breadcrumb",
    "build_tree_metadata",
    "enrich_overview_task_tree_fields",
    "load_all_task_nodes",
]

_MAX_HOPS = 32


def load_all_task_nodes(conn: sqlite3.Connection | None) -> dict[str, dict[str, Any]]:
    """Read minimal tree columns for all tasks across all instances in one query."""
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT id, lead_name, parent_id, sort_order, code, title, short_title, state, "
            "updated_at_ms, created_at_ms FROM tasks"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    nodes: dict[str, dict[str, Any]] = {}
    for r in rows:
        tid = str(r["id"])
        code = str(r["code"] or "").strip()
        short_t = normalize_short_title(r["short_title"])
        raw_t = str(r["title"] or "").strip() or code or tid
        nodes[tid] = {
            "id": tid,
            "leadName": str(r["lead_name"] or ""),
            "parentId": str(r["parent_id"]).strip() if r["parent_id"] else None,
            "sortOrder": int(r["sort_order"] or 0),
            "code": code,
            "taskId": code or tid,
            "title": short_t or raw_t,
            "fullTitle": raw_t,
            "state": normalize_task_state(r["state"]),
            "updatedAtMs": int(r["updated_at_ms"] or 0),
            "createdAtMs": int(r["created_at_ms"] or 0),
        }
    return nodes


def _crumb_entry(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": node["id"],
        "code": node["code"],
        "taskId": node["taskId"],
        "title": node["title"],
        "leadName": node["leadName"],
        "state": node["state"],
    }


def _ancestor_chain(tid: str, all_nodes: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Return ancestors ordered from root down to direct parent (excludes `tid`)."""
    node = all_nodes.get(tid)
    if node is None:
        return []
    chain: list[dict[str, Any]] = []
    seen: set[str] = {tid}
    cur = node.get("parentId")
    while cur and cur not in seen and len(chain) < _MAX_HOPS:
        seen.add(cur)
        parent = all_nodes.get(cur)
        if parent is None:
            break
        chain.append(parent)
        cur = parent.get("parentId")
    chain.reverse()
    return chain


def build_decision_breadcrumb(task_id: str, all_nodes: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Return root-to-bound-task breadcrumb array for a decision card (empty if unbound)."""
    tid = str(task_id or "").strip()
    node = all_nodes.get(tid)
    if node is None:
        return []
    ancestors = _ancestor_chain(tid, all_nodes)
    return [*(_crumb_entry(a) for a in ancestors), _crumb_entry(node)]


def _empty_child_stats() -> dict[str, int]:
    return {
        "total": 0,
        "directCount": 0,
        "done": 0,
        "canceled": 0,
        "working": 0,
        "waiting": 0,
        "needsYou": 0,
        "planned": 0,
        "open": 0,
    }


def _empty_subtree_alerts() -> dict[str, Any]:
    return {
        "needsYou": 0,
        "failed": 0,
        "stalled": 0,
        "readyToCollect": 0,
        "waiting": 0,
        "total": 0,
        "deepestNeedsYouTaskId": None,
        "deepestNeedsYouLead": None,
        "deepestAlertTaskId": None,
        "deepestAlertLead": None,
    }


def _classify_health_alerts(node: dict[str, Any], health_item: dict[str, Any] | None) -> tuple[bool, bool, bool]:
    """Return `(is_failed, is_stalled, is_ready)` for an active task node."""
    if node["state"] in TERMINAL_TASK_STATES:
        return False, False, False
    h = health_item or {}
    sig = h.get("signals") if isinstance(h.get("signals"), dict) else {}
    latest_run_st = str(sig.get("latestRunStatus") or "").lower()
    consec_err = int(sig.get("consecutiveErrors") or h.get("consecutiveErrors") or 0)
    run_health = str(sig.get("runHealth") or h.get("runHealth") or "").lower()
    is_failed = bool(latest_run_st == "failed" or consec_err >= 2 or run_health == "unreachable")
    is_stalled = bool(sig.get("isStalled") or h.get("isStalled") or h.get("healthStatus") == "stalled" or run_health == "overdue")
    is_ready = bool(sig.get("hasFreshSummary") or h.get("hasFreshSummary") or h.get("healthStatus") == "ready_to_collect")
    return is_failed, is_stalled, is_ready


def build_tree_metadata(
    all_nodes: dict[str, dict[str, Any]],
    health_by_id: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Precompute `depth`, `rootId`, `breadcrumb`, `childStats`, and `subtreeAlerts` for every task."""
    meta: dict[str, dict[str, Any]] = {}
    ancestors_by_id: dict[str, list[dict[str, Any]]] = {}

    for tid, node in all_nodes.items():
        anc = _ancestor_chain(tid, all_nodes)
        ancestors_by_id[tid] = anc
        meta[tid] = {
            "parentId": node["parentId"],
            "sortOrder": node["sortOrder"],
            "depth": len(anc) + 1,
            "rootId": anc[0]["id"] if anc else tid,
            "breadcrumb": [_crumb_entry(a) for a in anc],
            "childStats": _empty_child_stats(),
            "subtreeAlerts": _empty_subtree_alerts(),
            "_bestAlertRank": (99, 0, ""),
            "_bestNeedsYouDepth": -1,
        }

    # Accumulate every node into all of its ancestors (cross-lead inclusive).
    for tid, node in all_nodes.items():
        anc = ancestors_by_id[tid]
        if not anc:
            continue
        st = node["state"]
        depth = meta[tid]["depth"]
        is_open = st not in TERMINAL_TASK_STATES
        is_failed, is_stalled, is_ready = _classify_health_alerts(node, health_by_id.get(tid))
        alert_prio = (
            0 if st == "needs_you"
            else (1 if is_failed else (2 if is_stalled else (3 if is_ready else 99)))
        )

        direct_parent_id = anc[-1]["id"]
        for anc_node in anc:
            aid = anc_node["id"]
            am = meta[aid]
            cs = am["childStats"]
            cs["total"] += 1
            if aid == direct_parent_id:
                cs["directCount"] += 1
            if st == "done":
                cs["done"] += 1
            elif st == "canceled":
                cs["canceled"] += 1
            elif st == "working":
                cs["working"] += 1
            elif st == "waiting":
                cs["waiting"] += 1
            elif st == "needs_you":
                cs["needsYou"] += 1
            elif st == "planned":
                cs["planned"] += 1
            if is_open:
                cs["open"] += 1

            sa = am["subtreeAlerts"]
            if st == "needs_you":
                sa["needsYou"] += 1
                if depth > am["_bestNeedsYouDepth"]:
                    am["_bestNeedsYouDepth"] = depth
                    sa["deepestNeedsYouTaskId"] = tid
                    sa["deepestNeedsYouLead"] = node["leadName"]
            if is_failed:
                sa["failed"] += 1
            if is_stalled:
                sa["stalled"] += 1
            if is_ready:
                sa["readyToCollect"] += 1
            if st == "waiting":
                sa["waiting"] += 1
            sa["total"] = sa["needsYou"] + sa["failed"] + sa["stalled"]

            if alert_prio < 99:
                cand_rank = (alert_prio, -depth, tid)
                if cand_rank < am["_bestAlertRank"]:
                    am["_bestAlertRank"] = cand_rank
                    sa["deepestAlertTaskId"] = tid
                    sa["deepestAlertLead"] = node["leadName"]

    for item in meta.values():
        item.pop("_bestAlertRank", None)
        item.pop("_bestNeedsYouDepth", None)
    return meta


def enrich_overview_task_tree_fields(
    tasks: list[dict[str, Any]],
    tree_meta: dict[str, dict[str, Any]],
    *,
    lead_name: str = "",
) -> list[dict[str, Any]]:
    """Attach canonical tree fields (`parentId`, `sortOrder`, `depth`, `childStats`, `subtreeAlerts`, `breadcrumb`)."""
    for t in tasks:
        tid = str(t.get("id") or "").strip()
        tm = tree_meta.get(tid)
        if tm is not None:
            t["parentId"] = tm["parentId"]
            t["sortOrder"] = tm["sortOrder"]
            t["depth"] = tm["depth"]
            t["rootId"] = tm["rootId"]
            t["childStats"] = dict(tm["childStats"])
            t["subtreeAlerts"] = dict(tm["subtreeAlerts"])
            t["breadcrumb"] = list(tm["breadcrumb"])
        else:
            t.setdefault("parentId", None)
            t.setdefault("sortOrder", 0)
            t["depth"] = 1
            t["rootId"] = tid
            t["childStats"] = _empty_child_stats()
            t["subtreeAlerts"] = _empty_subtree_alerts()
            t["breadcrumb"] = []
        if lead_name and not t.get("leadName"):
            t["leadName"] = lead_name
    return tasks
