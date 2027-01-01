"""Schema v12 physical rebuild of `tasks` (purging legacy status/lifecycle/queued/sublines columns).

Zero external dependencies — Python 3.12 standard library only.
Layer 1 (`core/`): strictly zero imports from `plugins`, `hooks`, or `runtime`.
"""

from __future__ import annotations

import sqlite3
import time

__all__ = [
    "V12_DDL_STATEMENTS",
    "V12_LEGACY_TASK_COLUMNS",
    "V12_TASKS_TABLE_DDL",
    "V12_TASK_INDEX_STATEMENTS",
    "apply_v12_migrations",
    "needs_v12_tasks_rebuild",
]

V12_LEGACY_TASK_COLUMNS: tuple[str, ...] = ("status", "lifecycle_state", "queued", "sublines_json")

_V12_TASKS_COLUMNS_DDL = """(
    id TEXT PRIMARY KEY,
    lead_name TEXT NOT NULL REFERENCES instances(name) ON DELETE CASCADE,
    code TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    short_title TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'working'
        CHECK(state IN ('planned', 'working', 'waiting', 'needs_you', 'done', 'canceled')),
    state_note TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    archived_at_ms INTEGER,
    task_type TEXT NOT NULL DEFAULT 'general',
    verification_level TEXT NOT NULL DEFAULT 'UNVERIFIED',
    current_run_id TEXT NOT NULL DEFAULT '',
    revision TEXT NOT NULL DEFAULT '',
    ext_ref TEXT,
    agent_id TEXT NOT NULL DEFAULT '',
    model_tier TEXT NOT NULL DEFAULT '',
    summary_path TEXT NOT NULL DEFAULT '',
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    raw_text TEXT NOT NULL DEFAULT '',
    started_at_ms INTEGER,
    started_source TEXT NOT NULL DEFAULT 'unknown',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    completed_at_ms INTEGER
)"""

V12_TASKS_TABLE_DDL = f"CREATE TABLE IF NOT EXISTS tasks {_V12_TASKS_COLUMNS_DDL}"

V12_TASK_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_lead_state ON tasks(lead_name, state, updated_at_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_lead_state_created ON tasks(lead_name, state, created_at_ms ASC, id ASC)",
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_active_ext_ref "
        "ON tasks(ext_ref) WHERE ext_ref IS NOT NULL AND ext_ref != '' AND state NOT IN ('done', 'canceled')"
    ),
)

V12_DDL_STATEMENTS: tuple[str, ...] = ()

_V12_REQUIRED_TASK_COLUMNS: frozenset[str] = frozenset({
    "id", "lead_name", "code", "title", "short_title", "state", "state_note", "version",
    "archived_at_ms", "task_type", "verification_level", "current_run_id", "revision",
    "ext_ref", "agent_id", "model_tier", "summary_path", "depends_on_json", "raw_text",
    "started_at_ms", "started_source", "created_at_ms", "updated_at_ms", "completed_at_ms",
})


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _index_sql(conn: sqlite3.Connection, index_name: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
        (index_name,),
    ).fetchone()
    return str(row[0] or "") if row is not None else ""


def needs_v12_tasks_rebuild(conn: sqlite3.Connection) -> bool:
    """Return True if `tasks` still carries legacy columns, lacks v12 columns, or has a stale ext_ref index."""
    if not _table_exists(conn, "tasks"):
        return False
    cols = _table_columns(conn, "tasks")
    if any(col in cols for col in V12_LEGACY_TASK_COLUMNS):
        return True
    if not _V12_REQUIRED_TASK_COLUMNS.issubset(cols):
        return True
    idx_sql = _index_sql(conn, "idx_tasks_active_ext_ref")
    if not idx_sql or "status" in idx_sql or "state NOT IN ('done', 'canceled')" not in idx_sql:
        return True
    return False


def _build_state_expr(cols: set[str]) -> str:
    branches: list[str] = []
    if "state" in cols:
        branches.append(
            "WHEN LOWER(TRIM(COALESCE(state, ''))) IN ('planned', 'working', 'waiting', 'needs_you', 'done', 'canceled') "
            "THEN LOWER(TRIM(state))"
        )
        branches.append("WHEN LOWER(TRIM(COALESCE(state, ''))) = 'cancelled' THEN 'canceled'")
    if "lifecycle_state" in cols:
        branches.append("WHEN lifecycle_state IN ('delivered', 'archived') THEN 'done'")
        branches.append("WHEN lifecycle_state IN ('cancelled', 'canceled') THEN 'canceled'")
        branches.append("WHEN lifecycle_state IN ('captured', 'queued') THEN 'planned'")
        branches.append("WHEN lifecycle_state = 'waiting_decision' THEN 'needs_you'")
        branches.append("WHEN lifecycle_state = 'waiting_external' THEN 'waiting'")
    if "status" in cols:
        branches.append("WHEN status = 'done' THEN 'done'")
        branches.append("WHEN status IN ('cancelled', 'canceled') THEN 'canceled'")
    if "queued" in cols:
        branches.append("WHEN queued = 1 THEN 'planned'")
    return f"CASE {' '.join(branches)} ELSE 'working' END"


