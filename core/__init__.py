"""Layer 1 unified SQLite WAL domain kernel for `dev-lead` (zero external dependencies).

Uses PEP 562 lazy attribute loading (`__getattr__`) so importing `core` stays lightweight
on hook cold starts and only loads submodules actually accessed by the caller.
"""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # errors
    "ERROR_DECISION_CONFLICT": (".errors", "ERROR_DECISION_CONFLICT"),
    "ERROR_EVIDENCE_MISSING": (".errors", "ERROR_EVIDENCE_MISSING"),
    "ERROR_INVALID_STATE_TRANSITION": (".errors", "ERROR_INVALID_STATE_TRANSITION"),
    "ERROR_LEASE_EXPIRED": (".errors", "ERROR_LEASE_EXPIRED"),
    "GateSecurityError": (".errors", "GateSecurityError"),
    "KernelError": (".errors", "KernelError"),
    "classify_error_code": (".errors", "classify_error_code"),
    # gate
    "evaluate_pre_tool_use": (".gate", "evaluate_pre_tool_use"),
    # layers
    "collect_rule_layers": (".layers", "collect_rule_layers"),
    "load_local_rules": (".layers", "load_local_rules"),
    "load_repo_rules": (".layers", "load_repo_rules"),
    "read_bounded_text": (".layers", "read_bounded_text"),
    "resolve_git_roots": (".layers", "resolve_git_roots"),
    # projection
    "is_readonly_projection_file": (".projection", "is_readonly_projection_file"),
    "render_state_markdown": (".projection", "render_state_markdown"),
    "render_state_md": (".projection", "render_state_md"),
    # router
    "dispatch_to_lead": (".router", "dispatch_to_lead"),
    "format_compact_directory": (".router", "format_compact_directory"),
    "format_meta_directory": (".router", "format_meta_directory"),
    "handoff": (".router", "handoff"),
    "intake": (".router", "intake"),
    "intake_in_tx": (".router", "intake_in_tx"),
    "list_lead_directory": (".router", "list_lead_directory"),
    "match_leads": (".router", "match_leads"),
    # schema & utils constants
    "DB_FILENAME": (".utils", "DB_FILENAME"),
    "KERNEL_VERSION": (".utils", "KERNEL_VERSION"),
    "__version__": (".utils", "KERNEL_VERSION"),
    "MIN_READER_SCHEMA_VERSION": (".utils", "MIN_READER_SCHEMA_VERSION"),
    "PROJECTION_MARKER": (".utils", "PROJECTION_MARKER"),
    "REV_FILENAME": (".utils", "REV_FILENAME"),
    "SCHEMA_VERSION": (".utils", "SCHEMA_VERSION"),
    "normalize_ext_ref": (".utils", "normalize_ext_ref"),
    "SchemaVersionError": (".schema", "SchemaVersionError"),
    "bump_rev": (".schema", "bump_rev"),
    "open_db": (".schema", "open_db"),
    "schedule_post_commit": (".schema", "schedule_post_commit"),
    "schedule_projection": (".schema", "schedule_projection"),
    "tx": (".schema", "tx"),
    # snapshots
    "build_decisions_snapshot": (".snapshots", "build_decisions_snapshot"),
    "build_overview_snapshot": (".snapshots", "build_overview_snapshot"),
    # store
    "ack_delivery": (".store", "ack_delivery"),
    "acquire_lease": (".store", "acquire_lease"),
    "append_event": (".store", "append_event"),
    "append_outbox_event": (".store", "append_outbox_event"),
    "archive_task": (".store", "archive_task"),
    "bind_session": (".store", "bind_session"),
    "claim_deliveries": (".store", "claim_deliveries"),
    "claim_owner": (".store", "claim_owner"),
    "clear_pending_ack": (".store", "clear_pending_ack"),
    "complete_task": (".store", "complete_task"),
    "create_decision": (".store", "create_decision"),
    "create_task": (".store", "create_task"),
    "delete_decision": (".store", "delete_decision"),
    "delete_instance": (".store", "delete_instance"),
    "delete_task": (".store", "delete_task"),
    "drain_inbox": (".store", "drain_inbox"),
    "enqueue_inbox": (".store", "enqueue_inbox"),
    "finish_delivery": (".store", "finish_delivery"),
    "finish_run": (".store", "finish_run"),
    "get_active_task_by_ext_ref": (".store", "get_active_task_by_ext_ref"),
    "get_decision": (".store", "get_decision"),
    "get_instance": (".store", "get_instance"),
    "get_lease": (".store", "get_lease"),
    "get_meta": (".store", "get_meta"),
    "get_owner": (".store", "get_owner"),
    "get_run": (".store", "get_run"),
    "get_session_binding": (".store", "get_session_binding"),
    "get_task": (".store", "get_task"),
    "heartbeat_run": (".store", "heartbeat_run"),
    "list_decisions": (".store", "list_decisions"),
    "list_deliveries": (".store", "list_deliveries"),
    "list_events": (".store", "list_events"),
    "list_inbox": (".store", "list_inbox"),
    "list_instances": (".store", "list_instances"),
    "list_leases": (".store", "list_leases"),
    "list_outbox_events": (".store", "list_outbox_events"),
    "list_runs": (".store", "list_runs"),
    "list_tasks": (".store", "list_tasks"),
    "mark_session_renamed": (".store", "mark_session_renamed"),
    "release_lease": (".store", "release_lease"),
    "renew_lease": (".store", "renew_lease"),
    "resolve_decision": (".store", "resolve_decision"),
    "retry_expired_deliveries": (".store", "retry_expired_deliveries"),
    "set_meta": (".store", "set_meta"),
    "set_pending_ack": (".store", "set_pending_ack"),
    "snooze_decision": (".store", "snooze_decision"),
    "start_run": (".store", "start_run"),
    "submit_decision_delivery": (".store", "submit_decision_delivery"),
    "undo_decision_delivery": (".store", "undo_decision_delivery"),
    "unsnooze_decision": (".store", "unsnooze_decision"),
    "update_decision": (".store", "update_decision"),
    "update_task": (".store", "update_task"),
    "upsert_instance": (".store", "upsert_instance"),
    "verify_lease": (".store", "verify_lease"),
    # verification
    "build_task_receipt": (".verification", "build_task_receipt"),
    "compute_workspace_revision": (".verification", "compute_workspace_revision"),
    "enforce_completion_gate": (".verification", "enforce_completion_gate"),
    "evaluate_task_verification": (".verification", "evaluate_task_verification"),
    "list_evidences": (".verification", "list_evidences"),
    "record_evidence": (".verification", "record_evidence"),
    "run_and_record_evidence": (".verification", "run_and_record_evidence"),
    # sync
    "ENVELOPE_VERSION": (".sync", "ENVELOPE_VERSION"),
    "SyncEnvelopeError": (".sync", "SyncEnvelopeError"),
    "SyncIntegrityError": (".sync", "SyncIntegrityError"),
    "SyncVersionError": (".sync", "SyncVersionError"),
    "apply_remote_snapshot": (".sync", "apply_remote_snapshot"),
    "backup_db_pre_sync": (".sync", "backup_db_pre_sync"),
    "export_snapshot": (".sync", "export_snapshot"),
    "export_snapshot_to_file": (".sync", "export_snapshot_to_file"),
    "import_snapshot_from_file": (".sync", "import_snapshot_from_file"),
    "validate_envelope": (".sync", "validate_envelope"),
    # watchdog
    "emit_stalled_task_events": (".watchdog", "emit_stalled_task_events"),
    "evaluate_instance_health": (".watchdog", "evaluate_instance_health"),
    "read_recent_summaries": (".watchdog", "read_recent_summaries"),
}

__all__ = sorted(_LAZY_EXPORTS.keys())


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name, __name__)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
