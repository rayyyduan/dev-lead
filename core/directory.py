"""Progressive DB-backed lead directory & deterministic zero-token routing.

Reads directly from SQLite `instances`, `tasks`, `decisions`, and Watchdog
without any stale `registry.json` cache file.
"""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path, PurePath
from typing import Any

from .extensions import get_health_evaluator
from .schema import open_db
from .store import ACTIVE_TASK_STATES, list_decisions, list_instances, list_tasks
from .utils import DEFAULT_HARNESS, ROLE_LEAD, ROLE_META, db_path_for, ms_to_iso, resolve_home

_CMD_PREFIX_RE = re.compile(r"^(?:/compact\s+)?/dev-lead(?:\s+|$)", re.IGNORECASE)
_ASCII_ONLY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$", re.IGNORECASE)
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,}", re.IGNORECASE)
_CJK_CHUNK_RE = re.compile(r"[\u4e00-\u9fff]+")
_CJK_EDGE_PARTICLES = "与和及的等或之"
_SCOPE_ASCII_STOP = frozenset({
    "the", "and", "for", "with", "from", "this", "that", "into", "onto",
    "about", "all", "any", "etc", "via", "per", "not", "but", "are", "was", "dev", "lead",
})
_SCOPE_CJK_STOP = frozenset({
    "负责", "范围", "处理", "问题", "相关", "以及", "其他", "所有", "日常", "通用",
    "维护", "管理", "支持", "工作", "任务", "大管家", "实例", "边界", "一句", "说明",
    "职责", "主要", "包括", "涵盖", "涉及", "用于", "进行",
})


def _norm_path(raw: str) -> str:
    cleaned = str(raw or "").strip()
    return os.path.normpath(os.path.expanduser(cleaned)) if cleaned else ""


def _cwd_matches_repo(cwd_norm: str, repo_raw: str) -> tuple[bool, int]:
    if not cwd_norm:
        return False, 0
    repo_norm = _norm_path(repo_raw)
    if not repo_norm or repo_norm in ("/", ".", "\\") or (len(repo_norm) == 3 and repo_norm[1:] in (":\\", ":/")):
        return False, 0
    if cwd_norm == repo_norm:
        return True, len(repo_norm)
    try:
        if PurePath(cwd_norm).is_relative_to(PurePath(repo_norm)):
            return True, len(repo_norm)
    except ValueError:
        pass
    return False, 0


def _term_in_query(term: str, query_lower: str) -> bool:
    low = str(term or "").strip().lower()
    if not low or not query_lower:
        return False
    if _ASCII_ONLY_RE.match(low):
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(low)}(?![a-z0-9])", query_lower))
    return low in query_lower


def _match_scope_fragments(scope: str, query_lower: str, *, excluded: set[str], limit: int = 3) -> list[str]:
    if not scope or not query_lower:
        return []
    matched: list[str] = []
    seen = set(excluded)
    for tok in _ASCII_TOKEN_RE.findall(scope):
        low = tok.lower()
        if low in _SCOPE_ASCII_STOP or low in seen:
            continue
        if _term_in_query(low, query_lower):
            seen.add(low)
            matched.append(tok)
            if len(matched) >= limit:
                return matched
    for chunk in _CJK_CHUNK_RE.findall(scope):
        n = len(chunk)
        idx = 0
        while idx <= n - 2:
            if chunk[idx : idx + 2] in query_lower:
                end = idx + 2
                while end < n and chunk[idx : end + 1] in query_lower:
                    end += 1
                frag = chunk[idx:end].strip(_CJK_EDGE_PARTICLES)
                if len(frag) >= 2 and frag not in _SCOPE_CJK_STOP and frag not in seen:
                    seen.add(frag)
                    matched.append(frag)
                    if len(matched) >= limit:
                        return matched
                idx = end
            else:
                idx += 1
    return matched


def list_lead_directory(
    conn: sqlite3.Connection,
    home: str | Path | None = None,
    *,
    now_ms_val: int | None = None,
) -> list[dict[str, Any]]:
    """Build live lead directory entries directly from DB `instances`, `tasks`, `decisions`, and Watchdog."""
    leads: list[dict[str, Any]] = []
    for inst in list_instances(conn):
        name = inst["name"]
        pending_count = len(list_decisions(conn, name, status="pending"))
        active_tasks = list_tasks(conn, name, state=ACTIVE_TASK_STATES)
        alert_count = 0
        if home is not None and active_tasks:
            health_evaluator = get_health_evaluator()
            if callable(health_evaluator):
                health = health_evaluator(conn, home, name, now_ms_val=now_ms_val)
                alert_count = int(health.get("alertCount") or 0) if isinstance(health, dict) else 0
        repos = list(inst["repos"])
        if not repos and inst["workspace"]:
            repos = [inst["workspace"]]
        leads.append({
            "name": name,
            "role": inst["role"],
            "scope": inst["scope"],
            "repos": repos,
            "keywords": list(inst["keywords"]),
            "harness": inst["owner_harness"] or DEFAULT_HARNESS,
            "owner": inst["owner_session"],
            "pending_count": pending_count,
            "in_progress_count": len(active_tasks),
            "alert_count": alert_count,
            "updated_at": ms_to_iso(inst["updated_at_ms"]) if inst["updated_at_ms"] else "",
        })
    return leads


