"""In-memory, zero-IO turn budget & first-lookup dispatch guard for `dev-lead`.

Absorbs MiniMax Bunny's `first-lookup-dispatch-check.ts` and `round-budget.ts`:
  - Free coordination/status tools vs. noisy counted tools classification.
  - One-shot soft reminder on pre-dispatch heavy work (full tests, builds, wide
    searches, historical surveys, media-making skills); hard-exempts doc reads.
  - Thread-safe bounded LRU `TurnBudgetTracker` keyed by `(lead_name, session_id)`
    with tiered soft/hard thresholds (3/4 and 6), error-pivot, and silent-close guard.
"""

from __future__ import annotations

import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

DEFAULT_SOFT_WARN_AT = 3
DEFAULT_REVIEW_WARN_AT = 4
DEFAULT_HARD_BLOCK_AT = 6
DEFAULT_MAX_SESSIONS = 512
SAME_ERROR_PIVOT_THRESHOLD = 2
TOTAL_ERROR_PIVOT_THRESHOLD = 3
ENV_TURN_GUARD_MODE = "DEV_LEAD_TURN_GUARD"

_DISPATCH_TOOLS = frozenset({"invoke_subagent", "send_message", "dispatch_agent", "spawn_agent", "task", "agent", "assignment_create", "assignment_send"})
_FREE_EXACT_TOOLS = frozenset({
    "update_focus", "update_steps", "manage_subagents", "define_subagent", "ask_question", "ask_user_question",
    "notify_user", "send_to_user", "todo_write", "todowrite", "task_boundary", "manage_task", "schedule",
    "swarm", "remember", "list_plugin_accounts", "assignment_summary", "assignment_claim_verdict",
}) | _DISPATCH_TOOLS
_FREE_WORKING_STATE_ACTIONS = frozenset({"add", "update", "close"})
_SHELL_TOOLS = frozenset({"run_command", "bash", "shell", "exec", "terminal", "execute_command", "command", "powershell", "pwsh", "exec_command", "unified_exec", "run_code"})
_LIGHT_READ_TOOLS = frozenset({"read", "read_file", "view_file", "view_file_outline", "view_code_item", "open_file", "list_dir"})
_SKILL_TOOLS = frozenset({"skill", "use_skill", "load_skill"})

_SHELL_COMPOUND_RE = re.compile(r"[;\n`|<>]|&&|\|\||\$\(")
_FREE_SHELL_RE = re.compile(
    r"^(?:git(?:\s+-C\s+\S+)?\s+(?:status|rev-parse|symbolic-ref|branch\s+--show-current|diff\s+--(?:stat|name-only|name-status))\b"
    r"|python3?(?:\.\d+)?\s+(?:\S*[/\\])?(?:core|runtime)[/\\]cli\.py\b|dev-lead\b|(?:pwd|whoami|hostname|date|uname)\b)",
    re.IGNORECASE,
)
_WIDE_SEARCH_RE = re.compile(r"\b(?:rg|ripgrep|ag|fd)\s+|\bgrep\s+(?:-[A-Za-z]*[rR][A-Za-z]*|--recursive)\b|\bfind\s+\S+\s+-[A-Za-z]+", re.IGNORECASE)
_SURVEY_CMD_RE = re.compile(r"\b(?:git|glab|gh|curl|http|wget|[a-z][a-z0-9._-]*-cli)\s+[a-z-]", re.IGNORECASE)
_SURVEY_TOOL_RE = re.compile(r"\btools\.(?:bash|read|grep|glob|web_fetch|web_search)\s*\(")
_SURVEY_TIME_RE = re.compile(r"--(?:since|after|until|before)\b|\b(?:since|until|after|before)=|\b(?:updated|merged|created)_(?:after|before)\b|\b20\d{2}-\d{2}-\d{2}\b")
_SURVEY_HISTORY_RE = re.compile(r"--state[= ]merged\b|--merged\b|state=merged|\bgit\s+tag\b|\btag\s+list\b|\brelease\s+list\b|refs/tags|--tags\b")
_DELIVERABLE_KIND_RE = re.compile(r"image|video|music|audio|speech|voice|poster|presentation|sticker", re.IGNORECASE)
_DELIVERABLE_MAKING_RE = re.compile(r"generat|creator|creater|maker", re.IGNORECASE)
_DELIVERABLE_DIRECT_RE = re.compile(r"^(?:tts|text-to-speech)\b", re.IGNORECASE)
_READABLE_DOC_FORMAT_RE = re.compile(r"ppt|slide|deck|docx|\bword\b|pdf|xlsx|excel|sheet", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")

_NON_RUNNER_VERBS = (
    r"cat|head|tail|less|more|ls|ll|cd|pwd|echo|printf|mkdir|rmdir|rm|mv|cp|touch|chmod|chown|stat|file|wc"
    r"|grep|rg|ag|find|fd|sed|awk|diff|git|open|code|vim|vi|nano|which|type|man|help|env|export|set|unset|true|false|test"
)
_CLI_RUNNER_PREFIX = rf"(?:^|[;&|()]|&&|\|\|)\s*(?:\.?[/\\])?(?:[a-zA-Z0-9._-]+[/\\])*(?!(?:{_NON_RUNNER_VERBS})\b)[a-z][a-z0-9._-]{{1,24}}"

_SHELL_HEAVY_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("heavy_test", re.compile(
        rf"\b(?:unittest\s+discover|pytest|py\.test|jest|vitest|mocha)\b|\bnode\s+--test\b"
        rf"|{_CLI_RUNNER_PREFIX}\s+(?:run\s+)?test\b",
        re.IGNORECASE,
    ), "首轮重活提醒：主对话尚未派发子代理即运行全量/重型测试，建议用 `invoke_subagent` 外包执行并回传简报（本轮仅提醒一次）。"),
    ("heavy_build", re.compile(
        rf"\b(?:cmake\s+--build|webpack|tsc|make(?:\s+(?:all|build|dist|release))?(?:\s|$))"
        rf"|{_CLI_RUNNER_PREFIX}\s+(?:(?:run|compose)\s+)?(?:build|assemble[a-z0-9_-]*|bundle|compile|package|check|clippy)\b",
        re.IGNORECASE,
    ), "首轮重活提醒：主对话尚未派发子代理即执行构建/打包命令，建议用 `invoke_subagent` 外包执行，保持主会话清爽（本轮仅提醒一次）。"),
)
_EXTRA_SHELL_HEAVY_RULES: list[tuple[str, re.Pattern[str], str]] = []


