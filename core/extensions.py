"""Layer 1 dependency-inversion registries for optional extensions and host providers.

Keeps `core/` strictly unidirectional (never imports `plugins/`, `hooks/`, or `runtime/`):
upper layers (`hooks/service_runner.py`, `hooks/mcp_runner.py`, or manifest-activated
extension packs) register concrete providers here; `core/` only consumes the interfaces.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import sys
import threading
from typing import Any, Callable

from .errors import ERROR_PLUGIN_UNAVAILABLE, KernelError

DEFAULT_IDLE_MINUTES = 30
DEFAULT_TRANSCRIPT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_TRANSCRIPT_TIME_BUDGET_MS = 50
DEFAULT_POINTER_TOKEN_BUDGET = 400

_LOCK = threading.RLock()
_SESSION_PROVIDER: Any = None
_SYNC_PROVIDER: Any = None
_RECALL_PROVIDER: Any = None
_TURN_GUARD_FACTORY: Callable[[], Any] | None = None
_DEFAULT_TURN_TRACKER: Any = None
_EXTENSION_ACTIVATOR: Callable[[str], bool] | None = None
_PLUGIN_GATE_EVALUATOR: Callable[..., dict[str, Any]] | None = None
_ASYNC_PUMP_TRIGGER: Callable[..., bool] | None = None
_HEALTH_EVALUATOR: Callable[..., dict[str, Any]] | None = None
_RECENT_SUMMARIES_READER: Callable[..., list[dict[str, Any]]] | None = None
_HOME_NON_INSTANCE_PROVIDER: Callable[[], Any] | None = None
_GATE_EXEMPT_COMMANDS_PROVIDER: Callable[[], Any] | None = None


def register_extension_activator(activator: Callable[[str], bool]) -> None:
    """Register the runtime manifest-driven extension activator (Layer 2 -> Layer 1)."""
    global _EXTENSION_ACTIVATOR
    with _LOCK:
        _EXTENSION_ACTIVATOR = activator


def unregister_extension_activator() -> None:
    global _EXTENSION_ACTIVATOR
    with _LOCK:
        _EXTENSION_ACTIVATOR = None


def get_extension_activator() -> Callable[[str], bool] | None:
    with _LOCK:
        return _EXTENSION_ACTIVATOR


def ensure_extension_loaded(capability: str) -> bool:
    """Ask the registered runtime plugin host to activate `capability` if available."""
    with _LOCK:
        activator = _EXTENSION_ACTIVATOR
    if not callable(activator):
        return False
    try:
        return bool(activator(capability))
    except Exception as exc:
        print(f"[dev-lead:extensions] failed to load capability {capability!r}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return False


# -- Plugin gate evaluator (optional, registered by runtime/plugins) -------

def register_plugin_gate_evaluator(evaluator: Callable[..., dict[str, Any]]) -> None:
    """Register the runtime plugin gate evaluator consumed after the 4 core hard gates."""
    global _PLUGIN_GATE_EVALUATOR
    with _LOCK:
        _PLUGIN_GATE_EVALUATOR = evaluator


def unregister_plugin_gate_evaluator() -> None:
    global _PLUGIN_GATE_EVALUATOR
    with _LOCK:
        _PLUGIN_GATE_EVALUATOR = None


def get_plugin_gate_evaluator() -> Callable[..., dict[str, Any]] | None:
    with _LOCK:
        return _PLUGIN_GATE_EVALUATOR


# -- Async event pump trigger (optional, registered by runtime/plugins) ----

def register_async_pump_trigger(trigger: Callable[..., bool]) -> None:
    """Register the post-commit async event pump trigger (Layer 2 -> Layer 1)."""
    global _ASYNC_PUMP_TRIGGER
    with _LOCK:
        _ASYNC_PUMP_TRIGGER = trigger


def unregister_async_pump_trigger() -> None:
    global _ASYNC_PUMP_TRIGGER
    with _LOCK:
        _ASYNC_PUMP_TRIGGER = None


def trigger_async_pump_if_registered(home: Any, *, conn: Any = None) -> bool:
    """Fire the registered async event pump trigger if available; no-op in pure kernel mode."""
    with _LOCK:
        trigger = _ASYNC_PUMP_TRIGGER
    if not callable(trigger):
        return False
    try:
        return bool(trigger(home, conn=conn))
    except Exception:
        return False


# -- Watchdog health & summary providers (optional, registered by runtime) -

def register_health_evaluator(evaluator: Callable[..., dict[str, Any]]) -> None:
    """Register the runtime instance health evaluator (Layer 2 -> Layer 1)."""
    global _HEALTH_EVALUATOR
    with _LOCK:
        _HEALTH_EVALUATOR = evaluator


def unregister_health_evaluator() -> None:
    global _HEALTH_EVALUATOR
    with _LOCK:
        _HEALTH_EVALUATOR = None


def get_health_evaluator() -> Callable[..., dict[str, Any]] | None:
    with _LOCK:
        return _HEALTH_EVALUATOR


def register_recent_summaries_reader(reader: Callable[..., list[dict[str, Any]]]) -> None:
    """Register the runtime recent summary reader (Layer 2 -> Layer 1)."""
    global _RECENT_SUMMARIES_READER
    with _LOCK:
        _RECENT_SUMMARIES_READER = reader


def unregister_recent_summaries_reader() -> None:
    global _RECENT_SUMMARIES_READER
    with _LOCK:
        _RECENT_SUMMARIES_READER = None


def get_recent_summaries_reader() -> Callable[..., list[dict[str, Any]]] | None:
    with _LOCK:
        return _RECENT_SUMMARIES_READER


# -- Home non-instance entry provider (optional, registered by runtime) ----

def register_home_non_instance_provider(provider: Callable[[], Any]) -> None:
    """Register provider returning additional non-instance top-level home entries (e.g. channel inboundDir)."""
    global _HOME_NON_INSTANCE_PROVIDER
    with _LOCK:
        _HOME_NON_INSTANCE_PROVIDER = provider


def unregister_home_non_instance_provider() -> None:
    global _HOME_NON_INSTANCE_PROVIDER
    with _LOCK:
        _HOME_NON_INSTANCE_PROVIDER = None


def get_extra_non_instance_home_entries() -> frozenset[str]:
    """Return additional non-instance top-level home directory names registered by runtime."""
    with _LOCK:
        provider = _HOME_NON_INSTANCE_PROVIDER
    if not callable(provider):
        return frozenset()
    try:
        items = provider()
        if not items:
            return frozenset()
        return frozenset(str(item).strip().lower() for item in items if isinstance(item, str) and item.strip())
    except Exception:
        return frozenset()


# -- Gate exempt command prefixes provider (optional, registered by runtime) --

def register_gate_exempt_commands_provider(provider: Callable[[], Any]) -> None:
    """Register provider returning pure-communication CLI prefixes exempt from Gate 4 ext_ref_collision."""
    global _GATE_EXEMPT_COMMANDS_PROVIDER
    with _LOCK:
        _GATE_EXEMPT_COMMANDS_PROVIDER = provider


def unregister_gate_exempt_commands_provider() -> None:
    global _GATE_EXEMPT_COMMANDS_PROVIDER
    with _LOCK:
        _GATE_EXEMPT_COMMANDS_PROVIDER = None


def get_extra_gate_exempt_commands() -> tuple[tuple[str, ...], ...]:
    """Return normalized command-prefix tuples registered by runtime for Gate 4 exemption."""
    with _LOCK:
        provider = _GATE_EXEMPT_COMMANDS_PROVIDER
    if not callable(provider):
        return ()
    try:
        items = provider()
        if not items:
            return ()
        out: list[tuple[str, ...]] = []
        for raw in items:
            parts = raw.split() if isinstance(raw, str) else list(raw) if isinstance(raw, (list, tuple)) else []
            toks = tuple(str(p).strip().lower() for p in parts if isinstance(p, str) and str(p).strip())
            if toks:
                out.append(toks)
        return tuple(dict.fromkeys(out))
    except Exception:
        return ()


# -- Session PA provider ---------------------------------------------------

def register_session_provider(provider: Any) -> None:
    """Register the host session panorama/handoff/archive provider (Layer 2 -> Layer 1)."""
    global _SESSION_PROVIDER
    with _LOCK:
        _SESSION_PROVIDER = provider


def unregister_session_provider() -> None:
    global _SESSION_PROVIDER
    with _LOCK:
        _SESSION_PROVIDER = None


def get_session_provider(*, auto_load: bool = True) -> Any:
    with _LOCK:
        provider = _SESSION_PROVIDER
    if provider is None and auto_load:
        ensure_extension_loaded("session")
        with _LOCK:
            provider = _SESSION_PROVIDER
    return provider


def require_session_provider() -> Any:
    provider = get_session_provider(auto_load=True)
    if provider is None:
        raise KernelError(
            ERROR_PLUGIN_UNAVAILABLE,
            "Session PA provider is not registered; install or enable a host harness session extension.",
        )
    return provider


# -- Cloud Sync provider ---------------------------------------------------

def register_sync_provider(provider: Any) -> None:
    """Register the optional cloud sync engine provider (Layer 2 -> Layer 1)."""
    global _SYNC_PROVIDER
    with _LOCK:
        _SYNC_PROVIDER = provider


def unregister_sync_provider() -> None:
    global _SYNC_PROVIDER
    with _LOCK:
        _SYNC_PROVIDER = None


def get_sync_provider(*, auto_load: bool = True) -> Any:
    with _LOCK:
        provider = _SYNC_PROVIDER
    if provider is None and auto_load:
        ensure_extension_loaded("sync")
        with _LOCK:
            provider = _SYNC_PROVIDER
    return provider


def require_sync_provider() -> Any:
    provider = get_sync_provider(auto_load=True)
    if provider is None:
        raise KernelError(
            ERROR_PLUGIN_UNAVAILABLE,
            "Cloud sync extension is not registered.",
        )
    return provider


# -- Transcript Recall provider --------------------------------------------

def register_recall_provider(provider: Any) -> None:
    """Register the optional cross-session transcript recall provider (Layer 2 -> Layer 1)."""
    global _RECALL_PROVIDER
    with _LOCK:
        _RECALL_PROVIDER = provider


def unregister_recall_provider() -> None:
    global _RECALL_PROVIDER
    with _LOCK:
        _RECALL_PROVIDER = None


def get_recall_provider(*, auto_load: bool = True) -> Any:
    with _LOCK:
        provider = _RECALL_PROVIDER
    if provider is None and auto_load:
        ensure_extension_loaded("recall")
        with _LOCK:
            provider = _RECALL_PROVIDER
    return provider


def require_recall_provider() -> Any:
    provider = get_recall_provider(auto_load=True)
    if provider is None:
        raise KernelError(
            ERROR_PLUGIN_UNAVAILABLE,
            "Transcript recall extension is not registered.",
        )
    return provider


# -- Turn Guard provider (optional, never auto-loaded on PreToolUse hot path) --

def register_turn_guard_provider(
    factory: Callable[[], Any],
    *,
    default_tracker: Any = None,
) -> None:
    """Register the optional in-memory turn budget guard factory & default singleton."""
    global _TURN_GUARD_FACTORY, _DEFAULT_TURN_TRACKER
    with _LOCK:
        _TURN_GUARD_FACTORY = factory
        _DEFAULT_TURN_TRACKER = default_tracker if default_tracker is not None else factory()


def unregister_turn_guard_provider() -> None:
    global _TURN_GUARD_FACTORY, _DEFAULT_TURN_TRACKER
    with _LOCK:
        _TURN_GUARD_FACTORY = None
        _DEFAULT_TURN_TRACKER = None


def create_turn_tracker() -> Any:
    """Instantiate a new turn budget tracker if registered, or return None cleanly."""
    with _LOCK:
        factory = _TURN_GUARD_FACTORY
    return factory() if callable(factory) else None


def get_default_turn_tracker() -> Any:
    """Return the registered default turn budget tracker, or None when unregistered."""
    with _LOCK:
        return _DEFAULT_TURN_TRACKER


__all__ = [
    "DEFAULT_IDLE_MINUTES",
    "DEFAULT_POINTER_TOKEN_BUDGET",
    "DEFAULT_TRANSCRIPT_MAX_BYTES",
    "DEFAULT_TRANSCRIPT_TIME_BUDGET_MS",
    "create_turn_tracker",
    "ensure_extension_loaded",
    "get_default_turn_tracker",
    "get_extension_activator",
    "get_extra_gate_exempt_commands",
    "get_extra_non_instance_home_entries",
    "get_health_evaluator",
    "get_plugin_gate_evaluator",
    "get_recall_provider",
    "get_recent_summaries_reader",
    "get_session_provider",
    "get_sync_provider",
    "register_async_pump_trigger",
    "register_extension_activator",
    "register_gate_exempt_commands_provider",
    "register_health_evaluator",
    "register_home_non_instance_provider",
    "register_plugin_gate_evaluator",
    "register_recall_provider",
    "register_recent_summaries_reader",
    "register_session_provider",
    "register_sync_provider",
    "register_turn_guard_provider",
    "require_recall_provider",
    "require_session_provider",
    "require_sync_provider",
    "trigger_async_pump_if_registered",
    "unregister_async_pump_trigger",
    "unregister_extension_activator",
    "unregister_gate_exempt_commands_provider",
    "unregister_health_evaluator",
    "unregister_home_non_instance_provider",
    "unregister_plugin_gate_evaluator",
    "unregister_recall_provider",
    "unregister_recent_summaries_reader",
    "unregister_session_provider",
    "unregister_sync_provider",
    "unregister_turn_guard_provider",
]
