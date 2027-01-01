"""Schema v13 additive task-tree columns (`parent_id`, `sort_order`) and tree indexes.

Zero external dependencies — Python 3.12 standard library only.
Layer 1 (`core/`): strictly zero imports from `plugins`, `hooks`, or `runtime`.
"""

from __future__ import annotations

import sqlite3

from .schema_v12 import V12_TASK_INDEX_STATEMENTS

__all__ = [
    "V13_DDL_STATEMENTS",
    "V13_NEW_INDEX_STATEMENTS",
    "V13_TASKS_TABLE_DDL",
    "V13_TASK_INDEX_STATEMENTS",
    "apply_v13_migrations",
    "needs_v13_task_tree",
]

_V13_TASKS_COLUMNS_DDL = """(
    id TEXT PRIMARY KEY,
    lead_name TEXT NOT NULL REFERENCES instances(name) ON DELETE CASCADE,
    parent_id TEXT DEFAULT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    sort_order INTEGER NOT NULL DEFAULT 0,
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
    completed_at_ms INTEGER,
    CHECK(parent_id IS NULL OR parent_id != id)
)"""

V13_TASKS_TABLE_DDL = f"CREATE TABLE IF NOT EXISTS tasks {_V13_TASKS_COLUMNS_DDL}"

V13_NEW_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_parent_sort ON tasks(parent_id, sort_order, created_at_ms)",
    (
        "CREATE INDEX IF NOT EXISTS idx_tasks_root_lead "
        "ON tasks(lead_name, state, updated_at_ms DESC) WHERE parent_id IS NULL"
    ),
)

V13_TASK_INDEX_STATEMENTS: tuple[str, ...] = (
    *V12_TASK_INDEX_STATEMENTS,
    *V13_NEW_INDEX_STATEMENTS,
)

V13_DDL_STATEMENTS: tuple[str, ...] = ()

_V13_REQUIRED_COLUMNS: frozenset[str] = frozenset({"parent_id", "sort_order"})
_V13_REQUIRED_INDEXES: tuple[str, ...] = ("idx_tasks_parent_sort", "idx_tasks_root_lead")


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _existing_indexes(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    return {str(row[0]) for row in rows}


def needs_v13_task_tree(conn: sqlite3.Connection) -> bool:
    """Return True if `tasks` lacks v13 `parent_id`/`sort_order` columns or tree indexes."""
    if not _table_exists(conn, "tasks"):
        return False
    cols = _table_columns(conn, "tasks")
    if not _V13_REQUIRED_COLUMNS.issubset(cols):
        return True
    indexes = _existing_indexes(conn)
    return any(idx not in indexes for idx in _V13_REQUIRED_INDEXES)


def apply_v13_migrations(conn: sqlite3.Connection) -> dict[str, int]:
    """Idempotently add `parent_id`, `sort_order`, and tree indexes to `tasks` without losing rows."""
    if not _table_exists(conn, "tasks"):
        conn.execute(V13_TASKS_TABLE_DDL)
        for stmt in V13_TASK_INDEX_STATEMENTS:
            conn.execute(stmt)
        return {"columns_added": 2, "indexes_ensured": len(V13_TASK_INDEX_STATEMENTS)}

    cols = _table_columns(conn, "tasks")
    added = 0
    if "parent_id" not in cols:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN parent_id TEXT DEFAULT NULL REFERENCES tasks(id) ON DELETE RESTRICT"
        )
        added += 1
    if "sort_order" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
        added += 1
    for stmt in V13_NEW_INDEX_STATEMENTS:
        conn.execute(stmt)
    return {"columns_added": added, "indexes_ensured": len(V13_NEW_INDEX_STATEMENTS)}
