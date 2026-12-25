"""In-process runtime hard gate protecting test phones, real devices, and SSH hosts.

Reads protected device targets from `<home>/local.md` (preferred), `<home>/preferences.md`
(compatible fallback), plugin config, and plugin KV via the read-only `PluginReadView` facade
(zero direct DB access, stdlib only).
"""

from __future__ import annotations

import re
from typing import Any

_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.*)$")
_KV_TARGETS_RE = re.compile(
    r"(?:受保护设备|受保护主机|受保护测试机|受保护真机|protected_targets|protected_devices)\s*[:：]\s*(.+)",
    re.IGNORECASE,
)
_BACKTICK_RE = re.compile(r"`([^`\n]{2,96})`")
_BLOCK_ALL_RE = re.compile(
    r"(?:禁止所有真机|block_all_devices\s*[:=]\s*true|默认拦截全部设备)",
    re.IGNORECASE,
)
_READONLY_PROBE_RE = re.compile(
    r"^\s*(?:adb\s+devices(?:\s+-l)?|hdc\s+list\s+targets(?:\s+-v)?|idevice_id\s+-l|fastboot\s+devices)\s*$",
    re.IGNORECASE,
)
_SPLIT_TOKENS_RE = re.compile(r"[\s,，、;/]+")
_IGNORE_TOKENS = frozenset({"无", "none", "null", "true", "false", "adb", "hdc", "ssh", "scp", "fastboot"})


def _clean_target_token(raw: str) -> str:
    tok = raw.strip().strip("`\"'()（）[]【】。")
    if len(tok) < 2 or tok.lower() in _IGNORE_TOKENS:
        return ""
    if any(ch.isspace() for ch in tok):
        return ""
    return tok


def extract_protected_targets(prefs_text: str) -> tuple[list[str], bool]:
    """Extract explicit protected device/host identifiers and global-block toggle from `preferences.md`."""
    targets: list[str] = []
    seen: set[str] = set()
    block_all = False
    in_protected_section = False

    def _add(raw_tok: str) -> None:
        cleaned = _clean_target_token(raw_tok)
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            targets.append(cleaned)

    for line in (prefs_text or "").splitlines():
        heading = _HEADING_RE.match(line)
        if heading:
            title = heading.group(1).strip().lower()
            in_protected_section = any(k in title for k in ("受保护", "设备", "真机", "测试机", "protected", "device"))
            continue

        if _BLOCK_ALL_RE.search(line):
            block_all = True

        kv_match = _KV_TARGETS_RE.search(line)
        if kv_match:
            tail = kv_match.group(1)
            for bt in _BACKTICK_RE.findall(tail):
                _add(bt)
            for piece in _SPLIT_TOKENS_RE.split(re.sub(r"[（(][^）)]*[）)]", " ", tail)):
                if re.match(r"^[A-Za-z0-9._:@-]{2,96}$", piece.strip("`\"'")):
                    _add(piece)
            continue

        if in_protected_section:
            for bt in _BACKTICK_RE.findall(line):
                if re.match(r"^[A-Za-z0-9._:@-]{2,96}$", bt.strip()):
                    _add(bt)

    return targets, block_all


def _command_matches_target(command: str, target: str) -> bool:
    escaped = re.escape(target)
    pattern = re.compile(rf"(?<![A-Za-z0-9._-]){escaped}(?![A-Za-z0-9._-])", re.IGNORECASE)
    return bool(pattern.search(command))


def check_gate(ctx: Any, event: dict[str, Any]) -> dict[str, Any]:
    """Evaluate shell command against protected devices declared in preferences/config/KV."""
    command = str(event.get("command") or "").strip()
    if not command:
        return {"decision": "ALLOW"}

    local_text = ctx.read_local() if hasattr(ctx, "read_local") else ""
    prefs_text = ctx.read_preferences() if hasattr(ctx, "read_preferences") else ""
    local_targets, local_block_all = extract_protected_targets(local_text)
    pref_targets, pref_block_all = extract_protected_targets(prefs_text)

    cfg = ctx.config if isinstance(ctx.config, dict) else {}
    cfg_targets = cfg.get("protected_targets") if isinstance(cfg.get("protected_targets"), list) else []
    kv_raw = ctx.get_kv("protected_targets")
    kv_targets = kv_raw if isinstance(kv_raw, list) else []

    all_targets: list[str] = []
    seen: set[str] = set()
    for raw in (*local_targets, *pref_targets, *cfg_targets, *kv_targets):
        cleaned = _clean_target_token(str(raw))
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            all_targets.append(cleaned)

    allow_readonly = bool(cfg.get("allow_readonly_list", True))
    if allow_readonly and _READONLY_PROBE_RE.match(command):
        return {"decision": "ALLOW"}

    for target in all_targets:
        if _command_matches_target(command, target):
            return {
                "decision": "DENY",
                "rule": "protected_device_guard",
                "reason": (
                    f"受保护设备硬拦截：命令试图触碰受保护目标 `{target}`。"
                    "请先征得用户明确同意；如确认要临时放行，可由用户手动执行或运行 "
                    "`python3 core/cli.py plugin disable builtin.protected-device-guard`。"
                ),
            }

    if bool(cfg.get("block_all_devices", False)) or local_block_all or pref_block_all:
        return {
            "decision": "DENY",
            "rule": "protected_device_guard_all",
            "reason": (
                "受保护设备硬拦截：已开启全量真机/SSH 保护模式，已阻断当前设备操作命令。"
                "如需临时放行，请由用户运行 `python3 core/cli.py plugin disable builtin.protected-device-guard`。"
            ),
        }

    return {"decision": "ALLOW"}
