"""Structured kernel error types and stable error code classification.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

ERROR_INVALID_ARGS = "INVALID_ARGS"
ERROR_NOT_FOUND = "NOT_FOUND"
ERROR_FORBIDDEN = "FORBIDDEN"
ERROR_OWNER_CHANGED = "OWNER_CHANGED"
ERROR_DECISION_CONFLICT = "DECISION_CONFLICT"
ERROR_DUPLICATE = "DUPLICATE"
ERROR_EVIDENCE_MISSING = "EVIDENCE_MISSING"
ERROR_INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"
ERROR_LEASE_EXPIRED = "LEASE_EXPIRED"
ERROR_LEASE_CONFLICT = "LEASE_CONFLICT"
ERROR_POLICY_DENIED = "POLICY_DENIED"
ERROR_DECISION_REQUIRED = "DECISION_REQUIRED"
ERROR_UNTRUSTED_PLUGIN = "UNTRUSTED_PLUGIN"
ERROR_PLUGIN_UNAVAILABLE = "PLUGIN_UNAVAILABLE"
ERROR_DATA_DOWNGRADE = "DATA_DOWNGRADE"
ERROR_SYNC_ENVELOPE = "SYNC_ENVELOPE_ERROR"
ERROR_SYNC_INTEGRITY = "SYNC_INTEGRITY_ERROR"
ERROR_SYNC_VERSION = "SYNC_VERSION_UNSUPPORTED"
ERROR_TIMEOUT = "TIMEOUT"
ERROR_KERNEL = "KERNEL_ERROR"


class KernelError(RuntimeError):
    """Domain error carrying a stable machine-readable `error_code`."""

    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or ERROR_KERNEL).strip().upper()
        self.details = dict(details) if isinstance(details, dict) else {}


class GateSecurityError(KernelError):
    """Explicit fail-closed security block raised inside a `PreToolUse` safety gate."""

    def __init__(
        self,
        reason: str,
        *,
        rule: str = "gate_security_error",
        lead_name: str | None = None,
        error_code: str = ERROR_FORBIDDEN,
    ) -> None:
        super().__init__(
            error_code,
            reason,
            details={"rule": rule, "lead_name": lead_name},
        )
        self.rule = rule
        self.lead_name = lead_name


def classify_error_code(exc: BaseException) -> str:
    """Map an exception raised in kernel CLI execution to a stable `errorCode`."""
    explicit = getattr(exc, "error_code", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().upper()

    cls_name = type(exc).__name__
    if cls_name == "WorkspaceTrustError":
        return ERROR_UNTRUSTED_PLUGIN
    if cls_name in ("PermissionApprovalRequiredError", "PermissionEscalationError"):
        return ERROR_FORBIDDEN
    if cls_name == "DataDowngradeError":
        return ERROR_DATA_DOWNGRADE
    if cls_name == "SyncVersionError":
        return ERROR_SYNC_VERSION
    if cls_name == "SyncIntegrityError":
        return ERROR_SYNC_INTEGRITY
    if cls_name == "SyncEnvelopeError":
        return ERROR_SYNC_ENVELOPE
    if cls_name in ("ManifestError", "PluginQuotaError"):
        return ERROR_INVALID_ARGS

    if isinstance(exc, PermissionError):
        return ERROR_FORBIDDEN
    if isinstance(exc, (FileNotFoundError, KeyError)):
        return ERROR_NOT_FOUND
    if isinstance(exc, (TimeoutError,)):
        return ERROR_TIMEOUT
    if isinstance(exc, sqlite3.IntegrityError):
        low = str(exc).lower()
        if "foreign key" in low:
            return ERROR_INVALID_ARGS
        return ERROR_DUPLICATE
    if isinstance(exc, (ValueError, json.JSONDecodeError, TypeError)):
        return ERROR_INVALID_ARGS
    return ERROR_KERNEL


__all__ = [
    "ERROR_DATA_DOWNGRADE",
    "ERROR_DECISION_CONFLICT",
    "ERROR_DECISION_REQUIRED",
    "ERROR_DUPLICATE",
    "ERROR_EVIDENCE_MISSING",
    "ERROR_FORBIDDEN",
    "ERROR_INVALID_ARGS",
    "ERROR_INVALID_STATE_TRANSITION",
    "ERROR_KERNEL",
    "ERROR_LEASE_CONFLICT",
    "ERROR_LEASE_EXPIRED",
    "ERROR_NOT_FOUND",
    "ERROR_OWNER_CHANGED",
    "ERROR_PLUGIN_UNAVAILABLE",
    "ERROR_POLICY_DENIED",
    "ERROR_SYNC_ENVELOPE",
    "ERROR_SYNC_INTEGRITY",
    "ERROR_SYNC_VERSION",
    "ERROR_TIMEOUT",
    "ERROR_UNTRUSTED_PLUGIN",
    "GateSecurityError",
    "KernelError",
    "classify_error_code",
]
