"""Layer 1 SQLite WAL Schema, sequential migrations, hot backup, and `.rev` signaling.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .utils import (
    DB_FILENAME, DEFAULT_HARNESS, KERNEL_VERSION, MIN_READER_SCHEMA_VERSION,
    PENDING_ACK_TTL_MS, PROJECTION_MARKER, REV_FILENAME, ROLE_LEAD, ROLE_META,
    SCHEMA_VERSION, VALID_HARNESSES, VALID_ROLES, atomic_write_text, chmod_private,
    compute_snooze_until_ms, db_path_for, ext_refs_match, extract_ext_refs,
    format_decision_message, is_valid_conv_id, is_valid_instance_name, ms_to_iso,
    ms_to_local_minute, normalize_ext_ref, normalize_harness, normalize_role,
    now_ms, parse_timestamp_ms, resolve_home, rev_path_for,
)

__all__ = [
    "CORE_DDL_STATEMENTS", "DB_FILENAME", "DDL_STATEMENTS", "DEFAULT_HARNESS",
    "KERNEL_VERSION", "INSTANCE_RULES_DDL_STATEMENTS", "MIN_READER_SCHEMA_VERSION", "PENDING_ACK_TTL_MS",
    "PLUGIN_DDL_STATEMENTS", "PROJECTION_MARKER", "REV_FILENAME", "ROLE_LEAD",
    "ROLE_META", "SCHEMA_MIGRATIONS", "SCHEMA_VERSION", "SchemaVersionError",
    "VALID_HARNESSES", "VALID_ROLES", "atomic_write_text", "bump_rev",
    "chmod_private", "compute_snooze_until_ms", "db_path_for", "ext_refs_match",
    "extract_ext_refs", "format_decision_message", "is_valid_conv_id",
    "is_valid_instance_name", "ms_to_iso", "ms_to_local_minute", "normalize_ext_ref",
    "normalize_harness", "normalize_role", "now_ms", "open_db", "parse_timestamp_ms",
    "resolve_home", "rev_path_for", "tx",
]


class SchemaVersionError(RuntimeError):
    """Raised (Fail-Closed) when the database requires a newer kernel schema version."""

    def __init__(self, message: str, *, db_version: int, kernel_version: int, min_reader_version: int) -> None:
        super().__init__(message)
        self.db_version = db_version
        self.kernel_version = kernel_version
        self.min_reader_version = min_reader_version


# Core 7 tables (Schema v1) — zero changes in v2 for clean bidirectional compatibility.
CORE_DDL_STATEMENTS: tuple[str, ...] = (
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

# Isolated 4 plugin tables (Schema v2) — zero DDL intrusion into core 7 tables.
PLUGIN_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS plugins (
        id TEXT PRIMARY KEY,
        version TEXT NOT NULL,
        source_layer TEXT NOT NULL CHECK(source_layer IN ('builtin', 'user', 'workspace')),
        root_path TEXT NOT NULL,
        manifest_json TEXT NOT NULL,
        config_json TEXT NOT NULL DEFAULT '{}',
        pre_tool_filter_json TEXT NOT NULL DEFAULT '{}',
        failure_policy TEXT NOT NULL DEFAULT 'fail_open' CHECK(failure_policy IN ('fail_open', 'fail_closed')),
        sha256 TEXT NOT NULL DEFAULT '',
        trusted_sha256 TEXT NOT NULL DEFAULT '',
        data_schema_version INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL CHECK(
            status IN ('enabled', 'enabled_degraded', 'disabled', 'incompatible', 'untrusted', 'tripped')
        ),
        permissions_approved_json TEXT NOT NULL DEFAULT '{}',
        diagnostics_json TEXT NOT NULL DEFAULT '[]',
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        trip_count INTEGER NOT NULL DEFAULT 0,
        tripped_until_ms INTEGER,
        last_error TEXT NOT NULL DEFAULT '',
        installed_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_plugins_status_layer ON plugins(status, source_layer)",
    """
    CREATE TABLE IF NOT EXISTS plugin_kv (
        plugin_id TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT '_global',
        key TEXT NOT NULL,
        value_json TEXT NOT NULL,
        schema_version INTEGER NOT NULL DEFAULT 1,
        updated_at_ms INTEGER NOT NULL,
        expires_at_ms INTEGER,
        PRIMARY KEY (plugin_id, scope, key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_plugin_kv_plugin ON plugin_kv(plugin_id, scope)",
    """
    CREATE TABLE IF NOT EXISTS plugin_ui_state (
        plugin_id TEXT NOT NULL,
        slot_id TEXT NOT NULL,
        card_id TEXT NOT NULL,
        schema_version INTEGER NOT NULL DEFAULT 1,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        fallback_text TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        severity TEXT NOT NULL DEFAULT 'info',
        updated_at_ms INTEGER NOT NULL,
        expires_at_ms INTEGER,
        PRIMARY KEY (plugin_id, slot_id, card_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_plugin_ui_slot ON plugin_ui_state(slot_id, expires_at_ms, updated_at_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS plugin_cursors (
        plugin_id TEXT NOT NULL,
        stream_name TEXT NOT NULL,
        cursor_value TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY (plugin_id, stream_name)
    )
    """,
)

# Schema v3: per-instance role/rules column (idempotent ALTER TABLE checked via PRAGMA table_info).
INSTANCE_RULES_DDL_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE instances ADD COLUMN rules_md TEXT NOT NULL DEFAULT ''",
)

SCHEMA_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: CORE_DDL_STATEMENTS,
    2: PLUGIN_DDL_STATEMENTS,
    3: INSTANCE_RULES_DDL_STATEMENTS,
}
DDL_STATEMENTS: tuple[str, ...] = CORE_DDL_STATEMENTS + PLUGIN_DDL_STATEMENTS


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


