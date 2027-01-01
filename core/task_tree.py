"""Multi-level task tree kernel: configurable depth/fanout guards, hard invariants, and recursive CTE queries.

Zero external dependencies — Python 3.12 standard library only.
Layer 1 (`core/`): strictly zero imports from `plugins`, `hooks`, or `runtime`.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from .decision_binding import cascade_cancel_task_decisions
from .errors import ERROR_INVALID_ARGS, ERROR_INVALID_STATE_TRANSITION, ERROR_NOT_FOUND, ERROR_OPEN_CHILDREN, KernelError
from .schema import schedule_projection, tx
from .store_comms import append_event as _append_event_raw, enqueue_inbox, get_meta, set_meta
from .store_runs import append_outbox_event, get_lease, release_lease
from .task_state import TERMINAL_TASK_STATES, normalize_task_state

__all__ = [
    "DEFAULT_MAX_DIRECT_CHILDREN", "DEFAULT_MAX_TASK_DEPTH", "DEFAULT_MAX_TREE_NODES",
    "DEFAULT_SOFT_DIRECT_CHILDREN_WARN", "ENV_MAX_DIRECT_CHILDREN", "ENV_MAX_TASK_DEPTH",
    "ENV_MAX_TREE_NODES", "META_KEY_MAX_DIRECT_CHILDREN", "META_KEY_MAX_TASK_DEPTH",
    "META_KEY_MAX_TREE_NODES", "SORT_ORDER_STEP", "assert_no_open_children_for_done",
    "compute_subtree_stats", "get_max_direct_children", "get_max_task_depth", "get_max_tree_nodes",
    "get_task_breadcrumb", "get_task_tree", "get_task_tree_config", "handle_cancel_with_children_in_tx",
    "handle_reopen_ancestors_in_tx", "next_sort_order", "notify_parent_on_child_terminal_in_tx",
    "promote_planned_ancestors_in_tx", "reorder_task", "set_task_tree_config", "validate_parent_assignment",
]

DEFAULT_MAX_TASK_DEPTH, DEFAULT_MAX_DIRECT_CHILDREN, DEFAULT_SOFT_DIRECT_CHILDREN_WARN, DEFAULT_MAX_TREE_NODES = 4, 20, 6, 50
SORT_ORDER_STEP, _RECURSION_CAP, _UNSET = 1000, 64, object()
META_KEY_MAX_TASK_DEPTH, META_KEY_MAX_DIRECT_CHILDREN, META_KEY_MAX_TREE_NODES = "max_task_depth", "max_direct_children", "max_tree_nodes"
ENV_MAX_TASK_DEPTH, ENV_MAX_DIRECT_CHILDREN, ENV_MAX_TREE_NODES = "DEV_LEAD_MAX_TASK_DEPTH", "DEV_LEAD_MAX_DIRECT_CHILDREN", "DEV_LEAD_MAX_TREE_NODES"

_LIMIT_SPECS: dict[str, tuple[str, str, int, int, int]] = {
    META_KEY_MAX_TASK_DEPTH: (ENV_MAX_TASK_DEPTH, META_KEY_MAX_TASK_DEPTH, DEFAULT_MAX_TASK_DEPTH, 1, 10),
    META_KEY_MAX_DIRECT_CHILDREN: (ENV_MAX_DIRECT_CHILDREN, META_KEY_MAX_DIRECT_CHILDREN, DEFAULT_MAX_DIRECT_CHILDREN, 1, 200),
    META_KEY_MAX_TREE_NODES: (ENV_MAX_TREE_NODES, META_KEY_MAX_TREE_NODES, DEFAULT_MAX_TREE_NODES, 2, 1000),
}
_DESC_CTE = (
    f"WITH RECURSIVE sub(id, depth) AS (SELECT id, 1 FROM tasks WHERE parent_id = ? "
    f"UNION ALL SELECT t.id, s.depth + 1 FROM tasks t JOIN sub s ON t.parent_id = s.id WHERE s.depth < {_RECURSION_CAP})"
)


def _parse_bounded_int(raw: Any, *, name: str, lo: int, hi: int) -> int:
    if isinstance(raw, bool):
        raise KernelError(ERROR_INVALID_ARGS, f"配置项 {name} 必须为整数（范围 {lo}..{hi}），收到：{raw!r}", details={"key": name, "value": raw, "min": lo, "max": hi})
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise KernelError(ERROR_INVALID_ARGS, f"配置项 {name} 必须为整数（范围 {lo}..{hi}），收到：{raw!r}", details={"key": name, "value": raw, "min": lo, "max": hi}) from exc
    if not (lo <= val <= hi):
        raise KernelError(ERROR_INVALID_ARGS, f"配置项 {name} 超出合法范围（{lo}..{hi}），收到：{val}", details={"key": name, "value": val, "min": lo, "max": hi})
    return val


def _read_limit(conn: sqlite3.Connection, key: str) -> tuple[int, str]:
    env_key, meta_key, default, lo, hi = _LIMIT_SPECS[key]
    if (env_raw := os.environ.get(env_key)) is not None and env_raw.strip():
        return _parse_bounded_int(env_raw, name=env_key, lo=lo, hi=hi), "env"
    if (meta_raw := get_meta(conn, meta_key)) is not None and meta_raw.strip():
        return _parse_bounded_int(meta_raw, name=meta_key, lo=lo, hi=hi), "meta_kv"
    return default, "default"


def get_max_task_depth(conn: sqlite3.Connection) -> int: return _read_limit(conn, META_KEY_MAX_TASK_DEPTH)[0]
def get_max_direct_children(conn: sqlite3.Connection) -> int: return _read_limit(conn, META_KEY_MAX_DIRECT_CHILDREN)[0]
def get_max_tree_nodes(conn: sqlite3.Connection) -> int: return _read_limit(conn, META_KEY_MAX_TREE_NODES)[0]
def get_task_tree_config(conn: sqlite3.Connection) -> dict[str, Any]:
    pairs = {k: _read_limit(conn, k) for k in _LIMIT_SPECS}
    return {**{k: v for k, (v, _) in pairs.items()}, "sources": {k: s for k, (_, s) in pairs.items()}}


def set_task_tree_config(
    conn: sqlite3.Connection, *, max_task_depth: int | None = None,
    max_direct_children: int | None = None, max_tree_nodes: int | None = None,
) -> dict[str, Any]:
    staged = [
        (_LIMIT_SPECS[k][1], str(_parse_bounded_int(raw, name=_LIMIT_SPECS[k][1], lo=_LIMIT_SPECS[k][3], hi=_LIMIT_SPECS[k][4])))
        for k, raw in ((META_KEY_MAX_TASK_DEPTH, max_task_depth), (META_KEY_MAX_DIRECT_CHILDREN, max_direct_children), (META_KEY_MAX_TREE_NODES, max_tree_nodes))
        if raw is not None
    ]
    if staged:
        with tx(conn):
            for meta_key, val_str in staged:
                set_meta(conn, meta_key, val_str)
    return get_task_tree_config(conn)


def next_sort_order(conn: sqlite3.Connection, parent_id: str | None) -> int:
    pid = str(parent_id or "").strip() or None
    row = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM tasks WHERE parent_id IS NULL").fetchone() if pid is None else conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM tasks WHERE parent_id = ?", (pid,)).fetchone()
    return int(row[0] or 0) + SORT_ORDER_STEP


def _fetch_ancestor_chain(conn: sqlite3.Connection, start_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        f"WITH RECURSIVE chain(id, parent_id, hop) AS (SELECT id, parent_id, 1 FROM tasks WHERE id = ? "
        f"UNION ALL SELECT t.id, t.parent_id, c.hop + 1 FROM tasks t JOIN chain c ON t.id = c.parent_id WHERE c.hop < {_RECURSION_CAP}) "
        f"SELECT t.*, c.hop FROM chain c JOIN tasks t ON t.id = c.id ORDER BY c.hop ASC",
        (start_id,),
    ).fetchall()


def _subtree_metrics(conn: sqlite3.Connection, root_id: str) -> tuple[int, int, set[str]]:
    rows = conn.execute(
        f"WITH RECURSIVE sub(id, depth) AS (SELECT id, 1 FROM tasks WHERE id = ? "
        f"UNION ALL SELECT t.id, s.depth + 1 FROM tasks t JOIN sub s ON t.parent_id = s.id WHERE s.depth < {_RECURSION_CAP}) SELECT id, depth FROM sub",
        (root_id,),
    ).fetchall()
    return (max(int(r["depth"]) for r in rows), len(rows), {str(r["id"]) for r in rows}) if rows else (1, 1, set())


def validate_parent_assignment(conn: sqlite3.Connection, task_id: str, parent_id: str | None) -> dict[str, Any]:
    """Enforce existence, non-terminal parent, acyclic, depth, fanout, and tree-size invariants in tx."""
    pid, tid = (str(parent_id or "").strip() or None), str(task_id or "").strip()
    if pid is None:
        return {"parent_row": None, "depth": 1, "root_id": tid or None, "split_warning": ""}
    if tid and pid == tid:
        raise KernelError(ERROR_INVALID_ARGS, f"任务 {tid} 不能将自身设为父任务（禁止自环）", details={"taskId": tid, "parentId": pid, "reason": "cycle"})
    chain = _fetch_ancestor_chain(conn, pid)
    if not chain:
        raise KernelError(ERROR_NOT_FOUND, f"父任务不存在：{pid}", details={"taskId": tid, "parentId": pid})
    parent_row, parent_state = chain[0], normalize_task_state(chain[0]["state"])
    if parent_state in TERMINAL_TASK_STATES:
        raise KernelError(ERROR_INVALID_STATE_TRANSITION, f"禁止向终态（{parent_state}）父任务 {pid} 挂载子任务；回归请先 --reopen 父任务或另开独立根单", details={"taskId": tid, "parentId": pid, "parentState": parent_state, "reason": "parent_terminal"})
    if tid and any(str(anc["id"]) == tid for anc in chain):
        raise KernelError(ERROR_INVALID_ARGS, f"非法父子关系：将 {tid} 挂到 {pid} 下会形成环", details={"taskId": tid, "parentId": pid, "reason": "cycle"})

    ancestor_depth, target_root_id = len(chain), str(chain[-1]["id"])
    sub_height, sub_nodes, _ = _subtree_metrics(conn, tid) if tid else (1, 1, set())
    max_depth, resulting_depth = get_max_task_depth(conn), ancestor_depth + sub_height
    if resulting_depth > max_depth:
        raise KernelError(ERROR_INVALID_ARGS, f"超出最大任务嵌套深度限制：目标深度 {resulting_depth} > 上限 {max_depth}（可通过 meta_kv `{META_KEY_MAX_TASK_DEPTH}` 或环境变量 `{ENV_MAX_TASK_DEPTH}` 调整）", details={"taskId": tid, "parentId": pid, "resultingDepth": resulting_depth, "maxTaskDepth": max_depth, "reason": "depth_exceeded"})

    existing_direct = int(conn.execute("SELECT COUNT(1) FROM tasks WHERE parent_id = ? AND id != ?", (pid, tid)).fetchone()[0])
    max_direct = get_max_direct_children(conn)
    if existing_direct + 1 > max_direct:
        raise KernelError(ERROR_INVALID_ARGS, f"父任务 {pid} 直接子任务数超出上限（当前 {existing_direct}，上限 {max_direct}）", details={"taskId": tid, "parentId": pid, "directChildren": existing_direct, "maxDirectChildren": max_direct, "reason": "direct_children_exceeded"})

    _, root_tree_count, root_members = _subtree_metrics(conn, target_root_id)
    new_tree_total = root_tree_count + (0 if (tid and tid in root_members) else sub_nodes)
    max_nodes = get_max_tree_nodes(conn)
    if new_tree_total > max_nodes:
        raise KernelError(ERROR_INVALID_ARGS, f"根任务 {target_root_id} 整棵子树总节点数超出上限（将达 {new_tree_total}，上限 {max_nodes}）", details={"taskId": tid, "parentId": pid, "rootId": target_root_id, "treeNodes": new_tree_total, "maxTreeNodes": max_nodes, "reason": "tree_nodes_exceeded"})

    warn = f"父任务 {pid} 已有 {existing_direct + 1} 个直接子任务，请检查是否存在过度拆分或同文件写耦合" if existing_direct + 1 > DEFAULT_SOFT_DIRECT_CHILDREN_WARN else ""
    return {"parent_row": parent_row, "depth": ancestor_depth + 1, "root_id": target_root_id, "split_warning": warn}


def promote_planned_ancestors_in_tx(
    conn: sqlite3.Connection, home: str | Path, child_task_id: str, ts: int, *, project: bool = True,
) -> list[dict[str, Any]]:
    """Promote every `planned` ancestor along `child_task_id`'s parent chain to `working` inside caller tx."""
    child_row = conn.execute("SELECT parent_id FROM tasks WHERE id = ?", (child_task_id,)).fetchone()
    if child_row is None or not child_row["parent_id"]:
        return []
    promoted: list[dict[str, Any]] = []
    for anc in _fetch_ancestor_chain(conn, str(child_row["parent_id"])):
        if normalize_task_state(anc["state"]) != "planned":
            continue
        anc_id, anc_lead, new_ver = str(anc["id"]), str(anc["lead_name"]), int(anc["version"] or 1) + 1
        conn.execute(
            "UPDATE tasks SET state = 'working', started_at_ms = COALESCE(started_at_ms, ?), "
            "started_source = CASE WHEN started_at_ms IS NULL AND (started_source IS NULL OR started_source = '' OR started_source = 'unknown') "
            "THEN 'child_started' ELSE started_source END, version = version + 1, updated_at_ms = ? WHERE id = ?",
            (ts, ts, anc_id),
        )
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, anc_lead))
        _append_event_raw(conn, home, anc_lead, "task_promoted_by_child", {"taskId": anc_id, "childTaskId": child_task_id, "fromState": "planned", "toState": "working", "version": new_ver}, ts_ms=ts, bump=False)
        append_outbox_event(conn, entity_type="task", entity_id=anc_id, op="updated", payload={"leadName": anc_lead, "code": anc["code"], "title": anc["title"], "state": "working", "version": new_ver, "updatedAtMs": ts}, created_at_ms=ts)
        if project:
            schedule_projection(conn, home, anc_lead)
        promoted.append({"id": anc_id, "lead_name": anc_lead, "version": new_ver})
    return promoted


