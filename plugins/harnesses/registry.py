"""Pluggable Harness registry backed dynamically by `plugins/builtin/harness-*/` manifests.

Preserves the Layer 2 public facade (`register_plugin`, `unregister_plugin`,
`get_plugin`, `list_plugins`, `detect_plugin`) while supporting dynamic
discovery from builtin/user `dev-lead-plugin.json` manifests and runtime
injection of custom clients.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from core.utils import invalidate_harness_cache, register_harness_spec_provider

from .base import DEFAULT_HARNESS_ID, HarnessPlugin, default_badge_spec
from .loader import (
    MANIFEST_FILENAME,
    discover_harness_manifests,
    instantiate_harness_from_contrib,
)

DEFAULT_PLUGIN_NAME = DEFAULT_HARNESS_ID

_PLUGINS: dict[str, HarnessPlugin] = {}
_ALIASES: dict[str, str] = {}
_PINNED_NAMES: set[str] = set()
_USER_LOADED_NAMES: set[str] = set()
_LAST_USER_SIG: tuple[str, tuple[tuple[str, int, int], ...]] | None = None


def _resolve_active_home(home: str | Path | None = None) -> Path | None:
    if home is not None and str(home).strip():
        return Path(str(home).strip()).expanduser().resolve()
    env_home = os.environ.get("DEV_LEAD_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return None


def _compute_user_plugins_sig(home_path: Path | None) -> tuple[str, tuple[tuple[str, int, int], ...]]:
    if home_path is None:
        return ("", ())
    user_dir = home_path / "plugins"
    if not user_dir.is_dir():
        return (str(home_path), ())
    sig_items: list[tuple[str, int, int]] = []
    try:
        for child in sorted(user_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir() or child.name.startswith("."):
                continue
            mf = child / MANIFEST_FILENAME
            if mf.is_file():
                try:
                    st = mf.stat()
                    sig_items.append((child.name, int(st.st_mtime_ns), int(st.st_size)))
                except OSError:
                    continue
    except OSError:
        return (str(home_path), ())
    return (str(home_path), tuple(sig_items))


def _remove_plugin_internal(canonical: str) -> None:
    if canonical in _PLUGINS:
        del _PLUGINS[canonical]
    for alias_key in [k for k, v in _ALIASES.items() if v == canonical]:
        del _ALIASES[alias_key]


def _sync_user_plugins(home: str | Path | None = None) -> None:
    """Lazily sync `inproc_python` user-layer harness plugins under `<home>/plugins/`."""
    global _LAST_USER_SIG
    home_path = _resolve_active_home(home)
    sig = _compute_user_plugins_sig(home_path)
    if sig == _LAST_USER_SIG:
        return

    for old_name in list(_USER_LOADED_NAMES):
        if old_name not in _PINNED_NAMES:
            _remove_plugin_internal(old_name)
    _USER_LOADED_NAMES.clear()
    _LAST_USER_SIG = sig

    if home_path is None or not sig[1]:
        invalidate_harness_cache()
        return

    contribs = discover_harness_manifests(home=home_path, include_user=True)
    for contrib in contribs:
        if contrib.get("layer") != "user":
            continue
        hid = str(contrib.get("harnessId") or "").strip().lower()
        if not hid or hid in _PINNED_NAMES or hid in _PLUGINS:
            continue
        try:
            inst = instantiate_harness_from_contrib(contrib)
        except Exception:
            continue
        if inst is None:
            continue
        canonical = str(getattr(inst, "name", "") or hid).strip().lower()
        if not canonical or canonical in _PINNED_NAMES or canonical in _PLUGINS:
            continue
        _PLUGINS[canonical] = inst
        _ALIASES[canonical] = canonical
        for alias in (*getattr(inst, "aliases", ()), *(contrib.get("aliases") or [])):
            key = str(alias or "").strip().lower()
            if key and key not in _ALIASES:
                _ALIASES[key] = canonical
        _USER_LOADED_NAMES.add(canonical)
    invalidate_harness_cache()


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
    _PINNED_NAMES.add(canonical)
    _USER_LOADED_NAMES.discard(canonical)
    for alias in getattr(inst, "aliases", ()) or ():
        key = str(alias or "").strip().lower()
        if not key:
            continue
        existing = _ALIASES.get(key)
        if existing and existing != canonical and not replace:
            raise ValueError(f"Alias {key!r} is already bound to plugin {existing!r}")
        _ALIASES[key] = canonical
    invalidate_harness_cache()
    return inst


def unregister_plugin(name: str) -> bool:
    """Remove a registered plugin and all of its aliases."""
    key = str(name or "").strip().lower()
    canonical = _ALIASES.get(key, key)
    if canonical not in _PLUGINS:
        return False
    _remove_plugin_internal(canonical)
    _PINNED_NAMES.discard(canonical)
    _USER_LOADED_NAMES.discard(canonical)
    invalidate_harness_cache()
    return True


def get_plugin(name: str, *, home: str | Path | None = None) -> HarnessPlugin:
    """Resolve a registered plugin by canonical name or alias."""
    key = str(name or "").strip().lower()
    canonical = _ALIASES.get(key)
    if canonical is not None and canonical in _PINNED_NAMES and canonical in _PLUGINS:
        return _PLUGINS[canonical]
    _sync_user_plugins(home=home)
    canonical = _ALIASES.get(key)
    if canonical is None or canonical not in _PLUGINS:
        raise ValueError(f"Unsupported harness plugin: {name!r}")
    return _PLUGINS[canonical]


def list_plugins(*, home: str | Path | None = None) -> list[HarnessPlugin]:
    """Return all registered plugins ordered by `(detect_priority, name)`."""
    _sync_user_plugins(home=home)
    return sorted(_PLUGINS.values(), key=lambda p: (int(p.detect_priority), p.name))


def detect_plugin(
    raw: dict[str, Any] | None,
    cli_hint: str | None = None,
    *,
    home: str | Path | None = None,
) -> HarnessPlugin:
    """Resolve the active HarnessPlugin from explicit CLI hint or plugin-owned payload matchers."""
    if cli_hint is not None and str(cli_hint).strip():
        return get_plugin(str(cli_hint), home=home)
    _sync_user_plugins(home=home)

    if isinstance(raw, dict):
        for plugin in list_plugins(home=home):
            if plugin.matches_payload(raw):
                return plugin

    if DEFAULT_PLUGIN_NAME in _PLUGINS:
        return _PLUGINS[DEFAULT_PLUGIN_NAME]
    plugins = list_plugins(home=home)
    if plugins:
        return plugins[0]
    raise RuntimeError("No harness plugins registered")


def _normalize_contrib_metadata(contrib: dict[str, Any]) -> dict[str, Any]:
    hid = str(contrib.get("harnessId") or "").strip().lower()
    raw_badge = contrib.get("badge") if isinstance(contrib.get("badge"), dict) else {}
    if raw_badge:
        bid = str(raw_badge.get("id") or hid).strip().lower()
        label = str(raw_badge.get("label") or "")
        tone = str(raw_badge.get("tone") or "custom").strip() or "custom"
        show = bool(raw_badge.get("show", bool(label)))
        badge = {"id": bid, "label": label, "tone": tone, "show": show}
    else:
        badge = default_badge_spec(hid)

    raw_ts = contrib.get("transportSpec") if isinstance(contrib.get("transportSpec"), dict) else {}
    ts = dict(raw_ts) if raw_ts else {"mode": "inbox_queued", "defaultDelivery": "inbox_queued"}
    ts.setdefault("mode", "inbox_queued")
    ts.setdefault("defaultDelivery", ts["mode"])

    aliases = [
        str(a).strip().lower()
        for a in (contrib.get("aliases") if isinstance(contrib.get("aliases"), list) else [])
        if isinstance(a, str) and a.strip()
    ]
    detect_prio = int(contrib.get("detectPriority", 50)) if isinstance(contrib.get("detectPriority"), int) else 50
    install_meta = dict(contrib.get("installMeta")) if isinstance(contrib.get("installMeta"), dict) else {}
    install_order = contrib.get("installOrder", install_meta.get("installOrder", detect_prio))
    return {
        "harnessId": hid,
        "aliases": aliases,
        "detectPriority": detect_prio,
        "installOrder": int(install_order) if isinstance(install_order, int) else detect_prio,
        "badge": badge,
        "transportSpec": ts,
        "installMeta": install_meta,
        "capabilities": {
            "supports_katex": False,
            "supports_user_markdown": False,
            "supports_token_count": False,
            "supports_compact_event": False,
            "supports_native_session_api": False,
            "supports_pre_tool_use_matcher": False,
            "delivery_mode": str(ts.get("defaultDelivery") or ts.get("mode") or "inbox_queued"),
        },
        "pluginId": str(contrib.get("pluginId") or ""),
    }


def list_harness_specs(
    *,
    home: str | Path | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, dict[str, Any]]:
    """Build declarative harness metadata map (read-only) from live registry, manifests, and SQLite."""
    active_home = _resolve_active_home(home)
    _sync_user_plugins(home=active_home)

    specs: dict[str, dict[str, Any]] = {}
    for plugin in list_plugins(home=active_home):
        meta = plugin.harness_metadata()
        specs[meta["harnessId"]] = meta

    # Include manifest-only (e.g. declarative/subprocess) harness plugins from builtin & user layers.
    for contrib in discover_harness_manifests(home=active_home, include_user=True):
        hid = contrib["harnessId"]
        if hid and hid not in specs:
            specs[hid] = _normalize_contrib_metadata(contrib)

    # Merge enabled harness plugins from SQLite `plugins` index (pure read-only, v1 DB safe).
    if conn is not None:
        try:
            rows = conn.execute("SELECT id, status, manifest_json FROM plugins").fetchall()
        except sqlite3.OperationalError:
            rows = []
        disabled_plugin_ids: set[str] = set()
        for row in rows:
            pid = str(row["id"] or "").strip()
            status = str(row["status"] or "").strip()
            if status in ("disabled", "incompatible", "untrusted"):
                disabled_plugin_ids.add(pid)
                continue
            if status not in ("enabled", "enabled_degraded"):
                continue
            try:
                manifest = json.loads(row["manifest_json"] or "{}")
            except json.JSONDecodeError:
                continue
            contributes = manifest.get("contributes") if isinstance(manifest, dict) else None
            raw_list = contributes.get("harnesses") if isinstance(contributes, dict) else None
            if isinstance(raw_list, dict):
                raw_list = [raw_list]
            if not isinstance(raw_list, list):
                continue
            for entry in raw_list:
                if not isinstance(entry, dict):
                    continue
                hid = str(entry.get("harnessId") or entry.get("id") or "").strip().lower()
                if hid and hid not in specs:
                    merged = dict(entry)
                    merged["pluginId"] = pid
                    specs[hid] = _normalize_contrib_metadata(merged)

        if disabled_plugin_ids:
            for hid in list(specs.keys()):
                pid = specs[hid].get("pluginId") or ""
                if pid in disabled_plugin_ids and hid not in _PINNED_NAMES:
                    del specs[hid]

    ordered = sorted(specs.values(), key=lambda m: (int(m.get("installOrder", 50)), int(m.get("detectPriority", 50)), m["harnessId"]))
    return {m["harnessId"]: m for m in ordered}


def get_harness_aliases(*, home: str | Path | None = None, conn: sqlite3.Connection | None = None) -> dict[str, str]:
    """Return lowercase alias -> canonical harnessId mapping from the unified registry."""
    specs = list_harness_specs(home=home, conn=conn)
    aliases: dict[str, str] = {}
    for hid, meta in specs.items():
        aliases[hid] = hid
        for alias in meta.get("aliases") or ():
            key = str(alias or "").strip().lower()
            if key and key not in aliases:
                aliases[key] = hid
    return aliases


def get_harness_metadata(
    name: str,
    *,
    home: str | Path | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    """Resolve declarative harness metadata by canonical id or alias."""
    key = str(name or "").strip().lower()
    if not key:
        return None
    specs = list_harness_specs(home=home, conn=conn)
    if key in specs:
        return specs[key]
    aliases = get_harness_aliases(home=home, conn=conn)
    canonical = aliases.get(key)
    return specs.get(canonical) if canonical else None


def _register_builtin_plugins() -> None:
    for contrib in discover_harness_manifests(include_user=False):
        inst = instantiate_harness_from_contrib(contrib)
        if inst is not None:
            register_plugin(inst, replace=True)


_register_builtin_plugins()
register_harness_spec_provider(list_harness_specs)
