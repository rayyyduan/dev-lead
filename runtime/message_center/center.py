"""MessageCenter application service: ingest, send, reply, complete, status, bindings, and strong actor verification.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import hmac
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterator

from core.errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError
from runtime.drivers.base import RuntimeRegistration, SubmissionReceipt
from runtime.drivers.manager import RuntimeManager
from core.schema import open_db, tx
from core.store import get_instance
from core.store_comms import append_event, get_session_binding
from core.utils import DEFAULT_HARNESS, normalize_harness, now_ms, resolve_home

from .channel_port import enrich_reply_outbound_route
from .decision_cards import handle_inbound_decision_card
from .dispatcher import ChannelDeliverer, MessageDispatcher, PluginChannelDeliverer
from .inbound_context import build_inbound_envelope_docs, is_passive_inbound, prepare_inbound_event
from .inbound_v1 import CHANNEL_PORT_V1_SCHEMA
from .owner_resolver import resolve_channel_owner
from .reply_tokens import is_valid_reply_token_format, verify_reply_token_in_tx
from .short_ids import resolve_message_ref
from .models import (
    DEFAULT_CHAT_TTL_MS, DEFAULT_CONSULT_TTL_MS, DEFAULT_NO_REPLY_KINDS,
    ERR_BINDING_REVOKED, ERR_CHANNEL_NOT_FOUND, ERR_CYCLE_DETECTED, ERR_DUPLICATE_TERMINAL,
    ERR_FORBIDDEN_ACTOR, ERR_SESSION_MISMATCH, ERR_UNAUTHORIZED,
    VALID_MESSAGE_KINDS, ActorContext, Binding, Channel, CompletionReceipt, Delivery,
    Endpoint, Envelope, InboundEvent, IngestReceipt, Invocation, InvocationResult,
    MessageStatus, ReplyRequest, SendReceipt, SendRequest, compute_payload_hash,
    hash_reply_token,
)
from .routing import (
    BindingRouter, build_inbound_idempotency_key, check_echo_loop, enforce_causal_budget,
    enforce_inter_lead_policy, enforce_reply_allowed, load_comm_policy,
)
from .store import (
    create_delivery, delete_binding, find_active_invocation_for_delivery,
    find_active_invocation_for_session, find_message_by_correlation, find_message_by_idempotency,
    find_or_create_thread, find_reply_for_message, get_binding, get_channel, get_delivery,
    get_invocation, get_message, insert_message_idempotent, list_bindings as store_list_bindings,
    list_deliveries, list_invocations, mark_runtime_state, revoke_worker_session,
    transition_delivery, update_invocation_state, upsert_binding, upsert_channel,
    upsert_runtime_record,
)


class MessageCenter:
    """Unified local-first Message Center coordinating channels, M:N bindings, leads, and runtimes."""

    def __init__(
        self, home: str | Path, *, conn_factory: Callable[[], sqlite3.Connection] | None = None,
        runtime_manager: RuntimeManager | None = None, channel_deliverer: ChannelDeliverer | None = None,
        policy_override: dict[str, Any] | None = None, dispatch_on_write: bool = True,
    ) -> None:
        self.home = resolve_home(home)
        self._conn_factory = conn_factory or (lambda: open_db(self.home))
        self.runtime_manager = runtime_manager or RuntimeManager()
        self.channel_deliverer = channel_deliverer or PluginChannelDeliverer()
        self.policy_override = policy_override
        self.dispatch_on_write = bool(dispatch_on_write)
        self.router = BindingRouter()
        self.dispatcher = MessageDispatcher(
            self.home, runtime_manager=self.runtime_manager, channel_deliverer=self.channel_deliverer,
            policy_override=policy_override, on_structured_completion=self._handle_structured_completion,
        )
        self.runtime_manager.registry.add_listener(self._on_runtime_registry_event)

    @contextmanager
    def _connection(self, conn: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
        if conn is not None:
            yield conn
            return
        opened = self._conn_factory()
        try:
            yield opened
        finally:
            opened.close()

    def _on_runtime_registry_event(self, event_name: str, reg: RuntimeRegistration) -> None:
        try:
            with self._connection() as conn:
                if event_name in ("registered", "sessions_updated"):
                    upsert_runtime_record(
                        conn, runtime_id=reg.runtime_id, harness=reg.harness, boot_id=reg.boot_id,
                        window_id=reg.window_id, pid=reg.pid, runtime_epoch=reg.runtime_epoch,
                        project_ids=reg.project_ids, capabilities=reg.capabilities.raw_capabilities,
                        sessions=[s.to_dict() for s in reg.sessions.values()], max_concurrency=reg.max_concurrency,
                        state="online", last_heartbeat_ms=reg.last_heartbeat_ms, lease_expires_at_ms=reg.lease_expires_at_ms,
                    )
                    self.dispatcher.notify()
                elif event_name == "unregistered":
                    mark_runtime_state(conn, reg.runtime_id, "offline")
                elif event_name == "expired":
                    mark_runtime_state(conn, reg.runtime_id, "expired")
        except Exception:
            pass

    def _require_authenticated(self, actor: ActorContext | None, allowed_types: tuple[str, ...] | None = None) -> ActorContext:
        if actor is None or not actor.authenticated:
            raise KernelError(ERR_UNAUTHORIZED, "Unauthenticated actor context rejected (Fail-Closed).")
        if allowed_types is not None and actor.actor_type not in allowed_types:
            raise KernelError(
                ERR_FORBIDDEN_ACTOR, f"Actor type {actor.actor_type!r} is not allowed for this operation.",
                details={"actorType": actor.actor_type, "allowed": list(allowed_types)},
            )
        return actor

    def _verify_lead_session_identity(self, conn: sqlite3.Connection, actor: ActorContext, *, require_session: bool = False) -> str:
        lead_name = str(actor.lead_name or "").strip()
        if not lead_name:
            raise KernelError(ERR_UNAUTHORIZED, "Authenticated lead_session actor is missing lead_name.")
        inst = get_instance(conn, lead_name)
        if inst is None:
            raise KernelError(ERR_FORBIDDEN_ACTOR, f"Lead instance does not exist: {lead_name!r}")
        sid = str(actor.session_id or "").strip()
        if require_session and not sid:
            raise KernelError(ERR_SESSION_MISMATCH, "Trusted session_id is required to verify reply attribution (Fail-Closed).")
        if sid:
            norm_h = normalize_harness(actor.harness or inst.get("owner_harness") or DEFAULT_HARNESS)
            sb = get_session_binding(conn, sid, harness=norm_h, home=self.home)
            owner_match = str(inst.get("owner_session") or "").strip() == sid
            binding_match = sb is not None and str(sb.get("lead_name") or "").strip() == lead_name
            inv_match = False
            if actor.invocation_id:
                inv = get_invocation(conn, actor.invocation_id)
                inv_match = (
                    inv is not None and inv.lead_name == lead_name and inv.session_id == sid
                    and inv.state in ("allocated", "submitted", "running", "unknown")
                )
            if not (owner_match or binding_match or inv_match):
                raise KernelError(
                    ERR_SESSION_MISMATCH,
                    f"Session {sid!r} is not bound to lead {lead_name!r} (forged or cross-session call rejected).",
                    details={"leadName": lead_name, "sessionId": sid},
                )
        return lead_name

    # --- Channel & Binding Administration ---
    def register_channel(
        self, actor: ActorContext, *, channel_id: str, plugin_id: str, account_ref: str,
        config: dict[str, Any] | None = None, enabled: bool = True, conn: sqlite3.Connection | None = None,
    ) -> Channel:
        self._require_authenticated(actor, ("admin", "system"))
        with self._connection(conn) as db:
            return upsert_channel(db, channel_id=channel_id, plugin_id=plugin_id, account_ref=account_ref, config=config, enabled=enabled)

    def bind_channel(
        self, actor: ActorContext, *, channel_id: str, lead_name: str, binding_id: str | None = None,
        direction: str = "both", priority: int = 100, match: dict[str, Any] | None = None,
        policy: dict[str, Any] | None = None, enabled: bool = True, conn: sqlite3.Connection | None = None,
    ) -> Binding:
        self._require_authenticated(actor, ("admin", "system"))
        with self._connection(conn) as db:
            if get_channel(db, channel_id) is None:
                raise KernelError(ERR_CHANNEL_NOT_FOUND, f"Channel not registered: {channel_id!r}")
            if get_instance(db, lead_name) is None:
                raise KernelError(ERROR_NOT_FOUND, f"Lead instance not found: {lead_name!r}")
            return upsert_binding(
                db, binding_id=binding_id, channel_id=channel_id, lead_name=lead_name,
                direction=direction, priority=priority, match=match, policy=policy, enabled=enabled,
            )

    def unbind_channel(self, actor: ActorContext, binding_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
        self._require_authenticated(actor, ("admin", "system"))
        with self._connection(conn) as db:
            return delete_binding(db, binding_id)

    def list_bindings(
        self, *, channel_id: str | None = None, lead_name: str | None = None,
        enabled_only: bool = True, conn: sqlite3.Connection | None = None,
    ) -> list[Binding]:
        with self._connection(conn) as db:
            return store_list_bindings(db, channel_id=channel_id, lead_name=lead_name, enabled_only=enabled_only)

    # --- Core Operations ---
    def ingest(
        self, actor: ActorContext, event: InboundEvent, *, conn: sqlite3.Connection | None = None, now_ms_val: int | None = None,
    ) -> IngestReceipt:
        self._require_authenticated(actor, ("channel_gateway", "admin", "system"))
        if actor.actor_type == "channel_gateway" and actor.channel_id != event.channel_id:
            raise KernelError(ERR_FORBIDDEN_ACTOR, f"Channel gateway {actor.channel_id!r} cannot ingest for {event.channel_id!r}.")
        norm_event, chat_type = prepare_inbound_event(event)
        is_v1 = (event.schemaVersion == CHANNEL_PORT_V1_SCHEMA) or (norm_event.schemaVersion == CHANNEL_PORT_V1_SCHEMA)
        sender_id = norm_event.sender_id
        conv_id = norm_event.conversation_id
        ext_thread_id = norm_event.external_thread_id

        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        with self._connection(conn) as db:
            channel = get_channel(db, norm_event.channel_id)
            if channel is None or not channel.enabled:
                raise KernelError(ERR_CHANNEL_NOT_FOUND, f"Channel {norm_event.channel_id!r} is missing or disabled.")
            is_owner = resolve_channel_owner(
                db, self.home, channel, sender_id,
                deliverer=self.channel_deliverer, now_ms_val=ts,
            )
            norm_event, card_receipt = handle_inbound_decision_card(db, self.home, channel=channel, event=norm_event, is_owner=is_owner, deliverer=self.channel_deliverer, now_ms_val=ts)
            if card_receipt is not None:
                return card_receipt
            with tx(db):
                channel = get_channel(db, norm_event.channel_id)
                if channel is None or not channel.enabled:
                    raise KernelError(ERR_CHANNEL_NOT_FOUND, f"Channel {norm_event.channel_id!r} is missing or disabled.")
                norm_meta = dict(norm_event.metadata)
                norm_meta["is_owner"] = is_owner
                norm_event = replace(
                    norm_event, is_owner=is_owner, metadata=norm_meta,
                    schema_version=CHANNEL_PORT_V1_SCHEMA if is_v1 else norm_event.schema_version,
                )
                check_echo_loop(db, channel, norm_event)

                source_ns, idem_key = build_inbound_idempotency_key(channel, norm_event)
                existing_env = find_message_by_idempotency(db, source_ns, idem_key)
                if existing_env is not None:
                    d0 = (list_deliveries(db, message_id=existing_env.message_id, limit=1) or [None])[0]
                    return IngestReceipt(
                        ok=True, message_id=existing_env.message_id, thread_id=existing_env.thread_id,
                        delivery_id=d0.delivery_id if d0 is not None else "", correlation_id=existing_env.correlation_id,
                        lead_name=Endpoint.parse(existing_env.target_endpoint).identifier,
                        state=d0.state if d0 is not None else "queued", deduplicated=True, route_reason="idempotent_replay",
                    )

                resolved = self.router.resolve_inbound(db, channel, norm_event)
                origin_ep = Endpoint.user(channel.channel_id, sender_id).format()
                conv_key = str(ext_thread_id or conv_id or sender_id).strip()
                if resolved.sticky_thread_id:
                    thread_id = resolved.sticky_thread_id
                    db.execute("UPDATE mc_threads SET updated_at_ms = ? WHERE thread_id = ?", (ts, thread_id))
                else:
                    thread_id = find_or_create_thread(
                        db, lead_name=resolved.lead_name, origin_endpoint=origin_ep, channel_id=channel.channel_id,
                        conversation_key=conv_key, participant_key=sender_id, now_ms_val=ts,
                    ).thread_id

                msg_id, corr_id = f"msg-{uuid.uuid4().hex[:12]}", f"req-{uuid.uuid4().hex[:12]}"
                target_ep = Endpoint.lead(resolved.lead_name).format()
                content, origin_doc, reply_route = build_inbound_envelope_docs(
                    channel, norm_event, resolved, origin_ep=origin_ep, chat_type=chat_type,
                )
                origin_doc["isOwner"] = is_owner
                if isinstance(content.get("metadata"), dict):
                    content["metadata"]["is_owner"] = is_owner
                is_card_action = norm_event.event_type == "card.action"
                envelope_kind = "card.action" if is_card_action else "chat.request"
                if is_v1:
                    origin_doc["schemaVersion"] = CHANNEL_PORT_V1_SCHEMA
                if is_card_action:
                    origin_doc["eventType"] = "card.action"
                    if isinstance(norm_event.metadata.get("cardAction"), dict):
                        content["cardAction"] = dict(norm_event.metadata["cardAction"])
                    if norm_event.metadata.get("syntheticMessageId") is True:
                        reply_route.pop("replyToExternalId", None)
                        origin_doc.pop("externalMessageId", None)
                    else:
                        origin_doc["providerMessageId"] = norm_event.external_message_id
                else:
                    origin_doc["providerMessageId"] = norm_event.external_message_id
                policy = load_comm_policy(db, override=self.policy_override)
                enforce_causal_budget(
                    db, root_id=msg_id, hop=0, sender_endpoint=origin_ep, target_endpoint=target_ep,
                    kind=envelope_kind, policy=policy, now_ms_val=ts,
                )
                saved_env, _ = insert_message_idempotent(
                    db, Envelope(
                        message_id=msg_id, thread_id=thread_id, root_id=msg_id, correlation_id=corr_id,
                        causation_id=None, in_reply_to=None, kind=envelope_kind, sender_endpoint=origin_ep,
                        target_endpoint=target_ep, content=content,
                        origin=origin_doc,
                        reply_route=reply_route, source_namespace=source_ns, idempotency_key=idem_key,
                        payload_hash=compute_payload_hash(content), reply_policy="reply_expected", hop=0,
                        created_at_ms=ts,
                        expires_at_ms=ts + int((resolved.binding.policy or {}).get("offlineDeadlineMs") or DEFAULT_CHAT_TTL_MS),
                    ),
                )
                saved_del, _ = create_delivery(
                    db, Delivery(
                        delivery_id=f"del-{uuid.uuid4().hex[:12]}", message_id=saved_env.message_id,
                        target_endpoint=target_ep, destination_key=target_ep,
                        binding_id=resolved.binding.binding_id, binding_revision=resolved.binding.revision,
                        route={"leadName": resolved.lead_name, "allowedHarnesses": list((resolved.binding.policy or {}).get("allowedHarnesses") or ())},
                        state="queued", next_attempt_at_ms=ts, created_at_ms=ts, updated_at_ms=ts,
                    ),
                )
                append_event(
                    db, self.home, resolved.lead_name, "mc_inbound_ingested",
                    {
                        "messageId": saved_env.message_id, "deliveryId": saved_del.delivery_id,
                        "channelId": channel.channel_id, "routeReason": resolved.reason,
                        "senderId": sender_id, "isOwner": is_owner,
                        **({"isMention": False, "trigger": norm_event.trigger} if norm_event.is_mention is False else ({"trigger": norm_event.trigger} if norm_event.trigger else {})),
                    },
                    ts_ms=ts, bump=False,
                )
                receipt_state = saved_del.state

            if self.dispatch_on_write:
                res = self.dispatcher.dispatch_delivery(db, saved_del.delivery_id, now_ms_val=ts)
                receipt_state = str(res.get("state") or receipt_state)
            else:
                self.dispatcher.notify()

            return IngestReceipt(
                ok=True, message_id=saved_env.message_id, thread_id=saved_env.thread_id,
                delivery_id=saved_del.delivery_id, correlation_id=saved_env.correlation_id,
                lead_name=resolved.lead_name, state=receipt_state, deduplicated=False, route_reason=resolved.reason,
            )

    def send(
        self, actor: ActorContext, request: SendRequest, *, conn: sqlite3.Connection | None = None, now_ms_val: int | None = None,
    ) -> SendReceipt:
        self._require_authenticated(actor, ("lead_session", "admin", "system"))
        clean_kind = str(request.kind or "lead.consult").strip()
        if clean_kind not in VALID_MESSAGE_KINDS:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid message kind: {request.kind!r}")
        to_lead = str(request.to_lead or "").strip()
        if not to_lead:
            raise KernelError(ERROR_INVALID_ARGS, "SendRequest.to_lead must not be empty.")
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        reply_policy = request.reply_policy or ("no_reply" if clean_kind in DEFAULT_NO_REPLY_KINDS else "reply_expected")
        if reply_policy not in ("no_reply", "reply_expected"):
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid reply_policy: {reply_policy!r}")

        with self._connection(conn) as db:
            with tx(db):
                if actor.actor_type == "lead_session":
                    from_lead = self._verify_lead_session_identity(db, actor, require_session=False)
                    sender_ep = Endpoint.lead(from_lead).format()
                else:
                    from_lead = str(actor.lead_name or "").strip()
                    sender_ep = Endpoint.lead(from_lead).format() if from_lead else actor.endpoint()
                if get_instance(db, to_lead) is None:
                    raise KernelError(ERROR_NOT_FOUND, f"Target lead not found: {to_lead!r}")
                if from_lead and from_lead == to_lead:
                    raise KernelError(ERR_CYCLE_DETECTED, f"Lead {from_lead!r} cannot send messages to itself.")

                source_ns = f"send:{sender_ep}"
                idem_key = str(request.idempotency_key or "").strip() or f"auto-{uuid.uuid4().hex[:16]}"
                existing = find_message_by_idempotency(db, source_ns, idem_key)
                if existing is not None:
                    d0 = (list_deliveries(db, message_id=existing.message_id, limit=1) or [None])[0]
                    return SendReceipt(
                        ok=True, message_id=existing.message_id, thread_id=existing.thread_id,
                        delivery_id=d0.delivery_id if d0 is not None else "", correlation_id=existing.correlation_id,
                        root_id=existing.root_id, state=d0.state if d0 is not None else "queued", deduplicated=True,
                    )

                policy = enforce_inter_lead_policy(
                    db, actor=actor, from_lead=from_lead, to_lead=to_lead, kind=clean_kind, policy_override=self.policy_override,
                )
                parent: Envelope | None = None
                if request.causation_id:
                    parent = find_message_by_correlation(db, request.causation_id)
                elif actor.invocation_id:
                    inv = get_invocation(db, actor.invocation_id)
                    inv_del = get_delivery(db, inv.delivery_id) if inv is not None else None
                    parent = get_message(db, inv_del.message_id) if inv_del is not None else None
                elif actor.actor_type == "lead_session" and actor.session_id:
                    sess_inv = find_active_invocation_for_session(
                        db, session_id=actor.session_id, harness=actor.harness or None, lead_name=from_lead or None,
                    )
                    inv_del = get_delivery(db, sess_inv.delivery_id) if sess_inv is not None else None
                    parent = get_message(db, inv_del.message_id) if inv_del is not None else None

                msg_id, corr_id = f"msg-{uuid.uuid4().hex[:12]}", f"req-{uuid.uuid4().hex[:12]}"
                root_id = parent.root_id if parent is not None else msg_id
                hop = (parent.hop + 1) if parent is not None else 0
                causation_id = parent.message_id if parent is not None else None
                target_ep = Endpoint.lead(to_lead).format()

                enforce_causal_budget(
                    db, root_id=root_id, hop=hop, sender_endpoint=sender_ep, target_endpoint=target_ep,
                    kind=clean_kind, policy=policy, now_ms_val=ts,
                )
                thread_id = request.thread_id or find_or_create_thread(
                    db, lead_name=to_lead, origin_endpoint=sender_ep, channel_id=None,
                    conversation_key=f"peer:{sender_ep}:{to_lead}", participant_key=sender_ep, now_ms_val=ts,
                ).thread_id

                content = {"text": str(request.text or "").strip(), "metadata": dict(request.metadata or {})}
                reply_route = {"targetEndpoint": sender_ep, "fromLead": from_lead, "threadId": thread_id} if reply_policy == "reply_expected" else {}
                ttl_ms = request.expires_in_ms if request.expires_in_ms is not None else DEFAULT_CONSULT_TTL_MS
                saved_env, _ = insert_message_idempotent(
                    db, Envelope(
                        message_id=msg_id, thread_id=thread_id, root_id=root_id, correlation_id=corr_id,
                        causation_id=causation_id, in_reply_to=None, kind=clean_kind, sender_endpoint=sender_ep,
                        target_endpoint=target_ep, content=content, origin={"actorType": actor.actor_type, "from": sender_ep},
                        reply_route=reply_route, source_namespace=source_ns, idempotency_key=idem_key,
                        payload_hash=compute_payload_hash(content), reply_policy=reply_policy, hop=hop,
                        task_id=request.task_id, decision_id=request.decision_id, created_at_ms=ts,
                        expires_at_ms=ts + int(ttl_ms) if ttl_ms > 0 else None,
                    ),
                )
                saved_del, _ = create_delivery(
                    db, Delivery(
                        delivery_id=f"del-{uuid.uuid4().hex[:12]}", message_id=saved_env.message_id,
                        target_endpoint=target_ep, destination_key=target_ep, binding_id=None, binding_revision=None,
                        route={"leadName": to_lead}, state="queued", next_attempt_at_ms=ts, created_at_ms=ts, updated_at_ms=ts,
                    ),
                )
                append_event(
                    db, self.home, to_lead, "mc_message_sent",
                    {"messageId": saved_env.message_id, "from": sender_ep, "kind": clean_kind, "hop": hop},
                    ts_ms=ts, bump=False,
                )
                final_state, reason = saved_del.state, ""

            if self.dispatch_on_write:
                res = self.dispatcher.dispatch_delivery(db, saved_del.delivery_id, now_ms_val=ts)
                final_state, reason = str(res.get("state") or final_state), str(res.get("reason") or "")
            else:
                self.dispatcher.notify()

            return SendReceipt(
                ok=True, message_id=saved_env.message_id, thread_id=saved_env.thread_id,
                delivery_id=saved_del.delivery_id, correlation_id=saved_env.correlation_id,
                root_id=saved_env.root_id, state=final_state, deduplicated=False, reason=reason,
            )

    def reply(
        self, actor: ActorContext | None, request: ReplyRequest, *, conn: sqlite3.Connection | None = None, now_ms_val: int | None = None,
    ) -> SendReceipt:
        clean_text = str(request.text or "").strip()
        req_meta = dict(request.metadata or {})
        raw_atts = req_meta.pop("attachments", None)
        atts = [a for a in raw_atts if isinstance(a, dict)] if isinstance(raw_atts, list) else []
        if not str(request.request_id or "").strip() or (not clean_text and not atts):
            raise KernelError(ERROR_INVALID_ARGS, "ReplyRequest requires non-empty request_id and text or attachments.")
        raw_reply_token = str(request.reply_token or "").strip()
        if not raw_reply_token:
            self._require_authenticated(actor, ("lead_session", "runtime", "admin", "system"))
        ts = now_ms() if now_ms_val is None else int(now_ms_val)

        with self._connection(conn) as db:
            deferred_auth_err: KernelError | None = None
            idempotent_receipt: SendReceipt | None = None
            with tx(db):
                original = find_message_by_correlation(db, resolve_message_ref(db, request.request_id))
                if original is None:
                    raise KernelError(ERROR_NOT_FOUND, f"Original request not found: {request.request_id!r}")
                enforce_reply_allowed(original)

                target_ep = Endpoint.parse(original.target_endpoint)
                expected_lead = target_ep.identifier if target_ep.kind == "lead" else ""
                orig_delivery = (list_deliveries(db, message_id=original.message_id, limit=5) or [None])[0]
                active_inv = find_active_invocation_for_delivery(db, orig_delivery.delivery_id) if orig_delivery is not None else None
                reply_content: dict[str, Any] = {"text": clean_text, "metadata": req_meta}
                if atts:
                    reply_content["attachments"] = atts
                reply_hash = compute_payload_hash(reply_content)
                existing_reply = find_reply_for_message(db, original.message_id)

                token_verified = False
                if raw_reply_token:
                    if active_inv is not None:
                        ver = verify_reply_token_in_tx(
                            db, raw_reply_token, invocation_id=active_inv.invocation_id,
                            delivery_id=orig_delivery.delivery_id if orig_delivery is not None else "",
                            message_id=original.message_id, correlation_id=original.correlation_id, now_ms_val=ts, consume_hash=False,
                        )
                        if ver.ok:
                            token_verified = True
                            # Reject conflicting explicit claims even when reply_token matches.
                            if actor is not None:
                                if actor.lead_name and actor.lead_name != active_inv.lead_name:
                                    raise KernelError(ERR_FORBIDDEN_ACTOR, f"Lead {actor.lead_name!r} conflicts with token owner {active_inv.lead_name!r}.")
                                if actor.session_id and actor.session_id != active_inv.session_id:
                                    raise KernelError(ERR_SESSION_MISMATCH, "Session conflicts with invocation reply_token owner.")
                                req_inv_id = str(request.invocation_id or actor.invocation_id or "").strip()
                                if req_inv_id and req_inv_id != active_inv.invocation_id:
                                    raise KernelError(ERR_SESSION_MISMATCH, "Invocation ID conflicts with reply_token owner.")
                        else:
                            # Commit incremented `token_fail_count` (and 5-strike revocation) before raising UNAUTHORIZED.
                            deferred_auth_err = KernelError(
                                ERR_UNAUTHORIZED,
                                "Reply token revoked after too many failed attempts (Fail-Closed)." if ver.revoked
                                else "Invalid or expired reply_token (Fail-Closed).",
                                details={"reason": ver.reason, "failCount": ver.fail_count, "revoked": ver.revoked},
                            )
                    elif existing_reply is not None and orig_delivery is not None:
                        cand_hash = hash_reply_token(raw_reply_token) if is_valid_reply_token_format(raw_reply_token) else ""
                        all_invs = list_invocations(db, delivery_id=orig_delivery.delivery_id, limit=10)
                        if bool(cand_hash) and any(i.reply_token_hash and hmac.compare_digest(i.reply_token_hash, cand_hash) for i in all_invs):
                            if request.idempotency_key and existing_reply.idempotency_key == request.idempotency_key and existing_reply.payload_hash == reply_hash:
                                od0 = (list_deliveries(db, message_id=existing_reply.message_id, limit=1) or [None])[0]
                                idempotent_receipt = SendReceipt(
                                    ok=True, message_id=existing_reply.message_id, thread_id=existing_reply.thread_id,
                                    delivery_id=od0.delivery_id if od0 is not None else "", correlation_id=existing_reply.correlation_id,
                                    root_id=existing_reply.root_id, state=od0.state if od0 is not None else "completed", deduplicated=True,
                                )
                            else:
                                raise KernelError(ERR_DUPLICATE_TERMINAL, f"Request {original.correlation_id} already received a terminal reply.")
                        else:
                            raise KernelError(ERR_UNAUTHORIZED, "Invalid or expired reply_token (Fail-Closed).")
                    else:
                        raise KernelError(ERR_UNAUTHORIZED, "Invalid or expired reply_token (Fail-Closed).")

                if deferred_auth_err is None and idempotent_receipt is None:
                    if not token_verified:
                        authed = self._require_authenticated(actor, ("lead_session", "runtime", "admin", "system"))
                        if authed.actor_type == "lead_session":
                            caller_lead = self._verify_lead_session_identity(db, authed, require_session=True)
                            if caller_lead != expected_lead:
                                raise KernelError(ERR_FORBIDDEN_ACTOR, f"Lead {caller_lead!r} cannot reply to request owned by {expected_lead!r}.")
                            req_inv_id = str(request.invocation_id or authed.invocation_id or "").strip()
                            if active_inv is not None:
                                if authed.session_id != active_inv.session_id:
                                    raise KernelError(ERR_SESSION_MISMATCH, f"Reply session {authed.session_id!r} != active invocation session {active_inv.session_id!r}.")
                                if req_inv_id and req_inv_id != active_inv.invocation_id:
                                    raise KernelError(ERR_UNAUTHORIZED, f"Reply invocationId {req_inv_id!r} != active invocation {active_inv.invocation_id!r}.")
                            elif req_inv_id:
                                raise KernelError(ERR_UNAUTHORIZED, f"Invocation {req_inv_id!r} is not active for request {original.correlation_id!r} (Fail-Closed).")
                        elif authed.actor_type == "runtime":
                            if active_inv is None or authed.runtime_id != active_inv.runtime_id or authed.runtime_epoch != active_inv.runtime_epoch:
                                raise KernelError(ERR_FORBIDDEN_ACTOR, "Runtime identity or epoch does not match active invocation.")

                    if existing_reply is not None:
                        if request.idempotency_key and existing_reply.idempotency_key == request.idempotency_key and existing_reply.payload_hash == reply_hash:
                            od0 = (list_deliveries(db, message_id=existing_reply.message_id, limit=1) or [None])[0]
                            idempotent_receipt = SendReceipt(
                                ok=True, message_id=existing_reply.message_id, thread_id=existing_reply.thread_id,
                                delivery_id=od0.delivery_id if od0 is not None else "", correlation_id=existing_reply.correlation_id,
                                root_id=existing_reply.root_id, state=od0.state if od0 is not None else "completed", deduplicated=True,
                            )
                        else:
                            raise KernelError(
                                ERR_DUPLICATE_TERMINAL, f"Request {original.correlation_id} already received a terminal reply.",
                                details={"requestId": original.correlation_id, "existingReplyId": existing_reply.message_id},
                            )

                if deferred_auth_err is None and idempotent_receipt is None:
                    reply_route = dict(original.reply_route or {})
                    reply_target = str(reply_route.get("targetEndpoint") or original.sender_endpoint).strip()
                    binding_id = str(reply_route.get("bindingId") or "").strip() or None
                    binding_rev = reply_route.get("bindingRevision")
                    if binding_id:
                        binding = get_binding(db, binding_id)
                        if binding is None or not binding.enabled:
                            raise KernelError(ERR_BINDING_REVOKED, f"Original reply binding {binding_id!r} has been revoked.")

                    policy = load_comm_policy(db, override=self.policy_override)
                    enforce_causal_budget(
                        db, root_id=original.root_id, hop=original.hop, sender_endpoint=original.target_endpoint,
                        target_endpoint=reply_target, kind=request.kind, is_formal_reply=True, policy=policy, now_ms_val=ts,
                    )
                    saved_reply, _ = insert_message_idempotent(
                        db, Envelope(
                            message_id=f"msg-{uuid.uuid4().hex[:12]}", thread_id=original.thread_id, root_id=original.root_id,
                            correlation_id=original.correlation_id, causation_id=original.message_id, in_reply_to=original.message_id,
                            kind=request.kind if request.kind in VALID_MESSAGE_KINDS else "chat.reply",
                            sender_endpoint=original.target_endpoint, target_endpoint=reply_target, content=reply_content,
                            origin={"inReplyTo": original.message_id, "leadName": expected_lead}, reply_route={},
                            source_namespace=f"reply:{original.message_id}",
                            idempotency_key=str(request.idempotency_key or "").strip() or f"reply:{original.message_id}",
                            payload_hash=reply_hash, reply_policy="no_reply", hop=original.hop, created_at_ms=ts,
                        ),
                    )
                    out_route = enrich_reply_outbound_route({**reply_route, "fromLead": expected_lead}, original, orig_delivery)
                    if not str(out_route.get("destination") or "").strip():
                        fallback_dest = str(out_route.get("conversationId") or "").strip()
                        if fallback_dest:
                            out_route["destination"] = fallback_dest
                    saved_out_del, _ = create_delivery(
                        db, Delivery(
                            delivery_id=f"del-{uuid.uuid4().hex[:12]}", message_id=saved_reply.message_id,
                            target_endpoint=reply_target, destination_key=reply_target, binding_id=binding_id,
                            binding_revision=int(binding_rev) if binding_rev is not None else None, route=out_route,
                            state="queued", next_attempt_at_ms=ts, created_at_ms=ts, updated_at_ms=ts,
                        ),
                    )
                    if active_inv is not None:
                        update_invocation_state(
                            db, active_inv.invocation_id, expected_states=("allocated", "submitted", "running", "unknown"),
                            target_state="completed", result_message_id=saved_reply.message_id, now_ms_val=ts,
                        )
                        revoke_worker_session(db, active_inv.invocation_id)
                    if orig_delivery is not None and orig_delivery.state not in ("completed", "failed", "expired", "cancelled"):
                        transition_delivery(
                            db, orig_delivery.delivery_id,
                            expected_states=("queued", "claimed", "submitted", "accepted", "retry_wait", "unknown"),
                            target_state="completed", now_ms_val=ts,
                        )
                    out_state = saved_out_del.state

            if deferred_auth_err is not None:
                raise deferred_auth_err
            if idempotent_receipt is not None:
                return idempotent_receipt

            if self.dispatch_on_write:
                res = self.dispatcher.dispatch_delivery(db, saved_out_del.delivery_id, now_ms_val=ts)
                out_state = str(res.get("state") or out_state)
            else:
                self.dispatcher.notify()

            return SendReceipt(
                ok=True, message_id=saved_reply.message_id, thread_id=saved_reply.thread_id,
                delivery_id=saved_out_del.delivery_id, correlation_id=saved_reply.correlation_id,
                root_id=saved_reply.root_id, state=out_state, deduplicated=False,
            )

    def complete(
        self, actor: ActorContext, result: InvocationResult, *, conn: sqlite3.Connection | None = None, now_ms_val: int | None = None,
    ) -> CompletionReceipt:
        self._require_authenticated(actor, ("lead_session", "runtime", "admin", "system"))
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        with self._connection(conn) as db:
            inv = get_invocation(db, result.invocation_id)
            if inv is None:
                raise KernelError(ERROR_NOT_FOUND, f"Invocation not found: {result.invocation_id!r}")
            if actor.actor_type == "lead_session":
                lead = self._verify_lead_session_identity(db, actor, require_session=True)
                if lead != inv.lead_name or actor.session_id != inv.session_id:
                    raise KernelError(ERR_SESSION_MISMATCH, "Actor session does not match target invocation.")
            elif actor.actor_type == "runtime":
                eff_epoch = result.runtime_epoch if result.runtime_epoch is not None else actor.runtime_epoch
                if actor.runtime_id != inv.runtime_id or int(eff_epoch) != inv.runtime_epoch:
                    raise KernelError(ERR_FORBIDDEN_ACTOR, "Runtime identity or epoch mismatch on complete().")

            delivery = get_delivery(db, inv.delivery_id)
            envelope = get_message(db, delivery.message_id) if delivery is not None else None
            if delivery is None or envelope is None:
                raise KernelError(ERROR_NOT_FOUND, f"Delivery/message missing for invocation {inv.invocation_id!r}")
            if inv.state == "completed":
                return CompletionReceipt(
                    ok=True, invocation_id=inv.invocation_id, delivery_id=delivery.delivery_id,
                    state="completed", result_message_id=inv.result_message_id, deduplicated=True,
                )

            if result.ok and str(result.text or "").strip() and envelope.reply_policy == "reply_expected" and not is_passive_inbound(envelope):
                rep = self.reply(
                    actor,
                    ReplyRequest(
                        request_id=envelope.correlation_id, text=result.text, invocation_id=inv.invocation_id,
                        idempotency_key=result.idempotency_key or f"complete:{inv.invocation_id}",
                    ),
                    conn=db, now_ms_val=ts,
                )
                return CompletionReceipt(
                    ok=True, invocation_id=inv.invocation_id, delivery_id=delivery.delivery_id,
                    state="completed", result_message_id=rep.message_id, outbound_delivery_id=rep.delivery_id,
                    deduplicated=rep.deduplicated,
                )

            with tx(db):
                target_inv_state = "completed" if result.ok else "failed"
                update_invocation_state(
                    db, inv.invocation_id, expected_states=("allocated", "submitted", "running", "unknown"),
                    target_state=target_inv_state, host_turn_id=result.host_turn_id or None, now_ms_val=ts,
                )
                revoke_worker_session(db, inv.invocation_id)
                transition_delivery(
                    db, delivery.delivery_id, expected_states=("queued", "claimed", "submitted", "accepted", "unknown"),
                    target_state=target_inv_state, last_error_code=None if result.ok else (result.error_code or "INVOCATION_FAILED"),
                    now_ms_val=ts,
                )
            return CompletionReceipt(ok=result.ok, invocation_id=inv.invocation_id, delivery_id=delivery.delivery_id, state=target_inv_state)

    def _handle_structured_completion(
        self, conn: sqlite3.Connection, inv: Invocation, delivery: Delivery, envelope: Envelope, receipt: SubmissionReceipt,
    ) -> None:
        del delivery, envelope
        sys_actor = ActorContext(
            actor_type="runtime", authenticated=True, runtime_id=inv.runtime_id, runtime_epoch=inv.runtime_epoch,
            lead_name=inv.lead_name, harness=inv.harness, session_id=inv.session_id, invocation_id=inv.invocation_id,
        )
        self.complete(
            sys_actor,
            InvocationResult(
                invocation_id=inv.invocation_id, ok=True, text=receipt.reply_text,
                runtime_epoch=inv.runtime_epoch, host_turn_id=receipt.host_turn_id,
            ),
            conn=conn,
        )

    def status(self, actor: ActorContext, message_id: str, *, conn: sqlite3.Connection | None = None) -> MessageStatus:
        self._require_authenticated(actor)
        with self._connection(conn) as db:
            env = find_message_by_correlation(db, resolve_message_ref(db, message_id))
            if env is None:
                raise KernelError(ERROR_NOT_FOUND, f"Message not found: {message_id!r}")
            deliveries = list_deliveries(db, message_id=env.message_id, limit=50)
            invs: list[Invocation] = []
            for d in deliveries:
                invs.extend(list_invocations(db, delivery_id=d.delivery_id, limit=20))
            return MessageStatus(envelope=env, deliveries=tuple(deliveries), invocations=tuple(invs))

    def reconcile_stale(self, *, conn: sqlite3.Connection | None = None, now_ms_val: int | None = None) -> dict[str, int]:
        with self._connection(conn) as db:
            return self.dispatcher.reconcile_stale(db, now_ms_val=now_ms_val)


__all__ = ["MessageCenter"]
