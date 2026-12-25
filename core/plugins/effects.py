"""Plugin-kernel security boundary: read-only facade, env scrubbing, and atomic `effects` commit.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from core.directory import list_lead_directory, match_leads
from core.projection import render_state_md
from core.schema import bump_rev, tx
from core.store import (
    append_event, create_task, enqueue_inbox, get_active_task_by_ext_ref,
    get_instance, list_decisions, list_instances, list_tasks,
)
from core.utils import ROLE_LEAD, ROLE_META, jdumps, normalize_ext_ref, now_ms

from .compat import SUPPORTED_CAPABILITIES
from .manifest import ManifestError, compute_plugin_tree_sha256
from .store import clear_plugin_ui_state, get_plugin_kv, put_plugin_kv, put_plugin_ui_state, set_plugin_cursor

SAFE_BASE_ENV_KEYS: tuple[str, ...] = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "TMPDIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "XDG_CONFIG_HOME",
)
WINDOWS_SAFE_BASE_ENV_KEYS: tuple[str, ...] = (
    "SYSTEMROOT", "COMSPEC", "USERPROFILE", "TEMP", "TMP",
    "PATHEXT", "WINDIR", "APPDATA", "LOCALAPPDATA",
)
_WINDOWS_SAFE_BASE_ENV_UPPER = frozenset(WINDOWS_SAFE_BASE_ENV_KEYS)
_BLOCKED_ENV_EXACT = frozenset({"ANTIGRAVITY_SIDECAR_UI_TOKEN", "ANTIGRAVITY_CSRF_TOKEN"})
_BLOCKED_ENV_PREFIXES: tuple[str, ...] = ("ANTIGRAVITY_SIDECAR_",)
_KNOWN_EFFECT_KEYS = frozenset({"intake", "kvPut", "uiSlots", "events", "cursors"})
_EFFECT_PERM_ALIASES: dict[str, tuple[str, ...]] = {
    "intake": ("intake.write", "intake:write"),
    "kvPut": ("kv.own", "kv.write", "kv:rw"),
    "uiSlots": ("ui_state.own", "ui_state.write", "ui:write"),
    "events": ("events.write", "events.append", "events:write"),
    "cursors": ("cursor.own", "cursors.write", "events.read"),
}


class WorkspaceTrustError(PermissionError):
    """Raised when a workspace plugin fails runtime SHA-256 trust verification."""


def verify_workspace_trust(conn: sqlite3.Connection, record: dict[str, Any]) -> None:
    """Recompute workspace plugin tree SHA-256 before execution; downgrade to `untrusted` on tamper."""
    if record.get("source_layer") != "workspace":
        return
    pid = str(record["id"])
    trusted_sha = str(record.get("trusted_sha256") or "").strip()
    root_path = Path(str(record.get("root_path") or ""))
    try:
        disk_sha = compute_plugin_tree_sha256(root_path)
    except (ManifestError, OSError):
        disk_sha = ""
    if trusted_sha and disk_sha and trusted_sha == disk_sha:
        return

    msg = (
        f"工作区插件 {pid} 文件已被修改或未完成信任校验（SHA-256 指纹失配），"
        f"已自动降级为 untrusted 并阻断执行；请审查代码后重新运行：python3 core/cli.py plugin trust {pid}"
    )
    existing_diag = list(record.get("diagnostics") or [])
    new_diag = [msg, *[d for d in existing_diag if d != msg]][:10]
    with tx(conn):
        conn.execute(
            "UPDATE plugins SET status = 'untrusted', sha256 = ?, diagnostics_json = ?, "
            "tripped_until_ms = NULL, last_error = ?, updated_at_ms = ? WHERE id = ?",
            (disk_sha, jdumps(new_diag), msg[:1000], now_ms(), pid),
        )
        clear_plugin_ui_state(conn, pid)
    record["status"] = "untrusted"
    record["sha256"] = disk_sha
    raise WorkspaceTrustError(msg)


class PluginReadView:
    """Read-only facade exposed to `inproc_python` plugins (never exposes raw `sqlite3.Connection`)."""

    __slots__ = (
        "plugin_id", "home", "config", "granted_capabilities",
        "_get_kv", "_list_instances", "_list_tasks", "_list_decisions",
    )

    def __init__(self, conn: sqlite3.Connection, home: Path, record: dict[str, Any]) -> None:
        pid = str(record["id"])
        self.plugin_id = pid
        self.home = home
        self.config = dict(record.get("config") or {})
        compat = (record.get("manifest") or {}).get("compatibility") or {}
        declared = list(compat.get("requiredCapabilities") or []) + list(compat.get("optionalCapabilities") or [])
        self.granted_capabilities = frozenset(c for c in declared if c in SUPPORTED_CAPABILITIES)
        self._get_kv = lambda key, scope="_global": get_plugin_kv(conn, pid, key, scope=scope)
        self._list_instances = lambda: list_instances(conn)
        self._list_tasks = lambda lead=None, status=None: list_tasks(conn, lead, status=status)
        self._list_decisions = lambda lead=None, status=None: list_decisions(conn, lead, status=status)

    def has_capability(self, cap: str) -> bool:
        return cap in self.granted_capabilities

    def read_preferences(self) -> str:
        pref = self.home / "preferences.md"
        if not pref.is_file():
            return ""
        try:
            return pref.read_text(encoding="utf-8", errors="ignore")[:65536]
        except OSError:
            return ""

    def read_local(self) -> str:
        local_path = self.home / "local.md"
        if not local_path.is_file():
            return ""
        try:
            return local_path.read_text(encoding="utf-8", errors="ignore")[:65536]
        except OSError:
            return ""

    def get_kv(self, key: str, *, scope: str = "_global") -> Any:
        entry = self._get_kv(key, scope)
        return entry["value"] if entry else None

    def list_instances(self) -> list[dict[str, Any]]:
        return self._list_instances()

    def list_tasks(self, lead_name: str | None = None, *, status: str | None = None) -> list[dict[str, Any]]:
        return self._list_tasks(lead_name, status)

    def list_decisions(self, lead_name: str | None = None, *, status: str | None = None) -> list[dict[str, Any]]:
        return self._list_decisions(lead_name, status)


def build_sanitized_env(
    home: Path,
    record: dict[str, Any],
    *,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Strip undeclared secrets and internal host tokens; pass safe base keys + approved `permissions.env`."""
    source_env = os.environ if base_env is None else base_env
    clean: dict[str, str] = {k: source_env[k] for k in SAFE_BASE_ENV_KEYS if k in source_env}
    if os.name == "nt":
        for k, v in source_env.items():
            if k.upper() in _WINDOWS_SAFE_BASE_ENV_UPPER:
                clean[k] = v
    clean["DEV_LEAD_HOME"] = str(home)
    clean["PYTHONUTF8"] = "1"
    clean["PYTHONIOENCODING"] = "utf-8"
    approved = record.get("permissions_approved")
    env_allow = approved.get("env", []) if isinstance(approved, dict) else []
    for key in env_allow:
        name = str(key).strip()
        if not name or name not in source_env:
            continue
        if name in _BLOCKED_ENV_EXACT or name.startswith(_BLOCKED_ENV_PREFIXES):
            continue
        clean[name] = source_env[name]
    return clean


