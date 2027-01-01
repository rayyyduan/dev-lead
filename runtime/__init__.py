"""Layer 2 protocol gateways, resident service, CLI/MCP entrypoints, message center, and plugin host.

Uses PEP 562 lazy attribute loading (`__getattr__`) so importing `runtime` stays lightweight
while registering lazy runtime providers into Layer 1 (`core.extensions`) via dependency inversion.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import importlib
from typing import Any

from core.extensions import (
    register_async_pump_trigger,
    register_extension_activator,
    register_gate_exempt_commands_provider,
    register_health_evaluator,
    register_home_non_instance_provider,
    register_plugin_gate_evaluator,
    register_recent_summaries_reader,
)


def _lazy_activate_extension_capability(capability: str) -> bool:
    from .plugins.runner import activate_extension_capability

    return activate_extension_capability(capability)


def _lazy_evaluate_plugin_gates(conn: Any, home: Any, event: dict[str, Any]) -> dict[str, Any]:
    from .plugins.runner import evaluate_plugin_gates

    return evaluate_plugin_gates(conn, home, event)


def _lazy_trigger_async_pump(home: Any, *, conn: Any = None) -> bool:
    from .plugins.pump import trigger_async_pump

    return trigger_async_pump(home, conn=conn)


def _lazy_evaluate_instance_health(conn: Any, home: Any, lead_name: str, **kwargs: Any) -> dict[str, Any]:
    from .watchdog import evaluate_instance_health

    return evaluate_instance_health(conn, home, lead_name, **kwargs)


def _lazy_read_recent_summaries(home: Any, lead_name: str, limit: int = 4) -> list[dict[str, Any]]:
    from .watchdog import read_recent_summaries

    return read_recent_summaries(home, lead_name, limit=limit)


def _lazy_builtin_channel_inbound_dirs() -> frozenset[str]:
    from .plugins.registry import get_builtin_channel_inbound_dirs

    return get_builtin_channel_inbound_dirs()


def _lazy_builtin_channel_exempt_commands() -> tuple[tuple[str, ...], ...]:
    from .plugins.channel_meta import get_builtin_channel_exempt_commands

    return get_builtin_channel_exempt_commands()


def register_runtime_providers() -> None:
    """Idempotently register Layer 2 runtime providers into Layer 1 `core.extensions`."""
    register_extension_activator(_lazy_activate_extension_capability)
    register_plugin_gate_evaluator(_lazy_evaluate_plugin_gates)
    register_async_pump_trigger(_lazy_trigger_async_pump)
    register_health_evaluator(_lazy_evaluate_instance_health)
    register_recent_summaries_reader(_lazy_read_recent_summaries)
    register_home_non_instance_provider(_lazy_builtin_channel_inbound_dirs)
    register_gate_exempt_commands_provider(_lazy_builtin_channel_exempt_commands)


register_runtime_providers()

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # service
    "DevLeadServiceServer": (".service", "DevLeadServiceServer"),
    "query_service_status": (".service", "query_service_status"),
    "send_service_request": (".service", "send_service_request"),
    "serve_forever": (".service", "serve_forever"),
    "socket_path_for": (".service", "socket_path_for"),
    "stop_service": (".service", "stop_service"),
    # router
    "dispatch_to_lead": (".router", "dispatch_to_lead"),
    "handoff": (".router", "handoff"),
    "intake": (".router", "intake"),
    "intake_in_tx": (".router", "intake_in_tx"),
    # snapshots
    "build_decisions_snapshot": (".snapshots", "build_decisions_snapshot"),
    "build_overview_snapshot": (".snapshots", "build_overview_snapshot"),
    # notifications
    "list_notifications": (".notifications", "list_notifications"),
    "process_hub_event_for_notifications": (".notifications", "process_hub_event_for_notifications"),
    "record_notification": (".notifications", "record_notification"),
    "withdraw_notifications": (".notifications", "withdraw_notifications"),
    # watchdog
    "emit_stalled_task_events": (".watchdog", "emit_stalled_task_events"),
    "evaluate_instance_health": (".watchdog", "evaluate_instance_health"),
    "read_recent_summaries": (".watchdog", "read_recent_summaries"),
    # mcp_server
    "DevLeadMCPServer": (".mcp_server", "DevLeadMCPServer"),
}

__all__ = sorted({"register_runtime_providers", *_LAZY_EXPORTS.keys()})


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
