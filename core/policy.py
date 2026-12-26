"""Structured hard policy engine with semantic merging and lease-conflict enforcement.

Distinguishes:
  - Soft preferences (reply style, tone, auto-update): later layers override earlier layers.
  - Hard permissions (action allow/deny/confirm, protected devices, path/command bans, numeric limits):
      * allow sets      -> INTERSECTION (downstream layers can only narrow, never widen)
      * deny/confirm    -> UNION (downstream layers can never lift an upstream ban or confirmation)
      * block_all_dev   -> LOGICAL OR (machine-local lock cannot be disabled by project/instance)
      * numeric limits  -> MIN (strictest positive cap wins)

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from .errors import ERROR_DECISION_REQUIRED, ERROR_LEASE_CONFLICT, ERROR_POLICY_DENIED
from .layers import collect_rule_layers, resolve_host_id, resolve_project_id
from .store import get_instance
from .store_runs import list_leases
from .utils import now_ms, resolve_home

POLICY_ACTIONS: tuple[str, ...] = (
    "read",
    "edit",
    "test",
    "device",
    "commit",
    "push",
    "merge",
    "release",
    "destructive",
)
_VALID_ACTION_SET = frozenset(POLICY_ACTIONS)
_MUTATING_ACTIONS = frozenset({"edit", "commit", "push", "merge", "release", "destructive"})

_POLICY_BLOCK_RE = re.compile(
    r"```(?:dev-lead-policy|policy)\s*\n(.*?)\n```",
    re.DOTALL | re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.*)$")
_BACKTICK_RE = re.compile(r"`([^`\n]{2,96})`")
_SPLIT_TOKENS_RE = re.compile(r"[\s,，、;/]+")
_IGNORE_DEVICE_TOKENS = frozenset({
    "无", "none", "null", "true", "false", "adb", "hdc", "ssh", "scp", "fastboot", "simctl",
})
_BLOCK_ALL_DEV_RE = re.compile(
    r"(?:禁止所有真机|block_all_devices\s*[:=]\s*true|默认拦截全部设备)",
    re.IGNORECASE,
)
_KV_PROTECTED_DEV_RE = re.compile(
    r"(?:受保护设备|受保护主机|受保护测试机|受保护真机|protected_targets|protected_devices|deny_devices)\s*[:：]\s*(.+)",
    re.IGNORECASE,
)
_KV_DIRECTIVE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?P<key>[A-Za-z0-9_.\-\u4e00-\u9fff]+)\s*[:：]\s*(?P<val>.+?)\s*$"
)
_READONLY_DEVICE_PROBE_RE = re.compile(
    r"^\s*(?:adb\s+devices(?:\s+-l)?|hdc\s+list\s+targets(?:\s+-v)?|idevice_id\s+-l|fastboot\s+devices)\s*$",
    re.IGNORECASE,
)

# Shell action classifiers
_DESTRUCTIVE_CMD_RE = re.compile(
    r"(?:\brm\s+-[A-Za-z]*r[A-Za-z]*f\b|\brm\s+-[A-Za-z]*f[A-Za-z]*r\b"
    r"|\bgit\s+reset\s+--hard\b|\bgit\s+push\b[^;&|\n]*(?:--force(?![-\w])|\s-f(?=\s|$))"
    r"|\bgit\s+clean\s+-[A-Za-z]*f|\bdrop\s+(?:table|database)\b|\bmkfs\b|\bdd\s+if=)",
    re.IGNORECASE,
)
_DEVICE_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:adb|hdc|fastboot|idevice\w*|xcrun\s+simctl|sim-mgr|ssh|scp|sftp)\b",
    re.IGNORECASE,
)
_RELEASE_CMD_RE = re.compile(
    r"(?:\bnpm\s+publish\b|\btwine\s+upload\b|\bgh\s+release\s+create\b|\bcargo\s+publish\b|\bgit\s+tag\s+(?:-[as]\s+)?v?\d)",
    re.IGNORECASE,
)
_MERGE_CMD_RE = re.compile(
    r"(?:\bgit\s+merge\b|\bgh\s+pr\s+merge\b|\bglab\s+mr\s+merge\b)",
    re.IGNORECASE,
)
_PUSH_CMD_RE = re.compile(r"\bgit\s+push\b", re.IGNORECASE)
_COMMIT_CMD_RE = re.compile(r"\bgit\s+commit\b", re.IGNORECASE)
_TEST_CMD_RE = re.compile(
    r"(?:\bpytest\b|\bunittest\b|\bgo\s+test\b|\bnpm\s+test\b|\bnode\s+--test\b|\bcargo\s+test\b|\bflutter\s+test\b|\bctest\b)",
    re.IGNORECASE,
)

_PARSED_DOC_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}
_REGEX_CACHE: dict[str, re.Pattern[str]] = {}


def _compile_regex(pattern: str) -> re.Pattern[str] | None:
    pat = str(pattern or "").strip()
    if not pat:
        return None
    cached = _REGEX_CACHE.get(pat)
    if cached is not None:
        return cached
    try:
        compiled = re.compile(pat, re.IGNORECASE)
    except re.error:
        return None
    if len(_REGEX_CACHE) >= 256:
        _REGEX_CACHE.clear()
    _REGEX_CACHE[pat] = compiled
    return compiled


def _clean_device_token(raw: str) -> str:
    tok = str(raw or "").strip().strip("`\"'()（）[]【】。")
    if len(tok) < 2 or tok.lower() in _IGNORE_DEVICE_TOKENS or any(ch.isspace() for ch in tok):
        return ""
    return tok


def _split_list(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple, set)):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        return [p.strip().strip("`\"'") for p in re.split(r"[,，、;]+", raw) if p.strip().strip("`\"'")]
    return []


def _parse_actions(raw: Any) -> list[str]:
    out: list[str] = []
    for tok in _split_list(raw):
        low = tok.lower()
        if low in _VALID_ACTION_SET and low not in out:
            out.append(low)
    return out


def _empty_parsed_policy(layer: str, source: str) -> dict[str, Any]:
    return {
        "layer": layer,
        "source": source,
        "soft": {},
        "hard": {
            "allow_actions": None,
            "deny_actions": [],
            "require_decision_actions": [],
            "deny_devices": [],
            "block_all_devices": False,
            "deny_paths": [],
            "allow_paths": None,
            "deny_commands": [],
            "require_decision_commands": [],
            "limits": {},
        },
    }


def _apply_structured_block(doc: dict[str, Any], payload: dict[str, Any]) -> None:
    soft_in = payload.get("soft") if isinstance(payload.get("soft"), dict) else {}
    for k, v in soft_in.items():
        if str(k).strip():
            doc["soft"][str(k).strip()] = v

    hard_in = payload.get("hard") if isinstance(payload.get("hard"), dict) else payload
    hard = doc["hard"]

    if "allow_actions" in hard_in and hard_in["allow_actions"] is not None:
        acts = _parse_actions(hard_in["allow_actions"])
        if acts:
            hard["allow_actions"] = acts if hard["allow_actions"] is None else [a for a in hard["allow_actions"] if a in acts]
    for key in ("deny_actions", "require_decision_actions"):
        if key in hard_in:
            for act in _parse_actions(hard_in[key]):
                if act not in hard[key]:
                    hard[key].append(act)
    for dev_key in ("deny_devices", "protected_devices", "protected_targets"):
        if dev_key in hard_in:
            for raw_dev in _split_list(hard_in[dev_key]):
                cleaned = _clean_device_token(raw_dev)
                if cleaned and cleaned.lower() not in {d.lower() for d in hard["deny_devices"]}:
                    hard["deny_devices"].append(cleaned)
    if bool(hard_in.get("block_all_devices")):
        hard["block_all_devices"] = True
    for path_key in ("deny_paths", "protected_paths"):
        if path_key in hard_in:
            for p in _split_list(hard_in[path_key]):
                if p not in hard["deny_paths"]:
                    hard["deny_paths"].append(p)
    if "allow_paths" in hard_in and hard_in["allow_paths"] is not None:
        ap = _split_list(hard_in["allow_paths"])
        if ap:
            hard["allow_paths"] = ap if hard["allow_paths"] is None else [p for p in hard["allow_paths"] if p in ap]
    for cmd_key, dst_key in (
        ("deny_commands", "deny_commands"),
        ("deny_command_patterns", "deny_commands"),
        ("require_decision_commands", "require_decision_commands"),
    ):
        if cmd_key in hard_in:
            raw_list = hard_in[cmd_key]
            items = raw_list if isinstance(raw_list, list) else [raw_list]
            for pat in items:
                s = str(pat or "").strip()
                if s and s not in hard[dst_key]:
                    hard[dst_key].append(s)
    raw_limits = hard_in.get("limits") if isinstance(hard_in.get("limits"), dict) else {}
    for lk, lv in raw_limits.items():
        if isinstance(lv, (int, float)) and not isinstance(lv, bool) and lv > 0:
            key_s = str(lk).strip()
            if key_s:
                prev = hard["limits"].get(key_s)
                hard["limits"][key_s] = lv if prev is None else min(prev, lv)


def parse_policy_document(text: str, *, layer: str, source: str = "") -> dict[str, Any]:
    """Parse soft preferences and hard policy constraints from a rule Markdown document."""
    raw = str(text or "")
    if not raw.strip():
        return _empty_parsed_policy(layer, source)

    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    cache_key = (layer, source, digest)
    cached = _PARSED_DOC_CACHE.get(cache_key)
    if cached is not None:
        return cached

    doc = _empty_parsed_policy(layer, source)
    hard = doc["hard"]

    for match in _POLICY_BLOCK_RE.finditer(raw):
        block_text = match.group(1).strip()
        if not block_text:
            continue
        try:
            parsed = json.loads(block_text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            _apply_structured_block(doc, parsed)

    stripped_no_blocks = _POLICY_BLOCK_RE.sub("", raw)
    in_protected_section = False
    for line in stripped_no_blocks.splitlines():
        heading = _HEADING_RE.match(line)
        if heading:
            title = heading.group(1).strip().lower()
            in_protected_section = any(k in title for k in ("受保护", "设备", "真机", "测试机", "protected", "device"))
            continue

        if _BLOCK_ALL_DEV_RE.search(line):
            hard["block_all_devices"] = True

        kv_dev = _KV_PROTECTED_DEV_RE.search(line)
        if kv_dev:
            tail = kv_dev.group(1)
            for bt in _BACKTICK_RE.findall(tail):
                cleaned = _clean_device_token(bt)
                if cleaned and cleaned.lower() not in {d.lower() for d in hard["deny_devices"]}:
                    hard["deny_devices"].append(cleaned)
            for piece in _SPLIT_TOKENS_RE.split(re.sub(r"[（(][^）)]*[）)]", " ", tail)):
                if re.match(r"^[A-Za-z0-9._:@-]{2,96}$", piece.strip("`\"'")):
                    cleaned = _clean_device_token(piece)
                    if cleaned and cleaned.lower() not in {d.lower() for d in hard["deny_devices"]}:
                        hard["deny_devices"].append(cleaned)
            continue

        if in_protected_section:
            for bt in _BACKTICK_RE.findall(line):
                if re.match(r"^[A-Za-z0-9._:@-]{2,96}$", bt.strip()):
                    cleaned = _clean_device_token(bt)
                    if cleaned and cleaned.lower() not in {d.lower() for d in hard["deny_devices"]}:
                        hard["deny_devices"].append(cleaned)

        m = _KV_DIRECTIVE_RE.match(line)
        if not m:
            continue
        key = m.group("key").strip().lower()
        val = m.group("val").strip()
        if key in ("reply_style", "回复风格"):
            tok = val.split()[0].strip("`\"'（(").lower()
            if tok:
                doc["soft"]["reply_style"] = tok
        elif key in ("auto_update", "auto-update", "自动更新"):
            tok = val.split()[0].strip("`\"'（(").lower()
            if tok:
                doc["soft"]["auto_update"] = tok
        elif key.startswith("soft."):
            subk = key[5:].strip()
            if subk:
                doc["soft"][subk] = val.strip("`\"'")
        elif key in ("allow_actions", "允许动作"):
            acts = _parse_actions(val)
            if acts:
                hard["allow_actions"] = acts if hard["allow_actions"] is None else [a for a in hard["allow_actions"] if a in acts]
        elif key in ("deny_actions", "禁止动作"):
            for act in _parse_actions(val):
                if act not in hard["deny_actions"]:
                    hard["deny_actions"].append(act)
        elif key in ("require_decision_actions", "confirm_actions", "需确认动作"):
            for act in _parse_actions(val):
                if act not in hard["require_decision_actions"]:
                    hard["require_decision_actions"].append(act)
        elif key in ("deny_paths", "protected_paths", "禁止路径"):
            for p in _split_list(val):
                if p not in hard["deny_paths"]:
                    hard["deny_paths"].append(p)
        elif key in ("allow_paths", "允许路径"):
            ap = _split_list(val)
            if ap:
                hard["allow_paths"] = ap if hard["allow_paths"] is None else [p for p in hard["allow_paths"] if p in ap]
        elif key in ("deny_commands", "禁止命令"):
            pat = val.strip("`\"'")
            if pat and pat not in hard["deny_commands"]:
                hard["deny_commands"].append(pat)
        elif key in ("require_decision_commands", "需确认命令"):
            pat = val.strip("`\"'")
            if pat and pat not in hard["require_decision_commands"]:
                hard["require_decision_commands"].append(pat)
        elif key.startswith("limit.") or key in ("max_files", "max_diff_lines", "max_tokens", "max_parallel_agents", "timeout_sec"):
            lkey = key[6:].strip() if key.startswith("limit.") else key
            num_m = re.match(r"^(\d+)", val.strip("`\"'"))
            if lkey and num_m:
                num = int(num_m.group(1))
                if num > 0:
                    prev = hard["limits"].get(lkey)
                    hard["limits"][lkey] = num if prev is None else min(prev, num)

    if len(_PARSED_DOC_CACHE) >= 256:
        _PARSED_DOC_CACHE.clear()
    _PARSED_DOC_CACHE[cache_key] = doc
    return doc


def merge_policies(parsed_layers: list[dict[str, Any]]) -> dict[str, Any]:
    """Semantically merge layered policies (soft: last-wins; hard: allow=intersection, deny/confirm=union, limits=min)."""
    soft: dict[str, Any] = {}
    allow_actions: set[str] | None = None
    deny_actions: dict[str, list[dict[str, str]]] = {}
    confirm_actions: dict[str, list[dict[str, str]]] = {}
    deny_devices: dict[str, tuple[str, list[dict[str, str]]]] = {}
    block_all_devices = False
    block_all_sources: list[dict[str, str]] = []
    deny_paths: dict[str, list[dict[str, str]]] = {}
    allow_paths: set[str] | None = None
    deny_commands: dict[str, list[dict[str, str]]] = {}
    confirm_commands: dict[str, list[dict[str, str]]] = {}
    limits: dict[str, int | float] = {}
    allow_action_sources: list[dict[str, str]] = []
    allow_path_sources: list[dict[str, str]] = []

    for doc in parsed_layers:
        layer = str(doc.get("layer") or "unknown")
        source = str(doc.get("source") or "")
        ref = {"layer": layer, "source": source}

        for k, v in (doc.get("soft") or {}).items():
            soft[k] = v

        hard = doc.get("hard") or {}
        raw_allow = hard.get("allow_actions")
        if raw_allow is not None:
            cand = {a for a in raw_allow if a in _VALID_ACTION_SET}
            allow_actions = cand if allow_actions is None else (allow_actions & cand)
            allow_action_sources.append({**ref, "rule": f"allow_actions={','.join(sorted(cand))}"})

        for act in hard.get("deny_actions") or ():
            if act in _VALID_ACTION_SET:
                deny_actions.setdefault(act, []).append({**ref, "rule": f"deny_action:{act}"})

        for act in hard.get("require_decision_actions") or ():
            if act in _VALID_ACTION_SET:
                confirm_actions.setdefault(act, []).append({**ref, "rule": f"require_decision_action:{act}"})

        for dev in hard.get("deny_devices") or ():
            low = str(dev).lower()
            if low not in deny_devices:
                deny_devices[low] = (str(dev), [])
            deny_devices[low][1].append({**ref, "rule": f"deny_device:{dev}"})

        if hard.get("block_all_devices"):
            block_all_devices = True
            block_all_sources.append({**ref, "rule": "block_all_devices"})

        for p in hard.get("deny_paths") or ():
            deny_paths.setdefault(str(p), []).append({**ref, "rule": f"deny_path:{p}"})

        raw_ap = hard.get("allow_paths")
        if raw_ap is not None:
            cand_p = {str(p) for p in raw_ap if str(p).strip()}
            allow_paths = cand_p if allow_paths is None else (allow_paths & cand_p)
            allow_path_sources.append({**ref, "rule": f"allow_paths={','.join(sorted(cand_p))}"})

        for pat in hard.get("deny_commands") or ():
            deny_commands.setdefault(str(pat), []).append({**ref, "rule": f"deny_command:{pat}"})

        for pat in hard.get("require_decision_commands") or ():
            confirm_commands.setdefault(str(pat), []).append({**ref, "rule": f"require_decision_command:{pat}"})

        for lk, lv in (hard.get("limits") or {}).items():
            if isinstance(lv, (int, float)) and not isinstance(lv, bool) and lv > 0:
                prev = limits.get(lk)
                limits[lk] = lv if prev is None else min(prev, lv)

    return {
        "soft": soft,
        "hard": {
            "allow_actions": sorted(allow_actions) if allow_actions is not None else None,
            "allow_action_sources": allow_action_sources,
            "deny_actions": deny_actions,
            "require_decision_actions": confirm_actions,
            "deny_devices": deny_devices,
            "block_all_devices": block_all_devices,
            "block_all_sources": block_all_sources,
            "deny_paths": deny_paths,
            "allow_paths": sorted(allow_paths) if allow_paths is not None else None,
            "allow_path_sources": allow_path_sources,
            "deny_commands": deny_commands,
            "require_decision_commands": confirm_commands,
            "limits": limits,
        },
    }


def infer_policy_action(tool_name: str = "", tool_input: Any = None, command: str = "") -> str:
    """Map a tool invocation / shell command into one of `POLICY_ACTIONS`."""
    cmd = str(command or "").strip()
    if cmd:
        if _DESTRUCTIVE_CMD_RE.search(cmd):
            return "destructive"
        if _DEVICE_CMD_RE.search(cmd):
            return "read" if _READONLY_DEVICE_PROBE_RE.match(cmd) else "device"
        if _RELEASE_CMD_RE.search(cmd):
            return "release"
        if _MERGE_CMD_RE.search(cmd):
            return "merge"
        if _PUSH_CMD_RE.search(cmd):
            return "push"
        if _COMMIT_CMD_RE.search(cmd):
            return "commit"
        if _TEST_CMD_RE.search(cmd):
            return "test"
        return "edit"

    low = str(tool_name or "").strip().lower()
    if low in ("read", "read_file", "view_file", "view_file_outline", "view_code_item", "list_dir", "find_by_name", "grep_search", "glob", "grep", "ls", "cat", "open_file"):
        return "read"
    if any(k in low for k in ("delete", "remove")):
        return "destructive"
    if any(k in low for k in ("write", "edit", "replace", "patch", "move", "rename", "mkdir")):
        return "edit"
    del tool_input
    return "read"


def _token_matches_command(command: str, token: str) -> bool:
    escaped = re.escape(token)
    pattern = re.compile(rf"(?<![A-Za-z0-9._-]){escaped}(?![A-Za-z0-9._-])", re.IGNORECASE)
    return bool(pattern.search(command))


def _path_matches_pattern(path_str: str, pattern: str) -> bool:
    posix = str(path_str or "").replace("\\", "/")
    pat = os.path.expanduser(str(pattern or "").strip()).replace("\\", "/")
    if not posix or not pat:
        return False
    base = Path(posix).name
    if fnmatch.fnmatch(posix, pat) or fnmatch.fnmatch(base, pat):
        return True
    if pat.startswith("**/") and fnmatch.fnmatch(posix, pat[3:]):
        return True
    norm_pat = pat.rstrip("/")
    if norm_pat and (posix == norm_pat or posix.startswith(norm_pat + "/")):
        return True
    return False


def _check_lease_conflict(
    conn: sqlite3.Connection | None,
    *,
    action: str,
    resource_id: str,
    command: str,
    target_paths: tuple[str, ...],
    cwd: str,
    session_id: str,
    host_id: str,
    lead_name: str,
) -> dict[str, Any] | None:
    if conn is None:
        return None
    try:
        active_leases = list_leases(conn, active_only=True, now_ms_val=now_ms())
    except sqlite3.OperationalError:
        return None
    if not active_leases:
        return None

    clean_res = str(resource_id or "").strip()
    clean_cmd = str(command or "").strip()
    clean_sid = str(session_id or "").strip()
    clean_host = str(host_id or "").strip()
    clean_lead = str(lead_name or "").strip()

    check_paths: list[str] = []
    for raw_p in (*target_paths, cwd):
        p = str(raw_p or "").strip()
        if p:
            try:
                check_paths.append(str(Path(os.path.expanduser(p)).resolve()))
            except OSError:
                check_paths.append(p)

    for lease in active_leases:
        rtype = lease["resource_type"]
        rid = str(lease["resource_id"])
        matched = False
        if rtype == "device":
            if clean_res and clean_res.lower() == rid.lower():
                matched = True
            elif clean_cmd and not _READONLY_DEVICE_PROBE_RE.match(clean_cmd) and _token_matches_command(clean_cmd, rid):
                matched = True
        elif rtype == "worktree" and (action in _MUTATING_ACTIONS or bool(clean_res)):
            if clean_res and clean_res == rid:
                matched = True
            else:
                try:
                    lease_root = str(Path(os.path.expanduser(rid)).resolve())
                except OSError:
                    lease_root = rid
                for cp in check_paths:
                    if cp == lease_root or cp.startswith(lease_root.rstrip("/\\") + os.sep):
                        matched = True
                        break
        if not matched:
            continue

        owner_sid = str(lease.get("owner_session") or "").strip()
        owner_host = str(lease.get("owner_host") or "").strip()
        owner_lead = str(lease.get("owner_lead") or "").strip()

        same_owner = True
        if clean_sid and owner_sid and clean_sid != owner_sid:
            same_owner = False
        elif clean_host and owner_host and owner_host != "local" and clean_host != owner_host:
            same_owner = False
        elif not clean_sid and clean_lead and owner_lead and clean_lead != owner_lead:
            same_owner = False
        elif not clean_sid and not clean_lead and owner_sid:
            same_owner = False

        if not same_owner:
            return {
                "lease": lease,
                "reason": (
                    f"资源租约冲突拦截：{rtype} `{rid}` 当前正被 "
                    f"{owner_host or 'unknown'}/{owner_lead or owner_sid or 'unknown'} 独占持有"
                    f"（epoch={lease['epoch']}），请等待释放或显式协调交接。"
                ),
            }
    return None


def evaluate_policy(
    conn: sqlite3.Connection | None,
    home: str | Path,
    *,
    action: str,
    project_id: str = "",
    lead_name: str = "",
    host_id: str = "",
    resource_id: str = "",
    tool_name: str = "",
    command: str = "",
    target_paths: tuple[str, ...] | list[str] = (),
    session_id: str = "",
    cwd: str = "",
) -> dict[str, Any]:
    """Evaluate layered soft/hard policy and active resource leases for an operation."""
    home_path = resolve_home(home)
    norm_action = str(action or "").strip().lower()
    if norm_action not in _VALID_ACTION_SET:
        norm_action = infer_policy_action(tool_name, None, command)

    eff_host = resolve_host_id(host_id)
    inst = get_instance(conn, lead_name) if (conn is not None and lead_name) else None
    eff_cwd = str(cwd or "").strip()
    if not eff_cwd and isinstance(inst, dict):
        eff_cwd = str(inst.get("workspace") or inst.get("owner_cwd") or "").strip()
    resolved_pid = resolve_project_id(home_path, cwd=eff_cwd, project_id=project_id, host_id=eff_host)

    layers = collect_rule_layers(
        home_path,
        cwd=eff_cwd,
        instance=inst,
        project_id=resolved_pid,
        host_id=eff_host,
    )
    parsed_layers = [
        parse_policy_document(layers["preferences"]["text"], layer="preferences", source=layers["preferences"]["path"]),
        parse_policy_document(layers["local"]["text"], layer="local", source=layers["local"]["path"]),
        parse_policy_document(layers["project"]["text"], layer="project", source=layers["project"]["path"]),
        parse_policy_document(layers["repo"]["shared"]["text"], layer="repo_shared", source=layers["repo"]["shared"]["path"]),
        parse_policy_document(layers["repo"]["local"]["text"], layer="repo_local", source=layers["repo"]["local"]["path"]),
        parse_policy_document(layers["instance"]["text"], layer="instance", source=f"instance:{lead_name}" if lead_name else ""),
    ]
    merged = merge_policies(parsed_layers)
    hard = merged["hard"]
    paths_tuple = tuple(str(p).strip() for p in (target_paths or ()) if str(p).strip())
    cmd_str = str(command or "").strip()
    res_str = str(resource_id or "").strip()

    def _result(decision: str, reason: str, matched_rules: list[dict[str, Any]], error_code: str) -> dict[str, Any]:
        return {
            "ok": True,
            "decision": decision,
            "reason": reason,
            "matchedRules": matched_rules,
            "errorCode": error_code,
            "action": norm_action,
            "projectId": resolved_pid,
            "softPreferences": merged["soft"],
            "limits": hard["limits"],
        }

    # 1. Active lease conflict guard (`device` / `worktree`).
    lease_hit = _check_lease_conflict(
        conn,
        action=norm_action,
        resource_id=res_str,
        command=cmd_str,
        target_paths=paths_tuple,
        cwd=eff_cwd,
        session_id=session_id,
        host_id=eff_host if host_id else "",
        lead_name=lead_name,
    )
    if lease_hit is not None:
        lease = lease_hit["lease"]
        return _result(
            "DENY",
            lease_hit["reason"],
            [{
                "layer": "lease",
                "source": f"{lease['resource_type']}:{lease['resource_id']}",
                "rule": f"active_lease_epoch_{lease['epoch']}",
                "effect": "DENY",
            }],
            ERROR_LEASE_CONFLICT,
        )

    # 2. Hard DENY checks (union of denies + intersection of allows).
    if norm_action in hard["deny_actions"]:
        rules = [{**r, "effect": "DENY"} for r in hard["deny_actions"][norm_action]]
        layers_str = ", ".join(sorted({r["layer"] for r in rules}))
        return _result(
            "DENY",
            f"硬策略禁止动作 `{norm_action}`（命中层：{layers_str}，下层规则无权放宽）。",
            rules,
            ERROR_POLICY_DENIED,
        )

    if hard["allow_actions"] is not None and norm_action not in hard["allow_actions"]:
        rules = [{**r, "effect": "DENY"} for r in hard["allow_action_sources"]]
        return _result(
            "DENY",
            f"硬策略白名单交集仅允许动作 {hard['allow_actions']}，已拒绝 `{norm_action}`。",
            rules,
            ERROR_POLICY_DENIED,
        )

    is_readonly_probe = bool(cmd_str and _READONLY_DEVICE_PROBE_RE.match(cmd_str))
    if not is_readonly_probe:
        if hard["block_all_devices"] and (norm_action == "device" or (res_str and norm_action != "read")):
            rules = [{**r, "effect": "DENY"} for r in hard["block_all_sources"]]
            return _result(
                "DENY",
                "硬策略拦截：本机/上级规则已开启全量受保护设备禁区（block_all_devices），专项规则无法放宽。",
                rules,
                ERROR_POLICY_DENIED,
            )
        for low_dev, (orig_dev, srcs) in hard["deny_devices"].items():
            hit = (res_str and res_str.lower() == low_dev) or (cmd_str and _token_matches_command(cmd_str, orig_dev))
            if hit:
                rules = [{**r, "effect": "DENY"} for r in srcs]
                layers_str = ", ".join(sorted({r["layer"] for r in rules}))
                return _result(
                    "DENY",
                    f"硬策略设备禁区拦截：禁止触碰受保护设备 `{orig_dev}`（命中层：{layers_str}，专项规则无法突破）。",
                    rules,
                    ERROR_POLICY_DENIED,
                )

    if paths_tuple and (norm_action in _MUTATING_ACTIONS or norm_action == "read"):
        for pat, srcs in hard["deny_paths"].items():
            for tp in paths_tuple:
                if _path_matches_pattern(tp, pat):
                    rules = [{**r, "effect": "DENY"} for r in srcs]
                    return _result(
                        "DENY",
                        f"硬策略路径禁区拦截：目标路径 `{tp}` 命中禁止规则 `{pat}`。",
                        rules,
                        ERROR_POLICY_DENIED,
                    )
        if hard["allow_paths"] is not None and norm_action in _MUTATING_ACTIONS:
            for tp in paths_tuple:
                if not any(_path_matches_pattern(tp, pat) for pat in hard["allow_paths"]):
                    rules = [{**r, "effect": "DENY"} for r in hard["allow_path_sources"]]
                    return _result(
                        "DENY",
                        f"硬策略路径白名单拦截：目标路径 `{tp}` 不在允许交集 {hard['allow_paths']} 内。",
                        rules,
                        ERROR_POLICY_DENIED,
                    )

    if cmd_str:
        for pat, srcs in hard["deny_commands"].items():
            compiled = _compile_regex(pat)
            if compiled and compiled.search(cmd_str):
                rules = [{**r, "effect": "DENY"} for r in srcs]
                return _result(
                    "DENY",
                    f"硬策略命令禁区拦截：命令命中禁止模式 `{pat}`。",
                    rules,
                    ERROR_POLICY_DENIED,
                )

    # 3. Hard REQUIRE_DECISION checks (union across all layers).
    if norm_action in hard["require_decision_actions"]:
        rules = [{**r, "effect": "REQUIRE_DECISION"} for r in hard["require_decision_actions"][norm_action]]
        layers_str = ", ".join(sorted({r["layer"] for r in rules}))
        return _result(
            "REQUIRE_DECISION",
            f"硬策略要求人工拍板：动作 `{norm_action}` 须先通过 `decision create` 获用户确认（命中层：{layers_str}）。",
            rules,
            ERROR_DECISION_REQUIRED,
        )

    if cmd_str:
        for pat, srcs in hard["require_decision_commands"].items():
            compiled = _compile_regex(pat)
            if compiled and compiled.search(cmd_str):
                rules = [{**r, "effect": "REQUIRE_DECISION"} for r in srcs]
                return _result(
                    "REQUIRE_DECISION",
                    f"硬策略要求人工拍板：命令命中需确认模式 `{pat}`。",
                    rules,
                    ERROR_DECISION_REQUIRED,
                )

    return _result("ALLOW", "", [], "")


__all__ = [
    "POLICY_ACTIONS",
    "evaluate_policy",
    "infer_policy_action",
    "merge_policies",
    "parse_policy_document",
]
