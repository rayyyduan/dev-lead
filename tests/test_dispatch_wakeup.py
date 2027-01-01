"""End-to-end tests for T31: unified `dispatch`/`handoff` wake-up, MCP `devlead_task_dispatch`, and Hook `mc_passive_drain`."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from unittest import mock

import core
import plugins.harnesses.runtime_drivers  # noqa: F401 - register builtin runtime drivers
from core.errors import KernelError
from core.schema import open_db
from core.store import claim_owner, get_active_task_by_ext_ref, get_task, list_events, list_inbox, list_tasks, upsert_instance
from core.utils import now_ms
from hooks.mc_passive_drain import drain_pending_mc_deliveries
from runtime.drivers import RuntimeManager, SessionState, SubmissionReceipt
from runtime.mcp_server import DevLeadMCPServer
from runtime.message_center import (
    ERR_CYCLE_DETECTED,
    ERR_FORBIDDEN_ACTOR,
    ERR_SESSION_MISMATCH,
    ERR_UNAUTHORIZED,
)
from runtime.message_center.rpc import MessageCenterSupervisor, handle_comm_rpc
from runtime.message_center.store import get_delivery, get_invocation, list_deliveries, list_messages
from runtime.message_center.task_dispatch import (
    ERR_UDS_RPC_UNCERTAIN,
    dispatch_task_with_wakeup,
    handoff_task_with_wakeup,
)
from runtime.service import DevLeadServiceServer, send_service_request

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "runtime" / "cli.py"
HOOK_PATH = REPO_ROOT / "hooks" / "dev-lead-hook.py"


def _load_hook_module() -> Any:
    spec = importlib.util.spec_from_file_location("dev_lead_hook_t31", str(HOOK_PATH))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wait_until(pred, *, timeout_s: float = 5.0, interval_s: float = 0.03) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval_s)
    return pred()


def _register_mock_antigravity_runtime(
    rm: RuntimeManager,
    *,
    runtime_id: str,
    sessions: list[str],
    captured: list[Any],
) -> None:
    def _submit(req: Any) -> SubmissionReceipt:
        captured.append(req)
        return SubmissionReceipt(
            ok=True,
            state="accepted",
            runtime_id=runtime_id,
            host_turn_id=f"turn-{len(captured)}",
        )

    def _inspect(ref: Any) -> SessionState:
        return SessionState(session_id=ref.session_id, state="idle")

    reg = rm.registry.register(
        runtime_id=runtime_id,
        harness="antigravity",
        boot_id="boot-t31",
        window_id="win-t31",
        pid=os.getpid(),
        capabilities=("session.inject", "session.inspect", "reply.explicit"),
        transport_invoke=_submit,
        transport_inspect=_inspect,
    )
    rm.registry.update_sessions(
        reg.runtime_id,
        reg.runtime_epoch,
        [{"sessionId": sid, "projectId": "proj-t31", "state": "idle"} for sid in sessions],
    )


class TestDispatchWakeupAndPassiveDrain(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-t31-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.hook = _load_hook_module()

        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "boss", role="meta", scope="全局总管", workspace=str(self.root))
            upsert_instance(conn, self.home, "backend", role="lead", scope="后端服务", workspace=str(self.root))
            upsert_instance(conn, self.home, "frontend", role="lead", scope="前端页面", workspace=str(self.root))
            upsert_instance(conn, self.home, "cursor-lead", role="lead", scope="Cursor 端", workspace=str(self.root))
            claim_owner(conn, self.home, "boss", "sess-boss-1", harness="antigravity")
            claim_owner(conn, self.home, "backend", "sess-be-1", harness="antigravity")
            claim_owner(conn, self.home, "frontend", "sess-fe-1", harness="antigravity")
            claim_owner(conn, self.home, "cursor-lead", "sess-cur-1", harness="cursor")
        finally:
            conn.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _start_uds_service(self) -> tuple[DevLeadServiceServer, threading.Thread, Path]:
        sock_path = self.home / "dev-lead.sock"
        server = DevLeadServiceServer(
            self.home,
            socket_path=sock_path,
            enable_comm_transports=False,
            enable_wecom_http=False,
        )
        # Keep dispatch_on_write=True for fast deterministic UDS wake assertions in tests.
        server.comm_supervisor.center.dispatch_on_write = True
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.assertTrue(_wait_until(lambda: sock_path.exists(), timeout_s=3.0))
        return server, thread, sock_path

    def _run_cli(self, *args: str, env_extra: dict[str, str] | None = None, expect_ok: bool = True) -> dict[str, Any]:
        env = dict(os.environ)
        for k in ("DEV_LEAD_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "CURSOR_SESSION_ID", "DEV_LEAD_ACTOR_TYPE", "DEV_LEAD_LEAD", "DEV_LEAD_TRUSTED_LEAD"):
            env.pop(k, None)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        if expect_ok:
            self.assertEqual(proc.returncode, 0, f"CLI failed: stdout={proc.stdout} stderr={proc.stderr}")
            return json.loads(proc.stdout)
        self.assertNotEqual(proc.returncode, 0)
        return json.loads(proc.stderr)

    # ------------------------------------------------------------------
    # 1. dispatch建单 + ext_ref防撞单 + 经 UDS/MessageCenter 立即唤醒且不双写 inbox
    # ------------------------------------------------------------------
    def test_1_dispatch_creates_task_anti_collision_and_wakes_via_uds_without_inbox(self) -> None:
        server, thread, sock_path = self._start_uds_service()
        captured: list[Any] = []
        _register_mock_antigravity_runtime(
            server.comm_supervisor.runtime_manager,
            runtime_id="rt-ag-1",
            sessions=["sess-be-1", "sess-fe-1"],
            captured=captured,
        )
        try:
            res = self._run_cli(
                "dispatch",
                "--from", "boss",
                "--to", "backend",
                "--title", "修复支付超时",
                "--body", "优先排查连接池锁竞争",
                "--ext-ref", "https://github.com/acme/pay/issues/101",
                "--code", "T101",
                "--type", "code",
                "--depends-on", "T99,T100",
                "--socket", str(sock_path),
                env_extra={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["collision"])
            self.assertFalse(res["deduped"])
            self.assertEqual(res["deliveryState"], "accepted")
            self.assertTrue(res["wokeTarget"])
            self.assertTrue(res["messageId"])
            self.assertTrue(res["requestId"])
            self.assertEqual(res["task_code"], "T101")
            self.assertEqual(res["task_type"], "code")

            # Mock runtime received `task.dispatch` immediately with task/ext_ref/body + replyToken!
            self.assertEqual(len(captured), 1)
            inv_req = captured[0]
            self.assertEqual(inv_req.lead_name, "backend")
            self.assertIn("修复支付超时", inv_req.prompt)
            self.assertIn("优先排查连接池锁竞争", inv_req.prompt)
            self.assertIn("github:acme/pay#101", inv_req.prompt)
            disp_footer = json.loads(inv_req.prompt.splitlines()[-1])
            self.assertEqual(disp_footer["chat_id"], "lead_boss")
            self.assertNotIn("lead", disp_footer)
            self.assertIsInstance(disp_footer["message_id"], int)
            self.assertEqual(len(disp_footer["reply_token"]), 8)

            # Verify tasks + state.md + events written AND legacy inbox NOT double-written!
            conn = open_db(self.home)
            try:
                task = get_task(conn, res["task_id"])
                self.assertIsNotNone(task)
                assert task is not None
                self.assertEqual(task["lead_name"], "backend")
                self.assertEqual(task["code"], "T101")
                self.assertEqual(task["task_type"], "code")
                self.assertEqual(task["depends_on"], ["T99", "T100"])
                self.assertEqual(list_inbox(conn, "backend", unread_only=False), [])
                events = [e["type"] for e in list_events(conn, "backend", limit=10)]
                self.assertIn("meta_dispatched", events)
                msgs = list_messages(conn, target_endpoint="lead:backend", limit=5)
                self.assertEqual(len(msgs), 1)
                self.assertEqual(msgs[0].kind, "task.dispatch")
                self.assertEqual(msgs[0].task_id, res["task_id"])
            finally:
                conn.close()
            self.assertIn("修复支付超时", (self.home / "backend" / "state.md").read_text(encoding="utf-8"))

            # Anti-collision: dispatching same ext_ref to `frontend` returns collision=True and NEVER wakes!
            col = self._run_cli(
                "dispatch",
                "--from", "boss",
                "--to", "frontend",
                "--title", "重复派单测试",
                "--ext-ref", "github:acme/pay#101",
                "--socket", str(sock_path),
                env_extra={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
            )
            self.assertFalse(col["ok"])
            self.assertTrue(col["collision"])
            self.assertFalse(col["wokeTarget"])
            self.assertEqual(col["owner_lead"], "backend")
            self.assertEqual(len(captured), 1, "Collision must NOT trigger wake-up")

            # Dedupe: dispatching same ext_ref to `backend` returns deduped=True and NEVER wakes again!
            dup = self._run_cli(
                "dispatch",
                "--from", "boss",
                "--to", "backend",
                "--title", "重复派单给同一人",
                "--ext-ref", "github:acme/pay#101",
                "--socket", str(sock_path),
                env_extra={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
            )
            self.assertTrue(dup["ok"])
            self.assertTrue(dup["deduped"])
            self.assertFalse(dup["wokeTarget"])
            self.assertEqual(len(captured), 1, "Dedupe must NOT trigger duplicate wake-up")

            # Fail-Closed identity check: domain lead `frontend` trying to impersonate `--from boss` MUST fail!
            spoof = self._run_cli(
                "dispatch",
                "--from", "boss",
                "--to", "backend",
                "--title", "伪造总管派单",
                "--socket", str(sock_path),
                env_extra={"ANTIGRAVITY_CONVERSATION_ID": "sess-fe-1"},
                expect_ok=False,
            )
            self.assertFalse(spoof["ok"])
            self.assertEqual(spoof["errorCode"], ERR_FORBIDDEN_ACTOR)
            self.assertEqual(len(captured), 1)
        finally:
            server.shutdown()
            server.cleanup()
            thread.join(timeout=3.0)

    # ------------------------------------------------------------------
    # 2. handoff 转单走 MessageCenter 唤醒且不双写 inbox
    # ------------------------------------------------------------------
    def test_2_handoff_wakes_target_via_message_center_without_inbox(self) -> None:
        server, thread, sock_path = self._start_uds_service()
        captured: list[Any] = []
        _register_mock_antigravity_runtime(
            server.comm_supervisor.runtime_manager,
            runtime_id="rt-ag-ho",
            sessions=["sess-be-1", "sess-fe-1"],
            captured=captured,
        )
        try:
            # First dispatch task to `frontend`
            d = dispatch_task_with_wakeup(
                self.home, from_lead="boss", to_lead="frontend",
                title="排查鉴权重定向", ext_ref="github:acme/web#202",
                supervisor=server.comm_supervisor,
                env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
            )
            self.assertTrue(d["ok"])
            self.assertEqual(len(captured), 1)

            # Impersonation check: `backend` session cannot hand off `frontend`'s task
            with self.assertRaises(KernelError) as exc_ctx:
                handoff_task_with_wakeup(
                    self.home, ext_ref="github:acme/web#202", from_lead="frontend", to_lead="backend",
                    supervisor=server.comm_supervisor,
                    env={"ANTIGRAVITY_CONVERSATION_ID": "sess-be-1"},
                )
            self.assertEqual(exc_ctx.exception.error_code, ERR_FORBIDDEN_ACTOR)

            # Legitimate domain lead `frontend` hands off its own task to `backend` via UDS CLI
            ho = self._run_cli(
                "handoff",
                "--ext-ref", "github:acme/web#202",
                "--from", "frontend",
                "--to", "backend",
                "--note", "根因在后端网关限流",
                "--socket", str(sock_path),
                env_extra={"ANTIGRAVITY_CONVERSATION_ID": "sess-fe-1"},
            )
            self.assertTrue(ho["ok"])
            self.assertEqual(ho["from_lead"], "frontend")
            self.assertEqual(ho["to_lead"], "backend")
            self.assertEqual(ho["deliveryState"], "accepted")
            self.assertTrue(ho["wokeTarget"])
            self.assertTrue(ho["requestId"])

            # `backend` runtime received `task.handoff` immediately and legacy inbox stays empty!
            self.assertEqual(len(captured), 2)
            self.assertEqual(captured[1].lead_name, "backend")
            self.assertIn("[任务交接 github:acme/web#202]", captured[1].prompt)
            self.assertIn("根因在后端网关限流", captured[1].prompt)

            conn = open_db(self.home)
            try:
                active = get_active_task_by_ext_ref(conn, "github:acme/web#202")
                self.assertIsNotNone(active)
                assert active is not None
                self.assertEqual(active["lead_name"], "backend")
                self.assertEqual(list_inbox(conn, "backend", unread_only=False), [])
                msgs = list_messages(conn, target_endpoint="lead:backend", limit=5)
                self.assertEqual(msgs[0].kind, "task.handoff")
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.cleanup()
            thread.join(timeout=3.0)

    # ------------------------------------------------------------------
    # 3. 常驻服务离线 -> mc_deliveries(queued) -> Hook mc_passive_drain 原子消费 & CAS 幂等
    # ------------------------------------------------------------------
    def test_3_offline_dispatch_queued_and_hook_passive_drain_cas_idempotent(self) -> None:
        # No UDS server running -> dispatch gracefully degrades to local durable queue (`state='queued'`).
        res = self._run_cli(
            "dispatch",
            "--from", "boss",
            "--to", "backend",
            "--title", "离线派单测试",
            "--body", "检查离线队列与 Hook 原子拾取",
            "--ext-ref", "github:acme/api#303",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["deliveryState"], "queued")
        self.assertFalse(res["wokeTarget"])
        self.assertEqual(res["wakeMode"], "offline_queued")
        del_id = res["deliveryId"]
        req_id = res["requestId"]

        conn = open_db(self.home)
        try:
            d0 = get_delivery(conn, del_id)
            self.assertIsNotNone(d0)
            assert d0 is not None
            self.assertEqual(d0.state, "queued")
            self.assertEqual(list_inbox(conn, "backend", unread_only=False), [])
        finally:
            conn.close()

        # Target triggers Hook PreInvocation -> mc_passive_drain atomically claims & injects prompt with requestId + replyToken!
        tr_be = self.root / "art-be" / "t.jsonl"
        tr_be.parent.mkdir(parents=True, exist_ok=True)
        tr_be.write_text(json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "继续干活"}) + "\n", encoding="utf-8")
        out1 = self.hook.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "sess-be-1",
                "artifactDirectoryPath": str(self.root / "art-be"),
                "transcriptPath": str(tr_be),
                "lastUserInput": "继续干活",
                "cwd": str(self.root),
            },
            home=self.home,
        )
        injected1 = "\n".join(s["systemMessage"]["systemMessage"] for s in out1.get("injectSteps", []))
        self.assertIn("[dev-lead 通信中心消息", injected1)
        self.assertIn("离线派单测试", injected1)
        footer_lines = [json.loads(ln) for ln in injected1.splitlines() if ln.startswith('{"chat_id":"lead_')]
        self.assertEqual(len(footer_lines), 1, f"Expected JSON footer in Hook prompt, got:\n{injected1}")
        self.assertIsInstance(footer_lines[0]["message_id"], int)
        reply_token = str(footer_lines[0].get("reply_token") or "")
        self.assertEqual(len(reply_token), 8)

        # Verify delivery transitioned atomically to `accepted` and second Hook trigger does NOT replay!
        conn = open_db(self.home)
        try:
            d1 = get_delivery(conn, del_id)
            assert d1 is not None
            self.assertEqual(d1.state, "accepted")
            # Direct second drain returns empty (CAS idempotent)
            self.assertEqual(drain_pending_mc_deliveries(conn, self.home, "backend", session_id="sess-be-1", harness="antigravity"), [])
        finally:
            conn.close()

        with tr_be.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "下一句"}) + "\n")
        out2 = self.hook.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "sess-be-1",
                "artifactDirectoryPath": str(self.root / "art-be"),
                "transcriptPath": str(tr_be),
                "lastUserInput": "下一句",
                "cwd": str(self.root),
            },
            home=self.home,
        )
        injected2 = "\n".join(s["systemMessage"]["systemMessage"] for s in out2.get("injectSteps", []))
        self.assertNotIn("离线派单测试", injected2)

        # Target can formally reply using the Hook-issued `replyToken`!
        reply_res = self._run_cli(
            "comm", "reply",
            "--request-id", req_id,
            "--reply-token", reply_token,
            "--text", "离线派单已核收并完成",
        )
        self.assertTrue(reply_res["ok"])
        conn = open_db(self.home)
        try:
            d_done = get_delivery(conn, del_id)
            assert d_done is not None
            self.assertEqual(d_done.state, "completed")
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 4. Cursor / PASSIVE_RECEIVE_ONLY 目标同时接收 comm send + dispatch 并在 Hook 拾取与回复
    # ------------------------------------------------------------------
    def test_4_cursor_passive_target_receives_comm_send_and_dispatch_with_valid_reply_tokens(self) -> None:
        sup = MessageCenterSupervisor(
            self.home,
            enable_transports=False,
            enable_http_bridge=False,
            dispatch_on_write=True,
        )
        # 1) `comm send` to Cursor lead -> CursorHookDriver marks `queued` + `PASSIVE_RECEIVE_ONLY`
        from runtime.message_center.models import ActorContext, SendRequest

        meta_actor = ActorContext(
            actor_type="lead_session", authenticated=True, lead_name="boss",
            harness="antigravity", session_id="sess-boss-1",
        )
        sent = sup.center.send(
            meta_actor,
            SendRequest(to_lead="cursor-lead", kind="lead.consult", text="Cursor 端咨询一下接口字段"),
        )
        self.assertEqual(sent.state, "queued")
        self.assertEqual(sent.reason, "PASSIVE_RECEIVE_ONLY")

        # 2) `dispatch` to the same Cursor lead -> also `queued` + `PASSIVE_RECEIVE_ONLY`
        disp = dispatch_task_with_wakeup(
            self.home,
            from_lead="boss",
            to_lead="cursor-lead",
            title="Cursor 端修复样式错位",
            body="补齐响应式断点单测",
            ext_ref="github:acme/ui#404",
            supervisor=sup,
            env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
        )
        self.assertTrue(disp["ok"])
        self.assertEqual(disp["deliveryState"], "queued")
        self.assertEqual(disp["wakeReason"], "PASSIVE_RECEIVE_ONLY")
        self.assertFalse(disp["wokeTarget"])

        # 3) Cursor fires `beforeSubmitPrompt` Hook -> BOTH messages picked up with valid requestId + replyToken!
        hook_out = self.hook.process_hook_payload(
            {
                "hook_event_name": "beforeSubmitPrompt",
                "conversation_id": "sess-cur-1",
                "prompt": "开始工作",
                "workspace_roots": [str(self.root)],
            },
            home=self.home,
            harness="cursor",
        )
        ctx_text = str(hook_out.get("additional_context") or "")
        self.assertIn("Cursor 端咨询一下接口字段", ctx_text)
        self.assertIn("Cursor 端修复样式错位", ctx_text)

        # Extract both distinct 8-char reply_tokens from single-line JSON footers and verify BOTH succeed!
        footers = [json.loads(ln) for ln in ctx_text.splitlines() if ln.startswith('{"chat_id":"lead_')]
        self.assertEqual(len(footers), 2, f"Expected 2 JSON footers in ctx_text:\n{ctx_text}")
        self.assertNotEqual(footers[0]["reply_token"], footers[1]["reply_token"])
        tok_sent = str(footers[0]["reply_token"])
        tok_disp = str(footers[1]["reply_token"])
        self.assertEqual(len(tok_sent), 8)
        self.assertEqual(len(tok_disp), 8)

        cursor_mcp = DevLeadMCPServer(
            self.home,
            prefer_uds=False,
            actor_env={"CURSOR_SESSION_ID": "sess-cur-1"},
        )
        r1 = cursor_mcp.call_tool(
            "devlead_message_reply",
            {"request_id": sent.correlation_id, "reply_token": tok_sent, "text": "字段已确认"},
        )
        r2 = cursor_mcp.call_tool(
            "devlead_message_reply",
            {"request_id": disp["requestId"], "reply_token": tok_disp, "text": "样式修复已开工"},
        )
        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])

        # Verify subsequent Hook turn does NOT re-inject either message
        hook_out2 = self.hook.process_hook_payload(
            {
                "hook_event_name": "beforeSubmitPrompt",
                "conversation_id": "sess-cur-1",
                "prompt": "第二句",
                "workspace_roots": [str(self.root)],
            },
            home=self.home,
            harness="cursor",
        )
        self.assertNotIn("Cursor 端修复样式错位", str(hook_out2.get("additional_context") or ""))

    # ------------------------------------------------------------------
    # 5. MCP `devlead_task_dispatch` 端到端调用（UDS 唤醒 + 参数完整性 + 身份防伪造）
    # ------------------------------------------------------------------
    def test_5_mcp_devlead_task_dispatch_end_to_end(self) -> None:
        server, thread, sock_path = self._start_uds_service()
        captured: list[Any] = []
        _register_mock_antigravity_runtime(
            server.comm_supervisor.runtime_manager,
            runtime_id="rt-ag-mcp",
            sessions=["sess-be-1"],
            captured=captured,
        )
        try:
            mcp = DevLeadMCPServer(
                self.home,
                socket_path=sock_path,
                prefer_uds=True,
                actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
            )
            # Tool appears in `tools/list`
            tools_list = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert tools_list is not None
            tool_names = [t["name"] for t in tools_list["result"]["tools"]]
            self.assertIn("devlead_task_dispatch", tool_names)

            # Call via JSON-RPC `tools/call`
            call_resp = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "devlead_task_dispatch",
                        "arguments": {
                            "from_lead": "boss",
                            "to_lead": "backend",
                            "title": "MCP 派单验收",
                            "body": "核查 MCP 派单参数透传与唤醒",
                            "ext_ref": "github:acme/core#505",
                            "depends_on": ["T10"],
                            "code": "T505",
                            "task_type": "code",
                        },
                    },
                }
            )
            assert call_resp is not None
            self.assertFalse(call_resp["result"]["isError"])
            payload = call_resp["result"]["structuredContent"]
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["wokeTarget"])
            self.assertEqual(payload["deliveryState"], "accepted")
            self.assertEqual(payload["task_code"], "T505")
            self.assertEqual(payload["task_type"], "code")
            self.assertEqual(len(captured), 1)
            self.assertIn("MCP 派单验收", captured[0].prompt)

            # Impersonation via MCP fails closed!
            bad_mcp = DevLeadMCPServer(
                self.home,
                socket_path=sock_path,
                prefer_uds=True,
                actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-fe-1"},
            )
            with self.assertRaises(KernelError) as bad_ctx:
                bad_mcp.call_tool(
                    "devlead_task_dispatch",
                    {"from_lead": "boss", "to_lead": "backend", "title": "伪造派单"},
                )
            self.assertEqual(bad_ctx.exception.error_code, ERR_FORBIDDEN_ACTOR)

            # Unbound session env fails closed!
            rogue_mcp = DevLeadMCPServer(
                self.home,
                socket_path=sock_path,
                prefer_uds=True,
                actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-unknown-999"},
            )
            with self.assertRaises(KernelError) as rogue_ctx:
                rogue_mcp.call_tool(
                    "devlead_task_dispatch",
                    {"to_lead": "backend", "title": "未绑定会话派单"},
                )
            self.assertEqual(rogue_ctx.exception.error_code, ERR_SESSION_MISMATCH)
        finally:
            server.shutdown()
            server.cleanup()
            thread.join(timeout=3.0)

    # ------------------------------------------------------------------
    # 6. UDS `service.py` `_op_cli` 与本地 CLI 行为完全一致
    # ------------------------------------------------------------------
    def test_6_service_op_cli_matches_local_cli_for_dispatch_and_handoff(self) -> None:
        server, thread, sock_path = self._start_uds_service()
        captured: list[Any] = []
        _register_mock_antigravity_runtime(
            server.comm_supervisor.runtime_manager,
            runtime_id="rt-ag-opcli",
            sessions=["sess-be-1", "sess-fe-1"],
            captured=captured,
        )
        try:
            # 1) `_op_cli` `dispatch` directly wakes target through live `comm_supervisor` and does NOT write legacy `inbox`
            resp_disp = send_service_request(
                self.home,
                {
                    "op": "cli",
                    "args": [
                        "dispatch", "--from", "boss", "--to", "frontend",
                        "--title", "通过 _op_cli 派单", "--ext-ref", "github:acme/app#606",
                        "--code", "T606",
                    ],
                    "env": {"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
                },
                socket_path=sock_path,
            )
            self.assertTrue(resp_disp["ok"], resp_disp)
            r_disp = resp_disp["result"]
            self.assertEqual(r_disp["deliveryState"], "accepted")
            self.assertTrue(r_disp["wokeTarget"])
            self.assertEqual(r_disp["task_code"], "T606")
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0].lead_name, "frontend")

            # 2) `_op_cli` `handoff` transfers ownership and wakes `backend`
            resp_ho = send_service_request(
                self.home,
                {
                    "op": "cli",
                    "args": [
                        "handoff", "--ext-ref", "github:acme/app#606",
                        "--from", "frontend", "--to", "backend", "--note", "op_cli 移交",
                    ],
                    "env": {"ANTIGRAVITY_CONVERSATION_ID": "sess-fe-1"},
                },
                socket_path=sock_path,
            )
            self.assertTrue(resp_ho["ok"], resp_ho)
            r_ho = resp_ho["result"]
            self.assertEqual(r_ho["deliveryState"], "accepted")
            self.assertTrue(r_ho["wokeTarget"])
            self.assertEqual(len(captured), 2)
            self.assertEqual(captured[1].lead_name, "backend")

            # 3) `_op_cli` with `--no-wake` stays queued locally without waking
            resp_nw = send_service_request(
                self.home,
                {
                    "op": "cli",
                    "args": [
                        "dispatch", "--from", "boss", "--to", "backend",
                        "--title", "离线模式测试", "--no-wake",
                    ],
                    "env": {"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
                },
                socket_path=sock_path,
            )
            self.assertTrue(resp_nw["ok"], resp_nw)
            self.assertEqual(resp_nw["result"]["deliveryState"], "queued")
            self.assertEqual(resp_nw["result"]["wakeMode"], "no_wake")
            self.assertFalse(resp_nw["result"]["wokeTarget"])
            self.assertEqual(len(captured), 2)

            conn = open_db(self.home)
            try:
                self.assertEqual(list_inbox(conn, "frontend", unread_only=False), [])
                self.assertEqual(list_inbox(conn, "backend", unread_only=False), [])
                be_dels = list_deliveries(conn, target_endpoint="lead:backend", limit=10)
                self.assertEqual(len(be_dels), 2)
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.cleanup()
            thread.join(timeout=3.0)

    # ------------------------------------------------------------------
    # 7. 异步常驻泵唤醒 + 并发 Hook CAS 防重入 + 与旧 inbox 干净共存
    # ------------------------------------------------------------------
    def test_7_async_service_pump_concurrent_cas_and_legacy_inbox_coexistence(self) -> None:
        # Part A: Resident async pump (`dispatch_on_write=False`, production mode) wakes target asynchronously!
        sock_path = self.home / "dev-lead.sock"
        server = DevLeadServiceServer(
            self.home,
            socket_path=sock_path,
            enable_comm_transports=False,
            enable_wecom_http=False,
        )
        server.comm_supervisor.center.dispatch_on_write = False
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        captured: list[Any] = []
        try:
            self.assertTrue(_wait_until(lambda: sock_path.exists(), timeout_s=3.0))
            _register_mock_antigravity_runtime(
                server.comm_supervisor.runtime_manager,
                runtime_id="rt-ag-async",
                sessions=["sess-be-1"],
                captured=captured,
            )
            res = self._run_cli(
                "dispatch",
                "--from", "boss",
                "--to", "backend",
                "--title", "异步泵唤醒验收",
                "--socket", str(sock_path),
                env_extra={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["wakeMode"], "service_async")
            self.assertTrue(_wait_until(lambda: len(captured) == 1, timeout_s=4.0))
            self.assertIn("异步泵唤醒验收", captured[0].prompt)
            conn = open_db(self.home)
            try:
                self.assertTrue(
                    _wait_until(
                        lambda: (d := get_delivery(conn, res["deliveryId"])) is not None and d.state == "accepted",
                        timeout_s=3.0,
                    )
                )
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.cleanup()
            thread.join(timeout=3.0)

        # Part B: Concurrent Hook CAS race claims a queued delivery EXACTLY ONCE.
        d_race = self._run_cli(
            "dispatch",
            "--from", "boss",
            "--to", "frontend",
            "--title", "并发 CAS 竞争测试",
            "--no-wake",
        )
        self.assertTrue(d_race["ok"])
        barrier = threading.Barrier(4)
        winners: list[int] = []
        lock = threading.Lock()

        def _worker(idx: int) -> None:
            c = open_db(self.home)
            try:
                barrier.wait(timeout=3.0)
                items = drain_pending_mc_deliveries(c, self.home, "frontend", session_id=f"sess-fe-race-{idx}", harness="cursor")
                with lock:
                    winners.append(len(items))
            finally:
                c.close()

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        self.assertEqual(sum(winners), 1, f"Expected exact-once CAS claim across 4 concurrent hooks, got {winners}")

        # Part C: Coexistence with legacy `inbox` (e.g. from `intake`) without duplicate dispatch.
        self._run_cli("intake", "--ext-ref", "github:acme/co#707", "--title", "旧通道入单", "--target-lead", "frontend")
        self._run_cli("dispatch", "--from", "boss", "--to", "frontend", "--title", "消息中心派单", "--no-wake")
        tr_fe = self.root / "art-fe" / "t.jsonl"
        tr_fe.parent.mkdir(parents=True, exist_ok=True)
        tr_fe.write_text(json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "看下待办"}) + "\n", encoding="utf-8")
        out = self.hook.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "sess-fe-1",
                "artifactDirectoryPath": str(self.root / "art-fe"),
                "transcriptPath": str(tr_fe),
                "lastUserInput": "看下待办",
                "cwd": str(self.root),
            },
            home=self.home,
        )
        merged = "\n".join(s["systemMessage"]["systemMessage"] for s in out.get("injectSteps", []))
        self.assertIn("旧通道入单", merged)
        self.assertIn("消息中心派单", merged)
        self.assertEqual(merged.count("消息中心派单"), 1)

    # ------------------------------------------------------------------
    # 8. [P0 + P2-1 回归] 被动拾取后 reconcile_stale() 不误杀、replyToken 持续有效、因果链 rootId 延续
    # ------------------------------------------------------------------
    def test_8_passive_drain_survives_reconcile_stale_and_preserves_causal_root_id(self) -> None:
        sup = MessageCenterSupervisor(
            self.home,
            enable_transports=False,
            enable_http_bridge=False,
            dispatch_on_write=True,
        )
        # Dispatch to `backend` while offline -> queued
        disp = dispatch_task_with_wakeup(
            self.home,
            from_lead="boss",
            to_lead="backend",
            title="被动拾取防误杀与因果链验证",
            body="验证 reconcile_stale 后仍可 reply 且下游继承 rootId",
            ext_ref="github:acme/core#808",
            wake=False,
            env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
        )
        self.assertTrue(disp["ok"])
        del_id = disp["deliveryId"]
        req_id = disp["requestId"]
        orig_root_id = disp["rootId"]

        # Passive Hook drain on `backend` (Antigravity session)
        conn = open_db(self.home)
        try:
            drained = drain_pending_mc_deliveries(
                conn, self.home, "backend", session_id="sess-be-1", harness="antigravity",
            )
            self.assertEqual(len(drained), 1)
            inv_id = drained[0]["invocationId"]
            reply_token = drained[0]["replyToken"]
            self.assertTrue(reply_token)

            inv0 = get_invocation(conn, inv_id)
            assert inv0 is not None
            self.assertEqual(inv0.harness, f"antigravity#passive:{del_id}")
            self.assertEqual(inv0.session_id, "sess-be-1")
            self.assertEqual(inv0.runtime_id, "hook.passive:antigravity")

            # Run reconcile_stale at +100ms AND +15 minutes (beyond 10-min active invocation_ttl_ms!)
            rec_100ms = sup.center.reconcile_stale(conn=conn, now_ms_val=now_ms() + 100)
            self.assertEqual(rec_100ms["reconciledFailed"], 0)
            rec_15m = sup.center.reconcile_stale(conn=conn, now_ms_val=now_ms() + 15 * 60 * 1000)
            self.assertEqual(rec_15m["reconciledFailed"], 0)

            d_after = get_delivery(conn, del_id)
            inv_after = get_invocation(conn, inv_id)
            assert d_after is not None and inv_after is not None
            self.assertEqual(d_after.state, "accepted")
            self.assertEqual(inv_after.state, "running")
        finally:
            conn.close()

        # Causal chain continuity: `backend` sends a follow-up consult WITHOUT explicit causation_id -> inherits rootId & hop=1!
        from runtime.message_center.models import ActorContext, SendRequest

        be_actor = ActorContext(
            actor_type="lead_session", authenticated=True, lead_name="backend",
            harness="antigravity", session_id="sess-be-1",
        )
        downstream = sup.center.send(
            be_actor,
            SendRequest(to_lead="frontend", kind="lead.consult", text="请配合核对接口字段"),
        )
        self.assertEqual(downstream.root_id, orig_root_id, "Causal rootId must be preserved across passive Hook drain")

        # Cycle back to `boss` in the same causal chain must be rejected with ERR_CYCLE_DETECTED!
        with self.assertRaises(KernelError) as cyc_ctx:
            sup.center.send(
                be_actor,
                SendRequest(to_lead="boss", kind="lead.consult", text="反向成环测试"),
            )
        self.assertEqual(cyc_ctx.exception.error_code, ERR_CYCLE_DETECTED)

        # Reply with the passive Hook `replyToken` MUST succeed cleanly after reconcile_stale!
        be_mcp = DevLeadMCPServer(
            self.home,
            prefer_uds=False,
            actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-be-1"},
        )
        rep = be_mcp.call_tool(
            "devlead_message_reply",
            {"request_id": req_id, "reply_token": reply_token, "text": "reconcile 后正式回复成功"},
        )
        self.assertTrue(rep["ok"])

        conn = open_db(self.home)
        try:
            d_done = get_delivery(conn, del_id)
            inv_done = get_invocation(conn, inv_id)
            assert d_done is not None and inv_done is not None
            self.assertEqual(d_done.state, "completed")
            self.assertEqual(inv_done.state, "completed")
        finally:
            conn.close()

        # Verify passive invocation DOES cleanly expire once `envelope.expires_at_ms` has passed.
        disp_exp = dispatch_task_with_wakeup(
            self.home,
            from_lead="boss",
            to_lead="frontend",
            title="过期清理验证",
            wake=False,
            env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
        )
        conn = open_db(self.home)
        try:
            dr_exp = drain_pending_mc_deliveries(
                conn, self.home, "frontend", session_id="sess-fe-1", harness="antigravity",
            )
            exp_item = next((i for i in dr_exp if i["deliveryId"] == disp_exp["deliveryId"]), None)
            self.assertIsNotNone(exp_item)
            assert exp_item is not None
            sup.center.reconcile_stale(conn=conn, now_ms_val=now_ms() + 25 * 60 * 60 * 1000)
            d_exp = get_delivery(conn, disp_exp["deliveryId"])
            inv_exp = get_invocation(conn, exp_item["invocationId"])
            assert d_exp is not None and inv_exp is not None
            self.assertEqual(d_exp.state, "expired")
            self.assertEqual(inv_exp.state, "cancelled")
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 9. [P1-1 回归] UDS 发包后 TimeoutError/BrokenPipe 绝不静默回落双建单，建连前拒绝才安全降级
    # ------------------------------------------------------------------
    def test_9_uds_post_send_timeout_never_duplicates_task_or_delivery(self) -> None:
        fake_sock = self.home / "dev-lead.sock"
        fake_sock.write_text("", encoding="utf-8")

        # 1) Simulate post-send TimeoutError (e.g. server committed, then response timed out):
        #    MUST raise ERR_UDS_RPC_UNCERTAIN and MUST NOT fall back to local write!
        with mock.patch("runtime.service.send_service_request", side_effect=TimeoutError("timed out after send")):
            with self.assertRaises(KernelError) as exc_ctx:
                dispatch_task_with_wakeup(
                    self.home,
                    from_lead="boss",
                    to_lead="backend",
                    title="UDS 超时防双写测试",
                    socket_path=fake_sock,
                    env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
                )
        self.assertEqual(exc_ctx.exception.error_code, ERR_UDS_RPC_UNCERTAIN)

        conn = open_db(self.home)
        try:
            self.assertEqual(list_tasks(conn, "backend"), [], "Post-send TimeoutError must NOT create local fallback task")
            self.assertEqual(list_deliveries(conn, target_endpoint="lead:backend", limit=10), [])
        finally:
            conn.close()

        # 2) Simulate BrokenPipeError / RuntimeError("Empty response...") -> also ERR_UDS_RPC_UNCERTAIN!
        with mock.patch("runtime.service.send_service_request", side_effect=RuntimeError("Empty response from dev-lead-service")):
            with self.assertRaises(KernelError) as eof_ctx:
                dispatch_task_with_wakeup(
                    self.home,
                    from_lead="boss",
                    to_lead="backend",
                    title="UDS EOF 防双写测试",
                    socket_path=fake_sock,
                    env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
                )
        self.assertEqual(eof_ctx.exception.error_code, ERR_UDS_RPC_UNCERTAIN)

        # 3) Simulate pre-connect ConnectionRefusedError (stale socket, daemon truly offline) -> safe local fallback!
        with mock.patch("runtime.service.send_service_request", side_effect=ConnectionRefusedError("stale socket")):
            ok_res = dispatch_task_with_wakeup(
                self.home,
                from_lead="boss",
                to_lead="backend",
                title="建连前离线安全降级测试",
                socket_path=fake_sock,
                env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
            )
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["wakeMode"], "offline_queued")
        self.assertEqual(ok_res["deliveryState"], "queued")

    # ------------------------------------------------------------------
    # 10. [P1-2 回归] 匿名 MCP 严格拒签（禁提权 admin）& 空 lead_session 在 handoff 禁提权 system
    # ------------------------------------------------------------------
    def test_10_anonymous_mcp_rejected_and_empty_lead_session_cannot_escalate_handoff(self) -> None:
        # 1) Anonymous MCP (`actor_env={}`) MUST be rejected with ERR_UNAUTHORIZED!
        anon_mcp = DevLeadMCPServer(self.home, prefer_uds=False, actor_env={})
        with self.assertRaises(KernelError) as anon_ctx:
            anon_mcp.call_tool(
                "devlead_task_dispatch",
                {"from_lead": "boss", "to_lead": "backend", "title": "匿名 MCP 提权测试"},
            )
        self.assertEqual(anon_ctx.exception.error_code, ERR_UNAUTHORIZED)

        # Verify no task or delivery leaked
        conn = open_db(self.home)
        try:
            self.assertEqual(list_tasks(conn, "backend"), [])
        finally:
            conn.close()

        # 2) Seed an active task on `frontend` for handoff escalation test
        seeded = dispatch_task_with_wakeup(
            self.home,
            from_lead="boss",
            to_lead="frontend",
            title="待移交任务",
            ext_ref="github:acme/sec#909",
            wake=False,
            env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
        )
        self.assertTrue(seeded["ok"])

        # 3) Empty `lead_session` actor on `comm_task_handoff` RPC MUST be rejected (cannot escalate to `system`)!
        sup = MessageCenterSupervisor(self.home, enable_transports=False, enable_http_bridge=False, dispatch_on_write=False)
        forged_actor = {"actor_type": "lead_session", "authenticated": True, "lead_name": "", "session_id": ""}
        with self.assertRaises(KernelError) as esc_ctx:
            handle_comm_rpc(
                sup,
                {
                    "op": "comm_task_handoff",
                    "actor": forged_actor,
                    "ext_ref": "github:acme/sec#909",
                    "from_lead": "frontend",
                    "to_lead": "backend",
                },
            )
        self.assertEqual(esc_ctx.exception.error_code, ERR_UNAUTHORIZED)

        # Also rejected on `comm_task_dispatch` RPC!
        with self.assertRaises(KernelError) as esc2_ctx:
            handle_comm_rpc(
                sup,
                {
                    "op": "comm_task_dispatch",
                    "actor": forged_actor,
                    "from_lead": "boss",
                    "to_lead": "backend",
                    "title": "空 lead_session 派单测试",
                },
            )
        self.assertEqual(esc2_ctx.exception.error_code, ERR_UNAUTHORIZED)

        # Verify task ownership stayed on `frontend`
        conn = open_db(self.home)
        try:
            active = get_active_task_by_ext_ref(conn, "github:acme/sec#909")
            assert active is not None
            self.assertEqual(active["lead_name"], "frontend")
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 11. [Round 2 P1-1 & P1-2 回归] 被动拾取不阻断后续主动唤醒 (无 SESSION_BUSY) + 零 listener 泄漏
    # ------------------------------------------------------------------
    def test_11_passive_drain_never_causes_session_busy_and_zero_listener_leak(self) -> None:
        sup = MessageCenterSupervisor(
            self.home,
            enable_transports=False,
            enable_http_bridge=False,
            dispatch_on_write=True,
        )
        # Part A (P1-1): Task #1 dispatched while `backend` is offline -> passively drained by Hook (NOT yet replied).
        d1 = dispatch_task_with_wakeup(
            self.home,
            from_lead="boss",
            to_lead="backend",
            title="离线任务 1",
            wake=False,
            env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
        )
        self.assertTrue(d1["ok"])
        conn = open_db(self.home)
        try:
            dr = drain_pending_mc_deliveries(
                conn, self.home, "backend", session_id="sess-be-1", harness="antigravity",
            )
            self.assertEqual(len(dr), 1)
            self.assertEqual(dr[0]["deliveryState"], "accepted")
        finally:
            conn.close()

        # Verify causal rootId continuity from the passive invocation still works natively!
        from runtime.message_center.models import ActorContext, SendRequest

        be_actor = ActorContext(
            actor_type="lead_session", authenticated=True, lead_name="backend",
            harness="antigravity", session_id="sess-be-1",
        )
        consult = sup.center.send(be_actor, SendRequest(to_lead="frontend", kind="lead.consult", text="衔接因果链"))
        self.assertEqual(consult.root_id, d1["rootId"])

        # Now `backend` runtime comes ONLINE & idle while passive Task #1 is still unreplied!
        # Dispatching Task #2 MUST immediately wake `backend` (`wokeTarget=True`, NEVER `SESSION_BUSY`)!
        captured: list[Any] = []
        _register_mock_antigravity_runtime(
            sup.runtime_manager,
            runtime_id="rt-ag-r2",
            sessions=["sess-be-1", "sess-fe-1"],
            captured=captured,
        )
        d2 = dispatch_task_with_wakeup(
            self.home,
            from_lead="boss",
            to_lead="backend",
            title="上线后立即主动唤醒任务 2",
            supervisor=sup,
            env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
        )
        self.assertTrue(d2["ok"])
        self.assertTrue(d2["wokeTarget"], f"Expected active wake without SESSION_BUSY, got {d2}")
        self.assertEqual(d2["deliveryState"], "accepted")
        self.assertNotEqual(d2.get("wakeReason"), "SESSION_BUSY")
        self.assertEqual(len(captured), 1)
        self.assertIn("上线后立即主动唤醒任务 2", captured[0].prompt)

        # Part B (P1-2): Repeated dispatch/handoff on resident `supervisor` MUST leak ZERO registry listeners!
        listeners_before = len(sup.runtime_manager.registry._listeners)
        for idx in range(5):
            r = dispatch_task_with_wakeup(
                self.home,
                from_lead="boss",
                to_lead="frontend",
                title=f"无泄漏派单 {idx}",
                ext_ref=f"github:acme/leak#{1000 + idx}",
                supervisor=sup,
                env={"ANTIGRAVITY_CONVERSATION_ID": "sess-boss-1"},
            )
            self.assertTrue(r["ok"])
        ho = handoff_task_with_wakeup(
            self.home,
            ext_ref="github:acme/leak#1000",
            from_lead="frontend",
            to_lead="backend",
            note="无泄漏移交",
            supervisor=sup,
            env={"ANTIGRAVITY_CONVERSATION_ID": "sess-fe-1"},
        )
        self.assertTrue(ho["ok"])
        listeners_after = len(sup.runtime_manager.registry._listeners)
        self.assertEqual(
            listeners_after,
            listeners_before,
            f"Expected 0 leaked listeners on supervisor.runtime_manager.registry, got +{listeners_after - listeners_before}",
        )


if __name__ == "__main__":
    unittest.main()
