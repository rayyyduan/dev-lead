"""Structured long-term memory store with CJK/EN SQLite FTS5 indexing and hard token budgets.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import math
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .errors import ERROR_INVALID_ARGS, ERROR_INVALID_STATE_TRANSITION, ERROR_NOT_FOUND, KernelError
from .memory_guard import (
    DEFAULT_CONSOLIDATION_INTERVAL_MS, DEFAULT_CONSOLIDATION_MIN_CANDIDATES, MAX_MEMORY_TOKENS,
    evaluate_consolidation_gate, mark_consolidated, record_tombstone, validate_memory_write,
)
from .outbox_sync import get_hub_domain_config, resolve_effective_domain
from .schema import bump_rev, tx
from .store import get_task
from .store_runs import append_outbox_event
from .utils import MEMORY_KINDS, MEMORY_SCOPES, MEMORY_STATUSES, OUTBOX_DOMAINS, jdumps, jloads, now_ms

DEFAULT_MEMORY_TOKEN_BUDGET = 500
DEFAULT_MEMORY_LIMIT = 5

_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_ASCII_SUBSPLIT_RE = re.compile(r"[_.\-]+")


def _estimate_tokens(text: str) -> int:
    s = str(text or "")
    if not s:
        return 0
    non_ascii = 0
    ascii_chars = 0
    for ch in s:
        if ord(ch) > 127:
            non_ascii += 1
        else:
            ascii_chars += 1
    return int(math.ceil(non_ascii * 1.0 + ascii_chars / 3.8))


def _truncate_to_tokens(text: str, budget: int) -> str:
    if budget <= 0 or not text:
        return ""
    if _estimate_tokens(text) <= budget:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _estimate_tokens(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip()


def _extract_ascii_tokens(text: str) -> list[str]:
    out: list[str] = []
    for m in _ASCII_TOKEN_RE.finditer(text):
        raw = m.group(0).strip("._-")
        if not raw:
            continue
        low = raw.lower()
        out.append(low)
        # Split identifiers like `PreToolUse` or `dev-lead_v5` into searchable sub-tokens.
        parts = _ASCII_SUBSPLIT_RE.split(raw)
        for p in parts:
            if not p:
                continue
            p_low = p.lower()
            if p_low != low:
                out.append(p_low)
            camel_parts = _CAMEL_SPLIT_RE.split(p)
            if len(camel_parts) > 1:
                for cp in camel_parts:
                    cp_low = cp.lower()
                    if cp_low and cp_low != low and cp_low != p_low:
                        out.append(cp_low)
    return out


def tokenize_for_fts(text: str, *, include_unigrams: bool = True) -> str:
    """Normalize English/identifier tokens and generate CJK bigrams (+ single-char fallback).

    SQLite FTS5 `unicode61` treats contiguous Chinese paragraphs as a single token. Emitting
    overlapping 2-char CJK bigrams (plus single-char fallback for 1-char lookups) yields high
    recall for both Chinese and mixed CJK/English queries without external tokenizers.
    """
    src = str(text or "").strip()
    if not src:
        return ""
    seen: set[str] = set()
    tokens: list[str] = []

    def _emit(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for tok in _extract_ascii_tokens(src):
        _emit(tok)

    for m in _CJK_RUN_RE.finditer(src):
        run = m.group(0)
        n = len(run)
        if n == 1:
            _emit(run)
            continue
        for i in range(n - 1):
            _emit(run[i : i + 2])
        if include_unigrams:
            for ch in run:
                _emit(ch)

    return " ".join(tokens)


def _extract_query_tokens(query: str) -> list[str]:
    """Extract FTS5 query tokens (English terms + CJK bigrams, single CJK char only for 1-char runs)."""
    src = str(query or "").strip()
    if not src:
        return []
    seen: set[str] = set()
    tokens: list[str] = []

    def _emit(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for m in _ASCII_TOKEN_RE.finditer(src):
        raw = m.group(0).strip("._-")
        if not raw:
            continue
        low = raw.lower()
        # Quote-safe token for FTS5 `unicode61` (split punctuation into simple terms when needed).
        sub = [p.lower() for p in _ASCII_SUBSPLIT_RE.split(raw) if p]
        if len(sub) > 1:
            for p in sub:
                _emit(p)
        else:
            _emit(low)

    for m in _CJK_RUN_RE.finditer(src):
        run = m.group(0)
        n = len(run)
        if n == 1:
            _emit(run)
        else:
            for i in range(n - 1):
                _emit(run[i : i + 2])

    return tokens[:24]


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _normalize_tags(tags: list[str] | tuple[str, ...] | None) -> list[str]:
    if not tags:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in tags:
        t = str(raw or "").strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _row_to_memory(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "scope": row["scope"],
        "project_id": row["project_id"],
        "lead_name": row["lead_name"],
        "kind": row["kind"],
        "title": row["title"],
        "content": row["content"],
        "source_ref": row["source_ref"],
        "tags": jloads(row["tags_json"], []),
        "valid_until_ms": row["valid_until_ms"],
        "superseded_by": row["superseded_by"],
        "status": row["status"],
        "search_tokens": row["search_tokens"],
        "created_at_ms": int(row["created_at_ms"]),
        "updated_at_ms": int(row["updated_at_ms"]),
    }


def _resolve_memory_outbox_domain(
    conn: sqlite3.Connection,
    *,
    lead_name: str,
    project_id: str,
    explicit_domain: str | None = None,
) -> str:
    if explicit_domain is not None and str(explicit_domain).strip():
        clean = str(explicit_domain).strip().lower()
        if clean not in OUTBOX_DOMAINS:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid privacy domain: {explicit_domain!r}")
        return clean
    cfg = get_hub_domain_config(conn)
    return resolve_effective_domain(
        {
            "domain": "shared",
            "entity_type": "memory",
            "entity_id": "",
            "payload": {"leadName": lead_name, "projectId": project_id},
        },
        domain_config=cfg,
    )


def add_memory(
    conn: sqlite3.Connection,
    *,
    home: str | Path | None = None,
    scope: str = "lead",
    project_id: str = "",
    lead_name: str = "",
    kind: str = "lesson",
    title: str,
    content: str,
    source_ref: str,
    tags: list[str] | tuple[str, ...] | None = None,
    valid_until_ms: int | None = None,
    status: str = "active",
    memory_id: str | None = None,
    domain: str | None = None,
    now_ms_val: int | None = None,
    emit_outbox: bool = True,
    skip_tombstone: bool = False,
    max_tokens: int = MAX_MEMORY_TOKENS,
) -> dict[str, Any]:
    """Create a structured memory entry with mandatory `source_ref`, guard checks, and synced FTS5 index."""
    clean_source = str(source_ref or "").strip()
    if not clean_source:
        raise KernelError(
            ERROR_INVALID_ARGS,
            "source_ref is required and must not be empty (every memory must cite its provenance)",
        )
    clean_scope = str(scope or "lead").strip().lower()
    if clean_scope not in MEMORY_SCOPES:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid memory scope: {scope!r} (expected one of {MEMORY_SCOPES})")
    clean_kind = str(kind or "").strip().lower()
    if clean_kind not in MEMORY_KINDS:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid memory kind: {kind!r} (expected one of {MEMORY_KINDS})")
    clean_status = str(status or "active").strip().lower()
    if clean_status not in MEMORY_STATUSES:
        raise KernelError(ERROR_INVALID_ARGS, f"Invalid memory status: {status!r} (expected one of {MEMORY_STATUSES})")
    clean_title = str(title or "").strip()
    clean_content = str(content or "").strip()
    if not clean_title:
        raise KernelError(ERROR_INVALID_ARGS, "Memory title must not be empty")
    if not clean_content:
        raise KernelError(ERROR_INVALID_ARGS, "Memory content must not be empty")

    clean_proj = str(project_id or "").strip()
    clean_lead = str(lead_name or "").strip()
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    guard = validate_memory_write(
        conn, content=clean_content, scope=clean_scope, project_id=clean_proj, lead_name=clean_lead,
        source_ref=clean_source, kind=clean_kind, title=clean_title,
        skip_tombstone=skip_tombstone, max_tokens=max_tokens, now_ms=ts,
    )
    if not guard["ok"]:
        details: dict[str, Any] = {"estimatedTokens": guard["estimated_tokens"], "maxTokens": int(max_tokens)}
        if guard.get("tombstone"):
            details["tombstone"] = guard["tombstone"]
        raise KernelError(str(guard["error_code"] or ERROR_INVALID_ARGS), str(guard["error"]), details=details)

    norm_tags = _normalize_tags(tags)
    tags_text = " ".join(norm_tags)
    search_tokens = tokenize_for_fts(f"{clean_title}\n{clean_content}\n{tags_text}", include_unigrams=True)
    mid = str(memory_id or "").strip() or f"mem-{ts}-{uuid.uuid4().hex[:8]}"
    exp_ms = int(valid_until_ms) if valid_until_ms is not None else None

    eff_domain = _resolve_memory_outbox_domain(
        conn, lead_name=clean_lead, project_id=clean_proj, explicit_domain=domain,
    )

    with tx(conn):
        cur = conn.execute(
            "INSERT INTO memories (id, scope, project_id, lead_name, kind, title, content, source_ref, "
            "tags_json, valid_until_ms, superseded_by, status, search_tokens, created_at_ms, updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?)",
            (mid, clean_scope, clean_proj, clean_lead, clean_kind, clean_title, clean_content, clean_source,
             jdumps(norm_tags), exp_ms, clean_status, search_tokens, ts, ts),
        )
        mem_rowid = cur.lastrowid
        conn.execute(
            "INSERT INTO memories_fts (rowid, memory_id, title, content, search_tokens, tags_text) VALUES (?, ?, ?, ?, ?, ?)",
            (mem_rowid, mid, clean_title, clean_content, search_tokens, tags_text),
        )
        if emit_outbox:
            append_outbox_event(
                conn, entity_type="memory", entity_id=mid, op="created", domain=eff_domain,
                payload={
                    "memoryId": mid, "scope": clean_scope, "projectId": clean_proj, "leadName": clean_lead,
                    "kind": clean_kind, "title": clean_title, "content": clean_content, "sourceRef": clean_source,
                    "tags": norm_tags, "status": clean_status, "validUntilMs": exp_ms,
                },
                created_at_ms=ts,
            )
        if home is not None:
            bump_rev(conn, home)
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
    assert row is not None
    return _row_to_memory(row)


def get_memory(conn: sqlite3.Connection, memory_id: str) -> dict[str, Any] | None:
    clean_id = str(memory_id or "").strip()
    if not clean_id:
        return None
    row = conn.execute("SELECT * FROM memories WHERE id = ?", (clean_id,)).fetchone()
    return _row_to_memory(row) if row is not None else None


def list_memories(
    conn: sqlite3.Connection,
    *,
    scope: str = "",
    project_id: str = "",
    lead_name: str = "",
    kind: str = "",
    status: str = "active",
    include_superseded: bool = False,
    include_expired: bool = False,
    limit: int = 50,
    now_ms_val: int | None = None,
) -> list[dict[str, Any]]:
    """List structured memories filtered by scope, project, lead, kind, status, and expiry."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    clauses: list[str] = []
    params: list[Any] = []

    clean_scope = str(scope or "").strip().lower()
    clean_proj = str(project_id or "").strip()
    clean_lead = str(lead_name or "").strip()
    clean_kind = str(kind or "").strip().lower()
    clean_status = str(status or "").strip().lower()

    if clean_scope:
        clauses.append("scope = ?")
        params.append(clean_scope)
    if clean_proj:
        clauses.append("project_id = ?")
        params.append(clean_proj)
    if clean_lead:
        clauses.append("lead_name = ?")
        params.append(clean_lead)
    if clean_kind:
        clauses.append("kind = ?")
        params.append(clean_kind)

    if clean_status and clean_status != "all":
        if include_superseded and clean_status == "active":
            clauses.append("status IN ('active', 'superseded')")
        else:
            clauses.append("status = ?")
            params.append(clean_status)
    elif not include_superseded:
        clauses.append("status != 'superseded'")

    if not include_expired:
        clauses.append("(valid_until_ms IS NULL OR valid_until_ms > ?)")
        params.append(ref_ms)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(int(limit), 500))
    rows = conn.execute(
        f"SELECT * FROM memories {where} ORDER BY updated_at_ms DESC, id DESC LIMIT ?",
        [*params, safe_limit],
    ).fetchall()
    return [_row_to_memory(r) for r in rows]


