"""Reliable delivery dispatcher: online RuntimeManager wake, offline queueing, unknown reconciliation, and pluggable ChannelDeliverer.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import random
import sqlite3
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from core.errors import KernelError
from runtime.drivers.base import ExecutionTarget, InvocationRequest, SubmissionReceipt
from runtime.drivers.manager import RuntimeManager
from core.schema import tx
from core.store import get_instance
from core.utils import DEFAULT_HARNESS, normalize_harness, now_ms, resolve_home

from .models import (
    DEFAULT_DELIVERY_TTL_MS, ERR_BINDING_REVOKED, ERR_BUDGET_EXCEEDED, ERR_CHANNEL_NOT_FOUND,
    NON_WAKE_KINDS, Channel, Delivery, Endpoint, Envelope, Invocation, extract_is_owner_flag,
    generate_reply_token,
)
from .routing import enforce_invocation_budget, load_comm_policy
from .store import (
    allocate_invocation, claim_delivery_by_id, claim_due_deliveries, expire_overdue_deliveries,
    get_binding, get_channel, get_delivery, get_message, get_thread, grant_worker_session,
    list_deliveries, list_invocations, mark_runtime_state, revoke_worker_session,
    transition_delivery, update_invocation_state,
)

DEFAULT_MAX_DELIVERY_ATTEMPTS = 5
DEFAULT_RETRY_BASE_MS = 2_000
DEFAULT_RETRY_MAX_MS = 5 * 60 * 1000
DEFAULT_INVOCATION_TTL_MS = 10 * 60 * 1000
DEFAULT_IDLE_GRACE_MS = 30_000


@dataclass(frozen=True)
class ChannelDeliveryReceipt:
    ok: bool
    state: str = "completed"  # completed | accepted | retry_wait | unknown | failed
    provider_message_id: str | None = None
    error_code: str = ""
    error: str = ""
    retry_after_ms: int | None = None


@runtime_checkable
class ChannelDeliverer(Protocol):
    """Pluggable outbound channel adapter (`channel.v1` / notifier / custom)."""

    def deliver(
        self, conn: sqlite3.Connection, home: Path, channel: Channel,
        delivery: Delivery, envelope: Envelope, route: dict[str, Any],
    ) -> ChannelDeliveryReceipt: ...


CustomChannelHandler = Callable[[Channel, Delivery, Envelope, dict[str, Any]], ChannelDeliveryReceipt]
StructuredCompletionCallback = Callable[[sqlite3.Connection, Invocation, Delivery, Envelope, SubmissionReceipt], None]

_INTERNAL_CHANNEL_CONFIG_KEYS = frozenset({"dedicated", "botId", "selfSenderIds", "allowedBotIds"})


def _merge_channel_plugin_config(record: dict[str, Any], channel_config: Any) -> dict[str, Any]:
    """Safely overlay schema-allowed non-empty channel config keys onto plugin record config."""
    if not isinstance(channel_config, dict) or not channel_config:
        return record
    base_cfg = dict(record.get("config") or {}) if isinstance(record.get("config"), dict) else {}
    manifest = record.get("manifest") if isinstance(record.get("manifest"), dict) else {}
    schema = manifest.get("configSchema") if isinstance(manifest.get("configSchema"), dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    allowed_keys = set(props.keys()) if props else None

    merged = dict(base_cfg)
    changed = False
    for key, val in channel_config.items():
        if allowed_keys is not None:
            if key not in allowed_keys:
                continue
        elif key in _INTERNAL_CHANNEL_CONFIG_KEYS:
            continue
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        merged[key] = val
        changed = True
    return {**record, "config": merged} if changed else record


def build_channel_destination(route: dict[str, Any]) -> dict[str, Any]:
    """Build canonical `channel.deliver` destination preserving group/single chat routing."""
    conv_id = str(route.get("destination") or "").strip() or str(route.get("conversationId") or "").strip()
    recipient_id = str(route.get("recipientId") or "").strip()
    dest: dict[str, Any] = {
        "conversationId": conv_id,
        "recipientId": recipient_id,
        "replyToExternalId": route.get("replyToExternalId"),
    }
    if conv_id:
        dest["chatId"] = conv_id
    chat_type = str(route.get("chatType") or route.get("chattype") or "").strip().lower()
    conv_type = str(route.get("conversationType") or "").strip().lower()
    eff_type = chat_type or (conv_type if conv_type in ("group", "single") else "")
    if eff_type:
        dest["chatType"] = eff_type
    return dest


class PluginChannelDeliverer:
    """Default outbound deliverer delegating to registered handlers or `channel.v1`/notifier plugins."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._handlers: dict[str, CustomChannelHandler] = {}

    def register_handler(self, channel_or_plugin_id: str, handler: CustomChannelHandler) -> None:
        with self._lock:
            self._handlers[str(channel_or_plugin_id).strip()] = handler

    def unregister_handler(self, channel_or_plugin_id: str) -> None:
        with self._lock:
            self._handlers.pop(str(channel_or_plugin_id).strip(), None)

    def _deliver_with_plugin_record(
        self, conn: sqlite3.Connection, home: Path, record: dict[str, Any], channel: Channel,
        delivery: Delivery, envelope: Envelope, route: dict[str, Any],
    ) -> ChannelDeliveryReceipt:
        from runtime.plugins.runner import run_subprocess_stdio

        manifest = record.get("manifest") or {}
        compat = manifest.get("compatibility") or {}
        all_caps = set(compat.get("requiredCapabilities") or ()) | set(compat.get("optionalCapabilities") or ())
        supports_channel_v1 = bool((manifest.get("contributes") or {}).get("channels")) or ("channel.v1" in all_caps)
        text = str((envelope.content or {}).get("text") or "").strip()
        title = str((envelope.content or {}).get("title") or "").strip()
        eff_record = _merge_channel_plugin_config(record, channel.config)

        try:
            if supports_channel_v1:
                out = run_subprocess_stdio(
                    conn, home, eff_record, operation="channel.deliver", apply_effects=False,
                    payload={
                        "channelId": channel.channel_id, "accountRef": channel.account_ref,
                        "deliveryId": delivery.delivery_id, "idempotencyKey": delivery.delivery_id,
                        "source": str(route.get("source") or "dev-lead-channel"),
                        "destination": build_channel_destination(route),
                        "content": {"type": "markdown", "text": text, "title": title},
                    },
                )
            else:
                out = run_subprocess_stdio(
                    conn, home, eff_record, operation="notifier.deliver", apply_effects=False,
                    payload={
                        "batchId": delivery.delivery_id,
                        "events": [{
                            "id": delivery.delivery_id,
                            "leadName": str(route.get("fromLead") or envelope.sender_endpoint.removeprefix("lead:")),
                            "eventType": envelope.kind,
                            "payload": {
                                "title": title or f"回复（{envelope.correlation_id}）",
                                "message": text, "requestId": envelope.correlation_id,
                            },
                        }],
                    },
                )
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            return ChannelDeliveryReceipt(ok=False, state="unknown", error_code="CHANNEL_TIMEOUT", error=str(exc))
        except Exception as exc:
            err_code = str(getattr(exc, "error_code", "") or "").strip()
            err_text = str(exc)
            if err_code == "IPC_TIMEOUT" or "IPC_TIMEOUT" in err_text or "TIMEOUT" in err_text.upper():
                return ChannelDeliveryReceipt(ok=False, state="unknown", error_code="IPC_TIMEOUT", error=err_text)
            for perm_code in ("EMPTY_CONTENT", "INVALID_DESTINATION", "NON_LOOPBACK_URL", "INVALID_IPC_URL", "DISABLED"):
                if err_code == perm_code or perm_code in err_text:
                    return ChannelDeliveryReceipt(ok=False, state="failed", error_code=perm_code, error=err_text)
            return ChannelDeliveryReceipt(ok=False, state="retry_wait", error_code=err_code or "CHANNEL_ERROR", error=err_text)

        res = out.get("result") if isinstance(out.get("result"), dict) else {}
        if res.get("skipped"):
            return ChannelDeliveryReceipt(
                ok=False, state="retry_wait", error_code="CHANNEL_SKIPPED",
                error=f"Channel plugin skipped delivery: {res.get('skipped')}",
            )
        prov_id = str(res.get("providerMessageId") or res.get("dedupeKey") or f"out-{delivery.delivery_id}").strip()
        final_state = "accepted" if str(res.get("state") or "").strip().lower() == "accepted" else "completed"
        return ChannelDeliveryReceipt(ok=True, state=final_state, provider_message_id=prov_id)

    def deliver(
        self, conn: sqlite3.Connection, home: Path, channel: Channel,
        delivery: Delivery, envelope: Envelope, route: dict[str, Any],
    ) -> ChannelDeliveryReceipt:
        with self._lock:
            handler = self._handlers.get(channel.channel_id) or self._handlers.get(channel.plugin_id)
        if handler is not None:
            return handler(channel, delivery, envelope, route)

        from runtime.plugins.store import get_plugin_record

        record = get_plugin_record(conn, channel.plugin_id)
        if record is None:
            return ChannelDeliveryReceipt(
                ok=False, state="retry_wait", error_code="PLUGIN_NOT_INSTALLED",
                error=f"Channel plugin not installed: {channel.plugin_id}",
            )
        if str(record.get("status") or "") not in ("enabled", "enabled_degraded"):
            return ChannelDeliveryReceipt(
                ok=False, state="failed", error_code="PLUGIN_DISABLED",
                error=f"Channel plugin {channel.plugin_id} is not enabled (status={record.get('status')}).",
            )
        return self._deliver_with_plugin_record(conn, home, record, channel, delivery, envelope, route)


