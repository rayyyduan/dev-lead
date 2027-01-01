#!/usr/bin/env python3
"""Comprehensive tests for T41 adapter-managed owner resolution & TTL cache sync.

Covers:
1. `channel.list_owners` (`owners` primary + `owner_ids` compat) auto-syncs `mc_owners`,
   enabling zero-manual pure 7-field v1 & `card_action` inbound owner resolution (ignoring spoofed fields)
2. Adapter revocation + TTL expiry automatically removes stale `adapter_cache` rows while preserving
   manual `note != 'adapter_cache'` rows (never deleting or downgrading manual rows)
3. Fallback to `channel.get_user(is_owner: true/false)` when `list_owners` is unavailable,
   reusing `ensure_user_cached` without duplicate RPC calls
4. Cross-channel composite-key isolation: channel A owner never leaks into channel B
5. Strict Fail-Closed when adapter is offline, times out, is unsupported, or returns malformed/non-bool values
6. `wecom-notifier` local mock HTTP E2E for `POST /v1/channels/list_owners`, 404 fallback `GET /v1/channels/owners`,
   `POST /v1/channels/get_user` (`is_owner` strict bool passthrough), and 3-key `portCapabilities`
"""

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

from core.schema import open_db
from core.store import claim_owner, upsert_instance
from core.utils import now_ms
from runtime.drivers.base import (
    CancellationReceipt,
    ExecutionTarget,
    InvocationRequest,
    InvocationStatus,
    RuntimeCapabilities,
    SessionRef,
    SessionState,
    SubmissionReceipt,
)
from runtime.drivers.manager import RuntimeManager
from runtime.message_center import ActorContext, MessageCenter, PluginChannelDeliverer
from runtime.message_center.channel_port import clear_capabilities_cache
from runtime.message_center.directory_store import is_channel_owner, list_owners, upsert_owner
from runtime.message_center.inbound_v1 import parse_card_action_payload, parse_v1_inbound_payload
from runtime.message_center.models import Channel
from runtime.message_center.owner_resolver import (
    ADAPTER_CACHE_NOTE,
    clear_owner_resolver_cache,
    resolve_channel_owner,
)
from runtime.message_center.store import get_channel, get_message
from runtime.plugins import sync_plugins

PLUGIN_SCRIPT = REPO_ROOT / "plugins" / "builtin" / "wecom-notifier" / "bin" / "run.py"
ADMIN = ActorContext(actor_type="admin", authenticated=True)


class _RecordingDriver:
    harness = "codex"

    def __init__(self) -> None:
        self.submitted: list[InvocationRequest] = []

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(harness=self.harness, active_wake=True, passive_receive=True, explicit_reply=True)

    def can_handle(self, target: ExecutionTarget) -> bool:
        return True

    def inspect(self, session: SessionRef) -> SessionState:
        return SessionState(session_id=session.session_id, state="running")

    def submit(self, request: InvocationRequest) -> SubmissionReceipt:
        self.submitted.append(request)
        return SubmissionReceipt(ok=True, state="accepted", host_turn_id=f"turn-{uuid.uuid4().hex[:8]}")

    def cancel(self, invocation_id: str) -> CancellationReceipt:
        return CancellationReceipt(ok=True, cancelled=True)

    def reconcile(
        self, invocation_id: str, *, session_id: str = "", runtime_id: str = "", runtime_epoch: int = 0,
    ) -> InvocationStatus:
        return InvocationStatus(invocation_id=invocation_id, state="running")


