"""Shared stateless utilities, constants, timestamps, and `ext_ref` normalization.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

KERNEL_VERSION = "0.0.1"
SCHEMA_VERSION = 8
MIN_READER_SCHEMA_VERSION = 1
DB_FILENAME = "dev-lead.db"
REV_FILENAME = ".rev"
PROJECTION_MARKER = "<!-- dev-lead:projection:readonly -->"

HOME_SHARED_DIRS: frozenset[str] = frozenset({
    "projects",
    "machines",
    "bin",
    "plugins",
    "plugin-data",
    "library",
    "hub",
    "diagnostics",
    "backups",
    "archive",
    "_global",
})
HOME_SHARED_FILES: frozenset[str] = frozenset({
    "preferences.md",
    "local.md",
})
HOME_RUNTIME_FILES: frozenset[str] = frozenset({
    "dev-lead.sock",
    "dev-lead-runtime.sock",
    "dev-lead-channel.sock",
})
HOME_NON_INSTANCE_ENTRIES: frozenset[str] = HOME_SHARED_DIRS | HOME_SHARED_FILES | HOME_RUNTIME_FILES
INSTANCE_DIR_MARKERS: tuple[str, ...] = ("state.md", "reports", "evidences", ".owner", ".owner.json")

DEFAULT_HARNESS = "antigravity"
ROLE_LEAD = "lead"
ROLE_META = "meta"
VALID_ROLES: tuple[str, ...] = (ROLE_LEAD, ROLE_META)
PENDING_ACK_TTL_MS = 10 * 60 * 1000
DEFAULT_UNDO_WINDOW_MS = 5 * 1000
DEFAULT_DELIVERY_CLAIM_TTL_MS = 2 * 60 * 1000
DEFAULT_LEASE_TTL_MS = 2 * 60 * 1000

TASK_LIFECYCLE_STATES: tuple[str, ...] = (
    "captured", "queued", "running", "waiting_decision", "waiting_external",
    "failed", "awaiting_review", "delivered", "archived", "cancelled",
)
TASK_TYPES: tuple[str, ...] = ("general", "code", "ui", "investigation", "docs", "ops")
VERIFICATION_LEVELS: tuple[str, ...] = ("UNVERIFIED", "TEST_VERIFIED", "RUNTIME_VERIFIED", "ACCEPTED")
RUN_STATUSES: tuple[str, ...] = ("running", "succeeded", "failed", "cancelled", "superseded")
EVIDENCE_KINDS: tuple[str, ...] = ("test", "runtime", "check", "artifact", "manual")
EVIDENCE_RESULTS: tuple[str, ...] = ("pass", "fail", "info")
LEASE_RESOURCE_TYPES: tuple[str, ...] = ("task", "device", "worktree")
DELIVERY_STATES: tuple[str, ...] = ("queued", "claimed", "executing", "applied", "failed", "undone")
OUTBOX_DOMAINS: tuple[str, ...] = ("local_only", "metadata_only", "shared")
HEALTH_OBSERVATION_STATES: tuple[str, ...] = ("observed_running", "idle", "unreachable", "unknown", "overdue")
MEMORY_SCOPES: tuple[str, ...] = ("global", "project", "lead")
MEMORY_KINDS: tuple[str, ...] = ("preference", "fact", "decision", "lesson", "rejected_option", "env_change")
MEMORY_STATUSES: tuple[str, ...] = ("candidate", "active", "superseded", "expired", "archived")

SAFE_NAME_RE = re.compile(r"^[^\s/\\.][^\s/\\]{0,47}$")
CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{3,127}$")
_CANON_EXT_REF_RE = re.compile(r"^([a-z0-9.-]+):([a-z0-9._-]+(?:/[a-z0-9._-]+)+)([#!])(\d+)$", re.IGNORECASE)
_REPO_EXT_REF_RE = re.compile(r"^([a-z0-9._-]+(?:/[a-z0-9._-]+)+)([#!])(\d+)$", re.IGNORECASE)
_BARE_ISSUE_RE = re.compile(r"^(?:issue|pr|mr|bug|ticket|单号|工单)?\s*#(\d+)$", re.IGNORECASE)
_TICKET_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,15}-\d+$")

_URL_EXTRACT_RE = re.compile(r"https?://[^\s<>\"'`)\]，。；;]+", re.IGNORECASE)
_CANON_EXTRACT_RE = re.compile(
    r"(?<![A-Za-z0-9._/-])([a-z][a-z0-9.-]{1,31}:[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+[#!]\d+)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_REPO_EXTRACT_RE = re.compile(
    r"(?<![A-Za-z0-9._/:@-])([A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*[#!]\d+)(?![A-Za-z0-9])"
)
_HASH_EXTRACT_RE = re.compile(r"(?:^|[\s(`\"'\[（【·•\-—–])#(\d+)(?=$|[\s)`\"'\]）】,.，。;；:：·•])")


_BUILTIN_HARNESS_ALIASES: dict[str, str] = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "claude": "claude",
    "claude-code": "claude",
    "claude_code": "claude",
    "claudecode": "claude",
    "codex": "codex",
    "openai-codex": "codex",
    "cursor": "cursor",
    "cursor-ide": "cursor",
}
_HARNESS_ALIAS_CACHE: dict[tuple[str, tuple[tuple[str, int, int], ...], int], dict[str, str]] = {}
_HARNESS_SPEC_PROVIDER: Any = None
_HARNESS_ALIAS_VERSION: int = 0
_REPO_ROOT = Path(__file__).resolve().parent.parent
_PLUGIN_MANIFEST_FILENAME = "dev-lead-plugin.json"
_BUILTIN_NAMESPACE_PREFIX = "builtin."


def register_harness_spec_provider(provider: Any) -> None:
    """Register a Layer 2 harness metadata provider (dependency inversion; avoids core -> plugins imports)."""
    global _HARNESS_SPEC_PROVIDER, _HARNESS_ALIAS_VERSION
    _HARNESS_SPEC_PROVIDER = provider
    _HARNESS_ALIAS_VERSION += 1
    _HARNESS_ALIAS_CACHE.clear()


def invalidate_harness_cache() -> None:
    """Invalidate cached harness alias mappings when runtime harness registrations change."""
    global _HARNESS_ALIAS_VERSION
    _HARNESS_ALIAS_VERSION += 1
    _HARNESS_ALIAS_CACHE.clear()


def normalize_harness_meta(item: dict[str, Any], plugin_id: str = "") -> dict[str, Any] | None:
    """Normalize a single `contributes.harnesses[*]` manifest entry into declarative metadata."""
    hid = str(item.get("harnessId") or item.get("id") or "").strip().lower()
    if not hid:
        return None
    aliases = [
        str(a).strip().lower()
        for a in (item.get("aliases") if isinstance(item.get("aliases"), list) else [])
        if isinstance(a, str) and a.strip()
    ]
    detect_prio = int(item.get("detectPriority", 50)) if isinstance(item.get("detectPriority"), int) else 50
    install_meta = item.get("installMeta") if isinstance(item.get("installMeta"), dict) else {}
    raw_order = item.get("installOrder", install_meta.get("installOrder", detect_prio))
    install_order = int(raw_order) if isinstance(raw_order, int) else detect_prio

    raw_badge = item.get("badge") if isinstance(item.get("badge"), dict) else {}
    if raw_badge:
        label = str(raw_badge.get("label") or "")
        badge = {
            "id": str(raw_badge.get("id") or hid).strip().lower(),
            "label": label,
            "tone": str(raw_badge.get("tone") or "custom").strip() or "custom",
            "show": bool(raw_badge.get("show", bool(label))),
        }
    elif hid == DEFAULT_HARNESS:
        badge = {"id": hid, "label": "", "tone": "neutral", "show": False}
    else:
        lbl = " ".join(p.capitalize() for p in hid.replace("_", "-").split("-") if p) or hid
        badge = {"id": hid, "label": lbl, "tone": "custom", "show": True}

    raw_ts = item.get("transportSpec") if isinstance(item.get("transportSpec"), dict) else {}
    ts = dict(raw_ts) if raw_ts else {"mode": "inbox_queued", "defaultDelivery": "inbox_queued"}
    ts.setdefault("mode", "inbox_queued")
    ts.setdefault("defaultDelivery", ts["mode"])

    raw_caps = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
    hook_spec = item.get("hookConfigSpec") if isinstance(item.get("hookConfigSpec"), dict) else {}
    hook_events = hook_spec.get("events") if isinstance(hook_spec.get("events"), dict) else {}
    pre_tool_entries = hook_events.get("PreToolUse") or hook_events.get("preToolUse") or []
    has_matcher = isinstance(pre_tool_entries, list) and any(
        isinstance(e, dict) and bool(e.get("matcher")) for e in pre_tool_entries
    )
    has_compact = any(str(k).lower() == "sessionstart" for k in hook_events)
    delivery_mode = str(ts.get("defaultDelivery") or ts.get("mode") or "inbox_queued").strip() or "inbox_queued"
    capabilities = {
        "supports_katex": bool(raw_caps.get("supports_katex", False)),
        "supports_user_markdown": bool(raw_caps.get("supports_user_markdown", False)),
        "supports_token_count": bool(raw_caps.get("supports_token_count", False)),
        "supports_compact_event": bool(raw_caps.get("supports_compact_event", has_compact)),
        "supports_native_session_api": bool(raw_caps.get("supports_native_session_api", delivery_mode == "agentapi")),
        "supports_pre_tool_use_matcher": bool(raw_caps.get("supports_pre_tool_use_matcher", has_matcher)),
        "delivery_mode": str(raw_caps.get("delivery_mode") or delivery_mode),
    }

    return {
        "harnessId": hid,
        "aliases": aliases,
        "detectPriority": detect_prio,
        "installOrder": install_order,
        "badge": badge,
        "transportSpec": ts,
        "capabilities": capabilities,
        "pluginId": plugin_id,
    }


def collect_harness_specs_disk_and_db(
    *,
    home: str | Path | None = None,
    conn: Any = None,
    builtin_dir: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Pure read-only scan of builtin/user JSON manifests and optional SQLite `plugins` index."""
    b_dir = Path(builtin_dir).expanduser().resolve() if builtin_dir else (_REPO_ROOT / "plugins" / "builtin")
    scan_dirs: list[tuple[str, Path]] = [("builtin", b_dir)]
    resolved_home: Path | None = None
    if home is not None and str(home).strip():
        resolved_home = Path(str(home).strip()).expanduser().resolve()
    else:
        env_home = os.environ.get("DEV_LEAD_HOME", "").strip()
        if env_home:
            resolved_home = Path(env_home).expanduser().resolve()
    if resolved_home is not None:
        scan_dirs.append(("user", resolved_home / "plugins"))

    specs: dict[str, dict[str, Any]] = {}
    builtin_ids: set[str] = set()
    builtin_harnesses: set[str] = set()

    for layer, base in scan_dirs:
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir(), key=lambda p: p.name):
            mf = child / _PLUGIN_MANIFEST_FILENAME
            if not child.is_dir() or child.name.startswith(".") or not mf.is_file():
                continue
            try:
                raw = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            pid = str(raw.get("id") or "").strip()
            if layer != "builtin" and (pid.startswith(_BUILTIN_NAMESPACE_PREFIX) or pid in builtin_ids):
                continue
            contribs = raw.get("contributes")
            items = contribs.get("harnesses") if isinstance(contribs, dict) else None
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                meta = normalize_harness_meta(item, plugin_id=pid)
                if not meta:
                    continue
                hid = meta["harnessId"]
                if (layer != "builtin" and hid in builtin_harnesses) or hid in specs:
                    continue
                if layer == "builtin":
                    if pid:
                        builtin_ids.add(pid)
                    builtin_harnesses.add(hid)
                specs[hid] = meta

    if conn is not None:
        try:
            rows = conn.execute("SELECT id, status, manifest_json FROM plugins").fetchall()
        except Exception:
            rows = []
        disabled_pids: set[str] = set()
        for row in rows:
            pid = str(row["id"] or "").strip()
            status = str(row["status"] or "").strip()
            if status in ("disabled", "incompatible", "untrusted"):
                disabled_pids.add(pid)
                continue
            if status not in ("enabled", "enabled_degraded"):
                continue
            try:
                parsed = json.loads(row["manifest_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            contribs = parsed.get("contributes") if isinstance(parsed, dict) else None
            items = contribs.get("harnesses") if isinstance(contribs, dict) else None
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict):
                    meta = normalize_harness_meta(item, plugin_id=pid)
                    if meta and meta["harnessId"] not in specs:
                        specs[meta["harnessId"]] = meta
        for hid in list(specs.keys()):
            if specs[hid].get("pluginId") in disabled_pids:
                del specs[hid]

    ordered = sorted(specs.values(), key=lambda m: (m["installOrder"], m["detectPriority"], m["harnessId"]))
    return {m["harnessId"]: m for m in ordered}


def collect_harness_specs(*, home: str | Path | None = None, conn: Any = None) -> dict[str, dict[str, Any]]:
    """Query unified harness metadata (registered Layer 2 provider, or pure JSON manifests + SQLite)."""
    provider = _HARNESS_SPEC_PROVIDER
    if callable(provider):
        try:
            specs = provider(home=home, conn=conn)
            if specs:
                return specs
        except Exception:
            pass
    try:
        return collect_harness_specs_disk_and_db(home=home, conn=conn)
    except Exception:
        return {}


def get_valid_harnesses(*, home: str | Path | None = None) -> tuple[str, ...]:
    """Return canonical harness IDs currently registered in the unified plugin registry."""
    specs = collect_harness_specs(home=home)
    return tuple(specs.keys()) if specs else (DEFAULT_HARNESS,)


def get_harness_aliases(*, home: str | Path | None = None) -> dict[str, str]:
    """Return lowercase alias -> canonical harness ID mapping from the unified plugin registry."""
    specs = collect_harness_specs(home=home)
    if not specs:
        return {DEFAULT_HARNESS: DEFAULT_HARNESS}
    aliases: dict[str, str] = {}
    for hid, meta in specs.items():
        aliases[hid] = hid
        for alias in meta.get("aliases") or ():
            key = str(alias or "").strip().lower()
            if key and key not in aliases:
                aliases[key] = hid
    return aliases


class _DynamicValidHarnesses:
    """Read-only sequence view backed live by `get_valid_harnesses()`."""

    def _snapshot(self) -> tuple[str, ...]:
        return get_valid_harnesses()

    def __iter__(self):
        return iter(self._snapshot())

    def __contains__(self, item: object) -> bool:
        return isinstance(item, str) and item.strip().lower() in self._snapshot()

    def __len__(self) -> int:
        return len(self._snapshot())

    def __getitem__(self, index: Any) -> Any:
        return self._snapshot()[index]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, (tuple, list)):
            return self._snapshot() == tuple(other)
        if isinstance(other, (set, frozenset)):
            return set(self._snapshot()) == set(other)
        return NotImplemented

    def __repr__(self) -> str:
        return repr(self._snapshot())