def _open_descendant_rows(conn: sqlite3.Connection, parent_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        f"{_DESC_CTE} SELECT t.id, t.code, t.title, t.state, t.lead_name, t.version FROM tasks t JOIN sub s ON t.id = s.id "
        f"WHERE t.state NOT IN ('done', 'canceled') ORDER BY s.depth ASC, t.sort_order ASC, t.created_at_ms ASC, t.id ASC",
        (parent_id,),
    ).fetchall()


def _serialize_open_items(rows: list[sqlite3.Row]) -> list[dict[str, str]]:
    return [{"id": str(r["id"]), "code": str(r["code"] or ""), "title": str(r["title"] or ""), "state": normalize_task_state(r["state"]), "lead_name": str(r["lead_name"] or "")} for r in rows]


def assert_no_open_children_for_done(conn: sqlite3.Connection, task_id: str) -> None:
    """Hard invariant I3: block `done` whenever open children or pending descendant decisions exist (even with force)."""
    tid = str(task_id or "").strip()
    if (open_rows := _open_descendant_rows(conn, tid)):
        items = _serialize_open_items(open_rows)
        summary = ", ".join(f"{it['code'] or it['id']}({it['state']})" for it in items[:8]) + (f" 等共 {len(items)} 项" if len(items) > 8 else "")
        raise KernelError(ERROR_OPEN_CHILDREN, f"任务 {tid} 仍有 {len(items)} 个未完成子任务，禁止关单（done，即使 --force 亦不可绕过）：{summary}", details={"taskId": tid, "openChildren": items})
    pending_decs = conn.execute(f"{_DESC_CTE} SELECT d.id, d.decision_id, d.task_id, d.title FROM decisions d JOIN sub s ON d.task_id = s.id WHERE d.status = 'pending'", (tid,)).fetchall()
    if pending_decs:
        dec_items = [{"id": str(r["id"]), "decisionId": str(r["decision_id"]), "taskId": str(r["task_id"]), "title": str(r["title"])} for r in pending_decs]
        raise KernelError(ERROR_OPEN_CHILDREN, f"任务 {tid} 的子任务下尚有 {len(dec_items)} 条未决拍板，禁止关单（done）", details={"taskId": tid, "pendingChildDecisions": dec_items})


