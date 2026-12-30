"""Lightweight plugin host (`core/plugins/`): manifest loading, enable/disable, and hook/gate/channel runner.

Zero external dependencies — Python 3.12 standard library only.
Uses PEP 562 lazy attribute loading (`__getattr__`) so importing one submodule
(e.g. `core.plugins.runner`) does not pull in unrelated modules like `lifecycle` or `doctor`.
"""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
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
    "PermissionApprovalRequiredError": (".lifecycle", "PermissionApprovalRequiredError"),
    "disable_plugin": (".lifecycle", "disable_plugin"),
    "install_plugin": (".lifecycle", "install_plugin"),
    "uninstall_plugin": (".lifecycle", "uninstall_plugin"),
    # manifest
    "CompatibilityResult": (".manifest", "CompatibilityResult"),
    "KNOWN_CONTRIBUTES_KEYS": (".manifest", "KNOWN_CONTRIBUTES_KEYS"),
    "KNOWN_TOP_LEVEL_FIELDS": (".manifest", "KNOWN_TOP_LEVEL_FIELDS"),
    "MANIFEST_FILENAME": (".manifest", "MANIFEST_FILENAME"),
    "MANIFEST_VERSION": (".manifest", "MANIFEST_VERSION"),
    "MAX_INPROC_TIMEOUT_MS": (".manifest", "MAX_INPROC_TIMEOUT_MS"),
    "MAX_SUBPROCESS_TIMEOUT_MS": (".manifest", "MAX_SUBPROCESS_TIMEOUT_MS"),
    "ManifestError": (".manifest", "ManifestError"),
    "PLUGIN_API_VERSION": (".manifest", "PLUGIN_API_VERSION"),
    "PLUGIN_ID_RE": (".manifest", "PLUGIN_ID_RE"),
    "PluginManifest": (".manifest", "PluginManifest"),
    "SEMVER_RE": (".manifest", "SEMVER_RE"),
    "SUPPORTED_CAPABILITIES": (".manifest", "SUPPORTED_CAPABILITIES"),
    "VALID_FAILURE_POLICIES": (".manifest", "VALID_FAILURE_POLICIES"),
    "VALID_RUNTIME_MODES": (".manifest", "VALID_RUNTIME_MODES"),
    "compute_plugin_tree_sha256": (".manifest", "compute_plugin_tree_sha256"),
    "evaluate_compatibility": (".manifest", "evaluate_compatibility"),
    "load_manifest": (".manifest", "load_manifest"),
    "parse_manifest": (".manifest", "parse_manifest"),
    "parse_version": (".manifest", "parse_version"),
    "validate_api_version_spec": (".manifest", "validate_api_version_spec"),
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
    "get_builtin_channel_inbound_dirs": (".registry", "get_builtin_channel_inbound_dirs"),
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
    "set_plugin_cursor": (".store", "set_plugin_cursor"),
    "upsert_plugin_record": (".store", "upsert_plugin_record"),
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
