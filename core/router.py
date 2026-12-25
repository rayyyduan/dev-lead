"""Single Ingress `intake`, `handoff`, and `dispatch_to_lead` over SQLite WAL.

Enforces active `UNIQUE(ext_ref)` anti-collision inside `BEGIN IMMEDIATE`
transactions and re-exports progressive directory routing helpers.
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .directory import (
    format_compact_directory,
    format_meta_directory,
    list_lead_directory,
    match_leads,
)
from .projection import render_state_md
from .schema import bump_rev, open_db, tx
from .store import (
    append_event,
    create_task,
    enqueue_inbox,
    get_active_task_by_ext_ref,
    get_instance,
)
from .utils import ROLE_LEAD, ROLE_META, normalize_ext_ref, now_ms, resolve_home

__all__ = [
    "dispatch_to_lead",
    "format_compact_directory",
    "format_meta_directory",
    "handoff",
    "intake",
    "list_lead_directory",
    "match_leads",
]


def _pick_intake_lead(conn: sqlite3.Connection, target_lead: str | None, query: str, cwd: str) -> str:
    if target_lead and target_lead.strip():
        clean = target_lead.strip()
        if get_instance(conn, clean) is None:
            raise FileNotFoundError(f"Target dev-lead instance not found: {clean}")
        return clean
    leads = list_lead_directory(conn)
    matches = match_leads(leads, query_text=query, cwd=cwd, include_meta=False)
    if matches:
        return str(matches[0]["name"])
    domain_leads = [e for e in leads if str(e.get("role") or ROLE_LEAD).lower() != ROLE_META]
    if domain_leads:
        return str(domain_leads[0]["name"])
    if leads:
        return str(leads[0]["name"])
    raise ValueError("No dev-lead instance registered to receive intake")


def intake(
    home: str | Path,
    ext_ref: str,
    title: str,
    target_lead: str | None = None,
    body: str = "",
    source: str = "",
    meta: dict[str, Any] | None = None,
    *,
    cwd: str = "",
    code: str = "",
) -> dict[str, Any]:
    """Single Ingress atomic intake backed by `idx_tasks_active_ext_ref` inside `BEGIN IMMEDIATE`."""
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("Intake title must not be empty")
    norm_ref = normalize_ext_ref(ext_ref)
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        with tx(conn):
            chosen = _pick_intake_lead(conn, target_lead, f"{clean_title} {body} {ext_ref}", cwd)
            try:
                task = create_task(
                    conn, home_path, chosen, clean_title,
                    code=code, ext_ref=norm_ref or None,
                    sublines=[body.strip()] if body.strip() else [],
                    raw_text=f"{clean_title}\n{body}".strip(),
                    project=False,
                )
            except sqlite3.IntegrityError:
                existing = get_active_task_by_ext_ref(conn, norm_ref)
                if existing is None:
                    raise
                return {
                    "ok": True,
                    "deduped": True,
                    "ext_ref": norm_ref,
                    "owner_lead": existing["lead_name"],
                    "task_id": existing["id"],
                    "task_code": existing["code"],
                    "title": existing["title"],
                }

            msg_body = f"[新单接入 {norm_ref}] {clean_title}" if norm_ref else f"[新单接入] {clean_title}"
            if body.strip():
                msg_body = f"{msg_body}\n{body.strip()}"
            inbox_item = enqueue_inbox(
                conn, home_path, chosen, msg_body,
                source=str(source or "intake").strip() or "intake",
                title=clean_title, task_id=task["id"], ext_ref=norm_ref,
                meta=meta or {},
            )
            append_event(
                conn, home_path, chosen, "intake_accepted",
                {"taskId": task["id"], "extRef": norm_ref, "title": clean_title, "source": source or "intake"},
                bump=False,
            )
            bump_rev(conn, home_path)
            render_state_md(conn, home_path, chosen)
            return {
                "ok": True,
                "deduped": False,
                "ext_ref": norm_ref,
                "owner_lead": chosen,
                "task_id": task["id"],
                "task_code": task["code"],
                "inbox_id": inbox_item["id"],
                "title": clean_title,
            }
    finally:
        conn.close()


def handoff(
    home: str | Path,
    ext_ref: str,
    from_lead: str,
    to_lead: str,
    note: str = "",
) -> dict[str, Any]:
    """Transactionally transfer active task ownership from `from_lead` to `to_lead`."""
    norm_ref = normalize_ext_ref(ext_ref)
    src, dst = str(from_lead or "").strip(), str(to_lead or "").strip()
    if not norm_ref:
        raise ValueError("ext_ref must not be empty for handoff")
    if not src or not dst or src == dst:
        raise ValueError("handoff requires distinct non-empty from_lead and to_lead")

    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        with tx(conn):
            if get_instance(conn, src) is None:
                raise FileNotFoundError(f"Source instance not found: {src}")
            if get_instance(conn, dst) is None:
                raise FileNotFoundError(f"Target instance not found: {dst}")
            active = get_active_task_by_ext_ref(conn, norm_ref)
            if active is None:
                raise FileNotFoundError(f"No active task found for ext_ref: {norm_ref}")
            if active["lead_name"] != src:
                raise ValueError(f"Active task {norm_ref} is owned by {active['lead_name']!r}, not {src!r}")

            ts = now_ms()
            conn.execute("UPDATE tasks SET lead_name = ?, updated_at_ms = ? WHERE id = ?", (dst, ts, active["id"]))
            conn.execute("UPDATE instances SET updated_at_ms = ? WHERE name IN (?, ?)", (ts, src, dst))
            msg = f"[任务交接 {norm_ref}] 来自 `{src}`：{active['title']}" + (f"\n交接说明：{note.strip()}" if note.strip() else "")
            inbox_item = enqueue_inbox(
                conn, home_path, dst, msg,
                source="handoff", sender=src, title=active["title"],
                task_id=active["id"], ext_ref=norm_ref,
                meta={"from_lead": src, "to_lead": dst, "note": note.strip()},
            )
            ev_payload = {"taskId": active["id"], "extRef": norm_ref, "fromLead": src, "toLead": dst, "note": note.strip()}
            append_event(conn, home_path, src, "task_handed_off_out", ev_payload, ts_ms=ts, bump=False)
            append_event(conn, home_path, dst, "task_handed_off_in", ev_payload, ts_ms=ts, bump=False)
            bump_rev(conn, home_path)
            render_state_md(conn, home_path, src)
            render_state_md(conn, home_path, dst)
            return {
                "ok": True,
                "ext_ref": norm_ref,
                "task_id": active["id"],
                "from_lead": src,
                "to_lead": dst,
                "inbox_id": inbox_item["id"],
            }
    finally:
        conn.close()


def dispatch_to_lead(
    home: str | Path,
    from_lead: str,
    to_lead: str,
    title: str,
    body: str = "",
    ext_ref: str | None = None,
    *,
    task_id: str = "",
    depends_on: list[str] | None = None,
) -> dict[str, Any]:
    """Cross-lead dispatch with optional `ext_ref` anti-collision check and unified audit event."""
    src = str(from_lead or "meta").strip() or "meta"
    dst = str(to_lead or "").strip()
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("Dispatch title must not be empty")
    norm_ref = normalize_ext_ref(ext_ref) if ext_ref else ""
    deps = [str(d).strip() for d in (depends_on or []) if str(d).strip()]
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        with tx(conn):
            if get_instance(conn, dst) is None:
                raise FileNotFoundError(f"Target dev-lead instance not found: {dst}")

            created_task_id = str(task_id or "").strip()
            if norm_ref:
                existing = get_active_task_by_ext_ref(conn, norm_ref)
                if existing is not None:
                    if existing["lead_name"] != dst:
                        return {
                            "ok": False,
                            "collision": True,
                            "ext_ref": norm_ref,
                            "owner_lead": existing["lead_name"],
                            "task_id": existing["id"],
                            "error": (
                                f"外部单号 {norm_ref} 当前正由 `{existing['lead_name']}` 活跃主责，"
                                f"禁止重复派给 `{dst}`；如需转移请使用 handoff"
                            ),
                        }
                    return {
                        "ok": True,
                        "deduped": True,
                        "ext_ref": norm_ref,
                        "owner_lead": dst,
                        "task_id": existing["id"],
                    }
                created = create_task(
                    conn, home_path, dst, clean_title,
                    code=created_task_id, ext_ref=norm_ref, depends_on=deps,
                    sublines=[body.strip()] if body.strip() else [], project=False,
                )
                created_task_id = created["id"]

            msg = f"[总管派单] {clean_title}" + (f"\n{body.strip()}" if body.strip() else "")
            entry_id = f"meta-{uuid.uuid4().hex[:12]}"
            inbox_item = enqueue_inbox(
                conn, home_path, dst, msg,
                source="meta_dispatch", sender=src, title=clean_title,
                task_id=created_task_id, ext_ref=norm_ref, depends_on=deps, entry_id=entry_id,
            )
            append_event(
                conn, home_path, dst, "meta_dispatched",
                {"id": entry_id, "sender": src, "title": clean_title, "taskId": created_task_id, "extRef": norm_ref, "dependsOn": deps},
                bump=False,
            )
            bump_rev(conn, home_path)
            if norm_ref:
                render_state_md(conn, home_path, dst)
            return {
                "ok": True,
                "deduped": False,
                "collision": False,
                "id": inbox_item["id"],
                "from_lead": src,
                "to_lead": dst,
                "title": clean_title,
                "task_id": created_task_id,
                "ext_ref": norm_ref,
            }
    finally:
        conn.close()
