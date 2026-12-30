"""Pure declarative policy engine with semantic merging and generic lease-conflict enforcement.

Parses explicit fenced JSON policy blocks (```dev-lead-policy / ```policy) across rule layers:
  - Soft preferences: later layers override earlier layers (last-wins).
  - Hard constraints: allow_* = intersection, deny_*/require_decision_* = union, limits = min.

Domain-specific safety rules belong in plugins so `dev-lead plugin disable <id>` works (ADR-0004).
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import fnmatch, hashlib, json, os, re, sqlite3
from pathlib import Path
from typing import Any

from .errors import ERROR_DECISION_REQUIRED, ERROR_LEASE_CONFLICT, ERROR_POLICY_DENIED
from .layers import collect_rule_layers, resolve_host_id, resolve_project_id
from .store import get_instance
from .store_runs import list_leases
from .utils import now_ms, resolve_home

POLICY_ACTIONS: tuple[str, ...] = ("read", "write", "execute", "destructive")
_MUTATING_ACTIONS = frozenset({"write", "edit", "execute", "destructive"})
_ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_POLICY_BLOCK_RE = re.compile(r"```(?:dev-lead-policy|policy)\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)
_READ_TOOL_NAMES = frozenset({
    "read", "read_file", "view_file", "view_file_outline", "view_code_item",
    "list_dir", "find_by_name", "grep_search", "glob", "grep", "ls", "cat", "open_file",
})
_PARSED_DOC_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}
_REGEX_CACHE: dict[str, re.Pattern[str]] = {}

def _compile_regex(pattern: str) -> re.Pattern[str] | None:
    pat = str(pattern or "").strip()
    if not pat:
        return None
    if pat not in _REGEX_CACHE:
        try:
            compiled = re.compile(pat, re.IGNORECASE)
        except re.error:
            return None
        if len(_REGEX_CACHE) >= 256:
            _REGEX_CACHE.clear()
        _REGEX_CACHE[pat] = compiled
    return _REGEX_CACHE[pat]

def _split_list(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple, set)):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        return [p.strip().strip("`\"'") for p in re.split(r"[,，、;]+", raw) if p.strip().strip("`\"'")]
    return []

def _parse_actions(raw: Any) -> list[str]:
    return list(dict.fromkeys(tok.lower() for tok in _split_list(raw) if _ACTION_NAME_RE.match(tok.lower())))

def _empty_parsed_policy(layer: str, source: str) -> dict[str, Any]:
    return {
        "layer": layer, "source": source, "soft": {},
        "hard": {
            "allow_actions": None, "deny_actions": [], "require_decision_actions": [],
            "deny_paths": [], "allow_paths": None, "deny_commands": [], "require_decision_commands": [], "limits": {},
        },
    }


def _apply_structured_block(doc: dict[str, Any], payload: dict[str, Any]) -> None:
    for k, v in (payload.get("soft") if isinstance(payload.get("soft"), dict) else {}).items():
        if str(k).strip():
            doc["soft"][str(k).strip()] = v
    hard_in = payload.get("hard") if isinstance(payload.get("hard"), dict) else payload
    hard = doc["hard"]
    for key, parser in (("allow_actions", _parse_actions), ("allow_paths", _split_list)):
        if key in hard_in and hard_in[key] is not None:
            vals = parser(hard_in[key])
            hard[key] = vals if hard[key] is None else [x for x in hard[key] if x in vals]
    for src_key, dst_key, parser in (("deny_actions", "deny_actions", _parse_actions), ("require_decision_actions", "require_decision_actions", _parse_actions), ("deny_paths", "deny_paths", _split_list), ("protected_paths", "deny_paths", _split_list)):
        for val in parser(hard_in.get(src_key)):
            if val not in hard[dst_key]:
                hard[dst_key].append(val)
    for src_key, dst_key in (("deny_commands", "deny_commands"), ("deny_command_patterns", "deny_commands"), ("require_decision_commands", "require_decision_commands")):
        if src_key in hard_in:
            raw_list = hard_in[src_key]
            for pat in (raw_list if isinstance(raw_list, list) else [raw_list]):
                if (s := str(pat or "").strip()) and s not in hard[dst_key]:
                    hard[dst_key].append(s)
    for lk, lv in (hard_in.get("limits") if isinstance(hard_in.get("limits"), dict) else {}).items():
        if isinstance(lv, (int, float)) and not isinstance(lv, bool) and lv > 0 and (key_s := str(lk).strip()):
            hard["limits"][key_s] = lv if key_s not in hard["limits"] else min(hard["limits"][key_s], lv)


def parse_policy_document(text: str, *, layer: str, source: str = "") -> dict[str, Any]:
    """Parse explicit fenced JSON policy blocks from a rule Markdown document."""
    raw = str(text or "")
    if not raw.strip():
        return _empty_parsed_policy(layer, source)
    cache_key = (layer, source, hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16])
    if cache_key in _PARSED_DOC_CACHE:
        return _PARSED_DOC_CACHE[cache_key]

    doc = _empty_parsed_policy(layer, source)
    for match in _POLICY_BLOCK_RE.finditer(raw):
        block = match.group(1).strip()
        if not block:
            continue
        try:
            parsed = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            _apply_structured_block(doc, parsed)
    if len(_PARSED_DOC_CACHE) >= 256:
        _PARSED_DOC_CACHE.clear()
    _PARSED_DOC_CACHE[cache_key] = doc
    return doc


def merge_policies(parsed_layers: list[dict[str, Any]]) -> dict[str, Any]:
    """Semantically merge layered policies (soft: last-wins; hard: allow=intersection, deny/confirm=union, limits=min)."""
    soft: dict[str, Any] = {}
    allow_actions: set[str] | None = None
    allow_paths: set[str] | None = None
    allow_action_sources: list[dict[str, str]] = []
    allow_path_sources: list[dict[str, str]] = []
    unions: dict[str, dict[str, list[dict[str, str]]]] = {k: {} for k in ("deny_actions", "require_decision_actions", "deny_paths", "deny_commands", "require_decision_commands")}
    limits: dict[str, int | float] = {}

    for doc in parsed_layers:
        ref = {"layer": str(doc.get("layer") or "unknown"), "source": str(doc.get("source") or "")}
        soft.update(doc.get("soft") or {})
        hard = doc.get("hard") or {}
        if hard.get("allow_actions") is not None:
            cand = {str(a).lower() for a in hard["allow_actions"] if _ACTION_NAME_RE.match(str(a or "").lower())}
            allow_actions = cand if allow_actions is None else (allow_actions & cand)
            allow_action_sources.append({**ref, "rule": f"allow_actions={','.join(sorted(cand))}"})
        if hard.get("allow_paths") is not None:
            cand_p = {str(p) for p in hard["allow_paths"] if str(p).strip()}
            allow_paths = cand_p if allow_paths is None else (allow_paths & cand_p)
            allow_path_sources.append({**ref, "rule": f"allow_paths={','.join(sorted(cand_p))}"})
        for key, prefix, is_action in (("deny_actions", "deny_action", True), ("require_decision_actions", "require_decision_action", True), ("deny_paths", "deny_path", False), ("deny_commands", "deny_command", False), ("require_decision_commands", "require_decision_command", False)):
            for item in hard.get(key) or ():
                val = str(item or "").lower() if is_action else str(item)
                if not is_action or _ACTION_NAME_RE.match(val):
                    unions[key].setdefault(val, []).append({**ref, "rule": f"{prefix}:{val}"})
        for lk, lv in (hard.get("limits") or {}).items():
            if isinstance(lv, (int, float)) and not isinstance(lv, bool) and lv > 0:
                limits[lk] = lv if lk not in limits else min(limits[lk], lv)

    return {"soft": soft, "hard": {**unions, "limits": limits, "allow_actions": sorted(allow_actions) if allow_actions is not None else None, "allow_action_sources": allow_action_sources, "allow_paths": sorted(allow_paths) if allow_paths is not None else None, "allow_path_sources": allow_path_sources}}


def infer_policy_action(tool_name: str = "", tool_input: Any = None, command: str = "") -> str:
    """Classify a tool invocation into a generic core policy action without domain regexes."""
    del tool_input
    if str(command or "").strip():
        return "execute"
    low = str(tool_name or "").strip().lower()
    if low in _READ_TOOL_NAMES:
        return "read"
    if any(k in low for k in ("delete", "remove")):
        return "destructive"
    if any(k in low for k in ("write", "edit", "replace", "patch", "move", "rename", "mkdir")):
        return "write"
    return "read"


def _token_matches_command(command: str, token: str) -> bool:
    return bool(re.search(rf"(?<![A-Za-z0-9._-]){re.escape(token)}(?![A-Za-z0-9._-])", command, re.IGNORECASE))

def _path_matches_pattern(path_str: str, pattern: str) -> bool:
    posix = str(path_str or "").replace("\\", "/")
    pat = os.path.expanduser(str(pattern or "").strip()).replace("\\", "/")
    if not posix or not pat:
        return False
    if fnmatch.fnmatch(posix, pat) or fnmatch.fnmatch(Path(posix).name, pat) or (pat.startswith("**/") and fnmatch.fnmatch(posix, pat[3:])):
        return True
    norm_pat = pat.rstrip("/")
    return bool(norm_pat and (posix == norm_pat or posix.startswith(norm_pat + "/")))

def _looks_like_path(value: str) -> bool:
    s = str(value or "").strip()
    return bool(s and (os.path.isabs(s) or s.startswith(("~/", "~\\")) or _WIN_DRIVE_RE.match(s)))

def _resolve_norm_path(raw: str) -> str:
    try:
        return str(Path(os.path.expanduser(raw)).resolve())
    except OSError:
        return raw


def _check_lease_conflict(
    conn: sqlite3.Connection | None, *, action: str, resource_id: str, command: str,
    target_paths: tuple[str, ...], cwd: str, session_id: str, host_id: str, lead_name: str,
) -> dict[str, Any] | None:
    if conn is None:
        return None
    try:
        active_leases = list_leases(conn, active_only=True, now_ms_val=now_ms())
    except sqlite3.OperationalError:
        return None
    clean_res, clean_cmd = str(resource_id or "").strip(), str(command or "").strip()
    clean_sid, clean_host, clean_lead = str(session_id or "").strip(), str(host_id or "").strip(), str(lead_name or "").strip()
    check_paths = [_resolve_norm_path(str(p).strip()) for p in (*target_paths, cwd) if str(p or "").strip()]

    for lease in active_leases:
        rtype, rid = str(lease["resource_type"]), str(lease["resource_id"])
        matched = bool(clean_res and clean_res.lower() == rid.lower())
        if not matched and rtype != "task":
            if _looks_like_path(rid) and (action != "read" or bool(clean_res)):
                root = _resolve_norm_path(rid).rstrip("/\\")
                matched = any(cp == root or cp.startswith(root + os.sep) for cp in check_paths)
            elif not _looks_like_path(rid) and clean_cmd and action != "read":
                matched = _token_matches_command(clean_cmd, rid)
        if not matched:
            continue
        o_sid, o_host, o_lead = str(lease.get("owner_session") or "").strip(), str(lease.get("owner_host") or "").strip(), str(lease.get("owner_lead") or "").strip()
        if (clean_sid and o_sid and clean_sid != o_sid) or (clean_host and o_host and o_host != "local" and clean_host != o_host) or (not clean_sid and clean_lead and o_lead and clean_lead != o_lead) or (not clean_sid and not clean_lead and o_sid):
            return {"lease": lease, "reason": f"资源租约冲突拦截：{rtype} `{rid}` 当前正被 {o_host or 'unknown'}/{o_lead or o_sid or 'unknown'} 独占持有（epoch={lease['epoch']}），请等待释放或显式协调交接。"}
    return None


def evaluate_policy(
    conn: sqlite3.Connection | None, home: str | Path, *, action: str, project_id: str = "",
    lead_name: str = "", host_id: str = "", resource_id: str = "", tool_name: str = "",
    command: str = "", target_paths: tuple[str, ...] | list[str] = (), session_id: str = "", cwd: str = "",
) -> dict[str, Any]:
    """Evaluate layered declarative JSON policies and active resource leases."""
    home_path = resolve_home(home)
    norm_action = str(action or "").strip().lower()
    if not _ACTION_NAME_RE.match(norm_action):
        norm_action = infer_policy_action(tool_name, None, command)

    eff_host = resolve_host_id(host_id)
    inst = get_instance(conn, lead_name) if (conn is not None and lead_name) else None
    eff_cwd = str(cwd or "").strip() or (str(inst.get("workspace") or inst.get("owner_cwd") or "").strip() if isinstance(inst, dict) else "")
    resolved_pid = resolve_project_id(home_path, cwd=eff_cwd, project_id=project_id, host_id=eff_host)

    layers = collect_rule_layers(home_path, cwd=eff_cwd, instance=inst, project_id=resolved_pid, host_id=eff_host)
    merged = merge_policies([
        parse_policy_document(layers["preferences"]["text"], layer="preferences", source=layers["preferences"]["path"]),
        parse_policy_document(layers["local"]["text"], layer="local", source=layers["local"]["path"]),
        parse_policy_document(layers["project"]["text"], layer="project", source=layers["project"]["path"]),
        parse_policy_document(layers["repo"]["shared"]["text"], layer="repo_shared", source=layers["repo"]["shared"]["path"]),
        parse_policy_document(layers["repo"]["local"]["text"], layer="repo_local", source=layers["repo"]["local"]["path"]),
        parse_policy_document(layers["instance"]["text"], layer="instance", source=f"instance:{lead_name}" if lead_name else ""),
    ])
    hard = merged["hard"]
    paths_tuple = tuple(str(p).strip() for p in (target_paths or ()) if str(p).strip())
    cmd_str, res_str = str(command or "").strip(), str(resource_id or "").strip()

    def _result(decision: str, reason: str, matched_rules: list[dict[str, Any]], error_code: str) -> dict[str, Any]:
        return {"ok": True, "decision": decision, "reason": reason, "matchedRules": matched_rules, "errorCode": error_code, "action": norm_action, "projectId": resolved_pid, "softPreferences": merged["soft"], "limits": hard["limits"]}

    if (lease_hit := _check_lease_conflict(conn, action=norm_action, resource_id=res_str, command=cmd_str, target_paths=paths_tuple, cwd=eff_cwd, session_id=session_id, host_id=eff_host if host_id else "", lead_name=lead_name)) is not None:
        lease = lease_hit["lease"]
        return _result("DENY", lease_hit["reason"], [{"layer": "lease", "source": f"{lease['resource_type']}:{lease['resource_id']}", "rule": f"active_lease_epoch_{lease['epoch']}", "effect": "DENY"}], ERROR_LEASE_CONFLICT)

    if norm_action in hard["deny_actions"]:
        rules = [{**r, "effect": "DENY"} for r in hard["deny_actions"][norm_action]]
        return _result("DENY", f"硬策略禁止动作 `{norm_action}`（命中层：{', '.join(sorted({r['layer'] for r in rules}))}，下层规则无权放宽）。", rules, ERROR_POLICY_DENIED)
    if hard["allow_actions"] is not None and norm_action not in hard["allow_actions"]:
        return _result("DENY", f"硬策略白名单交集仅允许动作 {hard['allow_actions']}，已拒绝 `{norm_action}`。", [{**r, "effect": "DENY"} for r in hard["allow_action_sources"]], ERROR_POLICY_DENIED)
    if paths_tuple:
        for pat, srcs in hard["deny_paths"].items():
            for tp in paths_tuple:
                if _path_matches_pattern(tp, pat):
                    return _result("DENY", f"硬策略路径禁区拦截：目标路径 `{tp}` 命中禁止规则 `{pat}`。", [{**r, "effect": "DENY"} for r in srcs], ERROR_POLICY_DENIED)
        if hard["allow_paths"] is not None and norm_action != "read":
            for tp in paths_tuple:
                if not any(_path_matches_pattern(tp, pat) for pat in hard["allow_paths"]):
                    return _result("DENY", f"硬策略路径白名单拦截：目标路径 `{tp}` 不在允许交集 {hard['allow_paths']} 内。", [{**r, "effect": "DENY"} for r in hard["allow_path_sources"]], ERROR_POLICY_DENIED)
    if cmd_str:
        for pat, srcs in hard["deny_commands"].items():
            if (compiled := _compile_regex(pat)) and compiled.search(cmd_str):
                return _result("DENY", f"硬策略命令禁区拦截：命令命中禁止模式 `{pat}`。", [{**r, "effect": "DENY"} for r in srcs], ERROR_POLICY_DENIED)
    if norm_action in hard["require_decision_actions"]:
        rules = [{**r, "effect": "REQUIRE_DECISION"} for r in hard["require_decision_actions"][norm_action]]
        return _result("REQUIRE_DECISION", f"硬策略要求人工拍板：动作 `{norm_action}` 须先通过 `decision create` 获用户确认（命中层：{', '.join(sorted({r['layer'] for r in rules}))}）。", rules, ERROR_DECISION_REQUIRED)
    if cmd_str:
        for pat, srcs in hard["require_decision_commands"].items():
            if (compiled := _compile_regex(pat)) and compiled.search(cmd_str):
                return _result("REQUIRE_DECISION", f"硬策略要求人工拍板：命令命中需确认模式 `{pat}`。", [{**r, "effect": "REQUIRE_DECISION"} for r in srcs], ERROR_DECISION_REQUIRED)
    return _result("ALLOW", "", [], "")

__all__ = ["POLICY_ACTIONS", "evaluate_policy", "infer_policy_action", "merge_policies", "parse_policy_document"]
