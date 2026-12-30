"""Shared safe subprocess execution base for CLI-backed host RuntimeDrivers.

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
from typing import Callable

from runtime.drivers.base import (
    CancellationReceipt,
    ExecutionTarget,
    InvocationRequest,
    InvocationStatus,
    RuntimeCapabilities,
    SessionRef,
    SessionState,
    SubmissionReceipt,
)
from core.utils import is_valid_conv_id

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


__all__ = ["SubprocessRunner", "_BaseCLIDriver"]
