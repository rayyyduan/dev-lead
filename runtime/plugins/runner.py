"""Three-mode plugin runner (`declarative`, `inproc_python`, `subprocess_stdio`), gates, and CLI `x <cmd>`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import fnmatch
import importlib.util
import inspect
import json
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from core.errors import KernelError
from core.schema import open_db
from core.store import list_decisions, list_instances, list_tasks
from core.utils import KERNEL_VERSION, now_ms, resolve_home

from .effects import (
    PluginReadView, SAFE_BASE_ENV_KEYS, WorkspaceTrustError,
    apply_plugin_effects, build_sanitized_env, verify_workspace_trust,
)
from .store import (
    is_plugin_circuit_open, list_plugin_kv, list_plugin_records,
    record_plugin_failure, record_plugin_success,
)

MAX_REGEX_INPUT_CHARS = 8192
MAX_STDOUT_BYTES = 1024 * 1024  # 1 MiB default stdout cap
MAX_SYNC_STDOUT_BYTES = 4 * 1024 * 1024  # 4 MiB stdout cap for sync.v1 snapshots
CORE_RESERVED_COMMANDS: frozenset[str] = frozenset({
    "decisions-snapshot", "overview-snapshot", "decision-submit", "decision-undo",
    "decision-snooze", "pending-ack-clear", "instance", "task", "decision",
    "delivery", "run", "lease", "intake", "handoff", "dispatch", "inbox-drain",
    "events", "gate", "service", "context", "policy", "doctor", "hub", "memory", "plugin", "session", "sync", "x",
})
RESERVED_CLI_COMMANDS = CORE_RESERVED_COMMANDS

_REGEX_CACHE: dict[str, re.Pattern[str]] = {}
_MODULE_CACHE: dict[tuple[str, str], Any] = {}
_ACTIVATION_LOCK = threading.RLock()
_EXTENSION_ACTIVATION_ERRORS: list[dict[str, str]] = []
_ALLOWED_EXTENSION_MODULE_RE = re.compile(r"^plugins\.(?:extensions|harnesses)(?:\.[a-z][a-z0-9_]*)*$")


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _compile_regex(pattern: str) -> re.Pattern[str]:
    compiled = _REGEX_CACHE.get(pattern)
    if compiled is None:
        if len(_REGEX_CACHE) >= 256:
            _REGEX_CACHE.clear()
        compiled = re.compile(pattern)
        _REGEX_CACHE[pattern] = compiled
    return compiled


def _path_matches_globs(paths: list[str], globs: list[str]) -> str | None:
    for raw_p in paths:
        posix = str(raw_p or "").replace("\\", "/")
        base = Path(posix).name if posix else ""
        for pat in globs:
            clean = str(pat or "").strip()
            if not clean:
                continue
            if fnmatch.fnmatch(posix, clean) or fnmatch.fnmatch(base, clean):
                return posix
            if clean.startswith("**/") and fnmatch.fnmatch(posix, clean[3:]):
                return posix
    return None


def matches_pre_tool_filter(pre_filter: dict[str, Any] | None, event: dict[str, Any]) -> bool:
    """Fast in-memory pre-filter evaluated before loading any plugin code."""
    if not pre_filter or not isinstance(pre_filter, dict):
        return True
    tool_classes = set(event.get("tool_classes") or [])
    req_classes = pre_filter.get("toolClasses") or pre_filter.get("toolKinds") or []
    if req_classes and not (tool_classes & {str(c).lower() for c in req_classes}):
        return False
    req_names = pre_filter.get("toolNames") or []
    if req_names and str(event.get("tool_name") or "").lower() not in {str(n).lower() for n in req_names}:
        return False
    cmd_text = str(event.get("command") or "")[:MAX_REGEX_INPUT_CHARS]
    sample_text = str(event.get("text_sample") or cmd_text)[:MAX_REGEX_INPUT_CHARS]
    if pre_filter.get("commandRegex") and not _compile_regex(str(pre_filter["commandRegex"])).search(cmd_text or sample_text):
        return False
    if pre_filter.get("textRegex") and not _compile_regex(str(pre_filter["textRegex"])).search(sample_text):
        return False
    if pre_filter.get("pathGlobs"):
        if _path_matches_globs(list(event.get("target_paths") or []), list(pre_filter["pathGlobs"])) is None:
            return False
    return True


def evaluate_declarative_rules(record: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Mode 1 (`declarative`): zero-code rule evaluation with input truncation (< 2ms)."""
    manifest = record.get("manifest") or {}
    raw_rules = manifest.get("rules") or (manifest.get("contributes") or {}).get("gateRules") or []
    if not isinstance(raw_rules, list):
        return {"decision": "ALLOW", "rule": None, "reason": "", "warnings": []}

    tool_classes = set(event.get("tool_classes") or [])
    tool_name = str(event.get("tool_name") or "").lower()
    lead_role = str(event.get("lead_role") or "lead").lower()
    cmd_text = str(event.get("command") or "")[:MAX_REGEX_INPUT_CHARS]
    paths = [str(p) for p in (event.get("target_paths") or [])]
    warnings: list[dict[str, Any]] = []

    for idx, rule in enumerate(raw_rules):
        if not isinstance(rule, dict):
            continue
        req_classes = rule.get("toolClasses") or rule.get("toolKinds") or []
        if req_classes and not (tool_classes & {str(c).lower() for c in req_classes}):
            continue
        req_names = rule.get("toolNames") or []
        if req_names and tool_name not in {str(n).lower() for n in req_names}:
            continue
        req_roles = rule.get("leadRoles") or []
        if req_roles and lead_role not in {str(r).lower() for r in req_roles}:
            continue
        matched_path = ""
        if rule.get("pathGlobs"):
            excl = list(rule.get("excludePathGlobs") or [])
            cand_paths = [p for p in paths if not (excl and _path_matches_globs([p], excl) is not None)]
            hit = _path_matches_globs(cand_paths, list(rule["pathGlobs"]))
            if hit is None:
                continue
            matched_path = hit
        if rule.get("commandRegex") and not _compile_regex(str(rule["commandRegex"])).search(cmd_text):
            continue
        if not (rule.get("commandRegex") or rule.get("pathGlobs") or req_names):
            continue

        rule_id = str(rule.get("id") or f"rule-{idx}")
        action = str(rule.get("action") or "DENY").upper()
        msg = str(rule.get("message") or f"触发插件规则 {record['id']}:{rule_id}").format_map(
            _SafeFormatDict({"tool_name": tool_name, "command": cmd_text[:120], "path": matched_path})
        )
        if action == "DENY":
            return {"decision": "DENY", "rule": rule_id, "plugin_id": record["id"], "reason": msg, "warnings": warnings}
        warnings.append({"pluginId": record["id"], "rule": rule_id, "message": msg})
    return {"decision": "ALLOW", "rule": None, "reason": "", "warnings": warnings}