def _transition_memory_status(
    conn: sqlite3.Connection,
    memory_id: str,
    *,
    expected_from: str,
    target_status: str,
    op_name: str,
    home: str | Path | None = None,
    domain: str | None = None,
    now_ms_val: int | None = None,
    emit_outbox: bool = True,
) -> dict[str, Any]:
    clean_id = str(memory_id or "").strip()
    if not clean_id:
        raise KernelError(ERROR_INVALID_ARGS, "memory_id is required")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (clean_id,)).fetchone()
        if row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Memory not found: {clean_id}")
        cur_status = str(row["status"] or "")
        if cur_status == target_status:
            return _row_to_memory(row)
        if cur_status != expected_from:
            raise KernelError(
                ERROR_INVALID_STATE_TRANSITION,
                f"Memory {clean_id} cannot transition from {cur_status!r} to {target_status!r} (expected {expected_from!r})",
                details={"memoryId": clean_id, "from": cur_status, "to": target_status},
            )
        conn.execute(
            "UPDATE memories SET status = ?, updated_at_ms = ? WHERE id = ?",
            (target_status, ts, clean_id),
        )
        if emit_outbox:
            eff_domain = _resolve_memory_outbox_domain(
                conn,
                lead_name=str(row["lead_name"] or ""),
                project_id=str(row["project_id"] or ""),
                explicit_domain=domain,
            )
            append_outbox_event(
                conn,
                entity_type="memory",
                entity_id=clean_id,
                op=op_name,
                domain=eff_domain,
                payload={
                    "memoryId": clean_id,
                    "leadName": str(row["lead_name"] or ""),
                    "projectId": str(row["project_id"] or ""),
                    "status": target_status,
                },
                created_at_ms=ts,
            )
        if home is not None:
            bump_rev(conn, home)
        updated = conn.execute("SELECT * FROM memories WHERE id = ?", (clean_id,)).fetchone()
    assert updated is not None
    return _row_to_memory(updated)


