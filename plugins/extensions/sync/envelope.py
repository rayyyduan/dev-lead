"""Snapshot Envelope v1 format, forward-compat guard, SHA-256 integrity, and portable row normalizers.

Pure data logic with zero SQLite or network I/O; Python 3.12 standard library only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from pathlib import Path
from typing import Any

from core.task_state import derive_legacy_mirrors, normalize_state_note, normalize_task_state
from core.utils import (
    KERNEL_VERSION,
    SCHEMA_VERSION,
    is_valid_instance_name,
    jdumps,
    jloads,
    ms_to_local_minute,
    normalize_ext_ref,
    normalize_role,
    now_ms,
)

ENVELOPE_VERSION = 1
MIN_READER_ENVELOPE_VERSION = 1

VALID_TASK_STATUSES: frozenset[str] = frozenset({"active", "done", "cancelled"})
VALID_DECISION_STATUSES: frozenset[str] = frozenset({"pending", "resolved", "cancelled"})
_ABS_WIN_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_LOCAL_INBOX_META_NORM_KEYS = frozenset({
    "cwd", "workspace", "sessionid", "conversationid", "owner",
    "ownersession", "ownercwd", "ownerharness", "agentid",
})
_PAYLOAD_LIST_FIELDS: tuple[str, ...] = ("instances", "tasks", "decisions", "inbox", "tombstones")


class SyncEnvelopeError(ValueError):
    """Base error raised when a sync snapshot envelope is malformed or rejected."""


class SyncVersionError(SyncEnvelopeError):
    """Fail-Closed error raised when `minReaderEnvelopeVersion` exceeds supported kernel version."""

    def __init__(self, message: str, *, envelope_version: int, min_reader_version: int) -> None:
        super().__init__(message)
        self.envelope_version = envelope_version
        self.min_reader_version = min_reader_version


class SyncIntegrityError(SyncEnvelopeError):
    """Raised when `contentSha256` does not match the canonical payload hash."""


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize JSON deterministically for SHA-256 verification and tie-breaking."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_payload_sha256(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def compute_text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""


def as_list(val: Any, fallback_json: Any = None) -> list[Any]:
    if isinstance(val, list):
        return list(val)
    if isinstance(fallback_json, str) and fallback_json.strip():
        parsed = jloads(fallback_json, [])
        if isinstance(parsed, list):
            return parsed
    return []


def as_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    return int(val) if isinstance(val, (int, float)) else default


def as_opt_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    return int(val) if isinstance(val, (int, float)) else None


def sanitize_summary_path(raw: Any) -> str:
    """Strip absolute or parent-escaping local paths; keep safe relative report paths."""
    val = str(raw or "").strip()
    if not val or val.startswith(("/", "~", "\\")) or _ABS_WIN_PATH_RE.match(val):
        return ""
    norm = val.replace("\\", "/")
    return "" if ".." in Path(norm).parts else norm


def _is_local_meta_key(key: Any) -> bool:
    norm = re.sub(r"[^a-z0-9]", "", str(key or "").strip().lower())
    return norm in _LOCAL_INBOX_META_NORM_KEYS


def _strip_local_meta(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_local_meta(v) for k, v in obj.items() if not _is_local_meta_key(k)}
    if isinstance(obj, list):
        return [_strip_local_meta(item) for item in obj]
    return obj


def sanitize_inbox_meta(raw: Any) -> dict[str, Any]:
    """Recursively strip machine-local session/path/agent keys from inbox meta before exporting."""
    if not isinstance(raw, dict):
        return {}
    return _strip_local_meta(raw)


def build_envelope(
    payload: dict[str, Any],
    *,
    source_host_id: str,
    exported_at_ms: int | None = None,
) -> dict[str, Any]:
    """Wrap portable state payload into a hash-verified Envelope v1 object."""
    ts = now_ms() if exported_at_ms is None else int(exported_at_ms)
    return {
        "envelopeVersion": ENVELOPE_VERSION,
        "minReaderEnvelopeVersion": MIN_READER_ENVELOPE_VERSION,
        "kernelVersion": KERNEL_VERSION,
        "schemaVersion": SCHEMA_VERSION,
        "exportedAtMs": ts,
        "sourceHostId": str(source_host_id or "").strip(),
        "encryption": {"alg": "none"},
        "contentSha256": compute_payload_sha256(payload),
        "payload": payload,
    }


def validate_envelope(raw: Any) -> dict[str, Any]:
    """Validate Envelope v1 structure, forward compatibility guard, and SHA-256 integrity."""
    if not isinstance(raw, dict):
        raise SyncEnvelopeError("云端快照顶层必须是 JSON 对象。")
    env_ver = raw.get("envelopeVersion")
    if isinstance(env_ver, bool) or not isinstance(env_ver, int) or env_ver < 1:
        raise SyncEnvelopeError(f"云端快照缺少合法的 envelopeVersion：{env_ver!r}")
    min_reader = raw.get("minReaderEnvelopeVersion", env_ver)
    if isinstance(min_reader, bool) or not isinstance(min_reader, int) or min_reader < 1:
        raise SyncEnvelopeError(f"云端快照缺少合法的 minReaderEnvelopeVersion：{min_reader!r}")
    if min_reader > ENVELOPE_VERSION:
        raise SyncVersionError(
            f"云端快照最低兼容读取版本要求 v{min_reader}（信封版本 v{env_ver}），"
            f"当前内核仅支持信封 v{ENVELOPE_VERSION}，已拒绝合并以保护本地状态。"
            "请先运行 ./update.sh 升级 dev-lead。",
            envelope_version=env_ver,
            min_reader_version=min_reader,
        )
    enc = raw.get("encryption")
    if enc is not None:
        if not isinstance(enc, dict) or str(enc.get("alg") or "none").strip().lower() != "none":
            raise SyncEnvelopeError(f"当前内核暂不支持该加密算法：{enc!r}，请先升级 dev-lead。")
    payload = raw.get("payload")
    if not isinstance(payload, dict):
        raise SyncEnvelopeError("云端快照缺少合法的 payload 对象。")
    for field in _PAYLOAD_LIST_FIELDS:
        if field in payload and payload[field] is not None and not isinstance(payload[field], list):
            raise SyncEnvelopeError(f"云端快照 payload.{field} 必须是 JSON 数组。")
    if "preferences" in payload and payload["preferences"] is not None and not isinstance(payload["preferences"], dict):
        raise SyncEnvelopeError("云端快照 payload.preferences 必须是 JSON 对象。")
    declared_sha = str(raw.get("contentSha256") or "").strip().lower()
    if not declared_sha:
        raise SyncIntegrityError("云端快照缺少 contentSha256 校验值，已拒绝合并。")
    actual_sha = compute_payload_sha256(payload)
    if not hmac.compare_digest(declared_sha, actual_sha):
        raise SyncIntegrityError(
            "云端快照 contentSha256 校验失败，内容可能被篡改或传输截断，已拒绝合并。"
        )
    return {
        "envelopeVersion": env_ver,
        "minReaderEnvelopeVersion": min_reader,
        "kernelVersion": str(raw.get("kernelVersion") or ""),
        "schemaVersion": as_int(raw.get("schemaVersion"), SCHEMA_VERSION),
        "exportedAtMs": as_int(raw.get("exportedAtMs"), 0),
        "sourceHostId": str(raw.get("sourceHostId") or ""),
        "contentSha256": declared_sha,
        "payload": payload,
    }


def portable_instance_view(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize an instance dict into its portable-only representation."""
    name = str(raw.get("name") or "").strip()
    if not is_valid_instance_name(name):
        return None
    updated_ms = max(0, as_int(raw.get("updated_at_ms"), 0))
    created_ms = max(0, as_int(raw.get("created_at_ms"), updated_ms))
    return {
        "name": name,
        "role": normalize_role(raw.get("role")),
        "scope": str(raw.get("scope") or "").strip(),
        "repos": [str(x).strip() for x in as_list(raw.get("repos"), raw.get("repos_json")) if str(x).strip()],
        "keywords": [str(x).strip() for x in as_list(raw.get("keywords"), raw.get("keywords_json")) if str(x).strip()],
        "header": str(raw.get("header") or "").strip(),
        "key_decisions": [str(x).strip() for x in as_list(raw.get("key_decisions"), raw.get("key_decisions_json")) if str(x).strip()],
        "rules_md": str(raw.get("rules_md") or "").strip(),
        "updated_at_text": str(raw.get("updated_at_text") or "").strip() or (ms_to_local_minute(updated_ms) if updated_ms else ""),
        "created_at_ms": created_ms,
        "updated_at_ms": updated_ms,
    }