def _approved_kernel_perms(record: dict[str, Any]) -> set[str]:
    approved = record.get("permissions_approved")
    raw = approved.get("kernel") if isinstance(approved, dict) else None
    return {str(p).strip() for p in raw if isinstance(p, str) and p.strip()} if isinstance(raw, list) else set()


def _has_effect_permission(approved_kernel: set[str], effect_key: str) -> bool:
    return any(alias in approved_kernel for alias in _EFFECT_PERM_ALIASES.get(effect_key, ()))


def _pick_intake_lead_in_tx(conn: sqlite3.Connection, target_lead: str | None, query: str, cwd: str) -> str:
    if target_lead and target_lead.strip():
        clean = target_lead.strip()
        if get_instance(conn, clean) is None:
            raise FileNotFoundError(f"目标大管家实例不存在：{clean}")
        return clean
    leads = list_lead_directory(conn)
    matches = match_leads(leads, query_text=query, cwd=cwd, include_meta=False)
    if matches:
        return str(matches[0]["name"])
    domain = [e for e in leads if str(e.get("role") or ROLE_LEAD).lower() != ROLE_META]
    if domain:
        return str(domain[0]["name"])
    if leads:
        return str(leads[0]["name"])
    raise ValueError("当前没有已注册的大管家实例可接收工单")


