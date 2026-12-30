"""RuntimeDriver Protocol, capabilities, execution targets, and multi-window RuntimeRegistry.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable

from core.utils import normalize_harness, now_ms

DEFAULT_HEARTBEAT_INTERVAL_MS = 10_000
DEFAULT_RUNTIME_LEASE_TTL_MS = 30_000


@dataclass(frozen=True)
class RuntimeCapabilities:
    """Declared runtime execution capabilities for a host harness."""

    harness: str
    active_wake: bool
    passive_receive: bool
    explicit_reply: bool
    session_inspect: bool = False
    session_inject: bool = False
    session_create: bool = False
    session_cancel: bool = False
    structured_result: bool = False
    raw_capabilities: tuple[str, ...] = ()

    @classmethod
    def from_capability_list(
        cls,
        harness: str,
        raw: list[str] | tuple[str, ...] | set[str],
    ) -> "RuntimeCapabilities":
        norm_h = normalize_harness(harness)
        items = tuple(sorted({str(x).strip() for x in raw if str(x).strip()}))
        s = set(items)
        return cls(
            harness=norm_h,
            active_wake=("session.inject" in s or "session.create" in s or "active.wake" in s),
            passive_receive=True,
            explicit_reply=("reply.explicit" in s or "session.inject" in s),
            session_inspect=("session.inspect" in s),
            session_inject=("session.inject" in s),
            session_create=("session.create" in s),
            session_cancel=("session.cancel" in s),
            structured_result=("result.structured" in s),
            raw_capabilities=items,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness": self.harness,
            "activeWake": self.active_wake,
            "passiveReceive": self.passive_receive,
            "explicitReply": self.explicit_reply,
            "sessionInspect": self.session_inspect,
            "sessionInject": self.session_inject,
            "sessionCreate": self.session_create,
            "sessionCancel": self.session_cancel,
            "structuredResult": self.structured_result,
            "raw": list(self.raw_capabilities),
        }


@dataclass(frozen=True)
class SessionRef:
    harness: str
    session_id: str
    project_id: str = ""
    cwd: str = ""
    lead_name: str = ""


@dataclass(frozen=True)
class SessionState:
    session_id: str
    state: str = "unknown"
    project_id: str = ""
    runtime_id: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessionId": self.session_id,
            "state": self.state,
            "projectId": self.project_id,
            "runtimeId": self.runtime_id,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class ExecutionTarget:
    """Describes the lead/session/project target for runtime driver selection."""

    lead_name: str
    harness: str = ""
    session_id: str = ""
    project_id: str = ""
    cwd: str = ""
    thread_id: str = ""
    preferred_runtime_id: str = ""
    allowed_harnesses: tuple[str, ...] = ()


@dataclass(frozen=True)
class InvocationRequest:
    invocation_id: str
    delivery_id: str
    message_id: str
    request_id: str
    lead_name: str
    harness: str
    session_id: str
    prompt: str
    project_id: str = ""
    cwd: str = ""
    timeout_ms: int = 30_000
    runtime_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SubmissionReceipt:
    ok: bool
    state: str  # accepted | completed | queued | retry_wait | unknown | failed
    runtime_id: str = ""
    runtime_epoch: int = 0
    host_turn_id: str = ""
    reply_text: str = ""
    error_code: str = ""
    error: str = ""


@dataclass(frozen=True)
class CancellationReceipt:
    ok: bool
    cancelled: bool
    error: str = ""


@dataclass(frozen=True)
class InvocationStatus:
    invocation_id: str
    state: str  # running | idle | completed | failed | runtime_lost | unknown | not_found
    reply_text: str = ""
    error: str = ""


@runtime_checkable
class RuntimeDriver(Protocol):
    """Equal execution contract shared by Antigravity, Claude Code, Codex, and Cursor."""

    harness: str

    def capabilities(self) -> RuntimeCapabilities: ...

    def can_handle(self, target: ExecutionTarget) -> bool: ...

    def inspect(self, session: SessionRef) -> SessionState: ...

    def submit(self, request: InvocationRequest) -> SubmissionReceipt: ...

    def cancel(self, invocation_id: str) -> CancellationReceipt: ...

    def reconcile(
        self,
        invocation_id: str,
        *,
        session_id: str = "",
        runtime_id: str = "",
        runtime_epoch: int = 0,
    ) -> InvocationStatus: ...


@dataclass
class RuntimeRegistration:
    """Live registration entry for a connected host window/process."""

    runtime_id: str
    runtime_epoch: int
    harness: str
    boot_id: str
    window_id: str
    pid: int
    project_ids: tuple[str, ...]
    capabilities: RuntimeCapabilities
    max_concurrency: int
    registered_at_ms: int
    last_heartbeat_ms: int
    lease_expires_at_ms: int
    heartbeat_interval_ms: int = DEFAULT_HEARTBEAT_INTERVAL_MS
    lease_ttl_ms: int = DEFAULT_RUNTIME_LEASE_TTL_MS
    active_invocations: int = 0
    sessions: dict[str, SessionState] = field(default_factory=dict)
    transport_invoke: Callable[[InvocationRequest], SubmissionReceipt] | None = None
    transport_inspect: Callable[[SessionRef], SessionState] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "runtimeId": self.runtime_id,
            "runtimeEpoch": self.runtime_epoch,
            "harness": self.harness,
            "bootId": self.boot_id,
            "windowId": self.window_id,
            "pid": self.pid,
            "projectIds": list(self.project_ids),
            "capabilities": self.capabilities.to_dict(),
            "maxConcurrency": self.max_concurrency,
            "heartbeatIntervalMs": self.heartbeat_interval_ms,
            "leaseTtlMs": self.lease_ttl_ms,
            "lastHeartbeatMs": self.last_heartbeat_ms,
            "leaseExpiresAtMs": self.lease_expires_at_ms,
            "activeInvocations": self.active_invocations,
            "sessions": [s.to_dict() for s in self.sessions.values()],
        }


class RuntimeRegistry:
    """Thread-safe online Runtime table with multi-window non-overwriting selection."""

    def __init__(
        self,
        *,
        heartbeat_interval_ms: int = DEFAULT_HEARTBEAT_INTERVAL_MS,
        lease_ttl_ms: int = DEFAULT_RUNTIME_LEASE_TTL_MS,
    ) -> None:
        self._lock = threading.RLock()
        self._heartbeat_interval_ms = max(1000, int(heartbeat_interval_ms))
        self._lease_ttl_ms = max(self._heartbeat_interval_ms * 2, int(lease_ttl_ms))
        self._runtimes: dict[str, RuntimeRegistration] = {}
        self._identity_to_id: dict[tuple[str, str, str, int], str] = {}
        self._epoch_by_id: dict[str, int] = {}
        self._session_index: dict[tuple[str, str], set[str]] = {}
        self._project_index: dict[str, set[str]] = {}
        self._last_success_runtime: dict[tuple[str, str], str] = {}
        self._listeners: list[Callable[[str, RuntimeRegistration], None]] = []

    def add_listener(self, callback: Callable[[str, RuntimeRegistration], None]) -> None:
        with self._lock:
            self._listeners.append(callback)

    def _emit(self, event_name: str, reg: RuntimeRegistration) -> None:
        with self._lock:
            callbacks = list(self._listeners)
        for cb in callbacks:
            try:
                cb(event_name, reg)
            except Exception:
                pass

    def _index_runtime_locked(self, reg: RuntimeRegistration) -> None:
        for pid in reg.project_ids:
            if pid:
                self._project_index.setdefault(pid, set()).add(reg.runtime_id)
        for sid in reg.sessions:
            self._session_index.setdefault((reg.harness, sid), set()).add(reg.runtime_id)

    def _deindex_runtime_locked(self, reg: RuntimeRegistration) -> None:
        for pid in reg.project_ids:
            bucket = self._project_index.get(pid)
            if bucket is not None:
                bucket.discard(reg.runtime_id)
                if not bucket:
                    self._project_index.pop(pid, None)
        for sid in list(reg.sessions.keys()):
            bucket = self._session_index.get((reg.harness, sid))
            if bucket is not None:
                bucket.discard(reg.runtime_id)
                if not bucket:
                    self._session_index.pop((reg.harness, sid), None)

    def register(
        self,
        *,
        harness: str,
        boot_id: str = "",
        window_id: str = "",
        pid: int = 0,
        project_ids: list[str] | tuple[str, ...] = (),
        capabilities: list[str] | tuple[str, ...] | RuntimeCapabilities = (),
        max_concurrency: int = 4,
        runtime_id: str | None = None,
        transport_invoke: Callable[[InvocationRequest], SubmissionReceipt] | None = None,
        transport_inspect: Callable[[SessionRef], SessionState] | None = None,
        now_ms_val: int | None = None,
    ) -> RuntimeRegistration:
        """Register a host runtime; distinct windows receive distinct non-colliding IDs."""
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        norm_h = normalize_harness(harness)
        clean_boot = str(boot_id or "").strip()
        clean_win = str(window_id or "").strip()
        clean_pid = max(0, int(pid or 0))
        norm_projects = tuple(sorted({str(p).strip() for p in (project_ids or ()) if str(p).strip()}))
        caps = (
            capabilities
            if isinstance(capabilities, RuntimeCapabilities)
            else RuntimeCapabilities.from_capability_list(norm_h, capabilities)
        )
        max_conc = max(1, min(int(max_concurrency or 1), 64))

        with self._lock:
            identity = (norm_h, clean_boot, clean_win, clean_pid)
            if runtime_id and str(runtime_id).strip():
                rid = str(runtime_id).strip()
            elif clean_boot or clean_win:
                rid = self._identity_to_id.get(identity) or f"rt-{norm_h[:4]}-{uuid.uuid4().hex[:10]}"
            else:
                rid = f"rt-{norm_h[:4]}-{uuid.uuid4().hex[:10]}"

            existing = self._runtimes.get(rid)
            if existing is not None:
                self._deindex_runtime_locked(existing)
            next_epoch = self._epoch_by_id.get(rid, 0) + 1
            self._epoch_by_id[rid] = next_epoch
            if clean_boot or clean_win:
                self._identity_to_id[identity] = rid

            reg = RuntimeRegistration(
                runtime_id=rid,
                runtime_epoch=next_epoch,
                harness=norm_h,
                boot_id=clean_boot,
                window_id=clean_win,
                pid=clean_pid,
                project_ids=norm_projects,
                capabilities=caps,
                max_concurrency=max_conc,
                registered_at_ms=ts,
                last_heartbeat_ms=ts,
                lease_expires_at_ms=ts + self._lease_ttl_ms,
                heartbeat_interval_ms=self._heartbeat_interval_ms,
                lease_ttl_ms=self._lease_ttl_ms,
                active_invocations=0,
                sessions={},
                transport_invoke=transport_invoke,
                transport_inspect=transport_inspect,
            )
            self._runtimes[rid] = reg
            self._index_runtime_locked(reg)
        self._emit("registered", reg)
        return reg

    def update_sessions(
        self,
        runtime_id: str,
        runtime_epoch: int,
        sessions: list[dict[str, Any]],
        *,
        now_ms_val: int | None = None,
    ) -> RuntimeRegistration | None:
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        with self._lock:
            reg = self._runtimes.get(runtime_id)
            if reg is None or reg.runtime_epoch != int(runtime_epoch):
                return None
            self._deindex_runtime_locked(reg)
            parsed: dict[str, SessionState] = {}
            extra_projects: set[str] = set(reg.project_ids)
            for item in sessions:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("sessionId") or item.get("session_id") or "").strip()
                if not sid:
                    continue
                proj = str(item.get("projectId") or item.get("project_id") or "").strip()
                st = str(item.get("state") or "idle").strip().lower()
                if proj:
                    extra_projects.add(proj)
                parsed[sid] = SessionState(
                    session_id=sid,
                    state=st,
                    project_id=proj,
                    runtime_id=runtime_id,
                )
            reg.sessions = parsed
            reg.project_ids = tuple(sorted(extra_projects))
            reg.last_heartbeat_ms = ts
            reg.lease_expires_at_ms = ts + reg.lease_ttl_ms
            self._index_runtime_locked(reg)
        self._emit("sessions_updated", reg)
        return reg

    def heartbeat(
        self,
        runtime_id: str,
        runtime_epoch: int,
        *,
        now_ms_val: int | None = None,
    ) -> bool:
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        with self._lock:
            reg = self._runtimes.get(runtime_id)
            if reg is None or reg.runtime_epoch != int(runtime_epoch):
                return False
            reg.last_heartbeat_ms = ts
            reg.lease_expires_at_ms = ts + reg.lease_ttl_ms
            return True

    def unregister(self, runtime_id: str, runtime_epoch: int | None = None) -> bool:
        with self._lock:
            reg = self._runtimes.get(runtime_id)
            if reg is None:
                return False
            if runtime_epoch is not None and reg.runtime_epoch != int(runtime_epoch):
                return False
            self._deindex_runtime_locked(reg)
            self._runtimes.pop(runtime_id, None)
        self._emit("unregistered", reg)
        return True

    def prune_expired(self, *, now_ms_val: int | None = None) -> list[str]:
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        expired_regs: list[RuntimeRegistration] = []
        with self._lock:
            for rid, reg in list(self._runtimes.items()):
                if reg.lease_expires_at_ms <= ts:
                    self._deindex_runtime_locked(reg)
                    self._runtimes.pop(rid, None)
                    expired_regs.append(reg)
        for reg in expired_regs:
            self._emit("expired", reg)
        return [r.runtime_id for r in expired_regs]

    def get(self, runtime_id: str) -> RuntimeRegistration | None:
        with self._lock:
            return self._runtimes.get(runtime_id)

    def list_online(
        self,
        *,
        harness: str | None = None,
        now_ms_val: int | None = None,
    ) -> list[RuntimeRegistration]:
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        norm_h = normalize_harness(harness) if harness else None
        with self._lock:
            out = [
                reg
                for reg in self._runtimes.values()
                if reg.lease_expires_at_ms > ts and (norm_h is None or reg.harness == norm_h)
            ]
        out.sort(key=lambda r: r.runtime_id)
        return out

    def record_success(self, harness: str, session_id: str, runtime_id: str) -> None:
        if not session_id or not runtime_id:
            return
        with self._lock:
            self._last_success_runtime[(normalize_harness(harness), session_id)] = runtime_id

    def adjust_load(self, runtime_id: str, delta: int) -> None:
        with self._lock:
            reg = self._runtimes.get(runtime_id)
            if reg is not None:
                reg.active_invocations = max(0, reg.active_invocations + int(delta))

    def select(
        self,
        target: ExecutionTarget,
        *,
        now_ms_val: int | None = None,
    ) -> RuntimeRegistration | None:
        """Select a verified online runtime for `target` without guessing unrelated windows."""
        ts = now_ms() if now_ms_val is None else int(now_ms_val)
        norm_h = normalize_harness(target.harness) if target.harness else ""
        allowed = {normalize_harness(h) for h in target.allowed_harnesses if str(h).strip()}
        sid = str(target.session_id or "").strip()
        pid = str(target.project_id or "").strip()

        with self._lock:
            candidate_ids: set[str] = set()
            if sid and norm_h:
                candidate_ids.update(self._session_index.get((norm_h, sid), ()))
            elif sid:
                for (h_key, s_key), rids in self._session_index.items():
                    if s_key == sid:
                        candidate_ids.update(rids)

            # Fallback to exact project ownership ONLY if no explicit session mapping exists yet.
            if not candidate_ids and pid:
                candidate_ids.update(self._project_index.get(pid, ()))

            eligible: list[RuntimeRegistration] = []
            for rid in candidate_ids:
                reg = self._runtimes.get(rid)
                if reg is None or reg.lease_expires_at_ms <= ts:
                    continue
                if norm_h and reg.harness != norm_h:
                    continue
                if allowed and reg.harness not in allowed:
                    continue
                if not reg.capabilities.active_wake:
                    continue
                if reg.active_invocations >= reg.max_concurrency:
                    continue
                eligible.append(reg)

            if not eligible:
                return None

            last_rid = self._last_success_runtime.get((norm_h or eligible[0].harness, sid), "") if sid else ""

            def _rank(reg: RuntimeRegistration) -> tuple[int, int, int, float, str]:
                has_exact_session = 0 if (sid and sid in reg.sessions) else 1
                is_preferred = 0 if (target.preferred_runtime_id and reg.runtime_id == target.preferred_runtime_id) else 1
                is_last = 0 if (last_rid and reg.runtime_id == last_rid) else 1
                load_ratio = reg.active_invocations / max(1, reg.max_concurrency)
                return (has_exact_session, is_preferred, is_last, load_ratio, reg.runtime_id)

            eligible.sort(key=_rank)
            return eligible[0]


_DRIVER_REGISTRY_LOCK = threading.RLock()
_REGISTERED_RUNTIME_DRIVERS: dict[str, Any] = {}


def register_runtime_driver(harness_id: str, driver_cls: Any) -> None:
    """Register a host RuntimeDriver class/factory for `harness_id` (Layer 2 -> Layer 1)."""
    key = normalize_harness(harness_id)
    if not key:
        raise ValueError("harness_id must be non-empty")
    with _DRIVER_REGISTRY_LOCK:
        _REGISTERED_RUNTIME_DRIVERS[key] = driver_cls


def unregister_runtime_driver(harness_id: str) -> bool:
    """Remove a previously registered RuntimeDriver class/factory."""
    key = normalize_harness(harness_id)
    with _DRIVER_REGISTRY_LOCK:
        return _REGISTERED_RUNTIME_DRIVERS.pop(key, None) is not None


def get_registered_runtime_drivers() -> dict[str, Any]:
    """Return a shallow copy of registered `{harness_id: driver_cls_or_factory}` mappings."""
    with _DRIVER_REGISTRY_LOCK:
        return dict(_REGISTERED_RUNTIME_DRIVERS)


def clear_registered_runtime_drivers() -> None:
    """Clear all registered RuntimeDriver classes (primarily for isolated tests)."""
    with _DRIVER_REGISTRY_LOCK:
        _REGISTERED_RUNTIME_DRIVERS.clear()


__all__ = [
    "CancellationReceipt",
    "DEFAULT_HEARTBEAT_INTERVAL_MS",
    "DEFAULT_RUNTIME_LEASE_TTL_MS",
    "ExecutionTarget",
    "InvocationRequest",
    "InvocationStatus",
    "RuntimeCapabilities",
    "RuntimeDriver",
    "RuntimeRegistration",
    "RuntimeRegistry",
    "SessionRef",
    "SessionState",
    "SubmissionReceipt",
    "clear_registered_runtime_drivers",
    "get_registered_runtime_drivers",
    "register_runtime_driver",
    "unregister_runtime_driver",
]
