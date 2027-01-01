"""Schema v6 (Message Center), v7 (Memory Guard, Transcript Recall, Read States), v8 (Task Short Titles), and v9 (Channel Directory & Short IDs) DDL extensions.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import sqlite3
import time

from .schema_v11 import V11_COLUMN_EXTENSIONS, V11_DDL_STATEMENTS, V11_INDEX_STATEMENTS, apply_v11_migrations

__all__ = [
    "MESSAGE_CENTER_DDL_STATEMENTS",
    "V6_COLUMN_EXTENSIONS",
    "V7_CORE_DDL_STATEMENTS",
    "V7_DDL_STATEMENTS",
    "V7_FTS_DDL_STATEMENTS",
    "V8_COLUMN_EXTENSIONS",
    "V8_DDL_STATEMENTS",
    "V9_DDL_STATEMENTS",
    "V10_COLUMN_EXTENSIONS",
    "V10_DDL_STATEMENTS",
    "V11_COLUMN_EXTENSIONS",
    "V11_DDL_STATEMENTS",
    "V11_INDEX_STATEMENTS",
    "apply_v7_ddl",
    "apply_v9_ddl",
    "apply_v10_migrations",
    "apply_v11_migrations",
]

# Schema v6: Message Center tables (`mc_channels`, `mc_bindings`, `mc_threads`, `mc_messages`,
# `mc_deliveries`, `mc_invocations`, `mc_budgets`, `mc_runtimes`) + `session_bindings` worker grants.
MESSAGE_CENTER_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS mc_channels (
        channel_id TEXT PRIMARY KEY,
        plugin_id TEXT NOT NULL,
        account_ref TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
        config_json TEXT NOT NULL DEFAULT '{}',
        revision INTEGER NOT NULL DEFAULT 1,
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        UNIQUE(plugin_id, account_ref)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_bindings (
        binding_id TEXT PRIMARY KEY,
        channel_id TEXT NOT NULL REFERENCES mc_channels(channel_id) ON DELETE CASCADE,
        lead_name TEXT NOT NULL REFERENCES instances(name) ON DELETE CASCADE,
        direction TEXT NOT NULL CHECK(direction IN ('inbound', 'outbound', 'both')),
        priority INTEGER NOT NULL DEFAULT 100,
        match_json TEXT NOT NULL DEFAULT '{}',
        policy_json TEXT NOT NULL DEFAULT '{}',
        enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
        revision INTEGER NOT NULL DEFAULT 1,
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mc_bindings_channel ON mc_bindings(channel_id, enabled, priority DESC)",
    "CREATE INDEX IF NOT EXISTS idx_mc_bindings_lead ON mc_bindings(lead_name, enabled)",
    """
    CREATE TABLE IF NOT EXISTS mc_threads (
        thread_id TEXT PRIMARY KEY,
        lead_name TEXT NOT NULL,
        origin_endpoint TEXT NOT NULL,
        channel_id TEXT,
        conversation_key TEXT NOT NULL,
        participant_key TEXT NOT NULL,
        harness TEXT,
        session_id TEXT,
        state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open', 'closed', 'archived')),
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_mc_thread_open "
        "ON mc_threads(lead_name, origin_endpoint, conversation_key, participant_key) "
        "WHERE state = 'open'"
    ),
    "CREATE INDEX IF NOT EXISTS idx_mc_thread_channel_conv ON mc_threads(channel_id, conversation_key, updated_at_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS mc_messages (
        message_id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL REFERENCES mc_threads(thread_id),
        root_id TEXT NOT NULL,
        correlation_id TEXT NOT NULL,
        causation_id TEXT,
        in_reply_to TEXT,
        kind TEXT NOT NULL,
        sender_endpoint TEXT NOT NULL,
        target_endpoint TEXT NOT NULL,
        content_json TEXT NOT NULL,
        origin_json TEXT NOT NULL DEFAULT '{}',
        reply_route_json TEXT NOT NULL DEFAULT '{}',
        source_namespace TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        reply_policy TEXT NOT NULL CHECK(reply_policy IN ('no_reply', 'reply_expected')),
        hop INTEGER NOT NULL DEFAULT 0 CHECK(hop >= 0),
        task_id TEXT,
        decision_id TEXT,
        created_at_ms INTEGER NOT NULL,
        expires_at_ms INTEGER,
        UNIQUE(source_namespace, idempotency_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mc_messages_thread ON mc_messages(thread_id, created_at_ms, message_id)",
    "CREATE INDEX IF NOT EXISTS idx_mc_messages_correlation ON mc_messages(correlation_id)",
    "CREATE INDEX IF NOT EXISTS idx_mc_messages_root ON mc_messages(root_id)",
    """
    CREATE TABLE IF NOT EXISTS mc_deliveries (
        delivery_id TEXT PRIMARY KEY,
        message_id TEXT NOT NULL REFERENCES mc_messages(message_id),
        target_endpoint TEXT NOT NULL,
        destination_key TEXT NOT NULL,
        binding_id TEXT,
        binding_revision INTEGER,
        route_json TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN (
            'queued', 'claimed', 'submitted', 'accepted', 'completed',
            'retry_wait', 'unknown', 'failed', 'expired', 'cancelled'
        )),
        attempt_count INTEGER NOT NULL DEFAULT 0,
        next_attempt_at_ms INTEGER NOT NULL,
        claimed_by TEXT,
        claim_epoch INTEGER NOT NULL DEFAULT 0,
        claim_expires_at_ms INTEGER,
        provider_message_id TEXT,
        last_error_code TEXT,
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        UNIQUE(message_id, destination_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mc_delivery_due ON mc_deliveries(state, next_attempt_at_ms)",
    "CREATE INDEX IF NOT EXISTS idx_mc_delivery_claim ON mc_deliveries(state, claim_expires_at_ms)",
    "CREATE INDEX IF NOT EXISTS idx_mc_delivery_target ON mc_deliveries(target_endpoint, state, created_at_ms)",
    (
        "CREATE INDEX IF NOT EXISTS idx_mc_delivery_provider_msg "
        "ON mc_deliveries(provider_message_id) "
        "WHERE provider_message_id IS NOT NULL AND provider_message_id != ''"
    ),
    """
    CREATE TABLE IF NOT EXISTS mc_invocations (
        invocation_id TEXT PRIMARY KEY,
        delivery_id TEXT NOT NULL REFERENCES mc_deliveries(delivery_id),
        attempt INTEGER NOT NULL,
        runtime_id TEXT NOT NULL,
        runtime_epoch INTEGER NOT NULL,
        lead_name TEXT NOT NULL,
        harness TEXT NOT NULL,
        session_id TEXT NOT NULL,
        host_turn_id TEXT,
        state TEXT NOT NULL CHECK(state IN (
            'allocated', 'submitted', 'running', 'completed', 'failed', 'unknown', 'cancelled'
        )),
        result_message_id TEXT,
        started_at_ms INTEGER NOT NULL,
        heartbeat_at_ms INTEGER,
        finished_at_ms INTEGER,
        reply_token_hash TEXT NOT NULL DEFAULT '',
        token_fail_count INTEGER NOT NULL DEFAULT 0,
        UNIQUE(delivery_id, attempt)
    )
    """,
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_mc_active_session "
        "ON mc_invocations(harness, session_id) "
        "WHERE state IN ('allocated', 'submitted', 'running', 'unknown')"
    ),
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_mc_host_turn "
        "ON mc_invocations(harness, session_id, host_turn_id) "
        "WHERE host_turn_id IS NOT NULL"
    ),
    "CREATE INDEX IF NOT EXISTS idx_mc_invocations_delivery ON mc_invocations(delivery_id, attempt DESC)",
    """
    CREATE TABLE IF NOT EXISTS mc_budgets (
        scope TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        window_start_ms INTEGER NOT NULL,
        message_count INTEGER NOT NULL DEFAULT 0,
        invocation_count INTEGER NOT NULL DEFAULT 0,
        token_count INTEGER NOT NULL DEFAULT 0,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY(scope, scope_key, window_start_ms)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_runtimes (
        runtime_id TEXT PRIMARY KEY,
        harness TEXT NOT NULL,
        boot_id TEXT NOT NULL DEFAULT '',
        window_id TEXT NOT NULL DEFAULT '',
        pid INTEGER NOT NULL DEFAULT 0,
        runtime_epoch INTEGER NOT NULL DEFAULT 1,
        project_ids_json TEXT NOT NULL DEFAULT '[]',
        capabilities_json TEXT NOT NULL DEFAULT '[]',
        sessions_json TEXT NOT NULL DEFAULT '[]',
        max_concurrency INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL DEFAULT 'online' CHECK(state IN ('online', 'offline', 'expired')),
        last_heartbeat_ms INTEGER NOT NULL,
        lease_expires_at_ms INTEGER NOT NULL,
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mc_runtimes_harness_state ON mc_runtimes(harness, state, lease_expires_at_ms)",
)

V6_COLUMN_EXTENSIONS: tuple[tuple[str, str, str], ...] = (
    ("session_bindings", "binding_kind", "ALTER TABLE session_bindings ADD COLUMN binding_kind TEXT NOT NULL DEFAULT 'owner'"),
    ("session_bindings", "invocation_id", "ALTER TABLE session_bindings ADD COLUMN invocation_id TEXT"),
    ("session_bindings", "grant_expires_at_ms", "ALTER TABLE session_bindings ADD COLUMN grant_expires_at_ms INTEGER"),
    ("mc_invocations", "reply_token_hash", "ALTER TABLE mc_invocations ADD COLUMN reply_token_hash TEXT NOT NULL DEFAULT ''"),
)

# Schema v7: memory tombstones, incremental transcript recall cursors/messages, and optimistic read states.
V7_CORE_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS memory_tombstones (
        tombstone_id TEXT PRIMARY KEY,
        original_memory_id TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT 'global',
        project_id TEXT NOT NULL DEFAULT '',
        lead_name TEXT NOT NULL DEFAULT '',
        content_hash TEXT NOT NULL,
        content_preview TEXT NOT NULL DEFAULT '',
        source_ref TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        deleted_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_tombstones_hash ON memory_tombstones(content_hash)",
    "CREATE INDEX IF NOT EXISTS idx_memory_tombstones_source ON memory_tombstones(source_ref)",
    "CREATE INDEX IF NOT EXISTS idx_memory_tombstones_scope ON memory_tombstones(scope, project_id, lead_name)",
    """
    CREATE TABLE IF NOT EXISTS transcript_cursors (
        harness TEXT NOT NULL,
        session_id TEXT NOT NULL,
        lead_name TEXT NOT NULL DEFAULT '',
        file_path TEXT NOT NULL DEFAULT '',
        byte_offset INTEGER NOT NULL DEFAULT 0,
        last_seq INTEGER NOT NULL DEFAULT 0,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY(harness, session_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transcript_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        harness TEXT NOT NULL,
        session_id TEXT NOT NULL,
        lead_name TEXT NOT NULL DEFAULT '',
        seq INTEGER NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'report')),
        created_at_ms INTEGER NOT NULL,
        body TEXT NOT NULL,
        body_chars INTEGER NOT NULL DEFAULT 0,
        search_tokens TEXT NOT NULL DEFAULT '',
        UNIQUE(harness, session_id, seq)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_transcript_messages_session_seq ON transcript_messages(harness, session_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_transcript_messages_lead_time ON transcript_messages(lead_name, created_at_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS read_states (
        scope_key TEXT NOT NULL,
        reader_id TEXT NOT NULL,
        state_json TEXT NOT NULL DEFAULT '{}',
        revision INTEGER NOT NULL DEFAULT 0,
        observed_through_ms INTEGER NOT NULL DEFAULT 0,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY(scope_key, reader_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_read_states_scope_observed ON read_states(scope_key, observed_through_ms DESC)",
)

V7_FTS_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS transcript_messages_fts USING fts5(
        search_tokens,
        content='transcript_messages',
        content_rowid='id',
        tokenize='unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_transcript_messages_ai AFTER INSERT ON transcript_messages BEGIN
        INSERT INTO transcript_messages_fts(rowid, search_tokens)
        VALUES (new.id, new.search_tokens);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_transcript_messages_ad AFTER DELETE ON transcript_messages BEGIN
        INSERT INTO transcript_messages_fts(transcript_messages_fts, rowid, search_tokens)
        VALUES ('delete', old.id, old.search_tokens);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_transcript_messages_au AFTER UPDATE ON transcript_messages BEGIN
        INSERT INTO transcript_messages_fts(transcript_messages_fts, rowid, search_tokens)
        VALUES ('delete', old.id, old.search_tokens);
        INSERT INTO transcript_messages_fts(rowid, search_tokens)
        VALUES (new.id, new.search_tokens);
    END
    """,
)

V7_DDL_STATEMENTS: tuple[str, ...] = V7_CORE_DDL_STATEMENTS + V7_FTS_DDL_STATEMENTS

# Schema v8: optional concise `short_title` on `tasks` (idempotent column extension).
V8_COLUMN_EXTENSIONS: tuple[tuple[str, str, str], ...] = (
    ("tasks", "short_title", "ALTER TABLE tasks ADD COLUMN short_title TEXT NOT NULL DEFAULT ''"),
)
V8_DDL_STATEMENTS: tuple[str, ...] = ()

# Schema v9: channel-agnostic directory caches (`mc_owners`, `mc_chats`, `mc_users`) and monotonic short IDs (`mc_short_ids`).
V9_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS mc_owners (
        channel_id TEXT NOT NULL,
        sender_id TEXT NOT NULL,
        display_name TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY (channel_id, sender_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_chats (
        channel_id TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '',
        member_count INTEGER,
        manual_label TEXT NOT NULL DEFAULT '',
        manual_notes TEXT NOT NULL DEFAULT '',
        fetched_at_ms INTEGER NOT NULL DEFAULT 0,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY (channel_id, chat_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mc_chats_updated ON mc_chats(channel_id, updated_at_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS mc_users (
        channel_id TEXT NOT NULL,
        sender_id TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '',
        fetched_at_ms INTEGER NOT NULL DEFAULT 0,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY (channel_id, sender_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mc_users_updated ON mc_users(channel_id, updated_at_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS mc_short_ids (
        kind TEXT NOT NULL CHECK(kind IN ('chat','user','req')),
        seq INTEGER NOT NULL,
        short_id TEXT NOT NULL UNIQUE,
        channel_id TEXT NOT NULL DEFAULT '',
        target_id TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        PRIMARY KEY (kind, seq),
        UNIQUE (kind, channel_id, target_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mc_short_ids_lookup ON mc_short_ids(kind, channel_id, target_id)",
)


def _backfill_v9_chats_from_channels(conn: sqlite3.Connection) -> int:
    """Idempotently backfill legacy `mc_channels.config_json['conversations']` manual labels/notes into `mc_chats`."""
    try:
        rows = conn.execute("SELECT channel_id, config_json FROM mc_channels").fetchall()
    except sqlite3.OperationalError:
        return 0
    ts = int(time.time() * 1000)
    touched = 0
    for row in rows:
        channel_id = str(row["channel_id"] or "").strip()
        if not channel_id:
            continue
        try:
            cfg = json.loads(row["config_json"] or "{}")
        except (TypeError, ValueError):
            continue
        convs = cfg.get("conversations") if isinstance(cfg, dict) else None
        if not isinstance(convs, dict):
            continue
        for raw_cid, raw_meta in convs.items():
            chat_id = str(raw_cid or "").strip()
            if not chat_id or not isinstance(raw_meta, dict):
                continue
            label = str(raw_meta.get("label") or "").strip()
            notes = str(raw_meta.get("notes") or "").strip()
            if not label and not notes:
                continue
            existing = conn.execute(
                "SELECT manual_label, manual_notes FROM mc_chats WHERE channel_id = ? AND chat_id = ?",
                (channel_id, chat_id),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO mc_chats(channel_id, chat_id, name, member_count, manual_label, manual_notes, fetched_at_ms, updated_at_ms) "
                    "VALUES (?, ?, '', NULL, ?, ?, 0, ?)",
                    (channel_id, chat_id, label, notes, ts),
                )
                touched += 1
            else:
                new_label = str(existing["manual_label"] or "").strip() or label
                new_notes = str(existing["manual_notes"] or "").strip() or notes
                if new_label != str(existing["manual_label"] or "") or new_notes != str(existing["manual_notes"] or ""):
                    conn.execute(
                        "UPDATE mc_chats SET manual_label = ?, manual_notes = ?, updated_at_ms = ? "
                        "WHERE channel_id = ? AND chat_id = ?",
                        (new_label, new_notes, ts, channel_id, chat_id),
                    )
                    touched += 1
    return touched


# Schema v10: add `token_fail_count` to `mc_invocations` for persistent 5-strike reply token revocation.
V10_COLUMN_EXTENSIONS: tuple[tuple[str, str, str], ...] = (
    ("mc_invocations", "token_fail_count", "ALTER TABLE mc_invocations ADD COLUMN token_fail_count INTEGER NOT NULL DEFAULT 0"),
)
V10_DDL_STATEMENTS: tuple[str, ...] = ()


def apply_v10_migrations(conn: sqlite3.Connection) -> bool:
    """Idempotently ensure `mc_invocations.token_fail_count` exists on legacy v6-v9 databases."""
    rows = conn.execute("PRAGMA table_info(mc_invocations)").fetchall()
    if not rows:
        return False
    cols = {str(r[1]) for r in rows}
    added = False
    for tbl, col, alter_sql in V10_COLUMN_EXTENSIONS:
        if tbl == "mc_invocations" and col not in cols:
            conn.execute(alter_sql)
            added = True
    return added


def apply_v9_ddl(conn: sqlite3.Connection) -> int:
    """Apply Schema v9 DDL idempotently and backfill legacy channel conversation metadata into `mc_chats`."""
    for stmt in V9_DDL_STATEMENTS:
        conn.execute(stmt)
    return _backfill_v9_chats_from_channels(conn)


def _is_fts5_unavailable_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "no such module" in msg and "fts5" in msg


def apply_v7_ddl(
    conn: sqlite3.Connection,
    *,
    fts_statements: tuple[str, ...] = V7_FTS_DDL_STATEMENTS,
) -> bool:
    """Apply Schema v7 DDL idempotently; degrade gracefully without crashing if SQLite lacks FTS5."""
    for stmt in V7_CORE_DDL_STATEMENTS:
        conn.execute(stmt)
    if not fts_statements:
        return False
    # Isolate FTS5 virtual table + sync triggers in a savepoint so missing FTS5 leaves zero broken triggers.
    conn.execute("SAVEPOINT sp_v7_fts")
    try:
        for stmt in fts_statements:
            conn.execute(stmt)
        conn.execute("RELEASE SAVEPOINT sp_v7_fts")
        return True
    except sqlite3.OperationalError as exc:
        conn.execute("ROLLBACK TO SAVEPOINT sp_v7_fts")
        conn.execute("RELEASE SAVEPOINT sp_v7_fts")
        if _is_fts5_unavailable_error(exc):
            return False
        raise
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT sp_v7_fts")
        conn.execute("RELEASE SAVEPOINT sp_v7_fts")
        raise
