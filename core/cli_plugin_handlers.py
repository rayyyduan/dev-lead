"""CLI subcommand registration and handlers for `core/cli.py plugin <action>` and `core/cli.py x <cmd>`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .plugins import (
    disable_plugin,
    doctor_plugins,
    downgrade_plugin,
    enable_plugin,
    install_plugin,
    list_plugins,
    pump_events,
    run_cli_extension_command,
    run_patrols,
    run_plugin_action,
    sync_plugins,
    trust_workspace_plugin,
    uninstall_plugin,
    upgrade_plugin,
)


def _resolve_arg(args: argparse.Namespace, primary: str, fallback: str, label: str) -> str:
    val = str(getattr(args, primary, None) or getattr(args, fallback, None) or "").strip()
    if not val:
        raise ValueError(f"缺少必填参数：{label}")
    return val


def register_plugin_subparser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    home_parent: argparse.ArgumentParser,
) -> None:
    """Attach `plugin <action>` and `x <cmd> [args...]` subcommands onto `core/cli.py`."""
    p_root = sub.add_parser("plugin", parents=[home_parent], help="Manage microkernel plugins.")
    psub = p_root.add_subparsers(dest="plugin_action", required=True)

    p = psub.add_parser("list", parents=[home_parent])
    p.add_argument("--status", default=None)
    p.add_argument("--layer", dest="source_layer", default=None)

    p = psub.add_parser("sync", parents=[home_parent])
    p.add_argument("--workspace", default=None)
    p.add_argument("--builtin-dir", default=None)

    p = psub.add_parser("enable", parents=[home_parent])
    p.add_argument("plugin_id", nargs="?", default=None)
    p.add_argument("--id", dest="plugin_id_flag", default=None)
    p.add_argument("--workspace", default=None)
    p.add_argument("--builtin-dir", default=None)

    p = psub.add_parser("disable", parents=[home_parent])
    p.add_argument("plugin_id", nargs="?", default=None)
    p.add_argument("--id", dest="plugin_id_flag", default=None)

    p = psub.add_parser("trust", parents=[home_parent])
    p.add_argument("plugin_id", nargs="?", default=None)
    p.add_argument("--id", dest="plugin_id_flag", default=None)
    p.add_argument("--workspace", default=None)
    p.add_argument("--builtin-dir", default=None)

    p = psub.add_parser("doctor", parents=[home_parent])
    p.add_argument("--workspace", default=None)
    p.add_argument("--builtin-dir", default=None)

    p = psub.add_parser("install", parents=[home_parent])
    p.add_argument("source", nargs="?", default=None)
    p.add_argument("--source", dest="source_flag", default=None)
    p.add_argument("--approve-permissions", action="store_true")
    p.add_argument("--builtin-dir", default=None)

    p = psub.add_parser("upgrade", parents=[home_parent])
    p.add_argument("plugin_id", nargs="?", default=None)
    p.add_argument("source", nargs="?", default=None)
    p.add_argument("--id", dest="plugin_id_flag", default=None)
    p.add_argument("--source", dest="source_flag", default=None)
    p.add_argument("--approve-permissions", action="store_true")

    p = psub.add_parser("downgrade", parents=[home_parent])
    p.add_argument("plugin_id", nargs="?", default=None)
    p.add_argument("source", nargs="?", default=None)
    p.add_argument("--id", dest="plugin_id_flag", default=None)
    p.add_argument("--source", dest="source_flag", default=None)
    p.add_argument("--approve-permissions", action="store_true")

    p = psub.add_parser("uninstall", parents=[home_parent])
    p.add_argument("plugin_id", nargs="?", default=None)
    p.add_argument("--id", dest="plugin_id_flag", default=None)
    p.add_argument("--purge-data", "--purge", dest="purge_data", action="store_true")

    p = psub.add_parser("pump-events", parents=[home_parent])
    p.add_argument("--id", dest="plugin_id_flag", default=None)
    p.add_argument("--limit", type=int, default=50)

    p = psub.add_parser("run-patrols", parents=[home_parent])
    p.add_argument("--id", dest="plugin_id_flag", default=None)
    p.add_argument("--force", action="store_true")
    p.add_argument("--workspace", default=None)

    p = psub.add_parser("action", parents=[home_parent])
    p.add_argument("plugin_id", nargs="?", default=None)
    p.add_argument("action_id", nargs="?", default=None)
    p.add_argument("--id", dest="plugin_id_flag", default=None)
    p.add_argument("--action", dest="action_id_flag", default=None)
    p.add_argument("--payload", default=None)

    p_x = sub.add_parser("x", parents=[home_parent], help="Execute an enabled plugin CLI command.")
    p_x.add_argument("cmd_name", help="Plugin extension command name.")
    p_x.add_argument("cmd_args", nargs=argparse.REMAINDER, help="Arguments forwarded to the plugin command.")


def handle_plugin_command(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    """Dispatch `core/cli.py plugin <action>` commands."""
    action = str(getattr(args, "plugin_action", "") or "")
    if action == "list":
        items = list_plugins(home, status=args.status, source_layer=args.source_layer)
        return {"ok": True, "count": len(items), "plugins": items}
    if action == "sync":
        return sync_plugins(home, workspace=args.workspace, builtin_dir=args.builtin_dir)
    if action == "enable":
        pid = _resolve_arg(args, "plugin_id", "plugin_id_flag", "plugin_id")
        return enable_plugin(home, pid, workspace=args.workspace, builtin_dir=args.builtin_dir)
    if action == "disable":
        pid = _resolve_arg(args, "plugin_id", "plugin_id_flag", "plugin_id")
        return disable_plugin(home, pid)
    if action == "trust":
        pid = _resolve_arg(args, "plugin_id", "plugin_id_flag", "plugin_id")
        return trust_workspace_plugin(home, pid, workspace=args.workspace, builtin_dir=args.builtin_dir)
    if action == "doctor":
        return doctor_plugins(home, workspace=args.workspace, builtin_dir=args.builtin_dir)
    if action == "install":
        src = _resolve_arg(args, "source", "source_flag", "source")
        return install_plugin(
            home, src, approve_permissions=bool(args.approve_permissions), builtin_dir=args.builtin_dir,
        )
    if action == "upgrade":
        pid = _resolve_arg(args, "plugin_id", "plugin_id_flag", "plugin_id")
        src = _resolve_arg(args, "source", "source_flag", "source")
        return upgrade_plugin(home, pid, src, approve_permissions=bool(args.approve_permissions))
    if action == "downgrade":
        pid = _resolve_arg(args, "plugin_id", "plugin_id_flag", "plugin_id")
        src = _resolve_arg(args, "source", "source_flag", "source")
        return downgrade_plugin(home, pid, src, approve_permissions=bool(args.approve_permissions))
    if action == "uninstall":
        pid = _resolve_arg(args, "plugin_id", "plugin_id_flag", "plugin_id")
        return uninstall_plugin(home, pid, purge_data=bool(args.purge_data))
    if action == "pump-events":
        return pump_events(home, plugin_id=args.plugin_id_flag, batch_limit=int(args.limit))
    if action == "run-patrols":
        return run_patrols(home, plugin_id=args.plugin_id_flag, force=bool(args.force), workspace=args.workspace)
    if action == "action":
        pid = _resolve_arg(args, "plugin_id", "plugin_id_flag", "plugin_id")
        aid = _resolve_arg(args, "action_id", "action_id_flag", "action_id")
        raw_payload = getattr(args, "payload", None)
        parsed_payload = json.loads(raw_payload) if (raw_payload and str(raw_payload).strip()) else {}
        if not isinstance(parsed_payload, dict):
            raise ValueError("--payload 必须是 JSON 对象")
        return run_plugin_action(home, pid, aid, payload=parsed_payload)
    raise ValueError(f"Unknown plugin action: {action}")


def handle_plugin_extension_command(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    """Dispatch `core/cli.py x <cmd> [args...]` to enabled plugin `cliCommands`."""
    extra = list(getattr(args, "cmd_args", None) or [])
    if extra and extra[0] == "--":
        extra = extra[1:]
    return run_cli_extension_command(home, str(getattr(args, "cmd_name", "") or ""), extra)


__all__ = ["handle_plugin_command", "handle_plugin_extension_command", "register_plugin_subparser"]
