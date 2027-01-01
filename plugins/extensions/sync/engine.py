"""Layer 1 cloud sync snapshot export, WAL hot backup, atomic apply, and offline import/export.

Owns all SQLite writes during sync; sync backend plugins remain pure transport layers.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from core.memory_guard import detect_sensitive_secret, redact_sensitive_text
from core.projection import render_state_md
from core.schema import bump_rev, open_db, tx
from core.store import TERMINAL_TASK_STATES, append_event, list_decisions, list_instances, list_tasks
from core.store_comms import (
    SYNC_TOMBSTONES_META_KEY, _row_to_inbox, get_meta,
    list_sync_tombstones, save_sync_tombstones, set_meta,
)
from .envelope import (
    ENVELOPE_VERSION, MIN_READER_ENVELOPE_VERSION, SyncEnvelopeError, SyncIntegrityError,
    SyncVersionError, build_envelope, compute_text_sha256, portable_decision_view,
    portable_inbox_view, portable_instance_view, portable_task_view,
    prepare_decisions_for_write, task_upsert_params, validate_envelope,
)
from .merge import merge_snapshots
from .tree_repair import topo_sort_tasks
from core.utils import (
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
        "activeTasks": int(conn.execute("SELECT COUNT(*) FROM tasks WHERE state NOT IN ('done', 'canceled')").fetchone()[0]),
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
    conn.execute(
        """
        INSERT INTO tasks (
            id, lead_name, parent_id, sort_order, code, title, short_title, state, state_note, version, archived_at_ms,
            ext_ref, agent_id, model_tier, summary_path, depends_on_json, raw_text,
            started_at_ms, started_source, created_at_ms, updated_at_ms, completed_at_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            lead_name=excluded.lead_name, parent_id=excluded.parent_id, sort_order=excluded.sort_order,
            code=excluded.code, title=excluded.title, short_title=excluded.short_title,
            state=excluded.state, state_note=excluded.state_note, version=excluded.version,
            archived_at_ms=excluded.archived_at_ms, ext_ref=excluded.ext_ref, agent_id=excluded.agent_id,
            model_tier=excluded.model_tier, summary_path=excluded.summary_path,
            depends_on_json=excluded.depends_on_json, raw_text=excluded.raw_text,
            started_at_ms=excluded.started_at_ms, started_source=excluded.started_source,
            created_at_ms=excluded.created_at_ms, updated_at_ms=excluded.updated_at_ms,
            completed_at_ms=excluded.completed_at_ms
        """,
        task_upsert_params(task),
    )


def _apply_plan_in_tx(
    conn: sqlite3.Connection, home_path: Path, plan: dict[str, Any], *,
    source_label: str, remote_meta: dict[str, Any], ref_ms: int,
) -> None:
    if plan["deletedInstances"]:
        ph = ", ".join("?" for _ in plan["deletedInstances"])
        conn.execute(
            f"UPDATE tasks SET parent_id = NULL WHERE lead_name IN ({ph}) "
            f"OR parent_id IN (SELECT id FROM tasks WHERE lead_name IN ({ph}))",
            [*plan["deletedInstances"], *plan["deletedInstances"]],
        )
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

    if plan["deletedTasks"]:
        ph = ", ".join("?" for _ in plan["deletedTasks"])
        conn.execute(f"UPDATE tasks SET parent_id = NULL WHERE parent_id IN ({ph}) OR id IN ({ph})", [*plan["deletedTasks"], *plan["deletedTasks"]])
        for tid in plan["deletedTasks"]:
            conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    # Clear active ext_ref first so demoted tasks release UNIQUE(ext_ref), then upsert in topological parent-first order.
    if plan["tasks"]:
        conn.execute("UPDATE tasks SET ext_ref = NULL WHERE state NOT IN ('done', 'canceled')")
        for task in topo_sort_tasks(list(plan["tasks"].values())):
            _write_task_row(conn, task)

    for dec_pk in plan["deletedDecisions"]:
        conn.execute("DELETE FROM decisions WHERE id = ?", (dec_pk,))
    # Temporarily re-key local decisions whose `(lead_name, decision_id)` changes so renumbering/swapping
    # never trips `UNIQUE(lead_name, decision_id)` before all merged rows are written.
    if plan["decisions"]:
        existing_pairs = {str(r["id"]): (str(r["lead_name"]), str(r["decision_id"])) for r in conn.execute("SELECT id, lead_name, decision_id FROM decisions").fetchall()}
        for dec in plan["decisions"].values():
            cur_pair = existing_pairs.get(str(dec["id"]))
            if cur_pair is not None and cur_pair != (str(dec["lead_name"]), str(dec["decision_id"])):
                conn.execute("UPDATE decisions SET decision_id = ? WHERE id = ?", (f"__sync_tmp_{dec['id']}", dec["id"]))
        conn.execute("UPDATE decisions SET task_id = '' WHERE status = 'pending'")
    for dec in prepare_decisions_for_write(list(plan["decisions"].values())):
        pending_ack_json = jdumps(dec["pending_ack"]) if (dec["status"] == "pending" and isinstance(dec.get("pending_ack"), dict)) else None
        conn.execute(
            """
            INSERT INTO decisions (
                id, lead_name, decision_id, task_id, title, body, body_lines_json, issue_id, issue_url,
                options_json, evidences_json, raw_markdown, status, since_ms, since_source,
                snoozed_until_ms, snooze_duration, pending_ack_json, resolved_option,
                resolved_note, created_at_ms, updated_at_ms, resolved_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                lead_name=excluded.lead_name, decision_id=excluded.decision_id, task_id=excluded.task_id,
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
                dec["id"], dec["lead_name"], dec["decision_id"], str(dec.get("task_id") or ""), dec["title"], dec["body"],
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


DEFAULT_CAS_MAX_RETRIES = 3

_SAFE_AUTH_CONFIG_KEYS = frozenset({"authmode", "authtype", "authmethod", "authprovider", "authflow"})
_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "token", "secret", "password", "passwd", "pwd", "passphrase", "userpass",
    "accesskey", "secretkey", "apikey", "privatekey", "authkey", "signingkey",
    "sshkey", "masterkey", "encryptionkey", "clientkey",
    "authheader", "authorization", "credential", "bearer", "cookie",
)
_SENSITIVE_SEGMENTS = frozenset({"auth", "pass"})
_KEY_SEG_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")
_URL_SCHEME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\"'<>]+")
_AUTH_HEADER_RE = re.compile(r"^\s*(?:bearer|basic)\s+\S+", re.IGNORECASE)
_PROXY_ENV_NAMES = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"})