def _resolve_portable_task_state(raw: dict[str, Any], *, updated_ms: int, created_ms: int) -> tuple[str, int | None, dict[str, Any]]:
    """Deterministically resolve v11 6-state, `archived_at_ms`, and legacy mirror columns from v1-v11 task dicts."""
    raw_state = str(raw.get("state") or "").strip()
    raw_life = str(raw.get("lifecycle_state") or "").strip()
    raw_status = str(raw.get("status") or "active").strip().lower()
    eff_status = raw_status if raw_status in VALID_TASK_STATUSES else "active"
    raw_queued = bool(raw.get("queued"))

    if raw_state:
        try:
            state = normalize_task_state(raw_state)
        except Exception:
            state = normalize_task_state(status=eff_status, queued=raw_queued)
    else:
        try:
            state = normalize_task_state(lifecycle_state=raw_life or None, status=eff_status, queued=raw_queued)
        except Exception:
            state = normalize_task_state(status=eff_status, queued=raw_queued)

    # Reconcile legacy writers (e.g. sync ext_ref conflict cancellation setting `status='cancelled'`).
    if eff_status == "cancelled" and state != "canceled":
        state = "canceled"
    elif eff_status == "done" and state != "done":
        state = "done"

    archived_at_ms = as_opt_int(raw.get("archived_at_ms"))
    if archived_at_ms is None and state == "done" and raw_life.lower() == "archived":
        archived_at_ms = updated_ms or as_opt_int(raw.get("completed_at_ms")) or created_ms
    if state != "done":
        archived_at_ms = None
    return state, archived_at_ms, derive_legacy_mirrors(state, archived_at_ms=archived_at_ms)


