#!/usr/bin/env python3
"""Comprehensive tests for Schema v13 migration and multi-level task tree kernel (T56-P1)."""

from __future__ import annotations

import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.decision_binding import open_bound_decision, resolve_bound_decision  # noqa: E402
from core.dispatch_guard import handle_subagent_dispatch  # noqa: E402
from core.errors import (  # noqa: E402
    ERROR_INVALID_ARGS,
    ERROR_INVALID_STATE_TRANSITION,
    ERROR_OPEN_CHILDREN,
    KernelError,
)
from core.schema import (  # noqa: E402
    CORE_DDL_STATEMENTS,
    HARD_KERNEL_DDL_STATEMENTS,
    INSTANCE_RULES_DDL_STATEMENTS,
    MEMORY_DDL_STATEMENTS,
    MESSAGE_CENTER_DDL_STATEMENTS,
    MIN_READER_SCHEMA_VERSION,
    PLUGIN_DDL_STATEMENTS,
    SCHEMA_VERSION,
    SchemaVersionError,
    open_db,
)
from core.schema_extensions import (  # noqa: E402
    V6_COLUMN_EXTENSIONS,
    V8_COLUMN_EXTENSIONS,
    apply_v7_ddl,
    apply_v9_ddl,
    apply_v10_migrations,
    apply_v11_migrations,
)
from core.schema_v12 import V12_TASKS_TABLE_DDL, V12_TASK_INDEX_STATEMENTS  # noqa: E402
from core.schema_v13 import apply_v13_migrations  # noqa: E402
from core.store import (  # noqa: E402
    complete_task,
    compute_subtree_stats,
    create_task,
    delete_instance,
    delete_task,
    finish_run,
    get_max_task_depth,
    get_task,
    get_task_breadcrumb,
    get_task_tree,
    get_task_tree_config,
    list_events,
    list_inbox,
    list_tasks,
    reorder_task,
    set_task_tree_config,
    start_run,
    update_task,
    upsert_instance,
)
from core.task_tree import ENV_MAX_TASK_DEPTH  # noqa: E402
from core.utils import DB_FILENAME  # noqa: E402
from core.verification import record_evidence  # noqa: E402
from runtime.cli import build_parser  # noqa: E402
from runtime.cli_handlers import dispatch_cli_command  # noqa: E402
from runtime.mcp_server import TOOLS, DevLeadMCPServer  # noqa: E402
from runtime.message_center.task_dispatch import dispatch_task_with_wakeup  # noqa: E402


def _build_v12_db(db_path: Path, *, ts: int = 1_790_000_000_000) -> None:
    """Create a realistic Schema v12 database without parent_id/sort_order columns."""
    raw = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        raw.row_factory = sqlite3.Row
        for group in (
            CORE_DDL_STATEMENTS,
            PLUGIN_DDL_STATEMENTS,
            INSTANCE_RULES_DDL_STATEMENTS,
            HARD_KERNEL_DDL_STATEMENTS,
            MEMORY_DDL_STATEMENTS,
            MESSAGE_CENTER_DDL_STATEMENTS,
        ):
            for stmt in group:
                raw.execute(stmt)
        raw.execute("DROP TABLE tasks")
        raw.execute(V12_TASKS_TABLE_DDL)
        for stmt in V12_TASK_INDEX_STATEMENTS:
            raw.execute(stmt)
        for tbl, col, alter_sql in (*V6_COLUMN_EXTENSIONS, *V8_COLUMN_EXTENSIONS):
            existing = {r[1] for r in raw.execute(f"PRAGMA table_info({tbl})").fetchall()}
            if col not in existing:
                raw.execute(alter_sql)
        apply_v7_ddl(raw)
        apply_v9_ddl(raw)
        apply_v10_migrations(raw)
        apply_v11_migrations(raw)
        raw.execute(
            "INSERT INTO instances(name, role, scope, created_at_ms, updated_at_ms) "
            "VALUES ('lead-v12', 'lead', 'core', ?, ?)",
            (ts, ts),
        )
        raw.execute(
            "INSERT INTO tasks(id, lead_name, code, title, state, version, created_at_ms, updated_at_ms) "
            "VALUES ('t-v12-keep', 'lead-v12', 'T12', 'v12 存量任务', 'working', 2, ?, ?)",
            (ts - 1000, ts),
        )
        raw.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES "
            "('schema_version', '12', ?), ('min_reader_schema_version', '12', ?), ('rev', '5', ?)",
            (ts, ts, ts),
        )
        raw.execute("PRAGMA user_version=12")
    finally:
        raw.close()


