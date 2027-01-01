"""Tree-aware 4-tier budget pruning for `core/context_builder.py` active tasks section.

Prioritizes active recovery signal under strict token budgets (e.g. 30-node trees in <=600 tok):
  - P0: Hotspot blocking leaves (`needs_you`, run exception/stalled, `hasFreshSummary`) as single-line breadcrumbs
  - P1: Active root skeletons with rolled-up child progress counts
  - P2: Other active working/waiting leaves (working with `agent_id` first, newest first)
  - P3: Collapsed terminal (`done`/`canceled`) & queued (`planned`) children into one summary line

Zero external dependencies — Python 3.12 standard library only.
Layer 1 (`core/`): strictly zero imports from `plugins`, `hooks`, or `runtime`.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .task_state import TERMINAL_TASK_STATES, normalize_task_state
from .task_tree import compute_subtree_stats

__all__ = ["build_active_task_tree_items"]


def _task_label(row: dict[str, Any]) -> str:
    code = str(row.get("code") or "").strip()
    return code or str(row.get("id") or "")


def _build_breadcrumb_str(tid: str, all_by_id: dict[str, dict[str, Any]]) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    cur: str | None = tid
    while cur and cur not in seen and len(parts) < 8:
        seen.add(cur)
        row = all_by_id.get(cur)
        if row is None:
            break
        parts.append(_task_label(row))
        pid = row.get("parent_id")
        cur = str(pid).strip() if pid else None
    parts.reverse()
    return "›".join(parts) if parts else tid


def _is_hotspot(task: dict[str, Any], h: dict[str, Any]) -> tuple[bool, list[str]]:
    st = normalize_task_state(task.get("state"))
    sig = h.get("signals") if isinstance(h.get("signals"), dict) else {}
    tags: list[str] = []
    consec_err = int(sig.get("consecutiveErrors") or h.get("consecutiveErrors") or 0)
    latest_run_st = str(sig.get("latestRunStatus") or "").lower()
    run_health = str(sig.get("runHealth") or h.get("runHealth") or "").lower()
    if st == "needs_you":
        tags.append("待拍板")
    if consec_err >= 2:
        tags.append(f"建议换思路(连败{consec_err}次)")
    elif latest_run_st == "failed" or run_health == "unreachable":
        tags.append("最近失败")
    if sig.get("hasFreshSummary") or h.get("healthStatus") == "ready_to_collect":
        tags.append("待核收")
    elif sig.get("isStalled") or h.get("healthStatus") == "stalled" or run_health == "overdue":
        tags.append("疑似停滞")
    return bool(tags), tags


def _format_flat_task_line(
    t: dict[str, Any],
    h: dict[str, Any],
    *,
    prefix: str = "- ",
    path_label: str | None = None,
    dec_id: str = "",
    stats: dict[str, Any] | None = None,
    hot_tags: list[str] | None = None,
) -> str:
    tid = path_label or _task_label(t)
    st = normalize_task_state(t.get("state"))
    ver_num = int(t.get("version") or 1)
    note = str(t.get("state_note") or "").strip()
    ver = t.get("verification_level") or "UNVERIFIED"
    parts = [f"`{tid}` {str(t.get('title') or '')[:80]}", f"态={st}(v{ver_num})"]
    if dec_id:
        parts.append(f"拍板={dec_id}")
    if stats and int(stats.get("total") or 0) > 0:
        total = int(stats["total"])
        done = int(stats.get("done") or 0)
        canceled = int(stats.get("canceled") or 0)
        eff_total = max(0, total - canceled)
        sub_bits = [
            f"{stats['needs_you']}拍板" if int(stats.get("needs_you") or 0) > 0 else "",
            f"{stats['working']}跑中" if int(stats.get("working") or 0) > 0 else "",
            f"{stats['waiting']}等" if int(stats.get("waiting") or 0) > 0 else "",
            f"{stats['planned']}待办" if int(stats.get("planned") or 0) > 0 else "",
        ]
        detail = " ".join(b for b in sub_bits if b)
        progress = f"已完成 {done}/{eff_total or total}"
        parts.append(f"子树:{progress}" + (f" ({detail})" if detail else ""))
    else:
        parts.append(f"验={ver}")
    if note:
        parts.append(f"注={note[:60]}")
    for tag in (hot_tags or []):
        if tag != "待拍板" or not dec_id:
            parts.append(tag)
    if t.get("agent_id"):
        parts.append(f"agent={t['agent_id']}")
    if t.get("summary_path"):
        parts.append(f"简报={t['summary_path']}")
    return prefix + " | ".join(parts)


def build_active_task_tree_items(
    conn: sqlite3.Connection,
    lead_name: str,
    active_tasks: list[dict[str, Any]],
    done_tasks: list[dict[str, Any]],
    health_by_id: dict[str, dict[str, Any]],
    pending_decisions: list[dict[str, Any]],
    cli: str,
) -> list[str]:
    """Build 4-tier tree-pruned lines for `active_tasks` recovery section."""
    if not active_tasks:
        return []

    has_tree = any(bool(t.get("parent_id")) for t in active_tasks)
    stats_map = compute_subtree_stats(conn)
    if not has_tree:
        has_tree = any(str(t.get("id") or "") in stats_map for t in active_tasks)

    dec_by_task = {
        str(d.get("task_id") or "").strip(): str(d.get("decision_id") or "").strip()
        for d in (pending_decisions or [])
        if str(d.get("task_id") or "").strip()
    }

    if not has_tree:
        # Pure flat task list: preserve exact compact representation sorted by hotspot priority.
        hot_lines: list[str] = []
        normal_lines: list[str] = []
        for t in active_tasks:
            tid = str(t["id"])
            h = health_by_id.get(tid) or {}
            is_hot, tags = _is_hotspot(t, h)
            line = _format_flat_task_line(t, h, dec_id=dec_by_task.get(tid, ""), hot_tags=tags)
            (hot_lines if is_hot else normal_lines).append(line)
        return [*hot_lines, *normal_lines]

    rows = conn.execute(
        "SELECT id, lead_name, parent_id, sort_order, code, title, state, state_note, version, "
        "verification_level, agent_id, summary_path, updated_at_ms FROM tasks"
    ).fetchall()
    all_by_id = {str(r["id"]): dict(r) for r in rows}
    active_ids = {str(t["id"]) for t in active_tasks}

    # Classify nodes in this lead's active list.
    roots: list[dict[str, Any]] = []
    children_active: list[dict[str, Any]] = []
    for t in active_tasks:
        pid = str(t.get("parent_id") or "").strip()
        if not pid or pid not in active_ids:
            roots.append(t)
        else:
            children_active.append(t)

    p0_items: list[str] = []
    p0_ids: set[str] = set()
    # P0: Hotspot blocking leaves first (needs_you > run_exception > ready_to_collect > stalled).
    hotspot_candidates: list[tuple[int, int, dict[str, Any], list[str]]] = []
    for t in active_tasks:
        tid = str(t["id"])
        h = health_by_id.get(tid) or {}
        is_hot, tags = _is_hotspot(t, h)
        if not is_hot:
            continue
        # Only emit leaf hotspots in P0 (or roots that have no children / hold their own decision).
        has_active_children = int((stats_map.get(tid) or {}).get("open") or 0) > 0
        st = normalize_task_state(t.get("state"))
        if has_active_children and st != "needs_you":
            continue
        prio = 0 if st == "needs_you" else (1 if any("失败" in g or "连败" in g for g in tags) else 2)
        hotspot_candidates.append((prio, -int(t.get("updated_at_ms") or 0), t, tags))

    hotspot_candidates.sort(key=lambda item: (item[0], item[1], str(item[2].get("id") or "")))
    for _, _, t, tags in hotspot_candidates:
        tid = str(t["id"])
        p0_ids.add(tid)
        crumb = _build_breadcrumb_str(tid, all_by_id)
        h = health_by_id.get(tid) or {}
        p0_items.append(
            _format_flat_task_line(
                t, h, prefix="- ! ", path_label=crumb,
                dec_id=dec_by_task.get(tid, ""), stats=stats_map.get(tid), hot_tags=tags,
            )
        )

    # P1: Active root skeletons (1 compact line per root tree).
    p1_items: list[str] = []
    p1_ids: set[str] = set()
    roots_sorted = sorted(
        roots,
        key=lambda t: (
            0 if normalize_task_state(t.get("state")) == "needs_you" else (
                1 if normalize_task_state(t.get("state")) == "working" else 2
            ),
            -int(t.get("updated_at_ms") or 0),
            str(t.get("id") or ""),
        ),
    )
    for r in roots_sorted:
        rid = str(r["id"])
        if rid in p0_ids:
            continue
        p1_ids.add(rid)
        h = health_by_id.get(rid) or {}
        p1_items.append(
            _format_flat_task_line(
                r, h, prefix="- * ", path_label=_build_breadcrumb_str(rid, all_by_id) if r.get("parent_id") else _task_label(r),
                dec_id=dec_by_task.get(rid, ""), stats=stats_map.get(rid),
            )
        )

    # P2: Active working/waiting children not already emitted in P0/P1.
    p2_candidates: list[tuple[int, int, dict[str, Any]]] = []
    folded_planned = 0
    for c in children_active:
        cid = str(c["id"])
        if cid in p0_ids or cid in p1_ids:
            continue
        st = normalize_task_state(c.get("state"))
        if st == "planned":
            folded_planned += 1
            continue
        rank = 0 if (st == "working" and c.get("agent_id")) else (1 if st == "working" else 2)
        p2_candidates.append((rank, -int(c.get("updated_at_ms") or 0), c))

    p2_candidates.sort(key=lambda item: (item[0], item[1], str(item[2].get("id") or "")))
    p2_items: list[str] = []
    for _, _, c in p2_candidates:
        cid = str(c["id"])
        h = health_by_id.get(cid) or {}
        p2_items.append(
            _format_flat_task_line(
                c, h, prefix="  - ", path_label=_build_breadcrumb_str(cid, all_by_id),
                dec_id=dec_by_task.get(cid, ""), stats=stats_map.get(cid),
            )
        )

    # P3: Folded terminal (done/canceled) + planned children summary line.
    folded_done = sum(int((stats_map.get(str(r["id"])) or {}).get("done") or 0) for r in roots_sorted)
    folded_canceled = sum(int((stats_map.get(str(r["id"])) or {}).get("canceled") or 0) for r in roots_sorted)
    total_desc = sum(int((stats_map.get(str(r["id"])) or {}).get("total") or 0) for r in roots_sorted)
    p3_items: list[str] = []
    folded_total = folded_done + folded_canceled + folded_planned
    if folded_total > 0:
        first_root = str(roots_sorted[0]["id"]) if roots_sorted else ""
        bits: list[str] = []
        if folded_done > 0:
            eff_total = max(folded_done, total_desc - folded_canceled)
            bits.append(f"已完成 {folded_done}/{eff_total}")
        if folded_canceled > 0:
            bits.append(f"已取消 {folded_canceled}")
        if folded_planned > 0:
            bits.append(f"待办 {folded_planned}")
        cmd_hint = f"，查看整树：`{cli} task tree {first_root}`" if first_root else ""
        p3_items.append(f"- …（已折叠 {folded_total} 条子单：{'，'.join(bits)}{cmd_hint}）")

    return [*p0_items, *p1_items, *p2_items, *p3_items]
