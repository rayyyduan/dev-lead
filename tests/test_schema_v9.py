"""Tests for SQLite Schema v8 -> v9 migration, idempotency, backfill, composite mc_owners, and monotonic mc_short_ids."""

from __future__ import annotations

import json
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

from core.schema import (
    CORE_DDL_STATEMENTS,
    HARD_KERNEL_DDL_STATEMENTS,
    INSTANCE_RULES_DDL_STATEMENTS,
    MEMORY_DDL_STATEMENTS,
    MESSAGE_CENTER_DDL_STATEMENTS,
    MIN_READER_SCHEMA_VERSION,
    PLUGIN_DDL_STATEMENTS,
    SCHEMA_VERSION,
    open_db,
)
from core.schema_extensions import V6_COLUMN_EXTENSIONS, V8_COLUMN_EXTENSIONS, apply_v7_ddl
from core.utils import DB_FILENAME, now_ms
from runtime.message_center.directory_store import (
    allocate_short_id,
    backfill_chats_from_channel_config,
    get_chat_record,
    is_channel_owner,
    list_chats,
    list_owners,
    lookup_short_id,
    remove_owner,
    resolve_short_id,
    upsert_chat,
    upsert_owner,
)


def _build_v8_db(db_path: Path) -> None:
    """Create a realistic Schema v8 SQLite database with legacy channel conversation config."""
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
        for _tbl, _col, alter_sql in V6_COLUMN_EXTENSIONS:
            try:
                raw.execute(alter_sql)
            except sqlite3.OperationalError:
                pass
        apply_v7_ddl(raw)
        for _tbl, _col, alter_sql in V8_COLUMN_EXTENSIONS:
            try:
                raw.execute(alter_sql)
            except sqlite3.OperationalError:
                pass

        ts = now_ms()
        raw.execute(
            "INSERT INTO instances(name, role, created_at_ms, updated_at_ms) VALUES ('lead-v8', 'lead', ?, ?)",
            (ts, ts),
        )
        legacy_cfg = json.dumps(
            {
                "conversations": {
                    "wr_ops_01": {"label": "研发值班群", "notes": "仅处理 P0/P1 故障"},
                    "wr_chat_02": {"label": "每日站会群"},
                }
            },
            ensure_ascii=False,
        )
        raw.execute(
            "INSERT INTO mc_channels(channel_id, plugin_id, account_ref, enabled, config_json, revision, created_at_ms, updated_at_ms) "
            "VALUES ('ch-main', 'builtin.wecom-notifier', 'bot-1', 1, ?, 1, ?, ?)",
            (legacy_cfg, ts, ts),
        )
        raw.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES "
            "('schema_version', '8', ?), ('min_reader_schema_version', '1', ?), ('rev', '1', ?)",
            (ts, ts, ts),
        )
        raw.execute("PRAGMA user_version=8")
    finally:
        raw.close()


