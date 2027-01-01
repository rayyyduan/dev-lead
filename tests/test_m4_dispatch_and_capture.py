"""Comprehensive M4 tests: structured dispatch_guard, create_task dedup, planned defaults, evidence activation, and full E2E closed loop."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "dev-lead-hook.py"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core import (  # noqa: E402
    ERROR_DECISION_REQUIRED,
    KernelError,
    bind_session,
    claim_owner,
    complete_task,
    create_task,
    extract_structured_task_id,
    get_task,
    handle_subagent_dispatch,
    is_subagent_dispatch_tool,
    list_events,
    list_tasks,
    open_bound_decision,
    open_db,
    record_evidence,
    run_and_record_evidence,
    submit_and_resolve_decision,
    update_task,
    upsert_instance,
)
from runtime.cli import build_parser  # noqa: E402
from runtime.cli_handlers import dispatch_cli_command  # noqa: E402
from runtime.mcp_server import DevLeadMCPServer, TOOLS_BY_NAME  # noqa: E402
from runtime.message_center.task_dispatch import dispatch_task_with_wakeup  # noqa: E402
from runtime.router import dispatch_to_lead, intake  # noqa: E402


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("dev_lead_hook_m4", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BODY_OK = "当前接口兼容策略存在两个可行方向，需要老板拍板定夺后再继续落盘。"
OPTS_OK = [
    {"key": "A", "label": "增量保留旧字段兼容", "recommended": True, "detail": "零破坏平滑过渡"},
    {"key": "B", "label": "一步切换新字段协议", "recommended": False, "detail": "需同步升级所有调用方"},
]


class TestM4DispatchAndCapture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-m4-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)
        self.parser = build_parser()
        upsert_instance(self.conn, self.home, "alpha", scope="Core kernel", keywords=["kernel", "pay"])
        upsert_instance(self.conn, self.home, "beta", scope="UI panel", keywords=["panel"])
        upsert_instance(self.conn, self.home, "boss", role="meta", scope="Global director")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_extract_structured_task_id_strict_no_fuzzy_guessing(self) -> None:
        self.assertTrue(is_subagent_dispatch_tool("invoke_subagent"))
        self.assertTrue(is_subagent_dispatch_tool("default_api:invoke_subagent"))
        self.assertTrue(is_subagent_dispatch_tool("Agent"))
        self.assertTrue(is_subagent_dispatch_tool("Task"))
        self.assertFalse(is_subagent_dispatch_tool("write_to_file"))
        self.assertFalse(is_subagent_dispatch_tool("devlead_task_capture"))

        # Structured field extraction
        self.assertEqual(extract_structured_task_id({"task_id": "t-0123456789"}), "t-0123456789")
        self.assertEqual(extract_structured_task_id({"taskId": "T-ABCDEF1234"}), "t-abcdef1234")

        # Prompt first-paragraph explicit key-value extraction
        self.assertEqual(
            extract_structured_task_id({"Prompt": "task_id=t-deadbeef01\n请排查状态流转\n\n第二段内容"}),
            "t-deadbeef01",
        )
        self.assertEqual(
            extract_structured_task_id({"prompt": "你是后端工程师 (task_id=t-0011223344)\n执行排查"}),
            "t-0011223344",
        )

        # Must NOT guess from natural language, codes, or later paragraphs
        self.assertEqual(extract_structured_task_id({"Prompt": "请帮我处理任务 t-deadbeef01 的 bug"}), "")
        self.assertEqual(extract_structured_task_id({"Prompt": "task_id=T51 请处理"}), "")
        self.assertEqual(
            extract_structured_task_id({"Prompt": "首段背景说明\n\n第二段附注 task_id=t-deadbeef01"}),
            "",
        )
        self.assertEqual(extract_structured_task_id(None), "")

    def test_dispatch_guard_auto_promote_cross_lead_ignore_and_soft_reminder(self) -> None:
        # 1. Zero active tasks + no task_id -> 1-line non-blocking reminder
        r_empty = handle_subagent_dispatch(
            self.conn, self.home, "alpha", "invoke_subagent",
            {"Prompt": "帮我搜一下报错日志", "Role": "Scout"},
        )
        self.assertTrue(r_empty["handled"])
        self.assertFalse(r_empty["transitioned"])
        self.assertEqual(r_empty["active_task_count"], 0)
        self.assertIn("task_id=t-xxxxxxxxxx", r_empty["reminder"])
        self.assertEqual(len(r_empty["reminder"].splitlines()), 1)

        # Done/canceled tasks do not count as active -> still reminds
        t_done = create_task(self.conn, self.home, "alpha", "历史已完成任务", state="working")
        complete_task(self.conn, self.home, t_done["id"], status="done", force=True)
        r_after_done = handle_subagent_dispatch(
            self.conn, self.home, "alpha", "invoke_subagent",
            {"Prompt": "再次排查无活跃任务场景"},
        )
        self.assertTrue(r_after_done["reminder"])

        # 2. Planned task with structured task_id -> planned -> working, started_at_ms stamped, version + 1, event logged
        t_alpha = create_task(self.conn, self.home, "alpha", "实现 M4 dispatch_guard", code="T51", state="planned")
        self.assertEqual(t_alpha["state"], "planned")
        self.assertIsNone(t_alpha["started_at_ms"])
        self.assertEqual(t_alpha["version"], 1)

        r_go = handle_subagent_dispatch(
            self.conn, self.home, "alpha", "invoke_subagent",
            {"Prompt": f"task_id={t_alpha['id']}\n请完成核心实现与单测"},
        )
        self.assertTrue(r_go["handled"])
        self.assertTrue(r_go["matched"])
        self.assertTrue(r_go["transitioned"])
        self.assertEqual(r_go["from_state"], "planned")
        self.assertEqual(r_go["to_state"], "working")
        self.assertEqual(r_go["version"], 2)
        self.assertEqual(r_go["reminder"], "")

        t_after = get_task(self.conn, t_alpha["id"])
        assert t_after is not None
        self.assertEqual(t_after["state"], "working")
        self.assertEqual(t_after["status"], "active")
        self.assertEqual(t_after["lifecycle_state"], "running")
        self.assertFalse(t_after["queued"])
        self.assertEqual(t_after["version"], 2)
        self.assertIsNotNone(t_after["started_at_ms"])
        self.assertEqual(t_after["started_source"], "dispatch_guard")
        ev_types = [e["type"] for e in list_events(self.conn, "alpha", limit=10)]
        self.assertIn("task_dispatch_started", ev_types)

        # Calling again on already-working task is idempotent no-op
        r_again = handle_subagent_dispatch(
            self.conn, self.home, "alpha", "invoke_subagent",
            {"Prompt": f"task_id={t_alpha['id']}\n二轮派发"},
        )
        self.assertFalse(r_again["transitioned"])
        self.assertEqual(get_task(self.conn, t_alpha["id"])["version"], 2)

        # 3. Active task exists + dispatch without task_id -> silent
        r_silent = handle_subagent_dispatch(
            self.conn, self.home, "alpha", "invoke_subagent",
            {"Prompt": "帮我顺手查一个配置项"},
        )
        self.assertTrue(r_silent["handled"])
        self.assertEqual(r_silent["reminder"], "")
        self.assertGreaterEqual(r_silent["active_task_count"], 1)

        # 4. Cross-lead task_id MUST be ignored with zero mutation
        t_beta = create_task(self.conn, self.home, "beta", "跨管家待办任务", code="B1", state="planned")
        r_cross = handle_subagent_dispatch(
            self.conn, self.home, "alpha", "invoke_subagent",
            {"Prompt": f"task_id={t_beta['id']}\n尝试触发其他管家的任务"},
        )
        self.assertTrue(r_cross["handled"])
        self.assertFalse(r_cross["matched"])
        self.assertEqual(r_cross.get("ignored_reason"), "cross_lead")
        self.assertFalse(r_cross["transitioned"])
        self.assertEqual(r_cross["reminder"], "")
        t_beta_after = get_task(self.conn, t_beta["id"])
        assert t_beta_after is not None
        self.assertEqual(t_beta_after["state"], "planned")
        self.assertEqual(t_beta_after["version"], 1)

    def test_hook_pre_tool_dispatch_guard_non_blocking_across_harnesses(self) -> None:
        hook_mod = _load_hook_module()
        claim_owner(self.conn, self.home, "alpha", "sess-ag", harness="antigravity")
        bind_session(self.conn, self.home, "sess-ag-stale", "alpha", harness="antigravity")
        claim_owner(self.conn, self.home, "beta", "sess-claude", harness="claude")

        # 1. Antigravity: 0 active tasks + no task_id -> ALLOW with 1-line reminder (never deny!)
        out_ag = hook_mod.process_hook_payload(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "sess-ag",
                "toolCall": {"id": "tc-1", "name": "invoke_subagent", "args": {"Prompt": "探索代码库"}},
            },
            home=self.home,
        )
        self.assertEqual(out_ag.get("decision"), "allow")
        self.assertIn("task_id=t-xxxxxxxxxx", out_ag.get("reason", ""))

        # 2. Claude: 0 active tasks + no task_id -> permissionDecision=allow + additionalContext
        out_cl = hook_mod.process_hook_payload(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "sess-claude",
                "tool_name": "Agent",
                "tool_input": {"prompt": "inspect layout"},
            },
            home=self.home,
        )
        hso = out_cl.get("hookSpecificOutput") or {}
        self.assertEqual(hso.get("permissionDecision"), "allow")
        self.assertIn("task_id=t-xxxxxxxxxx", hso.get("additionalContext", ""))

        # 3. Planned task + structured task_id -> auto-promotes planned -> working and returns silent {}
        t_plan = create_task(self.conn, self.home, "alpha", "Hook 派单联动测试", code="H1", state="planned")
        # Stale handed-off session is blocked by owner_mismatch and MUST NOT promote the task
        out_stale = hook_mod.process_hook_payload(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "sess-ag-stale",
                "toolCall": {"id": "tc-2", "name": "invoke_subagent", "args": {"Prompt": f"task_id={t_plan['id']}\n旧窗尝试"}},
            },
            home=self.home,
        )
        self.assertEqual(out_stale.get("decision"), "deny")
        self.assertEqual(get_task(self.conn, t_plan["id"])["state"], "planned")

        # Cursor: 0 active tasks + no task_id -> permission=allow + agent_message
        upsert_instance(self.conn, self.home, "gamma", scope="Cursor lead")
        claim_owner(self.conn, self.home, "gamma", "sess-cursor", harness="cursor")
        out_cur = hook_mod.process_hook_payload(
            {
                "hook_event_name": "preToolUse",
                "conversation_id": "sess-cursor",
                "tool_name": "Task",
                "tool_input": {"prompt": "inspect docs"},
            },
            home=self.home,
        )
        self.assertEqual(out_cur.get("permission"), "allow")
        self.assertIn("task_id=t-xxxxxxxxxx", out_cur.get("agent_message", ""))

        # Current owner session promotes cleanly
        out_ok = hook_mod.process_hook_payload(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "sess-ag",
                "toolCall": {"id": "tc-3", "name": "invoke_subagent", "args": {"Prompt": f"task_id={t_plan['id']}\n正式派单"}},
            },
            home=self.home,
        )
        self.assertEqual(out_ok, {})
        self.assertEqual(get_task(self.conn, t_plan["id"])["state"], "working")

        # 4. Now alpha has an active task -> dispatch without task_id is silent {}
        out_silent = hook_mod.process_hook_payload(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "sess-ag",
                "toolCall": {"id": "tc-4", "name": "invoke_subagent", "args": {"Prompt": "顺手查状态"}},
            },
            home=self.home,
        )
        self.assertEqual(out_silent, {})

    def test_create_task_dedup_active_code_recent_title_and_allow_duplicate(self) -> None:
        base_ts = 1_700_000_000_000

        # 1. Active code dedup (case-insensitive)
        t1 = create_task(self.conn, self.home, "alpha", "内核状态机收口", code="T51", state="planned", created_at_ms=base_ts)
        self.assertFalse(t1.get("deduped", False))

        t1_dup = create_task(self.conn, self.home, "alpha", "换个标题但同编号", code="t51", state="working", created_at_ms=base_ts + 1000)
        self.assertTrue(t1_dup.get("deduped"))
        self.assertEqual(t1_dup.get("dedupReason"), "active_code")
        self.assertEqual(t1_dup["id"], t1["id"])
        self.assertEqual(len(list_tasks(self.conn, "alpha")), 1)

        # Different lead with same code is allowed
        t_beta = create_task(self.conn, self.home, "beta", "不同实例同编号", code="T51", created_at_ms=base_ts + 1000)
        self.assertFalse(t_beta.get("deduped", False))
        self.assertNotEqual(t_beta["id"], t1["id"])

        # 2. Recent 10-minute normalized title dedup
        t2 = create_task(self.conn, self.home, "alpha", "修复  侧栏 面板白屏", state="planned", created_at_ms=base_ts + 5000)
        t2_dup = create_task(self.conn, self.home, "alpha", "  修复 侧栏 面板白屏 ", state="working", created_at_ms=base_ts + 5000 + 60_000)
        self.assertTrue(t2_dup.get("deduped"))
        self.assertEqual(t2_dup.get("dedupReason"), "recent_title")
        self.assertEqual(t2_dup["id"], t2["id"])

        # Outside 10-minute window -> creates fresh task
        t2_later = create_task(self.conn, self.home, "alpha", "修复 侧栏 面板白屏", state="planned", created_at_ms=base_ts + 5000 + 11 * 60 * 1000)
        self.assertFalse(t2_later.get("deduped", False))
        self.assertNotEqual(t2_later["id"], t2["id"])

        # 3. allow_duplicate=True bypasses both active_code and recent_title
        t1_forced = create_task(self.conn, self.home, "alpha", "内核状态机收口", code="T51", allow_duplicate=True, created_at_ms=base_ts + 2000)
        self.assertFalse(t1_forced.get("deduped", False))
        self.assertNotEqual(t1_forced["id"], t1["id"])

        # 4. Terminal task code can be reused freely
        t3 = create_task(self.conn, self.home, "alpha", "一次性测试任务", code="T99", state="working")
        complete_task(self.conn, self.home, t3["id"], status="done", force=True)
        t3_reused = create_task(self.conn, self.home, "alpha", "复用编号的新任务", code="T99", state="planned")
        self.assertFalse(t3_reused.get("deduped", False))
        self.assertNotEqual(t3_reused["id"], t3["id"])

        # 5. CLI & MCP propagation of deduped + allow_duplicate
        srv = DevLeadMCPServer(self.home)
        m1 = srv.call_tool("devlead_task_capture", {"lead": "alpha", "title": "MCP 去重验证任务", "code": "M4-MCP"})
        self.assertTrue(m1["ok"])
        self.assertFalse(m1.get("deduped", False))
        m2 = srv.call_tool("devlead_task_capture", {"lead": "alpha", "title": "MCP 去重重试", "code": "M4-MCP"})
        self.assertTrue(m2["ok"])
        self.assertTrue(m2.get("deduped"))
        self.assertEqual(m2.get("dedupReason"), "active_code")
        self.assertEqual(m2["task"]["id"], m1["task"]["id"])

        m3 = srv.call_tool("devlead_task_capture", {"lead": "alpha", "title": "MCP 强制新建", "code": "M4-MCP", "allow_duplicate": True})
        self.assertTrue(m3["ok"])
        self.assertFalse(m3.get("deduped", False))
        self.assertNotEqual(m3["task"]["id"], m1["task"]["id"])

        cli_args = self.parser.parse_args(["task", "create", "--lead", "alpha", "--title", "MCP 强制新建", "--allow-duplicate"])
        cli_res = dispatch_cli_command(self.home, cli_args)
        self.assertTrue(cli_res["ok"])
        self.assertFalse(cli_res.get("deduped", False))

    def test_intake_and_dispatch_default_to_planned(self) -> None:
        r_in = intake(self.home, "github:acme/pay#401", "接入对账告警优化", target_lead="alpha", body="核对定时任务")
        self.assertTrue(r_in["ok"])
        t_in = get_task(self.conn, r_in["task_id"])
        assert t_in is not None
        self.assertEqual(t_in["state"], "planned")
        self.assertTrue(t_in["queued"])
        self.assertEqual(t_in["lifecycle_state"], "queued")

        r_d1 = dispatch_to_lead(self.home, "boss", "alpha", "总管旧通道派单", ext_ref="github:acme/pay#402")
        self.assertTrue(r_d1["ok"])
        self.assertEqual(get_task(self.conn, r_d1["task_id"])["state"], "planned")

        r_d2 = dispatch_to_lead(self.home, "boss", "beta", "总管无外链派单")
        self.assertTrue(r_d2["ok"])
        self.assertEqual(get_task(self.conn, r_d2["task_id"])["state"], "planned")

        claim_owner(self.conn, self.home, "boss", "sess-boss-m4", harness="antigravity")
        r_mc = dispatch_task_with_wakeup(
            self.home, from_lead="boss", to_lead="alpha", title="MessageCenter 跨管家派单",
            ext_ref="github:acme/pay#403", wake=False,
            env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-m4"},
        )
        self.assertTrue(r_mc["ok"])
        t_mc = get_task(self.conn, r_mc["task_id"])
        assert t_mc is not None
        self.assertEqual(t_mc["state"], "planned")
        self.assertTrue(t_mc["queued"])

    def test_record_evidence_auto_promotes_planned_to_working(self) -> None:
        t = create_task(self.conn, self.home, "alpha", "存证自动推进测试", code="E1", state="planned", task_type="code")
        self.assertEqual(t["state"], "planned")
        self.assertEqual(t["version"], 1)

        record_evidence(
            self.conn, self.home, task_id=t["id"], lead_name="alpha", kind="test",
            command="pytest -q", exit_code=0, summary="5 passed", result="pass",
        )
        t_after = get_task(self.conn, t["id"])
        assert t_after is not None
        self.assertEqual(t_after["state"], "working")
        self.assertEqual(t_after["status"], "active")
        self.assertEqual(t_after["lifecycle_state"], "running")
        self.assertFalse(t_after["queued"])
        self.assertEqual(t_after["version"], 2)
        self.assertEqual(t_after["verification_level"], "TEST_VERIFIED")
        self.assertIsNotNone(t_after["started_at_ms"])

        # run_and_record_evidence also promotes planned -> working
        t2 = create_task(self.conn, self.home, "alpha", "run_evidence 自动推进测试", code="E2", state="planned", task_type="code")
        res = run_and_record_evidence(
            self.conn, self.home, lead_name="alpha", task_id=t2["id"], kind="test",
            command=[sys.executable, "-c", "print('ok')"], cwd=self.home,
        )
        self.assertTrue(res["ok"])
        t2_after = get_task(self.conn, t2["id"])
        assert t2_after is not None
        self.assertEqual(t2_after["state"], "working")
        self.assertEqual(t2_after["version"], 2)
        self.assertEqual(t2_after["verification_level"], "TEST_VERIFIED")

    def test_full_e2e_closed_loop_intake_to_done(self) -> None:
        # 1. intake -> planned
        r_in = intake(self.home, "github:acme/kernel#999", "端到端状态机闭环验证", target_lead="alpha", code="E2E-1")
        tid = r_in["task_id"]
        update_task(self.conn, self.home, tid, task_type="code")
        t = get_task(self.conn, tid)
        assert t is not None
        self.assertEqual(t["state"], "planned")

        # 2. dispatch_guard -> working
        dg = handle_subagent_dispatch(
            self.conn, self.home, "alpha", "invoke_subagent",
            {"Prompt": f"task_id={tid}\n开始落地核心改造"},
        )
        self.assertTrue(dg["transitioned"])
        self.assertEqual(get_task(self.conn, tid)["state"], "working")

        # 3. open_bound_decision -> needs_you
        dec_res = open_bound_decision(
            self.conn, self.home, "alpha", "确认兼容旧字段策略",
            task_id=tid, body=BODY_OK, options=OPTS_OK,
        )
        self.assertTrue(dec_res["ok"])
        dec_uuid = dec_res["decision"]["id"]
        self.assertEqual(get_task(self.conn, tid)["state"], "needs_you")

        # 4. complete_task(force=True) MUST be hard-rejected with ERROR_DECISION_REQUIRED
        with self.assertRaises(KernelError) as exc_ctx:
            complete_task(self.conn, self.home, tid, status="done", force=True)
        self.assertEqual(exc_ctx.exception.error_code, ERROR_DECISION_REQUIRED)
        self.assertEqual(get_task(self.conn, tid)["state"], "needs_you")

        # 5. submit_and_resolve_decision(resolve=True) atomically resolves & returns task to working
        sub_res = submit_and_resolve_decision(
            self.conn, self.home, dec_uuid, option_id="A", request_id="req-e2e-1",
            expected_version=dec_res["version"], resolve=True,
        )
        self.assertTrue(sub_res["ok"])
        self.assertEqual(sub_res["decision"]["status"], "resolved")
        self.assertEqual(get_task(self.conn, tid)["state"], "working")

        # 6. record_evidence -> TEST_VERIFIED
        record_evidence(
            self.conn, self.home, task_id=tid, lead_name="alpha", kind="test",
            command="python3 -m unittest", exit_code=0, summary="all tests passed", result="pass",
        )
        self.assertEqual(get_task(self.conn, tid)["verification_level"], "TEST_VERIFIED")

        # 7. complete_task(done) passes both gates and transitions to done (ACCEPTED)
        done_task = complete_task(self.conn, self.home, tid, status="done")
        assert done_task is not None
        self.assertEqual(done_task["state"], "done")
        self.assertEqual(done_task["status"], "done")
        self.assertEqual(done_task["verification_level"], "ACCEPTED")

    def test_mcp_schema_and_agent_templates_synced(self) -> None:
        cap_tool = TOOLS_BY_NAME["devlead_task_capture"]
        self.assertIn("Do NOT capture", cap_tool["description"])
        self.assertIn("allow_duplicate", cap_tool["inputSchema"]["properties"])

        for agent_name in ("devlead_scout.md", "devlead_worker.md", "devlead_reviewer.md"):
            text = (REPO_ROOT / "plugins" / "dev-lead-panel" / "agents" / agent_name).read_text(encoding="utf-8")
            self.assertIn("task_id=t-xxxxxxxxxx", text, f"Missing dispatch header convention in {agent_name}")


if __name__ == "__main__":
    unittest.main()