class TestSchemaV13Migration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-v13-")
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_v12_to_v13_hot_backup_lossless_and_fail_closed_reader(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 13)
        self.assertEqual(MIN_READER_SCHEMA_VERSION, 13)

        db_path = self.home / DB_FILENAME
        _build_v12_db(db_path)

        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), 13)
            self.assertEqual(int(conn.execute("PRAGMA foreign_keys").fetchone()[0]), 1)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

            # 0600 `.bak-v12` hot backup generated before migration
            bak = self.home / f"{DB_FILENAME}.bak-v12"
            self.assertTrue(bak.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)
            bak_conn = sqlite3.connect(str(bak))
            try:
                self.assertEqual(int(bak_conn.execute("PRAGMA user_version").fetchone()[0]), 12)
                bak_cols = {r[1] for r in bak_conn.execute("PRAGMA table_info(tasks)").fetchall()}
                self.assertNotIn("parent_id", bak_cols)
                self.assertNotIn("sort_order", bak_cols)
            finally:
                bak_conn.close()

            # Upgraded DB has new columns and both indexes, zero row loss
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            self.assertIn("parent_id", cols)
            self.assertIn("sort_order", cols)
            idxs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            self.assertIn("idx_tasks_parent_sort", idxs)
            self.assertIn("idx_tasks_root_lead", idxs)

            kept = get_task(conn, "t-v12-keep")
            assert kept is not None
            self.assertEqual(kept["code"], "T12")
            self.assertEqual(kept["version"], 2)
            self.assertIsNone(kept["parent_id"])
            self.assertEqual(kept["sort_order"], 0)

            # Idempotent re-run
            res = apply_v13_migrations(conn)
            self.assertEqual(res["columns_added"], 0)
        finally:
            conn.close()

        # Fail-closed guard blocks v12 readers on v13 DB
        with self.assertRaises(SchemaVersionError) as ctx:
            open_db(self.home, kernel_schema_version=12)
        self.assertEqual(ctx.exception.db_version, 13)
        self.assertEqual(ctx.exception.min_reader_version, 13)


