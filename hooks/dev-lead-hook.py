#!/usr/bin/env python3
"""Antigravity PreInvocation / PreToolUse hook for multi-instance dev-lead."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

TIME_DIVIDER_TEMPLATE = (
    r"$$\color{#5e5648}{\footnotesize\text{─}}\;"
    r"\color{#c8b89d}{\footnotesize\texttt{MM-DD HH:MM}}\;"
    r"\color{#5e5648}{\footnotesize\text{─}}$$"
)
DEFAULT_GREETING_LINE = r"> 🐱：$\color{#c8b89d}{\footnotesize\text{<随口猫语>}}$"
DEFAULT_TOKEN_WARN_THRESHOLD = 150_000

_ASCII_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_SAFE_NAME_RE = re.compile(r"^[^\s/\\.][^\s/\\]{0,47}$")
_CMD_START_RE = re.compile(r"^(?:/compact\s+)?/dev-lead(?=$|\s)", re.IGNORECASE)
_EXPLICIT_NAME_RE = re.compile(r"^(?:--name\s+|name[=:])(\S+)")
_HEADER_LINE_RE = re.compile(r"^\s*专属前缀[:：]\s*(.+?)\s*$", re.MULTILINE)
_CUSTOM_FMT_LINE_RE = re.compile(r"^\s*回复前缀格式[:：]\s*(.+?)\s*$", re.MULTILINE)
_QUOTE_GREETING_RE = re.compile(r">\s*🐱[^\n]+")
_BOLD_GREETING_RE = re.compile(r"\*\*[^*\n]+\*\*")

DEFAULT_PREFERENCES_TEMPLATE = """# Dev Lead 全局偏好与红线

> 所有大管家实例共享；随时可直接编辑，修改后各活跃大管家下一轮自动同步。

## 沟通与工作风格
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


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


@contextmanager
def _state_lock(home: Path) -> Iterator[None]:
    home.mkdir(parents=True, exist_ok=True)
    lock_file = home / ".lock"
    with lock_file.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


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


def read_instance_header(state_text: str, lead_name: str = "") -> str:
    """Resolve the greeting line from state.md (custom formats take precedence)."""
    del lead_name
    hdr_match = _HEADER_LINE_RE.search(state_text)
    if hdr_match and hdr_match.group(1).strip():
        return hdr_match.group(1).strip().replace(r"\`", "`")

    fmt_match = _CUSTOM_FMT_LINE_RE.search(state_text)
    if fmt_match and fmt_match.group(1).strip():
        fmt_line = fmt_match.group(1).strip().replace(r"\`", "`")
        quote = _QUOTE_GREETING_RE.search(fmt_line)
        if quote:
            return quote.group(0).strip()
        bold = _BOLD_GREETING_RE.search(fmt_line)
        if bold:
            return bold.group(0).strip()
        return fmt_line

    return DEFAULT_GREETING_LINE


