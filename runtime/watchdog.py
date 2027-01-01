"""Pure read-only Watchdog observation engine for active tasks and disk summaries.

Reads ONLY structured SQLite columns (`state`, `state_note`, `started_at_ms`, `summary_path`,
`agent_id`, `depends_on`, `task_runs`) plus disk `reports/*.summary.md` to emit pure
observation signals (`hasFreshSummary`, `blockingDeps`, `isStalled`, `runHealth`).
Never scrapes `raw_text` with regexes and never overrides authoritative 6-state `tasks.state`.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from core.store import ACTIVE_TASK_STATES, append_event, list_decisions, list_tasks
from core.task_state import normalize_task_state
from core.task_titles import normalize_short_title
from core.utils import is_valid_instance_name, jloads, now_ms, resolve_home

DEFAULT_STALL_MINUTES = 25
DEFAULT_STALL_THRESHOLD_MS = DEFAULT_STALL_MINUTES * 60 * 1000
DEFAULT_ORPHAN_WINDOW_MS = 24 * 60 * 60 * 1000

_EXEC_PARENT_RE = re.compile(r"^((?:T|P|D)\d+)-\d+$", re.IGNORECASE)
_DECISION_DEP_RE = re.compile(r"^d-[0-9a-f]{6}$", re.IGNORECASE)


def resolve_stall_threshold_ms(override_ms: int | float | None = None) -> int:
    if isinstance(override_ms, (int, float)) and not isinstance(override_ms, bool) and math.isfinite(override_ms) and override_ms > 0:
        return int(round(override_ms))
    raw = os.environ.get("DEV_LEAD_STALL_MINUTES", "").strip()
    if raw:
        try:
            minutes = float(raw)
            if math.isfinite(minutes) and minutes > 0:
                return int(round(minutes * 60 * 1000))
        except ValueError:
            pass
    return DEFAULT_STALL_THRESHOLD_MS


def _normalize_summary_entry(raw_file: str, mtime_ms: int | None = None) -> dict[str, Any] | None:
    trimmed = str(raw_file or "").strip()
    if not trimmed or ".." in trimmed:
        return None
    fname = Path(trimmed).name
    if not fname or fname.startswith(".") or not fname.endswith(".summary.md"):
        return None
    base_id = fname[: -len(".summary.md")]
    if not base_id:
        return None
    return {"file": fname, "relPath": f"reports/{fname}", "baseId": base_id, "mtimeMs": mtime_ms}


def scan_summary_files(home: str | Path, lead_name: str) -> list[dict[str, Any]]:
    if not is_valid_instance_name(lead_name):
        return []
    reports_dir = resolve_home(home) / lead_name / "reports"
    if not reports_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    try:
        for p in sorted(reports_dir.iterdir(), key=lambda item: item.name):
            if not p.is_file() or p.name.startswith(".") or not p.name.endswith(".summary.md"):
                continue
            try:
                mtime_ms = int(round(p.stat().st_mtime * 1000))
            except OSError:
                mtime_ms = None
            entry = _normalize_summary_entry(p.name, mtime_ms)
            if entry:
                out.append(entry)
    except OSError:
        return []
    return out


def read_recent_summaries(home: str | Path, lead_name: str, limit: int = 4) -> list[dict[str, Any]]:
    """Return recent `reports/*.summary.md` previews compatible with `/api/overview`."""
    if not is_valid_instance_name(lead_name):
        return []
    reports_dir = resolve_home(home) / lead_name / "reports"
    if not reports_dir.is_dir():
        return []
    items: list[tuple[int, str, Path]] = []
    try:
        for p in reports_dir.iterdir():
            if not p.is_file() or p.name.startswith(".") or not p.name.endswith(".summary.md"):
                continue
            try:
                mtime = int(round(p.stat().st_mtime * 1000))
            except OSError:
                continue
            items.append((mtime, p.name, p))
    except OSError:
        return []

    items.sort(key=lambda t: (-t[0], t[1]))
    results: list[dict[str, Any]] = []
    for mtime_ms, fname, full in items[: max(0, int(limit))]:
        base_id = fname[: -len(".summary.md")]
        report_file: str | None = None
        if base_id and not base_id.startswith("."):
            candidate = reports_dir / f"{base_id}.md"
            if candidate.is_file():
                report_file = f"reports/{base_id}.md"
        try:
            preview = "\n".join(full.read_text(encoding="utf-8", errors="ignore").strip().splitlines()[:8])
        except OSError:
            preview = ""
        results.append({"file": fname, "mtimeMs": mtime_ms, "preview": preview, "reportFile": report_file})
    return results


def _add_id_and_parent(target: set[str], raw_id: str | None) -> None:
    cleaned = str(raw_id or "").strip()
    if not cleaned:
        return
    target.add(cleaned.lower())
    m = _EXEC_PARENT_RE.match(cleaned)
    if m:
        target.add(m.group(1).lower())


def _match_summary(
    task: dict[str, Any],
    explicit_path: str | None,
    by_exact: dict[str, dict[str, Any]],
    by_lower: dict[str, dict[str, Any]],
    by_base: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Match a summary strictly by explicit `summary_path` or exact `code`/`id`."""
    if explicit_path:
        parsed = _normalize_summary_entry(explicit_path)
        if not parsed:
            return None
        return by_exact.get(parsed["file"]) or by_lower.get(parsed["file"].lower())
    code = str(task.get("code") or "").strip()
    tid = str(task.get("id") or "").strip()
    for cand in (code, tid):
        if cand and cand.lower() in by_base:
            return by_base[cand.lower()]
    return None


