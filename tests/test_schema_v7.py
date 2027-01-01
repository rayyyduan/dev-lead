"""Schema v7 lossless idempotent migration, FTS5 triggers, and read-only precheck tests."""

from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path

from core.schema import (
    CORE_DDL_STATEMENTS,
    DDL_STATEMENTS,
    HARD_KERNEL_DDL_STATEMENTS,
    INSTANCE_RULES_DDL_STATEMENTS,
    MEMORY_DDL_STATEMENTS,
    MESSAGE_CENTER_DDL_STATEMENTS,
    MIN_READER_SCHEMA_VERSION,
    PLUGIN_DDL_STATEMENTS,
    SCHEMA_MIGRATIONS,
    SCHEMA_VERSION,
    SchemaVersionError,
    V7_CORE_DDL_STATEMENTS,
    V7_DDL_STATEMENTS,
    V7_FTS_DDL_STATEMENTS,
    _V4_COLUMN_EXTENSIONS,
    _V6_COLUMN_EXTENSIONS,
    open_db,
    tx,
)
from core.schema_extensions import (
    MESSAGE_CENTER_DDL_STATEMENTS as EXT_MC_DDL,
    V6_COLUMN_EXTENSIONS as EXT_V6_COLS,
    V7_DDL_STATEMENTS as EXT_V7_DDL,
    apply_v7_ddl,
)
from core.utils import DB_FILENAME, now_ms


def _build_legacy_db(db_path: Path, version: int) -> None:
    """Create a realistic Schema v5 or v6 SQLite database with seed rows."""
    raw = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        raw.execute("PRAGMA foreign_keys=ON")
        raw.execute("PRAGMA journal_mode=WAL")
        groups = [
            CORE_DDL_STATEMENTS,
            PLUGIN_DDL_STATEMENTS,
            INSTANCE_RULES_DDL_STATEMENTS,
            HARD_KERNEL_DDL_STATEMENTS,
            MEMORY_DDL_STATEMENTS,
        ]
        if version >= 6:
            groups.append(MESSAGE_CENTER_DDL_STATEMENTS)
        for stmts in groups:
            for stmt in stmts:
                raw.execute(stmt)
        for tbl, col, alter_sql in _V4_COLUMN_EXTENSIONS:
            cols = {r[1] for r in raw.execute(f"PRAGMA table_info({tbl})").fetchall()}
            if col not in cols:
                raw.execute(alter_sql)
        if version >= 6:
            for tbl, col, alter_sql in _V6_COLUMN_EXTENSIONS:
                cols = {r[1] for r in raw.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if col not in cols:
                    raw.execute(alter_sql)

        ts = now_ms()
        raw.execute(
            "INSERT INTO instances(name, role, scope, created_at_ms, updated_at_ms) "
            "VALUES ('lead-alpha', 'lead', 'core', ?, ?)",
            (ts, ts),
        )
        raw.execute(
            "INSERT INTO session_bindings(harness, session_id, lead_name, updated_at_ms) "
            "VALUES ('antigravity', 'sess-legacy-1', 'lead-alpha', ?)",
            (ts,),
        )
        raw.execute(
            "INSERT INTO memories(id, scope, project_id, lead_name, kind, title, content, source_ref, "
            "status, search_tokens, created_at_ms, updated_at_ms) "
            "VALUES ('mem-1', 'lead', 'proj-1', 'lead-alpha', 'lesson', 'keep-data', "
            "'must survive migration', 'task:T1', 'active', 'keep data', ?, ?)",
            (ts, ts),
        )
        if version >= 6:
            raw.execute(
                "INSERT INTO mc_channels(channel_id, plugin_id, account_ref, created_at_ms, updated_at_ms) "
                "VALUES ('ch-1', 'plugin.wecom', 'acct-1', ?, ?)",
                (ts, ts),
            )
        raw.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES "
            "('schema_version', ?, ?), ('min_reader_schema_version', '1', ?), ('rev', '3', ?)",
            (str(version), ts, ts, ts),
        )
        raw.execute(f"PRAGMA user_version={version}")
    finally:
        raw.close()


