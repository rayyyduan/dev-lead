#!/usr/bin/env python3
"""Unit and integration tests for `builtin.wecom-notifier`.

Covers:
  - Normal delivery of `decision_created` (with P#, options summary, hint, KaTeX stripping)
    and `task_completed` / `task_stalled` / `patrol_alert` Markdown payloads
  - Exact `Authorization: Bearer <ipc_token>` header & `POST /v1/send/report` JSON contract
  - System proxy bypass via `ProxyHandler({})` even when `HTTP_PROXY` points to a dead port
  - Strict loopback-only URL / `ipc_host` enforcement (blocks public/LAN/spoofed hosts)
  - Graceful `skipped` behavior when `wecom.json` is missing, malformed, missing `ipc_token`,
    or disabled via `DEV_LEAD_WECOM_NOTIFY=0` (never trips circuit breaker)
  - UTF-8 byte-safe truncation (<= 4000 bytes) on oversized CJK + emoji payloads
  - Secret redaction: `ipc_token` never leaks in HTTP errors, exception messages, or effects
  - Isolated `--home` CLI `plugin sync`, `plugin doctor`, `pump_events`, and `test_ping` action
"""

from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import append_event, open_db  # noqa: E402
from core.plugins import (  # noqa: E402
    get_plugin_cursor,
    get_plugin_record,
    pump_events,
    query_ui_state_by_slot,
    run_plugin_action,
    sync_plugins,
)

CLI_PATH = REPO_ROOT / "core" / "cli.py"
BUILTIN_DIR = REPO_ROOT / "plugins" / "builtin"
PLUGIN_DIR = BUILTIN_DIR / "wecom-notifier"
RUN_PY = PLUGIN_DIR / "bin" / "run.py"


