"""Standalone read-only harness manifest + SQLite metadata reader.

Zero relative imports and zero external dependencies so it can be safely imported
both as `plugins.harnesses.spec_reader` and directly by path from `core/utils.py`
even when `python3 core/cli.py` places `core/` on `sys.path`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_HARNESS_ID = "antigravity"
MANIFEST_FILENAME = "dev-lead-plugin.json"
BUILTIN_NAMESPACE_PREFIX = "builtin."
REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _resolve_home(home: str | Path | None = None) -> Path | None:
    if home is not None and str(home).strip():
        return Path(str(home).strip()).expanduser().resolve()
    env_home = os.environ.get("DEV_LEAD_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return None


def normalize_harness_meta(item: dict[str, Any], plugin_id: str = "") -> dict[str, Any] | None:
    """Normalize a single `contributes.harnesses[*]` manifest entry."""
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
    elif hid == DEFAULT_HARNESS_ID:
        badge = {"id": hid, "label": "", "tone": "neutral", "show": False}
    else:
        lbl = " ".join(p.capitalize() for p in hid.replace("_", "-").split("-") if p) or hid
        badge = {"id": hid, "label": lbl, "tone": "custom", "show": True}

    raw_ts = item.get("transportSpec") if isinstance(item.get("transportSpec"), dict) else {}
    ts = dict(raw_ts) if raw_ts else {"mode": "inbox_queued", "defaultDelivery": "inbox_queued"}
    ts.setdefault("mode", "inbox_queued")
    ts.setdefault("defaultDelivery", ts["mode"])
    return {
        "harnessId": hid,
        "aliases": aliases,
        "detectPriority": detect_prio,
        "installOrder": install_order,
        "badge": badge,
        "transportSpec": ts,
        "pluginId": plugin_id,
    }


def collect_harness_specs_disk_and_db(
    *,
    home: str | Path | None = None,
    conn: Any = None,
    builtin_dir: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Read-only scan of builtin/user manifests and optional SQLite `plugins` index."""
    b_dir = Path(builtin_dir).expanduser().resolve() if builtin_dir else (REPO_ROOT / "plugins" / "builtin")
    scan_dirs: list[tuple[str, Path]] = [("builtin", b_dir)]
    resolved_home = _resolve_home(home)
    if resolved_home is not None:
        scan_dirs.append(("user", resolved_home / "plugins"))

    specs: dict[str, dict[str, Any]] = {}
    builtin_ids: set[str] = set()
    builtin_harnesses: set[str] = set()

    for layer, base in scan_dirs:
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir(), key=lambda p: p.name):
            mf = child / MANIFEST_FILENAME
            if not child.is_dir() or child.name.startswith(".") or not mf.is_file():
                continue
            try:
                raw = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            pid = str(raw.get("id") or "").strip()
            if layer != "builtin" and (pid.startswith(BUILTIN_NAMESPACE_PREFIX) or pid in builtin_ids):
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