def _is_sensitive_config_key(key: str) -> bool:
    raw = str(key or "").strip()
    norm = re.sub(r"[^a-z0-9]", "", raw.lower())
    if not norm or norm in _SAFE_AUTH_CONFIG_KEYS:
        return False
    if any(tok in norm for tok in _SENSITIVE_KEY_TOKENS):
        return True
    return bool({seg.lower() for seg in _KEY_SEG_RE.findall(raw)} & _SENSITIVE_SEGMENTS)


def _detect_secret_config_value(val: str) -> str | None:
    text = str(val or "").strip()
    if not text:
        return None
    for match in _URL_SCHEME_RE.finditer(text):
        parsed = urlsplit(match.group(0))
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            return "URL 内嵌用户名或密码凭据"
    if _AUTH_HEADER_RE.search(text):
        return "Authorization 凭据头"
    rule = detect_sensitive_secret(text)
    if rule:
        return f"疑似明文凭据（{rule}）"
    return None


def assert_no_secret_config_keys(config: Any, *, env_hints: list[str] | tuple[str, ...] = ()) -> None:
    """Reject plaintext secret keys, URL userinfo, and token values before persisting config."""
    if not isinstance(config, dict):
        raise ValueError("同步后端配置必须是 JSON 对象。")
    hint = (
        f"请改用环境变量传入凭证（本后端支持：{'、'.join(env_hints)}）。"
        if env_hints
        else "请改用环境变量传入凭证，不要写入配置文件。"
    )

    def _walk(obj: Any, prefix: str = "") -> None:
        if isinstance(obj, dict):
            for raw_k, val in obj.items():
                k = str(raw_k)
                full_key = f"{prefix}.{k}" if prefix else k
                if _is_sensitive_config_key(k):
                    raise ValueError(f"拒绝在明文配置中保存敏感键 {full_key!r}，防止凭证落盘泄漏。{hint}")
                _walk(val, full_key)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                _walk(item, f"{prefix}[{idx}]")
        elif isinstance(obj, str):
            reason = _detect_secret_config_value(obj)
            if reason:
                raise ValueError(f"配置项 {prefix or '<root>'!r} 包含{reason}，已拒绝明文落盘。{hint}")

    _walk(config)


