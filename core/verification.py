"""Evidence-driven verification gate, git revision fingerprinting, and deterministic `run` recorder.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from .errors import ERROR_EVIDENCE_MISSING, ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError
from .schema import bump_rev, tx
from .store_comms import append_event as _append_event_raw
from .store_runs import append_outbox_event, check_remaining_teardown_leases, list_runs
from .utils import (
    EVIDENCE_KINDS,
    EVIDENCE_RESULTS,
    atomic_write_text,
    is_valid_instance_name,
    now_ms,
    resolve_home,
)

__all__ = [
    "REQUIRED_LEVEL_BY_TASK_TYPE",
    "VERIFICATION_RANK",
    "build_task_receipt",
    "compute_workspace_revision",
    "enforce_completion_gate",
    "evaluate_task_verification",
    "list_evidences",
    "record_evidence",
    "run_and_record_evidence",
]

VERIFICATION_RANK: dict[str, int] = {
    "UNVERIFIED": 0,
    "TEST_VERIFIED": 1,
    "RUNTIME_VERIFIED": 2,
    "ACCEPTED": 3,
}

REQUIRED_LEVEL_BY_TASK_TYPE: dict[str, str] = {
    "code": "TEST_VERIFIED",
    "ui": "RUNTIME_VERIFIED",
    "general": "UNVERIFIED",
    "investigation": "UNVERIFIED",
    "docs": "UNVERIFIED",
    "ops": "UNVERIFIED",
}


def _row_to_evidence(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "evidence_id": row["evidence_id"],
        "task_id": row["task_id"],
        "run_id": row["run_id"],
        "lead_name": row["lead_name"],
        "kind": row["kind"],
        "source": row["source"],
        "revision": row["revision"],
        "command": row["command"],
        "exit_code": row["exit_code"],
        "artifact_ref": row["artifact_ref"],
        "sha256": row["sha256"],
        "summary": row["summary"],
        "result": row["result"],
        "observed_at_ms": int(row["observed_at_ms"]),
    }


def compute_workspace_revision(cwd: str | Path | None = None) -> str:
    """Compute `<git HEAD>` plus dirty working-tree content digest; returns `""` outside git repos."""
    target = Path(cwd).expanduser().resolve() if cwd is not None and str(cwd).strip() else Path.cwd().resolve()
    if not target.is_dir():
        return ""
    try:
        head_proc = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if head_proc.returncode != 0:
        return ""
    head = head_proc.stdout.strip()
    if not head:
        return ""

    try:
        root_proc = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        repo_root = Path(root_proc.stdout.strip()) if root_proc.returncode == 0 and root_proc.stdout.strip() else target
        status_proc = subprocess.run(
            ["git", "-C", str(repo_root), "status", "--porcelain=v1", "-uall"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return head

    status_out = status_proc.stdout.rstrip("\r\n")
    if status_proc.returncode != 0 or not status_out:
        return head

    hasher = hashlib.sha256()
    hasher.update(status_out.encode("utf-8", errors="replace"))
    hasher.update(b"\0")

    try:
        diff_proc = subprocess.run(
            ["git", "-C", str(repo_root), "diff", "HEAD"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        if diff_proc.returncode == 0 and diff_proc.stdout:
            hasher.update(diff_proc.stdout)
            hasher.update(b"\0")
    except (OSError, subprocess.SubprocessError):
        pass

    for line in sorted(status_out.splitlines()):
        if len(line) < 4:
            continue
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        rel = rel.strip('"')
        full = repo_root / rel
        hasher.update(rel.encode("utf-8", errors="replace"))
        hasher.update(b"=")
        if full.is_file():
            try:
                data = full.read_bytes()
                hasher.update(hashlib.sha256(data).hexdigest().encode("ascii"))
            except OSError:
                hasher.update(b"<unreadable>")
        else:
            hasher.update(b"<missing>")
        hasher.update(b"\0")

    return f"{head}+dirty:{hasher.hexdigest()[:12]}"


def list_evidences(
    conn: sqlite3.Connection,
    *,
    task_id: str | None = None,
    run_id: str | None = None,
    lead_name: str | None = None,
    kind: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if task_id:
        clauses.append("task_id = ?")
        params.append(str(task_id).strip())
    if run_id:
        clauses.append("run_id = ?")
        params.append(str(run_id).strip())
    if lead_name:
        clauses.append("lead_name = ?")
        params.append(str(lead_name).strip())
    if kind:
        clauses.append("kind = ?")
        params.append(str(kind).strip().lower())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(int(limit), 500))
    rows = conn.execute(
        f"SELECT * FROM evidences {where} ORDER BY observed_at_ms DESC, evidence_id DESC LIMIT ?",
        [*params, safe_limit],
    ).fetchall()
    return [_row_to_evidence(r) for r in rows]


def _compact_output_lines(text: str, *, max_lines: int = 10) -> list[str]:
    raw_lines = [ln.rstrip() for ln in str(text or "").splitlines() if ln.strip()]
    if len(raw_lines) <= max_lines:
        return raw_lines
    return raw_lines[-max_lines:]


def record_evidence(
    conn: sqlite3.Connection,
    home: str | Path,
    *,
    task_id: str = "",
    run_id: str = "",
    lead_name: str = "",
    kind: str = "check",
    source: str = "cli_run",
    revision: str = "",
    command: str = "",
    exit_code: int | None = None,
    artifact_ref: str = "",
    summary: str = "",
    result: str | None = None,
    raw_output: str | None = None,
    observed_at_ms: int | None = None,
    evidence_id: str | None = None,
    bump: bool = True,
) -> dict[str, Any]:
    """Persist an evidence record into `evidences` and write raw output log (0600) by SHA-256."""
    clean_kind = str(kind or "check").strip().lower()
    if clean_kind not in EVIDENCE_KINDS:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid evidence kind: {kind!r}")
    if result is None:
        if exit_code is None:
            clean_result = "info"
        else:
            clean_result = "pass" if int(exit_code) == 0 else "fail"
    else:
        clean_result = str(result).strip().lower()
    if clean_result not in EVIDENCE_RESULTS:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid evidence result: {result!r}")

    ts = now_ms() if observed_at_ms is None else int(observed_at_ms)
    eid = str(evidence_id or "").strip() or f"ev-{uuid.uuid4().hex[:12]}"
    tid = str(task_id or "").strip()
    rid = str(run_id or "").strip()
    lead = str(lead_name or "").strip()
    rev = str(revision or "").strip()
    cmd_str = str(command or "").strip()
    sum_str = str(summary or "").strip()
    art_ref = str(artifact_ref or "").strip()

    if not lead and tid:
        trow = conn.execute("SELECT lead_name, current_run_id FROM tasks WHERE id = ?", (tid,)).fetchone()
        if trow is not None:
            lead = str(trow["lead_name"] or "")
            if not rid:
                rid = str(trow["current_run_id"] or "")

    digest_source = (
        raw_output
        if raw_output is not None
        else f"{cmd_str}\n{exit_code}\n{clean_result}\n{rev}\n{sum_str}"
    )
    sha256_hex = hashlib.sha256(digest_source.encode("utf-8", errors="replace")).hexdigest()

    log_path_str = ""
    if raw_output is not None:
        home_path = resolve_home(home)
        log_owner = lead if is_valid_instance_name(lead) else "_global"
        log_file = home_path / log_owner / "evidences" / f"{sha256_hex[:16]}.log"
        atomic_write_text(log_file, raw_output, mode=0o600)
        log_path_str = str(log_file)
        if not art_ref:
            art_ref = f"evidences/{sha256_hex[:16]}.log"

    with tx(conn):
        conn.execute(
            """
            INSERT INTO evidences (
                evidence_id, task_id, run_id, lead_name, kind, source, revision,
                command, exit_code, artifact_ref, sha256, summary, result, observed_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eid, tid, rid, lead, clean_kind, str(source or "cli_run").strip(), rev,
                cmd_str, int(exit_code) if exit_code is not None else None,
                art_ref, sha256_hex, sum_str, clean_result, ts,
            ),
        )
        if tid:
            trow = conn.execute("SELECT id, revision FROM tasks WHERE id = ?", (tid,)).fetchone()
            if trow is not None:
                eval_rev = rev or str(trow["revision"] or "")
                ev_state = evaluate_task_verification(conn, tid, current_revision=eval_rev)
                conn.execute(
                    """
                    UPDATE tasks
                    SET verification_level = ?,
                        revision = CASE WHEN ? != '' THEN ? ELSE revision END,
                        version = version + 1, updated_at_ms = ?
                    WHERE id = ?
                    """,
                    (ev_state["level"], rev, rev, ts, tid),
                )
        append_outbox_event(
            conn,
            entity_type="evidence",
            entity_id=eid,
            op="recorded",
            domain="metadata_only",
            expected_revision=rev,
            payload={
                "taskId": tid,
                "runId": rid,
                "leadName": lead,
                "kind": clean_kind,
                "result": clean_result,
                "sha256": sha256_hex,
            },
            created_at_ms=ts,
        )
        if bump:
            bump_rev(conn, home)
        row = conn.execute("SELECT * FROM evidences WHERE evidence_id = ?", (eid,)).fetchone()

    out = _row_to_evidence(row)
    if log_path_str:
        out["log_path"] = log_path_str
    return out


