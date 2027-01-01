"""Deterministic 4-step Post-Merge Tree Repair Pipeline & topological write ordering for Cloud Sync.

Guarantees task-tree invariants I1-I4 survive arbitrary offline concurrent edits across devices:
  1. Remove self-loops & dangling `parent_id` references (promote orphan to root)
  2. Break any cycles & trim chains exceeding `max_depth` (detach latest-mutated edge)
  3. Reopen `done` ancestors whenever offline merge introduces an active descendant (never drop work)
  4. Resolve active descendants under a `canceled` parent (cascade cancel if parent canceled after child
     creation, else detach child to root to preserve newer work)

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

from typing import Any

from core.task_state import TERMINAL_TASK_STATES, normalize_state_note
from core.task_tree import DEFAULT_MAX_TASK_DEPTH
from core.utils import normalize_ext_ref

__all__ = ["repair_merged_task_tree", "topo_sort_tasks"]


def _mark_mutated(task: dict[str, Any], local_ids: set[str], stats: dict[str, int], affected: set[str]) -> None:
    lead = str(task.get("lead_name") or "").strip()
    if lead:
        affected.add(lead)
    if str(task.get("id") or "") in local_ids and stats.get("unchanged", 0) > 0:
        stats["unchanged"] -= 1
        stats["updated"] = stats.get("updated", 0) + 1


def _break_cycles(
    merged: dict[str, dict[str, Any]],
    local_ids: set[str],
    stats: dict[str, int],
    affected: set[str],
    now_ms_val: int,
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    # Deterministically scan every node; break any cycle at its latest-updated edge.
    for start_id in sorted(merged):
        path: list[str] = []
        index_in_path: dict[str, int] = {}
        cur: str | None = start_id
        while cur and cur in merged:
            if cur in index_in_path:
                cycle_ids = path[index_in_path[cur]:]
                # Break the edge on the node mutated most recently (tie-break by largest id).
                victim_id = max(
                    cycle_ids,
                    key=lambda nid: (int(merged[nid].get("updated_at_ms") or 0), nid),
                )
                victim = merged[victim_id]
                old_pid = victim.get("parent_id")
                victim["parent_id"] = None
                victim["updated_at_ms"] = max(int(victim.get("updated_at_ms") or 0), now_ms_val)
                victim["version"] = int(victim.get("version") or 1) + 1
                _mark_mutated(victim, local_ids, stats, affected)
                conflicts.append({
                    "kind": "tree_cycle_broken",
                    "taskId": victim_id,
                    "previousParentId": old_pid,
                    "cycleNodes": list(cycle_ids),
                    "reason": f"云同步合并检测到父子成环（{' -> '.join(cycle_ids)}），已断开 {victim_id} 的父引用以恢复无环树。",
                })
                break
            index_in_path[cur] = len(path)
            path.append(cur)
            pid = merged[cur].get("parent_id")
            cur = str(pid).strip() if pid else None
    return conflicts


def _enforce_max_depth(
    merged: dict[str, dict[str, Any]],
    local_ids: set[str],
    stats: dict[str, int],
    affected: set[str],
    now_ms_val: int,
    max_depth: int,
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    limit = max(1, int(max_depth))
    changed = True
    while changed:
        changed = False
        for tid in sorted(merged):
            chain: list[str] = []
            cur: str | None = tid
            seen: set[str] = set()
            while cur and cur in merged and cur not in seen:
                seen.add(cur)
                chain.append(cur)
                pid = merged[cur].get("parent_id")
                cur = str(pid).strip() if pid else None
            if len(chain) > limit:
                # Chain is [leaf, ..., root]; detach the first node exceeding max_depth from root.
                root_to_leaf = list(reversed(chain))
                cut_id = root_to_leaf[limit]
                cut_node = merged[cut_id]
                old_pid = cut_node.get("parent_id")
                cut_node["parent_id"] = None
                cut_node["updated_at_ms"] = max(int(cut_node.get("updated_at_ms") or 0), now_ms_val)
                cut_node["version"] = int(cut_node.get("version") or 1) + 1
                _mark_mutated(cut_node, local_ids, stats, affected)
                conflicts.append({
                    "kind": "tree_depth_trimmed",
                    "taskId": cut_id,
                    "previousParentId": old_pid,
                    "maxDepth": limit,
                    "reason": f"云同步合并后任务链深度超过上限 {limit}，已将 {cut_id} 解挂为独立根任务。",
                })
                changed = True
    return conflicts


def topo_sort_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order tasks strictly parent-before-child so SQLite FK (`parent_id REFERENCES tasks(id)`) never fails."""
    by_id = {str(t["id"]): t for t in tasks if str(t.get("id") or "").strip()}
    depth_cache: dict[str, int] = {}

    def _depth(tid: str) -> int:
        if tid in depth_cache:
            return depth_cache[tid]
        seen: set[str] = set()
        d = 0
        cur: str | None = tid
        while cur and cur in by_id and cur not in seen:
            seen.add(cur)
            pid = by_id[cur].get("parent_id")
            cur = str(pid).strip() if pid else None
            if cur and cur in by_id:
                d += 1
            else:
                break
        depth_cache[tid] = d
        return d

    return sorted(
        tasks,
        key=lambda t: (
            _depth(str(t["id"])),
            int(t.get("sort_order") or 0),
            int(t.get("created_at_ms") or 0),
            str(t["id"]),
        ),
    )


