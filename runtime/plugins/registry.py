"""Three-layer plugin discovery, builtin ID protection, workspace SHA-256 trust wall, and SQLite sync.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from core.schema import bump_rev, open_db, tx
from core.utils import now_ms, resolve_home

from .manifest import (
    MANIFEST_FILENAME, ManifestError, PluginManifest,
    compute_plugin_tree_sha256, evaluate_compatibility, load_manifest,
)
from .store import (
    delete_plugin_record, get_plugin_kv_max_schema_version, get_plugin_record,
    is_plugin_circuit_open, list_plugin_records, upsert_plugin_record,
)

DEFAULT_BUILTIN_PLUGINS_DIR = Path(__file__).resolve().parent.parent.parent / "plugins" / "builtin"
DEFAULT_EXTENSIONS_DIR = DEFAULT_BUILTIN_PLUGINS_DIR.parent / "extensions"
EXTENSION_MANIFEST_FILENAME = "dev-lead-extension.json"
BUILTIN_NAMESPACE_PREFIX = "builtin."
_IGNORED_DIR_NAMES = frozenset({"__pycache__", ".git"})
_EXTENSION_ID_RE = re.compile(r"^ext\.[a-z][a-z0-9._-]{0,63}$")
_EXTENSION_CAP_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_EXTENSION_FUNC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXTENSION_MODULE_ALLOWLIST_RE = re.compile(r"^plugins\.(?:extensions|harnesses)(?:\.[a-z][a-z0-9_]*)*$")
_SAFE_INBOUND_DIR_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
_BUILTIN_CHANNEL_INBOUND_DIRS_CACHE: frozenset[str] | None = None


def get_builtin_channel_inbound_dirs() -> frozenset[str]:
    """Read optional `contributes.channels[*].inboundDir` declarations from builtin manifests."""
    global _BUILTIN_CHANNEL_INBOUND_DIRS_CACHE
    if _BUILTIN_CHANNEL_INBOUND_DIRS_CACHE is not None:
        return _BUILTIN_CHANNEL_INBOUND_DIRS_CACHE
    found: set[str] = set()
    b_dir = DEFAULT_BUILTIN_PLUGINS_DIR
    if b_dir.is_dir():
        for child in sorted(b_dir.iterdir(), key=lambda p: p.name):
            mf = child / MANIFEST_FILENAME
            if not child.is_dir() or child.name.startswith(".") or not mf.is_file():
                continue
            try:
                raw = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            contribs = raw.get("contributes") if isinstance(raw, dict) else None
            channels = contribs.get("channels") if isinstance(contribs, dict) else None
            if not isinstance(channels, list):
                continue
            for ch in channels:
                if not isinstance(ch, dict):
                    continue
                dname = str(ch.get("inboundDir") or "").strip().lower()
                if dname and ".." not in dname and _SAFE_INBOUND_DIR_RE.match(dname):
                    found.add(dname)
    _BUILTIN_CHANNEL_INBOUND_DIRS_CACHE = frozenset(found)
    return _BUILTIN_CHANNEL_INBOUND_DIRS_CACHE


def _scan_layer_dir(layer: str, base_dir: Path) -> tuple[list[tuple[PluginManifest, Path, str]], list[dict[str, str]]]:
    found: list[tuple[PluginManifest, Path, str]] = []
    errors: list[dict[str, str]] = []
    if not base_dir.is_dir():
        return found, errors
    for child in sorted(base_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.name in _IGNORED_DIR_NAMES or child.name.startswith("."):
            continue
        if not (child / MANIFEST_FILENAME).is_file():
            continue
        try:
            found.append((load_manifest(child), child.resolve(), compute_plugin_tree_sha256(child)))
        except ManifestError as exc:
            errors.append({"layer": layer, "path": str(child), "error": str(exc)})
    return found, errors


def discover_plugins(
    home: str | Path,
    workspace: str | Path | None = None,
    *,
    builtin_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Discover plugins across builtin, user (`<home>/plugins`), and workspace (`.dev-lead/plugins`)."""
    home_path = resolve_home(home)
    b_dir = Path(builtin_dir).expanduser().resolve() if builtin_dir else DEFAULT_BUILTIN_PLUGINS_DIR.resolve()
    layers: list[tuple[str, Path]] = [("builtin", b_dir), ("user", (home_path / "plugins").resolve())]
    ws_plugins_dir: Path | None = None
    if workspace is not None and str(workspace).strip():
        ws_plugins_dir = (Path(workspace).expanduser().resolve() / ".dev-lead" / "plugins").resolve()
        layers.append(("workspace", ws_plugins_dir))

    discovered: dict[str, dict[str, Any]] = {}
    builtin_ids: set[str] = set()
    conflicts: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []

    for layer, base_dir in layers:
        items, layer_errors = _scan_layer_dir(layer, base_dir)
        errors.extend(layer_errors)
        for manifest, root_path, sha256 in items:
            pid = manifest.id
            if layer == "builtin":
                if pid in discovered:
                    conflicts.append({"id": pid, "layer": layer, "path": str(root_path), "reason": f"内置层重复 ID：{pid}"})
                    continue
                builtin_ids.add(pid)
                discovered[pid] = {"layer": layer, "manifest": manifest, "root_path": root_path, "sha256": sha256}
                continue
            if pid in builtin_ids or pid.startswith(BUILTIN_NAMESPACE_PREFIX):
                conflicts.append({
                    "id": pid, "layer": layer, "path": str(root_path),
                    "reason": f"内置插件 ID ({pid}) 受保护，禁止 {layer} 层覆写或冒用 builtin.* 命名空间。",
                })
                continue
            if pid in discovered:
                prev = discovered[pid]["layer"]
                conflicts.append({
                    "id": pid, "layer": layer, "path": str(root_path),
                    "reason": f"插件 ID ({pid}) 与 {prev} 层冲突，已保留 {prev} 层；请改用独立命名空间。",
                })
                continue
            discovered[pid] = {"layer": layer, "manifest": manifest, "root_path": root_path, "sha256": sha256}

    return {
        "plugins": discovered, "builtin_ids": builtin_ids, "conflicts": conflicts,
        "errors": errors, "workspace_plugins_dir": ws_plugins_dir,
    }


