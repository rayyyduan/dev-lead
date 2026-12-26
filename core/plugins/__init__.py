"""Microkernel plugin runtime base (`core/plugins/`).

Zero external dependencies — Python 3.12 standard library only.
Uses PEP 562 lazy attribute loading (`__getattr__`) so importing one submodule
(e.g. `core.plugins.runner` or `core.plugins.ui_slots`) does not pull in unrelated
modules like `zipfile`, `lifecycle`, `doctor`, or `sync_runner`.
"""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # compat
    "CompatibilityResult": (".compat", "CompatibilityResult"),
    "KERNEL_VERSION": (".compat", "KERNEL_VERSION"),
    "MANIFEST_FILENAME": (".compat", "MANIFEST_FILENAME"),
    "MANIFEST_VERSION": (".compat", "MANIFEST_VERSION"),
    "MIN_READER_SCHEMA_VERSION": (".compat", "MIN_READER_SCHEMA_VERSION"),
    "PLUGIN_API_VERSION": (".compat", "PLUGIN_API_VERSION"),
    "SCHEMA_VERSION": (".compat", "SCHEMA_VERSION"),
    "SUPPORTED_CAPABILITIES": (".compat", "SUPPORTED_CAPABILITIES"),
    "compare_versions": (".compat", "compare_versions"),
    "evaluate_compatibility": (".compat", "evaluate_compatibility"),
    "match_version_range": (".compat", "match_version_range"),
    "parse_version": (".compat", "parse_version"),
    "resolve_compatible_version": (".compat", "resolve_compatible_version"),
    "validate_api_version_spec": (".compat", "validate_api_version_spec"),
    # doctor
    "doctor_plugins": (".doctor", "doctor_plugins"),
    # effects
    "PluginReadView": (".effects", "PluginReadView"),
    "SAFE_BASE_ENV_KEYS": (".effects", "SAFE_BASE_ENV_KEYS"),
    "WINDOWS_SAFE_BASE_ENV_KEYS": (".effects", "WINDOWS_SAFE_BASE_ENV_KEYS"),
    "WorkspaceTrustError": (".effects", "WorkspaceTrustError"),
    "apply_plugin_effects": (".effects", "apply_plugin_effects"),
    "build_sanitized_env": (".effects", "build_sanitized_env"),
    "verify_workspace_trust": (".effects", "verify_workspace_trust"),
    # lifecycle
    "DataDowngradeError": (".lifecycle", "DataDowngradeError"),
    "PermissionApprovalRequiredError": (".lifecycle", "PermissionApprovalRequiredError"),
    "PermissionEscalationError": (".lifecycle", "PermissionEscalationError"),
    "disable_plugin": (".lifecycle", "disable_plugin"),
    "downgrade_plugin": (".lifecycle", "downgrade_plugin"),
    "install_plugin": (".lifecycle", "install_plugin"),
    "uninstall_plugin": (".lifecycle", "uninstall_plugin"),
    "upgrade_plugin": (".lifecycle", "upgrade_plugin"),
    # manifest
    "KNOWN_CONTRIBUTES_KEYS": (".manifest", "KNOWN_CONTRIBUTES_KEYS"),
    "KNOWN_TOP_LEVEL_FIELDS": (".manifest", "KNOWN_TOP_LEVEL_FIELDS"),
    "MAX_INPROC_TIMEOUT_MS": (".manifest", "MAX_INPROC_TIMEOUT_MS"),
    "MAX_SUBPROCESS_TIMEOUT_MS": (".manifest", "MAX_SUBPROCESS_TIMEOUT_MS"),
    "ManifestError": (".manifest", "ManifestError"),
    "PLUGIN_ID_RE": (".manifest", "PLUGIN_ID_RE"),
    "PluginManifest": (".manifest", "PluginManifest"),
    "SEMVER_RE": (".manifest", "SEMVER_RE"),
    "VALID_FAILURE_POLICIES": (".manifest", "VALID_FAILURE_POLICIES"),
    "VALID_RUNTIME_MODES": (".manifest", "VALID_RUNTIME_MODES"),
    "compute_plugin_tree_sha256": (".manifest", "compute_plugin_tree_sha256"),
    "load_manifest": (".manifest", "load_manifest"),
    "parse_manifest": (".manifest", "parse_manifest"),
    "validate_config": (".manifest", "validate_config"),
    "validate_plugin_id": (".manifest", "validate_plugin_id"),
    # pump
    "DEFAULT_EVENT_BATCH_LIMIT": (".pump", "DEFAULT_EVENT_BATCH_LIMIT"),
    "DEFAULT_PATROL_INTERVAL_SEC": (".pump", "DEFAULT_PATROL_INTERVAL_SEC"),
    "PUMP_LOCK_FILENAME": (".pump", "PUMP_LOCK_FILENAME"),
    "pump_events": (".pump", "pump_events"),
    "run_patrols": (".pump", "run_patrols"),
    "run_plugin_action": (".pump", "run_plugin_action"),
    "trigger_async_pump": (".pump", "trigger_async_pump"),
    # registry
    "BUILTIN_NAMESPACE_PREFIX": (".registry", "BUILTIN_NAMESPACE_PREFIX"),
    "DEFAULT_BUILTIN_PLUGINS_DIR": (".registry", "DEFAULT_BUILTIN_PLUGINS_DIR"),
    "discover_plugins": (".registry", "discover_plugins"),
    "enable_plugin": (".registry", "enable_plugin"),
    "list_plugins": (".registry", "list_plugins"),
    "sync_plugins": (".registry", "sync_plugins"),
    "trust_workspace_plugin": (".registry", "trust_workspace_plugin"),
    # runner
    "CORE_RESERVED_COMMANDS": (".runner", "CORE_RESERVED_COMMANDS"),
    "MAX_REGEX_INPUT_CHARS": (".runner", "MAX_REGEX_INPUT_CHARS"),
    "MAX_STDOUT_BYTES": (".runner", "MAX_STDOUT_BYTES"),
    "MAX_SYNC_STDOUT_BYTES": (".runner", "MAX_SYNC_STDOUT_BYTES"),
    "RESERVED_CLI_COMMANDS": (".runner", "RESERVED_CLI_COMMANDS"),
    "evaluate_declarative_rules": (".runner", "evaluate_declarative_rules"),
    "evaluate_plugin_gates": (".runner", "evaluate_plugin_gates"),
    "invoke_with_projected_kwargs": (".runner", "invoke_with_projected_kwargs"),
    "matches_pre_tool_filter": (".runner", "matches_pre_tool_filter"),
    "run_cli_extension_command": (".runner", "run_cli_extension_command"),
    "run_inproc_python": (".runner", "run_inproc_python"),
    "run_subprocess_stdio": (".runner", "run_subprocess_stdio"),
    # staging
    "PluginKvMigrationView": (".staging", "PluginKvMigrationView"),
    # store
    "CIRCUIT_BASE_COOLDOWN_MS": (".store", "CIRCUIT_BASE_COOLDOWN_MS"),
    "CIRCUIT_FAILURE_THRESHOLD": (".store", "CIRCUIT_FAILURE_THRESHOLD"),
    "CIRCUIT_MAX_COOLDOWN_MS": (".store", "CIRCUIT_MAX_COOLDOWN_MS"),
    "MAX_KV_PLUGIN_BYTES": (".store", "MAX_KV_PLUGIN_BYTES"),
    "MAX_KV_VALUE_BYTES": (".store", "MAX_KV_VALUE_BYTES"),
    "PluginQuotaError": (".store", "PluginQuotaError"),
    "clear_plugin_ui_state": (".store", "clear_plugin_ui_state"),
    "delete_plugin_kv": (".store", "delete_plugin_kv"),
    "delete_plugin_record": (".store", "delete_plugin_record"),
    "export_plugin_kv_backup": (".store", "export_plugin_kv_backup"),
    "get_plugin_cursor": (".store", "get_plugin_cursor"),
    "get_plugin_kv": (".store", "get_plugin_kv"),
    "get_plugin_kv_max_schema_version": (".store", "get_plugin_kv_max_schema_version"),
    "get_plugin_kv_usage_bytes": (".store", "get_plugin_kv_usage_bytes"),
    "get_plugin_record": (".store", "get_plugin_record"),
    "is_plugin_circuit_open": (".store", "is_plugin_circuit_open"),
    "list_plugin_cursors": (".store", "list_plugin_cursors"),
    "list_plugin_kv": (".store", "list_plugin_kv"),
    "list_plugin_records": (".store", "list_plugin_records"),
    "purge_expired_ui_state": (".store", "purge_expired_ui_state"),
    "purge_plugin_tables": (".store", "purge_plugin_tables"),
    "put_plugin_kv": (".store", "put_plugin_kv"),
    "put_plugin_ui_state": (".store", "put_plugin_ui_state"),
    "query_ui_state_by_slot": (".store", "query_ui_state_by_slot"),
    "record_plugin_failure": (".store", "record_plugin_failure"),
    "record_plugin_success": (".store", "record_plugin_success"),
    "restore_plugin_kv_from_backup": (".store", "restore_plugin_kv_from_backup"),
    "set_plugin_cursor": (".store", "set_plugin_cursor"),
    "upsert_plugin_record": (".store", "upsert_plugin_record"),
    # sync_runner
    "DEFAULT_CAS_MAX_RETRIES": (".sync_runner", "DEFAULT_CAS_MAX_RETRIES"),
    "SYNC_CARD_ID": (".sync_runner", "SYNC_CARD_ID"),
    "assert_no_secret_config_keys": (".sync_runner", "assert_no_secret_config_keys"),
    "configure_sync_backend": (".sync_runner", "configure_sync_backend"),
    "get_sync_status": (".sync_runner", "get_sync_status"),
    "list_sync_backends": (".sync_runner", "list_sync_backends"),
    "probe_sync": (".sync_runner", "probe_sync"),
    "pull_sync": (".sync_runner", "pull_sync"),
    "push_sync": (".sync_runner", "push_sync"),
    "sync_now": (".sync_runner", "sync_now"),
    # ui_slots
    "SLOT_DECISION_META_ROW": (".ui_slots", "SLOT_DECISION_META_ROW"),
    "SLOT_DRAWER_TAB": (".ui_slots", "SLOT_DRAWER_TAB"),
    "SLOT_OVERVIEW_CARD": (".ui_slots", "SLOT_OVERVIEW_CARD"),
    "SLOT_TOPBAR_BADGE": (".ui_slots", "SLOT_TOPBAR_BADGE"),
    "build_plugin_slots": (".ui_slots", "build_plugin_slots"),
    "empty_plugin_slots": (".ui_slots", "empty_plugin_slots"),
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
