"""Unit and subprocess tests for hooks/harness_adapters.py and multi-harness dev-lead-hook.py."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "hooks"
HOOK_PATH = HOOKS_DIR / "dev-lead-hook.py"

if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import harness_adapters as ha  # noqa: E402


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("dev_lead_hook_multi", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _append_jsonl(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


class HarnessAdaptersUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "dev-lead"
        self.mod = _load_hook_module()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_safe_session_key_sanitizes_traversal_and_preserves_normal_ids(self) -> None:
        self.assertEqual(ha.safe_session_key("sess-abc_123.0"), "sess-abc_123.0")
        trav = ha.safe_session_key("../../etc/passwd")
        self.assertNotIn("..", trav)
        self.assertNotIn("/", trav)
        self.assertNotIn("\\", trav)
        self.assertEqual(trav, ha.safe_session_key("../../etc/passwd"))
        # Distinct unsafe inputs do not collide.
        self.assertNotEqual(ha.safe_session_key("a/b"), ha.safe_session_key("a\\b"))
        self.assertEqual(ha.safe_session_key(""), "_unknown")

    def test_detect_and_normalize_all_four_harnesses(self) -> None:
        # 1. Antigravity
        agy_payload = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "conv-agy-1",
            "artifactDirectoryPath": str(self.root / "art-agy"),
            "transcriptPath": str(self.root / "agy.jsonl"),
            "lastUserInput": "/dev-lead ops",
            "cwd": "/repo/agy",
        }
        agy_adapter = ha.detect_adapter(agy_payload)
        self.assertIsInstance(agy_adapter, ha.AntigravityAdapter)
        agy_ev = agy_adapter.normalize(agy_payload, self.home)
        self.assertEqual(agy_ev.harness, "antigravity")
        self.assertEqual(agy_ev.kind, "pre_turn")
        self.assertEqual(agy_ev.session_id, "conv-agy-1")
        self.assertEqual(agy_ev.session_state_dir, self.root / "art-agy" / "scratch")
        self.assertTrue(agy_ev.supports_katex)
        self.assertTrue(agy_ev.supports_user_markdown)

        # 2. Claude Code (UserPromptSubmit, SessionStart compact vs startup, PreToolUse, PreCompact)
        claude_turn = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "claude-sess-01",
            "prompt": "/dev-lead api-core",
            "transcript_path": str(self.root / "claude.jsonl"),
            "cwd": "/repo/claude",
        }
        claude_adapter = ha.detect_adapter(claude_turn)
        self.assertIsInstance(claude_adapter, ha.ClaudeCodeAdapter)
        c_ev = claude_adapter.normalize(claude_turn, self.home)
        self.assertEqual(c_ev.harness, "claude")
        self.assertEqual(c_ev.kind, "pre_turn")
        self.assertEqual(c_ev.session_id, "claude-sess-01")
        self.assertEqual(c_ev.user_input, "/dev-lead api-core")
        self.assertEqual(c_ev.session_state_dir, self.home / ".sessions" / "claude" / "claude-sess-01")
        self.assertFalse(c_ev.supports_katex)
        self.assertFalse(c_ev.supports_user_markdown)

        c_compact = claude_adapter.normalize(
            {"hook_event_name": "SessionStart", "source": "compact", "session_id": "claude-sess-01"},
            self.home,
        )
        self.assertEqual(c_compact.kind, "post_compact")
        self.assertEqual(c_compact.raw_event_name, "SessionStart")

        c_startup = claude_adapter.normalize(
            {"hook_event_name": "SessionStart", "source": "startup", "session_id": "claude-sess-01"},
            self.home,
        )
        self.assertEqual(c_startup.kind, "ignore")

        c_tool = claude_adapter.normalize(
            {"hook_event_name": "PreToolUse", "session_id": "claude-sess-01", "tool_name": "Bash"},
            self.home,
        )
        self.assertEqual(c_tool.kind, "pre_tool")

        c_precompact = claude_adapter.normalize(
            {"hook_event_name": "PreCompact", "session_id": "claude-sess-01"},
            self.home,
        )
        self.assertEqual(c_precompact.kind, "ignore")

        # 3. Codex (thread_id, codex_thread_id, and CODEX_THREAD_ID env var)
        codex_payload = {
            "hook_event_name": "UserPromptSubmit",
            "thread_id": "thread-codex-01",
            "prompt": "/dev-lead codex-proj",
            "rollout_path": str(self.root / "codex.jsonl"),
            "cwd": "/repo/codex",
        }
        codex_adapter = ha.detect_adapter(codex_payload)
        self.assertIsInstance(codex_adapter, ha.CodexAdapter)
        x_ev = codex_adapter.normalize(codex_payload, self.home)
        self.assertEqual(x_ev.harness, "codex")
        self.assertEqual(x_ev.kind, "pre_turn")
        self.assertEqual(x_ev.session_id, "thread-codex-01")
        self.assertEqual(x_ev.session_state_dir, self.home / ".sessions" / "codex" / "thread-codex-01")
        self.assertFalse(x_ev.supports_katex)
        self.assertFalse(x_ev.supports_user_markdown)

        old_codex_env = os.environ.get("CODEX_THREAD_ID")
        try:
            os.environ["CODEX_THREAD_ID"] = "thread-env-77"
            env_adapter = ha.detect_adapter({"prompt": "/dev-lead env-proj"})
            self.assertIsInstance(env_adapter, ha.CodexAdapter)
            env_ev = env_adapter.normalize({"prompt": "/dev-lead env-proj"}, self.home)
            self.assertEqual(env_ev.session_id, "thread-env-77")
            self.assertEqual(env_ev.kind, "pre_turn")
            # Ambient CODEX_THREAD_ID must NOT hijack Antigravity, Cursor, or distinct Claude payloads.
            self.assertIsInstance(ha.detect_adapter(agy_payload), ha.AntigravityAdapter)
            self.assertIsInstance(ha.detect_adapter(claude_turn), ha.ClaudeCodeAdapter)
        finally:
            if old_codex_env is None:
                os.environ.pop("CODEX_THREAD_ID", None)
            else:
                os.environ["CODEX_THREAD_ID"] = old_codex_env

        # 4. Cursor (beforeSubmitPrompt & preToolUse)
        cursor_payload = {
            "hook_event_name": "beforeSubmitPrompt",
            "conversation_id": "cursor-conv-01",
            "workspace_roots": ["/repo/cursor-primary", "/repo/cursor-secondary"],
            "prompt": "/dev-lead cursor-proj",
        }
        cursor_adapter = ha.detect_adapter(cursor_payload)
        self.assertIsInstance(cursor_adapter, ha.CursorAdapter)
        cur_ev = cursor_adapter.normalize(cursor_payload, self.home)
        self.assertEqual(cur_ev.harness, "cursor")
        self.assertEqual(cur_ev.kind, "pre_turn")
        self.assertEqual(cur_ev.session_id, "cursor-conv-01")
        self.assertEqual(cur_ev.cwd, "/repo/cursor-primary")
        self.assertEqual(cur_ev.session_state_dir, self.home / ".sessions" / "cursor" / "cursor-conv-01")
        self.assertFalse(cur_ev.supports_katex)
        self.assertFalse(cur_ev.supports_user_markdown)

        cur_tool = cursor_adapter.normalize(
            {"hook_event_name": "preToolUse", "conversation_id": "cursor-conv-01", "tool_name": "Shell"},
            self.home,
        )
        self.assertEqual(cur_tool.kind, "pre_tool")

        # Explicit harness override & invalid harness rejection
        self.assertIsInstance(ha.detect_adapter({}, explicit_harness="codex"), ha.CodexAdapter)
        self.assertIsInstance(ha.detect_adapter({}, explicit_harness="claude-code"), ha.ClaudeCodeAdapter)
        with self.assertRaises(ValueError):
            ha.detect_adapter({}, explicit_harness="unknown-harness")

    def test_format_action_native_contracts_for_all_four_harnesses(self) -> None:
        inject_action = ha.HookAction(inject_messages=["ctx-1", "ctx-2"], user_notices=["note-1"])
        deny_action = ha.HookAction(deny_reason="blocked by owner lock")
        empty_action = ha.HookAction()

        # Antigravity
        agy = ha.AntigravityAdapter()
        agy_ev = ha.NormalizedEvent(
            harness="antigravity",
            kind="pre_turn",
            session_id="a1",
            cwd="/tmp",
            user_input="",
            transcript_path="",
            session_state_dir=self.root / "a",
            raw_event_name="PreInvocation",
            supports_katex=True,
            supports_user_markdown=True,
        )
        agy_out = agy.format_action(inject_action, agy_ev)
        self.assertEqual(len(agy_out["injectSteps"]), 3)
        self.assertEqual(agy_out["injectSteps"][0], {"systemMessage": {"systemMessage": "ctx-1"}})
        self.assertEqual(
            agy_out["injectSteps"][2],
            {"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": "note-1"}}},
        )
        self.assertEqual(agy.format_action(deny_action, agy_ev), {"decision": "deny", "reason": "blocked by owner lock"})
        self.assertEqual(agy.format_action(empty_action, agy_ev), {})

        # Claude Code
        claude = ha.ClaudeCodeAdapter()
        claude_ev = ha.NormalizedEvent(
            harness="claude",
            kind="pre_turn",
            session_id="c1",
            cwd="/tmp",
            user_input="",
            transcript_path="",
            session_state_dir=self.root / "c",
            raw_event_name="UserPromptSubmit",
        )
        self.assertEqual(
            claude.format_action(inject_action, claude_ev),
            {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": "ctx-1\n\nctx-2\n\nnote-1",
                }
            },
        )
        self.assertEqual(
            claude.format_action(deny_action, claude_ev),
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "blocked by owner lock",
                }
            },
        )
        self.assertEqual(claude.format_action(empty_action, claude_ev), {})

        # Codex
        codex = ha.CodexAdapter()
        codex_ev = ha.NormalizedEvent(
            harness="codex",
            kind="pre_turn",
            session_id="x1",
            cwd="/tmp",
            user_input="",
            transcript_path="",
            session_state_dir=self.root / "x",
            raw_event_name="UserPromptSubmit",
        )
        self.assertEqual(codex.format_action(inject_action, codex_ev), {"additionalContext": "ctx-1\n\nctx-2\n\nnote-1"})
        self.assertEqual(codex.format_action(deny_action, codex_ev), {"decision": "block", "reason": "blocked by owner lock"})
        self.assertEqual(codex.format_action(empty_action, codex_ev), {})

        # Cursor
        cursor = ha.CursorAdapter()
        cursor_ev = ha.NormalizedEvent(
            harness="cursor",
            kind="pre_turn",
            session_id="u1",
            cwd="/tmp",
            user_input="",
            transcript_path="",
            session_state_dir=self.root / "u",
            raw_event_name="beforeSubmitPrompt",
        )
        self.assertEqual(cursor.format_action(inject_action, cursor_ev), {"additional_context": "ctx-1\n\nctx-2\n\nnote-1"})
        self.assertEqual(
            cursor.format_action(deny_action, cursor_ev),
            {
                "permission": "deny",
                "user_message": "blocked by owner lock",
                "agent_message": "blocked by owner lock",
            },
        )
        self.assertEqual(cursor.format_action(empty_action, cursor_ev), {})

    def test_cross_harness_takeover_pretool_deny_and_owner_json(self) -> None:
        # Unbound ordinary messages on Claude / Codex / Cursor create zero session dirs.
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "UserPromptSubmit", "session_id": "plain-c", "prompt": "hello"},
                home=self.home,
            ),
            {},
        )
        self.assertFalse((self.home / ".sessions").exists())

        # 1. Create `shared-proj` in Claude Code.
        res_claude = self.mod.process_hook_payload(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "claude-s1",
                "prompt": "/dev-lead shared-proj",
                "cwd": "/work/claude",
            },
            home=self.home,
        )
        self.assertEqual(res_claude["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("实例=shared-proj", res_claude["hookSpecificOutput"]["additionalContext"])
        self.assertEqual((self.home / "shared-proj" / ".owner").read_text(encoding="utf-8").strip(), "claude-s1")
        meta1 = json.loads((self.home / "shared-proj" / ".owner.json").read_text(encoding="utf-8"))
        self.assertEqual(meta1["conversationId"], "claude-s1")
        self.assertEqual(meta1["harness"], "claude")
        self.assertEqual(meta1["cwd"], "/work/claude")
        self.assertTrue(meta1["updatedAt"].endswith("Z"))

        # 2. Cursor takes over `shared-proj`.
        res_cursor = self.mod.process_hook_payload(
            {
                "hook_event_name": "beforeSubmitPrompt",
                "conversation_id": "cursor-c2",
                "workspace_roots": ["/work/cursor"],
                "prompt": "/dev-lead shared-proj",
            },
            home=self.home,
        )
        self.assertIn("触发=takeover", res_cursor["additional_context"])
        meta2 = json.loads((self.home / "shared-proj" / ".owner.json").read_text(encoding="utf-8"))
        self.assertEqual(meta2["conversationId"], "cursor-c2")
        self.assertEqual(meta2["harness"], "cursor")
        self.assertEqual(meta2["cwd"], "/work/cursor")

        # Claude Code PreToolUse is now denied with native Claude JSON; Cursor preToolUse is allowed.
        deny_claude = self.mod.process_hook_payload(
            {"hook_event_name": "PreToolUse", "session_id": "claude-s1", "tool_name": "Edit"},
            home=self.home,
        )
        self.assertEqual(deny_claude["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertEqual(deny_claude["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("cursor-c", deny_claude["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "preToolUse", "conversation_id": "cursor-c2", "tool_name": "Edit"},
                home=self.home,
            ),
            {},
        )

        # 3. Codex takes over `shared-proj`.
        res_codex = self.mod.process_hook_payload(
            {
                "hook_event_name": "UserPromptSubmit",
                "thread_id": "codex-t3",
                "prompt": "/dev-lead shared-proj",
                "cwd": "/work/codex",
            },
            home=self.home,
        )
        self.assertIn("触发=takeover", res_codex["additionalContext"])
        meta3 = json.loads((self.home / "shared-proj" / ".owner.json").read_text(encoding="utf-8"))
        self.assertEqual(meta3["conversationId"], "codex-t3")
        self.assertEqual(meta3["harness"], "codex")
        self.assertEqual(meta3["cwd"], "/work/codex")

        # Cursor preToolUse is now denied with native Cursor JSON.
        deny_cursor = self.mod.process_hook_payload(
            {"hook_event_name": "preToolUse", "conversation_id": "cursor-c2", "tool_name": "Shell"},
            home=self.home,
        )
        self.assertEqual(deny_cursor["permission"], "deny")
        self.assertIn("codex-t3", deny_cursor["user_message"])
        self.assertEqual(deny_cursor["user_message"], deny_cursor["agent_message"])

        # 4. Antigravity takes over `shared-proj`; Codex PreToolUse is denied with native Codex JSON.
        art_agy = self.root / "brain-agy"
        res_agy = self.mod.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "agy-conv-4",
                "artifactDirectoryPath": str(art_agy),
                "lastUserInput": "/dev-lead shared-proj",
                "cwd": "/work/agy",
            },
            home=self.home,
        )
        self.assertIn("触发=takeover", res_agy["injectSteps"][0]["systemMessage"]["systemMessage"])
        meta4 = json.loads((self.home / "shared-proj" / ".owner.json").read_text(encoding="utf-8"))
        self.assertEqual(meta4["conversationId"], "agy-conv-4")
        self.assertEqual(meta4["harness"], "antigravity")

        deny_codex = self.mod.process_hook_payload(
            {"hook_event_name": "PreToolUse", "thread_id": "codex-t3", "tool_name": "shell"},
            home=self.home,
        )
        self.assertEqual(deny_codex["decision"], "block")
        self.assertIn("agy-conv", deny_codex["reason"])

        # 5. Claude explicitly reclaims `shared-proj` without transcript (works because reuses_stale_user_input=False).
        reclaim = self.mod.process_hook_payload(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "claude-s1",
                "prompt": "/dev-lead shared-proj",
                "cwd": "/work/claude",
            },
            home=self.home,
        )
        self.assertIn("实例=shared-proj", reclaim["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "PreToolUse", "session_id": "claude-s1", "tool_name": "Edit"},
                home=self.home,
            ),
            {},
        )
        deny_agy = self.mod.process_hook_payload(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "agy-conv-4",
                "artifactDirectoryPath": str(art_agy),
                "toolCall": {"id": "1", "name": "edit_file", "args": {}},
            },
            home=self.home,
        )
        self.assertEqual(deny_agy["decision"], "deny")

    def test_claude_session_start_compact_auto_recovery_and_no_double_fire(self) -> None:
        transcript = self.root / "claude-transcript.jsonl"
        _append_jsonl(transcript, {"type": "user", "message": {"role": "user", "content": "/dev-lead c-proj"}})

        # Unbound SessionStart(compact) does nothing.
        self.assertEqual(
            self.mod.process_hook_payload(
                {
                    "hook_event_name": "SessionStart",
                    "source": "compact",
                    "session_id": "claude-unbound",
                    "transcript_path": str(transcript),
                },
                home=self.home,
            ),
            {},
        )

        # Bind `c-proj` in Claude Code.
        self.mod.process_hook_payload(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "claude-c1",
                "prompt": "/dev-lead c-proj",
                "transcript_path": str(transcript),
                "cwd": "/repo",
            },
            home=self.home,
        )
        (self.home / "c-proj" / "state.md").write_text(
            "# c-proj\n\n## 待拍板\n- P7：升级到 Python 3.12 零依赖方案\n",
            encoding="utf-8",
        )

        # SessionStart(source=startup) stays silent.
        self.assertEqual(
            self.mod.process_hook_payload(
                {
                    "hook_event_name": "SessionStart",
                    "source": "startup",
                    "session_id": "claude-c1",
                    "transcript_path": str(transcript),
                },
                home=self.home,
            ),
            {},
        )

        # Compaction writes compact_boundary AND fires SessionStart(source=compact).
        _append_jsonl(transcript, {"type": "system", "subtype": "compact_boundary", "content": "Compacted"})
        res_compact = self.mod.process_hook_payload(
            {
                "hook_event_name": "SessionStart",
                "source": "compact",
                "session_id": "claude-c1",
                "transcript_path": str(transcript),
                "cwd": "/repo",
            },
            home=self.home,
        )
        self.assertEqual(res_compact["hookSpecificOutput"]["hookEventName"], "SessionStart")
        ctx = res_compact["hookSpecificOutput"]["additionalContext"]
        self.assertIn("触发=compact", ctx)
        self.assertIn("P7：升级到 Python 3.12 零依赖方案", ctx)
        self.assertIn("--- `MM-DD HH:MM` ---", ctx)
        self.assertNotIn(r"\color{#", ctx)

        # Immediate next UserPromptSubmit must NOT re-inject compact recovery for the same boundary.
        _append_jsonl(transcript, {"type": "user", "message": {"role": "user", "content": "继续"}})
        self.assertEqual(
            self.mod.process_hook_payload(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "claude-c1",
                    "prompt": "继续",
                    "transcript_path": str(transcript),
                    "cwd": "/repo",
                },
                home=self.home,
            ),
            {},
        )

        # Later transcript-only `summary` compaction is also detected on UserPromptSubmit!
        _append_jsonl(transcript, {"type": "summary", "summary": "Conversation summary"})
        res_summary = self.mod.process_hook_payload(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "claude-c1",
                "prompt": "接着干",
                "transcript_path": str(transcript),
                "cwd": "/repo",
            },
            home=self.home,
        )
        self.assertEqual(res_summary["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("触发=compact", res_summary["hookSpecificOutput"]["additionalContext"])

    def test_incremental_transcript_scanners_claude_and_codex_partial_line_safety(self) -> None:
        # 1. Claude partial line & compact_boundary
        c_path = self.root / "c-inc.jsonl"
        c_state: dict = {}
        c_adapter = ha.ClaudeCodeAdapter()
        c_path.write_text('{"type": "summary", "sum', encoding="utf-8")
        scan1 = c_adapter.scan_transcript(str(c_path), c_state)
        self.assertEqual(scan1["offset"], 0)
        self.assertEqual(scan1["max_checkpoint_step"], -1)

        with c_path.open("a", encoding="utf-8") as fh:
            fh.write('mary": "ok"}\n')
        scan2 = c_adapter.scan_transcript(str(c_path), c_state)
        self.assertGreater(scan2["offset"], 0)
        self.assertEqual(scan2["max_checkpoint_step"], 1)

        _append_jsonl(c_path, {"type": "assistant", "message": {"usage": {"input_tokens": 4000, "cache_read_input_tokens": 152000}}})
        scan3 = c_adapter.scan_transcript(str(c_path), c_state)
        self.assertEqual(scan3["latest_context_tokens"], 156000)

        _append_jsonl(c_path, {"type": "compact_boundary"})
        scan4 = c_adapter.scan_transcript(str(c_path), c_state)
        self.assertGreater(scan4["max_checkpoint_step"], scan2["max_checkpoint_step"])
        self.assertEqual(scan4["latest_context_tokens"], 0)

        # 2. Codex partial line, token_count & context_compacted (both wrapped event_msg and flat)
        x_path = self.root / "x-inc.jsonl"
        x_state: dict = {}
        x_adapter = ha.CodexAdapter()
        x_path.write_text('{"type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 162000', encoding="utf-8")
        xs1 = x_adapter.scan_transcript(str(x_path), x_state)
        self.assertEqual(xs1["offset"], 0)
        self.assertEqual(xs1["latest_context_tokens"], 0)

        with x_path.open("a", encoding="utf-8") as fh:
            fh.write(', "cached_input_tokens": 100000}}}}\n')
        xs2 = x_adapter.scan_transcript(str(x_path), x_state)
        self.assertEqual(xs2["latest_context_tokens"], 162000)

        _append_jsonl(x_path, {"type": "event_msg", "payload": {"type": "context_compacted"}})
        xs3 = x_adapter.scan_transcript(str(x_path), x_state)
        self.assertGreater(xs3["max_checkpoint_step"], -1)
        self.assertEqual(xs3["latest_context_tokens"], 0)

        # End-to-end Codex token_count warning & context_compacted recovery
        codex_rollout = self.root / "codex-e2e.jsonl"
        self.mod.process_hook_payload(
            {
                "hook_event_name": "UserPromptSubmit",
                "thread_id": "codex-tok-1",
                "prompt": "/dev-lead codex-ops",
                "rollout_path": str(codex_rollout),
            },
            home=self.home,
        )
        _append_jsonl(codex_rollout, {"type": "token_count", "input_tokens": 158000})
        res_warn = self.mod.process_hook_payload(
            {
                "hook_event_name": "UserPromptSubmit",
                "thread_id": "codex-tok-1",
                "prompt": "继续查",
                "rollout_path": str(codex_rollout),
            },
            home=self.home,
        )
        self.assertIn("158k tokens", res_warn["additionalContext"])

        _append_jsonl(codex_rollout, {"type": "context_compacted"})
        res_rec = self.mod.process_hook_payload(
            {
                "hook_event_name": "UserPromptSubmit",
                "thread_id": "codex-tok-1",
                "prompt": "压缩后继续",
                "rollout_path": str(codex_rollout),
            },
            home=self.home,
        )
        self.assertIn("触发=compact", res_rec["additionalContext"])
        self.assertNotIn(r"\color{#", res_rec["additionalContext"])

    def test_automatic_katex_style_degradation_and_env_override(self) -> None:
        old_style = os.environ.get("DEV_LEAD_STYLE")
        try:
            os.environ.pop("DEV_LEAD_STYLE", None)

            # 1. Default cat-latex in preferences.md automatically degrades to cat-plain on Claude / Codex / Cursor.
            res_claude = self.mod.process_hook_payload(
                {"hook_event_name": "UserPromptSubmit", "session_id": "st-c1", "prompt": "/dev-lead term-proj"},
                home=self.home,
            )
            ctx_c = res_claude["hookSpecificOutput"]["additionalContext"]
            self.assertIn("--- `MM-DD HH:MM` ---", ctx_c)
            self.assertIn("> 🐱：<随口猫语>", ctx_c)
            self.assertNotIn(r"\color{#", ctx_c)
            self.assertNotIn("$$", ctx_c)
            state_md = (self.home / "term-proj" / "state.md").read_text(encoding="utf-8")
            self.assertIn("> 🐱：<随口猫语>", state_md)
            self.assertNotIn(r"\color{#", state_md)

            # 2. Instance originally created in Antigravity with KaTeX greeting degrades cleanly on Cursor takeover.
            art_agy = self.root / "brain-katex"
            self.mod.process_hook_payload(
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 0,
                    "conversationId": "agy-k1",
                    "artifactDirectoryPath": str(art_agy),
                    "lastUserInput": "/dev-lead katex-proj",
                },
                home=self.home,
            )
            self.assertIn(r"\color{#", (self.home / "katex-proj" / "state.md").read_text(encoding="utf-8"))

            res_cur = self.mod.process_hook_payload(
                {
                    "hook_event_name": "beforeSubmitPrompt",
                    "conversation_id": "cur-k1",
                    "workspace_roots": ["/repo"],
                    "prompt": "/dev-lead katex-proj",
                },
                home=self.home,
            )
            ctx_cur = res_cur["additional_context"]
            self.assertIn("--- `MM-DD HH:MM` ---", ctx_cur)
            self.assertIn("> 🐱：<随口猫语>", ctx_cur)
            self.assertNotIn(r"\color{#", ctx_cur)
            self.assertNotIn("$$", ctx_cur)

            # 3. User sets `minimal` in preferences.md -> stays `minimal` on non-KaTeX harness.
            (self.home / "preferences.md").write_text("# prefs\n- 回复风格：minimal\n", encoding="utf-8")
            res_min = self.mod.process_hook_payload(
                {"hook_event_name": "UserPromptSubmit", "thread_id": "codex-min", "prompt": "/dev-lead min-proj"},
                home=self.home,
            )
            ctx_min = res_min["additionalContext"]
            self.assertIn("极简专业风格", ctx_min)
            self.assertNotIn("🐱", ctx_min)
            self.assertNotIn(r"\color{#", ctx_min)

            # 4. User explicitly forces DEV_LEAD_STYLE=cat-latex -> honored even on non-KaTeX harness.
            os.environ["DEV_LEAD_STYLE"] = "cat-latex"
            res_forced = self.mod.process_hook_payload(
                {"hook_event_name": "UserPromptSubmit", "session_id": "st-force", "prompt": "/dev-lead force-proj"},
                home=self.home,
            )
            ctx_forced = res_forced["hookSpecificOutput"]["additionalContext"]
            self.assertIn(r"$$\color{#", ctx_forced)
        finally:
            if old_style is None:
                os.environ.pop("DEV_LEAD_STYLE", None)
            else:
                os.environ["DEV_LEAD_STYLE"] = old_style

    def test_inbox_jsonl_consumption_idempotency_and_owner_guard(self) -> None:
        # Create `panel-proj` owned by Claude Code session `claude-owner`.
        self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "claude-owner", "prompt": "/dev-lead panel-proj"},
            home=self.home,
        )

        # Also bind a second (older/stale) Cursor session that lost ownership after Claude reclaims.
        self.mod.process_hook_payload(
            {
                "hook_event_name": "beforeSubmitPrompt",
                "conversation_id": "cursor-stale",
                "workspace_roots": ["/repo"],
                "prompt": "/dev-lead panel-proj",
            },
            home=self.home,
        )
        self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "claude-owner", "prompt": "/dev-lead panel-proj"},
            home=self.home,
        )

        # Panel writes unread, already-read, and duplicate-id entries into inbox.jsonl.
        inbox_path = self.home / "panel-proj" / "inbox.jsonl"
        _append_jsonl(inbox_path, {"id": "d-old", "message": "[拍板 P0] 已读忽略", "read": True})
        _append_jsonl(inbox_path, {"id": "d-1", "decisionId": "P1", "message": "[拍板 P1] 选方案 A", "createdAt": "2026-12-25T03:00:00Z"})
        _append_jsonl(inbox_path, {"id": "d-1", "decisionId": "P1", "message": "[拍板 P1] 重复条应去重"})
        _append_jsonl(inbox_path, {"id": "d-2", "decisionId": "P2", "text": "[拍板 P2] 先合并 PR #42"})

        # Stale non-owner Cursor session MUST NOT drain inbox.jsonl!
        stale_res = self.mod.process_hook_payload(
            {
                "hook_event_name": "beforeSubmitPrompt",
                "conversation_id": "cursor-stale",
                "workspace_roots": ["/repo"],
                "prompt": "还在吗",
            },
            home=self.home,
        )
        self.assertIn("已交接", stale_res["additional_context"])
        self.assertNotIn("[dev-lead 面板待执行拍板]", stale_res["additional_context"])
        self.assertGreater(inbox_path.stat().st_size, 0)

        # Real owner Claude Code session consumes unread messages on pre_turn.
        res1 = self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "claude-owner", "prompt": "继续"},
            home=self.home,
        )
        ctx1 = res1["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[dev-lead 面板待执行拍板]", ctx1)
        self.assertIn("[拍板 P1] 选方案 A", ctx1)
        self.assertIn("[拍板 P2] 先合并 PR #42", ctx1)
        self.assertNotIn("已读忽略", ctx1)
        self.assertNotIn("重复条应去重", ctx1)
        self.assertEqual(inbox_path.read_text(encoding="utf-8"), "")

        # Next turn is 100% idempotent (zero duplicate delivery).
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "UserPromptSubmit", "session_id": "claude-owner", "prompt": "下一步"},
                home=self.home,
            ),
            {},
        )

        # Even if an external buggy process re-appends an already-delivered id `d-1`, hook deduplicates it,
        # while a fresh `d-3` and a trailing partial line are handled safely.
        with inbox_path.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": "d-1", "message": "旧重放"}, ensure_ascii=False) + "\n")
            fh.write(json.dumps({"id": "d-3", "message": "[拍板 P3] 发布 v2"}, ensure_ascii=False) + "\n")
            fh.write('{"id": "d-4", "message": "半截未写完')
        res2 = self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "claude-owner", "prompt": "查收"},
            home=self.home,
        )
        ctx2 = res2["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[拍板 P3] 发布 v2", ctx2)
        self.assertNotIn("旧重放", ctx2)
        # Trailing incomplete JSON fragment was preserved rather than silently dropped.
        self.assertEqual(inbox_path.read_text(encoding="utf-8"), '{"id": "d-4", "message": "半截未写完')

        # Finish writing the trailing line and consume it on the next turn.
        with inbox_path.open("a", encoding="utf-8") as fh:
            fh.write('终于写完"}\n')
        res3 = self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "claude-owner", "prompt": "再查收"},
            home=self.home,
        )
        self.assertIn("半截未写完终于写完", res3["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(inbox_path.read_text(encoding="utf-8"), "")

    def test_cli_subprocess_harness_flag_and_fail_open(self) -> None:
        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(self.home)
        env.pop("DEV_LEAD_STYLE", None)
        env.pop("CODEX_THREAD_ID", None)

        # 1. `--harness claude`
        p_claude = subprocess.run(
            [sys.executable, str(HOOK_PATH), "--harness", "claude"],
            input=json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "cli-claude-1",
                    "prompt": "/dev-lead cli-proj",
                    "cwd": "/tmp/cli",
                }
            ),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        out_claude = json.loads(p_claude.stdout)
        self.assertEqual(out_claude["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("实例=cli-proj", out_claude["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn(r"\color{#", out_claude["hookSpecificOutput"]["additionalContext"])

        # 2. `--harness=codex` taking over `cli-proj`
        p_codex = subprocess.run(
            [sys.executable, str(HOOK_PATH), "--harness=codex"],
            input=json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "cli-codex-2",
                    "prompt": "/dev-lead cli-proj",
                    "cwd": "/tmp/codex",
                }
            ),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        out_codex = json.loads(p_codex.stdout)
        self.assertIn("触发=takeover", out_codex["additionalContext"])
        meta = json.loads((self.home / "cli-proj" / ".owner.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["harness"], "codex")
        self.assertEqual(meta["conversationId"], "cli-codex-2")

        # 3. Auto-detect Cursor without --harness flag
        p_cursor = subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input=json.dumps(
                {
                    "hook_event_name": "beforeSubmitPrompt",
                    "conversation_id": "cli-cursor-3",
                    "workspace_roots": ["/tmp/cursor"],
                    "prompt": "/dev-lead cli-proj",
                }
            ),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        out_cursor = json.loads(p_cursor.stdout)
        self.assertIn("触发=takeover", out_cursor["additional_context"])

        # 4. Invalid --harness flag fails open with `{}` and exit code 0
        p_bad = subprocess.run(
            [sys.executable, str(HOOK_PATH), "--harness", "nonexistent"],
            input=json.dumps({"prompt": "/dev-lead cli-proj"}),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(p_bad.stdout), {})

        # 5. Missing value for --harness fails open with `{}` and exit code 0
        p_missing = subprocess.run(
            [sys.executable, str(HOOK_PATH), "--harness"],
            input="{}",
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(p_missing.stdout), {})

    def test_inbox_delivery_across_codex_cursor_antigravity_and_takeover(self) -> None:
        # 1. Codex receives queued inbox item on normal turn
        self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "thread_id": "x-inbox", "prompt": "/dev-lead x-proj"},
            home=self.home,
        )
        _append_jsonl(self.home / "x-proj" / "inbox.jsonl", {"id": "x1", "message": "[拍板 X1] 走方案二"})
        res_x = self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "thread_id": "x-inbox", "prompt": "查下进度"},
            home=self.home,
        )
        self.assertIn("[dev-lead 面板待执行拍板]", res_x["additionalContext"])
        self.assertIn("[拍板 X1] 走方案二", res_x["additionalContext"])
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "UserPromptSubmit", "thread_id": "x-inbox", "prompt": "继续"},
                home=self.home,
            ),
            {},
        )

        # 2. Cursor takes over `x-proj` while a new inbox decision is waiting -> delivered immediately on takeover!
        _append_jsonl(self.home / "x-proj" / "inbox.jsonl", {"id": "c1", "content": "[拍板 C1] 合并分支"})
        res_cur = self.mod.process_hook_payload(
            {
                "hook_event_name": "beforeSubmitPrompt",
                "conversation_id": "cur-inbox",
                "workspace_roots": ["/repo"],
                "prompt": "/dev-lead x-proj",
            },
            home=self.home,
        )
        self.assertIn("触发=takeover", res_cur["additional_context"])
        self.assertIn("[dev-lead 面板待执行拍板]", res_cur["additional_context"])
        self.assertIn("[拍板 C1] 合并分支", res_cur["additional_context"])

        # 3. Antigravity also consumes inbox.jsonl cleanly as a systemMessage step
        art_agy = self.root / "brain-inbox-agy"
        self.mod.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "agy-inbox",
                "artifactDirectoryPath": str(art_agy),
                "lastUserInput": "/dev-lead x-proj",
            },
            home=self.home,
        )
        _append_jsonl(self.home / "x-proj" / "inbox.jsonl", {"id": "a1", "message": "[拍板 A1] 发版"})
        res_agy = self.mod.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "agy-inbox",
                "artifactDirectoryPath": str(art_agy),
                "lastUserInput": "继续",
            },
            home=self.home,
        )
        self.assertEqual(len(res_agy["injectSteps"]), 1)
        self.assertIn("[dev-lead 面板待执行拍板]", res_agy["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertIn("[拍板 A1] 发版", res_agy["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_symlink_cli_invocation_finds_harness_adapters(self) -> None:
        link_path = self.root / "dev-lead-hook-link.py"
        link_path.symlink_to(HOOK_PATH)
        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(self.home)
        env.pop("DEV_LEAD_STYLE", None)
        proc = subprocess.run(
            [sys.executable, str(link_path), "--harness", "cursor"],
            input=json.dumps(
                {
                    "hook_event_name": "beforeSubmitPrompt",
                    "conversation_id": "sym-cur-1",
                    "workspace_roots": ["/repo/sym"],
                    "prompt": "/dev-lead sym-proj",
                }
            ),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertIn("实例=sym-proj", out["additional_context"])
        self.assertNotIn(r"\color{#", out["additional_context"])


if __name__ == "__main__":
    unittest.main()
