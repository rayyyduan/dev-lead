"""Tests for SQLite Schema v10 -> v11 lossless migration, 0600 backup, indexes, and idempotency."""

from __future__ import annotations

import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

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
from core.schema import _V4_COLUMN_EXTENSIONS  # noqa: E402
from core.store import get_task, list_tasks, update_task, upsert_instance  # noqa: E402
from core.utils import DB_FILENAME, now_ms  # noqa: E402


def _build_v10_db(db_path: Path, *, ts: int = 1_770_000_000_000) -> None:
    """Create a realistic Schema v10 database containing all 7 legacy task categories and legacy decisions."""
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
        raw.execute(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                lead_name TEXT NOT NULL,
                code TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                short_title TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                lifecycle_state TEXT NOT NULL DEFAULT 'running',
                queued INTEGER NOT NULL DEFAULT 0,
                task_type TEXT NOT NULL DEFAULT 'general',
                verification_level TEXT NOT NULL DEFAULT 'UNVERIFIED',
                agent_id TEXT NOT NULL DEFAULT '',
                model_tier TEXT NOT NULL DEFAULT '',
                summary_path TEXT NOT NULL DEFAULT '',
                depends_on_json TEXT NOT NULL DEFAULT '[]',
                sublines_json TEXT NOT NULL DEFAULT '[]',
                ext_ref TEXT,
                raw_text TEXT NOT NULL DEFAULT '',
                started_at_ms INTEGER,
                started_source TEXT NOT NULL DEFAULT '',
                created_at_ms INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL,
                completed_at_ms INTEGER
            )
            """
        )
        for tbl, col, alter_sql in (*_V4_COLUMN_EXTENSIONS, *V6_COLUMN_EXTENSIONS, *V8_COLUMN_EXTENSIONS):
            existing = {r[1] for r in raw.execute(f"PRAGMA table_info({tbl})").fetchall()}
            if col not in existing:
                raw.execute(alter_sql)
        apply_v7_ddl(raw)
        apply_v9_ddl(raw)
        apply_v10_migrations(raw)

        raw.execute(
            "INSERT INTO instances(name, role, created_at_ms, updated_at_ms) VALUES ('lead-v10', 'lead', ?, ?)",
            (ts, ts),
        )

        # Seed all 7 legacy categories from T50 section 4.2 (plus edge variants).
        legacy_tasks = [
            # 1. done + archived -> done, archived_at_ms = COALESCE(updated_at_ms, completed_at_ms, now)
            ("t-arch", "T1", "已归档任务", "done", "archived", 0, ts - 5000, ts - 1000, ts - 2000),
            # 2a. done + delivered -> done, archived_at_ms = NULL
            ("t-deliv", "T2", "已交付任务", "done", "delivered", 0, ts - 4000, ts - 900, ts - 900),
            # 2b. status=done with mismatched lifecycle -> done
            ("t-done-raw", "T2B", "仅状态完成任务", "done", "running", 0, ts - 4000, ts - 800, ts - 800),
            # 3a. cancelled -> canceled
            ("t-cancel", "T3", "已取消任务", "cancelled", "cancelled", 0, ts - 3000, ts - 700, ts - 700),
            # 3b. active status but cancelled lifecycle -> canceled
            ("t-cancel-life", "T3B", "生命周期取消任务", "active", "cancelled", 0, ts - 3000, ts - 650, None),
            # 4a. captured -> planned (queued=1)
            ("t-cap", "T4A", "刚登记任务", "active", "captured", 0, ts - 2500, ts - 600, None),
            # 4b. queued -> planned (queued=1)
            ("t-queued", "T4B", "排队任务", "active", "queued", 1, ts - 2400, ts - 550, None),
            # 4c. queued=1 with running lifecycle -> planned
            ("t-qflag", "T4C", "仅queued标志任务", "active", "running", 1, ts - 2300, ts - 500, None),
            # 5. waiting_decision -> needs_you
            ("t-wdec", "T5", "等拍板任务", "active", "waiting_decision", 0, ts - 2000, ts - 400, None),
            # 6. waiting_external -> waiting + state_note='等待外部回复'
            ("t-wext", "T6", "等外部任务", "active", "waiting_external", 0, ts - 1800, ts - 300, None),
            # 7a. running -> working
            ("t-run", "T7A", "进行中任务", "active", "running", 0, ts - 1500, ts - 200, None),
            # 7b. awaiting_review -> working
            ("t-rev", "T7B", "待验收任务", "active", "awaiting_review", 0, ts - 1400, ts - 150, None),
            # 7c. failed -> working
            ("t-fail", "T7C", "失败任务", "active", "failed", 0, ts - 1300, ts - 100, None),
            # 7d. empty lifecycle -> working
            ("t-empty", "T7D", "空态任务", "active", "", 0, ts - 1200, ts - 50, None),
        ]
        for tid, code, title, st, life, q, c_ms, u_ms, comp_ms in legacy_tasks:
            raw.execute(
                "INSERT INTO tasks(id, lead_name, code, title, status, lifecycle_state, queued, "
                "created_at_ms, updated_at_ms, completed_at_ms) "
                "VALUES (?, 'lead-v10', ?, ?, ?, ?, ?, ?, ?, ?)",
                (tid, code, title, st, life, q, c_ms, u_ms, comp_ms),
            )

        # Legacy decisions (must retain task_id='' with zero fuzzy guessing).
        raw.execute(
            "INSERT INTO decisions(id, lead_name, decision_id, title, status, since_ms, created_at_ms, updated_at_ms) "
            "VALUES ('dec-legacy-1', 'lead-v10', 'P1', '等拍板任务的方向选择', 'pending', ?, ?, ?)",
            (ts, ts, ts),
        )
        raw.execute(
            "INSERT INTO decisions(id, lead_name, decision_id, title, status, since_ms, created_at_ms, updated_at_ms) "
            "VALUES ('dec-legacy-2', 'lead-v10', 'P2', '是否全量发布', 'pending', ?, ?, ?)",
            (ts, ts, ts),
        )

        raw.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES "
            "('schema_version', '10', ?), ('min_reader_schema_version', '1', ?), ('rev', '5', ?)",
            (ts, ts, ts),
        )
        raw.execute("PRAGMA user_version=10")
    finally:
        raw.close()


class TestSchemaV11(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-v11-")
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_v10_to_v11_backup_all_7_mappings_and_legacy_decisions_untouched(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 12)
        self.assertEqual(MIN_READER_SCHEMA_VERSION, SCHEMA_VERSION)

        ts = 1_770_000_000_000
        db_path = self.home / DB_FILENAME
        _build_v10_db(db_path, ts=ts)

        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            self.assertEqual(
                conn.execute("SELECT value FROM meta_kv WHERE key = 'schema_version'").fetchone()["value"],
                str(SCHEMA_VERSION),
            )

            # 0600 hot backup `.bak-v10` must exist and remain at schema v10.
            bak = self.home / f"{DB_FILENAME}.bak-v10"
            self.assertTrue(bak.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)
            bak_conn = sqlite3.connect(str(bak))
            try:
                self.assertEqual(int(bak_conn.execute("PRAGMA user_version").fetchone()[0]), 10)
            finally:
                bak_conn.close()

            # Verify all v11/v12 columns and indexes exist, and legacy 4 columns are physically gone.
            task_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            self.assertTrue({"state", "state_note", "version", "archived_at_ms"}.issubset(task_cols))
            self.assertTrue({"status", "lifecycle_state", "queued", "sublines_json"}.isdisjoint(task_cols))
            dec_cols = {r[1] for r in conn.execute("PRAGMA table_info(decisions)").fetchall()}
            self.assertIn("task_id", dec_cols)
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
            self.assertTrue(
                {
                    "idx_tasks_lead_state",
                    "idx_decisions_task_status",
                    "idx_decisions_one_pending_per_task",
                }.issubset(indexes)
            )

            # Verify every single one of the 7 mapping categories migrated losslessly to pure 6-state.
            expected = {
                "t-arch": ("done", ts - 1000, ""),
                "t-deliv": ("done", None, ""),
                "t-done-raw": ("done", None, ""),
                "t-cancel": ("canceled", None, ""),
                "t-cancel-life": ("canceled", None, ""),
                "t-cap": ("planned", None, ""),
                "t-queued": ("planned", None, ""),
                "t-qflag": ("planned", None, ""),
                "t-wdec": ("needs_you", None, ""),
                "t-wext": ("waiting", None, "等待外部回复"),
                "t-run": ("working", None, ""),
                "t-rev": ("working", None, ""),
                "t-fail": ("working", None, ""),
                "t-empty": ("working", None, ""),
            }
            for tid, (st, arch_ms, note) in expected.items():
                t = get_task(conn, tid)
                assert t is not None, f"missing task {tid}"
                self.assertEqual(t["state"], st, f"tid={tid}")
                self.assertEqual(t["archived_at_ms"], arch_ms, f"tid={tid}")
                self.assertEqual(t["state_note"], note, f"tid={tid}")
                self.assertEqual(t["version"], 1, f"tid={tid}")

            # Verify legacy decisions retain task_id='' (zero fuzzy binding).
            dec_rows = conn.execute("SELECT id, task_id FROM decisions ORDER BY id").fetchall()
            self.assertEqual([(r["id"], r["task_id"]) for r in dec_rows], [("dec-legacy-1", ""), ("dec-legacy-2", "")])
        finally:
            conn.close()

    def test_unique_partial_index_one_pending_decision_per_task(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "alpha")
            ts = now_ms()
            # Multiple standalone global decisions (task_id='') are allowed (P8=A).
            conn.execute(
                "INSERT INTO decisions(id, lead_name, decision_id, title, status, task_id, since_ms, created_at_ms, updated_at_ms) "
                "VALUES ('d-g1', 'alpha', 'P1', '全局决策1', 'pending', '', ?, ?, ?)",
                (ts, ts, ts),
            )
            conn.execute(
                "INSERT INTO decisions(id, lead_name, decision_id, title, status, task_id, since_ms, created_at_ms, updated_at_ms) "
                "VALUES ('d-g2', 'alpha', 'P2', '全局决策2', 'pending', '', ?, ?, ?)",
                (ts, ts, ts),
            )

            # One pending decision bound to task_id='t-100' succeeds.
            conn.execute(
                "INSERT INTO decisions(id, lead_name, decision_id, title, status, task_id, since_ms, created_at_ms, updated_at_ms) "
                "VALUES ('d-t1', 'alpha', 'P3', '任务决策1', 'pending', 't-100', ?, ?, ?)",
                (ts, ts, ts),
            )
            # Second concurrent pending decision for the SAME task_id must be blocked by SQLite unique partial index.
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO decisions(id, lead_name, decision_id, title, status, task_id, since_ms, created_at_ms, updated_at_ms) "
                    "VALUES ('d-t2', 'alpha', 'P4', '任务决策2', 'pending', 't-100', ?, ?, ?)",
                    (ts, ts, ts),
                )

            # Once resolved, a new pending decision for the same task_id succeeds; multiple resolved rows are allowed.
            conn.execute("UPDATE decisions SET status = 'resolved' WHERE id = 'd-t1'")
            conn.execute(
                "INSERT INTO decisions(id, lead_name, decision_id, title, status, task_id, since_ms, created_at_ms, updated_at_ms) "
                "VALUES ('d-t3', 'alpha', 'P5', '任务决策3', 'pending', 't-100', ?, ?, ?)",
                (ts, ts, ts),
            )
            conn.execute("UPDATE decisions SET status = 'resolved' WHERE id = 'd-t3'")
            count = conn.execute("SELECT COUNT(*) FROM decisions WHERE task_id = 't-100' AND status = 'resolved'").fetchone()[0]
            self.assertEqual(count, 2)
        finally:
            conn.close()

    def test_idempotent_rerun_has_zero_side_effects(self) -> None:
        ts = 1_770_000_000_000
        db_path = self.home / DB_FILENAME
        _build_v10_db(db_path, ts=ts)

        conn = open_db(self.home)
        try:
            # Mutate a migrated task (custom state_note & bumped version).
            updated = update_task(conn, self.home, "t-wext", state="waiting", state_note="等待甲方确认接口")
            assert updated is not None
            self.assertEqual(updated["version"], 2)
            self.assertEqual(updated["state_note"], "等待甲方确认接口")

            # Direct re-run of apply_v11_migrations must be a complete no-op.
            res = apply_v11_migrations(conn)
            self.assertEqual(res["columns_added"], 0)
            self.assertEqual(res["tasks_backfilled"], 0)
            after = get_task(conn, "t-wext")
            assert after is not None
            self.assertEqual(after["version"], 2)
            self.assertEqual(after["state_note"], "等待甲方确认接口")
        finally:
            conn.close()

        # Rewinding user_version to 10 and reopening must also be idempotent with zero clobbering.
        raw = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            raw.execute("PRAGMA user_version=10")
        finally:
            raw.close()

        conn2 = open_db(self.home)
        try:
            self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            after2 = get_task(conn2, "t-wext")
            assert after2 is not None
            self.assertEqual(after2["state"], "waiting")
            self.assertEqual(after2["version"], 2)
            self.assertEqual(after2["state_note"], "等待甲方确认接口")
        finally:
            conn2.close()

    def test_fresh_v11_db_and_backward_reader_compat(self) -> None:
        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            self.assertFalse((self.home / f"{DB_FILENAME}.bak-v0").exists())
            task_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            self.assertTrue({"state", "state_note", "version", "archived_at_ms"}.issubset(task_cols))
            dec_cols = {r[1] for r in conn.execute("PRAGMA table_info(decisions)").fetchall()}
            self.assertIn("task_id", dec_cols)
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
            self.assertTrue(
                {
                    "idx_tasks_lead_state",
                    "idx_decisions_task_status",
                    "idx_decisions_one_pending_per_task",
                }.issubset(indexes)
            )
            upsert_instance(conn, self.home, "fresh")
            self.assertEqual(list_tasks(conn, "fresh"), [])
        finally:
            conn.close()

        # Zero backward-compat: older readers (v1, v10, v11) are rejected fail-closed.
        for old_ver in (1, 10, 11):
            with self.assertRaises(SchemaVersionError):
                open_db(self.home, kernel_schema_version=old_ver)


if __name__ == "__main__":
    unittest.main()
