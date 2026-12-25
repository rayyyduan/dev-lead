"""Read-only `pluginSlots` snapshot assembler for Panel 4-slot SDUI rendering.

Groups non-expired `plugin_ui_state` rows from enabled plugins into the 4 controlled
semantic slots (`topbarBadges`, `overviewCards`, `decisionMetaByKey`, `drawerTabs`),
attaches manifest-allowlisted `allowedActions`, and synthesizes a soft warning pill
for any `tripped` fail-open plugin.

Zero external dependencies — Python 3.12 standard library only.
NEVER writes to DB or disk during reads.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from core.utils import jloads, now_ms

from .store_state import is_plugin_circuit_open, query_ui_state_by_slot

SLOT_TOPBAR_BADGE = "topbar_badge"
SLOT_OVERVIEW_CARD = "overview_card"
SLOT_DECISION_META_ROW = "decision_meta_row"
SLOT_DRAWER_TAB = "drawer_tab"


def empty_plugin_slots() -> dict[str, Any]:
    """Return an empty 4-slot SDUI container."""
    return {
        "topbarBadges": [],
        "overviewCards": [],
        "decisionMetaByKey": {},
        "drawerTabs": [],
    }


def _extract_slot_actions(manifest: dict[str, Any]) -> tuple[dict[tuple[str, str], list[str]], dict[str, list[str]]]:
    """Extract manifest-declared `allowedActions` keyed by `(slot, cardId)` and fallback `slot`."""
    by_slot_card: dict[tuple[str, str], list[str]] = {}
    by_slot: dict[str, list[str]] = {}
    contributes = manifest.get("contributes") if isinstance(manifest, dict) else None
    raw_slots = contributes.get("panelSlots") if isinstance(contributes, dict) else None
    if not isinstance(raw_slots, list):
        return by_slot_card, by_slot
    for entry in raw_slots:
        if not isinstance(entry, dict):
            continue
        slot_name = str(entry.get("slot") or "").strip()
        if not slot_name:
            continue
        raw_actions = entry.get("allowedActions")
        actions = [
            str(a).strip()
            for a in (raw_actions if isinstance(raw_actions, list) else [])
            if isinstance(a, str) and a.strip()
        ]
        if not actions:
            continue
        card_id = str(entry.get("cardId") or "").strip()
        if card_id:
            by_slot_card[(slot_name, card_id)] = list(dict.fromkeys(actions))
        else:
            existing = by_slot.setdefault(slot_name, [])
            for act in actions:
                if act not in existing:
                    existing.append(act)
    return by_slot_card, by_slot


def _resolve_decision_meta_key(card_id: str, payload: dict[str, Any]) -> str:
    for field in ("decisionKey", "key"):
        val = str(payload.get(field) or "").strip()
        if val:
            return val
    lead = str(payload.get("leadName") or payload.get("lead") or "").strip()
    dec_id = str(payload.get("decisionId") or payload.get("decision_id") or "").strip()
    if lead and dec_id:
        return f"{lead}::{dec_id}"
    return str(card_id or "").strip() or "*"


def _synthesize_tripped_badge(rec: dict[str, Any]) -> dict[str, Any]:
    pid = rec["id"]
    manifest = rec["manifest"]
    plugin_name = str(manifest.get("name") or pid).strip() or pid
    failures = int(rec.get("consecutive_failures") or 0)
    last_err = str(rec.get("last_error") or "").strip()
    return {
        "pluginId": pid,
        "pluginName": plugin_name,
        "slot": SLOT_TOPBAR_BADGE,
        "cardId": f"tripped:{pid}",
        "schemaVersion": 1,
        "kind": "badge",
        "title": f"{plugin_name} 已熔断",
        "fallbackText": f"插件 {plugin_name}（{pid}）连续失败 {failures} 次，已自动熔断保护",
        "severity": "warn",
        "payload": {
            "label": f"{plugin_name} 已熔断",
            "detail": last_err or f"连续失败 {failures} 次，冷却中",
            "consecutiveFailures": failures,
            "trippedUntilMs": rec.get("tripped_until_ms"),
            "synthetic": True,
        },
        "updatedAtMs": int(rec.get("updated_at_ms") or 0),
        "expiresAtMs": rec.get("tripped_until_ms"),
        "allowedActions": [],
    }


def build_plugin_slots(
    conn: sqlite3.Connection | None,
    *,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Pure read-only assembly of `pluginSlots` for `/api/decisions` and `/api/overview`."""
    slots = empty_plugin_slots()
    if conn is None:
        return slots

    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    try:
        plugin_rows = conn.execute(
            "SELECT id, manifest_json, failure_policy, status, consecutive_failures, "
            "tripped_until_ms, last_error, updated_at_ms FROM plugins ORDER BY id"
        ).fetchall()
    except sqlite3.OperationalError:
        return slots

    plugin_info: dict[str, dict[str, Any]] = {}
    for r in plugin_rows:
        manifest = jloads(r["manifest_json"], {})
        if not isinstance(manifest, dict):
            manifest = {}
        by_sc, by_s = _extract_slot_actions(manifest)
        rec = {
            "id": str(r["id"]),
            "name": str(manifest.get("name") or r["id"]).strip() or str(r["id"]),
            "manifest": manifest,
            "failure_policy": str(r["failure_policy"] or "fail_open"),
            "status": str(r["status"] or ""),
            "consecutive_failures": int(r["consecutive_failures"] or 0),
            "tripped_until_ms": r["tripped_until_ms"],
            "last_error": str(r["last_error"] or ""),
            "updated_at_ms": int(r["updated_at_ms"] or 0),
            "actions_by_slot_card": by_sc,
            "actions_by_slot": by_s,
        }
        plugin_info[rec["id"]] = rec
        if rec["status"] == "tripped" and is_plugin_circuit_open(rec, now_ms_val=ref_ms):
            slots["topbarBadges"].append(_synthesize_tripped_badge(rec))

    try:
        ui_rows = query_ui_state_by_slot(conn, only_enabled=True, now_ms_val=ref_ms)
    except sqlite3.OperationalError:
        return slots

    for row in ui_rows:
        pid = row["plugin_id"]
        slot_id = row["slot_id"]
        card_id = row["card_id"]
        payload = row["payload"] if isinstance(row["payload"], dict) else {}
        p_meta = plugin_info.get(pid)
        plugin_name = p_meta["name"] if p_meta else pid
        allowed_actions: list[str] = []
        if p_meta:
            allowed_actions = list(
                p_meta["actions_by_slot_card"].get((slot_id, card_id))
                or p_meta["actions_by_slot"].get(slot_id)
                or []
            )

        card = {
            "pluginId": pid,
            "pluginName": plugin_name,
            "slot": slot_id,
            "cardId": card_id,
            "schemaVersion": int(row["schema_version"]),
            "kind": str(row["kind"] or "badge"),
            "title": str(row["title"] or ""),
            "fallbackText": str(row["fallback_text"] or row["title"] or ""),
            "severity": str(row["severity"] or "info"),
            "payload": payload,
            "updatedAtMs": int(row["updated_at_ms"]),
            "expiresAtMs": row["expires_at_ms"],
            "allowedActions": allowed_actions,
        }
        if slot_id == SLOT_TOPBAR_BADGE:
            slots["topbarBadges"].append(card)
        elif slot_id == SLOT_OVERVIEW_CARD:
            slots["overviewCards"].append(card)
        elif slot_id == SLOT_DECISION_META_ROW:
            d_key = _resolve_decision_meta_key(card_id, payload)
            slots["decisionMetaByKey"].setdefault(d_key, []).append(card)
        elif slot_id == SLOT_DRAWER_TAB:
            slots["drawerTabs"].append(card)

    return slots


__all__ = [
    "SLOT_DECISION_META_ROW",
    "SLOT_DRAWER_TAB",
    "SLOT_OVERVIEW_CARD",
    "SLOT_TOPBAR_BADGE",
    "build_plugin_slots",
    "empty_plugin_slots",
]
