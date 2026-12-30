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


def ensure_extension_loaded(capability: str) -> bool:
    """Ask the Layer 1 manifest-driven plugin host to activate `capability` if available."""
    try:
        from .plugins.runner import activate_extension_capability

        return bool(activate_extension_capability(capability))
    except Exception as exc:
        print(f"[dev-lead:extensions] failed to load capability {capability!r}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return False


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
    "get_recall_provider",
    "get_session_provider",
    "get_sync_provider",
    "register_recall_provider",
    "register_session_provider",
    "register_sync_provider",
    "register_turn_guard_provider",
    "require_recall_provider",
    "require_session_provider",
    "require_sync_provider",
    "unregister_recall_provider",
    "unregister_session_provider",
    "unregister_sync_provider",
    "unregister_turn_guard_provider",
]
