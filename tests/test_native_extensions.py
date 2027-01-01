"""Tests for W7 native client extensions:
- Zero-dependency local MCP Server (`core/mcp_server.py` + `scripts/dev-lead-mcp.sh`)
  over real stdio (NDJSON & Content-Length framing, protocol negotiation, UDS reuse,
  10 typed tools, 2 resources)
- Unified Session PA (`core/sessions_pa.py` + `core/cli.py session`) against mock
  Antigravity Connect HTTP+JSON `ConversationService` and graceful offline degradation
- Native dedicated subagents (`plugins/dev-lead-panel/agents/devlead_{scout,reviewer}.md`)
  and non-destructive multi-client MCP & Claude agent registration/uninstallation
"""

from __future__ import annotations

import http.server
import json
import os
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from runtime.mcp_server import DevLeadMCPServer, SUPPORTED_PROTOCOL_VERSIONS, TOOLS  # noqa: E402
from runtime.service import DevLeadServiceServer  # noqa: E402
from plugins.harnesses.antigravity_sessions import (  # noqa: E402
    CONVERSATION_SERVICE_PREFIX,
    archive_done_sessions,
    handoff_session,
    list_sessions_panorama,
)

MCP_SERVER_PY = REPO_ROOT / "runtime" / "mcp_server.py"
MCP_LAUNCHER_SH = REPO_ROOT / "scripts" / "dev-lead-mcp.sh"
CLI_PY = REPO_ROOT / "runtime" / "cli.py"
INSTALL_SH = REPO_ROOT / "install.sh"
UNINSTALL_SH = REPO_ROOT / "uninstall.sh"
AGENTS_DIR = REPO_ROOT / "plugins" / "dev-lead-panel" / "agents"


