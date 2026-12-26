"""Layer 1 cloud sync snapshot export, WAL hot backup, atomic apply, and offline import/export.

Owns all SQLite writes during sync; sync backend plugins remain pure transport layers.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .projection import render_state_md
from .schema import bump_rev, open_db, tx
from .store import append_event, list_decisions, list_instances, list_tasks
from .store_comms import (
    SYNC_TOMBSTONES_META_KEY, _row_to_inbox, get_meta,
    list_sync_tombstones, save_sync_tombstones, set_meta,
)
from .sync_envelope import (
    ENVELOPE_VERSION, MIN_READER_ENVELOPE_VERSION, SyncEnvelopeError, SyncIntegrityError,
    SyncVersionError, build_envelope, compute_text_sha256, portable_decision_view,
    portable_inbox_view, portable_instance_view, portable_task_view, validate_envelope,
)
from .sync_merge import merge_snapshots
from .utils import (
    DB_FILENAME, DEFAULT_HARNESS, atomic_write_text, chmod_private, jdumps,
    jloads, ms_to_local_minute, normalize_ext_ref, now_ms, resolve_home,
)

SYNC_ACTIVE_BACKEND_KEY = "sync.active_backend"
SYNC_HOST_ID_KEY = "sync.host_id"
SYNC_LAST_STATE_KEY = "sync.last_state"
PRE_SYNC_BACKUP_FILENAME = f"{DB_FILENAME}.bak-pre-sync"


def get_sync_active_backend(conn: sqlite3.Connection) -> str:
    return str(get_meta(conn, SYNC_ACTIVE_BACKEND_KEY, "") or "").strip()


def set_sync_active_backend(conn: sqlite3.Connection, plugin_id: str) -> None:
    set_meta(conn, SYNC_ACTIVE_BACKEND_KEY, str(plugin_id or "").strip())


def get_or_create_host_id(conn: sqlite3.Connection) -> str:
    """Return an opaque per-install host ID (never leaks hostname/username/IP)."""
    existing = str(get_meta(conn, SYNC_HOST_ID_KEY, "") or "").strip()
    if existing:
        return existing
    host_id = f"host-{uuid.uuid4().hex[:12]}"
    set_meta(conn, SYNC_HOST_ID_KEY, host_id)
    return host_id


def get_sync_last_state(conn: sqlite3.Connection) -> dict[str, Any]:
    parsed = jloads(get_meta(conn, SYNC_LAST_STATE_KEY, "{}"), {})
    return parsed if isinstance(parsed, dict) else {}


def set_sync_last_state(conn: sqlite3.Connection, state: dict[str, Any]) -> None:
    set_meta(conn, SYNC_LAST_STATE_KEY, jdumps(state if isinstance(state, dict) else {}))


def read_local_preferences(home: str | Path) -> dict[str, Any]:
    pref_path = resolve_home(home) / "preferences.md"
    if not pref_path.is_file():
        return {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0}
    text = pref_path.read_text(encoding="utf-8", errors="replace")
    return {
        "exists": True, "content": text, "sha256": compute_text_sha256(text),
        "updatedAtMs": int(round(pref_path.stat().st_mtime * 1000)),
    }


def _list_all_inbox(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM inbox ORDER BY created_at_ms ASC, id ASC").fetchall()
    return [_row_to_inbox(r) for r in rows]


def collect_local_counts(conn: sqlite3.Connection, *, now_ms_val: int | None = None) -> dict[str, int]:
    """Pure read of portable state entity counts."""
    return {
        "instances": int(conn.execute("SELECT COUNT(*) FROM instances").fetchone()[0]),
        "tasks": int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]),
        "activeTasks": int(conn.execute("SELECT COUNT(*) FROM tasks WHERE status = 'active'").fetchone()[0]),
        "decisions": int(conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]),
        "pendingDecisions": int(conn.execute("SELECT COUNT(*) FROM decisions WHERE status = 'pending'").fetchone()[0]),
        "inbox": int(conn.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]),
        "tombstones": len(list_sync_tombstones(conn, now_ms_val=now_ms_val)),
    }


def export_snapshot(conn: sqlite3.Connection, home: str | Path, *, now_ms_val: int | None = None) -> dict[str, Any]:
    """Export a portable, local-field-stripped Envelope v1 snapshot from SQLite + preferences.md."""
    home_path = resolve_home(home)
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    host_id = get_or_create_host_id(conn)
    payload = {
        "preferences": read_local_preferences(home_path),
        "instances": sorted((v for r in list_instances(conn) if (v := portable_instance_view(r)) is not None), key=lambda x: x["name"]),
        "tasks": sorted((v for r in list_tasks(conn) if (v := portable_task_view(r)) is not None), key=lambda x: x["id"]),
        "decisions": sorted((v for r in list_decisions(conn, status=None) if (v := portable_decision_view(r)) is not None), key=lambda x: (x["lead_name"], x["decision_id"], x["id"])),
        "inbox": sorted((v for r in _list_all_inbox(conn) if (v := portable_inbox_view(r)) is not None), key=lambda x: x["id"]),
        "tombstones": list_sync_tombstones(conn, now_ms_val=ref_ms),
    }
    return build_envelope(payload, source_host_id=host_id, exported_at_ms=ref_ms)


def backup_db_pre_sync(conn: sqlite3.Connection, home: str | Path) -> Path:
    """Create a rolling 0600 WAL-consistent hot backup `dev-lead.db.bak-pre-sync` via `conn.backup()`."""
    home_path = resolve_home(home)
    home_path.mkdir(parents=True, exist_ok=True)
    backup_path = home_path / PRE_SYNC_BACKUP_FILENAME
    fd, tmp_name = tempfile.mkstemp(prefix=f".{backup_path.name}.", suffix=".tmp", dir=str(home_path))
    os.close(fd)
    tmp_path = Path(tmp_name)
    chmod_private(tmp_path, 0o600)
    bak_conn = sqlite3.connect(str(tmp_path), isolation_level=None)
    try:
        conn.backup(bak_conn)
    except Exception:
        bak_conn.close()
        tmp_path.unlink(missing_ok=True)
        raise
    bak_conn.close()
    chmod_private(tmp_path, 0o600)
    os.replace(tmp_path, backup_path)
    chmod_private(backup_path, 0o600)
    return backup_path


def _write_task_row(conn: sqlite3.Connection, task: dict[str, Any]) -> None:
    ext_ref = normalize_ext_ref(str(task.get("ext_ref") or "")) or None
    conn.execute(
        """
        INSERT INTO tasks (
            id, lead_name, code, title, status, ext_ref, agent_id, model_tier,
            summary_path, depends_on_json, sublines_json, raw_text, queued,
            started_at_ms, started_source, created_at_ms, updated_at_ms, completed_at_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            lead_name=excluded.lead_name, code=excluded.code, title=excluded.title,
            status=excluded.status, ext_ref=excluded.ext_ref, agent_id=excluded.agent_id,
            model_tier=excluded.model_tier, summary_path=excluded.summary_path,
            depends_on_json=excluded.depends_on_json, sublines_json=excluded.sublines_json,
            raw_text=excluded.raw_text, queued=excluded.queued,
            started_at_ms=excluded.started_at_ms, started_source=excluded.started_source,
            created_at_ms=excluded.created_at_ms, updated_at_ms=excluded.updated_at_ms,
            completed_at_ms=excluded.completed_at_ms
        """,
        (
            task["id"], task["lead_name"], task.get("code", ""), task["title"], task["status"],
            ext_ref, str(task.get("agent_id") or ""), str(task.get("model_tier") or ""),
            str(task.get("summary_path") or ""), jdumps(task.get("depends_on") or []),
            jdumps(task.get("sublines") or []), str(task.get("raw_text") or ""),
            1 if task.get("queued") else 0, task.get("started_at_ms"),
            str(task.get("started_source") or "unknown"), int(task["created_at_ms"]),
            int(task["updated_at_ms"]), task.get("completed_at_ms"),
        ),
    )


def _apply_plan_in_tx(
    conn: sqlite3.Connection, home_path: Path, plan: dict[str, Any], *,
    source_label: str, remote_meta: dict[str, Any], ref_ms: int,
) -> None:
    for inst_name in plan["deletedInstances"]:
        conn.execute("DELETE FROM instances WHERE name = ?", (inst_name,))
    for inst in plan["instances"].values():
        updated_text = str(inst.get("updated_at_text") or "").strip() or (
            ms_to_local_minute(int(inst["updated_at_ms"])) if inst["updated_at_ms"] else ""
        )
        conn.execute(
            """
            INSERT INTO instances (
                name, role, scope, repos_json, keywords_json, header, workspace,
                monitors_json, key_decisions_json, rules_md, owner_session, owner_harness,
                owner_cwd, owner_updated_at_ms, updated_at_text, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                role=excluded.role, scope=excluded.scope, repos_json=excluded.repos_json,
                keywords_json=excluded.keywords_json, header=excluded.header,
                key_decisions_json=excluded.key_decisions_json,
                rules_md=excluded.rules_md,
                updated_at_text=excluded.updated_at_text,
                created_at_ms=excluded.created_at_ms, updated_at_ms=excluded.updated_at_ms
            """,
            (
                inst["name"], inst["role"], inst["scope"], jdumps(inst.get("repos") or []),
                jdumps(inst.get("keywords") or []), inst["header"], str(inst.get("workspace") or ""),
                jdumps(inst.get("monitors") or []), jdumps(inst.get("key_decisions") or []),
                str(inst.get("rules_md") or "").strip(),
                str(inst.get("owner_session") or ""), str(inst.get("owner_harness") or DEFAULT_HARNESS),
                str(inst.get("owner_cwd") or ""), int(inst.get("owner_updated_at_ms") or 0),
                updated_text, int(inst["created_at_ms"]), int(inst["updated_at_ms"]),
            ),
        )

    for tid in plan["deletedTasks"]:
        conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    # Write non-active tasks first so demoted tasks release active UNIQUE(ext_ref) before inserts.
    non_active = [t for t in plan["tasks"].values() if t["status"] != "active"]
    active = [t for t in plan["tasks"].values() if t["status"] == "active"]
    for task in non_active:
        _write_task_row(conn, task)
    if active:
        conn.execute("UPDATE tasks SET ext_ref = NULL WHERE status = 'active'")
        for task in active:
            _write_task_row(conn, task)

    for dec_pk in plan["deletedDecisions"]:
        conn.execute("DELETE FROM decisions WHERE id = ?", (dec_pk,))
    # Temporarily re-key local decisions whose `(lead_name, decision_id)` changes so renumbering/swapping
    # never trips `UNIQUE(lead_name, decision_id)` before all merged rows are written.
    if plan["decisions"]:
        existing_pairs = {
            str(r["id"]): (str(r["lead_name"]), str(r["decision_id"]))
            for r in conn.execute("SELECT id, lead_name, decision_id FROM decisions").fetchall()
        }
        for dec in plan["decisions"].values():
            cur_pair = existing_pairs.get(str(dec["id"]))
            if cur_pair is not None and cur_pair != (str(dec["lead_name"]), str(dec["decision_id"])):
                conn.execute(
                    "UPDATE decisions SET decision_id = ? WHERE id = ?",
                    (f"__sync_tmp_{dec['id']}", dec["id"]),
                )
    for dec in plan["decisions"].values():
        pending_ack_json = jdumps(dec["pending_ack"]) if (dec["status"] == "pending" and isinstance(dec.get("pending_ack"), dict)) else None
        conn.execute(
            """
            INSERT INTO decisions (
                id, lead_name, decision_id, title, body, body_lines_json, issue_id, issue_url,
                options_json, evidences_json, raw_markdown, status, since_ms, since_source,
                snoozed_until_ms, snooze_duration, pending_ack_json, resolved_option,
                resolved_note, created_at_ms, updated_at_ms, resolved_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                lead_name=excluded.lead_name, decision_id=excluded.decision_id,
                title=excluded.title, body=excluded.body, body_lines_json=excluded.body_lines_json,
                issue_id=excluded.issue_id, issue_url=excluded.issue_url,
                options_json=excluded.options_json, evidences_json=excluded.evidences_json,
                raw_markdown=excluded.raw_markdown, status=excluded.status,
                since_ms=excluded.since_ms, since_source=excluded.since_source,
                snoozed_until_ms=excluded.snoozed_until_ms, snooze_duration=excluded.snooze_duration,
                pending_ack_json=excluded.pending_ack_json,
                resolved_option=excluded.resolved_option, resolved_note=excluded.resolved_note,
                created_at_ms=excluded.created_at_ms, updated_at_ms=excluded.updated_at_ms,
                resolved_at_ms=excluded.resolved_at_ms
            """,
            (
                dec["id"], dec["lead_name"], dec["decision_id"], dec["title"], dec["body"],
                jdumps(dec.get("body_lines") or []), dec.get("issue_id", ""), dec.get("issue_url", ""),
                jdumps(dec.get("options") or []), jdumps(dec.get("evidences") or []),
                dec.get("raw_markdown", ""), dec["status"], int(dec["since_ms"]),
                str(dec.get("since_source") or "explicit"), dec.get("snoozed_until_ms"),
                str(dec.get("snooze_duration") or ""), pending_ack_json,
                str(dec.get("resolved_option") or ""), str(dec.get("resolved_note") or ""),
                int(dec["created_at_ms"]), int(dec["updated_at_ms"]), dec.get("resolved_at_ms"),
            ),
        )

    for eid in plan.get("deletedInbox") or ():
        conn.execute("DELETE FROM inbox WHERE id = ?", (eid,))
    for item in plan["inbox"].values():
        conn.execute(
            """
            INSERT INTO inbox (
                id, lead_name, source, sender, title, message, decision_id, task_id,
                ext_ref, depends_on_json, meta_json, created_at_ms, consumed_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET consumed_at_ms = CASE
                WHEN inbox.consumed_at_ms IS NULL THEN excluded.consumed_at_ms
                WHEN excluded.consumed_at_ms IS NULL THEN inbox.consumed_at_ms
                ELSE MIN(inbox.consumed_at_ms, excluded.consumed_at_ms)
            END
            """,
            (
                item["id"], item["lead_name"], item["source"], item["sender"], item["title"],
                item["message"], item["decision_id"], item["task_id"], item["ext_ref"],
                jdumps(item.get("depends_on") or []), jdumps(item.get("meta") or {}),
                int(item["created_at_ms"]), item.get("consumed_at_ms"),
            ),
        )

    save_sync_tombstones(conn, plan["tombstones"], now_ms_val=ref_ms)
    prev_state = get_sync_last_state(conn)
    set_sync_last_state(conn, {**prev_state, "preferencesSha256": plan["preferences"]["sha256"]})
    append_event(
        conn, home_path, "_global", "sync_pulled",
        {
            "source": source_label, "remoteHostId": remote_meta.get("sourceHostId", ""),
            "contentSha256": remote_meta.get("contentSha256", ""),
            "counts": plan["counts"], "conflictCount": len(plan["conflicts"]),
        },
        ts_ms=ref_ms, bump=False,
    )
    bump_rev(conn, home_path)


def _compute_merge_plan(
    conn: sqlite3.Connection, home_path: Path, remote_payload: dict[str, Any], ref_ms: int,
) -> dict[str, Any]:
    local_state = {
        "instances": list_instances(conn), "tasks": list_tasks(conn),
        "decisions": list_decisions(conn, status=None), "inbox": _list_all_inbox(conn),
        "tombstones": list_sync_tombstones(conn, now_ms_val=ref_ms),
        "preferences": read_local_preferences(home_path),
    }
    last_state = get_sync_last_state(conn)
    base_pref_sha = last_state.get("preferencesSha256") if "preferencesSha256" in last_state else None
    return merge_snapshots(
        local_state, remote_payload,
        base_preferences_sha256=base_pref_sha if isinstance(base_pref_sha, str) else None,
        home=home_path, now_ms_val=ref_ms,
    )


def apply_remote_snapshot(
    conn: sqlite3.Connection, home: str | Path, remote_envelope: dict[str, Any], *,
    dry_run: bool = False, now_ms_val: int | None = None, source_label: str = "remote",
) -> dict[str, Any]:
    """Validate, hot-backup, and atomically read+merge+apply a remote snapshot in ONE `BEGIN IMMEDIATE` tx."""
    home_path = resolve_home(home)
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    validated = validate_envelope(remote_envelope)
    remote_meta = {k: v for k, v in validated.items() if k != "payload"}

    if dry_run:
        plan = _compute_merge_plan(conn, home_path, validated["payload"], ref_ms)
        return {
            "ok": True, "dryRun": True, "applied": False, "backupPath": None,
            "affectedLeads": plan["affectedLeads"], "changes": plan["changes"],
            "counts": plan["counts"], "conflicts": plan["conflicts"],
            "mergedPreferencesSha256": plan["preferences"]["sha256"], "remoteMeta": remote_meta,
        }

    backup_path = backup_db_pre_sync(conn, home_path)
    with tx(conn):
        plan = _compute_merge_plan(conn, home_path, validated["payload"], ref_ms)
        _apply_plan_in_tx(conn, home_path, plan, source_label=source_label, remote_meta=remote_meta, ref_ms=ref_ms)

    pref = plan["preferences"]
    if pref.get("backupPath") and pref.get("backupContent") is not None:
        atomic_write_text(Path(pref["backupPath"]), str(pref["backupContent"]), mode=0o600)
    if pref["action"] in ("adopted_remote", "conflict_remote_won") and pref.get("exists"):
        pref_path = home_path / "preferences.md"
        atomic_write_text(pref_path, str(pref["content"]), mode=0o600)
        if int(pref.get("updatedAtMs") or 0) > 0:
            sec = int(pref["updatedAtMs"]) / 1000.0
            try:
                os.utime(pref_path, (sec, sec))
            except OSError:
                pass
    for lead_name in plan["affectedLeads"]:
        render_state_md(conn, home_path, lead_name)
    return {
        "ok": True, "dryRun": False, "applied": True, "backupPath": str(backup_path),
        "affectedLeads": plan["affectedLeads"], "changes": plan["changes"],
        "counts": plan["counts"], "conflicts": plan["conflicts"],
        "mergedPreferencesSha256": pref["sha256"], "remoteMeta": remote_meta,
    }


def export_snapshot_to_file(home: str | Path, out_path: str | Path) -> dict[str, Any]:
    """Export current portable state snapshot to a 0600 JSON file for offline transfer."""
    home_path, target = resolve_home(home), Path(out_path).expanduser().resolve()
    conn = open_db(home_path)
    try:
        envelope = export_snapshot(conn, home_path)
        counts = collect_local_counts(conn)
    finally:
        conn.close()
    atomic_write_text(target, json.dumps(envelope, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    return {
        "ok": True, "path": str(target), "envelopeVersion": envelope["envelopeVersion"],
        "contentSha256": envelope["contentSha256"], "exportedAtMs": envelope["exportedAtMs"],
        "sourceHostId": envelope["sourceHostId"], "counts": counts,
    }


def import_snapshot_from_file(home: str | Path, in_path: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Import and deterministically merge a snapshot JSON file into local SQLite."""
    home_path, source = resolve_home(home), Path(in_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"快照文件不存在：{source}")
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncEnvelopeError(f"读取快照文件失败（{source}）：{exc}") from exc

    conn = open_db(home_path)
    try:
        ref_ms = now_ms()
        res = apply_remote_snapshot(
            conn, home_path, raw, dry_run=dry_run, now_ms_val=ref_ms, source_label=f"file:{source.name}",
        )
        if not dry_run:
            prev = get_sync_last_state(conn)
            set_sync_last_state(conn, {
                **prev, "lastSyncAtMs": ref_ms, "lastDirection": "import",
                "preferencesSha256": res["mergedPreferencesSha256"],
                "lastConflicts": res["conflicts"], "lastCounts": res["counts"], "lastError": "",
            })
        return {**res, "path": str(source)}
    finally:
        conn.close()


__all__ = [
    "ENVELOPE_VERSION", "MIN_READER_ENVELOPE_VERSION", "PRE_SYNC_BACKUP_FILENAME",
    "SYNC_ACTIVE_BACKEND_KEY", "SYNC_HOST_ID_KEY", "SYNC_LAST_STATE_KEY",
    "SYNC_TOMBSTONES_META_KEY", "SyncEnvelopeError", "SyncIntegrityError", "SyncVersionError",
    "apply_remote_snapshot", "backup_db_pre_sync", "collect_local_counts",
    "export_snapshot", "export_snapshot_to_file", "get_or_create_host_id",
    "get_sync_active_backend", "get_sync_last_state", "import_snapshot_from_file",
    "read_local_preferences", "set_sync_active_backend", "set_sync_last_state",
    "validate_envelope",
]