class TestSchemaV9(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-v9-")
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_v8_to_v9_lossless_migration_idempotency_and_backfill(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 9)
        self.assertEqual(MIN_READER_SCHEMA_VERSION, 1)

        db_path = self.home / DB_FILENAME
        _build_v8_db(db_path)

        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            schema_ver = conn.execute("SELECT value FROM meta_kv WHERE key = 'schema_version'").fetchone()["value"]
            self.assertEqual(schema_ver, str(SCHEMA_VERSION))

            bak = self.home / f"{DB_FILENAME}.bak-v8"
            self.assertTrue(bak.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)

            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            self.assertTrue({"mc_owners", "mc_chats", "mc_users", "mc_short_ids"}.issubset(tables))

            # Verify columns of all 4 tables (mc_users must NOT have avatar)
            user_cols = {r[1] for r in conn.execute("PRAGMA table_info(mc_users)").fetchall()}
            self.assertEqual(user_cols, {"channel_id", "sender_id", "name", "fetched_at_ms", "updated_at_ms"})
            self.assertNotIn("avatar", user_cols)

            chat_cols = {r[1] for r in conn.execute("PRAGMA table_info(mc_chats)").fetchall()}
            self.assertEqual(
                chat_cols,
                {"channel_id", "chat_id", "name", "member_count", "manual_label", "manual_notes", "fetched_at_ms", "updated_at_ms"},
            )

            # Automatic backfill from legacy mc_channels.config_json['conversations']
            ops = get_chat_record(conn, "ch-main", "wr_ops_01")
            assert ops is not None
            self.assertEqual(ops["manual_label"], "研发值班群")
            self.assertEqual(ops["manual_notes"], "仅处理 P0/P1 故障")
            self.assertEqual(ops["fetched_at_ms"], 0)

            # Simulate remote cache refresh -> must preserve manual_label/manual_notes
            upsert_chat(conn, "ch-main", "wr_ops_01", name="企微值班大群", member_count=42, fetched_at_ms=1000)
            ops2 = get_chat_record(conn, "ch-main", "wr_ops_01")
            assert ops2 is not None
            self.assertEqual(ops2["name"], "企微值班大群")
            self.assertEqual(ops2["member_count"], 42)
            self.assertEqual(ops2["manual_label"], "研发值班群")
            self.assertEqual(ops2["manual_notes"], "仅处理 P0/P1 故障")

            # Re-running backfill is idempotent and does not clobber cached remote name
            self.assertEqual(backfill_chats_from_channel_config(conn), 0)
            self.assertEqual(len(list_chats(conn, channel_id="ch-main")), 2)
        finally:
            conn.close()

        # Reset user_version back to 8 -> must re-migrate idempotently without losing v8 or v9 rows
        raw = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            raw.execute("PRAGMA user_version=8")
        finally:
            raw.close()

        conn2 = open_db(self.home)
        try:
            self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            ops_after = get_chat_record(conn2, "ch-main", "wr_ops_01")
            assert ops_after is not None
            self.assertEqual(ops_after["name"], "企微值班大群")
            self.assertEqual(ops_after["manual_label"], "研发值班群")
        finally:
            conn2.close()

        # Backward reader compatibility (MIN_READER_SCHEMA_VERSION == 1)
        for old_ver in (1, 8):
            c_old = open_db(self.home, kernel_schema_version=old_ver)
            try:
                self.assertEqual(int(c_old.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            finally:
                c_old.close()

    def test_mc_owners_composite_primary_key_prevents_cross_channel_collision(self) -> None:
        conn = open_db(self.home)
        try:
            # Fail-Closed when unregistered
            self.assertFalse(is_channel_owner(conn, "ch-a", "alice"))
            self.assertFalse(is_channel_owner(conn, "", "alice"))
            self.assertFalse(is_channel_owner(conn, "ch-a", ""))

            o1 = upsert_owner(conn, "ch-a", "alice", display_name="Alice A", note="primary")
            self.assertEqual(o1["channel_id"], "ch-a")
            self.assertTrue(is_channel_owner(conn, "ch-a", "alice"))
            # Same sender_id on another channel is NOT owner!
            self.assertFalse(is_channel_owner(conn, "ch-b", "alice"))

            upsert_owner(conn, "ch-b", "alice", display_name="Alice B")
            self.assertTrue(is_channel_owner(conn, "ch-b", "alice"))
            self.assertEqual(len(list_owners(conn)), 2)
            self.assertEqual(len(list_owners(conn, channel_id="ch-a")), 1)

            self.assertTrue(remove_owner(conn, "ch-a", "alice"))
            self.assertFalse(is_channel_owner(conn, "ch-a", "alice"))
            self.assertTrue(is_channel_owner(conn, "ch-b", "alice"))
        finally:
            conn.close()

    def test_mc_short_ids_persistent_monotonic_non_reusable(self) -> None:
        conn = open_db(self.home)
        try:
            c1 = allocate_short_id(conn, "chat", "ch-a", "wr_1")
            c1_again = allocate_short_id(conn, "chat", "ch-a", "wr_1")
            c2 = allocate_short_id(conn, "chat", "ch-b", "wr_1")  # Same chat_id on different channel -> distinct c2!
            u1 = allocate_short_id(conn, "user", "ch-a", "alice")
            r1 = allocate_short_id(conn, "req", "ch-a", "req-aaa")
            r1_norm = allocate_short_id(conn, "req", "", "req-aaa")

            self.assertEqual(c1, "c1")
            self.assertEqual(c1_again, "c1")
            self.assertEqual(c2, "c2")
            self.assertEqual(u1, "u1")
            self.assertEqual(r1, "r1")
            self.assertEqual(r1_norm, "r1")

            self.assertEqual(resolve_short_id(conn, "C1"), ("chat", "ch-a", "wr_1"))
            self.assertEqual(resolve_short_id(conn, "c2"), ("chat", "ch-b", "wr_1"))
            self.assertEqual(resolve_short_id(conn, "u1"), ("user", "ch-a", "alice"))
            self.assertEqual(resolve_short_id(conn, "r1"), ("req", "", "req-aaa"))
            self.assertIsNone(resolve_short_id(conn, "c999"))
            self.assertEqual(lookup_short_id(conn, "chat", "ch-a", "wr_1"), "c1")

            with self.assertRaises(ValueError):
                allocate_short_id(conn, "invalid", "ch-a", "x")
        finally:
            conn.close()

        # Reopen DB -> sequence continues monotonically without reuse
        conn2 = open_db(self.home)
        try:
            self.assertEqual(allocate_short_id(conn2, "chat", "ch-a", "wr_2"), "c3")
            self.assertEqual(allocate_short_id(conn2, "user", "ch-a", "bob"), "u2")
            self.assertEqual(allocate_short_id(conn2, "req", "", "req-bbb"), "r2")
        finally:
            conn2.close()


if __name__ == "__main__":
    unittest.main()
