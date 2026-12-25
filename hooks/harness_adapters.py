"""Multi-harness adapter layer for dev-lead hooks (pure Python 3.12 stdlib).

Normalizes hook payloads, session state paths, incremental transcript scanning,
capability flags (KaTeX / user_markdown), and native response formatting across:
  - Antigravity (`antigravity`)
  - Claude Code (`claude`)
  - OpenAI Codex (`codex`)
  - Cursor (`cursor`)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

HarnessName = Literal["antigravity", "claude", "codex", "cursor"]
EventKind = Literal["pre_turn", "pre_tool", "post_compact", "ignore"]

HARNESS_ANTIGRAVITY: HarnessName = "antigravity"
HARNESS_CLAUDE: HarnessName = "claude"
HARNESS_CODEX: HarnessName = "codex"
HARNESS_CURSOR: HarnessName = "cursor"

VALID_HARNESSES: tuple[HarnessName, ...] = (
    HARNESS_ANTIGRAVITY,
    HARNESS_CLAUDE,
    HARNESS_CODEX,
    HARNESS_CURSOR,
)

_HARNESS_ALIASES: dict[str, HarnessName] = {
    "antigravity": HARNESS_ANTIGRAVITY,
    "agy": HARNESS_ANTIGRAVITY,
    "claude": HARNESS_CLAUDE,
    "claude-code": HARNESS_CLAUDE,
    "claude_code": HARNESS_CLAUDE,
    "claudecode": HARNESS_CLAUDE,
    "codex": HARNESS_CODEX,
    "openai-codex": HARNESS_CODEX,
    "cursor": HARNESS_CURSOR,
}

_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_UNSAFE_KEY_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")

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
_CODEX_KEYS = frozenset({"thread_id", "codex_thread_id", "rollout_path"})


@dataclass
class NormalizedEvent:
    """Canonical harness-agnostic hook event."""

    harness: HarnessName
    kind: EventKind
    session_id: str
    cwd: str
    user_input: str
    transcript_path: str
    session_state_dir: Path
    invocation_num: int = 0
    raw_event_name: str = ""
    supports_katex: bool = False
    supports_user_markdown: bool = False


@dataclass
class HookAction:
    """Canonical harness-agnostic action returned by dev-lead core logic."""

    inject_messages: list[str] = field(default_factory=list)
    user_notices: list[str] = field(default_factory=list)
    deny_reason: str | None = None

    @property
    def is_empty(self) -> bool:
        return not self.inject_messages and not self.user_notices and not self.deny_reason


def normalize_harness_name(name: str | None) -> HarnessName | None:
    if not name:
        return None
    return _HARNESS_ALIASES.get(name.strip().lower())


def safe_session_key(session_id: str) -> str:
    """Convert an arbitrary session/thread/conversation ID into a safe single directory name."""
    raw = (session_id or "").strip()
    if not raw:
        return "_unknown"
    if _SAFE_KEY_RE.match(raw) and ".." not in raw:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
    cleaned = _UNSAFE_KEY_CHARS_RE.sub("_", raw).replace("..", "_").lstrip("._-")
    prefix = cleaned[:40].rstrip("._-")
    return f"{prefix}-{digest}" if prefix else f"s-{digest}"


def _safe_int(value: Any, default: int = 0) -> int:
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


def _extract_text_content(content: Any) -> str:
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


def _read_incremental_jsonl(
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

    # Only advance byte offset through the last complete newline so partial writes are retried safely.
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


def _commit_scan_state(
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


class HarnessAdapter(ABC):
    """Abstract base class smoothing hook protocol differences across AI coding harnesses."""

    harness: HarnessName
    supports_katex: bool = False
    supports_user_markdown: bool = False
    # Antigravity PreInvocation re-sends stale lastUserInput on background system-message wakeups.
    # Dedicated prompt-submit hooks (Claude Code, Codex, Cursor) only fire on genuine new user prompts.
    reuses_stale_user_input: bool = False

    @abstractmethod
    def normalize(self, payload: dict[str, Any], dev_lead_home: Path) -> NormalizedEvent:
        """Convert raw harness hook JSON payload into a canonical NormalizedEvent."""

    @abstractmethod
    def format_action(self, action: HookAction, event: NormalizedEvent) -> dict[str, Any]:
        """Serialize a canonical HookAction into harness-native hook JSON output."""

    @abstractmethod
    def _apply_transcript_entries(
        self,
        entries: list[tuple[int, dict[str, Any]]],
        result: dict[str, Any],
    ) -> None:
        """Update incremental transcript scan state from newly parsed JSONL entries."""

    def scan_transcript(
        self,
        transcript_path_str: str,
        hook_state: dict[str, Any],
    ) -> dict[str, Any]:
        result, entries, line_num, advanced = _read_incremental_jsonl(transcript_path_str, hook_state)
        if not advanced:
            return result
        self._apply_transcript_entries(entries, result)
        return _commit_scan_state(hook_state, result, line_num)


class AntigravityAdapter(HarnessAdapter):
    """Adapter for Antigravity PreInvocation / PreToolUse hooks."""

    harness: HarnessName = HARNESS_ANTIGRAVITY
    supports_katex: bool = True
    supports_user_markdown: bool = True
    reuses_stale_user_input: bool = True

    def normalize(self, payload: dict[str, Any], dev_lead_home: Path) -> NormalizedEvent:
        del dev_lead_home
        raw_event = str(payload.get("hookEventName") or "").strip()
        artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()
        session_id = str(payload.get("conversationId") or "").strip()
        cwd = str(payload.get("cwd") or "").strip()
        user_input = str(payload.get("lastUserInput") or "")
        transcript_path = str(payload.get("transcriptPath") or "").strip()
        invocation_num = _safe_int(payload.get("invocationNum"), default=0)

        session_state_dir = (Path(artifact_dir) / "scratch") if artifact_dir else Path()

        kind: EventKind = "ignore"
        if artifact_dir and session_id:
            if raw_event == "PreToolUse" or (not raw_event and isinstance(payload.get("toolCall"), dict)):
                kind = "pre_tool"
            elif raw_event == "PreInvocation":
                kind = "pre_turn"

        return NormalizedEvent(
            harness=self.harness,
            kind=kind,
            session_id=session_id,
            cwd=cwd,
            user_input=user_input,
            transcript_path=transcript_path,
            session_state_dir=session_state_dir,
            invocation_num=invocation_num,
            raw_event_name=raw_event,
            supports_katex=self.supports_katex,
            supports_user_markdown=self.supports_user_markdown,
        )

    def format_action(self, action: HookAction, event: NormalizedEvent) -> dict[str, Any]:
        del event
        if action.deny_reason:
            return {
                "decision": "deny",
                "reason": action.deny_reason,
            }
        inject_steps: list[dict[str, Any]] = []
        for msg in action.inject_messages:
            if msg:
                inject_steps.append({"systemMessage": {"systemMessage": msg}})
        for notice in action.user_notices:
            if notice:
                inject_steps.append(
                    {
                        "systemMessage": {
                            "systemMessage": "",
                            "metadata": {"user_markdown": notice},
                        }
                    }
                )
        return {"injectSteps": inject_steps} if inject_steps else {}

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

            in_tok = obj.get("input_tokens")
            cache_tok = obj.get("cache_read_tokens")
            total_tok = (
                (in_tok if isinstance(in_tok, int) and not isinstance(in_tok, bool) else 0)
                + (cache_tok if isinstance(cache_tok, int) and not isinstance(cache_tok, bool) else 0)
            )
            if total_tok > 0 and step_type != "CHECKPOINT":
                result["latest_context_tokens"] = total_tok


class ClaudeCodeAdapter(HarnessAdapter):
    """Adapter for Claude Code UserPromptSubmit / SessionStart / PreToolUse / PreCompact hooks."""

    harness: HarnessName = HARNESS_CLAUDE
    supports_katex: bool = False
    supports_user_markdown: bool = False
    reuses_stale_user_input: bool = False

    def normalize(self, payload: dict[str, Any], dev_lead_home: Path) -> NormalizedEvent:
        raw_event = str(payload.get("hook_event_name") or "").strip()
        session_id = str(payload.get("session_id") or "").strip()
        cwd = str(payload.get("cwd") or "").strip()
        user_input = str(payload.get("prompt") or "")
        transcript_path = str(payload.get("transcript_path") or "").strip()
        session_state_dir = dev_lead_home / ".sessions" / self.harness / safe_session_key(session_id)

        kind: EventKind = "ignore"
        if session_id:
            if raw_event == "UserPromptSubmit":
                kind = "pre_turn"
            elif raw_event == "PreToolUse" or (not raw_event and bool(payload.get("tool_name"))):
                kind = "pre_tool"
            elif raw_event == "SessionStart":
                source = str(payload.get("source") or "").strip().lower()
                if source == "compact":
                    kind = "post_compact"
            elif raw_event == "PreCompact":
                kind = "ignore"

        return NormalizedEvent(
            harness=self.harness,
            kind=kind,
            session_id=session_id,
            cwd=cwd,
            user_input=user_input,
            transcript_path=transcript_path,
            session_state_dir=session_state_dir,
            invocation_num=0,
            raw_event_name=raw_event,
            supports_katex=self.supports_katex,
            supports_user_markdown=self.supports_user_markdown,
        )

    def format_action(self, action: HookAction, event: NormalizedEvent) -> dict[str, Any]:
        if action.deny_reason:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": action.deny_reason,
                }
            }
        parts = [m for m in (*action.inject_messages, *action.user_notices) if m]
        if not parts:
            return {}
        event_name = event.raw_event_name or (
            "SessionStart" if event.kind == "post_compact" else "UserPromptSubmit"
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": event_name,
                "additionalContext": "\n\n".join(parts),
            }
        }

    def _apply_transcript_entries(
        self,
        entries: list[tuple[int, dict[str, Any]]],
        result: dict[str, Any],
    ) -> None:
        for line_num, obj in entries:
            entry_type = str(obj.get("type") or "").strip()
            subtype = str(obj.get("subtype") or "").strip()

            is_compact = entry_type in ("summary", "compact_boundary") or (
                entry_type == "system" and subtype == "compact_boundary"
            )
            if is_compact:
                if line_num >= result["max_checkpoint_step"]:
                    result["max_checkpoint_step"] = line_num
                    result["latest_context_tokens"] = 0
                continue

            if entry_type == "user" and not obj.get("isMeta"):
                msg = obj.get("message")
                content = msg.get("content") if isinstance(msg, dict) else obj.get("content")
                text = _extract_text_content(content).strip()
                if text and line_num >= result["latest_user_step"]:
                    result["latest_user_step"] = line_num
                    result["latest_user_text"] = text

            usage: dict[str, Any] | None = None
            msg = obj.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                usage = msg["usage"]
            elif isinstance(obj.get("usage"), dict):
                usage = obj["usage"]

            if usage is not None:
                in_tok = _safe_int(usage.get("input_tokens"), 0)
                cache_read = _safe_int(
                    usage.get("cache_read_input_tokens", usage.get("cache_read_tokens")),
                    0,
                )
                cache_create = _safe_int(usage.get("cache_creation_input_tokens"), 0)
                total_tok = in_tok + cache_read + cache_create
                if total_tok > 0:
                    result["latest_context_tokens"] = total_tok


class CodexAdapter(HarnessAdapter):
    """Adapter for OpenAI Codex hooks and rollout transcripts."""

    harness: HarnessName = HARNESS_CODEX
    supports_katex: bool = False
    supports_user_markdown: bool = False
    reuses_stale_user_input: bool = False

    def normalize(self, payload: dict[str, Any], dev_lead_home: Path) -> NormalizedEvent:
        raw_event = str(
            payload.get("hook_event_name")
            or payload.get("event")
            or payload.get("type")
            or ""
        ).strip()
        session_id = str(
            payload.get("thread_id")
            or payload.get("codex_thread_id")
            or payload.get("session_id")
            or os.environ.get("CODEX_THREAD_ID")
            or ""
        ).strip()
        cwd = str(payload.get("cwd") or payload.get("workdir") or "").strip()

        raw_prompt = payload.get("prompt")
        if raw_prompt is None:
            raw_prompt = payload.get("user_prompt")
        if raw_prompt is None:
            raw_prompt = payload.get("user_input")
        if raw_prompt is None and isinstance(payload.get("input"), str):
            raw_prompt = payload.get("input")
        user_input = str(raw_prompt or "")

        transcript_path = str(
            payload.get("transcript_path") or payload.get("rollout_path") or ""
        ).strip()
        session_state_dir = dev_lead_home / ".sessions" / self.harness / safe_session_key(session_id)

        kind: EventKind = "ignore"
        if session_id:
            ev_lower = raw_event.lower()
            if ev_lower in ("pretooluse", "pre_tool_use", "pre_tool", "before_tool"):
                kind = "pre_tool"
            elif ev_lower in ("context_compacted", "post_compact", "postcompact"):
                kind = "post_compact"
            elif ev_lower in ("sessionstart", "session_start"):
                if str(payload.get("source") or "").strip().lower() == "compact":
                    kind = "post_compact"
            elif ev_lower in (
                "userpromptsubmit",
                "user_prompt_submit",
                "pre_turn",
                "preturn",
                "turn_start",
                "before_turn",
                "submit_prompt",
            ):
                kind = "pre_turn"
            elif not raw_event:
                if payload.get("tool_name") or isinstance(payload.get("tool_call"), dict):
                    kind = "pre_tool"
                elif payload.get("prompt") is not None or user_input:
                    kind = "pre_turn"

        return NormalizedEvent(
            harness=self.harness,
            kind=kind,
            session_id=session_id,
            cwd=cwd,
            user_input=user_input,
            transcript_path=transcript_path,
            session_state_dir=session_state_dir,
            invocation_num=0,
            raw_event_name=raw_event,
            supports_katex=self.supports_katex,
            supports_user_markdown=self.supports_user_markdown,
        )

    def format_action(self, action: HookAction, event: NormalizedEvent) -> dict[str, Any]:
        del event
        if action.deny_reason:
            return {
                "decision": "block",
                "reason": action.deny_reason,
            }
        parts = [m for m in (*action.inject_messages, *action.user_notices) if m]
        if not parts:
            return {}
        return {"additionalContext": "\n\n".join(parts)}

    def _apply_transcript_entries(
        self,
        entries: list[tuple[int, dict[str, Any]]],
        result: dict[str, Any],
    ) -> None:
        for line_num, obj in entries:
            inner = obj.get("payload") if obj.get("type") == "event_msg" and isinstance(obj.get("payload"), dict) else obj
            ev_type = str(inner.get("type") or "").strip()

            if ev_type in ("context_compacted", "compacted"):
                if line_num >= result["max_checkpoint_step"]:
                    result["max_checkpoint_step"] = line_num
                    result["latest_context_tokens"] = 0
                continue

            if ev_type == "user_message":
                text = str(inner.get("message") or inner.get("content") or "").strip()
                if text and line_num >= result["latest_user_step"]:
                    result["latest_user_step"] = line_num
                    result["latest_user_text"] = text
                continue

            if ev_type == "token_count":
                tok = _extract_codex_token_count(inner)
                if tok > 0:
                    result["latest_context_tokens"] = tok


def _extract_codex_token_count(obj: dict[str, Any]) -> int:
    """Extract current context token count from Codex token_count event variants."""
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

    in_tok = _safe_int(usage.get("input_tokens"), 0)
    cache_read = _safe_int(usage.get("cache_read_tokens"), 0)
    cached_in = _safe_int(usage.get("cached_input_tokens"), 0)

    if cache_read > 0:
        return in_tok + cache_read
    if in_tok > 0:
        # OpenAI TokenUsage typically reports cached_input_tokens as a subset of input_tokens;
        # if cached_input_tokens exceeds input_tokens, treat them as disjoint counts.
        return (in_tok + cached_in) if cached_in > in_tok else in_tok
    if cached_in > 0:
        return cached_in
    return _safe_int(usage.get("total_tokens"), 0)


class CursorAdapter(HarnessAdapter):
    """Adapter for Cursor beforeSubmitPrompt / preToolUse hooks."""

    harness: HarnessName = HARNESS_CURSOR
    supports_katex: bool = False
    supports_user_markdown: bool = False
    reuses_stale_user_input: bool = False

    def normalize(self, payload: dict[str, Any], dev_lead_home: Path) -> NormalizedEvent:
        raw_event = str(payload.get("hook_event_name") or "").strip()
        session_id = str(payload.get("conversation_id") or payload.get("session_id") or "").strip()

        cwd = ""
        roots = payload.get("workspace_roots")
        if isinstance(roots, list):
            for entry in roots:
                cand = str(entry or "").strip()
                if cand:
                    cwd = cand
                    break
        if not cwd:
            cwd = str(payload.get("cwd") or "").strip()

        user_input = str(payload.get("prompt") or "")
        transcript_path = str(payload.get("transcript_path") or "").strip()
        session_state_dir = dev_lead_home / ".sessions" / self.harness / safe_session_key(session_id)

        kind: EventKind = "ignore"
        if session_id:
            if raw_event == "beforeSubmitPrompt":
                kind = "pre_turn"
            elif raw_event == "preToolUse":
                kind = "pre_tool"
            elif raw_event == "sessionStart":
                if str(payload.get("source") or "").strip().lower() == "compact":
                    kind = "post_compact"

        return NormalizedEvent(
            harness=self.harness,
            kind=kind,
            session_id=session_id,
            cwd=cwd,
            user_input=user_input,
            transcript_path=transcript_path,
            session_state_dir=session_state_dir,
            invocation_num=0,
            raw_event_name=raw_event,
            supports_katex=self.supports_katex,
            supports_user_markdown=self.supports_user_markdown,
        )

    def format_action(self, action: HookAction, event: NormalizedEvent) -> dict[str, Any]:
        del event
        if action.deny_reason:
            return {
                "permission": "deny",
                "user_message": action.deny_reason,
                "agent_message": action.deny_reason,
            }
        parts = [m for m in (*action.inject_messages, *action.user_notices) if m]
        if not parts:
            return {}
        return {"additional_context": "\n\n".join(parts)}

    def _apply_transcript_entries(
        self,
        entries: list[tuple[int, dict[str, Any]]],
        result: dict[str, Any],
    ) -> None:
        for line_num, obj in entries:
            entry_type = str(obj.get("type") or "").strip()
            subtype = str(obj.get("subtype") or "").strip()
            if (
                entry_type in ("summary", "compact_boundary", "context_compacted")
                or (entry_type == "system" and subtype == "compact_boundary")
                or (entry_type == "CHECKPOINT" and obj.get("status") == "DONE")
            ):
                if line_num >= result["max_checkpoint_step"]:
                    result["max_checkpoint_step"] = line_num
                    result["latest_context_tokens"] = 0
            elif entry_type in ("user", "USER_INPUT"):
                text = _extract_text_content(obj.get("content")).strip()
                if text and line_num >= result["latest_user_step"]:
                    result["latest_user_step"] = line_num
                    result["latest_user_text"] = text


_ADAPTER_CLASSES: dict[HarnessName, type[HarnessAdapter]] = {
    HARNESS_ANTIGRAVITY: AntigravityAdapter,
    HARNESS_CLAUDE: ClaudeCodeAdapter,
    HARNESS_CODEX: CodexAdapter,
    HARNESS_CURSOR: CursorAdapter,
}


def get_adapter(harness: str) -> HarnessAdapter:
    canonical = normalize_harness_name(harness)
    if canonical is None:
        raise ValueError(f"Unsupported harness: {harness!r}")
    return _ADAPTER_CLASSES[canonical]()


def detect_adapter(
    payload: dict[str, Any],
    explicit_harness: str | None = None,
) -> HarnessAdapter:
    """Detect the appropriate HarnessAdapter from explicit flag, payload schema, and environment."""
    if explicit_harness is not None and str(explicit_harness).strip():
        return get_adapter(str(explicit_harness))

    if not isinstance(payload, dict):
        return AntigravityAdapter()

    # 1. Antigravity native camelCase keys (highest priority to preserve zero-regression behavior).
    if any(k in payload for k in _ANTIGRAVITY_KEYS):
        return AntigravityAdapter()

    # 2. Cursor native fields / camelCase hook_event_name.
    raw_snake_event = str(payload.get("hook_event_name") or "").strip()
    if (
        raw_snake_event in _CURSOR_EVENT_NAMES
        or "conversation_id" in payload
        or "workspace_roots" in payload
        or "cursor_version" in payload
    ):
        return CursorAdapter()

    # 3. Codex native fields (thread_id / codex_thread_id / rollout_path).
    if any(k in payload for k in _CODEX_KEYS):
        return CodexAdapter()

    # 4. Codex environment fallback when not clearly a separate Claude Code session.
    codex_env_thread = os.environ.get("CODEX_THREAD_ID", "").strip()
    payload_session_id = str(payload.get("session_id") or "").strip()
    if codex_env_thread:
        is_distinct_claude_session = (
            raw_snake_event in _CLAUDE_EVENT_NAMES
            and bool(payload_session_id)
            and payload_session_id != codex_env_thread
        )
        if not is_distinct_claude_session:
            return CodexAdapter()

    # 5. Claude Code native snake_case fields.
    if raw_snake_event in _CLAUDE_EVENT_NAMES or (
        "session_id" in payload
        and any(k in payload for k in ("prompt", "tool_name", "transcript_path", "source", "hook_event_name"))
    ):
        return ClaudeCodeAdapter()

    return AntigravityAdapter()
