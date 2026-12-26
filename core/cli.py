#!/usr/bin/env python3
"""Unified JSON RPC / CLI entrypoint for the Layer 1 SQLite WAL kernel.

Usage: `python3 core/cli.py --home <dir> <subcmd> [args...]`
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    _core_dir = str(Path(__file__).resolve().parent)
    _repo_root = str(Path(__file__).resolve().parent.parent)
    sys.path[:] = [p for p in sys.path if p != _core_dir]
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    __package__ = "core"

from .cli_handlers import dispatch_cli_command
from .cli_hub_handlers import register_hub_subparser
from .cli_memory_handlers import register_memory_subparser
from .cli_plugin_handlers import register_plugin_subparser
from .cli_session_handlers import register_session_subparser
from .cli_sync_handlers import register_sync_subparser
from .errors import classify_error_code
from .utils import (
    DEFAULT_DELIVERY_CLAIM_TTL_MS,
    DEFAULT_HARNESS,
    DEFAULT_LEASE_TTL_MS,
    DEFAULT_UNDO_WINDOW_MS,
    EVIDENCE_KINDS,
    LEASE_RESOURCE_TYPES,
    TASK_LIFECYCLE_STATES,
    TASK_TYPES,
    configure_utf8_stdio,
    resolve_home,
)


def build_parser() -> argparse.ArgumentParser:
    home_parent = argparse.ArgumentParser(add_help=False)
    home_parent.add_argument("--home", default=argparse.SUPPRESS, help="Override DEV_LEAD_HOME directory.")

    parser = argparse.ArgumentParser(prog="core/cli.py", description="dev-lead SQLite WAL Kernel JSON RPC CLI")
    parser.add_argument("--home", default=None, help="Override DEV_LEAD_HOME directory.")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p = sub.add_parser("decisions-snapshot", parents=[home_parent])
    p.add_argument("--conversation-id", default="")
    p.add_argument("--scope", default="")
    p.add_argument("--lead", default="")
    p.add_argument("--include-snoozed", action="store_true")
    p.add_argument("--include-in-flight", action="store_true")
    p.add_argument("--panel-url", default="")
    p.add_argument("--now-ms", type=int, default=None)

    p = sub.add_parser("overview-snapshot", parents=[home_parent])
    p.add_argument("--conversation-id", default="")
    p.add_argument("--scope", default="")
    p.add_argument("--lead", default="")
    p.add_argument("--now-ms", type=int, default=None)

    p = sub.add_parser("decision-submit", parents=[home_parent])
    p.add_argument("--lead", default="")
    p.add_argument("--decision-id", default="")
    p.add_argument("--key", default="")
    p.add_argument("--title", default="")
    p.add_argument("--option", default="")
    p.add_argument("--note", default="")
    p.add_argument("--message", default="")
    p.add_argument("--delivery", default="")
    p.add_argument("--owner", default="")
    p.add_argument("--harness", default="")
    p.add_argument("--request-id", default="")
    p.add_argument("--expected-version", type=int, default=None)
    p.add_argument("--undo-window-ms", type=int, default=DEFAULT_UNDO_WINDOW_MS)
    p.add_argument("--enqueue-inbox", action="store_true")
    p.add_argument("--resolve", action="store_true")

    p = sub.add_parser("decision-undo", parents=[home_parent])
    p.add_argument("--delivery-id", default="")
    p.add_argument("--lead", default="")
    p.add_argument("--decision-id", default="")
    p.add_argument("--key", default="")
    p.add_argument("--reason", default="")

    p = sub.add_parser("delivery", parents=[home_parent])
    p.add_argument("action", choices=("claim", "ack", "finish", "retry", "list"))
    p.add_argument("--lead", default="")
    p.add_argument("--delivery-id", default="")
    p.add_argument("--session-id", default="")
    p.add_argument("--ttl-ms", type=int, default=DEFAULT_DELIVERY_CLAIM_TTL_MS)
    p.add_argument("--state", default="applied")
    p.add_argument("--error", default="")
    p.add_argument("--resolve", action="store_true")
    p.add_argument("--limit", type=int, default=50)

    p = sub.add_parser("decision-snooze", parents=[home_parent])
    p.add_argument("--lead", default="")
    p.add_argument("--decision-id", default="")
    p.add_argument("--key", default="")
    p.add_argument("--duration", default=None)
    p.add_argument("--until-ms", type=int, default=None)
    p.add_argument("--unsnooze", action="store_true")
    p.add_argument("--all", action="store_true")

    p = sub.add_parser("pending-ack-clear", parents=[home_parent])
    p.add_argument("--lead", default="")
    p.add_argument("--decision-id", default="")
    p.add_argument("--key", default="")
    p.add_argument("--all", action="store_true")

    p = sub.add_parser("instance", parents=[home_parent])
    p.add_argument("action", choices=("upsert", "get", "list", "delete", "claim-owner", "get-owner", "bind-session", "mark-renamed"))
    p.add_argument("--name", default="")
    p.add_argument("--role", default=None)
    p.add_argument("--scope", default=None)
    p.add_argument("--repo", action="append", default=None)
    p.add_argument("--keyword", action="append", default=None)
    p.add_argument("--header", default=None)
    p.add_argument("--workspace", default=None)
    p.add_argument("--monitor", action="append", default=None)
    p.add_argument("--key-decision", action="append", default=None)
    p.add_argument("--add-key-decision", action="append", default=None)
    p.add_argument("--replace-key-decisions", action="store_true", default=False)
    rules_group = p.add_mutually_exclusive_group()
    rules_group.add_argument("--rules", default=None)
    rules_group.add_argument("--rules-file", default=None)
    p.add_argument("--session-id", default="")
    p.add_argument("--harness", default=DEFAULT_HARNESS)
    p.add_argument("--cwd", default="")

    p = sub.add_parser("task", parents=[home_parent])
    p.add_argument("action", choices=("create", "update", "complete", "deliver", "archive", "delete", "get", "list", "receipt"))
    p.add_argument("--task-id", default="")
    p.add_argument("--lead", default="")
    p.add_argument("--code", default=None)
    p.add_argument("--title", default=None)
    p.add_argument("--status", default=None)
    p.add_argument("--type", dest="task_type", choices=TASK_TYPES, default=None)
    p.add_argument("--lifecycle-state", choices=TASK_LIFECYCLE_STATES, default=None)
    p.add_argument("--revision", default=None)
    p.add_argument("--cwd", default="")
    p.add_argument("--force", action="store_true")
    p.add_argument("--lease-epoch", type=int, default=None)
    p.add_argument("--ext-ref", default=None)
    p.add_argument("--agent-id", default=None)
    p.add_argument("--model-tier", default=None)
    p.add_argument("--summary-path", default=None)
    p.add_argument("--depends-on", action="append", default=None)
    p.add_argument("--subline", action="append", default=None)
    p.add_argument("--started-at", default=None)
    p.add_argument("--queued", action=argparse.BooleanOptionalAction, default=None)

    p = sub.add_parser("run", parents=[home_parent])
    p.add_argument("--lead", required=True)
    p.add_argument("--task-id", default="")
    p.add_argument("--run-id", default="")
    p.add_argument("--kind", choices=EVIDENCE_KINDS, default="check")
    p.add_argument("--cwd", default="")
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("cmd", nargs=argparse.REMAINDER)

    p = sub.add_parser("lease", parents=[home_parent])
    p.add_argument("action", choices=("acquire", "renew", "release", "verify", "list"))
    p.add_argument("--resource-type", choices=LEASE_RESOURCE_TYPES, default=None)
    p.add_argument("--resource-id", default="")
    p.add_argument("--owner-host", default="")
    p.add_argument("--owner-session", default="")
    p.add_argument("--owner-lead", default="")
    p.add_argument("--ttl-ms", type=int, default=DEFAULT_LEASE_TTL_MS)
    p.add_argument("--epoch", type=int, default=None)
    p.add_argument("--expected-epoch", type=int, default=None)
    p.add_argument("--force", action="store_true")
    p.add_argument("--all", action="store_true")

    p = sub.add_parser("decision", parents=[home_parent])
    p.add_argument("action", choices=("create", "update", "resolve", "delete", "list"))
    p.add_argument("--lead", default="")
    p.add_argument("--decision-id", default="")
    p.add_argument("--title", default=None)
    p.add_argument("--body", default=None)
    p.add_argument("--issue-id", default=None)
    p.add_argument("--issue-url", default=None)
    p.add_argument("--options-json", default=None)
    p.add_argument("--opt", action="append", default=None)
    p.add_argument("--evidences-json", default=None)
    p.add_argument("--since-ms", type=int, default=None)
    p.add_argument("--status", default=None)
    p.add_argument("--option", default="")
    p.add_argument("--note", default="")

    p = sub.add_parser("intake", parents=[home_parent])
    p.add_argument("--ext-ref", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--target-lead", default=None)
    p.add_argument("--body", default="")
    p.add_argument("--source", default="")
    p.add_argument("--cwd", default="")
    p.add_argument("--code", default="")
    p.add_argument("--meta-json", default=None)

    p = sub.add_parser("handoff", parents=[home_parent])
    p.add_argument("--ext-ref", required=True)
    p.add_argument("--from", dest="from_lead", required=True)
    p.add_argument("--to", dest="to_lead", required=True)
    p.add_argument("--note", default="")

    p = sub.add_parser("dispatch", parents=[home_parent])
    p.add_argument("--from", dest="from_lead", default="meta")
    p.add_argument("--to", dest="to_lead", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--body", default="")
    p.add_argument("--ext-ref", default=None)
    p.add_argument("--task-id", default="")
    p.add_argument("--depends-on", action="append", default=None)

    p = sub.add_parser("inbox-drain", parents=[home_parent])
    p.add_argument("--lead", required=True)

    p = sub.add_parser("events", parents=[home_parent])
    p.add_argument("action", choices=("list", "append"))
    p.add_argument("--lead", default="")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--type", dest="event_type", default="")
    p.add_argument("--payload-json", default=None)
    p.add_argument("--ts-ms", type=int, default=None)

    p = sub.add_parser("gate", parents=[home_parent])
    p.add_argument("--session-id", default="")
    p.add_argument("--harness", default=DEFAULT_HARNESS)
    p.add_argument("--tool-name", required=True)
    p.add_argument("--tool-input-json", default=None)

    p = sub.add_parser("service", parents=[home_parent])
    p.add_argument("action", choices=("serve", "status", "stop"))
    p.add_argument("--socket", default=None)

    p = sub.add_parser("context", parents=[home_parent])
    p.add_argument("action", choices=("build",))
    p.add_argument("--lead", required=True)
    p.add_argument("--budget", type=int, default=2500)
    p.add_argument("--cwd", default="")
    p.add_argument("--session-id", default="")
    p.add_argument("--purpose", default="recovery")
    p.add_argument("--query", default="")
    p.add_argument("--memory-budget", type=int, default=500)

    p = sub.add_parser("policy", parents=[home_parent])
    p.add_argument("action", choices=("eval",))
    p.add_argument("--action", dest="policy_action", required=True)
    p.add_argument("--lead", default="")
    p.add_argument("--project-id", default="")
    p.add_argument("--host-id", default="")
    p.add_argument("--session-id", default="")
    p.add_argument("--resource-id", default="")
    p.add_argument("--tool-name", default="")
    p.add_argument("--command", default="")
    p.add_argument("--target-path", action="append", default=None)
    p.add_argument("--cwd", default="")

    p = sub.add_parser("doctor", parents=[home_parent])
    p.add_argument("--socket", default=None)

    register_hub_subparser(sub, home_parent)
    register_memory_subparser(sub, home_parent)
    register_plugin_subparser(sub, home_parent)
    register_session_subparser(sub, home_parent)
    register_sync_subparser(sub, home_parent)
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    home = resolve_home(getattr(args, "home", None))
    try:
        if args.subcmd == "x":
            from .cli_plugin_handlers import handle_plugin_extension_command
            result = handle_plugin_extension_command(home, args)
        else:
            result = dispatch_cli_command(home, args)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        err_payload: dict[str, object] = {
            "ok": False,
            "errorCode": classify_error_code(exc),
            "error": str(exc),
        }
        details = getattr(exc, "details", None)
        if isinstance(details, dict) and details:
            err_payload["details"] = details
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