VALID_HARNESSES = _DynamicValidHarnesses()


def resolve_home(home: str | Path | None = None) -> Path:
    if home is not None and str(home).strip():
        return Path(str(home).strip()).expanduser().resolve()
    env_home = os.environ.get("DEV_LEAD_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".local" / "share" / "dev-lead").resolve()


def db_path_for(home: str | Path) -> Path:
    return resolve_home(home) / DB_FILENAME


def rev_path_for(home: str | Path) -> Path:
    return resolve_home(home) / REV_FILENAME


def is_valid_instance_name(name: str | None) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and ".." not in name
        and bool(SAFE_NAME_RE.match(name))
        and not is_non_instance_home_entry(name)
    )


_BUILTIN_CHANNEL_INBOUND_DIRS_CACHE: frozenset[str] | None = None
_SAFE_INBOUND_DIR_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")


def _builtin_channel_inbound_dirs() -> frozenset[str]:
    """Read optional `contributes.channels[*].inboundDir` declarations from builtin manifests."""
    global _BUILTIN_CHANNEL_INBOUND_DIRS_CACHE
    if _BUILTIN_CHANNEL_INBOUND_DIRS_CACHE is not None:
        return _BUILTIN_CHANNEL_INBOUND_DIRS_CACHE
    found: set[str] = set()
    b_dir = _REPO_ROOT / "plugins" / "builtin"
    if b_dir.is_dir():
        for child in sorted(b_dir.iterdir(), key=lambda p: p.name):
            mf = child / _PLUGIN_MANIFEST_FILENAME
            if not child.is_dir() or child.name.startswith(".") or not mf.is_file():
                continue
            try:
                raw = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            contribs = raw.get("contributes") if isinstance(raw, dict) else None
            channels = contribs.get("channels") if isinstance(contribs, dict) else None
            if not isinstance(channels, list):
                continue
            for ch in channels:
                if not isinstance(ch, dict):
                    continue
                dname = str(ch.get("inboundDir") or "").strip().lower()
                if dname and ".." not in dname and _SAFE_INBOUND_DIR_RE.match(dname):
                    found.add(dname)
    _BUILTIN_CHANNEL_INBOUND_DIRS_CACHE = frozenset(found)
    return _BUILTIN_CHANNEL_INBOUND_DIRS_CACHE