def invoke_with_projected_kwargs(fn: Callable[..., Any], available: dict[str, Any]) -> Any:
    """Call `fn` passing only the parameter subset declared in its `inspect.signature`."""
    params = inspect.signature(fn).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**available)
    pos_args, kw_args = [], {}
    for name, param in params.items():
        if name not in available:
            continue
        if param.kind == inspect.Parameter.POSITIONAL_ONLY:
            pos_args.append(available[name])
        else:
            kw_args[name] = available[name]
    return fn(*pos_args, **kw_args)


def _load_inproc_module(
    record: dict[str, Any],
    *,
    allowed_base_dir: Path | None = None,
    forbid_symlinks: bool = False,
) -> tuple[Any, str]:
    entry_spec = str(((record.get("manifest") or {}).get("runtime") or {}).get("entry") or "").strip()
    rel_file, func_name = entry_spec.split(":", 1) if ":" in entry_spec else (entry_spec, "")
    raw_root = Path(record["root_path"])
    if forbid_symlinks and raw_root.is_symlink():
        raise PermissionError(f"拒绝符号链接插件根目录：{raw_root}")
    root = raw_root.resolve()
    if allowed_base_dir is not None:
        base_resolved = allowed_base_dir.resolve()
        if not root.is_relative_to(base_resolved):
            raise PermissionError(f"插件根目录越界：{root}")
    if forbid_symlinks:
        rel_parts = Path(rel_file.strip().replace("\\", "/")).parts
        if not rel_parts or any(part in ("", ".", "..") for part in rel_parts):
            raise PermissionError(f"非法插件入口相对路径：{entry_spec}")
        cur = root
        for part in rel_parts:
            cur = cur / part
            if cur.is_symlink():
                raise PermissionError(f"拒绝符号链接插件入口：{cur}")
    entry_path = (root / rel_file).resolve()
    if not entry_path.is_file() or not entry_path.is_relative_to(root):
        raise FileNotFoundError(f"插件入口文件不存在或越界：{entry_spec}")
    if allowed_base_dir is not None and not entry_path.is_relative_to(allowed_base_dir.resolve()):
        raise PermissionError(f"插件入口文件越出受控目录：{entry_path}")

    cache_key = (str(record["id"]), str(record.get("sha256") or entry_path.stat().st_mtime_ns))
    mod = _MODULE_CACHE.get(cache_key)
    if mod is None:
        mod_name = f"dev_lead_ext.{re.sub(r'[^a-zA-Z0-9_]', '_', str(record['id']))}"
        spec = importlib.util.spec_from_file_location(mod_name, str(entry_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载插件模块：{entry_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(mod_name, None)
            raise
        _MODULE_CACHE[cache_key] = mod
    return mod, func_name


def _load_inproc_callable(
    record: dict[str, Any],
    default_names: tuple[str, ...],
    *,
    allowed_base_dir: Path | None = None,
    forbid_symlinks: bool = False,
) -> Callable[..., Any]:
    entry_spec = str(((record.get("manifest") or {}).get("runtime") or {}).get("entry") or "").strip()
    mod, func_name = _load_inproc_module(
        record,
        allowed_base_dir=allowed_base_dir,
        forbid_symlinks=forbid_symlinks,
    )
    for cand in ([func_name] if func_name else list(default_names)):
        fn = getattr(mod, cand, None)
        if callable(fn):
            return fn
    raise AttributeError(f"插件入口 {entry_spec} 缺少可调用函数（期望：{func_name or '/'.join(default_names)}）")


def _record_extension_error(capability: str, ext_id: str, error: str) -> None:
    entry = {"capability": capability, "extensionId": ext_id, "error": error}
    _EXTENSION_ACTIVATION_ERRORS.append(entry)
    if len(_EXTENSION_ACTIVATION_ERRORS) > 64:
        del _EXTENSION_ACTIVATION_ERRORS[:-64]
    print(f"[dev-lead:extensions] activation failed ({capability}/{ext_id}): {error}", file=sys.stderr)


def get_extension_activation_errors() -> list[dict[str, str]]:
    """Return recent structured extension activation diagnostics."""
    with _ACTIVATION_LOCK:
        return [dict(item) for item in _EXTENSION_ACTIVATION_ERRORS]


def clear_extension_activation_errors() -> None:
    """Clear recorded extension activation diagnostics (primarily for isolated tests)."""
    with _ACTIVATION_LOCK:
        _EXTENSION_ACTIVATION_ERRORS.clear()


def activate_extension_capability(
    capability: str,
    *,
    extensions_dir: str | Path | None = None,
) -> bool:
    """Activate repository-controlled declarative extensions providing `capability`.

    Does not keep a stale capability-activated cache so unregister -> auto_load always
    re-invokes the idempotent cached module registration cleanly.
    """
    cap = str(capability or "").strip()
    if not cap:
        return False
    with _ACTIVATION_LOCK:
        from .registry import DEFAULT_EXTENSIONS_DIR, discover_extensions

        target_base = Path(extensions_dir) if extensions_dir is not None else DEFAULT_EXTENSIONS_DIR
        if target_base.is_symlink() or not target_base.is_dir():
            return False
        resolved_base = target_base.resolve()
        diags: list[dict[str, str]] = []
        discovered = discover_extensions(extensions_dir=resolved_base, diagnostics=diags)
        for diag in diags:
            _record_extension_error(cap, diag.get("path") or "unknown", diag.get("error") or "invalid manifest")

        activated = False
        for ext in discovered:
            if cap not in ext.get("provides", ()):
                continue
            ext_id = str(ext.get("id") or "unknown")
            entry_mod = str(ext.get("entry_module") or "").strip()
            if not _ALLOWED_EXTENSION_MODULE_RE.match(entry_mod):
                _record_extension_error(cap, ext_id, f"entryModule outside allowlist: {entry_mod!r}")
                continue
            try:
                fn = _load_inproc_callable(
                    ext,
                    ("register_extension", "register"),
                    allowed_base_dir=resolved_base,
                    forbid_symlinks=True,
                )
                fn()
                activated = True
            except Exception as exc:
                _record_extension_error(cap, ext_id, f"{type(exc).__name__}: {exc}")
                continue

        return activated


def run_inproc_python(
    conn: sqlite3.Connection, home: Path, record: dict[str, Any], *,
    available_kwargs: dict[str, Any], default_names: tuple[str, ...] = ("check_gate", "on_pre_tool", "run"),
) -> Any:
    """Mode 2 (`inproc_python`): runtime SHA-256 trust check + lazy import + read-only facade + projection."""
    verify_workspace_trust(conn, record)
    timeout_ms = int(((record.get("manifest") or {}).get("runtime") or {}).get("timeoutMs") or 50)
    fn = _load_inproc_callable(record, default_names)
    ctx = PluginReadView(conn, home, record)
    t0 = time.monotonic()
    result = invoke_with_projected_kwargs(fn, {"ctx": ctx, **available_kwargs})
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if elapsed_ms > timeout_ms:
        raise TimeoutError(f"插件 {record['id']} 耗时 {elapsed_ms}ms 超过上限 {timeout_ms}ms")
    return result


def run_subprocess_stdio(
    conn: sqlite3.Connection, home: Path, record: dict[str, Any], *,
    operation: str, payload: dict[str, Any], apply_effects: bool = True,
    max_stdout_bytes: int | None = None,
) -> dict[str, Any]:
    """Mode 3 (`subprocess_stdio`): runtime trust check + JSON stdin->stdout + env scrub + stdout cap."""
    verify_workspace_trust(conn, record)
    runtime = (record.get("manifest") or {}).get("runtime") or {}
    entry_rel = str(runtime.get("entry") or "").strip()
    root = Path(record["root_path"]).resolve()
    entry_path = (root / entry_rel).resolve()
    if not entry_path.is_file() or not entry_path.is_relative_to(root):
        raise FileNotFoundError(f"子进程插件入口不存在或越界：{entry_rel}")

    interp = str(runtime.get("interpreter") or "").strip()
    cmd = (
        [sys.executable, str(entry_path)]
        if interp in ("python3", "python")
        else ([interp, str(entry_path)] if interp else [str(entry_path)])
    )
    timeout_s = max(0.05, int(runtime.get("timeoutMs") or 15000) / 1000.0)
    req = {
        "protocolVersion": "1.0", "requestId": f"req_{uuid.uuid4().hex[:10]}",
        "pluginId": record["id"], "operation": operation, "kernelVersion": KERNEL_VERSION,
        "home": str(home), "config": record.get("config") or {},
        "kvSnapshot": {r["key"]: r["value"] for r in list_plugin_kv(conn, str(record["id"]), scope="_global")},
        "payload": payload,
    }
    proc = subprocess.run(
        cmd, input=json.dumps(req, ensure_ascii=False).encode("utf-8"), capture_output=True,
        timeout=timeout_s, env=build_sanitized_env(home, record), cwd=str(root), check=False,
    )
    cap_bytes = (
        int(max_stdout_bytes)
        if max_stdout_bytes is not None
        else (MAX_SYNC_STDOUT_BYTES if operation.startswith("sync.") else MAX_STDOUT_BYTES)
    )
    if len(proc.stdout) > cap_bytes:
        cap_mib = cap_bytes // (1024 * 1024) if cap_bytes % (1024 * 1024) == 0 else round(cap_bytes / (1024 * 1024), 2)
        raise ValueError(f"插件 {record['id']} stdout 输出超过 {cap_mib} MiB 上限")
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip() or f"退出码 {proc.returncode}"
        raise RuntimeError(f"插件 {record['id']} 执行失败：{err[:400]}")
    try:
        resp = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"插件 {record['id']} stdout 返回非法 JSON：{exc}") from exc
    if not isinstance(resp, dict):
        raise ValueError(f"插件 {record['id']} stdout 顶层必须是 JSON 对象")
    if resp.get("ok") is False:
        err_code = str(resp.get("errorCode") or "").strip()
        err_msg = str(resp.get("error") or f"插件 {record['id']} 返回失败状态")
        if err_code:
            raise KernelError(err_code, f"[{err_code}] {err_msg}")
        raise RuntimeError(err_msg)

    eff = apply_plugin_effects(conn, home, record, resp.get("effects")) if (apply_effects and isinstance(resp.get("effects"), dict)) else {"applied": {}, "denied": [], "ignored": []}
    return {"ok": True, "pluginId": record["id"], "operation": operation, "result": resp.get("result"), "effects": eff}


def evaluate_plugin_gates(conn: sqlite3.Connection, home: str | Path, event: dict[str, Any]) -> dict[str, Any]:
    """Run active gate plugins from SQLite only (never scans third-party workspace directories)."""
    home_path, ref_ms = resolve_home(home), now_ms()
    try:
        active_rows = conn.execute(
            "SELECT * FROM plugins "
            "WHERE status IN ('enabled', 'enabled_degraded', 'tripped') "
            "AND (manifest_json LIKE '%\"gateRules\"%' OR manifest_json LIKE '%\"rules\"%') "
            "ORDER BY source_layer, id"
        ).fetchall()
    except sqlite3.OperationalError:
        return {"decision": "ALLOW", "rule": None, "reason": "", "lead_name": event.get("lead_name"), "warnings": []}
    if not active_rows:
        return {"decision": "ALLOW", "rule": None, "reason": "", "lead_name": event.get("lead_name"), "warnings": []}
    from .store import _row_to_plugin
    candidates = [
        r for r in (_row_to_plugin(row) for row in active_rows)
        if r is not None
        and bool((r.get("manifest") or {}).get("rules") or ((r.get("manifest") or {}).get("contributes") or {}).get("gateRules"))
    ]
    mode_rank = {"declarative": 0, "inproc_python": 1, "subprocess_stdio": 2}
    candidates.sort(key=lambda r: (mode_rank.get(((r.get("manifest") or {}).get("runtime") or {}).get("mode", ""), 9), r["id"]))
    warnings: list[dict[str, Any]] = []

    for rec in candidates:
        if is_plugin_circuit_open(rec, now_ms_val=ref_ms):
            continue
        pid = str(rec["id"])
        mode = str(((rec.get("manifest") or {}).get("runtime") or {}).get("mode") or "declarative")
        try:
            if not matches_pre_tool_filter(rec.get("pre_tool_filter"), event):
                continue
            if mode == "declarative":
                out = evaluate_declarative_rules(rec, event)
            elif mode == "inproc_python":
                raw = run_inproc_python(
                    conn, home_path, rec,
                    available_kwargs={"event": event, "kernel_version": KERNEL_VERSION, "lead_name": event.get("lead_name")},
                )
                out = raw if isinstance(raw, dict) else {"decision": "ALLOW"}
            else:
                sub = run_subprocess_stdio(conn, home_path, rec, operation="gate.check", payload=event, apply_effects=False)
                out = sub.get("result") if isinstance(sub.get("result"), dict) else {"decision": "ALLOW"}
            if rec["consecutive_failures"] > 0 or rec["status"] == "tripped":
                record_plugin_success(conn, pid, now_ms_val=ref_ms)
            decision = str(out.get("decision") or "ALLOW").upper()
            if decision == "DENY":
                return {
                    "decision": "DENY", "rule": str(out.get("rule") or pid), "plugin_id": pid,
                    "reason": str(out.get("reason") or f"被安全闸门插件 {pid} 拦截"), "lead_name": event.get("lead_name"),
                }
            if decision == "WARN" and out.get("reason"):
                warnings.append({"pluginId": pid, "rule": str(out.get("rule") or pid), "message": str(out["reason"])})
            warnings.extend(out.get("warnings") or [])
        except WorkspaceTrustError as exc:
            if rec.get("failure_policy") == "fail_closed":
                return {"decision": "DENY", "rule": "workspace_trust_invalidated", "plugin_id": pid, "reason": str(exc), "lead_name": event.get("lead_name")}
            warnings.append({"pluginId": pid, "rule": "workspace_trust_invalidated", "message": str(exc)})
        except Exception as exc:
            fail_info = record_plugin_failure(conn, pid, str(exc), now_ms_val=ref_ms)
            if rec.get("failure_policy") == "fail_closed":
                return {
                    "decision": "DENY", "rule": "plugin_fail_closed_error", "plugin_id": pid,
                    "reason": f"{fail_info['hint']}（错误详情：{exc}）", "lead_name": event.get("lead_name"),
                }
            warnings.append({"pluginId": pid, "rule": "plugin_error_fail_open", "message": f"插件 {pid} 异常已按 fail_open 放行：{exc}"})
    return {"decision": "ALLOW", "rule": None, "reason": "", "lead_name": event.get("lead_name"), "warnings": warnings}


def run_cli_extension_command(home: str | Path, cmd_name: str, extra_args: list[str]) -> dict[str, Any]:
    """Route `runtime/cli.py x <cmd> [args...]` to the enabled plugin declaring `cliCommands`."""
    clean_cmd = str(cmd_name or "").strip()
    if not clean_cmd:
        raise ValueError("缺少扩展子命令名，用法：python3 runtime/cli.py x <cmd> [args...]")
    if clean_cmd in CORE_RESERVED_COMMANDS:
        raise ValueError(f"命令名 {clean_cmd!r} 属于内核保留命令，禁止插件覆盖。")
    home_path = resolve_home(home)
    conn = open_db(home_path)
    try:
        matches = [
            rec for rec in list_plugin_records(conn)
            if rec["status"] in ("enabled", "enabled_degraded", "tripped")
            and any(isinstance(c, dict) and c.get("name") == clean_cmd for c in (((rec.get("manifest") or {}).get("contributes") or {}).get("cliCommands") or []))
        ]
        if not matches:
            raise FileNotFoundError(f"未找到已启用插件提供的扩展命令：{clean_cmd}（可运行 plugin sync / plugin list 检查）")
        rec, ref_ms = matches[0], now_ms()
        pid = str(rec["id"])
        if is_plugin_circuit_open(rec, now_ms_val=ref_ms):
            raise RuntimeError(f"提供命令 {clean_cmd} 的插件 {pid} 当前处于熔断冷却期，请运行 plugin doctor 排查。")
        approved_k = set((rec.get("permissions_approved") or {}).get("kernel") or [])
        payload: dict[str, Any] = {"command": clean_cmd, "args": list(extra_args)}
        if "tasks.read" in approved_k or "state.read" in approved_k:
            payload["instances"], payload["tasks"] = list_instances(conn), list_tasks(conn)
        if "decisions.read" in approved_k or "state.read" in approved_k:
            payload["decisions"] = list_decisions(conn)
        mode = str(((rec.get("manifest") or {}).get("runtime") or {}).get("mode") or "subprocess_stdio")
        try:
            if mode == "subprocess_stdio":
                out = run_subprocess_stdio(conn, home_path, rec, operation=f"cli.{clean_cmd}", payload=payload, apply_effects=True)
            elif mode == "inproc_python":
                raw = run_inproc_python(
                    conn, home_path, rec, available_kwargs={"command": clean_cmd, "args": list(extra_args), "payload": payload},
                    default_names=("run_cli", "run", "handle"),
                )
                eff = apply_plugin_effects(conn, home_path, rec, raw.get("effects") if isinstance(raw, dict) else None)
                out = {"ok": True, "pluginId": pid, "operation": f"cli.{clean_cmd}", "result": raw, "effects": eff}
            else:
                raise ValueError(f"插件 {pid} 为 declarative 模式，不支持执行 CLI 扩展命令。")
            if rec["consecutive_failures"] > 0 or rec["status"] == "tripped":
                record_plugin_success(conn, pid, now_ms_val=ref_ms)
            return out
        except WorkspaceTrustError:
            raise
        except Exception as exc:
            record_plugin_failure(conn, pid, str(exc), now_ms_val=ref_ms)
            raise
    finally:
        conn.close()


__all__ = [
    "CORE_RESERVED_COMMANDS", "MAX_REGEX_INPUT_CHARS", "MAX_STDOUT_BYTES",
    "MAX_SYNC_STDOUT_BYTES", "PluginReadView", "RESERVED_CLI_COMMANDS",
    "SAFE_BASE_ENV_KEYS", "WorkspaceTrustError",
    "activate_extension_capability",
    "build_sanitized_env", "clear_extension_activation_errors",
    "evaluate_declarative_rules", "evaluate_plugin_gates",
    "get_extension_activation_errors",
    "invoke_with_projected_kwargs", "matches_pre_tool_filter",
    "run_cli_extension_command", "run_inproc_python", "run_subprocess_stdio",
    "verify_workspace_trust",
]