def handle_cancel_with_children_in_tx(
    conn: sqlite3.Connection, home: str | Path, parent_row: sqlite3.Row, ts: int, *, cascade: bool = False, project: bool = True,
) -> list[str]:
    """Hard invariant I4: require explicit `--cascade` and atomically cancel all open descendants + decisions."""
    parent_id, parent_lead = str(parent_row["id"]), str(parent_row["lead_name"] or "")
    open_rows = _open_descendant_rows(conn, parent_id)
    if not open_rows:
        return []
    if not cascade:
        items = _serialize_open_items(open_rows)
        raise KernelError(ERROR_OPEN_CHILDREN, f"任务 {parent_id} 下仍有 {len(items)} 个未完结子任务，取消父任务必须显式传入 --cascade（cascade=True）", details={"taskId": parent_id, "requiresCascade": True, "openChildren": items})
    canceled_ids, default_note = [], f"父任务 {parent_id} 级联取消"
    for r in open_rows:
        cid, clead = str(r["id"]), str(r["lead_name"] or "")
        conn.execute("UPDATE tasks SET state = 'canceled', state_note = CASE WHEN TRIM(COALESCE(state_note, '')) = '' THEN ? ELSE state_note END, version = version + 1, completed_at_ms = ?, updated_at_ms = ? WHERE id = ?", (default_note, ts, ts, cid))
        cascade_cancel_task_decisions(conn, cid, ts)
        if (child_lease := get_lease(conn, "task", cid)) is not None and int(child_lease["expires_at_ms"]) > ts:
            release_lease(conn, home, "task", cid, force=True, now_ms_val=ts)
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, clead))
        append_outbox_event(conn, entity_type="task", entity_id=cid, op="canceled", payload={"leadName": clead, "state": "canceled", "version": int(r["version"] or 1) + 1, "cascadeParentId": parent_id}, created_at_ms=ts)
        if clead and clead != parent_lead:
            enqueue_inbox(conn, home, clead, f"[父任务级联取消] 任务 {cid}（{r['title']}）因父任务 {parent_id}（{parent_lead}）取消已自动置为 canceled。", source="task_tree", sender=parent_lead, title=f"任务级联取消：{r['title']}", task_id=cid, meta={"kind": "task_cascade_canceled", "parentTaskId": parent_id, "taskId": cid}, created_at_ms=ts, bump=False)
        if project and clead:
            schedule_projection(conn, home, clead)
        canceled_ids.append(cid)
    _append_event_raw(conn, home, parent_lead, "task_subtree_canceled", {"taskId": parent_id, "canceledCount": len(canceled_ids), "canceledTaskIds": canceled_ids}, ts_ms=ts, bump=False)
    return canceled_ids


