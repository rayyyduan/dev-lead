"""Authoritative 6-state task state machine, strict transition matrix, and legacy mirror derivation.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Iterable

from .errors import ERROR_INVALID_ARGS, ERROR_INVALID_STATE_TRANSITION, KernelError

__all__ = [
    "ACTIVE_TASK_STATES",
    "ALLOWED_TASK_TRANSITIONS",
    "MAX_STATE_NOTE_CHARS",
    "TASK_STATES",
    "TASK_STATE_SET",
    "TERMINAL_TASK_STATES",
    "derive_legacy_mirrors",
    "normalize_state_note",
    "normalize_task_state",
    "resolve_row_state",
    "validate_task_transition",
]

TASK_STATES: tuple[str, ...] = ("planned", "working", "waiting", "needs_you", "done", "canceled")
TASK_STATE_SET: frozenset[str] = frozenset(TASK_STATES)
ACTIVE_TASK_STATES: frozenset[str] = frozenset({"planned", "working", "waiting", "needs_you"})
TERMINAL_TASK_STATES: frozenset[str] = frozenset({"done", "canceled"})
MAX_STATE_NOTE_CHARS = 200

# Structural 6x6 reachability matrix. Guarded edges (`-> needs_you`, `needs_you -> working`,
# `done -> working`, `* -> waiting`, `working -> done`) are additionally gated in `validate_task_transition()`.
ALLOWED_TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "planned": frozenset({"planned", "working", "waiting", "needs_you", "canceled"}),
    "working": frozenset({"planned", "working", "waiting", "needs_you", "done", "canceled"}),
    "waiting": frozenset({"planned", "working", "waiting", "needs_you", "canceled"}),
    "needs_you": frozenset({"working", "needs_you", "canceled"}),
    "done": frozenset({"working", "done"}),
    "canceled": frozenset({"canceled"}),
}

_LEGACY_LIFECYCLE_TO_STATE: dict[str, str] = {
    "captured": "planned",
    "queued": "planned",
    "running": "working",
    "awaiting_review": "working",
    "failed": "working",
    "waiting_external": "waiting",
    "waiting_decision": "needs_you",
    "delivered": "done",
    "archived": "done",
    "cancelled": "canceled",
    "canceled": "canceled",
}

_STATE_TO_LEGACY_LIFECYCLE: dict[str, str] = {
    "planned": "queued",
    "working": "running",
    "waiting": "waiting_external",
    "needs_you": "waiting_decision",
    "done": "delivered",
    "canceled": "cancelled",
}


def normalize_state_note(raw: str | None, *, max_len: int = MAX_STATE_NOTE_CHARS) -> str:
    """Trim, collapse newlines/whitespace into a single line, and bound `state_note` length."""
    cleaned = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not cleaned:
        return ""
    return cleaned[:max_len].strip() if max_len > 0 and len(cleaned) > max_len else cleaned


def normalize_task_state(
    state: str | None = None,
    *,
    lifecycle_state: str | None = None,
    status: str | None = None,
    queued: bool | None = None,
    default: str = "working",
) -> str:
    """Normalize a 6-state value (accepting `cancelled` -> `canceled`) or map legacy fields into 6 states."""
    if state is not None and str(state).strip():
        low = str(state).strip().lower()
        if low == "cancelled":
            return "canceled"
        if low in TASK_STATE_SET:
            return low
        if low in _LEGACY_LIFECYCLE_TO_STATE:
            return _LEGACY_LIFECYCLE_TO_STATE[low]
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"Invalid task state: {state!r} (expected one of {', '.join(TASK_STATES)})",
            details={"requestedState": state, "allowedStates": list(TASK_STATES)},
        )

    if lifecycle_state is not None and str(lifecycle_state).strip():
        low_life = str(lifecycle_state).strip().lower()
        if low_life in TASK_STATE_SET:
            return low_life
        mapped = _LEGACY_LIFECYCLE_TO_STATE.get(low_life)
        if mapped is not None:
            return mapped
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"Invalid lifecycle_state: {lifecycle_state!r}",
            details={"requestedLifecycleState": lifecycle_state},
        )

    if status is not None and str(status).strip():
        low_st = str(status).strip().lower()
        if low_st == "done":
            return "done"
        if low_st in ("cancelled", "canceled"):
            return "canceled"
        if low_st == "active":
            return "planned" if queued else "working"
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"Invalid task status: {status!r}",
            details={"requestedStatus": status},
        )

    if queued is True:
        return "planned"
    if queued is False:
        return "working"

    clean_default = str(default or "working").strip().lower()
    if clean_default == "cancelled":
        return "canceled"
    if clean_default in TASK_STATE_SET:
        return clean_default
    raise KernelError(ERROR_INVALID_ARGS, f"Invalid default task state: {default!r}")


def _has_nonempty_deps(depends_on: Iterable[Any] | None) -> bool:
    if depends_on is None:
        return False
    return any(bool(str(item or "").strip()) for item in depends_on)


def validate_task_transition(
    current_state: str,
    target_state: str,
    *,
    state_note: str = "",
    depends_on: Iterable[Any] | None = None,
    allow_system_transition: bool = False,
    reopen: bool = False,
    allow_complete: bool = True,
    task_id: str = "",
) -> str:
    """Validate a 6x6 task state transition and return the normalized target state."""
    cur = normalize_task_state(current_state)
    nxt = normalize_task_state(target_state)
    details: dict[str, Any] = {"taskId": task_id, "from": cur, "to": nxt}

    if nxt == "done" and not allow_complete:
        raise KernelError(
            ERROR_INVALID_STATE_TRANSITION,
            "禁止通过通用 update_task 直接将任务设为完成态（done），请改用 complete_task 走状态机与证据验收门禁。",
            details=details,
        )

    if cur == nxt:
        return nxt

    if cur == "canceled":
        raise KernelError(
            ERROR_INVALID_STATE_TRANSITION,
            f"已取消任务（canceled）为终态，禁止流转到 {nxt}",
            details=details,
        )

    if cur == "done":
        if nxt == "working" and reopen:
            return nxt
        msg = (
            "已完成任务（done）仅允许通过显式 reopen=True 重开回 working"
            if nxt == "working"
            else f"非法任务状态迁移：{cur} -> {nxt}（done 仅允许显式 reopen 回 working）"
        )
        raise KernelError(ERROR_INVALID_STATE_TRANSITION, msg, details=details)

    if cur == "needs_you":
        if nxt == "done":
            raise KernelError(
                ERROR_INVALID_STATE_TRANSITION,
                "待拍板任务（needs_you）硬禁止直接完成（done），须先完成拍板回流至 working",
                details=details,
            )
        if nxt == "canceled":
            return nxt
        if nxt == "working":
            if allow_system_transition:
                return nxt
            raise KernelError(
                ERROR_INVALID_STATE_TRANSITION,
                "待拍板任务（needs_you）仅允许由系统拍板结单自动推进回 working",
                details=details,
            )
        raise KernelError(
            ERROR_INVALID_STATE_TRANSITION,
            f"非法任务状态迁移：{cur} -> {nxt}（needs_you 禁止直接跳往 {nxt}）",
            details=details,
        )

    # cur in ("planned", "working", "waiting")
    if nxt == "needs_you":
        if allow_system_transition:
            return nxt
        raise KernelError(
            ERROR_INVALID_STATE_TRANSITION,
            "禁止手动将任务设为 needs_you，请通过发起拍板（open_decision）由系统自动流转",
            details=details,
        )

    if nxt == "done":
        if cur != "working":
            raise KernelError(
                ERROR_INVALID_STATE_TRANSITION,
                f"任务当前处于 {cur}，不可直接跳至 done，须先切回 working",
                details=details,
            )
        return nxt

    if nxt == "waiting":
        if not normalize_state_note(state_note) and not _has_nonempty_deps(depends_on):
            raise KernelError(
                ERROR_INVALID_ARGS,
                "切入 waiting 状态须提供非空 state_note（等待原因）或非空 depends_on（前置依赖）",
                details=details,
            )
        return nxt

    if nxt in ALLOWED_TASK_TRANSITIONS.get(cur, frozenset()):
        return nxt

    raise KernelError(
        ERROR_INVALID_STATE_TRANSITION,
        f"非法任务状态迁移：{cur} -> {nxt}",
        details=details,
    )


def derive_legacy_mirrors(state: str, archived_at_ms: int | None = None) -> dict[str, Any]:
    """Derive read-only legacy mirror columns (`status`, `queued`, `lifecycle_state`) from 6-state `state`."""
    st = normalize_task_state(state)
    if st == "done":
        return {
            "status": "done",
            "queued": 0,
            "lifecycle_state": "archived" if archived_at_ms is not None else "delivered",
        }
    if st == "canceled":
        return {
            "status": "cancelled",
            "queued": 0,
            "lifecycle_state": "cancelled",
        }
    return {
        "status": "active",
        "queued": 1 if st == "planned" else 0,
        "lifecycle_state": _STATE_TO_LEGACY_LIFECYCLE[st],
    }


def resolve_row_state(row: sqlite3.Row) -> str:
    """Resolve authoritative 6-state from a `tasks` row, reconciling legacy v1-v10 direct SQL writers."""
    keys = row.keys()
    raw_state = str(row["state"] or "").strip() if "state" in keys else ""
    raw_status = str(row["status"] or "active").strip().lower() if "status" in keys else "active"
    raw_queued = bool(row["queued"]) if "queued" in keys else False
    if raw_state:
        st = normalize_task_state(raw_state)
    else:
        raw_life = str(row["lifecycle_state"] or "").strip() if "lifecycle_state" in keys else ""
        st = normalize_task_state(lifecycle_state=raw_life or None, status=raw_status, queued=raw_queued)
    if raw_status == "done" and st != "done":
        return "done"
    if raw_status in ("cancelled", "canceled") and st != "canceled":
        return "canceled"
    if raw_status == "active" and st in TERMINAL_TASK_STATES:
        return "planned" if raw_queued else "working"
    if raw_status == "active" and raw_queued and st == "working":
        return "planned"
    return st
