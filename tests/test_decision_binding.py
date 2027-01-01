"""Comprehensive unit tests for M2 task-decision strong binding, atomic resolve, 5s undo, CLI & MCP."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import (  # noqa: E402
    ERROR_DECISION_CONFLICT,
    ERROR_DECISION_REQUIRED,
    ERROR_INVALID_STATE_TRANSITION,
    ERROR_STATE_CONFLICT,
    KernelError,
    ack_delivery,
    complete_task,
    create_task,
    get_decision,
    get_task,
    list_decisions,
    list_deliveries,
    list_events,
    list_inbox,
    open_bound_decision,
    open_db,
    resolve_bound_decision,
    snooze_decision,
    submit_and_resolve_decision,
    submit_decision_delivery,
    undo_bound_decision,
    update_decision,
    update_task,
    upsert_instance,
)
from core.errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND  # noqa: E402
from runtime.cli import build_parser  # noqa: E402
from runtime.cli_handlers import dispatch_cli_command  # noqa: E402
from runtime.mcp_server import DevLeadMCPServer, TOOLS  # noqa: E402


BODY_OK = "当前任务在接口策略上存在分叉，请确认采用哪种实现方案继续推进。"
OPTS_OK = [
    {"key": "A", "label": "增量改造现有接口", "recommended": True, "detail": "兼容旧调用方"},
    {"key": "B", "label": "直接切换新版接口", "recommended": False, "detail": "需要同步迁移"},
]


class TestDecisionBinding(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-m2-bind-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)
        self.parser = build_parser()
        upsert_instance(self.conn, self.home, "alpha", scope="Core kernel")
        upsert_instance(self.conn, self.home, "beta", scope="Other lead")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_open_bound_decision_auto_moves_task_to_needs_you_and_validates_task(self) -> None:
        t = create_task(self.conn, self.home, "alpha", "重构任务拍板联动", code="T51", state="working")
        self.assertEqual(t["version"], 1)

        res = open_bound_decision(
            self.conn, self.home, "alpha", "拍板撤回窗是否保留 5 秒",
            task_id=t["id"], body=BODY_OK, options=OPTS_OK,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "created")
        self.assertEqual(res["decision_id"], "P1")
        self.assertEqual(res["version"], 1)
        self.assertEqual(res["task_id"], t["id"])
        self.assertEqual(res["lintWarnings"], [])

        t_after = get_task(self.conn, t["id"])
        assert t_after is not None
        self.assertEqual(t_after["state"], "needs_you")
        self.assertEqual(t_after["status"], "active")
        self.assertFalse(t_after["queued"])
        self.assertEqual(t_after["lifecycle_state"], "waiting_decision")
        self.assertEqual(t_after["version"], 2)

        # Validation: nonexistent task -> NOT_FOUND
        with self.assertRaises(KernelError) as nf:
            open_bound_decision(self.conn, self.home, "alpha", "不存在任务测试", task_id="t-missing", body=BODY_OK, options=OPTS_OK)
        self.assertEqual(nf.exception.error_code, ERROR_NOT_FOUND)

        # Validation: cross-lead task -> INVALID_ARGS
        with self.assertRaises(KernelError) as xl:
            open_bound_decision(self.conn, self.home, "beta", "跨实例绑定测试", task_id=t["id"], body=BODY_OK, options=OPTS_OK)
        self.assertEqual(xl.exception.error_code, ERROR_INVALID_ARGS)

        # Validation: terminal task (done / canceled) -> INVALID_STATE_TRANSITION
        t_done = create_task(self.conn, self.home, "alpha", "已完结任务", state="working")
        complete_task(self.conn, self.home, t_done["id"], status="done", force=True)
        with self.assertRaises(KernelError) as term:
            open_bound_decision(self.conn, self.home, "alpha", "终态任务测试", task_id=t_done["id"], body=BODY_OK, options=OPTS_OK)
        self.assertEqual(term.exception.error_code, ERROR_INVALID_STATE_TRANSITION)

    def test_same_task_upsert_preserves_id_bumps_version_and_invalidates_stale_deliveries(self) -> None:
        t = create_task(self.conn, self.home, "alpha", "决策覆盖去重验证", state="working")
        r1 = open_bound_decision(self.conn, self.home, "alpha", "首次拍板标题", task_id=t["id"], body=BODY_OK, options=OPTS_OK)
        orig_uuid = r1["decision"]["id"]
        orig_pid = r1["decision_id"]

        # Snooze & queue a non-resolved delivery so we verify both are cleared/invalidated on supersede!
        snooze_decision(self.conn, self.home, orig_uuid, until_ms=9_999_999_999_000, now_ms_val=1_700_000_000_000)
        sub = submit_decision_delivery(
            self.conn, self.home, orig_uuid, option_id="A", request_id="req-old-1",
            resolve=False, enqueue_inbox_compat=True, now_ms_val=1_700_000_001_000,
        )
        old_del_id = sub["delivery"]["delivery_id"]
        self.assertEqual(len(list_inbox(self.conn, "alpha", unread_only=True)), 1)

        # replace_pending=False raises DECISION_CONFLICT
        with self.assertRaises(KernelError) as no_rep:
            open_bound_decision(
                self.conn, self.home, "alpha", "拒绝覆盖测试", task_id=t["id"],
                body=BODY_OK, options=OPTS_OK, replace_pending=False,
            )
        self.assertEqual(no_rep.exception.error_code, ERROR_DECISION_CONFLICT)

        # Default replace_pending=True updates in-place: keeps id & P#, bumps version, clears snooze/pending_ack, supersedes old delivery
        r2 = open_bound_decision(
            self.conn, self.home, "alpha", "更新后的拍板标题", task_id=t["id"],
            body="补充了更多背景说明并更新了两个候选项。",
            options=[
                {"key": "A", "label": "新版推荐方案", "recommended": True},
                {"key": "B", "label": "新版备选方案", "recommended": False},
            ],
        )
        self.assertEqual(r2["action"], "updated")
        self.assertEqual(r2["decision"]["id"], orig_uuid)
        self.assertEqual(r2["decision_id"], orig_pid)
        self.assertEqual(r2["supersededVersion"], 2)  # v1 -> v2 (submit) -> v3 (supersede)
        self.assertEqual(r2["version"], 3)
        self.assertIsNone(r2["decision"]["snoozed_until_ms"])
        self.assertIsNone(r2["decision"]["pending_ack"])

        # Only 1 pending decision exists on task
        self.assertEqual(len(list_decisions(self.conn, "alpha", status="pending")), 1)
        # Prior queued delivery invalidated & compat inbox consumed
        dels = {d["delivery_id"]: d for d in list_deliveries(self.conn, decision_uuid=orig_uuid)}
        self.assertEqual(dels[old_del_id]["state"], "undone")
        self.assertEqual(dels[old_del_id]["last_error"], "superseded")
        self.assertEqual(list_inbox(self.conn, "alpha", unread_only=True), [])
        # decision_superseded audit event recorded
        ev_types = [e["type"] for e in list_events(self.conn, "alpha", limit=10)]
        self.assertIn("decision_superseded", ev_types)

    def test_standalone_global_decision_dedupes_by_normalized_title_p8_a(self) -> None:
        r1 = open_bound_decision(self.conn, self.home, "alpha", "Q3  版本发布 节奏确认", task_id="", body=BODY_OK, options=OPTS_OK)
        self.assertEqual(r1["action"], "created")
        self.assertEqual(r1["task_id"], "")

        # Same lead + normalized title (extra whitespace & case diff) overwrites in-place!
        r2 = open_bound_decision(self.conn, self.home, "alpha", "q3 版本发布 节奏确认", task_id="", body="补充说明最新排期风险与发版窗口。", options=OPTS_OK)
        self.assertEqual(r2["action"], "updated")
        self.assertEqual(r2["decision"]["id"], r1["decision"]["id"])
        self.assertEqual(r2["decision_id"], r1["decision_id"])
        self.assertEqual(r2["supersededVersion"], 1)
        self.assertEqual(r2["version"], 2)

        # Different title creates a distinct standalone decision
        r3 = open_bound_decision(self.conn, self.home, "alpha", "是否引入自动化发布检查", task_id="", body=BODY_OK, options=OPTS_OK)
        self.assertEqual(r3["action"], "created")
        self.assertNotEqual(r3["decision_id"], r1["decision_id"])

    def test_atomic_submit_resolve_and_5s_undo_dual_rollback_p9_a(self) -> None:
        t = create_task(self.conn, self.home, "alpha", "原子结单与 5 秒撤回验证", state="working")
        opened = open_bound_decision(self.conn, self.home, "alpha", "是否开启原子结单", task_id=t["id"], body=BODY_OK, options=OPTS_OK)
        dec_id = opened["decision"]["id"]
        self.assertEqual(get_task(self.conn, t["id"])["state"], "needs_you")
        self.assertEqual(get_task(self.conn, t["id"])["version"], 2)

        t0 = 1_766_800_000_000
        # Stale expected_version fails with DECISION_CONFLICT
        with self.assertRaises(KernelError) as stale:
            submit_and_resolve_decision(
                self.conn, self.home, dec_id, option_id="A", request_id="req-stale",
                expected_version=99, resolve=True, now_ms_val=t0,
            )
        self.assertEqual(stale.exception.error_code, ERROR_DECISION_CONFLICT)

        # Submit with resolve=True: decision immediately resolved + task atomically moved needs_you -> working!
        sub = submit_and_resolve_decision(
            self.conn, self.home, dec_id, option_id="A", note="同意增量改造",
            request_id="req-atomic-1", expected_version=1, undo_window_ms=5000,
            resolve=True, now_ms_val=t0,
        )
        self.assertTrue(sub["ok"])
        self.assertFalse(sub["idempotent"])
        self.assertEqual(sub["decision"]["status"], "resolved")
        self.assertEqual(sub["decision"]["resolved_option"], "A")
        self.assertEqual(sub["decision"]["version"], 2)
        self.assertEqual(sub["delivery"]["state"], "queued")
        self.assertEqual(sub["delivery"]["undo_until_ms"], t0 + 5000)
        self.assertEqual(sub["prev_task_state"], "needs_you")
        self.assertEqual(sub["task"]["state"], "working")
        self.assertEqual(sub["task"]["version"], 3)

        # Idempotent replay with same request_id
        replay = submit_and_resolve_decision(
            self.conn, self.home, dec_id, option_id="A", request_id="req-atomic-1",
            expected_version=1, resolve=True, now_ms_val=t0 + 200,
        )
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["delivery"]["delivery_id"], sub["delivery"]["delivery_id"])

        # Within 5s window & before executing -> undo atomically rolls back decision -> pending AND task -> needs_you!
        undone = undo_bound_decision(
            self.conn, self.home, delivery_id=sub["delivery"]["delivery_id"],
            reason="手滑点错了", now_ms_val=t0 + 2500,
        )
        self.assertTrue(undone["ok"])
        self.assertFalse(undone["alreadyUndone"])
        self.assertEqual(undone["delivery"]["state"], "undone")
        self.assertEqual(undone["decision"]["status"], "pending")
        self.assertEqual(undone["decision"]["resolved_option"], "")
        self.assertIsNone(undone["decision"]["resolved_at_ms"])
        self.assertEqual(undone["decision"]["version"], 3)
        self.assertEqual(undone["task"]["state"], "needs_you")
        self.assertEqual(undone["task"]["version"], 4)

        # Repeated undo is idempotent
        undone2 = undo_bound_decision(self.conn, self.home, delivery_id=sub["delivery"]["delivery_id"], now_ms_val=t0 + 2600)
        self.assertTrue(undone2["alreadyUndone"])

        # Re-submit with v3, verify expired 5s window blocks undo
        sub2 = submit_and_resolve_decision(
            self.conn, self.home, dec_id, option_id="B", request_id="req-atomic-2",
            expected_version=3, undo_window_ms=5000, resolve=True, now_ms_val=t0 + 10_000,
        )
        self.assertEqual(sub2["decision"]["version"], 4)
        self.assertEqual(sub2["task"]["state"], "working")
        self.assertEqual(sub2["task"]["version"], 5)
        with self.assertRaises(KernelError) as exp:
            undo_bound_decision(self.conn, self.home, delivery_id=sub2["delivery"]["delivery_id"], now_ms_val=t0 + 15_001)
        self.assertEqual(exp.exception.error_code, ERROR_DECISION_CONFLICT)

        # Also verify ack_delivery -> executing blocks undo even INSIDE 5s window!
        t2 = create_task(self.conn, self.home, "alpha", "executing 后禁撤回", state="working")
        d2 = open_bound_decision(self.conn, self.home, "alpha", "确认执行后不可撤回", task_id=t2["id"], body=BODY_OK, options=OPTS_OK)["decision"]
        s_exec = submit_and_resolve_decision(
            self.conn, self.home, d2["id"], option_id="A", request_id="req-exec-1",
            expected_version=1, undo_window_ms=5000, resolve=True, now_ms_val=t0,
        )
        ack_delivery(self.conn, self.home, s_exec["delivery"]["delivery_id"], claimed_by="sess-1", now_ms_val=t0 + 500)
        with self.assertRaises(KernelError) as exec_err:
            undo_bound_decision(self.conn, self.home, delivery_id=s_exec["delivery"]["delivery_id"], now_ms_val=t0 + 1000)
        self.assertEqual(exec_err.exception.error_code, ERROR_DECISION_CONFLICT)

    def test_resolve_bound_decision_optimistic_lock_and_idempotent_already_resolved(self) -> None:
        t = create_task(self.conn, self.home, "alpha", "幂等 resolve 验证", state="working")
        d = open_bound_decision(self.conn, self.home, "alpha", "确认 CLI resolve 联动", task_id=t["id"], body=BODY_OK, options=OPTS_OK)["decision"]

        # Wrong expected_version rejected
        with self.assertRaises(KernelError) as bad_ver:
            resolve_bound_decision(self.conn, self.home, d["id"], selected_option="A", expected_version=2)
        self.assertEqual(bad_ver.exception.error_code, ERROR_DECISION_CONFLICT)

        # Correct version resolves and pushes task back to working
        r1 = resolve_bound_decision(self.conn, self.home, d["id"], selected_option="A", note="确认执行", expected_version=1)
        assert r1 is not None
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["alreadyResolved"])
        self.assertEqual(r1["decision"]["status"], "resolved")
        self.assertEqual(r1["decision"]["version"], 2)
        self.assertEqual(r1["task"]["state"], "working")

        # Repeated resolve with matching or omitted option is idempotent (no version bump)
        r2 = resolve_bound_decision(self.conn, self.home, d["id"], selected_option="A")
        assert r2 is not None
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["alreadyResolved"])
        self.assertEqual(r2["decision"]["version"], 2)

        r3 = resolve_bound_decision(self.conn, self.home, d["id"])
        assert r3 is not None
        self.assertTrue(r3["alreadyResolved"])

        # Conflicting option on already-resolved decision raises DECISION_CONFLICT
        with self.assertRaises(KernelError) as conf_opt:
            resolve_bound_decision(self.conn, self.home, d["id"], selected_option="B")
        self.assertEqual(conf_opt.exception.error_code, ERROR_DECISION_CONFLICT)

    def test_complete_done_hard_gate_ignores_force_and_canceled_cascades(self) -> None:
        t1 = create_task(self.conn, self.home, "alpha", "未决拍板硬拦关单", state="working")
        d1 = open_bound_decision(self.conn, self.home, "alpha", "上线前是否开启强校验", task_id=t1["id"], body=BODY_OK, options=OPTS_OK)["decision"]

        # Even with force=True, complete_task(..., status='done') MUST fail with ERROR_DECISION_REQUIRED!
        for force_flag in (False, True):
            with self.assertRaises(KernelError) as ctx:
                complete_task(self.conn, self.home, t1["id"], status="done", force=force_flag)
            self.assertEqual(ctx.exception.error_code, ERROR_DECISION_REQUIRED)
            self.assertIn(d1["decision_id"], str(ctx.exception))
            self.assertIn("上线前是否开启强校验", str(ctx.exception))
            self.assertEqual(ctx.exception.details["pendingDecisions"][0]["decisionId"], d1["decision_id"])

        # After resolving P1 -> task returns to working -> complete_task(force=True) succeeds
        resolve_bound_decision(self.conn, self.home, d1["id"], selected_option="A")
        done_t1 = complete_task(self.conn, self.home, t1["id"], status="done", force=True)
        assert done_t1 is not None
        self.assertEqual(done_t1["state"], "done")

        # Canceled task cascades to cancel its pending decisions and invalidate queued deliveries
        t2 = create_task(self.conn, self.home, "alpha", "取消任务级联撤回拍板", state="working")
        d2 = open_bound_decision(self.conn, self.home, "alpha", "取消任务后的僵尸拍板清理", task_id=t2["id"], body=BODY_OK, options=OPTS_OK)["decision"]
        sub_q = submit_decision_delivery(self.conn, self.home, d2["id"], option_id="A", request_id="req-cancel-q", resolve=False)

        canceled_t2 = complete_task(self.conn, self.home, t2["id"], status="canceled", state_note="需求已废弃")
        assert canceled_t2 is not None
        self.assertEqual(canceled_t2["state"], "canceled")
        self.assertEqual(canceled_t2["state_note"], "需求已废弃")

        d2_after = get_decision(self.conn, d2["id"])
        assert d2_after is not None
        self.assertEqual(d2_after["status"], "cancelled")
        self.assertEqual(d2_after["resolved_note"], "关联任务已取消")
        dels = {d["delivery_id"]: d for d in list_deliveries(self.conn, decision_uuid=d2["id"])}
        self.assertEqual(dels[sub_q["delivery"]["delivery_id"]]["state"], "undone")
        self.assertEqual(dels[sub_q["delivery"]["delivery_id"]]["last_error"], "task_canceled")

    def test_cli_and_mcp_new_parameters_compact_views_and_18_tool_cap(self) -> None:
        # MCP tool count MUST remain strictly 18
        self.assertEqual(len(TOOLS), 18)

        # CLI task create with --state planned + update --state waiting --state-note + --expected-version
        t_res = dispatch_cli_command(self.home, self.parser.parse_args([
            "task", "create", "--lead", "alpha", "--title", "CLI 状态机集成验证", "--code", "T51-C", "--state", "planned",
        ]))
        tid = t_res["task"]["id"]
        self.assertEqual(t_res["task"]["state"], "planned")

        u_res = dispatch_cli_command(self.home, self.parser.parse_args([
            "task", "update", "--task-id", tid, "--state", "waiting", "--state-note", "等待上游接口文档", "--expected-version", "1",
        ]))
        self.assertEqual(u_res["task"]["state"], "waiting")
        self.assertEqual(u_res["task"]["state_note"], "等待上游接口文档")
        self.assertEqual(u_res["task"]["version"], 2)

        # task list --state waiting returns compact view with state, version, state_note
        list_w = dispatch_cli_command(self.home, self.parser.parse_args(["task", "list", "--lead", "alpha", "--state", "waiting"]))
        self.assertEqual(len(list_w["tasks"]), 1)
        self.assertEqual(list_w["tasks"][0]["state"], "waiting")
        self.assertEqual(list_w["tasks"][0]["version"], 2)
        self.assertEqual(list_w["tasks"][0]["state_note"], "等待上游接口文档")

        # CLI decision create with --task-id & decision list compact view includes task_id + version
        d_res = dispatch_cli_command(self.home, self.parser.parse_args([
            "decision", "create", "--lead", "alpha", "--task-id", tid,
            "--title", "确认 CLI 绑定拍板输出", "--body", BODY_OK,
            "--opt", "A*: 采用统一视图", "--opt", "B: 保持旧结构",
        ]))
        self.assertEqual(d_res["action"], "created")
        self.assertEqual(d_res["task_id"], tid)
        self.assertEqual(d_res["task"]["state"], "needs_you")

        d_list = dispatch_cli_command(self.home, self.parser.parse_args(["decision", "list", "--lead", "alpha"]))
        self.assertEqual(d_list["decisions"][0]["task_id"], tid)
        self.assertEqual(d_list["decisions"][0]["version"], 1)

        # CLI decision resolve --expected-version 1 -> resolves + resumes task -> working
        r_res = dispatch_cli_command(self.home, self.parser.parse_args([
            "decision", "resolve", "--lead", "alpha", "--decision-id", d_res["decision_id"],
            "--option", "A", "--expected-version", "1",
        ]))
        self.assertTrue(r_res["ok"])
        self.assertFalse(r_res["alreadyResolved"])
        self.assertEqual(r_res["task"]["state"], "working")

        # CLI task complete + reopen
        c_res = dispatch_cli_command(self.home, self.parser.parse_args([
            "task", "complete", "--task-id", tid, "--status", "done", "--force",
        ]))
        self.assertEqual(c_res["task"]["state"], "done")
        re_res = dispatch_cli_command(self.home, self.parser.parse_args([
            "task", "update", "--task-id", tid, "--state", "working", "--reopen",
        ]))
        self.assertEqual(re_res["task"]["state"], "working")

        # MCP end-to-end with new parameters
        srv = DevLeadMCPServer(home=self.home, prefer_uds=False)
        m_cap = srv.call_tool("devlead_task_capture", {"lead": "alpha", "title": "MCP 强绑定验证", "state": "planned"})
        m_tid = m_cap["task"]["id"]
        self.assertEqual(m_cap["task"]["state"], "planned")

        m_upd = srv.call_tool("devlead_task_update", {"task_id": m_tid, "state": "working", "expected_version": 1})
        self.assertEqual(m_upd["task"]["version"], 2)

        # Stale version via MCP raises STATE_CONFLICT
        with self.assertRaises(KernelError) as mcp_conf:
            srv.call_tool("devlead_task_update", {"task_id": m_tid, "title": "过期写", "expected_version": 1})
        self.assertEqual(mcp_conf.exception.error_code, ERROR_STATE_CONFLICT)

        m_open = srv.call_tool(
            "devlead_decision_open",
            {
                "lead": "alpha", "task_id": m_tid, "title": "验证任务 t-018c6b842f MCP 绑定",
                "body": BODY_OK, "options": OPTS_OK,
            },
        )
        self.assertEqual(m_open["action"], "created")
        self.assertEqual(m_open["task_id"], m_tid)
        self.assertEqual(len(m_open["lintWarnings"]), 1)
        self.assertEqual(m_open["lint_warnings"], m_open["lintWarnings"])
        self.assertEqual(m_open["task"]["state"], "needs_you")

        # MCP complete while pending -> DECISION_REQUIRED
        with self.assertRaises(KernelError) as mcp_req:
            srv.call_tool("devlead_task_complete", {"task_id": m_tid, "status": "done", "force": True})
        self.assertEqual(mcp_req.exception.error_code, ERROR_DECISION_REQUIRED)

        # MCP resolve + idempotent replay
        m_res1 = srv.call_tool("devlead_decision_resolve", {"lead": "alpha", "decision_id": m_open["decision_id"], "option": "A", "expected_version": 1})
        self.assertFalse(m_res1["alreadyResolved"])
        self.assertEqual(m_res1["task"]["state"], "working")

        m_res2 = srv.call_tool("devlead_decision_resolve", {"lead": "alpha", "decision_id": m_open["decision_id"], "option": "A"})
        self.assertTrue(m_res2["alreadyResolved"])

    def test_review_regressions_terminal_undo_cancel_resume_freeform_idempotency_and_update_guard(self) -> None:
        # 1) [P1] undo_bound_decision MUST NOT resurrect an externally canceled (or done) terminal task
        t1 = create_task(self.conn, self.home, "alpha", "外部取消后禁止撤回复活", state="working")
        d1 = open_bound_decision(self.conn, self.home, "alpha", "确认外部取消防复活", task_id=t1["id"], body=BODY_OK, options=OPTS_OK)["decision"]
        t0 = 1_766_900_000_000
        sub1 = submit_and_resolve_decision(
            self.conn, self.home, d1["id"], option_id="A", request_id="req-p1-cancel",
            expected_version=1, undo_window_ms=5000, resolve=True, now_ms_val=t0,
        )
        canceled = complete_task(self.conn, self.home, t1["id"], status="canceled", state_note="老板叫停")
        assert canceled is not None and canceled["completed_at_ms"] is not None
        with self.assertRaises(KernelError) as undo_cancel:
            undo_bound_decision(self.conn, self.home, delivery_id=sub1["delivery"]["delivery_id"], now_ms_val=t0 + 1000)
        self.assertEqual(undo_cancel.exception.error_code, ERROR_STATE_CONFLICT)
        t1_after = get_task(self.conn, t1["id"])
        assert t1_after is not None
        self.assertEqual(t1_after["state"], "canceled")
        self.assertEqual(t1_after["completed_at_ms"], canceled["completed_at_ms"])
        self.assertEqual(get_decision(self.conn, d1["id"])["status"], "resolved")

        # 1b) Also verify externally done task refuses undo with ERROR_STATE_CONFLICT
        t1b = create_task(self.conn, self.home, "alpha", "外部完成后禁止撤回复活", state="working")
        d1b = open_bound_decision(self.conn, self.home, "alpha", "确认外部完成防复活", task_id=t1b["id"], body=BODY_OK, options=OPTS_OK)["decision"]
        sub1b = submit_and_resolve_decision(
            self.conn, self.home, d1b["id"], option_id="A", request_id="req-p1-done",
            expected_version=1, undo_window_ms=5000, resolve=True, now_ms_val=t0,
        )
        complete_task(self.conn, self.home, t1b["id"], status="done", force=True)
        with self.assertRaises(KernelError) as undo_done:
            undo_bound_decision(self.conn, self.home, delivery_id=sub1b["delivery"]["delivery_id"], now_ms_val=t0 + 1000)
        self.assertEqual(undo_done.exception.error_code, ERROR_STATE_CONFLICT)

        # 2) [P2] resolve_bound_decision(..., status='cancelled'/'canceled') MUST push bound task needs_you -> working
        t2 = create_task(self.conn, self.home, "alpha", "取消拍板不锁死任务", state="working")
        d2 = open_bound_decision(self.conn, self.home, "alpha", "确认取消拍板后释放任务", task_id=t2["id"], body=BODY_OK, options=OPTS_OK)["decision"]
        self.assertEqual(get_task(self.conn, t2["id"])["state"], "needs_you")
        ver_before = get_task(self.conn, t2["id"])["version"]
        res_cancel = resolve_bound_decision(self.conn, self.home, d2["id"], status="cancelled", note="无需再问")
        assert res_cancel is not None
        self.assertEqual(res_cancel["decision"]["status"], "cancelled")
        self.assertEqual(res_cancel["task"]["state"], "working")
        self.assertEqual(res_cancel["task"]["version"], ver_before + 1)

        # 3) [P2] Freeform resolved (resolved_option='') rejects conflicting non-empty option or conflicting note
        d3 = open_bound_decision(self.conn, self.home, "alpha", "请指定发布时间窗口", body=BODY_OK, allow_freeform=True)["decision"]
        resolve_bound_decision(self.conn, self.home, d3["id"], selected_option="", note="明早10点发版")
        # Omitting option & note stays idempotent
        idem = resolve_bound_decision(self.conn, self.home, d3["id"])
        assert idem is not None and idem["alreadyResolved"] is True
        # Passing non-empty option="B" when resolved_option="" MUST raise DECISION_CONFLICT
        with self.assertRaises(KernelError) as free_conf:
            resolve_bound_decision(self.conn, self.home, d3["id"], selected_option="B")
        self.assertEqual(free_conf.exception.error_code, ERROR_DECISION_CONFLICT)
        # Passing conflicting note when resolved_option="" MUST raise DECISION_CONFLICT
        with self.assertRaises(KernelError) as note_conf:
            resolve_bound_decision(self.conn, self.home, d3["id"], note="改期下周")
        self.assertEqual(note_conf.exception.error_code, ERROR_DECISION_CONFLICT)

        # 4) [P3] Missing instance in open_bound_decision raises ERROR_NOT_FOUND uniformly (local & UDS/CLI)
        with self.assertRaises(KernelError) as no_inst:
            open_bound_decision(self.conn, self.home, "ghost-lead", "不存在实例错误码统一", body=BODY_OK, options=OPTS_OK)
        self.assertEqual(no_inst.exception.error_code, ERROR_NOT_FOUND)

        # 5) [P3] update_decision forbids status bypass and enforces lint_decision + version bump
        t5 = create_task(self.conn, self.home, "alpha", "防止 update_decision 绕过门禁", state="working")
        d5 = open_bound_decision(self.conn, self.home, "alpha", "正常拍板标题校验", task_id=t5["id"], body=BODY_OK, options=OPTS_OK)["decision"]
        with self.assertRaises(KernelError) as bad_st:
            update_decision(self.conn, self.home, d5["id"], status="resolved")
        self.assertEqual(bad_st.exception.error_code, ERROR_INVALID_STATE_TRANSITION)
        with self.assertRaises(KernelError) as bad_lint:
            update_decision(self.conn, self.home, d5["id"], title="TBD", body="", options=[])
        self.assertEqual(bad_lint.exception.error_code, ERROR_INVALID_ARGS)
        edited = update_decision(self.conn, self.home, d5["id"], title="更新后的合规拍板标题")
        assert edited is not None
        self.assertEqual(edited["version"], d5["version"] + 1)


if __name__ == "__main__":
    unittest.main()
