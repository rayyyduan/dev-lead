#!/usr/bin/env python3
"""Multi-harness lifecycle hook for dev-lead (Antigravity / Claude Code / Codex / Cursor).

Internal layering (pure Python 3.12 stdlib, fast hook startup within 5s budget):
  1. Configuration & Style Presets (with automatic KaTeX degradation)
  2. Cross-platform Atomic Storage, Locking, Owner Meta (.owner + .owner.json) & Panel Inbox
  3. Recovery Rule SSOT Loader (reads SKILL.md markers with built-in fallback)
  4. Command, Transcript & Task Reconciliation Parsing
  5. Recovery / Picker / Inbox Message Builders
  6. Multi-Harness Event Handlers (pre_tool / pre_turn / post_compact) & Fail-Open CLI
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

_HOOK_DIR = str(Path(__file__).resolve().parent)
if _HOOK_DIR not in sys.path:
    sys.path.insert(0, _HOOK_DIR)

from harness_adapters import (  # noqa: E402
    HARNESS_ANTIGRAVITY,
    AntigravityAdapter,
    HarnessAdapter,
    HookAction,
    NormalizedEvent,
    detect_adapter,
)
from registry import (  # noqa: E402
    ROLE_LEAD,
    ROLE_META,
    format_compact_directory,
    format_meta_directory,
    load_or_rebuild_registry,
    match_leads,
    parse_scope_card,
)


# ---------------------------------------------------------------------------
# 1. Configuration & Style Presets
# ---------------------------------------------------------------------------

STYLE_CAT_LATEX = "cat-latex"
STYLE_CAT_PLAIN = "cat-plain"
STYLE_MINIMAL = "minimal"
VALID_STYLES = {STYLE_CAT_LATEX, STYLE_CAT_PLAIN, STYLE_MINIMAL}

TIME_DIVIDER_TEMPLATE = (
    r"$$\color{#5e5648}{\footnotesize\text{─}}\;"
    r"\color{#c8b89d}{\footnotesize\texttt{MM-DD HH:MM}}\;"
    r"\color{#5e5648}{\footnotesize\text{─}}$$"
)
PLAIN_TIME_DIVIDER_TEMPLATE = "--- `MM-DD HH:MM` ---"
DEFAULT_GREETING_LINE = r"> 🐱：$\color{#c8b89d}{\footnotesize\text{<随口猫语>}}$"
PLAIN_GREETING_LINE = "> 🐱：<随口猫语>"
DEFAULT_TOKEN_WARN_THRESHOLD = 150_000
DEFAULT_STALL_MINUTES = 25

_ASCII_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_SAFE_NAME_RE = re.compile(r"^[^\s/\\.][^\s/\\]{0,47}$")
_CMD_START_RE = re.compile(r"^(?:/compact\s+)?/dev-lead(?=$|\s)", re.IGNORECASE)
_EXPLICIT_NAME_RE = re.compile(r"^(?:(?:-n|--name)\s+|name[=:])(\S+)")
_ROLE_FLAG_RE = re.compile(r"(?:^|\s)--role(?:=|\s+)(lead|meta)(?=\s|$)", re.IGNORECASE)
_HEADER_LINE_RE = re.compile(r"^\s*专属前缀[:：]\s*(.+?)\s*$", re.MULTILINE)
_CUSTOM_FMT_LINE_RE = re.compile(r"^\s*回复前缀格式[:：]\s*(.+?)\s*$", re.MULTILINE)
_STYLE_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:回复风格|reply_style)\s*[:：]\s*`?([A-Za-z0-9_-]+)`?",
    re.MULTILINE | re.IGNORECASE,
)
_QUOTE_GREETING_RE = re.compile(r">\s*🐱[^\n]+")
_BOLD_GREETING_RE = re.compile(r"\*\*[^*\n]+\*\*")
_KATEX_COLOR_TEXT_RE = re.compile(
    r"\$\$?\\color\{[^}]+\}\{(?:\\(?:footnotesize|small|normalsize)\s*)?\\text\{([^}]*)\}\}\$\$?"
)
_EMOJI_BASE = (
    r"[\U0001F300-\U0001F3FA"
    r"\U0001F400-\U0001F5FF"
    r"\U0001F600-\U0001F64F"
    r"\U0001F680-\U0001F6FF"
    r"\U0001F700-\U0001F77F"
    r"\U0001F780-\U0001F7FF"
    r"\U0001F800-\U0001F8FF"
    r"\U0001F900-\U0001F9FF"
    r"\U0001FA00-\U0001FAFF"
    r"\U0001F004\U0001F0CF"
    r"\U0001F170-\U0001F251"
    r"\u2600-\u26FF"
    r"\u2700-\u27BF"
    r"\u231A-\u231B\u2328\u23CF\u23E9-\u23F3\u23F8-\u23FA"
    r"\u2B05-\u2B07\u2B1B-\u2B1C\u2B50\u2B55]"
)
_EMOJI_SINGLE = rf"(?:{_EMOJI_BASE}[\uFE0E\uFE0F]?[\U0001F3FB-\U0001F3FF]?)"
_EMOJI_CLUSTER_RE = re.compile(
    rf"(?:[\U0001F1E6-\U0001F1FF]{{2}}"
    rf"|[#*0-9]\uFE0F?\u20E3"
    rf"|{_EMOJI_SINGLE}(?:\u200D{_EMOJI_SINGLE})*)"
)
_RECOVERY_RULES_BLOCK_RE = re.compile(
    r"<!--\s*dev-lead:recovery-rules:start\s*-->(.*?)<!--\s*dev-lead:recovery-rules:end\s*-->",
    re.DOTALL,
)
_SECTION_HEADER_RE = re.compile(r"^##\s+(.+)$")
_IN_PROGRESS_HEADER_RE = re.compile(r"^进行中(?:\s|$|[（(])")
_TOP_BULLET_RE = re.compile(r"^(?:[-*]|\d+[.)])\s+")
_SINGLE_SPACE_TOP_BULLET_RE = re.compile(r"^ (?:[-*]|\d+[.)])\s+")
_ANY_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+")
_IN_PROGRESS_PLACEHOLDER_RE = re.compile(
    r"^(?:[（(]\s*(?:无|暂无|空|none|n/a)\s*[）)]|暂无(?:监听|任务|进行中|待拍板)?|无(?:监听|任务|进行中|待拍板)?|空|none|n/a|-|—|–|\.{3})$",
    re.IGNORECASE,
)
_AGENT_TOKEN_RE = re.compile(r"\bagent=([A-Za-z0-9._/-]+)", re.IGNORECASE)
_SUMMARY_PATH_RE = re.compile(r"(?:^|[\s(`\"'[：:/])(reports/[^\s)`\"'<>|，。；;\\]+?\.summary\.md)")
_STARTED_TOKEN_RE = re.compile(
    r"`?\bstarted\s*[:：]\s*(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?|\d{2}-\d{2}\s+\d{2}:\d{2})`?",
    re.IGNORECASE,
)
_LEADING_TASK_ID_RE = re.compile(
    r"^(?:\*\*|`)?(P\d+|T\d+(?:-\d+)?|D\d+)(?:\*\*|`)?(?=\s|$|[:：·•\-—–|｜（(])",
    re.IGNORECASE,
)
_EXEC_ID_RE = re.compile(r"\b((?:T|P|D)\d+-\d+)\b", re.IGNORECASE)
_TASK_ID_RE = re.compile(r"\b((?:T|P|D)\d+(?:-\d+)?)\b", re.IGNORECASE)

FALLBACK_RECOVERY_RULES: list[str] = [
    "2. 主对话只负责调度与汇报：已有结论直接回答，查状态可以（分支/HEAD/工作区是否干净/代理在线），查证据和工程操作全部委托子代理（无论命令多短）。",
    '3. 同一调查追问原因、证据、风险、影响范围，一律 `send_message` 续问原代理（不限次数）；仅独立任务、职责切换、独立复核或原代理不可用时新建。恢复后首次续问前用 `manage_subagents(list)` 确认。派发边界明确的轻量活（查状态/搜日志/按定稿小改/跑验证构建/代调 CLI）显式传 `Model: "flash"` 提速，其余默认 `inherit`（拿不准不降档）；每次派发独立定档，不沿用上次惯性，`[flash]` 代理不承接升级后的深度追问（遇深另起 `inherit`），`inherit` 代理改完可直接 `send_message` 顺手收尾（如发 MR），不必另起 `flash`。',
    "4. 主对话只读 ≤8 行简报；子代理写 `reports/<id>.md` + ≤8 行 `reports/<id>.summary.md` 并只回简短结论；状态变更立即更新 `state.md`，派发时记录 `agent=<ID>`（降档代理标 `agent=<ID> [flash]`）与可选 `started:YYYY-MM-DD HH:MM`，任务清理时删除；恢复/接管/长时间静默唤醒时先做三方对账（`state.md` ↔ `manage_subagents(list)` ↔ `reports/*.summary.md`）再派新活。",
    "5. 需要用户拍板时按「一事一条」写入 `state.md` 的 `## 待拍板`（含 `since:`、背景/证据/选项），异步汇报末尾不夹带无关小决策；收到 `[拍板 ...]` 消息时精准执行并从 `## 待拍板` 移除该条。",
]

DEFAULT_PREFERENCES_TEMPLATE = """# Dev Lead 全局偏好与红线

