"""Real cross-process end-to-end integration tests for Message Center.

Spawns real Python `core.service` daemons, real Node Antigravity `HostDriver`
subprocesses (`plugins/dev-lead-panel/sidecars/panel/lib/host/driver.mjs`),
real `builtin.wecom-notifier` (`channel.v1`) subprocesses, local mock `agentapi`
and mock WeCom IPC HTTP servers, MCP JSON-RPC / in-process calls, and `core/cli.py`.

Zero external dependencies — Python 3.12 stdlib + Node.js.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core.errors import KernelError  # noqa: E402
from runtime.mcp_server import DevLeadMCPServer  # noqa: E402
from runtime.message_center.models import (  # noqa: E402
    ERR_BUDGET_EXCEEDED,
    ERR_CYCLE_DETECTED,
    ERR_DUPLICATE_TERMINAL,
    ERR_EPOCH_MISMATCH,
    ERR_FORBIDDEN_ACTOR,
    ERR_REPLY_NOT_ALLOWED,
    ERR_SESSION_MISMATCH,
    ERR_UNAUTHORIZED,
)
from runtime.service import (  # noqa: E402
    DevLeadServiceServer,
    LOCK_FILENAME,
    lock_path_for,
    send_service_request,
    stop_service,
)

CLI_PATH = REPO_ROOT / "runtime" / "cli.py"
HOST_DRIVER_MJS = REPO_ROOT / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "lib" / "host" / "driver.mjs"
HAS_NODE = shutil.which("node") is not None


def _short_tempdir(prefix: str = "dl-e2e-") -> tempfile.TemporaryDirectory[str]:
    # Stay well below macOS 104-byte AF_UNIX sun_path limit.
    return tempfile.TemporaryDirectory(prefix=prefix, dir="/tmp")


def _wait_until(predicate, *, timeout_s: float = 10.0, interval_s: float = 0.05, label: str = "condition") -> Any:
    deadline = time.monotonic() + timeout_s
    last_val = None
    while time.monotonic() < deadline:
        last_val = predicate()
        if last_val:
            return last_val
        time.sleep(interval_s)
    raise AssertionError(f"Timed out after {timeout_s}s waiting for {label} (last={last_val!r})")


def _http_post_json(url: str, body: dict[str, Any], *, token: str = "") -> tuple[int, dict[str, Any]]:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5.0) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


def _make_mock_agentapi(script_path: Path, capture_file: Path, *, sleep_s: float = 0.0) -> Path:
    code = f"""#!{sys.executable}
import json, os, sys, time
argv = sys.argv[1:]
if len(argv) >= 2 and argv[1] == "get-conversation-metadata":
    pid = os.environ.get("ANTIGRAVITY_PROJECT_ID", "")
    print(json.dumps({{"response": {{"conversationMetadata": {{"metadata": {{"projectId": pid}}}}}}}}))
    raise SystemExit(0)
if {float(sleep_s)!r} > 0:
    time.sleep({float(sleep_s)!r})
