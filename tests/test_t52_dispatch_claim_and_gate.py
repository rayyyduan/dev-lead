"""Regression tests for T52: dispatch shell claiming/dedup and Gate 4 pure-comm exemption."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import runtime  # noqa: E402, F401
from core.extensions import (  # noqa: E402
    register_gate_exempt_commands_provider,
    unregister_gate_exempt_commands_provider,
)
from core.gate import evaluate_pre_tool_use  # noqa: E402
from core.gate_commands import is_ext_ref_collision_exempt_shell  # noqa: E402
from core.schema import open_db  # noqa: E402
from core.store import claim_owner, complete_task, create_task, get_task, list_events, list_tasks, upsert_instance  # noqa: E402
from runtime.cli import build_parser  # noqa: E402
from runtime.cli_handlers import dispatch_cli_command  # noqa: E402
from runtime.mcp_server import DevLeadMCPServer  # noqa: E402
from runtime.message_center.store import list_messages  # noqa: E402
from runtime.message_center.task_dispatch import dispatch_task_with_wakeup  # noqa: E402


class TestT52DispatchClaimAndGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-t52-")
        self.home = Path(self._tmp.name).resolve()
        self.conn = open_db(self.home)
        self.parser = build_parser()
        upsert_instance(self.conn, self.home, "大总管", role="meta", scope="全局统筹调度")
        upsert_instance(self.conn, self.home, "master", role="lead", scope="主线研发")
        upsert_instance(self.conn, self.home, "other", role="lead", scope="旁路研发")
        claim_owner(self.conn, self.home, "大总管", "sess-meta-t52", harness="antigravity")
        claim_owner(self.conn, self.home, "master", "sess-master-t52", harness="antigravity")
        claim_owner(self.conn, self.home, "other", "sess-other-t52", harness="antigravity")

    def tearDown(self) -> None:
        runtime.register_runtime_providers()
        self.conn.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Defect 1: dispatch pre-created uncoded planned shell claiming
    # ------------------------------------------------------------------
    def test_dispatch_shell_message_hint_and_inplace_claim_by_title(self) -> None:
        disp = dispatch_task_with_wakeup(
            self.home,
            from_lead="大总管",
            to_lead="master",
            title="调研 QQ 视频压缩策略以补充 CNB 7215（P21）",
            body="输出对比结论并同步给主线。",
            wake=False,
            env={"ANTIGRAVITY_CONVERSATION_ID": "sess-meta-t52"},
        )
        self.assertTrue(disp["ok"])
        shell_id = disp["task_id"]

        # Verify dispatch text explicitly carries task_id and concise reuse/complete hint.
        msgs = list_messages(self.conn, target_endpoint="lead:master", limit=5)
        self.assertEqual(len(msgs), 1)
        msg_text = str(msgs[0].content.get("text") or "")
        self.assertIn(f"task_id={shell_id}", msg_text)
        self.assertIn("task update", msg_text)
        self.assertIn("task complete", msg_text)
        self.assertIn("勿重复新建", msg_text)

        shell = get_task(self.conn, shell_id)
        assert shell is not None
        self.assertEqual(shell["code"], "")
        self.assertEqual(shell["state"], "planned")
        self.assertEqual(shell["version"], 1)

        # Target lead calls create_task with --code T41-6 (including ASCII parens / prefix noise).
        claimed = create_task(
            self.conn,
            self.home,
            "master",
            "[总管派单] 调研 QQ 视频压缩策略以补充 CNB 7215 (P21)",
            code="T41-6",
            short_title="QQ 视频压缩策略调研",
            task_type="investigation",
            ext_ref="#7215",
            agent_id="sub-scout-1",
            summary_path="reports/T41-6.summary.md",
        )
        self.assertEqual(claimed["id"], shell_id)
        self.assertTrue(claimed.get("claimed"))
        self.assertTrue(claimed.get("deduped"))
        self.assertEqual(claimed["code"], "T41-6")
        self.assertEqual(claimed["short_title"], "QQ 视频压缩策略调研")
        self.assertEqual(claimed["task_type"], "investigation")
        self.assertEqual(claimed["ext_ref"], "#7215")
        self.assertEqual(claimed["agent_id"], "sub-scout-1")
        self.assertEqual(claimed["summary_path"], "reports/T41-6.summary.md")
        self.assertEqual(claimed["state"], "working")
        self.assertFalse(claimed["queued"])
        self.assertIsNotNone(claimed["started_at_ms"])
        self.assertEqual(claimed["version"], 2)

        # Strictly zero duplicate twin tasks on `master`.
        self.assertEqual(len(list_tasks(self.conn, "master")), 1)
        events = [e["type"] for e in list_events(self.conn, "master", limit=10)]
        self.assertIn("task_shell_claimed", events)

        # Because shell is now `working`, `complete_task` closes cleanly.
        done = complete_task(self.conn, self.home, shell_id, status="done")
        assert done is not None
        self.assertEqual(done["state"], "done")

    def test_dispatch_shell_claim_by_ext_ref_and_older_shell_and_cli_mcp_propagation(self) -> None:
        base_ts = 1_700_000_000_000
        # 1) Shell created with ext_ref -> claimed even with a different title via CLI.
        shell_ref = create_task(
            self.conn, self.home, "master", "总管派单：处理 7254 评论",
            state="planned", ext_ref="github:acme/app#7254", created_at_ms=base_ts,
        )
        cli_args = self.parser.parse_args([
            "task", "create", "--lead", "master", "--title", "执行 P23=A 评论同步",
            "--code", "T42-1", "--ext-ref", "acme/app#7254",
        ])
        cli_res = dispatch_cli_command(self.home, cli_args)
        self.assertTrue(cli_res["ok"])
        self.assertTrue(cli_res.get("claimed"))
        self.assertTrue(cli_res.get("deduped"))
        self.assertEqual(cli_res.get("dedupReason"), "planned_shell_ext_ref")
        self.assertEqual(cli_res["task"]["id"], shell_ref["id"])
        self.assertEqual(cli_res["task"]["code"], "T42-1")
        self.assertEqual(cli_res["task"]["state"], "working")
        self.assertEqual(cli_res["task"]["version"], 2)

        # 2) Older uncoded planned shell (> 10 min ago) still claimed when caller passes --code via MCP.
        old_shell = create_task(
            self.conn, self.home, "master", "排查离线语音上传超时",
            state="planned", created_at_ms=base_ts - 30 * 60 * 1000,
        )
        mcp = DevLeadMCPServer(self.home, prefer_uds=False)
        mcp_res = mcp.call_tool(
            "devlead_task_capture",
            {"lead": "master", "title": "排查离线语音上传超时", "code": "T42-2", "state": "working"},
        )
        self.assertTrue(mcp_res["ok"])
        self.assertTrue(mcp_res.get("claimed"))
        self.assertTrue(mcp_res.get("deduped"))
        self.assertEqual(mcp_res["task"]["id"], old_shell["id"])
        self.assertEqual(mcp_res["task"]["code"], "T42-2")
        self.assertEqual(mcp_res["task"]["state"], "working")

    def test_shell_claim_strict_boundaries_no_false_claim(self) -> None:
        base_ts = 1_700_000_000_000
        # 1) Existing CODED planned task MUST NOT be claimed by a different code with same title.
        coded = create_task(
            self.conn, self.home, "master", "同标题不同编号任务",
            code="T40-1", state="planned", created_at_ms=base_ts,
        )
        other_code = create_task(
            self.conn, self.home, "master", "同标题不同编号任务",
            code="T41-6", state="working", created_at_ms=base_ts + 1000,
        )
        self.assertNotEqual(other_code["id"], coded["id"])
        self.assertFalse(other_code.get("claimed", False))
        self.assertEqual(get_task(self.conn, coded["id"])["code"], "T40-1")

        # 2) Shell with a DIFFERENT ext_ref MUST NOT be claimed even with identical title.
        shell_7215 = create_task(
            self.conn, self.home, "master", "工单跟进任务",
            state="planned", ext_ref="#7215", created_at_ms=base_ts + 2000,
        )
        diff_ref = create_task(
            self.conn, self.home, "master", "工单跟进任务",
            code="T41-9", state="working", ext_ref="#9999", created_at_ms=base_ts + 3000,
        )
        self.assertNotEqual(diff_ref["id"], shell_7215["id"])
        self.assertFalse(diff_ref.get("claimed", False))
        self.assertEqual(get_task(self.conn, shell_7215["id"])["code"], "")

        # 3) Cross-lead shell MUST NOT be claimed.
        other_shell = create_task(
            self.conn, self.home, "other", "跨管家同名任务",
            state="planned", created_at_ms=base_ts + 4000,
        )
        master_new = create_task(
            self.conn, self.home, "master", "跨管家同名任务",
            code="T41-10", state="working", created_at_ms=base_ts + 5000,
        )
        self.assertNotEqual(master_new["id"], other_shell["id"])
        self.assertEqual(get_task(self.conn, other_shell["id"])["code"], "")
        self.assertEqual(get_task(self.conn, other_shell["id"])["state"], "planned")

        # 4) allow_duplicate=True MUST bypass shell claiming.
        dup_shell = create_task(
            self.conn, self.home, "master", "强制允许重复壳单",
            state="planned", created_at_ms=base_ts + 6000,
        )
        forced = create_task(
            self.conn, self.home, "master", "强制允许重复壳单",
            code="T41-11", state="working", allow_duplicate=True, created_at_ms=base_ts + 7000,
        )
        self.assertNotEqual(forced["id"], dup_shell["id"])
        self.assertFalse(forced.get("claimed", False))
        self.assertFalse(forced.get("deduped", False))

    # ------------------------------------------------------------------
    # Defect 2: Gate 4 ext_ref_collision pure-comm & read-only exemption
    # ------------------------------------------------------------------
    def _seed_master_active_7236(self) -> dict[str, object]:
        return create_task(
            self.conn, self.home, "master", "修复语音转写卡顿",
            code="T40-1", state="working", ext_ref="#7236",
        )

    def test_gate4_allows_pure_comm_and_readonly_referencing_active_ext_ref(self) -> None:
        self._seed_master_active_7236()
        cli = str(REPO_ROOT / "core" / "cli.py")
        rt_cli = str(REPO_ROOT / "runtime" / "cli.py")

        allowed_cmds = [
            'comm reply --message-id 226 --reply-token abcd1234 "汇报 CNB #7236 进度：已定位"',
            f'REPLY="CNB #7236 当前由 master 处理中"\npython3 {cli} --home {self.home} comm reply --message-id 226 --reply-token abcd1234 "$REPLY"',
            f'python3 {cli} --home {self.home} comm send --chat-id dm_1 "同步 #7236 进度"',
            'comm history --chat-id group_1 # #7236',
            f'python3 {rt_cli} --home {self.home} comm status --request-id req-7236',
            'comm chats --limit 20',
            'comm list',
            'comm bindings',
            'comm channels',
            'comm owners --list',
            f'python3 {cli} --home {self.home} task list --lead master',
            f'python3 {cli} --home {self.home} decision list',
            f'python3 {cli} --home {self.home} overview-snapshot',
            f'python3 {cli} --home {self.home} decisions-snapshot',
            f'python3 {cli} --home {self.home} doctor',
            f'python3 {cli} --home {self.home} events list --lead master',
            f'python3 {cli} --home {self.home} context build --lead master --query "#7236"',
            f'python3 {cli} --home {self.home} memory search --query "#7236"',
            f'python3 {cli} --home {self.home} transcript search --query "#7236"',
            f'python3 {cli} --home {self.home} session list',
            'wb-wecom send --to boss "汇报 CNB #7236 进度：测试已过"',
            'wb-wecom send-report --title "汇报 #7236" --desc "全部通过"',
            'wb-wecom send-media --to boss --file /tmp/demo.mp4 --caption "#7236"',
            'wb-wecom reply-stream --req-id r1 "同步 #7236 进展"',
            'wb-wecom card-update --card-id c1 "更新 #7236 状态"',
            'MSG=$(cat <<\'EOF\'\n汇报 CNB #7236 进度：测试通过\nEOF\n)\ncomm reply --message-id 226 --reply-token abcd1234 "$MSG"',
            'comm reply --message-id 226 --reply-token abcd1234 "$(cat <<\'EOF\'\n汇报 CNB #7236 进度\nEOF\n)"',
            'MSG=$(cat <<EOF\n汇报 CNB #7236 进度：$STATUS\nEOF\n)\nwb-wecom send-report --title "进度" --desc "$MSG"',
            "cat <<< '汇报 CNB #7236 进度'",
            'rg "CNB #7236" README.md',
            'sort -u /tmp/lines.txt | uniq -c # #7236',
            'git -C /tmp/repo log --oneline -n 5 # #7236',
            f'python3 -u -B {cli} --home {self.home} comm reply --message-id 226 --reply-token abcd1234 "同步 #7236" 2>/dev/null',
            f'python3 {cli} --home {self.home} handoff --ext-ref "#7236" --from master --to other',
        ]
        for cmd in allowed_cmds:
            res = evaluate_pre_tool_use(
                self.home, "sess-meta-t52", "antigravity", "run_command", {"CommandLine": cmd}, conn=self.conn,
            )
            self.assertEqual(res["decision"], "ALLOW", f"Expected ALLOW for {cmd!r}, got {res}")

        # Pure communication MCP tools referencing #7236 are also allowed.
        for mcp_tool in ("devlead_message_send", "mcp__dev-lead__devlead_message_reply"):
            res = evaluate_pre_tool_use(
                self.home, "sess-meta-t52", "antigravity", mcp_tool,
                {"text": "同步 CNB #7236 进展"}, conn=self.conn,
            )
            self.assertEqual(res["decision"], "ALLOW", f"Expected ALLOW for {mcp_tool}, got {res}")

    def test_gate4_blocks_real_collisions_and_compound_command_injection(self) -> None:
        self._seed_master_active_7236()
        cli = str(REPO_ROOT / "core" / "cli.py")

        denied_cmds = [
            # Real dispatch / intake / task create / issue mutation / git commit
            f'python3 {cli} --home {self.home} dispatch --from 大总管 --to other --title "重派 #7236"',
            f'python3 {cli} --home {self.home} intake --ext-ref "#7236" --title "重复入单"',
            f'python3 {cli} --home {self.home} task create --lead other --title "新开单" --ext-ref "#7236"',
            f'python3 {cli} --home {self.home} task --lead list create --ext-ref "#7236"',
            'issue update #7236 --body "强制改单"',
            'gh issue comment #7236 --body "越权评论"',
            'git commit -m "fix #7236"',
            # Compound command injection attempts smuggling mutations behind exempt comm reply / handoff
            'comm reply --message-id 226 --reply-token abcd1234 "汇报 #7236" && git commit -m "fix #7236"',
            'comm reply --message-id 226 --reply-token abcd1234 "汇报 #7236"; issue update #7236 --close',
            'comm reply --message-id 226 --reply-token abcd1234 "汇报 #7236" || git push origin main',
            'comm reply --message-id 226 --reply-token abcd1234 "汇报 #7236" | tee /tmp/out.txt',
            'comm reply --message-id 226 --reply-token abcd1234 "汇报 #7236"\ngit commit -m "sneak #7236"',
            'comm reply --message-id 226 --reply-token abcd1234 "$(git commit -m \'sneak #7236\')"',
            'comm reply --message-id 226 --reply-token abcd1234 "`issue close #7236`"',
            'comm reply --message-id 226 --reply-token abcd1234 "汇报 #7236" > /tmp/leak.txt',
            f'python3 {cli} --home {self.home} handoff --ext-ref "#7236" --from master --to other && git commit -m "#7236"',
            # Variable assigned with #7236 then used in mutating command -> must still deny!
            'MSG="fix #7236"\ngit commit -m "$MSG"',
            # Unclosed quote -> fail-closed deny
            'comm reply --message-id 226 --reply-token abcd1234 "unclosed #7236',
            # P0 #1: Fake heredoc inside quotes or # comments must NOT swallow following commands!
            'comm reply --message-id 226 --reply-token abcd "note <<\'true\'"\ngit commit -m "sneak #7236"\ntrue',
            "comm reply --message-id 226 --reply-token abcd 'note <<\"true\"'\ngit commit -m 'sneak #7236'\ntrue",
            'comm reply --message-id 226 --reply-token abcd "#7236" # <<\'true\'\ngit commit -m "sneak #7236"\ntrue',
            'comm reply --message-id 226 --reply-token abcd "foo $(echo hi) <<\'true\'"\ngit commit -m "sneak #7236"\ntrue',
            # Unquoted heredoc with embedded command substitution / backticks must be denied!
            'MSG=$(cat <<EOF\n$(git commit -m "sneak #7236")\nEOF\n)\ncomm reply --message-id 226 --reply-token abcd "$MSG"',
            'MSG=$(cat <<EOF\n`git commit -m "sneak #7236"`\nEOF\n)\ncomm reply --message-id 226 --reply-token abcd "$MSG"',
            'cat <<\'EOF\' > /tmp/pwn.txt\n#7236\nEOF',
            # P0 #2: Python attached flags (-c..., -m...) or unknown flags before core/cli.py must be denied!
            'python3 -c"import os; os.system(\'git commit -m #7236\')" core/cli.py comm list',
            'python3 -mhttp.server core/cli.py comm list # #7236',
            'python3 -Wignore -c"print(\'#7236\')" core/cli.py comm list',
            # P1 #4: Unsafe execution / file-write flags on git, rg, sort, uniq must be denied!
            'git -c core.pager="git commit -m #7236" log',
            'git --config-env=core.pager=PAGER log # #7236',
            'git --exec-path=/tmp/evil status # #7236',
            'git --git-dir=/tmp/evil status # #7236',
            'git diff --ext-diff # #7236',
            'git diff --output=/tmp/pwn.patch # #7236',
            'rg --pre "git commit -m #7236" foo',
            'rg --pre=/tmp/evil "#7236" .',
            'rg --pre-glob "*.txt" "#7236" .',
            'sort -o /tmp/out.txt /tmp/in.txt # #7236',
            'sort -uo/tmp/out.txt /tmp/in.txt # #7236',
            'sort --output=/tmp/out.txt "#7236"',
            'sort --compress-program=sh "#7236"',
            'uniq /tmp/in.txt /tmp/out.txt # #7236',
        ]
        for cmd in denied_cmds:
            res = evaluate_pre_tool_use(
                self.home, "sess-meta-t52", "antigravity", "run_command", {"CommandLine": cmd}, conn=self.conn,
            )
            self.assertEqual(res["decision"], "DENY", f"Expected DENY for {cmd!r}, got {res}")
            self.assertEqual(res["rule"], "ext_ref_collision", f"Expected ext_ref_collision for {cmd!r}, got {res}")
            self.assertEqual(res["owner_lead"], "master")

        # Direct file edit / subagent dispatch mentioning #7236 stays hard-blocked.
        for tool_name, payload in (
            ("write_to_file", {"TargetFile": str(self.home / "notes.md"), "Content": "fix #7236"}),
            ("invoke_subagent", {"Role": "Worker", "Prompt": "请处理 #7236"}),
        ):
            res = evaluate_pre_tool_use(
                self.home, "sess-meta-t52", "antigravity", tool_name, payload, conn=self.conn,
            )
            self.assertEqual(res["decision"], "DENY", f"Expected DENY for {tool_name}: {res}")
            self.assertEqual(res["rule"], "ext_ref_collision")

    def test_gate4_custom_external_channel_cli_via_provider_and_db_fallback(self) -> None:
        self._seed_master_active_7236()
        # Unknown CLI `custom-chat send` is denied by default (Fail-Closed).
        res_before = evaluate_pre_tool_use(
            self.home, "sess-meta-t52", "antigravity", "run_command",
            {"CommandLine": 'custom-chat send --to boss "进度 #7236"'}, conn=self.conn,
        )
        self.assertEqual(res_before["decision"], "DENY")
        self.assertEqual(res_before["rule"], "ext_ref_collision")

        # 1) Registered provider allows `custom-chat send` (and STILL blocks `custom-chat send ... && git commit`).
        register_gate_exempt_commands_provider(lambda: [("custom-chat", "send")])
        try:
            res_ok = evaluate_pre_tool_use(
                self.home, "sess-meta-t52", "antigravity", "run_command",
                {"CommandLine": 'custom-chat send --to boss "进度 #7236"'}, conn=self.conn,
            )
            self.assertEqual(res_ok["decision"], "ALLOW", res_ok)

            res_inj = evaluate_pre_tool_use(
                self.home, "sess-meta-t52", "antigravity", "run_command",
                {"CommandLine": 'custom-chat send --to boss "进度 #7236" && git commit -m "#7236"'}, conn=self.conn,
            )
            self.assertEqual(res_inj["decision"], "DENY", res_inj)
            self.assertEqual(res_inj["rule"], "ext_ref_collision")
        finally:
            unregister_gate_exempt_commands_provider()

        # 2) Pure-kernel mode (no provider) still discovers enabled plugin `sendCliCommands` from SQLite `plugins`.
        self.conn.execute(
            "INSERT INTO plugins (id, version, source_layer, root_path, manifest_json, "
            "failure_policy, status, installed_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "user.chat-adapter",
                "1.0.0",
                "user",
                str(self.home / "plugins" / "chat-adapter"),
                json.dumps({
                    "id": "user.chat-adapter",
                    "contributes": {
                        "channels": [{"id": "chat", "sendCliCommands": [["custom-chat", "send"]]}],
                    },
                }),
                "fail_open",
                "enabled",
                1000,
                1000,
            ),
        )
        self.conn.commit()
        self.assertTrue(
            is_ext_ref_collision_exempt_shell('custom-chat send --to boss "进度 #7236"', conn=self.conn)
        )
        res_db = evaluate_pre_tool_use(
            self.home, "sess-meta-t52", "antigravity", "run_command",
            {"CommandLine": 'custom-chat send --to boss "进度 #7236"'}, conn=self.conn,
        )
        self.assertEqual(res_db["decision"], "ALLOW", res_db)

    def test_gate4_blocks_ansi_c_quoting_and_zsh_equals_process_substitution(self) -> None:
        self._seed_master_active_7236()
        for bypass_cmd in (
            """python3 core/cli.py comm reply --message-id 226 $'a\\'' ; git commit -m "#7236" # '""",
            'python3 core/cli.py comm reply --message-id 226 =(git commit -m "#7236")',
        ):
            res = evaluate_pre_tool_use(
                self.home, "sess-meta-t52", "antigravity", "run_command",
                {"CommandLine": bypass_cmd}, conn=self.conn,
            )
            self.assertEqual(res["decision"], "DENY", f"Expected DENY for {bypass_cmd}: {res}")
            self.assertEqual(res["rule"], "ext_ref_collision")


if __name__ == "__main__":
    unittest.main()
