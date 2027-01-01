"""End-to-end tests for thin `hooks/dev-lead-hook.py` backed by SQLite WAL `core/` and `plugins/harnesses/`."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "dev-lead-hook.py"
CLI_PATH = REPO_ROOT / "runtime" / "cli.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
import runtime  # noqa: E402

EXPECTED_TIME_BAR = (
    r"$$\color{#5e5648}{\text{─}}\;"
    r"\color{#c8b89d}{\texttt{MM-DD HH:MM}}\;"
    r"\color{#5e5648}{\text{─}}$$"
)
EXPECTED_GREETING = r"> 🐱：$\color{#c8b89d}{\text{<随口猫语>}}$"


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("dev_lead_hook_e2e", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _append_jsonl(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


class DevLeadHookE2ETest(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_hook_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "dev-lead"
        self.art_a = self.root / "brain-a"
        self.art_b = self.root / "brain-b"
        self.tr_a = self.art_a / ".system_generated" / "logs" / "transcript.jsonl"
        self.tr_b = self.art_b / ".system_generated" / "logs" / "transcript.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _pre_inv(
        self, *, conv_id: str, art_dir: Path, transcript: Path, last_input: str = "",
        invocation_num: int = 0, cwd: str = "/tmp/repo", title: str = "",
    ) -> dict:
        payload = {
            "hookEventName": "PreInvocation",
            "invocationNum": invocation_num,
            "conversationId": conv_id,
            "artifactDirectoryPath": str(art_dir),
            "transcriptPath": str(transcript),
            "lastUserInput": last_input,
            "cwd": cwd,
        }
        if title:
            payload["conversationTitle"] = title
        return self.mod.process_hook_payload(payload, home=self.home)

    def _pre_tool(self, *, conv_id: str, art_dir: Path, tool_name: str, args: dict | None = None) -> dict:
        return self.mod.process_hook_payload(
            {
                "hookEventName": "PreToolUse",
                "conversationId": conv_id,
                "artifactDirectoryPath": str(art_dir),
                "toolCall": {"id": "tc-1", "name": tool_name, "args": args or {}},
            },
            home=self.home,
        )

    def test_ordinary_conversation_zero_disturbance(self) -> None:
        res = self._pre_inv(conv_id="conv-normal", art_dir=self.art_a, transcript=self.tr_a, last_input="聊聊 /dev-lead 架构")
        self.assertEqual(res, {})
        self.assertFalse((self.home / core.DB_FILENAME).exists())
        self.assertEqual(self._pre_tool(conv_id="conv-normal", art_dir=self.art_a, tool_name="write_to_file"), {})

    def test_create_reattach_compact_recovery_and_chinese_names(self) -> None:
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead daily-bugs"})
        res1 = self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead daily-bugs")
        msg1 = res1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(f"{EXPECTED_TIME_BAR}\n\n{EXPECTED_GREETING}\n\n正文...", msg1)
        self.assertTrue((self.home / core.DB_FILENAME).is_file())
        self.assertTrue((self.home / "daily-bugs" / "state.md").is_file())
        self.assertTrue(core.is_readonly_projection_file(self.home / "daily-bugs" / "state.md"))

        # invocationNum > 0 in same turn stays silent.
        self.assertEqual(
            self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead daily-bugs", invocation_num=1),
            {},
        )

        # Update DB state (custom header + pending decision) and trigger CHECKPOINT compact recovery.
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "daily-bugs", header="**🦊：<随机狐狸关心话>**")
            core.create_decision(conn, self.home, "daily-bugs", "接口超时重试策略选择", decision_id="P1", body="当前弱网环境下超时偏多，请确认指数退避重试策略", allow_freeform=True)
        finally:
            conn.close()

        _append_jsonl(self.tr_a, {"step_index": 20, "type": "CHECKPOINT", "status": "DONE"})
        res_cp = self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.tr_a, last_input="继续")
        msg_cp = res_cp["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("触发=compact", msg_cp)
        self.assertIn("**🦊：<随机狐狸关心话>**", msg_cp)
        self.assertIn("接口超时重试策略选择", msg_cp)

        # Manual `/compact /dev-lead` reattaches bound instance in place.
        _append_jsonl(self.tr_a, {"step_index": 30, "type": "USER_INPUT", "content": "/compact /dev-lead"})
        res_re = self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/compact /dev-lead")
        self.assertIn("触发=reattach", res_re["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Chinese instance via `--name`, then direct takeover without `--name`.
        _append_jsonl(self.tr_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead --name 支付重构"})
        res_cn = self._pre_inv(conv_id="conv-b", art_dir=self.art_b, transcript=self.tr_b, last_input="/dev-lead --name 支付重构")
        self.assertIn("实例=支付重构", res_cn["injectSteps"][0]["systemMessage"]["systemMessage"])
        _append_jsonl(self.tr_a, {"step_index": 40, "type": "USER_INPUT", "content": "/dev-lead 支付重构"})
        res_cn_tk = self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead 支付重构")
        self.assertIn("触发=takeover", res_cn_tk["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_rename_marker_not_prematurely_locked_and_records_after_confirmation_or_sync(self) -> None:
        # 1. Create prompts rename explicitly AND leaves `session_bindings.renamed_for == ""` (not prematurely locked!).
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead wb-tools"})
        res1 = self._pre_inv(conv_id="conv-rn-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead wb-tools")
        msg1 = res1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("会话名牌（首次初始化/接管必做）", msg1)
        self.assertIn("`🐱 wb-tools`", msg1)
        self.assertIn("instance mark-renamed", msg1)

        conn = core.open_db(self.home)
        try:
            binding = core.get_session_binding(conn, "conv-rn-a", harness="antigravity")
            self.assertEqual(binding["renamed_for"], "")
        finally:
            conn.close()

        # 2. Ordinary turn and auto-compact do NOT spam rename hint.
        _append_jsonl(self.tr_a, {"step_index": 2, "type": "USER_INPUT", "content": "看进度"})
        self.assertEqual(self._pre_inv(conv_id="conv-rn-a", art_dir=self.art_a, transcript=self.tr_a, last_input="看进度"), {})
        _append_jsonl(self.tr_a, {"step_index": 5, "type": "CHECKPOINT", "status": "DONE"})
        res_cp = self._pre_inv(conv_id="conv-rn-a", art_dir=self.art_a, transcript=self.tr_a, last_input="继续")
        self.assertNotIn("会话名牌", res_cp["injectSteps"][0]["systemMessage"]["systemMessage"])

        # 3. Explicit reattach before confirmation still reminds!
        _append_jsonl(self.tr_a, {"step_index": 8, "type": "USER_INPUT", "content": "/dev-lead wb-tools"})
        res_unconfirmed = self._pre_inv(conv_id="conv-rn-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead wb-tools")
        self.assertIn("会话名牌", res_unconfirmed["injectSteps"][0]["systemMessage"]["systemMessage"])

        # 4. Real confirmation via `core/cli.py instance mark-renamed` stops future reattach prompts!
        subprocess.run(
            [
                sys.executable, str(CLI_PATH), "--home", str(self.home),
                "instance", "mark-renamed", "--name", "wb-tools", "--session-id", "conv-rn-a", "--harness", "antigravity",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        _append_jsonl(self.tr_a, {"step_index": 12, "type": "USER_INPUT", "content": "/dev-lead wb-tools"})
        res_confirmed = self._pre_inv(conv_id="conv-rn-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead wb-tools")
        self.assertNotIn("会话名牌", res_confirmed["injectSteps"][0]["systemMessage"]["systemMessage"])

        # 5. State sync via matching `conversationTitle` in payload also marks confirmed automatically!
        _append_jsonl(self.tr_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead wb-tools"})
        res_synced = self._pre_inv(
            conv_id="conv-rn-b", art_dir=self.art_b, transcript=self.tr_b, last_input="/dev-lead wb-tools", title="🐱 wb-tools"
        )
        self.assertNotIn("会话名牌", res_synced["injectSteps"][0]["systemMessage"]["systemMessage"])
        conn = core.open_db(self.home)
        try:
            self.assertEqual(core.get_session_binding(conn, "conv-rn-b", harness="antigravity")["renamed_for"], "wb-tools")
        finally:
            conn.close()

    def test_pre_tool_use_all_four_hard_gates_real_deny_and_allow(self) -> None:
        # Setup two domain leads (`lead-a`, `lead-b`) and one meta lead (`director`).
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead lead-a"})
        self._pre_inv(conv_id="sess-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead lead-a")
        _append_jsonl(self.tr_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead lead-b"})
        self._pre_inv(conv_id="sess-b", art_dir=self.art_b, transcript=self.tr_b, last_input="/dev-lead lead-b")
        self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "sess-meta", "prompt": "/dev-lead --role meta director"},
            home=self.home,
        )

        # Seed active ext_ref on `lead-b` and a summary file under `lead-b/reports/`.
        conn = core.open_db(self.home)
        try:
            core.create_task(conn, self.home, "lead-b", "修复支付超时", code="T9", ext_ref="github:acme/pay#42")
        finally:
            conn.close()
        (self.home / "lead-b" / "reports" / "T9.summary.md").write_text("结论：已修复\n", encoding="utf-8")

        # Gate 2 (readonly_projection): Direct edit to `state.md` or `dev-lead.db` -> DENY; `preferences.md` -> ALLOW.
        d_state = self._pre_tool(
            conv_id="sess-a", art_dir=self.art_a, tool_name="write_to_file",
            args={"TargetFile": str(self.home / "lead-a" / "state.md")},
        )
        self.assertEqual(d_state.get("decision"), "deny")
        self.assertIn("只读投影", d_state.get("reason", ""))

        d_db = self._pre_tool(
            conv_id="sess-a", art_dir=self.art_a, tool_name="run_command",
            args={"CommandLine": f"rm -f {self.home / core.DB_FILENAME}"},
        )
        self.assertEqual(d_db.get("decision"), "deny")
        self.assertIn("dev-lead.db", d_db.get("reason", ""))

        self.assertEqual(
            self._pre_tool(
                conv_id="sess-a", art_dir=self.art_a, tool_name="write_to_file",
                args={"TargetFile": str(self.home / "preferences.md")},
            ),
            {},
        )

        # Gate 3 (cross_lead_boundary): lead-a cannot read/write lead-b; meta can read lead-b summary but not state.md.
        d_cross = self._pre_tool(
            conv_id="sess-a", art_dir=self.art_a, tool_name="view_file",
            args={"AbsolutePath": str(self.home / "lead-b" / "reports" / "T9.summary.md")},
        )
        self.assertEqual(d_cross.get("decision"), "deny")
        self.assertIn("跨管家越界拦截", d_cross.get("reason", ""))

        self.assertEqual(
            self.mod.process_hook_payload(
                {
                    "hook_event_name": "PreToolUse",
                    "session_id": "sess-meta",
                    "tool_name": "Read",
                    "tool_input": {"file_path": str(self.home / "lead-b" / "reports" / "T9.summary.md")},
                },
                home=self.home,
            ),
            {},
        )
        d_meta_state = self.mod.process_hook_payload(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "sess-meta",
                "tool_name": "Read",
                "tool_input": {"file_path": str(self.home / "lead-b" / "state.md")},
            },
            home=self.home,
        )
        self.assertEqual(d_meta_state["hookSpecificOutput"]["permissionDecision"], "deny")

        # Gate 4 (ext_ref_collision): lead-a dispatching subagent with `acme/pay#42` -> DENY with handoff CLI hint!
        d_col = self._pre_tool(
            conv_id="sess-a", art_dir=self.art_a, tool_name="invoke_subagent",
            args={"Prompt": "去修一下 github:acme/pay#42 的超时问题"},
        )
        self.assertEqual(d_col.get("decision"), "deny")
        self.assertIn("防撞单硬拦", d_col.get("reason", ""))
        self.assertIn("handoff --ext-ref github:acme/pay#42 --from lead-b --to lead-a", d_col.get("reason", ""))

        # After transactional handoff to `lead-a`, dispatching `acme/pay#42` is ALLOWED!
        runtime.handoff(self.home, "github:acme/pay#42", "lead-b", "lead-a")
        self.assertEqual(
            self._pre_tool(
                conv_id="sess-a", art_dir=self.art_a, tool_name="invoke_subagent",
                args={"Prompt": "继续处理 github:acme/pay#42"},
            ),
            {},
        )

        # Gate 1 (owner_mismatch): Another session takes over `lead-a`, old `sess-a` write tool -> DENY.
        self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "sess-new-owner", "prompt": "/dev-lead lead-a"},
            home=self.home,
        )
        d_own = self._pre_tool(conv_id="sess-a", art_dir=self.art_a, tool_name="edit_file", args={"path": "/tmp/app.py"})
        self.assertEqual(d_own.get("decision"), "deny")
        self.assertIn("已由新会话", d_own.get("reason", ""))

        # Audit table recorded `pre_tool_denied` events.
        conn = core.open_db(self.home)
        try:
            denied_events = [e for e in core.list_events(conn, "lead-a", limit=20) if e["type"] == "pre_tool_denied"]
            self.assertGreaterEqual(len(denied_events), 3)
        finally:
            conn.close()

    def test_four_harness_style_degradation_prefs_sync_and_token_notice(self) -> None:
        old_style = os.environ.get("DEV_LEAD_STYLE")
        try:
            os.environ.pop("DEV_LEAD_STYLE", None)
            # Antigravity -> cat-latex; Claude/Codex/Cursor -> auto-degraded to cat-plain.
            _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead s-proj"})
            res_agy = self._pre_inv(conv_id="s-agy", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead s-proj")
            self.assertIn(r"\color{#", res_agy["injectSteps"][0]["systemMessage"]["systemMessage"])

            for payload, key, expect_continue in (
                ({"hook_event_name": "UserPromptSubmit", "session_id": "s-cl", "prompt": "/dev-lead s-proj"}, "hookSpecificOutput", False),
                ({"hook_event_name": "UserPromptSubmit", "thread_id": "s-cx", "prompt": "/dev-lead s-proj"}, "hookSpecificOutput", False),
                ({"hook_event_name": "beforeSubmitPrompt", "conversation_id": "s-cu", "workspace_roots": ["/r"], "prompt": "/dev-lead s-proj"}, "additional_context", True),
            ):
                out = self.mod.process_hook_payload(payload, home=self.home)
                if expect_continue:
                    self.assertIs(out.get("continue"), True)
                text = out[key]["additionalContext"] if key == "hookSpecificOutput" else out[key]
                self.assertIn("--- `MM-DD HH:MM` ---", text)
                self.assertIn("> 🐱：<随口猫语>", text)
                self.assertNotIn(r"\color{#", text)

            # Reclaim in Antigravity, update preferences.md -> synced once on next turn.
            _append_jsonl(self.tr_a, {"step_index": 2, "type": "USER_INPUT", "content": "/dev-lead s-proj"})
            self._pre_inv(conv_id="s-agy", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead s-proj")
            prefs = self.home / "preferences.md"
            prefs.write_text(prefs.read_text(encoding="utf-8") + "\n- 禁动真机\n", encoding="utf-8")
            _append_jsonl(self.tr_a, {"step_index": 4, "type": "USER_INPUT", "content": "查状态"})
            res_pref = self._pre_inv(conv_id="s-agy", art_dir=self.art_a, transcript=self.tr_a, last_input="查状态")
            self.assertIn("禁动真机", res_pref["injectSteps"][0]["systemMessage"]["systemMessage"])

            # Token warning emits zero-model-token `user_markdown` once per compaction cycle.
            _append_jsonl(self.tr_a, {"step_index": 6, "type": "PLANNER_RESPONSE", "input_tokens": 6000, "cache_read_tokens": 152000})
            res_tok = self._pre_inv(conv_id="s-agy", art_dir=self.art_a, transcript=self.tr_a, last_input="继续")
            sm = res_tok["injectSteps"][0]["systemMessage"]
            self.assertEqual(sm["systemMessage"], "")
            self.assertIn("158k tokens", sm["metadata"]["user_markdown"])
            self.assertEqual(self._pre_inv(conv_id="s-agy", art_dir=self.art_a, transcript=self.tr_a, last_input="继续2"), {})
        finally:
            if old_style is not None:
                os.environ["DEV_LEAD_STYLE"] = old_style

    def test_watchdog_alerts_and_inbox_atomic_consumption(self) -> None:
        # Seed instance, tasks (one ready_to_collect, one stalled), pending decision, and unread inbox directly in SQLite.
        ops = self.home / "watchdog-ops"
        (ops / "reports").mkdir(parents=True, exist_ok=True)
        (self.home / "preferences.md").write_text("# prefs\n", encoding="utf-8")
        old_started_ms = int((datetime.now() - timedelta(minutes=45)).timestamp() * 1000)
        (ops / "reports" / "T10-1.summary.md").write_text("结论：已修复\n", encoding="utf-8")

        conn = core.open_db(self.home)
        try:
            core.upsert_instance(
                conn, self.home, "watchdog-ops",
                scope="SQLite 状态与 Watchdog 验证",
                keywords=["sqlite", "watchdog"],
            )
            core.claim_owner(conn, self.home, "watchdog-ops", "conv-watchdog-real", harness="claude", cwd="/repo/ops")
            core.create_decision(
                conn, self.home, "watchdog-ops", "确认启用新监控策略？",
                decision_id="P1",
                body="新监控策略可降低误报率，确认是否立即切换上线",
                options=[{"label": "立即切换", "recommended": True}, {"label": "暂缓", "recommended": False}],
            )
            core.create_task(
                conn, self.home, "watchdog-ops", "待验收任务",
                code="T10-1", agent_id="ag-1", summary_path="reports/T10-1.summary.md",
            )
            core.create_task(
                conn, self.home, "watchdog-ops", "超时停滞任务",
                code="T11-1", agent_id="ag-2", started_at_ms=old_started_ms,
            )
            core.enqueue_inbox(
                conn, self.home, "watchdog-ops", "[拍板 P1] 立即切换",
                source="panel", decision_id="P1", entry_id="inb-1",
            )
        finally:
            conn.close()

        # Hook call injects Watchdog alerts before 核心规则 and atomically drains unread inbox once.
        res = self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "conv-watchdog-real", "prompt": "/dev-lead watchdog-ops"},
            home=self.home,
        )
        self.assertTrue((self.home / core.DB_FILENAME).is_file())
        ctx = res["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[任务对账告警]", ctx)
        self.assertLess(ctx.index("[任务对账告警]"), ctx.index("核心规则："))
        self.assertIn("T10-1", ctx)
        self.assertIn("T11-1", ctx)
        self.assertIn("[dev-lead 面板待执行拍板]", ctx)
        self.assertIn("[拍板 P1] 立即切换", ctx)

        # Next turn does NOT replay consumed inbox!
        self.assertEqual(
            self.mod.process_hook_payload(
                {"hook_event_name": "UserPromptSubmit", "session_id": "conv-watchdog-real", "prompt": "下一步"},
                home=self.home,
            ),
            {},
        )

        # Verify SQLite keeps exact owner source of truth.
        conn = core.open_db(self.home)
        try:
            owner = core.get_owner(conn, "watchdog-ops")
            self.assertEqual((owner["owner_session"], owner["owner_harness"]), ("conv-watchdog-real", "claude"))
        finally:
            conn.close()

    def test_stale_wakeup_cannot_steal_ownership_and_ssot_matches_skill_md(self) -> None:
        # Turn 1 before transcript flushes USER_INPUT (pending_adopt path).
        self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead ops")
        # Window B takes over.
        _append_jsonl(self.tr_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead ops"})
        self._pre_inv(conv_id="conv-b", art_dir=self.art_b, transcript=self.tr_b, last_input="/dev-lead ops")

        # Window A wakes up on SYSTEM_MESSAGE with stale lastUserInput="/dev-lead ops".
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead ops"})
        _append_jsonl(self.tr_a, {"step_index": 5, "type": "SYSTEM_MESSAGE", "content": "subagent done"})
        res_a = self._pre_inv(conv_id="conv-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead ops")
        self.assertIn("已交接", res_a["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(self._pre_tool(conv_id="conv-a", art_dir=self.art_a, tool_name="edit_file").get("decision"), "deny")

        # SSOT consistency check + CLI fail-open on malformed JSON.
        skill_md = REPO_ROOT / "skills" / "dev-lead" / "SKILL.md"
        self.assertEqual(self.mod.load_recovery_rules(skill_md), self.mod.FALLBACK_RECOVERY_RULES)
        self.assertEqual(self.mod.load_recovery_rules(self.root / "missing.md"), self.mod.FALLBACK_RECOVERY_RULES)

        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(self.home)
        bad = subprocess.run([sys.executable, str(HOOK_PATH)], input="{bad-json", text=True, capture_output=True, env=env, check=True)
        self.assertEqual(json.loads(bad.stdout), {})

    def test_claude_session_start_compact_before_boundary_deduplicates_recovery(self) -> None:
        tr = self.root / "claude-sess.jsonl"
        _append_jsonl(tr, {"type": "user", "message": {"role": "user", "content": "/dev-lead cmp-dedup"}})
        res1 = self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "cl-cmp-1", "transcript_path": str(tr), "prompt": "/dev-lead cmp-dedup"},
            home=self.home,
        )
        self.assertIn("触发=create", res1["hookSpecificOutput"]["additionalContext"])

        # Real Claude Code 2.1.x fires SessionStart(source="compact") BEFORE flushing compact_boundary.
        res_ss = self.mod.process_hook_payload(
            {"hook_event_name": "SessionStart", "source": "compact", "session_id": "cl-cmp-1", "transcript_path": str(tr)},
            home=self.home,
        )
        self.assertIn("触发=compact", res_ss["hookSpecificOutput"]["additionalContext"])

        # Now Claude flushes compact_boundary, followed by next UserPromptSubmit -> MUST NOT re-inject!
        _append_jsonl(tr, {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"})
        res_next = self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "cl-cmp-1", "transcript_path": str(tr), "prompt": "压缩后继续"},
            home=self.home,
        )
        self.assertEqual(res_next, {})

        # A subsequent transcript-only compact_boundary (without SessionStart) MUST still recover!
        _append_jsonl(tr, {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted again"})
        res_fallback = self.mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "cl-cmp-1", "transcript_path": str(tr), "prompt": "二次压缩后继续"},
            home=self.home,
        )
        self.assertIn("触发=compact", res_fallback["hookSpecificOutput"]["additionalContext"])

    def test_new_template_and_legacy_header_strip_footnotesize(self) -> None:
        # 1. New instance templates & recovery injection contain no `\footnotesize`, preserving KaTeX colors.
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead fresh-cat"})
        res_new = self._pre_inv(conv_id="conv-fresh", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead fresh-cat")
        msg_new = res_new["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertNotIn(r"\footnotesize", msg_new)
        self.assertIn(EXPECTED_TIME_BAR, msg_new)
        self.assertIn(EXPECTED_GREETING, msg_new)

        # 2. Legacy custom header with `\footnotesize` keeps `\color` and custom cat speech when stripped.
        legacy_custom = r"> 🐱：$\color{#c8b89d}{\footnotesize\text{旧猫语保留颜色}}$"
        expected_custom = r"> 🐱：$\color{#c8b89d}{\text{旧猫语保留颜色}}$"
        self.assertEqual(self.mod.read_instance_header(legacy_custom, style="cat-latex"), expected_custom)
        self.assertEqual(
            self.mod.read_instance_header(r"> 🦊：$\color{#e0a96d}{\footnotesize \text{带空格旧前缀}}$", style="cat-latex"),
            r"> 🦊：$\color{#e0a96d}{\text{带空格旧前缀}}$",
        )
        self.assertEqual(self.mod.read_instance_header(legacy_custom, style="cat-plain"), "> 🐱：旧猫语保留颜色")
        legacy_default = r"> 🐱：$\color{#c8b89d}{\footnotesize\text{<随口猫语>}}$"
        self.assertEqual(self.mod.read_instance_header(legacy_default, style="minimal"), "")
        self.assertEqual(self.mod.format_session_title("old-cat", legacy_default, style="minimal"), "[dev-lead] old-cat")

        # 3. Historical DB instance + state.md with `\footnotesize` strips it on recovery (`cat-latex`).
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "legacy-cat", header=legacy_custom)
        finally:
            conn.close()
        _append_jsonl(self.tr_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead legacy-cat"})
        res_old = self._pre_inv(conv_id="conv-old", art_dir=self.art_b, transcript=self.tr_b, last_input="/dev-lead legacy-cat")
        msg_old = res_old["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertNotIn(r"\footnotesize", msg_old)
        self.assertIn(expected_custom, msg_old)
        self.assertIn(f"专属前缀：{expected_custom}", msg_old)

    def test_subagent_wakeup_silences_ready_and_plugin_alerts_until_next_user_input(self) -> None:
        from runtime.plugins import put_plugin_ui_state, sync_plugins

        # 1. Active task remains `active` across subagent wakeup -> silent on wakeup, fallback on next real user input.
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead wake-ops"})
        self._pre_inv(conv_id="conv-wake-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead wake-ops")

        summary_a = self.home / "wake-ops" / "reports" / "T1-1.summary.md"
        summary_a.parent.mkdir(parents=True, exist_ok=True)
        summary_a.write_text("结论：已验证通过\n", encoding="utf-8")

        sync_plugins(self.home)
        conn = core.open_db(self.home)
        try:
            core.create_task(
                conn, self.home, "wake-ops", "待验收巡检任务",
                code="T1-1", agent_id="ag-wake-1", summary_path="reports/T1-1.summary.md",
            )
            put_plugin_ui_state(
                conn, "builtin.repo-health-patrol", "overview_card", "patrol-warn",
                kind="alert_list", title="仓库健康巡检", fallback_text="发现 1 项待整理", severity="warn",
            )
        finally:
            conn.close()

        # Subagent wakeup turn: SYSTEM_MESSAGE appended, no new USER_INPUT, stale lastUserInput replayed.
        _append_jsonl(self.tr_a, {"step_index": 5, "type": "SYSTEM_MESSAGE", "content": "subagent T1-1 done"})
        res_wake = self._pre_inv(
            conv_id="conv-wake-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead wake-ops",
        )
        self.assertEqual(res_wake, {})

        conn = core.open_db(self.home)
        try:
            hs_after_wake = core.get_session_binding(conn, "conv-wake-a", harness="antigravity")["hook_state"]
            self.assertEqual(hs_after_wake.get("notified_ready_summaries"), [])
            self.assertNotIn("notified_plugin_alerts", hs_after_wake)
        finally:
            conn.close()

        # Next real USER_INPUT while T1-1 is still active triggers both fallback reminders once.
        _append_jsonl(self.tr_a, {"step_index": 8, "type": "USER_INPUT", "content": "怎么样了"})
        res_user = self._pre_inv(
            conv_id="conv-wake-a", art_dir=self.art_a, transcript=self.tr_a, last_input="怎么样了",
        )
        msg_user = "\n".join(
            step.get("systemMessage", {}).get("systemMessage", "")
            for step in res_user.get("injectSteps", [])
        )
        self.assertIn("[dev-lead 任务结果待验收 | 实例=wake-ops]", msg_user)
        self.assertIn("reports/T1-1.summary.md", msg_user)
        self.assertIn("[dev-lead 插件巡检提醒 | 实例=wake-ops]", msg_user)

        _append_jsonl(self.tr_a, {"step_index": 10, "type": "USER_INPUT", "content": "继续"})
        self.assertEqual(
            self._pre_inv(conv_id="conv-wake-a", art_dir=self.art_a, transcript=self.tr_a, last_input="继续"),
            {},
        )

        # 2. Task marked `done` by main conversation during wakeup turn -> next real USER_INPUT stays silent.
        from runtime.plugins import clear_plugin_ui_state

        conn = core.open_db(self.home)
        try:
            clear_plugin_ui_state(conn, "builtin.repo-health-patrol")
        finally:
            conn.close()

        _append_jsonl(self.tr_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead wake-done"})
        self._pre_inv(conv_id="conv-wake-b", art_dir=self.art_b, transcript=self.tr_b, last_input="/dev-lead wake-done")

        summary_b = self.home / "wake-done" / "reports" / "T2-1.summary.md"
        summary_b.parent.mkdir(parents=True, exist_ok=True)
        summary_b.write_text("结论：已结单\n", encoding="utf-8")

        conn = core.open_db(self.home)
        try:
            task_b = core.create_task(
                conn, self.home, "wake-done", "已结单任务",
                code="T2-1", agent_id="ag-wake-2", summary_path="reports/T2-1.summary.md",
            )
            task_b_id = task_b["id"]
        finally:
            conn.close()

        _append_jsonl(self.tr_b, {"step_index": 4, "type": "SYSTEM_MESSAGE", "content": "subagent T2-1 done"})
        self.assertEqual(
            self._pre_inv(conv_id="conv-wake-b", art_dir=self.art_b, transcript=self.tr_b, last_input="/dev-lead wake-done"),
            {},
        )

        conn = core.open_db(self.home)
        try:
            core.complete_task(conn, self.home, task_b_id)
        finally:
            conn.close()

        _append_jsonl(self.tr_b, {"step_index": 7, "type": "USER_INPUT", "content": "看下一件事"})
        self.assertEqual(
            self._pre_inv(conv_id="conv-wake-b", art_dir=self.art_b, transcript=self.tr_b, last_input="看下一件事"),
            {},
        )

    def test_tiered_token_watermark_escalation_and_compact_reset(self) -> None:
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead wm-ops"})
        self._pre_inv(conv_id="conv-wm", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead wm-ops")

        # Tier 1 (>=150k, <250k): user notice only, no model high-watermark message, deduplicated on same tier.
        _append_jsonl(self.tr_a, {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 20_000, "cache_read_tokens": 140_000})
        _append_jsonl(self.tr_a, {"step_index": 2, "type": "USER_INPUT", "content": "继续1"})
        res1 = self._pre_inv(conv_id="conv-wm", art_dir=self.art_a, transcript=self.tr_a, last_input="继续1")
        steps1 = res1.get("injectSteps", [])
        self.assertTrue(any("160k tokens" in str(s) for s in steps1))
        self.assertFalse(any("上下文高水位" in str(s) for s in steps1))

        _append_jsonl(self.tr_a, {"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 10_000, "cache_read_tokens": 190_000})
        _append_jsonl(self.tr_a, {"step_index": 4, "type": "USER_INPUT", "content": "继续2"})
        self.assertEqual(
            self._pre_inv(conv_id="conv-wm", art_dir=self.art_a, transcript=self.tr_a, last_input="继续2"),
            {},
        )

        # Tier 2 (>=250k): escalates with both user warning and model handoff instruction.
        _append_jsonl(self.tr_a, {"step_index": 5, "type": "PLANNER_RESPONSE", "input_tokens": 15_000, "cache_read_tokens": 245_000})
        _append_jsonl(self.tr_a, {"step_index": 6, "type": "USER_INPUT", "content": "继续3"})
        res2 = self._pre_inv(conv_id="conv-wm", art_dir=self.art_a, transcript=self.tr_a, last_input="继续3")
        txt2 = json.dumps(res2, ensure_ascii=False)
        self.assertIn("260k tokens", txt2)
        self.assertIn("上下文高水位", txt2)
        self.assertIn("handoff", txt2)

        # Tier 3 (>=350k): escalates again at +100k step.
        _append_jsonl(self.tr_a, {"step_index": 7, "type": "PLANNER_RESPONSE", "input_tokens": 15_000, "cache_read_tokens": 345_000})
        _append_jsonl(self.tr_a, {"step_index": 8, "type": "USER_INPUT", "content": "继续4"})
        res3 = self._pre_inv(conv_id="conv-wm", art_dir=self.art_a, transcript=self.tr_a, last_input="继续4")
        self.assertIn("360k tokens", json.dumps(res3, ensure_ascii=False))

        # After CHECKPOINT compaction, watermark resets and re-triggers cleanly at 160k.
        _append_jsonl(self.tr_a, {"step_index": 9, "type": "CHECKPOINT", "status": "DONE"})
        _append_jsonl(self.tr_a, {"step_index": 10, "type": "USER_INPUT", "content": "压缩后继续"})
        self._pre_inv(conv_id="conv-wm", art_dir=self.art_a, transcript=self.tr_a, last_input="压缩后继续")

        _append_jsonl(self.tr_a, {"step_index": 11, "type": "PLANNER_RESPONSE", "input_tokens": 20_000, "cache_read_tokens": 140_000})
        _append_jsonl(self.tr_a, {"step_index": 12, "type": "USER_INPUT", "content": "再次到160k"})
        res_post = self._pre_inv(conv_id="conv-wm", art_dir=self.art_a, transcript=self.tr_a, last_input="再次到160k")
        self.assertIn("160k tokens", json.dumps(res_post, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
