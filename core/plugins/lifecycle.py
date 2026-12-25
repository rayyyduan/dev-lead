"""Atomic plugin lifecycle: install, upgrade (permission guard + SAVEPOINT rollback), downgrade, disable, uninstall.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Callable, Iterable

from core.schema import bump_rev, open_db, tx
from core.utils import now_ms, resolve_home

from .compat import compare_versions
from .doctor import doctor_plugins
from .manifest import compute_plugin_tree_sha256, load_manifest
from .registry import BUILTIN_NAMESPACE_PREFIX, discover_plugins
from .staging import (
    DataDowngradeError, PermissionApprovalRequiredError, PermissionEscalationError,
    check_compat_or_raise, compute_added_permissions, has_any_permissions,
    rollback_plugin_dir, run_plugin_migration, safe_rmtree_within,
    stage_plugin_source, swap_plugin_dir_with_backup,
)
from .store import (
    clear_plugin_ui_state, export_plugin_kv_backup, get_plugin_kv_max_schema_version,
    get_plugin_record, list_plugin_kv, purge_plugin_tables, upsert_plugin_record,
)


def install_plugin(
    home: str | Path,
    source: str | Path,
    *,
    approve_permissions: bool = False,
    builtin_dir: str | Path | None = None,
    kernel_version: str | None = None,
    plugin_api_version: str | None = None,
    supported_capabilities: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Install a user plugin atomically via `.staging`, enforcing ID, compat, and permission guards."""
    home_path = resolve_home(home)
    stage_dir = stage_plugin_source(home_path, source)
    moved_to_target = False
    try:
        manifest = load_manifest(stage_dir)
        builtin_ids = discover_plugins(home_path, builtin_dir=builtin_dir)["builtin_ids"]
        if manifest.id in builtin_ids or manifest.id.startswith(BUILTIN_NAMESPACE_PREFIX):
            raise ValueError(f"内置插件 ID ({manifest.id}) 受保护，禁止外部安装覆盖或冒用 builtin.* 命名空间。")

        compat_res = check_compat_or_raise(
            manifest, stage_dir, kernel_version=kernel_version,
            plugin_api_version=plugin_api_version, supported_capabilities=supported_capabilities,
        )
        if has_any_permissions(manifest.permissions) and not approve_permissions:
            raise PermissionApprovalRequiredError(
                f"插件 {manifest.id} 申请以下权限：{manifest.permissions}；确认后请携带 --approve-permissions 安装。",
                required_permissions=manifest.permissions,
            )

        target_dir = home_path / "plugins" / manifest.id
        if target_dir.exists():
            raise FileExistsError(f"插件 {manifest.id} 已存在，请使用 plugin upgrade 升级。")

        disk_sha = compute_plugin_tree_sha256(stage_dir)
        os.replace(stage_dir, target_dir)
        moved_to_target = True

        conn = open_db(home_path)
        try:
            ts = now_ms()
            record = upsert_plugin_record(conn, {
                "id": manifest.id, "version": manifest.version, "source_layer": "user",
                "root_path": str(target_dir.resolve()), "manifest": manifest.to_dict(),
                "pre_tool_filter": manifest.pre_tool_filter, "failure_policy": manifest.failure_policy,
                "sha256": disk_sha, "trusted_sha256": "",
                "data_schema_version": manifest.data_schema_version,
                "status": compat_res.status, "permissions_approved": manifest.permissions,
                "diagnostics": list(compat_res.reasons), "installed_at_ms": ts, "updated_at_ms": ts,
            })
            bump_rev(conn, home_path)
            return {"ok": True, "action": "installed", "plugin": record}
        except Exception:
            if moved_to_target:
                safe_rmtree_within(target_dir, home_path / "plugins")
            raise
        finally:
            conn.close()
    finally:
        if not moved_to_target and stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)