> 所有大管家实例共享；随时可直接编辑，修改后各活跃大管家下一轮自动同步。

## 沟通与工作风格
- 回复风格：cat-latex（可选 `cat-plain` 纯 Markdown 无 LaTeX / `minimal` 无猫语极简风）
- 用产品和用户视角的简明人话汇报，不贴大段代码，不造黑话。
- 常识性工程决策直接拍板，仅在产品/架构分叉处给 2–3 个选项与推荐。
- 常规进度静默，出现异常、需要拍板或完成交付时一次性汇报。

## 受保护设备与红线
- 严禁未经同意触碰受保护测试机与真机。
- 严禁虚报运行态验证；涉及界面/交互改动必须有真实运行证据。
"""


def get_dev_lead_home() -> Path:
    override = os.environ.get("DEV_LEAD_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "dev-lead"


def get_token_warn_threshold() -> int:
    raw = os.environ.get("DEV_LEAD_TOKEN_WARN", "").strip()
    if raw.isdigit():
        return int(raw)
    return DEFAULT_TOKEN_WARN_THRESHOLD


def get_stall_threshold_seconds() -> float:
    raw = os.environ.get("DEV_LEAD_STALL_MINUTES", "").strip()
    if raw:
        try:
            minutes = float(raw)
            if math.isfinite(minutes) and minutes > 0:
                return minutes * 60.0
        except ValueError:
            pass
    return float(DEFAULT_STALL_MINUTES * 60)


def resolve_reply_style(prefs_text: str = "", *, supports_katex: bool = True) -> str:
    env_style = os.environ.get("DEV_LEAD_STYLE", "").strip().lower()
    if env_style in VALID_STYLES:
        return env_style
    style = STYLE_CAT_LATEX
    match = _STYLE_LINE_RE.search(prefs_text or "")
    if match:
        cand = match.group(1).strip().lower()
        if cand in VALID_STYLES:
            style = cand
    if not supports_katex and style == STYLE_CAT_LATEX:
        return STYLE_CAT_PLAIN
    return style


# ---------------------------------------------------------------------------
# 2. Cross-platform Atomic Storage & Locking
# ---------------------------------------------------------------------------

def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


@contextmanager
def _state_lock(home: Path) -> Iterator[None]:
    home.mkdir(parents=True, exist_ok=True)
    lock_file = home / ".lock"
    with lock_file.open("a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            yield


def is_valid_instance_name(name: str) -> bool:
    if not name or ".." in name:
        return False
    return bool(_SAFE_NAME_RE.match(name))


def list_instance_names(home: Path) -> list[str]:
    if not home.is_dir():
        return []
    names: list[str] = []
    for entry in sorted(home.iterdir()):
        if entry.is_dir() and not entry.name.startswith(".") and (entry / "state.md").is_file():
            names.append(entry.name)
    return names


def read_instance_header(state_text: str, lead_name: str = "", style: str = STYLE_CAT_LATEX) -> str:
    """Resolve the greeting line from state.md (explicit custom formats take precedence)."""
    del lead_name
    hdr_match = _HEADER_LINE_RE.search(state_text)
    if hdr_match and hdr_match.group(1).strip():
        raw = hdr_match.group(1).strip().replace(r"\`", "`")
        # If state.md only carries a built-in default template while active style differs, honor active style.
        if raw == DEFAULT_GREETING_LINE and style != STYLE_CAT_LATEX:
            return PLAIN_GREETING_LINE if style == STYLE_CAT_PLAIN else ""
        if raw == PLAIN_GREETING_LINE and style != STYLE_CAT_PLAIN:
            return DEFAULT_GREETING_LINE if style == STYLE_CAT_LATEX else ""
        if style != STYLE_CAT_LATEX and r"\color{" in raw:
            raw = _KATEX_COLOR_TEXT_RE.sub(r"\1", raw)
        return raw

    fmt_match = _CUSTOM_FMT_LINE_RE.search(state_text)
    if fmt_match and fmt_match.group(1).strip():
        fmt_line = fmt_match.group(1).strip().replace(r"\`", "`")
        quote = _QUOTE_GREETING_RE.search(fmt_line)
        if quote:
            resolved = quote.group(0).strip()
        else:
            bold = _BOLD_GREETING_RE.search(fmt_line)
            resolved = bold.group(0).strip() if bold else fmt_line
        if style != STYLE_CAT_LATEX and r"\color{" in resolved:
            resolved = _KATEX_COLOR_TEXT_RE.sub(r"\1", resolved)
        return resolved

    if style == STYLE_CAT_PLAIN:
        return PLAIN_GREETING_LINE
    if style == STYLE_MINIMAL:
        return ""
    return DEFAULT_GREETING_LINE


def _extract_custom_prefix(state_text: str) -> str:
    """Return explicit custom prefix text from state.md, ignoring built-in default templates."""
    text = state_text or ""
    hdr_match = _HEADER_LINE_RE.search(text)
    if hdr_match and hdr_match.group(1).strip():
        raw = hdr_match.group(1).strip().replace(r"\`", "`")
        if raw in (DEFAULT_GREETING_LINE, PLAIN_GREETING_LINE):
            return ""
        return raw
    fmt_match = _CUSTOM_FMT_LINE_RE.search(text)
    if fmt_match and fmt_match.group(1).strip():
        raw = fmt_match.group(1).strip().replace(r"\`", "`")
        if raw in (DEFAULT_GREETING_LINE, PLAIN_GREETING_LINE):
            return ""
        return raw
    return ""


def _extract_first_emoji(text: str) -> str:
    """Extract the first Unicode emoji cluster from text, or empty string if none."""
    if not text:
        return ""
    match = _EMOJI_CLUSTER_RE.search(text)
    return match.group(0) if match else ""


def format_session_title(
    lead_name: str,
    state_text: str = "",
    style: str = STYLE_CAT_LATEX,
) -> str:
    """Build the standardized session title (e.g. `🐱 wb-tools`, `🦊 wb-tools`, `[dev-lead] wb-tools`)."""
    name = (lead_name or "").strip()
    custom_prefix = _extract_custom_prefix(state_text)
    if custom_prefix:
        emoji = _extract_first_emoji(custom_prefix)
        if emoji:
            return f"{emoji} {name}" if name else emoji
    if style == STYLE_MINIMAL:
        return f"[dev-lead] {name}" if name else "[dev-lead]"
    return f"🐱 {name}" if name else "🐱"


def build_state_template(
    name: str,
    cwd: str,
    style: str = STYLE_CAT_LATEX,
    role: str = ROLE_LEAD,
) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    ws_line = f"- 工作目录：{cwd}" if cwd else "- 工作目录：（待补充）"
    header_line = ""
    if style == STYLE_CAT_LATEX:
        header_line = f"专属前缀：{DEFAULT_GREETING_LINE}\n"
    elif style == STYLE_CAT_PLAIN:
        header_line = f"专属前缀：{PLAIN_GREETING_LINE}\n"
    if (role or "").strip().lower() == ROLE_META:
        role_line = f"角色：{ROLE_META}\n"
        scope_line = "负责范围：全局总管（按注册表路由跨端大需求、监控各领域大管家健康度并统一收口）\n"
    else:
        role_line = ""
        scope_line = "负责范围：（待补充，一句说明本大管家职责边界）\n"
    return (
        f"# {name}\n\n"
        f"{header_line}"
        f"{role_line}"
        f"{scope_line}"
        "关键词：（可选，逗号分隔）\n"
        f"更新时间：{now}\n\n"
        "## 环境与监听\n"
        f"{ws_line}\n"
        "- 当前监听：（无）\n\n"
        "## 待拍板\n"
        "- （无）\n\n"
        "## 进行中\n"
        "- （无）\n\n"
        "## 关键决策\n"
        "- （无）\n"
    )


def ensure_preferences(home: Path) -> Path:
    prefs_path = home / "preferences.md"
    if not prefs_path.is_file():
        _atomic_write_text(prefs_path, DEFAULT_PREFERENCES_TEMPLATE)
    return prefs_path


def hash_file(path: Path) -> str:
    if not path.is_file():
        return ""
    data = path.read_bytes()
    return hashlib.sha256(data).hexdigest()[:16]


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_json(path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _write_owner_files(
    inst_dir: Path,
    conversation_id: str,
    *,
    harness: str = "antigravity",
    cwd: str = "",
) -> None:
    """Atomically write backward-compatible 1-line `.owner` alongside structured `.owner.json`."""
    _atomic_write_text(inst_dir / ".owner", conversation_id + "\n")
    _save_json(
        inst_dir / ".owner.json",
        {
            "conversationId": conversation_id,
            "harness": harness,
            "cwd": cwd,
            "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )


def read_owner_meta(home: Path, lead_name: str) -> dict[str, Any]:
    if not is_valid_instance_name(lead_name):
        return {}
    return _load_json(home / lead_name / ".owner.json")


def _is_inbox_entry_consumed(entry: dict[str, Any]) -> bool:
    if entry.get("read") is True or entry.get("consumed") is True or entry.get("delivered") is True:
        return True
    status = str(entry.get("status") or "").strip().lower()
    return status in ("read", "consumed", "delivered")


def consume_inbox(home: Path, lead_name: str) -> list[dict[str, Any]]:
    """Atomically drain unread panel decision entries from `<home>/<lead>/inbox.jsonl`."""
    if not is_valid_instance_name(lead_name):
        return []
    inbox_path = home / lead_name / "inbox.jsonl"
    try:
        if not inbox_path.is_file() or inbox_path.stat().st_size == 0:
            return []
    except OSError:
        return []

    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    with _state_lock(home):
        try:
            if not inbox_path.is_file() or inbox_path.stat().st_size == 0:
                return []
            raw_bytes = inbox_path.read_bytes()
        except OSError:
            return []

        if not raw_bytes:
            return []

        ends_with_nl = raw_bytes.endswith(b"\n")
        raw_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
        remaining_lines: list[str] = []

        for idx, raw_line in enumerate(raw_lines):
            stripped = raw_line.strip()
            if not stripped:
                continue
            is_last = idx == len(raw_lines) - 1
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                # Preserve a trailing incomplete line without newline so an in-flight append isn't lost.
                if is_last and not ends_with_nl:
                    remaining_lines.append(raw_line)
                continue

            if not isinstance(obj, dict) or _is_inbox_entry_consumed(obj):
                continue

            msg = str(
                obj.get("message")
                or obj.get("text")
                or obj.get("content")
                or ""
            ).strip()
            if not msg:
                continue

            entry_id = str(obj.get("id") or "").strip()
            if entry_id:
                if entry_id in seen_ids:
                    continue
                seen_ids.add(entry_id)

            raw_deps = obj.get("dependsOn")
            depends_on = (
                [str(d).strip() for d in raw_deps if str(d).strip()]
                if isinstance(raw_deps, list)
                else []
            )
            items.append(
                {
                    "id": entry_id,
                    "message": msg,
                    "source": str(obj.get("source") or "").strip(),
                    "sender": str(obj.get("sender") or "").strip(),
                    "taskId": str(obj.get("taskId") or "").strip(),
                    "dependsOn": depends_on,
                    "decisionId": str(obj.get("decisionId") or "").strip(),
                    "createdAt": str(
                        obj.get("createdAt")
                        or obj.get("iso")
                        or obj.get("ts")
                        or ""
                    ).strip(),
                }
            )

        new_content = "\n".join(remaining_lines) if remaining_lines else ""
        _atomic_write_text(inbox_path, new_content)

    return items


# ---------------------------------------------------------------------------
# 3. Recovery Rule SSOT Loader
# ---------------------------------------------------------------------------

def _candidate_skill_paths() -> list[Path]:
    paths: list[Path] = []
    override = os.environ.get("DEV_LEAD_SKILL_DIR", "").strip()
    if override:
        paths.append(Path(override).expanduser() / "SKILL.md")
    repo_skill = Path(__file__).resolve().parent.parent / "skills" / "dev-lead" / "SKILL.md"
    paths.append(repo_skill)
    paths.append(Path.home() / ".agents" / "skills" / "dev-lead" / "SKILL.md")
    return paths


def load_recovery_rules(skill_path: Path | None = None) -> list[str]:
    """Load canonical operational rules 2-5 from SKILL.md SSOT markers with built-in fallback."""
    candidates = [skill_path] if skill_path is not None else _candidate_skill_paths()
    for path in candidates:
        if path is None or not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        match = _RECOVERY_RULES_BLOCK_RE.search(content)
        if not match:
            continue
        extracted = [line.strip() for line in match.group(1).splitlines() if line.strip()]
        if extracted:
            return extracted
    return list(FALLBACK_RECOVERY_RULES)


# ---------------------------------------------------------------------------
# 4. Command & Transcript Parsing
# ---------------------------------------------------------------------------

def parse_dev_lead_command_with_role(last_user_input: str, home: Path) -> tuple[bool, str | None, str | None]:
    """Return (is_dev_lead_command, requested_instance_name_or_None, requested_role_or_None)."""
    stripped = (last_user_input or "").strip()
    if not stripped:
        return False, None, None
    normalized = re.sub(r"^/compact\s+", "", stripped, count=1, flags=re.IGNORECASE)
    first_line = normalized.splitlines()[0].strip()
    match = _CMD_START_RE.match(first_line)
    if not match:
        return False, None, None
    rest = first_line[match.end() :].strip()
    if not rest:
        return True, None, None

    requested_role: str | None = None
    role_match = _ROLE_FLAG_RE.search(rest)
    if role_match:
        cand_role = role_match.group(1).strip().lower()
        if cand_role in (ROLE_LEAD, ROLE_META):
            requested_role = cand_role
            rest = (rest[: role_match.start()] + " " + rest[role_match.end() :]).strip()
            rest = re.sub(r"\s{2,}", " ", rest)

    if not rest:
        return True, None, requested_role

    explicit = _EXPLICIT_NAME_RE.match(rest)
    if explicit:
        cand = explicit.group(1).strip()
        return True, (cand if is_valid_instance_name(cand) else None), requested_role

    first_token = rest.split()[0]
    existing = set(list_instance_names(home))
    if first_token in existing:
        return True, first_token, requested_role
    if _ASCII_SLUG_RE.match(first_token) and is_valid_instance_name(first_token):
        return True, first_token, requested_role
    # Natural-language prompt after `/dev-lead` (e.g. `/dev-lead 帮我查下这个bug`) is treated as bare `/dev-lead`.
    return True, None, requested_role


def parse_dev_lead_command(last_user_input: str, home: Path) -> tuple[bool, str | None]:
    """Return (is_dev_lead_command, requested_instance_name_or_None)."""
    is_cmd, requested_name, _ = parse_dev_lead_command_with_role(last_user_input, home)
    return is_cmd, requested_name


def scan_transcript(
    transcript_path_str: str,
    hook_state: dict[str, Any],
    adapter: HarnessAdapter | None = None,
) -> dict[str, Any]:
    """Incrementally scan harness transcript.jsonl for compaction, user turns, and context tokens."""
    resolved_adapter = adapter if adapter is not None else AntigravityAdapter()
    return resolved_adapter.scan_transcript(transcript_path_str, hook_state)


def _is_new_command(
    last_user_input: str,
    scan: dict[str, Any],
    hook_state: dict[str, Any],
) -> bool:
    """Prevent stale lastUserInput from re-triggering takeover on background system-message wakeups."""
    latest_user_step = scan["latest_user_step"]
    last_handled_step = hook_state.get("last_handled_user_step")
    last_handled_input = hook_state.get("last_handled_cmd_input")
    pending_adopt = hook_state.get("pending_adopt_cmd_input")

    # If turn 1 ran before transcript flushed USER_INPUT (-1), adopt the matching first USER_INPUT step silently.
    if pending_adopt and latest_user_step >= 0:
        if pending_adopt.strip() in scan["latest_user_text"] or last_user_input == pending_adopt:
            hook_state["last_handled_user_step"] = latest_user_step
            hook_state["pending_adopt_cmd_input"] = ""
            last_handled_step = latest_user_step

    if last_handled_step is None:
        return True
    if latest_user_step >= 0:
        if latest_user_step > int(last_handled_step):
            return True
        if latest_user_step == int(last_handled_step):
            return False
    return last_user_input != last_handled_input


def _mark_command_handled(last_user_input: str, scan: dict[str, Any], hook_state: dict[str, Any]) -> None:
    latest_user_step = scan["latest_user_step"]
    hook_state["last_handled_user_step"] = latest_user_step
    hook_state["last_handled_cmd_input"] = last_user_input
    if latest_user_step < 0:
        hook_state["pending_adopt_cmd_input"] = last_user_input
    else:
        hook_state["pending_adopt_cmd_input"] = ""


def _read_owner(home: Path, lead_name: str) -> str:
    if not is_valid_instance_name(lead_name):
        return ""
    owner_file = home / lead_name / ".owner"
    if owner_file.is_file():
        try:
            owner = owner_file.read_text(encoding="utf-8", errors="ignore").strip()
            if owner:
                return owner
        except OSError:
            pass
    meta = read_owner_meta(home, lead_name)
    return str(meta.get("conversationId") or "").strip()


def _list_recent_summaries(home: Path, lead_name: str, limit: int = 10) -> list[str]:
    if not is_valid_instance_name(lead_name):
        return []
    reports_dir = home / lead_name / "reports"
    if not reports_dir.is_dir():
        return []
    summaries = sorted(
        reports_dir.glob("*.summary.md"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return [p.name for p in summaries[:limit]]


def _parse_started_ts(raw_text: str, now_ts: float) -> float | None:
    if not raw_text:
        return None
    match = _STARTED_TOKEN_RE.search(raw_text)
    if not match:
        return None
    token = match.group(1).strip()
    if not token:
        return None

    if re.match(
        r"^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$",
        token,
        re.IGNORECASE,
    ):
        iso_str = token.replace(" ", "T")
        if iso_str.endswith(("Z", "z")):
            iso_str = iso_str[:-1] + "+00:00"
        elif re.search(r"[+-]\d{4}$", iso_str):
            iso_str = iso_str[:-2] + ":" + iso_str[-2:]
        try:
            return datetime.fromisoformat(iso_str).timestamp()
        except ValueError:
            return None

    full_local = re.match(r"^(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?$", token)
    if full_local:
        try:
            return datetime(
                int(full_local.group(1)),
                int(full_local.group(2)),
                int(full_local.group(3)),
                int(full_local.group(4)),
                int(full_local.group(5)),
                int(full_local.group(6) or 0),
            ).timestamp()
        except ValueError:
            return None

    short_local = re.match(r"^(\d{2})-(\d{2})\s+(\d{2}):(\d{2})$", token)
    if short_local:
        mo, d, h, mi = (
            int(short_local.group(1)),
            int(short_local.group(2)),
            int(short_local.group(3)),
            int(short_local.group(4)),
        )
        year = datetime.fromtimestamp(now_ts).year
        try:
            ts = datetime(year, mo, d, h, mi).timestamp()
        except ValueError:
            return None
        if ts - now_ts > 86_400:
            try:
                ts = datetime(year - 1, mo, d, h, mi).timestamp()
            except ValueError:
                return None
        return ts

    return None


def _extract_in_progress_blocks(state_text: str) -> list[list[str]]:
    in_progress_lines: list[str] = []
    in_section = False
    for raw_line in (state_text or "").splitlines():
        trimmed = raw_line.strip()
        sec_match = _SECTION_HEADER_RE.match(trimmed)
        if sec_match:
            in_section = bool(_IN_PROGRESS_HEADER_RE.match(sec_match.group(1).strip()))
            continue
        if in_section:
            in_progress_lines.append(raw_line)

    blocks: list[list[str]] = []
    current: list[str] | None = None
    for raw_line in in_progress_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            continue
        is_top = bool(_TOP_BULLET_RE.match(raw_line)) or (
            bool(_SINGLE_SPACE_TOP_BULLET_RE.match(raw_line)) and current is None
        )
        if is_top:
            if current:
                blocks.append(current)
            current = [raw_line]
        elif current is not None:
            current.append(raw_line)
    if current:
        blocks.append(current)
    return blocks


def _clean_task_title(first_line: str, task_id: str | None) -> str:
    text = first_line
    if task_id:
        text = re.sub(
            rf"^(?:\*\*|`)?{re.escape(task_id)}(?:\*\*|`)?\s*(?:[·•:：\-—–]\s*)?",
            "",
            text,
            count=1,
            flags=re.IGNORECASE,
        )
    text = re.sub(r"`?\bagent=[A-Za-z0-9._/-]+`?(?:\s*`?\[flash\]`?)?", "", text, flags=re.IGNORECASE)
    text = re.sub(r"(?:(?:预期)?简报\s*[:：]?\s*)?`?reports/[^\s)`\"'<>|，。；;\\]+?\.summary\.md`?", "", text)
    text = _STARTED_TOKEN_RE.sub("", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    text = re.sub(r"[（(]\s*[）)]", "", text)
    text = re.sub(r"\s*[|｜]\s*(?=[|｜]|$)", "", text)
    text = re.sub(r"^[|｜:：·•\-—–\s]+|[|｜·•\-—–\s]+$", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text or (task_id or first_line)


def reconcile_instance_tasks(
    home: Path,
    lead_name: str,
    state_text: str,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Reconcile `## 进行中` tasks against disk `reports/*.summary.md` and elapsed runtime."""
    stall_threshold_sec = get_stall_threshold_seconds()
    empty: dict[str, Any] = {
        "tasks": [],
        "ready_to_collect": [],
        "stalled": [],
        "active": [],
        "needs_attention": False,
        "stall_threshold_sec": stall_threshold_sec,
    }
    if not is_valid_instance_name(lead_name):
        return empty

    resolved_now = time.time() if now_ts is None else float(now_ts)
    inst_dir = home / lead_name
    state_path = inst_dir / "state.md"
    reports_dir = inst_dir / "reports"

    state_mtime: float | None = None
    try:
        if state_path.is_file():
            state_mtime = state_path.stat().st_mtime
    except OSError:
        state_mtime = None

    summary_by_exact: dict[str, str] = {}
    summary_by_lower: dict[str, str] = {}
    summary_by_base_lower: dict[str, str] = {}
    if reports_dir.is_dir():
        try:
            for p in sorted(reports_dir.glob("*.summary.md")):
                if not p.is_file() or p.name.startswith("."):
                    continue
                rel = f"reports/{p.name}"
                summary_by_exact[p.name] = rel
                summary_by_lower[p.name.lower()] = rel
                base_id = p.name[: -len(".summary.md")]
                if base_id:
                    summary_by_base_lower[base_id.lower()] = rel
        except OSError:
            pass

    tasks: list[dict[str, Any]] = []
    ready_to_collect: list[dict[str, Any]] = []
    stalled: list[dict[str, Any]] = []
    active: list[dict[str, Any]] = []

    for block_lines in _extract_in_progress_blocks(state_text):
        first_line = _ANY_BULLET_PREFIX_RE.sub("", block_lines[0]).strip()
        if not first_line or _IN_PROGRESS_PLACEHOLDER_RE.match(first_line):
            continue

        raw = "\n".join(block_lines)
        sum_match = _SUMMARY_PATH_RE.search(raw)
        summary_path = sum_match.group(1) if (sum_match and ".." not in sum_match.group(1)) else None

        agent_match = _AGENT_TOKEN_RE.search(raw)
        agent_id = agent_match.group(1) if agent_match else None

        id_match = _LEADING_TASK_ID_RE.match(first_line)
        task_id = id_match.group(1).upper() if id_match else None

        matched_summary: str | None = None
        if summary_path:
            fname = Path(summary_path).name
            matched_summary = summary_by_exact.get(fname) or summary_by_lower.get(fname.lower())
        elif task_id:
            matched_summary = summary_by_base_lower.get(task_id.lower())
            if not matched_summary and "-" not in task_id:
                prefix_lower = f"{task_id.lower()}-"
                for exec_id in _EXEC_ID_RE.findall(raw):
                    if exec_id.lower().startswith(prefix_lower):
                        hit = summary_by_base_lower.get(exec_id.lower())
                        if hit:
                            matched_summary = hit
                            break
        else:
            for exec_id in _EXEC_ID_RE.findall(raw):
                hit = summary_by_base_lower.get(exec_id.lower())
                if hit:
                    matched_summary = hit
                    if not task_id:
                        task_id = exec_id.upper()
                    break
            if not matched_summary:
                for cand_id in _TASK_ID_RE.findall(raw):
                    hit = summary_by_base_lower.get(cand_id.lower())
                    if hit:
                        matched_summary = hit
                        if not task_id:
                            task_id = cand_id.upper()
                        break

        explicit_started_ts = _parse_started_ts(raw, resolved_now)
        if explicit_started_ts is not None:
            effective_start_ts: float | None = explicit_started_ts
            started_source = "explicit"
        elif state_mtime is not None:
            effective_start_ts = state_mtime
            started_source = "state_mtime"
        else:
            effective_start_ts = None
            started_source = "unknown"

        elapsed_sec = max(0.0, resolved_now - effective_start_ts) if effective_start_ts is not None else None
        clean_title = _clean_task_title(first_line, task_id)

        if matched_summary:
            health_status = "ready_to_collect"
        elif elapsed_sec is not None and elapsed_sec >= stall_threshold_sec:
            health_status = "stalled"
        else:
            health_status = "active"

        entry = {
            "task_id": task_id,
            "title": clean_title,
            "agent_id": agent_id,
            "summary_path": summary_path,
            "ready_summary_file": matched_summary,
            "started_ts": effective_start_ts,
            "started_source": started_source,
            "elapsed_sec": elapsed_sec,
            "health_status": health_status,
            "raw": raw,
        }
        tasks.append(entry)
        if health_status == "ready_to_collect":
            ready_to_collect.append(entry)
        elif health_status == "stalled":
            stalled.append(entry)
        else:
            active.append(entry)

    return {
        "tasks": tasks,
        "ready_to_collect": ready_to_collect,
        "stalled": stalled,
        "active": active,
        "needs_attention": bool(ready_to_collect or stalled),
        "stall_threshold_sec": stall_threshold_sec,
    }


