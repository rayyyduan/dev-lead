"""Microkernel plugin runtime base (`core/plugins/`).

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

from .compat import (
    CompatibilityResult, KERNEL_VERSION, MANIFEST_FILENAME, MANIFEST_VERSION,
    MIN_READER_SCHEMA_VERSION, PLUGIN_API_VERSION, SCHEMA_VERSION,
    SUPPORTED_CAPABILITIES, compare_versions, evaluate_compatibility,
    match_version_range, parse_version, resolve_compatible_version,
    validate_api_version_spec,
)
from .doctor import doctor_plugins
from .effects import (
    PluginReadView, SAFE_BASE_ENV_KEYS, WINDOWS_SAFE_BASE_ENV_KEYS, WorkspaceTrustError,
    apply_plugin_effects, build_sanitized_env, verify_workspace_trust,
)
from .lifecycle import (
    DataDowngradeError, PermissionApprovalRequiredError, PermissionEscalationError,
    disable_plugin, downgrade_plugin, install_plugin, uninstall_plugin, upgrade_plugin,
)
from .manifest import (
    KNOWN_CONTRIBUTES_KEYS, KNOWN_TOP_LEVEL_FIELDS, MAX_INPROC_TIMEOUT_MS,
    MAX_SUBPROCESS_TIMEOUT_MS, ManifestError, PLUGIN_ID_RE,
    PluginManifest, SEMVER_RE, VALID_FAILURE_POLICIES, VALID_RUNTIME_MODES,
    compute_plugin_tree_sha256, load_manifest, parse_manifest, validate_config,
    validate_plugin_id,
)
from .pump import (
    DEFAULT_EVENT_BATCH_LIMIT, DEFAULT_PATROL_INTERVAL_SEC, PUMP_LOCK_FILENAME,
    pump_events, run_patrols, run_plugin_action, trigger_async_pump,
)
from .registry import (
    BUILTIN_NAMESPACE_PREFIX, DEFAULT_BUILTIN_PLUGINS_DIR, discover_plugins,
    enable_plugin, list_plugins, sync_plugins, trust_workspace_plugin,
)
from .runner import (
    CORE_RESERVED_COMMANDS, MAX_REGEX_INPUT_CHARS, MAX_STDOUT_BYTES,
    MAX_SYNC_STDOUT_BYTES, RESERVED_CLI_COMMANDS,
    evaluate_declarative_rules, evaluate_plugin_gates, invoke_with_projected_kwargs,
    matches_pre_tool_filter, run_cli_extension_command, run_inproc_python,
    run_subprocess_stdio,
)
from .staging import PluginKvMigrationView
from .store import (
    CIRCUIT_BASE_COOLDOWN_MS, CIRCUIT_FAILURE_THRESHOLD, CIRCUIT_MAX_COOLDOWN_MS,
    MAX_KV_PLUGIN_BYTES, MAX_KV_VALUE_BYTES, PluginQuotaError, clear_plugin_ui_state,
    delete_plugin_kv, delete_plugin_record, export_plugin_kv_backup, get_plugin_cursor,
    get_plugin_kv, get_plugin_kv_max_schema_version, get_plugin_kv_usage_bytes,
    get_plugin_record, is_plugin_circuit_open, list_plugin_cursors, list_plugin_kv,
    list_plugin_records, purge_expired_ui_state, purge_plugin_tables, put_plugin_kv,
    put_plugin_ui_state, query_ui_state_by_slot, record_plugin_failure,
    record_plugin_success, restore_plugin_kv_from_backup, set_plugin_cursor,
    upsert_plugin_record,
)
from .sync_runner import (
    DEFAULT_CAS_MAX_RETRIES, SYNC_CARD_ID, assert_no_secret_config_keys,
    configure_sync_backend, get_sync_status, list_sync_backends,
    probe_sync, pull_sync, push_sync, sync_now,
)
from .ui_slots import (
    SLOT_DECISION_META_ROW, SLOT_DRAWER_TAB, SLOT_OVERVIEW_CARD, SLOT_TOPBAR_BADGE,
    build_plugin_slots, empty_plugin_slots,
)

__all__ = [
    "BUILTIN_NAMESPACE_PREFIX", "CIRCUIT_BASE_COOLDOWN_MS", "CIRCUIT_FAILURE_THRESHOLD",
    "CIRCUIT_MAX_COOLDOWN_MS", "CORE_RESERVED_COMMANDS", "CompatibilityResult",
    "DEFAULT_BUILTIN_PLUGINS_DIR", "DEFAULT_CAS_MAX_RETRIES", "DEFAULT_EVENT_BATCH_LIMIT",
    "DEFAULT_PATROL_INTERVAL_SEC", "DataDowngradeError", "KERNEL_VERSION",
    "KNOWN_CONTRIBUTES_KEYS", "KNOWN_TOP_LEVEL_FIELDS", "MANIFEST_FILENAME",
    "MANIFEST_VERSION", "MAX_INPROC_TIMEOUT_MS", "MAX_KV_PLUGIN_BYTES", "MAX_KV_VALUE_BYTES",
    "MAX_REGEX_INPUT_CHARS", "MAX_STDOUT_BYTES", "MAX_SUBPROCESS_TIMEOUT_MS",
    "MAX_SYNC_STDOUT_BYTES", "MIN_READER_SCHEMA_VERSION",
    "ManifestError", "PLUGIN_API_VERSION", "PLUGIN_ID_RE", "PUMP_LOCK_FILENAME",
    "PermissionApprovalRequiredError", "PermissionEscalationError",
    "PluginKvMigrationView", "PluginManifest", "PluginQuotaError", "PluginReadView",
    "RESERVED_CLI_COMMANDS", "SAFE_BASE_ENV_KEYS", "SCHEMA_VERSION", "SEMVER_RE",
    "SLOT_DECISION_META_ROW", "SLOT_DRAWER_TAB", "SLOT_OVERVIEW_CARD", "SLOT_TOPBAR_BADGE",
    "SUPPORTED_CAPABILITIES", "SYNC_CARD_ID", "VALID_FAILURE_POLICIES", "VALID_RUNTIME_MODES",
    "WINDOWS_SAFE_BASE_ENV_KEYS", "WorkspaceTrustError", "apply_plugin_effects", "assert_no_secret_config_keys",
    "build_plugin_slots", "build_sanitized_env", "clear_plugin_ui_state", "compare_versions",
    "compute_plugin_tree_sha256", "configure_sync_backend", "delete_plugin_kv",
    "delete_plugin_record", "disable_plugin", "discover_plugins", "doctor_plugins",
    "downgrade_plugin", "empty_plugin_slots", "enable_plugin", "evaluate_compatibility",
    "evaluate_declarative_rules", "evaluate_plugin_gates", "export_plugin_kv_backup",
    "get_plugin_cursor", "get_plugin_kv", "get_plugin_kv_max_schema_version",
    "get_plugin_kv_usage_bytes", "get_plugin_record", "get_sync_status", "install_plugin",
    "invoke_with_projected_kwargs", "is_plugin_circuit_open", "list_plugin_cursors",
    "list_plugin_kv", "list_plugin_records", "list_plugins", "list_sync_backends",
    "load_manifest", "match_version_range", "matches_pre_tool_filter", "parse_manifest",
    "parse_version", "probe_sync", "pull_sync", "pump_events", "purge_expired_ui_state",
    "purge_plugin_tables", "push_sync", "put_plugin_kv", "put_plugin_ui_state",
    "query_ui_state_by_slot", "record_plugin_failure", "record_plugin_success",
    "resolve_compatible_version", "restore_plugin_kv_from_backup", "run_cli_extension_command",
    "run_inproc_python", "run_patrols", "run_plugin_action", "run_subprocess_stdio",
    "set_plugin_cursor", "sync_now", "sync_plugins", "trigger_async_pump",
    "trust_workspace_plugin", "uninstall_plugin", "upgrade_plugin",
    "upsert_plugin_record", "validate_api_version_spec", "validate_config",
    "validate_plugin_id", "verify_workspace_trust",
]
