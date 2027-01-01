#!/usr/bin/env python3
"""Unified JSON RPC / CLI entrypoint for the Layer 2 runtime control plane.

Usage: `python3 runtime/cli.py --home <dir> <subcmd> [args...]`
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    _runtime_dir = str(Path(__file__).resolve().parent)
    _repo_root = str(Path(__file__).resolve().parent.parent)
    sys.path[:] = [p for p in sys.path if p != _runtime_dir]
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    __package__ = "runtime"

from .cli_handlers import dispatch_cli_command
from .cli_memory_handlers import register_memory_subparser
from .cli_plugin_handlers import register_plugin_subparser
from .cli_recall_handlers import register_recall_subparsers
from .cli_session_handlers import register_session_subparser
from .cli_sync_handlers import register_sync_subparser
from core.errors import classify_error_code
from core.utils import (
    DEFAULT_DELIVERY_CLAIM_TTL_MS,
    DEFAULT_HARNESS,
    DEFAULT_LEASE_TTL_MS,
    DEFAULT_UNDO_WINDOW_MS,
    EVIDENCE_KINDS,
    LEASE_RESOURCE_TYPES,
    TASK_TYPES,
    configure_utf8_stdio,
    resolve_home,
)


def build_parser() -> argparse.ArgumentParser:
    home_parent = argparse.ArgumentParser(add_help=False)
    home_parent.add_argument("--home", default=argparse.SUPPRESS, help="Override DEV_LEAD_HOME directory.")

    parser = argparse.ArgumentParser(prog="runtime/cli.py", description="dev-lead SQLite WAL Runtime JSON RPC CLI")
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

    p = sub.add_parser("task", parents=[home_parent], allow_abbrev=False)
    p.add_argument("action", choices=("create", "update", "complete", "deliver", "archive", "delete", "get", "list", "receipt", "tree", "config"))
    p.add_argument("target_id", nargs="?", default="", help="Optional positional task ID (e.g. `task tree <task_id>`).")
    p.add_argument("--task-id", default="")
    p.add_argument("--parent-id", default=None, help="Parent task ID (pass empty string on `task update` to detach to root).")
    p.add_argument("--sort-order", type=int, default=None, help="Sibling sort order integer (default step 1000).")
    p.add_argument("--lead", default="")
    p.add_argument("--code", default=None)
    p.add_argument("--title", default=None, help="6–14 字一眼看懂的人话短标题（例如：总览重构为任务状态清单、侧栏面板白屏修复）")
    p.add_argument("--short-title", default=None, help="可选覆盖短标题（推荐直接把 --title 写成简短清晰的人话标题）")
    p.add_argument("--state", default=None, help="6-state task state: planned|working|waiting|needs_you|done|canceled")
    p.add_argument("--state-note", default=None, help="Single-line reason for waiting/canceled states (<=200 chars)")
    p.add_argument("--expected-version", type=int, default=None, help="Optimistic concurrency lock version")
    p.add_argument("--reopen", action="store_true", help="Explicitly reopen a done task back to working")
    p.add_argument("--reopen-ancestors", action="store_true", help="Also reopen done ancestors when reopening a done child task")
    p.add_argument("--cascade", action="store_true", help="Atomically cascade-cancel open descendants when canceling a parent task")
    p.add_argument("--roots-only", action="store_true", help="Filter `task list` to top-level root tasks only")
    p.add_argument("--max-task-depth", type=int, default=None, help="Set max task nesting depth (1..10) for `task config`")
    p.add_argument("--max-direct-children", type=int, default=None, help="Set max direct children per parent for `task config`")
    p.add_argument("--max-tree-nodes", type=int, default=None, help="Set max total nodes per task tree for `task config`")
    p.add_argument("--type", dest="task_type", choices=TASK_TYPES, default=None)
    p.add_argument("--revision", default=None)
    p.add_argument("--cwd", default="")
    p.add_argument("--force", action="store_true")
    p.add_argument("--lease-epoch", type=int, default=None)
    p.add_argument("--ext-ref", default=None)
    p.add_argument("--agent-id", default=None)
    p.add_argument("--model-tier", default=None)
    p.add_argument("--summary-path", default=None)
    p.add_argument("--depends-on", action="append", default=None)
    p.add_argument("--started-at", default=None)
    p.add_argument("--allow-duplicate", action="store_true", default=False, help="Bypass active code / recent title deduplication on `task create`.")
    p.add_argument("--all", action="store_true", help="Include all task states in `task list` (default: active states only).")
    p.add_argument("--full", action="store_true", help="Return full task objects in `task list`.")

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
    p.add_argument("--task-id", default="", help="Bind decision to a specific task ID (optional for standalone global decisions)")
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
    p.add_argument("--expected-version", type=int, default=None, help="Optimistic concurrency lock version for resolve")
    p.add_argument("--replace-pending", action=argparse.BooleanOptionalAction, default=True, help="Replace existing pending decision on same task/title in-place")
    p.add_argument("--allow-freeform", action="store_true", help="Exempt 2-4 options requirement when freeform input is intended")
    p.add_argument("--full", action="store_true", help="Return full decision objects in `decision list`.")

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
    p.add_argument("--session-id", default="")
    p.add_argument("--harness", default="")
    p.add_argument("--no-wake", action="store_true", default=False)
    p.add_argument("--socket", default=None)

    p = sub.add_parser("dispatch", parents=[home_parent])
    p.add_argument("--from", dest="from_lead", default=None)
    p.add_argument("--to", dest="to_lead", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--body", default="")
    p.add_argument("--ext-ref", default=None)
    p.add_argument("--task-id", default="")
    p.add_argument("--parent-id", default="", help="Parent task ID for cross-lead subtask tree linkage")
    p.add_argument("--sort-order", type=int, default=None, help="Optional sibling sort order integer")
    p.add_argument("--code", default="")
    p.add_argument("--type", dest="task_type", choices=TASK_TYPES, default="general")
    p.add_argument("--depends-on", action="append", default=None)
    p.add_argument("--session-id", default="")
    p.add_argument("--harness", default="")
    p.add_argument("--reply-expected", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--no-wake", action="store_true", default=False)
    p.add_argument("--socket", default=None)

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

    register_memory_subparser(sub, home_parent)
    register_plugin_subparser(sub, home_parent)
    register_recall_subparsers(sub, home_parent)
    register_session_subparser(sub, home_parent)
    register_sync_subparser(sub, home_parent)

    p = sub.add_parser(
        "comm",
        parents=[home_parent],
        allow_abbrev=False,
        help="Message Center channels, bindings, messaging, runtimes, and reconciliation",
    )
    p.add_argument(
        "action",
        choices=(
            "bind", "unbind", "bindings", "send", "reply", "status", "runtimes",
            "reconcile", "register-channel", "chats", "history", "owners",
        ),
    )
    p.add_argument("body", nargs="?", default=None, help="Optional positional message text for reply/send.")
    p.add_argument("--channel-id", default="")
    p.add_argument("--plugin-id", default="")
    p.add_argument("--account-ref", default="default")
    p.add_argument("--channel-config-json", default=None)
    p.add_argument("--lead", default="")
    p.add_argument("--binding-id", default="")
    p.add_argument("--direction", choices=("inbound", "outbound", "both"), default="both")
    p.add_argument("--priority", type=int, default=100)
    p.add_argument("--match-json", default=None)
    p.add_argument("--policy-json", default=None)
    p.add_argument("--dedicated", action="store_true")
    p.add_argument("--default", dest="is_default", action="store_true")
    p.add_argument("--prefix", action="append", default=None)
    p.add_argument("--user", action="append", default=None)
    p.add_argument("--conversation-id", action="append", default=None)
    p.add_argument("--conversation-type", action="append", default=None)
    p.add_argument("--label", default=None)
    p.add_argument("--notes", default=None)
    p.add_argument("--disabled", action="store_true")
    p.add_argument("--all", dest="include_disabled", action="store_true")
    p.add_argument("--from", dest="from_lead", default="")
    p.add_argument("--text", default="")
    p.add_argument("--kind", default="")
    p.add_argument("--reply-expected", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--causation-id", default="")
    p.add_argument("--thread-id", default="")
    p.add_argument("--task-id", default="")
    p.add_argument("--decision-id", default="")
    p.add_argument("--request-id", default="")
    p.add_argument("--req", default="")
    p.add_argument("--file", action="append", default=None)
    p.add_argument("--chat-id", dest="chat_id", default="")
    p.add_argument("--cursor", default="")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--add", default="")
    p.add_argument("--remove", default="")
    p.add_argument("--list", dest="list_items", action="store_true")
    p.add_argument("--display-name", default="")
    p.add_argument("--note", default="")
    p.add_argument("--message-id", default="")
    p.add_argument("--invocation-id", default="")
    p.add_argument("--session-id", default="")
    p.add_argument("--harness", default="")
    p.add_argument("--reply-token", default="")
    p.add_argument("--idempotency-key", default="")
    p.add_argument("--state", default="")
    p.add_argument("--dispatch", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--full", action="store_true", help="Return full payloads for `comm chats` / `comm history`.")
    p.add_argument("--socket", default=None)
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
