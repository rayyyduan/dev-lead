"""Antigravity builtin Harness plugin (`PreInvocation` / `PreToolUse`)."""

from __future__ import annotations

from typing import Any

from plugins.harnesses.base import (
    EventKind,
    HarnessPlugin,
    NormalizedEvent,
    decode_tool_input,
    render_hook_config_spec,
    safe_int,
)
from plugins.harnesses.loader import read_sibling_harness_contrib

_CONTRIB = read_sibling_harness_contrib(__file__)
_ANTIGRAVITY_KEYS = frozenset(
    {
        "hookEventName",
        "artifactDirectoryPath",
        "conversationId",
        "lastUserInput",
        "toolCall",
        "invocationNum",
    }
)


class AntigravityPlugin(HarnessPlugin):
    """Native plugin for Antigravity hooks (supports KaTeX, user_markdown, and conversations rename)."""

    plugin_id = str(_CONTRIB.get("pluginId") or "builtin.harness-antigravity")
    name = str(_CONTRIB.get("harnessId") or "antigravity")
    aliases = tuple(_CONTRIB.get("aliases") or ("agy",))
    supports_katex = True
    supports_user_markdown = True
    supports_token_count = True
    supports_compact_event = False
    supports_native_session_api = True
    supports_pre_tool_use_matcher = True
    # Antigravity PreInvocation replays stale lastUserInput on background system-message wakeups.
    reuses_stale_user_input = True
    detect_priority = int(_CONTRIB.get("detectPriority", 10))
    install_order = int(_CONTRIB.get("installOrder", 10))
    _manifest_contrib = _CONTRIB

    def matches_payload(self, raw: dict[str, Any]) -> bool:
        return any(k in raw for k in _ANTIGRAVITY_KEYS)

    def detect_session_id(self, raw: dict[str, Any]) -> str:
        return str(raw.get("conversationId") or "").strip()

    def parse_event(self, raw: dict[str, Any]) -> NormalizedEvent:
        raw_event = str(raw.get("hookEventName") or "").strip()
        session_id = self.detect_session_id(raw)
        artifact_dir = str(raw.get("artifactDirectoryPath") or "").strip()
        cwd = str(raw.get("cwd") or "").strip()
        user_input = str(raw.get("lastUserInput") or "")
        transcript_path = str(raw.get("transcriptPath") or "").strip()
        invocation_num = safe_int(raw.get("invocationNum"), default=0)
        session_title = str(raw.get("conversationTitle") or raw.get("sessionTitle") or "").strip()

        tool_call = raw.get("toolCall") if isinstance(raw.get("toolCall"), dict) else {}
        tool_name = str(tool_call.get("name") or raw.get("toolName") or "").strip()
        if "args" in tool_call:
            raw_input = tool_call["args"]
        elif "arguments" in tool_call:
            raw_input = tool_call["arguments"]
        elif "input" in tool_call:
            raw_input = tool_call["input"]
        else:
            raw_input = raw.get("toolInput")
        tool_input = decode_tool_input(raw_input)

        kind: EventKind = "ignore"
        if session_id:
            if raw_event == "PreToolUse" or (not raw_event and bool(tool_call)):
                kind = "pre_tool"
            elif raw_event == "PreInvocation":
                kind = "pre_turn"

        return NormalizedEvent(
            harness=self.name,
            kind=kind,
            session_id=session_id,
            cwd=cwd,
            user_input=user_input,
            transcript_path=transcript_path,
            tool_name=tool_name,
            tool_input=tool_input,
            invocation_num=invocation_num,
            raw_event_name=raw_event,
            supports_katex=self.supports_katex,
            supports_user_markdown=self.supports_user_markdown,
            artifact_dir=artifact_dir,
            session_title=session_title,
        )

    def format_pre_invocation_output(
        self,
        inject_messages: list[str],
        user_notices: list[str] | None = None,
        *,
        raw_event_name: str = "",
        event_kind: str = "pre_turn",
    ) -> dict[str, Any]:
        del raw_event_name, event_kind
        steps: list[dict[str, Any]] = []
        for msg in inject_messages:
            if msg:
                steps.append({"systemMessage": {"systemMessage": msg}})
        for notice in user_notices or []:
            if notice:
                steps.append(
                    {
                        "systemMessage": {
                            "systemMessage": "",
                            "metadata": {"user_markdown": notice},
                        }
                    }
                )
        return {"injectSteps": steps} if steps else {}

    def format_pre_tool_use_output(self, decision: str, reason: str = "") -> dict[str, Any]:
        if str(decision or "").strip().upper() == "DENY" and reason:
            return {"decision": "deny", "reason": reason}
        return {}

    def format_rename_hint(
        self,
        title: str,
        *,
        session_id: str = "",
        confirm_cmd: str = "",
    ) -> str:
        sid_part = f"（`{session_id}`）" if session_id else ""
        confirm_part = (
            f" 确认改名生效后执行 `{confirm_cmd}` 记录状态（未确认前不会锁死标记）。"
            if confirm_cmd
            else ""
        )
        return (
            f"会话名牌（首次初始化/接管必做）：若当前会话标题尚不是 `{title}`，"
            f"请派轻量 flash 子代理读取 `conversations` skill 将当前会话{sid_part}"
            f"重命名为 `{title}` 并确认生效（若当前环境无改名工具则静默跳过）。{confirm_part}"
        )

    def hook_config_spec(self, hook_cmd: str) -> dict[str, Any]:
        spec = _CONTRIB.get("hookConfigSpec") if isinstance(_CONTRIB.get("hookConfigSpec"), dict) else {}
        return render_hook_config_spec(spec, self.name, hook_cmd)

    def _apply_transcript_entries(
        self,
        entries: list[tuple[int, dict[str, Any]]],
        result: dict[str, Any],
    ) -> None:
        for _line_num, obj in entries:
            step_idx = obj.get("step_index")
            step_num = int(step_idx) if isinstance(step_idx, int) and not isinstance(step_idx, bool) else -1
            step_type = obj.get("type")

            if step_type == "CHECKPOINT" and obj.get("status") == "DONE":
                if step_num >= result["max_checkpoint_step"]:
                    result["max_checkpoint_step"] = step_num
                    result["latest_context_tokens"] = 0
            elif step_type == "USER_INPUT":
                if step_num >= result["latest_user_step"]:
                    result["latest_user_step"] = step_num
                    result["latest_user_text"] = str(obj.get("content", ""))

            in_tok = safe_int(obj.get("input_tokens"), 0)
            cache_tok = safe_int(obj.get("cache_read_tokens"), 0)
            total_tok = in_tok + cache_tok
            if total_tok > 0 and step_type != "CHECKPOINT":
                result["latest_context_tokens"] = total_tok
