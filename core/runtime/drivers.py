"""Four equal RuntimeDriver implementations + unified RuntimeManager.

Drivers:
  1. AntigravityRemoteDriver — reverse-registered UDS (`dev-lead-runtime.sock`)
  2. ClaudeCLIDriver         — `claude --resume <sessionId> -p <prompt>` subprocess
  3. CodexCLIDriver          — `codex exec resume <sessionId> <prompt>` subprocess
  4. CursorHookDriver        — passive Hook receive + explicit MCP reply (`activeWake=False`)

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import inspect
import os
import shutil
import signal
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

from core.utils import is_valid_conv_id, normalize_harness, now_ms

from .base import (
    CancellationReceipt,
    ExecutionTarget,
    InvocationRequest,
    InvocationStatus,
    RuntimeCapabilities,
    RuntimeDriver,
    RuntimeRegistration,
    RuntimeRegistry,
    SessionRef,
    SessionState,
    SubmissionReceipt,
)

SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]

_SENSITIVE_ENV_EXACT = frozenset({
    "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_SIDECAR_UI_TOKEN",
    "ANTIGRAVITY_LS_ADDRESS",
    "DEV_LEAD_WECOM_IPC_TOKEN",
    "WECOM_BOT_SECRET",
})
_SENSITIVE_ENV_SUBSTRINGS = ("CSRF_TOKEN", "SIDECAR_UI_TOKEN", "IPC_TOKEN", "BOT_SECRET")


def _build_cli_subprocess_env(
    harness: str,
    *,
    session_id: str,
    invocation_id: str,
    lead_name: str,
    request_id: str,
) -> dict[str, str]:
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        upper = key.upper()
        if upper in _SENSITIVE_ENV_EXACT or any(s in upper for s in _SENSITIVE_ENV_SUBSTRINGS):
            continue
        env[key] = val
    env["DEV_LEAD_SESSION_ID"] = session_id
    env["DEV_LEAD_INVOCATION_ID"] = invocation_id
    env["DEV_LEAD_LEAD_NAME"] = lead_name
    env["DEV_LEAD_HARNESS"] = harness
    if request_id:
        env["DEV_LEAD_REQUEST_ID"] = request_id
    return env


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass


def _default_subprocess_runner(
    cmd: list[str],
    cwd: str | None,
    timeout_s: float,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(
        cmd,
        cwd=cwd or None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=(os.name == "posix"),
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        _terminate_process_group(proc)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        raise exc
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout=stdout, stderr=stderr)


def _invoke_runner(
    runner: SubprocessRunner,
    cmd: list[str],
    cwd: str | None,
    timeout_s: float,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    try:
        sig = inspect.signature(runner)
        params = list(sig.parameters.values())
        accepts_env = (
            "env" in sig.parameters
            or len(params) >= 4
            or any(p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD) for p in params)
        )
    except (TypeError, ValueError):
        accepts_env = False
    if accepts_env:
        return runner(cmd, cwd, timeout_s, env)
    return runner(cmd, cwd, timeout_s)


def _validate_cli_session_id(session_id: str) -> str:
    clean = str(session_id or "").strip()
    if not clean or clean.startswith("-") or not is_valid_conv_id(clean):
        raise ValueError(f"Invalid CLI session_id: {session_id!r}")
    return clean


class AntigravityRemoteDriver:
    """Dispatches invocations over reverse-registered `dev-lead-runtime.sock` connections."""

    harness = "antigravity"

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
            # Original runtime disconnected, restarted with a new epoch, or service restarted.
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


class _BaseCLIDriver:
    """Shared safe subprocess execution logic for CLI-based host runtimes."""

    harness: str = ""
    default_bin: str = ""
    bin_env: str = ""
    flag_env: str = ""

    def __init__(
        self,
        *,
        bin_path: str | None = None,
        enabled: bool | None = None,
        runner: SubprocessRunner | None = None,
    ) -> None:
        self._explicit_bin = str(bin_path or "").strip()
        self._explicit_enabled = enabled
        self._runner = runner or _default_subprocess_runner
        self._lock = threading.Lock()
        self._statuses: dict[str, InvocationStatus] = {}

    def _resolve_bin(self) -> str | None:
        cand = self._explicit_bin or os.environ.get(self.bin_env, "").strip() or self.default_bin
        if not cand:
            return None
        if os.path.sep in cand:
            p = Path(cand).expanduser()
            return str(p) if (p.is_file() and os.access(p, os.X_OK)) else None
        if self._runner is not _default_subprocess_runner:
            return cand
        return shutil.which(cand)

    def _is_enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return bool(self._explicit_enabled)
        raw = os.environ.get(self.flag_env, "").strip().lower()
        if raw in ("0", "false", "off", "no"):
            return False
        if raw in ("1", "true", "on", "yes"):
            return True
        return self._resolve_bin() is not None

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            harness=self.harness,
            active_wake=self._is_enabled(),
            passive_receive=True,
            explicit_reply=True,
            session_inspect=False,
            session_inject=True,
            session_create=False,
            session_cancel=False,
            structured_result=True,
            raw_capabilities=("session.inject", "reply.explicit", "result.structured"),
        )

    def can_handle(self, target: ExecutionTarget) -> bool:
        if not self._is_enabled():
            return False
        if not self._resolve_bin():
            return False
        return bool(str(target.session_id or "").strip())

    def inspect(self, session: SessionRef) -> SessionState:
        state = "idle" if (self._is_enabled() and self._resolve_bin()) else "unreachable"
        return SessionState(session_id=session.session_id, state=state, project_id=session.project_id)

    def _build_command(self, binary: str, session_id: str, prompt: str) -> list[str]:
        raise NotImplementedError

    def submit(self, request: InvocationRequest) -> SubmissionReceipt:
        if not self._is_enabled():
            return SubmissionReceipt(
                ok=False,
                state="queued",
                error_code="RUNTIME_DISABLED",
                error=f"{self.harness} CLI dispatch is disabled.",
            )
        binary = self._resolve_bin()
        if not binary:
            return SubmissionReceipt(
                ok=False,
                state="queued",
                error_code="RUNTIME_OFFLINE",
                error=f"{self.harness} CLI binary not found.",
            )
        try:
            clean_sid = _validate_cli_session_id(request.session_id)
        except ValueError as exc:
            return SubmissionReceipt(ok=False, state="failed", error_code="INVALID_SESSION_ID", error=str(exc))

        cwd = str(request.cwd or "").strip() or None
        if cwd and not Path(cwd).is_dir():
            return SubmissionReceipt(
                ok=False,
                state="failed",
                error_code="INVALID_CWD",
                error=f"{self.harness} working directory does not exist: {cwd}",
            )
        cmd = self._build_command(binary, clean_sid, request.prompt)
        timeout_s = max(1.0, float(request.timeout_ms or 30_000) / 1000.0)
        sub_env = _build_cli_subprocess_env(
            self.harness,
            session_id=clean_sid,
            invocation_id=request.invocation_id,
            lead_name=request.lead_name,
            request_id=request.request_id,
        )
        try:
            proc = _invoke_runner(self._runner, cmd, cwd, timeout_s, sub_env)
        except subprocess.TimeoutExpired:
            status = InvocationStatus(invocation_id=request.invocation_id, state="unknown", error="CLI timed out")
            with self._lock:
                self._statuses[request.invocation_id] = status
            return SubmissionReceipt(
                ok=False,
                state="unknown",
                runtime_id=f"cli-{self.harness}",
                runtime_epoch=1,
                error_code="CLI_TIMEOUT",
                error=f"{self.harness} CLI execution timed out.",
            )
        except FileNotFoundError:
            return SubmissionReceipt(
                ok=False,
                state="queued",
                error_code="RUNTIME_OFFLINE",
                error=f"{self.harness} CLI binary disappeared before launch.",
            )
        except OSError as exc:
            return SubmissionReceipt(
                ok=False,
                state="retry_wait",
                error_code="CLI_SPAWN_ERROR",
                error=f"{self.harness} CLI spawn error: {exc}",
            )

        out = str(proc.stdout or "").strip()
        err = str(proc.stderr or "").strip()
        if proc.returncode == 0:
            status = InvocationStatus(invocation_id=request.invocation_id, state="completed", reply_text=out)
            with self._lock:
                self._statuses[request.invocation_id] = status
            return SubmissionReceipt(
                ok=True,
                state="completed" if out else "accepted",
                runtime_id=f"cli-{self.harness}",
                runtime_epoch=1,
                reply_text=out,
            )

        status = InvocationStatus(
            invocation_id=request.invocation_id,
            state="failed",
            error=err[:400] or f"exit code {proc.returncode}",
        )
        with self._lock:
            self._statuses[request.invocation_id] = status
        return SubmissionReceipt(
            ok=False,
            state="retry_wait",
            runtime_id=f"cli-{self.harness}",
            runtime_epoch=1,
            error_code="CLI_NONZERO_EXIT",
            error=err[:400] or f"{self.harness} exited with code {proc.returncode}",
        )

    def cancel(self, invocation_id: str) -> CancellationReceipt:
        return CancellationReceipt(ok=False, cancelled=False, error="Synchronous CLI invocation cannot be cancelled remotely.")

    def reconcile(
        self,
        invocation_id: str,
        *,
        session_id: str = "",
        runtime_id: str = "",
        runtime_epoch: int = 0,
    ) -> InvocationStatus:
        del session_id, runtime_id, runtime_epoch
        with self._lock:
            tracked = self._statuses.get(invocation_id)
        if tracked is not None:
            return tracked
        return InvocationStatus(invocation_id=invocation_id, state="runtime_lost", error="CLI process state not in memory")


class ClaudeCLIDriver(_BaseCLIDriver):
    """Equal Claude Code runtime driver via `claude --resume <sessionId> -p <prompt>`."""

    harness = "claude"
    default_bin = "claude"
    bin_env = "DEV_LEAD_CLAUDE_BIN"
    flag_env = "DEV_LEAD_CLAUDE_CLI_DISPATCH"

    def _build_command(self, binary: str, session_id: str, prompt: str) -> list[str]:
        return [binary, "--resume", session_id, "-p", prompt]


class CodexCLIDriver(_BaseCLIDriver):
    """Equal OpenAI Codex runtime driver via `codex exec resume <sessionId> <prompt>`."""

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


class RuntimeManager:
    """Unified multi-harness dispatcher over all four equal RuntimeDriver implementations."""

    def __init__(
        self,
        *,
        registry: RuntimeRegistry | None = None,
        drivers: dict[str, RuntimeDriver] | None = None,
    ) -> None:
        self.registry = registry or RuntimeRegistry()
        self._drivers: dict[str, RuntimeDriver] = {}
        if drivers is not None:
            for h, drv in drivers.items():
                self.register_driver(drv, harness_key=h)
        else:
            self.register_driver(AntigravityRemoteDriver(self.registry))
            self.register_driver(ClaudeCLIDriver())
            self.register_driver(CodexCLIDriver())
            self.register_driver(CursorHookDriver())

    def register_driver(self, driver: RuntimeDriver, *, harness_key: str | None = None) -> None:
        key = normalize_harness(harness_key or driver.harness)
        self._drivers[key] = driver

    def get_driver(self, harness: str) -> RuntimeDriver | None:
        return self._drivers.get(normalize_harness(harness))

    def list_drivers(self) -> dict[str, RuntimeDriver]:
        return dict(self._drivers)

    def capabilities_matrix(self) -> dict[str, dict[str, Any]]:
        return {h: drv.capabilities().to_dict() for h, drv in sorted(self._drivers.items())}

    def select_driver(
        self,
        target: ExecutionTarget,
    ) -> tuple[RuntimeDriver | None, RuntimeRegistration | None]:
        """Choose the authorized driver + optional online registration for `target`."""
        allowed = {normalize_harness(h) for h in target.allowed_harnesses if str(h).strip()}
        preferred_h = normalize_harness(target.harness) if target.harness else ""
        if preferred_h:
            if allowed and preferred_h not in allowed:
                return None, None
            drv = self._drivers.get(preferred_h)
            if drv is None:
                return None, None
            if preferred_h == "antigravity":
                reg = self.registry.select(
                    ExecutionTarget(
                        lead_name=target.lead_name,
                        harness=preferred_h,
                        session_id=target.session_id,
                        project_id=target.project_id,
                        cwd=target.cwd,
                        thread_id=target.thread_id,
                        preferred_runtime_id=target.preferred_runtime_id,
                        allowed_harnesses=target.allowed_harnesses,
                    )
                )
                return drv, reg
            return drv, None

        # No explicit harness pinned on target: check online registered runtimes first.
        reg = self.registry.select(target)
        if reg is not None:
            drv = self._drivers.get(reg.harness)
            if drv is not None:
                return drv, reg
        return None, None

    def inspect(self, target: ExecutionTarget) -> SessionState:
        drv, _ = self.select_driver(target)
        if drv is None:
            return SessionState(session_id=target.session_id, state="unreachable", project_id=target.project_id)
        return drv.inspect(
            SessionRef(
                harness=drv.harness,
                session_id=target.session_id,
                project_id=target.project_id,
                cwd=target.cwd,
                lead_name=target.lead_name,
            )
        )

    def submit(
        self,
        request: InvocationRequest,
        *,
        target: ExecutionTarget | None = None,
    ) -> SubmissionReceipt:
        eff_target = target or ExecutionTarget(
            lead_name=request.lead_name,
            harness=request.harness,
            session_id=request.session_id,
            project_id=request.project_id,
            cwd=request.cwd,
            preferred_runtime_id=request.runtime_id,
        )
        drv, reg = self.select_driver(eff_target)
        if drv is None:
            return SubmissionReceipt(
                ok=False,
                state="queued",
                error_code="RUNTIME_OFFLINE",
                error=f"No runtime driver available for harness={eff_target.harness or 'any'}.",
            )
        if not drv.capabilities().active_wake:
            return drv.submit(request)
        if reg is not None and not request.runtime_id:
            request = InvocationRequest(
                invocation_id=request.invocation_id,
                delivery_id=request.delivery_id,
                message_id=request.message_id,
                request_id=request.request_id,
                lead_name=request.lead_name,
                harness=drv.harness,
                session_id=request.session_id,
                prompt=request.prompt,
                project_id=request.project_id,
                cwd=request.cwd,
                timeout_ms=request.timeout_ms,
                runtime_id=reg.runtime_id,
                metadata=request.metadata,
            )
        return drv.submit(request)

    def cancel(self, harness: str, invocation_id: str) -> CancellationReceipt:
        drv = self.get_driver(harness)
        if drv is None:
            return CancellationReceipt(ok=False, cancelled=False, error=f"Unknown harness: {harness}")
        return drv.cancel(invocation_id)

    def reconcile(
        self,
        harness: str,
        invocation_id: str,
        *,
        session_id: str = "",
        runtime_id: str = "",
        runtime_epoch: int = 0,
    ) -> InvocationStatus:
        drv = self.get_driver(harness)
        if drv is None:
            return InvocationStatus(invocation_id=invocation_id, state="unknown", error=f"Unknown harness: {harness}")
        try:
            sig = inspect.signature(drv.reconcile)
            if "session_id" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                return drv.reconcile(
                    invocation_id,
                    session_id=session_id,
                    runtime_id=runtime_id,
                    runtime_epoch=runtime_epoch,
                )
        except (TypeError, ValueError):
            pass
        return drv.reconcile(invocation_id)


__all__ = [
    "AntigravityRemoteDriver",
    "ClaudeCLIDriver",
    "CodexCLIDriver",
    "CursorHookDriver",
    "RuntimeManager",
    "SubprocessRunner",
]