def repair_merged_task_tree(
    merged: dict[str, dict[str, Any]],
    local_ids: set[str],
    stats: dict[str, int],
    affected: set[str],
    now_ms_val: int,
    *,
    max_depth: int = DEFAULT_MAX_TASK_DEPTH,
) -> list[dict[str, Any]]:
    """Execute the deterministic 4-step Post-Merge Tree Repair Pipeline in place."""
    conflicts: list[dict[str, Any]] = []

    # Step 1: Remove self-loops and dangling/tombstoned parent_id references.
    for tid in sorted(merged):
        task = merged[tid]
        raw_pid = str(task.get("parent_id") or "").strip() or None
        task["parent_id"] = raw_pid
        if raw_pid is None:
            continue
        if raw_pid == tid:
            task["parent_id"] = None
            task["updated_at_ms"] = max(int(task.get("updated_at_ms") or 0), now_ms_val)
            task["version"] = int(task.get("version") or 1) + 1
            _mark_mutated(task, local_ids, stats, affected)
            conflicts.append({
                "kind": "tree_cycle_broken",
                "taskId": tid,
                "previousParentId": raw_pid,
                "reason": f"云同步合并发现任务 {tid} 存在自环父引用，已清除 parent_id 升为根任务。",
            })
        elif raw_pid not in merged:
            task["parent_id"] = None
            task["updated_at_ms"] = max(int(task.get("updated_at_ms") or 0), now_ms_val)
            task["version"] = int(task.get("version") or 1) + 1
            _mark_mutated(task, local_ids, stats, affected)
            conflicts.append({
                "kind": "tree_orphan_promoted",
                "taskId": tid,
                "missingParentId": raw_pid,
                "reason": f"云同步合并发现任务 {tid} 的父节点 {raw_pid} 已被删除或不存在，已提升为独立根任务。",
            })

    # Step 2: Break multi-node cycles & enforce max_depth.
    conflicts.extend(_break_cycles(merged, local_ids, stats, affected, now_ms_val))
    conflicts.extend(_enforce_max_depth(merged, local_ids, stats, affected, now_ms_val, max_depth))

    # Step 3: Resolve `canceled` parent + active child FIRST (top-down) so canceled subtrees never reopen `done` grandparents.
    for task in topo_sort_tasks(list(merged.values())):
        tid = str(task["id"])
        if task.get("state") in TERMINAL_TASK_STATES:
            continue
        pid = task.get("parent_id")
        if not pid or pid not in merged:
            continue
        parent = merged[pid]
        if parent.get("state") != "canceled":
            continue
        parent_cancel_ms = int(parent.get("completed_at_ms") or parent.get("updated_at_ms") or 0)
        child_created_ms = int(task.get("created_at_ms") or 0)
        if parent_cancel_ms >= child_created_ms:
            task["state"] = "canceled"
            task["completed_at_ms"] = now_ms_val
            task["updated_at_ms"] = max(int(task.get("updated_at_ms") or 0), now_ms_val)
            task["version"] = int(task.get("version") or 1) + 1
            task["state_note"] = normalize_state_note(f"[云同步修复] 父任务 {pid} 已取消，子任务级联取消")
            _mark_mutated(task, local_ids, stats, affected)
            conflicts.append({
                "kind": "tree_child_cascade_canceled",
                "parentTaskId": pid,
                "childTaskId": tid,
                "reason": f"父任务 {pid} 已取消（早于或同步于子单活跃态），已级联取消子任务 {tid}。",
            })
        else:
            task["parent_id"] = None
            task["updated_at_ms"] = max(int(task.get("updated_at_ms") or 0), now_ms_val)
            task["version"] = int(task.get("version") or 1) + 1
            _mark_mutated(task, local_ids, stats, affected)
            conflicts.append({
                "kind": "tree_child_detached_from_canceled",
                "parentTaskId": pid,
                "childTaskId": tid,
                "reason": f"子任务 {tid} 创建晚于已取消父任务 {pid}，已解除挂靠升为独立根任务以保留工作成果。",
            })

    # Step 4: Parent `done` + surviving active child -> reopen `done` ancestor(s) to `working`
    # (stop at `canceled`, and clear colliding active `ext_ref` to uphold UNIQUE index).
    active_ext_refs: set[str] = {
        ref for t in merged.values()
        if t.get("state") not in TERMINAL_TASK_STATES
        and (ref := normalize_ext_ref(str(t.get("ext_ref") or "")))
    }
    reopened_ancs: set[str] = set()
    for tid in sorted(merged):
        child = merged[tid]
        if child.get("state") in TERMINAL_TASK_STATES:
            continue
        cur = child.get("parent_id")
        while cur and cur in merged:
            anc = merged[cur]
            if anc.get("state") == "canceled":
                break
            if anc.get("state") == "done":
                anc_ref = normalize_ext_ref(str(anc.get("ext_ref") or ""))
                cleared_ref = ""
                if anc_ref and anc_ref in active_ext_refs:
                    cleared_ref = anc_ref
                    anc["ext_ref"] = ""
                elif anc_ref:
                    active_ext_refs.add(anc_ref)
                anc["state"] = "working"
                anc["completed_at_ms"] = None
                anc["archived_at_ms"] = None
                anc["version"] = int(anc.get("version") or 1) + 1
                anc["updated_at_ms"] = max(int(anc.get("updated_at_ms") or 0), now_ms_val)
                note = (
                    f"[云同步修复] 远端新增活跃子单，父单已重开（冲突 ext_ref {cleared_ref} 已清空）"
                    if cleared_ref
                    else "[云同步修复] 远端新增活跃子单，父单已重开"
                )
                anc["state_note"] = normalize_state_note(note)
                if cur not in reopened_ancs:
                    reopened_ancs.add(cur)
                    _mark_mutated(anc, local_ids, stats, affected)
                    conflicts.append({
                        "kind": "tree_parent_reopened",
                        "parentTaskId": cur,
                        "childTaskId": tid,
                        **({"clearedExtRef": cleared_ref} if cleared_ref else {}),
                        "reason": (
                            f"离线合并后已完成父任务 {cur} 下存在活跃子任务 {tid}，已将父任务重开为 working"
                            + (f"并清空冲突的活跃 ext_ref（{cleared_ref}）" if cleared_ref else "")
                            + "以保持不变量守恒。"
                        ),
                    })
            cur = anc.get("parent_id")

    return conflicts