def _compute_backoff_ms(attempt_count: int, *, retry_after_ms: int | None = None) -> int:
    if retry_after_ms is not None and retry_after_ms > 0:
        return min(DEFAULT_RETRY_MAX_MS, int(retry_after_ms))
    capped = min(DEFAULT_RETRY_MAX_MS, DEFAULT_RETRY_BASE_MS * (2 ** max(0, int(attempt_count) - 1)))
    return capped + int(capped * random.uniform(0.0, 0.2))


def _format_prompt_sender(envelope: Envelope) -> str:
    """Format concise sender identity; clearly distinguish owner vs non-owner on channel inbound."""
    origin = envelope.origin if isinstance(envelope.origin, dict) else {}
    content = envelope.content if isinstance(envelope.content, dict) else {}
    meta = content.get("metadata") if isinstance(content.get("metadata"), dict) else {}
    reply_route = envelope.reply_route if isinstance(envelope.reply_route, dict) else {}

    try:
        ep = Endpoint.parse(envelope.sender_endpoint)
    except ValueError:
        ep = None

    channel_id = str(origin.get("channelId") or "").strip()
    is_channel_inbound = bool(channel_id) or (ep is not None and ep.kind in ("user", "channel"))
    if not is_channel_inbound:
        return f"from={envelope.sender_endpoint}"

    sender_id = str(origin.get("fromUserId") or origin.get("senderId") or meta.get("from_userid") or "").strip()
    if ep is not None and ep.kind == "user" and ":" in ep.identifier:
        ep_ch, ep_uid = ep.identifier.split(":", 1)
        channel_id = channel_id or ep_ch.strip()
        sender_id = sender_id or ep_uid.strip()
    elif ep is not None and ep.kind == "channel":
        channel_id = channel_id or ep.identifier

    ch_label = channel_id or "channel"
    uid_label = sender_id or "unknown"
    is_owner = extract_is_owner_flag(origin, meta)
    chat_type = str(
        origin.get("chatType") or origin.get("chattype") or reply_route.get("chatType") or meta.get("chattype") or ""
    ).strip().lower()
    conv_type = str(origin.get("conversationType") or reply_route.get("conversationType") or "").strip().lower()
    is_group = (chat_type == "group") or (conv_type == "group")

    if is_owner:
        group_tag = " chat=group" if is_group else ""
        return f"from=channel:{ch_label}/owner:{uid_label} is_owner=true{group_tag}"
    role_tag = "group-member" if is_group else "member"
    return f"from=channel:{ch_label}/{role_tag}:{uid_label} is_owner=false (非owner)"


