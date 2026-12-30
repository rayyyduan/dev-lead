"""CLI shortcut helpers for channel conversation bindings and metadata (`comm bind` / `comm register-channel`).

Shared by both local CLI (`runtime/cli_handlers.py`) and daemon UDS CLI (`runtime/service.py`).
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from core.errors import ERROR_INVALID_ARGS, KernelError
from core.schema import open_db, tx
from core.utils import jdumps, jloads, now_ms

from .inbound_context import (
    merge_channel_conversation_meta,
    normalize_conversation_type_token,
    set_channel_conversation_meta,
)
from .models import ERR_CHANNEL_NOT_FOUND, ERR_FORBIDDEN_ACTOR, sanitize_inbound_id


def _dedupe_clean_list(items: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in items or []:
        val = str(raw or "").strip()
        if val and val not in out:
            out.append(val)
    return out


def _validate_cli_conv_ids(items: list[str]) -> list[str]:
    out: list[str] = []
    for raw in items:
        clean = sanitize_inbound_id(raw, field="conversation_id")
        if not clean:
            raise KernelError(ERROR_INVALID_ARGS, "conversation_id must not be empty.")
        if clean not in out:
            out.append(clean)
    return out


def _parse_cli_conv_types(items: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in items or []:
        norm = normalize_conversation_type_token(raw)
        if not norm or norm == "*":
            raise KernelError(
                ERROR_INVALID_ARGS,
                f"Invalid --conversation-type {raw!r}: expected 'direct' (or 'single') or 'group'.",
            )
        if norm not in out:
            out.append(norm)
    return out


def _require_admin_actor(
    home: Path,
    args: argparse.Namespace,
    *,
    action: str,
    env: Mapping[str, str] | None,
) -> dict[str, Any]:
    from .rpc import _resolve_cli_actor

    actor = _resolve_cli_actor(home, args, action=action, env=env)
    if not actor.get("authenticated") or actor.get("actor_type") not in ("admin", "system"):
        raise KernelError(
            ERR_FORBIDDEN_ACTOR,
            f"Actor type {actor.get('actor_type')!r} is not allowed for channel administration.",
        )
    return actor


def _atomic_update_channel_with_meta(
    home: Path,
    *,
    channel_id: str,
    conv_id: str,
    label: str | None,
    notes: str | None,
    plugin_id: str,
    account_ref: str,
    disabled: bool,
) -> dict[str, Any]:
    """Atomically update an existing channel's `conversations` metadata (and optional fields) in one transaction."""
    from .store import get_channel

    ts = now_ms()
    conn = open_db(home)
    try:
        with tx(conn):
            row = conn.execute("SELECT * FROM mc_channels WHERE channel_id = ?", (channel_id,)).fetchone()
            if row is None:
                raise KernelError(ERR_CHANNEL_NOT_FOUND, f"Channel not registered: {channel_id!r}")
            merged = merge_channel_conversation_meta(
                jloads(row["config_json"], {}), conv_id, label=label, notes=notes,
            )
            eff_plugin = plugin_id or str(row["plugin_id"])
            eff_acc = str(row["account_ref"]) if (not plugin_id and account_ref == "default") else account_ref
            eff_enabled = 0 if disabled else int(row["enabled"])
            conn.execute(
                "UPDATE mc_channels SET plugin_id = ?, account_ref = ?, enabled = ?, config_json = ?, "
                "revision = revision + 1, updated_at_ms = ? WHERE channel_id = ?",
                (eff_plugin, eff_acc, eff_enabled, jdumps(merged), ts, channel_id),
            )
        ch = get_channel(conn, channel_id)
        assert ch is not None
        meta_entry = (merged.get("conversations") or {}).get(conv_id) or {}
        return {
            "ok": True,
            "channel": ch.to_dict(),
            "conversationMeta": {
                "channelId": channel_id,
                "conversationId": conv_id,
                "label": str(meta_entry.get("label") or ""),
                "notes": str(meta_entry.get("notes") or ""),
            },
        }
    finally:
        conn.close()