def _ready_summary_signature(home: Path, lead_name: str, item: dict[str, Any]) -> str:
    rel_path = str(item.get("ready_summary_file") or "")
    if not rel_path:
        return ""
    target = home / lead_name / "reports" / Path(rel_path).name
    try:
        mtime_ms = int(target.stat().st_mtime * 1000)
        return f"{rel_path}@{mtime_ms}"
    except OSError:
        return rel_path


def _collect_ready_signatures(home: Path, lead_name: str, reconcile: dict[str, Any]) -> list[str]:
    sigs: list[str] = []
    seen: set[str] = set()
    for item in reconcile.get("ready_to_collect") or []:
        sig = _ready_summary_signature(home, lead_name, item)
        if sig and sig not in seen:
            seen.add(sig)
            sigs.append(sig)
    return sigs


def _format_reconcile_alert_lines(reconcile: dict[str, Any]) -> list[str]:
    ready = reconcile.get("ready_to_collect") or []
    stalled = reconcile.get("stalled") or []
    if not ready and not stalled:
        return []

    lines = [
        "",
        "[任务对账告警] 检测到在途任务与磁盘简报/运行时长存在异常，必须先完成三方对账再派发新任务：",
    ]
    if ready:
        lines.append("- 待收菜简报（简报已落盘但任务仍挂在 `## 进行中`）：")
        for item in ready:
            label = item.get("task_id") or item.get("title") or "在途任务"
            summary_file = item.get("ready_summary_file") or ""
            agent_hint = f" | agent={item['agent_id']}" if item.get("agent_id") else ""
            title = item.get("title") or ""
            title_hint = f"（{title}）" if title and title != label else ""
            lines.append(f"  - `{label}` -> `{summary_file}`{agent_hint}{title_hint}")
    if stalled:
        threshold_min = max(1, int(round(float(reconcile.get("stall_threshold_sec") or 1500) / 60.0)))
        lines.append(f"- 疑似停滞任务（无就绪简报且耗时 ≥ {threshold_min} 分钟）：")
        for item in stalled:
            label = item.get("task_id") or item.get("title") or "在途任务"
            elapsed_min = int(round(float(item.get("elapsed_sec") or 0.0) / 60.0))
            agent_hint = f" | agent={item['agent_id']}" if item.get("agent_id") else ""
            source_hint = "started" if item.get("started_source") == "explicit" else "state.md mtime"
            title = item.get("title") or ""
            title_hint = f"：{title}" if title and title != label else ""
            lines.append(f"  - `{label}`（约 {elapsed_min} 分钟，依据 {source_hint}{agent_hint}）{title_hint}")
    lines.append(
        "强制要求：请优先只读上述 `reports/*.summary.md`（≤8 行）核收结论并更新/清理 `state.md`，"
        "并用 `manage_subagents(list)` 排查疑似停滞任务的真实状态，对账闭环后再接新活！"
    )
    lines.append("")
    return lines