def _rebuild_tasks_table_in_tx(conn: sqlite3.Connection, cols: set[str], ts: int) -> dict[str, int]:
    before_count = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
    state_expr = _build_state_expr(cols)

    def _col(name: str, default_sql: str) -> str:
        return f"COALESCE({name}, {default_sql})" if name in cols else default_sql

    archived_expr = (
        f"CASE WHEN ({state_expr}) = 'done' THEN "
        + (
            f"CASE WHEN lifecycle_state = 'archived' THEN COALESCE(archived_at_ms, updated_at_ms, completed_at_ms, {ts}) "
            f"ELSE archived_at_ms END"
            if ("lifecycle_state" in cols and "archived_at_ms" in cols)
            else ("archived_at_ms" if "archived_at_ms" in cols else "NULL")
        )
        + " ELSE NULL END"
    )
    note_expr = (
        "CASE WHEN lifecycle_state = 'waiting_external' AND COALESCE(state_note, '') = '' "
        "THEN '等待外部回复' ELSE COALESCE(state_note, '') END"
        if ("lifecycle_state" in cols and "state_note" in cols)
        else _col("state_note", "''")
    )
    ver_expr = "CASE WHEN version IS NULL OR version < 1 THEN 1 ELSE version END" if "version" in cols else "1"
    ext_ref_expr = "NULLIF(TRIM(COALESCE(ext_ref, '')), '')" if "ext_ref" in cols else "NULL"

    conn.execute("DROP TABLE IF EXISTS tasks_v12_new")
    conn.execute(f"CREATE TABLE tasks_v12_new {_V12_TASKS_COLUMNS_DDL}")
    conn.execute(
        f"""
        INSERT INTO tasks_v12_new (
            rowid, id, lead_name, code, title, short_title, state, state_note, version,
            archived_at_ms, task_type, verification_level, current_run_id, revision,
            ext_ref, agent_id, model_tier, summary_path, depends_on_json, raw_text,
            started_at_ms, started_source, created_at_ms, updated_at_ms, completed_at_ms
        )
        SELECT
            rowid,
            id,
            lead_name,
            {_col("code", "''")},
            title,
            {_col("short_title", "''")},
            {state_expr},
            {note_expr},
            {ver_expr},
            {archived_expr},
            {_col("task_type", "'general'")},
            {_col("verification_level", "'UNVERIFIED'")},
            {_col("current_run_id", "''")},
            {_col("revision", "''")},
            {ext_ref_expr},
            {_col("agent_id", "''")},
            {_col("model_tier", "''")},
            {_col("summary_path", "''")},
            {_col("depends_on_json", "'[]'")},
            {_col("raw_text", "''")},
            {"started_at_ms" if "started_at_ms" in cols else "NULL"},
            {_col("started_source", "'unknown'")},
            created_at_ms,
            updated_at_ms,
            {"completed_at_ms" if "completed_at_ms" in cols else "NULL"}
        FROM tasks
        """
    )

    after_count = int(conn.execute("SELECT COUNT(*) FROM tasks_v12_new").fetchone()[0])
    if after_count != before_count:
        raise RuntimeError(f"Schema v12 tasks rebuild row count mismatch: before={before_count}, after={after_count}")

    conn.execute("DROP TABLE tasks")
    conn.execute("ALTER TABLE tasks_v12_new RENAME TO tasks")
    for stmt in V12_TASK_INDEX_STATEMENTS:
        conn.execute(stmt)

    for tbl in ("tasks", "task_runs"):
        if _table_exists(conn, tbl):
            fk_issues = conn.execute(f"PRAGMA foreign_key_check({tbl})").fetchall()
            if fk_issues:
                raise RuntimeError(f"Schema v12 foreign key check failed on {tbl}: {fk_issues[:3]}")

    return {"rebuilt": 1, "rows_migrated": after_count, "indexes_ensured": len(V12_TASK_INDEX_STATEMENTS)}


def apply_v12_migrations(conn: sqlite3.Connection, *, now_ms_val: int | None = None) -> dict[str, int]:
    """Idempotently rebuild `tasks` without legacy columns while preserving 100% of rows and child `task_runs`."""
    if not _table_exists(conn, "tasks"):
        conn.execute(V12_TASKS_TABLE_DDL)
        for stmt in V12_TASK_INDEX_STATEMENTS:
            conn.execute(stmt)
        return {"rebuilt": 0, "rows_migrated": 0, "indexes_ensured": len(V12_TASK_INDEX_STATEMENTS)}

    if not needs_v12_tasks_rebuild(conn):
        conn.execute("DROP INDEX IF EXISTS idx_tasks_lead_status")
        conn.execute("DROP INDEX IF EXISTS idx_tasks_lead_status_created")
        for stmt in V12_TASK_INDEX_STATEMENTS:
            conn.execute(stmt)
        return {"rebuilt": 0, "rows_migrated": 0, "indexes_ensured": len(V12_TASK_INDEX_STATEMENTS)}

    cols = _table_columns(conn, "tasks")
    ts = int(time.time() * 1000) if now_ms_val is None else int(now_ms_val)
    if conn.in_transaction:
        return _rebuild_tasks_table_in_tx(conn, cols, ts)

    prev_fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    if prev_fk:
        conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = _rebuild_tasks_table_in_tx(conn, cols, ts)
            conn.execute("COMMIT")
            return result
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        if prev_fk:
            conn.execute("PRAGMA foreign_keys=ON")