def handle_reopen_ancestors_in_tx(
    conn: sqlite3.Connection, home: str | Path, task_id: str, ts: int, *,
    parent_id: Any = _UNSET, reopen_ancestors: bool = False, project: bool = True,
) -> list[str]:
    """Enforce reopen conservation against the effective parent chain: forbid `canceled`; gate `done`."""
    if parent_id is _UNSET:
        row = conn.execute("SELECT parent_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        eff_parent = str(row["parent_id"]).strip() if (row is not None and row["parent_id"]) else ""
    else:
        eff_parent = str(parent_id or "").strip()
    if not eff_parent:
        return []
    ancestors = _fetch_ancestor_chain(conn, eff_parent)
    if (canceled_ancs := [a for a in ancestors if normalize_task_state(a["state"]) == "canceled"]):
        raise KernelError(ERROR_INVALID_STATE_TRANSITION, f"祖先任务 {canceled_ancs[0]['id']} 已处于不可逆终态 canceled，禁止重开子任务 {task_id}，请另开新任务", details={"taskId": task_id, "reason": "ancestor_canceled", "canceledAncestors": [str(a["id"]) for a in canceled_ancs]})
    if not (done_ancs := [a for a in ancestors if normalize_task_state(a["state"]) == "done"]):
        return []
    if not reopen_ancestors:
        labels = ", ".join(str(a["code"] or a["id"]) for a in done_ancs)
        raise KernelError(ERROR_INVALID_STATE_TRANSITION, f"重开子任务 {task_id} 需同步重开已完成的祖先任务（{labels}），请显式传入 --reopen-ancestors（reopen_ancestors=True）", details={"taskId": task_id, "requiresReopenAncestors": True, "doneAncestors": [{"id": str(a["id"]), "code": str(a["code"] or ""), "title": str(a["title"] or "")} for a in done_ancs]})
    reopened_ids: list[str] = []
    for anc in done_ancs:
        anc_id, anc_lead, new_ver = str(anc["id"]), str(anc["lead_name"] or ""), int(anc["version"] or 1) + 1
        conn.execute("UPDATE tasks SET state = 'working', completed_at_ms = NULL, archived_at_ms = NULL, version = version + 1, updated_at_ms = ? WHERE id = ?", (ts, anc_id))
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, anc_lead))
        _append_event_raw(conn, home, anc_lead, "task_reopened_by_child", {"taskId": anc_id, "childTaskId": task_id, "fromState": "done", "toState": "working", "version": new_ver}, ts_ms=ts, bump=False)
        append_outbox_event(conn, entity_type="task", entity_id=anc_id, op="updated", payload={"leadName": anc_lead, "state": "working", "version": new_ver, "reopenedByChild": task_id}, created_at_ms=ts)
        if project and anc_lead:
            schedule_projection(conn, home, anc_lead)
        reopened_ids.append(anc_id)
    return reopened_ids