def _apply_single_intake(
    conn: sqlite3.Connection, home_path: Path, plugin_id: str, item: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    title = str(item.get("title") or "").strip()
    if not title:
        raise ValueError("effects.intake 条目缺少非空 title")
    raw_ref = str(item.get("extRef") or item.get("ext_ref") or "").strip()
    norm_ref = normalize_ext_ref(raw_ref) if raw_ref else ""
    body = str(item.get("body") or "")
    source = str(item.get("source") or f"plugin:{plugin_id}").strip()
    chosen = _pick_intake_lead_in_tx(
        conn, item.get("targetLead") or item.get("target_lead"), f"{title} {body} {raw_ref}", str(item.get("cwd") or ""),
    )
    try:
        task = create_task(
            conn, home_path, chosen, title, code=str(item.get("code") or ""), ext_ref=norm_ref or None,
            sublines=[body.strip()] if body.strip() else [], raw_text=f"{title}\n{body}".strip(), project=False,
        )
    except sqlite3.IntegrityError:
        existing = get_active_task_by_ext_ref(conn, norm_ref)
        if existing is None:
            raise
        return (
            {"deduped": True, "extRef": norm_ref, "ownerLead": existing["lead_name"], "taskId": existing["id"], "title": existing["title"]},
            None,
        )
    msg = f"[新单接入 {norm_ref}] {title}" if norm_ref else f"[新单接入] {title}"
    if body.strip():
        msg = f"{msg}\n{body.strip()}"
    meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    inbox_item = enqueue_inbox(
        conn, home_path, chosen, msg, source=source, title=title,
        task_id=task["id"], ext_ref=norm_ref, meta={**meta, "pluginId": plugin_id},
    )
    append_event(
        conn, home_path, chosen, "intake_accepted",
        {"taskId": task["id"], "extRef": norm_ref, "title": title, "source": source, "pluginId": plugin_id},
        bump=False,
    )
    return (
        {"deduped": False, "extRef": norm_ref, "ownerLead": chosen, "taskId": task["id"], "inboxId": inbox_item["id"], "title": title},
        chosen,
    )


def apply_plugin_effects(
    conn: sqlite3.Connection,
    home: str | Path,
    record: dict[str, Any],
    effects: dict[str, Any] | None,
) -> dict[str, Any]:
    """Validate permissions and apply declarative plugin effects inside ONE `BEGIN IMMEDIATE` transaction."""
    if not effects or not isinstance(effects, dict):
        return {"applied": {}, "denied": [], "ignored": []}

    home_path = Path(home).resolve()
    plugin_id = str(record["id"])
    approved_kernel = _approved_kernel_perms(record)
    denied: list[dict[str, Any]] = []
    ignored = [k for k in sorted(effects.keys()) if k not in _KNOWN_EFFECT_KEYS]
    applied: dict[str, Any] = {"intake": [], "kvPut": 0, "uiSlots": 0, "events": 0, "cursors": 0}
    leads_to_project: set[str] = set()
    mutated = False

    with tx(conn):
        def _authorized_items(effect_key: str) -> list[dict[str, Any]]:
            nonlocal mutated
            raw_items = effects.get(effect_key)
            if not raw_items:
                return []
            if not isinstance(raw_items, list):
                raise ValueError(f"effects.{effect_key} 必须是 JSON 数组")
            if not _has_effect_permission(approved_kernel, effect_key):
                req_perm = _EFFECT_PERM_ALIASES[effect_key][0]
                denied.append({"effect": effect_key, "requiredPermission": req_perm, "droppedCount": len(raw_items)})
                append_event(
                    conn, home_path, "_global", "plugin_permission_denied",
                    {"pluginId": plugin_id, "effect": effect_key, "requiredPermission": req_perm, "droppedCount": len(raw_items)},
                    bump=False,
                )
                mutated = True
                return []
            return [x for x in raw_items if isinstance(x, dict)]

        for item in _authorized_items("intake"):
            res, proj_lead = _apply_single_intake(conn, home_path, plugin_id, item)
            applied["intake"].append(res)
            if proj_lead:
                leads_to_project.add(proj_lead)
                mutated = True

        for item in _authorized_items("kvPut"):
            put_plugin_kv(
                conn, plugin_id, str(item["key"]), item.get("value"),
                scope=str(item.get("scope") or "_global"),
                schema_version=int(item.get("schemaVersion") or item.get("schema_version") or 1),
                expires_at_ms=item.get("expiresAtMs") or item.get("expires_at_ms"),
            )
            applied["kvPut"] += 1
            mutated = True

        for item in _authorized_items("uiSlots"):
            payload = item.get("data") if isinstance(item.get("data"), dict) else (
                item.get("payload") if isinstance(item.get("payload"), dict) else {}
            )
            put_plugin_ui_state(
                conn, plugin_id,
                str(item.get("slot") or item.get("slotId") or item.get("slot_id") or ""),
                str(item.get("cardId") or item.get("card_id") or ""),
                kind=str(item.get("kind") or "badge"),
                title=str(item.get("title") or ""),
                fallback_text=str(item.get("fallbackText") or item.get("fallback_text") or ""),
                payload=payload, severity=str(item.get("severity") or "info"),
                schema_version=int(item.get("schemaVersion") or item.get("schema_version") or 1),
                ttl_sec=item.get("ttlSec") if item.get("ttlSec") is not None else item.get("ttl_sec"),
                expires_at_ms=item.get("expiresAtMs") or item.get("expires_at_ms"),
            )
            applied["uiSlots"] += 1
            mutated = True

        for item in _authorized_items("events"):
            ev_type = str(item.get("eventType") or item.get("event_type") or "").strip()
            if not ev_type:
                raise ValueError("effects.events 条目缺少非空 eventType")
            lead = str(item.get("lead") or item.get("leadName") or "_global").strip() or "_global"
            ev_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            append_event(
                conn, home_path, lead, ev_type, {**ev_payload, "_pluginId": plugin_id},
                ts_ms=item.get("tsMs") or item.get("ts_ms"), bump=False,
            )
            applied["events"] += 1
            mutated = True

        for item in _authorized_items("cursors"):
            set_plugin_cursor(
                conn, plugin_id,
                str(item.get("stream") or item.get("streamName") or "events"),
                str(item.get("value") or item.get("cursorValue") or ""),
            )
            applied["cursors"] += 1
            mutated = True

        for lead in sorted(leads_to_project):
            render_state_md(conn, home_path, lead)
        if mutated:
            bump_rev(conn, home_path)

    return {"applied": applied, "denied": denied, "ignored": ignored}


__all__ = [
    "PluginReadView", "SAFE_BASE_ENV_KEYS", "WINDOWS_SAFE_BASE_ENV_KEYS", "WorkspaceTrustError",
    "apply_plugin_effects", "build_sanitized_env", "verify_workspace_trust",
]
