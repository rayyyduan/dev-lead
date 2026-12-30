"""Cursor-based async event pump, patrol scheduler, and allowlisted panel action RPC.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from core.errors import ERROR_PLUGIN_UNAVAILABLE, KernelError
from core.schema import open_db
from core.store import list_decisions, list_instances, list_tasks
from core.utils import chmod_private, jloads, now_ms, resolve_home

from .effects import WorkspaceTrustError, apply_plugin_effects
from .runner import run_inproc_python, run_subprocess_stdio
from .store import (
    get_plugin_cursor, get_plugin_record, is_plugin_circuit_open,
    list_plugin_records, record_plugin_failure, record_plugin_success,
    set_plugin_cursor,
)

PUMP_LOCK_FILENAME = ".pump.lock"
DEFAULT_EVENT_BATCH_LIMIT = 50
DEFAULT_PATROL_INTERVAL_SEC = 1800


def _subscribed_event_types(rec: dict[str, Any]) -> set[str]:
    notifiers = ((rec.get("manifest") or {}).get("contributes") or {}).get("notifiers") or []
    types: set[str] = set()
    for item in notifiers:
        if not isinstance(item, dict):
            continue
        raw = item.get("eventTypes") or []
        if not raw:
            types.add("*")
        elif isinstance(raw, list):
            types.update(ev.strip() for ev in raw if isinstance(ev, str) and ev.strip())
    return types


def _build_read_payload(conn: sqlite3.Connection, rec: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    approved_k = set((rec.get("permissions_approved") or {}).get("kernel") or [])
    payload = dict(base)
    if "tasks.read" in approved_k or "state.read" in approved_k:
        payload["instances"] = list_instances(conn)
        payload["tasks"] = list_tasks(conn)
    if "decisions.read" in approved_k or "state.read" in approved_k:
        payload["decisions"] = list_decisions(conn)
    return payload


def _invoke_plugin_op(
    conn: sqlite3.Connection, home_path: Path, rec: dict[str, Any], *,
    operation: str, payload: dict[str, Any], default_names: tuple[str, ...],
) -> dict[str, Any]:
    mode = str(((rec.get("manifest") or {}).get("runtime") or {}).get("mode") or "subprocess_stdio")
    if mode == "subprocess_stdio":
        return run_subprocess_stdio(conn, home_path, rec, operation=operation, payload=payload, apply_effects=True)
    if mode == "inproc_python":
        raw = run_inproc_python(
            conn, home_path, rec, available_kwargs={"operation": operation, "payload": payload},
            default_names=default_names,
        )
        eff = apply_plugin_effects(conn, home_path, rec, raw.get("effects") if isinstance(raw, dict) else None)
        return {"ok": True, "pluginId": rec["id"], "operation": operation, "result": raw, "effects": eff}
    raise ValueError(f"插件 {rec['id']} 为 {mode} 模式，不支持执行 {operation}")


def _acquire_pump_lock(home_path: Path) -> int | None:
    home_path.mkdir(parents=True, exist_ok=True)
    lock_path = home_path / PUMP_LOCK_FILENAME
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    chmod_private(lock_path, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except (BlockingIOError, PermissionError, OSError):
        os.close(fd)
        return None


def _release_pump_lock(lock_fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(lock_fd, 0, os.SEEK_SET)
            msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        os.close(lock_fd)


def pump_events(
    home: str | Path, *, plugin_id: str | None = None,
    batch_limit: int = DEFAULT_EVENT_BATCH_LIMIT, now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Drain incremental `events` rows per notifier plugin using `plugin_cursors` and `.pump.lock`."""
    home_path = resolve_home(home)
    lock_fd = _acquire_pump_lock(home_path)
    if lock_fd is None:
        return {"ok": True, "skipped": "locked", "deliveredCount": 0, "results": []}

    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    safe_limit = max(1, min(int(batch_limit), 200))
    results: list[dict[str, Any]] = []
    delivered_total = 0

    try:
        conn = open_db(home_path)
        try:
            candidates = [
                r for r in list_plugin_records(conn)
                if r["status"] in ("enabled", "enabled_degraded", "tripped")
                and bool(((r.get("manifest") or {}).get("contributes") or {}).get("notifiers"))
                and (plugin_id is None or r["id"] == plugin_id)
            ]
            for rec in candidates:
                pid = str(rec["id"])
                if is_plugin_circuit_open(rec, now_ms_val=ref_ms):
                    results.append({"pluginId": pid, "status": "skipped_tripped", "delivered": 0})
                    continue

                subscribed = _subscribed_event_types(rec)
                raw_cursor = get_plugin_cursor(conn, pid, "events")
                last_id = int(raw_cursor) if (raw_cursor and raw_cursor.isdigit()) else 0
                rows = conn.execute(
                    "SELECT id, lead_name, ts_ms, iso, event_type, payload_json "
                    "FROM events WHERE id > ? ORDER BY id ASC LIMIT ?",
                    (last_id, safe_limit),
                ).fetchall()
                if not rows:
                    results.append({"pluginId": pid, "status": "idle", "cursor": last_id, "delivered": 0})
                    continue

                max_id = int(rows[-1]["id"])
                matched = [
                    {
                        "id": int(row["id"]), "leadName": row["lead_name"], "tsMs": int(row["ts_ms"]),
                        "iso": row["iso"], "eventType": str(row["event_type"]),
                        "payload": jloads(row["payload_json"], {}),
                    }
                    for row in rows
                    if "*" in subscribed or str(row["event_type"]) in subscribed
                ]
                if not matched:
                    set_plugin_cursor(conn, pid, "events", str(max_id), now_ms_val=ref_ms)
                    results.append({"pluginId": pid, "status": "advanced_empty", "cursor": max_id, "delivered": 0})
                    continue

                try:
                    op_res = _invoke_plugin_op(
                        conn, home_path, rec, operation="notifier.deliver",
                        payload={"events": matched, "fromCursor": last_id, "toCursor": max_id},
                        default_names=("deliver_events", "on_events", "run"),
                    )
                    set_plugin_cursor(conn, pid, "events", str(max_id), now_ms_val=ref_ms)
                    if rec["consecutive_failures"] > 0 or rec["status"] == "tripped":
                        record_plugin_success(conn, pid, now_ms_val=ref_ms)
                    delivered_total += len(matched)
                    results.append({
                        "pluginId": pid, "status": "delivered", "delivered": len(matched),
                        "cursor": max_id, "effects": op_res.get("effects"),
                    })
                except WorkspaceTrustError as exc:
                    results.append({"pluginId": pid, "status": "untrusted", "delivered": 0, "cursor": last_id, "error": str(exc)})
                except Exception as exc:
                    fail_info = record_plugin_failure(conn, pid, str(exc), now_ms_val=ref_ms)
                    results.append({
                        "pluginId": pid, "status": "tripped" if fail_info.get("tripped") else "failed",
                        "delivered": 0, "cursor": last_id, "error": str(exc),
                        "consecutiveFailures": fail_info["consecutive_failures"],
                    })
        finally:
            conn.close()
        return {"ok": True, "deliveredCount": delivered_total, "results": results}
    finally:
        _release_pump_lock(lock_fd)