def promote_memory(
    conn: sqlite3.Connection, memory_id: str, *, home: str | Path | None = None,
    domain: str | None = None, now_ms_val: int | None = None, emit_outbox: bool = True,
) -> dict[str, Any]:
    """Promote a `candidate` memory to `active` so FTS5 recall can surface it."""
    return _transition_memory_status(
        conn, memory_id, expected_from="candidate", target_status="active",
        op_name="promoted", home=home, domain=domain, now_ms_val=now_ms_val, emit_outbox=emit_outbox,
    )


def reject_memory(
    conn: sqlite3.Connection,
    memory_id: str,
    *,
    home: str | Path | None = None,
    reason: str = "rejected",
    domain: str | None = None,
    now_ms_val: int | None = None,
    emit_outbox: bool = True,
) -> dict[str, Any]:
    """Reject a `candidate` memory by archiving it (`candidate` -> `archived`) and writing a tombstone."""
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    with tx(conn):
        mem = _transition_memory_status(
            conn, memory_id, expected_from="candidate", target_status="archived",
            op_name="rejected", home=home, domain=domain, now_ms_val=ts, emit_outbox=emit_outbox,
        )
        # Shared `task:<id>` containers can yield multiple independent distilled memories; block content hash without poisoning the task ref.
        tomb_src = "" if str(mem["source_ref"] or "").startswith("task:") else str(mem["source_ref"] or "")
        record_tombstone(
            conn, original_memory_id=mem["id"], scope=mem["scope"], project_id=mem["project_id"],
            lead_name=mem["lead_name"], content=mem["content"], source_ref=tomb_src,
            reason=reason or "rejected", now_ms=ts,
        )
    return mem


