"""Claude Code builtin Harness plugin (`UserPromptSubmit` / `SessionStart` / `PreToolUse`)."""

from __future__ import annotations

from typing import Any

from plugins.harnesses.base import (
    EventKind,
    HarnessPlugin,
    NormalizedEvent,
    decode_tool_input,
    extract_text_content,
    render_hook_config_spec,
    safe_int,
)
from plugins.harnesses.loader import read_sibling_harness_contrib

_CONTRIB = read_sibling_harness_contrib(__file__)
_CLAUDE_EVENT_NAMES = frozenset(
    {
        "UserPromptSubmit",
        "SessionStart",
        "PreToolUse",
        "PreCompact",
        "PostToolUse",
        "SubagentStart",
        "SubagentStop",
        "Stop",
        "Notification",
    }
)


class ClaudePlugin(HarnessPlugin):
    """Plugin for Claude Code hooks (no KaTeX or user_markdown; degrades to cat-plain + additionalContext)."""

    plugin_id = str(_CONTRIB.get("pluginId") or "builtin.harness-claude")
    name = str(_CONTRIB.get("harnessId") or "claude")
    aliases = tuple(_CONTRIB.get("aliases") or ("claude-code", "claude_code", "claudecode"))
    supports_katex = False
    supports_user_markdown = False
    supports_token_count = True
    supports_compact_event = True
    supports_native_session_api = False
    supports_pre_tool_use_matcher = True
    reuses_stale_user_input = False
    detect_priority = int(_CONTRIB.get("detectPriority", 40))
    install_order = int(_CONTRIB.get("installOrder", 20))
    _manifest_contrib = _CONTRIB

    def matches_payload(self, raw: dict[str, Any]) -> bool:
        raw_event = str(raw.get("hook_event_name") or "").strip()
        if raw_event in _CLAUDE_EVENT_NAMES:
            return True
        return "session_id" in raw and any(
            k in raw for k in ("prompt", "tool_name", "tool_input", "transcript_path", "source", "hook_event_name")
        )

    def detect_session_id(self, raw: dict[str, Any]) -> str:
        return str(raw.get("session_id") or "").strip()

    def parse_event(self, raw: dict[str, Any]) -> NormalizedEvent:
        raw_event = str(raw.get("hook_event_name") or "").strip()
        session_id = self.detect_session_id(raw)
        cwd = str(raw.get("cwd") or "").strip()
        user_input = str(raw.get("prompt") or "")
        transcript_path = str(raw.get("transcript_path") or "").strip()
        tool_name = str(raw.get("tool_name") or "").strip()
        tool_input = decode_tool_input(raw.get("tool_input"))
        session_title = str(raw.get("session_title") or "").strip()

        kind: EventKind = "ignore"
        if session_id:
            if raw_event == "UserPromptSubmit":
                kind = "pre_turn"
            elif raw_event == "PreToolUse" or (not raw_event and bool(tool_name)):
                kind = "pre_tool"
            elif raw_event == "SessionStart":
                if str(raw.get("source") or "").strip().lower() == "compact":
                    kind = "post_compact"

        return NormalizedEvent(
            harness=self.name,
            kind=kind,
            session_id=session_id,
            cwd=cwd,
            user_input=user_input,
            transcript_path=transcript_path,
            tool_name=tool_name,
            tool_input=tool_input,
            invocation_num=0,
            raw_event_name=raw_event,
            supports_katex=self.supports_katex,
            supports_user_markdown=self.supports_user_markdown,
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
        parts = [m for m in (*inject_messages, *(user_notices or [])) if m]
        if not parts:
            return {}
        event_name = raw_event_name or ("SessionStart" if event_kind == "post_compact" else "UserPromptSubmit")
        return {
            "hookSpecificOutput": {
                "hookEventName": event_name,
                "additionalContext": "\n\n".join(parts),
            }
        }

    def format_pre_tool_use_output(self, decision: str, reason: str = "") -> dict[str, Any]:
        if str(decision or "").strip().upper() == "DENY" and reason:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        return {}

    def format_rename_hint(
        self,
        title: str,
        *,
        session_id: str = "",
        confirm_cmd: str = "",
    ) -> str:
        del session_id
        confirm_part = f" 改名完成后可执行 `{confirm_cmd}` 记录状态。" if confirm_cmd else ""
        return (
            f"会话名牌（按端支持）：Claude Code 暂不支持 Hook 自动改名，"
            f"建议用户执行 `/rename {title}` 设置会话标题；无需改名可直接跳过。{confirm_part}"
        )

    def hook_config_spec(self, hook_cmd: str) -> dict[str, Any]:
        spec = _CONTRIB.get("hookConfigSpec") if isinstance(_CONTRIB.get("hookConfigSpec"), dict) else {}
        return render_hook_config_spec(spec, self.name, hook_cmd)

    def _apply_transcript_entries(
        self,
        entries: list[tuple[int, dict[str, Any]]],
        result: dict[str, Any],
    ) -> None:
        for line_num, obj in entries:
            entry_type = str(obj.get("type") or "").strip()
            subtype = str(obj.get("subtype") or "").strip()

            if entry_type in ("summary", "compact_boundary") or (
                entry_type == "system" and subtype == "compact_boundary"
            ):
                if line_num >= result["max_checkpoint_step"]:
                    result["max_checkpoint_step"] = line_num
                    result["latest_context_tokens"] = 0
                continue

            if entry_type == "user" and not obj.get("isMeta"):
                msg = obj.get("message")
                content = msg.get("content") if isinstance(msg, dict) else obj.get("content")
                text = extract_text_content(content).strip()
                if text and line_num >= result["latest_user_step"]:
                    result["latest_user_step"] = line_num
                    result["latest_user_text"] = text

            msg = obj.get("message")
            usage = msg.get("usage") if isinstance(msg, dict) and isinstance(msg.get("usage"), dict) else None
            if usage is None and isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            if usage is not None:
                in_tok = safe_int(usage.get("input_tokens"), 0)
                cache_read = safe_int(usage.get("cache_read_input_tokens", usage.get("cache_read_tokens")), 0)
                cache_create = safe_int(usage.get("cache_creation_input_tokens"), 0)
                total_tok = in_tok + cache_read + cache_create
                if total_tok > 0:
                    result["latest_context_tokens"] = total_tok