def notify_parent_on_child_terminal_in_tx(conn: sqlite3.Connection, home: str | Path, child_row: sqlite3.Row, ts: int) -> dict[str, Any] | None:
    """Emit completion/progress notice to parent when a child becomes terminal; NEVER auto-close parent."""
    pid = str(child_row["parent_id"] or "").strip()
    parent = conn.execute("SELECT * FROM tasks WHERE id = ?", (pid,)).fetchone() if pid else None
    if parent is None or normalize_task_state(parent["state"]) in TERMINAL_TASK_STATES:
        return None
    st = conn.execute(
        "SELECT COUNT(*) AS total, SUM(CASE WHEN state = 'done' THEN 1 ELSE 0 END) AS done_cnt, "
        "SUM(CASE WHEN state = 'canceled' THEN 1 ELSE 0 END) AS canceled_cnt, "
        "SUM(CASE WHEN state NOT IN ('done', 'canceled') THEN 1 ELSE 0 END) AS open_cnt FROM tasks WHERE parent_id = ?",
        (pid,),
    ).fetchone()
    total, done_cnt, canceled_cnt, open_cnt = int(st["total"] or 0), int(st["done_cnt"] or 0), int(st["canceled_cnt"] or 0), int(st["open_cnt"] or 0)
    cid, clead, cstate, plead = str(child_row["id"]), str(child_row["lead_name"] or ""), normalize_task_state(child_row["state"]), str(parent["lead_name"] or "")
    cross = bool(plead and clead and plead != clead)
    payload = {"taskId": pid, "parentCode": str(parent["code"] or ""), "childTaskId": cid, "childLeadName": clead, "childState": cstate, "total": total, "done": done_cnt, "canceled": canceled_cnt, "open": open_cnt}
    if open_cnt == 0:
        payload["allCanceled"] = (done_cnt == 0 and canceled_cnt == total)
        _append_event_raw(conn, home, plead, "task_children_completed", payload, ts_ms=ts, bump=False)
        if cross:
            enqueue_inbox(conn, home, plead, f"[子任务进度 {done_cnt}/{total}，待总验收] 跨管家子任务 {cid}（{clead}）已 {cstate}；父任务 {pid}（{parent['title']}）下全部子任务已收口，请进入总验收。", source="task_tree", sender=clead, title=f"子任务全齐待总验收：{parent['title']}", task_id=pid, meta={"kind": "task_children_completed", **payload}, created_at_ms=ts, bump=False)
        return payload
    if cross:
        _append_event_raw(conn, home, plead, "child_task_progress", payload, ts_ms=ts, bump=False)
        enqueue_inbox(conn, home, plead, f"[子任务进度 {done_cnt}/{total}] 跨管家子任务 {cid}（{clead}）已 {cstate}，父任务 {pid}（{parent['title']}）尚余 {open_cnt} 个未完子任务。", source="task_tree", sender=clead, title=f"子任务进度 {done_cnt}/{total}：{parent['title']}", task_id=pid, meta={"kind": "child_task_progress", **payload}, created_at_ms=ts, bump=False)
        return payload
    return None