def forget_memory(
    conn: sqlite3.Connection,
    memory_id: str,
    *,
    home: str | Path | None = None,
    reason: str = "forgotten",
    domain: str | None = None,
    now_ms_val: int | None = None,
    emit_outbox: bool = True,
) -> dict[str, Any]:
    """Mark any existing memory forgotten (`archived`) and record a resurrection-blocking tombstone."""
    clean_id = str(memory_id or "").strip()
    if not clean_id:
        raise KernelError(ERROR_INVALID_ARGS, "memory_id is required")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    clean_reason = str(reason or "forgotten").strip() or "forgotten"
    with tx(conn):
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (clean_id,)).fetchone()
        if row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Memory not found: {clean_id}")
        if str(row["status"] or "") != "archived":
            conn.execute("UPDATE memories SET status = 'archived', updated_at_ms = ? WHERE id = ?", (ts, clean_id))
            if emit_outbox:
                eff_domain = _resolve_memory_outbox_domain(
                    conn, lead_name=str(row["lead_name"] or ""), project_id=str(row["project_id"] or ""), explicit_domain=domain,
                )
                append_outbox_event(
                    conn, entity_type="memory", entity_id=clean_id, op="forgotten", domain=eff_domain,
                    payload={"memoryId": clean_id, "leadName": str(row["lead_name"] or ""), "projectId": str(row["project_id"] or ""), "status": "archived", "reason": clean_reason},
                    created_at_ms=ts,
                )
            if home is not None:
                bump_rev(conn, home)
        updated = conn.execute("SELECT * FROM memories WHERE id = ?", (clean_id,)).fetchone()
        assert updated is not None
        mem = _row_to_memory(updated)
        tomb = record_tombstone(
            conn, original_memory_id=mem["id"], scope=mem["scope"], project_id=mem["project_id"],
            lead_name=mem["lead_name"], content=mem["content"], source_ref=mem["source_ref"],
            reason=clean_reason, now_ms=ts,
        )
    return {"memory": mem, "tombstone": tomb}


