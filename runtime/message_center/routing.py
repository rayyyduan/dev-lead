"""M:N Channel Binding Router, 5-layer Echo Loop Guard, Inter-Lead Policy, and Causal Budget Enforcer.

Routing precedence (Fail-Closed, never falls back to a hardcoded global lead):
  1. Dedicated bot binding (`match.dedicated == True` or `channel.config.dedicated == True`)
  2. Thread stickiness (reply-to external message, explicit external thread, or open conversation thread)
  3. Explicit `@lead` / alias prefix
  4. Explicit default binding on the channel

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from core.errors import KernelError
from core.store import get_instance
from core.store_comms import get_meta, set_meta
from core.utils import ROLE_META, jdumps, jloads, now_ms

from .models import (
    DEFAULT_MAX_HOP,
    DEFAULT_MAX_PAIR_PER_MIN,
    DEFAULT_MAX_ROOT_INVOCATIONS,
    DEFAULT_MAX_ROOT_MESSAGES,
    ERR_AMBIGUOUS_ROUTE,
    ERR_BUDGET_EXCEEDED,
    ERR_CYCLE_DETECTED,
    ERR_ECHO_LOOP,
    ERR_FORBIDDEN_ACTOR,
    ERR_NO_ROUTE,
    ERR_REPLY_NOT_ALLOWED,
    FORMAL_REPLY_KINDS,
    ActorContext,
    Binding,
    Channel,
    Envelope,
    InboundEvent,
    ResolvedRoute,
)
from .store import (
    check_and_increment_budget,
    find_latest_channel_thread,
    find_thread_by_external_message,
    get_root_chain_edges,
    has_provider_message_id,
    list_bindings,
)

MC_POLICY_META_KEY = "mc.policy"

_PREFIX_MENTION_RE = re.compile(r"^\s*@([A-Za-z0-9_\-\u4e00-\u9fff]+)(?:[\s:：,，]+(.*))?$", re.DOTALL)


def extract_mention_prefix(text: str) -> tuple[str | None, str]:
    """Parse leading `@lead` / `@alias` mention; returns `(mention_token, remaining_text)`."""
    raw = str(text or "")
    m = _PREFIX_MENTION_RE.match(raw)
    if not m:
        return None, raw.strip()
    token = m.group(1).strip()
    rest = str(m.group(2) or "").strip()
    return token, rest


def build_inbound_idempotency_key(channel: Channel, event: InboundEvent) -> tuple[str, str]:
    """Layer 2 Echo Loop key: deterministic `(source_namespace, idempotency_key)`."""
    acc = str(event.account_id or channel.account_ref or "default").strip()
    ev_type = str(event.event_type or "message").strip().lower()
    ext_id = str(event.external_message_id or "").strip()
    ns = f"channel:{channel.channel_id}:{acc}"
    key = f"{ev_type}:{ext_id}"
    return ns, key


def check_echo_loop(conn: sqlite3.Connection, channel: Channel, event: InboundEvent) -> None:
    """Enforce 5-layer Echo Loop protection (Layer 2 DB uniqueness is enforced in ingest tx)."""
    cfg = channel.config or {}

    # Layer 1: Inbound identity filter — drop self/bot sender unless explicitly allowlisted.
    sender_type = str(event.sender_type or "human").strip().lower()
    allowed_bots = {str(b).strip() for b in (cfg.get("allowedBotIds") or ()) if str(b).strip()}
    self_ids = {str(s).strip() for s in (cfg.get("selfSenderIds") or ()) if str(s).strip()}
    if cfg.get("botId"):
        self_ids.add(str(cfg["botId"]).strip())
    if sender_type == "self" or (event.sender_id and event.sender_id in self_ids):
        raise KernelError(
            ERR_ECHO_LOOP,
            f"Layer-1 echo guard rejected self sender {event.sender_id!r} on channel {channel.channel_id}.",
            details={"layer": 1, "channelId": channel.channel_id},
        )
    if sender_type == "bot" and event.sender_id not in allowed_bots:
        raise KernelError(
            ERR_ECHO_LOOP,
            f"Layer-1 echo guard rejected unauthorized bot sender {event.sender_id!r}.",
            details={"layer": 1, "channelId": channel.channel_id},
        )

    # Layer 4: Explicit event direction — receipts & outbound delivery frames never enter chat routing.
    ev_type = str(event.event_type or "message").strip().lower()
    meta_op = str((event.metadata or {}).get("op") or "").strip().lower()
    if ev_type in ("receipt", "delivery", "outbound") or meta_op in ("channel.deliver", "channel.receipt"):
        raise KernelError(
            ERR_ECHO_LOOP,
            f"Layer-4 echo guard rejected non-inbound event direction ({ev_type}/{meta_op}).",
            details={"layer": 4, "eventType": ev_type},
        )

    # Layer 3: Outbound `provider_message_id` match — drop platform echoes of our own sent messages.
    if event.external_message_id and has_provider_message_id(conn, event.external_message_id):
        raise KernelError(
            ERR_ECHO_LOOP,
            f"Layer-3 echo guard matched outbound provider_message_id={event.external_message_id!r}.",
            details={"layer": 3, "externalMessageId": event.external_message_id},
        )

    # Layer 5: Auto-forward / cross-channel reply loop guard.
    meta = event.metadata or {}
    if meta.get("autoForward") and str(meta.get("originKind") or "") in ("chat.reply", "system.receipt"):
        raise KernelError(
            ERR_ECHO_LOOP,
            "Layer-5 echo guard blocked automatic cross-channel reply re-forwarding.",
            details={"layer": 5},
        )


def _binding_allows_sender_and_conv(binding: Binding, event: InboundEvent) -> bool:
    match = binding.match or {}
    users = match.get("users")
    if isinstance(users, list) and users:
        allowed_u = {str(u).strip() for u in users if str(u).strip()}
        if "*" not in allowed_u and event.sender_id not in allowed_u:
            return False
    convs = match.get("conversationIds")
    if isinstance(convs, list) and convs:
        allowed_c = {str(c).strip() for c in convs if str(c).strip()}
        if "*" not in allowed_c and event.conversation_id not in allowed_c:
            return False
    return True


def _pick_highest_priority(candidates: list[Binding], *, tier_name: str) -> Binding:
    if len(candidates) == 1:
        return candidates[0]
    ranked = sorted(candidates, key=lambda b: (-b.priority, b.binding_id))
    top_prio = ranked[0].priority
    tied = [b for b in ranked if b.priority == top_prio]
    if len(tied) > 1:
        raise KernelError(
            ERR_AMBIGUOUS_ROUTE,
            f"Ambiguous route in tier '{tier_name}': multiple bindings tied at priority {top_prio}.",
            details={"tier": tier_name, "availableLeads": sorted({b.lead_name for b in tied})},
        )
    return ranked[0]


def _matches_prefix(binding: Binding, mention_token: str) -> bool:
    tok_low = mention_token.strip().lower()
    if not tok_low:
        return False
    if binding.lead_name.lower() == tok_low:
        return True
    prefixes = (binding.match or {}).get("prefixes") or []
    for raw_p in prefixes:
        p = str(raw_p or "").strip().lstrip("@").lower()
        if p and p == tok_low:
            return True
    aliases = (binding.match or {}).get("aliases") or []
    for raw_a in aliases:
        a = str(raw_a or "").strip().lstrip("@").lower()
        if a and a == tok_low:
            return True
    return False


class BindingRouter:
    """Resolves M:N channel bindings with strict precedence: dedicated > sticky > @prefix > default."""

    def resolve_inbound(
        self,
        conn: sqlite3.Connection,
        channel: Channel,
        event: InboundEvent,
    ) -> ResolvedRoute:
        all_bindings = [
            b
            for b in list_bindings(conn, channel_id=channel.channel_id, enabled_only=True)
            if b.direction in ("inbound", "both") and _binding_allows_sender_and_conv(b, event)
        ]
        if not all_bindings:
            raise KernelError(
                ERR_NO_ROUTE,
                f"No enabled inbound binding matches channel={channel.channel_id}, sender={event.sender_id}.",
                details={"channelId": channel.channel_id},
            )

        mention_token, stripped_text = extract_mention_prefix(event.text)
        clean_raw = str(event.text or "").strip()

        # Tier 1: Dedicated / Exclusive Bot Binding (highest priority — beats stickiness & @prefix).
        dedicated = [
            b
            for b in all_bindings
            if bool((b.match or {}).get("dedicated")) or bool((b.policy or {}).get("dedicated"))
        ]
        if not dedicated and bool((channel.config or {}).get("dedicated")) and len(all_bindings) == 1:
            dedicated = list(all_bindings)
        if dedicated:
            chosen = _pick_highest_priority(dedicated, tier_name="dedicated")
            return ResolvedRoute(
                lead_name=chosen.lead_name,
                binding=chosen,
                reason="dedicated",
                clean_text=clean_raw,
            )

        by_lead = {b.lead_name: b for b in all_bindings}

        # Tier 2A: Explicit Thread Stickiness (`reply_to_external_id` or `external_thread_id`).
        explicit_thread = None
        if event.reply_to_external_id:
            explicit_thread = find_thread_by_external_message(
                conn, channel_id=channel.channel_id, external_message_id=event.reply_to_external_id
            )
        if explicit_thread is None and event.external_thread_id:
            explicit_thread = find_latest_channel_thread(
                conn,
                channel_id=channel.channel_id,
                conversation_key=event.external_thread_id,
                participant_key=event.sender_id,
            )
        if explicit_thread is not None and explicit_thread.lead_name in by_lead:
            return ResolvedRoute(
                lead_name=explicit_thread.lead_name,
                binding=by_lead[explicit_thread.lead_name],
                reason="thread_sticky",
                clean_text=clean_raw,
                sticky_thread_id=explicit_thread.thread_id,
            )

        # Tier 2B: Open conversation thread stickiness when user did not type an explicit `@lead` switch.
        if not mention_token and not event.explicit_lead:
            conv_key = (
                str(event.external_thread_id or "").strip()
                or str(event.conversation_id or "").strip()
                or str(event.sender_id or "").strip()
            )
            open_thread = find_latest_channel_thread(
                conn,
                channel_id=channel.channel_id,
                conversation_key=conv_key,
                participant_key=event.sender_id,
            )
            if open_thread is not None and open_thread.lead_name in by_lead:
                return ResolvedRoute(
                    lead_name=open_thread.lead_name,
                    binding=by_lead[open_thread.lead_name],
                    reason="thread_sticky",
                    clean_text=clean_raw,
                    sticky_thread_id=open_thread.thread_id,
                )

        # Tier 3: Explicit `@lead` / alias prefix (or gateway-provided explicit_lead hint).
        target_token = mention_token or str(event.explicit_lead or "").strip().lstrip("@")
        if target_token:
            prefix_hits = [b for b in all_bindings if _matches_prefix(b, target_token)]
            if prefix_hits:
                chosen = _pick_highest_priority(prefix_hits, tier_name="prefix")
                return ResolvedRoute(
                    lead_name=chosen.lead_name,
                    binding=chosen,
                    reason="prefix",
                    clean_text=stripped_text if mention_token else clean_raw,
                )
            raise KernelError(
                ERR_NO_ROUTE,
                f"No binding on channel {channel.channel_id} matched mention '@{target_token}'.",
                details={"channelId": channel.channel_id, "mention": target_token, "availableLeads": sorted(by_lead.keys())},
            )

        # Tier 4: Explicit default binding (never silently assumes a hardcoded lead name).
        defaults = [
            b
            for b in all_bindings
            if bool((b.match or {}).get("default"))
            or (
                not (b.match or {}).get("prefixes")
                and not (b.match or {}).get("aliases")
                and not (b.match or {}).get("dedicated")
            )
        ]
        if defaults:
            chosen = _pick_highest_priority(defaults, tier_name="default")
            return ResolvedRoute(
                lead_name=chosen.lead_name,
                binding=chosen,
                reason="default",
                clean_text=clean_raw,
            )

        raise KernelError(
            ERR_NO_ROUTE,
            f"No default route configured on channel {channel.channel_id}; use @<lead> to target a lead.",
            details={"channelId": channel.channel_id, "availableLeads": sorted(by_lead.keys())},
        )


# ---------------------------------------------------------------------------
# Inter-Lead Communication Policy & Anti-Infinite-Loop Causal Budgets
# ---------------------------------------------------------------------------

def default_comm_policy() -> dict[str, Any]:
    return {
        "version": 1,
        "defaults": {
            "allowPeerConsult": True,
            "allowPeerDispatch": False,
            "allowBroadcast": False,
        },
        "budgets": {
            "maxHop": DEFAULT_MAX_HOP,
            "maxRootMessages": DEFAULT_MAX_ROOT_MESSAGES,
            "maxRootInvocations": DEFAULT_MAX_ROOT_INVOCATIONS,
            "maxPairPerMin": DEFAULT_MAX_PAIR_PER_MIN,
        },
        "grants": [],
    }


def load_comm_policy(conn: sqlite3.Connection, override: dict[str, Any] | None = None) -> dict[str, Any]:
    base = default_comm_policy()
    stored = jloads(get_meta(conn, MC_POLICY_META_KEY, "{}"), {})
    for src in (stored, override or {}):
        if not isinstance(src, dict):
            continue
        if isinstance(src.get("defaults"), dict):
            base["defaults"].update(src["defaults"])
        if isinstance(src.get("budgets"), dict):
            base["budgets"].update(src["budgets"])
        if isinstance(src.get("grants"), list):
            base["grants"] = list(src["grants"])
    return base


def save_comm_policy(conn: sqlite3.Connection, policy: dict[str, Any]) -> dict[str, Any]:
    merged = default_comm_policy()
    if isinstance(policy.get("defaults"), dict):
        merged["defaults"].update(policy["defaults"])
    if isinstance(policy.get("budgets"), dict):
        merged["budgets"].update(policy["budgets"])
    if isinstance(policy.get("grants"), list):
        merged["grants"] = list(policy["grants"])
    set_meta(conn, MC_POLICY_META_KEY, jdumps(merged))
    return merged


def _has_grant(policy: dict[str, Any], *, from_lead: str, to_lead: str, action: str) -> bool:
    for grant in policy.get("grants") or ():
        if not isinstance(grant, dict):
            continue
        g_from = str(grant.get("from") or "").strip()
        g_to = str(grant.get("to") or "").strip()
        actions = [str(a).strip() for a in (grant.get("actions") or ()) if str(a).strip()]
        if g_from not in (from_lead, "*"):
            continue
        if g_to not in (to_lead, "*"):
            continue
        if action in actions or "*" in actions:
            return True
    return False


def enforce_inter_lead_policy(
    conn: sqlite3.Connection,
    *,
    actor: ActorContext,
    from_lead: str,
    to_lead: str,
    kind: str,
    policy_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate meta/domain (`lead`) permissions and explicit whitelist grants."""
    policy = load_comm_policy(conn, override=policy_override)
    if actor.actor_type in ("admin", "system"):
        return policy

    src_inst = get_instance(conn, from_lead)
    if src_inst is None:
        raise KernelError(ERR_FORBIDDEN_ACTOR, f"Sender lead not registered: {from_lead!r}")
    src_role = str(src_inst.get("role") or "lead").strip().lower()

    # Replies and result reports are always permitted back to existing peers.
    if kind in ("chat.reply", "lead.report", "task.progress", "task.result"):
        return policy

    if src_role == ROLE_META:
        return policy

    defaults = policy.get("defaults") or {}
    if kind in ("lead.consult", "chat.request"):
        if bool(defaults.get("allowPeerConsult", True)) or _has_grant(
            policy, from_lead=from_lead, to_lead=to_lead, action=kind
        ):
            return policy
        raise KernelError(
            ERR_FORBIDDEN_ACTOR,
            f"Lead {from_lead!r} lacks peer consult permission to {to_lead!r} (no whitelist grant).",
            details={"from": from_lead, "to": to_lead, "kind": kind},
        )

    if kind in ("task.dispatch", "task.handoff"):
        if bool(defaults.get("allowPeerDispatch", False)) or _has_grant(
            policy, from_lead=from_lead, to_lead=to_lead, action=kind
        ):
            return policy
        raise KernelError(
            ERR_FORBIDDEN_ACTOR,
            f"Domain lead {from_lead!r} is not authorized to perform '{kind}' to {to_lead!r}.",
            details={"from": from_lead, "to": to_lead, "kind": kind},
        )

    if not _has_grant(policy, from_lead=from_lead, to_lead=to_lead, action=kind):
        raise KernelError(
            ERR_FORBIDDEN_ACTOR,
            f"Domain lead {from_lead!r} is not authorized for action '{kind}' to {to_lead!r}.",
            details={"from": from_lead, "to": to_lead, "kind": kind},
        )
    return policy


