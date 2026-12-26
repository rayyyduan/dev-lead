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
    "ERROR_DECISION_REQUIRED": (".errors", "ERROR_DECISION_REQUIRED"),
    "ERROR_EVIDENCE_MISSING": (".errors", "ERROR_EVIDENCE_MISSING"),
    "ERROR_INVALID_STATE_TRANSITION": (".errors", "ERROR_INVALID_STATE_TRANSITION"),
    "ERROR_LEASE_CONFLICT": (".errors", "ERROR_LEASE_CONFLICT"),
    "ERROR_LEASE_EXPIRED": (".errors", "ERROR_LEASE_EXPIRED"),
    "ERROR_POLICY_DENIED": (".errors", "ERROR_POLICY_DENIED"),
    "GateSecurityError": (".errors", "GateSecurityError"),
    "KernelError": (".errors", "KernelError"),
    "classify_error_code": (".errors", "classify_error_code"),
    # context_builder
    "DEFAULT_TOKEN_BUDGET": (".context_builder", "DEFAULT_TOKEN_BUDGET"),
    "build_recovery_context": (".context_builder", "build_recovery_context"),
    "estimate_tokens": (".context_builder", "estimate_tokens"),
    # gate
    "evaluate_pre_tool_use": (".gate", "evaluate_pre_tool_use"),
    # layers
    "collect_rule_layers": (".layers", "collect_rule_layers"),
    "load_local_rules": (".layers", "load_local_rules"),
    "load_machine_projects": (".layers", "load_machine_projects"),
    "load_project_rules": (".layers", "load_project_rules"),
    "load_repo_rules": (".layers", "load_repo_rules"),
    "read_bounded_text": (".layers", "read_bounded_text"),
    "resolve_git_roots": (".layers", "resolve_git_roots"),
    "resolve_host_id": (".layers", "resolve_host_id"),
    "resolve_project_id": (".layers", "resolve_project_id"),
    # memory
    "DEFAULT_MEMORY_LIMIT": (".memory", "DEFAULT_MEMORY_LIMIT"),
    "DEFAULT_MEMORY_TOKEN_BUDGET": (".memory", "DEFAULT_MEMORY_TOKEN_BUDGET"),
    "add_memory": (".memory", "add_memory"),
    "audit_memories": (".memory", "audit_memories"),
    "distill_task_memory": (".memory", "distill_task_memory"),
    "forget_memory": (".memory", "forget_memory"),
    "get_memory": (".memory", "get_memory"),
    "list_memories": (".memory", "list_memories"),
    "promote_memory": (".memory", "promote_memory"),
    "reject_memory": (".memory", "reject_memory"),
    "search_memories": (".memory", "search_memories"),
    "supersede_memory": (".memory", "supersede_memory"),
    "tokenize_for_fts": (".memory", "tokenize_for_fts"),
    # memory_guard
    "MAX_MEMORY_TOKENS": (".memory_guard", "MAX_MEMORY_TOKENS"),
    "compute_content_hash": (".memory_guard", "compute_content_hash"),
    "detect_memory_candidates": (".memory_guard", "detect_memory_candidates"),
    "detect_sensitive_secret": (".memory_guard", "detect_sensitive_secret"),
    "estimate_memory_tokens": (".memory_guard", "estimate_memory_tokens"),
    "evaluate_consolidation_gate": (".memory_guard", "evaluate_consolidation_gate"),
    "find_tombstone_hit": (".memory_guard", "find_tombstone_hit"),
    "mark_consolidated": (".memory_guard", "mark_consolidated"),
    "normalize_memory_content": (".memory_guard", "normalize_memory_content"),
    "record_tombstone": (".memory_guard", "record_tombstone"),
    "redact_sensitive_text": (".memory_guard", "redact_sensitive_text"),
    "validate_memory_write": (".memory_guard", "validate_memory_write"),
    # transcript_search
    "extract_date_window": (".transcript_search", "extract_date_window"),
    "extract_query_terms": (".transcript_search", "extract_query_terms"),
    "parse_local_date_ms": (".transcript_search", "parse_local_date_ms"),
    "precheck_recall": (".transcript_search", "precheck_recall"),
    "read_transcript_context": (".transcript_search", "read_transcript_context"),
    "render_recall_pointers": (".transcript_search", "render_recall_pointers"),
    "search_transcripts": (".transcript_search", "search_transcripts"),
    "sync_transcript_file": (".transcript_search", "sync_transcript_file"),
    # library & read_state
    "ERROR_REVISION_CONFLICT": (".read_state", "ERROR_REVISION_CONFLICT"),
    "collect_diagnostic_bundle": (".library", "collect_diagnostic_bundle"),
    "get_read_state": (".read_state", "get_read_state"),
    "list_library_items": (".library", "list_library_items"),
    "list_read_states": (".read_state", "list_read_states"),
    "redact_secrets": (".library", "redact_secrets"),
    "save_read_state": (".read_state", "save_read_state"),
    "tidy_workspace": (".library", "tidy_workspace"),
    # policy
    "POLICY_ACTIONS": (".policy", "POLICY_ACTIONS"),
    "evaluate_policy": (".policy", "evaluate_policy"),
    "infer_policy_action": (".policy", "infer_policy_action"),
    "merge_policies": (".policy", "merge_policies"),
    "parse_policy_document": (".policy", "parse_policy_document"),
    # service
    "DevLeadServiceServer": (".service", "DevLeadServiceServer"),
    "query_service_status": (".service", "query_service_status"),
    "send_service_request": (".service", "send_service_request"),
    "serve_forever": (".service", "serve_forever"),
    "socket_path_for": (".service", "socket_path_for"),
    "stop_service": (".service", "stop_service"),
    # sessions_pa
    "archive_done_sessions": (".sessions_pa", "archive_done_sessions"),
    "call_conversation_service": (".sessions_pa", "call_conversation_service"),
    "handoff_session": (".sessions_pa", "handoff_session"),
    "list_host_conversations": (".sessions_pa", "list_host_conversations"),
    "list_sessions_panorama": (".sessions_pa", "list_sessions_panorama"),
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
    # hub, outbox_sync, notifications
    "DevLeadHubServer": (".hub", "DevLeadHubServer"),
    "HubStateStore": (".hub", "HubStateStore"),
    "ensure_hub_token": (".hub", "ensure_hub_token"),
    "open_hub_db": (".hub", "open_hub_db"),
    "serve_hub_forever": (".hub", "serve_hub_forever"),
    "apply_pulled_events": (".outbox_sync", "apply_pulled_events"),
    "get_hub_domain_config": (".outbox_sync", "get_hub_domain_config"),
    "hub_lease_acquire": (".outbox_sync", "hub_lease_acquire"),
    "hub_lease_release": (".outbox_sync", "hub_lease_release"),
    "hub_lease_renew": (".outbox_sync", "hub_lease_renew"),
    "hub_status": (".outbox_sync", "hub_status"),
    "pull_events": (".outbox_sync", "pull_events"),
    "push_outbox": (".outbox_sync", "push_outbox"),
    "resolve_effective_domain": (".outbox_sync", "resolve_effective_domain"),
    "sanitize_outbox_event": (".outbox_sync", "sanitize_outbox_event"),
    "set_hub_domain_config": (".outbox_sync", "set_hub_domain_config"),
    "sync_with_hub": (".outbox_sync", "sync_with_hub"),
    "list_notifications": (".notifications", "list_notifications"),
    "process_hub_event_for_notifications": (".notifications", "process_hub_event_for_notifications"),
    "record_notification": (".notifications", "record_notification"),
    "withdraw_notifications": (".notifications", "withdraw_notifications"),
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