def audit_memories(
    conn: sqlite3.Connection,
    *,
    now_ms_val: int | None = None,
    min_interval_ms: int = DEFAULT_CONSOLIDATION_INTERVAL_MS,
    min_candidates: int = DEFAULT_CONSOLIDATION_MIN_CANDIDATES,
    mark_done: bool = False,
) -> dict[str, Any]:
    """Return daily consolidation gate status alongside active memory and tombstone counts."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    if mark_done:
        mark_consolidated(conn, now_ms=ref_ms)
    gate = evaluate_consolidation_gate(
        conn, now_ms=ref_ms, min_interval_ms=min_interval_ms, min_candidates=min_candidates,
    )
    tombstones = int(conn.execute("SELECT COUNT(*) FROM memory_tombstones").fetchone()[0])
    active_cnt = int(
        conn.execute(
            "SELECT COUNT(*) FROM memories WHERE status = 'active' AND (valid_until_ms IS NULL OR valid_until_ms > ?)",
            (ref_ms,),
        ).fetchone()[0]
    )
    return {"ok": True, "marked_consolidated": bool(mark_done), "active_count": active_cnt, "tombstone_count": tombstones, **gate}


def supersede_memory(
    conn: sqlite3.Connection,
    old_id: str,
    *,
    home: str | Path | None = None,
    title: str | None = None,
    content: str | None = None,
    source_ref: str | None = None,
    scope: str | None = None,
    project_id: str | None = None,
    lead_name: str | None = None,
    kind: str | None = None,
    tags: list[str] | tuple[str, ...] | None = None,
    valid_until_ms: int | None = None,
    memory_id: str | None = None,
    domain: str | None = None,
    now_ms_val: int | None = None,
    emit_outbox: bool = True,
) -> dict[str, Any]:
    """Atomically create a replacement memory and mark `old_id` as `superseded`."""
    clean_old = str(old_id or "").strip()
    if not clean_old:
        raise KernelError(ERROR_INVALID_ARGS, "old_id is required")
    ts = now_ms() if now_ms_val is None else int(now_ms_val)

    with tx(conn):
        old_row = conn.execute("SELECT * FROM memories WHERE id = ?", (clean_old,)).fetchone()
        if old_row is None:
            raise KernelError(ERROR_NOT_FOUND, f"Memory not found: {clean_old}")
        old_dict = _row_to_memory(old_row)

        eff_source = old_dict["source_ref"] if source_ref is None else str(source_ref).strip()
        if not eff_source:
            raise KernelError(ERROR_INVALID_ARGS, "source_ref must not be empty when superseding a memory")

        new_mem = add_memory(
            conn,
            home=None,
            scope=old_dict["scope"] if scope is None else scope,
            project_id=old_dict["project_id"] if project_id is None else project_id,
            lead_name=old_dict["lead_name"] if lead_name is None else lead_name,
            kind=old_dict["kind"] if kind is None else kind,
            title=old_dict["title"] if title is None else title,
            content=old_dict["content"] if content is None else content,
            source_ref=eff_source,
            tags=old_dict["tags"] if tags is None else tags,
            valid_until_ms=old_dict["valid_until_ms"] if valid_until_ms is None else valid_until_ms,
            status="active",
            memory_id=memory_id,
            domain=domain,
            now_ms_val=ts,
            emit_outbox=emit_outbox,
        )
        conn.execute(
            "UPDATE memories SET status = 'superseded', superseded_by = ?, updated_at_ms = ? WHERE id = ?",
            (new_mem["id"], ts, clean_old),
        )
        if emit_outbox:
            eff_domain = _resolve_memory_outbox_domain(
                conn,
                lead_name=old_dict["lead_name"],
                project_id=old_dict["project_id"],
                explicit_domain=domain,
            )
            append_outbox_event(
                conn,
                entity_type="memory",
                entity_id=clean_old,
                op="superseded",
                domain=eff_domain,
                payload={
                    "memoryId": clean_old,
                    "supersededBy": new_mem["id"],
                    "leadName": old_dict["lead_name"],
                    "projectId": old_dict["project_id"],
                    "status": "superseded",
                },
                created_at_ms=ts,
            )
        if home is not None:
            bump_rev(conn, home)
        updated_old_row = conn.execute("SELECT * FROM memories WHERE id = ?", (clean_old,)).fetchone()
    assert updated_old_row is not None
    return {
        "old": _row_to_memory(updated_old_row),
        "new": new_mem,
    }


def _build_visibility_clause(
    *,
    scope: str,
    project_id: str,
    lead_name: str,
) -> tuple[str, list[Any]]:
    clean_scope = str(scope or "").strip().lower()
    clean_proj = str(project_id or "").strip()
    clean_lead = str(lead_name or "").strip()

    if clean_scope:
        parts = ["m.scope = ?"]
        params: list[Any] = [clean_scope]
        if clean_proj:
            parts.append("m.project_id = ?")
            params.append(clean_proj)
        if clean_lead:
            parts.append("m.lead_name = ?")
            params.append(clean_lead)
        return " AND ".join(parts), params

    if clean_proj or clean_lead:
        branches = ["m.scope = 'global'"]
        params = []
        if clean_proj:
            branches.append("(m.scope = 'project' AND m.project_id = ?)")
            params.append(clean_proj)
        if clean_lead:
            branches.append("(m.scope = 'lead' AND m.lead_name = ?)")
            params.append(clean_lead)
        return "(" + " OR ".join(branches) + ")", params

    return "", []


def _format_memory_line(item: dict[str, Any]) -> str:
    tags = item.get("tags") or []
    tag_str = f" [{','.join(str(t) for t in tags[:4])}]" if tags else ""
    cand = " [候选]" if item.get("status") == "candidate" else ""
    sup = f" [已被 {item['superseded_by']} 替代]" if item.get("status") == "superseded" else ""
    return (
        f"- [{item['kind']}/{item['scope']}]{cand}{sup} {item['title']}：{item['content']}"
        f"{tag_str} (来源: {item['source_ref']})"
    )


def search_memories(
    conn: sqlite3.Connection,
    query: str,
    *,
    scope: str = "",
    project_id: str = "",
    lead_name: str = "",
    kind: str = "",
    limit: int = DEFAULT_MEMORY_LIMIT,
    token_budget: int = DEFAULT_MEMORY_TOKEN_BUDGET,
    include_superseded: bool = False,
    include_candidates: bool = False,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Search memories via SQLite FTS5 BM25 with scope/expiry filtering and hard <= token_budget cap."""
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    eff_limit = max(1, min(int(limit), 50))
    eff_budget = max(32, int(token_budget))
    clean_query = str(query or "").strip()
    q_tokens = _extract_query_tokens(clean_query)

    vis_sql, vis_params = _build_visibility_clause(scope=scope, project_id=project_id, lead_name=lead_name)
    allowed_statuses = ["active"]
    if include_candidates:
        allowed_statuses.append("candidate")
    if include_superseded:
        allowed_statuses.append("superseded")
    status_clause = (
        "m.status = 'active'"
        if len(allowed_statuses) == 1
        else "m.status IN (" + ", ".join(f"'{s}'" for s in allowed_statuses) + ")"
    )
    base_clauses: list[str] = [
        status_clause,
        "(m.valid_until_ms IS NULL OR m.valid_until_ms > ?)",
    ]
    base_params: list[Any] = [ref_ms]
    if vis_sql:
        base_clauses.append(vis_sql)
        base_params.extend(vis_params)
    clean_kind = str(kind or "").strip().lower()
    if clean_kind:
        base_clauses.append("m.kind = ?")
        base_params.append(clean_kind)

    fetch_cap = max(eff_limit * 4, 20)
    raw_rows: list[sqlite3.Row] = []

    if q_tokens:
        base_where = " AND ".join(base_clauses)
        # Rank weights: memory_id(0), title(5.0), content(1.5), search_tokens(2.5), tags_text(3.5).
        fts_sql = (
            "SELECT m.*, bm25(memories_fts, 0.0, 5.0, 1.5, 2.5, 3.5) AS fts_rank "
            "FROM memories_fts "
            "JOIN memories m ON m.id = memories_fts.memory_id "
            f"WHERE memories_fts MATCH ? AND {base_where} "
            "ORDER BY fts_rank ASC, m.updated_at_ms DESC "
            "LIMIT ?"
        )
        and_expr = " AND ".join(_fts_quote(t) for t in q_tokens)
        try:
            raw_rows = conn.execute(fts_sql, [and_expr, *base_params, fetch_cap]).fetchall()
        except sqlite3.OperationalError:
            raw_rows = []

        # Relaxed OR fallback when multi-token CJK/EN query spans non-adjacent terms.
        if len(raw_rows) < eff_limit and len(q_tokens) >= 2:
            seen_ids = {str(r["id"]) for r in raw_rows}
            or_expr = " OR ".join(_fts_quote(t) for t in q_tokens)
            try:
                more_rows = conn.execute(fts_sql, [or_expr, *base_params, fetch_cap]).fetchall()
            except sqlite3.OperationalError:
                more_rows = []
            for row in more_rows:
                rid = str(row["id"])
                if rid not in seen_ids:
                    seen_ids.add(rid)
                    raw_rows.append(row)
    else:
        where_sql = " AND ".join(base_clauses)
        raw_rows = conn.execute(
            f"SELECT m.*, 0.0 AS fts_rank FROM memories m WHERE {where_sql} ORDER BY m.updated_at_ms DESC LIMIT ?",
            [*base_params, fetch_cap],
        ).fetchall()

    # Enforce hard token budget across selected top-K items.
    selected: list[dict[str, Any]] = []
    rendered_lines: list[str] = []
    total_matched = len(raw_rows)

    for row in raw_rows:
        if len(selected) >= eff_limit:
            break
        item = _row_to_memory(row)
        item["score"] = round(float(row["fts_rank"]), 4)
        line = _format_memory_line(item)
        cand_text = "\n".join([*rendered_lines, line])
        if _estimate_tokens(cand_text) <= eff_budget:
            rendered_lines.append(line)
            item["renderedLine"] = line
            item["estimatedTokens"] = _estimate_tokens(line)
            selected.append(item)
            continue
        # If even the top-1 match exceeds the budget, truncate it to fit strictly <= eff_budget.
        if not selected:
            clipped = _truncate_to_tokens(line, max(16, eff_budget - 2))
            if clipped:
                clipped_line = clipped + "…"
                if _estimate_tokens(clipped_line) > eff_budget:
                    clipped_line = _truncate_to_tokens(line, eff_budget)
                rendered_lines.append(clipped_line)
                item["renderedLine"] = clipped_line
                item["estimatedTokens"] = _estimate_tokens(clipped_line)
                item["truncated"] = True
                selected.append(item)
        break

    rendered_text = "\n".join(rendered_lines)
    if _estimate_tokens(rendered_text) > eff_budget:
        rendered_text = _truncate_to_tokens(rendered_text, eff_budget)
    est_tokens = _estimate_tokens(rendered_text)
    omitted = max(0, min(total_matched, eff_limit) - len(selected))

    return {
        "ok": True,
        "query": clean_query,
        "tokens": q_tokens,
        "count": len(selected),
        "totalMatched": total_matched,
        "omitted": omitted,
        "tokenBudget": eff_budget,
        "estimatedTokens": est_tokens,
        "truncated": omitted > 0 or any(bool(x.get("truncated")) for x in selected),
        "items": selected,
        "text": rendered_text,
    }


