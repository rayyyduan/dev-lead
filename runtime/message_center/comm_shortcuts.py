"""Ergonomic model-facing `comm` CLI shortcuts, persistent short-ID resolution, and Fail-Closed reply guardrails.

Shared entrypoint (`handle_comm_cli_entry`) used by both local CLI (`runtime/cli_handlers.py`)
and resident daemon UDS `_op_cli` (`runtime/service.py`) to guarantee 100% parity.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from core.errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError
from core.schema import open_db
from core.store import get_instance
from core.utils import now_ms

from ..cli_views import compact_comm_chats_result, compact_comm_history_result
from .channel_cli_helpers import _require_admin_actor, handle_comm_cli_with_context
from .channel_port import dispatch_channel_action
from .directory_store import (
    allocate_short_id, backfill_chats_from_channel_config, fetch_channel_messages,
    get_chat_record, list_chats, list_owners, remove_owner, resolve_short_id, upsert_owner,
)
from .models import (
    ACTIVE_INVOCATION_STATES, ERR_CHANNEL_NOT_FOUND, ERR_FORBIDDEN_ACTOR, ERR_SESSION_MISMATCH,
    ERR_UNAUTHORIZED, TERMINAL_DELIVERY_STATES, Envelope,
)
from .reply_tokens import find_active_invocation_by_reply_token
from .rpc import (
    MessageCenterSupervisor, _extract_env_session, _lookup_verified_session_binding,
    _resolve_cli_actor, _try_uds_comm_rpc, handle_comm_rpc,
)
from .short_ids import (
    allocate_short_seq, format_chat_short_id, infer_chat_is_group, is_chat_short_syntax,
    resolve_chat_short_ref, resolve_message_ref,
)
from .store import (
    find_active_invocation_for_delivery, find_reply_for_message, get_channel,
    get_delivery, get_invocation, get_message,
)

ERR_NO_PENDING_REPLY = "NO_PENDING_REPLY"
ERR_AMBIGUOUS_REPLY_TARGET = "AMBIGUOUS_REPLY_TARGET"

_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg"})


def _resolve_body_text(args: argparse.Namespace) -> str:
    raw_body, raw_text = getattr(args, "body", None), str(getattr(args, "text", "") or "")
    body_str = str(raw_body) if raw_body is not None else ""
    if body_str.strip() and raw_text.strip():
        raise KernelError(ERROR_INVALID_ARGS, "Provide message text via positional argument OR --text, not both.")
    return (body_str if raw_body is not None else raw_text).strip()


def _build_file_attachments(raw_files: list[str] | None) -> list[dict[str, Any]]:
    attachments: list[dict[str, Any]] = []
    for raw in raw_files or []:
        clean = str(raw or "").strip()
        if not clean:
            continue
        path = Path(clean).expanduser()
        if not path.is_file() or not os.access(path, os.R_OK):
            raise KernelError("FILE_NOT_FOUND", f"Attachment file does not exist or is not readable: {clean!r}")
        resolved = path.resolve()
        attachments.append({
            "type": "image" if resolved.suffix.lower() in _IMAGE_SUFFIXES else "file",
            "path": str(resolved), "name": resolved.name, "size": resolved.stat().st_size,
        })
    return attachments


def _resolve_request_ref(conn: sqlite3.Connection, raw_ref: str) -> str:
    return resolve_message_ref(conn, raw_ref)


def _candidate_chat_label(conn: sqlite3.Connection, env: Envelope) -> str:
    origin = env.origin if isinstance(env.origin, dict) else {}
    ch_id = str(origin.get("channelId") or "").strip()
    conv_id = str(origin.get("conversationId") or (env.reply_route or {}).get("conversationId") or "").strip()
    if ch_id and conv_id and (rec := get_chat_record(conn, ch_id, conv_id)) is not None:
        if (label := str(rec.get("manual_label") or rec.get("name") or "").strip()):
            return label
    for cand in (origin.get("conversationLabel"), conv_id, env.sender_endpoint):
        if (clean := str(cand or "").strip()):
            return clean
    return env.correlation_id


def _find_pending_reply_envelopes(conn: sqlite3.Connection, *, session_id: str, lead_name: str) -> list[Envelope]:
    """Return all unreplied `reply_expected` non-terminal inbound envelopes for this session/lead."""
    seen_msg_ids: set[str] = set()
    candidates: list[Envelope] = []
    active_rows = conn.execute(
        "SELECT delivery_id FROM mc_invocations WHERE session_id = ? AND state IN ('allocated', 'submitted', 'running', 'unknown') ORDER BY started_at_ms ASC",
        (session_id,),
    ).fetchall()
    delivery_ids = [str(r["delivery_id"]) for r in active_rows]
    if lead_name:
        del_rows = conn.execute(
            "SELECT delivery_id FROM mc_deliveries WHERE target_endpoint = ? AND state IN ('queued', 'claimed', 'submitted', 'accepted', 'retry_wait', 'unknown') ORDER BY created_at_ms ASC LIMIT 100",
            (f"lead:{lead_name}",),
        ).fetchall()
        for row in del_rows:
            did = str(row["delivery_id"])
            if did not in delivery_ids:
                active_inv = find_active_invocation_for_delivery(conn, did)
                if active_inv is None or active_inv.session_id == session_id:
                    delivery_ids.append(did)
    for did in delivery_ids:
        dlv = get_delivery(conn, did)
        if dlv is None or dlv.state in TERMINAL_DELIVERY_STATES or dlv.message_id in seen_msg_ids:
            continue
        env = get_message(conn, dlv.message_id)
        if env is None or env.reply_policy != "reply_expected" or find_reply_for_message(conn, env.message_id) is not None:
            continue
        seen_msg_ids.add(env.message_id)
        candidates.append(env)
    return candidates


def _resolve_unique_pending_reply(conn: sqlite3.Connection, *, session_id: str, lead_name: str) -> str:
    """Resolve omitted `--req` ONLY when current session uniquely owns 1 pending reply; Fail-Closed on 0 or >=2."""
    candidates = _find_pending_reply_envelopes(conn, session_id=session_id, lead_name=lead_name)
    if not candidates:
        raise KernelError(ERR_NO_PENDING_REPLY, f"No pending reply target bound to current session {session_id!r}.", details={"sessionId": session_id, "leadName": lead_name})
    if len(candidates) > 1:
        ts, cand_docs, summary_parts = now_ms(), [], []
        for env in candidates:
            r_sid, chat_lbl = allocate_short_id(conn, "req", "", env.correlation_id, now_ms_val=ts), _candidate_chat_label(conn, env)
            origin = env.origin if isinstance(env.origin, dict) else {}
            cand_docs.append({"req": r_sid, "requestId": env.correlation_id, "chat": chat_lbl, "channelId": str(origin.get("channelId") or "").strip(), "chatId": str(origin.get("conversationId") or "").strip()})
            summary_parts.append(f"[{r_sid}] {chat_lbl}")
        raise KernelError(ERR_AMBIGUOUS_REPLY_TARGET, f"Multiple pending replies ({len(candidates)}); specify --req explicitly: {' / '.join(summary_parts)}", details={"candidates": cand_docs})
    return candidates[0].correlation_id


def _verify_active_invocation_binding(conn: sqlite3.Connection, *, session_id: str, invocation_id: str, target_request_id: str = "") -> tuple[str, str, str]:
    """Fail-Closed verification that `(session_id, invocation_id)` owns an active non-terminal invocation."""
    if not session_id or not invocation_id:
        raise KernelError(ERR_UNAUTHORIZED, "Both session_id and invocation_id are required for invocation auth (Fail-Closed).")
    inv = get_invocation(conn, invocation_id)
    if inv is None or inv.session_id != session_id or inv.state not in ACTIVE_INVOCATION_STATES:
        raise KernelError(ERR_UNAUTHORIZED, f"Invocation {invocation_id!r} is missing, terminal, or does not match session {session_id!r} (Fail-Closed).")
    sb_row = conn.execute(
        "SELECT binding_kind, grant_expires_at_ms FROM session_bindings WHERE session_id = ? AND harness = ? LIMIT 1",
        (session_id, inv.harness),
    ).fetchone() or conn.execute(
        "SELECT binding_kind, grant_expires_at_ms FROM session_bindings WHERE session_id = ? LIMIT 1",
        (session_id,),
    ).fetchone()
    if sb_row is not None and str(sb_row["binding_kind"] or "owner") == "worker":
        exp = sb_row["grant_expires_at_ms"]
        if exp is not None and int(exp) <= now_ms():
            raise KernelError(ERR_UNAUTHORIZED, f"Worker session grant expired for session {session_id!r} (Fail-Closed).")
    dlv = get_delivery(conn, inv.delivery_id)
    if dlv is None or dlv.state in TERMINAL_DELIVERY_STATES:
        raise KernelError(ERR_UNAUTHORIZED, f"Delivery for invocation {invocation_id!r} is already terminal (Fail-Closed).")
    env = get_message(conn, dlv.message_id)
    if env is None or find_reply_for_message(conn, env.message_id) is not None:
        raise KernelError(ERR_UNAUTHORIZED, f"Request for invocation {invocation_id!r} is missing or already replied (Fail-Closed).")
    if target_request_id and env.correlation_id != target_request_id:
        raise KernelError(ERR_UNAUTHORIZED, f"Invocation {invocation_id!r} belongs to {env.correlation_id!r}, not {target_request_id!r} (Fail-Closed).")
    return inv.lead_name, inv.harness, env.correlation_id


def _dispatch_rpc_request(home: Path, args: argparse.Namespace, rpc_req: dict[str, Any], *, supervisor: MessageCenterSupervisor | None = None) -> dict[str, Any]:
    if supervisor is not None:
        resp = handle_comm_rpc(supervisor, rpc_req)
        if not resp.get("ok"):
            raise KernelError(str(resp.get("errorCode") or "INTERNAL_ERROR"), str(resp.get("error") or "RPC failed"))
        return resp["result"]
    if (uds_res := _try_uds_comm_rpc(home, rpc_req, socket_path=getattr(args, "socket", None))) is not None:
        return uds_res
    local_sup = MessageCenterSupervisor(home, enable_transports=False, enable_http_bridge=False, dispatch_on_write=True)
    resp = handle_comm_rpc(local_sup, rpc_req)
    if not resp.get("ok"):
        raise KernelError(str(resp.get("errorCode") or "INTERNAL_ERROR"), str(resp.get("error") or "RPC failed"))
    return resp["result"]


def _handle_comm_reply(home: Path, args: argparse.Namespace, *, supervisor: MessageCenterSupervisor | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    src_env = os.environ if env is None else env
    eff_text, attachments = _resolve_body_text(args), _build_file_attachments(getattr(args, "file", None))
    if not eff_text and not attachments:
        raise KernelError(ERROR_INVALID_ARGS, "comm reply requires non-empty text or --file.")
    raw_msg_id = str(getattr(args, "message_id", "") or "").strip()
    raw_req, raw_request_id = str(getattr(args, "req", "") or "").strip(), str(getattr(args, "request_id", "") or "").strip()
    distinct_refs = [x for x in (raw_msg_id, raw_req, raw_request_id) if x]
    if len(set(distinct_refs)) > 1:
        raise KernelError(ERROR_INVALID_ARGS, "Cannot pass conflicting --message-id / --req / --request-id.")
    target_ref = distinct_refs[0] if distinct_refs else ""

    env_sid, env_harness = _extract_env_session(src_env)
    arg_sid, arg_harness = str(getattr(args, "session_id", "") or "").strip(), str(getattr(args, "harness", "") or "").strip()
    env_inv_id, arg_inv_id = str(src_env.get("DEV_LEAD_INVOCATION_ID") or "").strip(), str(getattr(args, "invocation_id", "") or "").strip()
    arg_from, reply_token = str(getattr(args, "from_lead", "") or "").strip(), str(getattr(args, "reply_token", "") or "").strip()
    if env_sid and arg_sid and arg_sid != env_sid:
        raise KernelError(ERR_SESSION_MISMATCH, f"Cannot override active host session {env_sid!r} with --session-id {arg_sid!r}.")
    if env_inv_id and arg_inv_id and arg_inv_id != env_inv_id:
        raise KernelError(ERR_UNAUTHORIZED, f"Cannot override active invocation {env_inv_id!r} with --invocation-id {arg_inv_id!r}.")
    eff_sid, eff_harness, eff_inv_id = env_sid or arg_sid, env_harness or arg_harness, env_inv_id or arg_inv_id

    conn = open_db(home)
    try:
        resolved_req_id = _resolve_request_ref(conn, target_ref) if target_ref else ""
        if reply_token:
            if not resolved_req_id:
                matched_pairs = find_active_invocation_by_reply_token(conn, reply_token)
                matched = list(dict.fromkeys(corr for _, corr in matched_pairs))
                if len(matched) != 1:
                    raise KernelError(ERR_UNAUTHORIZED, "Invalid or expired reply_token (Fail-Closed).")
                resolved_req_id = matched[0]
            actor = _resolve_cli_actor(home, args, action="reply", env=src_env)
        elif eff_inv_id:
            if not eff_sid:
                raise KernelError(ERR_UNAUTHORIZED, "comm reply requires DEV_LEAD_SESSION_ID with DEV_LEAD_INVOCATION_ID (Fail-Closed).")
            inv_lead, inv_harness, resolved_req_id = _verify_active_invocation_binding(conn, session_id=eff_sid, invocation_id=eff_inv_id, target_request_id=resolved_req_id)
            if arg_from and arg_from != inv_lead:
                raise KernelError(ERR_FORBIDDEN_ACTOR, f"Cannot impersonate --from {arg_from!r}: invocation is bound to {inv_lead!r}.")
            actor = {"actor_type": "lead_session", "authenticated": True, "lead_name": inv_lead, "harness": eff_harness or inv_harness, "session_id": eff_sid, "invocation_id": eff_inv_id}
        elif eff_sid:
            bound_lead, bound_h = _lookup_verified_session_binding(conn, home, eff_sid, harness=eff_harness)
            if arg_from and arg_from != bound_lead:
                raise KernelError(ERR_FORBIDDEN_ACTOR, f"Cannot impersonate --from {arg_from!r}: session {eff_sid!r} is bound to {bound_lead!r}.")
            if not resolved_req_id:
                resolved_req_id = _resolve_unique_pending_reply(conn, session_id=eff_sid, lead_name=bound_lead)
            actor = {"actor_type": "lead_session", "authenticated": True, "lead_name": bound_lead, "harness": eff_harness or bound_h, "session_id": eff_sid, "invocation_id": ""}
        else:
            raise KernelError(ERR_UNAUTHORIZED, "comm reply requires a verified session_id/invocation_id or valid --reply-token (Fail-Closed).")
    finally:
        conn.close()

    rpc_req: dict[str, Any] = {
        "op": "comm_reply", "actor": actor, "request_id": resolved_req_id, "text": eff_text,
        "kind": str(getattr(args, "kind", "") or "chat.reply").strip() or "chat.reply",
        "reply_token": reply_token, "invocation_id": eff_inv_id,
        "idempotency_key": str(getattr(args, "idempotency_key", "") or "").strip(),
    }
    if attachments:
        rpc_req["attachments"] = attachments
    return _dispatch_rpc_request(home, args, rpc_req, supervisor=supervisor)


def _send_to_channel_chat(
    conn: sqlite3.Connection, home: Path, args: argparse.Namespace, *,
    ch_id: str, chat_id: str, seq: int | None, eff_text: str, attachments: list[dict[str, Any]],
    supervisor: MessageCenterSupervisor | None, src_env: Mapping[str, str],
) -> dict[str, Any]:
    if not eff_text and not attachments:
        raise KernelError(ERROR_INVALID_ARGS, "comm send requires non-empty text or --file.")
    _resolve_cli_actor(home, args, action="send", env=src_env)
    channel = get_channel(conn, ch_id)
    if channel is None or not channel.enabled:
        raise KernelError(ERR_CHANNEL_NOT_FOUND, f"Channel {ch_id!r} is missing or disabled.")
    eff_seq = seq if seq is not None else allocate_short_seq(conn, "chat", channel.channel_id, chat_id)
    dlv = supervisor.channel_deliverer if supervisor is not None else None
    port_h = dlv.get_port_handler(channel) if (dlv is not None and hasattr(dlv, "get_port_handler")) else None
    out = dispatch_channel_action(
        conn, home, channel, "channel.send",
        {"channelId": channel.channel_id, "accountRef": channel.account_ref, "chat_id": chat_id, "chatId": chat_id, "destination": {"chatId": chat_id, "conversationId": chat_id}, "content": {"type": "markdown", "text": eff_text, "attachments": attachments}},
        action_handler=port_h, allow_builtin_fallback=True,
    )
    if not isinstance(out, dict) or out.get("ok") is False:
        raise KernelError(str((out or {}).get("errorCode") or "CHANNEL_ERROR"), str((out or {}).get("error") or "channel.send failed"))
    res = out.get("result") if isinstance(out.get("result"), dict) else out
    out_id = str(res.get("outbound_message_id") or res.get("outboundMessageId") or res.get("providerMessageId") or res.get("messageId") or "").strip()
    is_grp = infer_chat_is_group(conn, channel.channel_id, chat_id)
    fmt_cid = format_chat_short_id(eff_seq, is_group=is_grp)
    return {
        "ok": True, "mode": "channel_send", "channelId": channel.channel_id, "chatId": chat_id,
        "chat_id": fmt_cid, "chatShortId": f"c{eff_seq}", "outboundMessageId": out_id, "result": res,
    }


def _parse_lead_target(raw: str) -> str | None:
    clean = str(raw or "").strip()
    if not clean.lower().startswith("lead_"):
        return None
    lead_name = clean[5:].strip()
    if not lead_name:
        raise KernelError(ERROR_INVALID_ARGS, "Invalid lead target 'lead_': target lead name must not be empty.")
    return lead_name


def _send_to_internal_lead(
    home: Path, args: argparse.Namespace, *,
    lead_name: str, eff_text: str, raw_files: list[str], raw_ch: str,
    supervisor: MessageCenterSupervisor | None, env: Mapping[str, str] | None,
) -> dict[str, Any]:
    if raw_ch:
        raise KernelError(ERROR_INVALID_ARGS, f"--channel-id {raw_ch!r} conflicts with internal lead target 'lead_{lead_name}'.")
    if raw_files:
        raise KernelError(ERROR_INVALID_ARGS, "comm send --file is only supported when targeting an external channel chat (e.g. --chat-id group_1), not internal lead targets.")
    args.to_lead = lead_name
    args.text = eff_text
    return handle_comm_cli_with_context(home, args, supervisor=supervisor, env=env)


def _handle_comm_send(home: Path, args: argparse.Namespace, *, supervisor: MessageCenterSupervisor | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    src_env = os.environ if env is None else env
    eff_text = _resolve_body_text(args)
    raw_files = [str(f or "").strip() for f in (getattr(args, "file", None) or []) if str(f or "").strip()]
    raw_chat_id = str(getattr(args, "chat_id", "") or "").strip()
    raw_lead = str(getattr(args, "lead", "") or "").strip()
    raw_to = str(getattr(args, "to_lead", "") or "").strip()
    raw_ch = str(getattr(args, "channel_id", "") or "").strip()

    if raw_chat_id and raw_lead:
        raise KernelError(ERROR_INVALID_ARGS, "Cannot pass both --chat-id and --lead to `comm send`.")
    if raw_chat_id and raw_to and raw_chat_id != raw_to:
        raise KernelError(ERROR_INVALID_ARGS, "Cannot pass conflicting --chat-id and --to.")
    if raw_lead and raw_to and raw_lead != raw_to:
        raise KernelError(ERROR_INVALID_ARGS, "Cannot pass conflicting --lead and --to.")

    if raw_lead:
        return _send_to_internal_lead(home, args, lead_name=raw_lead, eff_text=eff_text, raw_files=raw_files, raw_ch=raw_ch, supervisor=supervisor, env=env)

    target = raw_chat_id or raw_to
    if not target:
        raise KernelError(ERROR_INVALID_ARGS, "comm send requires --chat-id <group_N|dm_N|lead_<name>|cN> (or legacy --lead / --to).")
    if raw_chat_id and (lead_name := _parse_lead_target(raw_chat_id)) is not None:
        return _send_to_internal_lead(home, args, lead_name=lead_name, eff_text=eff_text, raw_files=raw_files, raw_ch=raw_ch, supervisor=supervisor, env=env)

    conn = open_db(home)
    try:
        resolved_chat = resolve_chat_short_ref(conn, target)
        if resolved_chat is not None:
            ch_id, chat_id, seq = resolved_chat
            if raw_ch and raw_ch != ch_id:
                raise KernelError(ERROR_INVALID_ARGS, f"--channel-id {raw_ch!r} conflicts with {target!r} channel {ch_id!r}.")
            return _send_to_channel_chat(
                conn, home, args, ch_id=ch_id, chat_id=chat_id, seq=seq,
                eff_text=eff_text, attachments=_build_file_attachments(raw_files), supervisor=supervisor, src_env=src_env,
            )
        if raw_chat_id:
            if is_chat_short_syntax(raw_chat_id):
                raise KernelError(ERROR_NOT_FOUND, f"Unknown chat short ID: {raw_chat_id!r}")
            eff_ch = raw_ch
            if not eff_ch:
                rows = conn.execute("SELECT DISTINCT channel_id FROM mc_chats WHERE chat_id = ?", (raw_chat_id,)).fetchall()
                if len(rows) != 1:
                    raise KernelError(ERROR_INVALID_ARGS, "--channel-id is required when raw --chat-id is not uniquely cached.")
                eff_ch = str(rows[0]["channel_id"])
            return _send_to_channel_chat(
                conn, home, args, ch_id=eff_ch, chat_id=raw_chat_id, seq=None,
                eff_text=eff_text, attachments=_build_file_attachments(raw_files), supervisor=supervisor, src_env=src_env,
            )
        if is_chat_short_syntax(target) and get_instance(conn, target) is None:
            raise KernelError(ERROR_NOT_FOUND, f"Unknown chat short ID: {target!r}")
        lead_target = target if get_instance(conn, target) is not None else (_parse_lead_target(target) or target)
    finally:
        conn.close()
    return _send_to_internal_lead(home, args, lead_name=lead_target, eff_text=eff_text, raw_files=raw_files, raw_ch=raw_ch, supervisor=supervisor, env=env)


def _handle_comm_chats(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    ch_id = str(getattr(args, "channel_id", "") or "").strip() or None
    raw_limit = getattr(args, "limit", None)
    limit = 200 if raw_limit is None else int(raw_limit)
    conn = open_db(home)
    try:
        backfill_chats_from_channel_config(conn)
        rows, ts = list_chats(conn, channel_id=ch_id, limit=limit), now_ms()
        items = []
        for row in rows:
            seq = allocate_short_seq(conn, "chat", row["channel_id"], row["chat_id"], now_ms_val=ts)
            sid = f"c{seq}"
            is_grp = infer_chat_is_group(conn, row["channel_id"], row["chat_id"], chat_record=row)
            fmt_cid = format_chat_short_id(seq, is_group=is_grp)
            items.append({
                "chat_id": fmt_cid, "shortId": sid, "displayId": f"[{sid}]",
                "channelId": row["channel_id"], "chatId": row["chat_id"],
                "name": row["name"], "manualLabel": row["manual_label"], "manualNotes": row["manual_notes"],
                "memberCount": row["member_count"], "fetchedAtMs": row["fetched_at_ms"], "updatedAtMs": row["updated_at_ms"],
            })
        res = {"ok": True, "count": len(items), "chats": items}
        return res if getattr(args, "full", False) else compact_comm_chats_result(res)
    finally:
        conn.close()


def _handle_comm_history(home: Path, args: argparse.Namespace, *, supervisor: MessageCenterSupervisor | None = None) -> dict[str, Any]:
    arg_chat_id = str(getattr(args, "chat_id", "") or "").strip()
    arg_chat = str(getattr(args, "chat", "") or "").strip()
    if arg_chat_id and arg_chat and arg_chat_id != arg_chat:
        raise KernelError(ERROR_INVALID_ARGS, "Cannot pass conflicting --chat-id and --chat.")
    raw_chat = arg_chat_id or arg_chat or str(getattr(args, "body", "") or "").strip()
    raw_ch = str(getattr(args, "channel_id", "") or "").strip()
    cursor = str(getattr(args, "cursor", "") or "").strip() or None
    raw_limit = getattr(args, "limit", None)
    limit = 20 if raw_limit is None else int(raw_limit)
    if not raw_chat:
        raise KernelError(ERROR_INVALID_ARGS, "comm history requires --chat-id <group_N|dm_N|cN|chat_id>.")
    if raw_chat.lower().startswith("lead_"):
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"comm history does not support internal lead chat_id {raw_chat!r}; only external channel chats (group_N/dm_N) are supported.",
        )
    conn = open_db(home)
    try:
        resolved_chat = resolve_chat_short_ref(conn, raw_chat)
        if resolved_chat is not None:
            r_ch, r_chat, _seq = resolved_chat
            if raw_ch and raw_ch != r_ch:
                raise KernelError(ERROR_INVALID_ARGS, f"--channel-id {raw_ch!r} conflicts with {raw_chat!r} channel {r_ch!r}.")
            eff_ch, eff_chat = r_ch, r_chat
        elif (legacy := resolve_short_id(conn, raw_chat)) is not None:
            raise KernelError(ERROR_INVALID_ARGS, f"Short ID {raw_chat!r} refers to {legacy[0]!r}, not a chat.")
        elif is_chat_short_syntax(raw_chat):
            raise KernelError(ERROR_NOT_FOUND, f"Unknown chat short ID: {raw_chat!r}")
        else:
            eff_chat, eff_ch = raw_chat, raw_ch
            if not eff_ch:
                rows = conn.execute("SELECT DISTINCT channel_id FROM mc_chats WHERE chat_id = ?", (eff_chat,)).fetchall()
                if len(rows) != 1:
                    raise KernelError(ERROR_INVALID_ARGS, "--channel-id is required when chat_id is not uniquely cached.")
                eff_ch = str(rows[0]["channel_id"])

        channel = get_channel(conn, eff_ch)
        if channel is None or not channel.enabled:
            raise KernelError(ERR_CHANNEL_NOT_FOUND, f"Channel {eff_ch!r} is missing or disabled.")
        dlv = supervisor.channel_deliverer if supervisor is not None else None
        res = fetch_channel_messages(conn, supervisor or home, channel.channel_id, channel.plugin_id, eff_chat, cursor=cursor, limit=limit, home=home, deliverer=dlv)
        if not res.get("ok"):
            raise KernelError(str(res.get("errorCode") or "CHANNEL_ERROR"), str(res.get("error") or "Failed to fetch channel history"))
        seq = allocate_short_seq(conn, "chat", channel.channel_id, eff_chat)
        is_grp = infer_chat_is_group(conn, channel.channel_id, eff_chat)
        fmt_cid = format_chat_short_id(seq, is_group=is_grp)
        out = {
            "ok": True, "channelId": channel.channel_id, "chatId": eff_chat,
            "chat_id": fmt_cid, "chatShortId": f"c{seq}",
            "messages": res["messages"], "next_cursor": res["next_cursor"], "nextCursor": res["next_cursor"],
            "is_end": res["is_end"], "isEnd": res["is_end"], "count": len(res["messages"]),
        }
        return out if getattr(args, "full", False) else compact_comm_history_result(out)
    finally:
        conn.close()


def _handle_comm_owners(home: Path, args: argparse.Namespace, *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    channel_id = str(getattr(args, "channel_id", "") or "").strip()
    add_id, remove_id = str(getattr(args, "add", "") or "").strip(), str(getattr(args, "remove", "") or "").strip()
    if add_id and remove_id:
        raise KernelError(ERROR_INVALID_ARGS, "--add and --remove are mutually exclusive.")
    conn = open_db(home)
    try:
        if add_id:
            if not channel_id:
                raise KernelError(ERROR_INVALID_ARGS, "comm owners --add requires --channel-id.")
            _require_admin_actor(home, args, action="register-channel", env=env)
            rec = upsert_owner(conn, channel_id, add_id, display_name=str(getattr(args, "display_name", "") or "").strip(), note=str(getattr(args, "note", "") or "").strip())
            return {"ok": True, "action": "add", "owner": rec}
        if remove_id:
            if not channel_id:
                raise KernelError(ERROR_INVALID_ARGS, "comm owners --remove requires --channel-id.")
            _require_admin_actor(home, args, action="register-channel", env=env)
            return {"ok": True, "action": "remove", "channelId": channel_id, "senderId": remove_id, "removed": remove_owner(conn, channel_id, remove_id)}
        rows = list_owners(conn, channel_id=channel_id or None)
        return {"ok": True, "action": "list", "channelId": channel_id or None, "count": len(rows), "owners": rows}
    finally:
        conn.close()


def handle_comm_cli_entry(home: Path, args: argparse.Namespace, *, supervisor: MessageCenterSupervisor | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Unified `comm` CLI entrypoint shared by local CLI (`cli_handlers.py`) and UDS `_op_cli` (`service.py`)."""
    act = str(getattr(args, "action", "") or "").strip()
    if act == "chats":
        return _handle_comm_chats(home, args)
    if act == "history":
        return _handle_comm_history(home, args, supervisor=supervisor)
    if act == "owners":
        return _handle_comm_owners(home, args, env=env)
    if act == "reply":
        return _handle_comm_reply(home, args, supervisor=supervisor, env=env)
    if act == "send":
        return _handle_comm_send(home, args, supervisor=supervisor, env=env)
    return handle_comm_cli_with_context(home, args, supervisor=supervisor, env=env)


__all__ = ["ERR_AMBIGUOUS_REPLY_TARGET", "ERR_NO_PENDING_REPLY", "handle_comm_cli_entry"]
