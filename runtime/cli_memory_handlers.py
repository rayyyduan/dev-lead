"""CLI subparser and handlers for `runtime/cli.py memory ...`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from core.memory import (
    DEFAULT_MEMORY_LIMIT,
    DEFAULT_MEMORY_TOKEN_BUDGET,
    add_memory,
    audit_memories,
    distill_task_memory,
    forget_memory,
    list_memories,
    promote_memory,
    reject_memory,
    search_memories,
    supersede_memory,
)
from core.memory_guard import DEFAULT_CONSOLIDATION_INTERVAL_MS, DEFAULT_CONSOLIDATION_MIN_CANDIDATES
from core.schema import open_db
from core.utils import MEMORY_KINDS, MEMORY_SCOPES, OUTBOX_DOMAINS, parse_timestamp_ms


def _split_tags(raw_tags: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in raw_tags or []:
        for part in str(raw).replace("，", ",").split(","):
            clean = part.strip()
            if clean:
                out.append(clean)
    return out


def register_memory_subparser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    home_parent: argparse.ArgumentParser,
) -> None:
    p = subparsers.add_parser("memory", parents=[home_parent], help="Structured long-term memory & FTS5 search")
    p.add_argument(
        "action",
        choices=("add", "search", "supersede", "list", "distill", "promote", "reject", "candidates", "forget", "audit"),
    )
    p.add_argument("--id", dest="memory_id", default="")
    p.add_argument("--old-id", default="")
    p.add_argument("--task-id", default="")
    p.add_argument("--scope", choices=MEMORY_SCOPES, default=None)
    p.add_argument("--project-id", default=None)
    p.add_argument("--lead", default=None)
    p.add_argument("--kind", choices=MEMORY_KINDS, default=None)
    p.add_argument("--title", default=None)
    p.add_argument("--content", default=None)
    p.add_argument("--source-ref", default=None)
    p.add_argument("--tag", action="append", default=None)
    p.add_argument("--valid-until", default=None)
    p.add_argument("--status", default="active")
    p.add_argument("--domain", choices=OUTBOX_DOMAINS, default=None)
    p.add_argument("--query", default="")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--budget", type=int, default=DEFAULT_MEMORY_TOKEN_BUDGET)
    p.add_argument("--include-superseded", action="store_true")
    p.add_argument("--include-candidates", action="store_true")
    p.add_argument("--include-expired", action="store_true")
    p.add_argument("--auto-promote", action="store_true")
    p.add_argument("--reason", default="")
    p.add_argument("--min-interval-ms", type=int, default=DEFAULT_CONSOLIDATION_INTERVAL_MS)
    p.add_argument("--min-candidates", type=int, default=DEFAULT_CONSOLIDATION_MIN_CANDIDATES)
    p.add_argument("--mark-consolidated", action="store_true")


def handle_memory_command(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        act = args.action
        valid_until_ms = parse_timestamp_ms(args.valid_until) if args.valid_until else None

        if act == "add":
            mem = add_memory(
                conn,
                home=home,
                scope=args.scope or "lead",
                project_id=args.project_id or "",
                lead_name=args.lead or "",
                kind=args.kind or "lesson",
                title=args.title or "",
                content=args.content or "",
                source_ref=args.source_ref or "",
                tags=_split_tags(args.tag),
                valid_until_ms=valid_until_ms,
                status=args.status or "active",
                memory_id=args.memory_id or None,
                domain=args.domain,
            )
            return {"ok": True, "memory": mem}

        if act == "search":
            return search_memories(
                conn,
                args.query or "",
                scope=args.scope or "",
                project_id=args.project_id or "",
                lead_name=args.lead or "",
                kind=args.kind or "",
                limit=args.limit if args.limit is not None else DEFAULT_MEMORY_LIMIT,
                token_budget=args.budget,
                include_superseded=bool(args.include_superseded),
                include_candidates=bool(args.include_candidates),
            )

        if act == "supersede":
            res = supersede_memory(
                conn,
                args.old_id or args.memory_id or "",
                home=home,
                title=args.title,
                content=args.content,
                source_ref=args.source_ref,
                scope=args.scope,
                project_id=args.project_id,
                lead_name=args.lead,
                kind=args.kind,
                tags=_split_tags(args.tag) if args.tag is not None else None,
                valid_until_ms=valid_until_ms,
                domain=args.domain,
            )
            return {"ok": True, "old": res["old"], "new": res["new"]}

        if act == "distill":
            mem = distill_task_memory(
                conn,
                args.task_id or "",
                home=home,
                kind=args.kind or "lesson",
                title=args.title or "",
                content=args.content or "",
                scope=args.scope or "lead",
                project_id=args.project_id or "",
                tags=_split_tags(args.tag),
                valid_until_ms=valid_until_ms,
                auto_promote=bool(args.auto_promote),
                domain=args.domain,
            )
            return {"ok": True, "memory": mem}

        if act == "promote":
            mem = promote_memory(
                conn,
                args.memory_id or args.old_id or "",
                home=home,
                domain=args.domain,
            )
            return {"ok": True, "memory": mem}

        if act == "reject":
            mem = reject_memory(
                conn,
                args.memory_id or args.old_id or "",
                home=home,
                reason=args.reason or "rejected",
                domain=args.domain,
            )
            return {"ok": True, "memory": mem}

        if act == "forget":
            res = forget_memory(
                conn,
                args.memory_id or args.old_id or "",
                home=home,
                reason=args.reason or "forgotten",
                domain=args.domain,
            )
            return {"ok": True, "memory": res["memory"], "tombstone": res["tombstone"]}

        if act == "audit":
            return audit_memories(
                conn,
                min_interval_ms=args.min_interval_ms,
                min_candidates=args.min_candidates,
                mark_done=bool(args.mark_consolidated),
            )

        target_status = "candidate" if act == "candidates" else (args.status or "active")
        items = list_memories(
            conn,
            scope=args.scope or "",
            project_id=args.project_id or "",
            lead_name=args.lead or "",
            kind=args.kind or "",
            status=target_status,
            include_superseded=bool(args.include_superseded),
            include_expired=bool(args.include_expired),
            limit=args.limit if args.limit is not None else 50,
        )
        return {"ok": True, "count": len(items), "memories": items}
    finally:
        conn.close()


__all__ = ["handle_memory_command", "register_memory_subparser"]
