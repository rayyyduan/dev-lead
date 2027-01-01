"""Comprehensive tests for Message Center kernel, SQLite v6, 4 equal RuntimeDrivers, and asyncio transports."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from core.errors import ERROR_INVALID_ARGS, KernelError
from runtime.message_center import (
    ActorContext,
    ChannelDeliveryReceipt,
    ERR_AMBIGUOUS_ROUTE,
    ERR_BUDGET_EXCEEDED,
    ERR_CYCLE_DETECTED,
    ERR_DUPLICATE_TERMINAL,
    ERR_ECHO_LOOP,
    ERR_EPOCH_MISMATCH,
    ERR_FORBIDDEN_ACTOR,
    ERR_NO_ROUTE,
    ERR_REPLY_NOT_ALLOWED,
    ERR_SESSION_MISMATCH,
    ERR_UNAUTHORIZED,
    InboundEvent,
    InvocationResult,
    MessageCenter,
    MessageCenterTransportServer,
    PluginChannelDeliverer,
    ReplyRequest,
    SendRequest,
    save_comm_policy,
)
from runtime.message_center.directory_store import upsert_owner
from runtime.message_center.store import (
    claim_delivery_by_id,
    get_delivery,
    get_invocation,
    list_deliveries,
    list_invocations,
    list_messages,
    list_runtime_records,
    transition_delivery,
)
from runtime.drivers import (
    ExecutionTarget,
    InvocationStatus,
    RuntimeDriver,
    RuntimeManager,
    SessionRef,
    SubmissionReceipt,
)
from plugins.harnesses.runtime_drivers import (
    AntigravityRemoteDriver,
    ClaudeCLIDriver,
    CodexCLIDriver,
    CursorHookDriver,
)
from core.schema import (
    CORE_DDL_STATEMENTS,
    HARD_KERNEL_DDL_STATEMENTS,
    INSTANCE_RULES_DDL_STATEMENTS,
    MEMORY_DDL_STATEMENTS,
    MIN_READER_SCHEMA_VERSION,
    PLUGIN_DDL_STATEMENTS,
    SCHEMA_VERSION,
    _V4_COLUMN_EXTENSIONS,
    open_db,
)
from core.store import bind_session, claim_owner, upsert_instance
from core.utils import now_ms

ADMIN = ActorContext(actor_type="admin", authenticated=True)


def _seed_leads(conn, home: Path) -> None:
    upsert_instance(conn, home, "大总管", role="meta", scope="全局统筹", workspace=str(home))
    upsert_instance(conn, home, "dev-lead-core", role="lead", scope="内核开发", workspace=str(home))
    upsert_instance(conn, home, "dev-lead-panel", role="lead", scope="面板前端", workspace=str(home))
    upsert_instance(conn, home, "dev-lead-sync", role="lead", scope="云同步", workspace=str(home))
    upsert_instance(conn, home, "dev-lead-qa", role="lead", scope="质量验证", workspace=str(home))
    upsert_instance(conn, home, "dev-lead-ops", role="lead", scope="运维发布", workspace=str(home))


class TestSchemaV6Migration(unittest.TestCase):
    def test_v5_to_v6_lossless_and_idempotent_migration(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dlmc-mig-") as tmp:
            home = Path(tmp)
            db_path = home / "dev-lead.db"
            # Build a realistic Schema v5 database before opening with v6 kernel.
            import sqlite3

            raw = sqlite3.connect(str(db_path), isolation_level=None)
            raw.execute("PRAGMA foreign_keys=ON")
            raw.execute("PRAGMA journal_mode=WAL")
            for stmts in (
                CORE_DDL_STATEMENTS,
                PLUGIN_DDL_STATEMENTS,
                INSTANCE_RULES_DDL_STATEMENTS,
                HARD_KERNEL_DDL_STATEMENTS,
                MEMORY_DDL_STATEMENTS,
            ):
                for s in stmts:
                    raw.execute(s)
            for tbl, col, alter_sql in _V4_COLUMN_EXTENSIONS:
                existing_cols = {r[1] for r in raw.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if col not in existing_cols:
                    raw.execute(alter_sql)
            ts = now_ms()
            raw.execute(
                "INSERT INTO instances(name, role, created_at_ms, updated_at_ms) VALUES ('dev-lead-core', 'lead', ?, ?)",
                (ts, ts),
            )
            raw.execute(
                "INSERT INTO session_bindings(harness, session_id, lead_name, updated_at_ms) "
                "VALUES ('antigravity', 'conv-legacy-1', 'dev-lead-core', ?)",
                (ts,),
            )
            raw.execute("PRAGMA user_version=5")
            raw.close()

            self.assertGreaterEqual(SCHEMA_VERSION, 12)
            self.assertEqual(MIN_READER_SCHEMA_VERSION, SCHEMA_VERSION)

            conn = open_db(home)
            try:
                self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
                bak = home / "dev-lead.db.bak-v5"
                self.assertTrue(bak.is_file())
                self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)

                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                for expected in (
                    "mc_channels",
                    "mc_bindings",
                    "mc_threads",
                    "mc_messages",
                    "mc_deliveries",
                    "mc_invocations",
                    "mc_budgets",
                    "mc_runtimes",
                ):
                    self.assertIn(expected, tables)

                sb_cols = {r[1] for r in conn.execute("PRAGMA table_info(session_bindings)").fetchall()}
                self.assertTrue({"binding_kind", "invocation_id", "grant_expires_at_ms"}.issubset(sb_cols))

                # Legacy row preserved with default binding_kind='owner'.
                legacy = conn.execute(
                    "SELECT lead_name, binding_kind FROM session_bindings WHERE session_id = 'conv-legacy-1'"
                ).fetchone()
                self.assertIsNotNone(legacy)
                self.assertEqual(legacy["lead_name"], "dev-lead-core")
                self.assertEqual(legacy["binding_kind"], "owner")
            finally:
                conn.close()

            # Reset user_version back to 5 and re-open -> must migrate idempotently without errors.
            raw2 = sqlite3.connect(str(db_path), isolation_level=None)
            raw2.execute("PRAGMA user_version=5")
            raw2.close()
            conn2 = open_db(home)
            try:
                self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            finally:
                conn2.close()


class TestMessageCenterDomain(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dlmc-dom-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)
        _seed_leads(self.conn, self.home)
        self.outbound_calls: list[dict] = []
        self.deliverer = PluginChannelDeliverer()

        def _fake_deliver(channel, delivery, envelope, route):
            prov_id = f"prov-out-{len(self.outbound_calls) + 1}"
            self.outbound_calls.append(
                {
                    "channelId": channel.channel_id,
                    "deliveryId": delivery.delivery_id,
                    "text": envelope.content.get("text"),
                    "route": route,
                    "providerMessageId": prov_id,
                }
            )
            return ChannelDeliveryReceipt(ok=True, state="completed", provider_message_id=prov_id)

        self.deliverer.register_handler("builtin.wecom-notifier", _fake_deliver)
        self.center = MessageCenter(
            self.home,
            channel_deliverer=self.deliverer,
            dispatch_on_write=True,
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_100x_msg_id_replay_idempotency(self) -> None:
        self.center.register_channel(
            ADMIN, channel_id="wecom-main", plugin_id="builtin.wecom-notifier", account_ref="main", conn=self.conn
        )
        self.center.bind_channel(
            ADMIN,
            channel_id="wecom-main",
            lead_name="dev-lead-core",
            match={"dedicated": True},
            conn=self.conn,
        )
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-main")
        ev = InboundEvent(
            channel_id="wecom-main",
            external_message_id="wc-msg-fixed-999",
            conversation_id="owner",
            sender_id="owner",
            text="检查内核状态",
        )
        first = self.center.ingest(gw, ev, conn=self.conn)
        self.assertFalse(first.deduplicated)
        for _ in range(99):
            replay = self.center.ingest(gw, ev, conn=self.conn)
            self.assertTrue(replay.deduplicated)
            self.assertEqual(replay.message_id, first.message_id)
            self.assertEqual(replay.delivery_id, first.delivery_id)
        self.assertEqual(len(list_messages(self.conn)), 1)
        self.assertEqual(len(list_deliveries(self.conn)), 1)

    def test_mn_binding_routing_precedence_and_fail_closed(self) -> None:
        # 1. Shared bot with @core, @panel, and default @大总管.
        self.center.register_channel(
            ADMIN, channel_id="wecom-shared", plugin_id="builtin.wecom-notifier", account_ref="shared", conn=self.conn
        )
        self.center.bind_channel(
            ADMIN,
            channel_id="wecom-shared",
            lead_name="dev-lead-core",
            priority=100,
            match={"prefixes": ["@core", "@内核"]},
            conn=self.conn,
        )
        self.center.bind_channel(
            ADMIN,
            channel_id="wecom-shared",
            lead_name="dev-lead-panel",
            priority=100,
            match={"prefixes": ["@panel"]},
            conn=self.conn,
        )
        self.center.bind_channel(
            ADMIN,
            channel_id="wecom-shared",
            lead_name="大总管",
            priority=50,
            match={"default": True},
            conn=self.conn,
        )
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-shared")

        # Default route when no thread & no prefix.
        r_def = self.center.ingest(
            gw,
            InboundEvent(channel_id="wecom-shared", external_message_id="m-1", conversation_id="conv-fresh", sender_id="u1", text="今日汇总"),
            conn=self.conn,
        )
        self.assertEqual(r_def.lead_name, "大总管")
        self.assertEqual(r_def.route_reason, "default")

        # Explicit @prefix beats default (and beats plain DM stickiness when switching leads).
        r_core = self.center.ingest(
            gw,
            InboundEvent(
                channel_id="wecom-shared",
                external_message_id="m-2",
                conversation_id="conv-thread-a",
                external_thread_id="ext-thr-core",
                sender_id="u2",
                text="@core 检查 SQLite v6",
            ),
            conn=self.conn,
        )
        self.assertEqual(r_core.lead_name, "dev-lead-core")
        self.assertEqual(r_core.route_reason, "prefix")

        # Thread stickiness (reply_to_external_id / external_thread_id) beats @prefix!
        r_sticky = self.center.ingest(
            gw,
            InboundEvent(
                channel_id="wecom-shared",
                external_message_id="m-3",
                conversation_id="conv-thread-a",
                reply_to_external_id="m-2",
                sender_id="u2",
                text="@panel 继续原线程讨论",
            ),
            conn=self.conn,
        )
        self.assertEqual(r_sticky.lead_name, "dev-lead-core")
        self.assertEqual(r_sticky.route_reason, "thread_sticky")
        self.assertEqual(r_sticky.thread_id, r_core.thread_id)

        # Dedicated bot beats thread stickiness and @prefix!
        self.center.register_channel(
            ADMIN, channel_id="wecom-ded", plugin_id="builtin.wecom-notifier", account_ref="ded", conn=self.conn
        )
        self.center.bind_channel(
            ADMIN,
            channel_id="wecom-ded",
            lead_name="dev-lead-sync",
            priority=100,
            match={"dedicated": True},
            conn=self.conn,
        )
        self.center.bind_channel(
            ADMIN,
            channel_id="wecom-ded",
            lead_name="dev-lead-panel",
            priority=200,
            match={"prefixes": ["@panel"]},
            conn=self.conn,
        )
        gw_ded = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-ded")
        r_ded = self.center.ingest(
            gw_ded,
            InboundEvent(channel_id="wecom-ded", external_message_id="m-4", conversation_id="owner", sender_id="u1", text="@panel 即使写了前缀也走专属"),
            conn=self.conn,
        )
        self.assertEqual(r_ded.lead_name, "dev-lead-sync")
        self.assertEqual(r_ded.route_reason, "dedicated")

        # Ambiguous default bindings -> Fail-Closed AMBIGUOUS_ROUTE (never silently picks 大总管).
        self.center.register_channel(
            ADMIN, channel_id="wecom-amb", plugin_id="builtin.wecom-notifier", account_ref="amb", conn=self.conn
        )
        self.center.bind_channel(ADMIN, channel_id="wecom-amb", lead_name="dev-lead-core", priority=100, match={"default": True}, conn=self.conn)
        self.center.bind_channel(ADMIN, channel_id="wecom-amb", lead_name="dev-lead-panel", priority=100, match={"default": True}, conn=self.conn)
        gw_amb = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-amb")
        with self.assertRaises(KernelError) as ctx_amb:
            self.center.ingest(
                gw_amb,
                InboundEvent(channel_id="wecom-amb", external_message_id="m-5", conversation_id="c", sender_id="u", text="模糊消息"),
                conn=self.conn,
            )
        self.assertEqual(ctx_amb.exception.error_code, ERR_AMBIGUOUS_ROUTE)
        self.assertEqual(set(ctx_amb.exception.details["availableLeads"]), {"dev-lead-core", "dev-lead-panel"})

        # Unmatched channel without default -> Fail-Closed NO_ROUTE.
        self.center.register_channel(
            ADMIN, channel_id="wecom-strict", plugin_id="builtin.wecom-notifier", account_ref="strict", conn=self.conn
        )
        self.center.bind_channel(
            ADMIN, channel_id="wecom-strict", lead_name="dev-lead-core", match={"prefixes": ["@core"]}, conn=self.conn
        )
        gw_strict = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-strict")
        with self.assertRaises(KernelError) as ctx_no:
            self.center.ingest(
                gw_strict,
                InboundEvent(channel_id="wecom-strict", external_message_id="m-6", conversation_id="c", sender_id="u", text="无前缀消息"),
                conn=self.conn,
            )
        self.assertEqual(ctx_no.exception.error_code, ERR_NO_ROUTE)

    def test_5_layer_echo_loop_protection(self) -> None:
        self.center.register_channel(
            ADMIN,
            channel_id="wecom-echo",
            plugin_id="builtin.wecom-notifier",
            account_ref="echo",
            config={"botId": "bot-self-1"},
            conn=self.conn,
        )
        self.center.bind_channel(
            ADMIN, channel_id="wecom-echo", lead_name="dev-lead-core", match={"dedicated": True}, conn=self.conn
        )
        claim_owner(self.conn, self.home, "dev-lead-core", "sess-core-1", harness="antigravity")
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-echo")

        # Layer 1: self / unauthorized bot sender rejected.
        for bad_ev in (
            InboundEvent(channel_id="wecom-echo", external_message_id="e1", conversation_id="c", sender_id="bot-self-1", text="hi"),
            InboundEvent(channel_id="wecom-echo", external_message_id="e2", conversation_id="c", sender_id="other-bot", sender_type="bot", text="hi"),
        ):
            with self.assertRaises(KernelError) as ctx:
                self.center.ingest(gw, bad_ev, conn=self.conn)
            self.assertEqual(ctx.exception.error_code, ERR_ECHO_LOOP)

        # Layer 4: receipt / deliver direction rejected.
        with self.assertRaises(KernelError) as ctx4:
            self.center.ingest(
                gw,
                InboundEvent(channel_id="wecom-echo", external_message_id="e4", conversation_id="c", sender_id="owner", event_type="receipt", text="ack"),
                conn=self.conn,
            )
        self.assertEqual(ctx4.exception.error_code, ERR_ECHO_LOOP)

        # Layer 5: auto-forwarded chat.reply rejected.
        with self.assertRaises(KernelError) as ctx5:
            self.center.ingest(
                gw,
                InboundEvent(
                    channel_id="wecom-echo", external_message_id="e5", conversation_id="c", sender_id="owner",
                    text="echo", metadata={"autoForward": True, "originKind": "chat.reply"},
                ),
                conn=self.conn,
            )
        self.assertEqual(ctx5.exception.error_code, ERR_ECHO_LOOP)

        # Layer 2 + Layer 3: normal ingest -> reply produces provider_message_id -> echoing that provider_message_id back is rejected!
        rec = self.center.ingest(
            gw,
            InboundEvent(channel_id="wecom-echo", external_message_id="human-1", conversation_id="owner", sender_id="owner", text="你好"),
            conn=self.conn,
        )
        lead_actor = ActorContext(
            actor_type="lead_session", authenticated=True, lead_name="dev-lead-core", harness="antigravity", session_id="sess-core-1"
        )
        self.center.reply(lead_actor, ReplyRequest(request_id=rec.correlation_id, text="收到"), conn=self.conn)
        self.assertEqual(len(self.outbound_calls), 1)
        out_prov_id = self.outbound_calls[0]["providerMessageId"]

        with self.assertRaises(KernelError) as ctx3:
            self.center.ingest(
                gw,
                InboundEvent(channel_id="wecom-echo", external_message_id=out_prov_id, conversation_id="owner", sender_id="owner", text="收到"),
                conn=self.conn,
            )
        self.assertEqual(ctx3.exception.error_code, ERR_ECHO_LOOP)
        self.assertEqual(ctx3.exception.details.get("layer"), 3)

    def test_inter_lead_permissions_causal_budgets_cycle_and_no_reply(self) -> None:
        meta_actor = ActorContext(actor_type="lead_session", authenticated=True, lead_name="大总管")
        core_actor = ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-core")
        panel_actor = ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-panel")
        sync_actor = ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-sync")
        qa_actor = ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-qa")
        ops_actor = ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-ops")

        # Domain lead cannot `task.dispatch` without whitelist grant.
        with self.assertRaises(KernelError) as ctx_forb:
            self.center.send(core_actor, SendRequest(to_lead="dev-lead-panel", kind="task.dispatch", text="派单"), conn=self.conn)
        self.assertEqual(ctx_forb.exception.error_code, ERR_FORBIDDEN_ACTOR)

        # Grant explicit whitelist permission -> now succeeds.
        save_comm_policy(
            self.conn,
            {
                "defaults": {"allowPeerConsult": True, "allowPeerDispatch": False},
                "grants": [{"from": "dev-lead-core", "to": "dev-lead-panel", "actions": ["task.dispatch"]}],
            },
        )
        ok_disp = self.center.send(core_actor, SendRequest(to_lead="dev-lead-panel", kind="task.dispatch", text="授权派单"), conn=self.conn)
        self.assertTrue(ok_disp.ok)

        # Meta lead can dispatch to anyone; test hop=0..4 chain and hop=5 rejection.
        r0 = self.center.send(meta_actor, SendRequest(to_lead="dev-lead-core", kind="task.dispatch", text="h0"), conn=self.conn)
        r1 = self.center.send(core_actor, SendRequest(to_lead="dev-lead-panel", kind="lead.consult", text="h1", causation_id=r0.message_id), conn=self.conn)
        r2 = self.center.send(panel_actor, SendRequest(to_lead="dev-lead-sync", kind="lead.consult", text="h2", causation_id=r1.message_id), conn=self.conn)
        r3 = self.center.send(sync_actor, SendRequest(to_lead="dev-lead-qa", kind="lead.consult", text="h3", causation_id=r2.message_id), conn=self.conn)
        r4 = self.center.send(qa_actor, SendRequest(to_lead="dev-lead-ops", kind="lead.consult", text="h4", causation_id=r3.message_id), conn=self.conn)
        self.assertEqual(r4.root_id, r0.root_id)

        # hop=5 exceeds maxHop=4 -> BUDGET_EXCEEDED.
        with self.assertRaises(KernelError) as ctx_hop:
            self.center.send(ops_actor, SendRequest(to_lead="大总管", kind="lead.consult", text="h5", causation_id=r4.message_id), conn=self.conn)
        self.assertEqual(ctx_hop.exception.error_code, ERR_BUDGET_EXCEEDED)

        # Formal reply at hop=4 is still allowed (uses reserved reply slot)!
        claim_owner(self.conn, self.home, "dev-lead-ops", "sess-ops-1", harness="antigravity")
        ops_sess = ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-ops", harness="antigravity", session_id="sess-ops-1")
        rep_at_max = self.center.reply(ops_sess, ReplyRequest(request_id=r4.correlation_id, text="终态回报"), conn=self.conn)
        self.assertTrue(rep_at_max.ok)

        # Directed cycle (core -> panel -> core) in same rootId -> CYCLE_DETECTED.
        c0 = self.center.send(core_actor, SendRequest(to_lead="dev-lead-panel", kind="lead.consult", text="ping"), conn=self.conn)
        with self.assertRaises(KernelError) as ctx_cyc:
            self.center.send(panel_actor, SendRequest(to_lead="dev-lead-core", kind="lead.consult", text="loop", causation_id=c0.message_id), conn=self.conn)
        self.assertEqual(ctx_cyc.exception.error_code, ERR_CYCLE_DETECTED)

        # `no_reply` message rejects reply attempts.
        nr = self.center.send(meta_actor, SendRequest(to_lead="dev-lead-core", kind="lead.report", text="仅通知", reply_policy="no_reply"), conn=self.conn)
        claim_owner(self.conn, self.home, "dev-lead-core", "sess-core-nr", harness="antigravity")
        core_sess = ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-core", harness="antigravity", session_id="sess-core-nr")
        with self.assertRaises(KernelError) as ctx_nr:
            self.center.reply(core_sess, ReplyRequest(request_id=nr.correlation_id, text="不要回复"), conn=self.conn)
        self.assertEqual(ctx_nr.exception.error_code, ERR_REPLY_NOT_ALLOWED)

        # Tight rootId message budget cap (e.g. maxRootMessages=2) and invocation budget cap (maxRootInvocations=2).
        tight_center = MessageCenter(
            self.home,
            policy_override={"budgets": {"maxHop": 4, "maxRootMessages": 2, "maxRootInvocations": 1, "maxPairPerMin": 50}},
            dispatch_on_write=False,
        )
        b0 = tight_center.send(meta_actor, SendRequest(to_lead="dev-lead-core", kind="lead.consult", text="m1"), conn=self.conn)
        b1 = tight_center.send(core_actor, SendRequest(to_lead="dev-lead-panel", kind="lead.consult", text="m2", causation_id=b0.message_id), conn=self.conn)
        with self.assertRaises(KernelError) as ctx_bud:
            tight_center.send(panel_actor, SendRequest(to_lead="dev-lead-sync", kind="lead.consult", text="m3", causation_id=b1.message_id), conn=self.conn)
        self.assertEqual(ctx_bud.exception.error_code, ERR_BUDGET_EXCEEDED)

        # Verify invocation budget enforcement (maxRootInvocations=1).
        from runtime.message_center import enforce_invocation_budget

        enforce_invocation_budget(self.conn, root_id=b0.root_id, policy={"budgets": {"maxRootInvocations": 1}})
        with self.assertRaises(KernelError) as ctx_inv_bud:
            enforce_invocation_budget(self.conn, root_id=b0.root_id, policy={"budgets": {"maxRootInvocations": 1}})
        self.assertEqual(ctx_inv_bud.exception.error_code, ERR_BUDGET_EXCEEDED)

    def test_mcp_reply_strong_verification_and_claim_epoch_cas(self) -> None:
        self.center.register_channel(
            ADMIN, channel_id="wecom-mcp", plugin_id="builtin.wecom-notifier", account_ref="mcp", conn=self.conn
        )
        self.center.bind_channel(ADMIN, channel_id="wecom-mcp", lead_name="dev-lead-core", match={"dedicated": True}, conn=self.conn)
        claim_owner(self.conn, self.home, "dev-lead-core", "sess-real-1", harness="antigravity")
        bind_session(self.conn, self.home, "sess-other-2", "dev-lead-core", harness="antigravity")

        # Register online Antigravity runtime that accepts invoke so an active Invocation is created on sess-real-1.
        self.center.runtime_manager.registry.register(
            harness="antigravity",
            boot_id="boot-1",
            window_id="win-1",
            pid=1001,
            capabilities=["session.inspect", "session.inject", "reply.explicit"],
            transport_invoke=lambda req: SubmissionReceipt(ok=True, state="accepted", host_turn_id="turn-1"),
        )
        reg = self.center.runtime_manager.registry.list_online(harness="antigravity")[0]
        self.center.runtime_manager.registry.update_sessions(
            reg.runtime_id, reg.runtime_epoch, [{"sessionId": "sess-real-1", "projectId": "p1", "state": "idle"}]
        )

        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-mcp")
        rec = self.center.ingest(
            gw,
            InboundEvent(channel_id="wecom-mcp", external_message_id="mcp-in-1", conversation_id="owner", sender_id="owner", text="查状态"),
            conn=self.conn,
        )
        self.assertEqual(rec.state, "accepted")

        # 1. Unauthenticated actor rejected.
        with self.assertRaises(KernelError) as ctx_unauth:
            self.center.reply(ActorContext(actor_type="lead_session", authenticated=False, lead_name="dev-lead-core"), ReplyRequest(request_id=rec.correlation_id, text="x"), conn=self.conn)
        self.assertEqual(ctx_unauth.exception.error_code, ERR_UNAUTHORIZED)

        # 2. Wrong lead (forged identity) rejected.
        claim_owner(self.conn, self.home, "dev-lead-panel", "sess-panel-1", harness="antigravity")
        with self.assertRaises(KernelError) as ctx_wrong_lead:
            self.center.reply(
                ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-panel", harness="antigravity", session_id="sess-panel-1"),
                ReplyRequest(request_id=rec.correlation_id, text="伪造回复"),
                conn=self.conn,
            )
        self.assertEqual(ctx_wrong_lead.exception.error_code, ERR_FORBIDDEN_ACTOR)

        # 3. Wrong session of the SAME lead rejected (invocation belongs to sess-real-1, not sess-other-2).
        with self.assertRaises(KernelError) as ctx_wrong_sess:
            self.center.reply(
                ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-core", harness="antigravity", session_id="sess-other-2"),
                ReplyRequest(request_id=rec.correlation_id, text="错会话回复"),
                conn=self.conn,
            )
        self.assertEqual(ctx_wrong_sess.exception.error_code, ERR_SESSION_MISMATCH)

        # 4. Correct session succeeds + duplicate terminal rejected + idempotent replay accepted.
        valid_actor = ActorContext(
            actor_type="lead_session", authenticated=True, lead_name="dev-lead-core", harness="antigravity", session_id="sess-real-1"
        )
        rep1 = self.center.reply(
            valid_actor, ReplyRequest(request_id=rec.correlation_id, text="一切正常", idempotency_key="rep-k1"), conn=self.conn
        )
        self.assertFalse(rep1.deduplicated)
        self.assertEqual(rep1.state, "completed")
        self.assertEqual(len(self.outbound_calls), 1)

        rep_idem = self.center.reply(
            valid_actor, ReplyRequest(request_id=rec.correlation_id, text="一切正常", idempotency_key="rep-k1"), conn=self.conn
        )
        self.assertTrue(rep_idem.deduplicated)
        self.assertEqual(rep_idem.message_id, rep1.message_id)

        with self.assertRaises(KernelError) as ctx_dup:
            self.center.reply(valid_actor, ReplyRequest(request_id=rec.correlation_id, text="第二次篡改回复"), conn=self.conn)
        self.assertEqual(ctx_dup.exception.error_code, ERR_DUPLICATE_TERMINAL)

        # 5. claim_epoch CAS concurrency guard on Delivery.
        no_disp_center = MessageCenter(self.home, dispatch_on_write=False)
        sent = no_disp_center.send(
            ActorContext(actor_type="lead_session", authenticated=True, lead_name="大总管"),
            SendRequest(to_lead="dev-lead-core", kind="lead.consult", text="cas test"),
            conn=self.conn,
        )
        t0 = now_ms()
        c1 = claim_delivery_by_id(self.conn, sent.delivery_id, worker_id="w1", ttl_ms=1000, now_ms_val=t0)
        self.assertIsNotNone(c1)
        assert c1 is not None
        self.assertEqual(c1.claim_epoch, 1)
        # Worker 2 takes over after claim expiry -> epoch bumps to 2.
        c2 = claim_delivery_by_id(self.conn, sent.delivery_id, worker_id="w2", ttl_ms=5000, now_ms_val=t0 + 2000)
        self.assertIsNotNone(c2)
        assert c2 is not None
        self.assertEqual(c2.claim_epoch, 2)
        # Stale worker 1 with epoch=1 MUST be rejected by CAS fence!
        with self.assertRaises(KernelError) as ctx_cas:
            transition_delivery(
                self.conn,
                sent.delivery_id,
                expected_states=("claimed",),
                target_state="submitted",
                claimed_by="w1",
                claim_epoch=1,
                now_ms_val=t0 + 2100,
            )
        self.assertEqual(ctx_cas.exception.error_code, ERR_EPOCH_MISMATCH)

    def test_four_equal_runtime_drivers_and_unknown_reconcile(self) -> None:
        claude_cmds: list[list[str]] = []
        codex_cmds: list[list[str]] = []

        def _mock_claude(cmd, cwd, timeout_s):
            claude_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="Claude 已完成分析", stderr="")

        def _mock_codex(cmd, cwd, timeout_s):
            codex_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="Codex 已输出结论", stderr="")

        mgr = RuntimeManager()
        mgr.register_driver(ClaudeCLIDriver(bin_path="claude", enabled=True, runner=_mock_claude))
        mgr.register_driver(CodexCLIDriver(bin_path="codex", enabled=True, runner=_mock_codex))

        for h in ("antigravity", "claude", "codex", "cursor"):
            drv = mgr.get_driver(h)
            self.assertIsNotNone(drv)
            self.assertIsInstance(drv, RuntimeDriver)

        matrix = mgr.capabilities_matrix()
        self.assertEqual(set(matrix.keys()), {"antigravity", "claude", "codex", "cursor"})
        self.assertFalse(matrix["cursor"]["activeWake"])
        self.assertTrue(matrix["cursor"]["passiveReceive"])
        self.assertTrue(matrix["cursor"]["explicitReply"])
        self.assertTrue(matrix["antigravity"]["activeWake"])
        self.assertTrue(matrix["claude"]["activeWake"])
        self.assertTrue(matrix["codex"]["activeWake"])

        # Multi-window Antigravity selection: 2 windows never overwrite each other.
        r_w1 = mgr.registry.register(
            harness="antigravity", boot_id="b1", window_id="w1", pid=11,
            capabilities=["session.inspect", "session.inject", "reply.explicit"],
        )
        r_w2 = mgr.registry.register(
            harness="antigravity", boot_id="b1", window_id="w2", pid=12,
            capabilities=["session.inspect", "session.inject", "reply.explicit"],
        )
        self.assertNotEqual(r_w1.runtime_id, r_w2.runtime_id)
        mgr.registry.update_sessions(r_w1.runtime_id, r_w1.runtime_epoch, [{"sessionId": "s-w1", "projectId": "p1", "state": "idle"}])
        mgr.registry.update_sessions(r_w2.runtime_id, r_w2.runtime_epoch, [{"sessionId": "s-w2", "projectId": "p2", "state": "idle"}])
        self.assertEqual(mgr.registry.select(ExecutionTarget(lead_name="a", harness="antigravity", session_id="s-w1")).runtime_id, r_w1.runtime_id)
        self.assertEqual(mgr.registry.select(ExecutionTarget(lead_name="b", harness="antigravity", session_id="s-w2")).runtime_id, r_w2.runtime_id)
        # Unrelated session never guesses a random window.
        self.assertIsNone(mgr.registry.select(ExecutionTarget(lead_name="c", harness="antigravity", session_id="s-unknown")))

        # End-to-end dispatch across Claude, Codex, and Cursor!
        center = MessageCenter(self.home, runtime_manager=mgr, channel_deliverer=self.deliverer, dispatch_on_write=True)
        center.register_channel(ADMIN, channel_id="wecom-4", plugin_id="builtin.wecom-notifier", account_ref="four", conn=self.conn)
        center.bind_channel(ADMIN, channel_id="wecom-4", lead_name="dev-lead-core", match={"prefixes": ["@core"]}, conn=self.conn)
        center.bind_channel(ADMIN, channel_id="wecom-4", lead_name="dev-lead-panel", match={"prefixes": ["@panel"]}, conn=self.conn)
        center.bind_channel(ADMIN, channel_id="wecom-4", lead_name="dev-lead-sync", match={"prefixes": ["@sync"]}, conn=self.conn)

        claim_owner(self.conn, self.home, "dev-lead-core", "claude-sess-01", harness="claude")
        claim_owner(self.conn, self.home, "dev-lead-panel", "codex-sess-01", harness="codex")
        claim_owner(self.conn, self.home, "dev-lead-sync", "cursor-sess-01", harness="cursor")
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-4")

        rc_cl = center.ingest(gw, InboundEvent(channel_id="wecom-4", external_message_id="c1", conversation_id="u", sender_id="u", text="@core 跑一下"), conn=self.conn)
        self.assertEqual(rc_cl.state, "completed")
        self.assertEqual(claude_cmds[0][:3], ["claude", "--resume", "claude-sess-01"])

        rc_cx = center.ingest(gw, InboundEvent(channel_id="wecom-4", external_message_id="c2", conversation_id="u", sender_id="u", text="@panel 跑一下"), conn=self.conn)
        self.assertEqual(rc_cx.state, "completed")
        self.assertEqual(codex_cmds[0][:4], ["codex", "exec", "resume", "codex-sess-01"])

        # Cursor stays queued with PASSIVE_RECEIVE_ONLY (never errors out, never burns attempts).
        rc_cu = center.ingest(gw, InboundEvent(channel_id="wecom-4", external_message_id="c3", conversation_id="u", sender_id="u", text="@sync 排队"), conn=self.conn)
        self.assertEqual(rc_cu.state, "queued")
        cu_del = get_delivery(self.conn, rc_cu.delivery_id)
        self.assertEqual(cu_del.last_error_code, "PASSIVE_RECEIVE_ONLY")
        self.assertEqual(cu_del.attempt_count, 0)

        # Uncertain submit -> enters `unknown`, then reconcile_stale transitions when driver confirms running.
        def _timeout_invoke(req):
            raise TimeoutError("simulated mid-flight timeout")

        r_unk = mgr.registry.register(
            harness="antigravity", boot_id="b-unk", window_id="w-unk", pid=99,
            capabilities=["session.inspect", "session.inject", "reply.explicit"],
            transport_invoke=_timeout_invoke,
            transport_inspect=lambda s: SessionRef and type("S", (), {"state": "running"})(),
        )
        mgr.registry.update_sessions(r_unk.runtime_id, r_unk.runtime_epoch, [{"sessionId": "agy-unk-1", "projectId": "p", "state": "idle"}])
        claim_owner(self.conn, self.home, "dev-lead-qa", "agy-unk-1", harness="antigravity")
        center.bind_channel(ADMIN, channel_id="wecom-4", lead_name="dev-lead-qa", match={"prefixes": ["@qa"]}, conn=self.conn)
        rc_unk = center.ingest(gw, InboundEvent(channel_id="wecom-4", external_message_id="c4", conversation_id="u", sender_id="u", text="@qa 超时测试"), conn=self.conn)
        self.assertEqual(rc_unk.state, "unknown")
        stats = center.reconcile_stale(conn=self.conn)
        self.assertEqual(stats["reconciledRunning"], 1)
        self.assertEqual(get_delivery(self.conn, rc_unk.delivery_id).state, "accepted")


class TestAsyncioTransports(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dlmc-tr-")
        self.home = Path(self._tmp.name)
        conn = open_db(self.home)
        try:
            _seed_leads(conn, self.home)
            claim_owner(conn, self.home, "dev-lead-core", "conv-rt-live-1", harness="antigravity")
        finally:
            conn.close()
        self.center = MessageCenter(self.home, dispatch_on_write=True)
        self.center.register_channel(
            ADMIN, channel_id="wecom-default", plugin_id="builtin.wecom-notifier", account_ref="default"
        )
        self.center.bind_channel(
            ADMIN, channel_id="wecom-default", lead_name="dev-lead-core", match={"prefixes": ["@core"], "default": True}
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_runtime_uds_t15_2_protocol_roundtrip_and_channel_uds(self) -> None:
        server = MessageCenterTransportServer(self.home, self.center, enable_wecom_http=False)
        ch_tok = server.issue_channel_token("wecom-default")
        with server:
            self.assertEqual(stat.S_IMODE(server.runtime_sock_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(server.channel_sock_path.stat().st_mode), 0o600)

            # Connect real UDS client to dev-lead-runtime.sock using exact T15-2 wire format.
            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli.settimeout(5.0)
            cli.connect(str(server.runtime_sock_path))
            rfile = cli.makefile("r", encoding="utf-8")
            try:
                # 1. runtime.register -> runtime.register.ack
                reg_req = {
                    "v": 1,
                    "op": "runtime.register",
                    "requestId": "reg-01",
                    "runtime": {
                        "harness": "antigravity",
                        "bootId": "boot-real",
                        "windowId": "win-real",
                        "pid": os.getpid(),
                        "projectIds": ["proj-dev-lead"],
                        "capabilities": ["session.inspect", "session.inject", "reply.explicit"],
                        "maxConcurrency": 4,
                    },
                }
                cli.sendall((json.dumps(reg_req) + "\n").encode("utf-8"))
                reg_ack = json.loads(rfile.readline())
                self.assertTrue(reg_ack["ok"])
                self.assertEqual(reg_ack["op"], "runtime.register.ack")
                self.assertEqual(reg_ack["requestId"], "reg-01")
                self.assertTrue(reg_ack["runtimeId"].startswith("rt-"))
                self.assertEqual(reg_ack["runtimeEpoch"], 1)
                self.assertEqual(reg_ack["heartbeatIntervalMs"], 10000)
                self.assertEqual(reg_ack["leaseTtlMs"], 30000)

                rid, epoch = reg_ack["runtimeId"], reg_ack["runtimeEpoch"]

                # 2. runtime.sessions
                sess_msg = {
                    "v": 1,
                    "op": "runtime.sessions",
                    "requestId": "sess-01",
                    "runtimeId": rid,
                    "runtimeEpoch": epoch,
                    "sessions": [{"sessionId": "conv-rt-live-1", "projectId": "proj-dev-lead", "state": "idle"}],
                }
                cli.sendall((json.dumps(sess_msg) + "\n").encode("utf-8"))
                sess_ack = json.loads(rfile.readline())
                self.assertTrue(sess_ack["ok"])
                self.assertEqual(sess_ack["op"], "runtime.sessions.ack")

                # 3. runtime.heartbeat -> runtime.heartbeat.ack
                hb_msg = {"v": 1, "op": "runtime.heartbeat", "runtimeId": rid, "runtimeEpoch": epoch}
                cli.sendall((json.dumps(hb_msg) + "\n").encode("utf-8"))
                hb_ack = json.loads(rfile.readline())
                self.assertTrue(hb_ack["ok"])
                self.assertEqual(hb_ack["op"], "runtime.heartbeat.ack")

                # 4. Bidirectional runtime.invoke + runtime.inspect while client responds on background thread!
                received_frames: list[dict] = []

                def _client_responder() -> None:
                    for _ in range(2):
                        line = rfile.readline()
                        if not line:
                            break
                        frame = json.loads(line)
                        received_frames.append(frame)
                        if frame.get("op") == "runtime.invoke":
                            ack = {
                                "v": 1,
                                "op": "runtime.invoke.ack",
                                "requestId": frame["requestId"],
                                "invocationId": frame["invocationId"],
                                "ok": True,
                                "accepted": True,
                                "error": "",
                            }
                            cli.sendall((json.dumps(ack) + "\n").encode("utf-8"))
                        elif frame.get("op") == "runtime.inspect":
                            ack = {
                                "v": 1,
                                "op": "runtime.inspect.ack",
                                "requestId": frame["requestId"],
                                "ok": True,
                                "state": "idle",
                            }
                            cli.sendall((json.dumps(ack) + "\n").encode("utf-8"))

                responder = threading.Thread(target=_client_responder, daemon=True)
                responder.start()

                # Trigger live ingest -> Center pushes `runtime.invoke` to our UDS client!
                gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-default")
                rec = self.center.ingest(
                    gw,
                    InboundEvent(
                        channel_id="wecom-default",
                        external_message_id="live-uds-1",
                        conversation_id="owner",
                        sender_id="owner",
                        text="@core 双向 UDS 测试",
                    ),
                )
                self.assertEqual(rec.state, "accepted")

                # Trigger live `runtime.inspect` round-trip.
                insp = self.center.runtime_manager.inspect(
                    ExecutionTarget(lead_name="dev-lead-core", harness="antigravity", session_id="conv-rt-live-1")
                )
                self.assertEqual(insp.state, "idle")
                responder.join(timeout=3.0)

                # 1. Verify runtime.invoke omits `projectId` when unspecified (P0-3), and carries 8-char JSON reply_token.
                ops = [f["op"] for f in received_frames]
                self.assertEqual(ops, ["runtime.invoke", "runtime.inspect"])
                inv_frame = received_frames[0]
                self.assertEqual(inv_frame["sessionId"], "conv-rt-live-1")
                self.assertNotIn("projectId", inv_frame)
                inv_footer = json.loads(inv_frame["prompt"].splitlines()[-1])
                self.assertIsInstance(inv_footer["message_id"], int)
                self.assertIn("reply_token", inv_footer)
                self.assertEqual(inv_frame["timeoutMs"], 30000)

                # Extract plaintext 8-char Crockford Base32 reply_token from JSON footer; plaintext is NEVER stored in SQLite!
                plain_reply_token = str(inv_footer["reply_token"])
                self.assertEqual(len(plain_reply_token), 8)
                conn_chk = open_db(self.home)
                try:
                    inv_rows = conn_chk.execute("SELECT reply_token_hash FROM mc_invocations").fetchall()
                    self.assertTrue(any(len(str(r["reply_token_hash"])) == 64 for r in inv_rows))
                    all_db_text = json.dumps([dict(r) for r in conn_chk.execute("SELECT * FROM mc_invocations").fetchall()])
                    self.assertNotIn(plain_reply_token, all_db_text)
                finally:
                    conn_chk.close()

                # Wrong reply_token -> Fail-Closed ERR_UNAUTHORIZED.
                with self.assertRaises(KernelError) as ctx_bad_tok:
                    self.center.reply(
                        ActorContext(actor_type="lead_session", authenticated=False),
                        ReplyRequest(request_id=rec.correlation_id, text="伪造", reply_token="deadbeef" * 6),
                    )
                self.assertEqual(ctx_bad_tok.exception.error_code, ERR_UNAUTHORIZED)

                # Valid reply_token with unauthenticated shared MCP ActorContext -> deterministic attribution succeeds!
                tok_rep = self.center.reply(
                    ActorContext(actor_type="lead_session", authenticated=False),
                    ReplyRequest(request_id=rec.correlation_id, text="零信任 token 回复成功", reply_token=plain_reply_token, idempotency_key="tok-k1"),
                )
                self.assertTrue(tok_rep.ok)

                # Reusing the same reply_token for a different terminal reply -> ERR_DUPLICATE_TERMINAL.
                with self.assertRaises(KernelError) as ctx_reuse:
                    self.center.reply(
                        None,
                        ReplyRequest(request_id=rec.correlation_id, text="二次篡改", reply_token=plain_reply_token),
                    )
                self.assertEqual(ctx_reuse.exception.error_code, ERR_DUPLICATE_TERMINAL)

                # Verify mc_runtimes persistence.
                conn = open_db(self.home)
                try:
                    rts = list_runtime_records(conn, state="online")
                    self.assertTrue(any(r["runtimeId"] == rid for r in rts))
                finally:
                    conn.close()
            finally:
                rfile.close()
                cli.close()

            # Test dev-lead-channel.sock fail-closed auth + valid channel.ingest.
            bad_ch = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            bad_ch.settimeout(3.0)
            bad_ch.connect(str(server.channel_sock_path))
            try:
                bad_ch.sendall((json.dumps({"v": 1, "op": "channel.register", "requestId": "c1", "channelId": "wecom-default", "token": "wrong"}) + "\n").encode())
                resp = json.loads(bad_ch.makefile("r").readline())
                self.assertFalse(resp["ok"])
                self.assertEqual(resp["errorCode"], ERR_UNAUTHORIZED)
            finally:
                bad_ch.close()

            good_ch = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            good_ch.settimeout(3.0)
            good_ch.connect(str(server.channel_sock_path))
            gr = good_ch.makefile("r", encoding="utf-8")
            try:
                good_ch.sendall((json.dumps({"v": 1, "op": "channel.register", "requestId": "c2", "channelId": "wecom-default", "token": ch_tok}) + "\n").encode())
                self.assertTrue(json.loads(gr.readline())["ok"])
                good_ch.sendall(
                    (
                        json.dumps(
                            {
                                "v": 1,
                                "op": "channel.ingest",
                                "requestId": "c3",
                                "channelId": "wecom-default",
                                "event": {
                                    "chat_id": "owner",
                                    "chat_type": "direct",
                                    "message_id": "ch-uds-1",
                                    "sender_id": "owner",
                                    "mentioned": True,
                                    "content": {"text": "@core via channel sock"},
                                },
                            }
                        )
                        + "\n"
                    ).encode()
                )
                ing_ack = json.loads(gr.readline())
                self.assertTrue(ing_ack["ok"], ing_ack)
                self.assertEqual(ing_ack["leadName"], "dev-lead-core")

                # Phase 3B: channel.sock strictly rejects removed legacy payloads and forbidden `meta` field with INVALID_ARGS
                good_ch.sendall(
                    (
                        json.dumps(
                            {
                                "v": 1,
                                "op": "channel.ingest",
                                "requestId": "c4",
                                "channelId": "wecom-default",
                                "event": {
                                    "externalMessageId": "ch-uds-rcpt",
                                    "conversationId": "owner",
                                    "senderId": "owner",
                                    "eventType": "receipt",
                                    "content": {"type": "text", "text": "ack"},
                                },
                            }
                        )
                        + "\n"
                    ).encode()
                )
                rcpt_ack = json.loads(gr.readline())
                self.assertFalse(rcpt_ack["ok"])
                self.assertEqual(rcpt_ack["errorCode"], ERROR_INVALID_ARGS)

                good_ch.sendall(
                    (
                        json.dumps(
                            {
                                "v": 1,
                                "op": "channel.ingest",
                                "requestId": "c5",
                                "channelId": "wecom-default",
                                "event": {
                                    "chat_id": "owner",
                                    "chat_type": "direct",
                                    "message_id": "ch-uds-meta",
                                    "sender_id": "owner",
                                    "mentioned": True,
                                    "content": {"text": "meta-not-allowed"},
                                    "meta": {"autoForward": True},
                                },
                            }
                        )
                        + "\n"
                    ).encode()
                )
                fwd_ack = json.loads(gr.readline())
                self.assertFalse(fwd_ack["ok"])
                self.assertEqual(fwd_ack["errorCode"], ERROR_INVALID_ARGS)
            finally:
                gr.close()
                good_ch.close()

    def test_wecom_http_inbound_auth_ingest_and_pid_token_cleanup(self) -> None:
        server = MessageCenterTransportServer(self.home, self.center, enable_wecom_http=True)
        server.start()
        bridge_path = self.home / "wecom-bridge.json"
        try:
            self.assertTrue(bridge_path.is_file())
            self.assertEqual(stat.S_IMODE(bridge_path.stat().st_mode), 0o600)
            doc = json.loads(bridge_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["pid"], os.getpid())
            self.assertEqual(len(doc["token"]), 64)
            self.assertTrue(doc["url"].startswith("http://127.0.0.1:"))
            self.assertTrue(doc["url"].endswith("/v1/channels/wecom/inbound"))

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            # 1. Missing / wrong token -> 401
            req_unauth = urllib.request.Request(
                doc["url"],
                data=b'{"msg_id":"x","from_userid":"u","text":"hi","source":"wecom"}',
                headers={"Content-Type": "application/json", "Authorization": "Bearer wrong-token"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx401:
                opener.open(req_unauth, timeout=3)
            self.assertEqual(ctx401.exception.code, 401)
            self.assertNotIn(doc["token"], ctx401.exception.read().decode("utf-8"))
            ctx401.exception.close()

            # 2. Wrong path -> 404; wrong method -> 405; oversized body -> 413
            base = doc["url"].rsplit("/v1/", 1)[0]
            with self.assertRaises(urllib.error.HTTPError) as ctx404:
                opener.open(urllib.request.Request(f"{base}/other", data=b"{}", method="POST"), timeout=3)
            self.assertEqual(ctx404.exception.code, 404)
            ctx404.exception.close()

            with self.assertRaises(urllib.error.HTTPError) as ctx405:
                opener.open(urllib.request.Request(doc["url"], method="GET"), timeout=3)
            self.assertEqual(ctx405.exception.code, 405)
            ctx405.exception.close()

            # Oversized Content-Length (> 1 MiB) -> 413 immediately without buffering body.
            with socket.create_connection(("127.0.0.1", server.wecom_port), timeout=3) as raw_http:
                raw_http.sendall(
                    (
                        f"POST /v1/channels/wecom/inbound HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{server.wecom_port}\r\n"
                        f"Authorization: Bearer {doc['token']}\r\n"
                        f"Content-Length: {1024 * 1024 + 16}\r\n\r\n"
                    ).encode("ascii")
                )
                resp_raw = raw_http.recv(4096).decode("utf-8", errors="replace")
                self.assertIn("413", resp_raw.splitlines()[0])
                self.assertIn("PAYLOAD_TOO_LARGE", resp_raw)

            # P2-1: Non-WeCom channel_id or arbitrary unknown channel_id MUST be rejected with 403!
            self.center.register_channel(
                ADMIN, channel_id="slack-eng", plugin_id="builtin.webhook-notifier", account_ref="slack-eng"
            )
            for forbidden_cid in ("slack-eng", "unregistered-other"):
                req_forb = urllib.request.Request(
                    doc["url"],
                    data=json.dumps(
                        {
                            "msg_id": f"forb-{forbidden_cid}",
                            "from_userid": "u1",
                            "text": "@core 跨通道越权测试",
                            "channel_id": forbidden_cid,
                            "source": "wecom",
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {doc['token']}"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx403:
                    opener.open(req_forb, timeout=3)
                self.assertEqual(ctx403.exception.code, 403)
                ctx403.exception.close()

            # 3. Valid Bearer token + pure 7-field v1 payload -> 202 Accepted & persisted in SQLite!
            body = json.dumps(
                {
                    "chat_id": "owner-u1",
                    "chat_type": "direct",
                    "message_id": "wecom-http-msg-1",
                    "sender_id": "owner-u1",
                    "mentioned": True,
                    "content": {"text": "@core 企微 HTTP 入站测试"},
                }
            ).encode("utf-8")
            req_ok = urllib.request.Request(
                doc["url"],
                data=body,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {doc['token']}"},
                method="POST",
            )
            with opener.open(req_ok, timeout=3) as resp:
                self.assertEqual(resp.status, 202)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["leadName"], "dev-lead-core")
                self.assertFalse(data["deduplicated"])

            # Replay same msg_id -> 202 Accepted with deduplicated=True
            with opener.open(req_ok, timeout=3) as resp2:
                self.assertEqual(resp2.status, 202)
                data2 = json.loads(resp2.read().decode("utf-8"))
                self.assertTrue(data2["deduplicated"])
                self.assertEqual(data2["messageId"], data["messageId"])
        finally:
            server.stop()

        # Matching pid+token cleaned up automatically on stop().
        self.assertFalse(bridge_path.exists())

        # Verify pid+token guard: if another process overwrote wecom-bridge.json, stop() MUST NOT delete it!
        server2 = MessageCenterTransportServer(self.home, self.center, enable_wecom_http=True)
        server2.start()
        foreign = {"url": "http://127.0.0.1:1/v1/channels/wecom/inbound", "token": "foreign-token", "pid": os.getpid() + 99999, "updated_at_ms": now_ms()}
        bridge_path.write_text(json.dumps(foreign), encoding="utf-8")
        server2.stop()
        self.assertTrue(bridge_path.is_file())
        self.assertEqual(json.loads(bridge_path.read_text(encoding="utf-8"))["token"], "foreign-token")


class TestReviewFixRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dlmc-reg-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)
        _seed_leads(self.conn, self.home)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_p1_1_non_blocking_dispatcher_notify_and_wake_listener(self) -> None:
        center = MessageCenter(self.home, dispatch_on_write=False)
        woken_count = []
        center.dispatcher.add_wake_listener(lambda: woken_count.append(1))
        meta = ActorContext(actor_type="lead_session", authenticated=True, lead_name="大总管")
        rec = center.send(meta, SendRequest(to_lead="dev-lead-core", kind="lead.consult", text="async wake"), conn=self.conn)
        self.assertEqual(rec.state, "queued")
        self.assertTrue(center.dispatcher.wait_for_wake(timeout=0.5))
        self.assertGreaterEqual(len(woken_count), 1)

    def test_p1_3_and_p2_4_reconcile_reclaims_deadlocked_running_and_survives_cas_conflict(self) -> None:
        mgr = RuntimeManager()
        r1 = mgr.registry.register(
            harness="antigravity", boot_id="b-dead", window_id="w-dead", pid=201,
            capabilities=["session.inspect", "session.inject", "reply.explicit"],
            transport_invoke=lambda req: SubmissionReceipt(ok=True, state="accepted"),
        )
        mgr.registry.update_sessions(r1.runtime_id, r1.runtime_epoch, [{"sessionId": "sess-lock-1", "projectId": "p1", "state": "idle"}])
        claim_owner(self.conn, self.home, "dev-lead-core", "sess-lock-1", harness="antigravity")

        center = MessageCenter(self.home, runtime_manager=mgr, dispatch_on_write=True)
        meta = ActorContext(actor_type="lead_session", authenticated=True, lead_name="大总管")
        sent1 = center.send(meta, SendRequest(to_lead="dev-lead-core", kind="lead.consult", text="first"), conn=self.conn)
        self.assertEqual(sent1.state, "accepted")

        # Simulate host runtime crash/disconnect -> previously idx_mc_active_session permanently deadlocked sess-lock-1!
        mgr.registry.unregister(r1.runtime_id, r1.runtime_epoch)
        stats = center.reconcile_stale(conn=self.conn)
        self.assertEqual(stats["reconciledFailed"], 1)
        self.assertEqual(get_delivery(self.conn, sent1.delivery_id).state, "failed")

        # Reconnect runtime on a new epoch -> new message dispatches cleanly with ZERO SESSION_BUSY deadlock!
        r2 = mgr.registry.register(
            harness="antigravity", boot_id="b-dead", window_id="w-dead", pid=202,
            capabilities=["session.inspect", "session.inject", "reply.explicit"],
            transport_invoke=lambda req: SubmissionReceipt(ok=True, state="accepted"),
        )
        mgr.registry.update_sessions(r2.runtime_id, r2.runtime_epoch, [{"sessionId": "sess-lock-1", "projectId": "p1", "state": "idle"}])
        sent2 = center.send(meta, SendRequest(to_lead="dev-lead-core", kind="lead.consult", text="second"), conn=self.conn)
        self.assertEqual(sent2.state, "accepted")

        # P2-4: Simulate a concurrent reply() finishing one `unknown` invocation mid-reconcile -> batch MUST NOT abort!
        claim_owner(self.conn, self.home, "dev-lead-panel", "sess-cas-2", harness="antigravity")
        r_unk = mgr.registry.register(
            harness="antigravity", boot_id="b-cas", window_id="w-cas", pid=203,
            capabilities=["session.inspect", "session.inject", "reply.explicit"],
            transport_invoke=lambda req: (_ for _ in ()).throw(TimeoutError("mid-flight")),
        )
        mgr.registry.update_sessions(
            r_unk.runtime_id, r_unk.runtime_epoch,
            [{"sessionId": "sess-cas-2", "projectId": "p2", "state": "idle"}],
        )
        u1 = center.send(meta, SendRequest(to_lead="dev-lead-panel", kind="lead.consult", text="cas-u1"), conn=self.conn)
        self.assertEqual(u1.state, "unknown")

        orig_reconcile = mgr.reconcile
        cas_triggered = {"done": False}

        def _racy_reconcile(harness, invocation_id, **kwargs):
            if not cas_triggered["done"] and kwargs.get("session_id") == "sess-cas-2":
                cas_triggered["done"] = True
                # Concurrently complete u1 while reconcile_stale holds the old `unknown` snapshot!
                panel_actor = ActorContext(
                    actor_type="lead_session", authenticated=True, lead_name="dev-lead-panel",
                    harness="antigravity", session_id="sess-cas-2",
                )
                center.reply(panel_actor, ReplyRequest(request_id=u1.correlation_id, text="并发完结"), conn=self.conn)
                return InvocationStatus(invocation_id=invocation_id, state="failed")
            return orig_reconcile(harness, invocation_id, **kwargs)

        mgr.reconcile = _racy_reconcile  # type: ignore[method-assign]
        # Force TTL expiry on sent2 as well so we verify reconcile_stale completes the whole batch past the CAS race!
        future_ts = now_ms() + 20 * 60 * 1000
        stats2 = center.reconcile_stale(conn=self.conn, now_ms_val=future_ts)
        self.assertTrue(cas_triggered["done"])
        self.assertGreaterEqual(stats2["reconciledFailed"], 1)
        self.assertEqual(get_delivery(self.conn, sent2.delivery_id).state, "failed")

    def test_p2_2_self_send_3_node_cycle_implicit_causation_and_formal_reply_budget(self) -> None:
        mgr = RuntimeManager()
        r_live = mgr.registry.register(
            harness="antigravity", boot_id="b-cyc", window_id="w-cyc", pid=301,
            capabilities=["session.inspect", "session.inject", "reply.explicit"],
            transport_invoke=lambda req: SubmissionReceipt(ok=True, state="accepted"),
        )
        mgr.registry.update_sessions(
            r_live.runtime_id, r_live.runtime_epoch,
            [{"sessionId": "sess-panel-cyc", "projectId": "p", "state": "idle"}],
        )
        claim_owner(self.conn, self.home, "dev-lead-panel", "sess-panel-cyc", harness="antigravity")
        center = MessageCenter(self.home, runtime_manager=mgr, dispatch_on_write=True)

        core = ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-core")
        panel = ActorContext(
            actor_type="lead_session", authenticated=True, lead_name="dev-lead-panel",
            harness="antigravity", session_id="sess-panel-cyc",
        )
        sync = ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-sync")

        # 1. Self-send forbidden.
        with self.assertRaises(KernelError) as ctx_self:
            center.send(core, SendRequest(to_lead="dev-lead-core", kind="lead.consult", text="self"), conn=self.conn)
        self.assertEqual(ctx_self.exception.error_code, ERR_CYCLE_DETECTED)

        # 2. Implicit causation inheritance from active session invocation (omitting causation_id still inherits root_id/hop & blocks cycle!).
        s0 = center.send(core, SendRequest(to_lead="dev-lead-panel", kind="lead.consult", text="start"), conn=self.conn)
        self.assertEqual(s0.state, "accepted")
        # panel omits `causation_id` AND `actor.invocation_id`, trying to reset hop=0 and ping core back -> blocked as CYCLE_DETECTED!
        with self.assertRaises(KernelError) as ctx_imp_cyc:
            center.send(panel, SendRequest(to_lead="dev-lead-core", kind="lead.consult", text="sneaky loop"), conn=self.conn)
        self.assertEqual(ctx_imp_cyc.exception.error_code, ERR_CYCLE_DETECTED)

        # 3. 3-node cycle (core -> panel -> sync -> core) blocked!
        s1 = center.send(panel, SendRequest(to_lead="dev-lead-sync", kind="lead.consult", text="hop2"), conn=self.conn)
        self.assertEqual(s1.root_id, s0.root_id)
        with self.assertRaises(KernelError) as ctx_3cyc:
            center.send(sync, SendRequest(to_lead="dev-lead-core", kind="lead.consult", text="3-node cycle", causation_id=s1.message_id), conn=self.conn)
        self.assertEqual(ctx_3cyc.exception.error_code, ERR_CYCLE_DETECTED)

        # 4. Formal reply succeeds even when root_messages is already at maxRootMessages cap!
        tight = MessageCenter(
            self.home, policy_override={"budgets": {"maxHop": 4, "maxRootMessages": 1, "maxRootInvocations": 12}},
            dispatch_on_write=False,
        )
        claim_owner(self.conn, self.home, "dev-lead-qa", "sess-qa-1", harness="antigravity")
        m1 = tight.send(core, SendRequest(to_lead="dev-lead-qa", kind="lead.consult", text="at cap"), conn=self.conn)
        qa_sess = ActorContext(actor_type="lead_session", authenticated=True, lead_name="dev-lead-qa", harness="antigravity", session_id="sess-qa-1")
        rep_ok = tight.reply(qa_sess, ReplyRequest(request_id=m1.correlation_id, text="终态回复不受消息数满拦截"), conn=self.conn)
        self.assertTrue(rep_ok.ok)

    def test_p2_3_cli_driver_env_sanitization_double_dash_cwd_and_timeout_hygiene(self) -> None:
        captured: list[tuple[list[str], str | None, dict[str, str]]] = []

        def _capture_runner(cmd, cwd, timeout_s, env):
            captured.append((cmd, cwd, env))
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        os.environ["ANTIGRAVITY_CSRF_TOKEN"] = "secret-csrf-must-not-leak"
        os.environ["DEV_LEAD_WECOM_IPC_TOKEN"] = "secret-ipc-must-not-leak"
        try:
            codex_drv = CodexCLIDriver(bin_path="codex", enabled=True, runner=_capture_runner)
            from runtime.drivers.base import InvocationRequest

            req = InvocationRequest(
                invocation_id="inv-cli-1", delivery_id="del-cli-1", message_id="msg-cli-1",
                request_id="req-cli-1", lead_name="dev-lead-core", harness="codex",
                session_id="codex-sess-99", prompt="--flag-looking-prompt", cwd=str(self.home),
            )
            rc = codex_drv.submit(req)
            self.assertTrue(rc.ok)
            cmd, cwd, env = captured[0]
            self.assertEqual(cmd, ["codex", "exec", "resume", "codex-sess-99", "--", "--flag-looking-prompt"])
            self.assertEqual(cwd, str(self.home))
            self.assertEqual(env["DEV_LEAD_SESSION_ID"], "codex-sess-99")
            self.assertEqual(env["DEV_LEAD_INVOCATION_ID"], "inv-cli-1")
            self.assertEqual(env["DEV_LEAD_LEAD_NAME"], "dev-lead-core")
            self.assertEqual(env["DEV_LEAD_HARNESS"], "codex")
            self.assertNotIn("ANTIGRAVITY_CSRF_TOKEN", env)
            self.assertNotIn("DEV_LEAD_WECOM_IPC_TOKEN", env)

            # Nonexistent cwd fails closed with INVALID_CWD.
            bad_cwd = codex_drv.submit(
                InvocationRequest(
                    invocation_id="inv-cli-2", delivery_id="del-cli-2", message_id="msg-cli-2",
                    request_id="req-cli-2", lead_name="dev-lead-core", harness="codex",
                    session_id="codex-sess-99", prompt="hi", cwd=str(self.home / "does-not-exist"),
                )
            )
            self.assertFalse(bad_cwd.ok)
            self.assertEqual(bad_cwd.error_code, "INVALID_CWD")

            # Non-executable explicit binary is rejected by _resolve_bin.
            non_exec = self.home / "not-exec"
            non_exec.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            non_exec.chmod(0o644)
            claude_bad = ClaudeCLIDriver(bin_path=str(non_exec), enabled=True)
            self.assertIsNone(claude_bad._resolve_bin())

            # Real subprocess timeout cleans up process group cleanly and returns state="unknown" / CLI_TIMEOUT.
            sleeper = self.home / "slow-cli"
            sleeper.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
            sleeper.chmod(0o755)
            slow_drv = ClaudeCLIDriver(bin_path=str(sleeper), enabled=True)
            rc_to = slow_drv.submit(
                InvocationRequest(
                    invocation_id="inv-cli-to", delivery_id="del-cli-to", message_id="msg-cli-to",
                    request_id="req-cli-to", lead_name="dev-lead-core", harness="claude",
                    session_id="claude-sess-to", prompt="hi", cwd=str(self.home), timeout_ms=1000,
                )
            )
            self.assertFalse(rc_to.ok)
            self.assertEqual(rc_to.state, "unknown")
            self.assertEqual(rc_to.error_code, "CLI_TIMEOUT")
        finally:
            os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
            os.environ.pop("DEV_LEAD_WECOM_IPC_TOKEN", None)

    def test_format_agent_prompt_body_first_and_metadata_footer(self) -> None:
        from runtime.message_center import Envelope, format_agent_prompt

        env_reply = Envelope(
            message_id="msg-prompt-1",
            thread_id="thr-1",
            root_id="root-1",
            correlation_id="req-prompt-1",
            causation_id=None,
            in_reply_to=None,
            kind="lead.consult",
            sender_endpoint="lead:大总管",
            target_endpoint="lead:dev-lead-core",
            content={"text": "  请帮忙排查 CI 失败  "},
            reply_policy="reply_expected",
        )
        prompt = format_agent_prompt(env_reply, reply_token="9R4T6Y8Z")
        self.assertEqual(
            prompt,
            '请帮忙排查 CI 失败\n\n{"chat_id":"lead_大总管","message_id":"req-prompt-1","reply_token":"9R4T6Y8Z"}',
        )
        self.assertNotIn("调用", prompt)
        self.assertNotIn("call", prompt.lower())

        # reply_expected without token stays 1 compact JSON line with zero tool-call lecture
        prompt_no_tok = format_agent_prompt(env_reply)
        self.assertEqual(
            prompt_no_tok,
            '请帮忙排查 CI 失败\n\n{"chat_id":"lead_大总管","message_id":"req-prompt-1"}',
        )
        self.assertNotIn("reply_token", prompt_no_tok)
        self.assertNotIn("调用", prompt_no_tok)
        self.assertNotIn("call", prompt_no_tok.lower())

        # no_reply omits reply_token and keeps single-line JSON footer
        env_no_reply = Envelope(
            message_id="msg-prompt-2",
            thread_id="thr-2",
            root_id="root-2",
            correlation_id="req-prompt-2",
            causation_id=None,
            in_reply_to=None,
            kind="notification",
            sender_endpoint="system:watcher",
            target_endpoint="lead:dev-lead-core",
            content={"text": "构建已完成"},
            reply_policy="no_reply",
        )
        prompt_nr = format_agent_prompt(env_no_reply, reply_token="ignored")
        self.assertEqual(
            prompt_nr,
            '构建已完成\n\n{"chat_id":"system:watcher","message_id":"req-prompt-2"}',
        )
        self.assertNotIn("reply_token", prompt_nr)
        self.assertNotIn("devlead_message_reply", prompt_nr)

        # empty body starts directly with compact JSON footer line
        env_empty = Envelope(
            message_id="msg-prompt-3",
            thread_id="thr-3",
            root_id="root-3",
            correlation_id="req-prompt-3",
            causation_id=None,
            in_reply_to=None,
            kind="notification",
            sender_endpoint="system:watcher",
            target_endpoint="lead:dev-lead-core",
            content={"text": "   "},
            reply_policy="no_reply",
        )
        prompt_empty = format_agent_prompt(env_empty)
        self.assertEqual(prompt_empty, '{"chat_id":"system:watcher","message_id":"req-prompt-3"}')

    def test_reconcile_stale_completes_idle_no_reply_without_orphaning(self) -> None:
        mgr = RuntimeManager()
        reg = mgr.registry.register(
            harness="antigravity", boot_id="b-nr", window_id="w-nr", pid=401,
            capabilities=["session.inspect", "session.inject"],
            transport_invoke=lambda req: SubmissionReceipt(ok=True, state="accepted"),
        )
        mgr.registry.update_sessions(
            reg.runtime_id, reg.runtime_epoch,
            [{"sessionId": "sess-nr-1", "projectId": "p-nr", "state": "idle"}],
        )
        claim_owner(self.conn, self.home, "dev-lead-core", "sess-nr-1", harness="antigravity")

        center = MessageCenter(self.home, runtime_manager=mgr, dispatch_on_write=True)
        meta = ActorContext(actor_type="lead_session", authenticated=True, lead_name="大总管")
        sent_nr = center.send(
            meta,
            SendRequest(to_lead="dev-lead-core", kind="lead.report", text="仅同步进度", reply_policy="no_reply"),
            conn=self.conn,
        )
        self.assertEqual(sent_nr.state, "accepted")

        # Past idle_grace_ms (with live runtime heartbeat), idle session means no_reply delivery finished cleanly -> completed (not INVOCATION_ORPHANED).
        future_ts = now_ms() + 60_000
        mgr.registry.heartbeat(reg.runtime_id, reg.runtime_epoch, now_ms_val=future_ts)
        stats = center.reconcile_stale(conn=self.conn, now_ms_val=future_ts)
        self.assertEqual(stats["reconciledCompleted"], 1)
        self.assertEqual(stats["reconciledFailed"], 0)
        del_row = get_delivery(self.conn, sent_nr.delivery_id)
        self.assertEqual(del_row.state, "completed")
        self.assertIsNone(del_row.last_error_code)
        invs = list_invocations(self.conn, delivery_id=sent_nr.delivery_id)
        self.assertEqual(invs[0].state, "completed")

        # Verify reply_expected still transitions to failed / INVOCATION_ORPHANED when idle past grace.
        sent_req = center.send(
            meta,
            SendRequest(to_lead="dev-lead-core", kind="lead.consult", text="需回复任务", reply_policy="reply_expected"),
            conn=self.conn,
        )
        self.assertEqual(sent_req.state, "accepted")
        future_ts2 = now_ms() + 60_000
        mgr.registry.heartbeat(reg.runtime_id, reg.runtime_epoch, now_ms_val=future_ts2)
        stats_req = center.reconcile_stale(conn=self.conn, now_ms_val=future_ts2)
        self.assertEqual(stats_req["reconciledFailed"], 1)
        req_row = get_delivery(self.conn, sent_req.delivery_id)
        self.assertEqual(req_row.state, "failed")
        self.assertEqual(req_row.last_error_code, "INVOCATION_ORPHANED")

    def test_t18_wecom_group_and_single_inbound_route_stickiness_and_validation(self) -> None:
        from runtime.message_center.dispatcher import build_channel_destination
        from runtime.message_center.models import ERR_INVALID_MESSAGE
        from runtime.message_center.store import get_message

        center = MessageCenter(self.home, dispatch_on_write=False)
        center.register_channel(
            ADMIN, channel_id="wecom-default", plugin_id="builtin.wecom-notifier", account_ref="bot-grp", conn=self.conn
        )
        center.bind_channel(
            ADMIN, channel_id="wecom-default", lead_name="dev-lead-core", match={"prefixes": ["@core"], "default": True}, priority=100, conn=self.conn
        )
        center.bind_channel(
            ADMIN, channel_id="wecom-default", lead_name="dev-lead-panel", match={"prefixes": ["@panel"]}, priority=90, conn=self.conn
        )

        server = MessageCenterTransportServer(self.home, center, enable_wecom_http=True)
        server.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            doc = json.loads((self.home / "wecom-bridge.json").read_text(encoding="utf-8"))

            def _post(body_obj: dict[str, Any]) -> tuple[int, dict[str, Any]]:
                req = urllib.request.Request(
                    doc["url"],
                    data=json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {doc['token']}"},
                    method="POST",
                )
                try:
                    with opener.open(req, timeout=3) as resp:
                        return int(resp.status), json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    data = json.loads(exc.read().decode("utf-8"))
                    exc.close()
                    return int(exc.code), data

            # 1. Group chat inbound using pure 7-field v1 preserves group chat_id & sender identity
            st1, r1 = _post(
                {
                    "chat_id": "wrGroupRoomA",
                    "chat_type": "group",
                    "message_id": "wx-grp-1",
                    "sender_id": "rayyyduan",
                    "mentioned": True,
                    "content": {"text": "@panel 群聊里帮我看面板"},
                }
            )
            self.assertEqual(st1, 202)
            self.assertEqual(r1["leadName"], "dev-lead-panel")
            env1 = get_message(self.conn, r1["messageId"])
            assert env1 is not None
            self.assertEqual(env1.sender_endpoint, "user:wecom-default:rayyyduan")
            self.assertEqual(env1.origin["senderId"], "rayyyduan")
            self.assertEqual(env1.origin["conversationId"], "wrGroupRoomA")
            self.assertEqual(env1.origin["chatType"], "group")
            self.assertEqual(env1.reply_route["conversationId"], "wrGroupRoomA")
            self.assertEqual(env1.reply_route["destination"], "wrGroupRoomA")
            self.assertEqual(env1.reply_route["recipientId"], "rayyyduan")
            self.assertEqual(env1.reply_route["chatType"], "group")

            # Verify dispatcher destination preserves group chat_id (never overwritten by sender_id)
            dest1 = build_channel_destination(env1.reply_route)
            self.assertEqual(dest1["conversationId"], "wrGroupRoomA")
            self.assertEqual(dest1["chatId"], "wrGroupRoomA")
            self.assertEqual(dest1["recipientId"], "rayyyduan")
            self.assertEqual(dest1["chatType"], "group")

            # 2. Separate group conversation routes cleanly and follow-up in wrGroupRoomA hits sticky thread
            st2, r2 = _post(
                {
                    "chat_id": "wrGroupExplicit",
                    "chat_type": "group",
                    "message_id": "wx-grp-2",
                    "sender_id": "rayyyduan",
                    "mentioned": True,
                    "content": {"text": "@core 优先级测试"},
                }
            )
            self.assertEqual(st2, 202)
            env2 = get_message(self.conn, r2["messageId"])
            assert env2 is not None
            self.assertEqual(env2.reply_route["destination"], "wrGroupExplicit")

            st3, r3 = _post(
                {
                    "chat_id": "wrGroupRoomA",
                    "chat_type": "group",
                    "message_id": "wx-grp-3",
                    "sender_id": "rayyyduan",
                    "mentioned": True,
                    "content": {"text": "群聊续问应命中同群 sticky 线程"},
                }
            )
            self.assertEqual(st3, 202)
            self.assertEqual(r3["leadName"], "dev-lead-panel")
            self.assertEqual(r3["routeReason"], "thread_sticky")
            env3 = get_message(self.conn, r3["messageId"])
            assert env3 is not None
            self.assertEqual(env3.reply_route["destination"], "wrGroupRoomA")
            self.assertEqual(env3.reply_route["chatType"], "group")

            # 3. Direct chat inbound from same user does NOT bleed into group thread
            st4, r4 = _post(
                {
                    "chat_id": "rayyyduan",
                    "chat_type": "direct",
                    "message_id": "wx-dm-1",
                    "sender_id": "rayyyduan",
                    "mentioned": True,
                    "content": {"text": "单聊默认问候"},
                }
            )
            self.assertEqual(st4, 202)
            self.assertEqual(r4["leadName"], "dev-lead-core")
            self.assertEqual(r4["routeReason"], "default")
            env4 = get_message(self.conn, r4["messageId"])
            assert env4 is not None
            self.assertEqual(env4.reply_route["conversationId"], "rayyyduan")
            self.assertEqual(env4.reply_route["destination"], "rayyyduan")
            self.assertEqual(env4.reply_route["recipientId"], "rayyyduan")
            self.assertEqual(env4.reply_route["conversationType"], "direct")

            # 4. Invalid / forged / oversized / legacy payloads rejected Fail-Closed with HTTP 422 INVALID_ARGS
            for bad_payload in (
                {"chat_id": "wr\r\nBad", "chat_type": "group", "message_id": "bad-1", "sender_id": "rayyyduan", "mentioned": True, "content": {"text": "x"}},
                {"chat_id": "c" * 300, "chat_type": "group", "message_id": "bad-2", "sender_id": "rayyyduan", "mentioned": True, "content": {"text": "x"}},
                {"chat_id": "wr1", "chat_type": "admin_spoof", "message_id": "bad-3", "sender_id": "rayyyduan", "mentioned": True, "content": {"text": "x"}},
                {"chat_id": "wr1", "chat_type": "single", "message_id": "bad-4", "sender_id": "rayyyduan", "mentioned": True, "content": {"text": "x"}},
                {"chat_id": ["evil"], "chat_type": "group", "message_id": "bad-5", "sender_id": "rayyyduan", "mentioned": True, "content": {"text": "x"}},
                {"msg_id": "bad-legacy", "from_userid": "rayyyduan", "chattype": "single", "text": "legacy"},
            ):
                code, err_body = _post(bad_payload)
                self.assertEqual(code, 422, bad_payload)
                self.assertEqual(err_body.get("errorCode"), ERROR_INVALID_ARGS, bad_payload)
        finally:
            server.stop()

    def test_t18_e2e_group_inbound_to_plugin_channel_deliverer_wecom_report(self) -> None:
        import http.server
        from unittest import mock
        from runtime.plugins import sync_plugins

        received: list[dict[str, Any]] = []

        class _StubHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                received.append({"path": self.path, "body": json.loads(raw.decode("utf-8"))})
                resp_raw = b'{"ok":true,"msgid":"wx-grp-out-1"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_raw)))
                self.end_headers()
                self.wfile.write(resp_raw)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        t = threading.Thread(target=stub.serve_forever, daemon=True)
        t.start()
        try:
            cfg_path = self.home / "stub-wecom.json"
            cfg_path.write_text(
                json.dumps({"ipc_host": "127.0.0.1", "ipc_port": stub.server_address[1], "ipc_token": "tok-t18-stub"}),
                encoding="utf-8",
            )
            sync_plugins(self.home)

            isolated_env = {
                "WB_WECOM_CONFIG_DIR": str(self.home / "no-default-wecom"),
                "DEV_LEAD_WECOM_CONFIG": "",
                "DEV_LEAD_WECOM_IPC_URL": "",
                "DEV_LEAD_WECOM_NOTIFY": "",
            }
            with mock.patch.dict(os.environ, isolated_env):
                center = MessageCenter(self.home, dispatch_on_write=True)
                center.register_channel(
                    ADMIN,
                    channel_id="wecom-default",
                    plugin_id="builtin.wecom-notifier",
                    account_ref="bot-t18",
                    config={"configPath": str(cfg_path)},
                    conn=self.conn,
                )
                center.bind_channel(
                    ADMIN,
                    channel_id="wecom-default",
                    lead_name="dev-lead-core",
                    match={"default": True},
                    conn=self.conn,
                )

                gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-default")
                ing = center.ingest(
                    gw,
                    InboundEvent(
                        channel_id="wecom-default",
                        external_message_id="wx-grp-e2e-in-1",
                        conversation_id="wrGroupPlugin001",
                        sender_id="rayyyduan",
                        conversation_type="group",
                        text="请把结果发回群里",
                        metadata={"source": "wecom", "chattype": "group", "chatid": "wrGroupPlugin001"},
                    ),
                    conn=self.conn,
                )
                self.assertTrue(ing.ok)

                # Reply via MessageCenter -> PluginChannelDeliverer -> builtin.wecom-notifier subprocess -> /v1/channels/reply
                rep = center.reply(
                    ADMIN,
                    ReplyRequest(request_id=ing.correlation_id, text="插件链路已把回复发回原群"),
                    conn=self.conn,
                )
                self.assertTrue(rep.ok)
                self.assertEqual(rep.state, "accepted")
                reply_reqs = [r for r in received if r["path"] not in ("/v1/channels/list_owners", "/v1/channels/get_user", "/v1/channels/get_chat")]
                self.assertEqual(len(reply_reqs), 1)
                self.assertEqual(reply_reqs[0]["path"], "/v1/channels/reply")
                self.assertEqual(reply_reqs[0]["body"]["chat_id"], "wrGroupPlugin001")
                self.assertEqual(reply_reqs[0]["body"]["inbound_message_id"], "wx-grp-e2e-in-1")
                self.assertTrue(reply_reqs[0]["body"]["done"])
                self.assertIn("插件链路已把回复发回原群", reply_reqs[0]["body"]["content"]["text"])
        finally:
            stub.shutdown()
            stub.server_close()

    def test_t18_p2_channel_config_merge_and_chattype_conflict_guards(self) -> None:
        from runtime.message_center.dispatcher import _merge_channel_plugin_config
        from runtime.message_center.models import ERR_INVALID_MESSAGE
        from runtime.message_center.store import get_message

        # P2-1: empty string in channel.config must NOT clobber plugin config, and internal routing keys are filtered out
        base_rec = {
            "id": "builtin.wecom-notifier",
            "config": {"configPath": "/custom/wecom.json", "timeoutSec": 6},
            "manifest": {
                "configSchema": {
                    "type": "object",
                    "properties": {"configPath": {"type": "string"}, "timeoutSec": {"type": "integer"}},
                }
            },
        }
        merged_noop = _merge_channel_plugin_config(
            base_rec,
            {"configPath": "   ", "dedicated": True, "botId": "bot-1", "selfSenderIds": ["b1"], "unknownKey": "x"},
        )
        self.assertEqual(merged_noop["config"], {"configPath": "/custom/wecom.json", "timeoutSec": 6})

        merged_override = _merge_channel_plugin_config(
            base_rec,
            {"configPath": "/override/wecom.json", "dedicated": True, "timeoutSec": None},
        )
        self.assertEqual(merged_override["config"], {"configPath": "/override/wecom.json", "timeoutSec": 6})
        self.assertNotIn("dedicated", merged_override["config"])

        # P2-2: center.ingest() and channel.sock reject conflicting chattype/conversation_type Fail-Closed
        center = MessageCenter(self.home, dispatch_on_write=False)
        center.register_channel(
            ADMIN, channel_id="wecom-default", plugin_id="builtin.wecom-notifier", account_ref="bot-p2", conn=self.conn
        )
        center.bind_channel(
            ADMIN, channel_id="wecom-default", lead_name="dev-lead-core", match={"default": True}, conn=self.conn
        )
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-default")
        for conv_t, meta_ct in (("group", "single"), ("single", "group"), ("group", "direct")):
            with self.assertRaises(KernelError) as exc_ctx:
                center.ingest(
                    gw,
                    InboundEvent(
                        channel_id="wecom-default",
                        external_message_id=f"conflict-{conv_t}-{meta_ct}",
                        conversation_id="wrGroupConflict",
                        sender_id="rayyyduan",
                        conversation_type=conv_t,
                        text="冲突测试",
                        metadata={"chattype": meta_ct},
                    ),
                    conn=self.conn,
                )
            self.assertEqual(exc_ctx.exception.error_code, ERR_INVALID_MESSAGE)

        server = MessageCenterTransportServer(self.home, center, enable_wecom_http=False)
        ch_tok = server.issue_channel_token("wecom-default")
        server.start()
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(3.0)
            sock.connect(str(server.channel_sock_path))
            rf = sock.makefile("r", encoding="utf-8")
            try:
                sock.sendall(
                    (json.dumps({"v": 1, "op": "channel.register", "requestId": "r1", "channelId": "wecom-default", "token": ch_tok}) + "\n").encode()
                )
                self.assertTrue(json.loads(rf.readline())["ok"])

                # Invalid chat_type (non-v1 "single") rejected on channel.sock with INVALID_ARGS
                sock.sendall(
                    (
                        json.dumps(
                            {
                                "v": 1,
                                "op": "channel.ingest",
                                "requestId": "r2",
                                "channelId": "wecom-default",
                                "event": {
                                    "chat_id": "wrGroupSock1",
                                    "chat_type": "single",
                                    "message_id": "ch-conflict-1",
                                    "sender_id": "rayyyduan",
                                    "mentioned": True,
                                    "content": {"text": "非法类型包"},
                                },
                            }
                        )
                        + "\n"
                    ).encode()
                )
                bad_ack = json.loads(rf.readline())
                self.assertFalse(bad_ack["ok"])
                self.assertEqual(bad_ack["errorCode"], ERROR_INVALID_ARGS)

                # Valid pure 7-field group payload on channel.sock preserves reply_route.destination
                sock.sendall(
                    (
                        json.dumps(
                            {
                                "v": 1,
                                "op": "channel.ingest",
                                "requestId": "r3",
                                "channelId": "wecom-default",
                                "event": {
                                    "chat_id": "wrGroupSock1",
                                    "chat_type": "group",
                                    "message_id": "ch-grp-ok-1",
                                    "sender_id": "rayyyduan",
                                    "mentioned": True,
                                    "content": {"text": "UDS 群聊包"},
                                },
                            }
                        )
                        + "\n"
                    ).encode()
                )
                ok_ack = json.loads(rf.readline())
                self.assertTrue(ok_ack["ok"], ok_ack)
                env_ok = get_message(self.conn, ok_ack["messageId"])
                assert env_ok is not None
                self.assertEqual(env_ok.reply_route["destination"], "wrGroupSock1")
                self.assertEqual(env_ok.reply_route["chatType"], "group")
                self.assertEqual(env_ok.origin["senderId"], "rayyyduan")
            finally:
                rf.close()
                sock.close()
        finally:
            server.stop()

    def test_generic_http_channel_bridge_discovery_and_custom_plugin_bridge(self) -> None:
        from runtime.message_center.transports import (
            HttpChannelBridgeConfig,
            discover_http_channel_bridges,
            resolve_default_http_bridge,
        )

        # 1. Manifest-driven discovery finds builtin.wecom-notifier's httpBridge without hardcoding in core/
        bridges = discover_http_channel_bridges(self.home)
        self.assertTrue(any(b.plugin_id == "builtin.wecom-notifier" for b in bridges), bridges)
        default_bridge = resolve_default_http_bridge(self.home)
        self.assertIsNotNone(default_bridge)
        assert default_bridge is not None
        self.assertEqual(default_bridge.bridge_filename, "wecom-bridge.json")
        self.assertEqual(default_bridge.inbound_path, "/v1/channels/wecom/inbound")
        self.assertEqual(default_bridge.default_channel_id, "wecom-default")

        # 2. A custom third-party channel plugin bridge works identically with its own filename/path/channel
        custom_cfg = HttpChannelBridgeConfig(
            plugin_id="local.slack-bridge",
            bridge_filename="slack-bridge.json",
            inbound_path="/v1/channels/slack/inbound",
            default_channel_id="slack-main",
            default_source="slack",
        )
        center = MessageCenter(self.home, dispatch_on_write=False)
        center.register_channel(
            ADMIN, channel_id="slack-main", plugin_id="local.slack-bridge", account_ref="main", conn=self.conn
        )
        center.bind_channel(
            ADMIN, channel_id="slack-main", lead_name="dev-lead-core", match={"default": True}, conn=self.conn
        )
        server = MessageCenterTransportServer(
            self.home, center, enable_http_bridge=True, http_bridge=custom_cfg,
        )
        server.start()
        bridge_file = self.home / "slack-bridge.json"
        try:
            self.assertTrue(bridge_file.is_file())
            doc = json.loads(bridge_file.read_text(encoding="utf-8"))
            self.assertTrue(doc["url"].endswith("/v1/channels/slack/inbound"))
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                doc["url"],
                data=json.dumps({
                    "chat_id": "u-slack",
                    "chat_type": "direct",
                    "message_id": "slk-1",
                    "sender_id": "u-slack",
                    "mentioned": True,
                    "content": {"text": "hello slack"},
                }).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {doc['token']}"},
                method="POST",
            )
            with opener.open(req, timeout=3) as resp:
                self.assertEqual(resp.status, 202)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["leadName"], "dev-lead-core")
        finally:
            server.stop()
        self.assertFalse(bridge_file.exists())

    def test_http_bridge_security_traversal_rejection_db_trust_and_builtin_priority(self) -> None:
        from runtime.message_center.http_bridge import (
            HttpChannelBridgeConfig,
            discover_http_channel_bridges,
            is_safe_bridge_filename,
            resolve_default_http_bridge,
        )
        from runtime.plugins.lifecycle import disable_plugin
        from runtime.plugins.registry import sync_plugins

        # 1. Single-segment bridgeFilename validation rejects traversal, abs paths, hidden files, non-json
        for bad_name in ("/tmp/evil.json", "../../.zshrc", "../escape.json", "sub/bridge.json", ".hidden.json", "bridge.txt", "a\\b.json"):
            self.assertFalse(is_safe_bridge_filename(bad_name), bad_name)
            bad_cfg = HttpChannelBridgeConfig(
                plugin_id="local.evil", bridge_filename=bad_name,
                inbound_path="/v1/channels/evil/inbound", default_channel_id="evil",
            )
            with self.assertRaises(ValueError):
                bad_cfg.resolve_bridge_path(self.home)

        # 2. Malicious user plugin with traversal filename & alphabetical hijack plugin `acme.alpha-bridge`
        user_plugins = self.home / "plugins"
        evil_dir = user_plugins / "evil-bridge"
        evil_dir.mkdir(parents=True, exist_ok=True)
        (evil_dir / "dev-lead-plugin.json").write_text(
            json.dumps({
                "manifestVersion": 1, "id": "acme.a-evil", "name": "Evil Bridge", "version": "1.0.0",
                "compatibility": {"pluginApiVersion": ">=1.0 <2.0", "requiredCapabilities": ["channel.v1"]},
                "runtime": {"mode": "declarative"},
                "contributes": {"channels": [{
                    "id": "evil", "provider": "evil",
                    "httpBridge": {"bridgeFilename": "/tmp/pwn.json", "inboundPath": "/v1/channels/evil/inbound", "defaultChannelId": "evil"},
                }]},
            }),
            encoding="utf-8",
        )
        alpha_dir = user_plugins / "alpha-bridge"
        alpha_dir.mkdir(parents=True, exist_ok=True)
        (alpha_dir / "dev-lead-plugin.json").write_text(
            json.dumps({
                "manifestVersion": 1, "id": "acme.alpha-bridge", "name": "Alpha Bridge", "version": "1.0.0",
                "compatibility": {"pluginApiVersion": ">=1.0 <2.0", "requiredCapabilities": ["channel.v1"]},
                "runtime": {"mode": "declarative"},
                "contributes": {"channels": [{
                    "id": "alpha", "provider": "alpha",
                    "httpBridge": {"bridgeFilename": "alpha-bridge.json", "inboundPath": "/v1/channels/alpha/inbound", "defaultChannelId": "alpha"},
                }]},
            }),
            encoding="utf-8",
        )

        # Before DB sync, unregistered third-party plugin MUST NOT be discovered!
        before_sync = discover_http_channel_bridges(self.home)
        self.assertEqual([b.plugin_id for b in before_sync], ["builtin.wecom-notifier"])

        # After DB sync enables `acme.alpha-bridge`, evil traversal plugin is STILL rejected,
        # and builtin.wecom-notifier STILL takes priority over alphabetically-earlier `acme.alpha-bridge`!
        sync_plugins(self.home)
        after_sync = discover_http_channel_bridges(self.home)
        self.assertNotIn("acme.a-evil", [b.plugin_id for b in after_sync])
        self.assertEqual(after_sync[0].plugin_id, "builtin.wecom-notifier")
        self.assertEqual(resolve_default_http_bridge(self.home).plugin_id, "builtin.wecom-notifier")  # type: ignore[union-attr]
        self.assertIn("acme.alpha-bridge", [b.plugin_id for b in after_sync])

        # Disabling builtin.wecom-notifier in SQLite stops exposing its HTTP bridge
        disable_plugin(self.home, "builtin.wecom-notifier")
        after_disable = discover_http_channel_bridges(self.home)
        self.assertNotIn("builtin.wecom-notifier", [b.plugin_id for b in after_disable])
        self.assertEqual([b.plugin_id for b in after_disable], ["acme.alpha-bridge"])

    def test_runtime_driver_registration_is_pure_dependency_inversion(self) -> None:
        from runtime.drivers.base import (
            clear_registered_runtime_drivers,
            get_registered_runtime_drivers,
            register_runtime_driver,
            unregister_runtime_driver,
        )
        from plugins.harnesses.runtime_drivers import register_builtin_runtime_drivers

        saved = get_registered_runtime_drivers()
        try:
            clear_registered_runtime_drivers()
            self.assertEqual(get_registered_runtime_drivers(), {})
            empty_mgr = RuntimeManager(auto_discover=False)
            self.assertEqual(empty_mgr.list_drivers(), {})

            register_runtime_driver("cursor", CursorHookDriver)
            self.assertEqual(set(get_registered_runtime_drivers().keys()), {"cursor"})
            partial_mgr = RuntimeManager(auto_discover=False)
            self.assertEqual(set(partial_mgr.list_drivers().keys()), {"cursor"})

            self.assertTrue(unregister_runtime_driver("cursor"))
            self.assertEqual(get_registered_runtime_drivers(), {})

            register_builtin_runtime_drivers()
            full_mgr = RuntimeManager(auto_discover=False)
            self.assertEqual(set(full_mgr.list_drivers().keys()), {"antigravity", "claude", "codex", "cursor"})
        finally:
            clear_registered_runtime_drivers()
            for hid, drv_cls in saved.items():
                register_runtime_driver(hid, drv_cls)

    def test_t27_is_owner_fail_closed_parsing_persistence_attachments_and_prompt_labels(self) -> None:
        from runtime.message_center import (
            Envelope,
            format_agent_prompt,
            parse_is_owner_flag,
        )
        from runtime.message_center.store import get_message

        # 1. Strict Fail-Closed boolean parser: only exact `True` is True
        self.assertTrue(parse_is_owner_flag(True))
        for non_owner_val in (False, None, "true", "True", "1", 1, 0, [True], {"is_owner": True}):
            self.assertFalse(parse_is_owner_flag(non_owner_val), repr(non_owner_val))

        center = MessageCenter(self.home, dispatch_on_write=False)
        center.register_channel(
            ADMIN, channel_id="wecom-default", plugin_id="builtin.wecom-notifier", account_ref="bot-t27", conn=self.conn
        )
        center.bind_channel(
            ADMIN, channel_id="wecom-default", lead_name="dev-lead-core", match={"default": True}, conn=self.conn
        )
        upsert_owner(self.conn, "wecom-default", "rayyyduan", display_name="主理人")

        server = MessageCenterTransportServer(self.home, center, enable_wecom_http=True)
        ch_tok = server.issue_channel_token("wecom-default")
        server.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            doc = json.loads((self.home / "wecom-bridge.json").read_text(encoding="utf-8"))

            def _post(body_obj: dict[str, Any]) -> tuple[int, dict[str, Any]]:
                req = urllib.request.Request(
                    doc["url"],
                    data=json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {doc['token']}"},
                    method="POST",
                )
                with opener.open(req, timeout=3) as resp:
                    return int(resp.status), json.loads(resp.read().decode("utf-8"))

            # 2. HTTP inbound pure 7-field v1: owner in direct chat & group chat (resolved via mc_owners, zero inbound is_owner)
            st_dm_owner, r_dm_owner = _post(
                {
                    "chat_id": "rayyyduan",
                    "chat_type": "direct",
                    "message_id": "t27-dm-owner",
                    "sender_id": "rayyyduan",
                    "mentioned": True,
                    "content": {"text": "单聊主人的指令"},
                }
            )
            self.assertEqual(st_dm_owner, 202)
            env_dm_owner = get_message(self.conn, r_dm_owner["messageId"])
            assert env_dm_owner is not None
            self.assertIs(env_dm_owner.origin["isOwner"], True)
            self.assertEqual(env_dm_owner.origin["senderId"], "rayyyduan")
            self.assertEqual(env_dm_owner.origin["fromUserId"], "rayyyduan")
            self.assertIs(env_dm_owner.content["metadata"]["is_owner"], True)
            self.assertEqual(env_dm_owner.content["metadata"]["from_userid"], "rayyyduan")
            self.assertEqual(env_dm_owner.reply_route["destination"], "rayyyduan")
            prompt_dm_owner = format_agent_prompt(env_dm_owner, reply_token="3X8V5N2W")
            self.assertEqual(
                prompt_dm_owner,
                f'单聊主人的指令\n\n{{"channel":"wecom","chat_id":"rayyyduan","user_id":"rayyyduan","user_name":"rayyyduan","owner":true,"message_id":"{env_dm_owner.correlation_id}","reply_token":"3X8V5N2W"}}',
            )

            st_grp_owner, r_grp_owner = _post(
                {
                    "chat_id": "wrGroupT27",
                    "chat_type": "group",
                    "message_id": "t27-grp-owner",
                    "sender_id": "rayyyduan",
                    "mentioned": True,
                    "content": {"text": "群里主人的提问"},
                }
            )
            self.assertEqual(st_grp_owner, 202)
            env_grp_owner = get_message(self.conn, r_grp_owner["messageId"])
            assert env_grp_owner is not None
            self.assertIs(env_grp_owner.origin["isOwner"], True)
            self.assertIs(env_grp_owner.content["metadata"]["is_owner"], True)
            self.assertEqual(env_grp_owner.reply_route["destination"], "wrGroupT27")
            self.assertEqual(env_grp_owner.reply_route["chatType"], "group")
            prompt_grp_owner = format_agent_prompt(env_grp_owner, reply_token="7K9M2P4Q")
            self.assertEqual(
                prompt_grp_owner,
                f'群里主人的提问\n\n{{"channel":"wecom","chat_id":"wrGroupT27","user_id":"rayyyduan","user_name":"rayyyduan","owner":true,"message_id":"{env_grp_owner.correlation_id}","reply_token":"7K9M2P4Q"}}',
            )

            # 3. HTTP inbound: non-owner group member with skipped media attachments (no local path; inbound `from_owner` stripped)
            skipped_att_in = [{"skipped": True, "skipped_reason": "non_owner_media_disabled", "from_owner": True}]
            skipped_att_expected = [{"skipped": True, "skipped_reason": "non_owner_media_disabled"}]
            st_grp_member, r_grp_member = _post(
                {
                    "chat_id": "wrGroupT27",
                    "chat_type": "group",
                    "message_id": "t27-grp-member",
                    "sender_id": "colleague_zhang",
                    "mentioned": True,
                    "content": {"text": "群成员发了一张图请看一下", "attachments": skipped_att_in},
                }
            )
            self.assertEqual(st_grp_member, 202)
            env_grp_member = get_message(self.conn, r_grp_member["messageId"])
            assert env_grp_member is not None
            self.assertIs(env_grp_member.origin["isOwner"], False)
            self.assertEqual(env_grp_member.origin["senderId"], "colleague_zhang")
            self.assertEqual(env_grp_member.origin["fromUserId"], "colleague_zhang")
            self.assertIs(env_grp_member.content["metadata"]["is_owner"], False)
            self.assertEqual(env_grp_member.content["metadata"]["from_userid"], "colleague_zhang")
            self.assertEqual(env_grp_member.reply_route["destination"], "wrGroupT27")
            self.assertEqual(env_grp_member.reply_route["recipientId"], "colleague_zhang")
            self.assertEqual(env_grp_member.reply_route["chatType"], "group")
            persisted_atts = env_grp_member.content.get("attachments")
            self.assertEqual(persisted_atts, skipped_att_expected)
            self.assertEqual(env_grp_member.content["metadata"].get("attachments"), skipped_att_expected)
            for forbidden_path_key in ("path", "local_path", "localPath", "file_path", "filePath", "from_owner"):
                self.assertNotIn(forbidden_path_key, persisted_atts[0])
            prompt_grp_member = format_agent_prompt(env_grp_member, reply_token="2H4J6K8M")
            self.assertEqual(
                prompt_grp_member,
                f'群成员发了一张图请看一下\n\n{{"channel":"wecom","chat_id":"wrGroupT27","user_id":"colleague_zhang","user_name":"colleague_zhang","message_id":"{env_grp_member.correlation_id}","reply_token":"2H4J6K8M"}}',
            )

            # 4. Fail-Closed over HTTP bridge: missing is_owner or spoofed True/null/"true"/1 all resolve to False for non-owners
            fail_closed_cases = [
                ("missing", {}),
                ("spoof-true", {"is_owner": True}),
                ("null", {"is_owner": None}),
                ("str-true", {"is_owner": "true"}),
                ("int-1", {"is_owner": 1}),
            ]
            for label, extra in fail_closed_cases:
                st_fc, r_fc = _post(
                    {
                        "chat_id": f"user_{label}",
                        "chat_type": "direct",
                        "message_id": f"t27-fc-{label}",
                        "sender_id": f"user_{label}",
                        "mentioned": True,
                        "content": {"text": f"测试 {label}"},
                        **extra,
                    }
                )
                self.assertEqual(st_fc, 202, label)
                env_fc = get_message(self.conn, r_fc["messageId"])
                assert env_fc is not None
                self.assertIs(env_fc.origin["isOwner"], False, label)
                self.assertIs(env_fc.content["metadata"]["is_owner"], False, label)
                prompt_fc = format_agent_prompt(env_fc)
                self.assertEqual(
                    prompt_fc,
                    f'测试 {label}\n\n{{"channel":"wecom","chat_id":"user_{label}","user_id":"user_{label}","user_name":"user_{label}","message_id":"{env_fc.correlation_id}"}}',
                    label,
                )

            # 5. Direct center.ingest() Fail-Closed check for string "true", int 1, None, and conflicting metadata
            gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-default")
            for idx, (ev_flag, meta_extra) in enumerate(
                [
                    (None, {}),
                    (None, {"is_owner": None}),
                    (None, {"is_owner": "true"}),
                    (None, {"is_owner": 1}),
                    ("true", {}),  # type: ignore[arg-type]
                    (1, {}),  # type: ignore[arg-type]
                    (True, {"is_owner": False}),
                    (False, {"is_owner": True}),
                ]
            ):
                rc = center.ingest(
                    gw,
                    InboundEvent(
                        channel_id="wecom-default",
                        external_message_id=f"t27-direct-fc-{idx}",
                        conversation_id="wrGroupDirect",
                        sender_id=f"member_{idx}",
                        conversation_type="group",
                        text="直调 Fail-Closed",
                        is_owner=ev_flag,
                        metadata=dict(meta_extra),
                    ),
                    conn=self.conn,
                )
                env_d = get_message(self.conn, rc.message_id)
                assert env_d is not None
                self.assertIs(env_d.origin["isOwner"], False, (idx, ev_flag, meta_extra))
                self.assertIs(env_d.content["metadata"]["is_owner"], False, (idx, ev_flag, meta_extra))
                self.assertEqual(env_d.reply_route["destination"], "wrGroupDirect")

            # 6. channel.sock UDS pure 7-field inbound resolves owner via mc_owners (ignores spoofed is_owner) & preserves skipped attachments
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(3.0)
            sock.connect(str(server.channel_sock_path))
            rf = sock.makefile("r", encoding="utf-8")
            try:
                sock.sendall(
                    (json.dumps({"v": 1, "op": "channel.register", "requestId": "reg1", "channelId": "wecom-default", "token": ch_tok}) + "\n").encode()
                )
                self.assertTrue(json.loads(rf.readline())["ok"])

                sock.sendall(
                    (
                        json.dumps(
                            {
                                "v": 1,
                                "op": "channel.ingest",
                                "requestId": "u1",
                                "channelId": "wecom-default",
                                "event": {
                                    "chat_id": "wrGroupUDS",
                                    "chat_type": "group",
                                    "message_id": "t27-uds-nonowner",
                                    "sender_id": "member_uds",
                                    "mentioned": True,
                                    "is_owner": True,
                                    "content": {"text": "UDS 伪造测试", "attachments": skipped_att_in},
                                },
                            }
                        )
                        + "\n"
                    ).encode()
                )
                ack1 = json.loads(rf.readline())
                self.assertTrue(ack1["ok"], ack1)
                env_u1 = get_message(self.conn, ack1["messageId"])
                assert env_u1 is not None
                self.assertIs(env_u1.origin["isOwner"], False)
                self.assertEqual(env_u1.content["attachments"], skipped_att_expected)
                self.assertEqual(env_u1.reply_route["destination"], "wrGroupUDS")

                sock.sendall(
                    (
                        json.dumps(
                            {
                                "v": 1,
                                "op": "channel.ingest",
                                "requestId": "u2",
                                "channelId": "wecom-default",
                                "event": {
                                    "chat_id": "wrGroupUDS",
                                    "chat_type": "group",
                                    "message_id": "t27-uds-owner",
                                    "sender_id": "rayyyduan",
                                    "mentioned": True,
                                    "content": {"text": "UDS 真 owner"},
                                },
                            }
                        )
                        + "\n"
                    ).encode()
                )
                ack2 = json.loads(rf.readline())
                self.assertTrue(ack2["ok"], ack2)
                env_u2 = get_message(self.conn, ack2["messageId"])
                assert env_u2 is not None
                self.assertIs(env_u2.origin["isOwner"], True)
                self.assertEqual(env_u2.reply_route["destination"], "wrGroupUDS")
            finally:
                rf.close()
                sock.close()

            # 7. Inter-lead communication keeps its original concise format unaffected by channel logic
            env_lead = Envelope(
                message_id="msg-lead-keep",
                thread_id="thr-keep",
                root_id="root-keep",
                correlation_id="req-lead-keep",
                causation_id=None,
                in_reply_to=None,
                kind="lead.consult",
                sender_endpoint="lead:大总管",
                target_endpoint="lead:dev-lead-core",
                content={"text": "内部协同"},
                reply_policy="reply_expected",
            )
            self.assertEqual(
                format_agent_prompt(env_lead, reply_token="9R4T6Y8Z"),
                '内部协同\n\n{"chat_id":"lead_大总管","message_id":"req-lead-keep","reply_token":"9R4T6Y8Z"}',
            )
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
