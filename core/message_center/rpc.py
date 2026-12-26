"""Short-lived RPC handlers, async background dispatcher supervisor, CLI `comm`, and doctor health.

Keeps `core/service.py`, `core/cli.py`, and `core/cli_handlers.py` lean while wiring:
  - Non-blocking `MessageCenter` (`dispatch_on_write=False` in resident service mode)
  - Isolated `MessageCenterTransportServer` + dedicated background dispatcher worker pool
    (never blocking `dev-lead.sock` 8-thread hot path or WeCom HTTP `202 Accepted`)
  - Default `builtin.wecom-notifier` `channel.v1` outbound deliverer (plugin-governed first, builtin fallback)
  - Short-lived `comm_*` RPC handlers with strict session / `reply_token` verification
  - `core/cli.py comm` with ops-only local admin and Fail-Closed session/token auth on `send`/`reply`
  - Doctor health diagnostics (never leaking tokens or secrets)

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping

from core.errors import ERROR_INVALID_ARGS, KernelError
from core.runtime.drivers import RuntimeManager
from core.schema import open_db, tx
from core.store import get_instance
from core.store_comms import get_session_binding
from core.utils import DEFAULT_HARNESS, ROLE_META, db_path_for, jdumps, normalize_harness, now_ms, resolve_home

from .center import MessageCenter
from .dispatcher import ChannelDeliverer, ChannelDeliveryReceipt, PluginChannelDeliverer
from .models import (
    ERR_EPOCH_MISMATCH, ERR_FORBIDDEN_ACTOR, ERR_SESSION_MISMATCH, ERR_UNAUTHORIZED,
    ActorContext, Channel, Delivery, Envelope, ReplyRequest, SendRequest,
)
from .store import (
    find_active_invocation_for_delivery, find_message_by_correlation, get_channel,
    list_bindings, list_channels, list_deliveries, list_runtime_records,
)
from .transports import (
    CHANNEL_SOCK_FILENAME, MessageCenterTransportServer, RUNTIME_SOCK_FILENAME, WECOM_BRIDGE_FILENAME,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_WECOM_PLUGIN_ENTRY = _REPO_ROOT / "plugins" / "builtin" / "wecom-notifier" / "bin" / "run.py"

_SAFE_SUBPROCESS_ENV_KEYS: tuple[str, ...] = (
    "PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "PYTHONUTF8", "PYTHONIOENCODING",
)
_WECOM_ALLOWED_ENV_KEYS: tuple[str, ...] = (
    "WB_WECOM_CONFIG_DIR", "DEV_LEAD_WECOM_CONFIG", "DEV_LEAD_WECOM_IPC_URL", "DEV_LEAD_WECOM_NOTIFY",
)

MESSAGE_KIND_ALIASES: dict[str, str] = {
    "chat": "chat.request", "consult": "lead.consult", "report": "lead.report",
    "dispatch": "task.dispatch", "handoff": "task.handoff", "progress": "task.progress", "result": "task.result",
}

COMM_RPC_OPS: frozenset[str] = frozenset({
    "comm_send", "comm_reply", "comm_status", "comm_channel_register", "comm_channel_bind",
    "comm_channel_unbind", "comm_channel_list", "comm_runtimes", "comm_reconcile", "comm_health",
})


def normalize_message_kind(raw_kind: str | None, *, default: str = "lead.consult") -> str:
    clean = str(raw_kind or "").strip()
    return MESSAGE_KIND_ALIASES.get(clean.lower(), clean) if clean else default


def _parse_bool_env(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("0", "false", "off", "no"):
        return False
    if raw in ("1", "true", "on", "yes"):
        return True
    return default


def _build_wecom_subprocess_env() -> dict[str, str]:
    env: dict[str, str] = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    for key in (*_SAFE_SUBPROCESS_ENV_KEYS, *_WECOM_ALLOWED_ENV_KEYS):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    return env


def _deliver_via_wecom_plugin(
    channel: Channel, delivery: Delivery, envelope: Envelope, route: dict[str, Any],
) -> ChannelDeliveryReceipt:
    """Fallback direct `channel.deliver` invocation for `builtin.wecom-notifier` when not registered in `plugins` table."""
    if not _WECOM_PLUGIN_ENTRY.is_file():
        return ChannelDeliveryReceipt(ok=False, state="retry_wait", error_code="PLUGIN_ENTRY_MISSING", error="builtin.wecom-notifier entrypoint not found")
    cfg = dict(channel.config or {})
    timeout_sec = max(2.0, min(float(cfg.get("timeoutSec") or 4) + 4.0, 20.0))
    req_doc = {
        "protocolVersion": "1.0",
        "operation": "channel.deliver",
        "config": cfg,
        "payload": {
            "channelId": channel.channel_id,
            "accountRef": channel.account_ref,
            "deliveryId": delivery.delivery_id,
            "idempotencyKey": delivery.delivery_id,
            "source": str(route.get("source") or "dev-lead-channel"),
            "destination": {
                "conversationId": str(route.get("conversationId") or ""),
                "recipientId": str(route.get("recipientId") or ""),
                "replyToExternalId": route.get("replyToExternalId"),
            },
            "content": {
                "type": "markdown",
                "text": str((envelope.content or {}).get("text") or "").strip(),
                "title": str((envelope.content or {}).get("title") or "").strip(),
            },
        },
    }
    try:
        proc = subprocess.run(
            [sys.executable, str(_WECOM_PLUGIN_ENTRY)],
            input=jdumps(req_doc), capture_output=True, text=True,
            timeout=timeout_sec, env=_build_wecom_subprocess_env(), check=False,
        )
    except subprocess.TimeoutExpired:
        return ChannelDeliveryReceipt(ok=False, state="unknown", error_code="CHANNEL_TIMEOUT", error="builtin.wecom-notifier channel.deliver timed out")
    except OSError as exc:
        return ChannelDeliveryReceipt(ok=False, state="retry_wait", error_code="CHANNEL_EXEC_ERROR", error=str(exc))

    try:
        parsed = json.loads((proc.stdout or "").strip()) if (proc.stdout or "").strip() else {}
    except json.JSONDecodeError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}

    if parsed.get("ok"):
        res = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
        prov_id = str(res.get("providerMessageId") or res.get("dedupeKey") or f"out-{delivery.delivery_id}").strip()
        final_state = "accepted" if str(res.get("state") or "").strip().lower() == "accepted" else "completed"
        return ChannelDeliveryReceipt(ok=True, state=final_state, provider_message_id=prov_id)

    err_code = str(parsed.get("errorCode") or (f"EXIT_{proc.returncode}" if proc.returncode else "CHANNEL_ERROR"))
    err_msg = str(parsed.get("error") or (proc.stderr or "").strip() or "WeCom channel delivery failed")
    if err_code == "IPC_TIMEOUT":
        return ChannelDeliveryReceipt(ok=False, state="unknown", error_code=err_code, error=err_msg)
    if err_code in ("EMPTY_CONTENT", "NON_LOOPBACK_URL", "INVALID_IPC_URL", "DISABLED"):
        return ChannelDeliveryReceipt(ok=False, state="failed", error_code=err_code, error=err_msg)
    return ChannelDeliveryReceipt(ok=False, state="retry_wait", error_code=err_code, error=err_msg)


class _DefaultChannelDeliverer(PluginChannelDeliverer):
    """Plugin-governed deliverer that falls back to builtin WeCom runner only when plugin DB record is absent."""

    def deliver(
        self, conn: sqlite3.Connection, home: Path, channel: Channel,
        delivery: Delivery, envelope: Envelope, route: dict[str, Any],
    ) -> ChannelDeliveryReceipt:
        receipt = super().deliver(conn, home, channel, delivery, envelope, route)
        if not receipt.ok and receipt.error_code == "PLUGIN_NOT_INSTALLED" and channel.plugin_id == "builtin.wecom-notifier":
            return _deliver_via_wecom_plugin(channel, delivery, envelope, route)
        return receipt


def create_default_channel_deliverer() -> PluginChannelDeliverer:
    """Create default deliverer respecting installed plugin enable/disable state with builtin WeCom fallback."""
    return _DefaultChannelDeliverer()


class _NotifyingMessageCenter(MessageCenter):
    """MessageCenter subclass signaling the async dispatcher immediately after durable writes."""

    def __init__(self, *args: Any, on_enqueued: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._on_enqueued = on_enqueued

    def ingest(self, *args: Any, **kwargs: Any) -> Any:
        receipt = super().ingest(*args, **kwargs)
        if not getattr(receipt, "deduplicated", False):
            self._on_enqueued()
        return receipt

    def send(self, *args: Any, **kwargs: Any) -> Any:
        receipt = super().send(*args, **kwargs)
        if not getattr(receipt, "deduplicated", False):
            self._on_enqueued()
        return receipt

    def reply(self, *args: Any, **kwargs: Any) -> Any:
        receipt = super().reply(*args, **kwargs)
        if not getattr(receipt, "deduplicated", False):
            self._on_enqueued()
        return receipt


class MessageCenterSupervisor:
    """Owns MessageCenter, RuntimeManager, isolated transports, and non-blocking async dispatcher pump."""

    def __init__(
        self,
        home: str | Path,
        *,
        socket_dir: str | Path | None = None,
        enable_transports: bool | None = None,
        enable_wecom_http: bool | None = None,
        wecom_channel_id: str | None = None,
        channel_deliverer: ChannelDeliverer | None = None,
        runtime_manager: RuntimeManager | None = None,
        dispatch_on_write: bool | None = None,
        reconcile_interval_s: float = 15.0,
    ) -> None:
        self.home = resolve_home(home)
        self.socket_dir = Path(socket_dir).resolve() if socket_dir is not None else self.home
        self.enable_transports = bool(enable_transports) if enable_transports is not None else _parse_bool_env("DEV_LEAD_COMM_TRANSPORTS", default=True)
        self.enable_wecom_http = bool(enable_wecom_http) if enable_wecom_http is not None else _parse_bool_env("DEV_LEAD_WECOM_BRIDGE_HTTP", default=True)
        self.wecom_channel_id = str(wecom_channel_id or os.environ.get("DEV_LEAD_WECOM_CHANNEL_ID") or "wecom-default").strip() or "wecom-default"
        self._reconcile_interval_s = max(1.0, float(reconcile_interval_s))
        eff_dispatch_on_write = bool(dispatch_on_write) if dispatch_on_write is not None else (not self.enable_transports)

        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._replay_offline = threading.Event()
        self._pump_thread: threading.Thread | None = None
        self._dispatch_executor: ThreadPoolExecutor | None = None
        self._inflight_lock = threading.Lock()
        self._inflight_ids: set[str] = set()

        self.runtime_manager = runtime_manager or RuntimeManager()
        self.channel_deliverer = channel_deliverer or create_default_channel_deliverer()
        self.center = _NotifyingMessageCenter(
            self.home, runtime_manager=self.runtime_manager, channel_deliverer=self.channel_deliverer,
            dispatch_on_write=eff_dispatch_on_write, on_enqueued=self.trigger_dispatch,
        )
        self.transports: MessageCenterTransportServer | None = None
        if self.enable_transports:
            self.transports = MessageCenterTransportServer(
                self.home, self.center,
                runtime_sock_path=self.socket_dir / RUNTIME_SOCK_FILENAME,
                channel_sock_path=self.socket_dir / CHANNEL_SOCK_FILENAME,
                enable_wecom_http=self.enable_wecom_http, wecom_channel_id=self.wecom_channel_id,
            )
        self.runtime_manager.registry.add_listener(self._on_runtime_event)

    def _on_runtime_event(self, event_name: str, _reg: Any) -> None:
        if event_name in ("registered", "sessions_updated"):
            self._replay_offline.set()
            self._wake_evt.set()

    def trigger_dispatch(self, *, replay_offline: bool = False) -> None:
        if replay_offline:
            self._replay_offline.set()
        self._wake_evt.set()

    def start(self) -> None:
        self._stop_evt.clear()
        if self._dispatch_executor is None:
            self._dispatch_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="dev-lead-mc-disp")
        if self.transports is not None:
            self.transports.start()
        if self._pump_thread is None or not self._pump_thread.is_alive():
            self._pump_thread = threading.Thread(target=self._pump_loop, name="dev-lead-mc-pump", daemon=True)
            self._pump_thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake_evt.set()
        if self._pump_thread is not None:
            self._pump_thread.join(timeout=3.0)
            self._pump_thread = None
        if self.transports is not None:
            try:
                self.transports.stop()
            except Exception:
                pass
        if self._dispatch_executor is not None:
            self._dispatch_executor.shutdown(wait=True, cancel_futures=True)
            self._dispatch_executor = None

    def _dispatch_delivery_worker(self, delivery_id: str) -> None:
        try:
            if self._stop_evt.is_set() or not db_path_for(self.home).is_file():
                return
            conn = open_db(self.home)
            try:
                res = self.center.dispatcher.dispatch_delivery(conn, delivery_id, worker_id="service-pump")
                if res.get("state") in ("retry_wait", "queued"):
                    self._wake_evt.set()
            finally:
                conn.close()
        except Exception:
            pass
        finally:
            with self._inflight_lock:
                self._inflight_ids.discard(delivery_id)

    def _schedule_due_deliveries(self, conn: sqlite3.Connection, ts: int) -> int | None:
        rows = conn.execute(
            "SELECT delivery_id FROM mc_deliveries "
            "WHERE (state IN ('queued', 'retry_wait') AND next_attempt_at_ms <= ?) "
            "   OR (state = 'claimed' AND claim_expires_at_ms IS NOT NULL AND claim_expires_at_ms <= ?) "
            "ORDER BY next_attempt_at_ms ASC, created_at_ms ASC LIMIT 32",
            (ts, ts),
        ).fetchall()
        executor = self._dispatch_executor
        for row in rows:
            did = str(row["delivery_id"])
            with self._inflight_lock:
                if did in self._inflight_ids:
                    continue
                self._inflight_ids.add(did)
            if executor is not None and not self._stop_evt.is_set():
                try:
                    executor.submit(self._dispatch_delivery_worker, did)
                except RuntimeError:
                    with self._inflight_lock:
                        self._inflight_ids.discard(did)
            else:
                self._dispatch_delivery_worker(did)

        next_row = conn.execute(
            "SELECT MIN(next_attempt_at_ms) AS nxt FROM mc_deliveries "
            "WHERE state IN ('queued', 'retry_wait') AND next_attempt_at_ms > ?",
            (ts,),
        ).fetchone()
        return int(next_row["nxt"]) if (next_row is not None and next_row["nxt"] is not None) else None

    def _pump_loop(self) -> None:
        last_reconcile = time.monotonic()
        next_wait_s = self._reconcile_interval_s
        while not self._stop_evt.is_set():
            self._wake_evt.wait(timeout=max(0.05, next_wait_s))
            if self._stop_evt.is_set():
                break
            self._wake_evt.clear()
            due_reconcile = (time.monotonic() - last_reconcile) >= self._reconcile_interval_s
            if not db_path_for(self.home).is_file():
                self._replay_offline.clear()
                next_wait_s = self._reconcile_interval_s
                continue
            try:
                conn = open_db(self.home)
                try:
                    ts = now_ms()
                    if self._replay_offline.is_set():
                        self._replay_offline.clear()
                        with tx(conn):
                            conn.execute(
                                "UPDATE mc_deliveries SET next_attempt_at_ms = ? "
                                "WHERE state = 'queued' AND last_error_code IN ('RUNTIME_OFFLINE', 'SESSION_BUSY')",
                                (ts,),
                            )
                    if due_reconcile:
                        self.center.reconcile_stale(conn=conn)
                        last_reconcile = time.monotonic()
                    next_due_ms = self._schedule_due_deliveries(conn, ts)
                finally:
                    conn.close()
                rem_reconcile = max(0.1, self._reconcile_interval_s - (time.monotonic() - last_reconcile))
                next_wait_s = min(rem_reconcile, max(0.05, (next_due_ms - now_ms()) / 1000.0)) if next_due_ms is not None else rem_reconcile
            except Exception:
                next_wait_s = 1.0

    def health_summary(self, *, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        return build_comm_doctor_status(
            self.home, conn=conn, online_runtimes=self.runtime_manager.registry.list_online(), transports=self.transports,
        )


def _extract_env_session(env: Mapping[str, str]) -> tuple[str, str]:
    explicit_h = str(env.get("DEV_LEAD_HARNESS") or "").strip()
    for key, inferred_h in (
        ("DEV_LEAD_SESSION_ID", explicit_h), ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
        ("CLAUDE_SESSION_ID", "claude_code"), ("CODEX_THREAD_ID", "codex"), ("CURSOR_SESSION_ID", "cursor"),
    ):
        val = str(env.get(key) or "").strip()
        if val:
            return val, explicit_h or inferred_h
    return "", explicit_h


def _lookup_verified_session_binding(
    conn: sqlite3.Connection, home: Path, session_id: str, *, harness: str = "",
) -> tuple[str, str]:
    """Resolve authoritative `(lead_name, harness)` from SQLite bindings; Fail-Closed if unbound or expired."""
    sid = str(session_id or "").strip()
    if not sid:
        raise KernelError(ERR_UNAUTHORIZED, "Verified session_id is required (Fail-Closed).")
    norm_h = normalize_harness(harness or DEFAULT_HARNESS, home=home) if harness else None
    sb = get_session_binding(conn, sid, harness=norm_h, home=home)
    if sb is not None:
        row = conn.execute(
            "SELECT binding_kind, grant_expires_at_ms FROM session_bindings WHERE harness = ? AND session_id = ?",
            (sb["harness"], sid),
        ).fetchone()
        if row is not None and str(row["binding_kind"] or "owner") == "worker":
            exp = row["grant_expires_at_ms"]
            if exp is not None and int(exp) <= now_ms():
                raise KernelError(ERR_UNAUTHORIZED, f"Worker session grant expired for session {sid!r}.")
        bound_lead = str(sb.get("lead_name") or "").strip()
        if bound_lead:
            return bound_lead, str(sb.get("harness") or harness or DEFAULT_HARNESS)
    inst_row = conn.execute("SELECT name, owner_harness FROM instances WHERE owner_session = ? LIMIT 1", (sid,)).fetchone()
    if inst_row is not None:
        return str(inst_row["name"]), str(inst_row["owner_harness"] or harness or DEFAULT_HARNESS)
    raise KernelError(ERR_SESSION_MISMATCH, f"Session {sid!r} is not bound to any dev-lead instance (Fail-Closed).", details={"sessionId": sid})


def _actor_from_rpc(
    conn: sqlite3.Connection, home: Path, req: dict[str, Any], *, allow_reply_token_unauth: bool = False,
) -> ActorContext:
    raw_actor = req.get("actor")
    if not isinstance(raw_actor, dict):
        if allow_reply_token_unauth:
            return ActorContext(actor_type="lead_session", authenticated=False)
        raise KernelError(ERR_UNAUTHORIZED, "RPC request missing authenticated actor context.")
    actor_type = str(raw_actor.get("actor_type") or raw_actor.get("actorType") or "").strip()
    authenticated = bool(raw_actor.get("authenticated", False))
    if not authenticated:
        if allow_reply_token_unauth:
            return ActorContext(
                actor_type="lead_session", authenticated=False,
                harness=str(raw_actor.get("harness") or "").strip(),
                invocation_id=str(raw_actor.get("invocation_id") or raw_actor.get("invocationId") or "").strip(),
                runtime_epoch=int(raw_actor.get("runtime_epoch") or raw_actor.get("runtimeEpoch") or 0),
            )
        raise KernelError(ERR_UNAUTHORIZED, "Unauthenticated actor context rejected.")
    if actor_type not in ("lead_session", "admin", "system", "runtime", "channel_gateway", "readonly"):
        raise KernelError(ERR_UNAUTHORIZED, f"Invalid actor type rejected: {actor_type!r}")

    lead_name = str(raw_actor.get("lead_name") or raw_actor.get("leadName") or "").strip()
    harness = str(raw_actor.get("harness") or "").strip()
    session_id = str(raw_actor.get("session_id") or raw_actor.get("sessionId") or "").strip()
    if actor_type == "lead_session" and session_id:
        bound_lead, bound_harness = _lookup_verified_session_binding(conn, home, session_id, harness=harness)
        if lead_name and lead_name != bound_lead:
            raise KernelError(ERR_SESSION_MISMATCH, f"Session {session_id!r} is bound to {bound_lead!r}, not {lead_name!r}.")
        lead_name, harness = bound_lead, harness or bound_harness

    return ActorContext(
        actor_type=actor_type, authenticated=True, lead_name=lead_name, harness=harness, session_id=session_id,
        invocation_id=str(raw_actor.get("invocation_id") or raw_actor.get("invocationId") or "").strip(),
        channel_id=str(raw_actor.get("channel_id") or raw_actor.get("channelId") or "").strip(),
        runtime_id=str(raw_actor.get("runtime_id") or raw_actor.get("runtimeId") or "").strip(),
        runtime_epoch=int(raw_actor.get("runtime_epoch") or raw_actor.get("runtimeEpoch") or 0),
    )


def _check_reply_epoch(conn: sqlite3.Connection, actor: ActorContext, request_id: str) -> None:
    if actor.runtime_epoch <= 0:
        return
    orig = find_message_by_correlation(conn, request_id)
    dels = list_deliveries(conn, message_id=orig.message_id, limit=5) if orig is not None else []
    active_inv = find_active_invocation_for_delivery(conn, dels[0].delivery_id) if dels else None
    if active_inv is not None and active_inv.runtime_epoch != actor.runtime_epoch:
        raise KernelError(
            ERR_EPOCH_MISMATCH,
            f"Reply runtime_epoch={actor.runtime_epoch} != active invocation epoch={active_inv.runtime_epoch}.",
            details={"expectedEpoch": active_inv.runtime_epoch, "providedEpoch": actor.runtime_epoch},
        )


def _build_reply_request(req: dict[str, Any]) -> ReplyRequest:
    kwargs: dict[str, Any] = {
        "request_id": str(req.get("request_id") or "").strip(),
        "text": str(req.get("text") or ""),
        "kind": normalize_message_kind(req.get("kind"), default="chat.reply"),
        "invocation_id": str(req.get("invocation_id") or "").strip(),
        "idempotency_key": str(req.get("idempotency_key") or "").strip(),
        "metadata": req.get("metadata") if isinstance(req.get("metadata"), dict) else {},
    }
    if "reply_token" in getattr(ReplyRequest, "__dataclass_fields__", {}):
        kwargs["reply_token"] = str(req.get("reply_token") or "").strip()
    return ReplyRequest(**kwargs)


def handle_comm_rpc(
    supervisor: MessageCenterSupervisor, req: dict[str, Any], *, conn_provider: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Execute one short-lived `comm_*` RPC on `DevLeadServiceServer` (non-blocking on resident daemon)."""
    del conn_provider
    op = str(req.get("op") or "").strip().lower()
    center = supervisor.center

    if op == "comm_health":
        conn = open_db(supervisor.home) if db_path_for(supervisor.home).is_file() else None
        try:
            return {"ok": True, "result": supervisor.health_summary(conn=conn)}
        finally:
            if conn is not None:
                conn.close()

    if op == "comm_runtimes":
        state_filter = str(req.get("state") or "").strip() or None
        online = [r.to_dict() for r in supervisor.runtime_manager.registry.list_online()]
        persisted: list[dict[str, Any]] = []
        if db_path_for(supervisor.home).is_file():
            conn = open_db(supervisor.home)
            try:
                persisted = list_runtime_records(conn, state=state_filter)
            finally:
                conn.close()
        return {"ok": True, "result": {"ok": True, "onlineCount": len(online), "online": online, "persisted": persisted, "capabilities": supervisor.runtime_manager.capabilities_matrix()}}

    conn = open_db(supervisor.home)
    try:
        if op == "comm_reconcile":
            rec = center.reconcile_stale(conn=conn)
            want_dispatch = bool(req.get("dispatch", True))
            if want_dispatch and not center.dispatch_on_write:
                supervisor.trigger_dispatch(replay_offline=True)
                return {"ok": True, "result": {"ok": True, "reconcile": rec, "dispatched": [], "dispatchScheduled": True}}
            dispatched = center.dispatcher.dispatch_once(conn, limit=32, worker_id="rpc-reconcile") if want_dispatch else []
            return {"ok": True, "result": {"ok": True, "reconcile": rec, "dispatched": dispatched}}

        if op == "comm_channel_list":
            cid = str(req.get("channel_id") or "").strip() or None
            lead = str(req.get("lead") or req.get("lead_name") or "").strip() or None
            include_disabled = bool(req.get("include_disabled", False))
            channels = [c.to_dict() for c in list_channels(conn, enabled_only=not include_disabled)]
            bindings = [b.to_dict() for b in list_bindings(conn, channel_id=cid, lead_name=lead, enabled_only=not include_disabled)]
            return {"ok": True, "result": {"ok": True, "channels": channels, "bindings": bindings, "channelCount": len(channels), "bindingCount": len(bindings)}}

        has_reply_token = op == "comm_reply" and bool(str(req.get("reply_token") or "").strip())
        actor = _actor_from_rpc(conn, supervisor.home, req, allow_reply_token_unauth=has_reply_token)

        if op == "comm_channel_register":
            ch = center.register_channel(
                actor, channel_id=str(req.get("channel_id") or "").strip(), plugin_id=str(req.get("plugin_id") or "").strip(),
                account_ref=str(req.get("account_ref") or "default").strip(),
                config=req.get("config") if isinstance(req.get("config"), dict) else None,
                enabled=bool(req.get("enabled", True)), conn=conn,
            )
            return {"ok": True, "result": {"ok": True, "channel": ch.to_dict()}}

        if op == "comm_channel_bind":
            cid, plugin_id = str(req.get("channel_id") or "").strip(), str(req.get("plugin_id") or "").strip()
            if get_channel(conn, cid) is None and plugin_id:
                center.register_channel(
                    actor, channel_id=cid, plugin_id=plugin_id, account_ref=str(req.get("account_ref") or "default").strip(),
                    config=req.get("channel_config") if isinstance(req.get("channel_config"), dict) else None, enabled=True, conn=conn,
                )
            binding = center.bind_channel(
                actor, channel_id=cid, lead_name=str(req.get("lead_name") or req.get("lead") or "").strip(),
                binding_id=str(req.get("binding_id") or "").strip() or None, direction=str(req.get("direction") or "both").strip(),
                priority=int(req.get("priority") if req.get("priority") is not None else 100),
                match=req.get("match") if isinstance(req.get("match"), dict) else None,
                policy=req.get("policy") if isinstance(req.get("policy"), dict) else None,
                enabled=bool(req.get("enabled", True)), conn=conn,
            )
            return {"ok": True, "result": {"ok": True, "binding": binding.to_dict()}}

        if op == "comm_channel_unbind":
            bid = str(req.get("binding_id") or "").strip()
            return {"ok": True, "result": {"ok": True, "bindingId": bid, "deleted": center.unbind_channel(actor, bid, conn=conn)}}

        if op == "comm_send":
            reply_policy = req.get("reply_policy")
            if reply_policy is None and "reply_expected" in req and req["reply_expected"] is not None:
                reply_policy = "reply_expected" if bool(req["reply_expected"]) else "no_reply"
            receipt = center.send(
                actor,
                SendRequest(
                    to_lead=str(req.get("to_lead") or "").strip(),
                    kind=normalize_message_kind(req.get("kind"), default="lead.consult"),
                    text=str(req.get("text") or ""),
                    reply_policy=str(reply_policy) if reply_policy is not None else None,
                    idempotency_key=str(req.get("idempotency_key") or "").strip(),
                    thread_id=str(req.get("thread_id") or "").strip() or None,
                    causation_id=str(req.get("causation_id") or "").strip() or None,
                    task_id=str(req.get("task_id") or "").strip() or None,
                    decision_id=str(req.get("decision_id") or "").strip() or None,
                    expires_in_ms=int(req["expires_in_ms"]) if req.get("expires_in_ms") is not None else None,
                    metadata=req.get("metadata") if isinstance(req.get("metadata"), dict) else {},
                ),
                conn=conn,
            )
            return {"ok": True, "result": receipt.to_dict()}

        if op == "comm_reply":
            req_id = str(req.get("request_id") or "").strip()
            _check_reply_epoch(conn, actor, req_id)
            return {"ok": True, "result": center.reply(actor, _build_reply_request(req), conn=conn).to_dict()}

        if op == "comm_status":
            msg_id = str(req.get("message_id") or req.get("request_id") or "").strip()
            return {"ok": True, "result": {"ok": True, **center.status(actor, msg_id, conn=conn).to_dict()}}

        return {"ok": False, "errorCode": ERROR_INVALID_ARGS, "error": f"Unknown comm RPC op: {op!r}"}
    finally:
        conn.close()


