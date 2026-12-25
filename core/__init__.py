"""Layer 1 unified SQLite WAL domain kernel for `dev-lead` (zero external dependencies)."""

from __future__ import annotations

from .gate import evaluate_pre_tool_use
from .layers import (
    collect_rule_layers,
    load_local_rules,
    load_repo_rules,
    read_bounded_text,
    resolve_git_roots,
)
from .projection import is_readonly_projection_file, render_state_markdown, render_state_md
from .router import (
    dispatch_to_lead,
    format_compact_directory,
    format_meta_directory,
    handoff,
    intake,
    list_lead_directory,
    match_leads,
)
from .schema import (
    DB_FILENAME,
    KERNEL_VERSION,
    MIN_READER_SCHEMA_VERSION,
    PROJECTION_MARKER,
    REV_FILENAME,
    SCHEMA_VERSION,
    SchemaVersionError,
    bump_rev,
    normalize_ext_ref,
    open_db,
    tx,
)
from .snapshots import build_decisions_snapshot, build_overview_snapshot
from .store import (
    append_event,
    bind_session,
    claim_owner,
    clear_pending_ack,
    complete_task,
    create_decision,
    create_task,
    delete_decision,
    delete_instance,
    delete_task,
    drain_inbox,
    enqueue_inbox,
    get_active_task_by_ext_ref,
    get_decision,
    get_instance,
    get_meta,
    get_owner,
    get_session_binding,
    get_task,
    list_decisions,
    list_events,
    list_inbox,
    list_instances,
    list_tasks,
    mark_session_renamed,
    resolve_decision,
    set_meta,
    set_pending_ack,
    snooze_decision,
    unsnooze_decision,
    update_decision,
    update_task,
    upsert_instance,
)
from .sync import (
    ENVELOPE_VERSION,
    SyncEnvelopeError,
    SyncIntegrityError,
    SyncVersionError,
    apply_remote_snapshot,
    backup_db_pre_sync,
    export_snapshot,
    export_snapshot_to_file,
    import_snapshot_from_file,
    validate_envelope,
)
from .watchdog import evaluate_instance_health, read_recent_summaries

__version__ = KERNEL_VERSION

__all__ = [
    "DB_FILENAME", "ENVELOPE_VERSION", "KERNEL_VERSION", "MIN_READER_SCHEMA_VERSION",
    "PROJECTION_MARKER", "REV_FILENAME", "SCHEMA_VERSION", "SchemaVersionError",
    "SyncEnvelopeError", "SyncIntegrityError", "SyncVersionError",
    "__version__", "append_event", "apply_remote_snapshot", "backup_db_pre_sync",
    "bind_session", "build_decisions_snapshot",
    "build_overview_snapshot", "bump_rev", "claim_owner", "clear_pending_ack",
    "collect_rule_layers", "complete_task",
    "create_decision", "create_task", "delete_decision", "delete_instance", "delete_task",
    "dispatch_to_lead", "drain_inbox", "enqueue_inbox",
    "evaluate_instance_health", "evaluate_pre_tool_use", "export_snapshot",
    "export_snapshot_to_file", "format_compact_directory",
    "format_meta_directory", "get_active_task_by_ext_ref", "get_decision", "get_instance",
    "get_meta", "get_owner", "get_session_binding", "get_task", "handoff",
    "import_snapshot_from_file", "intake",
    "is_readonly_projection_file", "list_decisions", "list_events", "list_inbox",
    "list_instances", "list_lead_directory", "list_tasks", "load_local_rules",
    "load_repo_rules", "mark_session_renamed",
    "match_leads", "normalize_ext_ref", "open_db", "read_bounded_text",
    "read_recent_summaries", "render_state_markdown", "render_state_md",
    "resolve_decision", "resolve_git_roots", "set_meta",
    "set_pending_ack", "snooze_decision", "tx", "unsnooze_decision", "update_decision",
    "update_task", "upsert_instance", "validate_envelope",
]
