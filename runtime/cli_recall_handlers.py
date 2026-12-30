"""CLI subparsers and handlers for `transcript`.

Subcommands:
  - `runtime/cli.py transcript (sync|search|read|precheck)`

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from core.errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError
from core.extensions import (
    DEFAULT_POINTER_TOKEN_BUDGET as POINTER_TOKEN_BUDGET,
    DEFAULT_TRANSCRIPT_MAX_BYTES as TRANSCRIPT_DEFAULT_MAX_BYTES,
    DEFAULT_TRANSCRIPT_TIME_BUDGET_MS as DEFAULT_TIME_BUDGET_MS,
    require_recall_provider,
)
from core.memory_guard import redact_sensitive_obj
from core.schema import open_db
from core.utils import DEFAULT_HARNESS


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


def _handle_transcript(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    recall = require_recall_provider()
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
            res = recall.sync_transcript_file(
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
                    recall.search_transcripts(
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
            res = recall.read_transcript_context(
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
            recall.precheck_recall(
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


def handle_recall_command(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    if args.subcmd == "transcript":
        return _handle_transcript(home, args)
    raise KernelError(ERROR_INVALID_ARGS, f"Unsupported recall subcommand: {args.subcmd}")


__all__ = ["handle_recall_command", "register_recall_subparsers"]
