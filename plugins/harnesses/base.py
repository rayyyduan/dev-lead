"""Abstract plugin contract & shared transcript utilities for Layer 2 Harness plugins.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

EventKind = Literal["pre_turn", "pre_tool", "post_compact", "ignore"]


@dataclass
class NormalizedEvent:
    """Canonical harness-agnostic hook event passed to the thin hook router."""

    harness: str
    kind: EventKind
    session_id: str
    cwd: str = ""
    user_input: str = ""
    transcript_path: str = ""
    tool_name: str = ""
    tool_input: Any = field(default_factory=dict)
    invocation_num: int = 0
    raw_event_name: str = ""
    supports_katex: bool = False
    supports_user_markdown: bool = False
    artifact_dir: str = ""
    session_title: str = ""


def safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def decode_tool_input(raw: Any) -> Any:
    """Preserve dict/list/str tool inputs, decoding JSON-encoded object strings when valid."""
    if raw is None:
        return {}
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith(("{", "[")):
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                return raw
        return raw
    return raw


def extract_text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str) and item.get("type") in (None, "text", "input_text"):
                    parts.append(text)
        return "\n".join(p for p in parts if p)
    return ""


def read_incremental_jsonl(
    transcript_path_str: str,
    hook_state: dict[str, Any],
) -> tuple[dict[str, Any], list[tuple[int, dict[str, Any]]], int, bool]:
    """Incrementally read newly appended complete JSONL lines without crossing partial writes."""
    result: dict[str, Any] = {
        "max_checkpoint_step": int(hook_state.get("seen_checkpoint_step", -1)),
        "latest_user_step": int(hook_state.get("seen_user_step", -1)),
        "latest_user_text": str(hook_state.get("seen_user_text", "")),
        "latest_context_tokens": int(hook_state.get("seen_context_tokens", 0)),
        "offset": int(hook_state.get("transcript_offset", 0)),
    }
    line_num = int(hook_state.get("transcript_line_num", 0))

    if not transcript_path_str:
        return result, [], line_num, False
    tpath = Path(transcript_path_str)
    if not tpath.is_file():
        return result, [], line_num, False

    try:
        size = tpath.stat().st_size
    except OSError:
        return result, [], line_num, False

    offset = result["offset"]
    if offset > size or offset < 0:
        offset = 0
        line_num = 0
        result["max_checkpoint_step"] = -1
        result["latest_user_step"] = -1
        result["latest_user_text"] = ""
        result["latest_context_tokens"] = 0

    try:
        with tpath.open("rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
    except OSError:
        return result, [], line_num, False

    if not chunk:
        return result, [], line_num, False

    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        return result, [], line_num, False

    complete = chunk[: last_nl + 1]
    result["offset"] = offset + len(complete)

    entries: list[tuple[int, dict[str, Any]]] = []
    for raw_line in complete.decode("utf-8", errors="replace").splitlines():
        if not raw_line.strip():
            continue
        line_num += 1
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            entries.append((line_num, obj))

    return result, entries, line_num, True


def commit_scan_state(
    hook_state: dict[str, Any],
    result: dict[str, Any],
    line_num: int,
) -> dict[str, Any]:
    hook_state["transcript_offset"] = result["offset"]
    hook_state["seen_checkpoint_step"] = result["max_checkpoint_step"]
    hook_state["seen_user_step"] = result["latest_user_step"]
    hook_state["seen_user_text"] = result["latest_user_text"]
    hook_state["seen_context_tokens"] = result["latest_context_tokens"]
    hook_state["transcript_line_num"] = line_num
    return result


class HarnessPlugin(ABC):
    """Plugin contract for an AI coding harness (Antigravity, Claude Code, Codex, Cursor, etc.)."""

    name: str
    aliases: tuple[str, ...] = ()
    supports_katex: bool = False
    supports_user_markdown: bool = False
    reuses_stale_user_input: bool = False
    detect_priority: int = 50

    def matches_payload(self, raw: dict[str, Any]) -> bool:
        """Return True if raw hook payload matches this harness's native schema."""
        del raw
        return False

    @abstractmethod
    def detect_session_id(self, raw: dict[str, Any]) -> str:
        """Extract the harness-native session/conversation/thread identifier."""

    @abstractmethod
    def parse_event(self, raw: dict[str, Any]) -> NormalizedEvent:
        """Normalize raw hook JSON into a canonical NormalizedEvent (preserving tool_name/tool_input)."""

    @abstractmethod
    def format_pre_invocation_output(
        self,
        inject_messages: list[str],
        user_notices: list[str] | None = None,
        *,
        raw_event_name: str = "",
        event_kind: str = "pre_turn",
    ) -> dict[str, Any]:
        """Format model-facing context messages and optional user notices into native hook JSON."""

    @abstractmethod
    def format_pre_tool_use_output(self, decision: str, reason: str = "") -> dict[str, Any]:
        """Format a PreToolUse gate decision (`ALLOW` / `DENY`) into native hook JSON."""

    @abstractmethod
    def format_rename_hint(
        self,
        title: str,
        *,
        session_id: str = "",
        confirm_cmd: str = "",
    ) -> str:
        """Return an honest, harness-appropriate session rename instruction or degradation note."""

    @abstractmethod
    def hook_config_spec(self, hook_cmd: str) -> dict[str, Any]:
        """Return the declarative hook installation specification for this harness."""

    def _apply_transcript_entries(
        self,
        entries: list[tuple[int, dict[str, Any]]],
        result: dict[str, Any],
    ) -> None:
        del entries, result

    def scan_transcript(
        self,
        transcript_path_str: str,
        hook_state: dict[str, Any],
    ) -> dict[str, Any]:
        result, entries, line_num, advanced = read_incremental_jsonl(transcript_path_str, hook_state)
        if not advanced:
            return result
        self._apply_transcript_entries(entries, result)
        return commit_scan_state(hook_state, result, line_num)
