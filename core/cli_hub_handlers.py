"""CLI subcommand registration and handlers for `core/cli.py hub <action>`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from .hub import serve_hub_forever
from .outbox_sync import (
    hub_lease_acquire,
    hub_lease_release,
    hub_status,
    pull_events,
    push_outbox,
    set_hub_domain_config,
    sync_with_hub,
)
from .schema import open_db
from .utils import DEFAULT_LEASE_TTL_MS, LEASE_RESOURCE_TYPES, OUTBOX_DOMAINS


def _resolve_hub_url(raw: str | None) -> str:
    url = str(raw or "").strip() or os.environ.get("DEV_LEAD_HUB_URL", "").strip()
    if not url:
        raise ValueError("Missing --hub-url (or DEV_LEAD_HUB_URL environment variable)")
    return url


def _resolve_hub_token(raw: str | None, token_file: str | None = None) -> str:
    tok = str(raw or "").strip() or os.environ.get("DEV_LEAD_HUB_TOKEN", "").strip()
    if not tok and token_file:
        p = Path(token_file).expanduser().resolve()
        if p.is_file():
            tok = p.read_text(encoding="utf-8", errors="ignore").strip()
    if not tok:
        raise ValueError("Missing --token / --token-file (or DEV_LEAD_HUB_TOKEN environment variable)")
    return tok


def register_hub_subparser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    home_parent: argparse.ArgumentParser,
) -> None:
    """Attach `hub <action>` subcommands onto `core/cli.py`."""
    p_root = sub.add_parser("hub", parents=[home_parent], help="Private coordination Hub & incremental Outbox sync.")
    hsub = p_root.add_subparsers(dest="hub_action", required=True)

    p = hsub.add_parser("serve", parents=[home_parent])
    p.add_argument("--data-dir", default="")
    p.add_argument("--host", default=os.environ.get("DEV_LEAD_HUB_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("DEV_LEAD_HUB_PORT", "8765")))
    p.add_argument("--token", default="")

    for name in ("status", "push", "pull", "sync"):
        p = hsub.add_parser(name, parents=[home_parent])
        p.add_argument("--hub-url", default="")
        p.add_argument("--token", default="")
        p.add_argument("--token-file", default="")
        p.add_argument("--host-id", default="")
        if name == "pull":
            p.add_argument("--since", type=int, default=None)
            p.add_argument("--domain", default="")
            p.add_argument("--limit", type=int, default=200)
        elif name == "push":
            p.add_argument("--limit", type=int, default=200)

    p = hsub.add_parser("lease-acquire", parents=[home_parent])
    p.add_argument("--hub-url", default="")
    p.add_argument("--token", default="")
    p.add_argument("--token-file", default="")
    p.add_argument("--resource-type", choices=LEASE_RESOURCE_TYPES, required=True)
    p.add_argument("--resource-id", required=True)
    p.add_argument("--owner-host", default="")
    p.add_argument("--owner-session", default="")
    p.add_argument("--owner-lead", default="")
    p.add_argument("--ttl-ms", type=int, default=DEFAULT_LEASE_TTL_MS)
    p.add_argument("--expected-epoch", type=int, default=None)
    p.add_argument("--force", action="store_true")

    p = hsub.add_parser("lease-release", parents=[home_parent])
    p.add_argument("--hub-url", default="")
    p.add_argument("--token", default="")
    p.add_argument("--token-file", default="")
    p.add_argument("--resource-type", choices=LEASE_RESOURCE_TYPES, required=True)
    p.add_argument("--resource-id", required=True)
    p.add_argument("--epoch", type=int, default=None)
    p.add_argument("--owner-session", default="")
    p.add_argument("--force", action="store_true")

    p = hsub.add_parser("domain-set", parents=[home_parent])
    p.add_argument("--default", choices=OUTBOX_DOMAINS, default=None)
    p.add_argument("--lead", default="")
    p.add_argument("--project", default="")
    p.add_argument("--domain", choices=OUTBOX_DOMAINS, default=None)


def handle_hub_command(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    """Dispatch `core/cli.py hub <action>` commands."""
    action = str(getattr(args, "hub_action", "") or "")
    if action == "serve":
        data_dir = str(args.data_dir or "").strip() or str(home / "hub")
        serve_hub_forever(data_dir, host=args.host, port=args.port, token=args.token)
        return {"ok": True, "stopped": True}

    if action == "domain-set":
        conn = open_db(home)
        try:
            inst_map = {args.lead: args.domain} if (args.lead and args.domain) else None
            proj_map = {args.project: args.domain} if (args.project and args.domain) else None
            cfg = set_hub_domain_config(conn, default=args.default, instance_domains=inst_map, project_domains=proj_map)
            return {"ok": True, "domains": cfg}
        finally:
            conn.close()

    url = _resolve_hub_url(getattr(args, "hub_url", ""))
    tok = _resolve_hub_token(getattr(args, "token", ""), getattr(args, "token_file", ""))

    if action == "status":
        return hub_status(url, tok)
    if action == "lease-acquire":
        return hub_lease_acquire(
            url, tok,
            resource_type=args.resource_type,
            resource_id=args.resource_id,
            owner_host=args.owner_host,
            owner_session=args.owner_session,
            owner_lead=args.owner_lead,
            ttl_ms=args.ttl_ms,
            expected_epoch=args.expected_epoch,
            force=bool(args.force),
        )
    if action == "lease-release":
        return hub_lease_release(
            url, tok,
            resource_type=args.resource_type,
            resource_id=args.resource_id,
            epoch=args.epoch,
            owner_session=args.owner_session,
            force=bool(args.force),
        )

    conn = open_db(home)
    try:
        if action == "push":
            return push_outbox(conn, url, tok, home=home, host_id=args.host_id, limit=args.limit)
        if action == "pull":
            return pull_events(
                conn, url, tok, home=home, host_id=args.host_id,
                domain=args.domain or None, since=args.since, limit=args.limit,
            )
        if action == "sync":
            return sync_with_hub(conn, url, tok, home=home, host_id=args.host_id)
    finally:
        conn.close()
    raise ValueError(f"Unknown hub action: {action}")


__all__ = ["handle_hub_command", "register_hub_subparser"]