def distill_task_memory(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    home: str | Path | None = None,
    kind: str = "lesson",
    title: str,
    content: str,
    scope: str = "lead",
    project_id: str = "",
    tags: list[str] | tuple[str, ...] | None = None,
    valid_until_ms: int | None = None,
    auto_promote: bool = False,
    domain: str | None = None,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Explicitly distill a task's outcome/lesson into structured memory citing `task:<id>` (candidate by default)."""
    clean_tid = str(task_id or "").strip()
    if not clean_tid:
        raise KernelError(ERROR_INVALID_ARGS, "task_id is required")
    task = get_task(conn, clean_tid)
    if task is None:
        raise KernelError(ERROR_NOT_FOUND, f"Task not found: {clean_tid}")
    return add_memory(
        conn,
        home=home,
        scope=scope,
        project_id=project_id,
        lead_name=task["lead_name"],
        kind=kind,
        title=title,
        content=content,
        source_ref=f"task:{task['id']}",
        tags=tags,
        valid_until_ms=valid_until_ms,
        status="active" if auto_promote else "candidate",
        domain=domain,
        now_ms_val=now_ms_val,
    )


__all__ = [
    "DEFAULT_MEMORY_LIMIT",
    "DEFAULT_MEMORY_TOKEN_BUDGET",
    "add_memory",
    "audit_memories",
    "distill_task_memory",
    "forget_memory",
    "get_memory",
    "list_memories",
    "promote_memory",
    "reject_memory",
    "search_memories",
    "supersede_memory",
    "tokenize_for_fts",
]