class _MockWecomOwnerServer:
    """Loopback mock server for `POST /v1/channels/list_owners`, `GET /v1/channels/owners`, `POST /v1/channels/get_user`."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.requests: list[dict[str, Any]] = []
        self.owners_payload: dict[str, Any] = {"ok": True, "owners": ["T49500020A"]}
        self.post_list_404 = False
        self.get_owners_404 = False
        self.users: dict[str, dict[str, Any]] = {
            "T49500020A": {"ok": True, "sender_id": "T49500020A", "name": "主理人", "is_owner": True},
            "u_member": {"ok": True, "sender_id": "u_member", "name": "成员甲", "is_owner": False},
            "u_no_flag": {"ok": True, "sender_id": "u_no_flag", "name": "无标记"},
            "u_bad_str": {"ok": True, "sender_id": "u_bad_str", "name": "字符串伪造", "is_owner": "true"},
            "u_bad_int": {"ok": True, "sender_id": "u_bad_int", "name": "整数伪造", "is_owner": 1},
            "u_bad_none": {"ok": True, "sender_id": "u_bad_none", "name": "空值", "is_owner": None},
        }
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _authed(self) -> bool:
                if self.headers.get("Authorization") != f"Bearer {parent.token}":
                    self._send(401, {"ok": False, "error": "unauthorized"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if not self._authed():
                    return
                parent.requests.append({"method": "GET", "path": self.path})
                if self.path == "/v1/channels/capabilities":
                    self._send(200, {"ok": True, "capabilities": {"update": True, "get_messages": True, "card": True}})
                    return
                if self.path == "/v1/channels/owners":
                    if parent.get_owners_404:
                        self._send(404, {"ok": False, "error": "not found"})
                        return
                    self._send(200, parent.owners_payload)
                    return
                self._send(404, {"ok": False, "error": "unknown path"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._authed():
                    return
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
                parent.requests.append({"method": "POST", "path": self.path, "body": body})
                if self.path == "/v1/channels/list_owners":
                    if parent.post_list_404:
                        self._send(404, {"ok": False, "error": "not found"})
                        return
                    self._send(200, parent.owners_payload)
                    return
                if self.path == "/v1/channels/get_user":
                    sid = str(body.get("sender_id") or "")
                    if sid in parent.users:
                        self._send(200, parent.users[sid])
                    else:
                        self._send(404, {"ok": False, "code": "USER_NOT_FOUND", "error": "unknown user"})
                    return
                if self.path == "/v1/channels/get_chat":
                    self._send(200, {"ok": True, "chat_id": str(body.get("chat_id") or ""), "name": "企微测试群"})
                    return
                self._send(404, {"ok": False, "error": "unknown path"})

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._srv.server_address[1])
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


class TestAdapterOwners(unittest.TestCase):
    def setUp(self) -> None:
        clear_capabilities_cache()
        clear_owner_resolver_cache()
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-t41-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)
        upsert_instance(self.conn, self.home, "lead-alpha", role="lead")
        upsert_instance(self.conn, self.home, "lead-beta", role="lead")
        claim_owner(self.conn, self.home, "lead-alpha", "sess-alpha", harness="codex")
        claim_owner(self.conn, self.home, "lead-beta", "sess-beta", harness="codex")

    def tearDown(self) -> None:
        self.conn.close()
        clear_capabilities_cache()
        clear_owner_resolver_cache()
        self._tmp.cleanup()

    def _make_center(
        self,
        *,
        channels: tuple[tuple[str, str, str], ...] = (("ch-a", "builtin.wecom-notifier", "lead-alpha"),),
        port_handlers: dict[str, Any] | None = None,
        dispatch_on_write: bool = True,
    ) -> tuple[MessageCenter, _RecordingDriver, PluginChannelDeliverer]:
        drv = _RecordingDriver()
        dlv = PluginChannelDeliverer()
        for cid, fn in (port_handlers or {}).items():
            dlv.register_port_handler(cid, fn)
        center = MessageCenter(
            self.home,
            runtime_manager=RuntimeManager(drivers={"codex": drv}),
            channel_deliverer=dlv,
            dispatch_on_write=dispatch_on_write,
        )
        for cid, pid, lead in channels:
            center.register_channel(ADMIN, channel_id=cid, plugin_id=pid, account_ref=f"acct-{cid}", conn=self.conn)
            center.bind_channel(ADMIN, channel_id=cid, lead_name=lead, match={"default": True}, conn=self.conn)
        return center, drv, dlv

    def _invoke_wecom(self, req: dict[str, Any], cfg_path: Path) -> dict[str, Any]:
        env = {**os.environ, "DEV_LEAD_WECOM_CONFIG": str(cfg_path), "DEV_LEAD_WECOM_NOTIFY": "1"}
        env.pop("DEV_LEAD_WECOM_IPC_URL", None)
        proc = subprocess.run(
            [sys.executable, str(PLUGIN_SCRIPT)],
            input=json.dumps(req, ensure_ascii=False),
            text=True, capture_output=True, timeout=10, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    # 1. list_owners auto-sync -> zero-manual pure 7-field v1 & card_action inbound
    def test_list_owners_auto_sync_zero_manual_v1_and_card_action(self) -> None:
        calls: list[str] = []

        def _port_h(_ch: Channel, op: str, payload: dict[str, Any]) -> dict[str, Any]:
            calls.append(op)
            if op == "channel.list_owners":
                return {"ok": True, "result": {"ok": True, "owners": ["T49500020A"]}}
            if op == "channel.get_user":
                return {"ok": True, "result": {"ok": True, "sender_id": payload["sender_id"], "name": "用户"}}
            if op == "channel.get_chat":
                return {"ok": True, "result": {"ok": True, "chat_id": payload["chat_id"], "name": "研发群"}}
            return {"ok": True, "result": {"portCapabilities": {"update": False}}}

        center, drv, _ = self._make_center(port_handlers={"ch-a": _port_h})
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-a")
        t0 = 1_000_000

        # Zero manual mc_owners rows initially
        self.assertEqual(list_owners(self.conn, "ch-a"), [])

        # Pure 7-field v1 from T49500020A -> auto-synced is_owner=True
        ev_owner = parse_v1_inbound_payload(
            {
                "chat_id": "grp-1", "chat_type": "group", "message_id": "m-1",
                "sender_id": "T49500020A", "mentioned": True, "content": {"text": "查一下状态"},
            },
            "ch-a",
        )
        ing1 = center.ingest(gw, ev_owner, conn=self.conn, now_ms_val=t0)
        env1 = get_message(self.conn, ing1.message_id)
        assert env1 is not None
        self.assertIs(env1.origin["isOwner"], True)
        self.assertIs(env1.content["metadata"]["is_owner"], True)
        self.assertIs(json.loads(drv.submitted[-1].prompt.splitlines()[-1])["owner"], True)

        rows = list_owners(self.conn, "ch-a")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sender_id"], "T49500020A")
        self.assertEqual(rows[0]["note"], ADAPTER_CACHE_NOTE)
        self.assertEqual(calls.count("channel.list_owners"), 1)

        # Other member (even with spoofed is_owner=True in raw payload) within TTL -> is_owner=False, 0 extra list_owners
        ev_other = parse_v1_inbound_payload(
            {
                "chat_id": "grp-1", "chat_type": "group", "message_id": "m-2",
                "sender_id": "u_colleague", "mentioned": True, "content": {"text": "我也问一句"},
                "is_owner": True,
            },
            "ch-a",
        )
        ing2 = center.ingest(gw, ev_other, conn=self.conn, now_ms_val=t0 + 5_000)
        env2 = get_message(self.conn, ing2.message_id)
        assert env2 is not None
        self.assertIs(env2.origin["isOwner"], False)
        self.assertEqual(calls.count("channel.list_owners"), 1)

        # Independent card_action from T49500020A -> hits unexpired adapter_cache -> is_owner=True
        card_ev = parse_card_action_payload(
            {"chat_id": "grp-1", "sender_id": "T49500020A", "message_id": "c-1", "card_action": {"event_key": "approve"}},
            "ch-a",
        )
        ing_card = center.ingest(gw, card_ev, conn=self.conn, now_ms_val=t0 + 10_000)
        env_card = get_message(self.conn, ing_card.message_id)
        assert env_card is not None
        self.assertIs(env_card.origin["isOwner"], True)
        self.assertEqual(calls.count("channel.list_owners"), 1)

    # 2. Adapter revocation removes stale adapter_cache after TTL without touching manual rows
    def test_revocation_cleans_adapter_cache_and_preserves_manual_rows(self) -> None:
        state = {"owners": ["T49500020A", "u_temp_owner", "u_manual"]}
        list_calls = 0

        def _port_h(_ch: Channel, op: str, _payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal list_calls
            if op == "channel.list_owners":
                list_calls += 1
                # Also verify `owner_ids` compatibility alias
                return {"ok": True, "result": {"ok": True, "owner_ids": list(state["owners"])}}
            return {"ok": False, "errorCode": "UNSUPPORTED_OPERATION"}

        center, _, dlv = self._make_center(port_handlers={"ch-a": _port_h}, dispatch_on_write=False)
        ch = get_channel(self.conn, "ch-a")
        assert ch is not None

        # Pre-seed a manual owner row (`note="manual_cli"`)
        upsert_owner(self.conn, "ch-a", "u_manual", display_name="手工管理员", note="manual_cli", now_ms_val=900_000)

        t0 = 1_000_000
        self.assertTrue(resolve_channel_owner(self.conn, self.home, ch, "u_temp_owner", deliverer=dlv, ttl_ms=300_000, now_ms_val=t0))
        self.assertEqual(list_calls, 1)
        # Manual row note MUST remain "manual_cli" (never downgraded to adapter_cache)
        by_sid = {r["sender_id"]: r for r in list_owners(self.conn, "ch-a")}
        self.assertEqual(by_sid["u_manual"]["note"], "manual_cli")
        self.assertEqual(by_sid["T49500020A"]["note"], ADAPTER_CACHE_NOTE)
        self.assertEqual(by_sid["u_temp_owner"]["note"], ADAPTER_CACHE_NOTE)

        # Within TTL: adapter revokes u_temp_owner & u_manual, cached row still serves until expiry
        state["owners"] = ["T49500020A"]
        self.assertTrue(resolve_channel_owner(self.conn, self.home, ch, "u_temp_owner", deliverer=dlv, ttl_ms=300_000, now_ms_val=t0 + 100_000))
        self.assertEqual(list_calls, 1)

        # After TTL: refresh revokes u_temp_owner (adapter_cache deleted -> False), keeps T49500020A, preserves manual u_manual!
        t1 = t0 + 301_000
        self.assertFalse(resolve_channel_owner(self.conn, self.home, ch, "u_temp_owner", deliverer=dlv, ttl_ms=300_000, now_ms_val=t1))
        self.assertEqual(list_calls, 2)
        self.assertFalse(is_channel_owner(self.conn, "ch-a", "u_temp_owner"))
        self.assertTrue(is_channel_owner(self.conn, "ch-a", "T49500020A"))
        self.assertTrue(is_channel_owner(self.conn, "ch-a", "u_manual"))
        self.assertTrue(resolve_channel_owner(self.conn, self.home, ch, "u_manual", deliverer=dlv, ttl_ms=300_000, now_ms_val=t1 + 1_000))

        # Manual promotion: `upsert_owner(..., note="")` on an existing `adapter_cache` row clears `adapter_cache`
        # so subsequent adapter revocation after TTL does NOT delete the promoted manual owner.
        promoted = upsert_owner(self.conn, "ch-a", "T49500020A", display_name="晋升手工owner", note="", now_ms_val=t1 + 2_000)
        self.assertEqual(promoted["note"], "")
        state["owners"] = []
        t2 = t1 + 305_000
        self.assertTrue(resolve_channel_owner(self.conn, self.home, ch, "T49500020A", deliverer=dlv, ttl_ms=300_000, now_ms_val=t2))
        # Trigger full list_owners refresh via another sender and verify promoted row survives revocation
        self.assertFalse(resolve_channel_owner(self.conn, self.home, ch, "u_stranger", deliverer=dlv, ttl_ms=300_000, now_ms_val=t2))
        self.assertTrue(is_channel_owner(self.conn, "ch-a", "T49500020A"))

    # 3. Fallback to channel.get_user (is_owner: true/false) + reuse ensure_user_cached (zero double call)
    def test_fallback_to_get_user_and_single_call_reuse_with_dispatcher(self) -> None:
        user_flags = {"u_boss": True, "u_guest": False}
        op_counts: dict[str, int] = {}

        def _port_h(_ch: Channel, op: str, payload: dict[str, Any]) -> dict[str, Any]:
            op_counts[op] = op_counts.get(op, 0) + 1
            if op == "channel.list_owners":
                return {"ok": False, "errorCode": "UNSUPPORTED_OPERATION", "error": "not implemented"}
            if op == "channel.get_user":
                sid = payload["sender_id"]
                return {"ok": True, "result": {"ok": True, "sender_id": sid, "name": f"昵称-{sid}", "is_owner": user_flags[sid]}}
            if op == "channel.get_chat":
                return {"ok": True, "result": {"ok": True, "chat_id": payload["chat_id"], "name": "单测群"}}
            return {"ok": True, "result": {"portCapabilities": {"update": False}}}

        center, drv, dlv = self._make_center(port_handlers={"ch-a": _port_h}, dispatch_on_write=True)
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-a")
        t0 = 2_000_000

        # Boss v1 inbound: list_owners fails -> falls back to get_user (is_owner=True) -> warms mc_users -> dispatcher reuses cache!
        ev_boss = parse_v1_inbound_payload(
            {"chat_id": "grp-fb", "chat_type": "group", "message_id": "m-fb-1", "sender_id": "u_boss", "mentioned": True, "content": {"text": "老板发话"}},
            "ch-a",
        )
        ing_boss = center.ingest(gw, ev_boss, conn=self.conn, now_ms_val=t0)
        env_boss = get_message(self.conn, ing_boss.message_id)
        assert env_boss is not None
        self.assertIs(env_boss.origin["isOwner"], True)
        self.assertIn("昵称-u_boss", drv.submitted[-1].prompt)
        # Strictly ONE channel.get_user call across ingest + dispatcher!
        self.assertEqual(op_counts.get("channel.get_user"), 1)

        # Guest v1 inbound: get_user returns is_owner=False
        ev_guest = parse_v1_inbound_payload(
            {"chat_id": "grp-fb", "chat_type": "group", "message_id": "m-fb-2", "sender_id": "u_guest", "mentioned": True, "content": {"text": "访客提问"}},
            "ch-a",
        )
        ing_guest = center.ingest(gw, ev_guest, conn=self.conn, now_ms_val=t0 + 1_000)
        env_guest = get_message(self.conn, ing_guest.message_id)
        assert env_guest is not None
        self.assertIs(env_guest.origin["isOwner"], False)
        self.assertEqual(op_counts.get("channel.get_user"), 2)

        # Revoke u_boss via get_user(is_owner=False) after TTL -> clears stale adapter_cache row -> False
        user_flags["u_boss"] = False
        ch = get_channel(self.conn, "ch-a")
        assert ch is not None
        self.assertFalse(resolve_channel_owner(self.conn, self.home, ch, "u_boss", deliverer=dlv, ttl_ms=300_000, now_ms_val=t0 + 400_000))
        self.assertFalse(is_channel_owner(self.conn, "ch-a", "u_boss"))

    # 4. Cross-channel composite key isolation
    def test_cross_channel_composite_key_isolation(self) -> None:
        def _handler_a(_ch: Channel, op: str, _payload: dict[str, Any]) -> dict[str, Any]:
            if op == "channel.list_owners":
                return {"ok": True, "result": {"ok": True, "owners": ["u1"]}}
            return {"ok": False, "errorCode": "UNSUPPORTED_OPERATION"}

        def _handler_b(_ch: Channel, op: str, _payload: dict[str, Any]) -> dict[str, Any]:
            if op == "channel.list_owners":
                return {"ok": True, "result": {"ok": True, "owners": ["u2"]}}
            return {"ok": False, "errorCode": "UNSUPPORTED_OPERATION"}

        center, _, _ = self._make_center(
            channels=(
                ("ch-a", "builtin.wecom-notifier", "lead-alpha"),
                ("ch-b", "builtin.wecom-notifier", "lead-beta"),
            ),
            port_handlers={"ch-a": _handler_a, "ch-b": _handler_b},
            dispatch_on_write=False,
        )
        t0 = 3_000_000
        ev_a = parse_v1_inbound_payload(
            {"chat_id": "c-a", "chat_type": "direct", "message_id": "m-iso-a", "sender_id": "u1", "mentioned": True, "content": {"text": "A通道"}},
            "ch-a",
        )
        ev_b = parse_v1_inbound_payload(
            {"chat_id": "c-b", "chat_type": "direct", "message_id": "m-iso-b", "sender_id": "u1", "mentioned": True, "content": {"text": "B通道冒充"}},
            "ch-b",
        )
        ing_a = center.ingest(ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-a"), ev_a, conn=self.conn, now_ms_val=t0)
        ing_b = center.ingest(ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-b"), ev_b, conn=self.conn, now_ms_val=t0)
        env_a = get_message(self.conn, ing_a.message_id)
        env_b = get_message(self.conn, ing_b.message_id)
        assert env_a is not None and env_b is not None
        self.assertIs(env_a.origin["isOwner"], True)
        self.assertIs(env_b.origin["isOwner"], False)

    # 5. Strict Fail-Closed on offline, timeout, malformed/non-bool responses & expired cache
    def test_strict_fail_closed_offline_timeout_malformed_and_expired_cache(self) -> None:
        mode = {"kind": "timeout"}

        def _flaky_handler(_ch: Channel, op: str, payload: dict[str, Any]) -> dict[str, Any]:
            k = mode["kind"]
            if k == "timeout":
                raise TimeoutError("adapter IPC timeout")
            if k == "offline":
                return {"ok": False, "errorCode": "IPC_UNREACHABLE", "error": "connection refused"}
            if k == "bad_owners_type":
                return {"ok": True, "result": {"ok": True, "owners": "T49500020A"}} if op == "channel.list_owners" else {"ok": False}
            if k == "bad_owners_elem":
                return {"ok": True, "result": {"ok": True, "owners": [123, None]}} if op == "channel.list_owners" else {"ok": False}
            if k == "bad_user_str":
                return {"ok": False} if op == "channel.list_owners" else {"ok": True, "result": {"ok": True, "sender_id": payload["sender_id"], "name": "x", "is_owner": "true"}}
            if k == "bad_user_int":
                return {"ok": False} if op == "channel.list_owners" else {"ok": True, "result": {"ok": True, "sender_id": payload["sender_id"], "name": "x", "is_owner": 1}}
            if k == "bad_user_none":
                return {"ok": False} if op == "channel.list_owners" else {"ok": True, "result": {"ok": True, "sender_id": payload["sender_id"], "name": "x", "is_owner": None}}
            if k == "ok_owner":
                return {"ok": True, "result": {"ok": True, "owners": ["u_cached"]}} if op == "channel.list_owners" else {"ok": False}
            return {"ok": False}

        _, _, dlv = self._make_center(port_handlers={"ch-a": _flaky_handler}, dispatch_on_write=False)
        ch = get_channel(self.conn, "ch-a")
        assert ch is not None

        t0 = 4_000_000
        for bad_mode in ("timeout", "offline", "bad_owners_type", "bad_owners_elem", "bad_user_str", "bad_user_int", "bad_user_none"):
            clear_owner_resolver_cache()
            mode["kind"] = bad_mode
            self.assertFalse(
                resolve_channel_owner(self.conn, self.home, ch, "T49500020A", deliverer=dlv, ttl_ms=300_000, now_ms_val=t0),
                msg=f"Must fail-closed for mode={bad_mode}",
            )

        # Warm unexpired cache -> adapter goes offline -> unexpired cache still serves True, expired cache fails closed (False)
        mode["kind"] = "ok_owner"
        self.assertTrue(resolve_channel_owner(self.conn, self.home, ch, "u_cached", deliverer=dlv, ttl_ms=300_000, now_ms_val=t0))
        mode["kind"] = "offline"
        self.assertTrue(resolve_channel_owner(self.conn, self.home, ch, "u_cached", deliverer=dlv, ttl_ms=300_000, now_ms_val=t0 + 100_000))
        self.assertFalse(resolve_channel_owner(self.conn, self.home, ch, "u_cached", deliverer=dlv, ttl_ms=300_000, now_ms_val=t0 + 350_000))

    # 6. wecom-notifier mock HTTP E2E (POST /list_owners, GET /owners 404 fallback, POST /get_user is_owner, MessageCenter E2E)
    def test_wecom_notifier_http_mock_e2e_owners_and_get_user(self) -> None:
        srv = _MockWecomOwnerServer("tok-t41-secret")
        cfg = self.home / "wecom-t41.json"
        cfg.write_text(json.dumps({"ipc_host": "127.0.0.1", "ipc_port": srv.port, "ipc_token": "tok-t41-secret"}), encoding="utf-8")
        try:
            # 6a. channel.describe keeps strictly 3-key portCapabilities (no `owners` key)
            desc = self._invoke_wecom({"protocolVersion": "1.0", "operation": "channel.describe"}, cfg)
            self.assertTrue(desc["ok"], desc)
            self.assertEqual(set(desc["result"]["portCapabilities"].keys()), {"update", "get_messages", "card"})

            # 6b. Primary POST /v1/channels/list_owners -> prefers `owner_ids` (fallback `owners`)
            srv.owners_payload = {"ok": True, "owner_ids": ["T49500020A"], "owners": ["u_fallback_ignored"]}
            r_list_ids = self._invoke_wecom({"protocolVersion": "1.0", "operation": "channel.list_owners"}, cfg)
            self.assertTrue(r_list_ids["ok"], r_list_ids)
            self.assertEqual(r_list_ids["result"]["owner_ids"], ["T49500020A"])
            self.assertEqual(r_list_ids["result"]["owners"], ["T49500020A"])
            self.assertEqual((srv.requests[-1]["method"], srv.requests[-1]["path"]), ("POST", "/v1/channels/list_owners"))

            # Fallback to `owners` when `owner_ids` is absent
            srv.owners_payload = {"ok": True, "owners": ["T49500020A"]}
            r_list = self._invoke_wecom({"protocolVersion": "1.0", "operation": "channel.list_owners"}, cfg)
            self.assertTrue(r_list["ok"], r_list)
            self.assertEqual(r_list["result"]["owners"], ["T49500020A"])
            self.assertEqual(r_list["result"]["owner_ids"], ["T49500020A"])
            self.assertEqual((srv.requests[-1]["method"], srv.requests[-1]["path"]), ("POST", "/v1/channels/list_owners"))

            # 6c. POST /v1/channels/list_owners 404 -> falls back to GET /v1/channels/owners
            srv.post_list_404 = True
            srv.owners_payload = {"ok": True, "owners": ["T49500020A", "u_co_owner"]}
            r_fb = self._invoke_wecom({"protocolVersion": "1.0", "operation": "channel.list_owners"}, cfg)
            self.assertTrue(r_fb["ok"], r_fb)
            self.assertEqual(r_fb["result"]["owners"], ["T49500020A", "u_co_owner"])
            self.assertEqual((srv.requests[-2]["method"], srv.requests[-2]["path"]), ("POST", "/v1/channels/list_owners"))
            self.assertEqual((srv.requests[-1]["method"], srv.requests[-1]["path"]), ("GET", "/v1/channels/owners"))

            # 6d. Both 404 -> ok=False cleanly (for upper-layer fallback)
            srv.get_owners_404 = True
            r_404 = self._invoke_wecom({"protocolVersion": "1.0", "operation": "channel.list_owners"}, cfg)
            self.assertFalse(r_404["ok"])
            self.assertEqual(r_404["errorCode"], "HTTP_404")

            # 6e. Malformed owners payload -> ok=False INVALID_IPC_RESPONSE
            srv.post_list_404 = False
            srv.owners_payload = {"ok": True, "owners": ["ok_id", 123]}
            r_bad_list = self._invoke_wecom({"protocolVersion": "1.0", "operation": "channel.list_owners"}, cfg)
            self.assertFalse(r_bad_list["ok"])
            self.assertEqual(r_bad_list["errorCode"], "INVALID_IPC_RESPONSE")

            # 6f. POST /v1/channels/get_user strict bool is_owner passthrough (omit when missing/non-bool)
            r_u_true = self._invoke_wecom({"protocolVersion": "1.0", "operation": "channel.get_user", "payload": {"sender_id": "T49500020A"}}, cfg)
            self.assertTrue(r_u_true["ok"])
            self.assertIs(r_u_true["result"]["is_owner"], True)
            self.assertEqual(r_u_true["result"]["name"], "主理人")

            r_u_false = self._invoke_wecom({"protocolVersion": "1.0", "operation": "channel.get_user", "payload": {"sender_id": "u_member"}}, cfg)
            self.assertTrue(r_u_false["ok"])
            self.assertIs(r_u_false["result"]["is_owner"], False)

            for omit_sid in ("u_no_flag", "u_bad_str", "u_bad_int", "u_bad_none"):
                r_omit = self._invoke_wecom({"protocolVersion": "1.0", "operation": "channel.get_user", "payload": {"sender_id": omit_sid}}, cfg)
                self.assertTrue(r_omit["ok"], omit_sid)
                self.assertNotIn("is_owner", r_omit["result"], omit_sid)

            # 6g. Full MessageCenter + synced builtin.wecom-notifier subprocess + pure 7-field v1 E2E
            srv.owners_payload = {"ok": True, "owners": ["T49500020A"]}
            srv.post_list_404 = False
            srv.get_owners_404 = False
            sync_plugins(self.home)
            isolated_env = {
                "DEV_LEAD_WECOM_CONFIG": str(cfg),
                "DEV_LEAD_WECOM_IPC_URL": "",
                "DEV_LEAD_WECOM_NOTIFY": "1",
            }
            with mock.patch.dict(os.environ, isolated_env):
                drv = _RecordingDriver()
                center = MessageCenter(self.home, runtime_manager=RuntimeManager(drivers={"codex": drv}), dispatch_on_write=True)
                center.register_channel(
                    ADMIN, channel_id="wecom-e2e", plugin_id="builtin.wecom-notifier",
                    account_ref="bot-e2e", config={"configPath": str(cfg)}, conn=self.conn,
                )
                center.bind_channel(ADMIN, channel_id="wecom-e2e", lead_name="lead-alpha", match={"default": True}, conn=self.conn)
                gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-e2e")
                t0 = now_ms()
                ing_ok = center.ingest(
                    gw,
                    parse_v1_inbound_payload(
                        {"chat_id": "grp-e2e", "chat_type": "group", "message_id": "m-e2e-1", "sender_id": "T49500020A", "mentioned": True, "content": {"text": "全链路验证"}},
                        "wecom-e2e",
                    ),
                    conn=self.conn, now_ms_val=t0,
                )
                env_ok = get_message(self.conn, ing_ok.message_id)
                assert env_ok is not None
                self.assertIs(env_ok.origin["isOwner"], True)
                self.assertIs(json.loads(drv.submitted[-1].prompt.splitlines()[-1])["owner"], True)

                ing_no = center.ingest(
                    gw,
                    parse_v1_inbound_payload(
                        {"chat_id": "grp-e2e", "chat_type": "group", "message_id": "m-e2e-2", "sender_id": "u_member", "mentioned": True, "content": {"text": "非owner验证"}},
                        "wecom-e2e",
                    ),
                    conn=self.conn, now_ms_val=t0 + 1_000,
                )
                env_no = get_message(self.conn, ing_no.message_id)
                assert env_no is not None
                self.assertIs(env_no.origin["isOwner"], False)
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