def format_agent_prompt(envelope: Envelope, *, reply_token: str = "") -> str:
    text = str((envelope.content or {}).get("text") or "").strip()
    sender_tag = _format_prompt_sender(envelope)
    tail_lines = [f"[{sender_tag} requestId: {envelope.correlation_id}]"]
    if envelope.reply_policy == "reply_expected" and reply_token:
        tail_lines.append(f"replyToken: {reply_token}")
    if text:
        return "\n".join([text, "", *tail_lines])
    return "\n".join(tail_lines)


class MessageDispatcher:
    """Claims durable deliveries and dispatches them via RuntimeManager or ChannelDeliverer."""

    def __init__(
        self, home: str | Path, *, runtime_manager: RuntimeManager,
        channel_deliverer: ChannelDeliverer | None = None, policy_override: dict[str, Any] | None = None,
        on_structured_completion: StructuredCompletionCallback | None = None,
        max_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
        invocation_ttl_ms: int = DEFAULT_INVOCATION_TTL_MS,
        idle_grace_ms: int = DEFAULT_IDLE_GRACE_MS,
    ) -> None:
        self.home = resolve_home(home)
        self.runtime_manager = runtime_manager
        self.channel_deliverer = channel_deliverer or PluginChannelDeliverer()
        self.policy_override = policy_override
        self._on_structured_completion = on_structured_completion
        self.max_attempts = max(1, int(max_attempts))
        self.invocation_ttl_ms = max(1_000, int(invocation_ttl_ms))
        self.idle_grace_ms = max(0, int(idle_grace_ms))
        self._wake_event = threading.Event()
        self._wake_lock = threading.Lock()
        self._wake_listeners: list[Callable[[], None]] = []

    def add_wake_listener(self, callback: Callable[[], None]) -> None:
        with self._wake_lock:
            self._wake_listeners.append(callback)

    def notify(self) -> None:
        """Non-blocking wake signal for background dispatch pumps (microsecond hot-path safe)."""
        self._wake_event.set()
        with self._wake_lock:
            listeners = list(self._wake_listeners)
        for cb in listeners:
            try:
                cb()
            except Exception:
                pass

    def wake(self) -> None:
        """Alias for `notify()`."""
        self.notify()

    def wait_for_wake(self, timeout: float | None = None) -> bool:
        woken = self._wake_event.wait(timeout=timeout)
        if woken:
            self._wake_event.clear()
        return woken

    def set_structured_completion_callback(self, cb: StructuredCompletionCallback) -> None:
        self._on_structured_completion = cb

    def dispatch_delivery(
        self, conn: sqlite3.Connection, delivery_id: str, *, worker_id: str = "dispatcher",
        ttl_ms: int = DEFAULT_DELIVERY_TTL_MS, now_ms_val: int | None = None,
    ) -> dict[str, Any]:
        claimed = claim_delivery_by_id(conn, delivery_id, worker_id=worker_id, ttl_ms=ttl_ms, now_ms_val=now_ms_val)
        if claimed is None:
            cur = get_delivery(conn, delivery_id)
            return {"deliveryId": delivery_id, "dispatched": False, "state": cur.state if cur is not None else "missing"}
        return self._process_claimed(conn, claimed, worker_id=worker_id, now_ms_val=now_ms_val)

    def dispatch_once(
        self, conn: sqlite3.Connection, *, limit: int = 16, worker_id: str = "dispatcher",
        ttl_ms: int = DEFAULT_DELIVERY_TTL_MS, now_ms_val: int | None = None,
    ) -> list[dict[str, Any]]:
        expire_overdue_deliveries(conn, now_ms_val=now_ms_val)
        claimed_list = claim_due_deliveries(conn, worker_id=worker_id, limit=limit, ttl_ms=ttl_ms, now_ms_val=now_ms_val)
        return [self._process_claimed(conn, d, worker_id=worker_id, now_ms_val=now_ms_val) for d in claimed_list]

    def _process_claimed(
        self, conn: sqlite3.Connection, delivery: Delivery, *, worker_id: str, now_ms_val: int | None = None,
    ) -> dict[str, Any]:
        envelope = get_message(conn, delivery.message_id)
        if envelope is None:
            transition_delivery(
                conn, delivery.delivery_id, expected_states=("claimed",), target_state="failed",
                claimed_by=worker_id, claim_epoch=delivery.claim_epoch, last_error_code="MESSAGE_MISSING", now_ms_val=now_ms_val,
            )
            return {"deliveryId": delivery.delivery_id, "dispatched": False, "state": "failed"}

        ep = Endpoint.parse(delivery.target_endpoint)
        if ep.kind == "lead":
            return self._dispatch_to_lead(conn, delivery, envelope, ep.identifier, worker_id=worker_id, now_ms_val=now_ms_val)
        if ep.kind in ("channel", "user"):
            return self._dispatch_to_channel(conn, delivery, envelope, worker_id=worker_id, now_ms_val=now_ms_val)
        transition_delivery(
            conn, delivery.delivery_id, expected_states=("claimed",), target_state="completed",
            claimed_by=worker_id, claim_epoch=delivery.claim_epoch, now_ms_val=now_ms_val,
        )
        return {"deliveryId": delivery.delivery_id, "dispatched": True, "state": "completed"}

    def _requeue_offline(self, conn: sqlite3.Connection, delivery: Delivery, *, worker_id: str, code: str, ts: int) -> dict[str, Any]:
        transition_delivery(
            conn, delivery.delivery_id, expected_states=("claimed",), target_state="queued",
            claimed_by=worker_id, claim_epoch=delivery.claim_epoch, next_attempt_at_ms=ts + 1_000,
            last_error_code=code, decrement_attempt=True, now_ms_val=ts,
        )
        return {"deliveryId": delivery.delivery_id, "dispatched": False, "state": "queued", "reason": code}

    def _dispatch_to_lead(
        self, conn: sqlite3.Connection, delivery: Delivery, envelope: Envelope, lead_name: str,
        *, worker_id: str, now_ms_val: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        if envelope.kind in NON_WAKE_KINDS:
            transition_delivery(
                conn, delivery.delivery_id, expected_states=("claimed",), target_state="completed",
                claimed_by=worker_id, claim_epoch=delivery.claim_epoch, now_ms_val=ts,
            )
            return {"deliveryId": delivery.delivery_id, "dispatched": True, "state": "completed", "reason": "NON_WAKE_KIND"}

        thread = get_thread(conn, envelope.thread_id)
        inst = get_instance(conn, lead_name)
        if inst is None:
            transition_delivery(
                conn, delivery.delivery_id, expected_states=("claimed",), target_state="failed",
                claimed_by=worker_id, claim_epoch=delivery.claim_epoch, last_error_code="LEAD_NOT_FOUND", now_ms_val=ts,
            )
            return {"deliveryId": delivery.delivery_id, "dispatched": False, "state": "failed", "reason": "LEAD_NOT_FOUND"}

        eff_harness = normalize_harness((thread.harness if thread and thread.harness else None) or inst.get("owner_harness") or DEFAULT_HARNESS)
        eff_session = (thread.session_id if thread and thread.session_id else "") or str(inst.get("owner_session") or "").strip()
        eff_cwd = str(inst.get("workspace") or inst.get("owner_cwd") or "").strip()
        eff_project = str((delivery.route or {}).get("projectId") or "").strip()
        allowed_harnesses = tuple(str(h) for h in ((delivery.route or {}).get("allowedHarnesses") or ()) if str(h).strip())

        target = ExecutionTarget(
            lead_name=lead_name, harness=eff_harness, session_id=eff_session, project_id=eff_project,
            cwd=eff_cwd, thread_id=envelope.thread_id, allowed_harnesses=allowed_harnesses,
        )
        driver, reg = self.runtime_manager.select_driver(target)
        if driver is None:
            return self._requeue_offline(conn, delivery, worker_id=worker_id, code="RUNTIME_OFFLINE", ts=ts)
        if not driver.capabilities().active_wake:
            return self._requeue_offline(conn, delivery, worker_id=worker_id, code="PASSIVE_RECEIVE_ONLY", ts=ts)
        if (driver.harness == "antigravity" and reg is None) or (driver.harness != "antigravity" and not driver.can_handle(target)):
            return self._requeue_offline(conn, delivery, worker_id=worker_id, code="RUNTIME_OFFLINE", ts=ts)

        runtime_id = reg.runtime_id if reg is not None else f"cli-{driver.harness}"
        runtime_epoch = reg.runtime_epoch if reg is not None else 1
        policy = load_comm_policy(conn, override=self.policy_override)
        # Generate 24B random reply_token in memory; persist ONLY its SHA-256 digest in SQLite.
        reply_token_plain, reply_token_hash = (
            generate_reply_token() if envelope.reply_policy == "reply_expected" else ("", "")
        )

        # Persist invocation + `submitted` BEFORE touching external host driver.
        try:
            with tx(conn):
                enforce_invocation_budget(conn, root_id=envelope.root_id, policy=policy, now_ms_val=ts)
                inv = allocate_invocation(
                    conn, delivery_id=delivery.delivery_id, runtime_id=runtime_id, runtime_epoch=runtime_epoch,
                    lead_name=lead_name, harness=driver.harness, session_id=eff_session or f"lead:{lead_name}",
                    reply_token_hash=reply_token_hash, now_ms_val=ts,
                )
                transition_delivery(
                    conn, delivery.delivery_id, expected_states=("claimed",), target_state="submitted",
                    claimed_by=worker_id, claim_epoch=delivery.claim_epoch, require_unexpired_claim=True, now_ms_val=ts,
                )
                inv = update_invocation_state(conn, inv.invocation_id, expected_states=("allocated",), target_state="submitted", now_ms_val=ts)
                if eff_session:
                    grant_worker_session(
                        conn, harness=driver.harness, session_id=eff_session, lead_name=lead_name,
                        invocation_id=inv.invocation_id, expires_at_ms=ts + 10 * 60 * 1000, now_ms_val=ts,
                    )
        except KernelError as exc:
            if exc.error_code == ERR_BUDGET_EXCEEDED:
                transition_delivery(
                    conn, delivery.delivery_id, expected_states=("claimed",), target_state="failed",
                    claimed_by=worker_id, claim_epoch=delivery.claim_epoch, last_error_code=ERR_BUDGET_EXCEEDED, now_ms_val=ts,
                )
                return {"deliveryId": delivery.delivery_id, "dispatched": False, "state": "failed", "reason": ERR_BUDGET_EXCEEDED}
            raise
        except sqlite3.IntegrityError:
            transition_delivery(
                conn, delivery.delivery_id, expected_states=("claimed",), target_state="queued",
                claimed_by=worker_id, claim_epoch=delivery.claim_epoch, next_attempt_at_ms=ts + 2_000,
                last_error_code="SESSION_BUSY", decrement_attempt=True, now_ms_val=ts,
            )
            return {"deliveryId": delivery.delivery_id, "dispatched": False, "state": "queued", "reason": "SESSION_BUSY"}

        inv_req = InvocationRequest(
            invocation_id=inv.invocation_id, delivery_id=delivery.delivery_id, message_id=envelope.message_id,
            request_id=envelope.correlation_id, lead_name=lead_name, harness=driver.harness, session_id=inv.session_id,
            prompt=format_agent_prompt(envelope, reply_token=reply_token_plain), project_id=eff_project, cwd=eff_cwd, runtime_id=runtime_id,
        )
        receipt = self.runtime_manager.submit(inv_req, target=target)
        return self._apply_runtime_receipt(conn, delivery, inv, envelope, receipt, worker_id=worker_id, now_ms_val=now_ms_val)

    def _apply_runtime_receipt(
        self, conn: sqlite3.Connection, delivery: Delivery, inv: Invocation, envelope: Envelope,
        receipt: SubmissionReceipt, *, worker_id: str, now_ms_val: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        if receipt.ok and receipt.state == "completed":
            if self._on_structured_completion is not None:
                self._on_structured_completion(conn, inv, delivery, envelope, receipt)
            else:
                with tx(conn):
                    update_invocation_state(conn, inv.invocation_id, expected_states=("submitted", "running"), target_state="completed", now_ms_val=ts)
                    transition_delivery(
                        conn, delivery.delivery_id, expected_states=("submitted", "accepted"), target_state="completed",
                        claimed_by=worker_id, claim_epoch=delivery.claim_epoch, now_ms_val=ts,
                    )
                    revoke_worker_session(conn, inv.invocation_id)
            return {"deliveryId": delivery.delivery_id, "invocationId": inv.invocation_id, "dispatched": True, "state": "completed"}

        if receipt.ok and receipt.state == "accepted":
            with tx(conn):
                update_invocation_state(
                    conn, inv.invocation_id, expected_states=("submitted",), target_state="running",
                    host_turn_id=receipt.host_turn_id or None, now_ms_val=ts,
                )
                transition_delivery(
                    conn, delivery.delivery_id, expected_states=("submitted",), target_state="accepted",
                    claimed_by=worker_id, claim_epoch=delivery.claim_epoch, now_ms_val=ts,
                )
            return {"deliveryId": delivery.delivery_id, "invocationId": inv.invocation_id, "dispatched": True, "state": "accepted"}

        if receipt.state == "unknown":
            with tx(conn):
                update_invocation_state(conn, inv.invocation_id, expected_states=("submitted",), target_state="unknown", now_ms_val=ts)
                transition_delivery(
                    conn, delivery.delivery_id, expected_states=("submitted",), target_state="unknown",
                    claimed_by=worker_id, claim_epoch=delivery.claim_epoch,
                    last_error_code=receipt.error_code or "SUBMIT_UNCERTAIN", now_ms_val=ts,
                )
            return {"deliveryId": delivery.delivery_id, "invocationId": inv.invocation_id, "dispatched": False, "state": "unknown"}

        if receipt.state == "queued":
            with tx(conn):
                update_invocation_state(conn, inv.invocation_id, expected_states=("submitted",), target_state="cancelled", now_ms_val=ts)
                revoke_worker_session(conn, inv.invocation_id)
                transition_delivery(
                    conn, delivery.delivery_id, expected_states=("submitted",), target_state="queued",
                    claimed_by=worker_id, claim_epoch=delivery.claim_epoch, next_attempt_at_ms=ts + 1_000,
                    last_error_code=receipt.error_code or "RUNTIME_OFFLINE", decrement_attempt=True, now_ms_val=ts,
                )
            return {"deliveryId": delivery.delivery_id, "dispatched": False, "state": "queued", "reason": receipt.error_code or "RUNTIME_OFFLINE"}

        exhausted = delivery.attempt_count >= self.max_attempts or receipt.state == "failed"
        next_st = "failed" if exhausted else "retry_wait"
        with tx(conn):
            update_invocation_state(conn, inv.invocation_id, expected_states=("submitted",), target_state="failed", now_ms_val=ts)
            revoke_worker_session(conn, inv.invocation_id)
            transition_delivery(
                conn, delivery.delivery_id, expected_states=("submitted",), target_state=next_st,
                claimed_by=worker_id, claim_epoch=delivery.claim_epoch,
                next_attempt_at_ms=(ts + _compute_backoff_ms(delivery.attempt_count)) if next_st == "retry_wait" else None,
                last_error_code=receipt.error_code or "RUNTIME_ERROR", now_ms_val=ts,
            )
        return {"deliveryId": delivery.delivery_id, "invocationId": inv.invocation_id, "dispatched": False, "state": next_st}

    def _dispatch_to_channel(
        self, conn: sqlite3.Connection, delivery: Delivery, envelope: Envelope,
        *, worker_id: str, now_ms_val: int | None = None,
    ) -> dict[str, Any]:
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        route = dict(delivery.route or {})
        channel_id = str(route.get("channelId") or "").strip()
        if not channel_id:
            ep = Endpoint.parse(delivery.target_endpoint)
            channel_id = ep.identifier.split(":", 1)[0] if ep.kind == "user" else ep.identifier

        channel = get_channel(conn, channel_id)
        if channel is None or not channel.enabled:
            transition_delivery(
                conn, delivery.delivery_id, expected_states=("claimed",), target_state="failed",
                claimed_by=worker_id, claim_epoch=delivery.claim_epoch, last_error_code=ERR_CHANNEL_NOT_FOUND, now_ms_val=ts,
            )
            return {"deliveryId": delivery.delivery_id, "dispatched": False, "state": "failed", "reason": ERR_CHANNEL_NOT_FOUND}

        if delivery.binding_id:
            binding = get_binding(conn, delivery.binding_id)
            if binding is None or not binding.enabled:
                transition_delivery(
                    conn, delivery.delivery_id, expected_states=("claimed",), target_state="failed",
                    claimed_by=worker_id, claim_epoch=delivery.claim_epoch, last_error_code=ERR_BINDING_REVOKED, now_ms_val=ts,
                )
                return {"deliveryId": delivery.delivery_id, "dispatched": False, "state": "failed", "reason": ERR_BINDING_REVOKED}

        transition_delivery(
            conn, delivery.delivery_id, expected_states=("claimed",), target_state="submitted",
            claimed_by=worker_id, claim_epoch=delivery.claim_epoch, require_unexpired_claim=True, now_ms_val=ts,
        )
        receipt = self.channel_deliverer.deliver(conn, self.home, channel, delivery, envelope, route)
        if receipt.ok:
            target_st = "accepted" if receipt.state == "accepted" else "completed"
            transition_delivery(
                conn, delivery.delivery_id, expected_states=("submitted",), target_state=target_st,
                claimed_by=worker_id, claim_epoch=delivery.claim_epoch,
                provider_message_id=receipt.provider_message_id, now_ms_val=ts,
            )
            return {"deliveryId": delivery.delivery_id, "dispatched": True, "state": target_st, "providerMessageId": receipt.provider_message_id}

        if receipt.state == "unknown":
            transition_delivery(
                conn, delivery.delivery_id, expected_states=("submitted",), target_state="unknown",
                claimed_by=worker_id, claim_epoch=delivery.claim_epoch,
                last_error_code=receipt.error_code or "CHANNEL_UNCERTAIN", now_ms_val=ts,
            )
            return {"deliveryId": delivery.delivery_id, "dispatched": False, "state": "unknown"}

        exhausted = delivery.attempt_count >= self.max_attempts or receipt.state == "failed"
        next_st = "failed" if exhausted else "retry_wait"
        transition_delivery(
            conn, delivery.delivery_id, expected_states=("submitted",), target_state=next_st,
            claimed_by=worker_id, claim_epoch=delivery.claim_epoch,
            next_attempt_at_ms=(ts + _compute_backoff_ms(delivery.attempt_count, retry_after_ms=receipt.retry_after_ms)) if next_st == "retry_wait" else None,
            last_error_code=receipt.error_code or "CHANNEL_ERROR", now_ms_val=ts,
        )
        return {"deliveryId": delivery.delivery_id, "dispatched": False, "state": next_st}

    def _mark_reconciled_completed(
        self, conn: sqlite3.Connection, inv: Invocation, delivery: Delivery, ts: int,
    ) -> None:
        with tx(conn):
            update_invocation_state(conn, inv.invocation_id, expected_states=(inv.state,), target_state="completed", now_ms_val=ts)
            revoke_worker_session(conn, inv.invocation_id)
            if delivery.state in ("unknown", "submitted", "accepted"):
                transition_delivery(conn, delivery.delivery_id, expected_states=(delivery.state,), target_state="completed", now_ms_val=ts)

    def _mark_reconciled_failed(
        self, conn: sqlite3.Connection, inv: Invocation, delivery: Delivery, err_code: str, ts: int,
    ) -> None:
        with tx(conn):
            update_invocation_state(conn, inv.invocation_id, expected_states=(inv.state,), target_state="failed", now_ms_val=ts)
            revoke_worker_session(conn, inv.invocation_id)
            if delivery.state in ("unknown", "submitted", "accepted"):
                transition_delivery(
                    conn, delivery.delivery_id, expected_states=(delivery.state,),
                    target_state="failed", last_error_code=err_code, now_ms_val=ts,
                )

    def reconcile_stale(self, conn: sqlite3.Connection, *, now_ms_val: int | None = None) -> dict[str, int]:
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        reclaimed = reconciled_running = reconciled_requeued = reconciled_completed = reconciled_failed = 0

        expired_rts = self.runtime_manager.registry.prune_expired(now_ms_val=ts)
        for rid in expired_rts:
            mark_runtime_state(conn, rid, "expired", now_ms_val=ts)

        for d in list_deliveries(conn, state="claimed", limit=200):
            if d.claim_expires_at_ms is not None and d.claim_expires_at_ms <= ts:
                try:
                    transition_delivery(
                        conn, d.delivery_id, expected_states=("claimed",), target_state="queued",
                        claim_epoch=d.claim_epoch, next_attempt_at_ms=ts, last_error_code="CLAIM_EXPIRED", now_ms_val=ts,
                    )
                    reclaimed += 1
                except KernelError:
                    pass

        active_invs: list[Invocation] = []
        for active_state in ("unknown", "running", "submitted", "allocated"):
            active_invs.extend(list_invocations(conn, state=active_state, limit=200))

        for inv in active_invs:
            delivery = get_delivery(conn, inv.delivery_id)
            if delivery is None:
                continue
            ref_ts = int(inv.heartbeat_at_ms or inv.started_at_ms)
            age_ms = max(0, ts - ref_ts)
            st = self.runtime_manager.reconcile(
                inv.harness, inv.invocation_id,
                session_id=inv.session_id, runtime_id=inv.runtime_id, runtime_epoch=inv.runtime_epoch,
            )
            try:
                if st.state == "running" and age_ms < self.invocation_ttl_ms:
                    if inv.state == "unknown":
                        with tx(conn):
                            update_invocation_state(conn, inv.invocation_id, expected_states=("unknown",), target_state="running", now_ms_val=ts)
                            if delivery.state == "unknown":
                                transition_delivery(conn, delivery.delivery_id, expected_states=("unknown",), target_state="accepted", now_ms_val=ts)
                        reconciled_running += 1
                elif st.state == "not_found":
                    with tx(conn):
                        update_invocation_state(conn, inv.invocation_id, expected_states=(inv.state,), target_state="cancelled", now_ms_val=ts)
                        revoke_worker_session(conn, inv.invocation_id)
                        if delivery.state in ("unknown", "submitted", "accepted"):
                            transition_delivery(
                                conn, delivery.delivery_id, expected_states=(delivery.state,),
                                target_state="queued", next_attempt_at_ms=ts, now_ms_val=ts,
                            )
                    reconciled_requeued += 1
                elif st.state == "completed":
                    env = get_message(conn, delivery.message_id)
                    if env is not None and self._on_structured_completion is not None and st.reply_text:
                        self._on_structured_completion(conn, inv, delivery, env, SubmissionReceipt(ok=True, state="completed", reply_text=st.reply_text))
                    else:
                        self._mark_reconciled_completed(conn, inv, delivery, ts)
                    reconciled_completed += 1
                elif st.state == "idle" and age_ms >= self.idle_grace_ms:
                    env = get_message(conn, delivery.message_id)
                    if env is not None and env.reply_policy == "no_reply":
                        self._mark_reconciled_completed(conn, inv, delivery, ts)
                        reconciled_completed += 1
                    else:
                        err_code = "INVOCATION_TIMEOUT" if age_ms >= self.invocation_ttl_ms else "INVOCATION_ORPHANED"
                        self._mark_reconciled_failed(conn, inv, delivery, err_code, ts)
                        reconciled_failed += 1
                elif st.state == "failed" or st.state == "runtime_lost" or age_ms >= self.invocation_ttl_ms:
                    err_code = (
                        "INVOCATION_TIMEOUT" if age_ms >= self.invocation_ttl_ms
                        else ("RECONCILE_FAILED" if st.state == "failed" else "INVOCATION_ORPHANED")
                    )
                    self._mark_reconciled_failed(conn, inv, delivery, err_code, ts)
                    reconciled_failed += 1
            except KernelError:
                # Concurrent reply()/complete() won the CAS race on this item; continue reconciling the rest.
                continue

        return {
            "expiredRuntimes": len(expired_rts), "reclaimedClaims": reclaimed,
            "expiredDeliveries": expire_overdue_deliveries(conn, now_ms_val=ts),
            "reconciledRunning": reconciled_running, "reconciledRequeued": reconciled_requeued,
            "reconciledCompleted": reconciled_completed, "reconciledFailed": reconciled_failed,
        }


__all__ = [
    "ChannelDeliverer", "ChannelDeliveryReceipt", "CustomChannelHandler",
    "DEFAULT_MAX_DELIVERY_ATTEMPTS", "MessageDispatcher", "PluginChannelDeliverer",
    "build_channel_destination", "format_agent_prompt",
]