def register_first_lookup_rule(kind: str, pattern: str | re.Pattern[str], reason: str) -> None:
    """Allow plugins or configuration to register extra pre-dispatch heavy command rules."""
    compiled = pattern if isinstance(pattern, re.Pattern) else re.compile(str(pattern), re.IGNORECASE)
    _EXTRA_SHELL_HEAVY_RULES.append((str(kind).strip() or "heavy_custom", compiled, str(reason)))


def _norm_tool_name(tool_name: str) -> str:
    return str(tool_name or "").strip().lower()


def _extract_str_field(tool_input: Any, *keys: str) -> str:
    if isinstance(tool_input, dict):
        for key in keys:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _extract_command(tool_input: Any) -> str:
    return tool_input.strip() if isinstance(tool_input, str) else _extract_str_field(tool_input, "CommandLine", "command", "cmd", "script", "code", "input")


def is_counted_tool(tool_name: str, tool_input: Any = None) -> bool:
    """Return True if the tool call counts against main-turn noise budget."""
    low = _norm_tool_name(tool_name)
    if not low or low in _FREE_EXACT_TOOLS or low.startswith("devlead_") or "_devlead_" in low or "__devlead_" in low:
        return False
    if low == "working_state":
        return _extract_str_field(tool_input, "action", "Action").lower() not in _FREE_WORKING_STATE_ACTIONS
    if low in _SHELL_TOOLS:
        cmd = _extract_command(tool_input)
        return not (cmd and len(cmd) <= 240 and not _SHELL_COMPOUND_RE.search(cmd) and _FREE_SHELL_RE.match(cmd))
    return True


