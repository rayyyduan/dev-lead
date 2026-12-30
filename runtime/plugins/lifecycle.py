"""Lightweight plugin lifecycle: local directory install, disable, and uninstall.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from core.schema import bump_rev, open_db, tx
from core.utils import chmod_private, now_ms, resolve_home

from .manifest import compute_plugin_tree_sha256, evaluate_compatibility, load_manifest
from .registry import BUILTIN_NAMESPACE_PREFIX, discover_plugins
from .store import (
    clear_plugin_ui_state, get_plugin_record, list_plugin_kv,
    purge_plugin_tables, upsert_plugin_record,
)


class PermissionApprovalRequiredError(PermissionError):
    """Raised when installing a plugin with declared permissions without `--approve-permissions`."""

    def __init__(self, message: str, *, required_permissions: dict[str, list[str]]) -> None:
        super().__init__(message)
        self.required_permissions = required_permissions


def _has_any_permissions(perms: dict[str, list[str]]) -> bool:
    return any(bool(items) for items in perms.values())


def _safe_rmtree_within(target: Path, parent_root: Path) -> bool:
    if not target.exists() and not target.is_symlink():
        return False
    resolved_parent = parent_root.resolve()
    if target.is_symlink():
        if not target.parent.resolve().is_relative_to(resolved_parent):
            raise ValueError(f"拒绝删除越界路径：{target}（不在 {resolved_parent} 内）")
        target.unlink()
        return True
    resolved_target = target.resolve()
    if resolved_target == resolved_parent or not resolved_target.is_relative_to(resolved_parent):
        raise ValueError(f"拒绝删除越界路径：{resolved_target}（不在 {resolved_parent} 内）")
    shutil.rmtree(resolved_target)
    return True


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
    """Install a local user plugin directory into `<home>/plugins/<id>`."""
    home_path = resolve_home(home)
    src = Path(source).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"插件源路径不存在：{source}")
    if not src.is_dir():
        raise ValueError(f"仅支持安装本地插件目录：{source}")

    manifest = load_manifest(src)
    builtin_ids = discover_plugins(home_path, builtin_dir=builtin_dir)["builtin_ids"]
    if manifest.id in builtin_ids or manifest.id.startswith(BUILTIN_NAMESPACE_PREFIX):
        raise ValueError(f"内置插件 ID ({manifest.id}) 受保护，禁止外部安装覆盖或冒用 builtin.* 命名空间。")

    compat_res = evaluate_compatibility(
        manifest, kernel_version=kernel_version,
        plugin_api_version=plugin_api_version, supported_capabilities=supported_capabilities,
    )
    if not compat_res.compatible:
        raise ValueError(f"插件 {manifest.id} v{manifest.version} 与当前内核不兼容：{'；'.join(compat_res.reasons)}")

    if _has_any_permissions(manifest.permissions) and not approve_permissions:
        raise PermissionApprovalRequiredError(
            f"插件 {manifest.id} 申请以下权限：{manifest.permissions}；确认后请携带 --approve-permissions 安装。",
            required_permissions=manifest.permissions,
        )

    # Validate plugin tree & block escaping symlinks BEFORE copying anything to disk.
    compute_plugin_tree_sha256(src)

    plugins_root = home_path / "plugins"
    plugins_root.mkdir(parents=True, exist_ok=True)
    chmod_private(plugins_root, 0o700)
    target_dir = plugins_root / manifest.id
    if target_dir.exists() or target_dir.is_symlink():
        raise FileExistsError(f"插件 {manifest.id} 已存在，请先卸载后再重新安装。")

    conn: sqlite3.Connection | None = None
    try:
        shutil.copytree(
            src, target_dir, symlinks=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".git", ".DS_Store"),
        )
        disk_sha = compute_plugin_tree_sha256(target_dir)
        conn = open_db(home_path)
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
        _safe_rmtree_within(target_dir, plugins_root)
        raise
    finally:
        if conn is not None:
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
                removed_data = _safe_rmtree_within(home_path / "plugin-data" / plugin_id, home_path / "plugin-data")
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
            _safe_rmtree_within(Path(rec["root_path"]), home_path / "plugins")
            if rec["source_layer"] == "user"
            else False
        )
        deleted_rows = purge_plugin_tables(conn, plugin_id, purge_kv=purge_data)
        removed_data = (
            _safe_rmtree_within(home_path / "plugin-data" / plugin_id, home_path / "plugin-data")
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
    "PermissionApprovalRequiredError",
    "disable_plugin",
    "install_plugin",
    "uninstall_plugin",
]