def is_non_instance_home_entry(name: str | None) -> bool:
    """Return True when a top-level entry under `DEV_LEAD_HOME` is a shared/runtime non-instance path."""
    token_low = str(name or "").strip().lower()
    if not token_low or token_low.startswith(".") or token_low in HOME_NON_INSTANCE_ENTRIES:
        return True
    if token_low in _builtin_channel_inbound_dirs():
        return True
    db_low = DB_FILENAME.lower()
    if token_low in (db_low, f"{db_low}-wal", f"{db_low}-shm", f"{db_low}-journal"):
        return True
    if token_low.startswith(f"{db_low}.bak"):
        return True
    if token_low.endswith(".sock") or token_low.endswith(".json"):
        return True
    if token_low.startswith("preferences.conflict-") and token_low.endswith(".md"):
        return True
    return False


def is_valid_conv_id(conv_id: str | None) -> bool:
    return isinstance(conv_id, str) and bool(conv_id) and ".." not in conv_id and bool(CONV_ID_RE.match(conv_id))


def _user_plugins_dir_sig(home: str | Path | None = None) -> tuple[str, tuple[tuple[str, int, int], ...]]:
    resolved: Path | None = None
    if home is not None and str(home).strip():
        resolved = Path(str(home).strip()).expanduser().resolve()
    else:
        env_home = os.environ.get("DEV_LEAD_HOME", "").strip()
        if env_home:
            resolved = Path(env_home).expanduser().resolve()
    if resolved is None:
        return ("", ())
    user_dir = resolved / "plugins"
    if not user_dir.is_dir():
        return (str(resolved), ())
    items: list[tuple[str, int, int]] = []
    try:
        for child in sorted(user_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir() or child.name.startswith("."):
                continue
            mf = child / "dev-lead-plugin.json"
            if mf.is_file():
                try:
                    st = mf.stat()
                    items.append((child.name, int(st.st_mtime_ns), int(st.st_size)))
                except OSError:
                    continue
    except OSError:
        return (str(resolved), ())
    return (str(resolved), tuple(items))


def normalize_harness(
    raw: str | None,
    fallback: str = DEFAULT_HARNESS,
    *,
    home: str | Path | None = None,
) -> str:
    if isinstance(raw, str):
        token = raw.strip().lower()
        if token:
            builtin = _BUILTIN_HARNESS_ALIASES.get(token)
            if builtin is not None:
                return builtin
            home_key, dir_sig = _user_plugins_dir_sig(home)
            cache_key = (home_key, dir_sig, _HARNESS_ALIAS_VERSION)
            cached = _HARNESS_ALIAS_CACHE.get(cache_key)
            if cached is None:
                if len(_HARNESS_ALIAS_CACHE) >= 32:
                    _HARNESS_ALIAS_CACHE.clear()
                cached = get_harness_aliases(home=home)
                _HARNESS_ALIAS_CACHE[cache_key] = cached
            mapped = cached.get(token)
            if mapped:
                return mapped
    return fallback


def normalize_role(raw: str | None) -> str:
    cleaned = re.sub(r"（[^）]*）|\([^)]*\)", "", str(raw or "")).strip().strip("*_`\"' ").lower()
    if cleaned == ROLE_META or cleaned.startswith("meta ") or cleaned.startswith("meta-") or "总管" in cleaned:
        return ROLE_META
    return ROLE_LEAD


def jloads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def jdumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def now_ms() -> int:
    return int(time.time() * 1000)


def ms_to_iso(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def ms_to_local_minute(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0).strftime("%Y-%m-%d %H:%M")


def parse_timestamp_ms(raw: str | int | float | None, now_ms_val: int | None = None) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(round(raw))
        return val * 1000 if 0 < val < 10_000_000_000 else val
    token = str(raw).strip()
    if not token:
        return None
    if token.isdigit():
        val = int(token)
        return val * 1000 if 0 < val < 10_000_000_000 else val

    if re.match(r"^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$", token, re.I):
        iso_str = token.replace(" ", "T")
        if iso_str.endswith(("Z", "z")):
            iso_str = iso_str[:-1] + "+00:00"
        elif re.search(r"[+-]\d{4}$", iso_str):
            iso_str = iso_str[:-2] + ":" + iso_str[-2:]
        try:
            return int(round(datetime.fromisoformat(iso_str).timestamp() * 1000))
        except ValueError:
            return None

    m_full = re.match(r"^(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?$", token)
    if m_full:
        try:
            dt = datetime(
                int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3)),
                int(m_full.group(4)), int(m_full.group(5)), int(m_full.group(6) or 0),
            )
            return int(round(dt.timestamp() * 1000))
        except ValueError:
            return None

    m_short = re.match(r"^(\d{2})-(\d{2})\s+(\d{2}):(\d{2})$", token)
    if m_short:
        ref_ms = now_ms() if now_ms_val is None else now_ms_val
        year = datetime.fromtimestamp(ref_ms / 1000.0).year
        mo, dy, hr, mn = (int(m_short.group(i)) for i in (1, 2, 3, 4))
        try:
            ms = int(round(datetime(year, mo, dy, hr, mn).timestamp() * 1000))
        except ValueError:
            return None
        if ms - ref_ms > 24 * 60 * 60 * 1000:
            try:
                ms = int(round(datetime(year - 1, mo, dy, hr, mn).timestamp() * 1000))
            except ValueError:
                return None
        return ms
    return None


