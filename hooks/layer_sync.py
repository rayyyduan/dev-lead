"""Incremental 4-layer rule synchronization and recovery block formatting for hooks.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

from typing import Any


def snapshot_layer_hashes(layers: dict[str, Any]) -> dict[str, str]:
    """Build the 4 independent rule-layer fingerprints stored in `hook_state`."""
    prefs = layers.get("preferences") or {}
    local = layers.get("local") or {}
    repo = layers.get("repo") or {}
    inst = layers.get("instance") or {}
    return {
        "last_prefs_hash": str(prefs.get("sha256") or ""),
        "last_local_hash": str(local.get("sha256") or ""),
        "last_repo_rules_hash": str(repo.get("hash") or ""),
        "last_instance_rules_hash": str(inst.get("sha256") or ""),
    }


def _format_repo_sections(repo: dict[str, Any]) -> list[str]:
    sections: list[str] = []
    shared = repo.get("shared") or {}
    local_repo = repo.get("local") or {}
    if shared.get("text"):
        sections.append(f"--- 仓库共享规则 (.dev-lead.md · {shared.get('path', '')}) ---\n{shared['text']}")
    if local_repo.get("text"):
        suffix = " · 继承自主仓" if repo.get("inherited_local_from_main") else ""
        sections.append(
            f"--- 仓库个人规则 (.dev-lead.local.md · {local_repo.get('path', '')}{suffix}) ---\n{local_repo['text']}"
        )
    return sections


def format_recovery_layers(
    layers: dict[str, Any],
    *,
    include_instance_rules: bool = False,
) -> list[str]:
    """Render L2 (`local.md`), L3 (repo rules), and optional L4 (`rules_md`) blocks for recovery anchors."""
    blocks: list[str] = []
    local = layers.get("local") or {}
    if local.get("text"):
        blocks.append(f"\n--- 本机规则与受保护设备 (local.md · 仅本机生效不同步) ---\n{local['text']}")

    proj = layers.get("project") or {}
    if proj.get("text"):
        pid = proj.get("project_id") or "project"
        blocks.append(f"\n--- 外置项目个人规则 (projects/{pid}/rules.md · {proj.get('path', '')}) ---\n{proj['text']}")

    repo = layers.get("repo") or {}
    for section in _format_repo_sections(repo):
        blocks.append("\n" + section)

    if include_instance_rules:
        inst = layers.get("instance") or {}
        if inst.get("text"):
            blocks.append(f"\n--- 当前实例专属角色与规则 (instance.rules_md) ---\n{inst['text']}")
    return blocks


def diff_layer_updates(layers: dict[str, Any], hs: dict[str, Any]) -> list[str]:
    """Return incremental sync messages only for layers whose fingerprint changed; mutates `hs` in place."""
    snaps = snapshot_layer_hashes(layers)
    updates: list[str] = []

    prefs = layers.get("preferences") or {}
    cur_prefs = snaps["last_prefs_hash"]
    prev_prefs = str(hs.get("last_prefs_hash") or "")
    if cur_prefs != prev_prefs:
        hs["last_prefs_hash"] = cur_prefs
        if cur_prefs and prefs.get("text"):
            updates.append(
                f"[dev-lead 全局偏好同步] `preferences.md` 已更新，请立即遵循以下最新全局规则：\n\n{prefs['text']}"
            )

    local = layers.get("local") or {}
    cur_local = snaps["last_local_hash"]
    prev_local = str(hs.get("last_local_hash") or "")
    if cur_local != prev_local:
        hs["last_local_hash"] = cur_local
        if cur_local and local.get("text"):
            updates.append(
                f"[dev-lead 本机规则同步] `local.md`（`{local.get('path', '')}`）已更新，"
                f"请立即遵循以下本机规则（优先级高于全局偏好）：\n\n{local['text']}"
            )
        elif prev_local:
            updates.append("[dev-lead 本机规则同步] `local.md` 已清空或移除，不再应用先前本机规则。")

    repo = layers.get("repo") or {}
    cur_repo = snaps["last_repo_rules_hash"]
    prev_repo = str(hs.get("last_repo_rules_hash") or "")
    if cur_repo != prev_repo:
        hs["last_repo_rules_hash"] = cur_repo
        repo_sections = _format_repo_sections(repo)
        if cur_repo and repo_sections:
            updates.append(
                "[dev-lead 仓库规则同步] 当前项目规则已加载或更新，请立即遵循：\n\n"
                + "\n\n".join(repo_sections)
            )
        elif prev_repo:
            updates.append("[dev-lead 仓库规则同步] 当前目录无仓库规则文件，不再应用先前仓库规则。")

    inst = layers.get("instance") or {}
    cur_inst = snaps["last_instance_rules_hash"]
    prev_inst = str(hs.get("last_instance_rules_hash") or "")
    if cur_inst != prev_inst:
        hs["last_instance_rules_hash"] = cur_inst
        if cur_inst and inst.get("text"):
            updates.append(
                f"[dev-lead 实例规则同步] 当前大管家专属角色与规则已更新（最高优先级）：\n\n{inst['text']}"
            )
        elif prev_inst:
            updates.append("[dev-lead 实例规则同步] 当前大管家专属角色与规则已清空。")

    return updates


__all__ = [
    "diff_layer_updates",
    "format_recovery_layers",
    "snapshot_layer_hashes",
]
