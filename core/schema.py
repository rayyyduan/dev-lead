"""Layer 1 SQLite WAL Schema, connection lifecycle, transactions, and `.rev` signaling.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .utils import (
    DB_FILENAME,
    DEFAULT_HARNESS,
    KERNEL_VERSION,
    PENDING_ACK_TTL_MS,
    PROJECTION_MARKER,
    REV_FILENAME,
    ROLE_LEAD,
    ROLE_META,
    SCHEMA_VERSION,
    VALID_HARNESSES,
    VALID_ROLES,
    atomic_write_text,
    chmod_private,
    compute_snooze_until_ms,
    db_path_for,
    ext_refs_match,
    extract_ext_refs,
    format_decision_message,
    is_valid_conv_id,
    is_valid_instance_name,
    ms_to_iso,
    ms_to_local_minute,
    normalize_ext_ref,
    normalize_harness,
    normalize_role,
    now_ms,
    parse_timestamp_ms,
    resolve_home,
    rev_path_for,
)

__all__ = [
    "DB_FILENAME",
    "DDL_STATEMENTS",
    "DEFAULT_HARNESS",
    "KERNEL_VERSION",
    "PENDING_ACK_TTL_MS",
    "PROJECTION_MARKER",
    "REV_FILENAME",
    "ROLE_LEAD",
    "ROLE_META",
    "SCHEMA_VERSION",
    "VALID_HARNESSES",
    "VALID_ROLES",
    "atomic_write_text",
    "bump_rev",
    "chmod_private",
    "compute_snooze_until_ms",
    "db_path_for",
    "ext_refs_match",
    "extract_ext_refs",
    "format_decision_message",
    "is_valid_conv_id",
    "is_valid_instance_name",
    "ms_to_iso",
    "ms_to_local_minute",
    "normalize_ext_ref",
    "normalize_harness",
    "normalize_role",
    "now_ms",
    "open_db",
    "parse_timestamp_ms",
    "resolve_home",
    "rev_path_for",
    "tx",
]

DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS instances (
        name TEXT PRIMARY KEY,
        role TEXT NOT NULL DEFAULT 'lead' CHECK(role IN ('lead', 'meta')),
        scope TEXT NOT NULL DEFAULT '',
        repos_json TEXT NOT NULL DEFAULT '[]',
        keywords_json TEXT NOT NULL DEFAULT '[]',
        header TEXT NOT NULL DEFAULT '',
        workspace TEXT NOT NULL DEFAULT '',
        monitors_json TEXT NOT NULL DEFAULT '[]',
        key_decisions_json TEXT NOT NULL DEFAULT '[]',
        owner_session TEXT NOT NULL DEFAULT '',
        owner_harness TEXT NOT NULL DEFAULT 'antigravity',
        owner_cwd TEXT NOT NULL DEFAULT '',
        owner_updated_at_ms INTEGER NOT NULL DEFAULT 0,
        updated_at_text TEXT NOT NULL DEFAULT '',
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY,
        lead_name TEXT NOT NULL REFERENCES instances(name) ON DELETE CASCADE,
        code TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'done', 'cancelled')),
        ext_ref TEXT,
        agent_id TEXT NOT NULL DEFAULT '',
        model_tier TEXT NOT NULL DEFAULT '',
        summary_path TEXT NOT NULL DEFAULT '',
        depends_on_json TEXT NOT NULL DEFAULT '[]',
        sublines_json TEXT NOT NULL DEFAULT '[]',
        raw_text TEXT NOT NULL DEFAULT '',
        queued INTEGER NOT NULL DEFAULT 0,
        started_at_ms INTEGER,
        started_source TEXT NOT NULL DEFAULT 'unknown',
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        completed_at_ms INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tasks_lead_status ON tasks(lead_name, status)",
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_active_ext_ref "
        "ON tasks(ext_ref) WHERE status = 'active' AND ext_ref IS NOT NULL AND ext_ref != ''"
    ),
    """
    CREATE TABLE IF NOT EXISTS decisions (
        id TEXT PRIMARY KEY,
        lead_name TEXT NOT NULL REFERENCES instances(name) ON DELETE CASCADE,
        decision_id TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        body_lines_json TEXT NOT NULL DEFAULT '[]',
        issue_id TEXT NOT NULL DEFAULT '',
        issue_url TEXT NOT NULL DEFAULT '',
        options_json TEXT NOT NULL DEFAULT '[]',
        evidences_json TEXT NOT NULL DEFAULT '[]',
        raw_markdown TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'resolved', 'cancelled')),
        since_ms INTEGER NOT NULL,
        since_source TEXT NOT NULL DEFAULT 'explicit',
        snoozed_until_ms INTEGER,
        snooze_duration TEXT NOT NULL DEFAULT '',
        pending_ack_json TEXT,
        resolved_option TEXT NOT NULL DEFAULT '',
        resolved_note TEXT NOT NULL DEFAULT '',
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        resolved_at_ms INTEGER,
        UNIQUE(lead_name, decision_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_decisions_lead_status ON decisions(lead_name, status)",
    """
    CREATE TABLE IF NOT EXISTS inbox (
        id TEXT PRIMARY KEY,
        lead_name TEXT NOT NULL REFERENCES instances(name) ON DELETE CASCADE,
        source TEXT NOT NULL DEFAULT 'panel',
        sender TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        message TEXT NOT NULL,
        decision_id TEXT NOT NULL DEFAULT '',
        task_id TEXT NOT NULL DEFAULT '',
        ext_ref TEXT NOT NULL DEFAULT '',
        depends_on_json TEXT NOT NULL DEFAULT '[]',
        meta_json TEXT NOT NULL DEFAULT '{}',
        created_at_ms INTEGER NOT NULL,
        consumed_at_ms INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_inbox_lead_unread ON inbox(lead_name, consumed_at_ms, created_at_ms)",
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_name TEXT NOT NULL,
        ts_ms INTEGER NOT NULL,
        iso TEXT NOT NULL,
        event_type TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_lead_ts ON events(lead_name, ts_ms DESC, id DESC)",
    """
    CREATE TABLE IF NOT EXISTS session_bindings (
        harness TEXT NOT NULL DEFAULT 'antigravity',
        session_id TEXT NOT NULL,
        lead_name TEXT NOT NULL REFERENCES instances(name) ON DELETE CASCADE,
        renamed_for TEXT NOT NULL DEFAULT '',
        hook_state_json TEXT NOT NULL DEFAULT '{}',
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY (harness, session_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_session_bindings_session ON session_bindings(session_id)",
    """
    CREATE TABLE IF NOT EXISTS meta_kv (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
)


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Explicit write transaction using `BEGIN IMMEDIATE` (nested calls use SAVEPOINT)."""
    if conn.in_transaction:
        sp = f"sp_{uuid.uuid4().hex[:8]}"
        conn.execute(f"SAVEPOINT {sp}")
        try:
            yield conn
            conn.execute(f"RELEASE SAVEPOINT {sp}")
        except Exception:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            conn.execute(f"RELEASE SAVEPOINT {sp}")
            raise
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def open_db(home: str | Path, *, busy_timeout_ms: int = 5000) -> sqlite3.Connection:
    """Open `<home>/dev-lead.db` (0600, WAL, foreign_keys=ON, busy_timeout=5000, user_version=1)."""
    home_path = resolve_home(home)
    home_path.mkdir(parents=True, exist_ok=True)
    db_path = home_path / DB_FILENAME
    if not db_path.exists():
        try:
            fd = os.open(str(db_path), os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
        except OSError:
            pass
    chmod_private(db_path, 0o600)

    conn = sqlite3.connect(str(db_path), timeout=busy_timeout_ms / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")

    cur_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0] or "").lower()
    if cur_mode != "wal":
        for attempt in range(5):
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))

    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version < SCHEMA_VERSION:
        with tx(conn):
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version < SCHEMA_VERSION:
                for stmt in DDL_STATEMENTS:
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                ts = now_ms()
                conn.execute(
                    "INSERT OR IGNORE INTO meta_kv(key, value, updated_at_ms) VALUES ('schema_version', ?, ?)",
                    (str(SCHEMA_VERSION), ts),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO meta_kv(key, value, updated_at_ms) VALUES ('rev', '0', ?)",
                    (ts,),
                )

    chmod_private(db_path, 0o600)
    chmod_private(Path(f"{db_path}-wal"), 0o600)
    chmod_private(Path(f"{db_path}-shm"), 0o600)
    return conn


def bump_rev(conn: sqlite3.Connection, home: str | Path) -> int:
    """Atomically increment `meta_kv['rev']` and atomically write 0600 `<home>/.rev`."""
    ts = now_ms()
    rev_path = rev_path_for(home)
    with tx(conn):
        conn.execute(
            """
            INSERT INTO meta_kv(key, value, updated_at_ms) VALUES ('rev', '1', ?)
            ON CONFLICT(key) DO UPDATE SET
                value = CAST(CAST(value AS INTEGER) + 1 AS TEXT),
                updated_at_ms = excluded.updated_at_ms
            """,
            (ts,),
        )
        row = conn.execute("SELECT value FROM meta_kv WHERE key = 'rev'").fetchone()
        rev = int(row["value"]) if row else 1
        atomic_write_text(rev_path, f"{rev}\n", mode=0o600)
    return rev
