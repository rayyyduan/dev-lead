"""Unit and subprocess tests for hooks/dev-lead-hook.py."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK_PATH = Path(__file__).resolve().parent.parent / "hooks" / "dev-lead-hook.py"


EXPECTED_TIME_BAR = (
    r"$$\color{#5e5648}{\footnotesize\text{─}}\;"
    r"\color{#c8b89d}{\footnotesize\texttt{MM-DD HH:MM}}\;"
    r"\color{#5e5648}{\footnotesize\text{─}}$$"
)
EXPECTED_GREETING = r"> 🐱：$\color{#c8b89d}{\footnotesize\text{<随口猫语>}}$"


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("dev_lead_hook", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _append_jsonl(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


class DevLeadHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_hook_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "dev-lead"
        self.art_a = self.root / "brain-a"
        self.art_b = self.root / "brain-b"
        self.transcript_a = self.art_a / ".system_generated" / "logs" / "transcript.jsonl"
        self.transcript_b = self.art_b / ".system_generated" / "logs" / "transcript.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _pre_inv(
        self,
        *,
        conv_id: str,
        art_dir: Path,
        transcript: Path,
        last_input: str = "",
        invocation_num: int = 0,
        cwd: str = "/tmp/repo",
    ) -> dict:
        return self.mod.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": invocation_num,
                "conversationId": conv_id,
                "artifactDirectoryPath": str(art_dir),
                "transcriptPath": str(transcript),
                "lastUserInput": last_input,
                "cwd": cwd,
            },
            home=self.home,
        )

    def _pre_tool(self, *, conv_id: str, art_dir: Path, tool_name: str = "edit_file") -> dict:
        return self.mod.process_hook_payload(
            {
                "hookEventName": "PreToolUse",
                "conversationId": conv_id,
                "artifactDirectoryPath": str(art_dir),
                "toolCall": {"id": "t1", "name": tool_name, "args": {}},
            },
            home=self.home,
        )

    def test_ordinary_conversation_zero_disturbance(self) -> None:
        res = self._pre_inv(
            conv_id="conv-normal",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="帮我看下 /dev-lead 怎么设计的",
        )
        self.assertEqual(res, {})
        self.assertFalse((self.art_a / "scratch" / ".dev-lead").exists())
        self.assertFalse((self.art_a / "scratch" / ".dev-lead-hook.json").exists())
        self.assertEqual(self._pre_tool(conv_id="conv-normal", art_dir=self.art_a), {})

    def test_create_multi_instances_unique_cute_prefixes_and_no_mid_turn_repeat(self) -> None:
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead daily-bugs"})
        res1 = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead daily-bugs",
        )
        self.assertEqual(len(res1.get("injectSteps", [])), 1)
        msg1 = res1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(f"{EXPECTED_TIME_BAR}\n\n{EXPECTED_GREETING}\n\n正文...", msg1)
        self.assertTrue((self.home / "preferences.md").is_file())
        self.assertTrue((self.home / "daily-bugs" / "state.md").is_file())
        self.assertEqual((self.home / "daily-bugs" / ".owner").read_text(encoding="utf-8").strip(), "conv-a")

        # Follow-up invocationNum=1 in same turn injects nothing.
        self.assertEqual(
            self._pre_inv(
                conv_id="conv-a",
                art_dir=self.art_a,
                transcript=self.transcript_a,
                last_input="/dev-lead daily-bugs",
                invocation_num=1,
            ),
            {},
        )

        # Next normal turn with no compaction and no preference change injects nothing.
        _append_jsonl(self.transcript_a, {"step_index": 5, "type": "USER_INPUT", "content": "查一下登录超时问题"})
        self.assertEqual(
            self._pre_inv(
                conv_id="conv-a",
                art_dir=self.art_a,
                transcript=self.transcript_a,
                last_input="查一下登录超时问题",
            ),
            {},
        )

        # Second instance also uses the clean fixed 🐱： header with independent state.
        _append_jsonl(self.transcript_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead auth-refactor"})
        res2 = self._pre_inv(
            conv_id="conv-b",
            art_dir=self.art_b,
            transcript=self.transcript_b,
            last_input="/dev-lead auth-refactor",
        )
        msg2 = res2["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(f"{EXPECTED_TIME_BAR}\n\n{EXPECTED_GREETING}\n\n正文...", msg2)
        self.assertIn("实例=auth-refactor", msg2)

    def test_natural_language_after_dev_lead_does_not_create_bogus_instance(self) -> None:
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead 帮我查下这个bug"})
        res = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead 帮我查下这个bug",
        )
        self.assertEqual(len(res.get("injectSteps", [])), 1)
        self.assertIn("尚未绑定大管家实例", res["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertFalse((self.home / "帮我查下这个bug").exists())

    def test_checkpoint_auto_recovery_and_manual_compact_dev_lead_in_place(self) -> None:
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead daily-bugs"})
        self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead daily-bugs",
        )
        # Update state.md with live pending item & custom greeting line.
        state_path = self.home / "daily-bugs" / "state.md"
        state_path.write_text(
            "# daily-bugs\n\n专属前缀：**🦊：<随机狐狸关心话>**\n\n## 待拍板\n- P1：接口超时重试策略选择\n",
            encoding="utf-8",
        )

        # Auto-compaction emits CHECKPOINT DONE with no user command.
        _append_jsonl(self.transcript_a, {"step_index": 20, "type": "CHECKPOINT", "status": "DONE"})
        res_cp = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="继续",
        )
        self.assertEqual(len(res_cp.get("injectSteps", [])), 1)
        msg_cp = res_cp["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("触发=compact", msg_cp)
        self.assertIn(f"{EXPECTED_TIME_BAR}\n\n**🦊：<随机狐狸关心话>**\n\n正文...", msg_cp)
        self.assertNotIn("[daily-bugs] 正文", msg_cp)
        self.assertIn("P1：接口超时重试策略选择", msg_cp)

        # Next turn after recovery does not re-inject.
        _append_jsonl(self.transcript_a, {"step_index": 25, "type": "USER_INPUT", "content": "好的"})
        self.assertEqual(
            self._pre_inv(
                conv_id="conv-a",
                art_dir=self.art_a,
                transcript=self.transcript_a,
                last_input="好的",
            ),
            {},
        )

        # Manual `/compact /dev-lead` (without instance name) restores bound instance in place.
        _append_jsonl(self.transcript_a, {"step_index": 30, "type": "USER_INPUT", "content": "/compact /dev-lead"})
        _append_jsonl(self.transcript_a, {"step_index": 31, "type": "CHECKPOINT", "status": "DONE"})
        res_manual = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/compact /dev-lead",
        )
        self.assertEqual(len(res_manual.get("injectSteps", [])), 1)
        msg_manual = res_manual["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("触发=reattach", msg_manual)
        self.assertIn("实例=daily-bugs", msg_manual)
        self.assertNotIn("尚未绑定", msg_manual)

    def test_takeover_blocks_old_window_and_prevents_stale_wakeup_steal(self) -> None:
        # Turn 1 runs before transcript flushes USER_INPUT (tests pending_adopt path too).
        self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead daily-bugs",
        )
        # Subagent writes a summary while window A is open.
        (self.home / "daily-bugs" / "reports" / "T1-1.summary.md").write_text("结论：已确认根因\n", encoding="utf-8")

        # Window B takes over daily-bugs.
        _append_jsonl(self.transcript_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead daily-bugs"})
        res_b = self._pre_inv(
            conv_id="conv-b",
            art_dir=self.art_b,
            transcript=self.transcript_b,
            last_input="/dev-lead daily-bugs",
        )
        msg_b = res_b["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("触发=takeover", msg_b)
        self.assertIn("T1-1.summary.md", msg_b)
        self.assertEqual((self.home / "daily-bugs" / ".owner").read_text(encoding="utf-8").strip(), "conv-b")

        # Window A wakes up on a background SYSTEM_MESSAGE with stale lastUserInput="/dev-lead daily-bugs".
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead daily-bugs"})
        _append_jsonl(self.transcript_a, {"step_index": 6, "type": "SYSTEM_MESSAGE", "content": "subagent done"})
        res_a = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead daily-bugs",
        )
        # Window A MUST NOT steal ownership back; instead receives handoff notice.
        self.assertEqual((self.home / "daily-bugs" / ".owner").read_text(encoding="utf-8").strip(), "conv-b")
        self.assertIn("已交接", res_a["injectSteps"][0]["systemMessage"]["systemMessage"])

        # PreToolUse denies Window A and allows Window B.
        deny_a = self._pre_tool(conv_id="conv-a", art_dir=self.art_a, tool_name="edit_file")
        self.assertEqual(deny_a.get("decision"), "deny")
        self.assertEqual(self._pre_tool(conv_id="conv-b", art_dir=self.art_b, tool_name="edit_file"), {})

        # Intentional explicit reclaim in Window A (new USER_INPUT step) succeeds.
        _append_jsonl(self.transcript_a, {"step_index": 12, "type": "USER_INPUT", "content": "/dev-lead daily-bugs"})
        reclaim = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead daily-bugs",
        )
        self.assertIn("实例=daily-bugs", reclaim["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual((self.home / "daily-bugs" / ".owner").read_text(encoding="utf-8").strip(), "conv-a")
        self.assertEqual(self._pre_tool(conv_id="conv-a", art_dir=self.art_a), {})

    def test_global_preferences_hash_sync_across_instances(self) -> None:
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead daily-bugs"})
        _append_jsonl(self.transcript_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead perf"})
        self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.transcript_a, last_input="/dev-lead daily-bugs")
        self._pre_inv(conv_id="conv-b", art_dir=self.art_b, transcript=self.transcript_b, last_input="/dev-lead perf")

        # Update shared preferences.md.
        prefs = self.home / "preferences.md"
        prefs.write_text(prefs.read_text(encoding="utf-8") + "\n- 新增全局约束：不要动受保护测试机\n", encoding="utf-8")

        _append_jsonl(self.transcript_b, {"step_index": 3, "type": "USER_INPUT", "content": "查性能"})
        res_b = self._pre_inv(conv_id="conv-b", art_dir=self.art_b, transcript=self.transcript_b, last_input="查性能")
        self.assertEqual(len(res_b.get("injectSteps", [])), 1)
        self.assertIn("不要动受保护测试机", res_b["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Subsequent turn does not re-inject preferences.
        _append_jsonl(self.transcript_b, {"step_index": 5, "type": "USER_INPUT", "content": "继续"})
        self.assertEqual(
            self._pre_inv(conv_id="conv-b", art_dir=self.art_b, transcript=self.transcript_b, last_input="继续"),
            {},
        )

    def test_context_token_threshold_user_markdown_once_per_cycle(self) -> None:
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead daily-bugs"})
        self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.transcript_a, last_input="/dev-lead daily-bugs")

        # Below threshold: no warning.
        _append_jsonl(
            self.transcript_a,
            {"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 120000},
        )
        self.assertEqual(
            self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.transcript_a, last_input="a"),
            {},
        )

        # Crosses 150k (input_tokens + cache_read_tokens = 154,000): emits zero-model-token user_markdown once.
        _append_jsonl(
            self.transcript_a,
            {"step_index": 5, "type": "PLANNER_RESPONSE", "input_tokens": 4000, "cache_read_tokens": 150000},
        )
        warn = self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.transcript_a, last_input="b")
        self.assertEqual(len(warn.get("injectSteps", [])), 1)
        sm = warn["injectSteps"][0]["systemMessage"]
        self.assertEqual(sm["systemMessage"], "")
        self.assertIn("154k tokens", sm["metadata"]["user_markdown"])

        # Does not nag again in the same compaction cycle.
        _append_jsonl(
            self.transcript_a,
            {"step_index": 7, "type": "PLANNER_RESPONSE", "input_tokens": 3000, "cache_read_tokens": 158000},
        )
        self.assertEqual(
            self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.transcript_a, last_input="c"),
            {},
        )

        # After CHECKPOINT + crossing 150k again, warns once for the new cycle.
        _append_jsonl(self.transcript_a, {"step_index": 9, "type": "CHECKPOINT", "status": "DONE"})
        res_cp = self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.transcript_a, last_input="d")
        self.assertEqual(len(res_cp.get("injectSteps", [])), 1)
        self.assertIn("触发=compact", res_cp["injectSteps"][0]["systemMessage"]["systemMessage"])

        _append_jsonl(
            self.transcript_a,
            {"step_index": 12, "type": "PLANNER_RESPONSE", "input_tokens": 6000, "cache_read_tokens": 150000},
        )
        warn2 = self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.transcript_a, last_input="e")
        self.assertEqual(warn2["injectSteps"][0]["systemMessage"]["systemMessage"], "")
        self.assertIn("156k tokens", warn2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

    def test_subprocess_cli_stdin_stdout_contract(self) -> None:
        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(self.home)
        payload = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "conv-cli-1",
            "artifactDirectoryPath": str(self.art_a),
            "transcriptPath": str(self.transcript_a),
            "lastUserInput": "/dev-lead smoke-test",
            "cwd": "/tmp",
        }
        proc = subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertIn("injectSteps", out)
        self.assertIn(f"{EXPECTED_TIME_BAR}\n\n{EXPECTED_GREETING}\n\n正文...", out["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Invalid JSON fails open with `{}` and exit code 0.
        bad = subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input="{not-json",
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(bad.stdout), {})

    def test_manual_bind_after_bare_dev_lead_still_recovers_immediate_compact(self) -> None:
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead"})
        res1 = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead",
        )
        self.assertIn("尚未绑定", res1["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Skill manually creates and binds `custom-lead` during turn 2.
        inst_dir = self.home / "custom-lead"
        inst_dir.mkdir(parents=True, exist_ok=True)
        (self.home / "preferences.md").write_text("# prefs\n", encoding="utf-8")
        (inst_dir / "state.md").write_text("# custom-lead\n\n专属词：🐼\n\n## 待拍板\n- P9\n", encoding="utf-8")
        (inst_dir / ".owner").write_text("conv-a\n", encoding="utf-8")
        (self.art_a / "scratch" / ".dev-lead").write_text("custom-lead\n", encoding="utf-8")

        # Immediate compact happens BEFORE any normal turn 3!
        _append_jsonl(self.transcript_a, {"step_index": 6, "type": "CHECKPOINT", "status": "DONE"})
        res_cp = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="继续",
        )
        self.assertEqual(len(res_cp.get("injectSteps", [])), 1)
        msg = res_cp["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(f"{EXPECTED_TIME_BAR}\n\n{EXPECTED_GREETING}\n\n正文...", msg)
        self.assertIn("P9", msg)

    def test_multiline_compact_dev_lead_command(self) -> None:
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/compact\n/dev-lead perf"})
        res = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/compact\n/dev-lead perf",
        )
        self.assertIn(f"{EXPECTED_TIME_BAR}\n\n{EXPECTED_GREETING}\n\n正文...", res["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_custom_reply_prefix_format_compat(self) -> None:
        inst_dir = self.home / "frontend-redesign"
        inst_dir.mkdir(parents=True, exist_ok=True)
        (self.home / "preferences.md").write_text("# prefs\n", encoding="utf-8")
        (inst_dir / "state.md").write_text(
            "# frontend-redesign\n\n"
            "回复前缀格式：每条回复开头用 `**🐱：<随机猫猫关心话>**`，再空一行接正文。\n",
            encoding="utf-8",
        )
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead frontend-redesign"})
        res = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead frontend-redesign",
        )
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(f"{EXPECTED_TIME_BAR}\n\n**🐱：<随机猫猫关心话>**\n\n正文...", msg)
        self.assertNotIn("[frontend-redesign]", msg)

    def test_recovery_message_encodes_dispatch_and_readonly_boundaries(self) -> None:
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead infra-ops"})
        res_create = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead infra-ops",
        )
        msg_create = res_create["injectSteps"][0]["systemMessage"]["systemMessage"]

        _append_jsonl(self.transcript_a, {"step_index": 10, "type": "CHECKPOINT", "status": "DONE"})
        res_compact = self._pre_inv(
            conv_id="conv-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="继续",
        )
        msg_compact = res_compact["injectSteps"][0]["systemMessage"]["systemMessage"]

        for msg in (msg_create, msg_compact):
            self.assertIn("查状态可以", msg)
            self.assertIn("send_message", msg)
            self.assertIn("manage_subagents(list)", msg)
            self.assertIn("agent=<ID>", msg)
            self.assertIn('Model: "flash"', msg)
            self.assertIn("inherit", msg)
            self.assertIn("不沿用上次惯性", msg)
            self.assertIn("`[flash]` 代理不承接升级后的深度追问", msg)
            self.assertIn("agent=<ID> [flash]", msg)
            self.assertIn("顺手收尾（如发 MR）", msg)
            self.assertIn("不必另起 `flash`", msg)
            self.assertIn("一事一条", msg)
            self.assertIn("[拍板 ...]", msg)
            self.assertNotIn("派发全新子代理", msg)


if __name__ == "__main__":
    unittest.main()