def _iso_ago(minutes: float) -> str:
    dt = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _send_ndjson(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> None:
    assert proc.stdin is not None
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()


def _recv_ndjson(proc: subprocess.Popen[bytes]) -> dict[str, Any]:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    if not line:
        stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        raise AssertionError(f"MCP server closed stdout unexpectedly. stderr={stderr_out!r}")
    return json.loads(line.decode("utf-8"))


def _send_content_length(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> None:
    assert proc.stdin is not None
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    proc.stdin.write(header + body)
    proc.stdin.flush()


def _recv_content_length(proc: subprocess.Popen[bytes]) -> dict[str, Any]:
    assert proc.stdout is not None
    headers: dict[str, str] = {}
    while True:
        line = proc.stdout.readline()
        if not line:
            raise AssertionError("MCP server closed stdout while reading Content-Length headers")
        text = line.decode("ascii", errors="replace").strip()
        if not text:
            break
        k, v = text.split(":", 1)
        headers[k.strip().lower()] = v.strip()
    length = int(headers["content-length"])
    body = proc.stdout.read(length)
    return json.loads(body.decode("utf-8"))


class _MockConversationState:
    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.conversations: list[dict[str, Any]] = []
        self.created_requests: list[dict[str, Any]] = []
        self.updated_requests: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self._seq = 0

    def next_conv_id(self) -> str:
        self._seq += 1
        return f"conv-handoff-new-{self._seq:03d}"


def _start_mock_conversation_server(
    state: _MockConversationState,
) -> tuple[socketserver.ThreadingTCPServer, str, threading.Thread]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            if self.headers.get("Connect-Protocol-Version") != "1":
                self.send_error(400, "Missing Connect-Protocol-Version")
                return
            if state.expected_token and self.headers.get("x-antigravity-csrf-token") != state.expected_token:
                self.send_error(403, "Invalid CSRF token")
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            method = self.path.removeprefix(f"{CONVERSATION_SERVICE_PREFIX}/")
            state.calls.append(method)

            if method == "ListConversations":
                inc_arch = bool(body.get("includeArchived", False))
                items = [
                    c for c in state.conversations
                    if inc_arch or not bool((c.get("annotations") or {}).get("archived"))
                ]
                resp = {"conversations": items, "nextPageToken": ""}
            elif method == "CreateConversation":
                state.created_requests.append(body)
                new_id = state.next_conv_id()
                conv = {
                    "id": new_id,
                    "metadata": {
                        "createTime": _iso_ago(0),
                        "projectId": body.get("projectId", ""),
                        "tags": body.get("tags", []),
                    },
                    "annotations": {"title": body.get("title", ""), "archived": False},
                    "state": {"summary": body.get("title", ""), "runState": "RUN_STATE_IDLE", "updateTime": _iso_ago(0)},
                }
                state.conversations.append(conv)
                resp = {"conversation": conv}
            elif method == "UpdateConversation":
                state.updated_requests.append(body)
                cid = str(body.get("conversationId") or "")
                ann_patch = body.get("annotations") or {}
                found = None
                for conv in state.conversations:
                    if conv["id"] == cid:
                        conv.setdefault("annotations", {}).update(ann_patch)
                        found = conv
                        break
                if found is None:
                    self.send_error(404, f"Conversation not found: {cid}")
                    return
                resp = found
            else:
                self.send_error(404, f"Unknown method: {method}")
                return

            raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = _Server(("127.0.0.1", 0), Handler)
    host, port = srv.server_address
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, f"{host}:{port}", thread


class MCPServerSubprocessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "dev-lead-home"
        self.home.mkdir(parents=True, exist_ok=True)
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "alpha", scope="Core MCP tests", workspace=str(REPO_ROOT))
            core.claim_owner(conn, self.home, "alpha", "conv-alpha-1", harness="antigravity", cwd=str(REPO_ROOT))
        finally:
            conn.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _spawn_mcp(self, extra_env: dict[str, str] | None = None, *, use_launcher: bool = False) -> subprocess.Popen[bytes]:
        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(self.home)
        env.pop("ANTIGRAVITY_LS_ADDRESS", None)
        env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        if extra_env:
            env.update(extra_env)
        cmd = [str(MCP_LAUNCHER_SH), "--home", str(self.home)] if use_launcher else [
            sys.executable, "-u", str(MCP_SERVER_PY), "--home", str(self.home),
        ]
        return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)

    def _close_proc(self, proc: subprocess.Popen[bytes]) -> None:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 0)

    def test_full_ndjson_stdio_lifecycle_all_10_tools_and_resources(self) -> None:
        proc = self._spawn_mcp()
        try:
            # 1. initialize -> notifications/initialized -> ping
            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "test", "version": "1.0"}},
            })
            init_resp = _recv_ndjson(proc)
            self.assertEqual(init_resp["id"], 1)
            self.assertEqual(init_resp["result"]["protocolVersion"], "2025-06-18")
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "dev-lead")
            self.assertIn("tools", init_resp["result"]["capabilities"])
            self.assertIn("resources", init_resp["result"]["capabilities"])

            _send_ndjson(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            _send_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
            self.assertEqual(_recv_ndjson(proc)["result"], {})

            # 2. tools/list -> exact 18 tools with strict inputSchema
            _send_ndjson(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            tools_resp = _recv_ndjson(proc)["result"]["tools"]
            names = [t["name"] for t in tools_resp]
            expected_names = [
                "devlead_overview",
                "devlead_task_capture",
                "devlead_task_update",
                "devlead_task_complete",
                "devlead_decision_open",
                "devlead_decision_resolve",
                "devlead_run_evidence",
                "devlead_memory_search",
                "devlead_memory_add",
                "devlead_sessions",
                "devlead_message_send",
                "devlead_message_reply",
                "devlead_message_status",
                "devlead_channel_bind",
                "devlead_channel_list",
                "devlead_transcript_search",
                "devlead_transcript_read",
                "devlead_task_dispatch",
            ]
            self.assertEqual(names, expected_names)
            for t in tools_resp:
                self.assertEqual(t["inputSchema"]["type"], "object")
                self.assertIn("properties", t["inputSchema"])

            # 3. devlead_overview
            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "devlead_overview", "arguments": {"lead": "alpha"}},
            })
            ov_call = _recv_ndjson(proc)["result"]
            self.assertFalse(ov_call["isError"])
            ov_data = json.loads(ov_call["content"][0]["text"])
            self.assertTrue(ov_data["ok"])
            self.assertEqual(ov_data["totals"]["instances"], 1)
            self.assertTrue(ov_data["doctor"]["healthy"])

            # 4. devlead_task_capture (code task)
            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {
                    "name": "devlead_task_capture",
                    "arguments": {
                        "lead": "alpha", "code": "T10", "title": "Implement MCP stdio server",
                        "task_type": "code", "agent_id": "sub-1", "depends_on": ["T9"],
                        "summary_path": "reports/T10.summary.md",
                    },
                },
            })
            cap_data = json.loads(_recv_ndjson(proc)["result"]["content"][0]["text"])
            self.assertTrue(cap_data["ok"])
            task_id = cap_data["task"]["id"]
            self.assertEqual(cap_data["task"]["code"], "T10")
            self.assertEqual(cap_data["task"]["task_type"], "code")

            # 5. devlead_task_update: valid update + reject bypassing done gate
            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "devlead_task_update", "arguments": {"task_id": task_id, "agent_id": "sub-2"}},
            })
            upd_res = _recv_ndjson(proc)["result"]
            self.assertFalse(upd_res["isError"])
            self.assertEqual(json.loads(upd_res["content"][0]["text"])["task"]["agent_id"], "sub-2")

            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "devlead_task_update", "arguments": {"task_id": task_id, "status": "done"}},
            })
            bad_upd = _recv_ndjson(proc)["result"]
            self.assertTrue(bad_upd["isError"])
            self.assertEqual(json.loads(bad_upd["content"][0]["text"])["errorCode"], "INVALID_STATE_TRANSITION")

            # 6. devlead_task_complete BEFORE evidence -> EVIDENCE_MISSING
            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                "params": {"name": "devlead_task_complete", "arguments": {"task_id": task_id}},
            })
            no_ev = _recv_ndjson(proc)["result"]
            self.assertTrue(no_ev["isError"])
            self.assertEqual(json.loads(no_ev["content"][0]["text"])["errorCode"], "EVIDENCE_MISSING")

            # 7. devlead_run_evidence -> full log persisted, <=10 summary lines returned
            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                "params": {
                    "name": "devlead_run_evidence",
                    "arguments": {
                        "lead": "alpha", "task_id": task_id, "kind": "test",
                        "cwd": str(self.home),
                        "command": [sys.executable, "-c", "for i in range(25): print(f'test-line-{i}')"],
                    },
                },
            })
            ev_res = _recv_ndjson(proc)["result"]
            self.assertFalse(ev_res["isError"])
            ev_data = json.loads(ev_res["content"][0]["text"])
            self.assertEqual(ev_data["exit_code"], 0)
            self.assertEqual(ev_data["result"], "pass")
            self.assertTrue(ev_data["evidence_id"].startswith("ev-"))
            self.assertLessEqual(len(ev_data["summary_lines"]), 10)
            self.assertTrue(Path(ev_data["log_path"]).is_file())
            self.assertIn("test-line-0", Path(ev_data["log_path"]).read_text(encoding="utf-8"))

            # 8. devlead_task_complete AFTER test evidence -> passes gate with receipt
            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                "params": {"name": "devlead_task_complete", "arguments": {"task_id": task_id, "cwd": str(self.home)}},
            })
            comp_res = _recv_ndjson(proc)["result"]
            self.assertFalse(comp_res["isError"])
            comp_data = json.loads(comp_res["content"][0]["text"])
            self.assertEqual(comp_data["task"]["status"], "done")
            self.assertTrue(comp_data["receipt"]["gateSatisfied"])
            self.assertEqual(comp_data["receipt"]["verificationLevel"], "ACCEPTED")

            # 9. devlead_decision_open (auto P1 & P2) + devlead_decision_resolve
            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 11, "method": "tools/call",
                "params": {
                    "name": "devlead_decision_open",
                    "arguments": {
                        "lead": "alpha",
                        "title": "是否启用默认 MCP 注册？",
                        "body": "影响 Antigravity/Cursor/Claude 三端",
                        "options": [
                            {"key": "A", "label": "默认启用", "recommended": True, "detail": "支持 --no-mcp 跳过"},
                            {"key": "B", "label": "仅手动开启", "recommended": False, "detail": "减少默认改动"},
                        ],
                    },
                },
            })
            dec1 = json.loads(_recv_ndjson(proc)["result"]["content"][0]["text"])
            self.assertEqual(dec1["decision_id"], "P1")
            self.assertEqual(dec1["key"], "alpha::P1")
            self.assertEqual(len(dec1["decision"]["options"]), 2)

            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 12, "method": "tools/call",
                "params": {"name": "devlead_decision_open", "arguments": {"lead": "alpha", "title": "第二条决策", "body": "用于验证自动递增编号 P2 的测试背景说明", "allow_freeform": True}},
            })
            dec2 = json.loads(_recv_ndjson(proc)["result"]["content"][0]["text"])
            self.assertEqual(dec2["decision_id"], "P2")

            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 13, "method": "tools/call",
                "params": {
                    "name": "devlead_decision_resolve",
                    "arguments": {"lead": "alpha", "decision_id": "P1", "option": "A", "note": "已确认"},
                },
            })
            res_dec = json.loads(_recv_ndjson(proc)["result"]["content"][0]["text"])
            self.assertEqual(res_dec["decision"]["status"], "resolved")
            self.assertEqual(res_dec["decision"]["resolved_option"], "A")

            # 10. devlead_memory_add (+ supersede) & devlead_memory_search (<=500 tokens)
            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 14, "method": "tools/call",
                "params": {
                    "name": "devlead_memory_add",
                    "arguments": {
                        "lead": "alpha", "kind": "lesson", "title": "旧缓存规则",
                        "content": "旧版缓存超时为 60 秒", "source_ref": "reports/old.md",
                    },
                },
            })
            mem1 = json.loads(_recv_ndjson(proc)["result"]["content"][0]["text"])["memory"]

            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 15, "method": "tools/call",
                "params": {
                    "name": "devlead_memory_add",
                    "arguments": {
                        "lead": "alpha", "kind": "lesson", "title": "新版缓存规则",
                        "content": "新版缓存超时改为 300 秒并支持 FTS5 召回",
                        "source_ref": "reports/W7.md", "supersede_id": mem1["id"],
                    },
                },
            })
            mem2_data = json.loads(_recv_ndjson(proc)["result"]["content"][0]["text"])
            self.assertEqual(mem2_data["old"]["status"], "superseded")
            self.assertEqual(mem2_data["memory"]["status"], "active")

            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 16, "method": "tools/call",
                "params": {"name": "devlead_memory_search", "arguments": {"lead": "alpha", "query": "缓存超时", "budget": 500}},
            })
            search_data = json.loads(_recv_ndjson(proc)["result"]["content"][0]["text"])
            self.assertLessEqual(search_data["estimatedTokens"], 500)
            hit_ids = [m["id"] for m in search_data["items"]]
            self.assertIn(mem2_data["memory"]["id"], hit_ids)
            self.assertNotIn(mem1["id"], hit_ids)

            # 11. devlead_sessions (degraded without ANTIGRAVITY_LS_ADDRESS)
            _send_ndjson(proc, {
                "jsonrpc": "2.0", "id": 17, "method": "tools/call",
                "params": {"name": "devlead_sessions", "arguments": {"action": "list"}},
            })
            sess_data = json.loads(_recv_ndjson(proc)["result"]["content"][0]["text"])
            self.assertTrue(sess_data["ok"])
            self.assertFalse(sess_data["hostApiAvailable"])
            self.assertGreaterEqual(sess_data["total"], 1)

            # 12. resources/list, resources/templates/list, resources/read
            _send_ndjson(proc, {"jsonrpc": "2.0", "id": 18, "method": "resources/list"})
            res_list = _recv_ndjson(proc)["result"]["resources"]
            self.assertEqual([r["uri"] for r in res_list], ["devlead://overview"])

            _send_ndjson(proc, {"jsonrpc": "2.0", "id": 19, "method": "resources/templates/list"})
            tpl_list = _recv_ndjson(proc)["result"]["resourceTemplates"]
            self.assertEqual([r["uriTemplate"] for r in tpl_list], ["devlead://lead/{lead}/context"])

            _send_ndjson(proc, {"jsonrpc": "2.0", "id": 20, "method": "resources/read", "params": {"uri": "devlead://overview"}})
            ov_res_json = json.loads(_recv_ndjson(proc)["result"]["contents"][0]["text"])
            self.assertTrue(ov_res_json["ok"])
            self.assertEqual(ov_res_json["totals"]["instances"], 1)

            _send_ndjson(proc, {"jsonrpc": "2.0", "id": 21, "method": "resources/read", "params": {"uri": "devlead://lead/alpha/context"}})
            ctx_json = json.loads(_recv_ndjson(proc)["result"]["contents"][0]["text"])
            self.assertTrue(ctx_json["ok"])
            self.assertGreater(ctx_json["estimatedTokens"], 0)
            self.assertLessEqual(ctx_json["estimatedTokens"], 2500)
            self.assertIn("alpha", ctx_json["text"])
        finally:
            self._close_proc(proc)

    def test_content_length_framing_and_protocol_negotiation(self) -> None:
        proc = self._spawn_mcp()
        try:
            _send_content_length(proc, {
                "jsonrpc": "2.0", "id": 101, "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            })
            resp = _recv_content_length(proc)
            self.assertEqual(resp["result"]["protocolVersion"], "2024-11-05")

            _send_content_length(proc, {"jsonrpc": "2.0", "id": 102, "method": "ping"})
            self.assertEqual(_recv_content_length(proc)["result"], {})
        finally:
            self._close_proc(proc)

    @unittest.skipIf(os.name == "nt", "POSIX shell launcher test")
    def test_launcher_script_and_uds_reuse(self) -> None:
        sock_path = Path(tempfile.mkdtemp(prefix="dl-mcp-")) / "svc.sock"
        uds_server = DevLeadServiceServer(self.home, socket_path=sock_path)
        uds_thread = threading.Thread(target=uds_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        uds_thread.start()
        try:
            proc = self._spawn_mcp(extra_env={"DEV_LEAD_SOCKET": str(sock_path)}, use_launcher=True)
            try:
                _send_ndjson(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
                init_r = _recv_ndjson(proc)
                self.assertEqual(init_r["result"]["protocolVersion"], "2025-03-26")

                _send_ndjson(proc, {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "devlead_overview", "arguments": {"include_doctor": False}},
                })
                ov_r = _recv_ndjson(proc)
                self.assertFalse(ov_r["result"]["isError"])
                self.assertGreater(uds_server._req_count, 0)
            finally:
                self._close_proc(proc)
        finally:
            uds_server.shutdown()
            uds_thread.join(timeout=5)
            uds_server.cleanup()
            sock_path.parent.rmdir()


class SessionsPATest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "dev-lead-home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.csrf = "test-csrf-token-w7"
        self.mock_state = _MockConversationState(self.csrf)

        conn = core.open_db(self.home)
        try:
            # 1. running lead
            core.upsert_instance(conn, self.home, "lead-run", scope="Active runner")
            core.claim_owner(conn, self.home, "lead-run", "sid-running", harness="antigravity")
            core.bind_session(conn, self.home, "sid-running", "lead-run", harness="antigravity")

            # 2. waiting_decision lead
            core.upsert_instance(conn, self.home, "lead-wait", scope="Needs decision")
            core.claim_owner(conn, self.home, "lead-wait", "sid-waiting", harness="antigravity")
            core.bind_session(conn, self.home, "sid-waiting", "lead-wait", harness="antigravity")
            core.create_decision(conn, self.home, "lead-wait", "选方案 A 还是 B？", body="两套实现方案在性能与复杂度间存在权衡需确认", allow_freeform=True)

            # 3. stalled lead (active task started 90 min ago)
            core.upsert_instance(conn, self.home, "lead-stall", scope="Stalled worker")
            core.claim_owner(conn, self.home, "lead-stall", "sid-stalled", harness="antigravity")
            core.bind_session(conn, self.home, "sid-stalled", "lead-stall", harness="antigravity")
            old_ms = int(time.time() * 1000) - 90 * 60 * 1000
            core.create_task(conn, self.home, "lead-stall", "长期未推进任务", code="T99", started_at_ms=old_ms)

            # 4. archivable lead (no active tasks, no pending decisions, idle 90 min)
            core.upsert_instance(conn, self.home, "lead-done", scope="Completed work")
            core.claim_owner(conn, self.home, "lead-done", "sid-archivable", harness="antigravity")
            core.bind_session(conn, self.home, "sid-archivable", "lead-done", harness="antigravity")
        finally:
            conn.close()

        self.mock_state.conversations = [
            {
                "id": "sid-running",
                "metadata": {"createTime": _iso_ago(10), "projectId": "proj-1", "tags": ["dev-lead"]},
                "annotations": {"title": "🐱 lead-run", "archived": False},
                "state": {"summary": "Running build", "runState": "RUN_STATE_RUNNING", "updateTime": _iso_ago(1)},
            },
            {
                "id": "sid-waiting",
                "metadata": {"createTime": _iso_ago(20), "projectId": "proj-1"},
                "annotations": {"title": "🐱 lead-wait", "archived": False},
                "state": {"summary": "Waiting user", "runState": "RUN_STATE_IDLE", "updateTime": _iso_ago(5)},
            },
            {
                "id": "sid-stalled",
                "metadata": {"createTime": _iso_ago(100), "projectId": "proj-1"},
                "annotations": {"title": "🐱 lead-stall", "archived": False},
                "state": {"summary": "Stalled", "runState": "RUN_STATE_IDLE", "updateTime": _iso_ago(60)},
            },
            {
                "id": "sid-archivable",
                "metadata": {"createTime": _iso_ago(120), "projectId": "proj-1"},
                "annotations": {"title": "🐱 lead-done", "archived": False},
                "state": {"summary": "Finished", "runState": "RUN_STATE_IDLE", "updateTime": _iso_ago(90)},
            },
            {
                "id": "sid-orphan",
                "metadata": {"createTime": _iso_ago(15), "projectId": "proj-1"},
                "annotations": {"title": "Random chat", "archived": False},
                "state": {"summary": "Unbound chat", "runState": "RUN_STATE_IDLE", "updateTime": _iso_ago(3)},
            },
        ]
        self.srv, self.ls_addr, self.thread = _start_mock_conversation_server(self.mock_state)

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def _run_cli(self, argv: list[str], *, with_ls: bool = True) -> dict[str, Any]:
        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(self.home)
        if with_ls:
            env["ANTIGRAVITY_LS_ADDRESS"] = self.ls_addr
            env["ANTIGRAVITY_CSRF_TOKEN"] = self.csrf
            env["ANTIGRAVITY_PROJECT_ID"] = "proj-1"
        else:
            env.pop("ANTIGRAVITY_LS_ADDRESS", None)
            env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        proc = subprocess.run(
            [sys.executable, str(CLI_PY), "--home", str(self.home), *argv],
            env=env, capture_output=True, text=True, encoding="utf-8", check=True, timeout=15,
        )
        return json.loads(proc.stdout)

    def test_session_list_classifies_all_5_categories(self) -> None:
        res = self._run_cli(["session", "list", "--idle-minutes", "30"])
        self.assertTrue(res["ok"])
        self.assertTrue(res["hostApiAvailable"])
        by_sid = {s["sessionId"]: s["category"] for s in res["sessions"]}
        self.assertEqual(by_sid["sid-running"], "running")
        self.assertEqual(by_sid["sid-waiting"], "waiting_decision")
        self.assertEqual(by_sid["sid-stalled"], "stalled")
        self.assertEqual(by_sid["sid-archivable"], "archivable")
        self.assertEqual(by_sid["sid-orphan"], "orphan")
        for cat in ("running", "waiting_decision", "stalled", "archivable", "orphan"):
            self.assertEqual(res["counts"][cat], 1)

    def test_session_handoff_dry_run_and_apply(self) -> None:
        dry = self._run_cli(["session", "handoff", "--lead", "lead-wait", "--dry-run"])
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dryRun"])
        self.assertEqual(dry["newTitle"], "🐱 lead-wait")
        self.assertEqual(dry["oldSessionId"], "sid-waiting")
        self.assertGreater(dry["tokenEstimate"], 0)
        self.assertLessEqual(dry["tokenEstimate"], 2500)
        self.assertIn("lead-wait", dry["contextPreview"])
        self.assertEqual(len(self.mock_state.created_requests), 0)

        live = self._run_cli(["session", "handoff", "--lead", "lead-wait"])
        self.assertTrue(live["ok"])
        self.assertFalse(live["dryRun"])
        self.assertTrue(live["oldArchived"])
        self.assertEqual(live["newTitle"], "🐱 lead-wait")
        self.assertEqual(len(self.mock_state.created_requests), 1)
        self.assertEqual(self.mock_state.created_requests[0]["title"], "🐱 lead-wait")
        self.assertIn("/dev-lead lead-wait", self.mock_state.created_requests[0]["prompt"][0]["text"])
        self.assertEqual(len(self.mock_state.updated_requests), 1)
        self.assertEqual(self.mock_state.updated_requests[0]["conversationId"], "sid-waiting")
        self.assertTrue(self.mock_state.updated_requests[0]["annotations"]["archived"])

        conn = core.open_db(self.home)
        try:
            owner = core.get_owner(conn, "lead-wait")
            self.assertEqual(owner["owner_session"], live["newSessionId"])
        finally:
            conn.close()

    def test_session_archive_done_default_dry_run_and_apply(self) -> None:
        # Default must be dry_run=True and touch zero conversations
        dry = self._run_cli(["session", "archive-done", "--idle-minutes", "30"])
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dryRun"])
        self.assertEqual(dry["candidateCount"], 1)
        self.assertEqual(dry["candidates"][0]["sessionId"], "sid-archivable")
        self.assertEqual(dry["archivedCount"], 0)
        self.assertEqual(len(self.mock_state.updated_requests), 0)

        # --apply archives ONLY sid-archivable
        applied = self._run_cli(["session", "archive-done", "--idle-minutes", "30", "--apply"])
        self.assertTrue(applied["ok"])
        self.assertFalse(applied["dryRun"])
        self.assertEqual(applied["archivedCount"], 1)
        self.assertEqual(applied["archived"][0]["sessionId"], "sid-archivable")
        self.assertEqual(len(self.mock_state.updated_requests), 1)
        self.assertEqual(self.mock_state.updated_requests[0]["conversationId"], "sid-archivable")
        self.assertTrue(self.mock_state.updated_requests[0]["annotations"]["archived"])

    def test_graceful_degradation_when_ls_address_missing(self) -> None:
        res = self._run_cli(["session", "list"], with_ls=False)
        self.assertTrue(res["ok"])
        self.assertFalse(res["hostApiAvailable"])
        self.assertIn("ANTIGRAVITY_LS_ADDRESS", res["hostApiError"])
        # Still exposes SQLite-bound sessions without crashing
        sids = {s["sessionId"] for s in res["sessions"]}
        self.assertIn("sid-running", sids)
        self.assertIn("sid-waiting", sids)
        self.assertNotIn("sid-orphan", sids)


class SubagentsAndNonDestructiveInstallTest(unittest.TestCase):
    def _parse_frontmatter(self, path: Path) -> tuple[dict[str, Any], str]:
        text = path.read_text(encoding="utf-8")
        match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.DOTALL)
        self.assertIsNotNone(match, f"Missing YAML frontmatter in {path}")
        assert match is not None
        fm_raw, body = match.group(1), match.group(2)
        parsed: dict[str, Any] = {}
        current_list_key: str | None = None
        for line in fm_raw.splitlines():
            if not line.strip():
                continue
            if line.startswith("  - ") and current_list_key:
                parsed.setdefault(current_list_key, []).append(line[4:].strip())
                continue
            current_list_key = None
            k, sep, v = line.partition(":")
            self.assertTrue(sep, f"Malformed frontmatter line in {path}: {line!r}")
            key = k.strip()
            val = v.strip()
            if not val:
                parsed[key] = []
                current_list_key = key
            else:
                parsed[key] = val.strip('"')
        return parsed, body

    def test_native_subagent_definitions_frontmatter_and_protocols(self) -> None:
        scout_path = AGENTS_DIR / "devlead_scout.md"
        reviewer_path = AGENTS_DIR / "devlead_reviewer.md"
        self.assertTrue(scout_path.is_file())
        self.assertTrue(reviewer_path.is_file())

        scout_fm, scout_body = self._parse_frontmatter(scout_path)
        self.assertEqual(scout_fm["name"], "devlead_scout")
        self.assertTrue(scout_fm["description"])
        self.assertEqual(scout_fm["subagent"], "true")
        self.assertIn("view_file", scout_fm["tools"])
        self.assertIn("write_to_file", scout_fm["tools"])
        self.assertNotIn("replace_file_content", scout_fm["tools"])
        self.assertNotIn("run_command", scout_fm["tools"])
        self.assertIn("reports/<id>.md", scout_body)
        self.assertIn("reports/<id>.summary.md", scout_body)

        rev_fm, rev_body = self._parse_frontmatter(reviewer_path)
        self.assertEqual(rev_fm["name"], "devlead_reviewer")
        self.assertTrue(rev_fm["description"])
        self.assertEqual(rev_fm["subagent"], "true")
        self.assertIn("view_file", rev_fm["tools"])
        self.assertIn("run_command", rev_fm["tools"])
        self.assertNotIn("replace_file_content", rev_fm["tools"])
        self.assertIn("reports/<id>.md", rev_body)
        self.assertIn("reports/<id>.summary.md", rev_body)
        self.assertIn("RUNTIME_VERIFIED", rev_body)

    @unittest.skipIf(os.name == "nt", "POSIX install.sh / uninstall.sh sandbox test")
    def test_nondestructive_mcp_and_claude_agents_install_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home_dir = root / "home"
            config_dir = home_dir / ".gemini" / "config"
            dev_lead_home = root / "dl-home"
            cursor_dir = home_dir / ".cursor"
            claude_dir = home_dir / ".claude"
            claude_agents = claude_dir / "agents"
            for d in (config_dir, cursor_dir, claude_agents, dev_lead_home):
                d.mkdir(parents=True, exist_ok=True)

            # Seed pre-existing client configs that MUST stay untouched!
            agy_mcp = config_dir / "mcp_config.json"
            agy_mcp.write_text(json.dumps({
                "mcpServers": {
                    "ardot-remote": {"url": "https://ardot.tencent.com/mcp"},
                    "tencent-docs": {"disabled": True, "serverUrl": "https://docs.qq.com/openapi/mcp"},
                }
            }, indent=2), encoding="utf-8")

            cursor_mcp = cursor_dir / "mcp.json"
            cursor_mcp.write_text(json.dumps({
                "mcpServers": {"cursor-existing": {"command": "/usr/local/bin/custom-mcp"}}
            }, indent=2), encoding="utf-8")

            claude_json = home_dir / ".claude.json"
            claude_json.write_text(json.dumps({
                "numStartups": 42,
                "mcpServers": {"claude-existing": {"command": "npx", "args": ["foo"]}},
            }, indent=2), encoding="utf-8")

            existing_agent = claude_agents / "Explore.md"
            existing_agent.write_text("# User existing agent\n", encoding="utf-8")

            env = dict(os.environ)
            env.update({
                "HOME": str(home_dir),
                "ANTIGRAVITY_CONFIG_DIR": str(config_dir),
                "DEV_LEAD_HOME": str(dev_lead_home),
            })
            env.pop("CLAUDE_CONFIG_DIR", None)
            env.pop("DEV_LEAD_SKILL_DIR", None)

            # 1. --no-mcp skips MCP registration while still linking Claude agents
            subprocess.run(
                ["bash", str(INSTALL_SH), "--harness", "antigravity,claude,cursor", "--no-mcp"],
                cwd=str(REPO_ROOT), env=env, check=True, capture_output=True, text=True,
            )
            self.assertNotIn("dev-lead", json.loads(agy_mcp.read_text(encoding="utf-8"))["mcpServers"])
            self.assertTrue((claude_agents / "devlead_scout.md").is_symlink())
            self.assertTrue((claude_agents / "devlead_reviewer.md").is_symlink())

            # 2. Normal install registers "dev-lead" MCP non-destructively across all 3 clients
            subprocess.run(
                ["bash", str(INSTALL_SH), "--harness", "antigravity,claude,cursor"],
                cwd=str(REPO_ROOT), env=env, check=True, capture_output=True, text=True,
            )
            agy_data = json.loads(agy_mcp.read_text(encoding="utf-8"))
            self.assertIn("ardot-remote", agy_data["mcpServers"])
            self.assertIn("tencent-docs", agy_data["mcpServers"])
            self.assertEqual(agy_data["mcpServers"]["dev-lead"]["command"], str(MCP_LAUNCHER_SH.resolve()))
            self.assertEqual(agy_data["mcpServers"]["dev-lead"]["env"]["DEV_LEAD_HOME"], str(dev_lead_home))

            cur_data = json.loads(cursor_mcp.read_text(encoding="utf-8"))
            self.assertIn("cursor-existing", cur_data["mcpServers"])
            self.assertEqual(cur_data["mcpServers"]["dev-lead"]["command"], str(MCP_LAUNCHER_SH.resolve()))

            cl_data = json.loads(claude_json.read_text(encoding="utf-8"))
            self.assertEqual(cl_data["numStartups"], 42)
            self.assertIn("claude-existing", cl_data["mcpServers"])
            self.assertEqual(cl_data["mcpServers"]["dev-lead"]["command"], str(MCP_LAUNCHER_SH.resolve()))

            # 3. Uninstall removes ONLY "dev-lead" MCP key and devlead_*.md agents
            subprocess.run(
                ["bash", str(UNINSTALL_SH)],
                cwd=str(REPO_ROOT), env=env, check=True, capture_output=True, text=True,
            )
            agy_after = json.loads(agy_mcp.read_text(encoding="utf-8"))
            self.assertNotIn("dev-lead", agy_after["mcpServers"])
            self.assertIn("ardot-remote", agy_after["mcpServers"])
            self.assertIn("tencent-docs", agy_after["mcpServers"])

            cur_after = json.loads(cursor_mcp.read_text(encoding="utf-8"))
            self.assertNotIn("dev-lead", cur_after["mcpServers"])
            self.assertIn("cursor-existing", cur_after["mcpServers"])

            cl_after = json.loads(claude_json.read_text(encoding="utf-8"))
            self.assertEqual(cl_after["numStartups"], 42)
            self.assertNotIn("dev-lead", cl_after["mcpServers"])
            self.assertIn("claude-existing", cl_after["mcpServers"])

            self.assertFalse((claude_agents / "devlead_scout.md").exists())
            self.assertFalse((claude_agents / "devlead_reviewer.md").exists())
            self.assertTrue(existing_agent.is_file())


if __name__ == "__main__":
    unittest.main()
