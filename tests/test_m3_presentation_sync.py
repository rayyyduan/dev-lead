"""Unit & integration tests for T51 M3: Watchdog slimming, 6-state presentation, WeCom stale card guard, and Cloud Sync v11."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
WECOM_BIN = REPO_ROOT / "plugins" / "builtin" / "wecom-notifier" / "bin"
for p in (str(REPO_ROOT), str(WECOM_BIN)):
    if p not in sys.path:
        sys.path.insert(0, p)

import formatting as wecom_formatting  # noqa: E402
from core.context_builder import build_recovery_context  # noqa: E402
from core.projection import render_state_md  # noqa: E402
from core.schema import open_db  # noqa: E402
from core.store import (  # noqa: E402
    archive_task,
    complete_task,
    create_decision,
    create_task,
    get_decision,
    get_task,
    heartbeat_run,
    start_run,
    update_task,
    upsert_instance,
)
from plugins.extensions.sync import (  # noqa: E402
    apply_remote_snapshot,
    build_envelope,
    export_snapshot,
    portable_decision_view,
    portable_task_view,
)
from runtime.message_center.center import MessageCenter  # noqa: E402
from runtime.message_center.decision_cards import (  # noqa: E402
    STALE_DECISION_CARD_REPLY,
    build_decision_card,
    encode_decision_card_event_key,
    parse_decision_card_action,
)
from runtime.message_center.dispatcher import PluginChannelDeliverer  # noqa: E402
from runtime.message_center.inbound_v1 import parse_card_action_payload  # noqa: E402
from runtime.message_center.models import ActorContext  # noqa: E402
from runtime.notifications import list_notifications, process_hub_event_for_notifications  # noqa: E402
from runtime.snapshots import build_decisions_snapshot, build_overview_snapshot  # noqa: E402
from runtime.watchdog import evaluate_instance_health  # noqa: E402


class TestM3PresentationAndSync(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["DEV_LEAD_DISABLE_ASYNC_PUMP"] = "1"
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-m3-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home-a"
        self.home_b = self.root / "home-b"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_1_watchdog_regex_free_pure_signals_and_never_overrides_state(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "wd-m3")
            t0 = 1_770_000_000_000
            now_val = t0 + 5 * 60_000

            # Task whose raw_text contains ALL 5 legacy regex traps -> Watchdog MUST ignore raw_text!
            trapped = create_task(
                conn,
                self.home,
                "wd-m3",
                "正则隔离验证任务",
                code="T1",
                state="working",
                raw_text=(
                    "排期中 queued `after: T99` `agent=ghost-agent` "
                    "`reports/T1-fake.summary.md` `started: 2020-01-01 00:00`"
                ),
                started_at_ms=now_val - 3 * 60_000,
                created_at_ms=now_val - 3 * 60_000,
            )
            # Task with structured failing runs -> consecutiveErrors badge, state stays working
            flaky = create_task(
                conn, self.home, "wd-m3", "连续报错任务", code="T2", state="working",
                started_at_ms=t0, created_at_ms=t0,
            )
            run = start_run(conn, self.home, flaky["id"], session_id="s1", now_ms_val=t0)
            heartbeat_run(conn, self.home, run["run_id"], error="timeout-1", now_ms_val=t0 + 1000)
            heartbeat_run(conn, self.home, run["run_id"], error="timeout-2", now_ms_val=t0 + 2000)

            rep_dir = self.home / "wd-m3" / "reports"
            rep_dir.mkdir(parents=True, exist_ok=True)
            (rep_dir / "T1-fake.summary.md").write_text("fake trap\n", encoding="utf-8")
            (rep_dir / "ORPHAN-1.summary.md").write_text("orphan\n", encoding="utf-8")

            health = evaluate_instance_health(conn, self.home, "wd-m3", now_ms_val=now_val)
            by_code = {t["code"]: t for t in health["tasks"]}

            # T1 ignored every raw_text regex trap and preserved authoritative `working` state
            self.assertEqual(by_code["T1"]["state"], "working")
            self.assertIsNone(by_code["T1"]["agentId"])
            self.assertIsNone(by_code["T1"]["summaryPath"])
            self.assertEqual(by_code["T1"]["dependsOn"], [])
            self.assertEqual(by_code["T1"]["blockingDeps"], [])
            self.assertFalse(by_code["T1"]["hasFreshSummary"])
            self.assertFalse(by_code["T1"]["isStalled"])
            self.assertEqual(by_code["T1"]["signals"]["hasFreshSummary"], False)
            self.assertEqual(by_code["T1"]["signals"]["blockingDeps"], [])
            self.assertEqual(by_code["T1"]["signals"]["isStalled"], False)
            self.assertEqual(by_code["T1"]["signals"]["runHealth"], "unknown")
            # Orphan summary disk observation remains intact
            orphan_files = {o["file"] for o in health["orphanSummaries"]}
            self.assertIn("ORPHAN-1.summary.md", orphan_files)
            self.assertIn("T1-fake.summary.md", orphan_files)

            # T2 carries structured consecutiveErrors signal without mutating state in DB
            self.assertEqual(by_code["T2"]["state"], "working")
            self.assertEqual(by_code["T2"]["signals"]["consecutiveErrors"], 2)
            self.assertEqual(get_task(conn, trapped["id"])["state"], "working")
            self.assertEqual(get_task(conn, flaky["id"])["state"], "working")
        finally:
            conn.close()

    def test_2_snapshots_projection_context_and_notifications_6_state(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "lead-m3")
            t_wait = create_task(
                conn, self.home, "lead-m3", "等待流水线发版", code="T10",
                state="waiting", state_note="等待 CI 绿灯",
            )
            t_need = create_task(conn, self.home, "lead-m3", "切换新缓存方案", code="T11", state="working")
            dec = create_decision(
                conn, self.home, "lead-m3", "是否切入新缓存方案？",
                decision_id="P1", task_id=t_need["id"],
                body="新缓存压测延迟下降 40%，请确认是否全量切换",
                options=[{"key": "A", "label": "全量切换", "recommended": True}, {"key": "B", "label": "灰度 10%"}],
            )
            self.assertEqual(get_task(conn, t_need["id"])["state"], "needs_you")

            # 1. decisions-snapshot exposes taskId, taskCode, taskTitle
            d_snap = build_decisions_snapshot(self.home, scope_param="all")
            self.assertEqual(len(d_snap["decisions"]), 1)
            d_item = d_snap["decisions"][0]
            self.assertEqual(d_item["taskId"], t_need["id"])
            self.assertEqual(d_item["taskCode"], "T11")
            self.assertEqual(d_item["taskTitle"], "切换新缓存方案")

            # 2. overview-snapshot exposes state, stateNote, version, pendingDecisionId, signals
            o_snap = build_overview_snapshot(self.home, scope_param="all")
            inst = o_snap["instances"][0]
            by_code = {t["taskId"]: t for t in inst["tasks"]}
            self.assertEqual(by_code["T10"]["state"], "waiting")
            self.assertEqual(by_code["T10"]["stateNote"], "等待 CI 绿灯")
            self.assertGreaterEqual(by_code["T10"]["version"], 1)
            self.assertIsNone(by_code["T10"]["pendingDecisionId"])
            self.assertIsInstance(by_code["T10"]["signals"], dict)
            self.assertEqual(by_code["T11"]["state"], "needs_you")
            self.assertEqual(by_code["T11"]["pendingDecisionId"], dec["decision_id"])

            # 3. state.md projection & recovery context render 6-state + state_note + version
            state_path = render_state_md(conn, self.home, "lead-m3")
            md = state_path.read_text(encoding="utf-8")
            self.assertIn("`waiting`(等待中·v1)", md)
            self.assertIn("等待 CI 绿灯", md)
            self.assertIn("`needs_you`(待拍板·v2)", md)
            self.assertIn(f"`task:{t_need['id']}`", md)

            ctx = build_recovery_context(conn, self.home, lead_name="lead-m3")
            self.assertIn("态=waiting(v1)", ctx["text"])
            self.assertIn("注=等待 CI 绿灯", ctx["text"])
            self.assertIn("态=needs_you(v2)", ctx["text"])

            # 4. notifications support authoritative 6-state including needs_you + auto-withdraw on working/done
            n_need = process_hub_event_for_notifications(
                conn, entity_type="task", entity_id=t_need["id"], op="updated",
                payload={"leadName": "lead-m3", "title": "切换新缓存方案", "state": "needs_you", "version": 2},
                now_ms_val=1000,
            )
            self.assertEqual(n_need["action"], "upserted")
            self.assertEqual(n_need["notification"]["eventType"], "decision_waiting")
            self.assertEqual(list_notifications(conn)["countsByType"]["decision_waiting"], 1)

            n_work = process_hub_event_for_notifications(
                conn, entity_type="task", entity_id=t_need["id"], op="updated",
                payload={"leadName": "lead-m3", "title": "切换新缓存方案", "state": "working", "version": 3},
                now_ms_val=2000,
            )
            self.assertEqual(n_work["action"], "withdrawn")
            self.assertEqual(list_notifications(conn)["unreadCount"], 0)
            self.assertEqual(t_wait["state"], "waiting")
        finally:
            conn.close()

    def test_3_wecom_card_version_guard_blocks_stale_and_resolves_latest(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "lead-wc")
            t = create_task(conn, self.home, "lead-wc", "发布企微卡片防过期", code="T30", state="working")
            dec_v1 = create_decision(
                conn, self.home, "lead-wc", "方案选择第一版",
                decision_id="P1", task_id=t["id"],
                body="初版对比方案 A 与方案 B 的上线风险与耗时",
                options=[{"key": "A", "label": "方案 A", "recommended": True}, {"key": "B", "label": "方案 B"}],
            )
            self.assertEqual(dec_v1["version"], 1)
            self.assertEqual(get_task(conn, t["id"])["state"], "needs_you")

            # Outbound WeCom card payload embeds v1 in event_key & task_id
            card_v1 = wecom_formatting.build_decision_card_payload(
                {"leadName": "lead-wc", "payload": {"decisionId": "P1", "version": 1, "title": dec_v1["title"], "options": dec_v1["options"]}}
            )
            assert card_v1 is not None
            self.assertEqual(card_v1["task_id"], "dec:lead-wc:P1:v1")
            self.assertEqual(card_v1["buttons"][0]["event_key"], "dec:lead-wc:P1:v1:A")

            # Supersede P1 in-place -> version bumps to v2
            dec_v2 = create_decision(
                conn, self.home, "lead-wc", "方案选择第二版（已更新）",
                task_id=t["id"],
                body="第二版补充了压测数据，请按新版选项确认是否立即上线",
                options=[{"key": "A", "label": "新版方案 A", "recommended": True}, {"key": "B", "label": "暂缓上线"}],
            )
            self.assertEqual(dec_v2["decision_id"], "P1")
            self.assertEqual(dec_v2["version"], 2)

            mc_card_v2 = build_decision_card(dec_v2)
            self.assertEqual(mc_card_v2["buttons"][0]["event_key"], encode_decision_card_event_key("lead-wc", "P1", "A", version=2))
            parsed_v1 = parse_decision_card_action({"event_key": card_v1["buttons"][0]["event_key"]})
            assert parsed_v1 is not None
            self.assertEqual(parsed_v1["expected_version"], 1)
        finally:
            conn.close()

        sent_feedback: list[dict[str, Any]] = []

        def _fake_action_handler(channel: Any, op: str, body: dict[str, Any]) -> dict[str, Any]:
            if op == "channel.list_owners":
                return {"ok": True, "result": {"ok": True, "owners": ["owner-boss"]}}
            sent_feedback.append({"op": op, "body": body})
            return {"ok": True, "result": {"ok": True, "outbound_message_id": f"out-{len(sent_feedback)}"}}

        from runtime.message_center.directory_store import upsert_owner

        conn = open_db(self.home)
        try:
            upsert_owner(conn, "wecom-default", "owner-boss")
        finally:
            conn.close()

        deliverer = PluginChannelDeliverer()
        deliverer.register_port_handler("wecom-default", _fake_action_handler)
        center = MessageCenter(self.home, channel_deliverer=deliverer, dispatch_on_write=False)
        admin = ActorContext(actor_type="admin", authenticated=True)
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-default")
        center.register_channel(admin, channel_id="wecom-default", plugin_id="builtin.wecom-notifier", account_ref="default")
        center.bind_channel(admin, channel_id="wecom-default", lead_name="lead-wc", match={"default": True})

        # 1. Clicking STALE v1 card MUST be rejected with polite message and ZERO DB mutation!
        stale_ev = parse_card_action_payload(
            {
                "chat_id": "dm-boss",
                "sender_id": "owner-boss",
                "message_id": "cb-stale-v1",
                "card_action": {"event_key": "dec:lead-wc:P1:v1:A", "task_id": "dec:lead-wc:P1:v1"},
            },
            "wecom-default",
        )
        stale_rcpt = center.ingest(gw, stale_ev)
        self.assertFalse(stale_rcpt.ok)
        self.assertEqual(stale_rcpt.state, "rejected_stale")
        self.assertEqual(stale_rcpt.route_reason, "decision_card_conflict")
        self.assertEqual(len(sent_feedback), 1)
        self.assertIn(STALE_DECISION_CARD_REPLY, sent_feedback[0]["body"]["content"]["text"])

        conn = open_db(self.home)
        try:
            self.assertEqual(get_decision(conn, "lead-wc::P1")["status"], "pending")
            self.assertEqual(get_decision(conn, "lead-wc::P1")["version"], 2)
            self.assertEqual(get_task(conn, t["id"])["state"], "needs_you")
        finally:
            conn.close()

        # 2. Non-owner clicking valid v2 card is rejected fail-closed
        non_owner_ev = parse_card_action_payload(
            {
                "chat_id": "dm-boss",
                "sender_id": "random-user",
                "message_id": "cb-unauth-v2",
                "card_action": {"event_key": "dec:lead-wc:P1:v2:A"},
            },
            "wecom-default",
        )
        unauth_rcpt = center.ingest(gw, non_owner_ev)
        self.assertFalse(unauth_rcpt.ok)
        self.assertEqual(unauth_rcpt.state, "rejected_unauthorized")

        # 3. Owner clicking FRESH v2 card resolves atomically & pushes bound task back to `working`
        fresh_ev = parse_card_action_payload(
            {
                "chat_id": "dm-boss",
                "sender_id": "owner-boss",
                "message_id": "cb-fresh-v2",
                "card_action": {"event_key": "dec:lead-wc:P1:v2:A", "task_id": "dec:lead-wc:P1:v2"},
            },
            "wecom-default",
        )
        ok_rcpt = center.ingest(gw, fresh_ev)
        self.assertTrue(ok_rcpt.ok)
        self.assertEqual(ok_rcpt.lead_name, "lead-wc")

        conn = open_db(self.home)
        try:
            d_after = get_decision(conn, "lead-wc::P1")
            self.assertEqual(d_after["status"], "resolved")
            self.assertEqual(d_after["resolved_option"], "新版方案 A")
            self.assertEqual(get_task(conn, t["id"])["state"], "working")
        finally:
            conn.close()

        # 4. Clicking v2 again after resolution hits conflict & politely replies stale
        again_ev = parse_card_action_payload(
            {
                "chat_id": "dm-boss",
                "sender_id": "owner-boss",
                "message_id": "cb-again-v2",
                "card_action": {"event_key": "dec:lead-wc:P1:v2:B"},
            },
            "wecom-default",
        )
        again_rcpt = center.ingest(gw, again_ev)
        self.assertFalse(again_rcpt.ok)
        self.assertEqual(again_rcpt.state, "rejected_stale")
        self.assertIn(STALE_DECISION_CARD_REPLY, sent_feedback[-1]["body"]["content"]["text"])

    def test_4_cloud_sync_v11_bidirectional_and_legacy_v10_compat(self) -> None:
        # Machine A: create v11 tasks (waiting with state_note, archived done, needs_you with bound decision)
        conn_a = open_db(self.home)
        conn_b = open_db(self.home_b)
        try:
            upsert_instance(conn_a, self.home, "sync-lead", updated_at_ms=1000)
            t_wait = create_task(
                conn_a, self.home, "sync-lead", "等待外部评审", task_id="t-wait",
                state="waiting", state_note="等待架构组反馈", created_at_ms=1100,
            )
            t_arch = create_task(conn_a, self.home, "sync-lead", "已归档旧任务", task_id="t-arch", created_at_ms=1200)
            complete_task(conn_a, self.home, t_arch["id"], status="done", force=True)
            archive_task(conn_a, self.home, t_arch["id"])
            t_need = create_task(conn_a, self.home, "sync-lead", "待拍板同步任务", task_id="t-need", created_at_ms=1300)
            create_decision(
                conn_a, self.home, "sync-lead", "同步拍板绑定校验",
                decision_id="P1", task_id=t_need["id"],
                body="验证云同步完整保留 task_id 与 6 态字段",
                options=[{"key": "A", "label": "确认", "recommended": True}, {"key": "B", "label": "取消"}],
            )

            snap_a = export_snapshot(conn_a, self.home)
            tasks_port = {t["id"]: t for t in snap_a["payload"]["tasks"]}
            self.assertEqual(tasks_port["t-wait"]["state"], "waiting")
            self.assertEqual(tasks_port["t-wait"]["state_note"], "等待架构组反馈")
            self.assertGreaterEqual(tasks_port["t-wait"]["version"], 1)
            self.assertEqual(tasks_port["t-arch"]["state"], "done")
            self.assertIsNotNone(tasks_port["t-arch"]["archived_at_ms"])
            self.assertEqual(tasks_port["t-need"]["state"], "needs_you")
            self.assertEqual(snap_a["payload"]["decisions"][0]["task_id"], "t-need")

            # Apply v11 snapshot onto Machine B -> all v11 fields preserved!
            apply_res = apply_remote_snapshot(conn_b, self.home_b, snap_a)
            self.assertTrue(apply_res["applied"])
            b_wait = get_task(conn_b, "t-wait")
            b_arch = get_task(conn_b, "t-arch")
            b_need = get_task(conn_b, "t-need")
            b_dec = get_decision(conn_b, "sync-lead::P1")
            assert b_wait and b_arch and b_need and b_dec
            self.assertEqual(b_wait["state"], "waiting")
            self.assertEqual(b_wait["state_note"], "等待架构组反馈")
            self.assertEqual(b_arch["state"], "done")
            self.assertIsNotNone(b_arch["archived_at_ms"])
            self.assertEqual(b_need["state"], "needs_you")
            self.assertEqual(b_dec["task_id"], "t-need")

            # Legacy v10 payload WITHOUT `state` / `state_note` / `version` / `archived_at_ms` / `task_id`
            legacy_payload = {
                "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                "instances": [{"name": "sync-lead", "role": "lead", "scope": "", "created_at_ms": 1000, "updated_at_ms": 5000}],
                "tasks": [
                    {"id": "t-leg-q", "lead_name": "sync-lead", "title": "旧版排期任务", "status": "active", "queued": True, "created_at_ms": 2000, "updated_at_ms": 2000},
                    {"id": "t-leg-c", "lead_name": "sync-lead", "title": "旧版取消任务", "status": "cancelled", "queued": False, "created_at_ms": 2100, "updated_at_ms": 2100},
                    {"id": "t-leg-a", "lead_name": "sync-lead", "title": "旧版归档任务", "status": "done", "lifecycle_state": "archived", "queued": False, "created_at_ms": 2200, "updated_at_ms": 2200},
                ],
                "decisions": [
                    {"id": "dec-leg-1", "lead_name": "sync-lead", "decision_id": "P9", "title": "旧版全局拍板", "status": "pending", "since_ms": 2300, "created_at_ms": 2300, "updated_at_ms": 2300},
                ],
                "inbox": [],
                "tombstones": [],
            }
            leg_view_q = portable_task_view(legacy_payload["tasks"][0])
            leg_view_c = portable_task_view(legacy_payload["tasks"][1])
            leg_view_a = portable_task_view(legacy_payload["tasks"][2])
            leg_dec_v = portable_decision_view(legacy_payload["decisions"][0])
            assert leg_view_q and leg_view_c and leg_view_a and leg_dec_v
            self.assertEqual(leg_view_q["state"], "planned")
            self.assertEqual(leg_view_c["state"], "canceled")
            self.assertEqual(leg_view_a["state"], "done")
            self.assertEqual(leg_view_a["archived_at_ms"], 2200)
            self.assertEqual(leg_dec_v["task_id"], "")

            leg_env = build_envelope(legacy_payload, source_host_id="host-v10-legacy", exported_at_ms=5000)
            leg_res = apply_remote_snapshot(conn_b, self.home_b, leg_env)
            self.assertTrue(leg_res["applied"])
            self.assertEqual(get_task(conn_b, "t-leg-q")["state"], "planned")
            self.assertEqual(get_task(conn_b, "t-leg-c")["state"], "canceled")
            self.assertEqual(get_task(conn_b, "t-leg-a")["state"], "done")
            self.assertEqual(get_task(conn_b, "t-leg-a")["archived_at_ms"], 2200)
            self.assertEqual(get_decision(conn_b, "sync-lead::P9")["task_id"], "")

            # Offline concurrent pending decisions bound to same `t-need` converge with ZERO IntegrityError!
            update_task(conn_b, self.home_b, t_wait["id"], state="working")
            newer_ts = int(snap_a["exportedAtMs"]) + 60_000
            dup_payload = {
                "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                "instances": [{"name": "sync-lead", "role": "lead", "scope": "", "created_at_ms": 1000, "updated_at_ms": newer_ts}],
                "tasks": snap_a["payload"]["tasks"],
                "decisions": [
                    *snap_a["payload"]["decisions"],
                    {
                        "id": "dec-offline-dup", "lead_name": "sync-lead", "decision_id": "P2", "task_id": "t-need",
                        "title": "另一台机器离线开的同任务拍板", "status": "pending",
                        "since_ms": newer_ts, "created_at_ms": newer_ts, "updated_at_ms": newer_ts,
                    },
                ],
                "inbox": [],
                "tombstones": [],
            }
            dup_res = apply_remote_snapshot(conn_b, self.home_b, build_envelope(dup_payload, source_host_id="host-c", exported_at_ms=newer_ts))
            self.assertTrue(dup_res["applied"])
            # Newer P2 retains `task_id="t-need"`, older P1 safely detached to "" without IntegrityError
            self.assertEqual(get_decision(conn_b, "sync-lead::P2")["task_id"], "t-need")
            self.assertEqual(get_decision(conn_b, "sync-lead::P1")["task_id"], "")
        finally:
            conn_a.close()
            conn_b.close()

    def test_5_multi_instance_wecom_card_routing_and_safe_version_encoding(self) -> None:
        """P1/P2 regressions: non-default lead card routes to owning lead; malformed versions & re-stamp never crash or nest."""
        from runtime.message_center.directory_store import upsert_owner

        # P2: Malformed / string versions never raise ValueError across formatting & decision_cards
        for bad_ver in ("v2", "V3", "", "not-a-num", False, 0, -5, None):
            lines = wecom_formatting.format_single_event(
                {"eventType": "decision_created", "leadName": "l1", "payload": {"decisionId": "P1", "title": "t", "version": bad_ver}},
            )
            self.assertTrue(lines)
            card = wecom_formatting.build_decision_card_payload(
                {"leadName": "l1", "payload": {"decisionId": "P1", "title": "t", "version": bad_ver, "options": [{"key": "A", "label": "选A"}]}},
            )
            assert card is not None
            mc_card = build_decision_card({"lead_name": "l1", "decision_id": "P1", "title": "t", "version": bad_ver, "options": [{"key": "A", "label": "选A"}]})
            self.assertGreaterEqual(card["decision_version"], 1)
            self.assertGreaterEqual(mc_card["version"], 1)
        self.assertEqual(wecom_formatting.build_decision_card_payload({"leadName": "l1", "payload": {"decisionId": "P1", "title": "t", "version": "v2", "options": ["A"]}})["decision_version"], 2)

        # P2: Re-stamping a button without `key` containing an older encoded `event_key` NEVER nests
        restamped = wecom_formatting.stamp_card_decision_version({
            "lead_name": "l1", "decision_id": "P1", "decision_version": "v2",
            "task_id": "dec:l1:P1:v1",
            "buttons": [{"event_key": "dec:l1:P1:v1:A", "label": "方案 A"}],
        })
        self.assertEqual(restamped["decision_version"], 2)
        self.assertEqual(restamped["task_id"], "dec:l1:P1:v2")
        self.assertEqual(restamped["buttons"][0]["event_key"], "dec:l1:P1:v2:A")
        self.assertEqual(encode_decision_card_event_key("l1", "P1", "dec:l1:P1:v1:A", version="v2"), "dec:l1:P1:v2:A")

        # P1: Multi-instance binding on same channel — clicking non-default `lead-b` card routes to `lead-b`
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "lead-a", scope="默认实例")
            upsert_instance(conn, self.home, "lead-b", scope="非默认实例")
            t_b = create_task(conn, self.home, "lead-b", "B 组任务", code="T1", state="working")
            create_decision(
                conn, self.home, "lead-b", "B 组拍板确认", decision_id="P1", task_id=t_b["id"],
                body="确认 B 组多实例企微卡片点击后是否精准路由到非默认实例。",
                options=[{"key": "A", "label": "同意 B"}, {"key": "B", "label": "暂缓 B"}],
            )
            upsert_owner(conn, "wecom-multi", "boss-1")
        finally:
            conn.close()

        deliverer = PluginChannelDeliverer()
        deliverer.register_port_handler("wecom-multi", lambda ch, op, body: {"ok": True, "result": {"ok": True}})
        center = MessageCenter(self.home, channel_deliverer=deliverer, dispatch_on_write=False)
        admin = ActorContext(actor_type="admin", authenticated=True)
        gw = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id="wecom-multi")
        center.register_channel(admin, channel_id="wecom-multi", plugin_id="builtin.wecom-notifier", account_ref="multi")
        center.bind_channel(admin, channel_id="wecom-multi", lead_name="lead-a", match={"default": True})
        center.bind_channel(admin, channel_id="wecom-multi", lead_name="lead-b", match={"prefixes": ["@lead-b"]})

        ev_b = parse_card_action_payload(
            {
                "chat_id": "dm-boss-multi", "sender_id": "boss-1", "message_id": "cb-lead-b-1",
                "card_action": {"event_key": "dec:lead-b:P1:v1:A", "task_id": "dec:lead-b:P1:v1"},
            },
            "wecom-multi",
        )
        rcpt_b = center.ingest(gw, ev_b)
        self.assertTrue(rcpt_b.ok)
        self.assertEqual(rcpt_b.lead_name, "lead-b")
        conn = open_db(self.home)
        try:
            self.assertEqual(get_decision(conn, "lead-b::P1")["status"], "resolved")
            self.assertEqual(get_task(conn, t_b["id"])["state"], "working")
        finally:
            conn.close()

    def test_6_cloud_sync_offline_terminal_states_never_rebound_to_working(self) -> None:
        """P1 regression: offline newer `working` NEVER rebounds local/remote `canceled` or `done` tasks."""
        from plugins.extensions.sync.merge import merge_snapshots

        conn_a = open_db(self.home)
        conn_b = open_db(self.home_b)
        try:
            upsert_instance(conn_a, self.home, "term-lead", scope="终态防回弹")
            t_cancel = create_task(conn_a, self.home, "term-lead", "已取消任务", code="T1", state="canceled")
            t_done = create_task(conn_a, self.home, "term-lead", "已完成任务", code="T2", state="done")
            conn_a.execute("UPDATE tasks SET updated_at_ms = 2000 WHERE id IN (?, ?)", (t_cancel["id"], t_done["id"]))
            conn_a.commit()

            # Remote offline machine holds newer `working` snapshots (updated_at_ms=9999999999)
            newer_ts = 9_999_999_999
            remote_working = {
                "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                "instances": [{"name": "term-lead", "role": "lead", "scope": "", "created_at_ms": 1000, "updated_at_ms": newer_ts}],
                "tasks": [
                    {"id": t_cancel["id"], "lead_name": "term-lead", "code": "T1", "title": "已取消任务", "status": "active", "state": "working", "created_at_ms": 1000, "updated_at_ms": newer_ts},
                    {"id": t_done["id"], "lead_name": "term-lead", "code": "T2", "title": "已完成任务", "status": "active", "state": "working", "created_at_ms": 1000, "updated_at_ms": newer_ts},
                ],
                "decisions": [], "inbox": [], "tombstones": [],
            }
            # 1) Machine A (canceled/done @ 2000) pulls Machine B (working @ 9999999999) -> MUST stay canceled/done!
            apply_remote_snapshot(conn_a, self.home, build_envelope(remote_working, source_host_id="host-offline", exported_at_ms=newer_ts))
            self.assertEqual(get_task(conn_a, t_cancel["id"])["state"], "canceled")
            self.assertEqual(get_task(conn_a, t_done["id"])["state"], "done")

            # 2) Machine B (working @ 9999999999) pulls Machine A (canceled/done @ 2000) -> MUST converge to canceled/done!
            apply_remote_snapshot(conn_b, self.home_b, build_envelope(remote_working, source_host_id="host-offline", exported_at_ms=newer_ts))
            self.assertEqual(get_task(conn_b, t_cancel["id"])["state"], "working")
            snap_a = export_snapshot(conn_a, self.home)
            apply_remote_snapshot(conn_b, self.home_b, snap_a)
            self.assertEqual(get_task(conn_b, t_cancel["id"])["state"], "canceled")
            self.assertEqual(get_task(conn_b, t_done["id"])["state"], "done")

            # 3) ext_ref conflict loser in dry-run plan sets BOTH status='cancelled' AND state='canceled'
            plan = merge_snapshots(
                {
                    "instances": [{"name": "term-lead", "role": "lead", "scope": "", "created_at_ms": 1000, "updated_at_ms": 2000}],
                    "tasks": [{"id": "t-loc", "lead_name": "term-lead", "title": "A", "status": "active", "state": "working", "ext_ref": "cnb#42", "created_at_ms": 1000, "updated_at_ms": 2000}],
                    "decisions": [], "inbox": [], "tombstones": [], "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                },
                {
                    "instances": [{"name": "term-lead", "role": "lead", "scope": "", "created_at_ms": 1000, "updated_at_ms": 3000}],
                    "tasks": [{"id": "t-rem", "lead_name": "term-lead", "title": "B", "status": "active", "state": "working", "ext_ref": "cnb#42", "created_at_ms": 1000, "updated_at_ms": 3000}],
                    "decisions": [], "inbox": [], "tombstones": [], "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                },
                base_preferences_sha256=None,
                home=self.home,
            )
            loser_row = plan["tasks"]["t-loc"]
            self.assertEqual(loser_row["status"], "cancelled")
            self.assertEqual(loser_row["state"], "canceled")
        finally:
            conn_a.close()
            conn_b.close()


if __name__ == "__main__":
    unittest.main()