def enforce_causal_budget(
    conn: sqlite3.Connection,
    *,
    root_id: str,
    hop: int,
    sender_endpoint: str,
    target_endpoint: str,
    kind: str,
    is_formal_reply: bool = False,
    policy: dict[str, Any] | None = None,
    now_ms_val: int | None = None,
) -> None:
    """Enforce hop depth cap (4), cycle detection, rootId message budget (32), and pair rate limit (10/min)."""
    eff_policy = policy or default_comm_policy()
    budgets = eff_policy.get("budgets") or {}
    max_hop = int(budgets.get("maxHop", DEFAULT_MAX_HOP))
    max_root_msgs = int(budgets.get("maxRootMessages", DEFAULT_MAX_ROOT_MESSAGES))
    max_pair_min = int(budgets.get("maxPairPerMin", DEFAULT_MAX_PAIR_PER_MIN))
    ts = now_ms() if now_ms_val is None else int(now_ms_val)

    # 1. Hop depth limit (formal replies returning along a reserved slot are allowed at `hop == max_hop`).
    if not is_formal_reply and hop > max_hop:
        raise KernelError(
            ERR_BUDGET_EXCEEDED,
            f"Causal delegation depth hop={hop} exceeds maxHop={max_hop} for rootId={root_id}.",
            details={"rootId": root_id, "hop": hop, "maxHop": max_hop},
        )

    # 2. Full directed cycle & self-loop detection within same rootId for non-reply automated delegations.
    if not is_formal_reply and kind not in FORMAL_REPLY_KINDS:
        if sender_endpoint == target_endpoint:
            raise KernelError(
                ERR_CYCLE_DETECTED,
                f"Self-loop delegation {sender_endpoint} -> {target_endpoint} is forbidden.",
                details={"rootId": root_id, "from": sender_endpoint, "to": target_endpoint},
            )
        if hop > 0:
            edges = get_root_chain_edges(conn, root_id)
            adj: dict[str, set[str]] = {}
            for edge_from, edge_to, edge_kind in edges:
                if edge_kind in FORMAL_REPLY_KINDS:
                    continue
                if edge_from == sender_endpoint and edge_to == target_endpoint:
                    raise KernelError(
                        ERR_CYCLE_DETECTED,
                        f"Duplicate directed delegation {sender_endpoint} -> {target_endpoint} in rootId={root_id}.",
                        details={"rootId": root_id, "from": sender_endpoint, "to": target_endpoint},
                    )
                adj.setdefault(edge_from, set()).add(edge_to)
            # BFS from target_endpoint: if sender_endpoint is already reachable, adding sender->target creates a cycle (2-node, 3-node, ..., k-node).
            visited: set[str] = set()
            stack = [target_endpoint]
            while stack:
                node = stack.pop()
                if node == sender_endpoint:
                    raise KernelError(
                        ERR_CYCLE_DETECTED,
                        f"Cyclic delegation loop involving {sender_endpoint} -> {target_endpoint} detected in rootId={root_id}.",
                        details={"rootId": root_id, "from": sender_endpoint, "to": target_endpoint},
                    )
                if node in visited:
                    continue
                visited.add(node)
                stack.extend(adj.get(node, ()))

    # 3. Root chain total message cap (default 32); formal replies use reserved reply slot without failing at cap.
    check_and_increment_budget(
        conn,
        scope="root_messages",
        scope_key=root_id,
        window_start_ms=0,
        delta_messages=1,
        max_messages=None if is_formal_reply else max_root_msgs,
        now_ms_val=ts,
    )

    # 4. Pairwise per-minute automated message cap (default 10/min) for inter-lead traffic.
    if sender_endpoint.startswith("lead:") and target_endpoint.startswith("lead:") and not is_formal_reply:
        minute_window = ts - (ts % 60_000)
        check_and_increment_budget(
            conn,
            scope="pair_minute",
            scope_key=f"{sender_endpoint}->{target_endpoint}",
            window_start_ms=minute_window,
            delta_messages=1,
            max_messages=max_pair_min,
            now_ms_val=ts,
        )