def evaluate_task_verification(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    current_revision: str = "",
) -> dict[str, Any]:
    """Derive `UNVERIFIED -> TEST_VERIFIED -> RUNTIME_VERIFIED -> ACCEPTED` from non-stale evidences.

    When `current_revision` is non-empty, any evidence whose `revision` differs is marked `stale=True`.
    """
    tid = str(task_id or "").strip()
    trow = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    if trow is None:
        raise KernelError(ERROR_NOT_FOUND, f"Task not found: {tid}")
    tkeys = trow.keys()
    task_type = str(trow["task_type"] or "general") if "task_type" in tkeys else "general"
    lifecycle = str(trow["lifecycle_state"] or "running") if "lifecycle_state" in tkeys else "running"
    cur_run = str(trow["current_run_id"] or "") if "current_run_id" in tkeys else ""
    expected_rev = str(current_revision or "").strip()

    rows = conn.execute(
        "SELECT * FROM evidences WHERE task_id = ? ORDER BY observed_at_ms DESC, evidence_id DESC",
        (tid,),
    ).fetchall()

    annotated: list[dict[str, Any]] = []
    valid_evidences: list[dict[str, Any]] = []
    stale_evidences: list[dict[str, Any]] = []
    failed_evidences: list[dict[str, Any]] = []
    latest_by_kind: dict[str, dict[str, Any]] = {}

    for row in rows:
        item = _row_to_evidence(row)
        stale = False
        stale_reason = ""
        if expected_rev and item["revision"] != expected_rev:
            stale = True
            stale_reason = "revision_mismatch"
        elif cur_run and item["run_id"] and item["run_id"] != cur_run:
            stale = True
            stale_reason = "superseded_run"
        item["stale"] = stale
        item["stale_reason"] = stale_reason
        annotated.append(item)
        if stale:
            stale_evidences.append(item)
            continue
        valid_evidences.append(item)
        if item["result"] == "fail":
            failed_evidences.append(item)
        if item["kind"] not in latest_by_kind:
            latest_by_kind[item["kind"]] = item

    has_test_pass = latest_by_kind.get("test", {}).get("result") == "pass"
    has_runtime_pass = latest_by_kind.get("runtime", {}).get("result") == "pass"
    has_manual_pass = latest_by_kind.get("manual", {}).get("result") == "pass"

    if has_manual_pass and (has_runtime_pass or has_test_pass or task_type not in ("code", "ui")):
        level = "ACCEPTED"
    elif has_runtime_pass:
        level = "RUNTIME_VERIFIED"
    elif has_test_pass:
        level = "TEST_VERIFIED"
    else:
        level = "UNVERIFIED"

    if (("state" in tkeys and trow["state"] == "done") or lifecycle in ("delivered", "archived")) and level in ("TEST_VERIFIED", "RUNTIME_VERIFIED"):
        level = "ACCEPTED"

    return {
        "task_id": tid, "task_type": task_type,
        "state": str(trow["state"] or "") if "state" in tkeys else ("done" if lifecycle in ("delivered", "archived") else ("canceled" if lifecycle == "cancelled" else "working")),
        "lifecycle_state": lifecycle,
        "current_revision": expected_rev,
        "level": level,
        "has_test_pass": has_test_pass,
        "has_runtime_pass": has_runtime_pass,
        "has_manual_pass": has_manual_pass,
        "valid_evidences": valid_evidences,
        "stale_evidences": stale_evidences,
        "failed_evidences": failed_evidences,
        "evidences": annotated,
    }


