"""Schema v11 lossless migration: 6-state tasks (`state`, `state_note`, `version`, `archived_at_ms`) and `decisions.task_id`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sqlite3
import time

__all__ = [
    "V11_COLUMN_EXTENSIONS",
    "V11_DDL_STATEMENTS",
    "V11_INDEX_STATEMENTS",
    "apply_v11_migrations",
]

V11_COLUMN_EXTENSIONS: tuple[tuple[str, str, str], ...] = (
    ("tasks", "state", "ALTER TABLE tasks ADD COLUMN state TEXT NOT NULL DEFAULT ''"),
    ("tasks", "state_note", "ALTER TABLE tasks ADD COLUMN state_note TEXT NOT NULL DEFAULT ''"),
    ("tasks", "version", "ALTER TABLE tasks ADD COLUMN version INTEGER NOT NULL DEFAULT 1"),
    ("tasks", "archived_at_ms", "ALTER TABLE tasks ADD COLUMN archived_at_ms INTEGER"),
    ("decisions", "task_id", "ALTER TABLE decisions ADD COLUMN task_id TEXT NOT NULL DEFAULT ''"),
)

V11_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_lead_state ON tasks(lead_name, state, updated_at_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_decisions_task_status ON decisions(task_id, status)",
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_decisions_one_pending_per_task "
        "ON decisions(task_id) WHERE status = 'pending' AND task_id != ''"
    ),
)

# Kept empty so legacy callers iterating DDL_STATEMENTS without ALTER TABLE stay safe;
# open_db() invokes apply_v11_migrations() for both fresh DB creation and v10->v11 upgrades.
V11_DDL_STATEMENTS: tuple[str, ...] = ()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _backfill_tasks_v11(conn: sqlite3.Connection, *, has_lifecycle: bool, ts: int) -> int:
    """Idempotently backfill `tasks.state`, `archived_at_ms`, `state_note`, and mirrors strictly `WHERE state = ''`."""
    if has_lifecycle:
        cur = conn.execute(
            """
            UPDATE tasks
            SET state = CASE
                    WHEN lifecycle_state = 'archived' THEN 'done'
                    WHEN status = 'done' OR lifecycle_state = 'delivered' THEN 'done'
                    WHEN status = 'cancelled' OR lifecycle_state IN ('cancelled', 'canceled') THEN 'canceled'
                    WHEN lifecycle_state IN ('captured', 'queued') THEN 'planned'
                    WHEN lifecycle_state = 'waiting_decision' THEN 'needs_you'
                    WHEN lifecycle_state = 'waiting_external' THEN 'waiting'
                    WHEN queued = 1 THEN 'planned'
                    ELSE 'working'
                END,
                archived_at_ms = CASE
                    WHEN lifecycle_state = 'archived'
                        THEN COALESCE(archived_at_ms, updated_at_ms, completed_at_ms, ?)
                    ELSE archived_at_ms
                END,
                state_note = CASE
                    WHEN lifecycle_state = 'waiting_external' AND COALESCE(state_note, '') = ''
                        THEN '等待外部回复'
                    ELSE COALESCE(state_note, '')
                END,
                status = CASE
                    WHEN status = 'done' OR lifecycle_state IN ('delivered', 'archived') THEN 'done'
                    WHEN status = 'cancelled' OR lifecycle_state IN ('cancelled', 'canceled') THEN 'cancelled'
                    ELSE 'active'
                END,
                queued = CASE
                    WHEN status = 'done' OR lifecycle_state IN ('delivered', 'archived') THEN 0
                    WHEN status = 'cancelled' OR lifecycle_state IN ('cancelled', 'canceled') THEN 0
                    WHEN lifecycle_state IN ('captured', 'queued') THEN 1
                    WHEN lifecycle_state IN ('waiting_decision', 'waiting_external') THEN 0
                    WHEN queued = 1 THEN 1
                    ELSE 0
                END,
                version = CASE WHEN version IS NULL OR version < 1 THEN 1 ELSE version END
            WHERE COALESCE(state, '') = ''
            """,
            (ts,),
        )
        return max(0, int(cur.rowcount or 0))

    cur = conn.execute(
        """
        UPDATE tasks
        SET state = CASE
                WHEN status = 'done' THEN 'done'
                WHEN status = 'cancelled' THEN 'canceled'
                WHEN queued = 1 THEN 'planned'
                ELSE 'working'
            END,
            status = CASE
                WHEN status = 'done' THEN 'done'
                WHEN status = 'cancelled' THEN 'cancelled'
                ELSE 'active'
            END,
            queued = CASE
                WHEN status IN ('done', 'cancelled') THEN 0
                WHEN queued = 1 THEN 1
                ELSE 0
            END,
            version = CASE WHEN version IS NULL OR version < 1 THEN 1 ELSE version END
        WHERE COALESCE(state, '') = ''
        """
    )
    return max(0, int(cur.rowcount or 0))


def apply_v11_migrations(conn: sqlite3.Connection, *, now_ms_val: int | None = None) -> dict[str, int]:
    """Idempotently add Schema v11 columns, partial unique indexes, and lossless task-state backfill.

    Legacy `decisions.task_id` rows intentionally remain `''` (standalone global decisions)
    and are never guessed or fuzzy-bound to tasks.
    """
    task_cols = _table_columns(conn, "tasks")
    decision_cols = _table_columns(conn, "decisions")
    col_map = {"tasks": task_cols, "decisions": decision_cols}

    columns_added = 0
    for tbl, col, alter_sql in V11_COLUMN_EXTENSIONS:
        existing = col_map.get(tbl)
        if existing and col not in existing:
            conn.execute(alter_sql)
            existing.add(col)
            columns_added += 1

    indexes_ensured = 0
    if task_cols and "state" in task_cols:
        conn.execute(V11_INDEX_STATEMENTS[0])
        indexes_ensured += 1
    if decision_cols and "task_id" in decision_cols:
        conn.execute(V11_INDEX_STATEMENTS[1])
        conn.execute(V11_INDEX_STATEMENTS[2])
        indexes_ensured += 2

    tasks_backfilled = 0
    if task_cols and "state" in task_cols and "status" in task_cols:
        ts = int(time.time() * 1000) if now_ms_val is None else int(now_ms_val)
        tasks_backfilled = _backfill_tasks_v11(
            conn,
            has_lifecycle=("lifecycle_state" in task_cols),
            ts=ts,
        )

    return {
        "columns_added": columns_added,
        "indexes_ensured": indexes_ensured,
        "tasks_backfilled": tasks_backfilled,
    }