def compute_subtree_stats(conn: sqlite3.Connection, root_ids: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
    """Single `WITH RECURSIVE` CTE aggregating subtree stats for all parents (or specified `root_ids`)."""
    params: list[Any] = []
    if root_ids is not None:
        clean_ids = [s for rid in root_ids if (s := str(rid or "").strip())]
        if not clean_ids:
            return {}
        base_filter, params = f"t.parent_id IN ({', '.join('?' for _ in clean_ids)})", clean_ids
    else:
        base_filter = "t.parent_id IS NOT NULL"
    rows = conn.execute(
        f"WITH RECURSIVE anc(ancestor_id, node_id, depth) AS (SELECT t.parent_id, t.id, 1 FROM tasks t WHERE {base_filter} "
        f"UNION ALL SELECT a.ancestor_id, c.id, a.depth + 1 FROM tasks c JOIN anc a ON c.parent_id = a.node_id WHERE a.depth < {_RECURSION_CAP}) "
        f"SELECT a.ancestor_id AS id, COUNT(*) AS total, SUM(CASE WHEN a.depth = 1 THEN 1 ELSE 0 END) AS direct_count, "
        f"SUM(CASE WHEN t.state = 'done' THEN 1 ELSE 0 END) AS done, SUM(CASE WHEN t.state = 'canceled' THEN 1 ELSE 0 END) AS canceled, "
        f"SUM(CASE WHEN t.state = 'working' THEN 1 ELSE 0 END) AS working, SUM(CASE WHEN t.state = 'waiting' THEN 1 ELSE 0 END) AS waiting, "
        f"SUM(CASE WHEN t.state = 'needs_you' THEN 1 ELSE 0 END) AS needs_you, SUM(CASE WHEN t.state = 'planned' THEN 1 ELSE 0 END) AS planned, "
        f"SUM(CASE WHEN t.state NOT IN ('done', 'canceled') THEN 1 ELSE 0 END) AS open_cnt, "
        f"MAX(CASE WHEN t.state NOT IN ('done', 'canceled') AND EXISTS (SELECT 1 FROM task_runs r WHERE r.task_id = t.id "
        f"AND r.run_id = (SELECT r2.run_id FROM task_runs r2 WHERE r2.task_id = t.id ORDER BY r2.started_at_ms DESC, r2.run_id DESC LIMIT 1) "
        f"AND (r.status = 'failed' OR r.consecutive_errors >= 2)) THEN 1 ELSE 0 END) AS has_stalled_or_failed "
        f"FROM anc a JOIN tasks t ON t.id = a.node_id GROUP BY a.ancestor_id",
        params,
    ).fetchall()
    return {
        str(r["id"]): {
            "total": int(r["total"] or 0), "direct_count": int(r["direct_count"] or 0), "done": int(r["done"] or 0),
            "canceled": int(r["canceled"] or 0), "working": int(r["working"] or 0), "waiting": int(r["waiting"] or 0),
            "needs_you": int(r["needs_you"] or 0), "planned": int(r["planned"] or 0), "open": int(r["open_cnt"] or 0),
            "has_needs_you": int(r["needs_you"] or 0) > 0, "has_stalled_or_failed": bool(int(r["has_stalled_or_failed"] or 0)),
        }
        for r in rows
    }


def get_task_breadcrumb(conn: sqlite3.Connection, task_id: str) -> list[dict[str, Any]]:
    """Return ancestor breadcrumb from root down to direct parent (empty list for root tasks)."""
    tid = str(task_id or "").strip()
    row = conn.execute("SELECT parent_id FROM tasks WHERE id = ?", (tid,)).fetchone() if tid else None
    if row is None or not row["parent_id"]:
        return []
    return [
        {"id": str(a["id"]), "code": str(a["code"] or ""), "title": str(a["title"] or ""), "lead_name": str(a["lead_name"] or ""), "state": normalize_task_state(a["state"])}
        for a in reversed(_fetch_ancestor_chain(conn, str(row["parent_id"])))
    ]


def get_task_tree(conn: sqlite3.Connection, task_id: str, *, compact: bool = True) -> dict[str, Any] | None:
    """Return nested task subtree rooted at `task_id` with `depth`, `sort_order`, and `child_stats`."""
    tid = str(task_id or "").strip()
    rows = conn.execute(
        f"WITH RECURSIVE sub(id, depth) AS (SELECT id, 1 FROM tasks WHERE id = ? "
        f"UNION ALL SELECT t.id, s.depth + 1 FROM tasks t JOIN sub s ON t.parent_id = s.id WHERE s.depth < {_RECURSION_CAP}) "
        f"SELECT t.*, s.depth FROM tasks t JOIN sub s ON t.id = s.id ORDER BY s.depth ASC, t.sort_order ASC, t.created_at_ms ASC, t.id ASC",
        (tid,),
    ).fetchall() if tid else []
    if not rows:
        return None
    stats_map = compute_subtree_stats(conn, [str(r["id"]) for r in rows])
    from .task_ops import row_to_task
    nodes: dict[str, dict[str, Any]] = {}
    for r in rows:
        nid = str(r["id"])
        item: dict[str, Any] = (
            {
                "id": nid, "lead_name": str(r["lead_name"] or ""), "code": str(r["code"] or ""), "title": str(r["title"] or ""),
                "state": normalize_task_state(r["state"]), "version": int(r["version"] or 1),
                "parent_id": r["parent_id"], "sort_order": int(r["sort_order"] or 0), "depth": int(r["depth"]),
                **({"state_note": str(r["state_note"]).strip()} if str(r["state_note"] or "").strip() else {}),
            }
            if compact else {**row_to_task(r), "depth": int(r["depth"])}
        )
        if nid in stats_map:
            item["child_stats"] = stats_map[nid]
        item["children"] = []
        nodes[nid] = item
    for r in rows:
        nid, pid = str(r["id"]), r["parent_id"]
        if nid != tid and pid and str(pid) in nodes:
            nodes[str(pid)]["children"].append(nodes[nid])
    return nodes[tid]


def reorder_task(
    conn: sqlite3.Connection, home: str | Path, task_id: str, sort_order: int, *,
    expected_version: int | None = None, project: bool = True,
) -> dict[str, Any] | None:
    from .task_ops import update_task
    return update_task(conn, home, task_id, sort_order=int(sort_order), expected_version=expected_version, project=project)
