"""Unit and subprocess tests for hooks/dev-lead-hook.py."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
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

    def test_ssot_rules_loaded_from_skill_md_and_fallback(self) -> None:
        skill_md = HOOK_PATH.parent.parent / "skills" / "dev-lead" / "SKILL.md"
        rules_from_skill = self.mod.load_recovery_rules(skill_md)
        self.assertEqual(len(rules_from_skill), 4)
        self.assertTrue(rules_from_skill[0].startswith("2. "))
        self.assertEqual(rules_from_skill, self.mod.FALLBACK_RECOVERY_RULES)

        # Fallback when SKILL.md is unavailable still returns complete rules
        fallback = self.mod.load_recovery_rules(self.root / "nonexistent-skill.md")
        self.assertEqual(fallback, self.mod.FALLBACK_RECOVERY_RULES)

    def test_reply_style_presets_cat_plain_and_minimal(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "preferences.md").write_text(
            "# prefs\n- 回复风格：cat-plain\n",
            encoding="utf-8",
        )
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead plain-proj"})
        res_plain = self._pre_inv(
            conv_id="conv-plain",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead plain-proj",
        )
        msg_plain = res_plain["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("--- `MM-DD HH:MM` ---", msg_plain)
        self.assertIn("> 🐱：<随口猫语>", msg_plain)
        self.assertNotIn(r"\color{#", msg_plain)

        # Switch to minimal style (no cat persona, no LaTeX)
        (self.home / "preferences.md").write_text(
            "# prefs\n- 回复风格：minimal\n",
            encoding="utf-8",
        )
        _append_jsonl(self.transcript_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead clean-proj"})
        res_min = self._pre_inv(
            conv_id="conv-min",
            art_dir=self.art_b,
            transcript=self.transcript_b,
            last_input="/dev-lead clean-proj",
        )
        msg_min = res_min["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("极简专业风格", msg_min)
        self.assertNotIn("🐱", msg_min)
        self.assertNotIn(r"\color{#", msg_min)

    def test_explicit_chinese_name_flag_reattach_and_corrupt_bind_guard(self) -> None:
        # First creation with Chinese name via --name
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead --name 支付重构"})
        res = self._pre_inv(
            conv_id="conv-cn-1",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead --name 支付重构",
        )
        self.assertTrue((self.home / "支付重构" / "state.md").is_file())
        self.assertIn("实例=支付重构", res["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Existing Chinese instance can be taken over directly without --name
        _append_jsonl(self.transcript_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead 支付重构"})
        res_takeover = self._pre_inv(
            conv_id="conv-cn-2",
            art_dir=self.art_b,
            transcript=self.transcript_b,
            last_input="/dev-lead 支付重构",
        )
        self.assertIn("触发=takeover", res_takeover["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual((self.home / "支付重构" / ".owner").read_text(encoding="utf-8").strip(), "conv-cn-2")

        # Corrupted .dev-lead containing path traversal is safely ignored (fail-open)
        bad_art = self.root / "brain-corrupt"
        (bad_art / "scratch").mkdir(parents=True, exist_ok=True)
        (bad_art / "scratch" / ".dev-lead").write_text("../../etc\n", encoding="utf-8")
        self.assertEqual(self._pre_tool(conv_id="conv-bad", art_dir=bad_art), {})
        self.assertEqual(
            self._pre_inv(
                conv_id="conv-bad",
                art_dir=bad_art,
                transcript=bad_art / "t.jsonl",
                last_input="普通消息",
            ),
            {},
        )

    def test_recovery_injects_reconcile_alerts_for_ready_and_stalled_tasks(self) -> None:
        inst_dir = self.home / "watchdog-ops"
        reports_dir = inst_dir / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        (self.home / "preferences.md").write_text("# prefs\n", encoding="utf-8")

        now_dt = datetime.now()
        old_started = (now_dt - timedelta(minutes=45)).strftime("%Y-%m-%d %H:%M")
        fresh_started = (now_dt - timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M")
        state_path = inst_dir / "state.md"
        state_text = (
            "# watchdog-ops\n\n"
            "## 进行中\n"
            "- T10-1：收菜任务 | `agent=ag-ready` | `reports/T10-1.summary.md`\n"
            f"- T11-1：显式超时任务 | `agent=ag-old` | `started:{old_started}` | `reports/T11-1.summary.md`\n"
            "- T12-1：无 started 依赖 mtime 超时任务 | `agent=ag-mtime`\n"
            f"- T13-1：刚刚启动的健康任务 | `agent=ag-fresh` | `started:{fresh_started}` | `reports/T13-1.summary.md`\n"
        )
        state_path.write_text(state_text, encoding="utf-8")
        # Set state.md mtime to 40 minutes ago so T12-1 falls back to stalled, while T13-1 remains active via explicit started:
        stale_ts = time.time() - 40 * 60
        os.utime(state_path, (stale_ts, stale_ts))
        (reports_dir / "T10-1.summary.md").write_text("结论：已修复\n", encoding="utf-8")

        # Direct pure reconciliation check
        rec = self.mod.reconcile_instance_tasks(self.home, "watchdog-ops", state_text)
        self.assertTrue(rec["needs_attention"])
        self.assertEqual([t["task_id"] for t in rec["ready_to_collect"]], ["T10-1"])
        self.assertEqual(rec["ready_to_collect"][0]["ready_summary_file"], "reports/T10-1.summary.md")
        self.assertEqual([t["task_id"] for t in rec["stalled"]], ["T11-1", "T12-1"])
        self.assertEqual([t["task_id"] for t in rec["active"]], ["T13-1"])

        # Takeover injects prominent [任务对账告警] block before core rules
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead watchdog-ops"})
        res_takeover = self._pre_inv(
            conv_id="conv-wd-1",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead watchdog-ops",
        )
        msg_takeover = res_takeover["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[任务对账告警]", msg_takeover)
        self.assertLess(msg_takeover.index("[任务对账告警]"), msg_takeover.index("核心规则："))
        self.assertIn("reports/T10-1.summary.md", msg_takeover)
        self.assertIn("T11-1", msg_takeover)
        self.assertIn("T12-1", msg_takeover)
        self.assertIn("manage_subagents(list)", msg_takeover)

        # Compact recovery also injects [任务对账告警]
        _append_jsonl(self.transcript_a, {"step_index": 10, "type": "CHECKPOINT", "status": "DONE"})
        res_compact = self._pre_inv(
            conv_id="conv-wd-1",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="继续",
        )
        msg_compact = res_compact["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("触发=compact", msg_compact)
        self.assertIn("[任务对账告警]", msg_compact)
        self.assertIn("reports/T10-1.summary.md", msg_compact)
        self.assertIn("T11-1", msg_compact)

        # DEV_LEAD_STALL_MINUTES env override works (set to 1 minute -> T13-1 at 3m becomes stalled)
        old_env = os.environ.get("DEV_LEAD_STALL_MINUTES")
        try:
            os.environ["DEV_LEAD_STALL_MINUTES"] = "1"
            rec_short = self.mod.reconcile_instance_tasks(self.home, "watchdog-ops", state_text)
            self.assertEqual([t["task_id"] for t in rec_short["stalled"]], ["T11-1", "T12-1", "T13-1"])
        finally:
            if old_env is None:
                os.environ.pop("DEV_LEAD_STALL_MINUTES", None)
            else:
                os.environ["DEV_LEAD_STALL_MINUTES"] = old_env

    def test_normal_turn_notifies_newly_landed_summary_once_without_spam(self) -> None:
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead watch-normal"})
        self._pre_inv(
            conv_id="conv-norm-1",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead watch-normal",
        )

        inst_dir = self.home / "watch-normal"
        reports_dir = inst_dir / "reports"
        state_path = inst_dir / "state.md"
        fresh_started = datetime.now().strftime("%Y-%m-%d %H:%M")
        state_path.write_text(
            "# watch-normal\n\n"
            "## 进行中\n"
            f"- T20-1：子任务甲 | `agent=ag-20` | `started:{fresh_started}` | `reports/T20-1.summary.md`\n"
            f"- T21-1：子任务乙 | `agent=ag-21` | `started:{fresh_started}`\n",
            encoding="utf-8",
        )

        # Normal turn 1: no summary on disk yet -> zero injection
        _append_jsonl(self.transcript_a, {"step_index": 2, "type": "USER_INPUT", "content": "进度怎么样"})
        self.assertEqual(
            self._pre_inv(
                conv_id="conv-norm-1",
                art_dir=self.art_a,
                transcript=self.transcript_a,
                last_input="进度怎么样",
            ),
            {},
        )

        # Subagent writes T20-1.summary.md -> next normal turn injects concise reminder once
        (reports_dir / "T20-1.summary.md").write_text("结论：甲完成\n", encoding="utf-8")
        _append_jsonl(self.transcript_a, {"step_index": 4, "type": "USER_INPUT", "content": "看一下"})
        res_notify1 = self._pre_inv(
            conv_id="conv-norm-1",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="看一下",
        )
        self.assertEqual(len(res_notify1.get("injectSteps", [])), 1)
        msg1 = res_notify1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("T20-1", msg1)
        self.assertIn("reports/T20-1.summary.md", msg1)
        self.assertIn("state.md", msg1)

        hook_state = json.loads((self.art_a / "scratch" / ".dev-lead-hook.json").read_text(encoding="utf-8"))
        self.assertEqual(len(hook_state.get("notified_ready_summaries", [])), 1)
        self.assertTrue(hook_state["notified_ready_summaries"][0].startswith("reports/T20-1.summary.md"))

        # Next normal turn while T20-1 is still uncollected -> no duplicate spam
        _append_jsonl(self.transcript_a, {"step_index": 6, "type": "USER_INPUT", "content": "继续"})
        self.assertEqual(
            self._pre_inv(
                conv_id="conv-norm-1",
                art_dir=self.art_a,
                transcript=self.transcript_a,
                last_input="继续",
            ),
            {},
        )

        # Second summary lands (matched via execution ID T21-1) -> reminds ONLY for T21-1
        (reports_dir / "T21-1.summary.md").write_text("结论：乙完成\n", encoding="utf-8")
        _append_jsonl(self.transcript_a, {"step_index": 8, "type": "USER_INPUT", "content": "还有吗"})
        res_notify2 = self._pre_inv(
            conv_id="conv-norm-1",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="还有吗",
        )
        self.assertEqual(len(res_notify2.get("injectSteps", [])), 1)
        msg2 = res_notify2["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("T21-1", msg2)
        self.assertIn("reports/T21-1.summary.md", msg2)
        self.assertNotIn("T20-1", msg2)

        # Once cleaned from state.md, notified_ready_summaries is pruned and normal turn stays quiet
        state_path.write_text("# watch-normal\n\n## 进行中\n- （无）\n", encoding="utf-8")
        _append_jsonl(self.transcript_a, {"step_index": 10, "type": "USER_INPUT", "content": "已收菜"})
        self.assertEqual(
            self._pre_inv(
                conv_id="conv-norm-1",
                art_dir=self.art_a,
                transcript=self.transcript_a,
                last_input="已收菜",
            ),
            {},
        )
        hook_state_after = json.loads((self.art_a / "scratch" / ".dev-lead-hook.json").read_text(encoding="utf-8"))
        self.assertEqual(hook_state_after.get("notified_ready_summaries"), [])

    def test_ssot_rules_sync_includes_started_and_three_way_reconcile(self) -> None:
        skill_md = HOOK_PATH.parent.parent / "skills" / "dev-lead" / "SKILL.md"
        rules_from_skill = self.mod.load_recovery_rules(skill_md)
        self.assertEqual(rules_from_skill, self.mod.FALLBACK_RECOVERY_RULES)
        joined = "\n".join(rules_from_skill)
        self.assertIn("started:YYYY-MM-DD HH:MM", joined)
        self.assertIn("三方对账", joined)
        self.assertIn("reports/*.summary.md", joined)

    def test_format_session_title_presets_and_custom_emojis(self) -> None:
        fmt = self.mod.format_session_title
        # Default cat-latex / cat-plain -> 🐱 <name>
        self.assertEqual(fmt("wb-tools"), "🐱 wb-tools")
        self.assertEqual(fmt("wb-tools", "", self.mod.STYLE_CAT_PLAIN), "🐱 wb-tools")

        # Explicit custom emoji in 专属前缀： or 回复前缀格式：
        self.assertEqual(
            fmt("wb-tools", "# wb-tools\n\n专属前缀：**🦊：<随机狐狸关心话>**\n"),
            "🦊 wb-tools",
        )
        self.assertEqual(
            fmt(
                "wb-tools",
                "# wb-tools\n\n回复前缀格式：每条回复开头用 `**🐼：<熊猫关心话>**`，再空一行接正文。\n",
            ),
            "🐼 wb-tools",
        )
        # Custom emoji also takes precedence over minimal style
        self.assertEqual(
            fmt("wb-tools", "# wb-tools\n\n专属前缀：> 🦊：狐狸随口一句\n", self.mod.STYLE_MINIMAL),
            "🦊 wb-tools",
        )
        # VS16 and ZWJ emoji clusters stay intact
        self.assertEqual(fmt("wb-tools", "专属前缀：> 🛠️：修修补补\n"), "🛠️ wb-tools")
        self.assertEqual(fmt("wb-tools", "专属前缀：> 🐻‍❄️：北极熊\n"), "🐻‍❄️ wb-tools")

        # minimal style without custom prefix (or only built-in default greeting / non-emoji prefix) -> [dev-lead] <name>
        self.assertEqual(fmt("wb-tools", "", self.mod.STYLE_MINIMAL), "[dev-lead] wb-tools")
        self.assertEqual(
            fmt("wb-tools", f"专属前缀：{self.mod.DEFAULT_GREETING_LINE}\n", self.mod.STYLE_MINIMAL),
            "[dev-lead] wb-tools",
        )
        self.assertEqual(
            fmt("wb-tools", f"专属前缀：{self.mod.PLAIN_GREETING_LINE}\n", self.mod.STYLE_MINIMAL),
            "[dev-lead] wb-tools",
        )
        self.assertEqual(
            fmt("wb-tools", "专属前缀：> [ops]：<无表情>\n", self.mod.STYLE_MINIMAL),
            "[dev-lead] wb-tools",
        )
        # Emojis in body sections must NOT hijack the session title
        self.assertEqual(
            fmt("wb-tools", "# wb-tools\n\n## 待拍板\n- P1 🚀 发版？\n"),
            "🐱 wb-tools",
        )

    def test_session_rename_once_per_instance_dedup_and_switch(self) -> None:
        # 1. First create in Window A emits Antigravity rename instruction with 🐱 wb-tools.
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead wb-tools"})
        res_create = self._pre_inv(
            conv_id="conv-rename-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead wb-tools",
        )
        msg_create = res_create["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("会话名牌（首次初始化/接管必做）", msg_create)
        self.assertIn("`🐱 wb-tools`", msg_create)
        self.assertIn("`conv-rename-a`", msg_create)
        self.assertIn("conversations", msg_create)
        self.assertIn("flash", msg_create)

        hook_state_a = json.loads((self.art_a / "scratch" / ".dev-lead-hook.json").read_text(encoding="utf-8"))
        self.assertEqual(hook_state_a.get("renamed_lead"), "wb-tools")

        # 2. Normal turn stays silent.
        _append_jsonl(self.transcript_a, {"step_index": 2, "type": "USER_INPUT", "content": "看下状态"})
        self.assertEqual(
            self._pre_inv(
                conv_id="conv-rename-a",
                art_dir=self.art_a,
                transcript=self.transcript_a,
                last_input="看下状态",
            ),
            {},
        )

        # 3. Auto-compact does NOT repeat rename instruction.
        _append_jsonl(self.transcript_a, {"step_index": 5, "type": "CHECKPOINT", "status": "DONE"})
        res_cp = self._pre_inv(
            conv_id="conv-rename-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="继续",
        )
        msg_cp = res_cp["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("触发=compact", msg_cp)
        self.assertNotIn("会话名牌", msg_cp)

        # 4. Re-issuing `/dev-lead wb-tools` or `/compact /dev-lead` in the same session does NOT repeat rename.
        _append_jsonl(self.transcript_a, {"step_index": 8, "type": "USER_INPUT", "content": "/dev-lead wb-tools"})
        res_reattach = self._pre_inv(
            conv_id="conv-rename-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead wb-tools",
        )
        msg_reattach = res_reattach["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("触发=reattach", msg_reattach)
        self.assertNotIn("会话名牌", msg_reattach)

        # 5. Cross-window takeover in Window B triggers rename once (honoring custom 🦊 emoji in state.md).
        (self.home / "wb-tools" / "state.md").write_text(
            "# wb-tools\n\n专属前缀：**🦊：<随机狐狸关心话>**\n\n## 进行中\n- （无）\n",
            encoding="utf-8",
        )
        _append_jsonl(self.transcript_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead wb-tools"})
        res_takeover = self._pre_inv(
            conv_id="conv-rename-b",
            art_dir=self.art_b,
            transcript=self.transcript_b,
            last_input="/dev-lead wb-tools",
        )
        msg_takeover = res_takeover["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("触发=takeover", msg_takeover)
        self.assertIn("会话名牌（首次初始化/接管必做）", msg_takeover)
        self.assertIn("`🦊 wb-tools`", msg_takeover)
        self.assertIn("`conv-rename-b`", msg_takeover)

        # Window B compact does NOT repeat rename.
        _append_jsonl(self.transcript_b, {"step_index": 4, "type": "CHECKPOINT", "status": "DONE"})
        res_b_cp = self._pre_inv(
            conv_id="conv-rename-b",
            art_dir=self.art_b,
            transcript=self.transcript_b,
            last_input="继续",
        )
        self.assertNotIn("会话名牌", res_b_cp["injectSteps"][0]["systemMessage"]["systemMessage"])

        # 6. Switching Window A to a different instance (`/dev-lead other-proj`) triggers ONE new rename for `🐱 other-proj`.
        _append_jsonl(self.transcript_a, {"step_index": 12, "type": "USER_INPUT", "content": "/dev-lead other-proj"})
        res_switch = self._pre_inv(
            conv_id="conv-rename-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead other-proj",
        )
        msg_switch = res_switch["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("实例=other-proj", msg_switch)
        self.assertIn("会话名牌（首次初始化/接管必做）", msg_switch)
        self.assertIn("`🐱 other-proj`", msg_switch)

        hook_state_a_after = json.loads((self.art_a / "scratch" / ".dev-lead-hook.json").read_text(encoding="utf-8"))
        self.assertEqual(hook_state_a_after.get("renamed_lead"), "other-proj")

        # Re-attaching `other-proj` in Window A does NOT repeat rename.
        _append_jsonl(self.transcript_a, {"step_index": 15, "type": "USER_INPUT", "content": "/dev-lead other-proj"})
        res_switch_again = self._pre_inv(
            conv_id="conv-rename-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead other-proj",
        )
        self.assertNotIn("会话名牌", res_switch_again["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_session_rename_manual_bind_normal_and_immediate_compact(self) -> None:
        # Case A: Bare `/dev-lead` -> Skill manually binds -> next normal turn prompts rename once.
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead"})
        self._pre_inv(
            conv_id="conv-man-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead",
        )
        inst_a = self.home / "panda-ops"
        inst_a.mkdir(parents=True, exist_ok=True)
        (self.home / "preferences.md").write_text("# prefs\n", encoding="utf-8")
        (inst_a / "state.md").write_text("# panda-ops\n\n专属前缀：**🐼：<熊猫语>**\n", encoding="utf-8")
        (inst_a / ".owner").write_text("conv-man-a\n", encoding="utf-8")
        (self.art_a / "scratch" / ".dev-lead").write_text("panda-ops\n", encoding="utf-8")

        _append_jsonl(self.transcript_a, {"step_index": 3, "type": "USER_INPUT", "content": "开始查日志"})
        res_bind = self._pre_inv(
            conv_id="conv-man-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="开始查日志",
        )
        self.assertEqual(len(res_bind.get("injectSteps", [])), 1)
        msg_bind = res_bind["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("会话名牌（首次初始化/接管必做）", msg_bind)
        self.assertIn("`🐼 panda-ops`", msg_bind)

        # Follow-up normal turn and compact do NOT repeat rename.
        _append_jsonl(self.transcript_a, {"step_index": 5, "type": "USER_INPUT", "content": "下一步"})
        self.assertEqual(
            self._pre_inv(
                conv_id="conv-man-a",
                art_dir=self.art_a,
                transcript=self.transcript_a,
                last_input="下一步",
            ),
            {},
        )
        _append_jsonl(self.transcript_a, {"step_index": 7, "type": "CHECKPOINT", "status": "DONE"})
        res_cp_a = self._pre_inv(
            conv_id="conv-man-a",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="继续",
        )
        self.assertNotIn("会话名牌", res_cp_a["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Case B: Bare `/dev-lead` -> Skill manually binds -> immediate compact includes rename once.
        _append_jsonl(self.transcript_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead"})
        self._pre_inv(
            conv_id="conv-man-b",
            art_dir=self.art_b,
            transcript=self.transcript_b,
            last_input="/dev-lead",
        )
        inst_b = self.home / "quick-compact"
        inst_b.mkdir(parents=True, exist_ok=True)
        (inst_b / "state.md").write_text("# quick-compact\n\n## 进行中\n- （无）\n", encoding="utf-8")
        (inst_b / ".owner").write_text("conv-man-b\n", encoding="utf-8")
        (self.art_b / "scratch" / ".dev-lead").write_text("quick-compact\n", encoding="utf-8")

        _append_jsonl(self.transcript_b, {"step_index": 4, "type": "CHECKPOINT", "status": "DONE"})
        res_cp_b1 = self._pre_inv(
            conv_id="conv-man-b",
            art_dir=self.art_b,
            transcript=self.transcript_b,
            last_input="继续",
        )
        msg_cp_b1 = res_cp_b1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("会话名牌（首次初始化/接管必做）", msg_cp_b1)
        self.assertIn("`🐱 quick-compact`", msg_cp_b1)

        _append_jsonl(self.transcript_b, {"step_index": 9, "type": "CHECKPOINT", "status": "DONE"})
        res_cp_b2 = self._pre_inv(
            conv_id="conv-man-b",
            art_dir=self.art_b,
            transcript=self.transcript_b,
            last_input="再继续",
        )
        self.assertNotIn("会话名牌", res_cp_b2["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_session_rename_multi_harness_claude_codex_cursor(self) -> None:
        old_style = os.environ.get("DEV_LEAD_STYLE")
        try:
            os.environ.pop("DEV_LEAD_STYLE", None)

            # 1. Claude Code: lightweight hint without Antigravity `conversations` skill dependency.
            res_claude = self.mod.process_hook_payload(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "claude-rn-1",
                    "prompt": "/dev-lead wb-tools",
                    "cwd": "/work/claude",
                },
                home=self.home,
            )
            ctx_claude = res_claude["hookSpecificOutput"]["additionalContext"]
            self.assertIn("会话名牌（按端支持）", ctx_claude)
            self.assertIn("建议将当前会话重命名为 `🐱 wb-tools`", ctx_claude)
            self.assertIn("/rename", ctx_claude)
            self.assertNotIn("conversations", ctx_claude)
            self.assertNotIn("首次初始化/接管必做", ctx_claude)

            # Claude compact and reattach do NOT repeat rename hint.
            res_claude_cp = self.mod.process_hook_payload(
                {
                    "hook_event_name": "SessionStart",
                    "source": "compact",
                    "session_id": "claude-rn-1",
                    "cwd": "/work/claude",
                },
                home=self.home,
            )
            self.assertNotIn("会话名牌", res_claude_cp["hookSpecificOutput"]["additionalContext"])

            res_claude_reattach = self.mod.process_hook_payload(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "claude-rn-1",
                    "prompt": "/dev-lead wb-tools",
                    "cwd": "/work/claude",
                },
                home=self.home,
            )
            self.assertNotIn("会话名牌", res_claude_reattach["hookSpecificOutput"]["additionalContext"])

            # 2. Codex takeover with custom 🦊 prefix emits `🦊 wb-tools` lightweight hint once.
            (self.home / "wb-tools" / "state.md").write_text(
                "# wb-tools\n\n专属前缀：**🦊：<狐语>**\n",
                encoding="utf-8",
            )
            res_codex = self.mod.process_hook_payload(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "thread_id": "codex-rn-1",
                    "prompt": "/dev-lead wb-tools",
                    "cwd": "/work/codex",
                },
                home=self.home,
            )
            ctx_codex = res_codex["additionalContext"]
            self.assertIn("会话名牌（按端支持）", ctx_codex)
            self.assertIn("建议将当前会话重命名为 `🦊 wb-tools`", ctx_codex)
            self.assertNotIn("conversations", ctx_codex)

            res_codex_again = self.mod.process_hook_payload(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "thread_id": "codex-rn-1",
                    "prompt": "/dev-lead wb-tools",
                    "cwd": "/work/codex",
                },
                home=self.home,
            )
            self.assertNotIn("会话名牌", res_codex_again["additionalContext"])

            # 3. Cursor with `minimal` style emits `[dev-lead] min-cursor` lightweight hint (no 🐱, no conversations skill).
            (self.home / "preferences.md").write_text("# prefs\n- 回复风格：minimal\n", encoding="utf-8")
            res_cursor = self.mod.process_hook_payload(
                {
                    "hook_event_name": "beforeSubmitPrompt",
                    "conversation_id": "cursor-rn-1",
                    "workspace_roots": ["/work/cursor"],
                    "prompt": "/dev-lead min-cursor",
                },
                home=self.home,
            )
            ctx_cursor = res_cursor["additional_context"]
            self.assertIn("会话名牌（按端支持）", ctx_cursor)
            self.assertIn("建议将当前会话重命名为 `[dev-lead] min-cursor`", ctx_cursor)
            self.assertNotIn("conversations", ctx_cursor)
            self.assertNotIn("🐱", ctx_cursor)

            res_cursor_again = self.mod.process_hook_payload(
                {
                    "hook_event_name": "beforeSubmitPrompt",
                    "conversation_id": "cursor-rn-1",
                    "workspace_roots": ["/work/cursor"],
                    "prompt": "/dev-lead min-cursor",
                },
                home=self.home,
            )
            self.assertNotIn("会话名牌", res_cursor_again["additional_context"])
        finally:
            if old_style is None:
                os.environ.pop("DEV_LEAD_STYLE", None)
            else:
                os.environ["DEV_LEAD_STYLE"] = old_style

    def test_cat_latex_recovery_anchor_includes_katex_escape_guard(self) -> None:
        expected_guard = r"（公式内严禁写反引号 ` 或裸写 % # _ $ { }，英文/标识直接裸写或用「」，非写不可时转义为 \% \# \_）"
        _append_jsonl(self.transcript_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead katex-guard"})
        res_create = self._pre_inv(
            conv_id="conv-kg-1",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="/dev-lead katex-guard",
        )
        msg_create = res_create["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(expected_guard, msg_create)

        _append_jsonl(self.transcript_a, {"step_index": 6, "type": "CHECKPOINT", "status": "DONE"})
        res_compact = self._pre_inv(
            conv_id="conv-kg-1",
            art_dir=self.art_a,
            transcript=self.transcript_a,
            last_input="继续",
        )
        msg_compact = res_compact["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(expected_guard, msg_compact)

        # Plain and minimal presets do NOT inject the KaTeX formula guard
        (self.home / "preferences.md").write_text("# prefs\n- 回复风格：cat-plain\n", encoding="utf-8")
        _append_jsonl(self.transcript_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead plain-no-guard"})
        res_plain = self._pre_inv(
            conv_id="conv-kg-2",
            art_dir=self.art_b,
            transcript=self.transcript_b,
            last_input="/dev-lead plain-no-guard",
        )
        self.assertNotIn("公式内严禁写反引号", res_plain["injectSteps"][0]["systemMessage"]["systemMessage"])


if __name__ == "__main__":
    unittest.main()
