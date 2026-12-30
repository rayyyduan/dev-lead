"""Four equal host RuntimeDriver implementations (Layer 2 -> Layer 1 registration).

Drivers:
  1. AntigravityRemoteDriver — reverse-registered UDS (`dev-lead-runtime.sock`)
  2. ClaudeCLIDriver         — `claude --resume <sessionId> -p <prompt>` subprocess
  3. CodexCLIDriver          — `codex exec resume <sessionId> -- <prompt>` subprocess
  4. CursorHookDriver        — passive Hook receive + explicit MCP reply (`activeWake=False`)

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import threading

from runtime.drivers.base import (
    CancellationReceipt,
    ExecutionTarget,
    InvocationRequest,
    InvocationStatus,
    RuntimeCapabilities,
    RuntimeRegistration,
    RuntimeRegistry,
    SessionRef,
    SessionState,
    SubmissionReceipt,
    register_runtime_driver,
)
from core.utils import now_ms

from .cli_driver_base import SubprocessRunner, _BaseCLIDriver


class AntigravityRemoteDriver:
    """Dispatches invocations over reverse-registered `dev-lead-runtime.sock` connections."""

    harness = "antigravity"
    uses_runtime_registry = True

    def __init__(self, registry: RuntimeRegistry) -> None:
        self._registry = registry
        self._lock = threading.Lock()
        self._tracked: dict[str, tuple[str, int, str]] = {}  # inv_id -> (runtime_id, epoch, session_id)

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            harness=self.harness,
            active_wake=True,
            passive_receive=True,
            explicit_reply=True,
            session_inspect=True,
            session_inject=True,
            session_create=False,
            session_cancel=True,
            structured_result=False,
            raw_capabilities=("session.inspect", "session.inject", "reply.explicit"),
        )

    def can_handle(self, target: ExecutionTarget) -> bool:
        eff = ExecutionTarget(
            lead_name=target.lead_name,
            harness=self.harness,
            session_id=target.session_id,
            project_id=target.project_id,
            cwd=target.cwd,
            thread_id=target.thread_id,
            preferred_runtime_id=target.preferred_runtime_id,
            allowed_harnesses=target.allowed_harnesses,
        )
        return self._registry.select(eff) is not None

    def inspect(self, session: SessionRef) -> SessionState:
        target = ExecutionTarget(
            lead_name=session.lead_name,
            harness=self.harness,
            session_id=session.session_id,
            project_id=session.project_id,
            cwd=session.cwd,
        )
        reg = self._registry.select(target)
        if reg is None:
            return SessionState(session_id=session.session_id, state="unreachable", project_id=session.project_id)
        if reg.transport_inspect is not None:
            try:
                return reg.transport_inspect(session)
            except Exception:
                return SessionState(
                    session_id=session.session_id,
                    state="unknown",
                    project_id=session.project_id,
                    runtime_id=reg.runtime_id,
                )
        cached = reg.sessions.get(session.session_id)
        if cached is not None:
            return cached
        return SessionState(
            session_id=session.session_id,
            state="unknown",
            project_id=session.project_id,
            runtime_id=reg.runtime_id,
        )

    def submit(self, request: InvocationRequest) -> SubmissionReceipt:
        reg: RuntimeRegistration | None = None
        if request.runtime_id:
            cand = self._registry.get(request.runtime_id)
            if cand is not None and cand.harness == self.harness and cand.lease_expires_at_ms > now_ms():
                reg = cand
        if reg is None:
            target = ExecutionTarget(
                lead_name=request.lead_name,
                harness=self.harness,
                session_id=request.session_id,
                project_id=request.project_id,
                cwd=request.cwd,
            )
            reg = self._registry.select(target)
        if reg is None:
            return SubmissionReceipt(
                ok=False,
                state="queued",
                error_code="RUNTIME_OFFLINE",
                error="No online Antigravity runtime can access the target session.",
            )
        if reg.transport_invoke is None:
            return SubmissionReceipt(
                ok=False,
                state="queued",
                runtime_id=reg.runtime_id,
                runtime_epoch=reg.runtime_epoch,
                error_code="RUNTIME_NO_TRANSPORT",
                error="Registered Antigravity runtime has no active UDS transport channel.",
            )

        self._registry.adjust_load(reg.runtime_id, +1)
        try:
            receipt = reg.transport_invoke(request)
        except TimeoutError as exc:
            with self._lock:
                self._tracked[request.invocation_id] = (reg.runtime_id, reg.runtime_epoch, request.session_id)
            return SubmissionReceipt(
                ok=False,
                state="unknown",
                runtime_id=reg.runtime_id,
                runtime_epoch=reg.runtime_epoch,
                error_code="SUBMIT_UNCERTAIN",
                error=f"Antigravity invoke timed out: {exc}",
            )
        except Exception as exc:
            with self._lock:
                self._tracked[request.invocation_id] = (reg.runtime_id, reg.runtime_epoch, request.session_id)
            return SubmissionReceipt(
                ok=False,
                state="unknown",
                runtime_id=reg.runtime_id,
                runtime_epoch=reg.runtime_epoch,
                error_code="SUBMIT_UNCERTAIN",
                error=f"Antigravity invoke transport error: {exc}",
            )
        finally:
            self._registry.adjust_load(reg.runtime_id, -1)

        if receipt.ok and receipt.state in ("accepted", "completed"):
            self._registry.record_success(self.harness, request.session_id, reg.runtime_id)
            with self._lock:
                self._tracked[request.invocation_id] = (reg.runtime_id, reg.runtime_epoch, request.session_id)
        return SubmissionReceipt(
            ok=receipt.ok,
            state=receipt.state,
            runtime_id=receipt.runtime_id or reg.runtime_id,
            runtime_epoch=receipt.runtime_epoch or reg.runtime_epoch,
            host_turn_id=receipt.host_turn_id,
            reply_text=receipt.reply_text,
            error_code=receipt.error_code,
            error=receipt.error,
        )

    def cancel(self, invocation_id: str) -> CancellationReceipt:
        with self._lock:
            self._tracked.pop(invocation_id, None)
        return CancellationReceipt(ok=True, cancelled=True)

    def reconcile(
        self,
        invocation_id: str,
        *,
        session_id: str = "",
        runtime_id: str = "",
        runtime_epoch: int = 0,
    ) -> InvocationStatus:
        with self._lock:
            entry = self._tracked.get(invocation_id)
        rid = entry[0] if entry is not None else str(runtime_id or "").strip()
        epoch = entry[1] if entry is not None else int(runtime_epoch or 0)
        sid = entry[2] if entry is not None else str(session_id or "").strip()

        reg = self._registry.get(rid) if rid else None
        if reg is None or (epoch and reg.runtime_epoch != epoch):
            if sid:
                alt = self._registry.select(ExecutionTarget(lead_name="", harness=self.harness, session_id=sid))
                if alt is not None and alt.transport_inspect is not None:
                    try:
                        st = alt.transport_inspect(SessionRef(harness=self.harness, session_id=sid))
                        if st.state == "running":
                            return InvocationStatus(invocation_id=invocation_id, state="running")
                        if st.state == "idle":
                            return InvocationStatus(invocation_id=invocation_id, state="idle")
                    except Exception:
                        pass
            return InvocationStatus(invocation_id=invocation_id, state="runtime_lost", error="Runtime disconnected or epoch changed")

        if sid:
            if reg.transport_inspect is not None:
                try:
                    st = reg.transport_inspect(SessionRef(harness=self.harness, session_id=sid))
                    if st.state == "running":
                        return InvocationStatus(invocation_id=invocation_id, state="running")
                    if st.state == "idle":
                        return InvocationStatus(invocation_id=invocation_id, state="idle")
                except Exception:
                    return InvocationStatus(invocation_id=invocation_id, state="unknown")
            cached = reg.sessions.get(sid)
            if cached is not None and cached.state in ("running", "idle"):
                return InvocationStatus(invocation_id=invocation_id, state=cached.state)
        return InvocationStatus(invocation_id=invocation_id, state="unknown")


class ClaudeCLIDriver(_BaseCLIDriver):
    """Equal Claude Code runtime driver via `claude --resume <sessionId> -p <prompt>`."""

    harness = "claude"
    default_bin = "claude"
    bin_env = "DEV_LEAD_CLAUDE_BIN"
    flag_env = "DEV_LEAD_CLAUDE_CLI_DISPATCH"

    def _build_command(self, binary: str, session_id: str, prompt: str) -> list[str]:
        return [binary, "--resume", session_id, "-p", prompt]


class CodexCLIDriver(_BaseCLIDriver):
    """Equal OpenAI Codex runtime driver via `codex exec resume <sessionId> -- <prompt>`."""

    harness = "codex"
    default_bin = "codex"
    bin_env = "DEV_LEAD_CODEX_BIN"
    flag_env = "DEV_LEAD_CODEX_CLI_DISPATCH"

    def _build_command(self, binary: str, session_id: str, prompt: str) -> list[str]:
        return [binary, "exec", "resume", session_id, "--", prompt]


class CursorHookDriver:
    """Equal Cursor runtime driver: passive Hook receive + explicit MCP reply (no active wake)."""

    harness = "cursor"

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            harness=self.harness,
            active_wake=False,
            passive_receive=True,
            explicit_reply=True,
            session_inspect=False,
            session_inject=False,
            session_create=False,
            session_cancel=False,
            structured_result=False,
            raw_capabilities=("passive.receive", "reply.explicit"),
        )

    def can_handle(self, target: ExecutionTarget) -> bool:
        return False

    def inspect(self, session: SessionRef) -> SessionState:
        return SessionState(
            session_id=session.session_id,
            state="passive",
            project_id=session.project_id,
            details={"activeWake": False, "passiveReceive": True, "explicitReply": True},
        )

    def submit(self, request: InvocationRequest) -> SubmissionReceipt:
        return SubmissionReceipt(
            ok=False,
            state="queued",
            error_code="PASSIVE_RECEIVE_ONLY",
            error="Cursor runtime does not support active wake; message remains queued for Hook pickup.",
        )

    def cancel(self, invocation_id: str) -> CancellationReceipt:
        return CancellationReceipt(ok=True, cancelled=False, error="Cursor runtime uses passive Hook pickup.")

    def reconcile(
        self,
        invocation_id: str,
        *,
        session_id: str = "",
        runtime_id: str = "",
        runtime_epoch: int = 0,
    ) -> InvocationStatus:
        del session_id, runtime_id, runtime_epoch
        return InvocationStatus(invocation_id=invocation_id, state="unknown")


def register_builtin_runtime_drivers() -> None:
    """Register all 4 builtin host RuntimeDriver classes into `runtime.drivers.base`."""
    register_runtime_driver("antigravity", AntigravityRemoteDriver)
    register_runtime_driver("claude", ClaudeCLIDriver)
    register_runtime_driver("codex", CodexCLIDriver)
    register_runtime_driver("cursor", CursorHookDriver)


register_builtin_runtime_drivers()


__all__ = [
    "AntigravityRemoteDriver",
    "ClaudeCLIDriver",
    "CodexCLIDriver",
    "CursorHookDriver",
    "SubprocessRunner",
    "register_builtin_runtime_drivers",
]