def _extract_sync_specs(rec: dict[str, Any]) -> list[dict[str, Any]]:
    raw = ((rec.get("manifest") or {}).get("contributes") or {}).get("syncBackends") or []
    return [item for item in raw if isinstance(item, dict) and str(item.get("id") or "").strip()]


def _collect_sync_env_hints(rec: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    hints: list[str] = []
    for field in ("requiredEnvVars", "optionalEnvVars"):
        for val in (spec.get(field) or []):
            if isinstance(val, str) and val.strip() and val.strip() not in hints:
                hints.append(val.strip())
    for val in (((rec.get("manifest") or {}).get("permissions") or {}).get("env") or []):
        clean = str(val or "").strip()
        if clean and clean not in _PROXY_ENV_NAMES and clean not in hints:
            hints.append(clean)
    return hints


def _ensure_sync_plugins_ready(
    home_path: Path, *, builtin_dir: str | Path | None = None, workspace: str | Path | None = None,
) -> None:
    from runtime.plugins.registry import sync_plugins
    from runtime.plugins.store import list_plugin_records

    if builtin_dir is not None or workspace is not None:
        sync_plugins(home_path, workspace=workspace, builtin_dir=builtin_dir)
        return
    conn = open_db(home_path)
    try:
        empty = not list_plugin_records(conn)
    finally:
        conn.close()
    if empty:
        sync_plugins(home_path)


def _find_sync_backend(conn: sqlite3.Connection, selector: str) -> tuple[dict[str, Any], dict[str, Any]]:
    from runtime.plugins.store import is_plugin_circuit_open, list_plugin_records

    clean = str(selector or "").strip()
    if not clean:
        raise ValueError("尚未配置云端同步后端，请先运行：python3 core/cli.py sync configure --backend <后端ID>")
    matched: tuple[dict[str, Any], dict[str, Any]] | None = None
    for rec in list_plugin_records(conn):
        specs = _extract_sync_specs(rec)
        if not specs:
            continue
        if rec["id"] == clean:
            matched = (rec, specs[0])
            break
        for spec in specs:
            if str(spec.get("id") or "").strip() == clean:
                matched = (rec, spec)
                break
        if matched is not None:
            break
    if matched is None:
        raise FileNotFoundError(f"未找到云同步后端：{clean}（可运行 python3 core/cli.py sync backends 查看可用后端）")
    rec, spec = matched
    pid, status = str(rec["id"]), str(rec["status"])
    if status == "untrusted":
        raise PermissionError(f"工作区同步插件 {pid} 尚未信任，请先运行：python3 core/cli.py plugin trust {pid}")
    if status == "incompatible":
        raise ValueError(f"同步插件 {pid} 与当前内核不兼容，请运行 python3 core/cli.py plugin doctor 排查。")
    if status == "disabled":
        raise RuntimeError(f"同步插件 {pid} 当前已停用，请先运行：python3 core/cli.py plugin enable {pid}")
    if is_plugin_circuit_open(rec):
        raise RuntimeError(f"同步插件 {pid} 当前处于熔断冷却期，请排查后运行：python3 core/cli.py plugin enable {pid}")
    return rec, spec


def list_sync_backends(
    home: str | Path, *, builtin_dir: str | Path | None = None, workspace: str | Path | None = None,
) -> dict[str, Any]:
    """List registered sync backend plugins without making network calls."""
    from runtime.plugins.store import list_plugin_records

    home_path = resolve_home(home)
    _ensure_sync_plugins_ready(home_path, builtin_dir=builtin_dir, workspace=workspace)
    conn = open_db(home_path)
    try:
        active_pid = get_sync_active_backend(conn)
        items: list[dict[str, Any]] = []
        for rec in list_plugin_records(conn):
            manifest = rec.get("manifest") or {}
            for spec in _extract_sync_specs(rec):
                req_envs = [str(v).strip() for v in (spec.get("requiredEnvVars") or []) if str(v).strip()]
                opt_envs = [str(v).strip() for v in (spec.get("optionalEnvVars") or []) if str(v).strip()]
                missing = [v for v in req_envs if not os.environ.get(v)]
                items.append({
                    "pluginId": rec["id"], "backendId": str(spec["id"]).strip(),
                    "label": str(spec.get("label") or spec["id"]).strip(),
                    "description": str(spec.get("description") or manifest.get("description") or "").strip(),
                    "status": rec["status"], "sourceLayer": rec["source_layer"],
                    "active": rec["id"] == active_pid,
                    "requiredEnvVars": req_envs, "optionalEnvVars": opt_envs,
                    "envReady": len(missing) == 0, "missingEnvVars": missing,
                    "config": rec.get("config") or {}, "configSchema": manifest.get("configSchema") or {},
                })
        return {"ok": True, "activeBackend": active_pid or None, "count": len(items), "backends": items}
    finally:
        conn.close()


def get_sync_status(home: str | Path) -> dict[str, Any]:
    """Pure local sync status read (zero network, zero subprocess overhead)."""
    from runtime.plugins.store import list_plugin_records

    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        active_pid = get_sync_active_backend(conn)
        last_state = get_sync_last_state(conn)
        host_id = get_or_create_host_id(conn) if active_pid else str(last_state.get("hostId") or "")
        counts = collect_local_counts(conn)
        active_meta: dict[str, Any] | None = None
        if active_pid:
            for rec in list_plugin_records(conn):
                if rec["id"] == active_pid:
                    specs = _extract_sync_specs(rec)
                    spec = specs[0] if specs else {}
                    active_meta = {
                        "pluginId": rec["id"], "backendId": str(spec.get("id") or rec["id"]),
                        "label": str(spec.get("label") or rec["id"]), "status": rec["status"],
                        "config": rec.get("config") or {}, "envHints": _collect_sync_env_hints(rec, spec),
                    }
                    break
        return {
            "ok": True, "configured": bool(active_pid), "activeBackend": active_pid or None,
            "backend": active_meta, "hostId": host_id or None, "lastState": last_state,
            "localCounts": counts,
        }
    finally:
        conn.close()


def configure_sync_backend(
    home: str | Path, *, backend: str | None = None, config: dict[str, Any] | None = None,
    disable: bool = False, builtin_dir: str | Path | None = None, workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Configure or disable active cloud sync backend while blocking plaintext credentials."""
    from runtime.plugins.manifest import validate_config
    from runtime.plugins.store import upsert_plugin_record

    home_path = resolve_home(home)
    if not disable:
        _ensure_sync_plugins_ready(home_path, builtin_dir=builtin_dir, workspace=workspace)
    conn = open_db(home_path)
    try:
        prev_pid = get_sync_active_backend(conn)
        if disable:
            set_sync_active_backend(conn, "")
            bump_rev(conn, home_path)
            return {"ok": True, "disabled": True, "previousBackend": prev_pid or None}

        rec, spec = _find_sync_backend(conn, str(backend or ""))
        pid = str(rec["id"])
        env_hints = _collect_sync_env_hints(rec, spec)
        incoming = config if config is not None else {}
        assert_no_secret_config_keys(incoming, env_hints=env_hints)
        merged_cfg = {**(rec.get("config") or {}), **incoming}
        assert_no_secret_config_keys(merged_cfg, env_hints=env_hints)
        validated_cfg, errors = validate_config(merged_cfg, (rec.get("manifest") or {}).get("configSchema") or {})
        if errors:
            raise ValueError(f"同步后端 {pid} 配置校验失败：{'；'.join(errors)}")

        upsert_plugin_record(conn, {**rec, "config": validated_cfg, "updated_at_ms": now_ms()})
        set_sync_active_backend(conn, pid)
        if prev_pid and prev_pid != pid:
            set_sync_last_state(conn, {**get_sync_last_state(conn), "backendPluginId": pid, "remoteRev": "", "lastError": ""})
        bump_rev(conn, home_path)
        return {
            "ok": True, "activeBackend": pid, "backendId": str(spec["id"]).strip(),
            "label": str(spec.get("label") or spec["id"]).strip(),
            "config": validated_cfg, "envHints": env_hints,
        }
    finally:
        conn.close()


def _redact_sync_error(raw: str) -> str:
    text = str(raw or "")
    if not text:
        return ""

    def _scrub_url(match: re.Match[str]) -> str:
        raw_url = match.group(0)
        parsed = urlsplit(raw_url)
        if parsed.username is None and parsed.password is None and "@" not in parsed.netloc:
            return raw_url
        host_part = parsed.netloc.rsplit("@", 1)[-1]
        rebuilt = f"{parsed.scheme}://[REDACTED]@{host_part}{parsed.path}"
        if parsed.query:
            rebuilt += f"?{parsed.query}"
        if parsed.fragment:
            rebuilt += f"#{parsed.fragment}"
        return rebuilt

    scrubbed = _URL_SCHEME_RE.sub(_scrub_url, text)
    return redact_sensitive_text(scrubbed)


def _call_sync_op(
    conn: sqlite3.Connection, home_path: Path, rec: dict[str, Any], *, operation: str, payload: dict[str, Any],
) -> dict[str, Any]:
    from runtime.plugins.effects import WorkspaceTrustError
    from runtime.plugins.runner import MAX_SYNC_STDOUT_BYTES, run_subprocess_stdio
    from runtime.plugins.store import record_plugin_failure, record_plugin_success

    pid, ref_ms = str(rec["id"]), now_ms()
    try:
        out = run_subprocess_stdio(
            conn, home_path, rec, operation=operation, payload=payload,
            apply_effects=False, max_stdout_bytes=MAX_SYNC_STDOUT_BYTES,
        )
        if rec["consecutive_failures"] > 0 or rec["status"] == "tripped":
            record_plugin_success(conn, pid, now_ms_val=ref_ms)
        res = out.get("result")
        if not isinstance(res, dict):
            raise ValueError(f"同步插件 {pid} 执行 {operation} 返回了非对象 result")
        return res
    except WorkspaceTrustError:
        raise
    except Exception as exc:
        safe_err = _redact_sync_error(str(exc))
        record_plugin_failure(conn, pid, safe_err, now_ms_val=ref_ms)
        set_sync_last_state(conn, {**get_sync_last_state(conn), "lastError": safe_err[:500], "lastErrorAtMs": ref_ms})
        bump_rev(conn, home_path)
        raise


def _resolve_sync_target(
    conn: sqlite3.Connection, backend: str | None, backend_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    selector = str(backend or backend_id or "").strip() or get_sync_active_backend(conn)
    return _find_sync_backend(conn, selector)


def probe_sync(home: str | Path, *, backend: str | None = None, backend_id: str | None = None) -> dict[str, Any]:
    """Probe remote connectivity without mutating local or remote state."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec, spec = _resolve_sync_target(conn, backend, backend_id)
        probe_res = _call_sync_op(conn, home_path, rec, operation="sync.probe", payload={})
        return {
            "ok": True, "pluginId": rec["id"], "backendId": str(spec["id"]).strip(),
            "label": str(spec.get("label") or spec["id"]).strip(), "probe": probe_res,
        }
    finally:
        conn.close()


def pull_sync(
    home: str | Path, *, backend: str | None = None, backend_id: str | None = None, dry_run: bool = False,
) -> dict[str, Any]:
    """Fetch remote snapshot and deterministically merge into local SQLite."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec, spec = _resolve_sync_target(conn, backend, backend_id)
        pid, bid = str(rec["id"]), str(spec["id"]).strip()
        fetch_res = _call_sync_op(conn, home_path, rec, operation="sync.fetch", payload={})
        remote_rev = str(fetch_res.get("remoteRev") or "")
        if not fetch_res.get("exists") or fetch_res.get("envelope") is None:
            return {
                "ok": True, "dryRun": bool(dry_run), "pluginId": pid, "backendId": bid,
                "remoteExists": False, "remoteRev": remote_rev, "applied": False,
                "conflicts": [], "message": "远端尚未初始化快照，可运行 sync push 上传本地状态。",
            }
        ref_ms = now_ms()
        merge_res = apply_remote_snapshot(
            conn, home_path, fetch_res["envelope"], dry_run=dry_run, now_ms_val=ref_ms, source_label=bid,
        )
        if not dry_run:
            set_sync_last_state(conn, {
                **get_sync_last_state(conn), "lastSyncAtMs": ref_ms, "lastDirection": "pull",
                "backendPluginId": pid, "backendId": bid, "remoteRev": remote_rev,
                "contentSha256": merge_res["remoteMeta"].get("contentSha256", ""),
                "preferencesSha256": merge_res["mergedPreferencesSha256"],
                "lastConflicts": merge_res["conflicts"], "lastCounts": merge_res["counts"], "lastError": "",
            })
            bump_rev(conn, home_path)
        return {**merge_res, "pluginId": pid, "backendId": bid, "remoteExists": True, "remoteRev": remote_rev}
    finally:
        conn.close()


def _push_with_cas_retry(
    conn: sqlite3.Connection, home_path: Path, rec: dict[str, Any], spec: dict[str, Any], *,
    expected_rev: str, message: str, max_retries: int, direction: str,
    prior_conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    pid, bid = str(rec["id"]), str(spec["id"]).strip()
    all_conflicts: list[dict[str, Any]] = list(prior_conflicts or [])
    cur_rev = expected_rev
    envelope = export_snapshot(conn, home_path)
    last_pref_sha = read_local_preferences(home_path)["sha256"]

    for attempt in range(max(0, int(max_retries)) + 1):
        put_res = _call_sync_op(
            conn, home_path, rec, operation="sync.put",
            payload={"envelope": envelope, "expectedRev": cur_rev, "message": message},
        )
        if not put_res.get("conflict"):
            ref_ms = now_ms()
            new_rev = str(put_res.get("remoteRev") or "")
            counts = collect_local_counts(conn, now_ms_val=ref_ms)
            append_event(
                conn, home_path, "_global", "sync_pushed",
                {
                    "backend": bid, "pluginId": pid, "remoteRev": new_rev,
                    "contentSha256": envelope["contentSha256"], "retries": attempt, "counts": counts,
                },
                ts_ms=ref_ms, bump=False,
            )
            set_sync_last_state(conn, {
                **get_sync_last_state(conn), "lastSyncAtMs": ref_ms, "lastDirection": direction,
                "backendPluginId": pid, "backendId": bid, "remoteRev": new_rev,
                "contentSha256": envelope["contentSha256"], "preferencesSha256": last_pref_sha,
                "lastConflicts": all_conflicts, "lastCounts": counts, "lastError": "",
            })
            bump_rev(conn, home_path)
            return {
                "ok": True, "dryRun": False, "pushed": True, "pluginId": pid, "backendId": bid,
                "remoteRev": new_rev, "contentSha256": envelope["contentSha256"],
                "retries": attempt, "mergedBeforeRetry": attempt > 0, "conflicts": all_conflicts,
                "counts": counts, "detail": str(put_res.get("detail") or ""),
            }
        if attempt >= max_retries:
            err_msg = f"云端同步推送连续发生 {max_retries} 次版本冲突，已中止以防覆盖远端状态，请稍后重试 sync now。"
            set_sync_last_state(conn, {**get_sync_last_state(conn), "lastError": err_msg, "lastErrorAtMs": now_ms()})
            bump_rev(conn, home_path)
            raise RuntimeError(err_msg)
        fetch_res = _call_sync_op(conn, home_path, rec, operation="sync.fetch", payload={})
        if fetch_res.get("exists") and isinstance(fetch_res.get("envelope"), dict):
            merge_res = apply_remote_snapshot(conn, home_path, fetch_res["envelope"], dry_run=False, source_label=bid)
            all_conflicts.extend(merge_res["conflicts"])
            last_pref_sha = merge_res["mergedPreferencesSha256"]
            cur_rev = str(fetch_res.get("remoteRev") or put_res.get("remoteRev") or "")
            set_sync_last_state(conn, {
                **get_sync_last_state(conn), "backendPluginId": pid, "backendId": bid,
                "remoteRev": cur_rev, "preferencesSha256": last_pref_sha,
            })
            envelope = export_snapshot(conn, home_path)
        else:
            cur_rev = str(put_res.get("remoteRev") or "")
    raise RuntimeError("云端同步推送未完成。")


def push_sync(
    home: str | Path, *, backend: str | None = None, backend_id: str | None = None,
    dry_run: bool = False, message: str = "", max_retries: int = DEFAULT_CAS_MAX_RETRIES,
) -> dict[str, Any]:
    """Export local snapshot and push to cloud backend with CAS auto pull-merge-retry."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec, spec = _resolve_sync_target(conn, backend, backend_id)
        pid, bid = str(rec["id"]), str(spec["id"]).strip()
        if dry_run:
            env = export_snapshot(conn, home_path)
            return {
                "ok": True, "dryRun": True, "pushed": False, "pluginId": pid, "backendId": bid,
                "contentSha256": env["contentSha256"], "counts": collect_local_counts(conn),
                "message": message or "dev-lead cloud state sync",
            }
        last_state = get_sync_last_state(conn)
        expected_rev = str(last_state.get("remoteRev") or "") if last_state.get("backendPluginId") == pid else ""
        return _push_with_cas_retry(
            conn, home_path, rec, spec, expected_rev=expected_rev,
            message=message or "dev-lead cloud state sync", max_retries=max_retries, direction="push",
        )
    finally:
        conn.close()


def sync_now(
    home: str | Path, *, backend: str | None = None, backend_id: str | None = None,
    dry_run: bool = False, message: str = "", max_retries: int = DEFAULT_CAS_MAX_RETRIES,
) -> dict[str, Any]:
    """Bidirectional sync: pull + deterministic merge + CAS push."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec, spec = _resolve_sync_target(conn, backend, backend_id)
        pid, bid = str(rec["id"]), str(spec["id"]).strip()
        fetch_res = _call_sync_op(conn, home_path, rec, operation="sync.fetch", payload={})
        remote_exists = bool(fetch_res.get("exists") and isinstance(fetch_res.get("envelope"), dict))
        remote_rev = str(fetch_res.get("remoteRev") or "")
        pull_info: dict[str, Any] | None = None
        conflicts: list[dict[str, Any]] = []
        remote_sha = ""
        if remote_exists:
            pull_info = apply_remote_snapshot(conn, home_path, fetch_res["envelope"], dry_run=dry_run, source_label=bid)
            conflicts.extend(pull_info["conflicts"])
            remote_sha = str(pull_info["remoteMeta"].get("contentSha256") or "")
            if not dry_run:
                set_sync_last_state(conn, {
                    **get_sync_last_state(conn), "backendPluginId": pid, "backendId": bid,
                    "remoteRev": remote_rev, "preferencesSha256": pull_info["mergedPreferencesSha256"],
                })
        if dry_run:
            local_env = export_snapshot(conn, home_path)
            return {
                "ok": True, "dryRun": True, "pluginId": pid, "backendId": bid,
                "remoteExists": remote_exists, "remoteRev": remote_rev, "pull": pull_info,
                "wouldPush": (not remote_exists) or (local_env["contentSha256"] != remote_sha),
                "conflicts": conflicts, "counts": pull_info["counts"] if pull_info else collect_local_counts(conn),
            }
        after_env = export_snapshot(conn, home_path)
        if remote_exists and after_env["contentSha256"] == remote_sha:
            ref_ms = now_ms()
            counts = collect_local_counts(conn, now_ms_val=ref_ms)
            pref_sha = pull_info["mergedPreferencesSha256"] if pull_info else read_local_preferences(home_path)["sha256"]
            set_sync_last_state(conn, {
                **get_sync_last_state(conn), "lastSyncAtMs": ref_ms, "lastDirection": "now",
                "backendPluginId": pid, "backendId": bid, "remoteRev": remote_rev,
                "contentSha256": remote_sha, "preferencesSha256": pref_sha,
                "lastConflicts": conflicts, "lastCounts": counts, "lastError": "",
            })
            bump_rev(conn, home_path)
            return {
                "ok": True, "dryRun": False, "pluginId": pid, "backendId": bid,
                "pulled": True, "pushed": False, "remoteRev": remote_rev,
                "contentSha256": remote_sha, "retries": 0, "pull": pull_info,
                "conflicts": conflicts, "counts": counts,
            }
        push_res = _push_with_cas_retry(
            conn, home_path, rec, spec, expected_rev=remote_rev if remote_exists else "",
            message=message or "dev-lead cloud state sync", max_retries=max_retries,
            direction="now", prior_conflicts=conflicts,
        )
        return {**push_res, "pulled": remote_exists, "pull": pull_info}
    finally:
        conn.close()


__all__ = [
    "DEFAULT_CAS_MAX_RETRIES", "ENVELOPE_VERSION", "MIN_READER_ENVELOPE_VERSION",
    "PRE_SYNC_BACKUP_FILENAME", "SYNC_ACTIVE_BACKEND_KEY", "SYNC_HOST_ID_KEY",
    "SYNC_LAST_STATE_KEY", "SYNC_TOMBSTONES_META_KEY", "SyncEnvelopeError",
    "SyncIntegrityError", "SyncVersionError", "apply_remote_snapshot",
    "assert_no_secret_config_keys", "backup_db_pre_sync", "collect_local_counts",
    "configure_sync_backend", "export_snapshot", "export_snapshot_to_file",
    "get_or_create_host_id", "get_sync_active_backend", "get_sync_last_state",
    "get_sync_status", "import_snapshot_from_file", "list_sync_backends",
    "probe_sync", "pull_sync", "push_sync", "read_local_preferences",
    "set_sync_active_backend", "set_sync_last_state", "sync_now", "validate_envelope",
]