def _resolve_synced_status(
    *, layer: str, manifest: PluginManifest, disk_sha: str, compat_res: Any,
    existing: dict[str, Any] | None, stored_data_schema: int, now_ms_val: int,
) -> tuple[str, list[str], str]:
    trusted_sha = str(existing["trusted_sha256"]) if existing else ""
    if stored_data_schema > manifest.data_schema_version:
        return (
            "incompatible",
            [f"本地插件数据版本为 v{stored_data_schema}，当前插件仅支持 v{manifest.data_schema_version}，已拦截运行。"],
            trusted_sha,
        )
    if not compat_res.compatible:
        return "incompatible", list(compat_res.reasons), trusted_sha

    diagnostics = list(compat_res.reasons)
    if layer == "workspace" and manifest.is_executable:
        if not trusted_sha:
            diagnostics.insert(
                0, f"工作区可执行插件默认挂起（untrusted），请审查后运行：python3 runtime/cli.py plugin trust {manifest.id}"
            )
            return "untrusted", diagnostics, ""
        if trusted_sha != disk_sha:
            diagnostics.insert(
                0,
                f"工作区插件文件已改动（SHA-256 指纹失配），已自动退回 untrusted；"
                f"请核对后重新执行：python3 runtime/cli.py plugin trust {manifest.id}",
            )
            return "untrusted", diagnostics, trusted_sha

    if existing:
        if existing["status"] == "disabled":
            return "disabled", diagnostics, trusted_sha
        if existing["status"] == "tripped" and manifest.failure_policy == "fail_open":
            if is_plugin_circuit_open(existing, now_ms_val=now_ms_val):
                return "tripped", diagnostics, trusted_sha
    return compat_res.status, diagnostics, trusted_sha


def _prune_missing_records(
    conn: sqlite3.Connection, discovered_ids: set[str], ws_plugins_dir: Path | None,
) -> list[str]:
    removed: list[str] = []
    for rec in list_plugin_records(conn):
        pid, layer, root = rec["id"], rec["source_layer"], Path(rec["root_path"])
        if pid in discovered_ids:
            continue
        if layer in ("builtin", "user"):
            if not (root / MANIFEST_FILENAME).is_file():
                delete_plugin_record(conn, pid)
                removed.append(pid)
        elif layer == "workspace" and ws_plugins_dir is not None:
            try:
                in_this_ws = root.resolve().is_relative_to(ws_plugins_dir)
            except OSError:
                in_this_ws = False
            if in_this_ws and not (root / MANIFEST_FILENAME).is_file():
                delete_plugin_record(conn, pid)
                removed.append(pid)
    return removed