def upgrade_plugin(
    home: str | Path,
    plugin_id: str,
    new_source: str | Path,
    *,
    approve_permissions: bool = False,
    migrate_fn: Callable[[sqlite3.Connection, str, int, int], None] | None = None,
    kernel_version: str | None = None,
    plugin_api_version: str | None = None,
    supported_capabilities: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Upgrade a user plugin with permission-escalation guard, backup, SAVEPOINT migration, and rollback."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    stage_dir: Path | None = None
    backup_dir: Path | None = None
    try:
        old_rec = get_plugin_record(conn, plugin_id)
        if old_rec is None:
            raise FileNotFoundError(f"未找到已安装插件：{plugin_id}")
        if old_rec["source_layer"] != "user":
            raise ValueError(f"插件 {plugin_id} 属于 {old_rec['source_layer']} 层，仅支持升级用户层插件（内置插件请运行 ./update.sh）。")

        stage_dir = stage_plugin_source(home_path, new_source)
        new_manifest = load_manifest(stage_dir)
        if new_manifest.id != plugin_id:
            raise ValueError(f"升级包插件 ID ({new_manifest.id}) 与目标插件 ({plugin_id}) 不一致。")
        if compare_versions(new_manifest.version, old_rec["version"]) < 0:
            raise ValueError(f"目标版本 {new_manifest.version} 低于当前版本 {old_rec['version']}，请改用 downgrade_plugin。")

        compat_res = check_compat_or_raise(
            new_manifest, stage_dir, kernel_version=kernel_version,
            plugin_api_version=plugin_api_version, supported_capabilities=supported_capabilities,
        )
        added_perms = compute_added_permissions(new_manifest.permissions, old_rec["permissions_approved"])
        if added_perms and not approve_permissions:
            raise PermissionEscalationError(
                f"插件 {plugin_id} 升级到 {new_manifest.version} 新增了未授权权限：{added_perms}，"
                "禁止静默提权；确认风险后请携带 --approve-permissions 重新升级。",
                added_permissions=added_perms,
            )

        stored_schema = max(old_rec["data_schema_version"], get_plugin_kv_max_schema_version(conn, plugin_id))
        if stored_schema > new_manifest.data_schema_version:
            raise DataDowngradeError(
                f"本地数据版本为 v{stored_schema}，新包仅支持 v{new_manifest.data_schema_version}，已中止升级。"
            )

        kv_backup = export_plugin_kv_backup(conn, home_path, plugin_id, tag=f"pre-upgrade-v{stored_schema}")
        target_dir = Path(old_rec["root_path"]).resolve()
        new_sha = compute_plugin_tree_sha256(stage_dir)
        backup_dir = swap_plugin_dir_with_backup(home_path, plugin_id, old_rec["version"], target_dir, stage_dir)
        stage_dir = None

        try:
            with tx(conn):
                if new_manifest.data_schema_version > stored_schema:
                    with tx(conn):  # Nested SAVEPOINT around plugin data migration
                        run_plugin_migration(
                            conn, target_dir, new_manifest, stored_schema,
                            new_manifest.data_schema_version, migrate_fn,
                        )
                updated = upsert_plugin_record(conn, {
                    **old_rec, "version": new_manifest.version, "manifest": new_manifest.to_dict(),
                    "pre_tool_filter": new_manifest.pre_tool_filter, "failure_policy": new_manifest.failure_policy,
                    "sha256": new_sha, "data_schema_version": new_manifest.data_schema_version,
                    "status": "disabled" if old_rec["status"] == "disabled" else compat_res.status,
                    "permissions_approved": new_manifest.permissions,
                    "diagnostics": list(compat_res.reasons),
                    "consecutive_failures": 0, "trip_count": 0, "tripped_until_ms": None,
                    "last_error": "", "updated_at_ms": now_ms(),
                })
        except Exception:
            rollback_plugin_dir(home_path, target_dir, backup_dir)
            raise

        shutil.rmtree(backup_dir, ignore_errors=True)
        bump_rev(conn, home_path)
        return {"ok": True, "action": "upgraded", "plugin": updated, "kvBackupPath": str(kv_backup)}
    finally:
        if stage_dir is not None and stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        conn.close()


def downgrade_plugin(
    home: str | Path,
    plugin_id: str,
    target_source: str | Path,
    *,
    approve_permissions: bool = False,
    kernel_version: str | None = None,
    plugin_api_version: str | None = None,
    supported_capabilities: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Downgrade a user plugin while blocking lower versions from overwriting higher-schema data."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    stage_dir: Path | None = None
    backup_dir: Path | None = None
    try:
        old_rec = get_plugin_record(conn, plugin_id)
        if old_rec is None:
            raise FileNotFoundError(f"未找到已安装插件：{plugin_id}")
        if old_rec["source_layer"] != "user":
            raise ValueError(f"插件 {plugin_id} 属于 {old_rec['source_layer']} 层，仅支持降级用户层插件。")

        stage_dir = stage_plugin_source(home_path, target_source)
        target_manifest = load_manifest(stage_dir)
        if target_manifest.id != plugin_id:
            raise ValueError(f"目标包插件 ID ({target_manifest.id}) 与 {plugin_id} 不一致。")
        compat_res = check_compat_or_raise(
            target_manifest, stage_dir, kernel_version=kernel_version,
            plugin_api_version=plugin_api_version, supported_capabilities=supported_capabilities,
        )
        stored_schema = max(old_rec["data_schema_version"], get_plugin_kv_max_schema_version(conn, plugin_id))
        if stored_schema > target_manifest.data_schema_version:
            raise DataDowngradeError(
                f"本地插件 {plugin_id} 数据版本为 v{stored_schema}，目标版本 {target_manifest.version} "
                f"仅支持 v{target_manifest.data_schema_version}，已拦截降级以防低版本覆写高版本数据。"
            )
        added_perms = compute_added_permissions(target_manifest.permissions, old_rec["permissions_approved"])
        if added_perms and not approve_permissions:
            raise PermissionEscalationError(
                f"目标版本申请了未授权权限：{added_perms}；确认后请携带 --approve-permissions。",
                added_permissions=added_perms,
            )

        target_dir = Path(old_rec["root_path"]).resolve()
        new_sha = compute_plugin_tree_sha256(stage_dir)
        backup_dir = swap_plugin_dir_with_backup(home_path, plugin_id, old_rec["version"], target_dir, stage_dir)
        stage_dir = None
        try:
            updated = upsert_plugin_record(conn, {
                **old_rec, "version": target_manifest.version, "manifest": target_manifest.to_dict(),
                "pre_tool_filter": target_manifest.pre_tool_filter, "failure_policy": target_manifest.failure_policy,
                "sha256": new_sha, "data_schema_version": target_manifest.data_schema_version,
                "status": "disabled" if old_rec["status"] == "disabled" else compat_res.status,
                "permissions_approved": target_manifest.permissions,
                "diagnostics": list(compat_res.reasons), "updated_at_ms": now_ms(),
            })
        except Exception:
            rollback_plugin_dir(home_path, target_dir, backup_dir)
            raise
        shutil.rmtree(backup_dir, ignore_errors=True)
        bump_rev(conn, home_path)
        return {"ok": True, "action": "downgraded", "plugin": updated}
    finally:
        if stage_dir is not None and stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        conn.close()


def disable_plugin(home: str | Path, plugin_id: str) -> dict[str, Any]:
    """Disable a plugin: clear UI state cards immediately while preserving KV and cursors."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec = get_plugin_record(conn, plugin_id)
        if rec is None:
            raise FileNotFoundError(f"未找到插件：{plugin_id}")
        with tx(conn):
            cleared_ui = clear_plugin_ui_state(conn, plugin_id)
            updated = upsert_plugin_record(
                conn, {**rec, "status": "disabled", "tripped_until_ms": None, "updated_at_ms": now_ms()},
            )
        bump_rev(conn, home_path)
        return {
            "ok": True, "action": "disabled", "pluginId": plugin_id, "plugin": updated,
            "clearedUiCards": cleared_ui, "kvPreserved": True, "cursorsPreserved": True,
        }
    finally:
        conn.close()


def uninstall_plugin(home: str | Path, plugin_id: str, *, purge_data: bool = False) -> dict[str, Any]:
    """Uninstall a plugin; builtin converts to disable; `--purge-data` wipes all 4 plugin tables & private dir."""
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        rec = get_plugin_record(conn, plugin_id)
        if rec is None:
            if purge_data:
                counts = purge_plugin_tables(conn, plugin_id, purge_kv=True)
                removed_data = safe_rmtree_within(home_path / "plugin-data" / plugin_id, home_path / "plugin-data")
                bump_rev(conn, home_path)
                return {
                    "ok": True, "action": "purged_orphan", "pluginId": plugin_id,
                    "purgedData": True, "deletedRows": counts, "removedDataDir": removed_data,
                }
            raise FileNotFoundError(f"未找到插件：{plugin_id}")

        if rec["source_layer"] == "builtin" or plugin_id.startswith(BUILTIN_NAMESPACE_PREFIX):
            conn.close()
            res = disable_plugin(home_path, plugin_id)
            return {**res, "action": "disabled_builtin", "message": f"内置插件 {plugin_id} 不允许删除仓库目录，已自动转为停用状态。"}

        removed_code = (
            safe_rmtree_within(Path(rec["root_path"]), home_path / "plugins")
            if rec["source_layer"] == "user"
            else False
        )
        deleted_rows = purge_plugin_tables(conn, plugin_id, purge_kv=purge_data)
        removed_data = (
            safe_rmtree_within(home_path / "plugin-data" / plugin_id, home_path / "plugin-data")
            if purge_data
            else False
        )
        remaining_kv = 0 if purge_data else len(list_plugin_kv(conn, plugin_id, include_expired=True))
        bump_rev(conn, home_path)
        return {
            "ok": True, "action": "uninstalled", "pluginId": plugin_id,
            "sourceLayer": rec["source_layer"], "purgedData": bool(purge_data),
            "deletedRows": deleted_rows, "removedCodeDir": removed_code,
            "removedDataDir": removed_data, "remainingKvEntries": remaining_kv,
        }
    finally:
        conn.close()


__all__ = [
    "DataDowngradeError", "PermissionApprovalRequiredError", "PermissionEscalationError",
    "disable_plugin", "doctor_plugins", "downgrade_plugin",
    "install_plugin", "uninstall_plugin", "upgrade_plugin",
]
