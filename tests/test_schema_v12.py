"""Tests for Schema v12 physical table rebuild, zero-backward-compat reader guard, and legacy column purge."""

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

from core.errors import ERROR_INVALID_ARGS, KernelError  # noqa: E402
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
from core.schema_v12 import V12_LEGACY_TASK_COLUMNS, _V12_REQUIRED_TASK_COLUMNS, apply_v12_migrations  # noqa: E402
from core.store import (  # noqa: E402
    complete_task,
    create_task,
    get_active_task_by_ext_ref,
    get_decision,
    get_run,
    get_task,
    list_tasks,
    upsert_instance,
)
from core.utils import DB_FILENAME  # noqa: E402
from runtime.cli import build_parser  # noqa: E402
from runtime.message_center.comm_shortcuts import handle_comm_cli_entry  # noqa: E402


def _build_v11_db(db_path: Path, *, ts: int = 1_780_000_000_000) -> None:
    """Create a realistic Schema v11 DB with all 4 legacy columns, 6-state tasks, task_runs FK, and decisions."""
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
                state TEXT NOT NULL DEFAULT 'working',
                state_note TEXT NOT NULL DEFAULT '',
                version INTEGER NOT NULL DEFAULT 1,
                archived_at_ms INTEGER,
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
        raw.execute(
            "CREATE UNIQUE INDEX idx_tasks_active_ext_ref ON tasks(ext_ref) "
            "WHERE ext_ref IS NOT NULL AND status = 'active'"
        )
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
            "VALUES ('lead-v11', 'lead', 'core', ?, ?)",
            (ts, ts),
        )

        rows = [
            # (id, code, title, short_title, status, life, queued, state, note, ver, arch, ext_ref, sublines, comp)
            ("t-plan", "T1", "排期任务", "排期", "active", "queued", 1, "planned", "", 1, None, "github:org/repo#101", '["旧子线"]', None),
            ("t-work", "T2", "进行中任务", "进行中", "active", "running", 0, "working", "", 2, None, "github:org/repo#102", '["子线A"]', None),
            ("t-wait", "T3", "等待外部任务", "等外部", "active", "waiting_external", 0, "waiting", "等接口评审", 3, None, None, "[]", None),
            ("t-need", "T4", "待拍板任务", "待拍板", "active", "waiting_decision", 0, "needs_you", "", 2, None, "github:org/repo#104", "[]", None),
            ("t-done", "T5", "已交付任务", "已交付", "done", "delivered", 0, "done", "", 4, None, "github:org/repo#105", "[]", ts - 500),
            ("t-arch", "T6", "已归档任务", "已归档", "done", "archived", 0, "done", "", 5, ts - 100, "github:org/repo#106", "[]", ts - 200),
            ("t-canc", "T7", "已取消任务", "已取消", "cancelled", "cancelled", 0, "canceled", "需求变更", 2, None, "github:org/repo#107", "[]", ts - 300),
        ]
        for (
            tid, code, title, stitle, status, life, queued, state, note, ver, arch, ext_ref, sublines, comp
        ) in rows:
            raw.execute(
                """
                INSERT INTO tasks(
                    id, lead_name, code, title, short_title, status, lifecycle_state, queued,
                    state, state_note, version, archived_at_ms, task_type, verification_level,
                    agent_id, model_tier, summary_path, depends_on_json, sublines_json, ext_ref,
                    raw_text, started_at_ms, started_source, created_at_ms, updated_at_ms, completed_at_ms
                ) VALUES (?, 'lead-v11', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'code', 'UNVERIFIED',
                          'ag-1', 'pro', '', '["T0"]', ?, ?, 'raw-body', ?, 'manual', ?, ?, ?)
                """,
                (tid, code, title, stitle, status, life, queued, state, note, ver, arch, sublines, ext_ref, ts - 1000, ts - 2000, ts, comp),
            )

        # Child task_runs row referencing t-work (FK ON DELETE CASCADE — MUST survive table rebuild!).
        raw.execute(
            "INSERT INTO task_runs(run_id, task_id, lead_name, session_id, status, "
            "started_at_ms, last_seen_ms, last_activity_ms, last_progress_ms, created_at_ms, updated_at_ms) "
            "VALUES ('run-keep-1', 't-work', 'lead-v11', 'sess-1', 'running', ?, ?, ?, ?, ?, ?)",
            (ts - 1000, ts - 500, ts - 500, ts - 500, ts - 1000, ts),
        )
        # Bound pending decision on t-need (MUST survive table rebuild!).
        raw.execute(
            "INSERT INTO decisions(id, lead_name, decision_id, task_id, title, status, since_ms, created_at_ms, updated_at_ms) "
            "VALUES ('dec-keep-1', 'lead-v11', 'P1', 't-need', '是否直接切 v12', 'pending', ?, ?, ?)",
            (ts, ts, ts),
        )
        raw.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES "
            "('schema_version', '11', ?), ('min_reader_schema_version', '1', ?), ('rev', '9', ?)",
            (ts, ts, ts),
        )
        raw.execute("PRAGMA user_version=11")
    finally:
        raw.close()