def _resolve_leads_source(source: str | Path | sqlite3.Connection | list[dict[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(source, list):
        return source
    if isinstance(source, sqlite3.Connection):
        return list_lead_directory(source)
    home_path = resolve_home(source)
    if not db_path_for(home_path).is_file():
        return []
    conn = open_db(home_path)
    try:
        return list_lead_directory(conn, home_path)
    finally:
        conn.close()


def match_leads(
    source: str | Path | sqlite3.Connection | list[dict[str, Any]],
    *,
    query_text: str = "",
    cwd: str = "",
    include_meta: bool = True,
) -> list[dict[str, Any]]:
    """Deterministic zero-token routing directly over DB `instances`."""
    leads = _resolve_leads_source(source)
    if not leads:
        return []
    eff_query = _CMD_PREFIX_RE.sub("", str(query_text or "").strip(), count=1).strip()
    query_lower = eff_query.lower()
    cwd_norm = _norm_path(cwd)
    scored: list[tuple[tuple[int, int, int, str], dict[str, Any]]] = []

    for entry in leads:
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        if not include_meta and str(entry.get("role") or ROLE_LEAD).lower() == ROLE_META:
            continue
        score = 0
        reasons: list[str] = []
        best_repo_len = 0
        matched_lower: set[str] = set()

        for repo in entry.get("repos") or []:
            hit, rlen = _cwd_matches_repo(cwd_norm, str(repo))
            if hit and rlen > best_repo_len:
                best_repo_len = rlen
        if best_repo_len > 0:
            score += 50
            reasons.append("repo")

        if query_lower:
            seen_kw: set[str] = set()
            for kw in entry.get("keywords") or []:
                kw_clean = str(kw).strip()
                kw_low = kw_clean.lower()
                if kw_clean and kw_low not in seen_kw and _term_in_query(kw_clean, query_lower):
                    seen_kw.add(kw_low)
                    matched_lower.add(kw_low)
                    score += 20
                    reasons.append(f"keyword:{kw_clean}")
            if _term_in_query(name, query_lower):
                matched_lower.add(name.lower())
                score += 25
                reasons.append(f"name:{name}")
            scope = str(entry.get("scope") or "").strip()
            if scope:
                for frag in _match_scope_fragments(scope, query_lower, excluded=matched_lower):
                    score += 10
                    reasons.append(f"scope:{frag}")

        if score <= 0:
            continue
        cand = dict(entry)
        cand["score"] = score
        cand["matched_reasons"] = reasons
        scored.append(((-score, -best_repo_len, -len(reasons), name), cand))

    scored.sort(key=lambda pair: pair[0])
    return [cand for _, cand in scored]


def _one_line(text: str, max_len: int = 60) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "").strip())
    return cleaned[: max_len - 1].rstrip() + "…" if len(cleaned) > max_len else cleaned


def format_compact_directory(
    source: str | Path | sqlite3.Connection | list[dict[str, Any]],
    *,
    exclude_lead: str = "",
    max_entries: int = 12,
) -> str:
    """Format strictly 1-line-per-lead compact directory for active siblings."""
    if max_entries <= 0:
        return ""
    excluded = str(exclude_lead or "").strip()
    filtered = [e for e in _resolve_leads_source(source) if e.get("name") and str(e["name"]) != excluded]
    if not filtered:
        return ""
    lines: list[str] = []
    for entry in filtered[:max_entries]:
        name = _one_line(str(entry["name"]), 48)
        scope = _one_line(str(entry.get("scope") or ""), 60) or "（未声明）"
        parts = [f"负责：{scope}"]
        repos = [_one_line(str(r), 80) for r in (entry.get("repos") or []) if str(r).strip()]
        if repos:
            parts.append(f"仓库：{', '.join(repos[:2])}" + (f" 等{len(repos)}个" if len(repos) > 2 else ""))
        kws = [_one_line(str(k), 24) for k in (entry.get("keywords") or []) if str(k).strip()]
        if kws:
            parts.append(f"关键词：{', '.join(kws[:5])}" + ("…" if len(kws) > 5 else ""))
        parts.append(f"待拍板 {int(entry.get('pending_count') or 0)} / 在途 {int(entry.get('in_progress_count') or 0)}")
        lines.append(f"- `{name}`（{' | '.join(parts)}）")
    if len(filtered) > max_entries:
        lines.append(f"- … 其余 {len(filtered) - max_entries} 个大管家已省略")
    return "\n".join(lines)


def format_meta_directory(
    source: str | Path | sqlite3.Connection | list[dict[str, Any]],
    *,
    exclude_lead: str = "",
    max_entries: int = 24,
) -> str:
    """Format L1 global directory for Meta-Lead showing scope, repos, harness, pending, in-progress, and alerts."""
    if max_entries <= 0:
        return ""
    excluded = str(exclude_lead or "").strip()
    filtered = [e for e in _resolve_leads_source(source) if e.get("name") and str(e["name"]) != excluded]
    if not filtered:
        return ""
    lines: list[str] = []
    for entry in filtered[:max_entries]:
        name = _one_line(str(entry["name"]), 48)
        role_tag = " [meta]" if str(entry.get("role") or ROLE_LEAD).lower() == ROLE_META else ""
        scope = _one_line(str(entry.get("scope") or ""), 60) or "（未声明）"
        parts = [f"负责：{scope}"]
        repos = [_one_line(str(r), 80) for r in (entry.get("repos") or []) if str(r).strip()]
        if repos:
            parts.append(f"仓库：{', '.join(repos[:2])}" + (f" 等{len(repos)}个" if len(repos) > 2 else ""))
        parts.append(f"harness：{_one_line(str(entry.get('harness') or DEFAULT_HARNESS), 24)}")
        parts.append(
            f"待拍板 {int(entry.get('pending_count') or 0)} / "
            f"在途 {int(entry.get('in_progress_count') or 0)} / "
            f"告警 {int(entry.get('alert_count') or 0)}"
        )
        lines.append(f"- `{name}`{role_tag}（{' | '.join(parts)}）")
    if len(filtered) > max_entries:
        lines.append(f"- … 其余 {len(filtered) - max_entries} 个大管家已省略")
    return "\n".join(lines)
