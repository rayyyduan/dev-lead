#!/usr/bin/env python3
"""Thin Layer 2 lifecycle hook for dev-lead (delegates state/gate/router/watchdog to `core/`).

Pure Python 3.12 stdlib, zero external dependencies.
Security-tiered exception handling:
  - PreInvocation / auxiliary hooks remain Fail-Open.
  - PreToolUse is Fail-Closed on explicit security gate errors (`GateSecurityError` /
    `WorkspaceTrustError`), logs diagnostics on unexpected outer errors, and switches
    unexpected PreToolUse errors to Fail-Closed when `DEV_LEAD_GATE_STRICT=1`.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core import utils as cu  # noqa: E402
import runtime  # noqa: E402

if TYPE_CHECKING:
    import sqlite3
    from plugins.harnesses import HarnessPlugin, NormalizedEvent

DEFAULT_TOKEN_WARN_THRESHOLD = 150_000
DEFAULT_TOKEN_HANDOFF_THRESHOLD = 250_000
DEFAULT_TOKEN_CRITICAL_STEP = 100_000
PRE_TURN_SYNC_MAX_BYTES = 262_144

_HOOK_PLACEHOLDER_SECRETS: frozenset[str] = frozenset({
    "redacted", "placeholder", "changeme", "example", "example_key", "your_token",
    "your_api_key", "your_secret", "required", "optional", "disabled", "undefined", "localhost",
})
_HOOK_DIRECT_SECRET_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END\s+[A-Z0-9 ]*PRIVATE KEY-----|[\s\S]*)")),
    ("api_key", re.compile(r"\bsk-(?:proj-|live-|test-|ant-api\d+-)?[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
)
_HOOK_KV_SECRET_RE = re.compile(
    r"""(?i)(['"]?\b(?:ipc_token|api_key|apikey|api_secret|access_token|refresh_token|secret_key|"""
    r"""client_secret|auth_token|private_token|webhook_secret|password|passwd)\b['"]?\s*[:=]\s*['"]?)"""
    r"""([A-Za-z0-9._~+/=-]{6,})(['"]?)"""
)

# Lazy re-exports from `hooks.messages` to avoid pulling in `plugins.harnesses` on cold/empty invocations.
_LAZY_HM_EXPORTS: frozenset[str] = frozenset({
    "STYLE_CAT_LATEX",
    "STYLE_CAT_PLAIN",
    "STYLE_MINIMAL",
    "DEFAULT_GREETING_LINE",
    "PLAIN_GREETING_LINE",
    "resolve_reply_style",
    "read_instance_header",
    "format_session_title",
    "parse_dev_lead_command_with_role",
})

FALLBACK_RECOVERY_RULES: list[str] = [
    "2. 主对话按上下文噪音与耗时分流：已有结论直接回答，查状态（分支/HEAD/工作区是否干净/代理在线/本地配置）及点状低噪音极轻操作（已知精确路径的 1–2 个小文件速查、输出极短的单条 CLI 如 `git pull`/`sync now`/`plugin doctor`、更新状态或改配置几行）主对话直接做；高噪音读取（跨文件检索/全仓摸底/翻大段日志/看视频/根因深挖）、耗时刷屏操作（构建/全量测试/打包/模拟器操控与录屏）、正式写码与多任务并行（多文件开发/重构/写测试与文档/并发多线）及独立审查与验收复核必须委托子代理，仍走 `reports/<id>.md` + ≤8 行 `reports/<id>.summary.md` 双文件交付并仅回传简报。",
    '3. 同一调查常规追问原因、证据与风险，优先 `send_message` 续问原代理；一旦进入新阶段（如写码/单测完成后转模拟器装包与 UI 录屏验证）、独立新任务、独立复核、原代理不可用或上下文明显偏长，基于已落盘 `reports/<id>.md` 新建干净短代理接力，避免把大量源码与截图堆进同一超长会话。恢复后首次续问前用 `manage_subagents(list)` 确认。派发边界明确的轻量活（查状态/搜代码与日志/按定稿小改/跑构建验证/模拟器回归自测 `qa-*`/代调 CLI 发 MR）显式传 `Model: "flash"`（或常规 `High`），QA 回归严格按「一单（或一端一单）一短代理」拆分，`swarm(action="add")` 必显式指定 `model`；其余深根因、核心业务改码或复杂架构走 `inherit`（拿不准不降档）；每次派发独立定档，不沿用惯性，`[flash]` 代理不承接升级后的深度追问（遇深另起 `inherit`），`inherit` 代理改完若上下文仍轻可直接 `send_message` 顺手收尾（如发 MR）。',
    "4. 主对话只读 ≤8 行简报；派写码/重构子代理必带 `WHERE`（可写文件白名单）与 `DON'T`（明确禁区），写码详报附「改动审查三问」（对外接口与调用方是否已查 / 空值与边界是否覆盖 / 根治还是临时绕过，范围外技术债只记不改），且严禁子代理嵌套拉起常驻后台监听；子代理写 `reports/<id>.md` + ≤8 行 `reports/<id>.summary.md` 并只回简短结论；状态变更立即更新 `state.md`，派发时记录 `agent=<ID>`（降档代理标 `agent=<ID> [flash]`）与可选 `started:YYYY-MM-DD HH:MM`，任务清理时删除；恢复/接管/长时间静默唤醒时先做三方对账（`state.md` ↔ `manage_subagents(list)` ↔ `reports/*.summary.md`）再派新活。",
    "5. 需要用户拍板时严禁在普通解答或异步汇报末尾顺嘴夹带二选一；必须按「一事一条」优先调 MCP `devlead_decision_open`（无 MCP 时回退 `core/cli.py decision create`，可用 `--opt` 且可省 `--decision-id` 自动分 `P#`）落盘拿到真实 `P#` 编号，再在回复中带 `P#` 编号列出选项（没带 `P#` 即视为漏记违规）；收到 `[拍板 ...]` 消息时精准执行并调 `devlead_decision_resolve`（或 `decision resolve`）结单。",
]


def _hm():
    from hooks import messages as hm_mod
    return hm_mod


def _hls():
    from hooks import layer_sync as hls_mod
    return hls_mod


def __getattr__(name: str) -> Any:
    if name == "hm":
        val = _hm()
        globals()["hm"] = val
        return val
    if name == "hls":
        val = _hls()
        globals()["hls"] = val
        return val
    if name in _LAZY_HM_EXPORTS:
        val = getattr(_hm(), name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def load_recovery_rules(skill_path: Path | None = None) -> list[str]:
    return _hm().load_recovery_rules(FALLBACK_RECOVERY_RULES, skill_path=skill_path)


def _has_existing_state(home: Path) -> bool:
    return (home / cu.DB_FILENAME).is_file()


def _is_new_command(user_input: str, scan: dict[str, Any], hs: dict[str, Any]) -> bool:
    step, last_step = scan["latest_user_step"], hs.get("last_handled_user_step")
    pending = hs.get("pending_adopt_cmd_input")
    if pending and step >= 0 and (pending.strip() in scan["latest_user_text"] or user_input == pending):
        hs["last_handled_user_step"], hs["pending_adopt_cmd_input"], last_step = step, "", step
    if last_step is None:
        return True
    return (step > int(last_step)) if step >= 0 else (user_input != hs.get("last_handled_cmd_input"))


def _resolve_binding(conn: sqlite3.Connection, home: Path, ev: NormalizedEvent) -> dict[str, Any] | None:
    if (binding := core.get_session_binding(conn, ev.session_id, harness=ev.harness)) is not None:
        return binding
    if ev.artifact_dir:
        bf = Path(ev.artifact_dir) / "scratch" / ".dev-lead"
        if bf.is_file():
            raw = bf.read_text(encoding="utf-8", errors="ignore").strip()
            if cu.is_valid_instance_name(raw) and core.get_instance(conn, raw) is not None:
                return core.bind_session(conn, home, ev.session_id, raw, harness=ev.harness)
    return None


def _ready_sigs(health: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(
        f"{t['readySummaryFile']}@{t.get('readySummaryMtimeMs') or 0}"
        for t in (health.get("tasks") or [])
        if t.get("healthStatus") == "ready_to_collect" and t.get("readySummaryFile")
    ))


def _is_rename_confirmed(
    conn: sqlite3.Connection, home: Path, ev: NormalizedEvent, lead: str, title: str, binding: dict[str, Any] | None,
) -> bool:
    """Confirm rename ONLY via explicit DB `renamed_for` or real session title state sync."""
    if binding and binding.get("renamed_for") == lead:
        return True
    if ev.session_title and ev.session_title == title:
        core.mark_session_renamed(conn, home, ev.session_id, lead, harness=ev.harness)
        return True
    return False


def _drain_inbox_msg(
    conn: sqlite3.Connection, home: Path, lead: str, session_id: str = "", harness: str = "",
) -> str | None:
    claimed_deliveries = core.claim_deliveries(conn, home, lead, claimed_by=session_id or "hook")
    legacy_items = core.drain_inbox(conn, home, lead, exclude_delivery_backed=True)
    combined: list[dict[str, Any]] = [
        {
            "id": d["delivery_id"], "source": "panel", "sender": "",
            "title": d.get("title") or "", "message": d.get("message") or "",
            "decision_id": d.get("decision_id") or "", "task_id": "", "ext_ref": "", "depends_on": [],
            "meta": {"deliveryId": d["delivery_id"], "attempt": d.get("attempt_count", 1)},
            "createdAt": cu.ms_to_iso(int(d["created_at_ms"])),
        }
        for d in claimed_deliveries
    ]
    combined.extend(legacy_items)
    parts: list[str] = []
    if combined:
        core.append_event(
            conn, home, lead, "inbox_delivered",
            {"count": len(combined), "ids": [i["id"] for i in combined], "deliveryIds": [d["delivery_id"] for d in claimed_deliveries]},
            bump=False,
        )
        parts.append(_hm().format_inbox_message(lead, combined))
    from hooks.mc_passive_drain import drain_pending_mc_deliveries_text
    if mc_msg := drain_pending_mc_deliveries_text(conn, home, lead, session_id=session_id, harness=harness):
        parts.append(mc_msg)
    return "\n\n".join(parts) if parts else None


def _check_handoff(
    conn: sqlite3.Connection, home: Path, plugin: HarnessPlugin, ev: NormalizedEvent, lead: str, hs: dict[str, Any],
) -> dict[str, Any] | None:
    owner = (core.get_owner(conn, lead) or {}).get("owner_session", "")
    if not owner or owner == ev.session_id:
        return None
    if hs.get("handed_off_notified"):
        return plugin.format_pre_invocation_output([], raw_event_name=ev.raw_event_name, event_kind=ev.kind)
    hs["handed_off_notified"] = True
    core.bind_session(conn, home, ev.session_id, lead, harness=ev.harness, hook_state=hs)
    msg = f"[dev-lead 已交接] 大管家实例 `{lead}` 已由新会话（{owner[:8]}）接管。当前窗口已锁定，请简短告知用户并停止操作。"
    return plugin.format_pre_invocation_output([msg], raw_event_name=ev.raw_event_name, event_kind=ev.kind)


def _run_compact(
    conn: sqlite3.Connection, home: Path, plugin: HarnessPlugin, ev: NormalizedEvent,
    lead: str, binding: dict[str, Any], hs: dict[str, Any], scan: dict[str, Any], *,
    manual_bind: bool, pending_boundary_consume: bool = False,
) -> str:
    hm, hls = _hm(), _hls()
    health, inst = runtime.evaluate_instance_health(conn, home, lead, emit_stalled_events=True), (core.get_instance(conn, lead) or {})
    prefs_path, prefs_text, prefs_hash = hm.ensure_prefs(home)
    layers = core.collect_rule_layers(
        home, cwd=ev.cwd, instance=inst, prefs_path=prefs_path, prefs_text=prefs_text, prefs_hash=prefs_hash,
    )
    style = hm.resolve_reply_style(prefs_text, local_text=layers["local"]["text"], supports_katex=ev.supports_katex)
    title = hm.format_session_title(lead, inst.get("header", ""), style=style)
    confirmed = _is_rename_confirmed(conn, home, ev, lead, title, binding)
    needs_rename = manual_bind and (not confirmed) and (hs.get("rename_prompted_for") != lead)
    hs.update({
        "initialized_lead": lead, "handed_off_notified": False,
        "last_checkpoint_step": scan["max_checkpoint_step"],
        **hls.snapshot_layer_hashes(layers),
        "notified_ready_summaries": _ready_sigs(health),
        "pending_compact_boundary_consume": bool(pending_boundary_consume),
    })
    if needs_rename:
        hs["rename_prompted_for"] = lead
    core.bind_session(conn, home, ev.session_id, lead, harness=ev.harness, hook_state=hs)
    core.append_event(conn, home, lead, "compact_recovered", {"sessionId": ev.session_id, "harness": ev.harness}, bump=False)
    return hm.build_recovery_message(
        conn, home, plugin, ev, lead, reason="compact", created=False, health=health,
        needs_rename=needs_rename, prefs_path=prefs_path, prefs_text=prefs_text,
        recovery_rules=load_recovery_rules(), layers=layers,
    )


def _notify_turn_guard_reset(
    home: Path,
    lead: str,
    session_id: str,
    *,
    turn_key: str = "",
    turn_tracker: Any = None,
) -> None:
    """Fail-Open per-turn budget reset (in-process tracker or short-timeout UDS RPC)."""
    if not lead or not session_id:
        return
    try:
        if turn_tracker is not None:
            turn_tracker.reset_turn(lead, session_id, turn_key)
            return
        from plugins.extensions.recall.turn_guard import _DEFAULT_TRACKER
        _DEFAULT_TRACKER.reset_turn(lead, session_id, turn_key)
        sock_path = home / "dev-lead.sock"
        if sock_path.exists():
            from runtime.service import send_service_request
            send_service_request(
                home,
                {"op": "turn_guard_reset", "lead_name": lead, "session_id": session_id, "turn_key": turn_key},
                timeout=0.05,
            )
    except Exception:
        pass


def _sanitize_injected_context(text: str) -> str:
    """Defense-in-depth secret redaction for Hook-injected recall pointers and candidate hints."""
    sanitized = str(text or "")
    if not sanitized:
        return ""
    try:
        from core.memory_guard import redact_sensitive_text
        sanitized = redact_sensitive_text(sanitized)
    except Exception:
        pass
    for label, pattern in _HOOK_DIRECT_SECRET_RES:
        sanitized = pattern.sub(f"[REDACTED:{label}]", sanitized)

    def _mask_kv(match: re.Match[str]) -> str:
        val = (match.group(2) or "").strip().rstrip(".,;:").lower()
        if not val or val in _HOOK_PLACEHOLDER_SECRETS or len(set(val)) <= 1:
            return match.group(0)
        return f"{match.group(1)}[REDACTED:secret]{match.group(3)}"

    return _HOOK_KV_SECRET_RE.sub(_mask_kv, sanitized)


def _is_message_center_injected(text: str) -> bool:
    if not text:
        return False
    return ("[from=" in text and "requestId:" in text) or ("Message Center 通信" in text)


def _run_pre_turn_recall_and_guards(
    conn: sqlite3.Connection,
    home: Path,
    ev: NormalizedEvent,
    lead: str,
    scan: dict[str, Any],
    msgs: list[str],
    *,
    is_cmd: bool = False,
    turn_tracker: Any = None,
) -> None:
    """Bounded <=15ms transcript sync, <=400-token recall pointers, turn reset, and correction hints (100% Fail-Open)."""
    step = scan.get("latest_user_step", -1)
    turn_key = f"step:{step}" if isinstance(step, int) and step >= 0 else ""
    _notify_turn_guard_reset(home, lead, ev.session_id, turn_key=turn_key, turn_tracker=turn_tracker)

    if ev.transcript_path:
        try:
            from plugins.extensions.recall.transcript_search import sync_transcript_file
            sync_transcript_file(
                conn,
                harness=ev.harness,
                session_id=ev.session_id,
                file_path=ev.transcript_path,
                lead_name=lead,
                max_bytes=PRE_TURN_SYNC_MAX_BYTES,
                time_budget_ms=15,
            )
        except Exception:
            pass

    query_text = (ev.user_input or str(scan.get("latest_user_text") or "")).strip()
    if not query_text or is_cmd:
        return

    try:
        from plugins.extensions.recall.transcript_search import POINTER_TOKEN_BUDGET, precheck_recall
        recall = precheck_recall(
            conn,
            query_text,
            current_session_id=ev.session_id,
            lead_name=lead,
            token_budget=POINTER_TOKEN_BUDGET,
            exclude_current=True,
        )
        rendered = _sanitize_injected_context(str(recall.get("rendered") or "").strip())
        if recall.get("triggered") and rendered:
            msgs.append(rendered)
    except Exception:
        pass

    if not _is_message_center_injected(query_text):
        try:
            from core.memory_guard import detect_memory_candidates
            candidates = detect_memory_candidates(
                query_text,
                lead_name=lead,
                source_ref=f"session:{ev.session_id}",
                max_candidates=1,
            )
            if candidates:
                cand = candidates[0]
                raw_title = str(cand.get("title") or "")
                safe_title = _sanitize_injected_context(raw_title)
                if safe_title and safe_title == raw_title:
                    hint_line = f"[dev-lead 记忆候选] {lead}·{cand['kind']}: 「{safe_title}」 (source_ref: session:{ev.session_id})"
                    msgs.append(_sanitize_injected_context(hint_line))
        except Exception:
            pass


def _handle_pre_tool(
    plugin: HarnessPlugin,
    ev: NormalizedEvent,
    home: Path,
    *,
    conn: sqlite3.Connection | None = None,
    turn_tracker: Any = None,
    turn_guard_mode: str | None = None,
) -> dict[str, Any]:
    if not ev.session_id or not _has_existing_state(home):
        return {}
    if ev.artifact_dir:
        if conn is not None:
            _resolve_binding(conn, home, ev)
        else:
            c = core.open_db(home)
            try:
                _resolve_binding(c, home, ev)
            finally:
                c.close()
    res = core.evaluate_pre_tool_use(
        home,
        ev.session_id,
        ev.harness,
        ev.tool_name,
        ev.tool_input,
        conn=conn,
        cwd=ev.cwd,
        turn_tracker=turn_tracker,
        turn_guard_mode=turn_guard_mode,
    )
    if res.get("decision") == "DENY":
        try:
            if conn is not None:
                core.append_event(
                    conn, home, str(res.get("lead_name") or "_global"), "pre_tool_denied",
                    {"rule": res.get("rule"), "tool": ev.tool_name, "sessionId": ev.session_id, "harness": ev.harness},
                    bump=False,
                )
            else:
                c = core.open_db(home)
                try:
                    core.append_event(
                        c, home, str(res.get("lead_name") or "_global"), "pre_tool_denied",
                        {"rule": res.get("rule"), "tool": ev.tool_name, "sessionId": ev.session_id, "harness": ev.harness},
                        bump=False,
                    )
                finally:
                    c.close()
        except Exception:
            pass
        return plugin.format_pre_tool_use_output("DENY", str(res.get("reason") or ""))
    return plugin.format_pre_tool_use_output("ALLOW", "")


def _handle_post_compact(plugin: HarnessPlugin, ev: NormalizedEvent, home: Path) -> dict[str, Any]:
    if not ev.session_id or not _has_existing_state(home):
        return {}
    conn = core.open_db(home)
    try:
        if not (binding := _resolve_binding(conn, home, ev)):
            return {}
        lead, hs = binding["lead_name"], dict(binding["hook_state"])
        scan = plugin.scan_transcript(ev.transcript_path, hs)
        if (handoff_out := _check_handoff(conn, home, plugin, ev, lead, hs)) is not None:
            return handoff_out
        prev_cp = int(hs.get("last_checkpoint_step", -1))
        msg = _run_compact(
            conn, home, plugin, ev, lead, binding, hs, scan,
            manual_bind=(hs.get("initialized_lead") != lead),
            pending_boundary_consume=(scan["max_checkpoint_step"] <= prev_cp),
        )
        return plugin.format_pre_invocation_output([msg], raw_event_name=ev.raw_event_name, event_kind=ev.kind)
    finally:
        conn.close()


def _handle_pre_turn(
    plugin: HarnessPlugin,
    ev: NormalizedEvent,
    home: Path,
    *,
    turn_tracker: Any = None,
) -> dict[str, Any]:
    hm, hls = _hm(), _hls()
    empty_out = plugin.format_pre_invocation_output([], raw_event_name=ev.raw_event_name, event_kind=ev.kind)
    if ev.invocation_num != 0 or not ev.session_id:
        return empty_out
    if not _has_existing_state(home) and not hm.parse_dev_lead_command_with_role(ev.user_input)[0]:
        return empty_out
    conn = core.open_db(home)
    try:
        names = {i["name"] for i in core.list_instances(conn)}
        binding = _resolve_binding(conn, home, ev)
        bound = binding["lead_name"] if binding else ""
        is_cmd, req_name, req_role = hm.parse_dev_lead_command_with_role(ev.user_input, names)
        if not bound and not is_cmd:
            return empty_out
        hs = dict(binding["hook_state"]) if binding else {}
        orig_hs = json.dumps(hs, sort_keys=True, ensure_ascii=False)
        prev_user_step = int(hs.get("seen_user_step", -1))
        scan = plugin.scan_transcript(ev.transcript_path, hs)
        has_new_user_input = (
            (not plugin.reuses_stale_user_input)
            or (prev_user_step < 0)
            or (scan["latest_user_step"] > prev_user_step)
        )
        is_fresh = is_cmd and (_is_new_command(ev.user_input, scan, hs) if plugin.reuses_stale_user_input else True)
        msgs, notices = [], []

        if is_fresh:
            hs.update({"last_handled_user_step": scan["latest_user_step"], "last_handled_cmd_input": ev.user_input, "pending_adopt_cmd_input": ev.user_input if scan["latest_user_step"] < 0 else ""})
            target = req_name or (bound if bound and core.get_instance(conn, bound) else None)
            if not target:
                return plugin.format_pre_invocation_output([hm.build_picker_message(conn, home, ev)], raw_event_name=ev.raw_event_name, event_kind=ev.kind)
            prefs_path, prefs_text, prefs_hash = hm.ensure_prefs(home)
            local_doc = core.load_local_rules(home)
            style = hm.resolve_reply_style(prefs_text, local_text=local_doc["text"], supports_katex=ev.supports_katex)
            existing = core.get_instance(conn, target)
            created = existing is None
            if created:
                hdr = hm.DEFAULT_GREETING_LINE if style == hm.STYLE_CAT_LATEX else (hm.PLAIN_GREETING_LINE if style == hm.STYLE_CAT_PLAIN else "")
                role = req_role or cu.ROLE_LEAD
                scope = "全局总管（按注册表路由跨端大需求、监控各领域大管家健康度并统一收口）" if role == cu.ROLE_META else ""
                existing = core.upsert_instance(conn, home, target, role=role, scope=scope, repos=[ev.cwd] if ev.cwd else [], header=hdr, workspace=ev.cwd)
            elif req_role and existing["role"] != req_role:
                existing = core.upsert_instance(conn, home, target, role=req_role)
            core.claim_owner(conn, home, target, ev.session_id, harness=ev.harness, cwd=ev.cwd, bind=False)
            reason = "create" if created else ("reattach" if target == bound else "takeover")
            title = hm.format_session_title(target, existing.get("header", ""), style=style)
            already_confirmed = bool(binding and binding.get("renamed_for") == target)
            title_synced = (not already_confirmed) and bool(ev.session_title and ev.session_title == title)
            needs_rename = not (already_confirmed or title_synced)
            health = runtime.evaluate_instance_health(conn, home, target, emit_stalled_events=True)
            layers = core.collect_rule_layers(
                home, cwd=ev.cwd, instance=existing, prefs_path=prefs_path, prefs_text=prefs_text, prefs_hash=prefs_hash,
            )
            hs.update({
                "initialized_lead": target, "last_checkpoint_step": scan["max_checkpoint_step"],
                **hls.snapshot_layer_hashes(layers), "handed_off_notified": False,
                "notified_ready_summaries": _ready_sigs(health), "pending_compact_boundary_consume": False,
            })
            if needs_rename:
                hs["rename_prompted_for"] = target
            core.bind_session(conn, home, ev.session_id, target, harness=ev.harness, hook_state=hs)
            if title_synced:
                core.mark_session_renamed(conn, home, ev.session_id, target, harness=ev.harness)
            core.append_event(conn, home, target, f"instance_{reason}", {"sessionId": ev.session_id, "harness": ev.harness, "cwd": ev.cwd}, bump=False)
            _notify_turn_guard_reset(
                home, target, ev.session_id,
                turn_key=f"step:{scan['latest_user_step']}" if scan["latest_user_step"] >= 0 else "",
                turn_tracker=turn_tracker,
            )
            msgs.append(hm.build_recovery_message(
                conn, home, plugin, ev, target, reason=reason, created=created, health=health,
                needs_rename=needs_rename, prefs_path=prefs_path, prefs_text=prefs_text,
                recovery_rules=load_recovery_rules(), layers=layers,
            ))
            if inb := _drain_inbox_msg(conn, home, target, session_id=ev.session_id, harness=ev.harness):
                msgs.append(inb)
            return plugin.format_pre_invocation_output(msgs, raw_event_name=ev.raw_event_name, event_kind=ev.kind)

        if not bound:
            return empty_out
        if (handoff_out := _check_handoff(conn, home, plugin, ev, bound, hs)) is not None:
            return handoff_out
        prefs_path, prefs_text, prefs_hash = hm.ensure_prefs(home)
        inst = core.get_instance(conn, bound) or {}
        layers = core.collect_rule_layers(
            home, cwd=ev.cwd, instance=inst, prefs_path=prefs_path, prefs_text=prefs_text, prefs_hash=prefs_hash,
        )
        style = hm.resolve_reply_style(prefs_text, local_text=layers["local"]["text"], supports_katex=ev.supports_katex)
        title = hm.format_session_title(bound, inst.get("header", ""), style=style)
        confirmed = _is_rename_confirmed(conn, home, ev, bound, title, binding)
        manual_bind, compacted = hs.get("initialized_lead") != bound, scan["max_checkpoint_step"] > int(hs.get("last_checkpoint_step", -1))
        if hs.get("pending_compact_boundary_consume"):
            hs["pending_compact_boundary_consume"] = False
            if compacted:
                hs["last_checkpoint_step"] = scan["max_checkpoint_step"]
                compacted = False
        health = runtime.evaluate_instance_health(conn, home, bound, emit_stalled_events=True)

        if manual_bind and not compacted:
            hs.update({
                "initialized_lead": bound, "handed_off_notified": False,
                "last_checkpoint_step": scan["max_checkpoint_step"],
                **hls.snapshot_layer_hashes(layers), "notified_ready_summaries": _ready_sigs(health),
            })
            if not confirmed and hs.get("rename_prompted_for") != bound:
                hs["rename_prompted_for"] = bound
                msgs.append(f"[dev-lead 会话名牌 | 实例={bound} | 会话={ev.session_id[:8]}]\n" + plugin.format_rename_hint(title, session_id=ev.session_id, confirm_cmd=hm.build_rename_confirm_cmd(home, bound, ev)))
            if has_new_user_input:
                _run_pre_turn_recall_and_guards(
                    conn, home, ev, bound, scan, msgs, is_cmd=is_cmd, turn_tracker=turn_tracker,
                )
            if inb := _drain_inbox_msg(conn, home, bound, session_id=ev.session_id, harness=ev.harness):
                msgs.append(inb)
            core.bind_session(conn, home, ev.session_id, bound, harness=ev.harness, hook_state=hs)
            return plugin.format_pre_invocation_output(msgs, raw_event_name=ev.raw_event_name, event_kind=ev.kind)

        if compacted:
            msgs.append(_run_compact(conn, home, plugin, ev, bound, binding, hs, scan, manual_bind=manual_bind))
        else:
            msgs.extend(hls.diff_layer_updates(layers, hs))
            if has_new_user_input:
                prev, cur_sigs = set(hs.get("notified_ready_summaries") or []), _ready_sigs(health)
                newly = [t for t in health["tasks"] if t["healthStatus"] == "ready_to_collect" and f"{t['readySummaryFile']}@{t.get('readySummaryMtimeMs') or 0}" not in prev]
                hs["notified_ready_summaries"] = cur_sigs
                if newly:
                    parts = "、".join(f"`{t['taskId']}` -> `{t['readySummaryFile']}`" for t in newly)
                    msgs.append(f"[dev-lead 任务结果待验收 | 实例={bound}] 在途任务简报刚刚落盘：{parts}。请只读 ≤8 行简报核收并通过 `core/cli.py task` 更新状态。")
                try:
                    from runtime.plugins.store_state import query_ui_state_by_slot
                    alert_rows = [
                        r for r in query_ui_state_by_slot(conn, only_enabled=True)
                        if str(r.get("severity") or "").lower() in ("warn", "danger", "high")
                    ]
                    prev_alerts = set(hs.get("notified_plugin_alerts") or [])
                    cur_alert_sigs = [f"{r['plugin_id']}:{r['slot_id']}:{r['card_id']}@{r['updated_at_ms']}" for r in alert_rows]
                    hs["notified_plugin_alerts"] = cur_alert_sigs
                    fresh_alerts = [
                        r for r, sig in zip(alert_rows, cur_alert_sigs) if sig not in prev_alerts
                    ]
                    if fresh_alerts:
                        items_txt = "；".join(f"[{r['title']}] {r['fallback_text']}"[:220] for r in fresh_alerts[:3])
                        msgs.append(f"[dev-lead 插件巡检提醒 | 实例={bound}] {items_txt}"[:780])
                except Exception:
                    pass
        if has_new_user_input:
            _run_pre_turn_recall_and_guards(
                conn, home, ev, bound, scan, msgs, is_cmd=is_cmd, turn_tracker=turn_tracker,
            )
        if inb := _drain_inbox_msg(conn, home, bound, session_id=ev.session_id, harness=ev.harness):
            msgs.append(inb)
        _append_token_watermark_alerts(
            bound=bound,
            latest_tokens=int(scan.get("latest_context_tokens") or 0),
            max_checkpoint_step=int(scan.get("max_checkpoint_step", -1)),
            compacted=compacted,
            hs=hs,
            supports_user_markdown=ev.supports_user_markdown,
            msgs=msgs,
            notices=notices,
        )
        if json.dumps(hs, sort_keys=True, ensure_ascii=False) != orig_hs:
            core.bind_session(conn, home, ev.session_id, bound, harness=ev.harness, hook_state=hs)
        return plugin.format_pre_invocation_output(msgs, notices, raw_event_name=ev.raw_event_name, event_kind=ev.kind)
    finally:
        conn.close()


def _append_token_watermark_alerts(
    *,
    bound: str,
    latest_tokens: int,
    max_checkpoint_step: int,
    compacted: bool,
    hs: dict[str, Any],
    supports_user_markdown: bool,
    msgs: list[str],
    notices: list[str],
) -> None:
    """Tiered context-size alerts: gentle notice at 150k, user+model handoff prompt at 250k and every +100k."""
    if compacted:
        return
    raw_th = os.environ.get("DEV_LEAD_TOKEN_WARN", "").strip()
    th = int(raw_th) if raw_th.isdigit() else DEFAULT_TOKEN_WARN_THRESHOLD
    if th <= 0 or latest_tokens < th:
        return

    raw_ho = os.environ.get("DEV_LEAD_TOKEN_HANDOFF", "").strip()
    if raw_ho.isdigit():
        handoff_th = int(raw_ho)
    else:
        handoff_th = max(DEFAULT_TOKEN_HANDOFF_THRESHOLD, th + DEFAULT_TOKEN_CRITICAL_STEP)

    if handoff_th > 0 and latest_tokens >= max(handoff_th, th):
        base_ho = max(handoff_th, th)
        tier = 2 + (latest_tokens - base_ho) // DEFAULT_TOKEN_CRITICAL_STEP
    else:
        tier = 1

    if hs.get("warned_checkpoint_step") == max_checkpoint_step:
        prev_tier = int(hs.get("warned_token_tier") or 1)
    else:
        prev_tier = 0
    if tier <= prev_tier:
        return

    hs["warned_checkpoint_step"] = max_checkpoint_step
    hs["warned_token_tier"] = tier
    k = latest_tokens // 1000
    if tier == 1:
        notices.append(
            f"> 💡 `[{bound}]` 当前上下文约 **{k}k tokens**，建议发一句 `/compact` 轻装上阵（大管家状态与前缀会自动恢复）。"
            if supports_user_markdown
            else f"[dev-lead 上下文提醒 | 实例={bound}] 当前上下文约 {k}k tokens，建议提示用户执行 `/compact`。"
        )
        return

    if supports_user_markdown:
        notices.append(
            f"> ⚠️ `[{bound}]` 当前上下文已达 **{k}k tokens**（暂停易触发缓存过期全价重算），建议立即 `/compact` 或换新窗接管。"
        )
        msgs.append(
            f"[dev-lead 上下文高水位 | 实例={bound}] 当前上下文已达 {k}k tokens（超 200k 长上下文线且暂停易触发缓存过期全价重算），"
            '请在本轮收尾后主动提示用户执行 `/compact` 或调用 `devlead_sessions(action="handoff")` 换新窗接管，不要继续在当前长会话里堆新任务。'
        )
    else:
        notices.append(
            f"[dev-lead 上下文提醒 | 实例={bound}] 当前上下文已达 {k}k tokens（超 200k 长上下文线且暂停易触发缓存过期全价重算），"
            '请在本轮收尾后主动提示用户执行 `/compact` 或调用 `devlead_sessions(action="handoff")` 换新窗接管。'
        )


def _is_pre_tool_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    for key in ("hookEventName", "hook_event_name", "event", "eventName"):
        val = str(payload.get(key) or "").strip().lower().replace("_", "").replace("-", "")
        if val in ("pretooluse", "pretool"):
            return True
    return False


def _is_security_block_exception(exc: BaseException) -> bool:
    return type(exc).__name__ in ("GateSecurityError", "WorkspaceTrustError")


def prewarm() -> None:
    """Pre-import Layer 2 harness plugins and register harness/recall/sync providers with `core/`."""
    from plugins.extensions import register_all_extensions

    register_all_extensions()


def _format_pre_tool_deny_fallback(reason: str, payload: Any = None, harness: str | None = None) -> dict[str, Any]:
    try:
        from plugins.harnesses import detect_plugin

        plugin = detect_plugin(payload if isinstance(payload, dict) else None, cli_hint=harness)
        return plugin.format_pre_tool_use_output("DENY", reason)
    except Exception:
        return {"decision": "deny", "permission": "deny", "continue": False, "reason": reason}


def process_hook_payload(
    payload: dict[str, Any],
    home: Path | None = None,
    harness: str | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    turn_tracker: Any = None,
    turn_guard_mode: str | None = None,
) -> dict[str, Any]:
    from plugins.harnesses import detect_plugin

    resolved_home = cu.resolve_home(home)
    plugin = detect_plugin(payload, cli_hint=harness, home=resolved_home)
    ev = plugin.parse_event(payload)
    if ev.kind == "pre_tool":
        return _handle_pre_tool(
            plugin, ev, resolved_home, conn=conn, turn_tracker=turn_tracker, turn_guard_mode=turn_guard_mode,
        )
    if ev.kind == "post_compact":
        return _handle_post_compact(plugin, ev, resolved_home)
    if ev.kind == "pre_turn":
        return _handle_pre_turn(plugin, ev, resolved_home, turn_tracker=turn_tracker)
    return {}


def parse_cli_args(argv: list[str] | None = None) -> str | None:
    args, explicit, i = (sys.argv[1:] if argv is None else list(argv)), None, 0
    while i < len(args):
        if args[i] == "--harness":
            if i + 1 >= len(args):
                raise ValueError("Missing value for --harness")
            explicit, i = args[i + 1].strip(), i + 2
        elif args[i].startswith("--harness="):
            explicit, i = args[i].split("=", 1)[1].strip(), i + 1
        else:
            i += 1
    return explicit or None


def main(argv: list[str] | None = None) -> int:
    cu.configure_utf8_stdio()
    explicit: str | None = None
    payload: Any = None
    try:
        explicit = parse_cli_args(argv)
        raw = sys.stdin.read()
        if not raw.strip():
            print("{}")
            return 0
        payload = json.loads(raw)
        out = process_hook_payload(payload, harness=explicit) if isinstance(payload, dict) else {}
        print(json.dumps(out, ensure_ascii=False))
    except Exception as exc:
        if _is_pre_tool_payload(payload):
            print(f"[dev-lead-hook] PreToolUse error: {type(exc).__name__}: {exc}", file=sys.stderr)
            if _is_security_block_exception(exc):
                deny_out = _format_pre_tool_deny_fallback(str(exc), payload=payload, harness=explicit)
                print(json.dumps(deny_out, ensure_ascii=False))
                return 0
            if os.environ.get("DEV_LEAD_GATE_STRICT", "").strip() == "1":
                deny_reason = f"PreToolUse 安全检查异常（DEV_LEAD_GATE_STRICT=1 严格模式已拦截）：{exc}"
                deny_out = _format_pre_tool_deny_fallback(deny_reason, payload=payload, harness=explicit)
                print(json.dumps(deny_out, ensure_ascii=False))
                return 0
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