def enforce_completion_gate(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    home: str | Path | None = None,
    current_revision: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Enforce evidence-driven completion rules per `task_type` (`code` -> TEST, `ui` -> RUNTIME)."""
    ev_eval = evaluate_task_verification(conn, task_id, current_revision=current_revision)
    task_type = ev_eval["task_type"]
    required_level = REQUIRED_LEVEL_BY_TASK_TYPE.get(task_type, "UNVERIFIED")
    actual_level = ev_eval["level"]
    satisfied = VERIFICATION_RANK.get(actual_level, 0) >= VERIFICATION_RANK.get(required_level, 0)

    missing: list[str] = []
    if not satisfied:
        if task_type == "code":
            missing.append("缺少与当前代码版本匹配且通过的 test 证据（要求至少 TEST_VERIFIED）")
        elif task_type == "ui":
            missing.append("缺少与当前代码版本匹配且通过的 runtime 运行态证据（要求至少 RUNTIME_VERIFIED）")
        if ev_eval["stale_evidences"]:
            missing.append(f"存在 {len(ev_eval['stale_evidences'])} 条因代码变更或旧执行轮次已作废的过期证据，请重新运行验证")
        if ev_eval["failed_evidences"]:
            missing.append(f"存在 {len(ev_eval['failed_evidences'])} 条未通过的失败证据")

    if not satisfied:
        stale_brief = [
            {
                "evidenceId": e["evidence_id"],
                "kind": e["kind"],
                "revision": e["revision"],
                "reason": e["stale_reason"],
            }
            for e in ev_eval["stale_evidences"]
        ]
        if force:
            trow = conn.execute("SELECT lead_name FROM tasks WHERE id = ?", (task_id,)).fetchone()
            lead = str(trow["lead_name"] if trow is not None else "_global")
            payload = {
                "taskId": task_id,
                "taskType": task_type,
                "requiredLevel": required_level,
                "actualLevel": actual_level,
                "missing": missing,
                "staleEvidences": stale_brief,
                "currentRevision": ev_eval["current_revision"],
            }
            if home is not None:
                _append_event_raw(conn, home, lead, "completion_gate_bypassed", payload, bump=False)
            else:
                ts = now_ms()
                from .utils import jdumps, ms_to_iso
                conn.execute(
                    "INSERT INTO events(lead_name, ts_ms, iso, event_type, payload_json) VALUES (?, ?, ?, ?, ?)",
                    (lead, ts, ms_to_iso(ts), "completion_gate_bypassed", jdumps(payload)),
                )
            append_outbox_event(
                conn,
                entity_type="task",
                entity_id=task_id,
                op="completion_gate_bypassed",
                expected_revision=ev_eval["current_revision"],
                payload=payload,
            )
            return {
                **ev_eval,
                "required_level": required_level,
                "passed": True,
                "bypassed": True,
                "missing": missing,
            }
        raise KernelError(
            ERROR_EVIDENCE_MISSING,
            f"任务 {task_id}（type={task_type}）未通过证据门禁：{'；'.join(missing)}",
            details={
                "taskId": task_id,
                "taskType": task_type,
                "requiredLevel": required_level,
                "actualLevel": actual_level,
                "missing": missing,
                "staleEvidences": stale_brief,
                "currentRevision": ev_eval["current_revision"],
            },
        )

    return {
        **ev_eval,
        "required_level": required_level,
        "passed": True,
        "bypassed": False,
        "missing": [],
    }


def build_task_receipt(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    current_revision: str = "",
) -> dict[str, Any]:
    """Generate a structured delivery receipt combining task metadata, runs, and evidence audit."""
    tid = str(task_id or "").strip()
    trow = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    if trow is None:
        raise KernelError(ERROR_NOT_FOUND, f"Task not found: {tid}")
    tkeys = trow.keys()
    task_rev = str(trow["revision"] or "") if "revision" in tkeys else ""
    eff_rev = str(current_revision or "").strip() or task_rev
    ev_eval = evaluate_task_verification(conn, tid, current_revision=eff_rev)
    required_level = REQUIRED_LEVEL_BY_TASK_TYPE.get(ev_eval["task_type"], "UNVERIFIED")
    gate_satisfied = VERIFICATION_RANK.get(ev_eval["level"], 0) >= VERIFICATION_RANK.get(required_level, 0)
    missing: list[str] = []
    if not gate_satisfied:
        missing.append(f"requires {required_level}, current {ev_eval['level']}")
    runs = list_runs(conn, task_id=tid, limit=20)
    remaining_leases, teardown_warning = check_remaining_teardown_leases(
        conn, str(trow["lead_name"] or ""),
    )
    receipt = {
        "ok": True,
        "taskId": trow["id"],
        "code": trow["code"],
        "leadName": trow["lead_name"],
        "title": trow["title"],
        "taskType": ev_eval["task_type"],
        "status": trow["status"], "state": ev_eval["state"],
        "lifecycleState": ev_eval["lifecycle_state"],
        "verificationLevel": ev_eval["level"],
        "requiredLevel": required_level,
        "gateSatisfied": gate_satisfied,
        "missing": missing,
        "currentRevision": eff_rev,
        "taskRevision": task_rev,
        "currentRunId": str(trow["current_run_id"] or "") if "current_run_id" in tkeys else "",
        "runCount": len(runs),
        "latestRun": runs[0] if runs else None,
        "evidences": ev_eval["valid_evidences"],
        "staleEvidences": ev_eval["stale_evidences"],
        "remainingLeases": remaining_leases,
        "completedAtMs": trow["completed_at_ms"],
        "generatedAtMs": now_ms(),
    }
    if teardown_warning:
        receipt["teardownWarning"] = teardown_warning
    return receipt


def run_and_record_evidence(
    conn: sqlite3.Connection,
    home: str | Path,
    *,
    lead_name: str,
    command: list[str],
    task_id: str = "",
    run_id: str = "",
    kind: str = "check",
    cwd: str | Path | None = None,
    timeout_sec: int = 600,
) -> dict[str, Any]:
    """Deterministically execute `command`, store SHA-256 log + DB evidence, return compact JSON."""
    clean_lead = str(lead_name or "").strip()
    if not clean_lead:
        raise KernelError(ERROR_INVALID_ARGS, "--lead is required for `run`")
    if not command:
        raise KernelError(ERROR_INVALID_ARGS, "Command arguments after `--` must not be empty")

    work_dir = Path(cwd).expanduser().resolve() if cwd is not None and str(cwd).strip() else Path.cwd().resolve()
    if not work_dir.is_dir():
        raise KernelError(ERROR_INVALID_ARGS, f"Working directory does not exist: {work_dir}")

    revision = compute_workspace_revision(work_dir)
    t_start = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            command,
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1, int(timeout_sec)),
            check=False,
        )
        exit_code = int(proc.returncode)
        stdout_text = proc.stdout or ""
        stderr_text = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        stdout_text = (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
        stderr_text = (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
        stderr_text = f"{stderr_text}\n[timeout after {timeout_sec}s]".strip()
    duration_ms = int(round((time.monotonic() - t_start) * 1000))

    cmd_display = " ".join(shlex.quote(tok) for tok in command)
    combined_parts = [f"$ {cmd_display}", f"# cwd: {work_dir}", f"# revision: {revision or '(non-git)'}", f"# exit_code: {exit_code}"]
    if stdout_text:
        combined_parts.append("--- stdout ---\n" + stdout_text.rstrip("\n"))
    if stderr_text:
        combined_parts.append("--- stderr ---\n" + stderr_text.rstrip("\n"))
    full_log = "\n".join(combined_parts) + "\n"

    tail_source = (stdout_text + ("\n" + stderr_text if stderr_text else "")).strip()
    summary_lines = _compact_output_lines(tail_source, max_lines=10)
    if not summary_lines:
        summary_lines = [f"exit_code={exit_code} (no output)"]
    compact_summary = "\n".join(summary_lines[:10])

    ev = record_evidence(
        conn,
        home,
        task_id=task_id,
        run_id=run_id,
        lead_name=clean_lead,
        kind=kind,
        source="cli_run",
        revision=revision,
        command=cmd_display,
        exit_code=exit_code,
        summary=compact_summary,
        result="pass" if exit_code == 0 else "fail",
        raw_output=full_log,
    )
    return {
        "ok": True,
        "evidence_id": ev["evidence_id"],
        "task_id": ev["task_id"],
        "run_id": ev["run_id"],
        "lead_name": ev["lead_name"],
        "kind": ev["kind"],
        "command": ev["command"],
        "exit_code": exit_code,
        "result": ev["result"],
        "timed_out": timed_out,
        "revision": revision,
        "sha256": ev["sha256"],
        "summary": compact_summary,
        "summary_lines": summary_lines[:10],
        "artifact_ref": ev["artifact_ref"],
        "log_path": ev.get("log_path", ""),
        "observed_at_ms": ev["observed_at_ms"],
        "duration_ms": duration_ms,
    }
