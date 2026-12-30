"""Human-readable diagnostics (`plugin doctor`) for the microkernel plugin runtime.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.schema import MIN_READER_SCHEMA_VERSION, SCHEMA_VERSION, open_db
from core.utils import KERNEL_VERSION, now_ms, resolve_home

from .manifest import (
    MANIFEST_FILENAME, MANIFEST_VERSION, PLUGIN_API_VERSION,
    ManifestError, compute_plugin_tree_sha256, load_manifest,
)
from .registry import discover_plugins
from .store import (
    MAX_KV_PLUGIN_BYTES, get_plugin_kv_usage_bytes,
    is_plugin_circuit_open, list_plugin_records,
)


def _diagnose_plugin_row(conn: Any, rec: dict[str, Any], ref_ms: int) -> list[dict[str, Any]]:
    pid = rec["id"]
    issues: list[dict[str, Any]] = []
    root = Path(rec["root_path"])

    if not (root / MANIFEST_FILENAME).is_file():
        issues.append({
            "severity": "error", "pluginId": pid, "code": "missing_manifest",
            "message": f"插件 {pid} 的目录或清单文件已丢失：{root}",
            "hint": f"运行 python3 runtime/cli.py plugin sync 清理失效索引，或重新安装插件。",
        })
        return issues

    try:
        manifest = load_manifest(root)
        disk_sha = compute_plugin_tree_sha256(root)
    except ManifestError as exc:
        issues.append({
            "severity": "error", "pluginId": pid, "code": "invalid_manifest",
            "message": f"插件 {pid} 清单损坏或含越界链接：{exc}",
            "hint": f"修复 {root / MANIFEST_FILENAME} 后重新运行 plugin sync。",
        })
        return issues

    if rec["source_layer"] == "workspace" and manifest.is_executable:
        if rec["status"] == "untrusted" or not rec["trusted_sha256"]:
            issues.append({
                "severity": "warn", "pluginId": pid, "code": "workspace_untrusted",
                "message": f"工作区可执行插件 {pid} 当前处于未信任挂起状态，未参与运行。",
                "hint": f"核对代码安全后运行：python3 runtime/cli.py plugin trust {pid}",
            })
        elif rec["trusted_sha256"] != disk_sha:
            issues.append({
                "severity": "warn", "pluginId": pid, "code": "workspace_tampered",
                "message": f"工作区插件 {pid} 磁盘文件内容与已信任指纹不一致，已触发安全锁定。",
                "hint": f"检查 git diff 确认无误后重新执行：python3 runtime/cli.py plugin trust {pid}",
            })

    if rec["status"] == "incompatible":
        reason = "；".join(rec.get("diagnostics") or []) or "版本或能力不匹配"
        issues.append({
            "severity": "error", "pluginId": pid, "code": "incompatible",
            "message": f"插件 {pid} 无法加载：{reason}",
            "hint": "运行 ./update.sh 升级 dev-lead，或安装适配当前版本的插件。",
        })
    elif rec["status"] == "enabled_degraded":
        reason = "；".join(rec.get("diagnostics") or [])
        issues.append({
            "severity": "info", "pluginId": pid, "code": "degraded",
            "message": f"插件 {pid} 处于兼容降级运行状态：{reason}",
            "hint": "核心功能正常，升级 dev-lead 可启用全部扩展能力。",
        })

    if rec["failure_policy"] == "fail_closed" and rec["consecutive_failures"] > 0:
        issues.append({
            "severity": "error", "pluginId": pid, "code": "fail_closed_errors",
            "message": (
                f"高敏闸门插件 {pid}（fail_closed）已连续出错 {rec['consecutive_failures']} 次，"
                f"最近错误：{rec['last_error'] or '未知'}（系统不会自动熔断绕过）。"
            ),
            "hint": f"排查原因，或人工临时停用：python3 runtime/cli.py plugin disable {pid}",
        })
    elif is_plugin_circuit_open(rec, now_ms_val=ref_ms):
        remain_min = max(1, int((int(rec["tripped_until_ms"]) - ref_ms) / 60000))
        issues.append({
            "severity": "warn", "pluginId": pid, "code": "circuit_tripped",
            "message": (
                f"插件 {pid} 连续失败 {rec['consecutive_failures']} 次已自动熔断，"
                f"预计剩余冷却约 {remain_min} 分钟；最近错误：{rec['last_error'] or '未知'}。"
            ),
            "hint": f"修复后可手动恢复：python3 runtime/cli.py plugin enable {pid}",
        })

    kv_bytes = get_plugin_kv_usage_bytes(conn, pid)
    if kv_bytes > int(MAX_KV_PLUGIN_BYTES * 0.8):
        issues.append({
            "severity": "warn", "pluginId": pid, "code": "kv_quota_high",
            "message": f"插件 {pid} 的 KV 存储已使用 {kv_bytes // 1024} KiB（接近 4 MiB 上限）。",
            "hint": "建议清理过期缓存或检查插件写入频率。",
        })
    return issues


def doctor_plugins(
    home: str | Path,
    *,
    workspace: str | Path | None = None,
    builtin_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run a full plain-language health check on the plugin database, registry, trust, and quotas."""
    home_path = resolve_home(home)
    ref_ms = now_ms()
    scan = discover_plugins(home_path, workspace=workspace, builtin_dir=builtin_dir)
    issues: list[dict[str, Any]] = []

    for err in scan["errors"]:
        issues.append({
            "severity": "error", "pluginId": None, "code": "discovery_error",
            "message": f"扫描 {err['layer']} 层目录失败 ({err['path']})：{err['error']}",
            "hint": "修正 dev-lead-plugin.json 格式错误后重新运行 plugin sync。",
        })
    for conf in scan["conflicts"]:
        issues.append({
            "severity": "warn", "pluginId": conf["id"], "code": "id_conflict",
            "message": conf["reason"],
            "hint": "请修改外部插件 id 命名空间以避免冲突。",
        })

    conn = open_db(home_path)
    try:
        db_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        min_row = conn.execute("SELECT value FROM meta_kv WHERE key = 'min_reader_schema_version'").fetchone()
        min_reader = int(min_row["value"]) if min_row else MIN_READER_SCHEMA_VERSION
        records = list_plugin_records(conn)
        registered_ids = {r["id"] for r in records}

        for rec in records:
            issues.extend(_diagnose_plugin_row(conn, rec, ref_ms))

        # Detect orphan KV records belonging to uninstalled plugins (kept by default on uninstall).
        kv_rows = conn.execute(
            "SELECT plugin_id, COUNT(*) AS cnt FROM plugin_kv GROUP BY plugin_id ORDER BY plugin_id"
        ).fetchall()
        orphan_kv: list[dict[str, Any]] = []
        for row in kv_rows:
            pid = str(row["plugin_id"])
            if pid not in registered_ids:
                orphan_kv.append({"pluginId": pid, "entries": int(row["cnt"])})
                issues.append({
                    "severity": "info", "pluginId": pid, "code": "orphan_kv_data",
                    "message": f"检测到已卸载插件 {pid} 遗留的 {int(row['cnt'])} 条 KV 数据。",
                    "hint": f"若不再需要，可运行：python3 runtime/cli.py plugin uninstall {pid} --purge-data",
                })

        expired_ui = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM plugin_ui_state WHERE expires_at_ms IS NOT NULL AND expires_at_ms <= ?",
                (ref_ms,),
            ).fetchone()["cnt"]
        )
    finally:
        conn.close()

    from .runner import get_extension_activation_errors

    for ext_err in get_extension_activation_errors():
        issues.append({
            "severity": "warn",
            "code": "extension_activation_failed",
            "pluginId": ext_err.get("extensionId") or "",
            "message": f"内置扩展激活失败（{ext_err.get('capability') or ''}）：{ext_err.get('error') or ''}",
            "hint": "检查 plugins/extensions/*/dev-lead-extension.json 与入口模块完整性。",
        })

    errors_cnt = sum(1 for i in issues if i["severity"] == "error")
    warns_cnt = sum(1 for i in issues if i["severity"] == "warn")
    healthy = errors_cnt == 0
    if not issues:
        summary = f"插件底座运行健康：已注册 {len(records)} 个插件，未发现版本冲突、熔断或篡改问题。"
    else:
        summary = f"共体检 {len(records)} 个插件：发现 {errors_cnt} 项错误、{warns_cnt} 项告警、{len(issues) - errors_cnt - warns_cnt} 项提示。"

    return {
        "ok": True,
        "healthy": healthy,
        "summary": summary,
        "versions": {
            "kernelVersion": KERNEL_VERSION,
            "schemaVersion": SCHEMA_VERSION,
            "dbUserVersion": db_version,
            "minReaderSchemaVersion": min_reader,
            "pluginApiVersion": PLUGIN_API_VERSION,
            "manifestVersion": MANIFEST_VERSION,
        },
        "counts": {
            "registered": len(records),
            "enabled": sum(1 for r in records if r["status"] in ("enabled", "enabled_degraded")),
            "disabled": sum(1 for r in records if r["status"] == "disabled"),
            "untrusted": sum(1 for r in records if r["status"] == "untrusted"),
            "incompatible": sum(1 for r in records if r["status"] == "incompatible"),
            "tripped": sum(1 for r in records if r["status"] == "tripped"),
            "expiredUiCards": expired_ui,
            "orphanKvPlugins": len(orphan_kv),
        },
        "issues": issues,
    }


__all__ = ["doctor_plugins"]