def handle_comm_cli_with_context(
    home: Path,
    args: argparse.Namespace,
    *,
    supervisor: Any = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Enrich `comm bind` / `comm register-channel` CLI shortcuts and delegate to `handle_comm_cli_command`."""
    from .rpc import handle_comm_cli_command
    from .store import get_channel

    act = str(getattr(args, "action", "") or "").strip()
    raw_conv_ids = getattr(args, "conversation_id", None)
    raw_conv_types = getattr(args, "conversation_type", None)
    label, notes = getattr(args, "label", None), getattr(args, "notes", None)
    has_meta = label is not None or notes is not None

    if label is not None and not isinstance(label, str):
        raise KernelError(ERROR_INVALID_ARGS, "--label must be a string.")
    if notes is not None and not isinstance(notes, str):
        raise KernelError(ERROR_INVALID_ARGS, "--notes must be a string.")

    conv_ids = _validate_cli_conv_ids(_dedupe_clean_list(raw_conv_ids)) if raw_conv_ids else []
    conv_types = _parse_cli_conv_types(raw_conv_types) if raw_conv_types else []

    if act == "bind":
        raw_match = getattr(args, "match_json", None)
        match_obj = dict(json.loads(raw_match) if (raw_match and str(raw_match).strip()) else {})
        if conv_ids:
            raw_prev_ids = match_obj.get("conversationIds")
            if raw_prev_ids is not None and not isinstance(raw_prev_ids, list):
                raise KernelError(ERROR_INVALID_ARGS, "match.conversationIds must be a list.")
            prev_ids = _validate_cli_conv_ids(_dedupe_clean_list(raw_prev_ids or []))
            match_obj["conversationIds"] = _dedupe_clean_list([*prev_ids, *conv_ids])
        if conv_types:
            raw_prev_types = match_obj.get("conversationTypes")
            if raw_prev_types is not None and not isinstance(raw_prev_types, list):
                raise KernelError(ERROR_INVALID_ARGS, "match.conversationTypes must be a list.")
            prev_types = _parse_cli_conv_types(raw_prev_types or [])
            match_obj["conversationTypes"] = _dedupe_clean_list([*prev_types, *conv_types])

        eff_conv_ids = match_obj.get("conversationIds") if isinstance(match_obj.get("conversationIds"), list) else []
        if has_meta:
            if len(eff_conv_ids) != 1:
                raise KernelError(ERROR_INVALID_ARGS, "--label/--notes on `comm bind` requires exactly one --conversation-id.")
            target_conv = sanitize_inbound_id(eff_conv_ids[0], field="conversation_id")
            if not target_conv:
                raise KernelError(ERROR_INVALID_ARGS, "conversation_id must not be empty.")
            sanitize_inbound_id(getattr(args, "channel_id", ""), field="channel_id")
        else:
            target_conv = ""

        if conv_ids or conv_types:
            args.match_json = json.dumps(match_obj, ensure_ascii=False)
        res = handle_comm_cli_command(home, args, supervisor=supervisor, env=env)
        if has_meta and target_conv:
            conn = open_db(home)
            try:
                meta_res = set_channel_conversation_meta(
                    conn, str(args.channel_id or "").strip(), target_conv, label=label, notes=notes,
                )
            finally:
                conn.close()
            return {**res, "conversationMeta": meta_res} if isinstance(res, dict) else res
        return res

    if act == "register-channel" and (conv_ids or has_meta):
        if len(conv_ids) != 1 or not has_meta:
            raise KernelError(
                ERROR_INVALID_ARGS,
                "`comm register-channel` conversation metadata requires one --conversation-id with --label and/or --notes.",
            )
        cid = sanitize_inbound_id(getattr(args, "channel_id", ""), field="channel_id")
        if not cid:
            raise KernelError(ERROR_INVALID_ARGS, "--channel-id is required.")
        target_conv = conv_ids[0]
        raw_cfg = getattr(args, "channel_config_json", None)
        plugin_id = str(getattr(args, "plugin_id", "") or "").strip()
        account_ref = str(getattr(args, "account_ref", "default") or "default").strip()
        disabled = bool(getattr(args, "disabled", False))

        if raw_cfg and str(raw_cfg).strip():
            base_cfg = dict(json.loads(raw_cfg))
            args.channel_config_json = json.dumps(
                merge_channel_conversation_meta(base_cfg, target_conv, label=label, notes=notes), ensure_ascii=False,
            )
            return handle_comm_cli_command(home, args, supervisor=supervisor, env=env)

        # Atomic in-tx update for existing channel when `--channel-config-json` is omitted (prevents TOCTOU RMW).
        conn = open_db(home)
        try:
            exists = get_channel(conn, cid) is not None
        finally:
            conn.close()
        if exists:
            _require_admin_actor(home, args, action="register-channel", env=env)
            return _atomic_update_channel_with_meta(
                home,
                channel_id=cid,
                conv_id=target_conv,
                label=label,
                notes=notes,
                plugin_id=plugin_id,
                account_ref=account_ref,
                disabled=disabled,
            )

        # New channel registration with initial conversation metadata
        args.channel_config_json = json.dumps(
            merge_channel_conversation_meta({}, target_conv, label=label, notes=notes), ensure_ascii=False,
        )
        return handle_comm_cli_command(home, args, supervisor=supervisor, env=env)

    return handle_comm_cli_command(home, args, supervisor=supervisor, env=env)


__all__ = ["handle_comm_cli_with_context"]