def _detached_popen_kwargs(env: dict[str, str], *, os_name: str | None = None) -> dict[str, Any]:
    target_os = os.name if os_name is None else os_name
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "close_fds": True,
    }
    if target_os == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    else:
        popen_kwargs["start_new_session"] = True
    return popen_kwargs


def trigger_async_pump(home: str | Path, *, conn: sqlite3.Connection | None = None) -> bool:
    """Spawn a short-lived detached `plugin pump-events` worker if an active notifier exists (0ms block)."""
    if os.environ.get("DEV_LEAD_IN_PUMP") == "1" or os.environ.get("DEV_LEAD_DISABLE_ASYNC_PUMP") == "1":
        return False
    home_path = resolve_home(home)
    own_conn, db_conn = (conn is None), conn
    try:
        if db_conn is None:
            if not (home_path / "dev-lead.db").is_file():
                return False
            db_conn = open_db(home_path)
        ref_ms = now_ms()
        has_active = any(
            r["status"] in ("enabled", "enabled_degraded", "tripped")
            and bool(((r.get("manifest") or {}).get("contributes") or {}).get("notifiers"))
            and not is_plugin_circuit_open(r, now_ms_val=ref_ms)
            for r in list_plugin_records(db_conn)
        )
        if not has_active:
            return False
    except Exception:
        return False
    finally:
        if own_conn and db_conn is not None:
            db_conn.close()

    try:
        cli_path = Path(__file__).resolve().parent.parent / "cli.py"
        env = {**os.environ, "DEV_LEAD_IN_PUMP": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        subprocess.Popen(
            [sys.executable, str(cli_path), "--home", str(home_path), "plugin", "pump-events"],
            **_detached_popen_kwargs(env),
        )
        return True
    except Exception:
        return False


def run_patrols(
    home: str | Path, *, plugin_id: str | None = None, force: bool = False,
    workspace: str | Path | None = None, now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Run due patrol plugins honoring `defaultIntervalSec` and `plugin_cursors`."""
    home_path = resolve_home(home)
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    ws_str = str(Path(workspace).expanduser().resolve()) if (workspace and str(workspace).strip()) else ""
    results: list[dict[str, Any]] = []

    conn = open_db(home_path)
    try:
        candidates = [
            r for r in list_plugin_records(conn)
            if r["status"] in ("enabled", "enabled_degraded", "tripped")
            and bool(((r.get("manifest") or {}).get("contributes") or {}).get("patrols"))
            and (plugin_id is None or r["id"] == plugin_id)
        ]
        for rec in candidates:
            pid = str(rec["id"])
            if is_plugin_circuit_open(rec, now_ms_val=ref_ms):
                results.append({"pluginId": pid, "status": "skipped_tripped"})
                continue
            for p_decl in (((rec.get("manifest") or {}).get("contributes") or {}).get("patrols") or []):
                if not isinstance(p_decl, dict):
                    continue
                patrol_id = str(p_decl.get("id") or "default").strip() or "default"
                interval_sec = max(1, int(p_decl.get("defaultIntervalSec") or DEFAULT_PATROL_INTERVAL_SEC))
                stream_name = f"patrol:{patrol_id}"
                raw_last = get_plugin_cursor(conn, pid, stream_name)
                last_run = int(raw_last) if (raw_last and raw_last.isdigit()) else 0
                if not force and last_run > 0 and (ref_ms - last_run) < interval_sec * 1000:
                    results.append({
                        "pluginId": pid, "patrolId": patrol_id, "status": "skipped_interval",
                        "nextDueMs": last_run + interval_sec * 1000,
                    })
                    continue

                payload = _build_read_payload(conn, rec, {"patrolId": patrol_id, "force": bool(force), "workspace": ws_str})
                try:
                    op_res = _invoke_plugin_op(
                        conn, home_path, rec, operation=f"patrol.{patrol_id}",
                        payload=payload, default_names=("run_patrol", "patrol", "run"),
                    )
                    set_plugin_cursor(conn, pid, stream_name, str(ref_ms), now_ms_val=ref_ms)
                    if rec["consecutive_failures"] > 0 or rec["status"] == "tripped":
                        record_plugin_success(conn, pid, now_ms_val=ref_ms)
                    results.append({
                        "pluginId": pid, "patrolId": patrol_id, "status": "ok",
                        "result": op_res.get("result"), "effects": op_res.get("effects"),
                    })
                except WorkspaceTrustError as exc:
                    results.append({"pluginId": pid, "patrolId": patrol_id, "status": "untrusted", "error": str(exc)})
                    break
                except Exception as exc:
                    fail_info = record_plugin_failure(conn, pid, str(exc), now_ms_val=ref_ms)
                    results.append({
                        "pluginId": pid, "patrolId": patrol_id,
                        "status": "tripped" if fail_info.get("tripped") else "failed", "error": str(exc),
                    })
        return {"ok": True, "ranCount": sum(1 for r in results if r.get("status") == "ok"), "results": results}
    finally:
        conn.close()


def run_plugin_action(
    home: str | Path, plugin_id: str, action_id: str, *, payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a panel slot action strictly allowlisted in `contributes.panelSlots[*].allowedActions`."""
    clean_action = str(action_id or "").strip()
    if not clean_action:
        raise ValueError("action_id 不能为空")
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec = get_plugin_record(conn, plugin_id)
        if rec is None:
            raise FileNotFoundError(f"未找到插件：{plugin_id}")
        if rec["status"] not in ("enabled", "enabled_degraded"):
            raise KernelError(
                ERROR_PLUGIN_UNAVAILABLE,
                f"插件 {plugin_id} 当前状态为 {rec['status']}，无法执行面板动作。",
                details={"pluginId": plugin_id, "status": rec["status"]},
            )

        allowed: set[str] = set()
        for slot in (((rec.get("manifest") or {}).get("contributes") or {}).get("panelSlots") or []):
            if isinstance(slot, dict) and isinstance(slot.get("allowedActions"), list):
                allowed.update(a.strip() for a in slot["allowedActions"] if isinstance(a, str) and a.strip())
        if clean_action not in allowed:
            raise PermissionError(
                f"动作 {clean_action!r} 不在插件 {plugin_id} 声明的 allowedActions 白名单中（允许：{sorted(allowed)}）。"
            )

        sync_backends = ((rec.get("manifest") or {}).get("contributes") or {}).get("syncBackends") or []
        if clean_action == "sync_now" and sync_backends:
            from core.extensions import require_sync_provider

            sync_provider = require_sync_provider()
            conn.close()
            conn = None  # type: ignore[assignment]
            sync_res = sync_provider.sync_now(home_path, backend_id=str(rec["id"]))
            return {
                "ok": True, "pluginId": plugin_id, "action": clean_action,
                "result": sync_res, "effects": {"applied": {}, "denied": [], "ignored": []},
            }

        ref_ms = now_ms()
        full_payload = _build_read_payload(conn, rec, {"action": clean_action, "payload": payload or {}})
        try:
            op_res = _invoke_plugin_op(
                conn, home_path, rec, operation="panel.action",
                payload=full_payload, default_names=("handle_action", "on_action", "run"),
            )
            if rec["consecutive_failures"] > 0:
                record_plugin_success(conn, plugin_id, now_ms_val=ref_ms)
            return {
                "ok": True, "pluginId": plugin_id, "action": clean_action,
                "result": op_res.get("result"), "effects": op_res.get("effects"),
            }
        except WorkspaceTrustError:
            raise
        except Exception as exc:
            record_plugin_failure(conn, plugin_id, str(exc), now_ms_val=ref_ms)
            raise
    finally:
        if conn is not None:
            conn.close()


__all__ = [
    "DEFAULT_EVENT_BATCH_LIMIT", "DEFAULT_PATROL_INTERVAL_SEC", "PUMP_LOCK_FILENAME",
    "pump_events", "run_patrols", "run_plugin_action", "trigger_async_pump",
]