def enforce_invocation_budget(
    conn: sqlite3.Connection,
    *,
    root_id: str,
    policy: dict[str, Any] | None = None,
    now_ms_val: int | None = None,
) -> None:
    """Enforce rootId maximum model invocations (default 12)."""
    eff_policy = policy or default_comm_policy()
    max_inv = int((eff_policy.get("budgets") or {}).get("maxRootInvocations", DEFAULT_MAX_ROOT_INVOCATIONS))
    check_and_increment_budget(
        conn,
        scope="root_invocations",
        scope_key=root_id,
        window_start_ms=0,
        delta_invocations=1,
        max_invocations=max_inv,
        now_ms_val=now_ms_val,
    )


def enforce_reply_allowed(original: Envelope) -> None:
    if original.reply_policy != "reply_expected":
        raise KernelError(
            ERR_REPLY_NOT_ALLOWED,
            f"Message {original.message_id} has reply_policy={original.reply_policy!r} and does not accept replies.",
            details={"messageId": original.message_id, "replyPolicy": original.reply_policy},
        )


__all__ = [
    "BindingRouter",
    "MC_POLICY_META_KEY",
    "build_inbound_idempotency_key",
    "check_echo_loop",
    "default_comm_policy",
    "enforce_causal_budget",
    "enforce_inter_lead_policy",
    "enforce_invocation_budget",
    "enforce_reply_allowed",
    "extract_mention_prefix",
    "load_comm_policy",
    "save_comm_policy",
]