def _normalize_dep_list(task: dict[str, Any]) -> list[str]:
    explicit = task.get("depends_on")
    if not isinstance(explicit, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for dep in explicit:
        cleaned = str(dep or "").strip()
        if not cleaned:
            continue
        norm = f"D-{cleaned[2:].lower()}" if _DECISION_DEP_RE.match(cleaned) else cleaned.upper()
        if norm.lower() not in seen:
            seen.add(norm.lower())
            out.append(norm)
    return out


def emit_stalled_task_events(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    health: dict[str, Any],
    *,
    cooldown_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Persist deduplicated `task_stalled` events for stalled tasks discovered by Watchdog."""
    stalled_tasks = [t for t in (health.get("tasks") or []) if t.get("isStalled") or t.get("healthStatus") == "stalled"]
    if not stalled_tasks:
        return []

    ref_ms = int(health.get("nowMs") or now_ms())
    eff_cooldown = int(cooldown_ms) if cooldown_ms is not None else max(
        int(health.get("stallThresholdMs") or DEFAULT_STALL_THRESHOLD_MS),
        30 * 60 * 1000,
    )
    recent_rows = conn.execute(
        "SELECT ts_ms, payload_json FROM events WHERE lead_name = ? AND event_type = 'task_stalled' "
        "ORDER BY ts_ms DESC, id DESC LIMIT 100",
        (lead_name.strip(),),
    ).fetchall()
    last_emitted_by_task: dict[str, int] = {}
    for row in recent_rows:
        payload = jloads(row["payload_json"], {})
        if not isinstance(payload, dict):
            continue
        tid = str(payload.get("id") or payload.get("taskId") or "").strip()
        if tid and tid not in last_emitted_by_task:
            last_emitted_by_task[tid] = int(row["ts_ms"])

    alerts_by_id = {
        str(a.get("taskId") or ""): a for a in (health.get("alerts") or []) if a.get("kind") == "stalled"
    }
    emitted: list[dict[str, Any]] = []
    for task in stalled_tasks:
        db_id = str(task.get("id") or "").strip()
        display_id = str(task.get("taskId") or db_id).strip()
        prev_ts = last_emitted_by_task.get(db_id) or last_emitted_by_task.get(display_id)
        started_ms = task.get("startedMs")
        if prev_ts is not None:
            within_cooldown = (ref_ms - prev_ts) < eff_cooldown
            since_start = isinstance(started_ms, int) and prev_ts >= started_ms
            if within_cooldown or since_start:
                continue
        alert = alerts_by_id.get(display_id) or {}
        ev = append_event(
            conn,
            home,
            lead_name,
            "task_stalled",
            {
                "id": db_id,
                "taskId": display_id,
                "code": str(task.get("code") or ""),
                "title": str(task.get("title") or display_id),
                "agentId": task.get("agentId"),
                "elapsedMs": task.get("elapsedMs"),
                "message": str(alert.get("message") or f"任务 {display_id} 疑似停滞"),
            },
            ts_ms=ref_ms,
            bump=False,
        )
        emitted.append(ev)
        if db_id:
            last_emitted_by_task[db_id] = ref_ms
    return emitted


def _load_latest_runs_by_task(conn: sqlite3.Connection, lead_name: str) -> dict[str, dict[str, Any]]:
    """Pure read of the newest `task_runs` record per task for `lead_name` (safe on legacy DBs)."""
    try:
        rows = conn.execute(
            "SELECT * FROM task_runs WHERE lead_name = ? ORDER BY started_at_ms DESC, run_id DESC",
            (lead_name.strip(),),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    by_task: dict[str, dict[str, Any]] = {}
    for row in rows:
        tid = str(row["task_id"])
        if tid not in by_task:
            by_task[tid] = dict(row)
    return by_task


def _load_child_activity_by_parent(conn: sqlite3.Connection, parent_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Cross-lead child activity rollup so parents with active children are never falsely marked stalled."""
    clean_ids = [str(pid).strip() for pid in parent_ids if str(pid or "").strip()]
    if not clean_ids:
        return {}
    ph = ", ".join("?" for _ in clean_ids)
    try:
        rows = conn.execute(
            f"SELECT parent_id, COUNT(*) AS total_cnt, "
            f"SUM(CASE WHEN state NOT IN ('done', 'canceled') THEN 1 ELSE 0 END) AS active_cnt, "
            f"SUM(CASE WHEN state = 'done' THEN 1 ELSE 0 END) AS done_cnt, "
            f"MAX(CASE WHEN state IN ('done', 'canceled') THEN COALESCE(completed_at_ms, updated_at_ms) END) AS last_done_ms "
            f"FROM tasks WHERE parent_id IN ({ph}) GROUP BY parent_id",
            clean_ids,
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        str(r["parent_id"]): {
            "total": int(r["total_cnt"] or 0),
            "active": int(r["active_cnt"] or 0),
            "done": int(r["done_cnt"] or 0),
            "last_done_ms": int(r["last_done_ms"]) if isinstance(r["last_done_ms"], int) else None,
        }
        for r in rows
    }


def _compute_run_health(
    *,
    task_state: str,
    latest_run: dict[str, Any] | None,
    elapsed_ms: int | None,
    threshold: int,
    resolved_now: int,
    has_active_children: bool = False,
) -> tuple[str, int | None]:
    """Derive honest `runHealth` (`observed_running`/`idle`/`unreachable`/`unknown`/`overdue`)."""
    if latest_run is not None:
        last_seen_ms = int(latest_run["last_seen_ms"])
        run_status = str(latest_run.get("status") or "")
        consec_err = int(latest_run.get("consecutive_errors") or 0)
        next_check = latest_run.get("next_check_ms")
        if run_status == "running":
            if consec_err >= 3:
                return "unreachable", last_seen_ms
            if not has_active_children and isinstance(next_check, int) and resolved_now > next_check:
                return "overdue", last_seen_ms
            if not has_active_children and (resolved_now - last_seen_ms) >= threshold:
                return "overdue", last_seen_ms
            return "observed_running", last_seen_ms
        if run_status == "failed":
            return ("unreachable" if consec_err >= 3 else "idle"), last_seen_ms
        return "idle", last_seen_ms

    if task_state in ("planned", "waiting", "needs_you"):
        return "idle", None
    if has_active_children:
        return "observed_running", None
    if elapsed_ms is not None and elapsed_ms >= threshold:
        return "overdue", None
    return "unknown", None


def evaluate_instance_health(
    conn: sqlite3.Connection,
    home: str | Path,
    lead_name: str,
    *,
    now_ms_val: int | None = None,
    stall_threshold_ms: int | None = None,
    orphan_window_ms: int = DEFAULT_ORPHAN_WINDOW_MS,
    summary_files: list[dict[str, Any]] | None = None,
    emit_stalled_events: bool = False,
) -> dict[str, Any]:
    """Observe active DB tasks against disk summaries, structured DAG deps, runs, and elapsed time."""
    resolved_now = now_ms() if now_ms_val is None else int(now_ms_val)
    threshold = resolve_stall_threshold_ms(stall_threshold_ms)
    active_tasks = list_tasks(conn, lead_name, state=ACTIVE_TASK_STATES)
    done_tasks = list_tasks(conn, lead_name, state="done")
    pending_decisions = list_decisions(conn, lead_name, status="pending")
    latest_runs = _load_latest_runs_by_task(conn, lead_name)
    child_activity = _load_child_activity_by_parent(conn, [str(t["id"]) for t in active_tasks])

    raw_summaries = scan_summary_files(home, lead_name) if summary_files is None else summary_files
    summaries: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    for item in raw_summaries:
        entry = _normalize_summary_entry(
            item if isinstance(item, str) else (item.get("file") or item.get("relPath") or ""),
            None if isinstance(item, str) else item.get("mtimeMs"),
        )
        if entry and entry["file"].lower() not in seen_files:
            seen_files.add(entry["file"].lower())
            summaries.append(entry)

    by_exact = {s["file"]: s for s in summaries}
    by_lower = {s["file"].lower(): s for s in summaries}
    by_base = {s["baseId"].lower(): s for s in summaries}

    pending_dec_ids: set[str] = set()
    for dec in pending_decisions:
        _add_id_and_parent(pending_dec_ids, dec.get("decision_id"))
        _add_id_and_parent(pending_dec_ids, dec.get("id"))

    prepared: list[dict[str, Any]] = []
    for task in active_tasks:
        exp_sum = str(task.get("summary_path") or "").strip() or None
        if exp_sum and ".." in exp_sum:
            exp_sum = None
        agent_id = str(task.get("agent_id") or "").strip() or None
        task_id = str(task.get("code") or "").strip() or str(task.get("id") or "")
        prepared.append({
            "task": task,
            "state": normalize_task_state(task.get("state")),
            "explicit_summary": exp_sum,
            "task_id": task_id,
            "agent_id": agent_id,
            "depends_on": _normalize_dep_list(task),
        })

    tasks_out: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []
    matched_files_lower: set[str] = set()
    counts = {"ready_to_collect": 0, "blocked": 0, "next_ready": 0, "stalled": 0, "active": 0}

    for idx, item in enumerate(prepared):
        task, task_state, exp_sum = item["task"], item["state"], item["explicit_summary"]
        task_id, agent_id, depends_on = item["task_id"], item["agent_id"], item["depends_on"]
        title = str(task.get("title") or "").strip() or task_id
        matched = _match_summary(task, exp_sum, by_exact, by_lower, by_base)
        if matched:
            matched_files_lower.add(matched["file"].lower())
        elif exp_sum:
            pe = _normalize_summary_entry(exp_sum)
            if pe:
                matched_files_lower.add(pe["file"].lower())

        active_ids = set(pending_dec_ids)
        for j, other in enumerate(prepared):
            if j == idx:
                continue
            _add_id_and_parent(active_ids, other["task"].get("code"))
            _add_id_and_parent(active_ids, other["task"].get("id"))
            if other["explicit_summary"]:
                ps = _normalize_summary_entry(other["explicit_summary"])
                if ps and other["task_id"] and ps["baseId"].lower().startswith(f"{other['task_id'].lower()}-"):
                    _add_id_and_parent(active_ids, ps["baseId"])

        blocking_deps = [d for d in depends_on if d.lower() in active_ids]
        latest_run = latest_runs.get(task["id"])
        cact = child_activity.get(str(task["id"])) or {}
        total_children, active_children = int(cact.get("total") or 0), int(cact.get("active") or 0)
        has_active_children = active_children > 0
        all_children_done = bool(total_children > 0 and active_children == 0 and int(cact.get("done") or 0) > 0)
        eff_start: int | None = None
        start_src = "unknown"
        summary_anchor_ms: int | None = None
        if latest_run is not None and isinstance(latest_run.get("started_at_ms"), int):
            eff_start, start_src = int(latest_run["started_at_ms"]), "run"
            summary_anchor_ms = eff_start
        elif isinstance(task.get("started_at_ms"), int):
            eff_start, start_src = int(task["started_at_ms"]), str(task.get("started_source") or "explicit")
            summary_anchor_ms = eff_start
        elif isinstance(task.get("created_at_ms"), int):
            eff_start, start_src = int(task["created_at_ms"]), "created"
        last_done_ms = cact.get("last_done_ms")
        if all_children_done and task_state == "working" and isinstance(last_done_ms, int):
            if eff_start is None or last_done_ms > eff_start:
                eff_start, start_src = last_done_ms, "children_settled"

        stale_summary_ignored: str | None = None
        if (
            matched is not None
            and summary_anchor_ms is not None
            and isinstance(matched.get("mtimeMs"), int)
            and matched["mtimeMs"] < summary_anchor_ms
        ):
            stale_summary_ignored = matched["relPath"]
            matched = None

        elapsed_ms = max(0, resolved_now - eff_start) if eff_start is not None else None
        run_health, last_seen_ms = _compute_run_health(
            task_state=task_state, latest_run=latest_run, elapsed_ms=elapsed_ms,
            threshold=threshold, resolved_now=resolved_now, has_active_children=has_active_children,
        )
        has_fresh_summary = matched is not None
        ready_file = matched["relPath"] if matched else None
        ready_mtime = matched["mtimeMs"] if matched else None
        is_next_ready = bool(depends_on and not blocking_deps and task_state == "planned")
        is_stalled = bool(
            task_state == "working"
            and not has_active_children
            and not has_fresh_summary
            and not blocking_deps
            and elapsed_ms is not None
            and elapsed_ms >= threshold
        )

        # Compatibility observation label only — NEVER overrides authoritative `tasks.state`.
        if has_fresh_summary:
            obs_status = "ready_to_collect"
        elif depends_on and blocking_deps:
            obs_status = "blocked"
        elif is_next_ready:
            obs_status = "next_ready"
        elif is_stalled:
            obs_status = "stalled"
        else:
            obs_status = "active"
        counts[obs_status] += 1

        consec_err = int((latest_run or {}).get("consecutive_errors") or 0)
        last_err = str((latest_run or {}).get("last_error") or "")
        latest_run_status = str((latest_run or {}).get("status") or "")
        signals = {
            "hasFreshSummary": has_fresh_summary,
            "blockingDeps": blocking_deps,
            "isStalled": is_stalled,
            "runHealth": run_health,
            "latestRunStatus": latest_run_status,
            "consecutiveErrors": consec_err,
            "isNextReady": is_next_ready,
            "readySummaryFile": ready_file,
            "readySummaryMtimeMs": ready_mtime,
            "activeChildCount": active_children,
            "totalChildCount": total_children,
            "allChildrenDone": all_children_done,
        }
        enriched = {
            "id": task["id"],
            "taskId": task_id,
            "parentId": task.get("parent_id"),
            "sortOrder": int(task.get("sort_order") or 0),
            "code": str(task.get("code") or ""),
            "title": title,
            "shortTitle": normalize_short_title(task.get("short_title")),
            "state": task_state,
            "stateNote": str(task.get("state_note") or ""),
            "version": int(task.get("version") or 1),
            "extRef": task.get("ext_ref") or None,
            "agentId": agent_id,
            "modelTier": task.get("model_tier") or None,
            "summaryPath": exp_sum,
            "dependsOn": depends_on,
            "blockingDeps": blocking_deps,
            "startedMs": eff_start,
            "startedSource": start_src,
            "elapsedMs": elapsed_ms,
            "hasFreshSummary": has_fresh_summary,
            "isStalled": is_stalled,
            "runHealth": run_health,
            "signals": signals,
            "healthStatus": obs_status,
            "healthObservation": run_health,
            "lastSeenMs": last_seen_ms,
            "currentRunId": str((latest_run or {}).get("run_id") or task.get("current_run_id") or "") or None,
            "lastError": last_err,
            "taskType": str(task.get("task_type") or "general"),
            "verificationLevel": str(task.get("verification_level") or "UNVERIFIED"),
            "staleSummaryIgnored": stale_summary_ignored,
            "readySummaryFile": ready_file,
            "readySummaryMtimeMs": ready_mtime,
        }
        if consec_err >= 2:
            err_note = f"（最近报错：{last_err[:80]}）" if last_err else ""
            if consec_err >= 3:
                pivot_hint = f"已连续失败 {consec_err} 次{err_note}，请先列出已排除路径再换思路续派，避免重踩老坑"
            else:
                pivot_hint = f"已连续失败 {consec_err} 次{err_note}，建议换个排查或实现思路，勿原地重复重试"
            enriched["consecutiveErrors"] = consec_err
            enriched["pivotRecommended"] = True
            enriched["pivotHint"] = pivot_hint
        tasks_out.append(enriched)

        if has_fresh_summary:
            state_desc = "仍在「进行中」" if task_state == "working" else f"当前状态为「{task_state}」"
            alerts.append({
                "kind": "ready_to_collect",
                "severity": "warn",
                "leadName": lead_name,
                "taskId": task_id,
                "title": title,
                "agentId": agent_id,
                "summaryFile": ready_file,
                "elapsedMs": elapsed_ms,
                "message": f"任务 {task_id or title} 的简报 {ready_file} 已落盘但{state_desc}，请及时核收",
            })
        elif is_stalled:
            elapsed_min = round((elapsed_ms or 0) / 60_000)
            alerts.append({
                "kind": "stalled",
                "severity": "warn",
                "leadName": lead_name,
                "taskId": task_id,
                "title": title,
                "agentId": agent_id,
                "summaryFile": exp_sum,
                "elapsedMs": elapsed_ms,
                "startedSource": start_src,
                "message": f"任务 {task_id or title} 已运行约 {elapsed_min} 分钟且尚无就绪简报，疑似停滞，请检查子代理状态",
            })

    done_ids: set[str] = set()
    for dt in done_tasks:
        _add_id_and_parent(done_ids, dt.get("code"))
        _add_id_and_parent(done_ids, dt.get("id"))
        if dt.get("summary_path"):
            pe = _normalize_summary_entry(dt["summary_path"])
            if pe:
                done_ids.add(pe["baseId"].lower())
                done_ids.add(pe["file"].lower())

    orphans = [
        s for s in summaries
        if s["file"].lower() not in matched_files_lower
        and s["baseId"].lower() not in done_ids
        and s["file"].lower() not in done_ids
        and not (s["mtimeMs"] is not None and resolved_now - s["mtimeMs"] > orphan_window_ms)
    ]

    result = {
        "leadName": lead_name,
        "nowMs": resolved_now,
        "stallThresholdMs": threshold,
        "tasks": tasks_out,
        "readyToCollectCount": counts["ready_to_collect"],
        "stalledCount": counts["stalled"],
        "blockedCount": counts["blocked"],
        "nextReadyCount": counts["next_ready"],
        "activeCount": counts["active"],
        "orphanSummaries": orphans,
        "orphanSummaryCount": len(orphans),
        "needsAttention": bool(counts["ready_to_collect"] > 0 or counts["stalled"] > 0),
        "alertCount": counts["ready_to_collect"] + counts["stalled"],
        "alerts": alerts,
    }
    if emit_stalled_events and counts["stalled"] > 0:
        emit_stalled_task_events(conn, home, lead_name, result)
    return result