def _find_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _WecomIpcStubServer:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.fail_status: int | None = None
        self.fail_body: str = ""
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                auth = self.headers.get("Authorization", "")
                parent.requests.append(
                    {
                        "path": self.path,
                        "auth": auth,
                        "contentType": self.headers.get("Content-Type", ""),
                        "body": json.loads(raw.decode("utf-8")),
                    }
                )
                if parent.fail_status is not None:
                    self.send_response(parent.fail_status)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(parent.fail_body.encode("utf-8"))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true,"msgid":"stub-msg-001"}')

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}/v1/send/report"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestWecomNotifierPlugin(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "dev-lead-home"
        self.cfg_dir = self.root / "wecom-config"
        self.cfg_dir.mkdir(parents=True, exist_ok=True)
        self.stub = _WecomIpcStubServer()
        self.fake_token = "tok_test_synthetic_secret_9876543210"
        self._base_env = {
            "DEV_LEAD_DISABLE_ASYNC_PUMP": "1",
            "WB_WECOM_CONFIG_DIR": str(self.cfg_dir),
            "DEV_LEAD_WECOM_CONFIG": "",
            "DEV_LEAD_WECOM_IPC_URL": "",
            "DEV_LEAD_WECOM_NOTIFY": "",
        }
        self._env_patch = mock.patch.dict(os.environ, self._base_env)
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self.stub.close()
        self._tmp.cleanup()

    def _write_wecom_config(
        self,
        *,
        token: str | None = None,
        ipc_host: str = "127.0.0.1",
        ipc_port: int | None = None,
        path: Path | None = None,
    ) -> Path:
        target = path or (self.cfg_dir / "wecom.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {
            "ipc_host": ipc_host,
            "ipc_port": self.stub.port if ipc_port is None else ipc_port,
        }
        if token is not None:
            data["ipc_token"] = token
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return target

    def _invoke_script(self, req: dict[str, Any], *, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
        env = {**os.environ, **(extra_env or {})}
        proc = subprocess.run(
            [sys.executable, str(RUN_PY)],
            input=json.dumps(req, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(self.fake_token, proc.stdout)
        self.assertNotIn(self.fake_token, proc.stderr)
        return json.loads(proc.stdout)

    def test_decision_created_delivery_bearer_auth_options_and_katex_strip(self) -> None:
        self._write_wecom_config(token=self.fake_token)
        req = {
            "protocolVersion": "1.0",
            "operation": "notifier.deliver",
            "config": {},
            "kvSnapshot": {},
            "payload": {
                "fromCursor": 10,
                "toCursor": 12,
                "events": [
                    {
                        "id": 11,
                        "leadName": "大总管",
                        "eventType": "decision_created",
                        "payload": {
                            "decisionId": "P7",
                            "title": r"$\color{#2563EB}{\text{企微推送 100\% 方案选择}}$",
                            "issueId": "42",
                            "optionCount": 2,
                            "options": [
                                {"key": "A", "label": "走本机 IPC 方案", "recommended": True},
                                {"key": "B", "label": "等待云端中继"},
                            ],
                        },
                    },
                    {
                        "id": 12,
                        "leadName": "dev-lead-core",
                        "eventType": "task_completed",
                        "payload": {
                            "code": "T13",
                            "title": "完成企微通知插件",
                            "verificationLevel": "TEST_VERIFIED",
                        },
                    },
                ],
            },
        }
        resp = self._invoke_script(req)
        self.assertTrue(resp["ok"], resp)
        self.assertEqual(resp["result"]["delivered"], 2)
        self.assertEqual(resp["result"]["httpStatus"], 200)
        self.assertEqual(len(self.stub.requests), 1)

        sent = self.stub.requests[0]
        self.assertEqual(sent["path"], "/v1/send/report")
        self.assertEqual(sent["auth"], f"Bearer {self.fake_token}")
        body = sent["body"]
        self.assertEqual(body["format"], "markdown")
        self.assertEqual(body["source"], "dev-lead")
        self.assertTrue(body["dedupe_key"].startswith("dev-lead:wecom:events:10-12-"))

        md = body["markdown"]
        self.assertIn("大总管", md)
        self.assertIn("P7", md)
        self.assertIn("企微推送 100% 方案选择", md)
        self.assertNotIn(r"\color", md)
        self.assertNotIn(r"\text", md)
        self.assertIn("A. 走本机 IPC 方案（推荐）", md)
        self.assertIn("B. 等待云端中继", md)
        self.assertIn("拍板 P7 A", md)
        self.assertIn("任务完成 T13", md)
        self.assertIn("TEST_VERIFIED", md)
        self.assertLessEqual(len(md.encode("utf-8")), 4000)

        # Deterministic dedupe_key on identical retry
        resp2 = self._invoke_script(req)
        self.assertEqual(resp["result"]["dedupeKey"], resp2["result"]["dedupeKey"])

    def test_bypasses_system_proxy_for_loopback_ipc(self) -> None:
        self._write_wecom_config(token=self.fake_token)
        dead_proxy = f"http://127.0.0.1:{_find_unused_port()}"
        req = {
            "protocolVersion": "1.0",
            "operation": "notifier.deliver",
            "payload": {
                "fromCursor": 0,
                "toCursor": 1,
                "events": [
                    {
                        "id": 1,
                        "leadName": "dev-lead-core",
                        "eventType": "patrol_alert",
                        "payload": {"title": "发现超长源码文件"},
                    }
                ],
            },
        }
        resp = self._invoke_script(
            req,
            extra_env={
                "HTTP_PROXY": dead_proxy,
                "http_proxy": dead_proxy,
                "HTTPS_PROXY": dead_proxy,
                "https_proxy": dead_proxy,
                "ALL_PROXY": dead_proxy,
            },
        )
        self.assertTrue(resp["ok"], resp)
        self.assertEqual(len(self.stub.requests), 1)

    def test_rejects_non_loopback_urls_and_hosts(self) -> None:
        self._write_wecom_config(token=self.fake_token)
        base_req = {
            "protocolVersion": "1.0",
            "operation": "notifier.deliver",
            "payload": {
                "events": [{"id": 1, "leadName": "core", "eventType": "task_stalled", "payload": {"title": "停滞"}}]
            },
        }
        blocked_urls = [
            "https://example.com/v1/send/report",
            "http://192.168.1.10:18791/v1/send/report",
            "http://10.0.0.8:18791/v1/send/report",
            "http://127.0.0.1.evil.com:18791/v1/send/report",
            "http://0.0.0.0:18791/v1/send/report",
        ]
        for bad_url in blocked_urls:
            resp = self._invoke_script(base_req, extra_env={"DEV_LEAD_WECOM_IPC_URL": bad_url})
            self.assertFalse(resp["ok"], bad_url)
            self.assertEqual(resp.get("errorCode"), "NON_LOOPBACK_URL", bad_url)

        # Reject non-http scheme & embedded credentials
        for invalid_url in ("ftp://127.0.0.1:18791/v1/send/report", "http://user:pass@127.0.0.1:18791/v1/send/report"):
            resp = self._invoke_script(base_req, extra_env={"DEV_LEAD_WECOM_IPC_URL": invalid_url})
            self.assertFalse(resp["ok"], invalid_url)
            self.assertEqual(resp.get("errorCode"), "INVALID_IPC_URL", invalid_url)

        # Reject non-loopback ipc_host in wecom.json
        bad_cfg = self.root / "bad-host-wecom.json"
        self._write_wecom_config(token=self.fake_token, ipc_host="169.254.169.254", path=bad_cfg)
        resp = self._invoke_script(base_req, extra_env={"DEV_LEAD_WECOM_CONFIG": str(bad_cfg)})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp.get("errorCode"), "NON_LOOPBACK_URL")
        self.assertEqual(len(self.stub.requests), 0)

    def test_graceful_skip_when_config_or_token_missing_or_disabled(self) -> None:
        base_req = {
            "protocolVersion": "1.0",
            "operation": "notifier.deliver",
            "payload": {
                "events": [{"id": 1, "leadName": "core", "eventType": "decision_created", "payload": {"title": "P1"}}]
            },
        }
        # 1. Config file does not exist
        resp_missing = self._invoke_script(base_req)
        self.assertTrue(resp_missing["ok"])
        self.assertEqual(resp_missing["result"]["skipped"], "config_not_found")
        self.assertEqual(resp_missing["result"]["delivered"], 0)

        # 2. Config exists without ipc_token
        self._write_wecom_config(token=None)
        resp_no_tok = self._invoke_script(base_req)
        self.assertTrue(resp_no_tok["ok"])
        self.assertEqual(resp_no_tok["result"]["skipped"], "no_ipc_token")

        # 3. Config file contains invalid JSON
        (self.cfg_dir / "wecom.json").write_text("{broken json", encoding="utf-8")
        resp_bad = self._invoke_script(base_req)
        self.assertTrue(resp_bad["ok"])
        self.assertEqual(resp_bad["result"]["skipped"], "invalid_config")

        # 4. Disabled via DEV_LEAD_WECOM_NOTIFY=0 even with valid config
        self._write_wecom_config(token=self.fake_token)
        resp_off = self._invoke_script(base_req, extra_env={"DEV_LEAD_WECOM_NOTIFY": "0"})
        self.assertTrue(resp_off["ok"])
        self.assertEqual(resp_off["result"]["skipped"], "disabled_by_env")
        self.assertEqual(len(self.stub.requests), 0)

    def test_oversized_cjk_and_emoji_markdown_truncated_safely_within_4000_bytes(self) -> None:
        self._write_wecom_config(token=self.fake_token)
        huge_title = ("中文长标题测试🚀" * 300)
        events = [
            {
                "id": i,
                "leadName": "大总管",
                "eventType": "decision_created",
                "payload": {"decisionId": f"P{i}", "title": huge_title, "optionCount": 3},
            }
            for i in range(1, 6)
        ]
        resp = self._invoke_script(
            {
                "protocolVersion": "1.0",
                "operation": "notifier.deliver",
                "config": {"maxBytes": 4000},
                "payload": {"fromCursor": 0, "toCursor": 5, "events": events},
            }
        )
        self.assertTrue(resp["ok"], resp)
        md = self.stub.requests[0]["body"]["markdown"]
        raw_bytes = md.encode("utf-8")
        self.assertLessEqual(len(raw_bytes), 4000)
        self.assertEqual(raw_bytes.decode("utf-8"), md)  # valid UTF-8, no broken multibyte chars
        self.assertTrue(md.endswith("...(内容已截断)"))

    def test_error_messages_redact_ipc_token(self) -> None:
        self._write_wecom_config(token=self.fake_token)
        self.stub.fail_status = 401
        self.stub.fail_body = f"unauthorized token={self.fake_token} Bearer {self.fake_token}"
        resp = self._invoke_script(
            {
                "protocolVersion": "1.0",
                "operation": "notifier.deliver",
                "payload": {
                    "events": [{"id": 1, "leadName": "core", "eventType": "decision_created", "payload": {"title": "P2"}}]
                },
            }
        )
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["errorCode"], "HTTP_401")
        self.assertNotIn(self.fake_token, json.dumps(resp, ensure_ascii=False))
        self.assertIn("[REDACTED]", resp["error"])

    def test_cli_plugin_sync_doctor_pump_and_test_ping_in_isolated_home(self) -> None:
        # 1. CLI `plugin sync` registers builtin.wecom-notifier cleanly
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        proc_sync = subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), "plugin", "sync"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        self.assertEqual(proc_sync.returncode, 0, proc_sync.stderr)
        sync_out = json.loads(proc_sync.stdout)
        self.assertTrue(sync_out["ok"])

        conn = open_db(self.home)
        try:
            rec = get_plugin_record(conn, "builtin.wecom-notifier")
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec["status"], "enabled")
            self.assertEqual(rec["source_layer"], "builtin")
        finally:
            conn.close()

        # 2. CLI `plugin doctor` reports healthy with zero issues
        proc_doc = subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), "plugin", "doctor"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        self.assertEqual(proc_doc.returncode, 0, proc_doc.stderr)
        doc_out = json.loads(proc_doc.stdout)
        self.assertTrue(doc_out["ok"])
        self.assertTrue(doc_out["healthy"], doc_out)
        self.assertEqual(doc_out["issues"], [])
        self.assertGreaterEqual(doc_out["counts"]["registered"], 13)
        self.assertEqual(doc_out["counts"]["enabled"], doc_out["counts"]["registered"])

        # 3. `pump_events` delivers decision_created to local stub, advances cursor & updates UI card
        self._write_wecom_config(token=self.fake_token)
        conn = open_db(self.home)
        try:
            append_event(conn, self.home, "dev-lead-core", "instance_create", {"ignored": True})
            ev_dec = append_event(
                conn,
                self.home,
                "dev-lead-core",
                "decision_created",
                {"decisionId": "P9", "title": "确认企微插件上线", "optionCount": 2},
            )
        finally:
            conn.close()

        pump_res = pump_events(self.home, plugin_id="builtin.wecom-notifier", now_ms_val=1_000_000)
        self.assertEqual(pump_res["deliveredCount"], 1)
        self.assertEqual(len(self.stub.requests), 1)
        self.assertIn("P9", self.stub.requests[0]["body"]["markdown"])

        conn = open_db(self.home)
        try:
            self.assertEqual(get_plugin_cursor(conn, "builtin.wecom-notifier", "events"), str(ev_dec["id"]))
            cards = query_ui_state_by_slot(conn, "overview_card", plugin_id="builtin.wecom-notifier")
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["card_id"], "wecom-notifier-health")
            self.assertIn("累计 1 条", cards[0]["title"])
            self.assertNotIn(self.fake_token, json.dumps(cards, ensure_ascii=False))
        finally:
            conn.close()

        # 4. Panel allowlisted action `test_ping` works; undeclared action is rejected
        ping_res = run_plugin_action(self.home, "builtin.wecom-notifier", "test_ping")
        self.assertTrue(ping_res["ok"])
        self.assertEqual(len(self.stub.requests), 2)
        self.assertIn("企微连通性测试", self.stub.requests[1]["body"]["markdown"])
        with self.assertRaises(PermissionError):
            run_plugin_action(self.home, "builtin.wecom-notifier", "steal_token")

    def test_katex_stripping_covers_texttt_textcolor_textit_and_preserves_braces(self) -> None:
        self._write_wecom_config(token=self.fake_token)
        req = {
            "protocolVersion": "1.0",
            "operation": "notifier.deliver",
            "payload": {
                "fromCursor": 20,
                "toCursor": 23,
                "events": [
                    {
                        "id": 21,
                        "leadName": "大总管",
                        "eventType": "decision_created",
                        "payload": {
                            "decisionId": "P11",
                            "title": r"$$\color{#c8b89d}{\texttt{12-26}\;\text{12:00}}$$ $\textcolor{#2563EB}{\textit{斜体}\;\textbf{粗体}\;\texttt{v1\_0}}$",
                            "summary": r'保留 JSON {"env": "prod"} 与行内代码 `{"k": "$\color{#fff}{raw}$"}` 以及普通公式 $$a^2 + b^2 = c^2$$',
                            "optionCount": 2,
                        },
                    },
                    {
                        "id": 22,
                        "leadName": "dev-lead-core",
                        "eventType": "patrol_alert",
                        "payload": {
                            "title": r"$\color{#2563EB}{\text{嵌套花括号 \{a: 1\} 100\% \#2}}$",
                        },
                    },
                ],
            },
        }
        resp = self._invoke_script(req)
        self.assertTrue(resp["ok"], resp)
        md = self.stub.requests[0]["body"]["markdown"]
        self.assertIn("12-26 12:00", md)
        self.assertIn("斜体 粗体 v1_0", md)
        self.assertNotIn(r"\texttt", md)
        self.assertNotIn(r"\textcolor", md)
        self.assertNotIn(r"\textit", md)
        self.assertNotIn(r"\textbf", md)
        self.assertNotIn(r"\;", md)
        self.assertIn('{"env": "prod"}', md)
        self.assertIn(r'`{"k": "$\color{#fff}{raw}$"}`', md)
        self.assertIn("$$a^2 + b^2 = c^2$$", md)
        self.assertIn("嵌套花括号 {a: 1} 100% #2", md)

    def test_panel_action_returns_structured_error_when_config_missing_or_disabled(self) -> None:
        ping_req = {"protocolVersion": "1.0", "operation": "panel.action", "payload": {"action": "test_ping"}}

        resp_missing = self._invoke_script(ping_req)
        self.assertFalse(resp_missing["ok"])
        self.assertEqual(resp_missing.get("errorCode"), "CONFIG_MISSING")

        self._write_wecom_config(token=None)
        resp_no_tok = self._invoke_script(ping_req)
        self.assertFalse(resp_no_tok["ok"])
        self.assertEqual(resp_no_tok.get("errorCode"), "TOKEN_MISSING")

        self._write_wecom_config(token=self.fake_token)
        resp_off = self._invoke_script(ping_req, extra_env={"DEV_LEAD_WECOM_NOTIFY": "0"})
        self.assertFalse(resp_off["ok"])
        self.assertEqual(resp_off.get("errorCode"), "DISABLED")
        self.assertEqual(len(self.stub.requests), 0)

    def test_ipv6_loopback_ipc_succeeds(self) -> None:
        if not socket.has_ipv6:
            self.skipTest("IPv6 not supported in this Python build")
        received: list[dict[str, Any]] = []

        class IPv6Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                received.append({"auth": self.headers.get("Authorization", ""), "body": json.loads(raw.decode("utf-8"))})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        class IPv6Server(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6

        try:
            srv = IPv6Server(("::1", 0), IPv6Handler)
        except OSError as exc:
            self.skipTest(f"IPv6 loopback unavailable: {exc}")

        port = int(srv.server_address[1])
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            self._write_wecom_config(token=self.fake_token, ipc_host="::1", ipc_port=port)
            resp = self._invoke_script(
                {
                    "protocolVersion": "1.0",
                    "operation": "notifier.deliver",
                    "payload": {
                        "events": [{"id": 31, "leadName": "core", "eventType": "task_stalled", "payload": {"title": "IPv6 回环探测"}}]
                    },
                }
            )
            self.assertTrue(resp["ok"], resp)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["auth"], f"Bearer {self.fake_token}")
            self.assertIn("IPv6 回环探测", received[0]["body"]["markdown"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