def compute_snooze_until_ms(
    duration: str | None = None,
    until_ms: int | None = None,
    now_ms_val: int | None = None,
) -> int | None:
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    if isinstance(until_ms, (int, float)) and not isinstance(until_ms, bool) and until_ms > ref_ms:
        return int(round(until_ms))
    dur = str(duration or "").strip().lower()
    if dur == "15m":
        return ref_ms + 15 * 60 * 1000
    if dur == "1h":
        return ref_ms + 60 * 60 * 1000
    if dur == "tomorrow":
        dt = datetime.fromtimestamp(ref_ms / 1000.0) + timedelta(days=1)
        dt = dt.replace(hour=9, minute=0, second=0, microsecond=0)
        return int(round(dt.timestamp() * 1000))
    return None


def format_decision_message(
    decision_id: str = "",
    title: str = "",
    selected_option: str = "",
    note: str = "",
) -> str:
    opt = str(selected_option or "").strip()
    extra = str(note or "").strip()
    if not opt and not extra:
        return ""
    content = f"{opt}；补充：{extra}" if (opt and extra) else (opt or extra)
    id_str, title_str = str(decision_id or "").strip(), str(title or "").strip()
    if id_str and title_str:
        tag = f"[拍板 {id_str} · {title_str}]"
    elif id_str:
        tag = f"[拍板 {id_str}]"
    elif title_str:
        tag = f"[拍板 {title_str}]"
    else:
        tag = "[拍板]"
    return f"{tag} {content}"