def classify_first_lookup(tool_name: str, tool_input: Any = None) -> dict[str, str] | None:
    """Detect obvious heavy work on a pre-dispatch turn; return None for exempt/light calls."""
    low = _norm_tool_name(tool_name)
    if not low or low in _LIGHT_READ_TOOLS or not is_counted_tool(low, tool_input):
        return None
    if low in _SKILL_TOOLS:
        name = _extract_str_field(tool_input, "name", "skill", "skill_name")
        if not name or _READABLE_DOC_FORMAT_RE.search(name):
            return None
        own = name.rsplit(":", 1)[-1]
        if _DELIVERABLE_DIRECT_RE.search(own) or (_DELIVERABLE_KIND_RE.search(own) and _DELIVERABLE_MAKING_RE.search(own)):
            return {"kind": "deliverable", "reason": f"首轮重活提醒：检测到直接加载制作类 skill（{name}），建议先通过 `invoke_subagent` 外包给子代理执行；若仅轻查可直接继续（本轮仅提醒一次）。"}
        return None
    cmd = _extract_command(tool_input) if low in _SHELL_TOOLS else ""
    if not cmd:
        return None
    for kind, pattern, reason in (*_SHELL_HEAVY_RULES, *_EXTRA_SHELL_HEAVY_RULES):
        if pattern.search(cmd):
            return {"kind": kind, "reason": reason}
    if (len(_SURVEY_CMD_RE.findall(cmd)) >= 2 or len(_SURVEY_TOOL_RE.findall(cmd)) >= 2) and (
        _SURVEY_TIME_RE.search(cmd) or _SURVEY_HISTORY_RE.search(cmd)
    ):
        return {"kind": "survey", "reason": "首轮重活提醒：检测到跨时间窗或历史态的多命令巡检，建议通过 `invoke_subagent` 派发调研子代理完成（本轮仅提醒一次）。"}
    if _WIDE_SEARCH_RE.search(cmd):
        return {"kind": "wide_search", "reason": "首轮重活提醒：主对话尚未派发子代理即执行大范围搜索，建议通过 `invoke_subagent` 派发只读侦察子代理汇总结论（本轮仅提醒一次）。"}
    return None


def _normalize_error_sig(tool_name: str, error_key: str, error_message: str) -> str:
    raw = str(error_key or "").strip() or str(error_message or "").strip()
    return _WHITESPACE_RE.sub(" ", raw).lower()[:120] if raw else (_norm_tool_name(tool_name) or "unknown_error")


@dataclass
class _TurnState:
    turn_key: str = ""
    is_review_turn: bool = False
    counted_calls: int = 0
    free_calls: int = 0
    blocked_calls: int = 0
    dispatched: bool = False
    dispatch_count: int = 0
    first_dispatch_at: int | None = None
    first_lookup_warned: bool = False
    first_lookup_kind: str | None = None
    soft_warned: bool = False
    silent_close_warned: bool = False
    concluded_reviews: int = 0
    consecutive_errors: int = 0
    same_error_streak: int = 0
    last_error_sig: str = ""
    total_errors: int = 0


