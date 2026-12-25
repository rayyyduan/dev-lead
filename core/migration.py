"""Idempotent lossless migrator from v0.4.0 scattered files into `dev-lead.db`.

Imports `state.md`, `.owner`, `.owner.json`, `.snooze.json`, `.pending-ack.json`,
`events.jsonl`, `inbox.jsonl`, and `.sessions/*` without deleting any user files.
Marks `meta_kv['migrated_v04'] = '1'` so repeated calls are fast no-ops.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .legacy_parser import parse_legacy_state_md
from .schema import bump_rev, open_db, tx
from .store import (
    append_event,
    bind_session,
    claim_owner,
    create_decision,
    create_task,
    enqueue_inbox,
    get_meta,
    mark_session_renamed,
    set_meta,
    set_pending_ack,
    snooze_decision,
    upsert_instance,
)
from .utils import (
    DEFAULT_HARNESS,
    is_valid_instance_name,
    normalize_harness,
    now_ms,
    parse_timestamp_ms,
    resolve_home,
)


def _read_json_obj(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_legacy_owner(inst_dir: Path) -> dict[str, Any]:
    meta = _read_json_obj(inst_dir / ".owner.json")
    raw_owner = ""
    owner_file = inst_dir / ".owner"
    if owner_file.is_file():
        try:
            raw_owner = owner_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            raw_owner = ""
    conv_id = str(meta.get("conversationId") or "").strip() or raw_owner
    harness = normalize_harness(meta.get("harness"), DEFAULT_HARNESS)
    cwd = str(meta.get("cwd") or "").strip()
    updated_ms = parse_timestamp_ms(meta.get("updatedAt")) or 0
    return {"conversation_id": conv_id, "harness": harness, "cwd": cwd, "updated_ms": updated_ms}


def _import_legacy_events(conn: sqlite3.Connection, home: Path, lead_name: str, inst_dir: Path) -> int:
    events_file = inst_dir / "events.jsonl"
    if not events_file.is_file():
        return 0
    imported = 0
    try:
        lines = events_file.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return 0
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ts_val = parse_timestamp_ms(obj.get("ts")) or parse_timestamp_ms(obj.get("iso")) or parse_timestamp_ms(obj.get("createdAt")) or now_ms()
        ev_type = str(obj.get("type") or "event").strip() or "event"
        payload = {k: v for k, v in obj.items() if k not in ("ts", "iso", "type")}
        append_event(conn, home, lead_name, ev_type, payload, ts_ms=ts_val, bump=False)
        imported += 1
    return imported


def _import_legacy_inbox(conn: sqlite3.Connection, home: Path, lead_name: str, inst_dir: Path) -> int:
    inbox_file = inst_dir / "inbox.jsonl"
    if not inbox_file.is_file():
        return 0
    imported = 0
    try:
        lines = inbox_file.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return 0
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("read") is True or obj.get("consumed") is True or obj.get("delivered") is True:
            continue
        if str(obj.get("status") or "").strip().lower() in ("read", "consumed", "delivered"):
            continue
        msg = str(obj.get("message") or obj.get("text") or obj.get("content") or "").strip()
        if not msg:
            continue
        entry_id = str(obj.get("id") or "").strip() or None
        if entry_id and conn.execute("SELECT 1 FROM inbox WHERE id = ?", (entry_id,)).fetchone():
            continue
        created_ms = parse_timestamp_ms(obj.get("ts")) or parse_timestamp_ms(obj.get("createdAt")) or parse_timestamp_ms(obj.get("iso")) or now_ms()
        deps = obj.get("dependsOn") if isinstance(obj.get("dependsOn"), list) else []
        enqueue_inbox(
            conn,
            home,
            lead_name,
            msg,
            source=str(obj.get("source") or "panel").strip() or "panel",
            sender=str(obj.get("sender") or "").strip(),
            title=str(obj.get("title") or "").strip(),
            decision_id=str(obj.get("decisionId") or "").strip(),
            task_id=str(obj.get("taskId") or "").strip(),
            depends_on=[str(d).strip() for d in deps if str(d).strip()],
            meta={k: v for k, v in obj.items() if k not in ("id", "message", "text", "content", "source", "sender", "title", "decisionId", "taskId", "dependsOn", "ts", "iso", "createdAt")},
            entry_id=entry_id,
            created_at_ms=created_ms,
        )
        imported += 1
    return imported


def _import_legacy_sessions(conn: sqlite3.Connection, home: Path) -> int:
    sessions_root = home / ".sessions"
    if not sessions_root.is_dir():
        return 0
    imported = 0
    for harness_dir in sorted(sessions_root.iterdir()):
        if not harness_dir.is_dir() or harness_dir.name.startswith("."):
            continue
        harness = normalize_harness(harness_dir.name, DEFAULT_HARNESS)
        for sess_dir in sorted(harness_dir.iterdir()):
            if not sess_dir.is_dir():
                continue
            bind_file = sess_dir / ".dev-lead"
            if not bind_file.is_file():
                continue
            try:
                lead_name = bind_file.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                continue
            if not lead_name or not conn.execute("SELECT 1 FROM instances WHERE name = ?", (lead_name,)).fetchone():
                continue
            hook_state = _read_json_obj(sess_dir / ".dev-lead-hook.json")
            bind_session(conn, home, sess_dir.name, lead_name, harness=harness, hook_state=hook_state)
            renamed_lead = str(hook_state.get("renamed_lead") or "").strip()
            if renamed_lead:
                mark_session_renamed(conn, home, sess_dir.name, renamed_lead, harness=harness)
            imported += 1
    return imported


def ensure_migrated(home: str | Path, *, force: bool = False) -> dict[str, Any]:
    """Idempotently import v0.4.0 scattered files under `<home>` into `dev-lead.db`.

    Never deletes or overwrites legacy user files.
    """
    home_path = resolve_home(home)
    conn = open_db(home_path)
    counts = {
        "instances": 0, "tasks": 0, "decisions": 0,
        "snoozes": 0, "pending_acks": 0, "inbox": 0, "events": 0, "sessions": 0,
    }
    try:
        with tx(conn):
            if not force and get_meta(conn, "migrated_v04") == "1":
                return {"ok": True, "migrated": False, "already_migrated": True, **counts}

            ref_ms = now_ms()
            if home_path.is_dir():
                for entry in sorted(home_path.iterdir(), key=lambda p: p.name):
                    if not entry.is_dir() or entry.name.startswith(".") or not is_valid_instance_name(entry.name):
                        continue
                    state_path = entry / "state.md"
                    if not state_path.is_file():
                        continue
                    try:
                        raw_md = state_path.read_text(encoding="utf-8", errors="ignore")
                        mtime_ms = int(round(state_path.stat().st_mtime * 1000))
                    except OSError:
                        continue

                    parsed = parse_legacy_state_md(raw_md, entry.name, entry, mtime_ms, ref_ms)
                    upsert_instance(
                        conn, home_path, entry.name,
                        role=parsed["role"], scope=parsed["scope"], repos=parsed["repos"],
                        keywords=parsed["keywords"], header=parsed["header"], workspace=parsed["workspace"],
                        monitors=parsed["monitors"], key_decisions=parsed["key_decisions"],
                        updated_at_text=parsed["updated_at_text"], updated_at_ms=mtime_ms, project=False,
                    )
                    counts["instances"] += 1

                    owner_info = _read_legacy_owner(entry)
                    if owner_info["conversation_id"]:
                        claim_owner(
                            conn, home_path, entry.name, owner_info["conversation_id"],
                            harness=owner_info["harness"], cwd=owner_info["cwd"],
                            updated_at_ms=owner_info["updated_ms"] or mtime_ms,
                        )

                    for task in parsed["tasks"]:
                        ext_ref = task["ext_ref"] or None
                        try:
                            create_task(
                                conn, home_path, entry.name, task["title"],
                                code=task["code"], ext_ref=ext_ref, agent_id=task["agent_id"],
                                model_tier=task["model_tier"], summary_path=task["summary_path"],
                                depends_on=task["depends_on"], sublines=task["sublines"],
                                raw_text=task["raw_text"], queued=task["queued"],
                                started_at_ms=task["started_at_ms"], started_source=task["started_source"],
                                created_at_ms=mtime_ms, project=False,
                            )
                        except sqlite3.IntegrityError:
                            # Duplicate active ext_ref in legacy state.md: preserve task without crashing migration.
                            create_task(
                                conn, home_path, entry.name, task["title"],
                                code=task["code"], ext_ref=None, agent_id=task["agent_id"],
                                model_tier=task["model_tier"], summary_path=task["summary_path"],
                                depends_on=task["depends_on"], sublines=task["sublines"],
                                raw_text=task["raw_text"], queued=task["queued"],
                                started_at_ms=task["started_at_ms"], started_source=task["started_source"],
                                created_at_ms=mtime_ms, project=False,
                            )
                        counts["tasks"] += 1

                    for dec in parsed["decisions"]:
                        if conn.execute(
                            "SELECT 1 FROM decisions WHERE lead_name = ? AND decision_id = ?",
                            (entry.name, dec["decision_id"]),
                        ).fetchone():
                            continue
                        create_decision(
                            conn, home_path, entry.name, dec["title"],
                            decision_id=dec["decision_id"], body=dec["body"], body_lines=dec["body_lines"],
                            issue_id=dec["issue_id"], issue_url=dec["issue_url"], options=dec["options"],
                            evidences=dec["evidences"], raw_markdown=dec["raw_markdown"],
                            since_ms=dec["since_ms"], since_source=dec["since_source"], project=False,
                        )
                        counts["decisions"] += 1

                    counts["events"] += _import_legacy_events(conn, home_path, entry.name, entry)
                    counts["inbox"] += _import_legacy_inbox(conn, home_path, entry.name, entry)

            for key, item in _read_json_obj(home_path / ".snooze.json").items():
                if not isinstance(item, dict):
                    continue
                until = item.get("untilMs")
                if isinstance(until, (int, float)) and until > ref_ms:
                    if snooze_decision(conn, home_path, key, duration=str(item.get("duration") or "custom"), until_ms=int(until), now_ms_val=ref_ms):
                        counts["snoozes"] += 1

            for key, item in _read_json_obj(home_path / ".pending-ack.json").items():
                if not isinstance(item, dict):
                    continue
                expires = item.get("expiresAtMs")
                sent = item.get("sentAtMs")
                if isinstance(expires, (int, float)) and expires > ref_ms:
                    ttl = int(expires - (sent if isinstance(sent, (int, float)) else ref_ms))
                    if set_pending_ack(
                        conn, home_path, key,
                        delivery=str(item.get("delivery") or ""),
                        selected_option=str(item.get("selectedOption") or ""),
                        note=str(item.get("note") or ""),
                        owner=str(item.get("owner") or ""),
                        harness=str(item.get("harness") or ""),
                        ttl_ms=max(1000, ttl),
                        now_ms_val=int(sent) if isinstance(sent, (int, float)) else ref_ms,
                    ):
                        counts["pending_acks"] += 1

            counts["sessions"] += _import_legacy_sessions(conn, home_path)
            set_meta(conn, "migrated_v04", "1")
            bump_rev(conn, home_path)

        return {"ok": True, "migrated": True, "already_migrated": False, **counts}
    finally:
        conn.close()