class TestSchemaV12(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-v12-")
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_v11_to_v12_rebuild_backup_lossless_data_fk_preservation_and_active_ext_ref(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 12)
        self.assertEqual(MIN_READER_SCHEMA_VERSION, SCHEMA_VERSION)

        ts = 1_780_000_000_000
        db_path = self.home / DB_FILENAME
        _build_v11_db(db_path, ts=ts)

        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            self.assertEqual(int(conn.execute("PRAGMA foreign_keys").fetchone()[0]), 1)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(
                conn.execute("SELECT value FROM meta_kv WHERE key = 'schema_version'").fetchone()["value"],
                str(SCHEMA_VERSION),
            )
            self.assertEqual(
                conn.execute("SELECT value FROM meta_kv WHERE key = 'min_reader_schema_version'").fetchone()["value"],
                str(MIN_READER_SCHEMA_VERSION),
            )

            # 0600 `.bak-v11` hot backup preserved at v11 with all legacy columns intact
            bak = self.home / f"{DB_FILENAME}.bak-v11"
            self.assertTrue(bak.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)
            bak_conn = sqlite3.connect(str(bak))
            try:
                self.assertEqual(int(bak_conn.execute("PRAGMA user_version").fetchone()[0]), 11)
                bak_cols = {r[1] for r in bak_conn.execute("PRAGMA table_info(tasks)").fetchall()}
                self.assertTrue(set(V12_LEGACY_TASK_COLUMNS).issubset(bak_cols))
            finally:
                bak_conn.close()

            # Upgraded `tasks` table physically has ZERO legacy columns and includes all v12 columns
            v12_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            for legacy_col in V12_LEGACY_TASK_COLUMNS:
                self.assertNotIn(legacy_col, v12_cols, f"legacy column {legacy_col} still exists!")
            self.assertTrue(_V12_REQUIRED_TASK_COLUMNS.issubset(v12_cols))

            # All 7 tasks migrated 100% losslessly with exact state/note/version/archive/depends/ext_ref
            all_tasks = list_tasks(conn, "lead-v11")
            self.assertEqual(len(all_tasks), 7)
            expected = {
                "t-plan": ("planned", "", 1, None, "github:org/repo#101"),
                "t-work": ("working", "", 2, None, "github:org/repo#102"),
                "t-wait": ("waiting", "等接口评审", 3, None, ""),
                "t-need": ("needs_you", "", 2, None, "github:org/repo#104"),
                "t-done": ("done", "", 4, None, "github:org/repo#105"),
                "t-arch": ("done", "", 5, ts - 100, "github:org/repo#106"),
                "t-canc": ("canceled", "需求变更", 2, None, "github:org/repo#107"),
            }
            for tid, (st, note, ver, arch, ext_ref) in expected.items():
                row = get_task(conn, tid)
                assert row is not None, f"missing task {tid}"
                self.assertEqual(row["state"], st)
                self.assertEqual(row["state_note"], note)
                self.assertEqual(row["version"], ver)
                self.assertEqual(row["archived_at_ms"], arch)
                self.assertEqual(row["ext_ref"], ext_ref)
                self.assertEqual(row["depends_on"], ["T0"])
                self.assertEqual(row["raw_text"], "raw-body")
                for legacy_key in ("status", "lifecycle_state", "queued", "sublines"):
                    self.assertNotIn(legacy_key, row)

            # Child task_runs FK row & bound decision survived rebuild with zero cascade loss
            run_row = get_run(conn, "run-keep-1")
            assert run_row is not None
            self.assertEqual(run_row["task_id"], "t-work")
            dec_row = get_decision(conn, "dec-keep-1")
            assert dec_row is not None
            self.assertEqual(dec_row["task_id"], "t-need")

            # Partial unique index `idx_tasks_active_ext_ref` blocks duplicates on active states...
            for dup_ref in ("github:org/repo#101", "github:org/repo#102", "github:org/repo#104"):
                with self.assertRaises(sqlite3.IntegrityError):
                    create_task(conn, self.home, "lead-v11", "重复外链", ext_ref=dup_ref)

            # ...and allows immediate reuse of ext_ref belonging to `done` or `canceled` tasks!
            reused_done = create_task(conn, self.home, "lead-v11", "复开已完成单", ext_ref="github:org/repo#105")
            reused_canc = create_task(conn, self.home, "lead-v11", "复开已取消单", ext_ref="github:org/repo#107")
            self.assertEqual(get_active_task_by_ext_ref(conn, "github:org/repo#105")["id"], reused_done["id"])
            self.assertEqual(get_active_task_by_ext_ref(conn, "github:org/repo#107")["id"], reused_canc["id"])

            # Direct idempotent re-run of apply_v12_migrations is a clean no-op
            rerun = apply_v12_migrations(conn)
            self.assertEqual(rerun["rebuilt"], 0)
            self.assertEqual(rerun["rows_migrated"], 0)
        finally:
            conn.close()

        # Fail-closed reader guard: outdated readers (v1, v11) are rejected with SchemaVersionError
        for old_ver in (1, 11):
            with self.assertRaises(SchemaVersionError) as ctx:
                open_db(self.home, kernel_schema_version=old_ver)
            self.assertEqual(ctx.exception.db_version, SCHEMA_VERSION)
            self.assertEqual(ctx.exception.min_reader_version, MIN_READER_SCHEMA_VERSION)
            self.assertEqual(ctx.exception.kernel_version, old_ver)

        # Rewinding user_version to 11 and reopening is idempotent and preserves all rows
        raw = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            raw.execute("PRAGMA user_version=11")
        finally:
            raw.close()
        conn2 = open_db(self.home)
        try:
            self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            self.assertEqual(len(list_tasks(conn2, "lead-v11")), 9)
            self.assertIsNotNone(get_run(conn2, "run-keep-1"))
        finally:
            conn2.close()

    def test_fresh_v12_db_and_removed_legacy_cli_aliases_fail_cleanly(self) -> None:
        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            self.assertFalse((self.home / f"{DB_FILENAME}.bak-v0").exists())
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            self.assertTrue(set(V12_LEGACY_TASK_COLUMNS).isdisjoint(cols))
            upsert_instance(conn, self.home, "fresh")
            t = create_task(conn, self.home, "fresh", "纯 v12 任务", state="working")
            done = complete_task(conn, self.home, t["id"], state="done")
            assert done is not None
            self.assertEqual(done["state"], "done")
        finally:
            conn.close()

        # Removed CLI aliases fail at argparse (SystemExit 2) or INVALID_ARGS
        parser = build_parser()
        for bad_argv in (
            ["task", "create", "--lead", "fresh", "--title", "x", "--lifecycle-state", "running"],
            ["task", "create", "--lead", "fresh", "--title", "x", "--queued"],
            ["task", "create", "--lead", "fresh", "--title", "x", "--subline", "legacy"],
            ["task", "list", "--lead", "fresh", "--status", "active"],
            ["task", "complete", "--task-id", "t-1", "--status", "done"],
            ["comm", "send", "--to", "group_1", "hi"],
            ["comm", "history", "--chat", "group_1"],
        ):
            with self.assertRaises(SystemExit) as sysexit:
                parser.parse_args(bad_argv)
            self.assertEqual(sysexit.exception.code, 2, bad_argv)

        # `comm send --lead` fails with structured INVALID_ARGS
        with self.assertRaises(KernelError) as lead_ctx:
            handle_comm_cli_entry(self.home, parser.parse_args(["comm", "send", "--lead", "fresh", "hi"]))
        self.assertEqual(lead_ctx.exception.error_code, ERROR_INVALID_ARGS)


if __name__ == "__main__":
    unittest.main()