class TestTaskTreeInvariantsAndInterfaces(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-tree-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)
        self.parser = build_parser()
        upsert_instance(self.conn, self.home, "meta", role="meta", scope="总管")
        upsert_instance(self.conn, self.home, "alpha", role="lead", scope="主仓")
        upsert_instance(self.conn, self.home, "beta", role="lead", scope="子仓")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_depth_limits_configurable_env_and_meta_kv_plus_cycle_and_size_guards(self) -> None:
        self.assertEqual(get_max_task_depth(self.conn), 4)
        l1 = create_task(self.conn, self.home, "alpha", "L1 根任务", code="R1")
        l2 = create_task(self.conn, self.home, "alpha", "L2 子任务", parent_id=l1["id"], code="R1-1")
        l3 = create_task(self.conn, self.home, "alpha", "L3 孙任务", parent_id=l2["id"], code="R1-1-1")
        l4 = create_task(self.conn, self.home, "alpha", "L4 曾孙任务", parent_id=l3["id"], code="R1-1-1-1")

        # Default depth=4 rejects level 5
        with self.assertRaises(KernelError) as exc_d:
            create_task(self.conn, self.home, "alpha", "L5 超深", parent_id=l4["id"])
        self.assertEqual(exc_d.exception.error_code, ERROR_INVALID_ARGS)
        self.assertIn("max_task_depth", str(exc_d.exception))

        # Raising meta_kv max_task_depth=6 allows L5 and L6, blocks L7
        cfg = set_task_tree_config(self.conn, max_task_depth=6)
        self.assertEqual(cfg["max_task_depth"], 6)
        self.assertEqual(cfg["sources"]["max_task_depth"], "meta_kv")
        l5 = create_task(self.conn, self.home, "alpha", "L5 允许", parent_id=l4["id"])
        l6 = create_task(self.conn, self.home, "alpha", "L6 允许", parent_id=l5["id"])
        with self.assertRaises(KernelError) as exc_d6:
            create_task(self.conn, self.home, "alpha", "L7 拒绝", parent_id=l6["id"])
        self.assertEqual(exc_d6.exception.error_code, ERROR_INVALID_ARGS)

        # Env var overrides meta_kv and validates bounds
        with mock.patch.dict(os.environ, {ENV_MAX_TASK_DEPTH: "2"}):
            self.assertEqual(get_max_task_depth(self.conn), 2)
            with self.assertRaises(KernelError):
                create_task(self.conn, self.home, "alpha", "受 env 限制", parent_id=l2["id"])
        with self.assertRaises(KernelError):
            set_task_tree_config(self.conn, max_task_depth=11)
        with self.assertRaises(KernelError):
            set_task_tree_config(self.conn, max_task_depth=0)

        # Cycle prevention: self-parent and ancestor->descendant cycle
        with self.assertRaises(KernelError) as exc_self:
            update_task(self.conn, self.home, l1["id"], parent_id=l1["id"])
        self.assertEqual(exc_self.exception.error_code, ERROR_INVALID_ARGS)
        with self.assertRaises(KernelError) as exc_cyc:
            update_task(self.conn, self.home, l1["id"], parent_id=l3["id"])
        self.assertEqual(exc_cyc.exception.error_code, ERROR_INVALID_ARGS)

        # Reparent subtree respects combined depth (`ancestor_depth + subtree_height <= max_task_depth`)
        set_task_tree_config(self.conn, max_task_depth=4)
        other_root = create_task(self.conn, self.home, "alpha", "另一根")
        other_l2 = create_task(self.conn, self.home, "alpha", "另一L2", parent_id=other_root["id"])
        other_l3 = create_task(self.conn, self.home, "alpha", "另一L3", parent_id=other_l2["id"])
        # Moving l4 (which has subtree height 3: l4->l5->l6) under other_l3 (depth 3) would yield depth 6 > 4
        with self.assertRaises(KernelError) as exc_move:
            update_task(self.conn, self.home, l4["id"], parent_id=other_l3["id"])
        self.assertEqual(exc_move.exception.error_code, ERROR_INVALID_ARGS)

        # Fanout (max_direct_children) & whole-tree nodes (max_tree_nodes) limits
        set_task_tree_config(self.conn, max_direct_children=2, max_tree_nodes=4)
        fan_root = create_task(self.conn, self.home, "alpha", "扇出测试根")
        c1 = create_task(self.conn, self.home, "alpha", "子1", parent_id=fan_root["id"])
        _c2 = create_task(self.conn, self.home, "alpha", "子2", parent_id=fan_root["id"])
        with self.assertRaises(KernelError) as exc_fan:
            create_task(self.conn, self.home, "alpha", "子3超扇出", parent_id=fan_root["id"])
        self.assertEqual(exc_fan.exception.error_code, ERROR_INVALID_ARGS)
        # Adding 1 grandchild reaches 4 total nodes (ok), adding a 2nd grandchild reaches 5 > 4 (blocked)
        _gc1 = create_task(self.conn, self.home, "alpha", "孙1", parent_id=c1["id"])
        with self.assertRaises(KernelError) as exc_tree:
            create_task(self.conn, self.home, "alpha", "孙2超整树", parent_id=c1["id"])
        self.assertEqual(exc_tree.exception.error_code, ERROR_INVALID_ARGS)

        # Sibling isolation in dedup: same title under different parents does NOT collide
        set_task_tree_config(self.conn, max_direct_children=20, max_tree_nodes=50)
        pa = create_task(self.conn, self.home, "alpha", "父A")
        pb = create_task(self.conn, self.home, "alpha", "父B")
        sa = create_task(self.conn, self.home, "alpha", "补回归单测", parent_id=pa["id"])
        sb = create_task(self.conn, self.home, "alpha", "补回归单测", parent_id=pb["id"])
        self.assertNotEqual(sa["id"], sb["id"])
        self.assertFalse(sb.get("deduped", False))
        # Same title under SAME parent DOES dedup
        sa_dup = create_task(self.conn, self.home, "alpha", "补回归单测", parent_id=pa["id"])
        self.assertEqual(sa_dup["id"], sa["id"])
        self.assertTrue(sa_dup.get("deduped"))

    def test_terminal_parent_blocked_and_child_start_promotes_planned_ancestors(self) -> None:
        # Cannot attach child under done or canceled parent
        done_p = create_task(self.conn, self.home, "alpha", "已完成父单")
        complete_task(self.conn, self.home, done_p["id"], state="done")
        with self.assertRaises(KernelError) as exc_done:
            create_task(self.conn, self.home, "alpha", "回归子单", parent_id=done_p["id"])
        self.assertEqual(exc_done.exception.error_code, ERROR_INVALID_STATE_TRANSITION)

        canc_p = create_task(self.conn, self.home, "alpha", "已取消父单")
        complete_task(self.conn, self.home, canc_p["id"], state="canceled")
        with self.assertRaises(KernelError) as exc_canc:
            create_task(self.conn, self.home, "alpha", "挂载取消父", parent_id=canc_p["id"])
        self.assertEqual(exc_canc.exception.error_code, ERROR_INVALID_STATE_TRANSITION)

        # Multi-level planned ancestors auto-promoted via update_task, dispatch_guard, apply_evidence, start_run
        root1 = create_task(self.conn, self.home, "alpha", "根1", state="planned")
        mid1 = create_task(self.conn, self.home, "alpha", "中1", parent_id=root1["id"], state="planned")
        leaf1 = create_task(self.conn, self.home, "alpha", "叶1", parent_id=mid1["id"], state="planned")
        update_task(self.conn, self.home, leaf1["id"], state="working")
        r1_after = get_task(self.conn, root1["id"])
        m1_after = get_task(self.conn, mid1["id"])
        assert r1_after and m1_after
        self.assertEqual(r1_after["state"], "working")
        self.assertEqual(m1_after["state"], "working")
        self.assertIsNotNone(r1_after["started_at_ms"])
        self.assertEqual(r1_after["version"], 2)
        ev_types = [e["type"] for e in list_events(self.conn, "alpha", limit=20)]
        self.assertIn("task_promoted_by_child", ev_types)

        # Via create_task(state='working')
        root2 = create_task(self.conn, self.home, "alpha", "根2", state="planned")
        create_task(self.conn, self.home, "alpha", "直接开工子单", parent_id=root2["id"], state="working")
        self.assertEqual(get_task(self.conn, root2["id"])["state"], "working")

        # Via dispatch_guard
        root3 = create_task(self.conn, self.home, "alpha", "根3", state="planned")
        leaf3 = create_task(self.conn, self.home, "alpha", "叶3", parent_id=root3["id"], state="planned")
        dg = handle_subagent_dispatch(self.conn, self.home, "alpha", "invoke_subagent", {"prompt": f"task_id={leaf3['id']}\n执行任务"})
        self.assertTrue(dg["transitioned"])
        self.assertEqual(get_task(self.conn, root3["id"])["state"], "working")

        # Via record_evidence -> apply_evidence_to_task
        root4 = create_task(self.conn, self.home, "alpha", "根4", state="planned")
        leaf4 = create_task(self.conn, self.home, "alpha", "叶4", parent_id=root4["id"], state="planned")
        record_evidence(self.conn, self.home, lead_name="alpha", task_id=leaf4["id"], kind="test", result="pass", summary="ok")
        self.assertEqual(get_task(self.conn, leaf4["id"])["state"], "working")
        self.assertEqual(get_task(self.conn, root4["id"])["state"], "working")

        # Via start_run
        root5 = create_task(self.conn, self.home, "alpha", "根5", state="planned")
        leaf5 = create_task(self.conn, self.home, "alpha", "叶5", parent_id=root5["id"], state="planned")
        start_run(self.conn, self.home, leaf5["id"], lead_name="alpha")
        self.assertEqual(get_task(self.conn, root5["id"])["state"], "working")

        # Parent in `waiting` or `needs_you` is NEVER overwritten by child starting
        wait_p = create_task(self.conn, self.home, "alpha", "等待父单", state="waiting", state_note="等外部审批")
        create_task(self.conn, self.home, "alpha", "等待父下子单", parent_id=wait_p["id"], state="working")
        self.assertEqual(get_task(self.conn, wait_p["id"])["state"], "waiting")

        dec_p = create_task(self.conn, self.home, "alpha", "拍板父单", state="working")
        open_bound_decision(
            self.conn, self.home, "alpha", "选择整体架构方案",
            body="当前存在两套并存实现路径，需确认主推方案以继续推进。",
            task_id=dec_p["id"], options=[{"label": "方案A"}, {"label": "方案B"}],
        )
        self.assertEqual(get_task(self.conn, dec_p["id"])["state"], "needs_you")
        create_task(self.conn, self.home, "alpha", "拍板父下子单", parent_id=dec_p["id"], state="working")
        self.assertEqual(get_task(self.conn, dec_p["id"])["state"], "needs_you")

    def test_open_children_blocks_done_even_with_force_and_cascade_cancel_and_reopen_conservation(self) -> None:
        parent = create_task(self.conn, self.home, "alpha", "总需求", code="T100")
        child_a = create_task(self.conn, self.home, "alpha", "子A", parent_id=parent["id"], code="T100-1")
        child_b = create_task(self.conn, self.home, "alpha", "子B", parent_id=parent["id"], code="T100-2")

        # Hard block done even with force=True
        with self.assertRaises(KernelError) as exc_force:
            complete_task(self.conn, self.home, parent["id"], state="done", force=True)
        self.assertEqual(exc_force.exception.error_code, ERROR_OPEN_CHILDREN)
        self.assertEqual(len(exc_force.exception.details["openChildren"]), 2)

        # Complete children one by one -> parent MUST NOT auto-close!
        complete_task(self.conn, self.home, child_a["id"], state="done")
        self.assertEqual(get_task(self.conn, parent["id"])["state"], "working")
        complete_task(self.conn, self.home, child_b["id"], state="done")
        self.assertEqual(get_task(self.conn, parent["id"])["state"], "working")
        evs = list_events(self.conn, "alpha", limit=10)
        self.assertTrue(any(e["type"] == "task_children_completed" and e.get("taskId") == parent["id"] for e in evs))

        # Now parent can complete
        done_parent = complete_task(self.conn, self.home, parent["id"], state="done")
        assert done_parent is not None
        self.assertEqual(done_parent["state"], "done")

        # Reopen child under done parent: rejected without reopen_ancestors=True
        with self.assertRaises(KernelError) as exc_reopen:
            update_task(self.conn, self.home, child_a["id"], state="working", reopen=True)
        self.assertEqual(exc_reopen.exception.error_code, ERROR_INVALID_STATE_TRANSITION)
        self.assertTrue(exc_reopen.exception.details.get("requiresReopenAncestors"))

        # Reopen child WITH reopen_ancestors=True atomically reopens parent too
        reopened = update_task(self.conn, self.home, child_a["id"], state="working", reopen=True, reopen_ancestors=True)
        assert reopened is not None
        self.assertEqual(reopened["state"], "working")
        self.assertEqual(reopened["reopenedAncestors"], [parent["id"]])
        p_reopened = get_task(self.conn, parent["id"])
        assert p_reopened is not None
        self.assertEqual(p_reopened["state"], "working")
        self.assertIsNone(p_reopened["completed_at_ms"])
        self.assertIsNone(p_reopened["archived_at_ms"])

        # Add pending decision on child_a and grandchild, then test cancel without/with --cascade
        grand = create_task(self.conn, self.home, "alpha", "孙任务", parent_id=child_a["id"])
        dec = open_bound_decision(
            self.conn, self.home, "alpha", "确认子任务A实现方案",
            body="子任务A需要确认数据回滚策略，影响后续级联验证。",
            task_id=child_a["id"], options=[{"label": "方案1"}, {"label": "方案2"}],
        )
        # Cancel parent without cascade -> ERROR_OPEN_CHILDREN
        with self.assertRaises(KernelError) as exc_nc:
            complete_task(self.conn, self.home, parent["id"], state="canceled", cascade=False)
        self.assertEqual(exc_nc.exception.error_code, ERROR_OPEN_CHILDREN)
        self.assertTrue(exc_nc.exception.details.get("requiresCascade"))

        # Cancel parent WITH cascade=True -> atomically cancels child_a, grand, and child_a's pending decision
        canceled = complete_task(self.conn, self.home, parent["id"], state="canceled", cascade=True)
        assert canceled is not None
        self.assertEqual(canceled["state"], "canceled")
        self.assertEqual(set(canceled["cascadeCanceled"]), {child_a["id"], grand["id"]})
        self.assertEqual(get_task(self.conn, child_a["id"])["state"], "canceled")
        self.assertEqual(get_task(self.conn, grand["id"])["state"], "canceled")
        self.assertEqual(get_task(self.conn, child_b["id"])["state"], "done")  # already terminal untouched
        dec_row = self.conn.execute("SELECT status FROM decisions WHERE id = ?", (dec["decision"]["id"],)).fetchone()
        self.assertEqual(dec_row["status"], "cancelled")

        # Reopening done child_b under canceled parent is ALWAYS forbidden (even with reopen_ancestors=True)
        with self.assertRaises(KernelError) as exc_canc_reopen:
            update_task(self.conn, self.home, child_b["id"], state="working", reopen=True, reopen_ancestors=True)
        self.assertEqual(exc_canc_reopen.exception.error_code, ERROR_INVALID_STATE_TRANSITION)
        self.assertEqual(exc_canc_reopen.exception.details.get("reason"), "ancestor_canceled")

        # ON DELETE RESTRICT prevents deleting a parent with children; delete_instance still succeeds cleanly
        with self.assertRaises(sqlite3.IntegrityError):
            delete_task(self.conn, self.home, parent["id"])
        self.assertTrue(delete_instance(self.conn, self.home, "alpha"))

    def test_cross_lead_dispatch_parent_id_wakeup_and_progress_inbox_notifications(self) -> None:
        meta_root = create_task(self.conn, self.home, "meta", "跨仓大重构", code="M10", state="planned")
        d1 = dispatch_task_with_wakeup(
            self.home, from_lead="meta", to_lead="alpha", title="主仓子任务",
            parent_id=meta_root["id"], code="A1", wake=False, env={},
        )
        d2 = dispatch_task_with_wakeup(
            self.home, from_lead="meta", to_lead="beta", title="子仓子任务",
            parent_id=meta_root["id"], code="B1", wake=False, env={},
        )
        self.assertTrue(d1["ok"] and d2["ok"])
        self.assertEqual(d1["parent_id"], meta_root["id"])
        c1 = get_task(self.conn, d1["task_id"])
        c2 = get_task(self.conn, d2["task_id"])
        assert c1 and c2
        self.assertEqual(c1["parent_id"], meta_root["id"])
        self.assertEqual(c2["parent_id"], meta_root["id"])
        self.assertEqual(c1["state"], "planned")
        self.assertEqual(c1["sort_order"], 1000)
        self.assertEqual(c2["sort_order"], 2000)

        # Cross-lead child starts -> auto-promotes meta's planned root to working!
        update_task(self.conn, self.home, c1["id"], state="working")
        self.assertEqual(get_task(self.conn, meta_root["id"])["state"], "working")

        # Complete first cross-lead child -> meta receives lightweight progress inbox (1/2)
        complete_task(self.conn, self.home, c1["id"], state="done")
        inbox_mid = list_inbox(self.conn, "meta", unread_only=True)
        self.assertEqual(len(inbox_mid), 1)
        self.assertIn("1/2", inbox_mid[0]["message"])
        self.assertEqual(inbox_mid[0]["task_id"], meta_root["id"])

        # Complete second (last) cross-lead child -> meta receives ready-for-review receipt (2/2，待总验收), root stays working
        update_task(self.conn, self.home, c2["id"], state="working")
        complete_task(self.conn, self.home, c2["id"], state="done")
        self.assertEqual(get_task(self.conn, meta_root["id"])["state"], "working")
        inbox_end = list_inbox(self.conn, "meta", unread_only=True)
        self.assertEqual(len(inbox_end), 2)
        self.assertIn("2/2，待总验收", inbox_end[1]["message"])
        self.assertEqual(inbox_end[1]["meta"]["kind"], "task_children_completed")

    def test_cte_stats_breadcrumb_tree_reorder_cli_and_mcp_18_tools(self) -> None:
        # MCP tool count stays strictly at 18
        self.assertEqual(len(TOOLS), 18)

        root = create_task(self.conn, self.home, "alpha", "根任务", code="T1")
        c1 = create_task(self.conn, self.home, "alpha", "子任务1", parent_id=root["id"], code="T1-1", sort_order=2000)
        c2 = create_task(self.conn, self.home, "alpha", "子任务2", parent_id=root["id"], code="T1-2", sort_order=1000)
        gc = create_task(self.conn, self.home, "alpha", "孙任务", parent_id=c2["id"], code="T1-2-1", state="waiting", state_note="等后端")
        open_bound_decision(
            self.conn, self.home, "alpha", "确认子任务1拍板项",
            body="子任务1存在接口字段取舍，需要拍板后才能继续落地。",
            task_id=c1["id"], options=[{"label": "方案A"}, {"label": "方案B"}],
        )
        # Failed run on gc -> reflected in has_stalled_or_failed
        run = start_run(self.conn, self.home, gc["id"], lead_name="alpha")
        finish_run(self.conn, self.home, run["run_id"], status="failed", error="boom")

        stats = compute_subtree_stats(self.conn, [root["id"], c2["id"]])
        self.assertEqual(stats[root["id"]]["total"], 3)
        self.assertEqual(stats[root["id"]]["direct_count"], 2)
        self.assertEqual(stats[root["id"]]["needs_you"], 1)
        self.assertTrue(stats[root["id"]]["has_needs_you"])
        self.assertTrue(stats[root["id"]]["has_stalled_or_failed"])
        self.assertEqual(stats[c2["id"]]["total"], 1)

        # Breadcrumb from root to direct parent
        bc = get_task_breadcrumb(self.conn, gc["id"])
        self.assertEqual([b["id"] for b in bc], [root["id"], c2["id"]])
        self.assertEqual(get_task_breadcrumb(self.conn, root["id"]), [])

        # Tree ordering respects sort_order (c2=1000 before c1=2000), then reorder_task flips them
        tree = get_task_tree(self.conn, root["id"], compact=True)
        assert tree is not None
        self.assertEqual([ch["id"] for ch in tree["children"]], [c2["id"], c1["id"]])
        reorder_task(self.conn, self.home, c1["id"], 500)
        tree2 = get_task_tree(self.conn, root["id"], compact=True)
        assert tree2 is not None
        self.assertEqual([ch["id"] for ch in tree2["children"]], [c1["id"], c2["id"]])

        # CLI: task list --roots-only / --parent-id / compact children stats / task tree / task config
        res_roots = dispatch_cli_command(self.home, self.parser.parse_args(["task", "list", "--lead", "alpha", "--roots-only"]))
        self.assertEqual([t["id"] for t in res_roots["tasks"]], [root["id"]])
        self.assertEqual(res_roots["tasks"][0]["children"]["total"], 3)
        self.assertEqual(res_roots["tasks"][0]["children"]["needs_you"], 1)

        res_children = dispatch_cli_command(self.home, self.parser.parse_args(["task", "list", "--parent-id", root["id"]]))
        self.assertEqual([t["id"] for t in res_children["tasks"]], [c1["id"], c2["id"]])
        self.assertEqual(res_children["tasks"][0]["parent_id"], root["id"])

        res_tree = dispatch_cli_command(self.home, self.parser.parse_args(["task", "tree", root["id"]]))
        self.assertTrue(res_tree["ok"])
        self.assertEqual(res_tree["tree"]["id"], root["id"])
        self.assertEqual(len(res_tree["tree"]["children"]), 2)

        res_cfg = dispatch_cli_command(self.home, self.parser.parse_args(["task", "config", "--max-task-depth", "5"]))
        self.assertEqual(res_cfg["config"]["max_task_depth"], 5)

        # CLI: task update --parent-id "" detaches child back to top-level root
        resolve_bound_decision(self.conn, self.home, "P1", lead_name="alpha", selected_option="A")
        res_detach = dispatch_cli_command(self.home, self.parser.parse_args(["task", "update", "--task-id", c1["id"], "--parent-id", ""]))
        self.assertTrue(res_detach["ok"])
        self.assertIsNone(res_detach["task"]["parent_id"])

        # MCP end-to-end: capture child -> overview includes childStats/parentId -> update/complete cascade
        mcp = DevLeadMCPServer(self.home, prefer_uds=False)
        cap = mcp._tool_task_capture({"lead": "alpha", "title": "MCP 子任务", "parent_id": root["id"], "sort_order": 3000})
        self.assertTrue(cap["ok"])
        self.assertEqual(cap["task"]["parent_id"], root["id"])
        self.assertEqual(cap["task"]["sort_order"], 3000)

        ov = mcp._tool_overview({"lead": "alpha", "include_doctor": False})
        alpha_inst = next(i for i in ov["instances"] if i["name"] == "alpha")
        root_ov = next(t for t in alpha_inst["tasks"] if t["id"] == root["id"])
        self.assertIsNone(root_ov["parentId"])
        self.assertEqual(root_ov["childStats"]["total"], 3)

        upd = mcp._tool_task_update({"task_id": cap["task"]["id"], "parent_id": ""})
        self.assertIsNone(upd["task"]["parent_id"])

        comp = mcp._tool_task_complete({"task_id": root["id"], "state": "canceled", "cascade": True})
        self.assertEqual(comp["task"]["state"], "canceled")
        self.assertEqual(set(comp["cascadeCanceled"]), {c2["id"], gc["id"]})

    def test_review_regressions_p1_and_p2_all_five_edges(self) -> None:
        # P1-1: Creating a root task (parent_id=None) must NEVER hijack an uncoded planned child shell
        p_plan = create_task(self.conn, self.home, "alpha", "计划父单", state="planned")
        child_shell = create_task(self.conn, self.home, "alpha", "补回归单测", parent_id=p_plan["id"], state="planned")
        root_work = create_task(self.conn, self.home, "alpha", "补回归单测", state="working")
        self.assertNotEqual(root_work["id"], child_shell["id"])
        self.assertIsNone(root_work["parent_id"])
        self.assertFalse(root_work.get("claimed", False))
        self.assertEqual(get_task(self.conn, p_plan["id"])["state"], "planned")
        self.assertEqual(get_task(self.conn, child_shell["id"])["state"], "planned")

        child_shell2 = create_task(self.conn, self.home, "alpha", "写单测", parent_id=p_plan["id"], state="planned")
        root_plan = create_task(self.conn, self.home, "alpha", "写单测", state="planned")
        self.assertNotEqual(root_plan["id"], child_shell2["id"])
        self.assertIsNone(root_plan["parent_id"])
        self.assertFalse(root_plan.get("deduped", False))

        # P1-2: At max_direct_children / max_tree_nodes cap, idempotent retry & same-parent shell claim succeed
        set_task_tree_config(self.conn, max_direct_children=2, max_tree_nodes=3)
        cap_root = create_task(self.conn, self.home, "alpha", "满额父单", state="planned")
        c1 = create_task(self.conn, self.home, "alpha", "子任务甲", parent_id=cap_root["id"], code="C1", state="planned")
        c2 = create_task(self.conn, self.home, "alpha", "子任务乙", parent_id=cap_root["id"], state="planned")
        # Idempotent retry of C1 at cap -> deduped=True, no cap error
        c1_retry = create_task(self.conn, self.home, "alpha", "子任务甲", parent_id=cap_root["id"], code="C1", state="planned")
        self.assertEqual(c1_retry["id"], c1["id"])
        self.assertTrue(c1_retry.get("deduped"))
        # In-place claim of planned shell C2 at cap -> claimed=True, promotes cap_root
        c2_claim = create_task(self.conn, self.home, "alpha", "子任务乙", parent_id=cap_root["id"], code="C2", state="working")
        self.assertEqual(c2_claim["id"], c2["id"])
        self.assertTrue(c2_claim.get("claimed"))
        self.assertEqual(c2_claim["state"], "working")
        self.assertEqual(get_task(self.conn, cap_root["id"])["state"], "working")
        # Truly new 3rd child still rejected by cap
        with self.assertRaises(KernelError) as exc_cap:
            create_task(self.conn, self.home, "alpha", "子任务丙", parent_id=cap_root["id"])
        self.assertEqual(exc_cap.exception.error_code, ERROR_INVALID_ARGS)
        set_task_tree_config(self.conn, max_direct_children=20, max_tree_nodes=50)

        # P1-3: Simultaneous detach/reparent + reopen validates against target parent, not old parent
        done_parent = create_task(self.conn, self.home, "alpha", "已完结旧父")
        done_child = create_task(self.conn, self.home, "alpha", "已完结子单", parent_id=done_parent["id"])
        complete_task(self.conn, self.home, done_child["id"], state="done")
        complete_task(self.conn, self.home, done_parent["id"], state="done")
        detached = update_task(self.conn, self.home, done_child["id"], parent_id="", state="working", reopen=True)
        assert detached is not None
        self.assertIsNone(detached["parent_id"])
        self.assertEqual(detached["state"], "working")
        self.assertEqual(get_task(self.conn, done_parent["id"])["state"], "done")

        # Reparent from canceled parent to active parent + reopen succeeds cleanly
        canc_parent = create_task(self.conn, self.home, "alpha", "取消旧父")
        done_child2 = create_task(self.conn, self.home, "alpha", "迁出子单", parent_id=canc_parent["id"])
        complete_task(self.conn, self.home, done_child2["id"], state="done")
        complete_task(self.conn, self.home, canc_parent["id"], state="canceled")
        active_parent = create_task(self.conn, self.home, "alpha", "活跃新父", state="planned")
        moved = update_task(
            self.conn, self.home, done_child2["id"], parent_id=active_parent["id"], state="working", reopen=True,
        )
        assert moved is not None
        self.assertEqual(moved["parent_id"], active_parent["id"])
        self.assertEqual(moved["state"], "working")
        self.assertEqual(get_task(self.conn, active_parent["id"])["state"], "working")
        self.assertEqual(get_task(self.conn, canc_parent["id"])["state"], "canceled")

        # P2-1: Resolving a decision on a child (`needs_you -> working`) promotes `planned` ancestors
        dec_root = create_task(self.conn, self.home, "alpha", "拍板推父根单", state="planned")
        dec_child = create_task(self.conn, self.home, "alpha", "拍板推父子单", parent_id=dec_root["id"], state="planned")
        dec_res = open_bound_decision(
            self.conn, self.home, "alpha", "确认拍板推父策略",
            body="子单尚在 planned 即发起拍板，拍板通过后需联动推醒 planned 父单。",
            task_id=dec_child["id"], options=[{"label": "同意推进"}, {"label": "暂缓"}],
        )
        self.assertEqual(get_task(self.conn, dec_root["id"])["state"], "planned")
        self.assertEqual(get_task(self.conn, dec_child["id"])["state"], "needs_you")
        resolve_bound_decision(
            self.conn, self.home, dec_res["decision_id"], lead_name="alpha", selected_option="A",
        )
        self.assertEqual(get_task(self.conn, dec_child["id"])["state"], "working")
        self.assertEqual(get_task(self.conn, dec_root["id"])["state"], "working")

        # P2-2: set_task_tree_config validates ALL args atomically before persisting any key
        before_cfg = get_task_tree_config(self.conn)
        with self.assertRaises(KernelError) as exc_cfg:
            set_task_tree_config(self.conn, max_task_depth=7, max_direct_children=999)
        self.assertEqual(exc_cfg.exception.error_code, ERROR_INVALID_ARGS)
        after_cfg = get_task_tree_config(self.conn)
        self.assertEqual(after_cfg["max_task_depth"], before_cfg["max_task_depth"])
        self.assertEqual(after_cfg["max_direct_children"], before_cfg["max_direct_children"])


if __name__ == "__main__":
    unittest.main()
