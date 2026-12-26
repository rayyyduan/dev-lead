"""Cursor builtin Harness plugin (`beforeSubmitPrompt` / `sessionStart` / `preToolUse`)."""

from __future__ import annotations

from typing import Any

from plugins.harnesses.base import (
    EventKind,
    HarnessPlugin,
    NormalizedEvent,
    decode_tool_input,
    extract_text_content,
    render_hook_config_spec,
)
from plugins.harnesses.loader import read_sibling_harness_contrib

_CONTRIB = read_sibling_harness_contrib(__file__)
_CURSOR_EVENT_NAMES = frozenset(
    {
        "beforeSubmitPrompt",
        "preToolUse",
        "afterFileEdit",
        "beforeShellExecution",
        "beforeMCPExecution",
        "beforeReadFile",
        "afterTabFileEdit",
        "preCompact",
        "sessionStart",
        "stop",
    }
)


class CursorPlugin(HarnessPlugin):
    """Plugin for Cursor hooks (no KaTeX or user_markdown; degrades to cat-plain + additional_context)."""

    plugin_id = str(_CONTRIB.get("pluginId") or "builtin.harness-cursor")
    name = str(_CONTRIB.get("harnessId") or "cursor")
    aliases = tuple(_CONTRIB.get("aliases") or ("cursor-ide",))
    supports_katex = False
    supports_user_markdown = False
    supports_token_count = False
    supports_compact_event = True
    supports_native_session_api = False
    supports_pre_tool_use_matcher = False
    reuses_stale_user_input = False
    detect_priority = int(_CONTRIB.get("detectPriority", 20))
    install_order = int(_CONTRIB.get("installOrder", 30))
    _manifest_contrib = _CONTRIB

    def matches_payload(self, raw: dict[str, Any]) -> bool:
        raw_event = str(raw.get("hook_event_name") or "").strip()
        return (
            raw_event in _CURSOR_EVENT_NAMES
            or "conversation_id" in raw
            or "workspace_roots" in raw
            or "cursor_version" in raw
        )

    def detect_session_id(self, raw: dict[str, Any]) -> str:
        return str(raw.get("conversation_id") or raw.get("session_id") or "").strip()

    def parse_event(self, raw: dict[str, Any]) -> NormalizedEvent:
        raw_event = str(raw.get("hook_event_name") or "").strip()
        session_id = self.detect_session_id(raw)

        cwd = ""
        roots = raw.get("workspace_roots")
        if isinstance(roots, list):
            for entry in roots:
                cand = str(entry or "").strip()
                if cand:
                    cwd = cand
                    break
        if not cwd:
            cwd = str(raw.get("cwd") or "").strip()

        user_input = str(raw.get("prompt") or "")
        transcript_path = str(raw.get("transcript_path") or "").strip()
        tool_name = str(raw.get("tool_name") or raw.get("toolName") or "").strip()
        if "tool_input" in raw:
            raw_ti = raw["tool_input"]
        elif "toolInput" in raw:
            raw_ti = raw["toolInput"]
        elif "parameters" in raw:
            raw_ti = raw["parameters"]
        else:
            raw_ti = {}
        tool_input = decode_tool_input(raw_ti)
        session_title = str(raw.get("conversation_title") or "").strip()

        kind: EventKind = "ignore"
        if session_id:
            if raw_event == "beforeSubmitPrompt":
                kind = "pre_turn"
            elif raw_event == "preToolUse":
                kind = "pre_tool"
            elif raw_event == "sessionStart":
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
        raw_name = str(raw_event_name or "").strip()
        is_before_submit = raw_name == "beforeSubmitPrompt" or (
            event_kind == "pre_turn" and raw_name != "sessionStart"
        )
        if is_before_submit:
            out: dict[str, Any] = {"continue": True}
            if parts:
                out["additional_context"] = "\n\n".join(parts)
            return out
        return {"additional_context": "\n\n".join(parts)} if parts else {}

    def format_pre_tool_use_output(self, decision: str, reason: str = "") -> dict[str, Any]:
        if str(decision or "").strip().upper() == "DENY" and reason:
            return {
                "permission": "deny",
                "user_message": reason,
                "agent_message": reason,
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
        confirm_part = f" 手动改名后可执行 `{confirm_cmd}` 记录状态。" if confirm_cmd else ""
        return (
            f"会话名牌（按端降级提示）：Cursor 暂不支持 Hook 自动改名，"
            f"可按需在侧边栏将会话重命名为 `{title}`；不支持则静默跳过。{confirm_part}"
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
            if entry_type in ("summary", "compact_boundary", "context_compacted") or (
                entry_type == "system" and subtype == "compact_boundary"
            ):
                if line_num >= result["max_checkpoint_step"]:
                    result["max_checkpoint_step"] = line_num
                    result["latest_context_tokens"] = 0
            elif entry_type == "user":
                text = extract_text_content(obj.get("content")).strip()
                if text and line_num >= result["latest_user_step"]:
                    result["latest_user_step"] = line_num
                    result["latest_user_text"] = text
