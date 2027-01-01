"""Transactional task mutations: create, 6-state update, optimistic version lock, complete, and archive.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .decision_binding import assert_no_pending_decisions_for_task, cascade_cancel_task_decisions
from .errors import ERROR_INVALID_ARGS, ERROR_INVALID_STATE_TRANSITION, ERROR_STATE_CONFLICT, KernelError
from .schema import bump_rev, schedule_projection, tx
from .store_comms import append_event as _append_event_raw
from .store_runs import append_outbox_event, check_remaining_teardown_leases, get_lease, release_lease, verify_lease
from .task_dedup import RECENT_TITLE_DEDUP_WINDOW_MS, claim_planned_shell, find_duplicate_or_claimable_task
from .task_state import TERMINAL_TASK_STATES, normalize_state_note, normalize_task_state, validate_task_transition
from .task_titles import normalize_short_title
from .task_tree import (
    assert_no_open_children_for_done, handle_cancel_with_children_in_tx, handle_reopen_ancestors_in_tx,
    next_sort_order, notify_parent_on_child_terminal_in_tx, promote_planned_ancestors_in_tx,
    validate_parent_assignment,
)
from .utils import TASK_TYPES, jdumps, jloads, normalize_ext_ref, now_ms
from .verification import enforce_completion_gate

__all__ = [
    "RECENT_TITLE_DEDUP_WINDOW_MS", "apply_evidence_to_task", "archive_done_tasks",
    "archive_task", "complete_task", "create_task", "row_to_task", "update_task",
]

_UNSET = object()

_UPDATABLE_COLS: dict[str, str] = {
    "code": "code", "title": "title", "short_title": "short_title", "agent_id": "agent_id",
    "model_tier": "model_tier", "summary_path": "summary_path", "raw_text": "raw_text",
    "started_at_ms": "started_at_ms", "started_source": "started_source",
    "task_type": "task_type", "revision": "revision", "current_run_id": "current_run_id",
}


def _check_expected_version(row: sqlite3.Row, task_id: str, cur_state: str, expected_version: int | None) -> int:
    cur_ver = int(row["version"] or 1)
    if expected_version is not None and int(expected_version) != cur_ver:
        raise KernelError(
            ERROR_STATE_CONFLICT,
            f"任务 {task_id} 版本冲突：期望 v{expected_version}，当前 v{cur_ver}（state={cur_state}）",
            details={"taskId": task_id, "expectedVersion": int(expected_version), "currentVersion": cur_ver, "currentState": cur_state},
        )
    return cur_ver


def row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    """Serialize a v13 `tasks` row with authoritative 6-state and tree fields."""
    state = normalize_task_state(row["state"])
    archived_at_ms = row["archived_at_ms"]
    keys = row.keys()
    return {
        "id": row["id"], "lead_name": row["lead_name"],
        "parent_id": row["parent_id"] if "parent_id" in keys else None,
        "sort_order": int(row["sort_order"] or 0) if "sort_order" in keys else 0,
        "code": row["code"], "title": row["title"],
        "short_title": str(row["short_title"] or ""),
        "state": state, "state_note": str(row["state_note"] or ""),
        "version": int(row["version"] or 1),
        "archived_at_ms": int(archived_at_ms) if archived_at_ms is not None else None,
        "task_type": str(row["task_type"] or "general"),
        "verification_level": str(row["verification_level"] or "UNVERIFIED"),
        "current_run_id": str(row["current_run_id"] or ""),
        "revision": str(row["revision"] or ""),
        "ext_ref": row["ext_ref"] or "", "agent_id": row["agent_id"],
        "model_tier": row["model_tier"], "summary_path": row["summary_path"],
        "depends_on": jloads(row["depends_on_json"], []),
        "raw_text": row["raw_text"],
        "started_at_ms": row["started_at_ms"], "started_source": row["started_source"],
        "created_at_ms": int(row["created_at_ms"]), "updated_at_ms": int(row["updated_at_ms"]),
        "completed_at_ms": row["completed_at_ms"],
    }


def _emit_task_mutation(
    conn: sqlite3.Connection, home: str | Path, lead_name: str, task_id: str, op: str,
    payload: dict[str, Any], ts: int, *, epoch: int = 0, expected_revision: str = "",
    bump: bool = True, project: bool = True,
) -> None:
    conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, lead_name))
    append_outbox_event(
        conn, entity_type="task", entity_id=task_id, op=op, epoch=epoch,
        expected_revision=expected_revision, payload=payload, created_at_ms=ts,
    )
    if bump: bump_rev(conn, home)
    if project: schedule_projection(conn, home, lead_name)


def apply_evidence_to_task(
    conn: sqlite3.Connection, home: str | Path, task_id: str, *,
    verification_level: str, revision: str, ts: int,
) -> bool:
    """Update task verification metadata in caller's tx and auto-promote `planned -> working`."""
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        return False
    if normalize_task_state(row["state"]) == "planned":
        conn.execute(
            "UPDATE tasks SET state = 'working', "
            "verification_level = ?, revision = CASE WHEN ? != '' THEN ? ELSE revision END, "
            "started_at_ms = COALESCE(started_at_ms, ?), "
            "started_source = CASE WHEN started_at_ms IS NULL AND (started_source IS NULL OR started_source = '' OR started_source = 'unknown') "
            "THEN 'evidence' ELSE started_source END, version = version + 1, updated_at_ms = ? WHERE id = ?",
            (verification_level, revision, revision, ts, ts, task_id),
        )
        lead = str(row["lead_name"] or "")
        conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name = ?", (ts, lead))
        _append_event_raw(
            conn, home, lead, "task_evidence_activated",
            {"taskId": task_id, "fromState": "planned", "toState": "working", "verificationLevel": verification_level},
            ts_ms=ts, bump=False,
        )
        append_outbox_event(conn, entity_type="task", entity_id=task_id, op="updated", payload={"taskId": task_id, "state": "working", "verificationLevel": verification_level}, created_at_ms=ts)
        promote_planned_ancestors_in_tx(conn, home, task_id, ts, project=True)
        schedule_projection(conn, home, lead)
        return True
    conn.execute(
        "UPDATE tasks SET verification_level = ?, revision = CASE WHEN ? != '' THEN ? ELSE revision END, "
        "version = version + 1, updated_at_ms = ? WHERE id = ?",
        (verification_level, revision, revision, ts, task_id),
    )
    return False


