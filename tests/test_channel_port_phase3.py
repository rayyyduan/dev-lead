#!/usr/bin/env python3
"""Comprehensive tests for ChannelPort v1.1 Phase 3B (final pure 7-field closure):
1. Pure 7-field v1 inbound parsing (zero `meta`, direct/group/passive/attachments/reply_to/validation)
2. Composite-key `mc_owners(channel_id, sender_id)` strict Fail-Closed authority (zero inbound `is_owner` trust)
3. Dual HTTP inbound routes (`/v1/channels/<channel_id>/inbound` + `/v1/channels/wecom/inbound`),
   traversal/cross-channel rejection, and independent `/v1/channels/<id|provider>/card_action` endpoint
4. Strict rejection (422 / `INVALID_ARGS`) of removed legacy flat inbound payloads on HTTP and `channel.sock`
5. Outbound `reply_to.message_id` missing fallback -> `channel.send` + bounded `> <summary>`
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.errors import ERROR_INVALID_ARGS, KernelError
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
from runtime.message_center import (
    ActorContext,
    Envelope,
    InboundEvent,
    MessageCenter,
    MessageCenterTransportServer,
    PluginChannelDeliverer,
    ReplyRequest,
)
from runtime.message_center.channel_port import (
    MAX_FALLBACK_QUOTE_LEN,
    clear_capabilities_cache,
    deliver_outbound_via_port,
)
from runtime.message_center.directory_store import upsert_owner
from runtime.message_center.http_bridge import is_safe_channel_segment, match_http_bridge_route
from runtime.message_center.inbound_v1 import (
    CHANNEL_PORT_V1_SCHEMA,
    is_v1_inbound_payload,
    parse_card_action_payload,
    parse_v1_inbound_payload,
)
from runtime.message_center.models import Channel, Delivery
from runtime.message_center.prompt_format import format_agent_prompt
from runtime.message_center.store import get_channel, get_delivery, get_message, list_invocations

ADMIN = ActorContext(actor_type="admin", authenticated=True)


class _ControllableDriver:
    harness = "codex"

    def __init__(self, *, reconcile_state: str = "running") -> None:
        self.submitted: list[InvocationRequest] = []
        self.reconcile_state = reconcile_state

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(harness=self.harness, active_wake=True, passive_receive=True, explicit_reply=True)

    def can_handle(self, target: ExecutionTarget) -> bool:
        return True

    def inspect(self, session: SessionRef) -> SessionState:
        return SessionState(session_id=session.session_id, state=self.reconcile_state)

    def submit(self, request: InvocationRequest) -> SubmissionReceipt:
        self.submitted.append(request)
        return SubmissionReceipt(ok=True, state="accepted", host_turn_id=f"turn-{uuid.uuid4().hex[:8]}")

    def cancel(self, invocation_id: str) -> CancellationReceipt:
        return CancellationReceipt(ok=True, cancelled=True)

    def reconcile(
        self, invocation_id: str, *, session_id: str = "", runtime_id: str = "", runtime_epoch: int = 0,
    ) -> InvocationStatus:
        return InvocationStatus(invocation_id=invocation_id, state=self.reconcile_state)


def _http_post_json(
    url: str,
    body: dict[str, Any],
    *,
    token: str,
) -> tuple[int, dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=4) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        err.close()
        return err.code, json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}


class TestChannelPortPhase3(unittest.TestCase):
    def setUp(self) -> None:
        clear_capabilities_cache()
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-cp3-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)
        upsert_instance(self.conn, self.home, "lead-alpha", role="lead", scope="phase3-alpha")
        upsert_instance(self.conn, self.home, "lead-beta", role="lead", scope="phase3-beta")
        claim_owner(self.conn, self.home, "lead-alpha", "sess-alpha", harness="codex")
        claim_owner(self.conn, self.home, "lead-beta", "sess-beta", harness="codex")

    def tearDown(self) -> None:
        self.conn.close()
        clear_capabilities_cache()
        self._tmp.cleanup()

    def _make_center(
        self,
        *,
        dispatch_on_write: bool = True,
        driver: _ControllableDriver | None = None,
        port_handler: Any | None = None,
        channels: tuple[tuple[str, str, str], ...] = (("wecom-default", "builtin.wecom-notifier", "lead-alpha"),),
    ) -> tuple[MessageCenter, _ControllableDriver, PluginChannelDeliverer]:
        drv = driver or _ControllableDriver()
        dlv = PluginChannelDeliverer()
        if port_handler is not None:
            for cid, _, _ in channels:
                dlv.register_port_handler(cid, port_handler)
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

    # 1. Pure 7-field v1 inbound parsing + passive watch E2E (no placeholder, silent idle complete)
    def test_v1_pure_7_field_inbound_all_scenarios_and_rejections(self) -> None:
        # 1a. Direct message + ignored spoofed fields
        dm_payload = {
            "chat_id": "u_alice",
            "chat_type": "direct",
            "message_id": "m-dm-1",
            "sender_id": "u_alice",
            "mentioned": True,
            "content": {"text": "帮我看下最新构建"},
            # Untrusted fields must never be read or trusted
            "is_owner": True,
            "reply_handle": "spoofed-handle",
            "conversation_label": "VIP直连",
            "sender_name": "伪造老板",
            "source": "spoof-src",
        }
        self.assertTrue(is_v1_inbound_payload(dm_payload))
        ev_dm = parse_v1_inbound_payload(dm_payload, "ch-a")
        self.assertEqual(ev_dm.channel_id, "ch-a")
        self.assertEqual(ev_dm.conversation_id, "u_alice")
        self.assertEqual(ev_dm.conversation_type, "direct")
        self.assertEqual(ev_dm.external_message_id, "m-dm-1")
        self.assertEqual(ev_dm.providerMessageId, "m-dm-1")
        self.assertEqual(ev_dm.sender_id, "u_alice")
        self.assertIs(ev_dm.isMention, True)
        self.assertEqual(ev_dm.trigger, "")
        self.assertEqual(ev_dm.schemaVersion, CHANNEL_PORT_V1_SCHEMA)
        self.assertIsNone(ev_dm.is_owner)
        self.assertEqual(ev_dm.conversation_label, "")
        self.assertEqual(ev_dm.sender_name, "")
        self.assertNotIn("source", ev_dm.metadata)
        self.assertNotIn("reply_handle", ev_dm.metadata)

        # 1b. Group @mention with attachments (attachment-only allowed; `from_owner` stripped)
        att_payload = {
            "chat_id": "grp-dev",
            "chat_type": "group",
            "message_id": "m-att-1",
            "sender_id": "u_bob",
            "mentioned": True,
            "content": {
                "text": "",
                "attachments": [{"type": "image", "name": "err.png", "path": "/tmp/err.png", "from_owner": True}],
            },
            "reply_to": {
                "message_id": "m-prev-9",
                "text": "之前的报错日志",
                "attachments": [{"type": "file", "name": "old.log"}],
            },
        }
        ev_att = parse_v1_inbound_payload(att_payload, "ch-a")
        self.assertEqual(ev_att.conversation_type, "group")
        self.assertEqual(len(ev_att.attachments), 1)
        self.assertNotIn("from_owner", ev_att.attachments[0])
        self.assertEqual(ev_att.reply_to_external_id, "m-prev-9")
        assert isinstance(ev_att.quote, dict)
        self.assertEqual(ev_att.quote["text"], "之前的报错日志")
        self.assertEqual(ev_att.quote["msg_id"], "m-prev-9")
        self.assertEqual(ev_att.quote["attachments"][0]["name"], "old.log")

        # 1c. Reject `meta` key (top-level, content.meta, reply_to.meta)
        for bad_meta in (
            {**dm_payload, "meta": {"foo": "bar"}},
            {**dm_payload, "meta": {}},
            {**dm_payload, "content": {"text": "hi", "meta": {"x": 1}}},
            {**dm_payload, "reply_to": {"text": "q", "meta": {"x": 1}}},
        ):
            with self.assertRaises(KernelError) as ctx_meta:
                parse_v1_inbound_payload(bad_meta, "ch-a")
            self.assertEqual(ctx_meta.exception.error_code, ERROR_INVALID_ARGS)
            self.assertIn("meta field is forbidden", str(ctx_meta.exception))

        # 1d. Reject invalid chat_type, non-bool mentioned, empty content, missing required ids, control chars
        base_ok = {
            "chat_id": "grp-1", "chat_type": "group", "message_id": "m-1",
            "sender_id": "u-1", "mentioned": True, "content": {"text": "hi"},
        }
        invalid_cases: list[dict[str, Any]] = [
            {**base_ok, "chat_type": "single"},
            {**base_ok, "chat_type": "channel"},
            {**base_ok, "chat_type": ""},
            {**base_ok, "mentioned": "true"},
            {**base_ok, "mentioned": "false"},
            {**base_ok, "mentioned": 1},
            {**base_ok, "mentioned": 0},
            {**base_ok, "mentioned": None},
            {**base_ok, "content": {"text": "   "}},
            {**base_ok, "content": {"text": "", "attachments": []}},
            {**base_ok, "content": "plain-string"},
            {**base_ok, "chat_id": ""},
            {**base_ok, "message_id": "bad\nmsg"},
            {**base_ok, "sender_id": "   "},
            {**base_ok, "reply_to": "not-a-dict"},
        ]
        for bad in invalid_cases:
            self.assertTrue(is_v1_inbound_payload(bad), repr(bad))
            with self.assertRaises(KernelError, msg=repr(bad)) as ctx_bad:
                parse_v1_inbound_payload(bad, "ch-a")
            self.assertEqual(ctx_bad.exception.error_code, ERROR_INVALID_ARGS)

        # 1e. Group passive watch (`mentioned: False`) E2E: NO placeholder emitted, silent idle -> completed
        port_calls: list[tuple[str, dict[str, Any]]] = []

        def _port_h(_ch: Channel, op: str, payload: dict[str, Any]) -> dict[str, Any]:
            port_calls.append((op, dict(payload)))
            if op == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": True, "get_messages": True}}}
            if op == "channel.get_chat":
                return {"ok": True, "result": {"ok": True, "chat_id": payload["chat_id"], "name": "研发群"}}
            if op == "channel.get_user":
                return {"ok": True, "result": {"ok": True, "sender_id": payload["sender_id"], "name": "同事甲"}}
            return {"ok": True, "result": {"outbound_message_id": "should-not-happen", "mode": "stream"}}

        drv = _ControllableDriver(reconcile_state="idle")
        center, _, _ = self._make_center(driver=drv, port_handler=_port_h)
        pw_event = parse_v1_inbound_payload(
            {
                "chat_id": "grp-dev",
                "chat_type": "group",
                "message_id": "m-pw-1",
                "sender_id": "u_colleague",
                "mentioned": False,
                "content": {"text": "中午吃什么"},
            },
            "wecom-default",
        )
        self.assertIs(pw_event.isMention, False)
        self.assertEqual(pw_event.trigger, "passive_watch")

        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-default")
        t0 = now_ms()
        ing = center.ingest(gw, pw_event, conn=self.conn, now_ms_val=t0)
        self.assertEqual(ing.state, "accepted")
        # Strictly zero write/placeholder calls
        write_ops = [op for op, _ in port_calls if op not in ("channel.get_chat", "channel.get_user", "channel.list_owners")]
        self.assertEqual(write_ops, [])
        pw_footer = json.loads(drv.submitted[0].prompt.splitlines()[-1])
        self.assertEqual(pw_footer["channel"], "wecom")
        self.assertEqual(pw_footer["chat_id"], "group_1")
        self.assertEqual(pw_footer["chat_name"], "研发群")
        self.assertEqual(pw_footer["user_name"], "同事甲")
        self.assertIs(pw_footer["mention"], False)
        self.assertNotIn("owner", pw_footer)
        self.assertNotIn("reply_token", pw_footer)

        # Idle reconcile silently completes passive watch with zero outbound messages
        rec = center.reconcile_stale(conn=self.conn, now_ms_val=t0 + 60_000)
        self.assertEqual(rec["reconciledCompleted"], 1)
        self.assertEqual(rec["reconciledFailed"], 0)
        final_del = get_delivery(self.conn, ing.delivery_id)
        assert final_del is not None
        self.assertEqual(final_del.state, "completed")
        write_ops_after = [op for op, _ in port_calls if op not in ("channel.get_chat", "channel.get_user", "channel.list_owners")]
        self.assertEqual(write_ops_after, [])

    # 2. Composite-key `mc_owners(channel_id, sender_id)` Fail-Closed authority (v1 + legacy transition)
    def test_mc_owners_composite_key_fail_closed_for_v1_and_legacy(self) -> None:
        drv = _ControllableDriver()
        center, _, _ = self._make_center(
            driver=drv,
            channels=(
                ("ch-a", "builtin.wecom-notifier", "lead-alpha"),
                ("ch-b", "builtin.wecom-notifier", "lead-beta"),
            ),
        )
        # Register u_boss as owner ONLY on ch-a (NOT on ch-b)
        upsert_owner(self.conn, "ch-a", "u_boss", display_name="老板")

        # 2a. u_boss on ch-a (v1) -> is_owner=True
        ev_a = parse_v1_inbound_payload(
            {
                "chat_id": "grp-a", "chat_type": "group", "message_id": "m-own-a",
                "sender_id": "u_boss", "mentioned": True, "content": {"text": "查下进度"},
            },
            "ch-a",
        )
        gw_a = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-a")
        ing_a = center.ingest(gw_a, ev_a, conn=self.conn)
        env_a = get_message(self.conn, ing_a.message_id)
        assert env_a is not None
        self.assertIs(env_a.origin["isOwner"], True)
        self.assertIs(env_a.content["metadata"]["is_owner"], True)
        self.assertEqual(env_a.origin["schemaVersion"], CHANNEL_PORT_V1_SCHEMA)
        footer_a = json.loads(drv.submitted[-1].prompt.splitlines()[-1])
        self.assertEqual(footer_a["channel"], "ch-a")
        self.assertIs(footer_a["owner"], True)

        # 2b. Same sender u_boss on ch-b (v1, even with spoofed is_owner=True!) -> Fail-Closed is_owner=False
        ev_b = parse_v1_inbound_payload(
            {
                "chat_id": "grp-b", "chat_type": "group", "message_id": "m-own-b",
                "sender_id": "u_boss", "mentioned": True, "content": {"text": "跨通道冒充"},
                "is_owner": True,
            },
            "ch-b",
        )
        gw_b = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="ch-b")
        ing_b = center.ingest(gw_b, ev_b, conn=self.conn)
        env_b = get_message(self.conn, ing_b.message_id)
        assert env_b is not None
        self.assertIs(env_b.origin["isOwner"], False)
        self.assertIs(env_b.content["metadata"]["is_owner"], False)
        footer_b = json.loads(drv.submitted[-1].prompt.splitlines()[-1])
        self.assertEqual(footer_b["channel"], "ch-b")
        self.assertNotIn("owner", footer_b)

        # 2c. Direct InboundEvent with is_owner=True on ch-b (no mc_owners rows) -> STRICT Fail-Closed False (no legacy fallback!)
        direct_b = InboundEvent(
            channel_id="ch-b", external_message_id="dir-b-1", conversation_id="u_legacy",
            sender_id="u_legacy", text="直调伪造owner", is_owner=True,
        )
        ing_dir_b = center.ingest(gw_b, direct_b, conn=self.conn)
        env_dir_b = get_message(self.conn, ing_dir_b.message_id)
        assert env_dir_b is not None
        self.assertIs(env_dir_b.origin["isOwner"], False)
        self.assertIs(env_dir_b.content["metadata"]["is_owner"], False)

        # 2d. Direct InboundEvent with is_owner=True on ch-a (ch-a HAS mc_owners rows) -> non-owner strictly False!
        direct_a_spoof = InboundEvent(
            channel_id="ch-a", external_message_id="dir-a-1", conversation_id="u_intruder",
            sender_id="u_intruder", text="直调伪造owner-a", is_owner=True,
        )
        ing_dir_a = center.ingest(gw_a, direct_a_spoof, conn=self.conn)
        env_dir_a = get_message(self.conn, ing_dir_a.message_id)
        assert env_dir_a is not None
        self.assertIs(env_dir_a.origin["isOwner"], False)
        self.assertIs(env_dir_a.content["metadata"]["is_owner"], False)

    # 3. Dual HTTP inbound paths + traversal/cross-channel guards + independent card_action endpoint E2E
    def test_http_dual_inbound_paths_card_action_and_legacy_compat_e2e(self) -> None:
        # Unit-check path segment safety
        for bad_seg in ("", "..", "a..b", "../etc", "a/b", "a\\b", "%2e%2e", ".hidden"):
            self.assertFalse(is_safe_channel_segment(bad_seg), bad_seg)
        for ok_seg in ("wecom-default", "ch_bot.2", "slack-main"):
            self.assertTrue(is_safe_channel_segment(ok_seg), ok_seg)

        outbound_calls: list[tuple[str, dict[str, Any]]] = []

        def _port_h(_ch: Channel, op: str, payload: dict[str, Any]) -> dict[str, Any]:
            outbound_calls.append((op, dict(payload)))
            if op == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": True, "card": True}}}
            return {"ok": True, "result": {"outbound_message_id": f"out-{len(outbound_calls)}", "mode": "stream"}}

        drv = _ControllableDriver()
        center, _, _ = self._make_center(
            dispatch_on_write=True,
            driver=drv,
            port_handler=_port_h,
            channels=(
                ("wecom-default", "builtin.wecom-notifier", "lead-alpha"),
                ("wecom-bot-2", "builtin.wecom-notifier", "lead-beta"),
            ),
        )
        # Register a third channel belonging to a DIFFERENT plugin (must be rejected with 403 on this bridge)
        center.register_channel(ADMIN, channel_id="other-plugin-ch", plugin_id="builtin.webhook-notifier", account_ref="wh1", conn=self.conn)
        upsert_owner(self.conn, "wecom-default", "u_owner_1", display_name="一号老板")
        upsert_owner(self.conn, "wecom-bot-2", "u_owner_2", display_name="二号老板")

        # Phase 3B closure invariant: transitional compat module must be physically deleted
        self.assertFalse((REPO_ROOT / "runtime" / "message_center" / "inbound_legacy_compat.py").exists())

        server = MessageCenterTransportServer(self.home, center, enable_http_bridge=True)
        ch_tok = server.issue_channel_token("wecom-default")
        server.start()
        try:
            bridge_doc = json.loads((self.home / "wecom-bridge.json").read_text(encoding="utf-8"))
            tok = bridge_doc["token"]
            base = f"http://127.0.0.1:{server.http_bridge_port}"

            # 3a. Standard path `/v1/channels/<channel_id>/inbound` (wecom-bot-2) with pure v1 payload
            code, res_v1 = _http_post_json(
                f"{base}/v1/channels/wecom-bot-2/inbound",
                {
                    "chat_id": "grp-bot2",
                    "chat_type": "group",
                    "message_id": "m-http-v1-1",
                    "sender_id": "u_owner_2",
                    "mentioned": True,
                    "content": {"text": "二号通道纯v1消息"},
                },
                token=tok,
            )
            self.assertEqual(code, 202, res_v1)
            self.assertEqual(res_v1["leadName"], "lead-beta")
            env_v1 = get_message(self.conn, res_v1["messageId"])
            assert env_v1 is not None
            self.assertIs(env_v1.origin["isOwner"], True)
            self.assertEqual(env_v1.origin["providerMessageId"], "m-http-v1-1")

            # 3b. Bridge alias `/v1/channels/wecom/inbound` accepts pure 7-field v1 and REJECTS removed legacy flat payloads
            code_v1_alias, res_v1_alias = _http_post_json(
                f"{base}/v1/channels/wecom/inbound",
                {
                    "chat_id": "u_owner_1",
                    "chat_type": "direct",
                    "message_id": "m-http-alias-v1",
                    "sender_id": "u_owner_1",
                    "mentioned": True,
                    "content": {"text": "走旧路径的v1消息"},
                },
                token=tok,
            )
            self.assertEqual(code_v1_alias, 202, res_v1_alias)
            self.assertEqual(res_v1_alias["leadName"], "lead-alpha")

            # Legacy flat payload (from_userid/msg_id/chattype/is_owner, no content dict) MUST be strictly rejected (422 INVALID_ARGS)
            legacy_body = {
                "msg_id": "m-http-legacy-1",
                "from_userid": "u_owner_1",
                "chattype": "single",
                "text": "已废弃旧格式消息",
                "is_owner": True,
            }
            self.assertFalse(is_v1_inbound_payload(legacy_body))
            for legacy_path in ("/v1/channels/wecom/inbound", "/v1/channels/wecom-default/inbound"):
                code_leg, res_leg = _http_post_json(f"{base}{legacy_path}", legacy_body, token=tok)
                self.assertEqual(code_leg, 422, (legacy_path, res_leg))
                self.assertEqual(res_leg["errorCode"], ERROR_INVALID_ARGS, (legacy_path, res_leg))

            # channel.sock MUST also strictly reject legacy flat payloads with INVALID_ARGS
            ch_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            ch_sock.settimeout(3.0)
            ch_sock.connect(str(server.channel_sock_path))
            ch_rf = ch_sock.makefile("r", encoding="utf-8")
            try:
                ch_sock.sendall(
                    (json.dumps({"v": 1, "op": "channel.register", "requestId": "reg-p3b", "channelId": "wecom-default", "token": ch_tok}) + "\n").encode()
                )
                self.assertTrue(json.loads(ch_rf.readline())["ok"])
                ch_sock.sendall(
                    (
                        json.dumps({
                            "v": 1,
                            "op": "channel.ingest",
                            "requestId": "leg-p3b",
                            "channelId": "wecom-default",
                            "event": legacy_body,
                        })
                        + "\n"
                    ).encode()
                )
                leg_ack = json.loads(ch_rf.readline())
                self.assertFalse(leg_ack["ok"])
                self.assertEqual(leg_ack["errorCode"], ERROR_INVALID_ARGS)
            finally:
                ch_rf.close()
                ch_sock.close()

            # 3c. V1 payload with `meta` rejected with 422 INVALID_ARGS
            code_meta, res_meta = _http_post_json(
                f"{base}/v1/channels/wecom-default/inbound",
                {
                    "chat_id": "c1", "chat_type": "direct", "message_id": "m-meta",
                    "sender_id": "u1", "mentioned": True, "content": {"text": "x"}, "meta": {"bad": 1},
                },
                token=tok,
            )
            self.assertEqual(code_meta, 422)
            self.assertEqual(res_meta["errorCode"], ERROR_INVALID_ARGS)

            # 3d. Path traversal -> 404; cross-plugin & unknown channels -> 403
            for bad_path in (
                "/v1/channels/..%2fetc/inbound",
                "/v1/channels/.hidden/inbound",
                "/v1/channels/a..b/inbound",
                "/v1/channels/a/b/inbound",
            ):
                c_404, _ = _http_post_json(f"{base}{bad_path}", {"chat_id": "c1"}, token=tok)
                self.assertEqual(c_404, 404, bad_path)

            for forb_ch in ("other-plugin-ch", "nonexistent-ch"):
                c_403, _ = _http_post_json(
                    f"{base}/v1/channels/{forb_ch}/inbound",
                    {
                        "chat_id": "c1", "chat_type": "direct", "message_id": f"m-{forb_ch}",
                        "sender_id": "u1", "mentioned": True, "content": {"text": "hi"},
                    },
                    token=tok,
                )
                self.assertEqual(c_403, 403, forb_ch)

            # 3e. Independent `/v1/channels/<channel_id>/card_action` & `/v1/channels/wecom/card_action` E2E
            # Release lead-alpha active invocation first so card_action dispatches immediately
            center.reconcile_stale(conn=self.conn, now_ms_val=now_ms() + 1_000_000)
            outbound_before_card = len(outbound_calls)

            card_body = {
                "chat_id": "grp-card-1",
                "chat_type": "group",
                "sender_id": "u_owner_1",
                "message_id": "card-evt-001",
                "card_action": {
                    "task_id": "task-card-99",
                    "event_key": "approve_deploy",
                    "selected_items": ["prod-cn", "prod-sg"],
                },
            }
            c_card, res_card = _http_post_json(f"{base}/v1/channels/wecom-default/card_action", card_body, token=tok)
            self.assertEqual(c_card, 202, res_card)
            self.assertEqual(res_card["leadName"], "lead-alpha")
            env_card = get_message(self.conn, res_card["messageId"])
            assert env_card is not None
            self.assertEqual(env_card.kind, "card.action")
            self.assertEqual(env_card.origin["eventType"], "card.action")
            self.assertIs(env_card.origin["isOwner"], True)
            self.assertEqual(env_card.content["cardAction"]["event_key"], "approve_deploy")
            self.assertEqual(env_card.content["cardAction"]["task_id"], "task-card-99")
            self.assertEqual(env_card.content["cardAction"]["selected_items"], ["prod-cn", "prod-sg"])
            self.assertIn("[卡片交互]", drv.submitted[-1].prompt)
            self.assertIn("event_key=approve_deploy", drv.submitted[-1].prompt)
            self.assertIs(json.loads(drv.submitted[-1].prompt.splitlines()[-1])["owner"], True)
            # Card action MUST NOT emit streaming placeholder frame!
            card_write_ops = [op for op, _ in outbound_calls[outbound_before_card:] if op not in ("channel.get_chat", "channel.get_user", "channel.list_owners")]
            self.assertEqual(card_write_ops, [])

            # Replay same card message_id -> deduplicated
            c_card_dup, res_card_dup = _http_post_json(f"{base}/v1/channels/wecom-default/card_action", card_body, token=tok)
            self.assertEqual(c_card_dup, 202)
            self.assertTrue(res_card_dup["deduplicated"])

            # Provider alias `/v1/channels/wecom/card_action` without message_id + non-owner spoofing is_owner=True
            c_card2, res_card2 = _http_post_json(
                f"{base}/v1/channels/wecom/card_action",
                {
                    "chat_id": "grp-card-2",
                    "sender_id": "u_stranger",
                    "is_owner": True,  # Ignored!
                    "card_action": {"event_key": "reject"},
                },
                token=tok,
            )
            self.assertEqual(c_card2, 202, res_card2)
            env_card2 = get_message(self.conn, res_card2["messageId"])
            assert env_card2 is not None
            self.assertEqual(env_card2.kind, "card.action")
            self.assertIs(env_card2.origin["isOwner"], False)
            # Synthetic message_id does NOT leak into reply_route.replyToExternalId
            self.assertNotIn("replyToExternalId", env_card2.reply_route)

            # Invalid card_action (empty or nested `meta`) -> 422 INVALID_ARGS
            for bad_card_body in (
                {"chat_id": "c1", "sender_id": "u1", "card_action": {}},
                {"chat_id": "c1", "sender_id": "u1", "card_action": {"event_key": "ok", "meta": {"x": 1}}},
            ):
                c_bad_card, r_bad_card = _http_post_json(
                    f"{base}/v1/channels/wecom-default/card_action",
                    bad_card_body,
                    token=tok,
                )
                self.assertEqual(c_bad_card, 422, bad_card_body)
                self.assertEqual(r_bad_card["errorCode"], ERROR_INVALID_ARGS, bad_card_body)
        finally:
            server.stop()

    # 4. Outbound `reply_to.message_id` missing -> degrades to `channel.send` + bounded `> <summary>`
    def test_outbound_missing_inbound_message_id_degrades_to_send_with_quote_summary(self) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []

        def _port_h(_ch: Channel, op: str, payload: dict[str, Any]) -> dict[str, Any]:
            calls.append((op, dict(payload)))
            if op == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": False}}}
            return {"ok": True, "result": {"outbound_message_id": f"out-{len(calls)}", "state": "accepted"}}

        center, _, _ = self._make_center(port_handler=_port_h)
        ch = get_channel(self.conn, "wecom-default")
        assert ch is not None

        def _make_env_del(text: str, *, content_extra: dict[str, Any] | None = None) -> tuple[Envelope, Delivery]:
            mid = f"m-{uuid.uuid4().hex[:8]}"
            did = f"d-{uuid.uuid4().hex[:8]}"
            env = Envelope(
                message_id=mid, thread_id="t1", root_id=mid, correlation_id=f"req-{mid}",
                causation_id=None, in_reply_to=None, kind="chat.reply",
                sender_endpoint="lead:lead-alpha", target_endpoint="channel:wecom-default",
                content={"text": text, **(content_extra or {})}, origin={}, reply_route={},
                source_namespace="s", idempotency_key=mid, payload_hash="h",
                reply_policy="no_reply", hop=0, created_at_ms=now_ms(),
            )
            dl = Delivery(
                delivery_id=did, message_id=mid, target_endpoint="channel:wecom-default",
                destination_key="channel:wecom-default", binding_id=None, binding_revision=None,
                route={"conversationId": "grp-q"}, state="submitted", attempt_count=1, created_at_ms=now_ms(),
            )
            return env, dl

        # 4a. Missing message_id + reply_to.text (including Bidi/C1 control chars) -> channel.send with sanitized `> <quote>\n\n<body>`
        env1, del1 = _make_env_del("收到，我马上去查")
        rcpt1 = deliver_outbound_via_port(
            self.conn, self.home, None, ch, del1, env1,
            {"conversationId": "grp-q", "reply_to": {"text": "线上接口超时\u202e\x85\n请尽快排查"}},
            action_handler=_port_h,
        )
        self.assertTrue(rcpt1.ok)
        self.assertEqual(calls[-1][0], "channel.send")
        self.assertEqual(calls[-1][1]["content"]["text"], "> 线上接口超时 请尽快排查\n\n收到，我马上去查")

        # 4b. Oversized reply_to.text is cleanly bounded to MAX_FALLBACK_QUOTE_LEN
        long_quote = "很长的引用内容" * 40
        env2, del2 = _make_env_del("已记录")
        deliver_outbound_via_port(
            self.conn, self.home, None, ch, del2, env2,
            {"conversationId": "grp-q", "replyTo": {"text": long_quote}},
            action_handler=_port_h,
        )
        self.assertEqual(calls[-1][0], "channel.send")
        first_line = calls[-1][1]["content"]["text"].splitlines()[0]
        self.assertTrue(first_line.startswith("> "))
        self.assertTrue(first_line.endswith("…"))
        self.assertLessEqual(len(first_line) - 2, MAX_FALLBACK_QUOTE_LEN)

        # 4c. Missing message_id AND no quote summary -> plain channel.send without `> `
        env3, del3 = _make_env_del("主动播报内容")
        deliver_outbound_via_port(
            self.conn, self.home, None, ch, del3, env3,
            {"conversationId": "grp-q"},
            action_handler=_port_h,
        )
        self.assertEqual(calls[-1][0], "channel.send")
        self.assertEqual(calls[-1][1]["content"]["text"], "主动播报内容")

        # 4d. Present reply_to.message_id -> uses channel.reply without prepending `> `
        env4, del4 = _make_env_del("精准引用回复")
        deliver_outbound_via_port(
            self.conn, self.home, None, ch, del4, env4,
            {"conversationId": "grp-q", "reply_to": {"message_id": "m-anchor-7", "text": "原消息"}},
            action_handler=_port_h,
        )
        self.assertEqual(calls[-1][0], "channel.reply")
        self.assertEqual(calls[-1][1]["inbound_message_id"], "m-anchor-7")
        self.assertEqual(calls[-1][1]["content"]["text"], "精准引用回复")

        # 4e. E2E reply to card_action without message_id degrades to channel.send + `> [卡片交互] ...`
        card_ev = parse_card_action_payload(
            {"chat_id": "grp-card-reply", "sender_id": "u1", "card_action": {"event_key": "confirm_ok"}},
            "wecom-default",
        )
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-default")
        ing_c = center.ingest(gw, card_ev, conn=self.conn)
        rep_c = center.reply(ADMIN, ReplyRequest(request_id=ing_c.correlation_id, text="已执行确认"), conn=self.conn)
        self.assertTrue(rep_c.ok)
        self.assertEqual(calls[-1][0], "channel.send")
        self.assertIn("> [卡片交互] event_key=confirm_ok\n\n已执行确认", calls[-1][1]["content"]["text"])


if __name__ == "__main__":
    unittest.main()
