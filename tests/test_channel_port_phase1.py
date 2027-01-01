"""Comprehensive tests for ChannelPort v1.1 Phase 1 (send/reply/update, 3-key capabilities, streaming placeholder)."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.errors import KernelError
from core.schema import open_db
from core.store import claim_owner, upsert_instance
from core.utils import now_ms
from runtime.drivers.base import (
    CancellationReceipt, ExecutionTarget, InvocationRequest, InvocationStatus,
    RuntimeCapabilities, SessionRef, SessionState, SubmissionReceipt,
)
from runtime.drivers.manager import RuntimeManager
from runtime.message_center import (
    ActorContext, InboundEvent, MessageCenter, PluginChannelDeliverer, ReplyRequest,
)
from runtime.message_center.channel_port import (
    DEFAULT_PORT_CAPABILITIES, PLACEHOLDER_FAILED_TEXT, PLACEHOLDER_TEXT,
    clear_capabilities_cache, deliver_outbound_via_port, emit_placeholder_frame,
    enrich_reply_outbound_route, finalize_failed_placeholder, normalize_port_capabilities,
    resolve_channel_capabilities,
)
from runtime.message_center.models import Channel, Delivery, Envelope
from runtime.message_center.store import get_channel, get_delivery
from runtime.plugins import sync_plugins

PLUGIN_SCRIPT = REPO_ROOT / "plugins" / "builtin" / "wecom-notifier" / "bin" / "run.py"
ADMIN = ActorContext(actor_type="admin", authenticated=True)


class _AsyncAcceptDriver:
    """Fake driver accepting invocations asynchronously and letting tests control reconcile status."""

    harness = "codex"

    def __init__(self, *, reconcile_state: str = "running") -> None:
        self.submitted: list[InvocationRequest] = []
        self.reconcile_state = reconcile_state

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(harness=self.harness, active_wake=True, passive_receive=True, explicit_reply=True)

    def can_handle(self, target: ExecutionTarget) -> bool:
        return True

    def inspect(self, session: SessionRef) -> SessionState:
        return SessionState(session_id=session.session_id, state="idle")

    def submit(self, request: InvocationRequest) -> SubmissionReceipt:
        self.submitted.append(request)
        return SubmissionReceipt(ok=True, state="accepted", host_turn_id=f"turn-{uuid.uuid4().hex[:10]}")

    def cancel(self, invocation_id: str) -> CancellationReceipt:
        return CancellationReceipt(ok=True, cancelled=True)

    def reconcile(self, invocation_id: str, *, session_id: str = "", runtime_id: str = "", runtime_epoch: int = 0) -> InvocationStatus:
        return InvocationStatus(invocation_id=invocation_id, state=self.reconcile_state)


class _MockWecomChannelServer:
    """Local loopback HTTP server supporting ChannelPort v1.1 `/v1/channels/*` or legacy 404 `/v1/send/report`."""

    def __init__(self, token: str, *, legacy_404: bool = False, capabilities: dict[str, bool] | None = None) -> None:
        self.token = token
        self.legacy_404 = legacy_404
        self.capabilities = capabilities or {"update": True, "get_messages": True, "card": True}
        self.requests: list[dict[str, Any]] = []
        self.reply_mode = "stream"
        self.update_mode = "stream"
        self.update_fail_status: int | None = None
        self.business_404_code: str = ""
        self.ok_false_code: str = ""
        self._lock = threading.Lock()
        self._seq = 0

        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                if self.headers.get("Authorization", "") != f"Bearer {parent.token}":
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                with parent._lock:
                    parent.requests.append({"method": "GET", "path": self.path, "auth": self.headers.get("Authorization", "")})
                if self.path == "/v1/channels/capabilities":
                    if parent.legacy_404:
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                    self._send_json(200, {"ok": True, "capabilities": dict(parent.capabilities)})
                    return
                self._send_json(404, {"ok": False, "error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8")) if raw else {}
                with parent._lock:
                    parent._seq += 1
                    seq = parent._seq
                    parent.requests.append({"method": "POST", "path": self.path, "auth": self.headers.get("Authorization", ""), "body": body})

                if self.path == "/v1/send/report":
                    self._send_json(200, {"ok": True, "msgid": f"legacy-msg-{seq}"})
                    return
                if parent.legacy_404:
                    self._send_json(404, {"ok": False, "error": "endpoint not implemented"})
                    return
                if self.path == "/v1/channels/send":
                    if parent.business_404_code:
                        self._send_json(404, {"ok": False, "delivered": False, "queued": False, "code": parent.business_404_code, "error": "文件不存在: /no/such.png"})
                        return
                    if parent.ok_false_code:
                        self._send_json(200, {"ok": False, "code": parent.ok_false_code, "error": "rejected"})
                        return
                    self._send_json(200, {"ok": True, "outbound_message_id": f"send-msg-{seq}"})
                    return
                if self.path == "/v1/channels/reply":
                    if parent.business_404_code:
                        self._send_json(404, {"ok": False, "delivered": False, "queued": False, "code": parent.business_404_code, "error": "文件不存在: /no/such.png"})
                        return
                    is_done = bool(body.get("done", True))
                    out_id = f"stream-{seq}" if not is_done else f"reply-{seq}"
                    self._send_json(200, {"ok": True, "outbound_message_id": out_id, "mode": parent.reply_mode})
                    return
                if self.path == "/v1/channels/update":
                    if parent.update_fail_status:
                        self._send_json(parent.update_fail_status, {"ok": False, "error": "stream expired"})
                        return
                    out_id = str(body.get("outbound_message_id") or body.get("message_id") or f"upd-{seq}")
                    self._send_json(200, {"ok": True, "mode": parent.update_mode, "outbound_message_id": out_id})
                    return
                self._send_json(404, {"ok": False, "error": "unknown path"})

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


class TestChannelPortPhase1(unittest.TestCase):
    def setUp(self) -> None:
        clear_capabilities_cache()
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.conn = open_db(self.home)
        upsert_instance(self.conn, self.home, "lead-alpha", role="lead", scope="channel-port-test", workspace=str(self.home))
        claim_owner(self.conn, self.home, "lead-alpha", session_id="sess-alpha", harness="codex", cwd=str(self.home))

    def tearDown(self) -> None:
        clear_capabilities_cache()
        self.conn.close()
        self._tmp.cleanup()

    def _make_center(
        self, *, channel_id: str = "ch-port", plugin_id: str = "builtin.test-port",
        driver: _AsyncAcceptDriver | None = None, deliverer: PluginChannelDeliverer | None = None,
    ) -> tuple[MessageCenter, _AsyncAcceptDriver, PluginChannelDeliverer]:
        drv = driver or _AsyncAcceptDriver()
        mgr = RuntimeManager(drivers={"codex": drv})
        dlv = deliverer or PluginChannelDeliverer()
        center = MessageCenter(self.home, runtime_manager=mgr, channel_deliverer=dlv, dispatch_on_write=True)
        center.register_channel(ADMIN, channel_id=channel_id, plugin_id=plugin_id, account_ref="acct-1", conn=self.conn)
        center.bind_channel(ADMIN, channel_id=channel_id, lead_name="lead-alpha", match={"default": True}, conn=self.conn)
        return center, drv, dlv

    def _invoke_wecom_plugin(self, req: dict[str, Any], cfg_path: Path) -> dict[str, Any]:
        env = {**os.environ, "DEV_LEAD_WECOM_CONFIG": str(cfg_path), "DEV_LEAD_WECOM_IPC_URL": "", "DEV_LEAD_WECOM_NOTIFY": ""}
        proc = subprocess.run(
            [sys.executable, str(PLUGIN_SCRIPT)],
            input=json.dumps(req, ensure_ascii=False), capture_output=True, text=True, env=env, timeout=10, check=True,
        )
        return json.loads(proc.stdout)

    # 1. 3-key capabilities normalization, static + dynamic alignment + offline fallback + TTL cache
    def test_capabilities_normalization_dynamic_alignment_and_offline_fallback(self) -> None:
        self.assertEqual(DEFAULT_PORT_CAPABILITIES, {"update": False, "get_messages": False, "card": False})
        self.assertEqual(normalize_port_capabilities(None), DEFAULT_PORT_CAPABILITIES)
        self.assertEqual(
            normalize_port_capabilities({
                "contributes": {"channels": [{
                    "capabilities": ["inbound.text", "outbound.markdown"],
                    "portCapabilities": {"update": True, "card": True, "get_chat": True, "delete": True},
                }]},
            }),
            {"update": True, "get_messages": False, "card": True},
        )
        self.assertTrue(normalize_port_capabilities(["outbound.update"])["update"])
        self.assertTrue(normalize_port_capabilities({"getMessages": True})["get_messages"])

        # Dynamic alignment via real wecom-notifier channel.describe + offline fallback
        srv = _MockWecomChannelServer("tok-cap-1", capabilities={"update": False, "get_messages": False, "card": True})
        cfg_path = self.home / "wecom-caps.json"
        cfg_path.write_text(json.dumps({"ipc_host": "127.0.0.1", "ipc_port": srv.port, "ipc_token": "tok-cap-1"}), encoding="utf-8")
        try:
            resp = self._invoke_wecom_plugin({"protocolVersion": "1.0", "operation": "channel.describe", "config": {}}, cfg_path)
            self.assertTrue(resp["ok"])
            res = resp["result"]
            self.assertEqual(res["capabilities"], ["inbound.text", "outbound.markdown", "outbound.owner"])
            self.assertEqual(res["capabilitiesSource"], "dynamic")
            self.assertEqual(res["portCapabilities"], {"update": False, "get_messages": False, "card": True})
        finally:
            srv.close()

        # Offline -> Fail-Open static 3-key portCapabilities
        offline_resp = self._invoke_wecom_plugin({"protocolVersion": "1.0", "operation": "channel.describe", "config": {}}, cfg_path)
        self.assertTrue(offline_resp["ok"])
        self.assertEqual(offline_resp["result"]["capabilitiesSource"], "static_fallback")
        self.assertEqual(offline_resp["result"]["portCapabilities"], {"update": True, "get_messages": True, "card": True})

        # TTL cache + Fail-Open fallback to static manifest on describe exception
        ch = Channel(channel_id="ch-cache", plugin_id="builtin.fake", account_ref="a", config={}, enabled=True)
        static_rec = {"sha256": "abc", "config": {}, "manifest": {"contributes": {"channels": [{"portCapabilities": {"update": True, "card": True}}]}}}
        calls = 0

        def _flaky_describe(_ch: Channel, op: str, _p: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if op == "channel.describe" and calls == 1:
                raise RuntimeError("describe timeout")
            return {"ok": True, "result": {"portCapabilities": {"update": True, "card": False}}}

        c1 = resolve_channel_capabilities(self.conn, self.home, ch, record=static_rec, action_handler=_flaky_describe, ttl_sec=60)
        self.assertEqual(c1, {"update": True, "get_messages": False, "card": True})
        c2 = resolve_channel_capabilities(self.conn, self.home, ch, record=static_rec, action_handler=_flaky_describe, ttl_sec=60)
        self.assertEqual(c2, c1)
        self.assertEqual(calls, 1)

    # 2. Mentioned + update=True emits streaming placeholder on accept, updates in place on reply, never duplicates
    def test_mentioned_update_channel_emits_placeholder_updates_in_place_and_no_duplicate(self) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []

        def _port_handler(_ch: Channel, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            calls.append((action, dict(payload)))
            if action == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": True}}}
            if action == "channel.reply" and payload.get("done") is False:
                return {"ok": True, "result": {"outbound_message_id": "stream-101", "mode": "stream", "state": "accepted"}}
            if action == "channel.update":
                return {"ok": True, "result": {"outbound_message_id": payload["outbound_message_id"], "mode": "stream", "state": "accepted"}}
            return {"ok": True, "result": {"outbound_message_id": "other-1", "state": "accepted"}}

        dlv = PluginChannelDeliverer()
        dlv.register_port_handler("ch-port", _port_handler)
        center, _, _ = self._make_center(deliverer=dlv)

        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-port")
        ing = center.ingest(
            gw,
            InboundEvent(
                channel_id="ch-port", external_message_id="ext-msg-1", conversation_id="grp-1",
                sender_id="user-1", conversation_type="group", text="@lead-alpha 帮我看下进度", is_mention=True,
            ),
            conn=self.conn,
        )
        self.assertTrue(ing.ok)
        self.assertEqual(ing.state, "accepted")

        reply_calls = [(a, p) for a, p in calls if a == "channel.reply"]
        self.assertEqual(len(reply_calls), 1)
        self.assertEqual(reply_calls[0][1]["done"], False)
        self.assertEqual(reply_calls[0][1]["chat_id"], "grp-1")
        self.assertEqual(reply_calls[0][1]["inbound_message_id"], "ext-msg-1")
        self.assertEqual(reply_calls[0][1]["content"]["text"], PLACEHOLDER_TEXT)

        in_del = get_delivery(self.conn, ing.delivery_id)
        assert in_del is not None
        self.assertEqual(in_del.route.get("placeholderMessageId"), "stream-101")
        self.assertFalse(in_del.route.get("placeholderClosed"))

        # Idempotency guard: re-calling emit_placeholder_frame does NOT emit a second frame
        status = center.status(ADMIN, ing.correlation_id, conn=self.conn)
        dup = emit_placeholder_frame(self.conn, self.home, in_del, status.envelope, deliverer=dlv)
        self.assertFalse(dup["emitted"])
        self.assertEqual(dup["reason"], "already_exists")
        self.assertEqual(len([a for a, _ in calls if a == "channel.reply"]), 1)

        # Final reply refreshes placeholder in place via channel.update(..., done=True)
        rep = center.reply(ADMIN, ReplyRequest(request_id=ing.correlation_id, text="全部进度正常！"), conn=self.conn)
        self.assertTrue(rep.ok)
        self.assertEqual(rep.state, "accepted")

        upd_calls = [(a, p) for a, p in calls if a == "channel.update"]
        self.assertEqual(len(upd_calls), 1)
        self.assertEqual(upd_calls[0][1]["chat_id"], "grp-1")
        self.assertEqual(upd_calls[0][1]["outbound_message_id"], "stream-101")
        self.assertEqual(upd_calls[0][1]["done"], True)
        self.assertEqual(upd_calls[0][1]["content"]["text"], "全部进度正常！")

        in_del_after = get_delivery(self.conn, ing.delivery_id)
        assert in_del_after is not None
        self.assertTrue(in_del_after.route.get("placeholderClosed"))

    # 3. Passive watch (mentioned=false) and update=false never emit placeholder; legacy plugin fallback
    def test_passive_watch_and_non_update_channel_skip_placeholder_and_legacy_fallback(self) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []

        def _port_handler(_ch: Channel, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            calls.append((action, dict(payload)))
            if action == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": True}}}
            return {"ok": True, "result": {"outbound_message_id": "m-reply-1", "mode": "passive", "state": "accepted"}}

        dlv = PluginChannelDeliverer()
        dlv.register_port_handler("ch-port", _port_handler)
        center, _, _ = self._make_center(deliverer=dlv)

        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-port")
        ing = center.ingest(
            gw,
            InboundEvent(
                channel_id="ch-port", external_message_id="ext-pw-1", conversation_id="grp-pw",
                sender_id="user-2", conversation_type="group", text="大家周末吃什么", is_mention=False, trigger="passive_watch",
            ),
            conn=self.conn,
        )
        self.assertEqual(ing.state, "accepted")
        write_calls = [c for c in calls if c[0] not in ("channel.get_chat", "channel.get_user", "channel.list_owners")]
        self.assertEqual(write_calls, [])
        in_del = get_delivery(self.conn, ing.delivery_id)
        assert in_del is not None
        self.assertNotIn("placeholderMessageId", in_del.route)
        # Release active invocation on lead-alpha before testing next channel
        center.reconcile_stale(conn=self.conn, now_ms_val=now_ms() + 1_000_000)

        # Channel with update=False -> NO placeholder, reply uses channel.reply(done=True)
        no_upd_calls: list[tuple[str, dict[str, Any]]] = []

        def _no_update_handler(_ch: Channel, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            no_upd_calls.append((action, dict(payload)))
            if action == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": False}}}
            return {"ok": True, "result": {"outbound_message_id": "m-plain-1", "state": "accepted"}}

        dlv2 = PluginChannelDeliverer()
        dlv2.register_port_handler("ch-noupd", _no_update_handler)
        center2, _, _ = self._make_center(channel_id="ch-noupd", plugin_id="builtin.noupd", deliverer=dlv2)
        gw2 = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-noupd")
        ing2 = center2.ingest(
            gw2,
            InboundEvent(channel_id="ch-noupd", external_message_id="ext-nu-1", conversation_id="dm-1", sender_id="u1", text="hi"),
            conn=self.conn,
        )
        self.assertEqual([a for a, _ in no_upd_calls if a not in ("channel.get_chat", "channel.get_user", "channel.list_owners")], ["channel.describe"])
        rep2 = center2.reply(ADMIN, ReplyRequest(request_id=ing2.correlation_id, text="hello back"), conn=self.conn)
        self.assertTrue(rep2.ok)
        no_upd_outbound = [(a, p) for a, p in no_upd_calls if a not in ("channel.get_chat", "channel.get_user", "channel.list_owners")]
        self.assertEqual([a for a, _ in no_upd_outbound], ["channel.describe", "channel.reply"])
        self.assertEqual(no_upd_outbound[1][1]["inbound_message_id"], "ext-nu-1")
        self.assertTrue(no_upd_outbound[1][1]["done"])

        # Missing inbound_message_id -> channel.send; legacy UNSUPPORTED_OPERATION falls back to channel.deliver
        legacy_ops: list[str] = []

        def _legacy_plugin(_ch: Channel, action: str, _payload: dict[str, Any]) -> dict[str, Any]:
            legacy_ops.append(action)
            if action != "channel.deliver":
                raise RuntimeError("[UNSUPPORTED_OPERATION] unsupported")
            return {"ok": True, "result": {"providerMessageId": "legacy-deliv-1", "state": "accepted"}}

        ch_obj = get_channel(self.conn, "ch-noupd")
        assert ch_obj is not None
        dummy_env = Envelope(
            message_id="m-pro", thread_id="t1", root_id="m-pro", correlation_id="c1", causation_id=None, in_reply_to=None,
            kind="chat.reply", sender_endpoint="lead:lead-alpha", target_endpoint="channel:ch-noupd",
            content={"text": "proactive notice"}, origin={}, reply_route={}, source_namespace="s", idempotency_key="k",
            payload_hash="h", reply_policy="no_reply", hop=0, created_at_ms=now_ms(),
        )
        dummy_del = Delivery(
            delivery_id="d-pro", message_id="m-pro", target_endpoint="channel:ch-noupd", destination_key="channel:ch-noupd",
            binding_id=None, binding_revision=None, route={"conversationId": "c-pro"}, state="submitted",
            attempt_count=1, created_at_ms=now_ms(), updated_at_ms=now_ms(),
        )
        rcpt = deliver_outbound_via_port(
            self.conn, self.home, None, ch_obj, dummy_del, dummy_env, {"conversationId": "c-pro"}, action_handler=_legacy_plugin,
        )
        self.assertTrue(rcpt.ok)
        self.assertEqual(rcpt.provider_message_id, "legacy-deliv-1")
        self.assertEqual(legacy_ops, ["channel.send", "channel.deliver"])

    # 4. Placeholder Fail-Open, update proactive_fallback (no duplicate send), and update exception degradation
    def test_placeholder_fail_open_proactive_fallback_and_update_degradation(self) -> None:
        # 4a: Exception during placeholder emission never blocks accept; reply still works
        calls_a: list[str] = []

        def _err_placeholder(_ch: Channel, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            calls_a.append(action)
            if action == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": True}}}
            if action == "channel.reply" and payload.get("done") is False:
                raise RuntimeError("ipc unreachable")
            return {"ok": True, "result": {"outbound_message_id": "final-ok-a", "state": "accepted"}}

        dlv_a = PluginChannelDeliverer()
        dlv_a.register_port_handler("ch-err", _err_placeholder)
        center_a, _, _ = self._make_center(channel_id="ch-err", plugin_id="builtin.err", deliverer=dlv_a)
        gw_a = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-err")
        ing_a = center_a.ingest(
            gw_a, InboundEvent(channel_id="ch-err", external_message_id="ext-a", conversation_id="c-a", sender_id="u1", text="go"), conn=self.conn,
        )
        self.assertEqual(ing_a.state, "accepted")
        in_del_a = get_delivery(self.conn, ing_a.delivery_id)
        assert in_del_a is not None
        self.assertNotIn("placeholderMessageId", in_del_a.route)
        rep_a = center_a.reply(ADMIN, ReplyRequest(request_id=ing_a.correlation_id, text="done a"), conn=self.conn)
        self.assertTrue(rep_a.ok)
        self.assertEqual([a for a in calls_a if a not in ("channel.get_chat", "channel.get_user", "channel.list_owners")], ["channel.describe", "channel.reply", "channel.reply"])

        # 4b: placeholder reply returning proactive_fallback does NOT store placeholderMessageId
        def _proactive_fb(_ch: Channel, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            if action == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": True}}}
            if action == "channel.reply" and payload.get("done") is False:
                return {"ok": True, "result": {"outbound_message_id": "pro-1", "mode": "proactive_fallback"}}
            return {"ok": True, "result": {"outbound_message_id": "final-ok-b", "state": "accepted"}}

        dlv_b = PluginChannelDeliverer()
        dlv_b.register_port_handler("ch-profb", _proactive_fb)
        center_b, _, _ = self._make_center(channel_id="ch-profb", plugin_id="builtin.profb", deliverer=dlv_b)
        gw_b = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-profb")
        ing_b = center_b.ingest(
            gw_b, InboundEvent(channel_id="ch-profb", external_message_id="ext-b", conversation_id="c-b", sender_id="u1", text="go"), conn=self.conn,
        )
        in_del_b = get_delivery(self.conn, ing_b.delivery_id)
        assert in_del_b is not None
        self.assertNotIn("placeholderMessageId", in_del_b.route)
        rep_b = center_b.reply(ADMIN, ReplyRequest(request_id=ing_b.correlation_id, text="done b"), conn=self.conn)
        self.assertTrue(rep_b.ok)

        # 4c: channel.update returning ok=True + mode="proactive_fallback" (gateway restart) succeeds with NO duplicate send!
        calls_restart: list[tuple[str, Any]] = []

        def _update_proactive_fallback(_ch: Channel, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            calls_restart.append((action, payload.get("done")))
            if action == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": True}}}
            if action == "channel.reply" and payload.get("done") is False:
                return {"ok": True, "result": {"outbound_message_id": "stream-before-restart", "mode": "stream"}}
            if action == "channel.update":
                return {"ok": True, "result": {"outbound_message_id": "proactive-after-restart", "mode": "proactive_fallback", "state": "accepted"}}
            raise AssertionError(f"Unexpected duplicate call after update proactive_fallback: {action}")

        dlv_r = PluginChannelDeliverer()
        dlv_r.register_port_handler("ch-restart", _update_proactive_fallback)
        center_r, _, _ = self._make_center(channel_id="ch-restart", plugin_id="builtin.restart", deliverer=dlv_r)
        gw_r = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-restart")
        ing_r = center_r.ingest(
            gw_r, InboundEvent(channel_id="ch-restart", external_message_id="ext-r", conversation_id="c-r", sender_id="u1", text="go"), conn=self.conn,
        )
        rep_r = center_r.reply(ADMIN, ReplyRequest(request_id=ing_r.correlation_id, text="delivered via update fallback"), conn=self.conn)
        self.assertTrue(rep_r.ok)
        self.assertEqual(
            [c for c in calls_restart if c[0] not in ("channel.get_chat", "channel.get_user", "channel.list_owners")],
            [("channel.describe", None), ("channel.reply", False), ("channel.update", True)],
        )

        # 4d: channel.update returns unsupported/expired -> degrades once to channel.reply(done=True)
        calls_c: list[tuple[str, Any]] = []

        def _update_fails(_ch: Channel, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            calls_c.append((action, payload.get("done")))
            if action == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": True}}}
            if action == "channel.reply" and payload.get("done") is False:
                return {"ok": True, "result": {"outbound_message_id": "stream-exp", "mode": "stream"}}
            if action == "channel.update":
                raise KernelError("PLACEHOLDER_EXPIRED", "stream expired")
            return {"ok": True, "result": {"outbound_message_id": "fallback-reply-1", "state": "accepted"}}

        dlv_c = PluginChannelDeliverer()
        dlv_c.register_port_handler("ch-upd-fail", _update_fails)
        center_c, _, _ = self._make_center(channel_id="ch-upd-fail", plugin_id="builtin.updfail", deliverer=dlv_c)
        gw_c = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-upd-fail")
        ing_c = center_c.ingest(
            gw_c, InboundEvent(channel_id="ch-upd-fail", external_message_id="ext-c", conversation_id="c-c", sender_id="u1", text="go"), conn=self.conn,
        )
        rep_c = center_c.reply(ADMIN, ReplyRequest(request_id=ing_c.correlation_id, text="recovered reply"), conn=self.conn)
        self.assertTrue(rep_c.ok)
        self.assertEqual(
            [c for c in calls_c if c[0] not in ("channel.get_chat", "channel.get_user", "channel.list_owners")],
            [("channel.describe", None), ("channel.reply", False), ("channel.update", True), ("channel.reply", True)],
        )
        in_del_c = get_delivery(self.conn, ing_c.delivery_id)
        assert in_del_c is not None
        self.assertTrue(in_del_c.route.get("placeholderClosed"))

    # 5. reconcile_stale timeout/failure finalizes open placeholder exactly once
    def test_reconcile_stale_finalizes_placeholder_once(self) -> None:
        updates: list[dict[str, Any]] = []

        def _port_handler(_ch: Channel, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            if action == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": True}}}
            if action == "channel.reply" and payload.get("done") is False:
                return {"ok": True, "result": {"outbound_message_id": "stream-timeout-1", "mode": "stream"}}
            if action == "channel.update":
                updates.append(dict(payload))
                return {"ok": True, "result": {"outbound_message_id": payload["outbound_message_id"], "mode": "stream"}}
            return {"ok": True, "result": {}}

        dlv = PluginChannelDeliverer()
        dlv.register_port_handler("ch-port", _port_handler)
        drv = _AsyncAcceptDriver(reconcile_state="failed")
        center, _, _ = self._make_center(driver=drv, deliverer=dlv)

        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-port")
        t0 = now_ms()
        ing = center.ingest(
            gw, InboundEvent(channel_id="ch-port", external_message_id="ext-to-1", conversation_id="grp-to", sender_id="u1", text="slow task"),
            conn=self.conn, now_ms_val=t0,
        )
        self.assertEqual(ing.state, "accepted")
        self.assertEqual(len(updates), 0)

        rec = center.reconcile_stale(conn=self.conn, now_ms_val=t0 + 60_000)
        self.assertEqual(rec["reconciledFailed"], 1)
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["chat_id"], "grp-to")
        self.assertEqual(updates[0]["outbound_message_id"], "stream-timeout-1")
        self.assertEqual(updates[0]["content"]["text"], PLACEHOLDER_FAILED_TEXT)
        self.assertTrue(updates[0]["done"])

        in_del = get_delivery(self.conn, ing.delivery_id)
        assert in_del is not None
        self.assertTrue(in_del.route.get("placeholderClosed"))

        again = finalize_failed_placeholder(self.conn, self.home, in_del, err_code="INVOCATION_TIMEOUT", deliverer=dlv)
        self.assertFalse(again["closed"])
        self.assertEqual(again["reason"], "no_open_placeholder")
        self.assertEqual(len(updates), 1)

    # 6. End-to-end wecom-notifier subprocess against mock HTTP server (v1.1 endpoints + legacy 404 fallback)
    def test_wecom_notifier_e2e_v1_endpoints_and_legacy_404_fallback(self) -> None:
        sync_plugins(self.home)

        srv_v1 = _MockWecomChannelServer("tok-v1-e2e", legacy_404=False)
        cfg_v1 = self.home / "wecom-v1.json"
        cfg_v1.write_text(json.dumps({"ipc_host": "127.0.0.1", "ipc_port": srv_v1.port, "ipc_token": "tok-v1-e2e"}), encoding="utf-8")
        try:
            isolated_env = {"WB_WECOM_CONFIG_DIR": str(self.home / "no-default"), "DEV_LEAD_WECOM_CONFIG": "", "DEV_LEAD_WECOM_IPC_URL": "", "DEV_LEAD_WECOM_NOTIFY": ""}
            with mock.patch.dict(os.environ, isolated_env):
                drv = _AsyncAcceptDriver()
                center = MessageCenter(self.home, runtime_manager=RuntimeManager(drivers={"codex": drv}), dispatch_on_write=True)
                center.register_channel(
                    ADMIN, channel_id="wecom-v1", plugin_id="builtin.wecom-notifier", account_ref="bot-v1",
                    config={"configPath": str(cfg_v1)}, conn=self.conn,
                )
                center.bind_channel(ADMIN, channel_id="wecom-v1", lead_name="lead-alpha", match={"default": True}, conn=self.conn)

                gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-v1")
                ing = center.ingest(
                    gw,
                    InboundEvent(
                        channel_id="wecom-v1", external_message_id="wx-v1-in-1", conversation_id="wrGroupV1",
                        sender_id="rayyyduan", conversation_type="group", text="查一下构建状态", is_mention=True,
                    ),
                    conn=self.conn,
                )
                self.assertEqual(ing.state, "accepted")
                in_del = get_delivery(self.conn, ing.delivery_id)
                assert in_del is not None
                stream_id = in_del.route.get("placeholderMessageId")
                self.assertTrue(str(stream_id).startswith("stream-"), in_del.route)

                rep = center.reply(ADMIN, ReplyRequest(request_id=ing.correlation_id, text="构建全部通过！"), conn=self.conn)
                self.assertTrue(rep.ok)
                self.assertEqual(rep.state, "accepted")

                outbound_reqs = [r for r in srv_v1.requests if r["path"] not in ("/v1/channels/get_chat", "/v1/channels/get_user", "/v1/channels/list_owners", "/v1/channels/owners")]
                paths = [(r["method"], r["path"]) for r in outbound_reqs]
                self.assertEqual(paths, [("GET", "/v1/channels/capabilities"), ("POST", "/v1/channels/reply"), ("POST", "/v1/channels/update")])
                self.assertEqual(outbound_reqs[1]["body"]["done"], False)
                self.assertEqual(outbound_reqs[1]["body"]["chat_id"], "wrGroupV1")
                self.assertEqual(outbound_reqs[1]["body"]["inbound_message_id"], "wx-v1-in-1")
                self.assertEqual(outbound_reqs[2]["body"]["done"], True)
                self.assertEqual(outbound_reqs[2]["body"]["chat_id"], "wrGroupV1")
                self.assertEqual(outbound_reqs[2]["body"]["outbound_message_id"], stream_id)
                self.assertIn("构建全部通过！", outbound_reqs[2]["body"]["content"]["text"])

            # Direct channel.send + missing chat_id fail-closed + reply missing inbound_message_id degrades to /v1/channels/send
            send_resp = self._invoke_wecom_plugin(
                {"protocolVersion": "1.0", "operation": "channel.send", "payload": {"chat_id": "wrGroupV1", "content": {"text": "主动推送", "attachments": [{"type": "file", "path": "/a.txt"}]}}},
                cfg_v1,
            )
            self.assertTrue(send_resp["ok"], send_resp)
            self.assertEqual(srv_v1.requests[-1]["path"], "/v1/channels/send")
            self.assertEqual(srv_v1.requests[-1]["body"]["chat_id"], "wrGroupV1")
            self.assertEqual(srv_v1.requests[-1]["body"]["content"]["attachments"], [{"type": "file", "path": "/a.txt"}])

            no_chat = self._invoke_wecom_plugin({"protocolVersion": "1.0", "operation": "channel.send", "payload": {"content": {"text": "no chat"}}}, cfg_v1)
            self.assertFalse(no_chat["ok"])
            self.assertEqual(no_chat["errorCode"], "INVALID_DESTINATION")

            rep_no_in = self._invoke_wecom_plugin(
                {"protocolVersion": "1.0", "operation": "channel.reply", "payload": {"chat_id": "wrGroupV1", "content": {"text": "缺 inbound 降级 send"}, "done": True}},
                cfg_v1,
            )
            self.assertTrue(rep_no_in["ok"], rep_no_in)
            self.assertEqual(srv_v1.requests[-1]["path"], "/v1/channels/send")
        finally:
            srv_v1.close()

        # 6b. Legacy gateway returning HTTP 404 for /v1/channels/*
        srv_old = _MockWecomChannelServer("tok-legacy", legacy_404=True)
        cfg_old = self.home / "wecom-old.json"
        cfg_old.write_text(json.dumps({"ipc_host": "127.0.0.1", "ipc_port": srv_old.port, "ipc_token": "tok-legacy"}), encoding="utf-8")
        try:
            r_send = self._invoke_wecom_plugin(
                {"protocolVersion": "1.0", "operation": "channel.send", "payload": {"chat_id": "wrOld", "content": {"text": "旧网关主动发"}}}, cfg_old,
            )
            self.assertTrue(r_send["ok"], r_send)
            self.assertEqual(r_send["result"]["fallback"], "send_report")
            self.assertEqual([r["path"] for r in srv_old.requests[-2:]], ["/v1/channels/send", "/v1/send/report"])

            r_rep_done = self._invoke_wecom_plugin(
                {"protocolVersion": "1.0", "operation": "channel.reply", "payload": {"chat_id": "wrOld", "inbound_message_id": "m1", "content": {"text": "旧网关回复"}, "done": True}}, cfg_old,
            )
            self.assertTrue(r_rep_done["ok"], r_rep_done)
            self.assertEqual(r_rep_done["result"]["fallback"], "send_report")
            self.assertEqual([r["path"] for r in srv_old.requests[-2:]], ["/v1/channels/reply", "/v1/send/report"])

            before_count = len(srv_old.requests)
            r_rep_ph = self._invoke_wecom_plugin(
                {"protocolVersion": "1.0", "operation": "channel.reply", "payload": {"chat_id": "wrOld", "inbound_message_id": "m1", "content": {"text": PLACEHOLDER_TEXT}, "done": False}}, cfg_old,
            )
            self.assertFalse(r_rep_ph["ok"])
            self.assertEqual(r_rep_ph["errorCode"], "HTTP_404")
            self.assertEqual([r["path"] for r in srv_old.requests[before_count:]], ["/v1/channels/reply"])

            before_upd = len(srv_old.requests)
            r_upd = self._invoke_wecom_plugin(
                {"protocolVersion": "1.0", "operation": "channel.update", "payload": {"chat_id": "wrOld", "outbound_message_id": "s-1", "content": {"text": "刷新"}, "done": True}}, cfg_old,
            )
            self.assertFalse(r_upd["ok"])
            self.assertEqual(r_upd["errorCode"], "HTTP_404")
            self.assertEqual([r["path"] for r in srv_old.requests[before_upd:]], ["/v1/channels/update"])

            r_desc = self._invoke_wecom_plugin({"protocolVersion": "1.0", "operation": "channel.describe", "config": {}}, cfg_old)
            self.assertTrue(r_desc["ok"])
            self.assertEqual(r_desc["result"]["capabilitiesSource"], "static_fallback")
            self.assertEqual(r_desc["result"]["portCapabilities"], {"update": True, "get_messages": True, "card": True})
        finally:
            srv_old.close()

    # 7. Adversarial regressions from T38 review: P1-1, P1-2, P2-1, P2-2, P3
    def test_review_regressions_update_errors_404_business_code_and_state_races(self) -> None:
        ch = Channel(channel_id="ch-adv", plugin_id="builtin.adv", account_ref="a", config={}, enabled=True)
        dummy_env = Envelope(
            message_id="msg-out-adv", thread_id="t1", root_id="msg-in-adv", correlation_id="c1", causation_id=None, in_reply_to=None,
            kind="chat.reply", sender_endpoint="lead:lead-alpha", target_endpoint="channel:ch-adv",
            content={"text": "final text"}, origin={}, reply_route={}, source_namespace="s", idempotency_key="k",
            payload_hash="h", reply_policy="no_reply", hop=0, created_at_ms=now_ms(),
        )
        dummy_del = Delivery(
            delivery_id="d-out-adv", message_id="msg-out-adv", target_endpoint="channel:ch-adv", destination_key="channel:ch-adv",
            binding_id=None, binding_revision=None, route={"conversationId": "c-adv"}, state="submitted",
            attempt_count=1, created_at_ms=now_ms(), updated_at_ms=now_ms(),
        )
        base_route = {"conversationId": "c-adv", "placeholderMessageId": "stream-99", "inboundMessageId": "ext-99"}

        # P1-1: IPC_TIMEOUT, TimeoutError, HTTP_503, HTTP_403 MUST NOT swallow error into duplicate channel.reply
        for exc_obj, exp_state, exp_code in (
            (KernelError("IPC_TIMEOUT", "[IPC_TIMEOUT] timed out"), "unknown", "IPC_TIMEOUT"),
            (TimeoutError("subprocess timed out"), "unknown", "CHANNEL_TIMEOUT"),
            (KernelError("HTTP_503", "[HTTP_503] ws disconnected"), "retry_wait", "HTTP_503"),
            (KernelError("HTTP_403", "[HTTP_403] forbidden path"), "failed", "HTTP_403"),
        ):
            clear_capabilities_cache()
            seen_ops: list[str] = []

            def _h(_ch: Channel, action: str, _p: dict[str, Any], _err: Exception = exc_obj) -> dict[str, Any]:
                seen_ops.append(action)
                if action == "channel.describe":
                    return {"ok": True, "result": {"portCapabilities": {"update": True}}}
                if action == "channel.update":
                    raise _err
                raise AssertionError(f"Must not fall back to {action} on {_err!r}")

            rcpt = deliver_outbound_via_port(self.conn, self.home, None, ch, dummy_del, dummy_env, dict(base_route), action_handler=_h)
            self.assertFalse(rcpt.ok)
            self.assertEqual(rcpt.state, exp_state)
            self.assertEqual(rcpt.error_code, exp_code)
            self.assertEqual(seen_ops, ["channel.describe", "channel.update"])

        # P1-1: Explicit unsupported/missing-route errors DO degrade once to channel.reply
        for ok_fb_err in (KernelError("UNSUPPORTED_ACTION", "unsupported"), KernelError("HTTP_404", "not found")):
            clear_capabilities_cache()
            seen_ops_fb: list[str] = []

            def _h_fb(_ch: Channel, action: str, _p: dict[str, Any], _err: Exception = ok_fb_err) -> dict[str, Any]:
                seen_ops_fb.append(action)
                if action == "channel.describe":
                    return {"ok": True, "result": {"portCapabilities": {"update": True}}}
                if action == "channel.update":
                    raise _err
                return {"ok": True, "result": {"outbound_message_id": "fb-1", "state": "accepted"}}

            rcpt_fb = deliver_outbound_via_port(self.conn, self.home, None, ch, dummy_del, dummy_env, dict(base_route), action_handler=_h_fb)
            self.assertTrue(rcpt_fb.ok)
            self.assertEqual(seen_ops_fb, ["channel.describe", "channel.update", "channel.reply"])

        # P1-2 & P3: HTTP 404 with business code=FILE_NOT_FOUND MUST NOT fallback to /v1/send/report; ok=False reads `code`
        srv_biz = _MockWecomChannelServer("tok-biz", legacy_404=False)
        srv_biz.business_404_code = "FILE_NOT_FOUND"
        cfg_biz = self.home / "wecom-biz.json"
        cfg_biz.write_text(json.dumps({"ipc_host": "127.0.0.1", "ipc_port": srv_biz.port, "ipc_token": "tok-biz"}), encoding="utf-8")
        try:
            r_s = self._invoke_wecom_plugin(
                {"protocolVersion": "1.0", "operation": "channel.send", "payload": {"chat_id": "wr1", "content": {"text": "带附件", "attachments": [{"type": "image", "path": "/no/such.png"}]}}},
                cfg_biz,
            )
            self.assertFalse(r_s["ok"])
            self.assertEqual(r_s["errorCode"], "FILE_NOT_FOUND")
            self.assertEqual([r["path"] for r in srv_biz.requests], ["/v1/channels/send"])

            r_r = self._invoke_wecom_plugin(
                {"protocolVersion": "1.0", "operation": "channel.reply", "payload": {"chat_id": "wr1", "inbound_message_id": "m1", "content": {"text": "带附件回复", "attachments": [{"type": "image", "path": "/no/such.png"}]}, "done": True}},
                cfg_biz,
            )
            self.assertFalse(r_r["ok"])
            self.assertEqual(r_r["errorCode"], "FILE_NOT_FOUND")
            self.assertEqual([r["path"] for r in srv_biz.requests[-1:]], ["/v1/channels/reply"])

            # P3: HTTP 200 ok=false with `code` field surfaces `code`
            srv_biz.business_404_code = ""
            srv_biz.ok_false_code = "RATE_LIMITED"
            r_okf = self._invoke_wecom_plugin(
                {"protocolVersion": "1.0", "operation": "channel.send", "payload": {"chat_id": "wr1", "content": {"text": "hi"}}},
                cfg_biz,
            )
            self.assertFalse(r_okf["ok"])
            self.assertEqual(r_okf["errorCode"], "RATE_LIMITED")
        finally:
            srv_biz.close()

        # P2-1: completed/failed delivery guards on emit_placeholder_frame, finalize_failed_placeholder & enrich_reply_outbound_route
        dlv = PluginChannelDeliverer()
        dlv.register_port_handler("ch-port", lambda _c, a, _p: {"ok": True, "result": {"portCapabilities": {"update": True}}} if a == "channel.describe" else {"ok": True, "result": {"outbound_message_id": "orphan-1", "mode": "stream"}})
        center, _, _ = self._make_center(deliverer=dlv)
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-port")
        ing = center.ingest(gw, InboundEvent(channel_id="ch-port", external_message_id="ext-race-1", conversation_id="grp-r", sender_id="u1", text="hi"), conn=self.conn)
        rep = center.reply(ADMIN, ReplyRequest(request_id=ing.correlation_id, text="fast reply"), conn=self.conn)
        self.assertTrue(rep.ok)
        done_del = get_delivery(self.conn, ing.delivery_id)
        assert done_del is not None
        self.assertEqual(done_del.state, "completed")
        status = center.status(ADMIN, ing.correlation_id, conn=self.conn)
        self.assertEqual(emit_placeholder_frame(self.conn, self.home, done_del, status.envelope, deliverer=dlv), {"emitted": False, "reason": "state_completed"})
        self.assertEqual(finalize_failed_placeholder(self.conn, self.home, done_del, err_code="LATE", deliverer=dlv), {"closed": False, "reason": "already_completed"})

        failed_orig = Delivery(
            delivery_id="d-failed", message_id="msg-in-f", target_endpoint="lead:lead-alpha", destination_key="lead:lead-alpha",
            binding_id=None, binding_revision=None, route={"placeholderMessageId": "stream-dead", "placeholderClosed": False},
            state="failed", attempt_count=1, created_at_ms=now_ms(), updated_at_ms=now_ms(),
        )
        # P2-1 + P2-2: failed orig_delivery omits placeholderMessageId; missing external ID omits inboundMessageId (no fallback to internal msg-xxx)
        internal_only_env = Envelope(
            message_id="msg-internal-123", thread_id="t1", root_id="msg-internal-123", correlation_id="c-int",
            causation_id=None, in_reply_to=None, kind="chat.request", sender_endpoint="lead:other", target_endpoint="lead:lead-alpha",
            content={"text": "internal"}, origin={"actorType": "lead_session"}, reply_route={"channelId": "ch-adv", "destination": "c-adv"},
            source_namespace="s", idempotency_key="k-int", payload_hash="h", reply_policy="reply_expected", hop=0, created_at_ms=now_ms(),
        )
        enriched = enrich_reply_outbound_route({"channelId": "ch-adv", "destination": "c-adv"}, internal_only_env, failed_orig)
        self.assertNotIn("placeholderMessageId", enriched)
        self.assertNotIn("inboundMessageId", enriched)
        self.assertNotIn("replyToMessageId", enriched)


if __name__ == "__main__":
    unittest.main()