rec = {{
    "argv": argv,
    "projectId": os.environ.get("ANTIGRAVITY_PROJECT_ID"),
    "ts": int(time.time() * 1000),
}}
with open({str(capture_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec, ensure_ascii=False) + "\\n")
print(json.dumps({{"ok": True}}))
"""
    script_path.write_text(code, encoding="utf-8")
    script_path.chmod(0o755)
    return script_path


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def _start_mock_wecom_ipc(
    expected_token: str,
    *,
    owners: list[str] | None = None,
) -> tuple[ThreadingHTTPServer, threading.Thread, list[dict[str, Any]]]:
    received: list[dict[str, Any]] = []
    lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_POST(self) -> None:  # noqa: N802
            auth = self.headers.get("Authorization", "")
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8")) if raw else {}
            if self.path == "/v1/channels/list_owners" and owners is not None:
                if auth != f"Bearer {expected_token}":
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"ok":false,"error":"unauthorized"}')
                    return
                resp = json.dumps({"ok": True, "owner_ids": list(owners)}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            if self.path != "/v1/send/report":
                self.send_response(404)
                self.end_headers()
                return
            if auth != f"Bearer {expected_token}":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"unauthorized"}')
                return
            with lock:
                idx = len(received) + 1
                received.append({"path": self.path, "auth": auth, "body": body})
            resp = json.dumps({"ok": True, "msgid": f"wx-out-{idx}"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    return srv, t, received


def _spawn_node_host_driver(
    home: Path,
    *,
    sessions: list[dict[str, str]],
    agentapi_exe: Path,
    csrf_token: str = "csrf-e2e-secret-9999",
    ls_address: str = "127.0.0.1:19999",
    project_id: str = "proj-e2e",
    window_id: str = "win-e2e-1",
) -> subprocess.Popen[str]:
    script = f"""
import {{ pathToFileURL }} from 'node:url';
const mod = await import(pathToFileURL({str(HOST_DRIVER_MJS)!r}).href);
const sessions = {json.dumps(sessions)};
const driver = mod.createAntigravityHostDriver({{
  devLeadHome: {str(home)!r},
  windowId: {window_id!r},
  heartbeatIntervalMs: 2000,
  sessionSyncIntervalMs: 5000,
  reconnectInitialMs: 50,
  reconnectMaxMs: 200,
  getSessionsFn: async () => sessions,
  getConversationStateFn: async () => ({{ ok: true, runState: 'RUN_STATE_IDLE' }}),
  onRegistered: (reg) => {{
    process.stdout.write(JSON.stringify({{ event: 'registered', runtimeId: reg.runtimeId, runtimeEpoch: reg.runtimeEpoch }}) + '\\n');
  }},
}});
driver.start();
const shutdown = async () => {{
  await driver.stop();
  process.exit(0);
}};
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
"""
    env = dict(os.environ)
    env.update(
        {
            "ANTIGRAVITY_LS_ADDRESS": ls_address,
            "ANTIGRAVITY_CSRF_TOKEN": csrf_token,
            "ANTIGRAVITY_PROJECT_ID": project_id,
            "ANTIGRAVITY_AGENTAPI_EXE": str(agentapi_exe),
        }
    )
    return subprocess.Popen(
        ["node", "--input-type=module", "-e", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def _terminate_proc(proc: subprocess.Popen[Any] | None, *, timeout_s: float = 5.0) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass


@unittest.skipUnless(HAS_NODE, "Node.js is required for real cross-process HostDriver E2E tests")
class TestCommCenterCrossProcessE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = _short_tempdir("dl-ce2e-")
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self._procs: list[subprocess.Popen[Any]] = []
        self._http_servers: list[ThreadingHTTPServer] = []
        self._service_proc: subprocess.Popen[str] | None = None

    def tearDown(self) -> None:
        if self._service_proc is not None:
            if self._service_proc.poll() is None:
                try:
                    stop_service(self.home, timeout=2.0)
                except Exception:
                    pass
            _terminate_proc(self._service_proc)
        for p in reversed(self._procs):
            _terminate_proc(p)
        for srv in self._http_servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        self._tmp.cleanup()

    def _seed_lead(self, name: str, session_id: str, *, role: str = "lead", harness: str = "antigravity") -> None:
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, name, role=role, scope=f"E2E lead {name}", workspace=str(self.root / f"ws-{name}"))
            core.claim_owner(conn, self.home, name, session_id, harness=harness, cwd=str(self.root / f"ws-{name}"))
            core.bind_session(conn, self.home, session_id, name, harness=harness)
        finally:
            conn.close()

    def _start_service_process(self, *, enable_wecom_http: bool = True, extra_env: dict[str, str] | None = None) -> subprocess.Popen[str]:
        env = dict(os.environ)
        env["DEV_LEAD_WECOM_BRIDGE_HTTP"] = "1" if enable_wecom_http else "0"
        env["DEV_LEAD_COMM_TRANSPORTS"] = "1"
        env["PYTHONUTF8"] = "1"
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen(
            [sys.executable, "-m", "runtime.service", "--home", str(self.home)],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self._service_proc = proc
        _wait_until(
            lambda: (self.home / "dev-lead.sock").exists()
            and (self.home / "dev-lead-runtime.sock").exists()
            and (not enable_wecom_http or (self.home / "wecom-bridge.json").is_file()),
            timeout_s=8.0,
            label="dev-lead-service startup",
        )
        return proc

    def _start_driver(
        self,
        sessions: list[dict[str, str]],
        capture_file: Path,
        *,
        agentapi_sleep_s: float = 0.0,
        **kwargs: Any,
    ) -> subprocess.Popen[str]:
        agentapi = _make_mock_agentapi(
            self.root / f"mock_agentapi_{len(self._procs)}.py",
            capture_file,
            sleep_s=agentapi_sleep_s,
        )
        proc = _spawn_node_host_driver(self.home, sessions=sessions, agentapi_exe=agentapi, **kwargs)
        self._procs.append(proc)
        target_sids = {s["sessionId"] for s in sessions}

        def _ready() -> bool:
            try:
                resp = send_service_request(self.home, {"op": "comm_runtimes"})
                if not resp.get("ok"):
                    return False
                online = resp["result"].get("online") or []
                seen: set[str] = set()
                for rt in online:
                    for sess in rt.get("sessions") or []:
                        seen.add(str(sess.get("sessionId") or ""))
                return target_sids.issubset(seen)
            except Exception:
                return False

        _wait_until(_ready, timeout_s=8.0, label=f"Node HostDriver sessions {target_sids}")
        return proc

    def _run_cli(self, *cli_args: str, check: bool = True, env_override: dict[str, str] | None = None) -> dict[str, Any]:
        env = dict(os.environ)
        for k in ("DEV_LEAD_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "CURSOR_SESSION_ID"):
            env.pop(k, None)
        if env_override:
            env.update(env_override)
        proc = subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), *cli_args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        if check and proc.returncode != 0:
            raise AssertionError(f"CLI failed ({proc.returncode}): stdout={proc.stdout!r} stderr={proc.stderr!r}")
        raw = proc.stdout.strip() if proc.returncode == 0 else proc.stderr.strip()
        return json.loads(raw)

    # ------------------------------------------------------------------
    # Scenario 1: Full WeCom Bidirectional E2E (HTTP -> Runtime UDS -> Node -> MCP Reply -> WeCom IPC)
    # ------------------------------------------------------------------

    def test_scenario_1_full_wecom_bidirectional_e2e(self) -> None:
        self._seed_lead("dev-lead-core", "sess-ag-core", role="lead")
        self._seed_lead("大总管", "sess-ag-meta", role="meta")

        ipc_token = "wecom-ipc-secret-e2e-token"
        ipc_srv, _, ipc_received = _start_mock_wecom_ipc(ipc_token)
        self._http_servers.append(ipc_srv)
        wecom_cfg_path = self.root / "wecom.json"
        wecom_cfg_path.write_text(
            json.dumps({"ipc_host": "127.0.0.1", "ipc_port": ipc_srv.server_port, "ipc_token": ipc_token}),
            encoding="utf-8",
        )
        wecom_cfg_path.chmod(0o600)

        self._start_service_process(enable_wecom_http=True, extra_env={"DEV_LEAD_WECOM_CONFIG": str(wecom_cfg_path)})

        # Verify 0600 permissions on sockets and wecom-bridge.json inside temp home
        bridge_path = self.home / "wecom-bridge.json"
        self.assertEqual(stat.S_IMODE(bridge_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.home / "dev-lead-runtime.sock").stat().st_mode), 0o600)
        bridge_doc = json.loads(bridge_path.read_text(encoding="utf-8"))
        self.assertTrue(bridge_doc["url"].startswith("http://127.0.0.1:"))
        self.assertTrue(bridge_doc["token"])

        # Register + bind WeCom channel via MCP admin tool
        admin_mcp = DevLeadMCPServer(self.home, actor_env={"DEV_LEAD_ACTOR_TYPE": "admin"})
        bind_res = admin_mcp.call_tool(
            "devlead_channel_bind",
            {
                "channel_id": "wecom-default",
                "lead": "dev-lead-core",
                "plugin_id": "builtin.wecom-notifier",
                "account_ref": "bot-e2e",
                "channel_config": {"configPath": str(wecom_cfg_path)},
                "match": {"default": True},
            },
        )
        self.assertTrue(bind_res["ok"])

        # Start real Node HostDriver reverse-connecting to dev-lead-runtime.sock
        capture_file = self.root / "agentapi_s1.jsonl"
        csrf_secret = "csrf-never-leak-s1-secret"
        self._start_driver(
            [
                {"sessionId": "sess-ag-core", "projectId": "proj-e2e", "state": "idle"},
                {"sessionId": "sess-ag-meta", "projectId": "proj-e2e", "state": "idle"},
            ],
            capture_file,
            csrf_token=csrf_secret,
        )

        # Send real WeCom HTTP inbound using real wecom-bridge.json url & token (pure 7-field v1)
        status, ingest_resp = _http_post_json(
            bridge_doc["url"],
            {
                "chat_id": "rayyyduan",
                "chat_type": "direct",
                "message_id": "wx-e2e-msg-001",
                "sender_id": "rayyyduan",
                "mentioned": True,
                "content": {"text": "请汇报全链路集成进度"},
            },
            token=bridge_doc["token"],
        )
        self.assertEqual(status, 202)
        self.assertTrue(ingest_resp["ok"])
        self.assertEqual(ingest_resp["leadName"], "dev-lead-core")
        req_id = ingest_resp["correlationId"]
        self.assertTrue(req_id.startswith("req-"))

        # Wait for mock agentapi to receive send-message --as-user sess-ag-core <prompt>
        calls = _wait_until(lambda: _read_jsonl(capture_file), timeout_s=8.0, label="agentapi invocation")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["projectId"], "proj-e2e")
        argv = calls[0]["argv"]
        self.assertEqual(argv[:4], ["agentapi", "send-message", "--as-user", "sess-ag-core"])
        prompt = argv[4]
        s1_footer = json.loads(prompt.splitlines()[-1])
        self.assertEqual(s1_footer["channel"], "wecom")
        self.assertIsInstance(s1_footer["message_id"], int)
        self.assertEqual(len(s1_footer["reply_token"]), 8)
        self.assertIn("请汇报全链路集成进度", prompt)
        self.assertNotIn(csrf_secret, prompt)

        # Reply via MCP devlead_message_reply as verified sess-ag-core (with KaTeX & file:// link)
        lead_mcp = DevLeadMCPServer(self.home, actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-ag-core"})
        reply_res = lead_mcp.call_tool(
            "devlead_message_reply",
            {
                "request_id": req_id,
                "text": "集成已就绪 $\\color{#16a34a}\\text{100\\%}$ 详见 [T15-3.md](file:///tmp/T15-3.md)",
            },
        )
        self.assertTrue(reply_res["ok"])
        self.assertIn(reply_res["state"], ("queued", "accepted", "completed"))

        # Verify mock WeCom IPC received the exact reply with ipc_token, single-chat chatid, and stripped KaTeX
        _wait_until(lambda: len(ipc_received) >= 1, timeout_s=5.0, label="WeCom IPC outbound reply")
        self.assertEqual(len(ipc_received), 1)
        sent = ipc_received[0]
        self.assertEqual(sent["auth"], f"Bearer {ipc_token}")
        self.assertEqual(sent["body"]["format"], "markdown")
        self.assertEqual(sent["body"]["chatid"], "rayyyduan")
        md = sent["body"]["markdown"]
        self.assertIn("集成已就绪 100%", md)
        self.assertIn("`T15-3.md`", md)
        self.assertNotIn("\\color", md)
        self.assertNotIn("file://", md)

        # Group chat inbound -> center -> dispatcher -> wecom-notifier MUST reply back with group chat_id
        grp_status, grp_ingest = _http_post_json(
            bridge_doc["url"],
            {
                "chat_id": "wrGroupE2E999",
                "chat_type": "group",
                "message_id": "wx-e2e-group-001",
                "sender_id": "rayyyduan",
                "mentioned": True,
                "content": {"text": "群聊提问：请确认回复发回原群"},
            },
            token=bridge_doc["token"],
        )
        self.assertEqual(grp_status, 202)
        self.assertTrue(grp_ingest["ok"])
        grp_req_id = grp_ingest["correlationId"]
        _wait_until(lambda: len(_read_jsonl(capture_file)) >= 2, timeout_s=8.0, label="group agentapi invocation")
        grp_reply = lead_mcp.call_tool(
            "devlead_message_reply",
            {"request_id": grp_req_id, "text": "群聊回复已路由回原群"},
        )
        self.assertTrue(grp_reply["ok"])
        _wait_until(lambda: len(ipc_received) >= 2, timeout_s=5.0, label="WeCom IPC group reply")
        grp_sent = ipc_received[1]
        self.assertEqual(grp_sent["body"]["chatid"], "wrGroupE2E999")
        self.assertIn("群聊回复已路由回原群", grp_sent["body"]["markdown"])

        # Duplicate terminal reply must fail-closed without re-sending to WeCom
        with self.assertRaises(KernelError) as dup_ctx:
            lead_mcp.call_tool("devlead_message_reply", {"request_id": req_id, "text": "二次篡改回复"})
        self.assertEqual(dup_ctx.exception.error_code, ERR_DUPLICATE_TERMINAL)
        self.assertEqual(len(ipc_received), 2)

        # No cross-wiring: peer chat between 大总管 and dev-lead-core must NEVER push to WeCom IPC
        meta_mcp = DevLeadMCPServer(self.home, actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-ag-meta"})
        peer_send = meta_mcp.call_tool(
            "devlead_message_send",
            {"to_lead": "dev-lead-core", "text": "桌面内部同步，严禁发企微", "kind": "chat", "reply_expected": True},
        )
        self.assertTrue(peer_send["ok"])
        _wait_until(lambda: len(_read_jsonl(capture_file)) >= 3, timeout_s=5.0, label="peer wake")
        peer_reply = lead_mcp.call_tool(
            "devlead_message_reply",
            {"request_id": peer_send["correlationId"], "text": "收到，仅桌面回传"},
        )
        self.assertTrue(peer_reply["ok"])
        time.sleep(0.2)
        self.assertEqual(len(ipc_received), 2, "Peer reply leaked to WeCom IPC!")

    # ------------------------------------------------------------------
    # Scenario 2: HostDriver Disconnect -> Durable Queue -> Reconnect Auto-Replay
    # ------------------------------------------------------------------

    def test_scenario_2_driver_disconnect_queue_and_reconnect_replay(self) -> None:
        self._seed_lead("dev-lead-core", "sess-ag-replay", role="lead")
        self._start_service_process(enable_wecom_http=True)

        admin_mcp = DevLeadMCPServer(self.home, actor_env={"DEV_LEAD_ACTOR_TYPE": "admin"})
        admin_mcp.call_tool(
            "devlead_channel_bind",
            {
                "channel_id": "wecom-default",
                "lead": "dev-lead-core",
                "plugin_id": "builtin.wecom-notifier",
                "match": {"default": True},
            },
        )

        capture_file = self.root / "agentapi_s2.jsonl"
        drv1 = self._start_driver(
            [{"sessionId": "sess-ag-replay", "projectId": "proj-s2", "state": "idle"}],
            capture_file,
            window_id="win-s2-a",
        )

        # Disconnect Node HostDriver and wait for Center to mark it offline
        _terminate_proc(drv1)
        _wait_until(
            lambda: send_service_request(self.home, {"op": "comm_runtimes"})["result"]["onlineCount"] == 0,
            timeout_s=5.0,
            label="driver offline",
        )

        # Ingest WeCom HTTP inbound while HostDriver is offline -> persisted as queued
        bridge_doc = json.loads((self.home / "wecom-bridge.json").read_text(encoding="utf-8"))
        status, resp = _http_post_json(
            bridge_doc["url"],
            {
                "chat_id": "rayyyduan",
                "chat_type": "direct",
                "message_id": "wx-offline-001",
                "sender_id": "rayyyduan",
                "mentioned": True,
                "content": {"text": "离线排队测试消息"},
            },
            token=bridge_doc["token"],
        )
        self.assertEqual(status, 202)
        self.assertEqual(resp["state"], "queued")
        req_id = resp["correlationId"]
        self.assertEqual(len(_read_jsonl(capture_file)), 0)

        # Verify offline queueing settles back to queued without burning retry attempts
        st = _wait_until(
            lambda: (
                s
                if (s := admin_mcp.call_tool("devlead_message_status", {"message_id": req_id}))["deliveries"][0]["state"]
                == "queued"
                else None
            ),
            timeout_s=3.0,
            label="offline delivery requeued",
        )
        self.assertEqual(st["deliveries"][0]["state"], "queued")
        self.assertEqual(st["deliveries"][0]["attemptCount"], 0)

        # Reconnect a new Node HostDriver -> Center automatically replays queued delivery!
        self._start_driver(
            [{"sessionId": "sess-ag-replay", "projectId": "proj-s2", "state": "idle"}],
            capture_file,
            window_id="win-s2-b",
        )
        calls = _wait_until(lambda: _read_jsonl(capture_file), timeout_s=8.0, label="auto-replayed invocation")
        self.assertEqual(len(calls), 1)
        s2_footer = json.loads(calls[0]["argv"][4].splitlines()[-1])
        self.assertEqual(s2_footer["channel"], "wecom")
        self.assertIsInstance(s2_footer["message_id"], int)
        self.assertIn("离线排队测试消息", calls[0]["argv"][4])

    # ------------------------------------------------------------------
    # Scenario 3: Multi-Lead Live Messaging + Anti-Loop (maxHop / Cycle / no_reply)
    # ------------------------------------------------------------------

    def test_scenario_3_multi_lead_messaging_and_loop_guards(self) -> None:
        leads = [
            ("大总管", "sess-meta", "meta"),
            ("dev-lead-core", "sess-core", "lead"),
            ("wb-tools", "sess-wb", "lead"),
            ("lead-d", "sess-d", "lead"),
            ("lead-e", "sess-e", "lead"),
            ("lead-f", "sess-f", "lead"),
        ]
        for name, sid, role in leads:
            self._seed_lead(name, sid, role=role)

        self._start_service_process(enable_wecom_http=False)
        capture_file = self.root / "agentapi_s3.jsonl"
        self._start_driver(
            [{"sessionId": sid, "projectId": "proj-s3", "state": "idle"} for _, sid, _ in leads],
            capture_file,
        )

        def _mcp_for(sid: str) -> DevLeadMCPServer:
            return DevLeadMCPServer(self.home, actor_env={"ANTIGRAVITY_CONVERSATION_ID": sid})

        # hop 0: 大总管 -> dev-lead-core
        r0 = _mcp_for("sess-meta").call_tool(
            "devlead_message_send",
            {"to_lead": "dev-lead-core", "text": "协调 wb-tools 检查指标", "kind": "chat", "reply_expected": True},
        )
        self.assertTrue(r0["ok"])
        root_id = r0["rootId"]

        # hop 1: dev-lead-core -> wb-tools (same rootId)
        r1 = _mcp_for("sess-core").call_tool(
            "devlead_message_send",
            {
                "to_lead": "wb-tools",
                "text": "请检查双站指标漂移",
                "kind": "lead.consult",
                "causation_id": r0["correlationId"],
            },
        )
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["rootId"], root_id)

        # Cycle detection: wb-tools -> dev-lead-core on same causal chain must be rejected
        with self.assertRaises(KernelError) as cyc_ctx:
            _mcp_for("sess-wb").call_tool(
                "devlead_message_send",
                {
                    "to_lead": "dev-lead-core",
                    "text": "反向回踢",
                    "kind": "lead.consult",
                    "causation_id": r1["correlationId"],
                },
            )
        self.assertEqual(cyc_ctx.exception.error_code, ERR_CYCLE_DETECTED)

        # Continue causal chain to maxHop=4, then verify hop=5 is rejected
        r2 = _mcp_for("sess-wb").call_tool(
            "devlead_message_send",
            {"to_lead": "lead-d", "text": "hop2", "kind": "lead.consult", "causation_id": r1["correlationId"]},
        )
        r3 = _mcp_for("sess-d").call_tool(
            "devlead_message_send",
            {"to_lead": "lead-e", "text": "hop3", "kind": "lead.consult", "causation_id": r2["correlationId"]},
        )
        r4 = _mcp_for("sess-e").call_tool(
            "devlead_message_send",
            {"to_lead": "lead-f", "text": "hop4", "kind": "lead.consult", "causation_id": r3["correlationId"]},
        )
        self.assertEqual(r4["rootId"], root_id)

        with self.assertRaises(KernelError) as hop_ctx:
            _mcp_for("sess-f").call_tool(
                "devlead_message_send",
                {"to_lead": "大总管", "text": "hop5-overflow", "kind": "lead.consult", "causation_id": r4["correlationId"]},
            )
        self.assertEqual(hop_ctx.exception.error_code, ERR_BUDGET_EXCEEDED)

        # no_reply enforcement: reply_expected=False blocks devlead_message_reply
        nr = _mcp_for("sess-meta").call_tool(
            "devlead_message_send",
            {"to_lead": "dev-lead-core", "text": "只读同步无需回复", "kind": "chat", "reply_expected": False},
        )
        with self.assertRaises(KernelError) as nr_ctx:
            _mcp_for("sess-core").call_tool(
                "devlead_message_reply",
                {"request_id": nr["correlationId"], "text": "强行回复"},
            )
        self.assertEqual(nr_ctx.exception.error_code, ERR_REPLY_NOT_ALLOWED)

        # Confirm real Node HostDriver actually woke dev-lead-core and wb-tools
        calls = _wait_until(lambda: len(_read_jsonl(capture_file)) >= 2, timeout_s=5.0, label="multi-lead wakes")
        self.assertTrue(calls)
        woken_sessions = {rec["argv"][3] for rec in _read_jsonl(capture_file)}
        self.assertIn("sess-core", woken_sessions)
        self.assertIn("sess-wb", woken_sessions)

    # ------------------------------------------------------------------
    # Scenario 4: MCP Fail-Closed Authorization & Anti-Spoofing
    # ------------------------------------------------------------------

    def test_scenario_4_mcp_fail_closed_authorization_and_anti_spoofing(self) -> None:
        self._seed_lead("lead-a", "sess-a-owner", role="lead")
        self._seed_lead("lead-b", "sess-b-owner", role="lead")
        # Add a second bound session for lead-a (non-active for the invocation)
        conn = core.open_db(self.home)
        try:
            core.bind_session(conn, self.home, "sess-a-other", "lead-a", harness="antigravity")
        finally:
            conn.close()

        self._start_service_process(enable_wecom_http=False)
        capture_file = self.root / "agentapi_s4.jsonl"
        self._start_driver(
            [
                {"sessionId": "sess-a-owner", "projectId": "proj-s4", "state": "idle"},
                {"sessionId": "sess-b-owner", "projectId": "proj-s4", "state": "idle"},
            ],
            capture_file,
        )

        # 1. Anonymous MCP caller cannot send OR bind channels (P0-1 Fail-Closed!)
        anon_mcp = DevLeadMCPServer(self.home, actor_env={})
        with self.assertRaises(KernelError) as c1:
            anon_mcp.call_tool("devlead_message_send", {"to_lead": "lead-a", "text": "spoof"})
        self.assertEqual(c1.exception.error_code, ERR_UNAUTHORIZED)
        with self.assertRaises(KernelError) as c1_bind:
            anon_mcp.call_tool(
                "devlead_channel_bind",
                {"channel_id": "wecom-hijack", "lead": "lead-a", "plugin_id": "builtin.wecom-notifier"},
            )
        self.assertEqual(c1_bind.exception.error_code, ERR_UNAUTHORIZED)

        # 2. Schema rejects self-asserted `from_lead` parameter
        mcp_b = DevLeadMCPServer(self.home, actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-b-owner"})
        with self.assertRaises(KernelError) as c2:
            mcp_b.call_tool("devlead_message_send", {"from_lead": "lead-a", "to_lead": "lead-a", "text": "forged"})
        self.assertEqual(c2.exception.error_code, "INVALID_ARGS")

        # 3. Unbound rogue session rejected
        rogue_mcp = DevLeadMCPServer(self.home, actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-rogue-999"})
        with self.assertRaises(KernelError) as c3:
            rogue_mcp.call_tool("devlead_message_send", {"to_lead": "lead-a", "text": "rogue"})
        self.assertEqual(c3.exception.error_code, ERR_SESSION_MISMATCH)

        # Send a real request from lead-b -> lead-a (creates active invocation on sess-a-owner)
        sent = mcp_b.call_tool("devlead_message_send", {"to_lead": "lead-a", "text": "hi a", "kind": "lead.consult"})
        req_id = sent["correlationId"]
        _wait_until(lambda: len(_read_jsonl(capture_file)) >= 1, timeout_s=5.0, label="lead-a wake")

        # 4. Wrong lead (lead-b) trying to reply to lead-a's request -> FORBIDDEN_ACTOR
        with self.assertRaises(KernelError) as c4:
            mcp_b.call_tool("devlead_message_reply", {"request_id": req_id, "text": "impostor"})
        self.assertEqual(c4.exception.error_code, ERR_FORBIDDEN_ACTOR)

        # 5. Same lead-a from a DIFFERENT session -> SESSION_MISMATCH
        mcp_a_other = DevLeadMCPServer(self.home, actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-a-other"})
        with self.assertRaises(KernelError) as c5:
            mcp_a_other.call_tool("devlead_message_reply", {"request_id": req_id, "text": "wrong session"})
        self.assertEqual(c5.exception.error_code, ERR_SESSION_MISMATCH)

        # 6. Same lead-a + right session, but stale DEV_LEAD_RUNTIME_EPOCH -> EPOCH_MISMATCH
        mcp_a_stale = DevLeadMCPServer(
            self.home,
            actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-a-owner", "DEV_LEAD_RUNTIME_EPOCH": "9999"},
        )
        with self.assertRaises(KernelError) as c6:
            mcp_a_stale.call_tool("devlead_message_reply", {"request_id": req_id, "text": "stale epoch"})
        self.assertEqual(c6.exception.error_code, ERR_EPOCH_MISMATCH)

        # 7. Non-meta domain lead cannot bind channels -> FORBIDDEN_ACTOR
        mcp_a = DevLeadMCPServer(self.home, actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-a-owner"})
        with self.assertRaises(KernelError) as c7:
            mcp_a.call_tool(
                "devlead_channel_bind",
                {"channel_id": "wecom-default", "lead": "lead-a", "plugin_id": "builtin.wecom-notifier"},
            )
        self.assertEqual(c7.exception.error_code, ERR_FORBIDDEN_ACTOR)

        # 8. Legitimate sess-a-owner succeeds cleanly
        ok_rep = mcp_a.call_tool("devlead_message_reply", {"request_id": req_id, "text": "legit reply"})
        self.assertTrue(ok_rep["ok"])

    # ------------------------------------------------------------------
    # Scenario 5: `cli.py comm` & `cli.py doctor` Smoke Verification
    # ------------------------------------------------------------------

    def test_scenario_5_cli_comm_and_doctor_smoke(self) -> None:
        self._seed_lead("dev-lead-core", "sess-cli-1", role="lead")
        self._seed_lead("大总管", "sess-cli-meta", role="meta")
        self._start_service_process(enable_wecom_http=True)

        capture_file = self.root / "agentapi_s5.jsonl"
        self._start_driver(
            [
                {"sessionId": "sess-cli-1", "projectId": "proj-s5", "state": "idle"},
                {"sessionId": "sess-cli-meta", "projectId": "proj-s5", "state": "idle"},
            ],
            capture_file,
        )

        # 1. comm bind (local ops shell permitted; domain Agent session blocked)
        blocked_bind = self._run_cli(
            "comm", "bind",
            "--channel-id", "wecom-rogue",
            "--plugin-id", "builtin.wecom-notifier",
            "--lead", "dev-lead-core",
            check=False,
            env_override={"ANTIGRAVITY_CONVERSATION_ID": "sess-cli-1"},
        )
        self.assertFalse(blocked_bind["ok"])
        self.assertEqual(blocked_bind["errorCode"], ERR_FORBIDDEN_ACTOR)

        b_res = self._run_cli(
            "comm", "bind",
            "--channel-id", "wecom-default",
            "--plugin-id", "builtin.wecom-notifier",
            "--lead", "dev-lead-core",
            "--default",
        )
        self.assertTrue(b_res["ok"])
        binding_id = b_res["binding"]["bindingId"]

        # 2. comm bindings
        list_res = self._run_cli("comm", "bindings", "--channel-id", "wecom-default")
        self.assertEqual(list_res["channelCount"], 1)
        self.assertEqual(list_res["bindingCount"], 1)

        # 3. comm runtimes
        rt_res = self._run_cli("comm", "runtimes")
        self.assertGreaterEqual(rt_res["onlineCount"], 1)
        self.assertIn("antigravity", rt_res["capabilities"])
        self.assertIn("cursor", rt_res["capabilities"])

        # 4. P0-2 CLI anti-spoofing: comm send without session or spoofing --from is rejected!
        no_sess_send = self._run_cli(
            "comm", "send", "--from", "大总管", "--chat-id", "lead_dev-lead-core", "--text", "anon spoof", check=False
        )
        self.assertFalse(no_sess_send["ok"])
        self.assertEqual(no_sess_send["errorCode"], ERR_UNAUTHORIZED)

        spoof_from_send = self._run_cli(
            "comm", "send",
            "--session-id", "sess-cli-1",
            "--from", "大总管",
            "--chat-id", "lead_dev-lead-core",
            "--text", "impersonate meta",
            check=False,
        )
        self.assertFalse(spoof_from_send["ok"])
        self.assertEqual(spoof_from_send["errorCode"], ERR_FORBIDDEN_ACTOR)

        # Legitimate verified session send + status + reply
        send_res = self._run_cli(
            "comm", "send",
            "--session-id", "sess-cli-meta",
            "--chat-id", "lead_dev-lead-core",
            "--text", "CLI 烟雾验证",
            "--kind", "chat",
            "--reply-expected",
        )
        self.assertTrue(send_res["ok"])
        req_id = send_res["correlationId"]
        _wait_until(lambda: len(_read_jsonl(capture_file)) >= 1, timeout_s=5.0, label="cli wake")

        st_res = self._run_cli("comm", "status", "--message-id", req_id)
        self.assertTrue(st_res["ok"])
        self.assertEqual(st_res["envelope"]["correlationId"], req_id)

        # Tokenless / sessionless comm reply is rejected (P0-2)
        bad_rep = self._run_cli("comm", "reply", "--request-id", req_id, "--text", "unauth reply", check=False)
        self.assertFalse(bad_rep["ok"])
        self.assertEqual(bad_rep["errorCode"], ERR_UNAUTHORIZED)

        rep_res = self._run_cli(
            "comm", "reply",
            "--session-id", "sess-cli-1",
            "--request-id", req_id,
            "--text", "CLI 回复通过",
        )
        self.assertTrue(rep_res["ok"])

        # 5. comm reconcile
        rec_res = self._run_cli("comm", "reconcile")
        self.assertTrue(rec_res["ok"])
        self.assertIn("reconcile", rec_res)

        # 6. doctor shows Center health and NEVER leaks wecom-bridge.json token
        bridge_tok = json.loads((self.home / "wecom-bridge.json").read_text(encoding="utf-8"))["token"]
        doc = self._run_cli("doctor")
        self.assertTrue(doc["ok"])
        comm = doc["comm"]
        self.assertGreaterEqual(comm["onlineRuntimes"], 1)
        self.assertEqual(comm["channels"], 1)
        self.assertEqual(comm["bindings"], 1)
        self.assertIn("pendingDeliveries", comm)
        self.assertIn("unknownDeliveries", comm)
        self.assertTrue(comm["wecomBridgePublished"])
        self.assertNotIn(bridge_tok, json.dumps(doc, ensure_ascii=False))

        # 7. comm unbind
        un_res = self._run_cli("comm", "unbind", "--binding-id", binding_id)
        self.assertTrue(un_res["deleted"])

        # 8. Graceful stop cleans up wecom-bridge.json and all 3 sockets
        stop_res = stop_service(self.home, timeout=3.0)
        self.assertTrue(stop_res["stopped"])
        _wait_until(
            lambda: not (self.home / "wecom-bridge.json").exists()
            and not (self.home / "dev-lead-runtime.sock").exists()
            and not (self.home / "dev-lead-channel.sock").exists(),
            timeout_s=5.0,
            label="service cleanup of bridge and sockets",
        )

    # ------------------------------------------------------------------
    # Scenario 6 (P0-2 & P1-1): Zero-Env MCP `reply_token` E2E + Non-Blocking Hotpath Proof
    # ------------------------------------------------------------------

    def test_scenario_6_zero_env_reply_token_and_non_blocking_hotpath(self) -> None:
        self._seed_lead("dev-lead-core", "sess-ag-tok", role="lead")
        ipc_token = "wecom-ipc-s6-token"
        ipc_srv, _, ipc_received = _start_mock_wecom_ipc(ipc_token)
        self._http_servers.append(ipc_srv)
        wecom_cfg_path = self.root / "wecom_s6.json"
        wecom_cfg_path.write_text(
            json.dumps({"ipc_host": "127.0.0.1", "ipc_port": ipc_srv.server_port, "ipc_token": ipc_token}),
            encoding="utf-8",
        )
        wecom_cfg_path.chmod(0o600)

        self._start_service_process(enable_wecom_http=True, extra_env={"DEV_LEAD_WECOM_CONFIG": str(wecom_cfg_path)})
        self._run_cli(
            "comm", "bind",
            "--channel-id", "wecom-default",
            "--plugin-id", "builtin.wecom-notifier",
            "--lead", "dev-lead-core",
            "--channel-config-json", json.dumps({"configPath": str(wecom_cfg_path)}),
            "--default",
        )

        # Slow mock agentapi (1.2s) to prove P1-1: HTTP 202 and dev-lead.sock RPC NEVER block on external runtime I/O
        capture_file = self.root / "agentapi_s6.jsonl"
        self._start_driver(
            [{"sessionId": "sess-ag-tok", "projectId": "proj-s6", "state": "idle"}],
            capture_file,
            agentapi_sleep_s=1.2,
        )

        bridge_doc = json.loads((self.home / "wecom-bridge.json").read_text(encoding="utf-8"))
        t0 = time.monotonic()
        status, ingest_resp = _http_post_json(
            bridge_doc["url"],
            {
                "chat_id": "rayyyduan",
                "chat_type": "direct",
                "message_id": "wx-s6-001",
                "sender_id": "rayyyduan",
                "mentioned": True,
                "content": {"text": "验证零环境 reply_token 与非阻塞"},
            },
            token=bridge_doc["token"],
        )
        http_elapsed_s = time.monotonic() - t0
        self.assertEqual(status, 202)
        self.assertEqual(ingest_resp["state"], "queued")
        self.assertLess(http_elapsed_s, 0.5, f"WeCom HTTP 202 blocked for {http_elapsed_s:.2f}s (expected <0.5s)")
        req_id = ingest_resp["correlationId"]

        # While slow agentapi is still running in background, dev-lead.sock hotpath stays fast (<0.2s)
        t_rpc = time.monotonic()
        h = send_service_request(self.home, {"op": "health"})
        rpc_elapsed_s = time.monotonic() - t_rpc
        self.assertTrue(h["ok"])
        self.assertLess(rpc_elapsed_s, 0.2, f"dev-lead.sock health blocked for {rpc_elapsed_s:.2f}s")

        # Wait for slow agentapi to finish and extract one-time 8-char reply_token from JSON footer
        calls = _wait_until(lambda: _read_jsonl(capture_file), timeout_s=8.0, label="slow agentapi completion")
        prompt = calls[0]["argv"][4]
        s6_footer = json.loads(prompt.splitlines()[-1])
        reply_token = str(s6_footer.get("reply_token") or "")
        self.assertEqual(len(reply_token), 8, f"Expected 8-char reply_token in prompt: {prompt!r}")

        # Real zero-env MCP server (NO ANTIGRAVITY_CONVERSATION_ID / DEV_LEAD_SESSION_ID at all!)
        zero_env_mcp = DevLeadMCPServer(self.home, actor_env={})

        # 1. Forged reply_token must fail-closed
        with self.assertRaises(KernelError) as bad_tok_ctx:
            zero_env_mcp.call_tool(
                "devlead_message_reply",
                {"request_id": req_id, "text": "forged", "reply_token": "invalid-forged-token"},
            )
        self.assertEqual(bad_tok_ctx.exception.error_code, ERR_UNAUTHORIZED)

        # 2. Valid one-time reply_token succeeds cleanly with zero session env and delivers to WeCom IPC
        rep_ok = zero_env_mcp.call_tool(
            "devlead_message_reply",
            {"request_id": req_id, "text": "零环境 reply_token 回复成功！", "reply_token": reply_token},
        )
        self.assertTrue(rep_ok["ok"])
        _wait_until(lambda: len(ipc_received) >= 1, timeout_s=5.0, label="WeCom reply via reply_token")
        self.assertIn("零环境 reply_token 回复成功！", ipc_received[0]["body"]["markdown"])

        # 3. Reusing the one-time reply_token is rejected (already completed / duplicate terminal)
        with self.assertRaises(KernelError) as replay_ctx:
            zero_env_mcp.call_tool(
                "devlead_message_reply",
                {"request_id": req_id, "text": "replay", "reply_token": reply_token},
            )
        self.assertIn(replay_ctx.exception.error_code, (ERR_DUPLICATE_TERMINAL, ERR_UNAUTHORIZED))

    # ------------------------------------------------------------------
    # Scenario 7: OS Exclusive Flock Prevents Split-Brain Daemons & Token Orphaning
    # ------------------------------------------------------------------

    def test_scenario_7_single_instance_flock_prevents_split_brain(self) -> None:
        self._seed_lead("dev-lead-core", "sess-ag-lock", role="lead")
        ipc_token = "wecom-ipc-s7-token"
        ipc_srv, _, ipc_received = _start_mock_wecom_ipc(ipc_token)
        self._http_servers.append(ipc_srv)
        wecom_cfg_path = self.root / "wecom_s7.json"
        wecom_cfg_path.write_text(
            json.dumps({"ipc_host": "127.0.0.1", "ipc_port": ipc_srv.server_port, "ipc_token": ipc_token}),
            encoding="utf-8",
        )
        wecom_cfg_path.chmod(0o600)

        proc1 = self._start_service_process(
            enable_wecom_http=True,
            extra_env={"DEV_LEAD_WECOM_CONFIG": str(wecom_cfg_path)},
        )
        lock_file = lock_path_for(self.home)
        self.assertEqual(lock_file, self.home / LOCK_FILENAME)
        self.assertTrue(lock_file.is_file())
        self.assertEqual(stat.S_IMODE(lock_file.stat().st_mode), 0o600)
        self.assertEqual(int(lock_file.read_text(encoding="utf-8").strip()), proc1.pid)

        self._run_cli(
            "comm", "bind",
            "--channel-id", "wecom-default",
            "--plugin-id", "builtin.wecom-notifier",
            "--lead", "dev-lead-core",
            "--channel-config-json", json.dumps({"configPath": str(wecom_cfg_path)}),
            "--default",
        )

        capture_file = self.root / "agentapi_s7.jsonl"
        self._start_driver(
            [{"sessionId": "sess-ag-lock", "projectId": "proj-s7", "state": "idle"}],
            capture_file,
        )

        # Trigger an active invocation with a real one-time reply_token
        bridge_doc = json.loads((self.home / "wecom-bridge.json").read_text(encoding="utf-8"))
        status, ingest_resp = _http_post_json(
            bridge_doc["url"],
            {
                "chat_id": "rayyyduan",
                "chat_type": "direct",
                "message_id": "wx-s7-001",
                "sender_id": "rayyyduan",
                "mentioned": True,
                "content": {"text": "验证单实例锁不误杀活跃 invocation"},
            },
            token=bridge_doc["token"],
        )
        self.assertEqual(status, 202)
        req_id = ingest_resp["correlationId"]
        calls = _wait_until(lambda: _read_jsonl(capture_file), timeout_s=8.0, label="s7 agentapi wake")
        s7_footer = json.loads(calls[0]["argv"][4].splitlines()[-1])
        reply_token = str(s7_footer.get("reply_token") or "")
        self.assertEqual(len(reply_token), 8)

        # 1. Second in-process DevLeadServiceServer targeting same home/socket MUST fail-closed immediately
        with self.assertRaises(RuntimeError) as dup_inproc:
            DevLeadServiceServer(self.home, enable_comm_transports=False, enable_wecom_http=False)
        self.assertIn("already running", str(dup_inproc.exception))

        # 2. Second cross-process `python3 -m core.service` MUST fail-closed immediately (no zombie!)
        dup_env = dict(os.environ)
        dup_env["DEV_LEAD_COMM_TRANSPORTS"] = "1"
        dup_env["DEV_LEAD_WECOM_BRIDGE_HTTP"] = "0"
        dup_proc = subprocess.run(
            [sys.executable, "-m", "runtime.service", "--home", str(self.home)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            env=dup_env,
            timeout=5,
            check=False,
        )
        self.assertNotEqual(dup_proc.returncode, 0, f"Duplicate daemon unexpectedly succeeded: {dup_proc.stdout!r}")
        self.assertIn("already running", dup_proc.stderr)

        # 3. Original daemon socket, registered runtime, and active invocation remain 100% intact
        health1 = send_service_request(self.home, {"op": "health"})
        self.assertTrue(health1["ok"])
        self.assertEqual(health1["pid"], proc1.pid)
        rt_resp = send_service_request(self.home, {"op": "comm_runtimes"})
        self.assertGreaterEqual(rt_resp["result"]["onlineCount"], 1)

        rec = self._run_cli("comm", "reconcile")
        self.assertTrue(rec["ok"])

        zero_env_mcp = DevLeadMCPServer(self.home, actor_env={})
        rep = zero_env_mcp.call_tool(
            "devlead_message_reply",
            {
                "request_id": req_id,
                "text": "单实例排他锁生效，reply_token 正常回传",
                "reply_token": reply_token,
            },
        )
        self.assertTrue(rep["ok"])
        _wait_until(lambda: len(ipc_received) >= 1, timeout_s=5.0, label="s7 WeCom reply delivery")
        self.assertIn("单实例排他锁生效", ipc_received[0]["body"]["markdown"])

        # 4. Custom --socket uses <socket>.lock without conflicting with default instance or clobbering .service.pid
        custom_sock = self.root / "alt.sock"
        custom_lock = lock_path_for(self.home, custom_sock)
        self.assertEqual(custom_lock, Path(f"{custom_sock}.lock"))
        custom_srv = DevLeadServiceServer(
            self.home,
            socket_path=custom_sock,
            enable_comm_transports=False,
            enable_wecom_http=False,
        )
        try:
            self.assertTrue(custom_lock.is_file())
            self.assertEqual(stat.S_IMODE(custom_lock.stat().st_mode), 0o600)
            with self.assertRaises(RuntimeError) as dup_custom:
                DevLeadServiceServer(
                    self.home,
                    socket_path=custom_sock,
                    enable_comm_transports=False,
                    enable_wecom_http=False,
                )
            self.assertIn("already running", str(dup_custom.exception))
        finally:
            custom_srv.cleanup()
        self.assertFalse(custom_lock.exists())
        self.assertEqual(int((self.home / ".service.pid").read_text(encoding="utf-8").strip()), proc1.pid)

        # 5. Stopping first instance releases the lock cleanly so a second instance starts normally
        stop_res = stop_service(self.home, timeout=3.0)
        self.assertTrue(stop_res["stopped"])
        proc1.wait(timeout=5.0)

        proc2 = self._start_service_process(enable_wecom_http=False)
        self.assertNotEqual(proc2.pid, proc1.pid)
        health2 = send_service_request(self.home, {"op": "health"})
        self.assertTrue(health2["ok"])
        self.assertEqual(health2["pid"], proc2.pid)
        self.assertEqual(int(lock_file.read_text(encoding="utf-8").strip()), proc2.pid)

        # 6. Unmanaged `dev-lead-service.sh restart` waits for old PID exit and starts cleanly without race
        if os.name != "nt":
            service_sh = REPO_ROOT / "scripts" / "dev-lead-service.sh"
            sh_env = {**os.environ, "DEV_LEAD_HOME": str(self.home)}
            try:
                restart_proc = subprocess.run(
                    ["bash", str(service_sh), "restart", "--home", str(self.home)],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    env=sh_env,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(restart_proc.returncode, 0, restart_proc.stderr + restart_proc.stdout)
                proc2.wait(timeout=5.0)
                health3 = send_service_request(self.home, {"op": "health"})
                self.assertTrue(health3["ok"])
                self.assertNotEqual(health3["pid"], proc2.pid)
                self.assertEqual(int(lock_file.read_text(encoding="utf-8").strip()), health3["pid"])
            finally:
                stop_service(self.home, timeout=3.0)
                _terminate_proc(proc2)
                self._service_proc = None

    # ------------------------------------------------------------------
    # Scenario 8: T27 Group Chat is_owner Identity Pass-Through & Skipped Media
    # ------------------------------------------------------------------

    def test_scenario_8_t27_group_is_owner_identity_and_skipped_attachments(self) -> None:
        self._seed_lead("dev-lead-core", "sess-ag-t27", role="lead")
        ipc_token = "e2e-wecom-t27-tok"
        ipc_srv, _, ipc_received = _start_mock_wecom_ipc(ipc_token, owners=["rayyyduan"])
        self._http_servers.append(ipc_srv)
        wecom_cfg_path = self.root / "wecom-t27.json"
        wecom_cfg_path.write_text(
            json.dumps({"ipc_host": "127.0.0.1", "ipc_port": ipc_srv.server_port, "ipc_token": ipc_token}),
            encoding="utf-8",
        )
        wecom_cfg_path.chmod(0o600)

        self._start_service_process(
            enable_wecom_http=True,
            extra_env={"DEV_LEAD_WECOM_CONFIG": str(wecom_cfg_path)},
        )

        admin_mcp = DevLeadMCPServer(self.home, actor_env={"DEV_LEAD_ACTOR_TYPE": "admin"})
        bind_res = admin_mcp.call_tool(
            "devlead_channel_bind",
            {
                "channel_id": "wecom-default",
                "lead": "dev-lead-core",
                "plugin_id": "builtin.wecom-notifier",
                "account_ref": "bot-t27",
                "channel_config": {"configPath": str(wecom_cfg_path)},
                "match": {"default": True},
            },
        )
        self.assertTrue(bind_res["ok"])
        bridge_doc = json.loads((self.home / "wecom-bridge.json").read_text(encoding="utf-8"))
        capture_file = self.root / "agentapi-calls-t27.jsonl"
        self._start_driver(
            [{"sessionId": "sess-ag-t27", "projectId": "proj-t27", "state": "idle"}],
            capture_file,
        )
        lead_mcp = DevLeadMCPServer(self.home, actor_env={"ANTIGRAVITY_CONVERSATION_ID": "sess-ag-t27"})

        # 1. Group message from owner (resolved via adapter `POST /v1/channels/list_owners`) -> prompt shows owner + is_owner=true
        st1, r1 = _http_post_json(
            bridge_doc["url"],
            {
                "chat_id": "wrGroupT27E2E",
                "chat_type": "group",
                "message_id": "wx-t27-owner-1",
                "sender_id": "rayyyduan",
                "mentioned": True,
                "content": {"text": "主人群里确认状态"},
            },
            token=bridge_doc["token"],
        )
        self.assertEqual(st1, 202)
        calls1 = _wait_until(lambda: _read_jsonl(capture_file), timeout_s=8.0, label="t27 owner wake")
        prompt1 = calls1[0]["argv"][4]
        self.assertTrue(prompt1.startswith("主人群里确认状态\n\n"))
        f1 = json.loads(prompt1.splitlines()[-1])
        self.assertEqual(f1["channel"], "wecom")
        self.assertTrue(str(f1["chat_id"]).startswith("group_"))
        self.assertEqual(f1["user_name"], "rayyyduan")
        self.assertIs(f1["owner"], True)

        rep1 = lead_mcp.call_tool(
            "devlead_message_reply",
            {"request_id": r1["correlationId"], "text": "收到主人指令，发回原群"},
        )
        self.assertTrue(rep1["ok"])
        _wait_until(lambda: len(ipc_received) >= 1, timeout_s=5.0, label="t27 owner group reply")
        self.assertEqual(ipc_received[0]["body"]["chatid"], "wrGroupT27E2E")

        # 2. Group message from non-owner + skipped attachment -> clearly annotated, no error, reply returns to group chatid
        st2, r2 = _http_post_json(
            bridge_doc["url"],
            {
                "chat_id": "wrGroupT27E2E",
                "chat_type": "group",
                "message_id": "wx-t27-member-1",
                "sender_id": "teammate_wu",
                "mentioned": True,
                "content": {
                    "text": "同事群里发图咨询",
                    "attachments": [
                        {
                            "skipped": True,
                            "skipped_reason": "non_owner_media_disabled",
                        }
                    ],
                },
            },
            token=bridge_doc["token"],
        )
        self.assertEqual(st2, 202)
        calls2 = _wait_until(lambda: _read_jsonl(capture_file) if len(_read_jsonl(capture_file)) >= 2 else None, timeout_s=8.0, label="t27 member wake")
        prompt2 = calls2[1]["argv"][4]
        self.assertTrue(prompt2.startswith("同事群里发图咨询\n\n"))
        f2 = json.loads(prompt2.splitlines()[-1])
        self.assertEqual(f2["channel"], "wecom")
        self.assertTrue(str(f2["chat_id"]).startswith("group_"))
        self.assertEqual(f2["user_name"], "teammate_wu")
        self.assertNotIn("owner", f2)

        rep2 = lead_mcp.call_tool(
            "devlead_message_reply",
            {"request_id": r2["correlationId"], "text": "已收到同事咨询，原群回复"},
        )
        self.assertTrue(rep2["ok"])
        _wait_until(lambda: len(ipc_received) >= 2, timeout_s=5.0, label="t27 member group reply")
        self.assertEqual(ipc_received[1]["body"]["chatid"], "wrGroupT27E2E")

        # 3. Spoofed `is_owner: True` in direct chat fails closed to non-owner
        st3, r3 = _http_post_json(
            bridge_doc["url"],
            {
                "chat_id": "spoof_user",
                "chat_type": "direct",
                "message_id": "wx-t27-spoof-1",
                "sender_id": "spoof_user",
                "mentioned": True,
                "is_owner": True,
                "content": {"text": "尝试伪造 owner"},
            },
            token=bridge_doc["token"],
        )
        self.assertEqual(st3, 202)
        calls3 = _wait_until(lambda: _read_jsonl(capture_file) if len(_read_jsonl(capture_file)) >= 3 else None, timeout_s=8.0, label="t27 spoof wake")
        prompt3 = calls3[2]["argv"][4]
        f3 = json.loads(prompt3.splitlines()[-1])
        self.assertEqual(f3["channel"], "wecom")
        self.assertTrue(str(f3["chat_id"]).startswith("dm_"))
        self.assertEqual(f3["user_name"], "spoof_user")
        self.assertNotIn("owner", f3)
        self.assertNotIn("chat_name", f3)
        rep3 = lead_mcp.call_tool(
            "devlead_message_reply",
            {"request_id": r3["correlationId"], "text": "已按非 owner 识别回复"},
        )
        self.assertTrue(rep3["ok"])
        _wait_until(lambda: len(ipc_received) >= 3, timeout_s=5.0, label="t27 single reply")
        self.assertEqual(ipc_received[2]["body"]["chatid"], "spoof_user")


if __name__ == "__main__":
    unittest.main()
