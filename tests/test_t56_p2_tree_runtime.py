#!/usr/bin/env python3
"""Unit and integration tests for T56-P2 tree runtime subsystems.

Covers:
  1. Leaf-level Watchdog: parent with active children (including cross-lead) NEVER stalls;
     only silent leaf stalls; after last child finishes, parent anchors timer at last child completion.
  2. Context Builder 4-tier tree budget pruning: 30-node task tree stays within strict token budget,
     preserves P0 hotspot (`needs_you`/failed) breadcrumb and P1 root skeleton, collapses done/planned.
  3. Read-only `state.md` projection renders indented tree hierarchy with child progress counts.
  4. Snapshots (`overview-snapshot` & `decisions-snapshot`): emits `parentId`, `sortOrder`, `depth`,
     `childStats`, `subtreeAlerts` (with deep `needs_you` + failed/stalled bubbling), and `breadcrumb`.
  5. High-SNR notifications: `task_children_completed` summary alert + routine child review suppression.
  6. Cloud Sync tree repair & topological write order: parent_id/sort_order roundtrip, child-before-parent
     payload import with zero FK error, and 4-step Post-Merge Tree Repair (self-loop/cycle, orphan parent,
     done parent + active child reopen, canceled parent + active child cascade/detach).
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.context_builder import build_recovery_context, estimate_tokens  # noqa: E402
from core.decision_binding import open_bound_decision  # noqa: E402
from core.projection import render_state_md  # noqa: E402
from core.schema import open_db  # noqa: E402
from core.store import (  # noqa: E402
    complete_task,
    create_task,
    finish_run,
    get_task,
    start_run,
    upsert_instance,
)
from plugins.extensions.sync.engine import apply_remote_snapshot, export_snapshot  # noqa: E402
from plugins.extensions.sync.envelope import build_envelope  # noqa: E402
from runtime.notifications import list_notifications, process_hub_event_for_notifications  # noqa: E402
from runtime.snapshots import build_decisions_snapshot, build_overview_snapshot  # noqa: E402
from runtime.watchdog import evaluate_instance_health  # noqa: E402


class TestT56P2TreeRuntime(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-t56-p2-")
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_leaf_watchdog_never_stalls_parent_with_active_children_and_anchors_after_settled(self) -> None:
        conn = open_db(self.home)
        try:
            t0 = 1_790_000_000_000
            upsert_instance(conn, self.home, "meta", role="meta", scope="总管")
            upsert_instance(conn, self.home, "worker-lead", role="lead", scope="子仓")

            root = create_task(
                conn, self.home, "meta", "大型跨仓重构", code="T10", state="working",
                started_at_ms=t0, created_at_ms=t0,
            )
            # Active cross-lead child that has been silent past stall threshold
            child = create_task(
                conn, self.home, "worker-lead", "接口改造叶子", code="T10-1", parent_id=root["id"],
                state="working", started_at_ms=t0, created_at_ms=t0,
            )

            now_stalled = t0 + 40 * 60_000
            meta_health = evaluate_instance_health(conn, self.home, "meta", now_ms_val=now_stalled)
            worker_health = evaluate_instance_health(conn, self.home, "worker-lead", now_ms_val=now_stalled)

            meta_root = next(t for t in meta_health["tasks"] if t["id"] == root["id"])
            worker_leaf = next(t for t in worker_health["tasks"] if t["id"] == child["id"])

            # Parent MUST NOT stall while active child exists (even cross-lead)!
            self.assertFalse(meta_root["isStalled"])
            self.assertNotEqual(meta_root["runHealth"], "overdue")
            self.assertEqual(meta_root["signals"]["activeChildCount"], 1)
            self.assertEqual(meta_health["stalledCount"], 0)

            # Silent leaf DOES stall precisely
            self.assertTrue(worker_leaf["isStalled"])
            self.assertEqual(worker_health["stalledCount"], 1)

            # Once child completes at t_done, parent's stall clock re-anchors to t_done (Rule B)
            t_done = now_stalled
            complete_task(conn, self.home, child["id"], state="done", force=True)
            conn.execute("UPDATE tasks SET completed_at_ms = ? WHERE id = ?", (t_done, child["id"]))
            conn.commit()

            # 5 minutes after child done -> still fresh, not stalled yet
            after_5m = evaluate_instance_health(conn, self.home, "meta", now_ms_val=t_done + 5 * 60_000)
            root_5m = next(t for t in after_5m["tasks"] if t["id"] == root["id"])
            self.assertFalse(root_5m["isStalled"])
            self.assertTrue(root_5m["signals"]["allChildrenDone"])
            self.assertEqual(root_5m["startedSource"], "children_settled")

            # 35 minutes after child done without parent closing -> parent now triggers stalled review reminder
            after_35m = evaluate_instance_health(conn, self.home, "meta", now_ms_val=t_done + 35 * 60_000)
            root_35m = next(t for t in after_35m["tasks"] if t["id"] == root["id"])
            self.assertTrue(root_35m["isStalled"])
        finally:
            conn.close()

    def test_context_builder_30_node_tree_budget_pruning_and_tree_projection(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "alpha", scope="主业务仓")
            root = create_task(conn, self.home, "alpha", "核心支付重构", code="T100", state="working")
            mid_a = create_task(conn, self.home, "alpha", "退款幂等链路", code="T100-1", parent_id=root["id"], state="working")
            mid_b = create_task(conn, self.home, "alpha", "对账批处理", code="T100-2", parent_id=root["id"], state="working")

            # Build 27 more children (total 30 nodes): 14 done, 9 planned, 3 working, 1 deep needs_you hotspot
            for i in range(1, 15):
                create_task(conn, self.home, "alpha", f"已完成子项 {i}", code=f"T100-D{i}", parent_id=mid_b["id"], state="done")
            for i in range(1, 10):
                create_task(conn, self.home, "alpha", f"待办子项 {i}", code=f"T100-P{i}", parent_id=root["id"], state="planned")
            for i in range(1, 4):
                create_task(
                    conn, self.home, "alpha", f"执行中子项 {i}", code=f"T100-W{i}",
                    parent_id=mid_a["id"], state="working", agent_id=f"ag-{i}",
                )
            hot_leaf = create_task(conn, self.home, "alpha", "唯一索引冲突决策", code="T100-1-9", parent_id=mid_a["id"], state="working")
            open_bound_decision(
                conn, self.home, "alpha", "唯一索引策略确认",
                task_id=hot_leaf["id"], decision_id="P9", body="选择复合唯一键还是应用层分布式锁？",
                options=[{"key": "A", "label": "复合唯一键", "recommended": True}, {"key": "B", "label": "分布式锁"}],
            )

            # Tight budget (900 tokens total) MUST stay <= budget and preserve P0 hotspot breadcrumb & P1 root skeleton!
            ctx = build_recovery_context(conn, self.home, lead_name="alpha", token_budget=900)
            self.assertLessEqual(ctx["estimatedTokens"], 900)
            self.assertLessEqual(estimate_tokens(ctx["text"]), 900)
            active_sec = ctx["sections"]["active_tasks"]["text"]
            self.assertIn("T100›T100-1›T100-1-9", active_sec)
            self.assertIn("P9", active_sec)
            self.assertIn("T100", active_sec)
            self.assertIn("已完成 14/", active_sec)
            # Planned children are folded, not individually dumped
            self.assertNotIn("T100-P10", active_sec)
            self.assertNotIn("T100-D14", active_sec)

            # state.md projection renders indented tree + child progress count
            state_path = render_state_md(conn, self.home, "alpha")
            md = state_path.read_text(encoding="utf-8")
            self.assertIn("- **T100** 核心支付重构", md)
            self.assertIn("子单 14/", md)
            self.assertIn("  - **T100-1** 退款幂等链路", md)
            self.assertIn("    - **T100-1-9** 唯一索引冲突决策", md)
        finally:
            conn.close()

    def test_snapshots_emit_tree_rollup_subtree_alerts_and_decision_breadcrumb(self) -> None:
        conn = open_db(self.home)
        try:
            t0 = 1_790_000_000_000
            upsert_instance(conn, self.home, "meta", role="meta", scope="总控")
            upsert_instance(conn, self.home, "backend", role="lead", scope="后端")

            root = create_task(conn, self.home, "meta", "登录重构", code="T10", state="working", started_at_ms=t0, created_at_ms=t0)
            mid = create_task(conn, self.home, "backend", "退款防重", code="T10-2", parent_id=root["id"], state="working", started_at_ms=t0, created_at_ms=t0)
            leaf_ny = create_task(conn, self.home, "backend", "幂等表冲突", code="T10-2-1", parent_id=mid["id"], state="working", started_at_ms=t0, created_at_ms=t0)
            leaf_fail = create_task(conn, self.home, "backend", "压测失败", code="T10-2-2", parent_id=mid["id"], state="working", started_at_ms=t0, created_at_ms=t0)
            create_task(conn, self.home, "backend", "旧接口清理", code="T10-1", parent_id=root["id"], state="done", created_at_ms=t0)

            open_bound_decision(
                conn, self.home, "backend", "幂等键冲突策略？",
                task_id=leaf_ny["id"], decision_id="P1", body="确认数据库唯一键还是业务层去重方案",
                options=[{"key": "A", "label": "唯一键", "recommended": True}, {"key": "B", "label": "业务去重"}],
            )
            run = start_run(conn, self.home, leaf_fail["id"], lead_name="backend", now_ms_val=t0)
            finish_run(conn, self.home, run["run_id"], status="failed", error="timeout", now_ms_val=t0 + 1000)

            ov = build_overview_snapshot(self.home, scope_param="all", now_ms_val=t0 + 5000)
            inst_map = {i["name"]: i for i in ov["instances"]}
            meta_tasks = {t["id"]: t for t in inst_map["meta"]["tasks"]}
            be_tasks = {t["id"]: t for t in inst_map["backend"]["tasks"]}

            r_node = meta_tasks[root["id"]]
            self.assertIsNone(r_node["parentId"])
            self.assertEqual(r_node["depth"], 1)
            self.assertEqual(r_node["breadcrumb"], [])
            self.assertEqual(r_node["childStats"]["total"], 4)
            self.assertEqual(r_node["childStats"]["directCount"], 2)
            self.assertEqual(r_node["childStats"]["done"], 1)
            self.assertEqual(r_node["childStats"]["needsYou"], 1)
            self.assertEqual(r_node["subtreeAlerts"]["needsYou"], 1)
            self.assertEqual(r_node["subtreeAlerts"]["failed"], 1)
            self.assertEqual(r_node["subtreeAlerts"]["deepestNeedsYouTaskId"], leaf_ny["id"])

            leaf_node = be_tasks[leaf_ny["id"]]
            self.assertEqual(leaf_node["depth"], 3)
            self.assertEqual([c["code"] for c in leaf_node["breadcrumb"]], ["T10", "T10-2"])

            dec_snap = build_decisions_snapshot(self.home, scope_param="all", now_ms_val=t0 + 5000)
            self.assertEqual(len(dec_snap["decisions"]), 1)
            dec_item = dec_snap["decisions"][0]
            self.assertEqual([c["code"] for c in dec_item["breadcrumb"]], ["T10", "T10-2", "T10-2-1"])
        finally:
            conn.close()

    def test_notifications_children_completed_summary_and_child_spam_suppression(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "alpha")
            root = create_task(conn, self.home, "alpha", "大需求父单", code="T50", state="working")
            child = create_task(conn, self.home, "alpha", "普通子单", code="T50-1", parent_id=root["id"], state="working")

            # Routine child run_succeeded MUST be suppressed (anti-spam)
            res_child = process_hub_event_for_notifications(
                conn, entity_type="run", entity_id="run-1", op="finished:succeeded",
                payload={"leadName": "alpha", "taskId": child["id"], "status": "succeeded"},
                now_ms_val=1000,
            )
            self.assertEqual(res_child["action"], "ignored")
            self.assertEqual(list_notifications(conn)["unreadCount"], 0)

            # task_children_completed emits ONE clean summary ready_for_review notification on parent
            res_all = process_hub_event_for_notifications(
                conn, entity_type="task", entity_id=root["id"], op="task_children_completed",
                payload={"leadName": "alpha", "taskId": root["id"], "title": "大需求父单", "done": 3, "total": 3, "childTaskId": child["id"]},
                now_ms_val=2000,
            )
            self.assertEqual(res_all["action"], "upserted")
            self.assertEqual(res_all["notification"]["eventType"], "ready_for_review")
            self.assertIn("子单全齐", res_all["notification"]["title"])
            self.assertEqual(list_notifications(conn)["unreadCount"], 1)
        finally:
            conn.close()

    def test_cloud_sync_topological_import_and_four_step_tree_repair(self) -> None:
        home_a = self.home / "host_a"
        home_b = self.home / "host_b"
        conn_a = open_db(home_a)
        conn_b = open_db(home_b)
        try:
            t0 = 1_790_000_000_000
            upsert_instance(conn_a, home_a, "alpha", updated_at_ms=t0)
            upsert_instance(conn_b, home_b, "alpha", updated_at_ms=t0)

            # Host B builds a 3-level tree; export includes parent_id & sort_order
            p_b = create_task(conn_b, home_b, "alpha", "同步父单", task_id="t-p", code="T1", state="working", created_at_ms=t0)
            c_b = create_task(conn_b, home_b, "alpha", "同步子单", task_id="t-c", code="T1-1", parent_id=p_b["id"], state="working", created_at_ms=t0 + 10)
            gc_b = create_task(conn_b, home_b, "alpha", "同步孙单", task_id="t-gc", code="T1-1-1", parent_id=c_b["id"], state="working", created_at_ms=t0 + 20)

            snap_b = export_snapshot(conn_b, home_b, now_ms_val=t0 + 100)
            # Deliberately reverse payload tasks order (grandchild before parent!) to prove topological write prevents FK failure
            snap_b["payload"]["tasks"] = list(reversed(snap_b["payload"]["tasks"]))
            snap_b = build_envelope(snap_b["payload"], source_host_id="host-b", exported_at_ms=t0 + 100)

            res = apply_remote_snapshot(conn_a, home_a, snap_b, now_ms_val=t0 + 200)
            self.assertTrue(res["applied"])
            self.assertEqual(conn_a.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(get_task(conn_a, gc_b["id"])["parent_id"], c_b["id"])
            self.assertEqual(get_task(conn_a, c_b["id"])["parent_id"], p_b["id"])

            # Now craft a malicious/offline-conflicted remote payload exercising all 4 repair steps:
            # 1) t-orphan points to non-existent parent -> promoted to root
            # 2) t-cyc-1 <-> t-cyc-2 form a cycle -> broken deterministically
            # 3) t-done-parent is `done` while t-active-child is `working` -> parent reopened to `working`
            # 4) t-can-parent is `canceled` at t0+500 while t-old-child created at t0+100 (cascade canceled)
            #    and t-new-child created at t0+900 (detached to root)
            payload = {
                "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                "instances": [{"name": "alpha", "role": "lead", "scope": "", "created_at_ms": t0, "updated_at_ms": t0 + 1000}],
                "tasks": [
                    {"id": "t-orphan", "lead_name": "alpha", "parent_id": "t-ghost", "sort_order": 1000, "title": "孤儿单", "state": "working", "created_at_ms": t0, "updated_at_ms": t0 + 100},
                    {"id": "t-cyc-1", "lead_name": "alpha", "parent_id": "t-cyc-2", "sort_order": 1000, "title": "环A", "state": "working", "created_at_ms": t0, "updated_at_ms": t0 + 200},
                    {"id": "t-cyc-2", "lead_name": "alpha", "parent_id": "t-cyc-1", "sort_order": 1000, "title": "环B", "state": "working", "created_at_ms": t0, "updated_at_ms": t0 + 300},
                    {"id": "t-done-parent", "lead_name": "alpha", "parent_id": None, "sort_order": 1000, "title": "已关父单", "state": "done", "completed_at_ms": t0 + 400, "created_at_ms": t0, "updated_at_ms": t0 + 400},
                    {"id": "t-active-child", "lead_name": "alpha", "parent_id": "t-done-parent", "sort_order": 1000, "title": "离线新子单", "state": "working", "created_at_ms": t0 + 450, "updated_at_ms": t0 + 450},
                    {"id": "t-can-parent", "lead_name": "alpha", "parent_id": None, "sort_order": 1000, "title": "已取消父单", "state": "canceled", "completed_at_ms": t0 + 500, "created_at_ms": t0, "updated_at_ms": t0 + 500},
                    {"id": "t-old-child", "lead_name": "alpha", "parent_id": "t-can-parent", "sort_order": 1000, "title": "旧子单应级联取消", "state": "working", "created_at_ms": t0 + 100, "updated_at_ms": t0 + 200},
                    {"id": "t-new-child", "lead_name": "alpha", "parent_id": "t-can-parent", "sort_order": 2000, "title": "新子单应解绑保活", "state": "working", "created_at_ms": t0 + 900, "updated_at_ms": t0 + 900},
                ],
                "decisions": [],
                "inbox": [],
                "tombstones": [],
            }
            conflict_env = build_envelope(payload, source_host_id="host-c", exported_at_ms=t0 + 1000)
            rep_res = apply_remote_snapshot(conn_a, home_a, conflict_env, now_ms_val=t0 + 1100)
            self.assertTrue(rep_res["applied"])
            self.assertEqual(conn_a.execute("PRAGMA foreign_key_check").fetchall(), [])

            kinds = {c["kind"] for c in rep_res["conflicts"]}
            self.assertIn("tree_orphan_promoted", kinds)
            self.assertIn("tree_cycle_broken", kinds)
            self.assertIn("tree_parent_reopened", kinds)
            self.assertIn("tree_child_cascade_canceled", kinds)
            self.assertIn("tree_child_detached_from_canceled", kinds)

            self.assertIsNone(get_task(conn_a, "t-orphan")["parent_id"])
            self.assertIsNone(get_task(conn_a, "t-cyc-2")["parent_id"])  # later-updated edge broken
            self.assertEqual(get_task(conn_a, "t-done-parent")["state"], "working")
            self.assertIsNone(get_task(conn_a, "t-done-parent")["completed_at_ms"])
            self.assertEqual(get_task(conn_a, "t-old-child")["state"], "canceled")
            self.assertEqual(get_task(conn_a, "t-new-child")["state"], "working")
            self.assertIsNone(get_task(conn_a, "t-new-child")["parent_id"])
        finally:
            conn_a.close()
            conn_b.close()

    def test_cloud_sync_regression_delete_instance_fk_reopen_ext_ref_and_done_canceled_grandparent(self) -> None:
        """Regression tests for T56-P2 clean-room review P1 #1, P1 #2, and P2 #3."""
        home_a = self.home / "reg_a"
        conn_a = open_db(home_a)
        try:
            t0 = 1_790_000_000_000
            # --- P1 #1: Deleting an instance with Parent->Child (and cross-lead child) MUST NOT hit FK RESTRICT ---
            upsert_instance(conn_a, home_a, "lead-keep", updated_at_ms=t0)
            upsert_instance(conn_a, home_a, "lead-del", updated_at_ms=t0)
            p_del = create_task(conn_a, home_a, "lead-del", "待删实例父单", task_id="t-del-p", created_at_ms=t0)
            create_task(conn_a, home_a, "lead-del", "待删实例子单", task_id="t-del-c", parent_id=p_del["id"], created_at_ms=t0 + 10)
            create_task(conn_a, home_a, "lead-keep", "跨实例子单", task_id="t-cross-c", parent_id=p_del["id"], created_at_ms=t0 + 20)

            del_payload = {
                "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                "instances": [{"name": "lead-keep", "role": "lead", "scope": "", "created_at_ms": t0, "updated_at_ms": t0 + 100}],
                "tasks": [
                    {"id": "t-cross-c", "lead_name": "lead-keep", "parent_id": "t-del-p", "sort_order": 1000, "title": "跨实例子单", "state": "working", "created_at_ms": t0 + 20, "updated_at_ms": t0 + 100},
                ],
                "decisions": [],
                "inbox": [],
                "tombstones": [{"kind": "instance", "key": "lead-del", "deletedAtMs": t0 + 200}],
            }
            del_res = apply_remote_snapshot(
                conn_a, home_a,
                build_envelope(del_payload, source_host_id="host-del", exported_at_ms=t0 + 250),
                now_ms_val=t0 + 300,
            )
            self.assertTrue(del_res["applied"])
            self.assertEqual(conn_a.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertIsNone(get_task(conn_a, "t-del-p"))
            self.assertIsNone(get_task(conn_a, "t-del-c"))
            # Cross-lead child survives as promoted root
            cross_after = get_task(conn_a, "t-cross-c")
            assert cross_after is not None
            self.assertIsNone(cross_after["parent_id"])

            # --- P1 #2: Step 4 reopening `done` parent whose ext_ref collides with an active task clears reopened ext_ref ---
            p_done = create_task(conn_a, home_a, "lead-keep", "已完成父单", task_id="t-p-done", state="done", ext_ref="CNB-999", created_at_ms=t0)
            create_task(conn_a, home_a, "lead-keep", "新活跃同单号任务", task_id="t-t2", state="working", ext_ref="CNB-999", created_at_ms=t0 + 50)
            ext_payload = {
                "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                "instances": [{"name": "lead-keep", "role": "lead", "scope": "", "created_at_ms": t0, "updated_at_ms": t0 + 400}],
                "tasks": [
                    {"id": "t-c-new", "lead_name": "lead-keep", "parent_id": p_done["id"], "sort_order": 1000, "title": "离线新子单", "state": "working", "created_at_ms": t0 + 350, "updated_at_ms": t0 + 350},
                ],
                "decisions": [],
                "inbox": [],
                "tombstones": [],
            }
            ext_res = apply_remote_snapshot(
                conn_a, home_a,
                build_envelope(ext_payload, source_host_id="host-ext", exported_at_ms=t0 + 450),
                now_ms_val=t0 + 500,
            )
            self.assertTrue(ext_res["applied"])
            self.assertEqual(get_task(conn_a, "t-p-done")["state"], "working")
            self.assertEqual(get_task(conn_a, "t-p-done")["ext_ref"], "")
            self.assertEqual(get_task(conn_a, "t-t2")["state"], "working")
            self.assertEqual(get_task(conn_a, "t-t2")["ext_ref"], "CNB-999")
            reopen_conflict = next(c for c in ext_res["conflicts"] if c["kind"] == "tree_parent_reopened")
            self.assertEqual(reopen_conflict.get("clearedExtRef"), "CNB-999")

            # --- P2 #3: 3-level `done -> canceled -> working` MUST NOT falsely reopen `done` grandparent ---
            gp_payload = {
                "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                "instances": [{"name": "lead-keep", "role": "lead", "scope": "", "created_at_ms": t0, "updated_at_ms": t0 + 1000}],
                "tasks": [
                    {"id": "t-gp", "lead_name": "lead-keep", "parent_id": None, "sort_order": 1000, "title": "已完祖父单", "state": "done", "completed_at_ms": t0 + 600, "created_at_ms": t0, "updated_at_ms": t0 + 600},
                    {"id": "t-mid-can", "lead_name": "lead-keep", "parent_id": "t-gp", "sort_order": 1000, "title": "已取消中间父单", "state": "canceled", "completed_at_ms": t0 + 500, "created_at_ms": t0 + 50, "updated_at_ms": t0 + 500},
                    {"id": "t-leaf-old", "lead_name": "lead-keep", "parent_id": "t-mid-can", "sort_order": 1000, "title": "旧叶子应级联取消", "state": "working", "created_at_ms": t0 + 100, "updated_at_ms": t0 + 200},
                    {"id": "t-leaf-newer", "lead_name": "lead-keep", "parent_id": "t-mid-can", "sort_order": 2000, "title": "新叶子应解挂为根", "state": "working", "created_at_ms": t0 + 800, "updated_at_ms": t0 + 800},
                ],
                "decisions": [],
                "inbox": [],
                "tombstones": [],
            }
            gp_res = apply_remote_snapshot(
                conn_a, home_a,
                build_envelope(gp_payload, source_host_id="host-gp", exported_at_ms=t0 + 1000),
                now_ms_val=t0 + 1100,
            )
            self.assertTrue(gp_res["applied"])
            self.assertEqual(conn_a.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(get_task(conn_a, "t-gp")["state"], "done")
            self.assertEqual(get_task(conn_a, "t-leaf-old")["state"], "canceled")
            self.assertEqual(get_task(conn_a, "t-leaf-newer")["state"], "working")
            self.assertIsNone(get_task(conn_a, "t-leaf-newer")["parent_id"])
            self.assertNotIn("tree_parent_reopened", {c["kind"] for c in gp_res["conflicts"]})
        finally:
            conn_a.close()


if __name__ == "__main__":
    unittest.main()