def sync_plugins(
    home: str | Path,
    workspace: str | Path | None = None,
    *,
    builtin_dir: str | Path | None = None,
    kernel_version: str | None = None,
    plugin_api_version: str | None = None,
    supported_capabilities: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Idempotently scan three layers and sync plugin index rows into SQLite `plugins`."""
    home_path = resolve_home(home)
    scan = discover_plugins(home_path, workspace=workspace, builtin_dir=builtin_dir)
    ts = now_ms()
    synced: list[dict[str, Any]] = []

    conn = open_db(home_path)
    try:
        with tx(conn):
            for pid, entry in sorted(scan["plugins"].items()):
                manifest: PluginManifest = entry["manifest"]
                layer, root_path, disk_sha = entry["layer"], entry["root_path"], entry["sha256"]
                existing = get_plugin_record(conn, pid)
                kv_max_ver = get_plugin_kv_max_schema_version(conn, pid)
                stored_schema = max(int(existing["data_schema_version"]) if existing else manifest.data_schema_version, kv_max_ver)
                compat_res = evaluate_compatibility(
                    manifest, kernel_version=kernel_version,
                    plugin_api_version=plugin_api_version, supported_capabilities=supported_capabilities,
                )
                status, diagnostics, trusted_sha = _resolve_synced_status(
                    layer=layer, manifest=manifest, disk_sha=disk_sha, compat_res=compat_res,
                    existing=existing, stored_data_schema=stored_schema, now_ms_val=ts,
                )
                approved = manifest.permissions if layer == "builtin" else (existing["permissions_approved"] if existing else {})
                record = upsert_plugin_record(conn, {
                    "id": pid, "version": manifest.version, "source_layer": layer,
                    "root_path": str(root_path), "manifest": manifest.to_dict(),
                    "config": existing["config"] if existing else {},
                    "pre_tool_filter": manifest.pre_tool_filter, "failure_policy": manifest.failure_policy,
                    "sha256": disk_sha, "trusted_sha256": trusted_sha,
                    "data_schema_version": stored_schema, "status": status,
                    "permissions_approved": approved, "diagnostics": diagnostics,
                    "consecutive_failures": existing["consecutive_failures"] if existing else 0,
                    "trip_count": existing["trip_count"] if existing else 0,
                    "tripped_until_ms": existing["tripped_until_ms"] if (existing and status == "tripped") else None,
                    "last_error": existing["last_error"] if existing else "",
                    "installed_at_ms": existing["installed_at_ms"] if existing else ts, "updated_at_ms": ts,
                })
                synced.append(record)
            removed = _prune_missing_records(conn, set(scan["plugins"].keys()), scan["workspace_plugins_dir"])
        return {
            "ok": True, "syncedCount": len(synced), "plugins": synced,
            "conflicts": scan["conflicts"], "errors": scan["errors"], "removed": removed,
        }
    finally:
        conn.close()


def _activate_plugin_record(
    conn: sqlite3.Connection, home_path: Path, rec: dict[str, Any], *,
    manifest: PluginManifest, disk_sha: str, compat_res: Any,
    trusted_sha: str | None = None, approve_perms: bool = False,
) -> dict[str, Any]:
    updated = upsert_plugin_record(conn, {
        **rec,
        "version": manifest.version, "manifest": manifest.to_dict(),
        "pre_tool_filter": manifest.pre_tool_filter, "failure_policy": manifest.failure_policy,
        "sha256": disk_sha,
        "trusted_sha256": rec["trusted_sha256"] if trusted_sha is None else trusted_sha,
        "status": compat_res.status,
        "permissions_approved": manifest.permissions if approve_perms else rec["permissions_approved"],
        "diagnostics": list(compat_res.reasons),
        "consecutive_failures": 0, "trip_count": 0, "tripped_until_ms": None,
        "last_error": "", "updated_at_ms": now_ms(),
    })
    bump_rev(conn, home_path)
    return updated


def trust_workspace_plugin(
    home: str | Path, plugin_id: str, *, workspace: str | Path | None = None,
    builtin_dir: str | Path | None = None, kernel_version: str | None = None,
    plugin_api_version: str | None = None, supported_capabilities: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Approve a workspace plugin and pin its current file-tree SHA-256 fingerprint."""
    home_path = resolve_home(home)
    if workspace is not None:
        sync_plugins(
            home_path, workspace=workspace, builtin_dir=builtin_dir,
            kernel_version=kernel_version, plugin_api_version=plugin_api_version,
            supported_capabilities=supported_capabilities,
        )
    conn = open_db(home_path)
    try:
        rec = get_plugin_record(conn, plugin_id)
        if rec is None:
            raise FileNotFoundError(f"未找到插件：{plugin_id}（工作区插件请先传入 --workspace 同步）")
        if rec["source_layer"] != "workspace":
            raise ValueError(f"插件 {plugin_id} 属于 {rec['source_layer']} 层，仅工作区插件需要执行 trust。")
        root_path = Path(rec["root_path"])
        manifest = load_manifest(root_path)
        disk_sha = compute_plugin_tree_sha256(root_path)
        compat_res = evaluate_compatibility(
            manifest, kernel_version=kernel_version,
            plugin_api_version=plugin_api_version, supported_capabilities=supported_capabilities,
        )
        if not compat_res.compatible:
            raise ValueError(f"工作区插件 {plugin_id} 与当前内核不兼容：{'；'.join(compat_res.reasons)}")
        updated = _activate_plugin_record(
            conn, home_path, rec, manifest=manifest, disk_sha=disk_sha,
            compat_res=compat_res, trusted_sha=disk_sha, approve_perms=True,
        )
        return {"ok": True, "plugin": updated, "trustedSha256": disk_sha}
    finally:
        conn.close()


def enable_plugin(
    home: str | Path, plugin_id: str, *, workspace: str | Path | None = None,
    builtin_dir: str | Path | None = None, kernel_version: str | None = None,
    plugin_api_version: str | None = None, supported_capabilities: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Re-enable a disabled or tripped plugin after verifying trust and compatibility."""
    home_path = resolve_home(home)
    if workspace is not None:
        sync_plugins(
            home_path, workspace=workspace, builtin_dir=builtin_dir,
            kernel_version=kernel_version, plugin_api_version=plugin_api_version,
            supported_capabilities=supported_capabilities,
        )
    conn = open_db(home_path)
    try:
        rec = get_plugin_record(conn, plugin_id)
        if rec is None:
            raise FileNotFoundError(f"未找到已注册插件：{plugin_id}")
        root_path = Path(rec["root_path"])
        manifest = load_manifest(root_path)
        disk_sha = compute_plugin_tree_sha256(root_path)
        if rec["source_layer"] == "workspace" and manifest.is_executable:
            if not rec["trusted_sha256"] or rec["trusted_sha256"] != disk_sha:
                raise PermissionError(
                    f"工作区可执行插件 {plugin_id} 尚未信任或文件已变更，禁止直接 enable；"
                    f"请审查后运行：python3 runtime/cli.py plugin trust {plugin_id}"
                )
        if max(rec["data_schema_version"], get_plugin_kv_max_schema_version(conn, plugin_id)) > manifest.data_schema_version:
            raise ValueError(f"插件 {plugin_id} 本地数据版本高于当前代码支持版本，无法启用。")
        compat_res = evaluate_compatibility(
            manifest, kernel_version=kernel_version,
            plugin_api_version=plugin_api_version, supported_capabilities=supported_capabilities,
        )
        if not compat_res.compatible:
            raise ValueError(f"插件 {plugin_id} 与当前内核不兼容：{'；'.join(compat_res.reasons)}")
        updated = _activate_plugin_record(
            conn, home_path, rec, manifest=manifest, disk_sha=disk_sha, compat_res=compat_res,
        )
        return {"ok": True, "plugin": updated}
    finally:
        conn.close()


def _is_safe_extension_entry(base_dir: Path, child_dir: Path, entry_spec: str) -> tuple[bool, str]:
    """Validate `entry` (`rel_file.py:func`) without following symlinks or escaping `base_dir`/`child_dir`."""
    if ":" not in entry_spec:
        return False, "entry must use '<rel_file.py>:<func_name>' format"
    rel_file, func_name = entry_spec.split(":", 1)
    rel_clean = rel_file.strip().replace("\\", "/")
    func_clean = func_name.strip()
    if not rel_clean or not rel_clean.endswith(".py") or rel_clean.startswith("/"):
        return False, f"invalid entry file path: {entry_spec!r}"
    if not _EXTENSION_FUNC_RE.match(func_clean):
        return False, f"invalid entry callable name: {func_clean!r}"
    rel_parts = Path(rel_clean).parts
    if not rel_parts or any(part in ("", ".", "..") for part in rel_parts):
        return False, f"unsafe relative entry path: {entry_spec!r}"
    cur = child_dir
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return False, f"symlink rejected in extension entry path: {cur}"
    if not cur.is_file():
        return False, f"extension entry file missing: {cur}"
    resolved = cur.resolve()
    child_resolved = child_dir.resolve()
    if not resolved.is_relative_to(child_resolved) or not resolved.is_relative_to(base_dir):
        return False, f"extension entry path escapes allowed root: {resolved}"
    return True, ""


def discover_extensions(
    *,
    extensions_dir: str | Path | None = None,
    diagnostics: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Discover builtin declarative extension descriptors (`dev-lead-extension.json`).

    Strictly refuses symlinked directories/manifests/entries, path traversal outside the
    repository-controlled extensions root, and `entryModule` values outside the allowlist.
    Never reads external paths from environment variables.
    """
    raw_base = Path(extensions_dir) if extensions_dir is not None else DEFAULT_EXTENSIONS_DIR
    if raw_base.is_symlink() or not raw_base.is_dir():
        return []
    base_dir = raw_base.resolve()
    found: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _record_diag(path: Path, reason: str) -> None:
        if diagnostics is not None:
            diagnostics.append({"path": str(path), "error": reason})

    for child in sorted(base_dir.iterdir(), key=lambda p: p.name):
        if child.name in _IGNORED_DIR_NAMES or child.name.startswith("."):
            continue
        if child.is_symlink():
            _record_diag(child, "symlinked extension directory rejected")
            continue
        if not child.is_dir():
            continue
        child_root = child.resolve()
        if not child_root.is_relative_to(base_dir):
            _record_diag(child, "extension directory escapes base_dir")
            continue
        manifest_path = child / EXTENSION_MANIFEST_FILENAME
        if manifest_path.is_symlink():
            _record_diag(manifest_path, "symlinked extension manifest rejected")
            continue
        if not manifest_path.is_file():
            continue
        if not manifest_path.resolve().is_relative_to(child_root):
            _record_diag(manifest_path, "extension manifest escapes extension directory")
            continue
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            _record_diag(manifest_path, f"invalid JSON: {exc}")
            continue
        if not isinstance(raw, dict):
            _record_diag(manifest_path, "extension manifest must be a JSON object")
            continue
        mv = raw.get("manifestVersion")
        if isinstance(mv, bool) or mv != 1:
            _record_diag(manifest_path, f"unsupported manifestVersion: {mv!r}")
            continue
        ext_id = str(raw.get("id") or "").strip()
        if not _EXTENSION_ID_RE.match(ext_id):
            _record_diag(manifest_path, f"invalid extension id: {ext_id!r}")
            continue
        if ext_id in seen_ids:
            _record_diag(manifest_path, f"duplicate extension id: {ext_id!r}")
            continue
        raw_provides = raw.get("provides")
        if not isinstance(raw_provides, list) or not raw_provides:
            _record_diag(manifest_path, "provides must be a non-empty list")
            continue
        provides = [str(p).strip() for p in raw_provides if isinstance(p, str) and _EXTENSION_CAP_RE.match(str(p).strip())]
        if len(provides) != len(raw_provides):
            _record_diag(manifest_path, f"invalid provides entries: {raw_provides!r}")
            continue
        entry_module = str(raw.get("entryModule") or "").strip()
        if not _EXTENSION_MODULE_ALLOWLIST_RE.match(entry_module):
            _record_diag(manifest_path, f"entryModule outside allowlist: {entry_module!r}")
            continue
        entry = str(raw.get("entry") or "").strip()
        entry_ok, entry_err = _is_safe_extension_entry(base_dir, child, entry)
        if not entry_ok:
            _record_diag(manifest_path, entry_err)
            continue
        seen_ids.add(ext_id)
        found.append({
            "id": ext_id,
            "provides": tuple(provides),
            "entry_module": entry_module,
            "root_path": str(child_root),
            "base_dir": str(base_dir),
            "manifest": {"runtime": {"mode": "inproc_python", "entry": entry}},
        })
    return found


def list_plugins(home: str | Path, *, status: str | None = None, source_layer: str | None = None) -> list[dict[str, Any]]:
    conn = open_db(home)
    try:
        return list_plugin_records(conn, status=status, source_layer=source_layer)
    finally:
        conn.close()


__all__ = [
    "BUILTIN_NAMESPACE_PREFIX", "DEFAULT_BUILTIN_PLUGINS_DIR",
    "DEFAULT_EXTENSIONS_DIR", "EXTENSION_MANIFEST_FILENAME",
    "discover_extensions", "discover_plugins", "enable_plugin",
    "get_builtin_channel_inbound_dirs", "list_plugins",
    "sync_plugins", "trust_workspace_plugin",
]
