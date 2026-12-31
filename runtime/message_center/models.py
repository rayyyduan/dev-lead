"""Message Center domain models, enums, error codes, and typed request/receipt DTOs.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass, field
from typing import Any

from core.errors import KernelError
from core.utils import jdumps

# Stable machine-readable Message Center error codes (usable with `KernelError`).
ERR_AMBIGUOUS_ROUTE = "AMBIGUOUS_ROUTE"
ERR_NO_ROUTE = "NO_ROUTE"
ERR_UNAUTHORIZED = "UNAUTHORIZED"
ERR_FORBIDDEN_ACTOR = "FORBIDDEN_ACTOR"
ERR_ECHO_LOOP = "ECHO_LOOP"
ERR_BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
ERR_CYCLE_DETECTED = "CYCLE_DETECTED"
ERR_REPLY_NOT_ALLOWED = "REPLY_NOT_ALLOWED"
ERR_DUPLICATE_TERMINAL = "DUPLICATE_TERMINAL"
ERR_SESSION_MISMATCH = "SESSION_MISMATCH"
ERR_EPOCH_MISMATCH = "EPOCH_MISMATCH"
ERR_RUNTIME_OFFLINE = "RUNTIME_OFFLINE"
ERR_CHANNEL_NOT_FOUND = "CHANNEL_NOT_FOUND"
ERR_BINDING_REVOKED = "BINDING_REVOKED"
ERR_PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
ERR_INVALID_MESSAGE = "INVALID_MESSAGE"

MESSAGE_KINDS: tuple[str, ...] = (
    "chat.request",
    "chat.reply",
    "card.action",
    "lead.consult",
    "lead.report",
    "task.dispatch",
    "task.handoff",
    "task.progress",
    "task.result",
    "decision.submit",
    "notification",
    "system.receipt",
)
VALID_MESSAGE_KINDS = frozenset(MESSAGE_KINDS)

DELIVERY_STATES: tuple[str, ...] = (
    "queued",
    "claimed",
    "submitted",
    "accepted",
    "completed",
    "retry_wait",
    "unknown",
    "failed",
    "expired",
    "cancelled",
)
TERMINAL_DELIVERY_STATES = frozenset({"completed", "failed", "expired", "cancelled"})

INVOCATION_STATES: tuple[str, ...] = (
    "allocated",
    "submitted",
    "running",
    "completed",
    "failed",
    "unknown",
    "cancelled",
)
ACTIVE_INVOCATION_STATES = frozenset({"allocated", "submitted", "running", "unknown"})

REPLY_POLICIES: tuple[str, ...] = ("no_reply", "reply_expected")
BINDING_DIRECTIONS: tuple[str, ...] = ("inbound", "outbound", "both")
THREAD_STATES: tuple[str, ...] = ("open", "closed", "archived")

# Message kinds that MUST NOT automatically wake an Agent runtime.
NON_WAKE_KINDS = frozenset({"system.receipt", "notification"})
# Kinds whose default reply_policy is `no_reply`.
DEFAULT_NO_REPLY_KINDS = frozenset({"chat.reply", "task.result", "task.progress", "notification", "system.receipt"})
# Kinds considered formal replies (allowed to consume reserved reply quota at max_hop).
FORMAL_REPLY_KINDS = frozenset({"chat.reply", "task.result", "lead.report"})

# Default anti-infinite-loop budgets (configurable via `meta_kv['mc.policy']`).
DEFAULT_MAX_HOP = 4
DEFAULT_MAX_ROOT_MESSAGES = 32
DEFAULT_MAX_ROOT_INVOCATIONS = 12
DEFAULT_MAX_PAIR_PER_MIN = 10
DEFAULT_CONSULT_TTL_MS = 10 * 60 * 1000
DEFAULT_CHAT_TTL_MS = 24 * 60 * 60 * 1000
DEFAULT_DELIVERY_TTL_MS = 30_000
MAX_FRAME_BYTES = 1024 * 1024  # 1 MiB hard cap
MAX_INBOUND_ID_LENGTH = 256
VALID_CONVERSATION_TYPES = frozenset({"direct", "single", "group", "channel", "thread"})
VALID_HTTP_BRIDGE_CHAT_TYPES = frozenset({"single", "group", "direct"})

_CROSS_HOST_RE = re.compile(r"^devlead://([^/]+)/([^/]+)/(.+)$")


def sanitize_inbound_id(raw: Any, *, field: str, max_len: int = MAX_INBOUND_ID_LENGTH) -> str:
    """Validate and strip an optional inbound identifier; rejects non-strings, control chars, and oversized values."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise KernelError(ERR_INVALID_MESSAGE, f"Invalid {field}: expected string.")
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if len(cleaned) > max_len or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise KernelError(
            ERR_INVALID_MESSAGE,
            f"Invalid {field}: exceeds length limit ({max_len}) or contains control characters.",
        )
    return cleaned