def _normalize_repo_scope(repo: str | None, provider: str | None = None) -> str:
    """Normalize an optional repository scope for bare `#123` external refs."""
    raw = str(repo or "").strip().strip("`\"'<>")
    prov_hint = str(provider or "").strip().lower()
    if not raw:
        return ""
    if re.match(r"^(?:github\.com|gitlab\.com)/", raw, re.IGNORECASE):
        raw = "https://" + raw
    if re.match(r"^https?://", raw, re.IGNORECASE):
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        if host in ("github.com", "www.github.com") and path.count("/") >= 1:
            parts = path.split("/")[:2]
            return f"github:{parts[0].lower()}/{parts[1].lower()}"
        if host == "gitlab.com" or "gitlab" in host:
            return f"gitlab:{path.lower()}" if path else ""
        return f"{host}:{path.lower()}" if (host and path) else ""

    m_pref = re.match(r"^([a-z0-9.-]+):([a-z0-9._-]+(?:/[a-z0-9._-]+)+)$", raw, re.IGNORECASE)
    if m_pref:
        return f"{m_pref.group(1).lower()}:{m_pref.group(2).lower()}"
    if re.match(r"^[a-z0-9._-]+/[a-z0-9._-]+$", raw, re.IGNORECASE) and not os.path.isabs(raw):
        return f"{prov_hint or 'github'}:{raw.lower()}"
    if re.match(r"^[a-z0-9._-]+(?:/[a-z0-9._-]+){2,}$", raw, re.IGNORECASE) and not os.path.isabs(raw):
        return f"{prov_hint}:{raw.lower()}" if prov_hint else raw.lower()
    # Local filesystem path or plain repo slug -> scope with `repo:<slug>` to avoid cross-repo collision.
    slug = Path(raw).name.strip().lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", slug).strip("-")
    return f"repo:{slug}" if slug else ""


