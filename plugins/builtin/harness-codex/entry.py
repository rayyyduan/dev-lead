"""OpenAI Codex builtin Harness plugin (`UserPromptSubmit` / `SessionStart` / `PreToolUse`)."""

from __future__ import annotations

import os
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
_CODEX_KEYS = frozenset({"thread_id", "codex_thread_id", "rollout_path", "turn_id"})
_CLAUDE_DISTINCT_EVENTS = frozenset(
    {"UserPromptSubmit", "SessionStart", "PreToolUse", "PreCompact", "PostToolUse", "Stop"}
)


def _extract_codex_token_count(obj: dict[str, Any]) -> int:
    """Extract current context token count from Codex rollout `token_count` events."""
    if isinstance(obj.get("context_tokens"), int) and not isinstance(obj.get("context_tokens"), bool):
        return obj["context_tokens"]

    usage: dict[str, Any] = obj
    info = obj.get("info")
    if isinstance(info, dict):
        if isinstance(info.get("last_token_usage"), dict):
            usage = info["last_token_usage"]
        elif isinstance(info.get("total_token_usage"), dict):
            usage = info["total_token_usage"]
        else:
            usage = info
    elif isinstance(obj.get("usage"), dict):
        usage = obj["usage"]

    in_tok = safe_int(usage.get("input_tokens"), 0)
    cache_read = safe_int(usage.get("cache_read_tokens"), 0)
    cached_in = safe_int(usage.get("cached_input_tokens"), 0)
    if cache_read > 0:
        return in_tok + cache_read
    if in_tok > 0:
        return (in_tok + cached_in) if cached_in > in_tok else in_tok
    if cached_in > 0:
        return cached_in
    return safe_int(usage.get("total_tokens"), 0)


class CodexPlugin(HarnessPlugin):
    """Plugin for OpenAI Codex hooks and rollout transcripts (degrades KaTeX to cat-plain)."""

    plugin_id = str(_CONTRIB.get("pluginId") or "builtin.harness-codex")
    name = str(_CONTRIB.get("harnessId") or "codex")
    aliases = tuple(_CONTRIB.get("aliases") or ("openai-codex",))
    supports_katex = False
    supports_user_markdown = False
    supports_token_count = True
    supports_compact_event = True
    supports_native_session_api = False
    supports_pre_tool_use_matcher = True
    reuses_stale_user_input = False
    detect_priority = int(_CONTRIB.get("detectPriority", 30))
    install_order = int(_CONTRIB.get("installOrder", 40))
    _manifest_contrib = _CONTRIB

    def matches_payload(self, raw: dict[str, Any]) -> bool:
        if any(k in raw for k in _CODEX_KEYS):
            return True
        tp = str(raw.get("transcript_path") or "").strip().replace("\\", "/")
        tp_base = tp.rsplit("/", 1)[-1].lower() if tp else ""
        if tp_base.startswith("rollout-") and tp_base.endswith(".jsonl"):
            return True
        env_thread = os.environ.get("CODEX_THREAD_ID", "").strip()
        if not env_thread:
            return False
        raw_event = str(raw.get("hook_event_name") or "").strip()
        payload_sid = str(raw.get("session_id") or "").strip()
        if raw_event in _CLAUDE_DISTINCT_EVENTS and payload_sid and payload_sid != env_thread:
            return False
        return True

    def detect_session_id(self, raw: dict[str, Any]) -> str:
        return str(
            raw.get("thread_id")
            or raw.get("codex_thread_id")
            or raw.get("session_id")
            or os.environ.get("CODEX_THREAD_ID")
            or ""
        ).strip()

    def parse_event(self, raw: dict[str, Any]) -> NormalizedEvent:
        raw_event = str(raw.get("hook_event_name") or raw.get("event") or raw.get("type") or "").strip()
        session_id = self.detect_session_id(raw)
        cwd = str(raw.get("cwd") or raw.get("workdir") or "").strip()
        transcript_path = str(raw.get("transcript_path") or raw.get("rollout_path") or "").strip()
        session_title = str(raw.get("thread_title") or raw.get("session_title") or "").strip()

        tool_call = raw.get("tool_call") if isinstance(raw.get("tool_call"), dict) else {}
        tool_name = str(raw.get("tool_name") or tool_call.get("name") or "").strip()
        if "tool_input" in raw:
            raw_ti = raw["tool_input"]
        elif "args" in tool_call:
            raw_ti = tool_call["args"]
        elif "arguments" in tool_call:
            raw_ti = tool_call["arguments"]
        else:
            raw_ti = {}
        tool_input = decode_tool_input(raw_ti)

        raw_prompt = raw.get("prompt")
        if raw_prompt is None:
            raw_prompt = raw.get("user_prompt")
        if raw_prompt is None:
            raw_prompt = raw.get("user_input")
        user_input = str(raw_prompt or "")

        kind: EventKind = "ignore"
        if session_id:
            ev_lower = raw_event.lower()
            if ev_lower in ("pretooluse", "pre_tool_use", "pre_tool"):
                kind = "pre_tool"
            elif ev_lower in ("context_compacted", "post_compact"):
                kind = "post_compact"
            elif ev_lower in ("sessionstart", "session_start"):
                if str(raw.get("source") or "").strip().lower() == "compact":
                    kind = "post_compact"
            elif ev_lower in ("userpromptsubmit", "user_prompt_submit", "pre_turn"):
                kind = "pre_turn"
            elif not raw_event:
                if tool_name or tool_call:
                    kind = "pre_tool"
                elif raw_prompt is not None or user_input:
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
        event_name = str(raw_event_name or "").strip() or (
            "SessionStart" if event_kind == "post_compact" else "UserPromptSubmit"
        )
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
        confirm_part = f" 若已手动标记可执行 `{confirm_cmd}` 记录状态。" if confirm_cmd else ""
        return (
            f"会话名牌（按端降级提示）：Codex 暂不支持 Hook 自动改名，"
            f"可按需在客户端将当前线程标识为 `{title}`；不支持则静默跳过。{confirm_part}"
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
            top_type = str(obj.get("type") or "").strip()
            if top_type == "token_usage_record" and isinstance(obj.get("payload"), dict):
                tok = _extract_codex_token_count(obj["payload"])
                if tok > 0:
                    result["latest_context_tokens"] = tok
                continue

            inner = (
                obj["payload"]
                if top_type == "event_msg" and isinstance(obj.get("payload"), dict)
                else obj
            )
            ev_type = str(inner.get("type") or "").strip()

            if ev_type in ("context_compacted", "compacted"):
                if line_num >= result["max_checkpoint_step"]:
                    result["max_checkpoint_step"] = line_num
                    result["latest_context_tokens"] = 0
            elif ev_type == "user_message":
                text = str(inner.get("message") or inner.get("content") or "").strip()
                if text and line_num >= result["latest_user_step"]:
                    result["latest_user_step"] = line_num
                    result["latest_user_text"] = text
            elif ev_type == "item_completed" and isinstance(inner.get("item"), dict):
                item = inner["item"]
                item_type = str(item.get("type") or "").strip().lower()
                if item_type in ("usermessage", "user_message"):
                    raw_content = item.get("content") if "content" in item else item.get("message")
                    text = extract_text_content(raw_content).strip()
                    if text and line_num >= result["latest_user_step"]:
                        result["latest_user_step"] = line_num
                        result["latest_user_text"] = text
            elif ev_type == "token_count":
                tok = _extract_codex_token_count(inner)
                if tok > 0:
                    result["latest_context_tokens"] = tok
