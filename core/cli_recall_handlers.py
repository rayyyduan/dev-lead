"""CLI subparsers and handlers for `transcript`, `library`, and `read-state`.

Subcommands:
  - `core/cli.py transcript (sync|search|read|precheck)`
  - `core/cli.py library (list|bundle|tidy)` (defaults `tidy` to `dry_run=True`)
  - `core/cli.py read-state (get|save|list)`

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError
from .library import (
    DEFAULT_BUDGET_MS,
    DEFAULT_DIAGNOSTIC_DAYS,
    DEFAULT_MAX_BYTES as LIBRARY_DEFAULT_MAX_BYTES,
    DEFAULT_RETENTION_DAYS,
    collect_diagnostic_bundle,
    list_library_items,
    tidy_workspace,
)
from .memory_guard import redact_sensitive_obj
from .read_state import get_read_state, list_read_states, save_read_state
from .schema import open_db
from .transcript_search import (
    DEFAULT_MAX_BYTES as TRANSCRIPT_DEFAULT_MAX_BYTES,
    DEFAULT_TIME_BUDGET_MS,
    POINTER_TOKEN_BUDGET,
    precheck_recall,
    read_transcript_context,
    search_transcripts,
    sync_transcript_file,
)
from .utils import DEFAULT_HARNESS


def register_recall_subparsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    home_parent: argparse.ArgumentParser,
) -> None:
    p_tr = subparsers.add_parser(
        "transcript",
        parents=[home_parent],
        help="Cross-session transcript sync, FTS5 search, exact read, and zero-LLM recall precheck",
    )
    p_tr.add_argument("action", choices=("sync", "search", "read", "precheck"))
    p_tr.add_argument("--harness", default="")
    p_tr.add_argument("--session-id", default="")
    p_tr.add_argument("--lead", default="")
    p_tr.add_argument("--file", "--file-path", dest="file_path", default="")
    p_tr.add_argument("--max-bytes", type=int, default=TRANSCRIPT_DEFAULT_MAX_BYTES)
    p_tr.add_argument("--time-budget-ms", type=int, default=DEFAULT_TIME_BUDGET_MS)
    p_tr.add_argument("--query", default="")
    p_tr.add_argument("--role", choices=("user", "assistant", "report"), default="")
    p_tr.add_argument("--since", default=None)
    p_tr.add_argument("--until", default=None)
    p_tr.add_argument("--since-ms", type=int, default=None)
    p_tr.add_argument("--until-ms", type=int, default=None)
    p_tr.add_argument("--exclude-session-id", default="")
    p_tr.add_argument("--limit", type=int, default=10)
    p_tr.add_argument("--cursor", default=None)
    p_tr.add_argument("--snippet-chars", type=int, default=160)
    p_tr.add_argument("--seq", type=int, default=None)
    p_tr.add_argument("--around", type=int, default=2)
    p_tr.add_argument("--offset", type=int, default=0)
    p_tr.add_argument("--max-chars", type=int, default=2400)
    p_tr.add_argument("--current-session-id", default="")
    p_tr.add_argument("--exclude-current", action=argparse.BooleanOptionalAction, default=True)
    p_tr.add_argument("--max-hits", type=int, default=3)
    p_tr.add_argument("--token-budget", type=int, default=POINTER_TOKEN_BUDGET)

    p_lib = subparsers.add_parser(
        "library",
        parents=[home_parent],
        help="Deliverable index, read-only 7-day diagnostic bundle, and safe workspace tidy",
    )
    p_lib.add_argument("action", choices=("list", "bundle", "tidy"))
    p_lib.add_argument("--lead", default="")
    p_lib.add_argument("--kind", default="")
    p_lib.add_argument("--query", default="")
    p_lib.add_argument("--limit", type=int, default=50)
    p_lib.add_argument("--days", type=int, default=DEFAULT_DIAGNOSTIC_DAYS)
    p_lib.add_argument("--budget-ms", type=int, default=DEFAULT_BUDGET_MS)
    p_lib.add_argument("--max-bytes", type=int, default=LIBRARY_DEFAULT_MAX_BYTES)
    p_lib.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)
    p_lib.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=None)
    p_lib.add_argument("--apply", action="store_true", help="Execute workspace tidy deletions (overrides default dry-run).")

    p_rs = subparsers.add_parser(
        "read-state",
        parents=[home_parent],
        help="Optimistic-CAS cross-device read state tracking",
    )
    p_rs.add_argument("action", choices=("get", "save", "list"))
    p_rs.add_argument("--scope-key", default="")
    p_rs.add_argument("--reader-id", default="")
    p_rs.add_argument("--state-json", default=None)
    p_rs.add_argument("--base-revision", type=int, default=None)
    p_rs.add_argument("--observed-through-ms", type=int, default=None)


def _handle_transcript(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        act = args.action
        if act == "sync":
            sid = str(args.session_id or "").strip()
            fpath = str(args.file_path or "").strip()
            if not sid:
                raise KernelError(ERROR_INVALID_ARGS, "--session-id is required for transcript sync")
            if not fpath:
                raise KernelError(ERROR_INVALID_ARGS, "--file is required for transcript sync")
            res = sync_transcript_file(
                conn,
                harness=str(args.harness or DEFAULT_HARNESS).strip(),
                session_id=sid,
                file_path=fpath,
                lead_name=str(args.lead or "").strip(),
                max_bytes=int(args.max_bytes),
                time_budget_ms=int(args.time_budget_ms),
            )
            if not res.get("ok"):
                raise KernelError(ERROR_NOT_FOUND, f"Transcript file not found or unreadable: {fpath}")
            return res

        if act == "search":
            try:
                return redact_sensitive_obj(
                    search_transcripts(
                        conn,
                        query=str(args.query or ""),
                        lead_name=str(args.lead or "").strip(),
                        session_id=str(args.session_id or "").strip(),
                        harness=str(args.harness or "").strip(),
                        role=str(args.role or "").strip(),
                        since=args.since,
                        until=args.until,
                        since_ms=args.since_ms,
                        until_ms=args.until_ms,
                        exclude_session_id=str(args.exclude_session_id or "").strip(),
                        limit=int(args.limit),
                        cursor=args.cursor,
                        snippet_chars=int(args.snippet_chars),
                    )
                )
            except ValueError as exc:
                raise KernelError(ERROR_INVALID_ARGS, str(exc)) from exc

        if act == "read":
            sid = str(args.session_id or "").strip()
            if not sid:
                raise KernelError(ERROR_INVALID_ARGS, "--session-id is required for transcript read")
            if args.seq is None or int(args.seq) < 1:
                raise KernelError(ERROR_INVALID_ARGS, "--seq (>= 1) is required for transcript read")
            res = read_transcript_context(
                conn,
                session_id=sid,
                seq=int(args.seq),
                around=int(args.around),
                offset=int(args.offset),
                max_chars=int(args.max_chars),
                harness=str(args.harness or "").strip() or None,
            )
            if not res.get("found"):
                raise KernelError(ERROR_NOT_FOUND, f"Transcript message not found: {sid}#{int(args.seq)}")
            return redact_sensitive_obj(res)

        # precheck
        return redact_sensitive_obj(
            precheck_recall(
                conn,
                str(args.query or ""),
                current_session_id=str(args.current_session_id or args.session_id or "").strip(),
                lead_name=str(args.lead or "").strip(),
                max_hits=int(args.max_hits),
                token_budget=int(args.token_budget),
                exclude_current=bool(args.exclude_current),
                harness=str(args.harness or "").strip(),
            )
        )
    finally:
        conn.close()


def _handle_library(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        act = args.action
        if act == "list":
            return list_library_items(
                home,
                conn,
                lead_name=str(args.lead or "").strip(),
                kind=str(args.kind or "").strip(),
                query=str(args.query or "").strip(),
                limit=int(args.limit),
            )
        if act == "bundle":
            return collect_diagnostic_bundle(
                home,
                conn,
                lead_name=str(args.lead or "").strip(),
                days=int(args.days),
                budget_ms=int(args.budget_ms),
                max_bytes=int(args.max_bytes),
            )
        if args.apply:
            eff_dry = False
        elif args.dry_run is not None:
            eff_dry = bool(args.dry_run)
        else:
            eff_dry = True
        return tidy_workspace(
            home,
            conn,
            lead_name=str(args.lead or "").strip(),
            retention_days=int(args.retention_days),
            dry_run=eff_dry,
        )
    finally:
        conn.close()


def _handle_read_state(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    conn = open_db(home)
    try:
        act = args.action
        scope_key = str(args.scope_key or "").strip()
        if not scope_key:
            raise KernelError(ERROR_INVALID_ARGS, "--scope-key is required")
        if act == "get":
            return get_read_state(conn, scope_key=scope_key, reader_id=str(args.reader_id or "").strip())
        if act == "list":
            items = list_read_states(conn, scope_key=scope_key)
            return {"ok": True, "scope_key": scope_key, "count": len(items), "items": items}
        reader_id = str(args.reader_id or "").strip()
        if not reader_id:
            raise KernelError(ERROR_INVALID_ARGS, "--reader-id is required for read-state save")
        if args.state_json is None:
            raise KernelError(ERROR_INVALID_ARGS, "--state-json is required for read-state save")
        return save_read_state(
            conn,
            scope_key=scope_key,
            reader_id=reader_id,
            state=str(args.state_json),
            base_revision=args.base_revision,
            observed_through_ms=args.observed_through_ms,
        )
    finally:
        conn.close()


def handle_recall_command(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    if args.subcmd == "transcript":
        return _handle_transcript(home, args)
    if args.subcmd == "library":
        return _handle_library(home, args)
    if args.subcmd == "read-state":
        return _handle_read_state(home, args)
    raise KernelError(ERROR_INVALID_ARGS, f"Unsupported recall subcommand: {args.subcmd}")


__all__ = ["handle_recall_command", "register_recall_subparsers"]