class TestSchemaV7(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-v7-")
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_constants_and_reexports(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 12)
        self.assertEqual(MIN_READER_SCHEMA_VERSION, SCHEMA_VERSION)
        self.assertIs(MESSAGE_CENTER_DDL_STATEMENTS, EXT_MC_DDL)
        self.assertIs(_V6_COLUMN_EXTENSIONS, EXT_V6_COLS)
        self.assertIs(V7_DDL_STATEMENTS, EXT_V7_DDL)
        self.assertIs(SCHEMA_MIGRATIONS[7], V7_DDL_STATEMENTS)
        for stmt in V7_DDL_STATEMENTS:
            self.assertIn(stmt, DDL_STATEMENTS)

    def test_fresh_db_initializes_v7_tables_indexes_and_fts_triggers(self) -> None:
        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            schema_ver = conn.execute("SELECT value FROM meta_kv WHERE key = 'schema_version'").fetchone()["value"]
            min_reader = conn.execute(
                "SELECT value FROM meta_kv WHERE key = 'min_reader_schema_version'"
            ).fetchone()["value"]
            self.assertEqual(schema_ver, str(SCHEMA_VERSION))
            self.assertEqual(min_reader, str(MIN_READER_SCHEMA_VERSION))

            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            for expected_table in (
                "memory_tombstones",
                "transcript_cursors",
                "transcript_messages",
                "transcript_messages_fts",
                "read_states",
            ):
                self.assertIn(expected_table, tables)

            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            for expected_idx in (
                "idx_memory_tombstones_hash",
                "idx_memory_tombstones_source",
                "idx_memory_tombstones_scope",
                "idx_transcript_messages_session_seq",
                "idx_transcript_messages_lead_time",
                "idx_read_states_scope_observed",
            ):
                self.assertIn(expected_idx, indexes)

            triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()}
            for expected_trg in (
                "trg_transcript_messages_ai",
                "trg_transcript_messages_ad",
                "trg_transcript_messages_au",
            ):
                self.assertIn(expected_trg, triggers)

            # Verify exact column sets for each v7 table.
            self.assertEqual(
                [r[1] for r in conn.execute("PRAGMA table_info(memory_tombstones)").fetchall()],
                [
                    "tombstone_id", "original_memory_id", "scope", "project_id", "lead_name",
                    "content_hash", "content_preview", "source_ref", "reason", "deleted_at_ms",
                ],
            )
            self.assertEqual(
                [r[1] for r in conn.execute("PRAGMA table_info(transcript_cursors)").fetchall()],
                ["harness", "session_id", "lead_name", "file_path", "byte_offset", "last_seq", "updated_at_ms"],
            )
            self.assertEqual(
                [r[1] for r in conn.execute("PRAGMA table_info(transcript_messages)").fetchall()],
                [
                    "id", "harness", "session_id", "lead_name", "seq", "role",
                    "created_at_ms", "body", "body_chars", "search_tokens",
                ],
            )
            self.assertEqual(
                [r[1] for r in conn.execute("PRAGMA table_info(read_states)").fetchall()],
                ["scope_key", "reader_id", "state_json", "revision", "observed_through_ms", "updated_at_ms"],
            )
        finally:
            conn.close()

    def test_v7_tables_read_write_constraints_and_fts5_sync(self) -> None:
        conn = open_db(self.home)
        try:
            ts = now_ms()
            with tx(conn):
                # 1. memory_tombstones
                conn.execute(
                    "INSERT INTO memory_tombstones(tombstone_id, original_memory_id, content_hash, "
                    "content_preview, source_ref, reason, deleted_at_ms) "
                    "VALUES ('tb-1', 'mem-9', 'sha256:abc', 'preview', 'task:T9', 'rejected', ?)",
                    (ts,),
                )
                # 2. transcript_cursors
                conn.execute(
                    "INSERT INTO transcript_cursors(harness, session_id, lead_name, file_path, "
                    "byte_offset, last_seq, updated_at_ms) "
                    "VALUES ('antigravity', 'sess-1', 'dev-lead-core', '/tmp/t.jsonl', 1024, 3, ?)",
                    (ts,),
                )
                # 3. transcript_messages (all 3 valid roles)
                conn.execute(
                    "INSERT INTO transcript_messages(harness, session_id, lead_name, seq, role, "
                    "created_at_ms, body, body_chars, search_tokens) "
                    "VALUES ('antigravity', 'sess-1', 'dev-lead-core', 1, 'user', ?, "
                    "'Check pricing-engine timeout', 28, 'pricing engine timeout')",
                    (ts,),
                )
                conn.execute(
                    "INSERT INTO transcript_messages(harness, session_id, lead_name, seq, role, "
                    "created_at_ms, body, body_chars, search_tokens) "
                    "VALUES ('antigravity', 'sess-1', 'dev-lead-core', 2, 'assistant', ?, "
                    "'Dispatched scout', 16, 'dispatched scout')",
                    (ts + 1,),
                )
                conn.execute(
                    "INSERT INTO transcript_messages(harness, session_id, lead_name, seq, role, "
                    "created_at_ms, body, body_chars, search_tokens) "
                    "VALUES ('antigravity', 'sess-1', 'dev-lead-core', 3, 'report', ?, "
                    "'Report summary ready', 20, 'report summary ready')",
                    (ts + 2,),
                )
                # 4. read_states
                conn.execute(
                    "INSERT INTO read_states(scope_key, reader_id, state_json, revision, "
                    "observed_through_ms, updated_at_ms) "
                    "VALUES ('lead:core:reports', 'panel-1', '{\"seen\":true}', 1, ?, ?)",
                    (ts + 100, ts),
                )
                conn.execute(
                    "INSERT INTO read_states(scope_key, reader_id, state_json, revision, "
                    "observed_through_ms, updated_at_ms) "
                    "VALUES ('lead:core:reports', 'wecom-1', '{}', 2, ?, ?)",
                    (ts + 500, ts),
                )

            tb = conn.execute(
                "SELECT scope, project_id, lead_name, content_hash FROM memory_tombstones WHERE tombstone_id = 'tb-1'"
            ).fetchone()
            self.assertEqual(tb["scope"], "global")
            self.assertEqual(tb["content_hash"], "sha256:abc")

            # CHECK constraint on transcript_messages.role
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO transcript_messages(harness, session_id, seq, role, created_at_ms, body) "
                    "VALUES ('antigravity', 'sess-1', 4, 'system', ?, 'invalid role')",
                    (ts,),
                )

            # UNIQUE(harness, session_id, seq)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO transcript_messages(harness, session_id, seq, role, created_at_ms, body) "
                    "VALUES ('antigravity', 'sess-1', 1, 'user', ?, 'duplicate seq')",
                    (ts,),
                )

            # FTS5 insert trigger sync
            hits = conn.execute(
                "SELECT m.id, m.seq, m.role FROM transcript_messages_fts f "
                "JOIN transcript_messages m ON m.id = f.rowid "
                "WHERE transcript_messages_fts MATCH 'pricing'"
            ).fetchall()
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["seq"], 1)

            # FTS5 update trigger sync
            with tx(conn):
                conn.execute(
                    "UPDATE transcript_messages SET search_tokens = 'billing engine retry' "
                    "WHERE harness = 'antigravity' AND session_id = 'sess-1' AND seq = 1"
                )
            old_hits = conn.execute(
                "SELECT rowid FROM transcript_messages_fts WHERE transcript_messages_fts MATCH 'pricing'"
            ).fetchall()
            new_hits = conn.execute(
                "SELECT rowid FROM transcript_messages_fts WHERE transcript_messages_fts MATCH 'billing'"
            ).fetchall()
            self.assertEqual(len(old_hits), 0)
            self.assertEqual(len(new_hits), 1)

            # FTS5 delete trigger sync
            with tx(conn):
                conn.execute(
                    "DELETE FROM transcript_messages WHERE harness = 'antigravity' AND session_id = 'sess-1' AND seq = 1"
                )
            after_del = conn.execute(
                "SELECT rowid FROM transcript_messages_fts WHERE transcript_messages_fts MATCH 'billing'"
            ).fetchall()
            self.assertEqual(len(after_del), 0)

            # read_states high-water mark query
            hwm = conn.execute(
                "SELECT MAX(observed_through_ms) AS max_obs FROM read_states WHERE scope_key = 'lead:core:reports'"
            ).fetchone()["max_obs"]
            self.assertEqual(hwm, ts + 500)
        finally:
            conn.close()

    def test_v5_to_v7_lossless_and_idempotent_migration(self) -> None:
        db_path = self.home / DB_FILENAME
        _build_legacy_db(db_path, version=5)

        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            bak = self.home / f"{DB_FILENAME}.bak-v5"
            self.assertTrue(bak.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)

            # Legacy v5 rows preserved
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM instances").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memories WHERE id = 'mem-1'").fetchone()[0], 1)
            sb = conn.execute(
                "SELECT lead_name, binding_kind FROM session_bindings WHERE session_id = 'sess-legacy-1'"
            ).fetchone()
            self.assertEqual(sb["lead_name"], "lead-alpha")
            self.assertEqual(sb["binding_kind"], "owner")

            # Both v6 and v7 tables exist
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            for name in ("mc_channels", "memory_tombstones", "transcript_cursors", "transcript_messages", "read_states"):
                self.assertIn(name, tables)
        finally:
            conn.close()

        # Reset user_version back to 5 and re-open -> must migrate idempotently without data loss.
        raw = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            raw.execute("PRAGMA user_version=5")
        finally:
            raw.close()

        conn2 = open_db(self.home)
        try:
            self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            self.assertEqual(conn2.execute("SELECT COUNT(*) FROM memories WHERE id = 'mem-1'").fetchone()[0], 1)
        finally:
            conn2.close()

    def test_v6_to_v7_lossless_and_idempotent_migration(self) -> None:
        db_path = self.home / DB_FILENAME
        _build_legacy_db(db_path, version=6)

        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            bak = self.home / f"{DB_FILENAME}.bak-v6"
            self.assertTrue(bak.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)

            # Legacy v6 rows preserved
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mc_channels WHERE channel_id = 'ch-1'").fetchone()[0], 1)

            ts = now_ms()
            with tx(conn):
                conn.execute(
                    "INSERT INTO memory_tombstones(tombstone_id, content_hash, deleted_at_ms) "
                    "VALUES ('tb-keep', 'hash-keep', ?)",
                    (ts,),
                )
                conn.execute(
                    "INSERT INTO read_states(scope_key, reader_id, revision, observed_through_ms, updated_at_ms) "
                    "VALUES ('scope:keep', 'reader-1', 3, ?, ?)",
                    (ts, ts),
                )
        finally:
            conn.close()

        # Reset user_version to 6 and re-open -> idempotent with zero loss of v6 or v7 rows.
        raw = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            raw.execute("PRAGMA user_version=6")
        finally:
            raw.close()

        conn2 = open_db(self.home)
        try:
            self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            self.assertEqual(conn2.execute("SELECT COUNT(*) FROM mc_channels WHERE channel_id = 'ch-1'").fetchone()[0], 1)
            self.assertEqual(
                conn2.execute("SELECT COUNT(*) FROM memory_tombstones WHERE tombstone_id = 'tb-keep'").fetchone()[0], 1
            )
            self.assertEqual(
                conn2.execute("SELECT revision FROM read_states WHERE scope_key = 'scope:keep'").fetchone()["revision"],
                3,
            )
        finally:
            conn2.close()

    def test_repeated_open_db_readonly_precheck_and_backward_compat(self) -> None:
        conn1 = open_db(self.home)
        try:
            ts = now_ms()
            with tx(conn1):
                conn1.execute(
                    "INSERT INTO read_states(scope_key, reader_id, revision, observed_through_ms, updated_at_ms) "
                    "VALUES ('scope:ro', 'r1', 1, ?, ?)",
                    (ts, ts),
                )
        finally:
            conn1.close()

        # Hold a write lock on conn_writer; open_db on an already-v7 DB must stay read-only and never block/fail.
        conn_writer = open_db(self.home)
        try:
            conn_writer.execute("BEGIN IMMEDIATE")
            conn_reader = open_db(self.home, busy_timeout_ms=100)
            try:
                self.assertEqual(int(conn_reader.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
                row = conn_reader.execute(
                    "SELECT revision FROM read_states WHERE scope_key = 'scope:ro' AND reader_id = 'r1'"
                ).fetchone()
                self.assertEqual(row["revision"], 1)
            finally:
                conn_reader.close()
            conn_writer.execute("ROLLBACK")
        finally:
            conn_writer.close()

        # Zero backward-compat: older v1 and v6 readers are rejected fail-closed.
        for old_ver in (1, 6):
            with self.assertRaises(SchemaVersionError):
                open_db(self.home, kernel_schema_version=old_ver)

    def test_fts5_missing_graceful_degradation(self) -> None:
        raw = sqlite3.connect(":memory:", isolation_level=None)
        try:
            raw.execute("BEGIN IMMEDIATE")
            fake_fts_missing = (
                "CREATE VIRTUAL TABLE IF NOT EXISTS transcript_messages_fts "
                "USING fts5_unavailable_sim(search_tokens)",
                *V7_FTS_DDL_STATEMENTS[1:],
            )
            fts_enabled = apply_v7_ddl(raw, fts_statements=fake_fts_missing)
            raw.execute("COMMIT")

            self.assertFalse(fts_enabled)
            tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            for expected in ("memory_tombstones", "transcript_cursors", "transcript_messages", "read_states"):
                self.assertIn(expected, tables)
            self.assertNotIn("transcript_messages_fts", tables)
            # No dangling triggers referencing missing FTS virtual table.
            triggers = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()}
            self.assertEqual(triggers, set())

            # Regular inserts into transcript_messages work cleanly without FTS5.
            raw.execute(
                "INSERT INTO transcript_messages(harness, session_id, seq, role, created_at_ms, body) "
                "VALUES ('codex', 's1', 1, 'user', 1000, 'works without fts5')"
            )
            self.assertEqual(raw.execute("SELECT COUNT(*) FROM transcript_messages").fetchone()[0], 1)

            # Non-FTS5 SQL errors still fail closed (not swallowed).
            with self.assertRaises(sqlite3.OperationalError):
                apply_v7_ddl(raw, fts_statements=("CREATE TABLE INVALID SYNTAX (",))
        finally:
            raw.close()


if __name__ == "__main__":
    unittest.main()
