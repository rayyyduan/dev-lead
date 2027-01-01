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

from .extensions import get_health_evaluator, get_recent_summaries_reader
from .layers import collect_rule_layers
from .memory import DEFAULT_MEMORY_TOKEN_BUDGET, search_memories
from .store import get_instance, list_decisions, list_tasks
from .store_runs import list_leases
from .task_state import normalize_task_state
from .utils import is_valid_instance_name, now_ms, resolve_home
from .verification import list_evidences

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
    "memories": "## 7. 相关长期记忆",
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


def _fallback_recent_summaries(home: Path, lead_name: str, limit: int = 12) -> list[dict[str, Any]]:
    """Pure-kernel fallback reading recent `reports/*.summary.md` when runtime watchdog is unregistered."""
    if not is_valid_instance_name(lead_name):
        return []
    reports_dir = home / lead_name / "reports"
    if not reports_dir.is_dir():
        return []
    entries: list[tuple[int, str, Path]] = []
    try:
        for p in reports_dir.iterdir():
            if not p.is_file() or p.name.startswith(".") or not p.name.endswith(".summary.md"):
                continue
            try:
                mtime_ms = int(round(p.stat().st_mtime * 1000))
            except OSError:
                mtime_ms = 0
            entries.append((mtime_ms, p.name, p))
    except OSError:
        return []
    entries.sort(key=lambda item: (-item[0], item[1]))
    out: list[dict[str, Any]] = []
    for mtime_ms, fname, fpath in entries[: max(1, int(limit))]:
        first_line = ""
        try:
            for ln in fpath.read_text(encoding="utf-8", errors="ignore").splitlines():
                clean = ln.strip()
                if clean:
                    first_line = clean[:160]
                    break
        except OSError:
            pass
        out.append({"file": fname, "relPath": f"reports/{fname}", "mtimeMs": mtime_ms, "firstLine": first_line})
    return out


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

    compact_tpl = "- …（省略了 {n} 条）"
    eff_tpl = compact_tpl if estimate_tokens(notice_template.format(n=len(items))) > max(16, budget // 4) else notice_template

    kept: list[str] = []
    total = len(items)
    for idx, raw_item in enumerate(items):
        remaining_after = total - (idx + 1)
        cand_lines = [header, *kept, raw_item]
        if remaining_after > 0:
            cand_lines.append(eff_tpl.format(n=remaining_after))
        cand_text = "\n".join(cand_lines)
        if estimate_tokens(cand_text) <= budget:
            kept.append(raw_item)
            continue
        # If first item itself is too long, trim just this item while reserving space for notice.
        if not kept:
            notice = eff_tpl.format(n=max(1, total - 1)) if total > 1 else ""
            overhead = estimate_tokens(header + "\n" + (f"\n{notice}" if notice else ""))
            avail = max(8, budget - overhead - 2)
            clipped, _ = _truncate_text_to_tokens(raw_item, avail)
            if clipped:
                kept.append(clipped + "…")
        break

    omitted = max(0, total - len(kept))
    out_lines = [header, *kept]
    if omitted > 0:
        out_lines.append(eff_tpl.format(n=omitted))
    text = "\n".join(out_lines)
    if estimate_tokens(text) > budget:
        notice_line = eff_tpl.format(n=total)
        if estimate_tokens(header + "\n" + notice_line) <= budget:
            text = header + "\n" + notice_line
            omitted = total
        else:
            text, _ = _truncate_text_to_tokens(text, budget)
    return text, omitted


def _scale_section_caps(token_budget: int, *, banner_tokens: int = 40, min_rules_budget: int = 0) -> dict[str, int]:
    eff_budget = max(120, int(token_budget))
    default_sum = sum(DEFAULT_SECTION_CAPS.values())
    avail = max(120, eff_budget - max(24, banner_tokens))
    if eff_budget > DEFAULT_TOKEN_BUDGET:
        scale_avail = max(default_sum, eff_budget - DEFAULT_MEMORY_TOKEN_BUDGET - max(24, banner_tokens))
        ratio = scale_avail / float(default_sum)
        caps = {k: max(20, int(v * ratio)) for k, v in DEFAULT_SECTION_CAPS.items()}
    elif eff_budget >= default_sum + 100:
        caps = dict(DEFAULT_SECTION_CAPS)
    else:
        ratio = max(0.05, avail / float(default_sum))
        caps = {k: max(20, int(v * ratio)) for k, v in DEFAULT_SECTION_CAPS.items()}

    if min_rules_budget > caps["rules"]:
        caps["rules"] = min(min_rules_budget, max(caps["rules"], int(avail * 0.55)))
        other_keys = [k for k in SECTION_ORDER if k != "rules"]
        id_floor = 40 if avail >= 240 else 20
        other_sum = sum(caps[k] for k in other_keys)
        other_avail = max(id_floor + (len(other_keys) - 1) * 20, avail - caps["rules"])
        if other_sum > other_avail:
            scale = other_avail / float(other_sum)
            if int(caps["identity"] * scale) < id_floor:
                caps["identity"] = id_floor
                rem_keys = [k for k in other_keys if k != "identity"]
                rem_scale = max(0.05, (other_avail - id_floor) / float(sum(caps[k] for k in rem_keys)))
                for k in rem_keys:
                    caps[k] = max(20, int(caps[k] * rem_scale))
            else:
                for k in other_keys:
                    caps[k] = max(20, int(caps[k] * scale))
    return caps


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
    # Highest specificity first so L4 instance rules are never squeezed out by L1 global preferences.
    sources = (
        ("L4 实例专属", (layers.get("instance") or {}).get("text") or ""),
        ("L3 仓库个人", ((layers.get("repo") or {}).get("local") or {}).get("text") or ""),
        ("L3 仓库共享", ((layers.get("repo") or {}).get("shared") or {}).get("text") or ""),
        ("L2.5 项目个人", (layers.get("project") or {}).get("text") or ""),
        ("L2 本机", (layers.get("local") or {}).get("text") or ""),
        ("L1 全局", (layers.get("preferences") or {}).get("text") or ""),
    )
    for label, text in sources:
        for raw_line in str(text).splitlines():
            clean = raw_line.strip()
            if not clean or clean.startswith("#") or clean.startswith("```") or (clean.startswith(">") and label != "L4 实例专属"):
                continue
            line_body = clean.lstrip(">-* ").strip()
            if line_body:
                items.append(f"- [{label}] {line_body[:140]}")
    return items


def _build_active_task_items(tasks: list[dict[str, Any]], health_by_id: dict[str, dict[str, Any]]) -> list[str]:
    items: list[str] = []
    for t in tasks:
        tid = t["code"] or t["id"]
        h = health_by_id.get(t["id"]) or {}
        st = normalize_task_state(t.get("state"), lifecycle_state=t.get("lifecycle_state"), status=t.get("status"), queued=t.get("queued"))
        ver_num = int(t.get("version") or 1)
        note = str(t.get("state_note") or "").strip()
        ver = t.get("verification_level") or "UNVERIFIED"
        parts = [f"`{tid}` {t['title'][:90]}", f"态={st}(v{ver_num})", f"验={ver}"]
        if note:
            parts.append(f"注={note[:60]}")
        sig = h.get("signals") if isinstance(h.get("signals"), dict) else {}
        if sig.get("hasFreshSummary") or h.get("healthStatus") == "ready_to_collect":
            parts.append("待核收")
        elif sig.get("isStalled") or h.get("healthStatus") == "stalled":
            parts.append("疑似停滞")
        if h.get("pivotRecommended"):
            parts.append(f"建议换思路(连败{h.get('consecutiveErrors', 2)}次)")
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
        tref = f" | task={d['task_id']}" if d.get("task_id") else ""
        items.append(f"- [待拍板 {d['decision_id']}] {d['title'][:90]}{tref}{opt_str}{dstate}")
    for t in health.get("tasks") or []:
        sig = t.get("signals") if isinstance(t.get("signals"), dict) else {}
        hst = t.get("healthStatus")
        if sig.get("hasFreshSummary") or sig.get("isStalled") or sig.get("blockingDeps") or hst in ("ready_to_collect", "stalled", "blocked"):
            kind = "ready_to_collect" if sig.get("hasFreshSummary") else ("stalled" if sig.get("isStalled") else ("blocked" if sig.get("blockingDeps") else hst))
            deps = sig.get("blockingDeps") or t.get("blockingDeps") or t.get("blockedBy") or []
            extra = t.get("readySummaryFile") or (", ".join(deps)) or f"{round((t.get('elapsedMs') or 0) / 60000)}m"
            items.append(f"- [阻塞/{kind}] `{t['taskId']}` {t['title'][:70]} ({extra})")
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


def _derive_memory_query(
    inst: dict[str, Any],
    active_tasks: list[dict[str, Any]],
    pending_decisions: list[dict[str, Any]],
    explicit_query: str = "",
) -> str:
    clean = str(explicit_query or "").strip()
    if clean:
        return clean
    parts: list[str] = []
    for t in active_tasks[:4]:
        title = str(t.get("title") or "").strip()
        if title:
            parts.append(title[:60])
    for d in pending_decisions[:3]:
        title = str(d.get("title") or "").strip()
        if title:
            parts.append(title[:60])
    if not parts:
        kws = [str(k).strip() for k in (inst.get("keywords") or [])[:5] if str(k).strip()]
        if kws:
            parts.extend(kws)
        elif inst.get("scope"):
            parts.append(str(inst["scope"])[:80])
    return " ".join(parts).strip()


def _recall_memory_section(
    conn: sqlite3.Connection,
    *,
    lead_name: str,
    project_id: str,
    query: str,
    budget: int,
    cli: str,
) -> tuple[str, int, int]:
    """Recall relevant memories on demand strictly within `<= min(500, budget)` tokens."""
    eff_cap = min(DEFAULT_MEMORY_TOKEN_BUDGET, max(0, int(budget)))
    if eff_cap < 40 or not query:
        return "", 0, 0
    try:
        has_any = conn.execute("SELECT 1 FROM memories WHERE status = 'active' LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return "", 0, 0
    if has_any is None:
        return "", 0, 0

    header = _SECTION_TITLES["memories"]
    header_tokens = estimate_tokens(header + "\n")
    res = search_memories(
        conn, query, project_id=project_id, lead_name=lead_name,
        limit=5, token_budget=max(32, eff_cap - header_tokens - 10),
    )
    items = [str(item.get("renderedLine") or "").strip() for item in (res.get("items") or []) if item.get("renderedLine")]
    if not items:
        return "", 0, 0
    notice_tpl = f"- …（省略了 {{n}} 条长期记忆，可用 `{cli} memory search --lead {lead_name} --query \"...\"` 查看）"
    text, omitted = _fit_lines_with_notice(header, items, eff_cap, notice_tpl)
    return text, estimate_tokens(text), omitted + int(res.get("omitted") or 0)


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
    query: str = "",
    memory_budget: int = DEFAULT_MEMORY_TOKEN_BUDGET,
) -> dict[str, Any]:
    """Build a strictly token-budgeted recovery context with optional <=500 token memory recall."""
    home_path = resolve_home(home)
    eff_budget = max(120, int(token_budget))
    inst = get_instance(conn, lead_name) or {"name": lead_name, "role": "lead", "scope": "", "key_decisions": []}
    eff_layers = layers if layers is not None else collect_rule_layers(home_path, cwd=cwd, instance=inst)
    if health is not None:
        eff_health = health
    else:
        ev_fn = get_health_evaluator()
        eff_health = ev_fn(conn, home_path, lead_name, emit_stalled_events=False) if callable(ev_fn) else {"tasks": [], "alertCount": 0}

    active_tasks = list_tasks(conn, lead_name, status="active")
    done_tasks = list_tasks(conn, lead_name, status="done")
    pending_decisions = list_decisions(conn, lead_name, status="pending")
    sum_fn = get_recent_summaries_reader()
    summaries = sum_fn(home_path, lead_name, limit=12) if callable(sum_fn) else _fallback_recent_summaries(home_path, lead_name, limit=12)
    health_by_id = {str(t.get("id") or ""): t for t in (eff_health.get("tasks") or [])}

    cli = _cli_base(home_path)
    banner = f"[dev-lead 预算上下文 | 实例={lead_name} | 预算<={eff_budget} tokens]"
    rule_items = _build_rules_items(eff_layers)
    rules_notice_tpl = f"- …（省略了 {{n}} 条规则，可用 `{cli} context build --lead {lead_name} --budget 4000` 或查看规则文件分页查看）"
    l4_items = [it for it in rule_items if it.startswith("- [L4 实例专属] ")]
    l4_need = 0
    if l4_items:
        l4_raw = estimate_tokens(_SECTION_TITLES["rules"] + "\n" + "\n".join(l4_items))
        if len(rule_items) > len(l4_items):
            v_cost = estimate_tokens(rules_notice_tpl.format(n=len(rule_items)))
            l4_need = l4_raw + (v_cost + 4 if v_cost <= (l4_raw + v_cost + 4) // 4 else 16)
        else:
            l4_need = l4_raw + 4
    caps = _scale_section_caps(eff_budget, banner_tokens=estimate_tokens(banner) + 12, min_rules_budget=l4_need)

    section_specs: list[tuple[str, list[str], str]] = [
        ("identity", _build_identity_items(inst, lead_name, session_id, purpose, cli),
         f"- …（省略了 {{n}} 条身份信息，可用 `{cli} instance get --name {lead_name}` 分页查看）"),
        ("rules", rule_items, rules_notice_tpl),
        ("active_tasks", _build_active_task_items(active_tasks, health_by_id),
         f"- …（省略了 {{n}} 条活跃任务，可用 `{cli} task list --lead {lead_name} --status active` 分页查看）"),
        ("decisions_and_blockers", _build_decision_blocker_items(pending_decisions, eff_health),
         f"- …（省略了 {{n}} 条待决定/阻塞项，可用 `{cli} decision list --lead {lead_name} --status pending` 分页查看）"),
        ("recent_conclusions", _build_conclusion_items(inst, done_tasks, summaries),
         f"- …（省略了 {{n}} 条近期结论，可用 `{cli} task list --lead {lead_name} --status done` 分页查看）"),
        ("evidence_index", _build_evidence_items(conn, lead_name, summaries),
         f"- …（省略了 {{n}} 条证据索引，可用 `{cli} events list --lead {lead_name}` / `task receipt` 分页查看）"),
    ]

    sections: dict[str, dict[str, Any]] = {}
    omitted_counts: dict[str, int] = {}
    rendered_parts: list[str] = []

    for sec_key, sec_items, notice_tpl in section_specs:
        cap = caps[sec_key]
        text, omitted = _fit_lines_with_notice(_SECTION_TITLES[sec_key], sec_items, cap, notice_tpl)
        sections[sec_key] = {"budget": cap, "tokens": estimate_tokens(text), "omitted": omitted, "text": text}
        omitted_counts[sec_key] = omitted
        rendered_parts.append(text)

    # On-demand structured memory recall (strictly <= 500 tokens and within remaining total budget).
    used_tokens = estimate_tokens(banner + "\n\n" + "\n\n".join(rendered_parts))
    avail_mem_budget = min(int(memory_budget), DEFAULT_MEMORY_TOKEN_BUDGET, max(0, eff_budget - used_tokens - 8))
    mem_query = _derive_memory_query(inst, active_tasks, pending_decisions, explicit_query=query)
    proj_id = str((eff_layers.get("project") or {}).get("projectId") or "")
    mem_text, mem_tokens, mem_omitted = _recall_memory_section(
        conn, lead_name=lead_name, project_id=proj_id, query=mem_query, budget=avail_mem_budget, cli=cli,
    )
    if mem_text:
        sections["memories"] = {"budget": avail_mem_budget, "tokens": mem_tokens, "omitted": mem_omitted, "text": mem_text}
        omitted_counts["memories"] = mem_omitted
        rendered_parts.append(mem_text)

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


__all__ = ["DEFAULT_SECTION_CAPS", "DEFAULT_TOKEN_BUDGET", "SECTION_ORDER", "build_recovery_context", "estimate_tokens"]