def _probe_wecom_bridge_file(bridge_path: Path) -> dict[str, Any]:
    if not bridge_path.is_file():
        return {"published": False, "path": str(bridge_path), "pid": None, "url": None}
    try:
        doc = json.loads(bridge_path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            return {"published": False, "path": str(bridge_path), "pid": None, "url": None}
        url = str(doc.get("url") or "").strip() or None
        pid = int(doc["pid"]) if doc.get("pid") is not None else None
        return {"published": bool(url and str(doc.get("token") or "").strip()), "path": str(bridge_path), "pid": pid, "url": url, "updatedAtMs": doc.get("updated_at_ms")}
    except Exception:
        return {"published": False, "path": str(bridge_path), "pid": None, "url": None}


def build_comm_doctor_status(
    home: Path,
    *,
    svc_status: dict[str, Any] | None = None,
    conn: sqlite3.Connection | None = None,
    online_runtimes: list[Any] | None = None,
    transports: MessageCenterTransportServer | None = None,
) -> dict[str, Any]:
    """Build non-sensitive Message Center health status for `doctor` and `service health`."""
    bridge_path = transports.wecom_bridge_path if transports is not None else (home / WECOM_BRIDGE_FILENAME)
    runtime_sock = transports.runtime_sock_path if transports is not None else (home / RUNTIME_SOCK_FILENAME)
    channel_sock = transports.channel_sock_path if transports is not None else (home / CHANNEL_SOCK_FILENAME)
    bridge_info = _probe_wecom_bridge_file(bridge_path)

    counts = {
        "channels": 0, "bindings": 0, "pendingDeliveries": 0, "unknownDeliveries": 0,
        "failedDeliveries": 0, "activeInvocations": 0, "persistedOnlineRuntimes": 0,
    }
    own_conn, db = False, conn
    if db is None and db_path_for(home).is_file():
        db, own_conn = open_db(home), True
    try:
        if db is not None:
            def _q(sql: str) -> int:
                try:
                    return int(db.execute(sql).fetchone()[0])
                except Exception:
                    return 0
            counts["channels"] = _q("SELECT COUNT(*) FROM mc_channels WHERE enabled = 1")
            counts["bindings"] = _q("SELECT COUNT(*) FROM mc_bindings WHERE enabled = 1")
            counts["pendingDeliveries"] = _q("SELECT COUNT(*) FROM mc_deliveries WHERE state IN ('queued', 'claimed', 'submitted', 'retry_wait')")
            counts["unknownDeliveries"] = _q("SELECT COUNT(*) FROM mc_deliveries WHERE state = 'unknown'")
            counts["failedDeliveries"] = _q("SELECT COUNT(*) FROM mc_deliveries WHERE state = 'failed'")
            counts["activeInvocations"] = _q("SELECT COUNT(*) FROM mc_invocations WHERE state IN ('allocated', 'submitted', 'running', 'unknown')")
            counts["persistedOnlineRuntimes"] = _q("SELECT COUNT(*) FROM mc_runtimes WHERE state = 'online'")
    finally:
        if own_conn and db is not None:
            db.close()

    if online_runtimes is not None:
        online_count = len(online_runtimes)
    elif isinstance(svc_status, dict) and isinstance(svc_status.get("comm"), dict):
        online_count = int(svc_status["comm"].get("onlineRuntimes", 0))
    else:
        online_count = counts["persistedOnlineRuntimes"]

    return {
        "onlineRuntimes": online_count, "channels": counts["channels"], "bindings": counts["bindings"],
        "pendingDeliveries": counts["pendingDeliveries"], "unknownDeliveries": counts["unknownDeliveries"],
        "failedDeliveries": counts["failedDeliveries"], "activeInvocations": counts["activeInvocations"],
        "wecomBridgePublished": bool(bridge_info["published"]), "wecomBridge": bridge_info,
        "runtimeSocket": str(runtime_sock), "runtimeSocketExists": runtime_sock.exists(),
        "channelSocket": str(channel_sock), "channelSocketExists": channel_sock.exists(),
    }


def _json_arg(raw: str | None, default: Any) -> Any:
    return json.loads(raw) if (raw is not None and str(raw).strip()) else default


def _try_uds_comm_rpc(home: Path, payload: dict[str, Any], *, socket_path: str | Path | None = None) -> dict[str, Any] | None:
    from core.service import send_service_request, socket_path_for

    sock_p = socket_path_for(home, socket_path)
    if not sock_p.exists():
        return None
    req = dict(payload)
    req.setdefault("home", str(home))
    try:
        resp = send_service_request(home, req, socket_path=sock_p, timeout=5.0)
    except Exception:
        return None
    if resp.get("ok"):
        res = resp.get("result")
        return res if isinstance(res, dict) else resp
    raise KernelError(
        str(resp.get("errorCode") or "INTERNAL_ERROR"),
        str(resp.get("error") or "Message Center RPC error"),
        details=resp.get("details") if isinstance(resp.get("details"), dict) else None,
    )


def _resolve_cli_actor(
    home: Path, args: argparse.Namespace, *, action: str, env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build verified RPC actor dict for `core/cli.py comm` (blocks admin spoofing on send/reply)."""
    src_env = os.environ if env is None else env
    env_sid, env_harness = _extract_env_session(src_env)
    arg_sid = str(getattr(args, "session_id", "") or "").strip()
    arg_harness = str(getattr(args, "harness", "") or "").strip()
    arg_from = str(getattr(args, "from_lead", "") or "").strip()
    arg_reply_token = str(getattr(args, "reply_token", "") or "").strip()
    env_inv_id = str(src_env.get("DEV_LEAD_INVOCATION_ID") or "").strip()

    if env_sid and arg_sid and arg_sid != env_sid:
        raise KernelError(ERR_SESSION_MISMATCH, f"Cannot override active host session {env_sid!r} with --session-id {arg_sid!r}.")
    eff_sid = env_sid or arg_sid
    eff_harness = env_harness or arg_harness

    if action in ("register-channel", "bind", "unbind"):
        if env_sid:
            conn = open_db(home)
            try:
                bound_lead, bound_h = _lookup_verified_session_binding(conn, home, env_sid, harness=eff_harness)
                inst = get_instance(conn, bound_lead)
                a_type = "admin" if (inst is not None and str(inst.get("role") or "").strip().lower() == ROLE_META) else "lead_session"
                return {"actor_type": a_type, "authenticated": True, "lead_name": bound_lead, "harness": bound_h, "session_id": env_sid}
            finally:
                conn.close()
        return {"actor_type": "admin", "authenticated": True}

    if action == "status":
        return {"actor_type": "readonly", "authenticated": True}

    if action == "send":
        if not eff_sid:
            raise KernelError(ERR_UNAUTHORIZED, "comm send requires a verified session_id (host session env or --session-id bound in session_bindings); impersonation via --from is forbidden (Fail-Closed).")
        conn = open_db(home)
        try:
            bound_lead, bound_h = _lookup_verified_session_binding(conn, home, eff_sid, harness=eff_harness)
        finally:
            conn.close()
        if arg_from and arg_from != bound_lead:
            raise KernelError(ERR_FORBIDDEN_ACTOR, f"Cannot impersonate --from {arg_from!r}: session {eff_sid!r} is bound to {bound_lead!r}.", details={"sessionId": eff_sid, "boundLead": bound_lead, "requestedFrom": arg_from})
        return {"actor_type": "lead_session", "authenticated": True, "lead_name": bound_lead, "harness": bound_h, "session_id": eff_sid, "invocation_id": env_inv_id}

    if action == "reply":
        if eff_sid:
            conn = open_db(home)
            try:
                bound_lead, bound_h = _lookup_verified_session_binding(conn, home, eff_sid, harness=eff_harness)
            finally:
                conn.close()
            if arg_from and arg_from != bound_lead:
                raise KernelError(ERR_FORBIDDEN_ACTOR, f"Cannot impersonate --from {arg_from!r}: session {eff_sid!r} is bound to {bound_lead!r}.")
            return {"actor_type": "lead_session", "authenticated": True, "lead_name": bound_lead, "harness": bound_h, "session_id": eff_sid, "invocation_id": env_inv_id}
        if arg_reply_token:
            return {"actor_type": "lead_session", "authenticated": False, "harness": eff_harness, "invocation_id": env_inv_id}
        raise KernelError(ERR_UNAUTHORIZED, "comm reply requires a verified session_id (bound in session_bindings) or a valid --reply-token (Fail-Closed).")

    return {"actor_type": "readonly", "authenticated": True}


def handle_comm_cli_command(
    home: Path, args: argparse.Namespace, *, supervisor: MessageCenterSupervisor | None = None, env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    act = str(args.action).strip()
    if act == "register-channel":
        rpc_req: dict[str, Any] = {
            "op": "comm_channel_register", "actor": _resolve_cli_actor(home, args, action=act, env=env),
            "channel_id": args.channel_id, "plugin_id": args.plugin_id, "account_ref": args.account_ref,
            "config": _json_arg(args.channel_config_json, {}), "enabled": not bool(args.disabled),
        }
    elif act == "bind":
        match_obj = dict(_json_arg(args.match_json, {}) or {})
        if args.dedicated:
            match_obj["dedicated"] = True
        if args.is_default:
            match_obj["default"] = True
        if args.prefix:
            match_obj["prefixes"] = [str(x).strip() for x in args.prefix if str(x).strip()]
        if args.user:
            match_obj["users"] = [str(x).strip() for x in args.user if str(x).strip()]
        rpc_req = {
            "op": "comm_channel_bind", "actor": _resolve_cli_actor(home, args, action=act, env=env),
            "channel_id": args.channel_id, "lead_name": args.lead, "binding_id": args.binding_id or None,
            "direction": args.direction, "priority": args.priority, "match": match_obj,
            "policy": _json_arg(args.policy_json, {}), "enabled": not bool(args.disabled),
            "plugin_id": args.plugin_id, "account_ref": args.account_ref, "channel_config": _json_arg(args.channel_config_json, None),
        }
    elif act == "unbind":
        rpc_req = {"op": "comm_channel_unbind", "actor": _resolve_cli_actor(home, args, action=act, env=env), "binding_id": args.binding_id}
    elif act == "bindings":
        rpc_req = {"op": "comm_channel_list", "channel_id": args.channel_id or None, "lead_name": args.lead or None, "include_disabled": bool(args.include_disabled)}
    elif act == "send":
        rpc_req = {
            "op": "comm_send", "actor": _resolve_cli_actor(home, args, action=act, env=env),
            "to_lead": args.to_lead, "text": args.text, "kind": args.kind or "lead.consult",
            "reply_expected": args.reply_expected, "causation_id": args.causation_id or None,
            "thread_id": args.thread_id or None, "task_id": args.task_id or None,
            "decision_id": args.decision_id or None, "idempotency_key": args.idempotency_key or "",
        }
    elif act == "reply":
        rpc_req = {
            "op": "comm_reply", "actor": _resolve_cli_actor(home, args, action=act, env=env),
            "request_id": args.request_id, "text": args.text, "kind": args.kind or "chat.reply",
            "reply_token": str(getattr(args, "reply_token", "") or "").strip(),
            "invocation_id": args.invocation_id or "", "idempotency_key": args.idempotency_key or "",
        }
    elif act == "status":
        rpc_req = {"op": "comm_status", "actor": _resolve_cli_actor(home, args, action=act, env=env), "message_id": args.message_id or args.request_id}
    elif act == "runtimes":
        rpc_req = {"op": "comm_runtimes", "state": args.state or None}
    elif act == "reconcile":
        rpc_req = {"op": "comm_reconcile", "dispatch": bool(args.dispatch)}
    else:
        raise KernelError(ERROR_INVALID_ARGS, f"Unknown comm action: {act!r}")

    if supervisor is not None:
        resp = handle_comm_rpc(supervisor, rpc_req)
        if not resp.get("ok"):
            raise KernelError(str(resp.get("errorCode") or "INTERNAL_ERROR"), str(resp.get("error") or "RPC failed"))
        return resp["result"]

    uds_res = _try_uds_comm_rpc(home, rpc_req, socket_path=getattr(args, "socket", None))
    if uds_res is not None:
        return uds_res

    local_sup = MessageCenterSupervisor(home, enable_transports=False, enable_wecom_http=False, dispatch_on_write=True)
    resp = handle_comm_rpc(local_sup, rpc_req)
    if not resp.get("ok"):
        raise KernelError(str(resp.get("errorCode") or "INTERNAL_ERROR"), str(resp.get("error") or "RPC failed"))
    return resp["result"]


__all__ = [
    "COMM_RPC_OPS", "MESSAGE_KIND_ALIASES", "MessageCenterSupervisor", "build_comm_doctor_status",
    "create_default_channel_deliverer", "handle_comm_cli_command", "handle_comm_rpc", "normalize_message_kind",
]