class TurnBudgetTracker:
    """Thread-safe in-memory bounded LRU tracker for per-session turn guard state."""

    def __init__(self, *, soft_warn_at: int = DEFAULT_SOFT_WARN_AT, review_warn_at: int = DEFAULT_REVIEW_WARN_AT, hard_block_at: int = DEFAULT_HARD_BLOCK_AT, hard_block: bool | None = None, max_sessions: int = DEFAULT_MAX_SESSIONS) -> None:
        self._soft_warn_at, self._review_warn_at = max(1, int(soft_warn_at)), max(1, int(review_warn_at))
        self._hard_block_at, self._hard_block = max(1, int(hard_block_at)), hard_block
        self._max_sessions = max(1, int(max_sessions))
        self._lock = threading.Lock()
        self._sessions: OrderedDict[tuple[str, str], _TurnState] = OrderedDict()

    @staticmethod
    def _parse_mode(raw: str) -> str:
        low = raw.strip().lower()
        return "hard" if low == "hard" else ("off" if low in ("off", "0", "false", "disabled") else "soft")

    def _mode(self, turn_guard_mode: str | None = None) -> str:
        if turn_guard_mode is not None and str(turn_guard_mode).strip():
            return self._parse_mode(str(turn_guard_mode))
        if self._hard_block is not None:
            return "hard" if self._hard_block else "soft"
        return self._parse_mode(os.environ.get(ENV_TURN_GUARD_MODE, ""))

    @staticmethod
    def _key(lead_name: str, session_id: str) -> tuple[str, str]:
        return (str(lead_name or "").strip(), str(session_id or "").strip())

    def _put_locked(self, key: tuple[str, str], state: _TurnState) -> _TurnState:
        self._sessions[key] = state
        self._sessions.move_to_end(key)
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)
        return state

    def _get_or_create_locked(self, key: tuple[str, str]) -> _TurnState:
        state = self._sessions.get(key)
        if state is not None:
            self._sessions.move_to_end(key)
            return state
        return self._put_locked(key, _TurnState())

    @staticmethod
    def _mark_dispatched_locked(state: _TurnState) -> None:
        if not state.dispatched:
            state.first_dispatch_at = state.counted_calls
        state.dispatched = True
        state.dispatch_count += 1

    @staticmethod
    def _pivot_info(state: _TurnState) -> tuple[bool, str]:
        if state.same_error_streak >= SAME_ERROR_PIVOT_THRESHOLD:
            return True, f"同一错误已连续出现 {state.same_error_streak} 次（{state.last_error_sig}），建议立即换路排查或外包子代理，不要原地重复重试。"
        if state.consecutive_errors >= TOTAL_ERROR_PIVOT_THRESHOLD:
            return True, f"工具调用已连续失败 {state.consecutive_errors} 次，建议停手切换方案或派子代理定位根因。"
        return False, ""

    def _snapshot_locked(self, key: tuple[str, str], state: _TurnState) -> dict[str, Any]:
        pivot, pivot_hint = self._pivot_info(state)
        return {
            "lead_name": key[0], "session_id": key[1], "turn_key": state.turn_key, "mode": self._mode(),
            "is_review_turn": state.is_review_turn, "counted_calls": state.counted_calls, "free_calls": state.free_calls,
            "blocked_calls": state.blocked_calls, "dispatched": state.dispatched, "dispatch_count": state.dispatch_count,
            "first_dispatch_at": state.first_dispatch_at, "first_lookup_warned": state.first_lookup_warned,
            "first_lookup_kind": state.first_lookup_kind, "soft_warned": state.soft_warned,
            "silent_close_warned": state.silent_close_warned, "concluded_reviews": state.concluded_reviews,
            "consecutive_errors": state.consecutive_errors, "same_error_streak": state.same_error_streak,
            "total_errors": state.total_errors, "pivot_recommended": pivot, "pivot_hint": pivot_hint,
        }

    def reset_turn(self, lead_name: str, session_id: str, turn_key: str = "", *, is_review_turn: bool = False) -> dict[str, Any]:
        key = self._key(lead_name, session_id)
        with self._lock:
            return self._snapshot_locked(key, self._put_locked(key, _TurnState(turn_key=str(turn_key or ""), is_review_turn=bool(is_review_turn))))

    def record_subagent_dispatch(self, lead_name: str, session_id: str, *, tool_name: str = "invoke_subagent") -> dict[str, Any]:
        del tool_name
        key = self._key(lead_name, session_id)
        with self._lock:
            state = self._get_or_create_locked(key)
            self._mark_dispatched_locked(state)
            return self._snapshot_locked(key, state)

    def record_review_conclusion(self, lead_name: str, session_id: str) -> dict[str, Any]:
        key = self._key(lead_name, session_id)
        with self._lock:
            state = self._get_or_create_locked(key)
            state.concluded_reviews += 1
            state.is_review_turn = True
            return self._snapshot_locked(key, state)

    def check_pre_tool(
        self, lead_name: str, session_id: str, tool_name: str, tool_input: Any = None,
        *, turn_key: str | None = None, is_review_turn: bool | None = None,
        turn_guard_mode: str | None = None,
    ) -> dict[str, Any]:
        """Pure in-memory PreToolUse check; returns action in {'allow', 'warn', 'deny'}."""
        key, low = self._key(lead_name, session_id), _norm_tool_name(tool_name)
        counted, is_dispatch, mode = is_counted_tool(low, tool_input), (low in _DISPATCH_TOOLS), self._mode(turn_guard_mode)
        with self._lock:
            state = self._get_or_create_locked(key)
            if turn_key is not None:
                tk = str(turn_key)
                if state.turn_key and tk != state.turn_key:
                    state = self._put_locked(key, _TurnState(turn_key=tk, is_review_turn=bool(is_review_turn)))
                elif not state.turn_key:
                    state.turn_key = tk
            if is_review_turn is not None:
                state.is_review_turn = bool(is_review_turn)

            pivot, pivot_hint = self._pivot_info(state)
            if not counted:
                state.free_calls += 1
                if is_dispatch:
                    self._mark_dispatched_locked(state)
                return self._result("allow", None, "", state, mode, pivot, pivot_hint)
            if mode == "off":
                state.counted_calls += 1
                return self._result("allow", None, "", state, mode, pivot, pivot_hint)

            next_count = state.counted_calls + 1
            if mode == "hard" and next_count >= self._hard_block_at:
                state.blocked_calls += 1
                return self._result("deny", "turn_budget_hard_block", f"主对话回合预算已达硬上限（{self._hard_block_at} 次计费调用），请立即收口汇报或改用 `invoke_subagent` 外包后续重活。", state, mode, pivot, pivot_hint)

            state.counted_calls = next_count
            if not state.dispatched and not state.first_lookup_warned:
                first_match = classify_first_lookup(low, tool_input)
                if first_match is not None:
                    state.first_lookup_warned, state.first_lookup_kind = True, first_match["kind"]
                    return self._result("warn", "first_lookup_heavy", first_match["reason"], state, mode, pivot, pivot_hint, first_lookup_kind=first_match["kind"])

            warn_threshold = self._review_warn_at if state.is_review_turn else self._soft_warn_at
            if next_count >= self._hard_block_at:
                state.soft_warned = True
                reason = f"本轮计费工具已达 {next_count}/{self._hard_block_at} 次（soft 模式未阻断），请尽快收口或派子代理处理重活。"
                return self._result("warn", "turn_budget_limit_soft", f"{reason} {pivot_hint}".strip(), state, mode, pivot, pivot_hint)
            if next_count >= warn_threshold:
                first_soft, state.soft_warned = (not state.soft_warned), True
                reason = f"本轮计费工具已用 {next_count} 次（软阈值 {warn_threshold}，上限 {self._hard_block_at}），建议尽快收口或通过 `invoke_subagent` 外包重活。"
                return self._result("warn", "turn_budget_soft_warn", f"{reason} {pivot_hint}".strip(), state, mode, pivot, pivot_hint, first_warn=first_soft)
            if pivot:
                return self._result("warn", "consecutive_errors_pivot", pivot_hint, state, mode, pivot, pivot_hint)
            return self._result("allow", None, "", state, mode, pivot, pivot_hint)

    @staticmethod
    def _result(action: str, rule: str | None, reason: str, state: _TurnState, mode: str, pivot: bool, pivot_hint: str, **extra: Any) -> dict[str, Any]:
        return {
            "action": action, "rule": rule, "reason": reason, "mode": mode, "counted_calls": state.counted_calls,
            "free_calls": state.free_calls, "blocked_calls": state.blocked_calls, "dispatched": state.dispatched,
            "pivot_recommended": pivot, "pivot_hint": pivot_hint, **extra,
        }

    def record_tool_result(
        self, lead_name: str, session_id: str, tool_name: str = "", *, ok: bool = True, error_key: str = "", error_message: str = "",
    ) -> dict[str, Any]:
        key = self._key(lead_name, session_id)
        with self._lock:
            state = self._get_or_create_locked(key)
            if ok:
                state.consecutive_errors = state.same_error_streak = 0
                state.last_error_sig = ""
            else:
                state.total_errors += 1
                state.consecutive_errors += 1
                sig = _normalize_error_sig(tool_name, error_key, error_message)
                state.same_error_streak = (state.same_error_streak + 1) if sig == state.last_error_sig else 1
                state.last_error_sig = sig
            return self._snapshot_locked(key, state)

    def snapshot(self, lead_name: str, session_id: str) -> dict[str, Any]:
        key = self._key(lead_name, session_id)
        with self._lock:
            state = self._sessions.get(key)
            if state is None:
                return self._snapshot_locked(key, _TurnState())
            self._sessions.move_to_end(key)
            return self._snapshot_locked(key, state)

    def check_silent_close(self, lead_name: str, session_id: str, has_final_summary: bool, *, has_concluded_review: bool = False) -> dict[str, Any]:
        """Detect closing a substantive/reviewed turn without a user-visible final summary."""
        key = self._key(lead_name, session_id)
        with self._lock:
            state = self._sessions.get(key)
            needs_delivery = (not has_final_summary) and bool(
                has_concluded_review or (state is not None and (state.concluded_reviews or state.is_review_turn or state.dispatched or state.counted_calls))
            )
            if not needs_delivery:
                return {"silent_close": False, "action": "allow", "rule": None, "reason": ""}
            state = self._get_or_create_locked(key) if state is None else state
            if state.silent_close_warned:
                return {"silent_close": False, "already_warned": True, "action": "allow", "rule": None, "reason": ""}
            state.silent_close_warned = True
            return {
                "silent_close": True, "already_warned": False, "action": "warn", "rule": "silent_close_guard",
                "reason": "本轮已完成子代理调度、工具执行或审查结单，但尚未向用户输出最终总结；请用简洁人话交代结论、风险与下一步后再结束回合。",
            }

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)


_DEFAULT_TRACKER = TurnBudgetTracker()


def check_silent_close(lead_name: str, session_id: str, has_final_summary: bool, *, tracker: TurnBudgetTracker | None = None, has_concluded_review: bool = False) -> dict[str, Any]:
    """Module-level helper delegating silent-close detection to a TurnBudgetTracker."""
    return (tracker or _DEFAULT_TRACKER).check_silent_close(lead_name, session_id, has_final_summary, has_concluded_review=has_concluded_review)