def build_state_template(name: str, cwd: str) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    ws_line = f"- 工作目录：{cwd}" if cwd else "- 工作目录：（待补充）"
    return (
        f"# {name}\n\n"
        f"专属前缀：{DEFAULT_GREETING_LINE}\n"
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


def parse_dev_lead_command(last_user_input: str, home: Path) -> tuple[bool, str | None]:
    """Return (is_dev_lead_command, requested_instance_name_or_None)."""
    stripped = (last_user_input or "").strip()
    if not stripped:
        return False, None
    normalized = re.sub(r"^/compact\s+", "", stripped, count=1, flags=re.IGNORECASE)
    first_line = normalized.splitlines()[0].strip()
    match = _CMD_START_RE.match(first_line)
    if not match:
        return False, None
    rest = first_line[match.end() :].strip()
    if not rest:
        return True, None

    explicit = _EXPLICIT_NAME_RE.match(rest)
    if explicit:
        cand = explicit.group(1).strip()
        return True, cand if is_valid_instance_name(cand) else None

    first_token = rest.split()[0]
    existing = set(list_instance_names(home))
    if first_token in existing:
        return True, first_token
    if _ASCII_SLUG_RE.match(first_token) and is_valid_instance_name(first_token):
        return True, first_token
    # Natural-language prompt after `/dev-lead` (e.g. `/dev-lead 帮我查下这个bug`) is treated as bare `/dev-lead`.
    return True, None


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


def scan_transcript(transcript_path_str: str, hook_state: dict[str, Any]) -> dict[str, Any]:
    """Incrementally scan Antigravity transcript.jsonl for CHECKPOINT, USER_INPUT, and context tokens."""
    result = {
        "max_checkpoint_step": int(hook_state.get("seen_checkpoint_step", -1)),
        "latest_user_step": int(hook_state.get("seen_user_step", -1)),
        "latest_user_text": str(hook_state.get("seen_user_text", "")),
        "latest_context_tokens": int(hook_state.get("seen_context_tokens", 0)),
        "offset": int(hook_state.get("transcript_offset", 0)),
    }
    if not transcript_path_str:
        return result
    tpath = Path(transcript_path_str)
    if not tpath.is_file():
        return result

    try:
        size = tpath.stat().st_size
    except OSError:
        return result

    offset = result["offset"]
    if offset > size or offset < 0:
        offset = 0
        result["max_checkpoint_step"] = -1
        result["latest_user_step"] = -1
        result["latest_user_text"] = ""
        result["latest_context_tokens"] = 0

    try:
        with tpath.open("rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
    except OSError:
        return result

    if not chunk:
        return result

    # Only advance offset through the last complete newline so partial lines are retried safely.
    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        return result
    complete = chunk[: last_nl + 1]
    result["offset"] = offset + len(complete)

    for raw_line in complete.decode("utf-8", errors="replace").splitlines():
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        step_idx = obj.get("step_index")
        step_num = int(step_idx) if isinstance(step_idx, int) else -1
        step_type = obj.get("type")

        if step_type == "CHECKPOINT" and obj.get("status") == "DONE":
            if step_num >= result["max_checkpoint_step"]:
                result["max_checkpoint_step"] = step_num
                result["latest_context_tokens"] = 0
        elif step_type == "USER_INPUT":
            if step_num >= result["latest_user_step"]:
                result["latest_user_step"] = step_num
                result["latest_user_text"] = str(obj.get("content", ""))

        in_tok = obj.get("input_tokens")
        cache_tok = obj.get("cache_read_tokens")
        total_tok = (in_tok if isinstance(in_tok, int) else 0) + (cache_tok if isinstance(cache_tok, int) else 0)
        if total_tok > 0 and step_type != "CHECKPOINT":
            result["latest_context_tokens"] = total_tok

    hook_state["transcript_offset"] = result["offset"]
    hook_state["seen_checkpoint_step"] = result["max_checkpoint_step"]
    hook_state["seen_user_step"] = result["latest_user_step"]
    hook_state["seen_user_text"] = result["latest_user_text"]
    hook_state["seen_context_tokens"] = result["latest_context_tokens"]
    return result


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
    owner_file = home / lead_name / ".owner"
    if not owner_file.is_file():
        return ""
    try:
        return owner_file.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _list_recent_summaries(home: Path, lead_name: str, limit: int = 10) -> list[str]:
    reports_dir = home / lead_name / "reports"
    if not reports_dir.is_dir():
        return []
    summaries = sorted(
        reports_dir.glob("*.summary.md"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return [p.name for p in summaries[:limit]]


def _build_recovery_message(
    *,
    home: Path,
    lead_name: str,
    conversation_id: str,
    reason: str,
    created: bool = False,
) -> str:
    prefs_path = home / "preferences.md"
    state_path = home / lead_name / "state.md"
    reports_dir = home / lead_name / "reports"

    prefs_text = prefs_path.read_text(encoding="utf-8", errors="ignore").strip() if prefs_path.is_file() else ""
    state_text = state_path.read_text(encoding="utf-8", errors="ignore").strip() if state_path.is_file() else ""
    header_template = read_instance_header(state_text, lead_name)
    summaries = _list_recent_summaries(home, lead_name)

    lines = [
        f"[dev-lead 恢复锚点 | 触发={reason} | 实例={lead_name} | 会话={conversation_id[:8]}]",
        f"你是 dev-lead 大管家实例 `{lead_name}`（{'刚刚新建' if created else '已绑定/接管'}）。",
        "核心规则：",
        "1. 每条回复按模板起手（时间填当前本地时间；猫语像键盘边小猫随口一句，顺着语境或时段自由发挥，3–20 字，不锁句式，禁鸡汤、尬卖萌与 AI 套话）：",
        TIME_DIVIDER_TEMPLATE,
        "",
        header_template,
        "",
        "正文...",
        "2. 主对话只负责调度与汇报：已有结论直接回答，查状态可以（分支/HEAD/工作区是否干净/代理在线），查证据和工程操作全部委托子代理（无论命令多短）。",
        '3. 同一调查追问原因、证据、风险、影响范围，一律 `send_message` 续问原代理（不限次数）；仅独立任务、职责切换、独立复核或原代理不可用时新建。恢复后首次续问前用 `manage_subagents(list)` 确认。派发边界明确的轻量活（查状态/搜日志/按定稿小改/跑验证构建/代调 CLI）显式传 `Model: "flash"` 提速，其余默认 `inherit`（拿不准不降档）；每次派发独立定档，不沿用上次惯性，`[flash]` 代理不承接升级后的深度追问（遇深另起 `inherit`），`inherit` 代理改完可直接 `send_message` 顺手收尾（如发 MR），不必另起 `flash`。',
        "4. 主对话只读 ≤8 行简报；子代理写 `reports/<id>.md` + ≤8 行 `reports/<id>.summary.md` 并只回简短结论；状态变更立即更新 `state.md`，派发时记录 `agent=<ID>`（降档代理标 `agent=<ID> [flash]`），任务清理时删除。",
        "5. 需要用户拍板时按「一事一条」写入 `state.md` 的 `## 待拍板`（含 `since:`、背景/证据/选项），异步汇报末尾不夹带无关小决策；收到 `[拍板 ...]` 消息时精准执行并从 `## 待拍板` 移除该条。",
        f"状态文件：`{state_path}` | 全局偏好：`{prefs_path}` | 报告目录：`{reports_dir}`",
    ]
    if summaries:
        lines.append(f"近期已有子代理简报（接管/恢复时按需核收）：{', '.join(summaries)}")
    if prefs_text:
        lines.append("\n--- 全局偏好与红线 (preferences.md) ---\n" + prefs_text)
    if state_text:
        lines.append(f"\n--- 当前实例状态 ({lead_name}/state.md) ---\n" + state_text)
    return "\n".join(lines)


def _build_instance_picker_message(home: Path, conversation_id: str, scratch_dir: Path) -> str:
    names = list_instance_names(home)
    lines = [
        f"[dev-lead 实例引导 | 会话={conversation_id[:8]}]",
        "当前会话尚未绑定大管家实例，且用户输入了不带实例名的 `/dev-lead`。",
        f"状态根目录：`{home}`",
        f"本会话绑定文件：`{scratch_dir / '.dev-lead'}`（选定实例后写入 1 行实例名，并同步把 `{conversation_id}` 写入 `{home}/<name>/.owner`）。",
    ]
    if names:
        lines.append("当前已有活跃大管家实例：")
        for name in names:
            state_path = home / name / "state.md"
            text = state_path.read_text(encoding="utf-8", errors="ignore") if state_path.is_file() else ""
            header = read_instance_header(text, name)
            owner = _read_owner(home, name)
            owner_hint = f"owner={owner[:8]}" if owner else "无主控"
            lines.append(f"- `{name}`（{header}，{owner_hint}）-> `{state_path}`")
        lines.append("请简短列出这些实例，询问用户要接管哪一个，还是新建一个（给出新名称即可，如 `/dev-lead <name>`）。")
    else:
        lines.append("当前尚无任何大管家实例。请询问用户为第一个大管家起个短名字（如 `daily-bugs`），确认后创建并绑定。")
    return "\n".join(lines)


def _bind_or_create_instance(
    home: Path,
    lead_name: str,
    conversation_id: str,
    cwd: str,
    scratch_dir: Path,
) -> tuple[bool, Path]:
    with _state_lock(home):
        prefs_path = ensure_preferences(home)
        inst_dir = home / lead_name
        state_path = inst_dir / "state.md"
        reports_dir = inst_dir / "reports"
        created = False
        if not state_path.is_file():
            reports_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(state_path, build_state_template(lead_name, cwd))
            created = True
        else:
            reports_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(inst_dir / ".owner", conversation_id + "\n")
    _atomic_write_text(scratch_dir / ".dev-lead", lead_name + "\n")
    return created, prefs_path


def handle_pre_tool_use(payload: dict[str, Any], home: Path) -> dict[str, Any]:
    artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    conversation_id = str(payload.get("conversationId") or "").strip()
    if not artifact_dir or not conversation_id:
        return {}

    bind_file = Path(artifact_dir) / "scratch" / ".dev-lead"
    if not bind_file.is_file():
        return {}

    lead_name = bind_file.read_text(encoding="utf-8", errors="ignore").strip()
    if not lead_name:
        return {}

    owner = _read_owner(home, lead_name)
    if owner and owner != conversation_id:
        return {
            "decision": "deny",
            "reason": (
                f"大管家实例 [{lead_name}] 已由新会话（{owner[:8]}）接管，"
                "当前旧窗口已失去控制权，已拦截工具调用以防状态冲突。"
                f"如需在本窗口重新接管，请用户输入 `/dev-lead {lead_name}`。"
            ),
        }
    return {}


def handle_pre_invocation(payload: dict[str, Any], home: Path) -> dict[str, Any]:
    if int(payload.get("invocationNum") or 0) != 0:
        return {}

    artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    conversation_id = str(payload.get("conversationId") or "").strip()
    if not artifact_dir or not conversation_id:
        return {}

    scratch_dir = Path(artifact_dir) / "scratch"
    bind_file = scratch_dir / ".dev-lead"
    bound_lead = bind_file.read_text(encoding="utf-8", errors="ignore").strip() if bind_file.is_file() else ""
    last_user_input = str(payload.get("lastUserInput") or "")

    is_cmd, requested_name = parse_dev_lead_command(last_user_input, home)
    # Fast path for ordinary conversations and subagents: never create scratch files or scan transcripts.
    if not bound_lead and not is_cmd:
        return {}

    hook_state_path = scratch_dir / ".dev-lead-hook.json"
    hook_state = _load_json(hook_state_path)
    scan = scan_transcript(str(payload.get("transcriptPath") or ""), hook_state)
    cwd = str(payload.get("cwd") or "")
    inject_steps: list[dict[str, Any]] = []

    if is_cmd and _is_new_command(last_user_input, scan, hook_state):
        _mark_command_handled(last_user_input, scan, hook_state)
        target_name = requested_name or (bound_lead if bound_lead and (home / bound_lead / "state.md").is_file() else None)
        if target_name:
            created, prefs_path = _bind_or_create_instance(home, target_name, conversation_id, cwd, scratch_dir)
            reason = "create" if created else ("reattach" if target_name == bound_lead else "takeover")
            hook_state["initialized_lead"] = target_name
            hook_state["last_checkpoint_step"] = scan["max_checkpoint_step"]
            hook_state["last_prefs_hash"] = hash_file(prefs_path)
            hook_state["handed_off_notified"] = False
            inject_steps.append(
                {
                    "systemMessage": {
                        "systemMessage": _build_recovery_message(
                            home=home,
                            lead_name=target_name,
                            conversation_id=conversation_id,
                            reason=reason,
                            created=created,
                        )
                    }
                }
            )
        else:
            hook_state["last_checkpoint_step"] = scan["max_checkpoint_step"]
            inject_steps.append(
                {
                    "systemMessage": {
                        "systemMessage": _build_instance_picker_message(home, conversation_id, scratch_dir)
                    }
                }
            )
        _save_json(hook_state_path, hook_state)
        return {"injectSteps": inject_steps}

    if not bound_lead:
        if hook_state:
            _save_json(hook_state_path, hook_state)
        return {}

    owner = _read_owner(home, bound_lead)
    if owner and owner != conversation_id:
        if not hook_state.get("handed_off_notified"):
            hook_state["handed_off_notified"] = True
            _save_json(hook_state_path, hook_state)
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": (
                                f"[dev-lead 已交接] 大管家实例 `{bound_lead}` 已由新会话（{owner[:8]}）接管。"
                                "当前窗口不再拥有管理权且工具调用已被锁定，请简短告知用户并停止操作。"
                            )
                        }
                    }
                ]
            }
        _save_json(hook_state_path, hook_state)
        return {}

    prefs_path = home / "preferences.md"
    current_prefs_hash = hash_file(prefs_path)

    # If the Skill bound this conversation manually (after bare `/dev-lead`), adopt baseline unless a compact already happened.
    if hook_state.get("initialized_lead") != bound_lead:
        prior_cp = int(hook_state.get("last_checkpoint_step", -1))
        hook_state["initialized_lead"] = bound_lead
        hook_state["handed_off_notified"] = False
        if scan["max_checkpoint_step"] <= prior_cp:
            hook_state["last_checkpoint_step"] = scan["max_checkpoint_step"]
            hook_state["last_prefs_hash"] = current_prefs_hash
            _save_json(hook_state_path, hook_state)
            return {}

    last_cp = int(hook_state.get("last_checkpoint_step", -1))
    compacted = scan["max_checkpoint_step"] > last_cp
    prefs_changed = bool(current_prefs_hash) and current_prefs_hash != str(hook_state.get("last_prefs_hash", ""))

    if compacted:
        hook_state["last_checkpoint_step"] = scan["max_checkpoint_step"]
        hook_state["last_prefs_hash"] = current_prefs_hash
        inject_steps.append(
            {
                "systemMessage": {
                    "systemMessage": _build_recovery_message(
                        home=home,
                        lead_name=bound_lead,
                        conversation_id=conversation_id,
                        reason="compact",
                    )
                }
            }
        )
    elif prefs_changed:
        hook_state["last_prefs_hash"] = current_prefs_hash
        prefs_text = prefs_path.read_text(encoding="utf-8", errors="ignore").strip()
        inject_steps.append(
            {
                "systemMessage": {
                    "systemMessage": (
                        f"[dev-lead 全局偏好同步] `preferences.md` 已更新，请立即遵循以下最新全局规则：\n\n{prefs_text}"
                    )
                }
            }
        )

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
        inject_steps.append(
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {
                        "user_markdown": (
                            f"> 💡 `[{bound_lead}]` 当前上下文约 **{k_tokens}k tokens**，"
                            "建议发一句 `/compact` 轻装上阵（大管家状态与前缀会自动恢复）。"
                        )
                    },
                }
            }
        )

    _save_json(hook_state_path, hook_state)
    return {"injectSteps": inject_steps} if inject_steps else {}


def process_hook_payload(payload: dict[str, Any], home: Path | None = None) -> dict[str, Any]:
    resolved_home = home if home is not None else get_dev_lead_home()
    event = str(payload.get("hookEventName") or "").strip()
    if event == "PreToolUse" or (not event and isinstance(payload.get("toolCall"), dict)):
        return handle_pre_tool_use(payload, resolved_home)
    if event == "PreInvocation":
        return handle_pre_invocation(payload, resolved_home)
    return {}


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            print("{}")
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            print("{}")
            return 0
        result = process_hook_payload(payload)
        print(json.dumps(result, ensure_ascii=False))
    except Exception:
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
