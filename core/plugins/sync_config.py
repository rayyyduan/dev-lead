"""Cloud sync backend discovery, plaintext secret guard, configuration, status, and panel card helpers.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from core.schema import bump_rev, open_db, tx
from core.sync import (
    collect_local_counts, get_or_create_host_id, get_sync_active_backend,
    get_sync_last_state, set_sync_active_backend, set_sync_last_state,
)
from core.utils import ms_to_local_minute, now_ms, resolve_home

from .manifest import validate_config
from .registry import sync_plugins
from .store import (
    is_plugin_circuit_open, list_plugin_records, put_plugin_ui_state,
    upsert_plugin_record,
)
from .ui_slots import SLOT_OVERVIEW_CARD

SYNC_CARD_ID = "cloud-sync"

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
_SECRET_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{10,}"), "GitHub Token"),
    (re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{16,}"), "GitHub Fine-Grained Token"),
    (re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"), "AWS Access Key"),
    (re.compile(r"(?:^|[\s:=,\"'])(?:sk-[A-Za-z0-9_-]{16,}|glpat-[A-Za-z0-9_-]{12,}|xox[baprs]-[A-Za-z0-9-]{10,})"), "API Token"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "私钥内容"),
    (re.compile(r"^\s*(?:bearer|basic)\s+\S+", re.IGNORECASE), "Authorization 凭据头"),
)
_PROXY_ENV_NAMES = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"})


def _is_sensitive_key(key: str) -> bool:
    raw = str(key or "").strip()
    norm = re.sub(r"[^a-z0-9]", "", raw.lower())
    if not norm or norm in _SAFE_AUTH_CONFIG_KEYS:
        return False
    if any(tok in norm for tok in _SENSITIVE_KEY_TOKENS):
        return True
    segments = {seg.lower() for seg in _KEY_SEG_RE.findall(raw)}
    return bool(segments & _SENSITIVE_SEGMENTS)


def _detect_secret_value_reason(val: str) -> str | None:
    text = str(val or "").strip()
    if not text:
        return None
    for match in _URL_SCHEME_RE.finditer(text):
        parsed = urlsplit(match.group(0))
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            return "URL 内嵌用户名或密码凭据"
    for pattern, label in _SECRET_VALUE_PATTERNS:
        if pattern.search(text):
            return f"疑似明文{label}"
    return None


def collect_env_hints(rec: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    hints: list[str] = []
    for field in ("requiredEnvVars", "optionalEnvVars"):
        for val in (spec.get(field) or []):
            if isinstance(val, str) and val.strip() and val.strip() not in hints:
                hints.append(val.strip())
    perms = (rec.get("manifest") or {}).get("permissions") or {}
    for val in (perms.get("env") or []):
        clean = str(val or "").strip()
        if clean and clean not in _PROXY_ENV_NAMES and clean not in hints:
            hints.append(clean)
    return hints


def assert_no_secret_config_keys(config: Any, *, env_hints: list[str] | tuple[str, ...] = ()) -> None:
    """Reject plaintext secret keys, URL embedded credentials, and token values before persisting."""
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
                if _is_sensitive_key(k):
                    raise ValueError(f"拒绝在明文配置中保存敏感键 {full_key!r}，防止凭证落盘泄漏。{hint}")
                _walk(val, full_key)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                _walk(item, f"{prefix}[{idx}]")
        elif isinstance(obj, str):
            reason = _detect_secret_value_reason(obj)
            if reason:
                raise ValueError(f"配置项 {prefix or '<root>'!r} 包含{reason}，已拒绝明文落盘。{hint}")

    _walk(config)


def extract_sync_specs(rec: dict[str, Any]) -> list[dict[str, Any]]:
    raw = ((rec.get("manifest") or {}).get("contributes") or {}).get("syncBackends") or []
    return [item for item in raw if isinstance(item, dict) and str(item.get("id") or "").strip()]


def ensure_synced_if_needed(
    home_path: Path, *, builtin_dir: str | Path | None = None, workspace: str | Path | None = None,
) -> None:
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


def find_sync_backend(
    conn: sqlite3.Connection, selector: str, *, allow_disabled: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    clean = str(selector or "").strip()
    if not clean:
        raise ValueError("尚未配置云端同步后端，请先运行：python3 core/cli.py sync configure --backend <后端ID>")
    matched: tuple[dict[str, Any], dict[str, Any]] | None = None
    for rec in list_plugin_records(conn):
        specs = extract_sync_specs(rec)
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
    if status == "disabled" and not allow_disabled:
        raise RuntimeError(f"同步插件 {pid} 当前已停用，请先运行：python3 core/cli.py plugin enable {pid}")
    if is_plugin_circuit_open(rec):
        raise RuntimeError(f"同步插件 {pid} 当前处于熔断冷却期，请排查后运行：python3 core/cli.py plugin enable {pid}")
    return rec, spec


def clear_sync_overview_cards(conn: sqlite3.Connection, *, except_plugin_id: str | None = None) -> int:
    with tx(conn):
        if except_plugin_id:
            return conn.execute(
                "DELETE FROM plugin_ui_state WHERE slot_id = ? AND card_id = ? AND plugin_id != ?",
                (SLOT_OVERVIEW_CARD, SYNC_CARD_ID, except_plugin_id),
            ).rowcount
        return conn.execute(
            "DELETE FROM plugin_ui_state WHERE slot_id = ? AND card_id = ?",
            (SLOT_OVERVIEW_CARD, SYNC_CARD_ID),
        ).rowcount


def update_sync_overview_card(
    conn: sqlite3.Connection, rec: dict[str, Any], spec: dict[str, Any], *,
    counts: dict[str, int], last_sync_ms: int = 0, direction: str = "", remote_rev: str = "",
    conflicts: list[dict[str, Any]] | None = None, last_error: str = "", now_ms_val: int | None = None,
) -> None:
    pid = str(rec["id"])
    backend_id = str(spec.get("id") or pid).strip()
    label = str(spec.get("label") or backend_id).strip()
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    conflict_list = list(conflicts or [])
    last_sync_text = ms_to_local_minute(last_sync_ms) if last_sync_ms > 0 else "尚未同步"
    counts_text = f"{counts['instances']} 实例 · {counts['activeTasks']} 进行中 · {counts['pendingDecisions']} 待拍板"

    if last_error:
        severity, status_text = "danger", f"同步异常：{last_error[:120]}"
    elif conflict_list:
        severity, status_text = "warn", f"已同步，含 {len(conflict_list)} 项冲突已自动保留"
    elif last_sync_ms > 0:
        severity, status_text = "ready", f"同步正常（{direction or 'sync'}）"
    else:
        severity, status_text = "info", "已配置，等待首次同步"

    fallback = f"后端：{label} · 上次同步：{last_sync_text} · {counts_text} · {status_text}"
    payload = {
        "backendId": backend_id, "backendLabel": label, "lastSyncAtMs": last_sync_ms,
        "lastSyncText": last_sync_text, "lastDirection": direction, "remoteRev": remote_rev,
        "counts": counts, "conflictCount": len(conflict_list), "lastError": last_error,
        "entries": [
            {"key": "同步后端", "value": label},
            {"key": "上次同步", "value": last_sync_text},
            {"key": "状态概览", "value": counts_text},
            {"key": "同步状态", "value": status_text},
        ],
    }
    clear_sync_overview_cards(conn, except_plugin_id=pid)
    put_plugin_ui_state(
        conn, pid, SLOT_OVERVIEW_CARD, SYNC_CARD_ID, kind="key_value",
        title="云端状态同步", fallback_text=fallback, payload=payload,
        severity=severity, now_ms_val=ref_ms,
    )


def list_sync_backends(
    home: str | Path, *, builtin_dir: str | Path | None = None, workspace: str | Path | None = None,
) -> dict[str, Any]:
    """List all registered sync backend plugins (builtin, user, workspace) without network calls."""
    home_path = resolve_home(home)
    ensure_synced_if_needed(home_path, builtin_dir=builtin_dir, workspace=workspace)
    conn = open_db(home_path)
    try:
        active_pid = get_sync_active_backend(conn)
        items: list[dict[str, Any]] = []
        for rec in list_plugin_records(conn):
            manifest = rec.get("manifest") or {}
            for spec in extract_sync_specs(rec):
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
    """Pure local status read (zero network, zero subprocess overhead when unconfigured)."""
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
                    specs = extract_sync_specs(rec)
                    spec = specs[0] if specs else {}
                    active_meta = {
                        "pluginId": rec["id"], "backendId": str(spec.get("id") or rec["id"]),
                        "label": str(spec.get("label") or rec["id"]), "status": rec["status"],
                        "config": rec.get("config") or {}, "envHints": collect_env_hints(rec, spec),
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
    home_path = resolve_home(home)
    if not disable:
        ensure_synced_if_needed(home_path, builtin_dir=builtin_dir, workspace=workspace)
    conn = open_db(home_path)
    try:
        prev_pid = get_sync_active_backend(conn)
        if disable:
            set_sync_active_backend(conn, "")
            clear_sync_overview_cards(conn)
            bump_rev(conn, home_path)
            return {"ok": True, "disabled": True, "previousBackend": prev_pid or None}

        rec, spec = find_sync_backend(conn, str(backend or ""))
        pid = str(rec["id"])
        env_hints = collect_env_hints(rec, spec)
        incoming = config if config is not None else {}
        assert_no_secret_config_keys(incoming, env_hints=env_hints)

        merged_cfg = {**(rec.get("config") or {}), **incoming}
        assert_no_secret_config_keys(merged_cfg, env_hints=env_hints)
        schema = (rec.get("manifest") or {}).get("configSchema") or {}
        validated_cfg, errors = validate_config(merged_cfg, schema)
        if errors:
            raise ValueError(f"同步后端 {pid} 配置校验失败：{'；'.join(errors)}")

        ref_ms = now_ms()
        upsert_plugin_record(conn, {**rec, "config": validated_cfg, "updated_at_ms": ref_ms})
        set_sync_active_backend(conn, pid)
        if prev_pid and prev_pid != pid:
            prev_state = get_sync_last_state(conn)
            set_sync_last_state(conn, {**prev_state, "backendPluginId": pid, "remoteRev": "", "lastError": ""})
        counts = collect_local_counts(conn, now_ms_val=ref_ms)
        last_state = get_sync_last_state(conn)
        update_sync_overview_card(
            conn, {**rec, "config": validated_cfg}, spec, counts=counts,
            last_sync_ms=int(last_state.get("lastSyncAtMs") or 0) if last_state.get("backendPluginId") == pid else 0,
            direction=str(last_state.get("lastDirection") or ""),
            remote_rev=str(last_state.get("remoteRev") or ""),
            conflicts=last_state.get("lastConflicts") or [], now_ms_val=ref_ms,
        )
        bump_rev(conn, home_path)
        return {
            "ok": True, "activeBackend": pid, "backendId": str(spec["id"]).strip(),
            "label": str(spec.get("label") or spec["id"]).strip(),
            "config": validated_cfg, "envHints": env_hints,
        }
    finally:
        conn.close()


__all__ = [
    "SYNC_CARD_ID", "assert_no_secret_config_keys", "clear_sync_overview_cards",
    "collect_env_hints", "configure_sync_backend", "ensure_synced_if_needed",
    "extract_sync_specs", "find_sync_backend", "get_sync_status",
    "list_sync_backends", "update_sync_overview_card",
]
