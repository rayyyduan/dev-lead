"""Declarative loopback HTTP Channel Bridge contract and trust-gated plugin discovery.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.utils import db_path_for, resolve_home

from .models import VALID_HTTP_BRIDGE_CHAT_TYPES

_SAFE_BRIDGE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.json$")
_SAFE_INBOUND_PATH_RE = re.compile(r"^/[A-Za-z0-9][A-Za-z0-9/_-]{0,127}$")
_SAFE_CHANNEL_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_STANDARD_CHANNEL_ROUTE_RE = re.compile(r"^/v1/channels/([^/]+)/(inbound|card_action)$")
_ENABLED_PLUGIN_STATUSES = frozenset({"enabled", "enabled_degraded"})


def is_safe_bridge_filename(filename: str) -> bool:
    """Return True iff `filename` is a single-segment non-hidden `.json` filename with no traversal."""
    clean = str(filename or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or clean.startswith("."):
        return False
    return bool(_SAFE_BRIDGE_FILENAME_RE.match(clean))


def is_safe_inbound_path(path: str) -> bool:
    """Return True iff `path` is a normalized HTTP path without traversal or control chars."""
    clean = str(path or "").strip()
    if not clean or ".." in clean or "\\" in clean:
        return False
    return bool(_SAFE_INBOUND_PATH_RE.match(clean))


def is_safe_channel_segment(segment: str) -> bool:
    """Return True iff `segment` is a safe single channel path segment without traversal or encoding."""
    clean = str(segment or "").strip()
    if not clean or ".." in clean or "/" in clean or "\\" in clean or "%" in clean:
        return False
    return bool(_SAFE_CHANNEL_SEGMENT_RE.match(clean))


def match_http_bridge_route(raw_path: str, cfg: "HttpChannelBridgeConfig") -> tuple[str, str] | None:
    """Match configured bridge alias or standard `/v1/channels/<channel_id>/(inbound|card_action)`.

    Returns `(route_kind, path_channel_id)` where `route_kind` is `'inbound'` or `'card_action'`
    and `path_channel_id` is `''` for configured alias paths or `<channel_id>` for standard paths.
    """
    path = str(raw_path or "")
    if not path or ".." in path or "\\" in path or "%" in path or any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return None
    if path == cfg.inbound_path:
        return ("inbound", "")
    if cfg.inbound_path.endswith("/inbound") and path == f"{cfg.inbound_path[:-8]}/card_action":
        return ("card_action", "")
    m = _STANDARD_CHANNEL_ROUTE_RE.match(path)
    if not m:
        return None
    seg, action = m.group(1), m.group(2)
    return (action, seg) if is_safe_channel_segment(seg) else None


@dataclass(frozen=True)
class HttpChannelBridgeConfig:
    """Declarative loopback HTTP Channel Bridge contract supplied by a channel plugin or caller."""

    plugin_id: str
    bridge_filename: str
    inbound_path: str
    default_channel_id: str
    enable_env: str = ""
    channel_id_env: str = ""
    allowed_chat_types: frozenset[str] = VALID_HTTP_BRIDGE_CHAT_TYPES
    default_source: str = "http_bridge"
    bridge_path: Path | None = None
    source_layer: str = "builtin"

    def resolve_bridge_path(self, home: Path) -> Path:
        """Resolve and confine the bridge descriptor path strictly under `home`."""
        home_resolved = resolve_home(home)
        if self.bridge_path is not None:
            return Path(self.bridge_path).expanduser().resolve()
        if not is_safe_bridge_filename(self.bridge_filename):
            raise ValueError(f"Unsafe HTTP channel bridge filename rejected: {self.bridge_filename!r}")
        candidate = (home_resolved / self.bridge_filename).resolve()
        if candidate.parent != home_resolved:
            raise ValueError(f"HTTP channel bridge path escapes DEV_LEAD_HOME: {self.bridge_filename!r}")
        return candidate


def _load_plugin_statuses(home: Path, conn: sqlite3.Connection | None = None) -> dict[str, str]:
    """Read `plugins.status` map without mutating or creating the database."""
    if conn is not None:
        try:
            rows = conn.execute("SELECT id, status FROM plugins").fetchall()
            return {str(r["id"] or "").strip(): str(r["status"] or "").strip() for r in rows}
        except sqlite3.OperationalError:
            return {}
    db_file = db_path_for(home)
    if not db_file.is_file():
        return {}
    ro_conn: sqlite3.Connection | None = None
    try:
        ro_conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=1.0)
        ro_conn.row_factory = sqlite3.Row
        rows = ro_conn.execute("SELECT id, status FROM plugins").fetchall()
        return {str(r["id"] or "").strip(): str(r["status"] or "").strip() for r in rows}
    except sqlite3.Error:
        return {}
    finally:
        if ro_conn is not None:
            ro_conn.close()


def discover_http_channel_bridges(
    home: str | Path | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    builtin_dir: str | Path | None = None,
) -> list[HttpChannelBridgeConfig]:
    """Discover trusted, enabled loopback HTTP Channel Bridge specs (builtin prioritized over user)."""
    from runtime.plugins.registry import discover_plugins

    target_home = resolve_home(home) if home is not None else Path.home()
    scan = discover_plugins(target_home, builtin_dir=builtin_dir)
    db_statuses = _load_plugin_statuses(target_home, conn=conn)
    ranked: list[tuple[int, str, str, HttpChannelBridgeConfig]] = []

    for pid, entry in sorted((scan.get("plugins") or {}).items()):
        layer = str(entry.get("layer") or "user")
        status = db_statuses.get(pid)
        # Builtin plugins are active unless explicitly disabled/incompatible/tripped in SQLite;
        # third-party (user/workspace) plugins MUST be explicitly enabled & trusted in SQLite.
        if layer == "builtin":
            if status is not None and status not in _ENABLED_PLUGIN_STATUSES:
                continue
        else:
            if status not in _ENABLED_PLUGIN_STATUSES:
                continue

        manifest = entry.get("manifest")
        contributes = getattr(manifest, "contributes", None)
        channels = contributes.get("channels") if isinstance(contributes, dict) else None
        if not isinstance(channels, list):
            continue
        for ch in channels:
            if not isinstance(ch, dict):
                continue
            raw_bridge = ch.get("httpBridge")
            if not isinstance(raw_bridge, dict):
                continue
            filename = str(raw_bridge.get("bridgeFilename") or "").strip()
            inbound_path = str(raw_bridge.get("inboundPath") or "").strip()
            default_cid = str(raw_bridge.get("defaultChannelId") or "").strip()
            if not is_safe_bridge_filename(filename) or not is_safe_inbound_path(inbound_path) or not default_cid:
                continue
            raw_types = raw_bridge.get("allowedChatTypes")
            if isinstance(raw_types, list) and raw_types:
                allowed_types = frozenset(
                    str(t).strip().lower() for t in raw_types if isinstance(t, str) and str(t).strip()
                )
            else:
                allowed_types = VALID_HTTP_BRIDGE_CHAT_TYPES
            cfg = HttpChannelBridgeConfig(
                plugin_id=str(pid),
                bridge_filename=filename,
                inbound_path=inbound_path,
                default_channel_id=default_cid,
                enable_env=str(raw_bridge.get("enableEnv") or "").strip(),
                channel_id_env=str(raw_bridge.get("channelIdEnv") or "").strip(),
                allowed_chat_types=allowed_types or VALID_HTTP_BRIDGE_CHAT_TYPES,
                default_source=str(raw_bridge.get("defaultSource") or ch.get("provider") or "http_bridge").strip() or "http_bridge",
                source_layer=layer,
            )
            ranked.append((0 if layer == "builtin" else 1, str(pid), filename, cfg))

    ranked.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in ranked]


def resolve_default_http_bridge(
    home: str | Path | None = None,
    *,
    plugin_id: str = "",
    conn: sqlite3.Connection | None = None,
    builtin_dir: str | Path | None = None,
) -> HttpChannelBridgeConfig | None:
    """Return the matching plugin-declared HTTP Channel Bridge config (builtin prioritized)."""
    bridges = discover_http_channel_bridges(home, conn=conn, builtin_dir=builtin_dir)
    if not bridges:
        return None
    target_pid = str(plugin_id or "").strip()
    if target_pid:
        for cfg in bridges:
            if cfg.plugin_id == target_pid:
                return cfg
        return None
    return bridges[0]


__all__ = [
    "HttpChannelBridgeConfig",
    "discover_http_channel_bridges",
    "is_safe_bridge_filename",
    "is_safe_channel_segment",
    "is_safe_inbound_path",
    "match_http_bridge_route",
    "resolve_default_http_bridge",
]
