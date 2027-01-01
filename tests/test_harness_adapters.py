"""Tests for Layer 2 pluggable `plugins/harnesses/` registry, 4 built-in plugins, and custom extensibility."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "dev-lead-hook.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from plugins import harnesses as ph  # noqa: E402


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("dev_lead_hook_harnesses", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _append_jsonl(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


class _CustomWindsurfPlugin(ph.HarnessPlugin):
    """Minimal custom plugin proving zero hook changes are needed to add a new harness."""

    name = "windsurf"
    aliases = ("codeium", "cascade-ws")
    supports_katex = False
    supports_user_markdown = False
    reuses_stale_user_input = False
    detect_priority = 15

    def matches_payload(self, raw: dict[str, Any]) -> bool:
        return "windsurf_session_id" in raw or raw.get("client") == "windsurf"

    def detect_session_id(self, raw: dict[str, Any]) -> str:
        return str(raw.get("windsurf_session_id") or "").strip()

    def parse_event(self, raw: dict[str, Any]) -> ph.NormalizedEvent:
        ev = str(raw.get("event") or "").strip()
        sid = self.detect_session_id(raw)
        kind: ph.EventKind = "ignore"
        if sid:
            if ev == "prompt":
                kind = "pre_turn"
            elif ev == "tool":
                kind = "pre_tool"
        return ph.NormalizedEvent(
            harness=self.name,
            kind=kind,
            session_id=sid,
            cwd=str(raw.get("cwd") or ""),
            user_input=str(raw.get("prompt") or ""),
            tool_name=str(raw.get("tool") or ""),
            tool_input=raw.get("args") or {},
            raw_event_name=ev,
            supports_katex=self.supports_katex,
            supports_user_markdown=self.supports_user_markdown,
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
        parts = [m for m in (*inject_messages, *(user_notices or [])) if m]
        return {"windsurfContext": "\n\n".join(parts)} if parts else {}

    def format_pre_tool_use_output(self, decision: str, reason: str = "") -> dict[str, Any]:
        if str(decision).upper() == "DENY" and reason:
            return {"windsurfAction": "block", "message": reason}
        return {}

    def format_rename_hint(self, title: str, *, session_id: str = "", confirm_cmd: str = "") -> str:
        del session_id, confirm_cmd
        return f"Windsurf 改名提示：`{title}`"

    def hook_config_spec(self, hook_cmd: str) -> dict[str, Any]:
        return {"harness": self.name, "config_path": "~/.windsurf/hooks.json", "format": "keyed_object", "events": {"prompt": hook_cmd}}


class HarnessPluginRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "dev-lead"
        self.mod = _load_hook_module()

    def tearDown(self) -> None:
        ph.unregister_plugin("windsurf")
        self.tmp.cleanup()

    def test_builtin_registry_list_get_aliases_and_hook_config_specs(self) -> None:
        names = [p.name for p in ph.list_plugins()]
        self.assertEqual(set(names), {"antigravity", "claude", "codex", "cursor"})
        self.assertEqual(names[0], "antigravity")

        self.assertIsInstance(ph.get_plugin("agy"), ph.AntigravityPlugin)
        self.assertIsInstance(ph.get_plugin("claude-code"), ph.ClaudePlugin)
        self.assertIsInstance(ph.get_plugin("openai-codex"), ph.CodexPlugin)
        self.assertIsInstance(ph.get_plugin("cursor-ide"), ph.CursorPlugin)
        with self.assertRaises(ValueError):
            ph.get_plugin("unknown-harness")

        for plugin in ph.list_plugins():
            spec = plugin.hook_config_spec("/opt/hooks/dev-lead-hook.py")
            self.assertEqual(spec["harness"], plugin.name)
            self.assertIn("config_path", spec)
            self.assertIn("events", spec)
            self.assertTrue(spec["events"])
            hint = plugin.format_rename_hint("🐱 demo")
            self.assertIn("🐱 demo", hint)

        codex_spec = ph.get_plugin("codex").hook_config_spec("/opt/hooks/dev-lead-hook.py")
        self.assertEqual(codex_spec["format"], "settings_hooks_array")
        self.assertNotIn("root_key", codex_spec)
        self.assertEqual(codex_spec["events"]["UserPromptSubmit"][0]["hooks"][0]["type"], "command")
        self.assertEqual(codex_spec["events"]["SessionStart"][0]["matcher"], "compact")
        self.assertEqual(
            codex_spec["events"]["PreToolUse"][0]["matcher"],
            "^(Bash|exec_command|unified_exec|shell|apply_patch|write_file|edit_file|spawn_agent|send_input)$",
        )

        cursor_spec = ph.get_plugin("cursor").hook_config_spec("/opt/hooks/dev-lead-hook.py")
        self.assertEqual(cursor_spec["format"], "versioned_hooks_array")
        self.assertEqual(set(cursor_spec["events"].keys()), {"beforeSubmitPrompt", "sessionStart", "preToolUse"})

    def test_detect_and_parse_all_four_harnesses_including_tool_name_and_input(self) -> None:
        # 1. Antigravity
        agy_turn = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "conv-agy-1",
            "artifactDirectoryPath": str(self.root / "art-agy"),
            "transcriptPath": str(self.root / "agy.jsonl"),
            "lastUserInput": "/dev-lead ops",
            "cwd": "/repo/agy",
        }
        agy_p = ph.detect_plugin(agy_turn)
        self.assertIsInstance(agy_p, ph.AntigravityPlugin)
        self.assertTrue(agy_p.supports_katex)
        self.assertTrue(agy_p.supports_user_markdown)
        self.assertEqual(agy_p.detect_session_id(agy_turn), "conv-agy-1")
        ev_agy = agy_p.parse_event(agy_turn)
        self.assertEqual((ev_agy.harness, ev_agy.kind, ev_agy.session_id), ("antigravity", "pre_turn", "conv-agy-1"))

        agy_tool_ev = agy_p.parse_event(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-agy-1",
                "toolCall": {"id": "t1", "name": "write_to_file", "args": {"TargetFile": "/tmp/a.md"}},
            }
        )
        self.assertEqual(agy_tool_ev.kind, "pre_tool")
        self.assertEqual(agy_tool_ev.tool_name, "write_to_file")
        self.assertEqual(agy_tool_ev.tool_input, {"TargetFile": "/tmp/a.md"})

        # 2. Claude Code
        claude_turn = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "claude-s1",
            "prompt": "/dev-lead api",
            "transcript_path": str(self.root / "claude.jsonl"),
            "cwd": "/repo/claude",
        }
        claude_p = ph.detect_plugin(claude_turn)
        self.assertIsInstance(claude_p, ph.ClaudePlugin)
        self.assertFalse(claude_p.supports_katex)
        self.assertFalse(claude_p.supports_user_markdown)
        c_tool = claude_p.parse_event(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "claude-s1",
                "tool_name": "Edit",
                "tool_input": {"file_path": "/repo/state.md"},
            }
        )
        self.assertEqual((c_tool.kind, c_tool.tool_name, c_tool.tool_input), ("pre_tool", "Edit", {"file_path": "/repo/state.md"}))
        self.assertEqual(
            claude_p.parse_event({"hook_event_name": "SessionStart", "source": "compact", "session_id": "claude-s1"}).kind,
            "post_compact",
        )
        self.assertEqual(
            claude_p.parse_event({"hook_event_name": "SessionStart", "source": "startup", "session_id": "claude-s1"}).kind,
            "ignore",
        )

        # 3. Codex (thread_id & CODEX_THREAD_ID env fallback without hijacking Antigravity/Claude/Cursor)
        codex_turn = {
            "hook_event_name": "UserPromptSubmit",
            "thread_id": "codex-t1",
            "prompt": "/dev-lead cx",
            "rollout_path": str(self.root / "codex.jsonl"),
            "cwd": "/repo/codex",
        }
        codex_p = ph.detect_plugin(codex_turn)
        self.assertIsInstance(codex_p, ph.CodexPlugin)
        x_tool = codex_p.parse_event(
            {
                "hook_event_name": "PreToolUse",
                "thread_id": "codex-t1",
                "tool_name": "shell",
                "tool_input": '{"command": "rm state.md"}',
            }
        )
        self.assertEqual(x_tool.kind, "pre_tool")
        self.assertEqual(x_tool.tool_name, "shell")
        self.assertEqual(x_tool.tool_input, {"command": "rm state.md"})

        old_env = os.environ.get("CODEX_THREAD_ID")
        try:
            os.environ["CODEX_THREAD_ID"] = "thread-env-77"
            self.assertIsInstance(ph.detect_plugin({"prompt": "/dev-lead env-proj"}), ph.CodexPlugin)
            self.assertEqual(ph.detect_plugin({"prompt": "/dev-lead env-proj"}).detect_session_id({}), "thread-env-77")
            self.assertIsInstance(ph.detect_plugin(agy_turn), ph.AntigravityPlugin)
            self.assertIsInstance(ph.detect_plugin(claude_turn), ph.ClaudePlugin)
        finally:
            if old_env is None:
                os.environ.pop("CODEX_THREAD_ID", None)
            else:
                os.environ["CODEX_THREAD_ID"] = old_env

        # 4. Cursor
        cursor_turn = {
            "hook_event_name": "beforeSubmitPrompt",
            "conversation_id": "cursor-c1",
            "workspace_roots": ["/repo/cursor-main", "/repo/cursor-aux"],
            "prompt": "/dev-lead cur",
        }
        cursor_p = ph.detect_plugin(cursor_turn)
        self.assertIsInstance(cursor_p, ph.CursorPlugin)
        cur_ev = cursor_p.parse_event(cursor_turn)
        self.assertEqual((cur_ev.kind, cur_ev.session_id, cur_ev.cwd), ("pre_turn", "cursor-c1", "/repo/cursor-main"))
        cur_tool = cursor_p.parse_event(
            {
                "hook_event_name": "preToolUse",
                "conversation_id": "cursor-c1",
                "tool_name": "Shell",
                "tool_input": {"command": "echo hi"},
            }
        )
        self.assertEqual((cur_tool.kind, cur_tool.tool_name, cur_tool.tool_input), ("pre_tool", "Shell", {"command": "echo hi"}))

    def test_native_output_formatting_for_all_four_harnesses(self) -> None:
        agy = ph.get_plugin("antigravity")
        self.assertEqual(
            agy.format_pre_invocation_output(["m1"], ["n1"]),
            {
                "injectSteps": [
                    {"systemMessage": {"systemMessage": "m1"}},
                    {"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": "n1"}}},
                ]
            },
        )
        self.assertEqual(agy.format_pre_tool_use_output("DENY", "blocked"), {"decision": "deny", "reason": "blocked"})
        self.assertEqual(agy.format_pre_tool_use_output("ALLOW", ""), {})

        claude = ph.get_plugin("claude")
        self.assertEqual(
            claude.format_pre_invocation_output(["m1"], ["n1"], raw_event_name="UserPromptSubmit"),
            {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "m1\n\nn1"}},
        )
        self.assertEqual(
            claude.format_pre_tool_use_output("DENY", "blocked"),
            {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "blocked"}},
        )
        self.assertEqual(claude.format_pre_tool_use_output("ALLOW"), {})

        codex = ph.get_plugin("codex")
        self.assertEqual(
            codex.format_pre_invocation_output(["m1"], ["n1"]),
            {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "m1\n\nn1"}},
        )
        self.assertEqual(
            codex.format_pre_invocation_output(["m1"], event_kind="post_compact"),
            {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "m1"}},
        )
        self.assertEqual(
            codex.format_pre_invocation_output(["m1"], raw_event_name="SessionStart"),
            {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "m1"}},
        )
        self.assertEqual(codex.format_pre_invocation_output([]), {})
        self.assertEqual(
            codex.format_pre_tool_use_output("DENY", "blocked"),
            {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "blocked"}},
        )
        self.assertEqual(codex.format_pre_tool_use_output("ALLOW"), {})

        cursor = ph.get_plugin("cursor")
        self.assertEqual(
            cursor.format_pre_invocation_output(["m1"], ["n1"]),
            {"continue": True, "additional_context": "m1\n\nn1"},
        )
        self.assertEqual(
            cursor.format_pre_invocation_output(["m1"], ["n1"], raw_event_name="beforeSubmitPrompt"),
            {"continue": True, "additional_context": "m1\n\nn1"},
        )
        self.assertEqual(
            cursor.format_pre_invocation_output([], raw_event_name="beforeSubmitPrompt"),
            {"continue": True},
        )
        self.assertEqual(
            cursor.format_pre_invocation_output(["m1"], raw_event_name="sessionStart", event_kind="post_compact"),
            {"additional_context": "m1"},
        )
        self.assertEqual(
            cursor.format_pre_invocation_output([], raw_event_name="sessionStart", event_kind="post_compact"),
            {},
        )
        self.assertEqual(
            cursor.format_pre_invocation_output(["m1"], event_kind="post_compact"),
            {"additional_context": "m1"},
        )
        self.assertEqual(
            cursor.format_pre_invocation_output([], event_kind="post_compact"),
            {},
        )
        self.assertEqual(
            cursor.format_pre_tool_use_output("DENY", "blocked"),
            {"permission": "deny", "user_message": "blocked", "agent_message": "blocked"},
        )
        self.assertEqual(cursor.format_pre_tool_use_output("ALLOW"), {})

    def test_register_custom_plugin_extensibility_end_to_end(self) -> None:
        """Registering a brand-new plugin class works end-to-end with zero hook code changes."""
        ph.register_plugin(_CustomWindsurfPlugin)
        self.assertIn("windsurf", [p.name for p in ph.list_plugins()])
        self.assertIsInstance(ph.get_plugin("codeium"), _CustomWindsurfPlugin)

        with self.assertRaises(ValueError):
            ph.register_plugin(_CustomWindsurfPlugin)

        # 1. Create instance via auto-detected Windsurf payload
        res = self.mod.process_hook_payload(
            {"windsurf_session_id": "ws-1", "event": "prompt", "prompt": "/dev-lead ws-proj", "cwd": "/repo/ws"},
            home=self.home,
        )
        self.assertIn("windsurfContext", res)
        self.assertIn("实例=ws-proj", res["windsurfContext"])
        self.assertIn("Windsurf 改名提示：`🐱 ws-proj`", res["windsurfContext"])
        self.assertNotIn(r"\color{#", res["windsurfContext"])

        # 2. PreToolUse readonly_projection gate blocks editing ws-proj/state.md using Windsurf native format!
        deny = self.mod.process_hook_payload(
            {
                "windsurf_session_id": "ws-1",
                "event": "tool",
                "tool": "write_to_file",
                "args": {"TargetFile": str(self.home / "ws-proj" / "state.md")},
            },
            home=self.home,
        )
        self.assertEqual(deny.get("windsurfAction"), "block")
        self.assertIn("只读投影", deny.get("message", ""))

    def test_cross_harness_takeover_sqlite_owner_and_native_pretool_deny(self) -> None:
        # Unbound ordinary prompt creates zero files / DB (Cursor beforeSubmitPrompt returns {"continue": True}).
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "UserPromptSubmit", "session_id": "plain-c", "prompt": "hello"},
                home=self.home,
            ),
            {},
        )
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "beforeSubmitPrompt", "conversation_id": "plain-cur", "workspace_roots": ["/work/c"], "prompt": "hello"},
                home=self.home,
            ),
            {"continue": True},
        )
        self.assertFalse((self.home / core.DB_FILENAME).exists())

        # 1. Claude creates `shared-proj`.
        res_c = self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "claude-s1", "prompt": "/dev-lead shared-proj", "cwd": "/work/claude"},
            home=self.home,
        )
        self.assertEqual(res_c["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        conn = core.open_db(self.home)
        try:
            owner1 = core.get_owner(conn, "shared-proj")
            self.assertEqual((owner1["owner_session"], owner1["owner_harness"]), ("claude-s1", "claude"))
        finally:
            conn.close()

        # 2. Cursor takes over `shared-proj` -> SQLite single owner updates; Claude PreToolUse denied natively.
        res_cur = self.mod.process_hook_payload(
            {"hook_event_name": "beforeSubmitPrompt", "conversation_id": "cursor-c2", "workspace_roots": ["/work/cursor"], "prompt": "/dev-lead shared-proj"},
            home=self.home,
        )
        self.assertIs(res_cur.get("continue"), True)
        self.assertIn("触发=takeover", res_cur["additional_context"])

        deny_c = self.mod.process_hook_payload(
            {"hook_event_name": "PreToolUse", "session_id": "claude-s1", "tool_name": "Edit", "tool_input": {"file_path": "/tmp/foo.py"}},
            home=self.home,
        )
        self.assertEqual(deny_c["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("cursor-c", deny_c["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "preToolUse", "conversation_id": "cursor-c2", "tool_name": "Edit", "tool_input": {"file_path": "/tmp/foo.py"}},
                home=self.home,
            ),
            {},
        )

        # 3. Codex takes over -> Cursor preToolUse denied natively.
        res_x = self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "thread_id": "codex-t3", "prompt": "/dev-lead shared-proj", "cwd": "/work/codex"},
            home=self.home,
        )
        self.assertEqual(res_x["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("触发=takeover", res_x["hookSpecificOutput"]["additionalContext"])
        deny_cur = self.mod.process_hook_payload(
            {"hook_event_name": "preToolUse", "conversation_id": "cursor-c2", "tool_name": "Shell", "tool_input": {"command": "touch a"}},
            home=self.home,
        )
        self.assertEqual(deny_cur["permission"], "deny")
        self.assertIn("codex-t3", deny_cur["user_message"])

        # 4. Antigravity takes over -> Codex PreToolUse denied natively via hookSpecificOutput.
        res_a = self.mod.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "agy-conv-4",
                "artifactDirectoryPath": str(self.root / "brain-agy"),
                "lastUserInput": "/dev-lead shared-proj",
                "cwd": "/work/agy",
            },
            home=self.home,
        )
        self.assertIn("触发=takeover", res_a["injectSteps"][0]["systemMessage"]["systemMessage"])
        deny_x = self.mod.process_hook_payload(
            {"hook_event_name": "PreToolUse", "thread_id": "codex-t3", "tool_name": "shell", "tool_input": {"command": "echo hi"}},
            home=self.home,
        )
        self.assertEqual(deny_x["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertEqual(deny_x["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("agy-conv", deny_x["hookSpecificOutput"]["permissionDecisionReason"])

    def test_claude_session_start_compact_and_incremental_transcript_scanners(self) -> None:
        transcript = self.root / "claude-t.jsonl"
        _append_jsonl(transcript, {"type": "user", "message": {"role": "user", "content": "/dev-lead c-proj"}})
        self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "cl-1", "prompt": "/dev-lead c-proj", "transcript_path": str(transcript)},
            home=self.home,
        )
        conn = core.open_db(self.home)
        try:
            core.create_decision(conn, self.home, "c-proj", "升级到 SQLite 内核", decision_id="P7", body="确认是否将该项目全面切换至单机 SQLite 状态内核", allow_freeform=True)
        finally:
            conn.close()

        _append_jsonl(transcript, {"type": "system", "subtype": "compact_boundary", "content": "Compacted"})
        res_cp = self.mod.process_hook_payload(
            {"hook_event_name": "SessionStart", "source": "compact", "session_id": "cl-1", "transcript_path": str(transcript)},
            home=self.home,
        )
        ctx = res_cp["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(res_cp["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("触发=compact", ctx)
        self.assertIn("升级到 SQLite 内核", ctx)
        self.assertNotIn(r"\color{#", ctx)

        # Next UserPromptSubmit does NOT double-fire compact recovery.
        _append_jsonl(transcript, {"type": "user", "message": {"role": "user", "content": "继续"}})
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "UserPromptSubmit", "session_id": "cl-1", "prompt": "继续", "transcript_path": str(transcript)},
                home=self.home,
            ),
            {},
        )

        # Codex SessionStart[compact] emits hookSpecificOutput with SessionStart event name.
        self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "thread_id": "cx-compact-1", "prompt": "/dev-lead cx-proj"},
            home=self.home,
        )
        cx_cp = self.mod.process_hook_payload(
            {"hook_event_name": "SessionStart", "source": "compact", "thread_id": "cx-compact-1"},
            home=self.home,
        )
        self.assertEqual(cx_cp["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("触发=compact", cx_cp["hookSpecificOutput"]["additionalContext"])

        # Cursor beforeSubmitPrompt (idle -> {"continue": True}) and sessionStart[compact] (additional_context only).
        cur_init = self.mod.process_hook_payload(
            {"hook_event_name": "beforeSubmitPrompt", "conversation_id": "cur-compact-1", "workspace_roots": ["/repo/cur"], "prompt": "/dev-lead cur-proj"},
            home=self.home,
        )
        self.assertIs(cur_init.get("continue"), True)
        self.assertIn("实例=cur-proj", cur_init["additional_context"])
        cur_idle = self.mod.process_hook_payload(
            {"hook_event_name": "beforeSubmitPrompt", "conversation_id": "cur-compact-1", "workspace_roots": ["/repo/cur"], "prompt": "继续"},
            home=self.home,
        )
        self.assertEqual(cur_idle, {"continue": True})
        cur_cp = self.mod.process_hook_payload(
            {"hook_event_name": "sessionStart", "source": "compact", "conversation_id": "cur-compact-1", "workspace_roots": ["/repo/cur"]},
            home=self.home,
        )
        self.assertNotIn("continue", cur_cp)
        self.assertIn("触发=compact", cur_cp["additional_context"])
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "sessionStart", "source": "startup", "conversation_id": "cur-compact-1"},
                home=self.home,
            ),
            {},
        )

        # Codex partial-line safety + token_count + context_compacted
        x_path = self.root / "x-rollout.jsonl"
        x_state: dict[str, Any] = {}
        x_plugin = ph.get_plugin("codex")
        x_path.write_text('{"type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":162000', encoding="utf-8")
        self.assertEqual(x_plugin.scan_transcript(str(x_path), x_state)["offset"], 0)
        with x_path.open("a", encoding="utf-8") as fh:
            fh.write(',"cached_input_tokens":100000}}}}\n')
        self.assertEqual(x_plugin.scan_transcript(str(x_path), x_state)["latest_context_tokens"], 162000)
        _append_jsonl(x_path, {"type": "event_msg", "payload": {"type": "context_compacted"}})
        xs3 = x_plugin.scan_transcript(str(x_path), x_state)
        self.assertGreater(xs3["max_checkpoint_step"], -1)
        self.assertEqual(xs3["latest_context_tokens"], 0)

    def test_symlink_cli_invocation_and_fail_open_invalid_harness(self) -> None:
        link_path = self.root / "dev-lead-hook-link.py"
        try:
            link_path.symlink_to(HOOK_PATH)
            invoke_target = link_path
        except OSError:
            if os.name != "nt":
                raise
            invoke_target = HOOK_PATH
        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(self.home)
        env.pop("DEV_LEAD_STYLE", None)

        proc = subprocess.run(
            [sys.executable, str(invoke_target), "--harness", "cursor"],
            input=json.dumps(
                {"hook_event_name": "beforeSubmitPrompt", "conversation_id": "sym-1", "workspace_roots": ["/repo/sym"], "prompt": "/dev-lead sym-proj"}
            ),
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertIs(out.get("continue"), True)
        self.assertIn("实例=sym-proj", out["additional_context"])
        self.assertNotIn(r"\color{#", out["additional_context"])

        # Unknown --harness fails open with `{}` and exit code 0.
        bad = subprocess.run(
            [sys.executable, str(HOOK_PATH), "--harness", "nonexistent"],
            input=json.dumps({"prompt": "/dev-lead x"}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(bad.stdout), {})

    def test_builtin_harness_manifests_sync_and_facade_class_identity(self) -> None:
        from runtime.plugins import load_manifest, sync_plugins

        builtin_root = REPO_ROOT / "plugins" / "builtin"
        expected_harnesses = {
            "antigravity": ("harness-antigravity", ph.AntigravityPlugin, False, "agentapi"),
            "claude": ("harness-claude", ph.ClaudePlugin, True, "inbox_queued"),
            "codex": ("harness-codex", ph.CodexPlugin, True, "inbox_queued"),
            "cursor": ("harness-cursor", ph.CursorPlugin, True, "inbox_queued"),
        }

        for hid, (dir_name, expected_cls, expect_badge, expect_mode) in expected_harnesses.items():
            pdir = builtin_root / dir_name
            self.assertTrue((pdir / "dev-lead-plugin.json").is_file())
            self.assertTrue((pdir / "entry.py").is_file())
            manifest = load_manifest(pdir)
            self.assertEqual(manifest.id, f"builtin.{dir_name}")
            contribs = manifest.contributes.get("harnesses")
            self.assertIsInstance(contribs, list)
            self.assertEqual(contribs[0]["harnessId"], hid)
            self.assertEqual(contribs[0]["transportSpec"]["mode"], expect_mode)
            self.assertEqual(bool(contribs[0]["badge"].get("show")), expect_badge)
            self.assertIn("hookConfigSpec", contribs[0])
            # Backward-compatibility facade class identity is 100% preserved.
            self.assertIs(type(ph.get_plugin(hid)), expected_cls)

        sync_res = sync_plugins(self.home)
        self.assertTrue(sync_res["ok"])
        synced_by_id = {p["id"]: p for p in sync_res["plugins"]}
        for dir_name in ("harness-antigravity", "harness-claude", "harness-codex", "harness-cursor"):
            pid = f"builtin.{dir_name}"
            self.assertIn(pid, synced_by_id)
            self.assertEqual(synced_by_id[pid]["status"], "enabled")

    def test_pre_tool_use_matchers_only_intercept_mutating_shell_and_dispatch_tools(self) -> None:
        """Verify PreToolUse regex matchers hit mutating/shell/dispatch tools and skip high-frequency read/UI tools."""
        readonly_and_ui_tools = (
            "read_file",
            "view_file",
            "list_dir",
            "grep_search",
            "find_by_name",
            "update_focus",
            "update_steps",
            "search_web",
            "ask_question",
            "Read",
            "Grep",
            "Glob",
            "LS",
        )
        expected_cases = {
            "harness-antigravity": (
                "antigravity",
                "^(run_command|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content|delete_file|move_file|rename_file|apply_patch|invoke_subagent|send_message|manage_subagents)$",
                (
                    "run_command",
                    "write_file",
                    "edit_file",
                    "write_to_file",
                    "replace_file_content",
                    "multi_replace_file_content",
                    "delete_file",
                    "move_file",
                    "rename_file",
                    "apply_patch",
                    "invoke_subagent",
                    "send_message",
                    "manage_subagents",
                ),
            ),
            "harness-claude": (
                "claude",
                "^(Bash|Write|Edit|MultiEdit|NotebookEdit|Task|Agent|SendMessage)$",
                ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "Task", "Agent", "SendMessage"),
            ),
            "harness-codex": (
                "codex",
                "^(Bash|exec_command|unified_exec|shell|apply_patch|write_file|edit_file|spawn_agent|send_input)$",
                (
                    "Bash",
                    "exec_command",
                    "unified_exec",
                    "shell",
                    "apply_patch",
                    "write_file",
                    "edit_file",
                    "spawn_agent",
                    "send_input",
                ),
            ),
        }

        for dir_name, (harness_id, expected_regex, must_match) in expected_cases.items():
            manifest_path = REPO_ROOT / "plugins" / "builtin" / dir_name / "dev-lead-plugin.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            spec_events = manifest["contributes"]["harnesses"][0]["hookConfigSpec"]["events"]
            matcher = spec_events["PreToolUse"][0]["matcher"]
            self.assertEqual(matcher, expected_regex)
            self.assertEqual(
                ph.get_plugin(harness_id).hook_config_spec("/opt/hooks/dev-lead-hook.py")["events"]["PreToolUse"][0]["matcher"],
                expected_regex,
            )
            for tool in must_match:
                with self.subTest(harness=harness_id, match=tool):
                    self.assertIsNotNone(re.search(matcher, tool), f"{harness_id} matcher missed {tool!r}")
            for tool in readonly_and_ui_tools:
                with self.subTest(harness=harness_id, skip=tool):
                    self.assertIsNone(re.search(matcher, tool), f"{harness_id} matcher unexpectedly matched {tool!r}")
            # Anchors prevent substring matches on custom/unrelated read tools.
            self.assertIsNone(re.search(matcher, "Bash_readonly"))
            self.assertIsNone(re.search(matcher, "custom_write_file_preview"))

        cursor_manifest = json.loads(
            (REPO_ROOT / "plugins" / "builtin" / "harness-cursor" / "dev-lead-plugin.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("matcher", cursor_manifest["contributes"]["harnesses"][0]["hookConfigSpec"]["events"]["preToolUse"][0])

    def test_virtual_fifth_harness_normalize_hook_snapshot_and_disk_user_plugin(self) -> None:
        from runtime import build_decisions_snapshot, build_overview_snapshot
        from core import utils as cu

        # Graceful fallback for empty / unknown harnesses stays intact.
        self.assertEqual(cu.normalize_harness(""), "antigravity")
        self.assertEqual(cu.normalize_harness(None), "antigravity")
        self.assertEqual(cu.normalize_harness("totally-unknown"), "antigravity")
        self.assertEqual(cu.normalize_harness("cursor-ide"), "cursor")
        self.assertNotIn("windsurf", cu.VALID_HARNESSES)

        # 1. Runtime-registered 5th client works across normalize_harness, Hook SQLite owner, and snapshots.
        ph.register_plugin(_CustomWindsurfPlugin)
        self.assertIn("windsurf", cu.VALID_HARNESSES)
        self.assertEqual(cu.normalize_harness("windsurf"), "windsurf")
        self.assertEqual(cu.normalize_harness("codeium"), "windsurf")
        self.assertEqual(cu.normalize_harness("CASCADE-WS"), "windsurf")

        res = self.mod.process_hook_payload(
            {"windsurf_session_id": "ws-55", "event": "prompt", "prompt": "/dev-lead ws-fifth", "cwd": "/repo/ws"},
            home=self.home,
        )
        self.assertIn("windsurfContext", res)
        conn = core.open_db(self.home)
        try:
            owner = core.get_owner(conn, "ws-fifth")
            self.assertIsNotNone(owner)
            self.assertEqual(owner["owner_harness"], "windsurf")
            core.create_decision(conn, self.home, "ws-fifth", "验证第 5 端快照", decision_id="P1", body="确认第 5 客户端接入后的快照渲染与状态回传正确", allow_freeform=True)
        finally:
            conn.close()

        dec_snap = build_decisions_snapshot(self.home)
        ov_snap = build_overview_snapshot(self.home)
        for snap in (dec_snap, ov_snap):
            self.assertIn("windsurf", snap["harnesses"])
            self.assertEqual(snap["harnesses"]["windsurf"]["badge"]["label"], "Windsurf")
            self.assertEqual(snap["harnesses"]["windsurf"]["transportSpec"]["mode"], "inbox_queued")
            ws_inst = next(i for i in snap["instances"] if i["name"] == "ws-fifth")
            self.assertEqual(ws_inst["harness"], "windsurf")
            self.assertEqual(ws_inst["harnessBadge"]["id"], "windsurf")
            self.assertEqual(ws_inst["harnessBadge"]["label"], "Windsurf")

        # 2. Disk-installed user plugin under $DEV_LEAD_HOME/plugins/ works automatically in Hook & normalize_harness.
        user_home = self.root / "user-fifth-home"
        zed_dir = user_home / "plugins" / "harness-zed"
        zed_dir.mkdir(parents=True, exist_ok=True)
        (zed_dir / "dev-lead-plugin.json").write_text(
            json.dumps(
                {
                    "manifestVersion": 1,
                    "id": "local.harness-zed",
                    "name": "Zed Harness",
                    "version": "1.0.0",
                    "compatibility": {"pluginApiVersion": ">=1.0 <2.0", "requiredCapabilities": ["harness.v1"]},
                    "runtime": {"mode": "inproc_python", "entry": "entry.py:ZedPlugin"},
                    "contributes": {
                        "harnesses": [
                            {
                                "harnessId": "zed",
                                "aliases": ["zed-ide"],
                                "detectPriority": 18,
                                "badge": {"id": "zed", "label": "Zed", "tone": "zed", "show": True},
                                "transportSpec": {"mode": "inbox_queued", "defaultDelivery": "inbox_queued"},
                                "hookConfigSpec": {
                                    "configPath": "~/.zed/hooks.json",
                                    "format": "keyed_object",
                                    "rootKey": "dev-lead",
                                    "events": {"prompt": [{"command": "{command}"}]},
                                },
                            }
                        ]
                    },
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        (zed_dir / "entry.py").write_text(
            "from plugins.harnesses.base import HarnessPlugin, NormalizedEvent\n"
            "class ZedPlugin(HarnessPlugin):\n"
            "    name = 'zed'\n"
            "    aliases = ('zed-ide',)\n"
            "    detect_priority = 18\n"
            "    def matches_payload(self, raw): return 'zed_session_id' in raw\n"
            "    def detect_session_id(self, raw): return str(raw.get('zed_session_id') or '').strip()\n"
            "    def parse_event(self, raw):\n"
            "        sid = self.detect_session_id(raw)\n"
            "        return NormalizedEvent(harness=self.name, kind='pre_turn' if sid else 'ignore', session_id=sid, user_input=str(raw.get('prompt') or ''))\n"
            "    def format_pre_invocation_output(self, inject_messages, user_notices=None, **kw):\n"
            "        parts = [m for m in (*inject_messages, *(user_notices or [])) if m]\n"
            "        return {'zedContext': '\\n'.join(parts)} if parts else {}\n"
            "    def format_pre_tool_use_output(self, decision, reason=''): return {}\n"
            "    def format_rename_hint(self, title, **kw): return f'Zed: {title}'\n"
            "    def hook_config_spec(self, hook_cmd): return {'harness': 'zed', 'config_path': '~/.zed/hooks.json', 'format': 'keyed_object', 'events': {'prompt': hook_cmd}}\n",
            encoding="utf-8",
        )

        self.assertEqual(cu.normalize_harness("zed-ide", home=user_home), "zed")
        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(user_home)
        proc = subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input=json.dumps({"zed_session_id": "zed-s1", "prompt": "/dev-lead zed-proj"}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertIn("zedContext", out)
        self.assertIn("实例=zed-proj", out["zedContext"])
        z_snap = build_decisions_snapshot(user_home)
        self.assertIn("zed", z_snap["harnesses"])
        self.assertEqual(z_snap["instances"][0]["harness"], "zed")
        self.assertEqual(z_snap["instances"][0]["harnessBadge"], {"id": "zed", "label": "Zed", "tone": "zed"})

    def test_real_codex_0180_payload_detection_and_rollout_transcript_scan(self) -> None:
        """Verify verbatim Codex 0.180.0 stdin JSON (turn_id + rollout-*.jsonl) and rollout item_completed scanning."""
        codex_prompt = {
            "session_id": "01a2ad7f-70bd-7d03-8aed-17d64f9ada1c",
            "turn_id": "01a2ad7f-70cf-7562-89af-41b3de161ccd",
            "transcript_path": str(self.root / ".codex" / "sessions" / "rollout-2026-12-25T13-59-00-01a2ad7f.jsonl"),
            "cwd": "/repo/codex-real",
            "hook_event_name": "UserPromptSubmit",
            "model": "gpt-5.4",
            "permission_mode": "bypassPermissions",
            "prompt": "/dev-lead codex-real",
        }
        detected = ph.detect_plugin(codex_prompt)
        self.assertIsInstance(detected, ph.CodexPlugin)
        ev = detected.parse_event(codex_prompt)
        self.assertEqual((ev.harness, ev.kind, ev.session_id, ev.user_input), ("codex", "pre_turn", "01a2ad7f-70bd-7d03-8aed-17d64f9ada1c", "/dev-lead codex-real"))

        # Even without turn_id, rollout-*.jsonl transcript_path must identify Codex without hijacking Claude <uuid>.jsonl.
        rollout_only = {
            "session_id": "01a2ad7f-70bd-7d03-8aed-17d64f9ada1c",
            "transcript_path": "/home/u/.codex/sessions/2026/12/25/rollout-2026-12-25T13-59-00-01a2ad7f.jsonl",
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "git status"},
        }
        self.assertIsInstance(ph.detect_plugin(rollout_only), ph.CodexPlugin)

        claude_real = {
            "session_id": "f2715b2d-b498-4ac8-acdb-a9af4faac423",
            "transcript_path": "/home/u/.claude/projects/-tmp-work/f2715b2d-b498-4ac8-acdb-a9af4faac423.jsonl",
            "cwd": "/tmp/work",
            "prompt_id": "daa4f645-3614-4500-89e3-0e587f0571c7",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "/dev-lead claude-real",
        }
        self.assertIsInstance(ph.detect_plugin(claude_real), ph.ClaudePlugin)

        rollout_file = self.root / "rollout-2026-12-25T14-01-21-01a2ad81.jsonl"
        _append_jsonl(
            rollout_file,
            {
                "timestamp": "2026-12-25T14:01:21.124Z",
                "ordinal": 8,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "thread_id": "01a2ad81-977a-78b0-87cc-324d9125e562",
                    "turn_id": "01a2ad81-978d-7d42-ab03-2c5a3724257a",
                    "item": {
                        "type": "UserMessage",
                        "id": "01a2ad81-97e2-7353-83b6-7eeb065da82b",
                        "content": [{"type": "text", "text": "/dev-lead demo-rollout", "text_elements": []}],
                    },
                },
            },
        )
        _append_jsonl(
            rollout_file,
            {
                "timestamp": "2026-12-25T14:01:21.151Z",
                "ordinal": 11,
                "type": "token_usage_record",
                "payload": {
                    "usage": {"input_tokens": 234, "cached_input_tokens": 0, "output_tokens": 12, "total_tokens": 246}
                },
            },
        )
        hs: dict[str, Any] = {}
        scan = detected.scan_transcript(str(rollout_file), hs)
        self.assertEqual(scan["latest_user_step"], 1)
        self.assertEqual(scan["latest_user_text"], "/dev-lead demo-rollout")
        self.assertEqual(scan["latest_context_tokens"], 234)


if __name__ == "__main__":
    unittest.main()
