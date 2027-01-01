"""Pure presentation, style presets, and prompt-injection message builders for dev-lead hooks.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import core
from core import utils as cu
import runtime
from hooks import layer_sync as hls
from plugins.harnesses import HarnessPlugin, NormalizedEvent

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "core" / "cli.py"

_ASCII_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_CMD_START_RE = re.compile(r"^(?:/compact\s+)?/dev-lead(?=$|\s)", re.IGNORECASE)
_EXPLICIT_NAME_RE = re.compile(r"^(?:(?:-n|--name)\s+|name[=:])(\S+)")
_ROLE_FLAG_RE = re.compile(r"(?:^|\s)--role(?:=|\s+)(lead|meta)(?=\s|$)", re.IGNORECASE)

STYLE_CAT_LATEX = "cat-latex"
STYLE_CAT_PLAIN = "cat-plain"
STYLE_MINIMAL = "minimal"
VALID_STYLES = frozenset({STYLE_CAT_LATEX, STYLE_CAT_PLAIN, STYLE_MINIMAL})

TIME_DIVIDER_TEMPLATE = (
    r"$$\color{#5e5648}{\text{─}}\;"
    r"\color{#c8b89d}{\texttt{MM-DD HH:MM}}\;"
    r"\color{#5e5648}{\text{─}}$$"
)
PLAIN_TIME_DIVIDER_TEMPLATE = "--- `MM-DD HH:MM` ---"
DEFAULT_GREETING_LINE = r"> 🐱：$\color{#c8b89d}{\text{<随口猫语>}}$"
PLAIN_GREETING_LINE = "> 🐱：<随口猫语>"

COMM_PROTOCOL_RULES: tuple[str, ...] = (
    '仅带 "owner":true 为老板；有 reply_token 时用 comm reply 回复，无则默认静默。',
    'comm reply --message-id <message_id> --reply-token <reply_token> "正文"',
    'comm history --chat-id <chat_id>',
    'comm send --chat-id <chat_id> "正文"',
)

_STYLE_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:回复风格|reply_style)\s*[:：]\s*`?([A-Za-z0-9_-]+)`?",
    re.MULTILINE | re.IGNORECASE,
)
_KATEX_COLOR_RE = re.compile(
    r"\$\$?\\color\{[^}]+\}\{(?:\\(?:footnotesize|small|normalsize)\s*)?\\text\{([^}]*)\}\}\$\$?"
)
_FOOTNOTESIZE_RE = re.compile(r"\\footnotesize(?![A-Za-z])[ \t]*")
_RECOVERY_BLOCK_RE = re.compile(
    r"<!--\s*dev-lead:recovery-rules:start\s*-->(.*?)<!--\s*dev-lead:recovery-rules:end\s*-->",
    re.DOTALL,
)
_EMOJI_SINGLE = (
    r"(?:[\U0001F300-\U0001FAFF\U0001F004\U0001F0CF\U0001F170-\U0001F251"
    r"\u2600-\u27BF\u231A-\u231B\u2328\u23CF\u23E9-\u23F3\u23F8-\u23FA"
    r"\u2B05-\u2B07\u2B1B-\u2B1C\u2B50\u2B55]"
    r"[\uFE0E\uFE0F]?[\U0001F3FB-\U0001F3FF]?)"
)
_EMOJI_RE = re.compile(
    rf"(?:[\U0001F1E6-\U0001F1FF]{{2}}|[#*0-9]\uFE0F?\u20E3|{_EMOJI_SINGLE}(?:\u200D{_EMOJI_SINGLE})*)"
)

DEFAULT_PREFERENCES_TEMPLATE = (
    "# Dev Lead 全局偏好与红线\n\n"
    "> 跨机器、跨项目共享（支持云同步）；随时可直接编辑，修改后各活跃大管家下一轮自动同步。\n"
    "> 分层约定：本机受保护设备 UDID / 本地路径 / 本机覆写放 `local.md`（永不云同步）；"
    "项目规范放仓库根目录 `.dev-lead.md`（共享）与 `.dev-lead.local.md`（个人，已 gitignore）；"
    "单管家专属角色与规则通过 `python3 core/cli.py instance upsert --name <lead> --rules ...` 管理。\n\n"
    "## 沟通与工作风格\n"
    "- 回复风格：cat-latex（可选 `cat-plain` 纯 Markdown 无 LaTeX / `minimal` 无猫语极简风）\n"
    "- 用产品和用户视角的简明人话汇报，不贴大段代码，不造黑话。\n"
    "- 常识性工程决策直接拍板，仅在产品/架构分叉处给 2–3 个选项与推荐。\n"
    "- 常规进度静默，出现异常、需要拍板或完成交付时一次性汇报。\n\n"
    "## 通用红线\n"
    "- 严禁未经同意触碰受保护测试机与真机（具体本机设备名单建议写在 `local.md`）。\n"
    "- 严禁虚报运行态验证；涉及界面/交互改动必须有真实运行证据。\n"
)


def resolve_reply_style(
    prefs_text: str = "",
    *,
    local_text: str = "",
    supports_katex: bool = True,
) -> str:
    env_style = os.environ.get("DEV_LEAD_STYLE", "").strip().lower()
    if env_style in VALID_STYLES:
        return env_style
    cand = ""
    for text in (local_text or "", prefs_text or ""):
        match = _STYLE_LINE_RE.search(text)
        if match:
            token = match.group(1).strip().lower()
            if token in VALID_STYLES:
                cand = token
                break
    style = cand if cand in VALID_STYLES else STYLE_CAT_LATEX
    if not supports_katex and style == STYLE_CAT_LATEX:
        return STYLE_CAT_PLAIN
    return style


def _strip_footnotesize(text: str) -> str:
    return _FOOTNOTESIZE_RE.sub("", text) if r"\footnotesize" in text else text


def read_instance_header(header_text: str, style: str = STYLE_CAT_LATEX) -> str:
    raw = _strip_footnotesize((header_text or "").strip().replace(r"\`", "`"))
    if raw:
        if raw == DEFAULT_GREETING_LINE and style != STYLE_CAT_LATEX:
            return PLAIN_GREETING_LINE if style == STYLE_CAT_PLAIN else ""
        if raw == PLAIN_GREETING_LINE and style != STYLE_CAT_PLAIN:
            return DEFAULT_GREETING_LINE if style == STYLE_CAT_LATEX else ""
        if style != STYLE_CAT_LATEX and r"\color{" in raw:
            return _KATEX_COLOR_RE.sub(r"\1", raw)
        return raw
    if style == STYLE_CAT_PLAIN:
        return PLAIN_GREETING_LINE
    if style == STYLE_MINIMAL:
        return ""
    return DEFAULT_GREETING_LINE


def format_session_title(lead_name: str, header_text: str = "", style: str = STYLE_CAT_LATEX) -> str:
    name = (lead_name or "").strip()
    raw = _strip_footnotesize((header_text or "").strip().replace(r"\`", "`"))
    if raw and raw not in (DEFAULT_GREETING_LINE, PLAIN_GREETING_LINE):
        match = _EMOJI_RE.search(raw)
        if match:
            return f"{match.group(0)} {name}".strip()
    prefix = "[dev-lead]" if style == STYLE_MINIMAL else "🐱"
    return f"{prefix} {name}".strip()


def parse_dev_lead_command_with_role(
    text: str,
    existing_names: set[str] | None = None,
) -> tuple[bool, str | None, str | None]:
    stripped = (text or "").strip()
    if not stripped:
        return False, None, None
    first = re.sub(r"^/compact\s+", "", stripped, count=1, flags=re.IGNORECASE).splitlines()[0].strip()
    match = _CMD_START_RE.match(first)
    if not match:
        return False, None, None
    rest, role = first[match.end() :].strip(), None
    if role_m := _ROLE_FLAG_RE.search(rest):
        role = role_m.group(1).strip().lower()
        rest = re.sub(r"\s{2,}", " ", (rest[: role_m.start()] + " " + rest[role_m.end() :]).strip())
    if not rest:
        return True, None, role
    if exp := _EXPLICIT_NAME_RE.match(rest):
        cand = exp.group(1).strip()
        return True, (cand if cu.is_valid_instance_name(cand) else None), role
    tok = rest.split()[0]
    if tok in (existing_names or set()) or (_ASCII_SLUG_RE.match(tok) and cu.is_valid_instance_name(tok)):
        return True, tok, role
    return True, None, role


def ensure_prefs(home: Path) -> tuple[Path, str, str]:
    path = home / "preferences.md"
    if not path.is_file():
        cu.atomic_write_text(path, DEFAULT_PREFERENCES_TEMPLATE, mode=0o600)
    data = path.read_bytes() if path.is_file() else b""
    return path, data.decode("utf-8", errors="ignore").strip(), (hashlib.sha256(data).hexdigest()[:16] if data else "")


def load_recovery_rules(fallback_rules: list[str], skill_path: Path | None = None) -> list[str]:
    override = os.environ.get("DEV_LEAD_SKILL_DIR", "").strip()
    candidates = (
        [skill_path]
        if skill_path is not None
        else [
            *([] if not override else [Path(override).expanduser() / "SKILL.md"]),
            REPO_ROOT / "skills" / "dev-lead" / "SKILL.md",
            Path.home() / ".agents" / "skills" / "dev-lead" / "SKILL.md",
        ]
    )
    for path in candidates:
        if not path or not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        match = _RECOVERY_BLOCK_RE.search(content)
        if match:
            rules = [ln.strip() for ln in match.group(1).splitlines() if ln.strip()]
            if rules:
                return rules
    return list(fallback_rules)


def build_style_rule_lines(style: str, header: str) -> list[str]:
    if style == STYLE_MINIMAL and not header:
        return [
            "1. 回复采用极简专业风格（无猫语、无 LaTeX 装饰），说人话、直击结论与选项；按需在首行保留简洁时间标识。"
        ]
    if style == STYLE_CAT_PLAIN:
        return [
            "1. 每条回复按纯 Markdown 模板起手（时间填当前本地时间；猫语 3–20 字随口一句，不锁句式，禁鸡汤与套话）：",
            PLAIN_TIME_DIVIDER_TEMPLATE,
            "",
            header or PLAIN_GREETING_LINE,
            "",
            "正文...",
        ]
    if style == STYLE_MINIMAL:
        return [
            "1. 每条回复按本实例专属前缀起手（无 LaTeX 装饰）：",
            PLAIN_TIME_DIVIDER_TEMPLATE,
            "",
            header,
            "",
            "正文...",
        ]
    return [
        (
            r"1. 每条回复按模板起手（时间填当前本地时间；猫语像键盘边小猫随口一句，顺着语境或时段自由发挥，"
            r"3–20 字，不锁句式，禁鸡汤、尬卖萌与 AI 套话；若客户端不支持 KaTeX 颜色则降级为纯文本）"
            r"（公式内严禁写反引号 ` 或裸写 % # _ $ { }，英文/标识直接裸写或用「」，非写不可时转义为 \% \# \_）："
        ),
        TIME_DIVIDER_TEMPLATE,
        "",
        header or DEFAULT_GREETING_LINE,
        "",
        "正文...",
    ]


def is_message_center_injected(text: str) -> bool:
    """Detect legacy or T42 single-line JSON Message Center prompt injections (guards W2 memory candidates)."""
    if not text:
        return False
    if ("[from=" in text and "requestId:" in text) or ("Message Center 通信" in text):
        return True
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or not (lines[-1].startswith("{") and lines[-1].endswith("}")):
        return False
    try:
        obj = json.loads(lines[-1])
    except Exception:
        return False
    mid = obj.get("message_id") if isinstance(obj, dict) else None
    if not ((isinstance(mid, int) and not isinstance(mid, bool) and mid > 0) or (isinstance(mid, str) and mid.startswith(("req-", "msg-")))):
        return False
    cid = obj.get("chat_id").strip() if isinstance(obj.get("chat_id"), str) else ""
    return bool((isinstance(obj.get("channel"), str) and obj["channel"].strip() and cid) or (cid.lower().startswith("lead_") and cid[5:].strip()) or (cid.lower().startswith("system:") and cid[7:].strip()) or (isinstance(obj.get("lead"), str) and obj["lead"].strip()))


def format_watchdog_alerts(health: dict[str, Any]) -> list[str]:
    if not health.get("needsAttention"):
        return []
    ready = [t for t in health["tasks"] if t["healthStatus"] == "ready_to_collect"]
    stalled = [t for t in health["tasks"] if t["healthStatus"] == "stalled"]
    lines = [
        "",
        "[任务对账告警] 检测到在途任务与磁盘简报/运行时长存在异常，必须先完成三方对账再派发新任务：",
    ]
    if ready:
        lines.append("- 待验收简报（简报已落盘但任务仍挂在 `## 进行中`）：")
        for t in ready:
            ag = f" | agent={t['agentId']}" if t.get("agentId") else ""
            lines.append(f"  - `{t['taskId']}` -> `{t['readySummaryFile']}`{ag}（{t['title']}）")
    if stalled:
        th_min = max(1, round((health.get("stallThresholdMs") or 1_500_000) / 60_000))
        lines.append(f"- 疑似停滞任务（无就绪简报且耗时 ≥ {th_min} 分钟）：")
        for t in stalled:
            el_min = round((t.get("elapsedMs") or 0) / 60_000)
            ag = f" | agent={t['agentId']}" if t.get("agentId") else ""
            lines.append(f"  - `{t['taskId']}`（约 {el_min} 分钟{ag}）：{t['title']}")
    lines.append(
        "强制要求：请优先只读上述 `reports/*.summary.md`（≤8 行）核收结论并通过 `core/cli.py task` 更新状态，"
        "并用 `manage_subagents(list)` 排查疑似停滞任务的真实状态，对账闭环后再接新活！"
    )
    lines.append("")
    return lines


def format_inbox_message(lead: str, items: list[dict[str, Any]]) -> str:
    specs = (
        ("meta_dispatch", f"[dev-lead 总管派单] 实例 `{lead}` 收到 {{n}} 条跨端派单指令，请核对职责并通过 `core/cli.py` 推进："),
        ("other", f"[dev-lead 面板待执行拍板] 实例 `{lead}` 收到 {{n}} 条待执行指令，请立即精准执行并通过 `core/cli.py` 更新状态："),
    )
    blocks: list[str] = []
    for kind, header in specs:
        sub = [i for i in items if (i.get("source") == "meta_dispatch") == (kind == "meta_dispatch")]
        if not sub:
            continue
        lines = [header.format(n=len(sub))]
        for idx, it in enumerate(sub, 1):
            meta_dict = it.get("meta") if isinstance(it.get("meta"), dict) else {}
            pairs = (
                ("from", it.get("sender")),
                ("id", it.get("decision_id")),
                ("delivery", meta_dict.get("deliveryId")),
                ("task", it.get("task_id")),
                ("ref", it.get("ext_ref")),
                ("at", it.get("createdAt")),
            )
            meta = [f"{k}={v}" for k, v in pairs if v]
            if it.get("depends_on"):
                meta.append(f"depends={','.join(str(d) for d in it['depends_on'])}")
            lines.append(f"{idx}. {it['message']}" + (f" ({', '.join(meta)})" if meta else ""))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _cli_prefix(home: Path) -> str:
    py_cmd = "python" if os.name == "nt" else "python3"
    return f"{py_cmd} {CLI_PATH.as_posix()} --home {home.as_posix()}"


def build_rename_confirm_cmd(home: Path, lead: str, ev: NormalizedEvent) -> str:
    return f"{_cli_prefix(home)} instance mark-renamed --name {lead} --session-id {ev.session_id} --harness {ev.harness}"


_INST_RULES_HEADER_RE = re.compile(r"(?m)^## 专属角色与规则[ \t]*\r?\n")


def _normalize_injected_text(text: str, style: str) -> str:
    cleaned = _strip_footnotesize(text)
    return _KATEX_COLOR_RE.sub(r"\1", cleaned) if style != STYLE_CAT_LATEX and r"\color{" in cleaned else cleaned


def _state_contains_instance_rules(injected_state: str, inst_text: str, raw_rules: str, style: str) -> bool:
    if not injected_state:
        return False
    matches = list(_INST_RULES_HEADER_RE.finditer(injected_state))
    if not matches:
        return False
    # Only inspect the dedicated `## 专属角色与规则` section body to avoid false positives from task titles/decisions.
    section = injected_state[matches[-1].end():]
    norm_inst = _normalize_injected_text(inst_text, style)
    if norm_inst and norm_inst in section:
        return True
    norm_raw = _normalize_injected_text(raw_rules, style)
    return bool(norm_raw and norm_raw in section)


def build_recovery_message(
    conn: sqlite3.Connection, home: Path, plugin: HarnessPlugin, ev: NormalizedEvent, lead: str, *,
    reason: str, created: bool, health: dict[str, Any], needs_rename: bool,
    prefs_path: Path, prefs_text: str, recovery_rules: list[str],
    layers: dict[str, Any] | None = None,
) -> str:
    inst = core.get_instance(conn, lead) or {"name": lead, "role": cu.ROLE_LEAD, "header": ""}
    state_path = home / lead / "state.md"
    if not state_path.is_file() and core.get_instance(conn, lead) is not None:
        core.render_state_md(conn, home, lead)
    state_text = state_path.read_text(encoding="utf-8", errors="ignore").strip() if state_path.is_file() else ""
    eff_layers = layers if layers is not None else core.collect_rule_layers(
        home, cwd=ev.cwd, instance=inst, prefs_path=prefs_path, prefs_text=prefs_text,
    )
    local_text = str((eff_layers.get("local") or {}).get("text") or "")
    style = resolve_reply_style(prefs_text, local_text=local_text, supports_katex=ev.supports_katex)
    header = read_instance_header(inst.get("header", ""), style=style)
    role = str(inst.get("role") or cu.ROLE_LEAD).lower()
    leads_dir = core.list_lead_directory(conn, home)

    tag = f"全局总管实例 `{lead}`（role=meta，" if role == cu.ROLE_META else f"大管家实例 `{lead}`（"
    lines = [
        f"[dev-lead 恢复锚点 | 触发={reason} | 实例={lead} | 会话={ev.session_id[:8]}]",
        f"你是 dev-lead {tag}{'刚刚新建' if created else '已绑定/接管'}）。",
    ]
    if needs_rename:
        title = format_session_title(lead, inst.get("header", ""), style=style)
        lines.append(plugin.format_rename_hint(title, session_id=ev.session_id, confirm_cmd=build_rename_confirm_cmd(home, lead, ev)))
    lines.extend(format_watchdog_alerts(health))
    cli_pref = _cli_prefix(home)
    lines.extend([
        "核心规则：", *build_style_rule_lines(style, header), *recovery_rules,
        "消息中心规则：", *COMM_PROTOCOL_RULES,
        f"只读投影：`{state_path}`（严禁手改，写操作走 `{cli_pref} ...`） | 全局偏好：`{prefs_path}` | 报告目录：`{home / lead / 'reports'}`",
    ])
    if recent := [s["file"] for s in runtime.read_recent_summaries(home, lead, limit=8)]:
        lines.append(f"近期已有子代理简报（接管/恢复时按需核收）：{', '.join(recent)}")

    if role == cu.ROLE_META:
        mdir = core.format_meta_directory(leads_dir, exclude_lead=lead) or "- （当前暂无领域大管家，可按需新建 `/dev-lead <领域名>`）"
        lines.append(
            "\n[总管全局名录（L1 渐进式注册表）]\n"
            + mdir
            + "\n总管调度纪律：\n"
            + "1. 严禁通读各领域大管家的 `state.md` 全文，仅基于本 L1 名录路由与监控健康度。\n"
            + f"2. 拆单派发统一走 `{cli_pref} dispatch --from {lead} --to <lead> --title \"...\" --body \"...\"`。"
        )
    else:
        sdir = core.format_compact_directory(leads_dir, exclude_lead=lead)
        if sdir:
            lines.append(
                "\n[其他大管家名录（渐进式索引，严禁跨界读写对方目录；若需求落入对方职责请转交或 handoff）]\n" + sdir
            )
    inst_rules_text = str((eff_layers.get("instance") or {}).get("text") or "").strip()
    raw_inst_rules = str(inst.get("rules_md") or "").replace("\r\n", "\n").strip()
    inst_block = (
        f"\n--- 当前实例专属角色与规则 (instance.rules_md · 最高优先级，高于全局规则) ---\n{inst_rules_text}"
        if inst_rules_text
        else ""
    )
    prefs_block = ("\n--- 全局偏好与红线 (preferences.md) ---\n" + prefs_text) if prefs_text else ""
    base_rule_blocks = ([prefs_block] if prefs_block else []) + hls.format_recovery_layers(
        eff_layers, include_instance_rules=False,
    )

    injected = _normalize_injected_text(state_text, style) if state_text else ""
    state_block = ""
    include_inst_rules = bool(inst_block)
    if injected:
        from core.context_builder import DEFAULT_TOKEN_BUDGET, build_recovery_context, estimate_tokens

        raw_budget = os.environ.get("DEV_LEAD_CONTEXT_BUDGET", "").strip()
        total_budget = int(raw_budget) if raw_budget.isdigit() and int(raw_budget) >= 200 else DEFAULT_TOKEN_BUDGET
        state_tokens = estimate_tokens(injected)
        state_has_full_inst = bool(inst_block) and _state_contains_instance_rules(
            injected, inst_rules_text, raw_inst_rules, style,
        )
        candidate_rule_blocks = (
            base_rule_blocks if state_has_full_inst else ([inst_block, *base_rule_blocks] if inst_block else base_rule_blocks)
        )
        preamble_tokens = estimate_tokens("\n".join([*lines, *candidate_rule_blocks]))
        # Decide standalone `instance.rules_md` injection against the *actual* injected block:
        # budget summary mode never injects full `state.md`, so always inject full `instance.rules_md` ahead of global prefs.
        if state_tokens > 900 or (preamble_tokens + state_tokens) > total_budget:
            include_inst_rules = bool(inst_block)
            eff_rule_blocks = [inst_block, *base_rule_blocks] if include_inst_rules else base_rule_blocks
            preamble_tokens = estimate_tokens("\n".join([*lines, *eff_rule_blocks]))
            rem_budget = max(400, min(total_budget, total_budget - min(preamble_tokens, total_budget - 400)))
            # Full `instance.rules_md` is already injected verbatim above; omit duplicate L4 lines inside the
            # tight summary budget so identity, active tasks, decisions, and memories keep full room.
            summary_layers = (
                {**eff_layers, "instance": {**(eff_layers.get("instance") or {}), "text": ""}}
                if include_inst_rules
                else eff_layers
            )
            ctx_pkg = build_recovery_context(
                conn,
                home,
                lead_name=lead,
                session_id=ev.session_id,
                cwd=ev.cwd,
                purpose=reason,
                token_budget=rem_budget,
                layers=summary_layers,
                health=health,
            )
            state_block = f"\n--- 当前实例预算摘要 ({lead} · 完整投影见 {state_path}) ---\n" + ctx_pkg["text"]
        else:
            include_inst_rules = bool(inst_block) and not state_has_full_inst
            state_block = f"\n--- 当前实例只读投影 ({lead}/state.md) ---\n" + injected

    if include_inst_rules and inst_block:
        lines.append(inst_block)
    lines.extend(base_rule_blocks)
    if state_block:
        lines.append(state_block)
    return "\n".join(lines)


def build_picker_message(conn: sqlite3.Connection, home: Path, ev: NormalizedEvent) -> str:
    leads = core.list_lead_directory(conn, home)
    matches = core.match_leads(leads, query_text=ev.user_input, cwd=ev.cwd)
    lines = [
        f"[dev-lead 实例引导 | 会话={ev.session_id[:8]}]",
        "当前会话尚未绑定大管家实例，且用户输入了不带实例名的 `/dev-lead`。",
        f"状态内核：`{home / core.DB_FILENAME}`（确认后使用 `/dev-lead <name>` 或 `/dev-lead --name <中文名>` 绑定）。",
    ]
    if matches:
        lines.append("\n[渐进式路由推荐]")
        for c in matches[:3]:
            reasons = ", ".join(str(r) for r in (c.get("matched_reasons") or []))
            lines.append(
                f"- 优先推荐 `/dev-lead {c['name']}`（匹配分 {c['score']} | 命中：{reasons} | 负责：{c['scope'] or '（未声明）'}）"
            )
    if leads:
        lines.append("\n当前已有活跃大管家实例（渐进式轻索引）：\n" + core.format_compact_directory(leads))
        lines.append(
            "请简短引导用户接管最匹配的大管家或新建实例（英文短名 `/dev-lead <slug>`，中文名 `/dev-lead --name <中文名>`）；"
            "确认选定前请勿读取任何实例完整 `state.md`。"
        )
    else:
        setup_guide = (REPO_ROOT / "skills" / "dev-lead" / "references" / "setup-guide.md").as_posix()
        lines.append(
            f"当前尚无任何大管家实例。请先按需读取 `{setup_guide}`，"
            "静默探测当前仓库、分支与已装客户端后给出 1 屏默认确认单完成首次建档"
            "（推荐英文短名如 `/dev-lead daily-bugs`，或中文名 `/dev-lead --name 支付重构`）。"
        )
    return "\n".join(lines)