def normalize_chat_type(
    raw: Any,
    *,
    field: str = "chattype",
    allowed: frozenset[str] = VALID_CONVERSATION_TYPES,
) -> str:
    """Validate and normalize an optional conversation/chat type against an explicit allowlist."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise KernelError(ERR_INVALID_MESSAGE, f"Invalid {field}: expected string.")
    cleaned = raw.strip().lower()
    if not cleaned:
        return ""
    if len(cleaned) > 32 or cleaned not in allowed:
        raise KernelError(ERR_INVALID_MESSAGE, f"Invalid {field}: unsupported chat type {cleaned!r}.")
    return cleaned


def parse_is_owner_flag(raw: Any) -> bool:
    """Fail-Closed strict boolean parser for `is_owner` (only exact `True` returns True)."""
    return isinstance(raw, bool) and raw is True


def extract_is_owner_flag(
    *mappings: dict[str, Any] | None,
    explicit: Any = None,
    has_explicit: bool = False,
) -> bool:
    """Resolve `is_owner` strictly Fail-Closed across explicit field and metadata mappings."""
    found = False
    if has_explicit:
        found = True
        if not parse_is_owner_flag(explicit):
            return False
    for mapping in mappings:
        if not isinstance(mapping, dict):
            continue
        for key in ("is_owner", "isOwner"):
            if key in mapping:
                found = True
                if not parse_is_owner_flag(mapping.get(key)):
                    return False
    return found


def normalize_inbound_attachments(raw: Any) -> list[dict[str, Any]]:
    """Normalize optional inbound attachment descriptors without fabricating local paths."""
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        if "from_owner" in entry:
            entry["from_owner"] = parse_is_owner_flag(entry.get("from_owner"))
        if "skipped" in entry:
            entry["skipped"] = isinstance(entry.get("skipped"), bool) and entry.get("skipped") is True
        if entry.get("skipped") is True:
            for path_key in ("path", "local_path", "localPath", "file_path", "filePath"):
                if path_key in entry and not str(entry.get(path_key) or "").strip():
                    entry.pop(path_key, None)
        out.append(entry)
    return out


def compute_payload_hash(content: dict[str, Any]) -> str:
    return hashlib.sha256(jdumps(content).encode("utf-8")).hexdigest()[:32]


def hash_reply_token(token: str) -> str:
    clean = str(token or "").strip()
    if not clean:
        return ""
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def generate_reply_token() -> tuple[str, str]:
    """Generate a 24-byte random one-time invocation reply token and its SHA-256 hex digest."""
    plaintext = secrets.token_hex(24)
    return plaintext, hash_reply_token(plaintext)


@dataclass(frozen=True)
class Endpoint:
    """Typed logical communication address (`lead:<name>`, `channel:<id>`, `user:<ch>:<uid>`, `system:<name>`)."""

    kind: str
    identifier: str
    host: str = ""

    @classmethod
    def lead(cls, name: str, *, host: str = "") -> "Endpoint":
        return cls(kind="lead", identifier=str(name).strip(), host=str(host or "").strip())

    @classmethod
    def channel(cls, channel_id: str, *, host: str = "") -> "Endpoint":
        return cls(kind="channel", identifier=str(channel_id).strip(), host=str(host or "").strip())

    @classmethod
    def user(cls, channel_id: str, user_id: str) -> "Endpoint":
        return cls(kind="user", identifier=f"{str(channel_id).strip()}:{str(user_id).strip()}")

    @classmethod
    def system(cls, name: str) -> "Endpoint":
        return cls(kind="system", identifier=str(name).strip())

    @classmethod
    def parse(cls, raw: str) -> "Endpoint":
        text = str(raw or "").strip()
        if not text:
            raise ValueError("Endpoint must not be empty")
        m_host = _CROSS_HOST_RE.match(text)
        if m_host:
            return cls(kind=m_host.group(2).strip(), identifier=m_host.group(3).strip(), host=m_host.group(1).strip())
        if ":" not in text:
            return cls(kind="lead", identifier=text)
        kind, rest = text.split(":", 1)
        clean_kind = kind.strip().lower()
        clean_id = rest.strip()
        if clean_kind not in ("lead", "channel", "user", "system") or not clean_id:
            raise ValueError(f"Invalid endpoint: {raw!r}")
        return cls(kind=clean_kind, identifier=clean_id)

    def format(self) -> str:
        if self.host:
            return f"devlead://{self.host}/{self.kind}/{self.identifier}"
        return f"{self.kind}:{self.identifier}"

    def __str__(self) -> str:
        return self.format()


@dataclass(frozen=True)
class Channel:
    channel_id: str
    plugin_id: str
    account_ref: str
    enabled: bool = True
    config: dict[str, Any] = field(default_factory=dict)
    revision: int = 1
    created_at_ms: int = 0
    updated_at_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "channelId": self.channel_id,
            "pluginId": self.plugin_id,
            "accountRef": self.account_ref,
            "enabled": self.enabled,
            "config": dict(self.config),
            "revision": self.revision,
            "createdAtMs": self.created_at_ms,
            "updatedAtMs": self.updated_at_ms,
        }


@dataclass(frozen=True)
class Binding:
    binding_id: str
    channel_id: str
    lead_name: str
    direction: str = "both"
    priority: int = 100
    match: dict[str, Any] = field(default_factory=dict)
    policy: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    revision: int = 1
    created_at_ms: int = 0
    updated_at_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "bindingId": self.binding_id,
            "channelId": self.channel_id,
            "leadName": self.lead_name,
            "direction": self.direction,
            "priority": self.priority,
            "match": dict(self.match),
            "policy": dict(self.policy),
            "enabled": self.enabled,
            "revision": self.revision,
            "createdAtMs": self.created_at_ms,
            "updatedAtMs": self.updated_at_ms,
        }


@dataclass(frozen=True)
class Thread:
    thread_id: str
    lead_name: str
    origin_endpoint: str
    channel_id: str | None
    conversation_key: str
    participant_key: str
    harness: str | None = None
    session_id: str | None = None
    state: str = "open"
    created_at_ms: int = 0
    updated_at_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "threadId": self.thread_id,
            "leadName": self.lead_name,
            "originEndpoint": self.origin_endpoint,
            "channelId": self.channel_id,
            "conversationKey": self.conversation_key,
            "participantKey": self.participant_key,
            "harness": self.harness,
            "sessionId": self.session_id,
            "state": self.state,
            "createdAtMs": self.created_at_ms,
            "updatedAtMs": self.updated_at_ms,
        }


@dataclass(frozen=True)
class Envelope:
    message_id: str
    thread_id: str
    root_id: str
    correlation_id: str
    causation_id: str | None
    in_reply_to: str | None
    kind: str
    sender_endpoint: str
    target_endpoint: str
    content: dict[str, Any]
    origin: dict[str, Any] = field(default_factory=dict)
    reply_route: dict[str, Any] = field(default_factory=dict)
    source_namespace: str = "local"
    idempotency_key: str = ""
    payload_hash: str = ""
    reply_policy: str = "reply_expected"
    hop: int = 0
    task_id: str | None = None
    decision_id: str | None = None
    created_at_ms: int = 0
    expires_at_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "messageId": self.message_id,
            "threadId": self.thread_id,
            "rootId": self.root_id,
            "correlationId": self.correlation_id,
            "causationId": self.causation_id,
            "inReplyTo": self.in_reply_to,
            "kind": self.kind,
            "from": self.sender_endpoint,
            "to": self.target_endpoint,
            "content": dict(self.content),
            "origin": dict(self.origin),
            "replyRoute": dict(self.reply_route),
            "sourceNamespace": self.source_namespace,
            "idempotencyKey": self.idempotency_key,
            "payloadHash": self.payload_hash,
            "replyPolicy": self.reply_policy,
            "hop": self.hop,
            "taskId": self.task_id,
            "decisionId": self.decision_id,
            "createdAtMs": self.created_at_ms,
            "expiresAtMs": self.expires_at_ms,
        }


@dataclass(frozen=True)
class Delivery:
    delivery_id: str
    message_id: str
    target_endpoint: str
    destination_key: str
    binding_id: str | None
    binding_revision: int | None
    route: dict[str, Any]
    state: str = "queued"
    attempt_count: int = 0
    next_attempt_at_ms: int = 0
    claimed_by: str | None = None
    claim_epoch: int = 0
    claim_expires_at_ms: int | None = None
    provider_message_id: str | None = None
    last_error_code: str | None = None
    created_at_ms: int = 0
    updated_at_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "deliveryId": self.delivery_id,
            "messageId": self.message_id,
            "targetEndpoint": self.target_endpoint,
            "destinationKey": self.destination_key,
            "bindingId": self.binding_id,
            "bindingRevision": self.binding_revision,
            "route": dict(self.route),
            "state": self.state,
            "attemptCount": self.attempt_count,
            "nextAttemptAtMs": self.next_attempt_at_ms,
            "claimedBy": self.claimed_by,
            "claimEpoch": self.claim_epoch,
            "claimExpiresAtMs": self.claim_expires_at_ms,
            "providerMessageId": self.provider_message_id,
            "lastErrorCode": self.last_error_code,
            "createdAtMs": self.created_at_ms,
            "updatedAtMs": self.updated_at_ms,
        }


@dataclass(frozen=True)
class Invocation:
    invocation_id: str
    delivery_id: str
    attempt: int
    runtime_id: str
    runtime_epoch: int
    lead_name: str
    harness: str
    session_id: str
    host_turn_id: str | None = None
    state: str = "allocated"
    result_message_id: str | None = None
    started_at_ms: int = 0
    heartbeat_at_ms: int | None = None
    finished_at_ms: int | None = None
    reply_token_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "invocationId": self.invocation_id,
            "deliveryId": self.delivery_id,
            "attempt": self.attempt,
            "runtimeId": self.runtime_id,
            "runtimeEpoch": self.runtime_epoch,
            "leadName": self.lead_name,
            "harness": self.harness,
            "sessionId": self.session_id,
            "hostTurnId": self.host_turn_id,
            "state": self.state,
            "resultMessageId": self.result_message_id,
            "startedAtMs": self.started_at_ms,
            "heartbeatAtMs": self.heartbeat_at_ms,
            "finishedAtMs": self.finished_at_ms,
        }


@dataclass(frozen=True)
class ActorContext:
    """Verified caller identity constructed by Center/MCP/Hook/Runtime/Gateway — never self-asserted."""

    actor_type: str  # channel_gateway | lead_session | runtime | admin | system
    authenticated: bool = False
    lead_name: str = ""
    harness: str = ""
    session_id: str = ""
    invocation_id: str = ""
    channel_id: str = ""
    runtime_id: str = ""
    runtime_epoch: int = 0
    permissions: tuple[str, ...] = ()

    def endpoint(self) -> str:
        if self.actor_type == "lead_session" and self.lead_name:
            return Endpoint.lead(self.lead_name).format()
        if self.actor_type == "channel_gateway" and self.channel_id:
            return Endpoint.channel(self.channel_id).format()
        if self.actor_type == "runtime" and self.runtime_id:
            return Endpoint.system(f"runtime:{self.runtime_id}").format()
        return Endpoint.system(self.actor_type or "unknown").format()


@dataclass(frozen=True)
class InboundEvent:
    channel_id: str
    external_message_id: str
    conversation_id: str
    sender_id: str
    text: str
    sender_type: str = "human"
    conversation_type: str = "direct"
    external_thread_id: str | None = None
    reply_to_external_id: str | None = None
    event_type: str = "message"
    account_id: str = ""
    explicit_lead: str = ""
    timestamp_ms: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    is_owner: bool | None = None
    attachments: tuple[dict[str, Any], ...] = ()
    quote: Any = None
    conversation_label: str = ""
    is_mention: bool | None = None
    trigger: str = ""
    sender_name: str = ""
    schema_version: str = ""

    @property
    def providerMessageId(self) -> str:
        return str((self.metadata or {}).get("providerMessageId") or self.external_message_id or "")

    @property
    def isMention(self) -> bool | None:
        return self.is_mention

    @property
    def schemaVersion(self) -> str:
        return str(self.schema_version or (self.metadata or {}).get("schemaVersion") or "")


@dataclass(frozen=True)
class SendRequest:
    to_lead: str
    kind: str = "lead.consult"
    text: str = ""
    reply_policy: str | None = None
    idempotency_key: str = ""
    thread_id: str | None = None
    causation_id: str | None = None
    root_id: str | None = None
    task_id: str | None = None
    decision_id: str | None = None
    expires_in_ms: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReplyRequest:
    request_id: str
    text: str
    kind: str = "chat.reply"
    invocation_id: str = ""
    reply_token: str = ""
    idempotency_key: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InvocationResult:
    invocation_id: str
    ok: bool = True
    text: str = ""
    error_code: str = ""
    error: str = ""
    runtime_epoch: int | None = None
    host_turn_id: str = ""
    idempotency_key: str = ""


@dataclass(frozen=True)
class ResolvedRoute:
    lead_name: str
    binding: Binding
    reason: str  # dedicated | thread_sticky | prefix | default
    clean_text: str
    sticky_thread_id: str | None = None


@dataclass(frozen=True)
class IngestReceipt:
    ok: bool
    message_id: str
    thread_id: str
    delivery_id: str
    correlation_id: str
    lead_name: str
    state: str
    deduplicated: bool = False
    route_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "messageId": self.message_id,
            "threadId": self.thread_id,
            "deliveryId": self.delivery_id,
            "correlationId": self.correlation_id,
            "leadName": self.lead_name,
            "state": self.state,
            "deduplicated": self.deduplicated,
            "routeReason": self.route_reason,
        }


@dataclass(frozen=True)
class SendReceipt:
    ok: bool
    message_id: str
    thread_id: str
    delivery_id: str
    correlation_id: str
    root_id: str
    state: str
    deduplicated: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "messageId": self.message_id,
            "threadId": self.thread_id,
            "deliveryId": self.delivery_id,
            "correlationId": self.correlation_id,
            "rootId": self.root_id,
            "state": self.state,
            "deduplicated": self.deduplicated,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CompletionReceipt:
    ok: bool
    invocation_id: str
    delivery_id: str
    state: str
    result_message_id: str | None = None
    outbound_delivery_id: str | None = None
    deduplicated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "invocationId": self.invocation_id,
            "deliveryId": self.delivery_id,
            "state": self.state,
            "resultMessageId": self.result_message_id,
            "outboundDeliveryId": self.outbound_delivery_id,
            "deduplicated": self.deduplicated,
        }


@dataclass(frozen=True)
class MessageStatus:
    envelope: Envelope
    deliveries: tuple[Delivery, ...]
    invocations: tuple[Invocation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "envelope": self.envelope.to_dict(),
            "deliveries": [d.to_dict() for d in self.deliveries],
            "invocations": [i.to_dict() for i in self.invocations],
        }


__all__ = [
    "ACTIVE_INVOCATION_STATES", "ActorContext", "BINDING_DIRECTIONS", "Binding", "Channel",
    "CompletionReceipt", "DEFAULT_CHAT_TTL_MS", "DEFAULT_CONSULT_TTL_MS", "DEFAULT_DELIVERY_TTL_MS",
    "DEFAULT_MAX_HOP", "DEFAULT_MAX_PAIR_PER_MIN", "DEFAULT_MAX_ROOT_INVOCATIONS", "DEFAULT_MAX_ROOT_MESSAGES",
    "DEFAULT_NO_REPLY_KINDS", "DELIVERY_STATES", "Delivery", "ERR_AMBIGUOUS_ROUTE", "ERR_BINDING_REVOKED",
    "ERR_BUDGET_EXCEEDED", "ERR_CHANNEL_NOT_FOUND", "ERR_CYCLE_DETECTED", "ERR_DUPLICATE_TERMINAL",
    "ERR_ECHO_LOOP", "ERR_EPOCH_MISMATCH", "ERR_FORBIDDEN_ACTOR", "ERR_INVALID_MESSAGE", "ERR_NO_ROUTE",
    "ERR_PAYLOAD_TOO_LARGE", "ERR_REPLY_NOT_ALLOWED", "ERR_RUNTIME_OFFLINE", "ERR_SESSION_MISMATCH",
    "ERR_UNAUTHORIZED", "Endpoint", "Envelope", "FORMAL_REPLY_KINDS", "INVOCATION_STATES", "InboundEvent",
    "IngestReceipt", "Invocation", "InvocationResult", "MAX_FRAME_BYTES", "MAX_INBOUND_ID_LENGTH",
    "MESSAGE_KINDS", "MessageStatus", "NON_WAKE_KINDS", "REPLY_POLICIES", "ReplyRequest", "ResolvedRoute",
    "SendReceipt", "SendRequest", "TERMINAL_DELIVERY_STATES", "THREAD_STATES", "Thread",
    "VALID_CONVERSATION_TYPES", "VALID_HTTP_BRIDGE_CHAT_TYPES", "VALID_MESSAGE_KINDS",
    "compute_payload_hash", "extract_is_owner_flag", "generate_reply_token", "hash_reply_token",
    "normalize_chat_type", "normalize_inbound_attachments", "parse_is_owner_flag", "sanitize_inbound_id",
]