def _build_ready_summary_reminder(lead_name: str, newly_ready: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in newly_ready:
        label = item.get("task_id") or item.get("title") or "在途任务"
        summary_file = item.get("ready_summary_file") or ""
        parts.append(f"`{label}` -> `{summary_file}`")
    return (
        f"[dev-lead 待收菜提醒 | 实例={lead_name}] 在途任务简报刚刚落盘：{'、'.join(parts)}。"
        "请及时只读 ≤8 行简报核收结论，并清理或更新 `state.md` 的 `## 进行中`。"
    )


# ---------------------------------------------------------------------------
# 5. Recovery / Picker / Inbox Message Builders
# ---------------------------------------------------------------------------

def _build_style_rule_lines(style: str, header_template: str) -> list[str]:
    if style == STYLE_MINIMAL and not header_template:
        return [
            "1. 回复采用极简专业风格（无猫语、无 LaTeX 装饰），说人话、直击结论与选项；按需在首行保留简洁时间标识。",
        ]
    if style == STYLE_CAT_PLAIN:
        return [
            "1. 每条回复按纯 Markdown 模板起手（时间填当前本地时间；猫语 3–20 字随口一句，不锁句式，禁鸡汤与套话）：",
            PLAIN_TIME_DIVIDER_TEMPLATE,
            "",
            header_template or PLAIN_GREETING_LINE,
            "",
            "正文...",
        ]
    if style == STYLE_MINIMAL and header_template:
        return [
            "1. 每条回复按本实例专属前缀起手（无 LaTeX 装饰）：",
            PLAIN_TIME_DIVIDER_TEMPLATE,
            "",
            header_template,
            "",
            "正文...",
        ]
    # Default: STYLE_CAT_LATEX
    return [
        (
            r"1. 每条回复按模板起手（时间填当前本地时间；猫语像键盘边小猫随口一句，顺着语境或时段自由发挥，"
            r"3–20 字，不锁句式，禁鸡汤、尬卖萌与 AI 套话；若客户端不支持 KaTeX 颜色则降级为纯文本）"
            r"（公式内严禁写反引号 ` 或裸写 % # _ $ { }，英文/标识直接裸写或用「」，非写不可时转义为 \% \# \_）："
        ),
        TIME_DIVIDER_TEMPLATE,
        "",
        header_template or DEFAULT_GREETING_LINE,
        "",
        "正文...",
    ]


def _build_inbox_message(lead_name: str, items: list[dict[str, Any]]) -> str:
    panel_items = [it for it in items if str(it.get("source") or "").strip() != "meta_dispatch"]
    meta_items = [it for it in items if str(it.get("source") or "").strip() == "meta_dispatch"]
    blocks: list[str] = []

    if panel_items:
        lines = [
            f"[dev-lead 面板待执行拍板] 实例 `{lead_name}` 收到 {len(panel_items)} 条来自 Web 面板的拍板指令，"
            "请立即按指令精准执行，并从 `state.md` 的 `## 待拍板` 移除对应条目：",
        ]
        for idx, item in enumerate(panel_items, start=1):
            msg = str(item.get("message") or "").strip()
            decision_id = str(item.get("decisionId") or "").strip()
            created_at = str(item.get("createdAt") or "").strip()
            meta_parts: list[str] = []
            if decision_id:
                meta_parts.append(f"id={decision_id}")
            if created_at:
                meta_parts.append(f"at={created_at}")
            meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
            lines.append(f"{idx}. {msg}{meta}")
        blocks.append("\n".join(lines))

    if meta_items:
        lines = [
            f"[dev-lead 总管派单] 实例 `{lead_name}` 收到 {len(meta_items)} 条来自总管的跨端派单指令，"
            "请核对职责边界、写入 `state.md` 并推进执行：",
        ]
        for idx, item in enumerate(meta_items, start=1):
            msg = str(item.get("message") or "").strip()
            sender = str(item.get("sender") or "").strip()
            task_id = str(item.get("taskId") or "").strip()
            depends_on = item.get("dependsOn") or []
            created_at = str(item.get("createdAt") or "").strip()
            meta_parts = []
            if sender:
                meta_parts.append(f"from={sender}")
            if task_id:
                meta_parts.append(f"task={task_id}")
            if depends_on:
                meta_parts.append(f"depends={','.join(str(d) for d in depends_on)}")
            if created_at:
                meta_parts.append(f"at={created_at}")
            meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
            lines.append(f"{idx}. {msg}{meta}")
        blocks.append("\n".join(lines))

    return "\n\n".join(blocks)


def _drain_inbox_message(home: Path, lead_name: str, hook_state: dict[str, Any]) -> str | None:
    raw_items = consume_inbox(home, lead_name)
    if not raw_items:
        return None
    delivered_list = [
        str(x) for x in (hook_state.get("delivered_inbox_ids") or []) if isinstance(x, str) and x
    ]
    delivered_set = set(delivered_list)
    fresh: list[dict[str, Any]] = []
    for item in raw_items:
        item_id = str(item.get("id") or "").strip()
        if item_id and item_id in delivered_set:
            continue
        fresh.append(item)
        if item_id:
            delivered_set.add(item_id)
            delivered_list.append(item_id)
    if delivered_list:
        hook_state["delivered_inbox_ids"] = delivered_list[-64:]
    if not fresh:
        return None
    return _build_inbox_message(lead_name, fresh)


def _build_session_rename_line(
    expected_title: str,
    conversation_id: str,
    harness: str = HARNESS_ANTIGRAVITY,
) -> str:
    if harness == HARNESS_ANTIGRAVITY:
        return (
            f"会话名牌（首次初始化/接管必做）：若当前会话标题尚不是 `{expected_title}`，"
            f"请顺手派轻量 flash 子代理读取 `conversations` skill 将当前会话（`{conversation_id}`）"
            f"重命名为 `{expected_title}` 并确认生效（若当前环境无改名工具则静默跳过，不报错）。"
        )
    return (
        f"会话名牌（按端支持）：建议将当前会话重命名为 `{expected_title}`"
        "（如客户端支持 `/rename` 或标题设置）；不支持则静默跳过。"
    )


def _safe_refresh_registry(home: Path) -> dict[str, Any]:
    """Fail-open refresh of `<home>/registry.json` derived from `*/state.md`."""
    try:
        return load_or_rebuild_registry(home)
    except Exception:
        return {"version": 1, "generated_at": "", "leads": []}


def _build_recovery_message(
    *,
    home: Path,
    lead_name: str,
    conversation_id: str,
    reason: str,
    created: bool = False,
    reconcile: dict[str, Any] | None = None,
    supports_katex: bool = True,
    harness: str = HARNESS_ANTIGRAVITY,
    needs_rename: bool = False,
) -> str:
    prefs_path = home / "preferences.md"
    state_path = home / lead_name / "state.md"
    reports_dir = home / lead_name / "reports"

    prefs_text = prefs_path.read_text(encoding="utf-8", errors="ignore").strip() if prefs_path.is_file() else ""
    state_text = state_path.read_text(encoding="utf-8", errors="ignore").strip() if state_path.is_file() else ""
    style = resolve_reply_style(prefs_text, supports_katex=supports_katex)
    header_template = read_instance_header(state_text, lead_name, style=style)
    summaries = _list_recent_summaries(home, lead_name)
    task_reconcile = reconcile if reconcile is not None else reconcile_instance_tasks(home, lead_name, state_text)
    registry = _safe_refresh_registry(home)
    try:
        instance_role = str(parse_scope_card(state_text).get("role") or ROLE_LEAD).strip().lower()
    except Exception:
        instance_role = ROLE_LEAD
    try:
        if instance_role == ROLE_META:
            meta_dir = format_meta_directory(registry, exclude_lead=lead_name)
            sibling_dir = ""
        else:
            meta_dir = ""
            sibling_dir = format_compact_directory(registry, exclude_lead=lead_name)
    except Exception:
        meta_dir = ""
        sibling_dir = ""

    lines = [
        f"[dev-lead 恢复锚点 | 触发={reason} | 实例={lead_name} | 会话={conversation_id[:8]}]",
        (
            f"你是 dev-lead 全局总管实例 `{lead_name}`（role=meta，{'刚刚新建' if created else '已绑定/接管'}）。"
            if instance_role == ROLE_META
            else f"你是 dev-lead 大管家实例 `{lead_name}`（{'刚刚新建' if created else '已绑定/接管'}）。"
        ),
    ]
    if needs_rename:
        expected_title = format_session_title(lead_name, state_text, style=style)
        lines.append(_build_session_rename_line(expected_title, conversation_id, harness=harness))
    if task_reconcile.get("needs_attention"):
        lines.extend(_format_reconcile_alert_lines(task_reconcile))
    lines.extend(
        [
            "核心规则：",
            *_build_style_rule_lines(style, header_template),
            *load_recovery_rules(),
            f"状态文件：`{state_path}` | 全局偏好：`{prefs_path}` | 报告目录：`{reports_dir}`",
        ]
    )
    if summaries:
        lines.append(f"近期已有子代理简报（接管/恢复时按需核收）：{', '.join(summaries)}")
    if instance_role == ROLE_META:
        registry_script = Path(__file__).resolve().parent / "registry.py"
        directory_body = (
            meta_dir if meta_dir else "- （当前暂无领域大管家，可按需新建领域实例 `/dev-lead <领域名>`）"
        )
        lines.append(
            "\n[总管全局名录（L1 渐进式注册表）]\n"
            + directory_body
            + "\n总管调度纪律：\n"
            + "1. 严禁通读各领域大管家的 `state.md` 全文或下级执行详情，仅基于本 L1 注册表元数据路由与监控健康度。\n"
            + f"2. 按职责拆单后通过 `python3 {registry_script} dispatch --to <lead> --message \"[总管派单] ...\" --from {lead_name}` 投递给对应领域大管家，或按需新建领域大管家。"
        )
    elif sibling_dir:
        lines.append(
            "\n[其他大管家名录（渐进式索引，严禁读取对方 state.md；若用户需求明显落入对方职责，提示跨管家转交）]\n"
            + sibling_dir
        )
    if prefs_text:
        lines.append("\n--- 全局偏好与红线 (preferences.md) ---\n" + prefs_text)
    if state_text:
        injected_state_text = (
            _KATEX_COLOR_TEXT_RE.sub(r"\1", state_text)
            if style != STYLE_CAT_LATEX and r"\color{" in state_text
            else state_text
        )
        lines.append(f"\n--- 当前实例状态 ({lead_name}/state.md) ---\n" + injected_state_text)
    return "\n".join(lines)


def _build_instance_picker_message(
    home: Path,
    conversation_id: str,
    scratch_dir: Path,
    *,
    supports_katex: bool = True,
    query_text: str = "",
    cwd: str = "",
) -> str:
    del supports_katex
    names = list_instance_names(home)
    registry = _safe_refresh_registry(home)
    entry_by_name = {
        str(e.get("name") or ""): e
        for e in (registry.get("leads") or [])
        if isinstance(e, dict) and e.get("name")
    }
    try:
        matches = [
            cand
            for cand in match_leads(registry, query_text=query_text, cwd=cwd)
            if int(cand.get("score") or 0) > 0
        ]
    except Exception:
        matches = []

    lines = [
        f"[dev-lead 实例引导 | 会话={conversation_id[:8]}]",
        "当前会话尚未绑定大管家实例，且用户输入了不带实例名的 `/dev-lead`。",
        f"状态根目录：`{home}`",
        f"本会话绑定文件：`{scratch_dir / '.dev-lead'}`（选定实例后写入 1 行实例名，并同步把 `{conversation_id}` 写入 `{home}/<name>/.owner`）。",
    ]
    if matches:
        lines.append("")
        lines.append("[渐进式路由推荐]")
        for cand in matches[:3]:
            c_name = str(cand.get("name") or "")
            c_scope = str(cand.get("scope") or "").strip() or "（未声明）"
            c_reasons = ", ".join(str(r) for r in (cand.get("matched_reasons") or []))
            c_repos = ", ".join(str(r) for r in (cand.get("repos") or [])[:2] if str(r).strip())
            repo_part = f" | 仓库：{c_repos}" if c_repos else ""
            lines.append(
                f"- 优先推荐 `/dev-lead {c_name}`（匹配分 {int(cand.get('score') or 0)} | 命中：{c_reasons} | 负责：{c_scope}{repo_part}）"
            )
        lines.append("")
    if names:
        lines.append("当前已有活跃大管家实例（渐进式轻索引，仅元数据）：")
        for name in names:
            entry = entry_by_name.get(name) or {}
            scope_text = str(entry.get("scope") or "").strip() or "（未声明）"
            repos = [str(r) for r in (entry.get("repos") or []) if str(r).strip()]
            keywords = [str(k) for k in (entry.get("keywords") or []) if str(k).strip()]
            pending = int(entry.get("pending_count") or 0)
            in_prog = int(entry.get("in_progress_count") or 0)
            owner = str(entry.get("owner") or "").strip() or _read_owner(home, name)
            owner_hint = f"owner={owner[:8]}" if owner else "无主控"
            parts = [f"负责：{scope_text}"]
            if repos:
                parts.append(f"仓库：{', '.join(repos[:2])}")
            if keywords:
                parts.append(f"关键词：{', '.join(keywords[:5])}")
            parts.append(f"待拍板 {pending} / 在途 {in_prog}")
            parts.append(owner_hint)
            lines.append(f"- `{name}`（{' | '.join(parts)}）")
        if matches:
            top_name = str(matches[0].get("name") or names[0])
            lines.append(
                f"请直接基于上述 `[渐进式路由推荐]` 建议用户接管最匹配的大管家（如 `/dev-lead {top_name}`），"
                "或新建独立大管家实例（英文短名直接 `/dev-lead <slug>`，中文名用 `/dev-lead --name <中文名>`）；确认选定前请勿读取各实例完整 `state.md`。"
            )
        else:
            lines.append(
                "请简短列出这些实例及其负责范围，询问用户要接管哪一个，还是新建一个（英文短名直接 `/dev-lead <slug>`，中文名用 `/dev-lead --name <中文名>`）；确认选定前请勿读取各实例完整 `state.md`。"
            )
    else:
        lines.append(
            "当前尚无任何大管家实例。请询问用户为第一个大管家起个短名字（推荐英文短名如 `/dev-lead daily-bugs`，或中文名 `/dev-lead --name 支付重构`），确认后创建并绑定。"
        )
    return "\n".join(lines)


def _bind_or_create_instance(
    home: Path,
    lead_name: str,
    conversation_id: str,
    cwd: str,
    scratch_dir: Path,
    *,
    harness: str = "antigravity",
    supports_katex: bool = True,
    role: str | None = None,
) -> tuple[bool, Path]:
    with _state_lock(home):
        prefs_path = ensure_preferences(home)
        prefs_text = prefs_path.read_text(encoding="utf-8", errors="ignore") if prefs_path.is_file() else ""
        style = resolve_reply_style(prefs_text, supports_katex=supports_katex)
        inst_dir = home / lead_name
        state_path = inst_dir / "state.md"
        reports_dir = inst_dir / "reports"
        created = False
        if not state_path.is_file():
            reports_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(
                state_path,
                build_state_template(lead_name, cwd, style=style, role=role or ROLE_LEAD),
            )
            created = True
        else:
            reports_dir.mkdir(parents=True, exist_ok=True)
        _write_owner_files(inst_dir, conversation_id, harness=harness, cwd=cwd)
    _atomic_write_text(scratch_dir / ".dev-lead", lead_name + "\n")
    _safe_refresh_registry(home)
    return created, prefs_path


# ---------------------------------------------------------------------------
# 6. Multi-Harness Lifecycle Event Handlers & Fail-Open CLI
# ---------------------------------------------------------------------------

def _has_valid_session_dir(event: NormalizedEvent) -> bool:
    if not event.session_id:
        return False
    dir_str = str(event.session_state_dir).strip()
    return bool(dir_str and dir_str != ".")


def _evaluate_pre_tool(event: NormalizedEvent, home: Path) -> HookAction:
    if not _has_valid_session_dir(event):
        return HookAction()

    bind_file = event.session_state_dir / ".dev-lead"
    if not bind_file.is_file():
        return HookAction()

    lead_name = bind_file.read_text(encoding="utf-8", errors="ignore").strip()
    if not lead_name or not is_valid_instance_name(lead_name):
        return HookAction()

    owner = _read_owner(home, lead_name)
    if owner and owner != event.session_id:
        return HookAction(
            deny_reason=(
                f"大管家实例 [{lead_name}] 已由新会话（{owner[:8]}）接管，"
                "当前旧窗口已失去控制权，已拦截工具调用以防状态冲突。"
                f"如需在本窗口重新接管，请用户输入 `/dev-lead {lead_name}`。"
            )
        )
    return HookAction()


def _evaluate_post_compact(
    event: NormalizedEvent,
    adapter: HarnessAdapter,
    home: Path,
) -> HookAction:
    if not _has_valid_session_dir(event):
        return HookAction()

    scratch_dir = event.session_state_dir
    bind_file = scratch_dir / ".dev-lead"
    raw_bound = bind_file.read_text(encoding="utf-8", errors="ignore").strip() if bind_file.is_file() else ""
    bound_lead = raw_bound if is_valid_instance_name(raw_bound) else ""
    if not bound_lead:
        return HookAction()

    hook_state_path = scratch_dir / ".dev-lead-hook.json"
    hook_state = _load_json(hook_state_path)
    scan = scan_transcript(event.transcript_path, hook_state, adapter=adapter)

    owner = _read_owner(home, bound_lead)
    if owner and owner != event.session_id:
        if not hook_state.get("handed_off_notified"):
            hook_state["handed_off_notified"] = True
            _save_json(hook_state_path, hook_state)
            return HookAction(
                inject_messages=[
                    f"[dev-lead 已交接] 大管家实例 `{bound_lead}` 已由新会话（{owner[:8]}）接管。"
                    "当前窗口不再拥有管理权且工具调用已被锁定，请简短告知用户并停止操作。"
                ]
            )
        _save_json(hook_state_path, hook_state)
        return HookAction()

    prefs_path = home / "preferences.md"
    current_prefs_hash = hash_file(prefs_path)
    state_path = home / bound_lead / "state.md"
    state_text = state_path.read_text(encoding="utf-8", errors="ignore") if state_path.is_file() else ""
    reconcile = reconcile_instance_tasks(home, bound_lead, state_text)

    manual_bind = hook_state.get("initialized_lead") != bound_lead
    needs_rename = manual_bind and hook_state.get("renamed_lead") != bound_lead
    hook_state["initialized_lead"] = bound_lead
    hook_state["handed_off_notified"] = False
    hook_state["last_checkpoint_step"] = scan["max_checkpoint_step"]
    hook_state["last_prefs_hash"] = current_prefs_hash
    hook_state["notified_ready_summaries"] = _collect_ready_signatures(home, bound_lead, reconcile)

    recovery_msg = _build_recovery_message(
        home=home,
        lead_name=bound_lead,
        conversation_id=event.session_id,
        reason="compact",
        reconcile=reconcile,
        supports_katex=event.supports_katex,
        harness=event.harness,
        needs_rename=needs_rename,
    )
    if needs_rename:
        hook_state["renamed_lead"] = bound_lead
    _save_json(hook_state_path, hook_state)

    return HookAction(inject_messages=[recovery_msg])


def _evaluate_pre_turn(
    event: NormalizedEvent,
    adapter: HarnessAdapter,
    home: Path,
) -> HookAction:
    if event.invocation_num != 0:
        return HookAction()

    if not _has_valid_session_dir(event):
        return HookAction()

    scratch_dir = event.session_state_dir
    bind_file = scratch_dir / ".dev-lead"
    raw_bound = bind_file.read_text(encoding="utf-8", errors="ignore").strip() if bind_file.is_file() else ""
    bound_lead = raw_bound if is_valid_instance_name(raw_bound) else ""
    last_user_input = event.user_input

    is_cmd, requested_name, requested_role = parse_dev_lead_command_with_role(last_user_input, home)
    # Fast path for ordinary conversations and subagents: never create scratch files or scan transcripts.
    if not bound_lead and not is_cmd:
        return HookAction()

    hook_state_path = scratch_dir / ".dev-lead-hook.json"
    hook_state = _load_json(hook_state_path)
    scan = scan_transcript(event.transcript_path, hook_state, adapter=adapter)
    cwd = event.cwd
    inject_messages: list[str] = []
    user_notices: list[str] = []

    is_fresh_cmd = is_cmd and (
        _is_new_command(last_user_input, scan, hook_state)
        if adapter.reuses_stale_user_input
        else True
    )
    if is_fresh_cmd:
        _mark_command_handled(last_user_input, scan, hook_state)
        target_name = requested_name or (bound_lead if bound_lead and (home / bound_lead / "state.md").is_file() else None)
        if target_name:
            created, prefs_path = _bind_or_create_instance(
                home,
                target_name,
                event.session_id,
                cwd,
                scratch_dir,
                harness=event.harness,
                supports_katex=event.supports_katex,
                role=requested_role,
            )
            reason = "create" if created else ("reattach" if target_name == bound_lead else "takeover")
            state_path = home / target_name / "state.md"
            state_text = state_path.read_text(encoding="utf-8", errors="ignore") if state_path.is_file() else ""
            reconcile = reconcile_instance_tasks(home, target_name, state_text)
            needs_rename = (
                reason in ("create", "takeover", "reattach")
                and hook_state.get("renamed_lead") != target_name
            )
            hook_state["initialized_lead"] = target_name
            hook_state["last_checkpoint_step"] = scan["max_checkpoint_step"]
            hook_state["last_prefs_hash"] = hash_file(prefs_path)
            hook_state["handed_off_notified"] = False
            hook_state["notified_ready_summaries"] = _collect_ready_signatures(home, target_name, reconcile)
            inject_messages.append(
                _build_recovery_message(
                    home=home,
                    lead_name=target_name,
                    conversation_id=event.session_id,
                    reason=reason,
                    created=created,
                    reconcile=reconcile,
                    supports_katex=event.supports_katex,
                    harness=event.harness,
                    needs_rename=needs_rename,
                )
            )
            if needs_rename:
                hook_state["renamed_lead"] = target_name
            inbox_msg = _drain_inbox_message(home, target_name, hook_state)
            if inbox_msg:
                inject_messages.append(inbox_msg)
        else:
            hook_state["last_checkpoint_step"] = scan["max_checkpoint_step"]
            inject_messages.append(
                _build_instance_picker_message(
                    home,
                    event.session_id,
                    scratch_dir,
                    supports_katex=event.supports_katex,
                    query_text=last_user_input,
                    cwd=cwd,
                )
            )
        _save_json(hook_state_path, hook_state)
        return HookAction(inject_messages=inject_messages)

    if not bound_lead:
        if hook_state:
            _save_json(hook_state_path, hook_state)
        return HookAction()

    owner = _read_owner(home, bound_lead)
    if owner and owner != event.session_id:
        if not hook_state.get("handed_off_notified"):
            hook_state["handed_off_notified"] = True
            _save_json(hook_state_path, hook_state)
            return HookAction(
                inject_messages=[
                    f"[dev-lead 已交接] 大管家实例 `{bound_lead}` 已由新会话（{owner[:8]}）接管。"
                    "当前窗口不再拥有管理权且工具调用已被锁定，请简短告知用户并停止操作。"
                ]
            )
        _save_json(hook_state_path, hook_state)
        return HookAction()

    prefs_path = home / "preferences.md"
    current_prefs_hash = hash_file(prefs_path)

    # If the Skill bound this conversation manually (after bare `/dev-lead`), adopt baseline unless a compact already happened.
    manual_bind = hook_state.get("initialized_lead") != bound_lead
    if manual_bind:
        prior_cp = int(hook_state.get("last_checkpoint_step", -1))
        hook_state["initialized_lead"] = bound_lead
        hook_state["handed_off_notified"] = False
        inst_dir = home / bound_lead
        if inst_dir.is_dir() and not (inst_dir / ".owner.json").is_file() and (not owner or owner == event.session_id):
            with _state_lock(home):
                if not (inst_dir / ".owner.json").is_file():
                    _write_owner_files(inst_dir, event.session_id, harness=event.harness, cwd=cwd)
        if scan["max_checkpoint_step"] <= prior_cp:
            hook_state["last_checkpoint_step"] = scan["max_checkpoint_step"]
            hook_state["last_prefs_hash"] = current_prefs_hash
            if hook_state.get("renamed_lead") != bound_lead:
                prefs_text = prefs_path.read_text(encoding="utf-8", errors="ignore").strip() if prefs_path.is_file() else ""
                state_path = home / bound_lead / "state.md"
                state_text = state_path.read_text(encoding="utf-8", errors="ignore").strip() if state_path.is_file() else ""
                style = resolve_reply_style(prefs_text, supports_katex=event.supports_katex)
                expected_title = format_session_title(bound_lead, state_text, style=style)
                inject_messages.append(
                    f"[dev-lead 会话名牌 | 实例={bound_lead} | 会话={event.session_id[:8]}]\n"
                    + _build_session_rename_line(expected_title, event.session_id, harness=event.harness)
                )
                hook_state["renamed_lead"] = bound_lead
            inbox_msg = _drain_inbox_message(home, bound_lead, hook_state)
            if inbox_msg:
                inject_messages.append(inbox_msg)
            _save_json(hook_state_path, hook_state)
            return HookAction(inject_messages=inject_messages)

    last_cp = int(hook_state.get("last_checkpoint_step", -1))
    compacted = scan["max_checkpoint_step"] > last_cp
    prefs_changed = bool(current_prefs_hash) and current_prefs_hash != str(hook_state.get("last_prefs_hash", ""))

    state_path = home / bound_lead / "state.md"
    state_text = state_path.read_text(encoding="utf-8", errors="ignore") if state_path.is_file() else ""
    reconcile = reconcile_instance_tasks(home, bound_lead, state_text)

    if compacted:
        needs_rename = manual_bind and hook_state.get("renamed_lead") != bound_lead
        hook_state["last_checkpoint_step"] = scan["max_checkpoint_step"]
        hook_state["last_prefs_hash"] = current_prefs_hash
        hook_state["notified_ready_summaries"] = _collect_ready_signatures(home, bound_lead, reconcile)
        inject_messages.append(
            _build_recovery_message(
                home=home,
                lead_name=bound_lead,
                conversation_id=event.session_id,
                reason="compact",
                reconcile=reconcile,
                supports_katex=event.supports_katex,
                harness=event.harness,
                needs_rename=needs_rename,
            )
        )
        if needs_rename:
            hook_state["renamed_lead"] = bound_lead
    else:
        if prefs_changed:
            hook_state["last_prefs_hash"] = current_prefs_hash
            prefs_text = prefs_path.read_text(encoding="utf-8", errors="ignore").strip()
            inject_messages.append(
                f"[dev-lead 全局偏好同步] `preferences.md` 已更新，请立即遵循以下最新全局规则：\n\n{prefs_text}"
            )

        prev_notified = {
            s for s in (hook_state.get("notified_ready_summaries") or []) if isinstance(s, str)
        }
        current_sigs: list[str] = []
        seen_sigs: set[str] = set()
        newly_ready: list[dict[str, Any]] = []
        for item in reconcile["ready_to_collect"]:
            sig = _ready_summary_signature(home, bound_lead, item)
            if not sig or sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            current_sigs.append(sig)
            if sig not in prev_notified:
                newly_ready.append(item)
        hook_state["notified_ready_summaries"] = current_sigs
        if newly_ready:
            inject_messages.append(_build_ready_summary_reminder(bound_lead, newly_ready))

    # Consume any unread panel decisions queued in `<home>/<lead>/inbox.jsonl`.
    inbox_msg = _drain_inbox_message(home, bound_lead, hook_state)
    if inbox_msg:
        inject_messages.append(inbox_msg)

    threshold = get_token_warn_threshold()
    warned_cp = hook_state.get("warned_checkpoint_step")
    if (
        not compacted
        and threshold > 0
        and scan["latest_context_tokens"] >= threshold
        and warned_cp != scan["max_checkpoint_step"]
    ):
        hook_state["warned_checkpoint_step"] = scan["max_checkpoint_step"]
        k_tokens = scan["latest_context_tokens"] // 1000
        if event.supports_user_markdown:
            user_notices.append(
                f"> 💡 `[{bound_lead}]` 当前上下文约 **{k_tokens}k tokens**，"
                "建议发一句 `/compact` 轻装上阵（大管家状态与前缀会自动恢复）。"
            )
        else:
            user_notices.append(
                f"[dev-lead 上下文提醒 | 实例={bound_lead}] 当前上下文约 {k_tokens}k tokens，"
                "建议提示用户执行 `/compact` 轻装上阵（大管家状态与前缀会自动恢复）。"
            )

    _save_json(hook_state_path, hook_state)
    return HookAction(inject_messages=inject_messages, user_notices=user_notices)


def handle_pre_tool_use(
    payload: dict[str, Any],
    home: Path,
    harness: str | None = None,
) -> dict[str, Any]:
    adapter = detect_adapter(payload, explicit_harness=harness)
    event = adapter.normalize(payload, home)
    action = _evaluate_pre_tool(event, home)
    return adapter.format_action(action, event)


def handle_pre_invocation(
    payload: dict[str, Any],
    home: Path,
    harness: str | None = None,
) -> dict[str, Any]:
    adapter = detect_adapter(payload, explicit_harness=harness)
    event = adapter.normalize(payload, home)
    action = _evaluate_pre_turn(event, adapter, home)
    return adapter.format_action(action, event)


def handle_post_compact(
    payload: dict[str, Any],
    home: Path,
    harness: str | None = None,
) -> dict[str, Any]:
    adapter = detect_adapter(payload, explicit_harness=harness)
    event = adapter.normalize(payload, home)
    action = _evaluate_post_compact(event, adapter, home)
    return adapter.format_action(action, event)


def process_hook_payload(
    payload: dict[str, Any],
    home: Path | None = None,
    harness: str | None = None,
) -> dict[str, Any]:
    resolved_home = home if home is not None else get_dev_lead_home()
    adapter = detect_adapter(payload, explicit_harness=harness)
    event = adapter.normalize(payload, resolved_home)
    if event.kind == "pre_tool":
        action = _evaluate_pre_tool(event, resolved_home)
        return adapter.format_action(action, event)
    if event.kind == "post_compact":
        action = _evaluate_post_compact(event, adapter, resolved_home)
        return adapter.format_action(action, event)
    if event.kind == "pre_turn":
        action = _evaluate_pre_turn(event, adapter, resolved_home)
        return adapter.format_action(action, event)
    return {}


def parse_cli_args(argv: list[str] | None = None) -> str | None:
    """Lightweight CLI flag parser for `--harness <name>` without heavy argparse import overhead."""
    args = sys.argv[1:] if argv is None else list(argv)
    explicit: str | None = None
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--harness":
            if idx + 1 >= len(args):
                raise ValueError("Missing value for --harness")
            explicit = args[idx + 1].strip()
            idx += 2
        elif arg.startswith("--harness="):
            explicit = arg.split("=", 1)[1].strip()
            idx += 1
        else:
            idx += 1
    return explicit or None


def main(argv: list[str] | None = None) -> int:
    try:
        explicit_harness = parse_cli_args(argv)
        raw = sys.stdin.read()
        if not raw.strip():
            print("{}")
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            print("{}")
            return 0
        result = process_hook_payload(payload, harness=explicit_harness)
        print(json.dumps(result, ensure_ascii=False))
    except Exception:
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