def _read_min_reader_schema_version(conn: sqlite3.Connection, default_version: int) -> int:
    try:
        row = conn.execute("SELECT value FROM meta_kv WHERE key = 'min_reader_schema_version'").fetchone()
    except sqlite3.OperationalError:
        return default_version
    if not row or row["value"] is None:
        return default_version
    try:
        return int(str(row["value"]).strip())
    except ValueError:
        return default_version


def _backup_db_before_migration(conn: sqlite3.Connection, db_path: Path, old_version: int) -> Path:
    """Create a WAL-consistent 0600 hot backup `dev-lead.db.bak-v<old>` using SQLite `conn.backup()`."""
    backup_path = db_path.parent / f"{db_path.name}.bak-v{old_version}"
    if backup_path.exists():
        chmod_private(backup_path, 0o600)
        return backup_path
    fd, tmp_name = tempfile.mkstemp(prefix=f".{backup_path.name}.", suffix=".tmp", dir=str(db_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    chmod_private(tmp_path, 0o600)
    bak_conn = sqlite3.connect(str(tmp_path), isolation_level=None)
    try:
        conn.backup(bak_conn)
    except Exception:
        bak_conn.close()
        tmp_path.unlink(missing_ok=True)
        raise
    bak_conn.close()
    chmod_private(tmp_path, 0o600)
    os.replace(tmp_path, backup_path)
    chmod_private(backup_path, 0o600)
    return backup_path


def _check_forward_schema_compat(conn: sqlite3.Connection, db_path: Path, db_ver: int, target_ver: int) -> None:
    min_reader = _read_min_reader_schema_version(conn, default_version=db_ver)
    if target_ver >= min_reader:
        return
    conn.close()
    backup_hint = db_path.parent / f"{db_path.name}.bak-v{target_ver}"
    rollback_note = (
        f"如需回滚，可将备份文件 {backup_hint} 覆盖还原为 {db_path}。"
        if backup_hint.exists()
        else f"如需回滚，请检查 {db_path.parent} 下的 {db_path.name}.bak-v* 备份文件。"
    )
    raise SchemaVersionError(
        f"数据库 Schema 版本为 v{db_ver}，最低兼容读取版本要求 v{min_reader}，"
        f"当前内核仅支持 v{target_ver}，已拒绝打开与写入以保护数据。请运行 ./update.sh 升级 dev-lead；{rollback_note}",
        db_version=db_ver,
        kernel_version=target_ver,
        min_reader_version=min_reader,
    )


def _table_has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(str(row[1]) == column for row in rows)


def _apply_migrations(conn: sqlite3.Connection, target_version: int) -> None:
    with tx(conn):
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version >= target_version:
            return
        for step_ver in range(version + 1, target_version + 1):
            stmts = SCHEMA_MIGRATIONS.get(step_ver)
            if stmts is None:
                raise SchemaVersionError(
                    f"缺少 Schema v{step_ver} 迁移定义，无法从 v{version} 升级到 v{target_version}",
                    db_version=version,
                    kernel_version=target_version,
                    min_reader_version=MIN_READER_SCHEMA_VERSION,
                )
            if step_ver == 3:
                if not _table_has_column(conn, "instances", "rules_md"):
                    for stmt in stmts:
                        conn.execute(stmt)
                continue
            for stmt in stmts:
                conn.execute(stmt)
        conn.execute(f"PRAGMA user_version={target_version}")
        ts = now_ms()
        conn.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES ('schema_version', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at_ms = excluded.updated_at_ms",
            (str(target_version), ts),
        )
        effective_min = max(
            _read_min_reader_schema_version(conn, default_version=MIN_READER_SCHEMA_VERSION),
            MIN_READER_SCHEMA_VERSION,
        )
        conn.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES ('min_reader_schema_version', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at_ms = excluded.updated_at_ms",
            (str(effective_min), ts),
        )
        conn.execute("INSERT OR IGNORE INTO meta_kv(key, value, updated_at_ms) VALUES ('rev', '0', ?)", (ts,))


def open_db(home: str | Path, *, busy_timeout_ms: int = 5000, kernel_schema_version: int | None = None) -> sqlite3.Connection:
    """Open `<home>/dev-lead.db` (0600, WAL, FK=ON, sequential v3 migrations, bidirectional guard)."""
    home_path = resolve_home(home)
    home_path.mkdir(parents=True, exist_ok=True)
    db_path = home_path / DB_FILENAME
    existed_nonempty = db_path.exists() and db_path.stat().st_size > 0
    if not db_path.exists():
        try:
            os.close(os.open(str(db_path), os.O_CREAT | os.O_RDWR, 0o600))
        except OSError:
            pass
    chmod_private(db_path, 0o600)

    conn = sqlite3.connect(str(db_path), timeout=busy_timeout_ms / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")

    if str(conn.execute("PRAGMA journal_mode").fetchone()[0] or "").lower() != "wal":
        for attempt in range(5):
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                if attempt == 4:
                    conn.close()
                    raise
                time.sleep(0.05 * (attempt + 1))

    target_version = SCHEMA_VERSION if kernel_schema_version is None else int(kernel_schema_version)
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version > target_version:
        _check_forward_schema_compat(conn, db_path, version, target_version)
    elif version < target_version:
        if version > 0 and existed_nonempty:
            _backup_db_before_migration(conn, db_path, version)
        _apply_migrations(conn, target_version)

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
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES ('rev', '1', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT), "
            "updated_at_ms = excluded.updated_at_ms",
            (ts,),
        )
        row = conn.execute("SELECT value FROM meta_kv WHERE key = 'rev'").fetchone()
        rev = int(row["value"]) if row else 1
        atomic_write_text(rev_path, f"{rev}\n", mode=0o600)
    return rev
