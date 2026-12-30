"""CLI subparser and handlers for `runtime/cli.py session list|handoff|archive-done`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from core.context_builder import DEFAULT_TOKEN_BUDGET
from core.extensions import DEFAULT_IDLE_MINUTES, require_session_provider
from core.schema import open_db


def register_session_subparser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    home_parent: argparse.ArgumentParser,
) -> None:
    p = subparsers.add_parser(
        "session",
        parents=[home_parent],
        help="Unified session panorama, handoff, and archival PA",
    )
    p.add_argument("action", choices=("list", "handoff", "archive-done"))
    p.add_argument("--lead", default="")
    p.add_argument("--idle-minutes", type=int, default=DEFAULT_IDLE_MINUTES)
    p.add_argument("--stall-minutes", type=int, default=None)
    p.add_argument("--include-archived", action="store_true")
    p.add_argument("--old-session-id", default="")
    p.add_argument("--model", default="")
    p.add_argument("--project-id", default="")
    p.add_argument("--budget", type=int, default=DEFAULT_TOKEN_BUDGET)
    p.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--apply", action="store_true", help="Execute mutations for archive-done (overrides default dry-run).")


def handle_session_command(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    provider = require_session_provider()
    conn = open_db(home)
    try:
        act = args.action
        if act == "list":
            return provider.list_sessions_panorama(
                conn,
                home,
                lead_name=args.lead or "",
                idle_minutes=args.idle_minutes,
                stall_minutes=args.stall_minutes,
                include_archived=bool(args.include_archived),
            )
        if act == "handoff":
            eff_dry = bool(args.dry_run) if args.dry_run is not None else False
            return provider.handoff_session(
                conn,
                home,
                lead_name=args.lead or "",
                dry_run=eff_dry,
                old_session_id=args.old_session_id or "",
                model=args.model or "",
                project_id=args.project_id or "",
                token_budget=args.budget,
            )
        # archive-done defaults to dry_run=True unless --apply or --no-dry-run is explicitly passed.
        if args.apply:
            eff_dry = False
        elif args.dry_run is not None:
            eff_dry = bool(args.dry_run)
        else:
            eff_dry = True
        return provider.archive_done_sessions(
            conn,
            home,
            lead_name=args.lead or "",
            idle_minutes=args.idle_minutes,
            dry_run=eff_dry,
        )
    finally:
        conn.close()


__all__ = ["handle_session_command", "register_session_subparser"]
