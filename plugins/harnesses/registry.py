"""Pluggable Harness registry (zero `if harness == ...` branching in core hook).

Adding a new AI client requires only implementing `HarnessPlugin` and calling
`register_plugin(...)`.
"""

from __future__ import annotations

from typing import Any

from .antigravity import AntigravityPlugin
from .base import HarnessPlugin
from .claude import ClaudePlugin
from .codex import CodexPlugin
from .cursor import CursorPlugin

DEFAULT_PLUGIN_NAME = "antigravity"

_PLUGINS: dict[str, HarnessPlugin] = {}
_ALIASES: dict[str, str] = {}


def register_plugin(
    plugin: HarnessPlugin | type[HarnessPlugin],
    *,
    replace: bool = False,
) -> HarnessPlugin:
    """Register a HarnessPlugin instance or class under its canonical name and aliases."""
    inst = plugin() if isinstance(plugin, type) and issubclass(plugin, HarnessPlugin) else plugin
    if not isinstance(inst, HarnessPlugin):
        raise TypeError("plugin must be a HarnessPlugin instance or subclass")
    canonical = str(getattr(inst, "name", "") or "").strip().lower()
    if not canonical:
        raise ValueError("HarnessPlugin.name must be a non-empty string")
    if canonical in _PLUGINS and not replace:
        raise ValueError(f"Harness plugin already registered: {canonical!r}")

    if canonical in _PLUGINS and replace:
        unregister_plugin(canonical)

    _PLUGINS[canonical] = inst
    _ALIASES[canonical] = canonical
    for alias in getattr(inst, "aliases", ()) or ():
        key = str(alias or "").strip().lower()
        if not key:
            continue
        existing = _ALIASES.get(key)
        if existing and existing != canonical and not replace:
            raise ValueError(f"Alias {key!r} is already bound to plugin {existing!r}")
        _ALIASES[key] = canonical
    return inst


def unregister_plugin(name: str) -> bool:
    """Remove a registered plugin and all of its aliases."""
    key = str(name or "").strip().lower()
    canonical = _ALIASES.get(key, key)
    if canonical not in _PLUGINS:
        return False
    del _PLUGINS[canonical]
    for alias_key in [k for k, v in _ALIASES.items() if v == canonical]:
        del _ALIASES[alias_key]
    return True


def get_plugin(name: str) -> HarnessPlugin:
    """Resolve a registered plugin by canonical name or alias."""
    key = str(name or "").strip().lower()
    canonical = _ALIASES.get(key)
    if canonical is None or canonical not in _PLUGINS:
        raise ValueError(f"Unsupported harness plugin: {name!r}")
    return _PLUGINS[canonical]


def list_plugins() -> list[HarnessPlugin]:
    """Return all registered plugins ordered by `(detect_priority, name)`."""
    return sorted(_PLUGINS.values(), key=lambda p: (int(p.detect_priority), p.name))


def detect_plugin(
    raw: dict[str, Any] | None,
    cli_hint: str | None = None,
) -> HarnessPlugin:
    """Resolve the active HarnessPlugin from explicit CLI hint or plugin-owned payload matchers."""
    if cli_hint is not None and str(cli_hint).strip():
        return get_plugin(str(cli_hint))

    if isinstance(raw, dict):
        for plugin in list_plugins():
            if plugin.matches_payload(raw):
                return plugin

    if DEFAULT_PLUGIN_NAME in _PLUGINS:
        return _PLUGINS[DEFAULT_PLUGIN_NAME]
    plugins = list_plugins()
    if plugins:
        return plugins[0]
    raise RuntimeError("No harness plugins registered")


def _register_builtin_plugins() -> None:
    for cls in (AntigravityPlugin, CursorPlugin, CodexPlugin, ClaudePlugin):
        register_plugin(cls, replace=True)


_register_builtin_plugins()