def normalize_ext_ref(
    raw: str | None,
    *,
    repo: str | None = None,
    provider: str | None = None,
) -> str:
    """Normalize forge issue/PR URLs, `owner/repo#123`, `#123`, or ticket IDs.

    Unifies full GitHub URLs and `owner/repo#123` shorthand into the same canonical
    `github:owner/repo#123` ref, normalizes generic `/-/issues|pulls|merge_requests`
    URLs by forge host, and scopes bare `#123` when `repo` is provided.
    """
    text = str(raw or "").strip().strip("`\"'<>")
    if not text:
        return ""
    prov_hint = str(provider or "").strip().lower()
    if re.match(r"^(?:github\.com|gitlab\.com)/", text, re.IGNORECASE) or re.match(
        r"^[a-z0-9.-]+\.[a-z]{2,}/.+/(?:issues|pull|pulls|merge_requests)/\d+",
        text,
        re.IGNORECASE,
    ):
        text = "https://" + text

    if re.match(r"^https?://", text, re.IGNORECASE):
        parsed = urlparse(text)
        host = (parsed.hostname or "").lower()
        path = parsed.path.strip("/")
        if host in ("github.com", "www.github.com"):
            m = re.match(r"^([^/]+/[^/]+)/(?:issues|pull|pulls)/(\d+)(?:/.*)?$", path, re.IGNORECASE)
            if m:
                return f"github:{m.group(1).lower()}#{m.group(2)}"
        m_gl = re.match(r"^(.+?)/-/(issues|merge_requests|pulls|pull)/(\d+)(?:/.*)?$", path, re.IGNORECASE)
        if m_gl:
            prov = "gitlab" if (host == "gitlab.com" or "gitlab" in host) else (host or "gitlab")
            sep = "#" if m_gl.group(2).lower() == "issues" else "!"
            return f"{prov}:{m_gl.group(1).lower()}{sep}{m_gl.group(3)}"
        m_gen = re.match(r"^([^/]+/[^/]+)/(issues|pull|pulls|merge_requests)/(\d+)(?:/.*)?$", path, re.IGNORECASE)
        if m_gen and host:
            prov = "gitlab" if "gitlab" in host else ("github" if "github" in host else host)
            sep = "#" if m_gen.group(2).lower() == "issues" or prov == "github" else "!"
            return f"{prov}:{m_gen.group(1).lower()}{sep}{m_gen.group(3)}"
        return f"{parsed.scheme.lower()}://{host}/{path}".rstrip("/")

    m_canon = _CANON_EXT_REF_RE.match(text)
    if m_canon:
        return f"{m_canon.group(1).lower()}:{m_canon.group(2).lower()}{m_canon.group(3)}{m_canon.group(4)}"
    m_repo = _REPO_EXT_REF_RE.match(text)
    if m_repo:
        repo_part = m_repo.group(1).lower()
        sep = m_repo.group(2)
        num = m_repo.group(3)
        if prov_hint:
            return f"{prov_hint}:{repo_part}{sep}{num}"
        if sep == "#" and repo_part.count("/") == 1:
            return f"github:{repo_part}#{num}"
        return f"{repo_part}{sep}{num}"
    m_bare = _BARE_ISSUE_RE.match(text)
    if m_bare:
        num = m_bare.group(1)
        scope = _normalize_repo_scope(repo, provider=prov_hint)
        if scope:
            return f"{scope}#{num}"
        return f"#{num}"
    if _TICKET_KEY_RE.match(text.upper()):
        return text.upper()
    return text


