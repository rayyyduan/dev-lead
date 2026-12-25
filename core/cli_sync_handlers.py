"""CLI subcommand registration and handlers for `core/cli.py sync <action>`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .plugins.sync_runner import (
    configure_sync_backend,
    get_sync_status,
    list_sync_backends,
    probe_sync,
    pull_sync,
    push_sync,
    sync_now,
)
from .sync import export_snapshot_to_file, import_snapshot_from_file


def _parse_set_value(raw: str) -> Any:
    trimmed = raw.strip()
    low = trimmed.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if (trimmed.startswith("{") and trimmed.endswith("}")) or (trimmed.startswith("[") and trimmed.endswith("]")):
        try:
            return json.loads(trimmed)
        except json.JSONDecodeError:
            return raw
    return raw


def _parse_configure_dict(config_json: str | None, set_items: list[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if config_json is not None and str(config_json).strip():
        try:
            parsed = json.loads(config_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--config-json 解析失败：{exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("--config-json 必须是 JSON 对象")
        out.update(parsed)
    for item in set_items or []:
        if "=" not in item:
            raise ValueError(f"--set 参数格式错误（应为 k=v）：{item!r}")
        key, raw_val = item.split("=", 1)
        clean_key = key.strip()
        if not clean_key:
            raise ValueError(f"--set 键名不能为空：{item!r}")
        out[clean_key] = _parse_set_value(raw_val)
    return out


def register_sync_subparser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    home_parent: argparse.ArgumentParser,
) -> None:
    """Attach `sync <action>` subcommands onto `core/cli.py`."""
    p_root = sub.add_parser("sync", parents=[home_parent], help="Cloud state synchronization commands.")
    ssub = p_root.add_subparsers(dest="sync_action", required=True)

    p = ssub.add_parser("backends", parents=[home_parent])
    p.add_argument("--workspace", default=None)
    p.add_argument("--builtin-dir", default=None)

    ssub.add_parser("status", parents=[home_parent])

    p = ssub.add_parser("configure", parents=[home_parent])
    p.add_argument("--backend", default=None)
    p.add_argument("--config-json", default=None)
    p.add_argument("--set", dest="set_items", action="append", default=None)
    p.add_argument("--disable", action="store_true")
    p.add_argument("--workspace", default=None)
    p.add_argument("--builtin-dir", default=None)

    p = ssub.add_parser("probe", parents=[home_parent])
    p.add_argument("--backend", default=None)

    p = ssub.add_parser("pull", parents=[home_parent])
    p.add_argument("--backend", default=None)
    p.add_argument("--dry-run", action="store_true")

    p = ssub.add_parser("push", parents=[home_parent])
    p.add_argument("--backend", default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--message", default="")

    p = ssub.add_parser("now", parents=[home_parent])
    p.add_argument("--backend", default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--message", default="")

    p = ssub.add_parser("export", parents=[home_parent])
    p.add_argument("--out", dest="out_path", required=True)

    p = ssub.add_parser("import", parents=[home_parent])
    p.add_argument("--in", dest="in_path", required=True)
    p.add_argument("--dry-run", action="store_true")


def handle_sync_command(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    """Dispatch `core/cli.py sync <action>` commands."""
    action = str(getattr(args, "sync_action", "") or "")
    if action == "backends":
        return list_sync_backends(home, builtin_dir=args.builtin_dir, workspace=args.workspace)
    if action == "status":
        return get_sync_status(home)
    if action == "configure":
        if args.disable:
            return configure_sync_backend(home, disable=True)
        if not str(args.backend or "").strip():
            raise ValueError("缺少必填参数：--backend <插件ID或后端ID>（若要停用同步，请传 --disable）")
        cfg = _parse_configure_dict(args.config_json, args.set_items)
        return configure_sync_backend(
            home, backend=args.backend, config=cfg,
            builtin_dir=args.builtin_dir, workspace=args.workspace,
        )
    if action == "probe":
        return probe_sync(home, backend=args.backend)
    if action == "pull":
        return pull_sync(home, backend=args.backend, dry_run=bool(args.dry_run))
    if action == "push":
        return push_sync(home, backend=args.backend, dry_run=bool(args.dry_run), message=str(args.message or ""))
    if action == "now":
        return sync_now(home, backend=args.backend, dry_run=bool(args.dry_run), message=str(args.message or ""))
    if action == "export":
        return export_snapshot_to_file(home, args.out_path)
    if action == "import":
        return import_snapshot_from_file(home, args.in_path, dry_run=bool(args.dry_run))
    raise ValueError(f"Unknown sync action: {action}")


__all__ = ["handle_sync_command", "register_sync_subparser"]
