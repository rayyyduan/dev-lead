"""Deterministic row-level and 3-way merge engine for cloud state sync.

Pure data logic with zero SQLite or network I/O; Python 3.12 standard library only.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from core.store_comms import prune_sync_tombstones
from .envelope import (
    ENVELOPE_VERSION, MIN_READER_ENVELOPE_VERSION, SyncEnvelopeError,
    SyncIntegrityError, SyncVersionError, as_int, build_envelope,
    canonical_json_bytes, compute_payload_sha256, compute_text_sha256,
    portable_decision_view, portable_inbox_view, portable_instance_view,
    portable_task_view, sanitize_inbox_meta, sanitize_summary_path,
    validate_envelope,
)
from core.utils import DEFAULT_HARNESS, is_valid_instance_name, normalize_ext_ref, now_ms

_TASK_STATUS_RANK: dict[str, int] = {"active": 0, "cancelled": 1, "done": 2}
_DECISION_STATUS_RANK: dict[str, int] = {"pending": 0, "cancelled": 1, "resolved": 2}


def _portable_equal(a: dict[str, Any], b: dict[str, Any], ignore: frozenset[str] = frozenset()) -> bool:
    return {k: v for k, v in a.items() if k not in ignore} == {k: v for k, v in b.items() if k not in ignore}


def _min_pos(a: int, b: int, fallback: int) -> int:
    vals = [x for x in (a, b) if x > 0]
    return min(vals) if vals else fallback


def _merge_instances(
    local_rows: list[dict[str, Any]],
    remote_rows: list[dict[str, Any]],
    tomb_map: dict[tuple[str, str], int],
) -> tuple[dict[str, dict[str, Any]], list[str], dict[str, int], set[str]]:
    local_full = {str(r["name"]): r for r in local_rows if is_valid_instance_name(str(r.get("name") or ""))}
    local_port = {k: portable_instance_view(v) for k, v in local_full.items()}
    remote_port: dict[str, dict[str, Any]] = {}
    remote_has_rules: dict[str, bool] = {}
    for item in remote_rows:
        if isinstance(item, dict) and (v := portable_instance_view(item)) is not None:
            remote_port[v["name"]] = v
            remote_has_rules[v["name"]] = "rules_md" in item

    merged: dict[str, dict[str, Any]] = {}
    deleted: list[str] = []
    affected: set[str] = set()
    stats = {"added": 0, "updated": 0, "deleted": 0, "unchanged": 0}

    for name in sorted(set(local_full) | set(remote_port)):
        tomb_ts = tomb_map.get(("instance", name), 0)
        loc_raw, loc, rem = local_full.get(name), local_port.get(name), remote_port.get(name)
        if loc is not None and loc["updated_at_ms"] <= tomb_ts:
            loc = None
        if rem is not None and rem["updated_at_ms"] <= tomb_ts:
            rem = None

        if loc is None and rem is None:
            if loc_raw is not None:
                deleted.append(name)
                stats["deleted"] += 1
            continue
        if loc is not None and rem is None:
            merged[name] = dict(loc_raw)  # type: ignore[arg-type]
            stats["unchanged"] += 1
            continue
        if loc is None and rem is not None:
            merged[name] = {
                **rem, "workspace": "", "monitors": [], "owner_session": "",
                "owner_harness": DEFAULT_HARNESS, "owner_cwd": "", "owner_updated_at_ms": 0,
            }
            affected.add(name)
            stats["added" if loc_raw is None else "updated"] += 1
            continue

        assert loc is not None and rem is not None and loc_raw is not None
        if rem["updated_at_ms"] != loc["updated_at_ms"]:
            winner = rem if rem["updated_at_ms"] > loc["updated_at_ms"] else loc
        else:
            winner = rem if canonical_json_bytes(rem) > canonical_json_bytes(loc) else loc

        created_ms = _min_pos(loc["created_at_ms"], rem["created_at_ms"], winner["created_at_ms"])
        effective_winner = dict(winner)
        if winner is rem and not remote_has_rules.get(name, False) and loc.get("rules_md"):
            effective_winner["rules_md"] = loc["rules_md"]
        merged[name] = {
            **effective_winner, "created_at_ms": created_ms,
            "workspace": str(loc_raw.get("workspace") or ""),
            "monitors": list(loc_raw.get("monitors") or []),
            "owner_session": str(loc_raw.get("owner_session") or ""),
            "owner_harness": str(loc_raw.get("owner_harness") or DEFAULT_HARNESS),
            "owner_cwd": str(loc_raw.get("owner_cwd") or ""),
            "owner_updated_at_ms": int(loc_raw.get("owner_updated_at_ms") or 0),
        }
        if not _portable_equal(loc, effective_winner) or created_ms != loc["created_at_ms"]:
            affected.add(name)
            stats["updated"] += 1
        else:
            stats["unchanged"] += 1
    return merged, deleted, stats, affected


def _resolve_active_ext_ref_conflicts(
    merged: dict[str, dict[str, Any]],
    local_ids: set[str],
    stats: dict[str, int],
    affected: set[str],
    now_ms_val: int,
) -> list[dict[str, Any]]:
    by_ext_ref: dict[str, list[dict[str, Any]]] = {}
    for task in merged.values():
        ref = normalize_ext_ref(str(task.get("ext_ref") or ""))
        if task.get("status") == "active" and ref:
            task["ext_ref"] = ref
            by_ext_ref.setdefault(ref, []).append(task)

    conflicts: list[dict[str, Any]] = []
    for ext_ref, group in sorted(by_ext_ref.items()):
        if len(group) <= 1:
            continue
        group.sort(key=lambda t: (-int(t["updated_at_ms"]), int(t["created_at_ms"]), str(t["id"])))
        winner = group[0]
        for loser in group[1:]:
            loser["status"] = "cancelled"
            loser["completed_at_ms"] = now_ms_val
            loser["updated_at_ms"] = max(int(loser["updated_at_ms"]), now_ms_val)
            note = f"[云同步去重] 活跃 ext_ref ({ext_ref}) 与任务 {winner['id']}（{winner['lead_name']}）冲突，已自动取消"
            sublines = list(loser.get("sublines") or [])
            if note not in sublines:
                sublines.append(note)
            loser["sublines"] = sublines
            affected.add(str(loser["lead_name"]))
            if loser["id"] in local_ids and stats["unchanged"] > 0:
                stats["unchanged"] -= 1
                stats["updated"] += 1
            conflicts.append({
                "kind": "task_ext_ref_conflict", "extRef": ext_ref,
                "winnerTaskId": winner["id"], "winnerLead": winner["lead_name"],
                "cancelledTaskId": loser["id"], "cancelledLead": loser["lead_name"],
                "reason": (
                    f"多机并发新增相同 ext_ref（{ext_ref}）的进行中任务，"
                    f"已保留 {winner['id']}（{winner['lead_name']}），并将重复任务 {loser['id']} 标记为 cancelled。"
                ),
            })
    return conflicts


def _merge_tasks(
    local_rows: list[dict[str, Any]],
    remote_rows: list[dict[str, Any]],
    surviving_leads: set[str],
    tomb_map: dict[tuple[str, str], int],
    *,
    now_ms_val: int,
) -> tuple[dict[str, dict[str, Any]], list[str], list[dict[str, Any]], dict[str, int], set[str]]:
    local_full = {str(r["id"]): r for r in local_rows if str(r.get("id") or "").strip()}
    local_port = {k: portable_task_view(v) for k, v in local_full.items()}
    remote_port = {
        v["id"]: v for item in remote_rows
        if isinstance(item, dict) and (v := portable_task_view(item)) is not None
    }

    merged: dict[str, dict[str, Any]] = {}
    deleted: list[str] = []
    affected: set[str] = set()
    stats = {"added": 0, "updated": 0, "deleted": 0, "unchanged": 0}

    for tid in sorted(set(local_full) | set(remote_port)):
        loc_raw, loc, rem = local_full.get(tid), local_port.get(tid), remote_port.get(tid)
        if loc is not None and loc["lead_name"] not in surviving_leads:
            loc = None
        if rem is not None and rem["lead_name"] not in surviving_leads:
            rem = None
        lead_ref = rem["lead_name"] if rem else (loc["lead_name"] if loc else "")
        tomb_ts = max(tomb_map.get(("task", tid), 0), tomb_map.get(("instance", lead_ref), 0))
        if loc is not None and loc["updated_at_ms"] <= tomb_ts:
            loc = None
        if rem is not None and rem["updated_at_ms"] <= tomb_ts:
            rem = None

        if loc is None and rem is None:
            if loc_raw is not None and str(loc_raw.get("lead_name") or "") in surviving_leads:
                deleted.append(tid)
                affected.add(str(loc_raw["lead_name"]))
                stats["deleted"] += 1
            continue
        if loc is not None and rem is None:
            merged[tid] = dict(loc_raw)  # type: ignore[arg-type]
            stats["unchanged"] += 1
            continue
        if loc is None and rem is not None:
            merged[tid] = {**rem, "agent_id": ""}
            affected.add(rem["lead_name"])
            stats["added" if loc_raw is None else "updated"] += 1
            continue

        assert loc is not None and rem is not None and loc_raw is not None
        if rem["updated_at_ms"] != loc["updated_at_ms"]:
            winner = rem if rem["updated_at_ms"] > loc["updated_at_ms"] else loc
        elif _TASK_STATUS_RANK[rem["status"]] != _TASK_STATUS_RANK[loc["status"]]:
            winner = rem if _TASK_STATUS_RANK[rem["status"]] > _TASK_STATUS_RANK[loc["status"]] else loc
        else:
            winner = rem if canonical_json_bytes(rem) > canonical_json_bytes(loc) else loc

        created_ms = _min_pos(loc["created_at_ms"], rem["created_at_ms"], winner["created_at_ms"])
        merged[tid] = {
            **winner, "created_at_ms": created_ms,
            "agent_id": str(loc_raw.get("agent_id") or ""),
            "summary_path": winner["summary_path"] or str(loc_raw.get("summary_path") or ""),
        }
        if not _portable_equal(loc, winner) or created_ms != loc["created_at_ms"]:
            affected.update({merged[tid]["lead_name"], loc["lead_name"]} & surviving_leads)
            stats["updated"] += 1
        else:
            stats["unchanged"] += 1

    conflicts = _resolve_active_ext_ref_conflicts(merged, set(local_full), stats, affected, now_ms_val)
    return merged, deleted, conflicts, stats, affected


_DISPLAY_ID_NUM_RE = re.compile(r"^([A-Za-z]+[-_]?)([1-9]\d*)$")


def _allocate_next_display_id(original_id: str, used: set[str]) -> str:
    """Allocate the next free display ID (e.g. `P12` -> `P13`, `D-1` -> `D-2`, `foo` -> `foo-2`)."""
    match = _DISPLAY_ID_NUM_RE.match(original_id.strip())
    if match:
        prefix = match.group(1)
        max_n = int(match.group(2))
        for existing in used:
            m_ex = _DISPLAY_ID_NUM_RE.match(existing.strip())
            if m_ex and m_ex.group(1).lower() == prefix.lower():
                max_n = max(max_n, int(m_ex.group(2)))
        n = max_n + 1
        while f"{prefix}{n}" in used:
            n += 1
        return f"{prefix}{n}"
    suffix = 2
    while f"{original_id}-{suffix}" in used:
        suffix += 1
    return f"{original_id}-{suffix}"


def _resolve_decision_display_id_conflicts(
    merged: dict[str, dict[str, Any]],
    local_ids: set[str],
    stats: dict[str, int],
    affected: set[str],
) -> list[dict[str, Any]]:
    """Keep all distinct offline decisions when `(lead_name, decision_id)` collides by renumbering later ones."""
    used_by_lead: dict[str, set[str]] = {}
    by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for dec in merged.values():
        lead = str(dec["lead_name"])
        dec_id = str(dec["decision_id"])
        used_by_lead.setdefault(lead, set()).add(dec_id)
        by_pair.setdefault((lead, dec_id), []).append(dec)

    conflicts: list[dict[str, Any]] = []
    for (lead, orig_dec_id), group in sorted(by_pair.items()):
        if len(group) <= 1:
            continue
        group.sort(
            key=lambda d: (
                int(d["created_at_ms"]),
                int(d["since_ms"]),
                -_DECISION_STATUS_RANK.get(str(d.get("status") or "pending"), 0),
                str(d["id"]),
            )
        )
        winner = group[0]
        used = used_by_lead.setdefault(lead, set())
        for loser in group[1:]:
            new_dec_id = _allocate_next_display_id(orig_dec_id, used)
            used.add(new_dec_id)
            loser["decision_id"] = new_dec_id
            affected.add(lead)
            if loser["id"] in local_ids and stats["unchanged"] > 0:
                stats["unchanged"] -= 1
                stats["updated"] += 1
            conflicts.append({
                "kind": "decision_id_conflict",
                "leadName": lead,
                "originalDecisionId": orig_dec_id,
                "winnerId": winner["id"],
                "winnerTitle": winner["title"],
                "reassignedId": loser["id"],
                "reassignedTitle": loser["title"],
                "newDecisionId": new_dec_id,
                "reason": (
                    f"多机离线各自创建了相同展示号 {lead}::{orig_dec_id}，"
                    f"已保留两条决策：原编号归属「{winner['title']}」（{winner['id']}），"
                    f"另一条「{loser['title']}」（{loser['id']}）已自动重编号为 {new_dec_id}。"
                ),
            })
    return conflicts


def _merge_decisions(
    local_rows: list[dict[str, Any]],
    remote_rows: list[dict[str, Any]],
    surviving_leads: set[str],
    tomb_map: dict[tuple[str, str], int],
) -> tuple[dict[str, dict[str, Any]], list[str], list[dict[str, Any]], dict[str, int], set[str]]:
    local_full: dict[str, dict[str, Any]] = {}
    local_port: dict[str, dict[str, Any]] = {}
    for row in local_rows:
        view = portable_decision_view(row)
        if view is not None:
            dec_pk = str(view["id"])
            local_full[dec_pk] = row
            local_port[dec_pk] = view
    remote_port = {
        v["id"]: v for item in remote_rows
        if isinstance(item, dict) and (v := portable_decision_view(item)) is not None
    }

    merged: dict[str, dict[str, Any]] = {}
    deleted_ids: list[str] = []
    affected: set[str] = set()
    stats = {"added": 0, "updated": 0, "deleted": 0, "unchanged": 0}

    for dec_pk in sorted(set(local_full) | set(remote_port)):
        loc_raw, loc, rem = local_full.get(dec_pk), local_port.get(dec_pk), remote_port.get(dec_pk)
        if loc is not None and loc["lead_name"] not in surviving_leads:
            loc = None
        if rem is not None and rem["lead_name"] not in surviving_leads:
            rem = None

        lead_ref = rem["lead_name"] if rem else (loc["lead_name"] if loc else "")
        dec_id_ref = rem["decision_id"] if rem else (loc["decision_id"] if loc else "")
        tomb_ts = max(
            tomb_map.get(("decision", dec_pk), 0),
            tomb_map.get(("decision", f"{lead_ref}::{dec_id_ref}"), 0) if (lead_ref and dec_id_ref) else 0,
            tomb_map.get(("instance", lead_ref), 0) if lead_ref else 0,
        )
        if loc is not None and loc["updated_at_ms"] <= tomb_ts:
            loc = None
        if rem is not None and rem["updated_at_ms"] <= tomb_ts:
            rem = None

        if loc is None and rem is None:
            if loc_raw is not None and str(loc_raw.get("lead_name") or "") in surviving_leads:
                deleted_ids.append(dec_pk)
                affected.add(str(loc_raw["lead_name"]))
                stats["deleted"] += 1
            continue
        if loc is not None and rem is None:
            merged[dec_pk] = dict(loc_raw)  # type: ignore[arg-type]
            stats["unchanged"] += 1
            continue
        if loc is None and rem is not None:
            merged[dec_pk] = {**rem, "id": dec_pk, "pending_ack": None}
            affected.add(rem["lead_name"])
            stats["added" if loc_raw is None else "updated"] += 1
            continue

        assert loc is not None and rem is not None and loc_raw is not None
        loc_term, rem_term = loc["status"] in ("resolved", "cancelled"), rem["status"] in ("resolved", "cancelled")
        if rem_term != loc_term:
            winner = rem if rem_term else loc
        elif rem["updated_at_ms"] != loc["updated_at_ms"]:
            winner = rem if rem["updated_at_ms"] > loc["updated_at_ms"] else loc
        elif _DECISION_STATUS_RANK[rem["status"]] != _DECISION_STATUS_RANK[loc["status"]]:
            winner = rem if _DECISION_STATUS_RANK[rem["status"]] > _DECISION_STATUS_RANK[loc["status"]] else loc
        else:
            winner = rem if canonical_json_bytes(rem) > canonical_json_bytes(loc) else loc

        created_ms = _min_pos(loc["created_at_ms"], rem["created_at_ms"], winner["created_at_ms"])
        merged[dec_pk] = {
            **winner, "id": dec_pk, "created_at_ms": created_ms,
            "pending_ack": loc_raw.get("pending_ack") if winner["status"] == "pending" else None,
            "snoozed_until_ms": winner["snoozed_until_ms"] if winner["status"] == "pending" else None,
            "snooze_duration": winner["snooze_duration"] if winner["status"] == "pending" else "",
        }
        if not _portable_equal(loc, winner, ignore=frozenset({"id"})) or created_ms != loc["created_at_ms"]:
            affected.update({merged[dec_pk]["lead_name"], loc["lead_name"]} & surviving_leads)
            stats["updated"] += 1
        else:
            stats["unchanged"] += 1

    conflicts = _resolve_decision_display_id_conflicts(merged, set(local_full), stats, affected)
    return merged, deleted_ids, conflicts, stats, affected


def _merge_inbox(
    local_rows: list[dict[str, Any]],
    remote_rows: list[dict[str, Any]],
    surviving_leads: set[str],
    tomb_map: dict[tuple[str, str], int],
) -> tuple[dict[str, dict[str, Any]], list[str], dict[str, int]]:
    local_by_id = {v["id"]: v for r in local_rows if (v := portable_inbox_view(r)) is not None}
    remote_by_id = {v["id"]: v for r in remote_rows if isinstance(r, dict) and (v := portable_inbox_view(r)) is not None}
    merged: dict[str, dict[str, Any]] = {}
    deleted: list[str] = []
    stats = {"added": 0, "updated": 0, "deleted": 0, "unchanged": 0}

    for eid in sorted(set(local_by_id) | set(remote_by_id)):
        loc_raw = local_by_id.get(eid)
        loc, rem = loc_raw, remote_by_id.get(eid)
        if loc is not None and (loc["lead_name"] not in surviving_leads or loc["created_at_ms"] <= tomb_map.get(("instance", loc["lead_name"]), 0)):
            loc = None
        if rem is not None and (rem["lead_name"] not in surviving_leads or rem["created_at_ms"] <= tomb_map.get(("instance", rem["lead_name"]), 0)):
            rem = None
        if loc is None and rem is None:
            if loc_raw is not None and loc_raw["lead_name"] in surviving_leads:
                deleted.append(eid)
                stats["deleted"] += 1
            continue
        if loc is not None and rem is None:
            merged[eid] = loc
            stats["unchanged"] += 1
            continue
        if loc is None and rem is not None:
            merged[eid] = rem
            stats["added"] += 1
            continue
        assert loc is not None and rem is not None
        consumed_vals = [v for v in (loc["consumed_at_ms"], rem["consumed_at_ms"]) if isinstance(v, int)]
        consumed = min(consumed_vals) if consumed_vals else None
        merged[eid] = {**loc, "consumed_at_ms": consumed}
        stats["updated" if consumed != loc["consumed_at_ms"] else "unchanged"] += 1
    return merged, deleted, stats


def _next_conflict_backup_path(home: Path, ts: int) -> Path:
    cand = home / f"preferences.conflict-{ts}.md"
    idx = 1
    while cand.exists():
        cand = home / f"preferences.conflict-{ts}-{idx}.md"
        idx += 1
    return cand


def _merge_preferences(
    local_pref: dict[str, Any], remote_pref: Any, *,
    base_sha256: str | None, home: Path, now_ms_val: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    loc_exists, loc_text = bool(local_pref.get("exists")), str(local_pref.get("content") or "")
    loc_sha = compute_text_sha256(loc_text) if loc_exists else ""
    loc_ts = as_int(local_pref.get("updatedAtMs"), 0)

    rem_obj = remote_pref if isinstance(remote_pref, dict) else {}
    rem_exists, rem_text = bool(rem_obj.get("exists")), str(rem_obj.get("content") or "")
    rem_sha = compute_text_sha256(rem_text) if rem_exists else ""
    rem_ts = as_int(rem_obj.get("updatedAtMs"), 0)

    def _plan(action: str, exists: bool, text: str, sha: str, ts: int, bak_path: str | None = None, bak_text: str | None = None) -> dict[str, Any]:
        return {"action": action, "exists": exists, "content": text, "sha256": sha, "updatedAtMs": ts, "backupPath": bak_path, "backupContent": bak_text}

    if loc_sha == rem_sha:
        return _plan("unchanged", loc_exists, loc_text, loc_sha, max(loc_ts, rem_ts)), []
    if not loc_exists and rem_exists:
        return _plan("adopted_remote", True, rem_text, rem_sha, rem_ts), []
    if loc_exists and not rem_exists:
        return _plan("kept_local", True, loc_text, loc_sha, loc_ts), []
    if base_sha256 is not None:
        if loc_sha == base_sha256 and rem_sha != base_sha256:
            return _plan("adopted_remote", True, rem_text, rem_sha, rem_ts), []
        if rem_sha == base_sha256 and loc_sha != base_sha256:
            return _plan("kept_local", True, loc_text, loc_sha, loc_ts), []

    remote_wins = (rem_ts > loc_ts) or (rem_ts == loc_ts and rem_sha > loc_sha)
    backup_path = _next_conflict_backup_path(home, now_ms_val)
    winner_text, winner_sha, winner_ts = (rem_text, rem_sha, rem_ts) if remote_wins else (loc_text, loc_sha, loc_ts)
    loser_text = loc_text if remote_wins else rem_text
    conflict = {
        "kind": "preferences_conflict", "winner": "remote" if remote_wins else "local",
        "loser": "local" if remote_wins else "remote", "localUpdatedAtMs": loc_ts,
        "remoteUpdatedAtMs": rem_ts, "localSha256": loc_sha, "remoteSha256": rem_sha,
        "backupPath": str(backup_path),
        "reason": f"本机与远端均修改了 preferences.md，已保留较新版本（{'远端' if remote_wins else '本机'}），被覆盖内容已完整备份至 {backup_path.name}。",
    }
    return _plan("conflict_remote_won" if remote_wins else "conflict_local_won", True, winner_text, winner_sha, winner_ts, str(backup_path), loser_text), [conflict]


def _safe_list(val: Any) -> list[Any]:
    return list(val) if isinstance(val, list) else []


def merge_snapshots(
    local_state: dict[str, Any], remote_payload: dict[str, Any], *,
    base_preferences_sha256: str | None, home: Path, now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Compute a complete deterministic merge plan between local state and remote payload."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    merged_tombs = prune_sync_tombstones(
        _safe_list(local_state.get("tombstones")) + _safe_list(remote_payload.get("tombstones")),
        now_ms_val=ref_ms,
    )
    tomb_map = {(t["kind"], t["key"]): int(t["deletedAtMs"]) for t in merged_tombs}
    instances, del_instances, inst_stats, inst_affected = _merge_instances(
        _safe_list(local_state.get("instances")), _safe_list(remote_payload.get("instances")), tomb_map,
    )
    surviving = set(instances)
    tasks, del_tasks, task_conflicts, task_stats, task_affected = _merge_tasks(
        _safe_list(local_state.get("tasks")), _safe_list(remote_payload.get("tasks")),
        surviving, tomb_map, now_ms_val=ref_ms,
    )
    decisions, del_decisions, dec_conflicts, dec_stats, dec_affected = _merge_decisions(
        _safe_list(local_state.get("decisions")), _safe_list(remote_payload.get("decisions")),
        surviving, tomb_map,
    )
    inbox, del_inbox, inbox_stats = _merge_inbox(
        _safe_list(local_state.get("inbox")), _safe_list(remote_payload.get("inbox")), surviving, tomb_map,
    )
    pref_plan, pref_conflicts = _merge_preferences(
        dict(local_state.get("preferences") or {}), remote_payload.get("preferences"),
        base_sha256=base_preferences_sha256, home=home, now_ms_val=ref_ms,
    )
    return {
        "instances": instances, "deletedInstances": del_instances, "tasks": tasks, "deletedTasks": del_tasks,
        "decisions": decisions, "deletedDecisions": del_decisions, "inbox": inbox, "deletedInbox": del_inbox,
        "tombstones": merged_tombs, "preferences": pref_plan,
        "affectedLeads": sorted((inst_affected | task_affected | dec_affected) & surviving),
        "conflicts": [*task_conflicts, *dec_conflicts, *pref_conflicts],
        "changes": {"instances": inst_stats, "tasks": task_stats, "decisions": dec_stats, "inbox": inbox_stats, "preferences": pref_plan["action"]},
        "counts": {
            "instances": len(instances), "tasks": len(tasks),
            "activeTasks": sum(1 for t in tasks.values() if t["status"] == "active"),
            "decisions": len(decisions), "pendingDecisions": sum(1 for d in decisions.values() if d["status"] == "pending"),
            "inbox": len(inbox), "tombstones": len(merged_tombs),
        },
    }


__all__ = [
    "ENVELOPE_VERSION", "MIN_READER_ENVELOPE_VERSION", "SyncEnvelopeError",
    "SyncIntegrityError", "SyncVersionError", "build_envelope", "canonical_json_bytes",
    "compute_payload_sha256", "compute_text_sha256", "merge_snapshots",
    "sanitize_inbox_meta", "sanitize_summary_path", "validate_envelope",
]
