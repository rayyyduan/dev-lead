"""Deliverable library index, read-only diagnostic bundler, and safe workspace tidier.

Absorbs MiniMax Bunny's `feedback-report.ts` and `space-tidy.service.ts` invariants:
  - Unified deliverable index (`reports/*.md` + `*.summary.md` + `evidences/*` + SQLite metadata).
  - Read-only 7-day tiered diagnostic bundle with hard `budget_ms` & `max_bytes` caps,
    explicit `pending[]` degradation on exhaustion, and secret/path redaction.
  - Safe workspace tidy (`dry_run=True` default) with Fail-Closed hard protection for
    active tasks, unexpired leases, active `owner_session`, and retention window.
  - Strict `os.lstat()` + `O_NOFOLLOW` symlink rejection across every filesystem walk.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any, Callable

from .errors import ERROR_INVALID_ARGS, ERROR_KERNEL, KernelError
from .memory_guard import redact_sensitive_obj, redact_sensitive_text
from .utils import atomic_write_text, is_valid_instance_name, jloads, ms_to_iso, now_ms, resolve_home

DEFAULT_DIAGNOSTIC_DAYS = 7
DEFAULT_BUDGET_MS = 1500
DEFAULT_MAX_BYTES = 512 * 1024
DEFAULT_RETENTION_DAYS = 14
_DAY_MS = 24 * 60 * 60 * 1000
_NON_LEAD_DIRS = frozenset({"plugins", "machines", "projects", "backups", "archive"})
_MEDIA_EXT_MAP = {
    ".mp4": "video", ".mov": "video", ".webm": "video",
    ".log": "log", ".txt": "log",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image",
    ".json": "json", ".jsonl": "json",
}
_TEMP_BACKUP_SUFFIXES = (".tmp", ".bak", ".orig", ".old")
_HOME_PATH_RE = re.compile(r"(?:/Users/|/home/)[^/\s\"'`]+")

__all__ = [
    "DEFAULT_BUDGET_MS", "DEFAULT_DIAGNOSTIC_DAYS", "DEFAULT_MAX_BYTES", "DEFAULT_RETENTION_DAYS",
    "collect_diagnostic_bundle", "list_library_items", "redact_secrets", "tidy_workspace",
]


def _redact_home_paths(text: str) -> str:
    return _HOME_PATH_RE.sub("<HOME>", text)


def redact_secrets(text: str) -> str:
    """Scrub API tokens, credentials, private keys, JWTs, and local user home prefixes."""
    return _redact_home_paths(redact_sensitive_text(str(text or ""), tagged=False))


def _redact_obj(obj: Any) -> Any:
    return redact_sensitive_obj(obj, tagged=False, text_transform=_redact_home_paths)


def _sanitize_path_ref(raw_path: str, home_path: Path) -> str:
    text = str(raw_path or "").strip()
    if not text:
        return ""
    home_prefix = str(home_path).rstrip("/") + "/"
    if text.startswith(home_prefix):
        return text[len(home_prefix):]
    user_prefix = str(Path.home()).rstrip("/") + "/"
    if text.startswith(user_prefix):
        return "<HOME>/" + text[len(user_prefix):]
    return redact_secrets(text)


def _lstat_safe(path: Path) -> tuple[os.stat_result | None, str | None]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, exc.strerror or str(exc)
    return (None, "symlink_skipped") if stat.S_ISLNK(st.st_mode) else (st, None)


def _is_within_home(path: Path, home_path: Path) -> bool:
    try:
        return path.resolve().is_relative_to(home_path)
    except OSError:
        return False


def _has_symlink_ancestor(path: Path, home_path: Path) -> bool:
    try:
        parts = path.relative_to(home_path).parts
    except ValueError:
        return True
    cur = home_path
    for part in parts:
        cur = cur / part
        st, err = _lstat_safe(cur)
        if err == "symlink_skipped":
            return True
        if st is None:
            return False
    return False


def _scan_dir_no_symlinks(
    directory: Path, home_path: Path, *, label_prefix: str, skipped: list[dict[str, Any]],
) -> list[tuple[str, Path, os.stat_result]]:
    if _has_symlink_ancestor(directory, home_path):
        skipped.append({"path": label_prefix or directory.name, "reason": "symlink_skipped"})
        return []
    st, err = _lstat_safe(directory)
    if err == "symlink_skipped":
        skipped.append({"path": label_prefix or directory.name, "reason": "symlink_skipped"})
        return []
    if st is None or not stat.S_ISDIR(st.st_mode) or not _is_within_home(directory, home_path):
        return []
    entries: list[tuple[str, Path, os.stat_result]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                child = directory / entry.name
                cst, cerr = _lstat_safe(child)
                if cerr == "symlink_skipped":
                    rel = f"{label_prefix}/{entry.name}" if label_prefix else entry.name
                    skipped.append({"path": rel, "reason": "symlink_skipped"})
                elif cst is not None and _is_within_home(child, home_path):
                    entries.append((entry.name, child, cst))
    except OSError:
        return []
    entries.sort(key=lambda item: item[0])
    return entries


def _safe_read_head(path: Path, home_path: Path, *, max_bytes: int = 4096) -> tuple[str | None, str | None]:
    if _has_symlink_ancestor(path, home_path):
        return None, "symlink_skipped"
    st, err = _lstat_safe(path)
    if err:
        return None, err
    if st is None or not stat.S_ISREG(st.st_mode) or not _is_within_home(path, home_path):
        return None, "not_regular_file"
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        if getattr(exc, "errno", None) == getattr(os, "ELOOP", 62):
            return None, "symlink_skipped"
        return None, exc.strerror or str(exc)
    try:
        return os.read(fd, max(1, int(max_bytes))).decode("utf-8", errors="replace"), None
    finally:
        os.close(fd)


def _validate_lead(lead_name: str) -> str:
    clean = str(lead_name or "").strip()
    if clean and not is_valid_instance_name(clean):
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid lead_name: {lead_name!r}")
    return clean


def _discover_leads(home_path: Path, conn: sqlite3.Connection | None, lead_name: str, skipped: list[dict[str, Any]]) -> list[str]:
    if lead_name:
        return [lead_name]
    leads: set[str] = set()
    if conn is not None:
        try:
            for (name,) in conn.execute("SELECT name FROM instances").fetchall():
                if is_valid_instance_name(str(name or "")):
                    leads.add(str(name))
        except sqlite3.OperationalError:
            pass
    for name, child, st in _scan_dir_no_symlinks(home_path, home_path, label_prefix="", skipped=skipped):
        if stat.S_ISDIR(st.st_mode) and name not in _NON_LEAD_DIRS and (is_valid_instance_name(name) or name == "_global"):
            if (child / "reports").exists() or (child / "evidences").exists() or name in leads:
                leads.add(name)
    return sorted(leads)


def _md_title_preview(text: str, fallback: str) -> tuple[str, str]:
    lines = [ln.strip() for ln in redact_secrets(text).splitlines() if ln.strip()]
    title = next((ln.lstrip("#").strip()[:120] for ln in lines[:5] if ln.startswith("#") and ln.lstrip("#").strip()), fallback)
    return title, "\n".join(lines[:6])[:400]


def _load_db_metadata(conn: sqlite3.Connection | None, lead_filter: str) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    tasks_by_key: dict[str, dict[str, Any]] = {}
    evidences: list[dict[str, Any]] = []
    if conn is None:
        return tasks_by_key, evidences
    params = (lead_filter,) if lead_filter else ()
    where = " WHERE lead_name = ?" if lead_filter else ""
    try:
        for r in conn.execute(
            f"SELECT id, lead_name, code, title, status, verification_level, revision, summary_path FROM tasks{where}",
            params,
        ).fetchall():
            info = {
                "id": str(r[0] or ""), "lead_name": str(r[1] or ""), "code": str(r[2] or ""),
                "title": str(r[3] or ""), "status": str(r[4] or ""),
                "verification_level": str(r[5] or "UNVERIFIED"), "revision": str(r[6] or ""),
            }
            lead = info["lead_name"]
            for key in (info["id"], info["code"]):
                if key:
                    tasks_by_key[f"{lead}:{key.lower()}"] = info
            sname = Path(str(r[7] or "")).name.lower()
            if sname.endswith(".summary.md"):
                tasks_by_key[f"{lead}:{sname[:-11]}"] = info
    except sqlite3.OperationalError:
        pass
    try:
        for r in conn.execute(
            "SELECT evidence_id, task_id, run_id, lead_name, kind, revision, command, artifact_ref, sha256, summary, result, observed_at_ms "
            f"FROM evidences{where} ORDER BY observed_at_ms DESC",
            params,
        ).fetchall():
            evidences.append({
                "evidence_id": str(r[0] or ""), "task_id": str(r[1] or ""), "run_id": str(r[2] or ""),
                "lead_name": str(r[3] or ""), "kind": str(r[4] or "check"), "revision": str(r[5] or ""),
                "command": str(r[6] or ""), "artifact_ref": str(r[7] or ""), "sha256": str(r[8] or ""),
                "summary": str(r[9] or ""), "result": str(r[10] or "info"), "observed_at_ms": int(r[11] or 0),
            })
    except sqlite3.OperationalError:
        pass
    return tasks_by_key, evidences


def _derive_level(ev: dict[str, Any], task_info: dict[str, Any] | None) -> str:
    if task_info and task_info.get("verification_level"):
        return str(task_info["verification_level"])
    if ev.get("result") == "pass":
        return "RUNTIME_VERIFIED" if ev.get("kind") == "runtime" else ("TEST_VERIFIED" if ev.get("kind") == "test" else "UNVERIFIED")
    return "UNVERIFIED"


def list_library_items(
    home: str | Path,
    conn: sqlite3.Connection | None = None,
    *,
    lead_name: str = "",
    kind: str = "",
    query: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    """Scan and aggregate `reports/*.md` (paired with `*.summary.md`) and `evidences/*`."""
    home_path, clean_lead = resolve_home(home), _validate_lead(lead_name)
    clean_kind, clean_query, safe_limit = str(kind or "").strip().lower(), str(query or "").strip(), max(1, min(int(limit), 500))
    skipped: list[dict[str, Any]] = []
    leads = _discover_leads(home_path, conn, clean_lead, skipped)
    tasks_by_key, db_evidences = _load_db_metadata(conn, clean_lead)

    ev_by_path: dict[tuple[str, str], dict[str, Any]] = {}
    matched_ev_ids: set[str] = set()
    for ev in db_evidences:
        ref = _sanitize_path_ref(ev["artifact_ref"], home_path)
        fname = Path(ref).name if ref else ""
        if fname and f"evidences/{fname}" in ref:
            ev_by_path.setdefault((ev["lead_name"] or "_global", fname), ev)

    items: list[dict[str, Any]] = []
    for lead in leads:
        grouped: dict[str, dict[str, tuple[Path, os.stat_result]]] = {}
        for name, full, st in _scan_dir_no_symlinks(home_path / lead / "reports", home_path, label_prefix=f"{lead}/reports", skipped=skipped):
            if not stat.S_ISREG(st.st_mode) or not name.endswith(".md"):
                continue
            slot, base = ("summary", name[:-11]) if name.endswith(".summary.md") else ("report", name[:-3])
            if base:
                grouped.setdefault(base, {})[slot] = (full, st)
        for base_id, pair in grouped.items():
            rep_e, sum_e = pair.get("report"), pair.get("summary")
            text, _ = _safe_read_head((sum_e or rep_e)[0], home_path, max_bytes=4096)
            title, preview = _md_title_preview(text or "", base_id)
            tinfo = tasks_by_key.get(f"{lead}:{base_id.lower()}")
            entries = [e for e in (rep_e, sum_e) if e is not None]
            items.append({
                "id": f"report:{lead}:{base_id}", "kind": "report", "lead_name": lead, "name": base_id,
                "title": title, "rel_path": f"{lead}/reports/{base_id}.md" if rep_e else f"{lead}/reports/{base_id}.summary.md",
                "summary_path": f"{lead}/reports/{base_id}.summary.md" if sum_e else "",
                "has_report": rep_e is not None, "has_summary": sum_e is not None,
                "size_bytes": sum(int(e[1].st_size) for e in entries),
                "mtime_ms": max(int(round(e[1].st_mtime * 1000)) for e in entries),
                "task_id": tinfo["id"] if tinfo else "", "verification_level": tinfo["verification_level"] if tinfo else "",
                "revision": tinfo["revision"] if tinfo else "", "preview": preview,
            })

        for name, full, st in _scan_dir_no_symlinks(home_path / lead / "evidences", home_path, label_prefix=f"{lead}/evidences", skipped=skipped):
            if not stat.S_ISREG(st.st_mode):
                continue
            ev = ev_by_path.get((lead, name))
            if ev is not None:
                matched_ev_ids.add(ev["evidence_id"])
            media_type = _MEDIA_EXT_MAP.get(Path(name).suffix.lower(), "file")
            tinfo = tasks_by_key.get(f"{lead}:{ev['task_id'].lower()}") if (ev and ev["task_id"]) else None
            preview = redact_secrets(ev["summary"]) if (ev and ev["summary"]) else ""
            if not preview and media_type in ("log", "json"):
                head, _ = _safe_read_head(full, home_path, max_bytes=1024)
                preview = redact_secrets((head or "").strip())[:300]
            items.append({
                "id": f"evidence:{ev['evidence_id']}" if ev else f"evidence:{lead}:{name}",
                "kind": "evidence", "evidence_kind": ev["kind"] if ev else ("runtime" if media_type == "video" else "artifact"),
                "media_type": media_type, "lead_name": lead, "name": name,
                "title": redact_secrets(ev["summary"] or ev["command"] or name) if ev else name,
                "rel_path": f"{lead}/evidences/{name}", "size_bytes": int(st.st_size),
                "mtime_ms": max(int(round(st.st_mtime * 1000)), int(ev["observed_at_ms"]) if ev else 0),
                "task_id": ev["task_id"] if ev else "", "run_id": ev["run_id"] if ev else "",
                "revision": ev["revision"] if ev else (tinfo["revision"] if tinfo else ""),
                "result": ev["result"] if ev else "", "verification_level": _derive_level(ev or {}, tinfo),
                "sha256": ev["sha256"] if ev else "", "preview": preview,
            })

    for ev in db_evidences:
        if ev["evidence_id"] in matched_ev_ids:
            continue
        ev_lead = ev["lead_name"] or "_global"
        safe_ref = _sanitize_path_ref(ev["artifact_ref"], home_path)
        tinfo = tasks_by_key.get(f"{ev_lead}:{ev['task_id'].lower()}") if ev["task_id"] else None
        items.append({
            "id": f"evidence:{ev['evidence_id']}", "kind": "evidence", "evidence_kind": ev["kind"],
            "media_type": _MEDIA_EXT_MAP.get(Path(safe_ref).suffix.lower(), "record") if safe_ref else "record",
            "lead_name": ev_lead, "name": Path(safe_ref).name if safe_ref else ev["evidence_id"],
            "title": redact_secrets(ev["summary"] or ev["command"] or ev["evidence_id"]),
            "rel_path": safe_ref, "size_bytes": 0, "mtime_ms": ev["observed_at_ms"],
            "task_id": ev["task_id"], "run_id": ev["run_id"],
            "revision": ev["revision"] or (tinfo["revision"] if tinfo else ""),
            "result": ev["result"], "verification_level": _derive_level(ev, tinfo),
            "sha256": ev["sha256"], "preview": redact_secrets(ev["summary"])[:300],
        })

    if clean_kind and clean_kind != "all":
        norm_k = {"reports": "report", "evidences": "evidence"}.get(clean_kind, clean_kind)
        items = [it for it in items if norm_k in (it["kind"], it.get("evidence_kind"), it.get("media_type"))]
    if clean_query:
        terms = [t.lower() for t in clean_query.split() if t.strip()]
        fields = ("name", "title", "lead_name", "rel_path", "task_id", "revision", "preview", "kind", "evidence_kind", "media_type", "verification_level")
        items = [it for it in items if all(t in " ".join(str(it.get(f, "")) for f in fields).lower() for t in terms)]

    items.sort(key=lambda it: (-int(it.get("mtime_ms", 0)), str(it.get("lead_name", "")), str(it.get("id", ""))))
    return {"ok": True, "lead_name": clean_lead, "kind": clean_kind, "query": clean_query, "total": len(items), "items": items[:safe_limit], "skipped": skipped}


def _json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def collect_diagnostic_bundle(
    home: str | Path,
    conn: sqlite3.Connection,
    *,
    lead_name: str = "",
    days: int = DEFAULT_DIAGNOSTIC_DAYS,
    budget_ms: int = DEFAULT_BUDGET_MS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    now_ms_fn: Callable[[], int] | None = None,
) -> dict[str, Any]:
    """Read-only tiered diagnostic bundle with hard `budget_ms` & `max_bytes` caps and explicit `pending[]`."""
    home_path, clean_lead = resolve_home(home), _validate_lead(lead_name)
    eff_days, eff_budget_ms, eff_max_bytes = int(days), int(budget_ms), int(max_bytes)
    if eff_days < 1 or eff_budget_ms < 0 or eff_max_bytes < 256:
        raise KernelError(ERROR_INVALID_ARGS, "Invalid bundle limits (days>=1, budget_ms>=0, max_bytes>=256)")

    wall_start = int(now_ms_fn()) if now_ms_fn is not None else now_ms()
    mono_start, window_start_ms = time.monotonic() * 1000.0, wall_start - eff_days * _DAY_MS
    elapsed_fn = (lambda: max(0, int(now_ms_fn()) - wall_start)) if now_ms_fn is not None else (lambda: max(0, int(time.monotonic() * 1000.0 - mono_start)))

    sections: dict[str, Any] = {}
    pending: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    used_bytes, timed_out, byte_limited = 0, False, False

    def _try_store(sec_name: str, payload: Any) -> None:
        nonlocal used_bytes, byte_limited
        redacted = _redact_obj(payload)
        size = _json_bytes({sec_name: redacted})
        if used_bytes + size <= eff_max_bytes:
            sections[sec_name], used_bytes = redacted, used_bytes + size
            return
        if isinstance(redacted, list):
            kept: list[Any] = []
            for idx, entry in enumerate(redacted):
                esz = _json_bytes(entry) + 2
                if used_bytes + esz > eff_max_bytes:
                    byte_limited = True
                    for ri, rem in enumerate(redacted[idx:], start=idx):
                        item_id = rem.get("id") or rem.get("run_id") or rem.get("rel_path") or str(ri) if isinstance(rem, dict) else str(ri)
                        pending.append({"section": sec_name, "item": str(item_id), "reason": "max_bytes_exceeded"})
                    break
                kept.append(entry)
                used_bytes += esz
            sections[sec_name] = kept
            return
        byte_limited = True
        pending.append({"section": sec_name, "item": sec_name, "reason": "max_bytes_exceeded"})

    lead_clause = " AND lead_name = ?" if clean_lead else ""
    lead_param: tuple[Any, ...] = (clean_lead,) if clean_lead else ()

    def _collect_summary() -> dict[str, Any]:
        return {
            "instances": int(conn.execute("SELECT COUNT(*) FROM instances" + (" WHERE name = ?" if clean_lead else ""), lead_param).fetchone()[0]),
            "active_tasks": int(conn.execute(f"SELECT COUNT(*) FROM tasks WHERE status = 'active'{lead_clause}", lead_param).fetchone()[0]),
            "pending_decisions": int(conn.execute(f"SELECT COUNT(*) FROM decisions WHERE status = 'pending'{lead_clause}", lead_param).fetchone()[0]),
            "active_leases": int(conn.execute("SELECT COUNT(*) FROM leases WHERE expires_at_ms > ?" + (" AND owner_lead = ?" if clean_lead else ""), (wall_start, *lead_param)).fetchone()[0]),
        }

    def _collect_tasks() -> list[dict[str, Any]]:
        rows = conn.execute(
            f"SELECT id, lead_name, code, title, status, lifecycle_state, verification_level, revision, updated_at_ms "
            f"FROM tasks WHERE (status = 'active' OR updated_at_ms >= ?){lead_clause} "
            "ORDER BY CASE WHEN status = 'active' THEN 0 WHEN lifecycle_state = 'failed' THEN 1 ELSE 2 END, updated_at_ms DESC LIMIT 60",
            (window_start_ms, *lead_param),
        ).fetchall()
        return [{"id": str(r[0]), "lead_name": str(r[1]), "code": str(r[2]), "title": str(r[3]), "status": str(r[4]), "lifecycle_state": str(r[5]), "verification_level": str(r[6]), "revision": str(r[7]), "updated_at_ms": int(r[8] or 0)} for r in rows]

    def _collect_failed_runs() -> list[dict[str, Any]]:
        rows = conn.execute(
            f"SELECT run_id, task_id, lead_name, status, consecutive_errors, last_error, started_at_ms, updated_at_ms "
            f"FROM task_runs WHERE (status = 'failed' OR consecutive_errors > 0) AND updated_at_ms >= ?{lead_clause} ORDER BY updated_at_ms DESC LIMIT 40",
            (window_start_ms, *lead_param),
        ).fetchall()
        return [{"run_id": str(r[0]), "task_id": str(r[1]), "lead_name": str(r[2]), "status": str(r[3]), "consecutive_errors": int(r[4] or 0), "last_error": str(r[5] or "")[:400], "started_at_ms": int(r[6] or 0), "updated_at_ms": int(r[7] or 0)} for r in rows]

    def _collect_decisions() -> list[dict[str, Any]]:
        rows = conn.execute(
            f"SELECT id, decision_id, lead_name, title, status, body, updated_at_ms "
            f"FROM decisions WHERE (status = 'pending' OR updated_at_ms >= ?){lead_clause} "
            "ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, updated_at_ms DESC LIMIT 40",
            (window_start_ms, *lead_param),
        ).fetchall()
        return [{"id": str(r[0]), "decision_id": str(r[1]), "lead_name": str(r[2]), "title": str(r[3]), "status": str(r[4]), "body": str(r[5] or "")[:400], "updated_at_ms": int(r[6] or 0)} for r in rows]

    def _collect_reports() -> list[dict[str, Any]]:
        nonlocal timed_out
        cands: list[tuple[int, int, str, Path, int]] = []
        for lead in _discover_leads(home_path, conn, clean_lead, skipped):
            for name, full, st in _scan_dir_no_symlinks(home_path / lead / "reports", home_path, label_prefix=f"{lead}/reports", skipped=skipped):
                if stat.S_ISREG(st.st_mode) and name.endswith(".md"):
                    mtime_ms = int(round(st.st_mtime * 1000))
                    if mtime_ms >= window_start_ms:
                        cands.append((0 if name.endswith(".summary.md") else 1, -mtime_ms, f"{lead}/reports/{name}", full, int(st.st_size)))
        cands.sort()
        out: list[dict[str, Any]] = []
        for idx, (_pri, neg_mtime, rel_path, full, size_b) in enumerate(cands[:40]):
            if elapsed_fn() >= eff_budget_ms:
                timed_out = True
                pending.extend({"section": "reports", "item": rem[2], "reason": "timeout"} for rem in cands[idx:40])
                break
            text, err = _safe_read_head(full, home_path, max_bytes=4096)
            if err:
                failures.append({"name": rel_path, "reason": err})
                continue
            title, preview = _md_title_preview(text or "", Path(rel_path).name)
            out.append({"rel_path": rel_path, "title": title, "preview": preview, "size_bytes": size_b, "mtime_ms": -neg_mtime})
        return out

    def _collect_events() -> list[dict[str, Any]]:
        rows = conn.execute(
            f"SELECT id, lead_name, ts_ms, event_type, payload_json FROM events WHERE ts_ms >= ?{lead_clause} ORDER BY ts_ms DESC, id DESC LIMIT 80",
            (window_start_ms, *lead_param),
        ).fetchall()
        return [{"id": int(r[0]), "lead_name": str(r[1]), "ts_ms": int(r[2] or 0), "event_type": str(r[3]), "payload": jloads(r[4], {})} for r in rows]

    stages = (("summary", _collect_summary), ("tasks", _collect_tasks), ("failed_runs", _collect_failed_runs), ("pending_decisions", _collect_decisions), ("reports", _collect_reports), ("events", _collect_events))
    for idx, (sec_name, fn) in enumerate(stages):
        if timed_out or elapsed_fn() >= eff_budget_ms:
            timed_out = True
            pending.extend({"section": rem_name, "item": rem_name, "reason": "timeout"} for rem_name, _ in stages[idx:])
            break
        try:
            _try_store(sec_name, fn())
        except Exception as exc:
            failures.append({"name": sec_name, "reason": str(exc)})

    end_wall = int(now_ms_fn()) if now_ms_fn is not None else now_ms()
    return {
        "ok": True, "schema_version": 1, "kind": "dev-lead-diagnostic-bundle", "lead_name": clean_lead,
        "window": {"days": eff_days, "start_ms": window_start_ms, "end_ms": wall_start},
        "collected_at_ms": end_wall, "elapsed_ms": elapsed_fn(), "budget_ms": eff_budget_ms,
        "max_bytes": eff_max_bytes, "used_bytes": used_bytes, "timed_out": timed_out, "byte_limited": byte_limited,
        "sections": sections, "pending": pending, "skipped": skipped, "failures": failures,
    }


def _build_protection_sets(conn: sqlite3.Connection, home_path: Path, ref_ms: int) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
    active_task_refs: dict[str, set[str]] = {}
    active_lease_refs: dict[str, set[str]] = {}
    owner_session_refs: dict[str, set[str]] = {}

    def _add(bucket: dict[str, set[str]], lead: str, raw: str) -> None:
        val = str(raw or "").strip()
        if not val:
            return
        slot = bucket.setdefault(lead or "*", set())
        slot.add(val.lower())
        norm = _sanitize_path_ref(val, home_path)
        if norm:
            slot.add(norm.lower())
            fname = Path(norm).name.lower()
            slot.add(fname)
            slot.add(fname[:-11] if fname.endswith(".summary.md") else Path(fname).stem.lower())

    active_task_ids: set[str] = set()
    leased_task_ids: set[str] = set()
    owner_sessions_by_lead: dict[str, set[str]] = {}
    owner_run_ids: set[str] = set()
    try:
        for r in conn.execute("SELECT id, lead_name, code, current_run_id, summary_path FROM tasks WHERE status = 'active'").fetchall():
            active_task_ids.add(str(r[0] or ""))
            for v in (r[0], r[2], r[3], r[4]):
                _add(active_task_refs, str(r[1] or ""), str(v or ""))
        for r in conn.execute("SELECT resource_type, resource_id, owner_session, owner_lead FROM leases WHERE expires_at_ms > ?", (ref_ms,)).fetchall():
            if r[0] == "task" and r[1]:
                leased_task_ids.add(str(r[1]))
            _add(active_lease_refs, str(r[3] or ""), str(r[1] or ""))
            _add(active_lease_refs, str(r[3] or ""), str(r[2] or ""))
            _add(active_lease_refs, "*", str(r[1] or ""))
        if leased_task_ids:
            ph = ",".join("?" for _ in leased_task_ids)
            for r in conn.execute(f"SELECT id, lead_name, code, current_run_id, summary_path FROM tasks WHERE id IN ({ph})", tuple(leased_task_ids)).fetchall():
                for v in (r[0], r[2], r[3], r[4]):
                    _add(active_lease_refs, str(r[1] or ""), str(v or ""))
        for lead, osess in conn.execute("SELECT name, owner_session FROM instances WHERE owner_session != ''").fetchall():
            owner_sessions_by_lead.setdefault(str(lead or ""), set()).add(str(osess or ""))
            _add(owner_session_refs, str(lead or ""), str(osess or ""))
        for rid, lead, sid, spath, st in conn.execute("SELECT run_id, lead_name, session_id, summary_path, status FROM task_runs").fetchall():
            lead_s, sid_s = str(lead or ""), str(sid or "")
            if st == "running":
                for v in (rid, sid_s, spath):
                    _add(active_task_refs, lead_s, str(v or ""))
            if sid_s and sid_s in owner_sessions_by_lead.get(lead_s, set()):
                if rid:
                    owner_run_ids.add(str(rid))
                for v in (rid, sid_s, spath):
                    _add(owner_session_refs, lead_s, str(v or ""))
        for tid, lead, aref, rid in conn.execute("SELECT task_id, lead_name, artifact_ref, run_id FROM evidences WHERE artifact_ref != ''").fetchall():
            tid_s, lead_s, aref_s, rid_s = str(tid or ""), str(lead or ""), str(aref or ""), str(rid or "")
            if tid_s in active_task_ids:
                _add(active_task_refs, lead_s, aref_s)
            if tid_s in leased_task_ids:
                _add(active_lease_refs, lead_s, aref_s)
            if rid_s in owner_run_ids:
                _add(owner_session_refs, lead_s, aref_s)
    except sqlite3.Error as exc:
        raise KernelError(
            ERROR_KERNEL,
            f"Refused to tidy workspace: failed to read active protection state ({exc})",
        ) from exc
    return active_task_refs, active_lease_refs, owner_session_refs


def _is_temp_or_backup(name: str) -> bool:
    low = name.lower()
    return not low.startswith("dev-lead.db") and (low.endswith(_TEMP_BACKUP_SUFFIXES) or low.endswith("~") or ".bak-" in low or ".bak." in low)


def _protection_reason(
    lead: str, rel_path: str, fname: str, mtime_ms: int, cutoff_ms: int,
    prot_maps: tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]],
) -> str | None:
    if mtime_ms > cutoff_ms:
        return "within_retention_window"
    low_name, rel_low = fname.lower(), rel_path.lower()
    stem = low_name[:-11] if low_name.endswith(".summary.md") else Path(low_name).stem
    for reason, ref_map in zip(("active_task", "active_lease", "active_owner_session"), prot_maps):
        tokens = ref_map.get(lead, set()) | ref_map.get("*", set())
        if rel_low in tokens or stem in tokens or low_name in tokens:
            return reason
        if any(len(tok) >= 2 and re.search(rf"(?:^|[-_./]){re.escape(tok)}(?:$|[-_./])", low_name) for tok in tokens):
            return reason
    return None


def tidy_workspace(
    home: str | Path,
    conn: sqlite3.Connection,
    *,
    lead_name: str = "",
    retention_days: int = DEFAULT_RETENTION_DAYS,
    dry_run: bool = True,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Identify (and when `dry_run=False`, compact/clean) stale orphan reports, temp backups, and logs."""
    home_path, clean_lead, eff_days = resolve_home(home), _validate_lead(lead_name), int(retention_days)
    if eff_days < 0:
        raise KernelError(ERROR_INVALID_ARGS, "retention_days must be >= 0")

    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    cutoff_ms = ref_ms - eff_days * _DAY_MS
    skipped: list[dict[str, Any]] = []
    leads = _discover_leads(home_path, conn, clean_lead, skipped)
    prot_maps = _build_protection_sets(conn, home_path, ref_ms)
    candidates: list[dict[str, Any]] = []
    protected: list[dict[str, Any]] = []

    def _inspect(lead: str, rel_path: str, full: Path, st: os.stat_result, category: str) -> None:
        mtime_ms = int(round(st.st_mtime * 1000))
        reason = _protection_reason(lead, rel_path, full.name, mtime_ms, cutoff_ms, prot_maps)
        if reason is not None:
            protected.append({"path": rel_path, "lead_name": lead, "category": category, "size_bytes": int(st.st_size), "mtime_ms": mtime_ms, "reason": reason})
        else:
            candidates.append({"path": rel_path, "lead_name": lead, "category": category, "size_bytes": int(st.st_size), "mtime_ms": mtime_ms, "action": "archive_and_compact" if category == "orphan_report" else "remove", "_full": full})

    for lead in leads:
        ldir = home_path / lead
        for name, full, st in _scan_dir_no_symlinks(ldir, home_path, label_prefix=lead, skipped=skipped):
            if stat.S_ISREG(st.st_mode) and _is_temp_or_backup(name):
                _inspect(lead, f"{lead}/{name}", full, st, "stale_temp_backup")
        for name, full, st in _scan_dir_no_symlinks(ldir / "reports", home_path, label_prefix=f"{lead}/reports", skipped=skipped):
            if stat.S_ISREG(st.st_mode):
                if _is_temp_or_backup(name):
                    _inspect(lead, f"{lead}/reports/{name}", full, st, "stale_temp_backup")
                elif name.endswith(".md"):
                    _inspect(lead, f"{lead}/reports/{name}", full, st, "orphan_report")
        for name, full, st in _scan_dir_no_symlinks(ldir / "evidences", home_path, label_prefix=f"{lead}/evidences", skipped=skipped):
            if stat.S_ISREG(st.st_mode):
                if _is_temp_or_backup(name):
                    _inspect(lead, f"{lead}/evidences/{name}", full, st, "stale_temp_backup")
                elif name.lower().endswith(".log"):
                    _inspect(lead, f"{lead}/evidences/{name}", full, st, "stale_log")

    reclaimable_bytes = sum(int(c["size_bytes"]) for c in candidates)
    digest_by_lead: dict[str, list[str]] = {}
    for cand in candidates:
        if cand["category"] == "orphan_report":
            head, _ = _safe_read_head(cand["_full"], home_path, max_bytes=1024)
            title, _ = _md_title_preview(head or "", cand["_full"].name)
            digest_by_lead.setdefault(cand["lead_name"], []).append(
                f"- `{cand['path']}` ({cand['size_bytes']}B, {ms_to_iso(cand['mtime_ms'])[:10]}): {title[:80]}"
            )

    cleaned: list[dict[str, Any]] = []
    archive_paths: list[str] = []
    archive_errors: list[dict[str, Any]] = []
    archive_blocked_leads: set[str] = set()
    freed_bytes = 0
    if not dry_run and candidates:
        for lead, lines in sorted(digest_by_lead.items()):
            archive_rel = f"{lead}/reports/archive/tidy-summary.md"
            archive_file = home_path / lead / "reports" / "archive" / "tidy-summary.md"
            if _has_symlink_ancestor(archive_file, home_path):
                skipped.append({"path": archive_rel, "reason": "symlink_skipped"})
                archive_blocked_leads.add(lead)
                archive_errors.append({"lead_name": lead, "path": archive_rel, "reason": "symlink_skipped"})
                continue
            try:
                existing = ""
                if archive_file.exists():
                    ex_text, ex_err = _safe_read_head(archive_file, home_path, max_bytes=64 * 1024)
                    if ex_err:
                        raise OSError(ex_err)
                    if ex_text:
                        existing = ex_text.rstrip("\n") + "\n\n"
                atomic_write_text(archive_file, f"{existing}## Tidy Archive ({ms_to_iso(ref_ms)[:19]})\n" + "\n".join(lines) + "\n", mode=0o600)
                archive_paths.append(archive_rel)
            except OSError as exc:
                reason = exc.strerror or str(exc) or "archive_write_failed"
                skipped.append({"path": archive_rel, "reason": reason})
                archive_blocked_leads.add(lead)
                archive_errors.append({"lead_name": lead, "path": archive_rel, "reason": reason})
        for cand in candidates:
            if cand["category"] == "orphan_report" and cand["lead_name"] in archive_blocked_leads:
                skipped.append({"path": cand["path"], "reason": "archive_blocked"})
                continue
            if _has_symlink_ancestor(cand["_full"], home_path):
                skipped.append({"path": cand["path"], "reason": "symlink_skipped"})
                continue
            st, err = _lstat_safe(cand["_full"])
            if not err and st is not None and stat.S_ISREG(st.st_mode):
                cand["_full"].unlink()
                freed_bytes += int(cand["size_bytes"])
                cleaned.append({k: v for k, v in cand.items() if k != "_full"})

    public_candidates = [{k: v for k, v in c.items() if k != "_full"} for c in candidates]
    summary_lines = [f"Tidy ({'dry-run' if dry_run else 'applied'}): {len(public_candidates)} candidates, {reclaimable_bytes}B reclaimable, {len(protected)} protected, {len(skipped)} skipped."]
    for _lead, lines in sorted(digest_by_lead.items()):
        summary_lines.extend(lines[:10])
    result: dict[str, Any] = {
        "ok": len(archive_errors) == 0, "dry_run": bool(dry_run), "lead_name": clean_lead, "retention_days": eff_days,
        "cutoff_ms": cutoff_ms, "candidate_count": len(public_candidates), "candidates": public_candidates,
        "protected_count": len(protected), "protected": protected, "skipped": skipped, "errors": archive_errors,
        "reclaimable_bytes": reclaimable_bytes, "cleaned_count": len(cleaned), "cleaned": cleaned,
        "freed_bytes": freed_bytes, "archive_paths": archive_paths, "compact_summary": "\n".join(summary_lines),
    }
    if archive_errors:
        result["error"] = f"Skipped deleting orphan reports because archiving failed for {len(archive_errors)} lead(s)."
    return result
