"""Layer 1 SQLite WAL Schema, sequential migrations, hot backup, and `.rev` signaling.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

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
    "HARD_KERNEL_DDL_STATEMENTS", "KERNEL_VERSION", "INSTANCE_RULES_DDL_STATEMENTS",
    "MEMORY_DDL_STATEMENTS", "MESSAGE_CENTER_DDL_STATEMENTS", "MIN_READER_SCHEMA_VERSION",
    "PENDING_ACK_TTL_MS", "PLUGIN_DDL_STATEMENTS",
    "PROJECTION_MARKER", "REV_FILENAME", "ROLE_LEAD", "ROLE_META", "SCHEMA_MIGRATIONS",
    "SCHEMA_VERSION", "SchemaVersionError", "VALID_HARNESSES", "VALID_ROLES",
    "atomic_write_text", "bump_rev", "chmod_private", "compute_snooze_until_ms",
    "db_path_for", "ext_refs_match", "extract_ext_refs", "format_decision_message",
    "is_valid_conv_id", "is_valid_instance_name", "ms_to_iso", "ms_to_local_minute",
    "normalize_ext_ref", "normalize_harness", "normalize_role", "now_ms", "open_db",
    "parse_timestamp_ms", "resolve_home", "rev_path_for", "schedule_post_commit",
    "schedule_projection", "tx",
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

# Schema v4: industrial hard kernel tables (`task_runs`, `evidences`, `leases`, `decision_deliveries`, `outbox_events`)
# + idempotent column extensions on `tasks` and `decisions`.
HARD_KERNEL_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS task_runs (
        run_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        lead_name TEXT NOT NULL REFERENCES instances(name) ON DELETE CASCADE,
        session_id TEXT NOT NULL DEFAULT '',
        host_id TEXT NOT NULL DEFAULT '',
        harness TEXT NOT NULL DEFAULT 'antigravity',
        revision TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'running'
            CHECK(status IN ('running', 'succeeded', 'failed', 'cancelled', 'superseded')),
        started_at_ms INTEGER NOT NULL,
        ended_at_ms INTEGER,
        last_seen_ms INTEGER NOT NULL,
        last_activity_ms INTEGER NOT NULL,
        last_progress_ms INTEGER NOT NULL,
        next_check_ms INTEGER,
        consecutive_errors INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '',
        summary_path TEXT NOT NULL DEFAULT '',
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_runs_task_started ON task_runs(task_id, started_at_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_task_runs_lead_status ON task_runs(lead_name, status)",
    """
    CREATE TABLE IF NOT EXISTS evidences (
        evidence_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL DEFAULT '',
        run_id TEXT NOT NULL DEFAULT '',
        lead_name TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT 'check'
            CHECK(kind IN ('test', 'runtime', 'check', 'artifact', 'manual')),
        source TEXT NOT NULL DEFAULT 'cli_run',
        revision TEXT NOT NULL DEFAULT '',
        command TEXT NOT NULL DEFAULT '',
        exit_code INTEGER,
        artifact_ref TEXT NOT NULL DEFAULT '',
        sha256 TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        result TEXT NOT NULL DEFAULT 'info'
            CHECK(result IN ('pass', 'fail', 'info')),
        observed_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_evidences_task_obs ON evidences(task_id, observed_at_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_evidences_run ON evidences(run_id)",
    """
    CREATE TABLE IF NOT EXISTS leases (
        resource_type TEXT NOT NULL CHECK(resource_type IN ('task', 'device', 'worktree')),
        resource_id TEXT NOT NULL,
        owner_host TEXT NOT NULL DEFAULT '',
        owner_session TEXT NOT NULL DEFAULT '',
        owner_lead TEXT NOT NULL DEFAULT '',
        epoch INTEGER NOT NULL DEFAULT 1,
        acquired_at_ms INTEGER NOT NULL,
        expires_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY (resource_type, resource_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_leases_expires ON leases(expires_at_ms)",
    """
    CREATE TABLE IF NOT EXISTS decision_deliveries (
        delivery_id TEXT PRIMARY KEY,
        decision_uuid TEXT NOT NULL,
        decision_key TEXT NOT NULL DEFAULT '',
        lead_name TEXT NOT NULL REFERENCES instances(name) ON DELETE CASCADE,
        option_id TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        request_id TEXT NOT NULL UNIQUE,
        expected_version INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL DEFAULT 'queued'
            CHECK(state IN ('queued', 'claimed', 'executing', 'applied', 'failed', 'undone')),
        undo_until_ms INTEGER NOT NULL DEFAULT 0,
        claimed_by TEXT NOT NULL DEFAULT '',
        claim_expires_at_ms INTEGER,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '',
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_deliveries_lead_state ON decision_deliveries(lead_name, state, created_at_ms ASC)",
    "CREATE INDEX IF NOT EXISTS idx_deliveries_decision ON decision_deliveries(decision_uuid, created_at_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS outbox_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        host_id TEXT NOT NULL DEFAULT '',
        domain TEXT NOT NULL DEFAULT 'metadata_only'
            CHECK(domain IN ('local_only', 'metadata_only', 'shared')),
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        op TEXT NOT NULL,
        epoch INTEGER NOT NULL DEFAULT 0,
        expected_revision TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at_ms INTEGER NOT NULL,
        synced_at_ms INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_outbox_unsynced ON outbox_events(synced_at_ms, seq ASC)",
    "CREATE INDEX IF NOT EXISTS idx_outbox_entity ON outbox_events(entity_type, entity_id)",
)

_V4_COLUMN_EXTENSIONS: tuple[tuple[str, str, str], ...] = (
    ("tasks", "lifecycle_state", "ALTER TABLE tasks ADD COLUMN lifecycle_state TEXT NOT NULL DEFAULT 'running'"),
    ("tasks", "task_type", "ALTER TABLE tasks ADD COLUMN task_type TEXT NOT NULL DEFAULT 'general'"),
    ("tasks", "verification_level", "ALTER TABLE tasks ADD COLUMN verification_level TEXT NOT NULL DEFAULT 'UNVERIFIED'"),
    ("tasks", "current_run_id", "ALTER TABLE tasks ADD COLUMN current_run_id TEXT NOT NULL DEFAULT ''"),
    ("tasks", "revision", "ALTER TABLE tasks ADD COLUMN revision TEXT NOT NULL DEFAULT ''"),
    ("decisions", "version", "ALTER TABLE decisions ADD COLUMN version INTEGER NOT NULL DEFAULT 1"),
    ("decisions", "delivery_state", "ALTER TABLE decisions ADD COLUMN delivery_state TEXT NOT NULL DEFAULT ''"),
)

# Schema v5: structured long-term memory (`memories` + CJK/EN FTS5 `memories_fts`) and hot-query index.
MEMORY_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS memories (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL DEFAULT 'lead' CHECK(scope IN ('global', 'project', 'lead')),
        project_id TEXT NOT NULL DEFAULT '',
        lead_name TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL CHECK(kind IN ('preference', 'fact', 'decision', 'lesson', 'rejected_option', 'env_change')),
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        source_ref TEXT NOT NULL CHECK(length(trim(source_ref)) > 0),
        tags_json TEXT NOT NULL DEFAULT '[]',
        valid_until_ms INTEGER,
        superseded_by TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('candidate', 'active', 'superseded', 'expired', 'archived')),
        search_tokens TEXT NOT NULL DEFAULT '',
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memories_status_scope ON memories(status, scope, project_id, lead_name, updated_at_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_memories_lead_status ON memories(lead_name, status, updated_at_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_memories_project_status ON memories(project_id, status, updated_at_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_memories_kind_status ON memories(kind, status)",
    "CREATE INDEX IF NOT EXISTS idx_memories_source_ref ON memories(source_ref)",
    "CREATE INDEX IF NOT EXISTS idx_memories_valid_until ON memories(valid_until_ms) WHERE valid_until_ms IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_tasks_lead_status_created ON tasks(lead_name, status, created_at_ms ASC, id ASC)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
        memory_id UNINDEXED,
        title,
        content,
        search_tokens,
        tags_text,
        tokenize='unicode61'
    )
    """,
)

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

_V6_COLUMN_EXTENSIONS: tuple[tuple[str, str, str], ...] = (
    ("session_bindings", "binding_kind", "ALTER TABLE session_bindings ADD COLUMN binding_kind TEXT NOT NULL DEFAULT 'owner'"),
    ("session_bindings", "invocation_id", "ALTER TABLE session_bindings ADD COLUMN invocation_id TEXT"),
    ("session_bindings", "grant_expires_at_ms", "ALTER TABLE session_bindings ADD COLUMN grant_expires_at_ms INTEGER"),
    ("mc_invocations", "reply_token_hash", "ALTER TABLE mc_invocations ADD COLUMN reply_token_hash TEXT NOT NULL DEFAULT ''"),
)

SCHEMA_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: CORE_DDL_STATEMENTS,
    2: PLUGIN_DDL_STATEMENTS,
    3: INSTANCE_RULES_DDL_STATEMENTS,
    4: HARD_KERNEL_DDL_STATEMENTS,
    5: MEMORY_DDL_STATEMENTS,
    6: MESSAGE_CENTER_DDL_STATEMENTS,
}
DDL_STATEMENTS: tuple[str, ...] = (
    CORE_DDL_STATEMENTS
    + PLUGIN_DDL_STATEMENTS
    + HARD_KERNEL_DDL_STATEMENTS
    + MEMORY_DDL_STATEMENTS
    + MESSAGE_CENTER_DDL_STATEMENTS
)

_TX_POST_COMMIT_LOCK = threading.Lock()
_TX_POST_COMMIT: dict[int, dict[str, list[object]]] = {}


def _get_post_commit_state(conn: sqlite3.Connection) -> dict[str, list[object]] | None:
    with _TX_POST_COMMIT_LOCK:
        return _TX_POST_COMMIT.get(id(conn))


def schedule_post_commit(conn: sqlite3.Connection, callback: Callable[[], None]) -> None:
    """Run `callback` strictly after the outermost SQLite write transaction commits."""
    state = _get_post_commit_state(conn)
    if state is not None:
        state["callbacks"].append(callback)
    else:
        callback()


def schedule_projection(conn: sqlite3.Connection, home: str | Path, lead_name: str) -> None:
    """Defer `state.md` projection rendering until after SQLite `COMMIT` releases the write lock."""
    home_path = resolve_home(home)
    clean_lead = str(lead_name or "").strip()
    if not clean_lead:
        return
    state = _get_post_commit_state(conn)
    if state is not None:
        state["projections"].append((home_path, clean_lead))
        return
    from .projection import render_state_md
    render_state_md(conn, home_path, clean_lead)


def _flush_post_commit(conn: sqlite3.Connection, state: dict[str, list[object]]) -> None:
    """Execute deduplicated post-commit projections, `.rev` writes, and callbacks outside SQLite locks."""
    seen_proj: set[tuple[Path, str]] = set()
    projections: list[tuple[Path, str]] = []
    for item in state["projections"]:
        pair = (item[0], item[1])  # type: ignore[index]
        if pair not in seen_proj:
            seen_proj.add(pair)
            projections.append(pair)
    if projections:
        from .projection import render_state_md
        for home_path, lead_name in projections:
            try:
                render_state_md(conn, home_path, lead_name)
            except FileNotFoundError:
                pass

    latest_revs: dict[Path, int] = {}
    for item in state["revs"]:
        rev_path, rev_val = item[0], int(item[1])  # type: ignore[index]
        if rev_val >= latest_revs.get(rev_path, -1):
            latest_revs[rev_path] = rev_val
    for rev_path, rev_val in latest_revs.items():
        atomic_write_text(rev_path, f"{rev_val}\n", mode=0o600)

    for cb in state["callbacks"]:
        cb()  # type: ignore[operator]


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Explicit write transaction using `BEGIN IMMEDIATE` (nested calls use SAVEPOINT).

    Post-commit projections (`state.md`) and `.rev` `fsync` writes are deferred until
    immediately after outermost `COMMIT` so SQLite write locks never stall on disk sync.
    """
    if conn.in_transaction:
        state = _get_post_commit_state(conn)
        marks = (
            (len(state["projections"]), len(state["revs"]), len(state["callbacks"]))
            if state is not None
            else None
        )
        sp = f"sp_{uuid.uuid4().hex[:8]}"
        conn.execute(f"SAVEPOINT {sp}")
        try:
            yield conn
            conn.execute(f"RELEASE SAVEPOINT {sp}")
        except Exception:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            conn.execute(f"RELEASE SAVEPOINT {sp}")
            if state is not None and marks is not None:
                del state["projections"][marks[0]:]
                del state["revs"][marks[1]:]
                del state["callbacks"][marks[2]:]
            raise
    else:
        state: dict[str, list[object]] = {"projections": [], "revs": [], "callbacks": []}
        conn_key = id(conn)
        with _TX_POST_COMMIT_LOCK:
            _TX_POST_COMMIT[conn_key] = state
        committed = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
                committed = True
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            with _TX_POST_COMMIT_LOCK:
                _TX_POST_COMMIT.pop(conn_key, None)
        if committed:
            _flush_post_commit(conn, state)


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
            if step_ver == 4:
                for stmt in stmts:
                    conn.execute(stmt)
                added_lifecycle = False
                for tbl, col, alter_sql in _V4_COLUMN_EXTENSIONS:
                    if not _table_has_column(conn, tbl, col):
                        conn.execute(alter_sql)
                        if tbl == "tasks" and col == "lifecycle_state":
                            added_lifecycle = True
                if added_lifecycle:
                    conn.execute(
                        "UPDATE tasks SET lifecycle_state = CASE "
                        "WHEN status = 'done' THEN 'delivered' "
                        "WHEN status = 'cancelled' THEN 'cancelled' "
                        "WHEN queued = 1 THEN 'queued' "
                        "ELSE 'running' END"
                    )
                continue
            if step_ver == 6:
                for stmt in stmts:
                    conn.execute(stmt)
                for tbl, col, alter_sql in _V6_COLUMN_EXTENSIONS:
                    if not _table_has_column(conn, tbl, col):
                        conn.execute(alter_sql)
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


def _ensure_memories_candidate_check(conn: sqlite3.Connection) -> None:
    """Upgrade legacy v5 `memories` table CHECK constraint in-place to allow `candidate` status."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'memories'"
    ).fetchone()
    if row is None:
        return
    ddl = str(row["sql"] or "")
    if "'candidate'" in ddl:
        return
    with tx(conn):
        conn.execute("DROP TABLE IF EXISTS memories_w8_new")
        conn.execute(
            """
            CREATE TABLE memories_w8_new (
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL DEFAULT 'lead' CHECK(scope IN ('global', 'project', 'lead')),
                project_id TEXT NOT NULL DEFAULT '',
                lead_name TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL CHECK(kind IN ('preference', 'fact', 'decision', 'lesson', 'rejected_option', 'env_change')),
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                source_ref TEXT NOT NULL CHECK(length(trim(source_ref)) > 0),
                tags_json TEXT NOT NULL DEFAULT '[]',
                valid_until_ms INTEGER,
                superseded_by TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('candidate', 'active', 'superseded', 'expired', 'archived')),
                search_tokens TEXT NOT NULL DEFAULT '',
                created_at_ms INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO memories_w8_new (
                rowid, id, scope, project_id, lead_name, kind, title, content, source_ref,
                tags_json, valid_until_ms, superseded_by, status, search_tokens,
                created_at_ms, updated_at_ms
            )
            SELECT
                rowid, id, scope, project_id, lead_name, kind, title, content, source_ref,
                tags_json, valid_until_ms, superseded_by, status, search_tokens,
                created_at_ms, updated_at_ms
            FROM memories
            """
        )
        conn.execute("DROP TABLE memories")
        conn.execute("ALTER TABLE memories_w8_new RENAME TO memories")
        for stmt in MEMORY_DDL_STATEMENTS:
            if stmt.lstrip().startswith("CREATE INDEX"):
                conn.execute(stmt)


def open_db(
    home: str | Path,
    *,
    busy_timeout_ms: int = 5000,
    kernel_schema_version: int | None = None,
    check_same_thread: bool = True,
) -> sqlite3.Connection:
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

    conn = sqlite3.connect(
        str(db_path),
        timeout=busy_timeout_ms / 1000.0,
        isolation_level=None,
        check_same_thread=check_same_thread,
    )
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

    if target_version >= 5 and int(conn.execute("PRAGMA user_version").fetchone()[0]) >= 5:
        _ensure_memories_candidate_check(conn)
    if target_version >= 6 and int(conn.execute("PRAGMA user_version").fetchone()[0]) >= 6:
        missing_v6 = [item for item in _V6_COLUMN_EXTENSIONS if not _table_has_column(conn, item[0], item[1])]
        if missing_v6:
            with tx(conn):
                for tbl, col, alter_sql in missing_v6:
                    if not _table_has_column(conn, tbl, col):
                        conn.execute(alter_sql)

    chmod_private(db_path, 0o600)
    chmod_private(Path(f"{db_path}-wal"), 0o600)
    chmod_private(Path(f"{db_path}-shm"), 0o600)
    return conn


def bump_rev(conn: sqlite3.Connection, home: str | Path) -> int:
    """Atomically increment `meta_kv['rev']` and write 0600 `<home>/.rev` strictly AFTER commit."""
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
        state = _get_post_commit_state(conn)
        if state is not None:
            state["revs"].append((rev_path, rev))
        else:
            atomic_write_text(rev_path, f"{rev}\n", mode=0o600)
    return rev