def extract_ext_refs(text: str) -> list[str]:
    """Extract normalized external refs (URLs, canonical refs, owner/repo#N, #N) from free text."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        norm = normalize_ext_ref(val)
        if norm and norm not in seen:
            seen.add(norm)
            found.append(norm)

    for m in _URL_EXTRACT_RE.finditer(text):
        norm = normalize_ext_ref(m.group(0).rstrip(".,;:!?"))
        if re.search(r"[#!]\d+$", norm):
            _add(norm)
    for m in _CANON_EXTRACT_RE.finditer(text):
        _add(m.group(1))
    for m in _REPO_EXTRACT_RE.finditer(text):
        _add(m.group(1))
    for m in _HASH_EXTRACT_RE.finditer(text):
        _add(f"#{m.group(1)}")
    return found


def ext_refs_match(ref_a: str, ref_b: str) -> bool:
    """Compare two normalized ext_refs, allowing `provider:owner/repo#N` <-> `owner/repo#N`."""
    a, b = normalize_ext_ref(ref_a), normalize_ext_ref(ref_b)
    if not a or not b:
        return False
    if a == b:
        return True
    if ":" in a and ":" not in b and not b.startswith("#"):
        return a.split(":", 1)[1] == b
    if ":" in b and ":" not in a and not a.startswith("#"):
        return b.split(":", 1)[1] == a
    return False


def chmod_private(path: Path, mode: int = 0o600) -> None:
    try:
        if path.exists():
            os.chmod(path, mode)
    except OSError:
        pass


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        chmod_private(tmp_path, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        chmod_private(path, mode)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def configure_utf8_stdio() -> None:
    """Best-effort UTF-8 reconfiguration for stdin/stdout/stderr on Windows codepages."""
    import sys as _sys

    for stream, err_mode in ((_sys.stdin, "replace"), (_sys.stdout, "strict"), (_sys.stderr, "replace")):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors=err_mode)
            except Exception:
                pass

