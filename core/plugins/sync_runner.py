"""Cloud sync transport runner: probe, pull, CAS conflict-retrying push, and bidirectional sync_now.

Invokes sync backend plugins over `subprocess_stdio` (`sync.probe` / `sync.fetch` / `sync.put`);
all SQLite writes execute atomically inside Layer 1 `core/sync.py`.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from core.schema import bump_rev, open_db
from core.store import append_event
from core.sync import (
    apply_remote_snapshot, collect_local_counts, export_snapshot,
    get_sync_active_backend, get_sync_last_state, read_local_preferences,
    set_sync_last_state,
)
from core.utils import now_ms, resolve_home

from .effects import WorkspaceTrustError
from .runner import MAX_SYNC_STDOUT_BYTES, run_subprocess_stdio
from .store import record_plugin_failure, record_plugin_success
from .sync_config import (
    SYNC_CARD_ID, assert_no_secret_config_keys, configure_sync_backend,
    find_sync_backend, get_sync_status, list_sync_backends,
    update_sync_overview_card,
)

DEFAULT_CAS_MAX_RETRIES = 3


def _resolve_target(
    conn: sqlite3.Connection, backend: str | None, backend_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    selector = str(backend or backend_id or "").strip() or get_sync_active_backend(conn)
    return find_sync_backend(conn, selector)


def _call_sync_op(
    conn: sqlite3.Connection, home_path: Path, rec: dict[str, Any], spec: dict[str, Any], *,
    operation: str, payload: dict[str, Any],
) -> dict[str, Any]:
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
        record_plugin_failure(conn, pid, str(exc), now_ms_val=ref_ms)
        prev = get_sync_last_state(conn)
        set_sync_last_state(conn, {**prev, "lastError": str(exc)[:500], "lastErrorAtMs": ref_ms})
        update_sync_overview_card(
            conn, rec, spec, counts=collect_local_counts(conn, now_ms_val=ref_ms),
            last_sync_ms=int(prev.get("lastSyncAtMs") or 0), direction=str(prev.get("lastDirection") or ""),
            remote_rev=str(prev.get("remoteRev") or ""), conflicts=prev.get("lastConflicts") or [],
            last_error=str(exc), now_ms_val=ref_ms,
        )
        bump_rev(conn, home_path)
        raise


def probe_sync(home: str | Path, *, backend: str | None = None, backend_id: str | None = None) -> dict[str, Any]:
    """Probe remote connectivity and return warnings/revision without mutating local or remote state."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec, spec = _resolve_target(conn, backend, backend_id)
        probe_res = _call_sync_op(conn, home_path, rec, spec, operation="sync.probe", payload={})
        return {
            "ok": True, "pluginId": rec["id"], "backendId": str(spec["id"]).strip(),
            "label": str(spec.get("label") or spec["id"]).strip(), "probe": probe_res,
        }
    finally:
        conn.close()


def pull_sync(
    home: str | Path, *, backend: str | None = None, backend_id: str | None = None, dry_run: bool = False,
) -> dict[str, Any]:
    """Fetch remote snapshot and deterministically merge into local SQLite (or preview with dry_run)."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec, spec = _resolve_target(conn, backend, backend_id)
        pid, bid = str(rec["id"]), str(spec["id"]).strip()
        fetch_res = _call_sync_op(conn, home_path, rec, spec, operation="sync.fetch", payload={})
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
            prev = get_sync_last_state(conn)
            set_sync_last_state(conn, {
                **prev, "lastSyncAtMs": ref_ms, "lastDirection": "pull", "backendPluginId": pid,
                "backendId": bid, "remoteRev": remote_rev,
                "contentSha256": merge_res["remoteMeta"].get("contentSha256", ""),
                "preferencesSha256": merge_res["mergedPreferencesSha256"],
                "lastConflicts": merge_res["conflicts"], "lastCounts": merge_res["counts"], "lastError": "",
            })
            update_sync_overview_card(
                conn, rec, spec, counts=merge_res["counts"], last_sync_ms=ref_ms,
                direction="pull", remote_rev=remote_rev, conflicts=merge_res["conflicts"], now_ms_val=ref_ms,
            )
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
            conn, home_path, rec, spec, operation="sync.put",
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
            update_sync_overview_card(
                conn, rec, spec, counts=counts, last_sync_ms=ref_ms, direction=direction,
                remote_rev=new_rev, conflicts=all_conflicts, now_ms_val=ref_ms,
            )
            bump_rev(conn, home_path)
            return {
                "ok": True, "dryRun": False, "pushed": True, "pluginId": pid, "backendId": bid,
                "remoteRev": new_rev, "contentSha256": envelope["contentSha256"],
                "retries": attempt, "mergedBeforeRetry": attempt > 0, "conflicts": all_conflicts,
                "counts": counts, "detail": str(put_res.get("detail") or ""),
            }

        if attempt >= max_retries:
            err_msg = f"云端同步推送连续发生 {max_retries} 次版本冲突，已中止以防覆盖远端状态，请稍后重试 sync now。"
            ref_ms = now_ms()
            prev = get_sync_last_state(conn)
            set_sync_last_state(conn, {**prev, "lastError": err_msg, "lastErrorAtMs": ref_ms})
            update_sync_overview_card(
                conn, rec, spec, counts=collect_local_counts(conn, now_ms_val=ref_ms),
                last_sync_ms=int(prev.get("lastSyncAtMs") or 0), direction=direction,
                remote_rev=str(put_res.get("remoteRev") or cur_rev),
                conflicts=all_conflicts, last_error=err_msg, now_ms_val=ref_ms,
            )
            bump_rev(conn, home_path)
            raise RuntimeError(err_msg)

        fetch_res = _call_sync_op(conn, home_path, rec, spec, operation="sync.fetch", payload={})
        if fetch_res.get("exists") and isinstance(fetch_res.get("envelope"), dict):
            merge_res = apply_remote_snapshot(
                conn, home_path, fetch_res["envelope"], dry_run=False, source_label=bid,
            )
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
    """Export local snapshot and push to cloud backend with CAS conflict auto pull-merge-retry."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec, spec = _resolve_target(conn, backend, backend_id)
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
    """Bidirectional sync: pull + deterministic merge + CAS push (skips redundant put when identical)."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec, spec = _resolve_target(conn, backend, backend_id)
        pid, bid = str(rec["id"]), str(spec["id"]).strip()
        fetch_res = _call_sync_op(conn, home_path, rec, spec, operation="sync.fetch", payload={})
        remote_exists = bool(fetch_res.get("exists") and isinstance(fetch_res.get("envelope"), dict))
        remote_rev = str(fetch_res.get("remoteRev") or "")
        pull_info: dict[str, Any] | None = None
        conflicts: list[dict[str, Any]] = []
        remote_sha = ""

        if remote_exists:
            pull_info = apply_remote_snapshot(
                conn, home_path, fetch_res["envelope"], dry_run=dry_run, source_label=bid,
            )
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
                "remoteExists": remote_exists, "remoteRev": remote_rev,
                "pull": pull_info, "wouldPush": (not remote_exists) or (local_env["contentSha256"] != remote_sha),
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
            update_sync_overview_card(
                conn, rec, spec, counts=counts, last_sync_ms=ref_ms, direction="now",
                remote_rev=remote_rev, conflicts=conflicts, now_ms_val=ref_ms,
            )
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
    "DEFAULT_CAS_MAX_RETRIES", "SYNC_CARD_ID", "assert_no_secret_config_keys",
    "configure_sync_backend", "get_sync_status", "list_sync_backends",
    "probe_sync", "pull_sync", "push_sync", "sync_now",
]