def portable_task_view(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a task dict into its v11 portable-only representation (strips agent_id and abs paths)."""
    tid = str(raw.get("id") or "").strip()
    lead = str(raw.get("lead_name") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not tid or not is_valid_instance_name(lead) or not title:
        return None
    updated_ms = max(0, as_int(raw.get("updated_at_ms"), 0))
    created_ms = max(0, as_int(raw.get("created_at_ms"), updated_ms))
    state, archived_at_ms, mirrors = _resolve_portable_task_state(raw, updated_ms=updated_ms, created_ms=created_ms)
    norm_ref = normalize_ext_ref(str(raw.get("ext_ref") or "")) if raw.get("ext_ref") else ""
    return {
        "id": tid, "lead_name": lead, "code": str(raw.get("code") or "").strip(),
        "title": title, "status": mirrors["status"],
        "state": state, "state_note": normalize_state_note(raw.get("state_note")),
        "version": max(1, as_int(raw.get("version"), 1)), "archived_at_ms": archived_at_ms,
        "ext_ref": norm_ref,
        "model_tier": str(raw.get("model_tier") or "").strip(),
        "summary_path": sanitize_summary_path(raw.get("summary_path")),
        "depends_on": [str(x).strip() for x in as_list(raw.get("depends_on"), raw.get("depends_on_json")) if str(x).strip()],
        "sublines": [str(x) for x in as_list(raw.get("sublines"), raw.get("sublines_json")) if str(x).strip()],
        "raw_text": str(raw.get("raw_text") or ""),
        "queued": bool(mirrors["queued"]),
        "started_at_ms": as_opt_int(raw.get("started_at_ms")),
        "started_source": str(raw.get("started_source") or "unknown").strip() or "unknown",
        "created_at_ms": created_ms, "updated_at_ms": updated_ms,
        "completed_at_ms": as_opt_int(raw.get("completed_at_ms")),
    }


def task_upsert_params(task: dict[str, Any]) -> tuple[Any, ...]:
    """Build parameter tuple for Schema v11 `tasks` upsert in `engine.py` (keeps engine zero-growth)."""
    updated_ms = max(0, as_int(task.get("updated_at_ms"), 0))
    created_ms = max(0, as_int(task.get("created_at_ms"), updated_ms))
    state, archived_at_ms, mirrors = _resolve_portable_task_state(task, updated_ms=updated_ms, created_ms=created_ms)
    ext_ref = normalize_ext_ref(str(task.get("ext_ref") or "")) or None
    return (
        task["id"], task["lead_name"], task.get("code", ""), task["title"],
        mirrors["status"], state, normalize_state_note(task.get("state_note")),
        max(1, as_int(task.get("version"), 1)), archived_at_ms, mirrors["lifecycle_state"],
        ext_ref, str(task.get("agent_id") or ""), str(task.get("model_tier") or ""),
        str(task.get("summary_path") or ""), jdumps(task.get("depends_on") or []),
        jdumps(task.get("sublines") or []), str(task.get("raw_text") or ""),
        mirrors["queued"], task.get("started_at_ms"),
        str(task.get("started_source") or "unknown"), created_ms, updated_ms, task.get("completed_at_ms"),
    )


_TASK_STATUS_RANK: dict[str, int] = {"active": 0, "cancelled": 1, "done": 2}
_TERMINAL_TASK_STATES = frozenset({"done", "canceled"})


def pick_merged_task_winner(loc: dict[str, Any], rem: dict[str, Any]) -> dict[str, Any]:
    """Pick deterministic sync winner for a task while preserving monotonic terminal states."""
    loc_term = str(loc.get("state") or "") in _TERMINAL_TASK_STATES or loc.get("status") in ("done", "cancelled")
    rem_term = str(rem.get("state") or "") in _TERMINAL_TASK_STATES or rem.get("status") in ("done", "cancelled")
    if rem_term != loc_term:
        return rem if rem_term else loc
    if rem["updated_at_ms"] != loc["updated_at_ms"]:
        return rem if rem["updated_at_ms"] > loc["updated_at_ms"] else loc
    rem_rank = _TASK_STATUS_RANK.get(str(rem.get("status") or ""), 0)
    loc_rank = _TASK_STATUS_RANK.get(str(loc.get("status") or ""), 0)
    if rem_rank != loc_rank:
        return rem if rem_rank > loc_rank else loc
    return rem if canonical_json_bytes(rem) > canonical_json_bytes(loc) else loc


def prepare_decisions_for_write(decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ensure at most one pending decision per non-empty `task_id` before SQLite upsert (zero IntegrityError)."""
    out = [dict(d) for d in decisions]
    pending_by_task: dict[str, list[dict[str, Any]]] = {}
    for dec in out:
        btid = str(dec.get("task_id") or "").strip()
        dec["task_id"] = btid
        if dec.get("status") == "pending" and btid:
            pending_by_task.setdefault(btid, []).append(dec)
    for group in pending_by_task.values():
        if len(group) <= 1:
            continue
        group.sort(key=lambda d: (-int(d.get("updated_at_ms") or 0), -int(d.get("created_at_ms") or 0), str(d.get("id") or "")))
        for loser in group[1:]:
            loser["task_id"] = ""
    return out


def portable_decision_view(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a decision dict into its portable-only representation (strips pending_ack)."""
    lead = str(raw.get("lead_name") or "").strip()
    dec_id = str(raw.get("decision_id") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not is_valid_instance_name(lead) or not dec_id or not title:
        return None
    status = str(raw.get("status") or "pending").strip().lower()
    if status not in VALID_DECISION_STATUSES:
        status = "pending"
    updated_ms = max(0, as_int(raw.get("updated_at_ms"), 0))
    created_ms = max(0, as_int(raw.get("created_at_ms"), updated_ms))
    since_ms = max(0, as_int(raw.get("since_ms"), created_ms))
    stable_id = str(raw.get("id") or "").strip()
    if not stable_id:
        digest = hashlib.sha256(f"{lead}::{dec_id}".encode("utf-8")).hexdigest()[:12]
        stable_id = f"dec-legacy-{digest}"
    return {
        "id": stable_id,
        "lead_name": lead, "decision_id": dec_id,
        "task_id": str(raw.get("task_id") or "").strip(), "title": title,
        "body": str(raw.get("body") or ""),
        "body_lines": [str(x) for x in as_list(raw.get("body_lines"), raw.get("body_lines_json"))],
        "issue_id": str(raw.get("issue_id") or "").strip(),
        "issue_url": str(raw.get("issue_url") or "").strip(),
        "options": as_list(raw.get("options"), raw.get("options_json")),
        "evidences": as_list(raw.get("evidences"), raw.get("evidences_json")),
        "raw_markdown": str(raw.get("raw_markdown") or ""),
        "status": status, "since_ms": since_ms,
        "since_source": str(raw.get("since_source") or "explicit").strip() or "explicit",
        "snoozed_until_ms": as_opt_int(raw.get("snoozed_until_ms")) if status == "pending" else None,
        "snooze_duration": str(raw.get("snooze_duration") or "").strip() if status == "pending" else "",
        "resolved_option": str(raw.get("resolved_option") or "").strip(),
        "resolved_note": str(raw.get("resolved_note") or "").strip(),
        "created_at_ms": created_ms, "updated_at_ms": updated_ms,
        "resolved_at_ms": as_opt_int(raw.get("resolved_at_ms")),
    }


def portable_inbox_view(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize an inbox row into its portable representation."""
    eid = str(raw.get("id") or "").strip()
    lead = str(raw.get("lead_name") or "").strip()
    msg = str(raw.get("message") or "").strip()
    if not eid or not is_valid_instance_name(lead) or not msg:
        return None
    meta = raw.get("meta")
    if not isinstance(meta, dict):
        meta = jloads(raw.get("meta_json"), {}) if isinstance(raw.get("meta_json"), str) else {}
    return {
        "id": eid, "lead_name": lead,
        "source": str(raw.get("source") or "panel").strip() or "panel",
        "sender": str(raw.get("sender") or "").strip(),
        "title": str(raw.get("title") or "").strip(), "message": msg,
        "decision_id": str(raw.get("decision_id") or "").strip(),
        "task_id": str(raw.get("task_id") or "").strip(),
        "ext_ref": normalize_ext_ref(str(raw.get("ext_ref") or "")) if raw.get("ext_ref") else "",
        "depends_on": [str(x).strip() for x in as_list(raw.get("depends_on"), raw.get("depends_on_json")) if str(x).strip()],
        "meta": sanitize_inbox_meta(meta),
        "created_at_ms": max(0, as_int(raw.get("created_at_ms"), 0)),
        "consumed_at_ms": as_opt_int(raw.get("consumed_at_ms")),
    }


__all__ = [
    "ENVELOPE_VERSION", "MIN_READER_ENVELOPE_VERSION", "SyncEnvelopeError",
    "SyncIntegrityError", "SyncVersionError", "VALID_DECISION_STATUSES",
    "VALID_TASK_STATUSES", "as_int", "as_list", "as_opt_int", "build_envelope",
    "canonical_json_bytes", "compute_payload_sha256", "compute_text_sha256",
    "pick_merged_task_winner", "portable_decision_view", "portable_inbox_view",
    "portable_instance_view", "portable_task_view", "prepare_decisions_for_write",
    "sanitize_inbox_meta", "sanitize_summary_path", "task_upsert_params", "validate_envelope",
]
