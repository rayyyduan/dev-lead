"""Hard-budget recovery context builder (<= 2,500 tokens with explicit pagination notices).

Builds structured 6-section recovery context without ever dumping unbounded `state.md`
into the model prompt:
  1. identity               (<= 200 tokens)
  2. rules                  (<= 400 tokens)
  3. active_tasks           (<= 600 tokens)
  4. decisions_and_blockers (<= 400 tokens)
  5. recent_conclusions     (<= 300 tokens)
  6. evidence_index         (<= 200 tokens)

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import math
import os
import sqlite3
from pathlib import Path
from typing import Any

from .layers import collect_rule_layers
from .store import get_instance, list_decisions, list_tasks
from .store_runs import list_leases
from .utils import now_ms, resolve_home
from .verification import list_evidences
from .watchdog import evaluate_instance_health, read_recent_summaries

DEFAULT_TOKEN_BUDGET = 2500
SECTION_ORDER: tuple[str, ...] = (
    "identity",
    "rules",
    "active_tasks",
    "decisions_and_blockers",
    "recent_conclusions",
    "evidence_index",
)
DEFAULT_SECTION_CAPS: dict[str, int] = {
    "identity": 200,
    "rules": 400,
    "active_tasks": 600,
    "decisions_and_blockers": 400,
    "recent_conclusions": 300,
    "evidence_index": 200,
}
_SECTION_TITLES: dict[str, str] = {
    "identity": "## 1. 身份约定",
    "rules": "## 2. 规则摘要",
    "active_tasks": "## 3. 当前活跃任务与下一步",
    "decisions_and_blockers": "## 4. 待执行决定与阻塞",
    "recent_conclusions": "## 5. 近期结论",
    "evidence_index": "## 6. 证据索引",
}


def estimate_tokens(text: str) -> int:
    """Deterministic, conservative CJK + ASCII token estimator (monotonic in prefix length)."""
    s = str(text or "")
    if not s:
        return 0
    non_ascii = 0
    ascii_chars = 0
    for ch in s:
        if ord(ch) > 127:
            non_ascii += 1
        else:
            ascii_chars += 1
    return int(math.ceil(non_ascii * 1.0 + ascii_chars / 3.8))


def _cli_base(home: Path) -> str:
    py_cmd = "python" if os.name == "nt" else "python3"
    return f"{py_cmd} core/cli.py --home {home.as_posix()}"


def _truncate_text_to_tokens(text: str, budget: int) -> tuple[str, bool]:
    if budget <= 0:
        return "", bool(text)
    if estimate_tokens(text) <= budget:
        return text, False
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip(), True


def _fit_lines_with_notice(
    header: str,
    items: list[str],
    budget: int,
    notice_template: str,
) -> tuple[str, int]:
    """Pack as many items as fit inside `budget` tokens; append explicit notice when omitted."""
    if not items:
        body = f"{header}\n- （无）"
        trimmed, _ = _truncate_text_to_tokens(body, budget)
        return trimmed, 0

    kept: list[str] = []
    total = len(items)
    for idx, raw_item in enumerate(items):
        remaining_after = total - (idx + 1)
        cand_lines = [header, *kept, raw_item]
        if remaining_after > 0:
            cand_lines.append(notice_template.format(n=remaining_after))
        cand_text = "\n".join(cand_lines)
        if estimate_tokens(cand_text) <= budget:
            kept.append(raw_item)
            continue
        # If first item itself is too long, trim just this item while reserving space for notice.
        if not kept:
            notice = notice_template.format(n=max(1, total - 1)) if total > 1 else ""
            overhead = estimate_tokens(header + "\n" + (f"\n{notice}" if notice else ""))
            avail = max(12, budget - overhead - 2)
            clipped, _ = _truncate_text_to_tokens(raw_item, avail)
            if clipped:
                kept.append(clipped + "…")
        break

    omitted = max(0, total - len(kept))
    out_lines = [header, *kept]
    if omitted > 0:
        out_lines.append(notice_template.format(n=omitted))
    text = "\n".join(out_lines)
    if estimate_tokens(text) > budget:
        notice_line = notice_template.format(n=max(1, omitted)) if omitted > 0 else ""
        if notice_line and estimate_tokens(header + "\n" + notice_line) <= budget:
            text = header + "\n" + notice_line
            omitted = total
        else:
            text, _ = _truncate_text_to_tokens(text, budget)
    return text, omitted


def _scale_section_caps(token_budget: int) -> dict[str, int]:
    eff_budget = max(120, int(token_budget))
    default_sum = sum(DEFAULT_SECTION_CAPS.values())
    if eff_budget >= default_sum + 100:
        return dict(DEFAULT_SECTION_CAPS)
    ratio = max(0.05, (eff_budget - 40) / float(default_sum))
    return {k: max(20, int(v * ratio)) for k, v in DEFAULT_SECTION_CAPS.items()}


def _build_identity_items(inst: dict[str, Any], lead_name: str, session_id: str, purpose: str, cli: str) -> list[str]:
    role = str(inst.get("role") or "lead")
    scope = str(inst.get("scope") or "").strip() or "（未声明）"
    workspace = str(inst.get("workspace") or inst.get("owner_cwd") or "").strip() or "（未绑定）"
    header = str(inst.get("header") or "").strip()
    items = [
        f"- 实例：`{lead_name}` | 角色：`{role}` | 场景：`{purpose}`" + (f" | 会话：`{session_id[:8]}`" if session_id else ""),
        f"- 职责范围：{scope[:140]}",
        f"- 工作区：`{workspace}` | 写入口：`{cli} ...`",
    ]
    if header:
        items.append(f"- 专属前缀：{header[:120]}")
    return items


def _build_rules_items(layers: dict[str, Any]) -> list[str]:
    items: list[str] = []
    sources = (
        ("L1 全局", (layers.get("preferences") or {}).get("text") or ""),
        ("L2 本机", (layers.get("local") or {}).get("text") or ""),
        ("L2.5 项目个人", (layers.get("project") or {}).get("text") or ""),
        ("L3 仓库共享", ((layers.get("repo") or {}).get("shared") or {}).get("text") or ""),
        ("L3 仓库个人", ((layers.get("repo") or {}).get("local") or {}).get("text") or ""),
        ("L4 实例专属", (layers.get("instance") or {}).get("text") or ""),
    )
    for label, text in sources:
        for raw_line in str(text).splitlines():
            clean = raw_line.strip()
            if not clean or clean.startswith("#") or clean.startswith(">") or clean.startswith("```"):
                continue
            line_body = clean.lstrip("-* ").strip()
            if line_body:
                items.append(f"- [{label}] {line_body[:140]}")
    return items


def _build_active_task_items(tasks: list[dict[str, Any]], health_by_id: dict[str, dict[str, Any]]) -> list[str]:
    items: list[str] = []
    for t in tasks:
        tid = t["code"] or t["id"]
        h = health_by_id.get(t["id"]) or {}
        life = t.get("lifecycle_state") or t.get("status") or "running"
        ver = t.get("verification_level") or "UNVERIFIED"
        h_status = h.get("healthStatus") or ""
        parts = [f"`{tid}` {t['title'][:90]}", f"态={life}", f"验={ver}"]
        if h_status and h_status != "active":
            parts.append(f"监控={h_status}")
        if t.get("agent_id"):
            parts.append(f"agent={t['agent_id']}")
        if t.get("summary_path"):
            parts.append(f"简报={t['summary_path']}")
        sublines = t.get("sublines") or []
        if sublines:
            parts.append(f"下一步={str(sublines[0]).strip()[:70]}")
        items.append("- " + " | ".join(parts))
    return items


def _build_decision_blocker_items(
    decisions: list[dict[str, Any]],
    health: dict[str, Any],
) -> list[str]:
    items: list[str] = []
    for d in decisions:
        opts = [
            f"{o.get('key', '')}:{o.get('label', '')}" + ("*" if o.get("recommended") else "")
            for o in (d.get("options") or [])[:3]
        ]
        opt_str = f" | 选项: {', '.join(opts)}" if opts else ""
        dstate = f" | 投递={d['delivery_state']}" if d.get("delivery_state") else ""
        items.append(f"- [待拍板 {d['decision_id']}] {d['title'][:90]}{opt_str}{dstate}")
    for t in health.get("tasks") or []:
        hst = t.get("healthStatus")
        if hst in ("ready_to_collect", "stalled", "blocked"):
            extra = t.get("readySummaryFile") or (", ".join(t.get("blockedBy") or [])) or f"{round((t.get('elapsedMs') or 0) / 60000)}m"
            items.append(f"- [阻塞/{hst}] `{t['taskId']}` {t['title'][:70]} ({extra})")
    return items


def _build_conclusion_items(
    inst: dict[str, Any],
    done_tasks: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
) -> list[str]:
    items: list[str] = []
    for kd in reversed(inst.get("key_decisions") or []):
        s = str(kd).strip()
        if s:
            items.append(f"- [关键决定] {s[:130]}")
    for t in done_tasks[:12]:
        tid = t["code"] or t["id"]
        items.append(f"- [已完成] `{tid}` {t['title'][:90]} (验={t.get('verification_level') or 'UNVERIFIED'})")
    for sm in summaries[:8]:
        first_line = str(sm.get("firstLine") or "").strip()
        if first_line:
            items.append(f"- [简报 {sm['file']}] {first_line[:100]}")
    return items


def _build_evidence_items(
    conn: sqlite3.Connection,
    lead_name: str,
    summaries: list[dict[str, Any]],
) -> list[str]:
    items: list[str] = []
    try:
        evs = list_evidences(conn, lead_name=lead_name, limit=20)
    except sqlite3.OperationalError:
        evs = []
    for ev in evs:
        rev = f"@{ev['revision'][:8]}" if ev.get("revision") else ""
        items.append(
            f"- [证据 {ev['evidence_id']}] task={ev.get('task_id') or '-'} {ev['kind']}={ev['result']}{rev} "
            f"cmd=`{str(ev.get('command') or '')[:50]}`"
        )
    try:
        leases = list_leases(conn, owner_lead=lead_name, active_only=True, now_ms_val=now_ms())
    except sqlite3.OperationalError:
        leases = []
    for ls in leases:
        items.append(f"- [租约] {ls['resource_type']}:{ls['resource_id']} epoch={ls['epoch']}")
    for sm in summaries:
        items.append(f"- [简报文件] `reports/{sm['file']}`")
    return items


def build_recovery_context(
    conn: sqlite3.Connection,
    home: str | Path,
    *,
    lead_name: str,
    session_id: str = "",
    cwd: str = "",
    purpose: str = "recovery",
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    layers: dict[str, Any] | None = None,
    health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a strictly token-budgeted 6-section recovery context with explicit omission hints."""
    home_path = resolve_home(home)
    eff_budget = max(120, int(token_budget))
    inst = get_instance(conn, lead_name) or {"name": lead_name, "role": "lead", "scope": "", "key_decisions": []}
    eff_layers = layers if layers is not None else collect_rule_layers(home_path, cwd=cwd, instance=inst)
    eff_health = health if health is not None else evaluate_instance_health(conn, home_path, lead_name, emit_stalled_events=False)

    active_tasks = list_tasks(conn, lead_name, status="active")
    done_tasks = list_tasks(conn, lead_name, status="done")
    pending_decisions = list_decisions(conn, lead_name, status="pending")
    summaries = read_recent_summaries(home_path, lead_name, limit=12)
    health_by_id = {str(t.get("id") or ""): t for t in (eff_health.get("tasks") or [])}

    cli = _cli_base(home_path)
    caps = _scale_section_caps(eff_budget)

    section_specs: list[tuple[str, list[str], str]] = [
        (
            "identity",
            _build_identity_items(inst, lead_name, session_id, purpose, cli),
            f"- …（省略了 {{n}} 条身份信息，可用 `{cli} instance get --name {lead_name}` 分页查看）",
        ),
        (
            "rules",
            _build_rules_items(eff_layers),
            f"- …（省略了 {{n}} 条规则，可用 `{cli} context build --lead {lead_name} --budget 4000` 或查看规则文件分页查看）",
        ),
        (
            "active_tasks",
            _build_active_task_items(active_tasks, health_by_id),
            f"- …（省略了 {{n}} 条活跃任务，可用 `{cli} task list --lead {lead_name} --status active` 分页查看）",
        ),
        (
            "decisions_and_blockers",
            _build_decision_blocker_items(pending_decisions, eff_health),
            f"- …（省略了 {{n}} 条待决定/阻塞项，可用 `{cli} decision list --lead {lead_name} --status pending` 分页查看）",
        ),
        (
            "recent_conclusions",
            _build_conclusion_items(inst, done_tasks, summaries),
            f"- …（省略了 {{n}} 条近期结论，可用 `{cli} task list --lead {lead_name} --status done` 分页查看）",
        ),
        (
            "evidence_index",
            _build_evidence_items(conn, lead_name, summaries),
            f"- …（省略了 {{n}} 条证据索引，可用 `{cli} events list --lead {lead_name}` / `task receipt` 分页查看）",
        ),
    ]

    sections: dict[str, dict[str, Any]] = {}
    omitted_counts: dict[str, int] = {}
    rendered_parts: list[str] = []

    for sec_key, sec_items, notice_tpl in section_specs:
        cap = caps[sec_key]
        text, omitted = _fit_lines_with_notice(_SECTION_TITLES[sec_key], sec_items, cap, notice_tpl)
        toks = estimate_tokens(text)
        sections[sec_key] = {
            "budget": cap,
            "tokens": toks,
            "omitted": omitted,
            "text": text,
        }
        omitted_counts[sec_key] = omitted
        rendered_parts.append(text)

    banner = f"[dev-lead 预算上下文 | 实例={lead_name} | 预算<={eff_budget} tokens]"
    full_text = banner + "\n\n" + "\n\n".join(rendered_parts)

    # Hard final ceiling enforcement: never exceed `eff_budget`.
    if estimate_tokens(full_text) > eff_budget:
        footer = f"\n…（已按 {eff_budget} token 硬预算截断，可用 `{cli} context build --lead {lead_name}` 分页查看）"
        avail = max(40, eff_budget - estimate_tokens(footer) - 2)
        trimmed, _ = _truncate_text_to_tokens(full_text, avail)
        full_text = trimmed + footer
        if estimate_tokens(full_text) > eff_budget:
            full_text, _ = _truncate_text_to_tokens(full_text, eff_budget)
        omitted_counts["total_overflow"] = omitted_counts.get("total_overflow", 0) + 1

    est_tokens = estimate_tokens(full_text)
    return {
        "ok": True,
        "lead": lead_name,
        "purpose": purpose,
        "tokenBudget": eff_budget,
        "estimatedTokens": est_tokens,
        "truncated": any(v > 0 for v in omitted_counts.values()),
        "omittedCounts": omitted_counts,
        "sections": sections,
        "text": full_text,
    }


__all__ = [
    "DEFAULT_SECTION_CAPS",
    "DEFAULT_TOKEN_BUDGET",
    "SECTION_ORDER",
    "build_recovery_context",
    "estimate_tokens",
]