def create_task(
    conn: sqlite3.Connection, home: str | Path, lead_name: str, title: str, *,
    task_id: str | None = None, parent_id: str | None = None, sort_order: int | None = None,
    code: str = "", short_title: str = "",
    state: str | None = None, state_note: str = "", archived_at_ms: int | None = None,
    task_type: str = "general", verification_level: str = "UNVERIFIED",
    current_run_id: str = "", revision: str = "", ext_ref: str | None = None,
    agent_id: str = "", model_tier: str = "", summary_path: str = "",
    depends_on: list[str] | None = None, raw_text: str = "",
    started_at_ms: int | None = None, started_source: str = "unknown",
    created_at_ms: int | None = None, repo: str | None = None,
    allow_system_transition: bool = False, allow_duplicate: bool = False,
    bump: bool = True, project: bool = True,
) -> dict[str, Any]:
    """Create a task with authoritative 6-state `state` and `version=1`."""
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("Task title must not be empty")
    clean_short_title = normalize_short_title(short_title)
    clean_type = str(task_type or "general").strip().lower()
    if clean_type not in TASK_TYPES:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid task_type: {task_type!r}")

    eff_state = normalize_task_state(state, default="working")
    if eff_state == "needs_you" and not allow_system_transition:
        raise KernelError(ERROR_INVALID_STATE_TRANSITION, "禁止直接创建 needs_you 状态任务，请先建单再通过 open_decision 自动流转", details={"requestedState": state})
    eff_note = normalize_state_note(state_note)
    clean_deps = list(depends_on or [])
    if eff_state == "waiting" and not eff_note and not any(str(d or "").strip() for d in clean_deps):
        raise KernelError(ERROR_INVALID_ARGS, "创建 waiting 状态任务须提供非空 state_note（等待原因）或非空 depends_on（前置依赖）", details={"requestedState": eff_state})

    tid = (task_id or "").strip() or f"t-{uuid.uuid4().hex[:10]}"
    norm_ref = normalize_ext_ref(ext_ref, repo=repo) if ext_ref else None
    ts = now_ms() if created_at_ms is None else int(created_at_ms)
    eff_archived = int(archived_at_ms) if (archived_at_ms is not None and eff_state == "done") else None
    eff_source = started_source if started_at_ms is None else (started_source if started_source != "unknown" else "explicit")
    lead = lead_name.strip()
    clean_code, clean_rev = str(code or "").strip(), str(revision or "").strip()
    clean_parent = str(parent_id).strip() if (parent_id is not None and str(parent_id).strip()) else None

    with tx(conn):
        if not allow_duplicate and eff_state not in TERMINAL_TASK_STATES:
            dup = find_duplicate_or_claimable_task(
                conn, lead, clean_code, clean_title, norm_ref, (task_id or "").strip(), eff_state, ts,
                parent_id=clean_parent,
            )
            if dup is not None:
                dup_row, dup_reason, should_claim = dup
                if should_claim:
                    existing, was_claimed = claim_planned_shell(
                        conn, home, dup_row,
                        clean_code=clean_code, clean_short_title=clean_short_title, clean_type=clean_type,
                        eff_state=eff_state, eff_note=eff_note, norm_ref=norm_ref,
                        agent_id=agent_id, model_tier=model_tier, summary_path=summary_path,
                        clean_deps=clean_deps, clean_rev=clean_rev,
                        current_run_id=current_run_id, started_at_ms=started_at_ms, eff_source=eff_source,
                        allow_system_transition=allow_system_transition, ts=ts, bump=bump, project=project,
                        row_to_task_fn=row_to_task, emit_fn=_emit_task_mutation,
                    )
                    if was_claimed:
                        existing["claimed"] = True
                        if existing.get("state") == "working":
                            promote_planned_ancestors_in_tx(conn, home, str(existing["id"]), ts, project=project)
                else:
                    existing = row_to_task(dup_row)
                existing["deduped"] = True
                existing["dedupReason"] = dup_reason
                return existing
        parent_info = validate_parent_assignment(conn, tid, clean_parent) if clean_parent else {"split_warning": ""}
        eff_sort = int(sort_order) if sort_order is not None else (next_sort_order(conn, clean_parent) if clean_parent else 0)
        conn.execute(
            "INSERT INTO tasks ("
            "id, lead_name, parent_id, sort_order, code, title, short_title, state, state_note, version, archived_at_ms, "
            "task_type, verification_level, current_run_id, revision, "
            "ext_ref, agent_id, model_tier, summary_path, depends_on_json, "
            "raw_text, started_at_ms, started_source, created_at_ms, updated_at_ms, completed_at_ms"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                tid, lead, clean_parent, eff_sort, clean_code, clean_title, clean_short_title, eff_state, eff_note, eff_archived,
                clean_type, str(verification_level or "UNVERIFIED").strip(), str(current_run_id or "").strip(),
                clean_rev, norm_ref or None, str(agent_id or "").strip(), str(model_tier or "").strip(),
                str(summary_path or "").strip(), jdumps(clean_deps),
                str(raw_text or ""), started_at_ms, eff_source, ts, ts,
                ts if eff_state in TERMINAL_TASK_STATES else None,
            ),
        )
        if clean_parent and eff_state == "working":
            promote_planned_ancestors_in_tx(conn, home, tid, ts, project=project)
        _emit_task_mutation(
            conn, home, lead, tid, "created",
            {"leadName": lead, "parentId": clean_parent, "sortOrder": eff_sort, "code": clean_code, "title": clean_title, "shortTitle": clean_short_title, "taskType": clean_type, "state": eff_state, "version": 1},
            ts, expected_revision=clean_rev, bump=bump, project=project,
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    out = row_to_task(row)
    if parent_info.get("split_warning"):
        out["splitWarning"] = parent_info["split_warning"]
    return out


def update_task(
    conn: sqlite3.Connection, home: str | Path, task_id: str, *,
    state: str | None = None, state_note: str | None = None,
    parent_id: Any = _UNSET, sort_order: int | None = None,
    expected_version: int | None = None, reopen: bool = False, reopen_ancestors: bool = False,
    cascade: bool = False, allow_system_transition: bool = False, lease_epoch: int | None = None,
    project: bool = True, **fields: Any,
) -> dict[str, Any] | None:
    """Update a task with strict 6-state validation, optimistic `expected_version`, and `version + 1`."""
    if state is not None:
        state = normalize_task_state(state)
        if state == "done":
            raise KernelError(
                ERROR_INVALID_STATE_TRANSITION,
                "禁止通过通用 update_task 直接将任务设为完成态（done），请改用 complete_task / `task complete` / `task deliver` 走状态机与证据验收门禁。",
                details={"taskId": task_id, "requestedState": state},
            )
    if "task_type" in fields and fields["task_type"] is not None:
        clean_type = str(fields["task_type"]).strip().lower()
        if clean_type not in TASK_TYPES:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid task_type: {fields['task_type']!r}")
        fields["task_type"] = clean_type
    if "short_title" in fields and fields["short_title"] is not None:
        fields["short_title"] = normalize_short_title(fields["short_title"])

    ts = now_ms()
    with tx(conn):
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        if lease_epoch is not None:
            verify_lease(conn, "task", task_id, epoch=int(lease_epoch), now_ms_val=ts)

        cur_state = normalize_task_state(row["state"])
        _check_expected_version(row, task_id, cur_state, expected_version)
        cur_note = str(row["state_note"] or "")
        cur_deps = jloads(row["depends_on_json"], [])

        eff_note = normalize_state_note(state_note) if state_note is not None else cur_note
        eff_deps = fields["depends_on"] if ("depends_on" in fields and fields["depends_on"] is not None) else cur_deps

        next_state = (
            validate_task_transition(
                cur_state, state, state_note=eff_note, depends_on=eff_deps,
                allow_system_transition=allow_system_transition, reopen=reopen,
                allow_complete=False, task_id=task_id,
            ) if state is not None else cur_state
        )
        if next_state == "waiting" and not eff_note and not any(str(d or "").strip() for d in (eff_deps or [])):
            raise KernelError(
                ERROR_INVALID_ARGS,
                "waiting 状态必须提供非空 state_note（原因）或非空 depends_on（前置依赖）。",
                details={"taskId": task_id, "state": "waiting"},
            )
        is_reopen = cur_state == "done" and next_state == "working"
        cur_parent = str(row["parent_id"]).strip() if row["parent_id"] else None
        parent_changed = False
        new_parent = cur_parent
        if parent_id is not _UNSET:
            new_parent = str(parent_id).strip() if (parent_id is not None and str(parent_id).strip()) else None
            if new_parent != cur_parent:
                validate_parent_assignment(conn, task_id, new_parent)
                parent_changed = True
        reopened_ancestors = (
            handle_reopen_ancestors_in_tx(conn, home, task_id, ts, parent_id=new_parent, reopen_ancestors=reopen_ancestors, project=project)
            if is_reopen else []
        )
        cascade_canceled = (
            handle_cancel_with_children_in_tx(conn, home, row, ts, cascade=cascade, project=project)
            if (next_state == "canceled" and cur_state != "canceled") else []
        )

        sets = ["state = ?", "version = version + 1", "updated_at_ms = ?"]
        vals: list[Any] = [next_state, ts]
        if parent_changed:
            sets.append("parent_id = ?"); vals.append(new_parent)
            if sort_order is None and new_parent is not None:
                sets.append("sort_order = ?"); vals.append(next_sort_order(conn, new_parent))
        if sort_order is not None:
            sets.append("sort_order = ?"); vals.append(int(sort_order))
        if state_note is not None or eff_note != cur_note:
            sets.append("state_note = ?"); vals.append(eff_note)
        for key, col in _UPDATABLE_COLS.items():
            if key in fields and fields[key] is not None:
                sets.append(f"{col} = ?"); vals.append(fields[key])
        if "ext_ref" in fields:
            sets.append("ext_ref = ?"); vals.append(normalize_ext_ref(fields["ext_ref"]) or None)
        if "depends_on" in fields and fields["depends_on"] is not None:
            sets.append("depends_on_json = ?"); vals.append(jdumps(fields["depends_on"]))
        if next_state == "canceled" and cur_state != "canceled":
            sets.append("completed_at_ms = ?"); vals.append(ts)
        elif is_reopen:
            sets.extend(["completed_at_ms = NULL", "archived_at_ms = NULL"])
        vals.append(task_id)
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", vals)
        if next_state == "canceled" and cur_state != "canceled":
            cascade_cancel_task_decisions(conn, task_id, ts)
        if next_state == "working" and (cur_state != "working" or parent_changed):
            promote_planned_ancestors_in_tx(conn, home, task_id, ts, project=project)
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if next_state == "canceled" and cur_state != "canceled":
            notify_parent_on_child_terminal_in_tx(conn, home, updated, ts)
        _emit_task_mutation(
            conn, home, row["lead_name"], task_id, "updated",
            {
                "leadName": updated["lead_name"], "parentId": updated["parent_id"], "sortOrder": int(updated["sort_order"] or 0),
                "code": updated["code"], "title": updated["title"],
                "shortTitle": str(updated["short_title"] or ""),
                "state": next_state, "version": int(updated["version"] or 1),
                "taskType": updated["task_type"],
                "verificationLevel": updated["verification_level"], "summaryPath": updated["summary_path"],
                "updatedAtMs": ts,
            },
            ts, epoch=int(lease_epoch or 0), expected_revision=str(updated["revision"] or ""), project=project,
        )
    out = row_to_task(updated)
    if reopened_ancestors:
        out["reopenedAncestors"] = reopened_ancestors
    if cascade_canceled:
        out["cascadeCanceled"] = cascade_canceled
    return out


def complete_task(
    conn: sqlite3.Connection, home: str | Path, task_id: str, *,
    state: str = "done", state_note: str | None = None,
    expected_version: int | None = None, current_revision: str = "",
    force: bool = False, cascade: bool = False, lease_epoch: int | None = None, project: bool = True,
) -> dict[str, Any] | None:
    """Complete (`done`) or cancel (`canceled`) a task through strict 6-state & evidence gates."""
    target_state = normalize_task_state(state, default="done")
    if target_state not in TERMINAL_TASK_STATES:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid completion state: {state!r} (expected done or canceled)")

    ts = now_ms()
    updated_dict: dict[str, Any] | None = None
    with tx(conn):
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        if lease_epoch is not None:
            verify_lease(conn, "task", task_id, epoch=int(lease_epoch), now_ms_val=ts)

        cur_state = normalize_task_state(row["state"])
        _check_expected_version(row, task_id, cur_state, expected_version)
        if target_state == "done":
            assert_no_open_children_for_done(conn, task_id)
            assert_no_pending_decisions_for_task(conn, task_id)
        validate_task_transition(cur_state, target_state, allow_complete=True, task_id=task_id)
        cascade_canceled = (
            handle_cancel_with_children_in_tx(conn, home, row, ts, cascade=cascade, project=project)
            if (target_state == "canceled" and cur_state != "canceled") else []
        )

        next_level = str(row["verification_level"] or "UNVERIFIED")
        eff_rev = str(current_revision or "").strip() or str(row["revision"] or "")
        if target_state == "done":
            gate = enforce_completion_gate(conn, task_id, home=home, current_revision=str(current_revision or "").strip(), force=force)
            next_level = "ACCEPTED" if (gate["level"] in ("TEST_VERIFIED", "RUNTIME_VERIFIED", "ACCEPTED") and not gate["bypassed"]) else gate["level"]

        next_note = normalize_state_note(state_note) if state_note is not None else str(row["state_note"] or "")
        conn.execute(
            "UPDATE tasks SET state = ?, state_note = ?, "
            "version = version + 1, verification_level = ?, revision = CASE WHEN ? != '' THEN ? ELSE revision END, "
            "completed_at_ms = ?, updated_at_ms = ? WHERE id = ?",
            (target_state, next_note, next_level, eff_rev, eff_rev, ts, ts, task_id),
        )
        if target_state == "canceled":
            cascade_cancel_task_decisions(conn, task_id, ts)
        task_lease = get_lease(conn, "task", task_id)
        if task_lease is not None and int(task_lease["expires_at_ms"]) > ts:
            release_lease(conn, home, "task", task_id, epoch=lease_epoch, force=(lease_epoch is None), now_ms_val=ts)
        remaining_leases, teardown_warning = check_remaining_teardown_leases(conn, str(row["lead_name"] or ""), now_ms_val=ts)
        updated_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if cur_state not in TERMINAL_TASK_STATES:
            notify_parent_on_child_terminal_in_tx(conn, home, updated_row, ts)
        updated_dict = row_to_task(updated_row)
        if cascade_canceled:
            updated_dict["cascadeCanceled"] = cascade_canceled
        if remaining_leases:
            updated_dict["remainingLeases"] = remaining_leases
            updated_dict["teardownWarning"] = teardown_warning
        _append_event_raw(
            conn, home, updated_dict["lead_name"], "task_completed",
            {
                "taskId": updated_dict["id"], "code": updated_dict["code"], "title": updated_dict["title"],
                "state": updated_dict["state"], "version": updated_dict["version"],
                "verificationLevel": updated_dict["verification_level"], "extRef": updated_dict["ext_ref"],
            },
            ts_ms=ts, bump=False,
        )
        _emit_task_mutation(
            conn, home, updated_dict["lead_name"], updated_dict["id"], target_state,
            {"leadName": updated_dict["lead_name"], "state": target_state, "version": updated_dict["version"], "verificationLevel": updated_dict["verification_level"]},
            ts, expected_revision=eff_rev, project=project,
        )
    if updated_dict is not None and not conn.in_transaction:
        from .extensions import trigger_async_pump_if_registered
        trigger_async_pump_if_registered(home, conn=conn)
    return updated_dict


def archive_task(
    conn: sqlite3.Connection, home: str | Path, task_id: str, *,
    expected_version: int | None = None, project: bool = True,
) -> dict[str, Any] | None:
    """Stamp `archived_at_ms` on a `done` task while keeping `state = 'done'`."""
    ts = now_ms()
    with tx(conn):
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        cur_state = normalize_task_state(row["state"])
        _check_expected_version(row, task_id, cur_state, expected_version)
        if cur_state != "done":
            raise KernelError(
                ERROR_INVALID_STATE_TRANSITION, f"仅允许将已完成（done）任务归档，当前状态：{cur_state}",
                details={"taskId": task_id, "from": cur_state, "to": "archived"},
            )
        conn.execute(
            "UPDATE tasks SET state = 'done', archived_at_ms = ?, version = version + 1, updated_at_ms = ? WHERE id = ?",
            (ts, ts, task_id),
        )
        _emit_task_mutation(
            conn, home, row["lead_name"], task_id, "archived",
            {"leadName": row["lead_name"], "state": "done", "archivedAtMs": ts}, ts, project=project,
        )
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return row_to_task(updated)


def archive_done_tasks(
    conn: sqlite3.Connection, home: str | Path, lead_name: str, *,
    before_ms: int | None = None, project: bool = True,
) -> list[dict[str, Any]]:
    """Batch-archive unarchived `done` tasks for `lead_name` without altering `state = 'done'`."""
    clean_lead = str(lead_name or "").strip()
    clauses, params = ["lead_name = ?", "state = 'done'", "archived_at_ms IS NULL"], [clean_lead]
    if before_ms is not None:
        clauses.append("COALESCE(completed_at_ms, updated_at_ms) <= ?"); params.append(int(before_ms))
    archived: list[dict[str, Any]] = []
    with tx(conn):
        rows = conn.execute(f"SELECT id FROM tasks WHERE {' AND '.join(clauses)} ORDER BY updated_at_ms ASC, id ASC", params).fetchall()
        for r in rows:
            item = archive_task(conn, home, str(r["id"]), project=False)
            if item is not None:
                archived.append(item)
        if archived and project: schedule_projection(conn, home, clean_lead)
    return archived
