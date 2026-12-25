"""Staging, permission diffing, safe directory cleanup, and data migration helpers for plugin lifecycle.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterable

from core.utils import chmod_private, now_ms

from .compat import MANIFEST_FILENAME, evaluate_compatibility, resolve_compatible_version
from .manifest import PluginManifest


class PermissionApprovalRequiredError(PermissionError):
    """Raised when installing a plugin with declared permissions without `--approve-permissions`."""

    def __init__(self, message: str, *, required_permissions: dict[str, list[str]]) -> None:
        super().__init__(message)
        self.required_permissions = required_permissions


class PermissionEscalationError(PermissionError):
    """Raised when an upgrade/downgrade requests new permissions not previously approved."""

    def __init__(self, message: str, *, added_permissions: dict[str, list[str]]) -> None:
        super().__init__(message)
        self.added_permissions = added_permissions


class DataDowngradeError(ValueError):
    """Raised when downgrading a plugin whose stored data schema is newer than target version."""


def compute_added_permissions(
    new_perms: dict[str, list[str]],
    approved: dict[str, list[str]],
) -> dict[str, list[str]]:
    added: dict[str, list[str]] = {}
    for category, items in new_perms.items():
        diff = sorted(set(items) - set(approved.get(category, [])))
        if diff:
            added[category] = diff
    return added


def has_any_permissions(perms: dict[str, list[str]]) -> bool:
    return any(bool(items) for items in perms.values())


def safe_rmtree_within(target: Path, parent_root: Path) -> bool:
    if not target.exists():
        return False
    resolved_target = target.resolve()
    resolved_parent = parent_root.resolve()
    if resolved_target == resolved_parent or not resolved_target.is_relative_to(resolved_parent):
        raise ValueError(f"拒绝删除越界路径：{resolved_target}（不在 {resolved_parent} 内）")
    shutil.rmtree(resolved_target)
    return True


def stage_plugin_source(home_path: Path, source: str | Path) -> Path:
    """Copy a local plugin directory or safe `.zip` archive into `<home>/plugins/.staging/`."""
    src = Path(source).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"插件源路径不存在：{source}")
    staging_root = home_path / "plugins" / ".staging"
    staging_root.mkdir(parents=True, exist_ok=True)
    chmod_private(staging_root, 0o700)
    stage_dir = staging_root / f"stage-{now_ms()}-{uuid.uuid4().hex[:8]}"

    if src.is_dir():
        shutil.copytree(
            src, stage_dir,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".git", ".DS_Store"),
        )
        return stage_dir

    if src.is_file() and src.suffix.lower() == ".zip":
        stage_dir.mkdir(parents=True, exist_ok=True)
        resolved_stage = stage_dir.resolve()
        with zipfile.ZipFile(src, "r") as zf:
            for member in zf.infolist():
                dest = (resolved_stage / member.filename).resolve()
                if not dest.is_relative_to(resolved_stage):
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    raise ValueError(f"压缩包包含越界路径：{member.filename}")
            zf.extractall(resolved_stage)
        if not (stage_dir / MANIFEST_FILENAME).is_file():
            subdirs = [p for p in stage_dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
            if len(subdirs) == 1 and (subdirs[0] / MANIFEST_FILENAME).is_file():
                unwrapped = staging_root / f"unwrap-{uuid.uuid4().hex[:8]}"
                os.replace(subdirs[0], unwrapped)
                shutil.rmtree(stage_dir, ignore_errors=True)
                return unwrapped
        return stage_dir

    raise ValueError(f"不支持的插件源格式：{source}（仅支持本地目录或 .zip 压缩包）")


def check_compat_or_raise(
    manifest: PluginManifest,
    stage_dir: Path,
    *,
    kernel_version: str | None,
    plugin_api_version: str | None,
    supported_capabilities: Iterable[str] | None,
) -> Any:
    compat_res = evaluate_compatibility(
        manifest, kernel_version=kernel_version,
        plugin_api_version=plugin_api_version, supported_capabilities=supported_capabilities,
    )
    if compat_res.compatible:
        return compat_res
    hint = ""
    versions_file = stage_dir / "versions.json"
    if versions_file.is_file():
        fb = resolve_compatible_version(
            versions_file, kernel_version=kernel_version, plugin_api_version=plugin_api_version,
        )
        if fb["found"]:
            hint = f"（versions.json 推荐兼容历史版本：{fb['pluginVersion']}）"
    raise ValueError(f"插件 {manifest.id} v{manifest.version} 与当前内核不兼容：{'；'.join(compat_res.reasons)}{hint}")


class PluginKvMigrationView:
    """Scoped KV migration facade locked to `plugin_id` (never exposes raw `sqlite3.Connection`)."""

    __slots__ = ("plugin_id", "default_schema_version", "_list_kv", "_get_kv", "_put_kv", "_delete_kv")

    def __init__(self, conn: sqlite3.Connection, plugin_id: str, default_schema_version: int) -> None:
        from .store import delete_plugin_kv, get_plugin_kv, list_plugin_kv, put_plugin_kv

        self.plugin_id = plugin_id
        self.default_schema_version = int(default_schema_version)
        self._list_kv = lambda scope=None, include_expired=False: list_plugin_kv(
            conn, plugin_id, scope=scope, include_expired=include_expired,
        )
        self._get_kv = lambda key, scope="_global": get_plugin_kv(conn, plugin_id, key, scope=scope)
        self._put_kv = lambda key, value, scope="_global", schema_version=None, expires_at_ms=None: put_plugin_kv(
            conn, plugin_id, key, value, scope=scope,
            schema_version=self.default_schema_version if schema_version is None else int(schema_version),
            expires_at_ms=expires_at_ms,
        )
        self._delete_kv = lambda key, scope="_global": delete_plugin_kv(conn, plugin_id, key, scope=scope)

    def list_kv(self, *, scope: str | None = None, include_expired: bool = False) -> list[dict[str, Any]]:
        return self._list_kv(scope, include_expired)

    def get_kv(self, key: str, *, scope: str = "_global") -> Any:
        entry = self._get_kv(key, scope)
        return entry["value"] if entry else None

    def put_kv(
        self, key: str, value: Any, *, scope: str = "_global",
        schema_version: int | None = None, expires_at_ms: int | None = None,
    ) -> dict[str, Any]:
        return self._put_kv(key, value, scope, schema_version, expires_at_ms)

    def delete_kv(self, key: str, *, scope: str = "_global") -> bool:
        return self._delete_kv(key, scope)


def run_plugin_migration(
    conn: sqlite3.Connection,
    target_dir: Path,
    manifest: PluginManifest,
    from_ver: int,
    to_ver: int,
    migrate_fn: Callable[[sqlite3.Connection, str, int, int], None] | None,
) -> None:
    if migrate_fn is not None:
        migrate_fn(conn, manifest.id, from_ver, to_ver)
    elif manifest.runtime_mode == "inproc_python" and manifest.runtime_entry:
        entry_rel = manifest.runtime_entry.split(":", 1)[0]
        entry_path = (target_dir / entry_rel).resolve()
        if entry_path.is_file() and entry_path.is_relative_to(target_dir.resolve()):
            mod_name = f"dev_lead_migrate_{uuid.uuid4().hex[:8]}"
            spec = importlib.util.spec_from_file_location(mod_name, str(entry_path))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                fn = getattr(mod, "migrate_data", None)
                if callable(fn):
                    kv_view = PluginKvMigrationView(conn, manifest.id, default_schema_version=to_ver)
                    fn(kv_view, from_ver, to_ver)
    conn.execute(
        "UPDATE plugin_kv SET schema_version = ? WHERE plugin_id = ? AND schema_version < ?",
        (to_ver, manifest.id, to_ver),
    )


def swap_plugin_dir_with_backup(
    home_path: Path,
    plugin_id: str,
    old_version: str,
    target_dir: Path,
    stage_dir: Path,
) -> Path:
    backup_root = home_path / "plugins" / ".backup"
    backup_root.mkdir(parents=True, exist_ok=True)
    chmod_private(backup_root, 0o700)
    backup_dir = backup_root / f"{plugin_id}-{old_version}-{now_ms()}"
    os.replace(target_dir, backup_dir)
    os.replace(stage_dir, target_dir)
    return backup_dir


def rollback_plugin_dir(home_path: Path, target_dir: Path, backup_dir: Path | None) -> None:
    if backup_dir is None or not backup_dir.exists():
        return
    if target_dir.exists():
        safe_rmtree_within(target_dir, home_path / "plugins")
    os.replace(backup_dir, target_dir)


__all__ = [
    "DataDowngradeError", "PermissionApprovalRequiredError", "PermissionEscalationError",
    "PluginKvMigrationView", "check_compat_or_raise", "compute_added_permissions",
    "has_any_permissions", "rollback_plugin_dir", "run_plugin_migration",
    "safe_rmtree_within", "stage_plugin_source", "swap_plugin_dir_with_backup",
]
