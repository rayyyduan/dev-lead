"""Single authoritative 5-state Watchdog reconciliation engine.

Evaluates active DB tasks against disk `reports/<code|id>.summary.md`, DAG dependencies,
and elapsed runtime in strict precedence:
  `ready_to_collect > blocked > next_ready > stalled > active`

Pure read — never mutates DB or disk.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from .store import append_event, list_decisions, list_tasks
from .task_titles import derive_short_title
from .utils import is_valid_instance_name, jloads, now_ms, parse_timestamp_ms, resolve_home

DEFAULT_STALL_MINUTES = 25
DEFAULT_STALL_THRESHOLD_MS = DEFAULT_STALL_MINUTES * 60 * 1000
DEFAULT_ORPHAN_WINDOW_MS = 24 * 60 * 60 * 1000

_STARTED_TOKEN_RE = re.compile(
    r"`?\bstarted\s*[:：]\s*(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?|\d{2}-\d{2}\s+\d{2}:\d{2})`?",
    re.IGNORECASE,
)
_SUMMARY_PATH_RE = re.compile(r"(?:^|[\s(`\"'[：:/])(reports/[^\s)`\"'<>|，。；;\\]+?\.summary\.md)")
_AGENT_TOKEN_RE = re.compile(r"\bagent=([A-Za-z0-9._/-]+)", re.IGNORECASE)
_QUEUED_MARKER_RE = re.compile(r"(?:排期中|待启动|\bqueued\b)", re.IGNORECASE)
_EXEC_PARENT_RE = re.compile(r"^((?:T|P|D)\d+)-\d+$", re.IGNORECASE)
_EXEC_ID_RE = re.compile(r"\b((?:T|P|D)\d+-\d+)\b", re.IGNORECASE)
_TASK_ID_RE = re.compile(r"\b((?:T|P|D)\d+(?:-\d+)?)\b", re.IGNORECASE)
_DEP_ID_LIST = r"(?:(?:T|P|D)\d+(?:-\d+)?|D-[0-9a-f]{6})\b(?:(?:\s*[,，、;；]\s*|\s+)(?:(?:T|P|D)\d+(?:-\d+)?|D-[0-9a-f]{6})\b)*"
_DEP_TAG_RE = re.compile(
    rf"`\s*\b(?:after|blocked[_-]?by)\s*[:：]\s*({_DEP_ID_LIST})\s*`|\b(?:after|blocked[_-]?by)\s*[:：]\s*({_DEP_ID_LIST})",
    re.IGNORECASE,
)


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


def extract_depends_on(raw_text: str) -> list[str]:
    if not raw_text:
        return []
    deps: list[str] = []
    seen: set[str] = set()
    for match in _DEP_TAG_RE.finditer(raw_text):
        raw_list = match.group(1) or match.group(2) or ""
        for tok in re.split(r"[\s,，、;；]+", raw_list):
            cleaned = tok.strip()
            if not cleaned:
                continue
            norm = f"D-{cleaned[2:].lower()}" if re.match(r"^d-[0-9a-f]{6}$", cleaned, re.I) else cleaned.upper()
            if norm.lower() not in seen:
                seen.add(norm.lower())
                deps.append(norm)
    return deps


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
    """Return recent `reports/*.summary.md` previews compatible with v0.4.0 `/api/overview`."""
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
    raw_text: str,
    explicit_path: str | None,
    by_exact: dict[str, dict[str, Any]],
    by_lower: dict[str, dict[str, Any]],
    by_base: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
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
    if code and "-" not in code:
        prefix = f"{code.lower()}-"
        for exec_id in _EXEC_ID_RE.findall(raw_text):
            if exec_id.lower().startswith(prefix) and exec_id.lower() in by_base:
                return by_base[exec_id.lower()]
    if code:
        return None
    for exec_id in _EXEC_ID_RE.findall(raw_text):
        if exec_id.lower() in by_base:
            return by_base[exec_id.lower()]
    for cand_id in _TASK_ID_RE.findall(raw_text):
        if cand_id.lower() in by_base:
            return by_base[cand_id.lower()]
    return None


def _normalize_dep_list(task: dict[str, Any], raw_text: str) -> list[str]:
    explicit = task.get("depends_on")
    raw_deps = list(explicit) if isinstance(explicit, list) else []
    if not raw_deps:
        return extract_depends_on(raw_text)
    out: list[str] = []
    seen: set[str] = set()
    for dep in raw_deps:
        cleaned = str(dep or "").strip()
        if not cleaned:
            continue
        norm = f"D-{cleaned[2:].lower()}" if re.match(r"^d-[0-9a-f]{6}$", cleaned, re.I) else cleaned.upper()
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
    stalled_tasks = [t for t in (health.get("tasks") or []) if t.get("healthStatus") == "stalled"]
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


def _compute_health_observation(
    *,
    task: dict[str, Any],
    latest_run: dict[str, Any] | None,
    is_waiting: bool,
    elapsed_ms: int | None,
    threshold: int,
    resolved_now: int,
) -> tuple[str, int | None]:
    """Derive honest 5-state `health_observation` (`observed_running`/`idle`/`unreachable`/`unknown`/`overdue`)."""
    if latest_run is not None:
        last_seen_ms = int(latest_run["last_seen_ms"])
        run_status = str(latest_run.get("status") or "")
        consec_err = int(latest_run.get("consecutive_errors") or 0)
        next_check = latest_run.get("next_check_ms")
        if run_status == "running":
            if consec_err >= 3:
                return "unreachable", last_seen_ms
            if isinstance(next_check, int) and resolved_now > next_check:
                return "overdue", last_seen_ms
            if (resolved_now - last_seen_ms) >= threshold:
                return "overdue", last_seen_ms
            return "observed_running", last_seen_ms
        if run_status == "failed":
            return ("unreachable" if consec_err >= 3 else "idle"), last_seen_ms
        return "idle", last_seen_ms

    lifecycle = str(task.get("lifecycle_state") or "")
    if is_waiting or lifecycle in ("captured", "queued", "waiting_decision", "waiting_external"):
        return "idle", None
    if elapsed_ms is not None and elapsed_ms >= threshold:
        return "overdue", None
    # Cannot verify live subagent status without a run heartbeat -> honestly report `unknown`.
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
    """Reconcile active DB tasks against disk `reports/*.summary.md`, DAG deps, runs, and elapsed time."""
    resolved_now = now_ms() if now_ms_val is None else int(now_ms_val)
    threshold = resolve_stall_threshold_ms(stall_threshold_ms)
    active_tasks = list_tasks(conn, lead_name, status="active")
    done_tasks = list_tasks(conn, lead_name, status="done")
    pending_decisions = list_decisions(conn, lead_name, status="pending")
    latest_runs = _load_latest_runs_by_task(conn, lead_name)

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
        raw_text = str(task.get("raw_text") or "").strip() or "\n".join(
            [str(task.get("title") or "").strip(), *(str(s).strip() for s in (task.get("sublines") or []))]
        ).strip()
        exp_sum = str(task.get("summary_path") or "").strip() or None
        if exp_sum and ".." in exp_sum:
            exp_sum = None
        if not exp_sum:
            sm = _SUMMARY_PATH_RE.search(raw_text)
            if sm and ".." not in sm.group(1):
                exp_sum = sm.group(1)
        agent_id = str(task.get("agent_id") or "").strip() or None
        if not agent_id:
            am = _AGENT_TOKEN_RE.search(raw_text)
            agent_id = am.group(1) if am else None
        task_id = str(task.get("code") or "").strip() or str(task.get("id") or "")
        prepared.append({
            "task": task,
            "raw_text": raw_text,
            "explicit_summary": exp_sum,
            "task_id": task_id,
            "agent_id": agent_id,
            "depends_on": _normalize_dep_list(task, raw_text),
        })

    tasks_out: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []
    matched_files_lower: set[str] = set()
    counts = {"ready_to_collect": 0, "blocked": 0, "next_ready": 0, "stalled": 0, "active": 0}

    for idx, item in enumerate(prepared):
        task, raw_text, exp_sum = item["task"], item["raw_text"], item["explicit_summary"]
        task_id, agent_id, depends_on = item["task_id"], item["agent_id"], item["depends_on"]
        title = str(task.get("title") or "").strip() or task_id
        matched = _match_summary(task, raw_text, exp_sum, by_exact, by_lower, by_base)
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
        is_waiting = bool(task.get("queued")) or bool(_QUEUED_MARKER_RE.search(raw_text)) or bool(_QUEUED_MARKER_RE.search(title)) or not agent_id

        latest_run = latest_runs.get(task["id"])
        eff_start: int | None = None
        start_src = "unknown"
        summary_anchor_ms: int | None = None
        if latest_run is not None and isinstance(latest_run.get("started_at_ms"), int):
            eff_start = int(latest_run["started_at_ms"])
            start_src = "run"
            summary_anchor_ms = eff_start
        elif isinstance(task.get("started_at_ms"), int):
            eff_start = int(task["started_at_ms"])
            start_src = str(task.get("started_source") or "explicit")
            summary_anchor_ms = eff_start
        else:
            sm = _STARTED_TOKEN_RE.search(raw_text)
            parsed_start = parse_timestamp_ms(sm.group(1), resolved_now) if sm else None
            if parsed_start is not None:
                eff_start, start_src = parsed_start, "explicit"
                summary_anchor_ms = parsed_start
            elif isinstance(task.get("created_at_ms"), int):
                eff_start, start_src = int(task["created_at_ms"]), "created"

        stale_summary_ignored: str | None = None
        if (
            matched is not None
            and summary_anchor_ms is not None
            and isinstance(matched.get("mtimeMs"), int)
            and matched["mtimeMs"] < summary_anchor_ms
        ):
            # Reject leftover same-name summary from an earlier run before this task/run started.
            stale_summary_ignored = matched["relPath"]
            matched = None

        elapsed_ms = max(0, resolved_now - eff_start) if eff_start is not None else None
        health_obs, last_seen_ms = _compute_health_observation(
            task=task,
            latest_run=latest_run,
            is_waiting=is_waiting,
            elapsed_ms=elapsed_ms,
            threshold=threshold,
            resolved_now=resolved_now,
        )
        ready_file: str | None = None
        ready_mtime: int | None = None

        if matched:
            status = "ready_to_collect"
            ready_file, ready_mtime = matched["relPath"], matched["mtimeMs"]
        elif depends_on and blocking_deps:
            status = "blocked"
        elif depends_on and not blocking_deps and is_waiting:
            status = "next_ready"
        elif elapsed_ms is not None and elapsed_ms >= threshold:
            status = "stalled"
        else:
            status = "active"
        counts[status] += 1

        consec_err = int((latest_run or {}).get("consecutive_errors") or 0)
        last_err = str((latest_run or {}).get("last_error") or "")
        enriched = {
            "id": task["id"],
            "taskId": task_id,
            "code": str(task.get("code") or ""),
            "title": title,
            "shortTitle": derive_short_title(title, short_title=str(task.get("short_title") or "")),
            "extRef": task.get("ext_ref") or None,
            "agentId": agent_id,
            "modelTier": task.get("model_tier") or None,
            "summaryPath": exp_sum,
            "dependsOn": depends_on,
            "blockingDeps": blocking_deps,
            "sublines": task.get("sublines") or [],
            "startedMs": eff_start,
            "startedSource": start_src,
            "elapsedMs": elapsed_ms,
            "healthStatus": status,
            "healthObservation": health_obs,
            "lastSeenMs": last_seen_ms,
            "currentRunId": str((latest_run or {}).get("run_id") or task.get("current_run_id") or "") or None,
            "lastError": last_err,
            "lifecycleState": str(task.get("lifecycle_state") or "running"),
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

        if status == "ready_to_collect":
            alerts.append({
                "kind": "ready_to_collect",
                "severity": "warn",
                "leadName": lead_name,
                "taskId": task_id,
                "title": title,
                "agentId": agent_id,
                "summaryFile": ready_file,
                "elapsedMs": elapsed_ms,
                "message": f"任务 {task_id or title} 的简报 {ready_file} 已落盘但仍在「进行中」，请及时核收",
            })
        elif status == "stalled":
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
