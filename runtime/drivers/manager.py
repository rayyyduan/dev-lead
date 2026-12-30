"""Host-agnostic RuntimeManager orchestrating registered RuntimeDriver implementations.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import inspect
from typing import Any

from core.extensions import ensure_extension_loaded
from core.utils import normalize_harness

from .base import (
    CancellationReceipt,
    ExecutionTarget,
    InvocationRequest,
    InvocationStatus,
    RuntimeDriver,
    RuntimeRegistration,
    RuntimeRegistry,
    SessionRef,
    SessionState,
    SubmissionReceipt,
    get_registered_runtime_drivers,
)


def _instantiate_driver(driver_cls_or_factory: Any, registry: RuntimeRegistry) -> RuntimeDriver:
    """Instantiate a registered driver class/factory, injecting `registry` when accepted."""
    if not callable(driver_cls_or_factory):
        return driver_cls_or_factory
    try:
        sig = inspect.signature(driver_cls_or_factory)
        params = list(sig.parameters.values())
    except (TypeError, ValueError):
        return driver_cls_or_factory()

    if "registry" in sig.parameters:
        return driver_cls_or_factory(registry)
    required_pos = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and p.default is inspect.Parameter.empty
    ]
    if len(required_pos) == 1:
        return driver_cls_or_factory(registry)
    return driver_cls_or_factory()


class RuntimeManager:
    """Unified multi-harness dispatcher over dynamically registered RuntimeDriver plugins."""

    def __init__(
        self,
        *,
        registry: RuntimeRegistry | None = None,
        drivers: dict[str, RuntimeDriver] | None = None,
        auto_discover: bool = True,
    ) -> None:
        self.registry = registry or RuntimeRegistry()
        self._drivers: dict[str, RuntimeDriver] = {}
        if drivers is not None:
            for h, drv in drivers.items():
                self.register_driver(drv, harness_key=h)
            return

        registered = get_registered_runtime_drivers()
        if not registered and auto_discover:
            ensure_extension_loaded("runtime_drivers")
            registered = get_registered_runtime_drivers()
        for h, factory in registered.items():
            self.register_driver(_instantiate_driver(factory, self.registry), harness_key=h)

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
            if getattr(drv, "uses_runtime_registry", False):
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


__all__ = ["RuntimeManager"]
