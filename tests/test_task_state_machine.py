"""Comprehensive tests for the 6-state task state machine, optimistic locking, and run transitions."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import (  # noqa: E402
    ACTIVE_TASK_STATES,
    ERROR_INVALID_STATE_TRANSITION,
    ERROR_STATE_CONFLICT,
    KernelError,
    TASK_STATES,
    TERMINAL_TASK_STATES,
    archive_done_tasks,
    archive_task,
    complete_task,
    create_task,
    derive_legacy_mirrors,
    finish_run,
    get_run,
    get_task,
    list_tasks,
    normalize_task_state,
    open_db,
    start_run,
    update_task,
    upsert_instance,
    validate_task_transition,
)
from core.errors import ERROR_INVALID_ARGS  # noqa: E402


class TestTaskStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-6state-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)
        upsert_instance(self.conn, self.home, "alpha", scope="core kernel")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_state_constants_normalization_and_legacy_mirrors(self) -> None:
        self.assertEqual(TASK_STATES, ("planned", "working", "waiting", "needs_you", "done", "canceled"))
        self.assertEqual(ACTIVE_TASK_STATES, frozenset({"planned", "working", "waiting", "needs_you"}))
        self.assertEqual(TERMINAL_TASK_STATES, frozenset({"done", "canceled"}))

        # British -> American spelling normalization
        self.assertEqual(normalize_task_state("cancelled"), "canceled")
        self.assertEqual(normalize_task_state("CANCELLED"), "canceled")

        # Legacy 10-state mapping
        legacy_map = {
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
        }
        for old_life, expected_state in legacy_map.items():
            self.assertEqual(normalize_task_state(lifecycle_state=old_life), expected_state)
            self.assertEqual(normalize_task_state(old_life), expected_state)

        # Legacy status/queued mapping
        self.assertEqual(normalize_task_state(status="active", queued=True), "planned")
        self.assertEqual(normalize_task_state(status="active", queued=False), "working")
        self.assertEqual(normalize_task_state(status="done"), "done")
        self.assertEqual(normalize_task_state(status="cancelled"), "canceled")

        with self.assertRaises(KernelError) as bad_ctx:
            normalize_task_state("unknown_bogus")
        self.assertEqual(bad_ctx.exception.error_code, ERROR_INVALID_ARGS)

        # Legacy mirror derivation
        self.assertEqual(derive_legacy_mirrors("planned"), {"status": "active", "queued": 1, "lifecycle_state": "queued"})
        self.assertEqual(derive_legacy_mirrors("working"), {"status": "active", "queued": 0, "lifecycle_state": "running"})
        self.assertEqual(derive_legacy_mirrors("waiting"), {"status": "active", "queued": 0, "lifecycle_state": "waiting_external"})
        self.assertEqual(derive_legacy_mirrors("needs_you"), {"status": "active", "queued": 0, "lifecycle_state": "waiting_decision"})
        self.assertEqual(derive_legacy_mirrors("done", None), {"status": "done", "queued": 0, "lifecycle_state": "delivered"})
        self.assertEqual(derive_legacy_mirrors("done", 123456), {"status": "done", "queued": 0, "lifecycle_state": "archived"})
        self.assertEqual(derive_legacy_mirrors("canceled"), {"status": "cancelled", "queued": 0, "lifecycle_state": "cancelled"})

    def test_exhaustive_6x6_transition_matrix(self) -> None:
        # Exhaustive classification for every (src, dst) pair in TASK_STATES x TASK_STATES.
        expected_matrix: dict[tuple[str, str], str] = {
            # From planned
            ("planned", "planned"): "allow",
            ("planned", "working"): "allow",
            ("planned", "waiting"): "waiting_guard",
            ("planned", "needs_you"): "system_only",
            ("planned", "done"): "forbid",
            ("planned", "canceled"): "allow",
            # From working
            ("working", "planned"): "allow",
            ("working", "working"): "allow",
            ("working", "waiting"): "waiting_guard",
            ("working", "needs_you"): "system_only",
            ("working", "done"): "allow",
            ("working", "canceled"): "allow",
            # From waiting
            ("waiting", "planned"): "allow",
            ("waiting", "working"): "allow",
            ("waiting", "waiting"): "allow",
            ("waiting", "needs_you"): "system_only",
            ("waiting", "done"): "forbid",
            ("waiting", "canceled"): "allow",
            # From needs_you
            ("needs_you", "planned"): "forbid",
            ("needs_you", "working"): "system_only",
            ("needs_you", "waiting"): "forbid",
            ("needs_you", "needs_you"): "allow",
            ("needs_you", "done"): "hard_forbid",
            ("needs_you", "canceled"): "allow",
            # From done
            ("done", "planned"): "forbid",
            ("done", "working"): "reopen_only",
            ("done", "waiting"): "forbid",
            ("done", "needs_you"): "forbid",
            ("done", "done"): "allow",
            ("done", "canceled"): "forbid",
            # From canceled (strict terminal)
            ("canceled", "planned"): "forbid",
            ("canceled", "working"): "forbid",
            ("canceled", "waiting"): "forbid",
            ("canceled", "needs_you"): "forbid",
            ("canceled", "done"): "forbid",
            ("canceled", "canceled"): "allow",
        }
        self.assertEqual(len(expected_matrix), 36)

        for (src, dst), rule in expected_matrix.items():
            if rule == "allow":
                self.assertEqual(validate_task_transition(src, dst), dst, f"{src}->{dst}")
            elif rule == "waiting_guard":
                # Missing both state_note and depends_on -> INVALID_ARGS
                with self.assertRaises(KernelError) as ctx:
                    validate_task_transition(src, dst)
                self.assertEqual(ctx.exception.error_code, ERROR_INVALID_ARGS, f"{src}->{dst}")
                # With state_note -> ok
                self.assertEqual(validate_task_transition(src, dst, state_note="等待 CI"), dst)
                # With depends_on -> ok
                self.assertEqual(validate_task_transition(src, dst, depends_on=["T1"]), dst)
            elif rule == "system_only":
                with self.assertRaises(KernelError) as ctx:
                    validate_task_transition(src, dst, allow_system_transition=False)
                self.assertEqual(ctx.exception.error_code, ERROR_INVALID_STATE_TRANSITION, f"{src}->{dst}")
                self.assertEqual(validate_task_transition(src, dst, allow_system_transition=True), dst)
            elif rule == "reopen_only":
                with self.assertRaises(KernelError) as ctx:
                    validate_task_transition(src, dst, reopen=False)
                self.assertEqual(ctx.exception.error_code, ERROR_INVALID_STATE_TRANSITION, f"{src}->{dst}")
                self.assertEqual(validate_task_transition(src, dst, reopen=True), dst)
            elif rule == "hard_forbid":
                for flag in (False, True):
                    with self.assertRaises(KernelError) as ctx:
                        validate_task_transition(src, dst, allow_system_transition=flag, reopen=flag)
                    self.assertEqual(ctx.exception.error_code, ERROR_INVALID_STATE_TRANSITION, f"{src}->{dst}")
            elif rule == "forbid":
                with self.assertRaises(KernelError) as ctx:
                    validate_task_transition(src, dst, state_note="reason", depends_on=["T1"], allow_system_transition=True, reopen=True)
                self.assertEqual(ctx.exception.error_code, ERROR_INVALID_STATE_TRANSITION, f"{src}->{dst}")

    def test_optimistic_lock_expected_version_and_conflict_details(self) -> None:
        t = create_task(self.conn, self.home, "alpha", "乐观锁验证", code="T1", state="planned")
        self.assertEqual(t["version"], 1)
        self.assertEqual(t["state"], "planned")
        self.assertTrue(t["queued"])

        # Matching expected_version=1 succeeds and increments to version=2.
        t2 = update_task(self.conn, self.home, t["id"], state="working", expected_version=1)
        assert t2 is not None
        self.assertEqual(t2["version"], 2)
        self.assertEqual(t2["state"], "working")
        self.assertFalse(t2["queued"])

        # Stale expected_version=1 fails with STATE_CONFLICT and exposes currentVersion/currentState.
        with self.assertRaises(KernelError) as ctx:
            update_task(self.conn, self.home, t["id"], title="旧快照盲写", expected_version=1)
        self.assertEqual(ctx.exception.error_code, ERROR_STATE_CONFLICT)
        self.assertEqual(ctx.exception.details["currentVersion"], 2)
        self.assertEqual(ctx.exception.details["currentState"], "working")
        self.assertEqual(ctx.exception.details["expectedVersion"], 1)

        # Stale expected_version on complete_task also raises STATE_CONFLICT.
        with self.assertRaises(KernelError) as c_ctx:
            complete_task(self.conn, self.home, t["id"], status="done", expected_version=1)
        self.assertEqual(c_ctx.exception.error_code, ERROR_STATE_CONFLICT)
        self.assertEqual(c_ctx.exception.details["currentVersion"], 2)

        # Matching expected_version=2 completes and increments to version=3.
        done = complete_task(self.conn, self.home, t["id"], status="done", expected_version=2)
        assert done is not None
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["version"], 3)

        # Stale expected_version on archive_task raises STATE_CONFLICT; matching succeeds to version=4.
        with self.assertRaises(KernelError) as a_ctx:
            archive_task(self.conn, self.home, t["id"], expected_version=2)
        self.assertEqual(a_ctx.exception.error_code, ERROR_STATE_CONFLICT)
        archived = archive_task(self.conn, self.home, t["id"], expected_version=3)
        assert archived is not None
        self.assertEqual(archived["state"], "done")
        self.assertIsNotNone(archived["archived_at_ms"])
        self.assertEqual(archived["version"], 4)
        self.assertEqual(archived["lifecycle_state"], "archived")

    def test_store_guards_waiting_needs_you_reopen_archive_and_canceled(self) -> None:
        t = create_task(self.conn, self.home, "alpha", "全链路门禁测试", code="T2", state="planned")

        # planned cannot jump directly to done.
        with self.assertRaises(KernelError) as ctx:
            complete_task(self.conn, self.home, t["id"], status="done")
        self.assertEqual(ctx.exception.error_code, ERROR_INVALID_STATE_TRANSITION)

        # Entering waiting without state_note or depends_on fails.
        with self.assertRaises(KernelError) as w_ctx:
            update_task(self.conn, self.home, t["id"], state="waiting")
        self.assertEqual(w_ctx.exception.error_code, ERROR_INVALID_ARGS)

        # Entering waiting with state_note succeeds; waiting still cannot jump directly to done.
        tw = update_task(self.conn, self.home, t["id"], state="waiting", state_note="等待测试环境释放")
        assert tw is not None
        self.assertEqual(tw["state"], "waiting")
        self.assertEqual(tw["state_note"], "等待测试环境释放")
        self.assertEqual(tw["lifecycle_state"], "waiting_external")
        with self.assertRaises(KernelError) as wd_ctx:
            complete_task(self.conn, self.home, t["id"], status="done")
        self.assertEqual(wd_ctx.exception.error_code, ERROR_INVALID_STATE_TRANSITION)

        # Manual needs_you is forbidden; system transition succeeds.
        with self.assertRaises(KernelError) as ny_ctx:
            update_task(self.conn, self.home, t["id"], state="needs_you")
        self.assertEqual(ny_ctx.exception.error_code, ERROR_INVALID_STATE_TRANSITION)
        tny = update_task(self.conn, self.home, t["id"], state="needs_you", allow_system_transition=True)
        assert tny is not None
        self.assertEqual(tny["state"], "needs_you")
        self.assertEqual(tny["lifecycle_state"], "waiting_decision")

        # From needs_you: cannot manually leave to working/planned/waiting, and hard-blocked from done.
        for bad_target in ("working", "planned", "waiting"):
            with self.assertRaises(KernelError) as ny_bad:
                update_task(self.conn, self.home, t["id"], state=bad_target, state_note="x")
            self.assertEqual(ny_bad.exception.error_code, ERROR_INVALID_STATE_TRANSITION)
        with self.assertRaises(KernelError) as ny_done:
            complete_task(self.conn, self.home, t["id"], status="done")
        self.assertEqual(ny_done.exception.error_code, ERROR_INVALID_STATE_TRANSITION)

        # System resolves decision -> moves needs_you back to working -> then complete_task(done) succeeds.
        twk = update_task(self.conn, self.home, t["id"], state="working", allow_system_transition=True)
        assert twk is not None
        self.assertEqual(twk["state"], "working")

        # Generic update_task(..., state="done") is blocked.
        with self.assertRaises(KernelError) as u_done:
            update_task(self.conn, self.home, t["id"], state="done")
        self.assertEqual(u_done.exception.error_code, ERROR_INVALID_STATE_TRANSITION)

        td = complete_task(self.conn, self.home, t["id"], status="done")
        assert td is not None
        self.assertEqual(td["state"], "done")
        self.assertEqual(td["status"], "done")
        self.assertIsNone(td["archived_at_ms"])

        # Archive batch helper keeps state='done' and stamps archived_at_ms.
        archived_list = archive_done_tasks(self.conn, self.home, "alpha")
        self.assertEqual([item["id"] for item in archived_list], [t["id"]])
        self.assertEqual(archived_list[0]["state"], "done")
        self.assertIsNotNone(archived_list[0]["archived_at_ms"])
        self.assertEqual(list_tasks(self.conn, "alpha", include_archived=False), [])

        # Done -> working requires explicit reopen=True and clears archived_at_ms / completed_at_ms.
        with self.assertRaises(KernelError) as ro_bad:
            update_task(self.conn, self.home, t["id"], state="working")
        self.assertEqual(ro_bad.exception.error_code, ERROR_INVALID_STATE_TRANSITION)
        reopened = update_task(self.conn, self.home, t["id"], state="working", reopen=True)
        assert reopened is not None
        self.assertEqual(reopened["state"], "working")
        self.assertIsNone(reopened["archived_at_ms"])
        self.assertIsNone(reopened["completed_at_ms"])

        # Cancel accepts British spelling 'cancelled' -> normalized to 'canceled' and strictly terminal.
        tc = complete_task(self.conn, self.home, t["id"], status="cancelled", state_note="需求作废")
        assert tc is not None
        self.assertEqual(tc["state"], "canceled")
        self.assertEqual(tc["state_note"], "需求作废")
        self.assertEqual(tc["status"], "cancelled")
        self.assertEqual(tc["lifecycle_state"], "cancelled")
        with self.assertRaises(KernelError) as term_ctx:
            update_task(self.conn, self.home, t["id"], state="working", reopen=True, allow_system_transition=True)
        self.assertEqual(term_ctx.exception.error_code, ERROR_INVALID_STATE_TRANSITION)

    def test_start_run_promotes_planned_and_finish_run_keeps_working(self) -> None:
        t = create_task(self.conn, self.home, "alpha", "执行流转测试", code="T3", state="planned")
        self.assertEqual(t["state"], "planned")
        self.assertEqual(t["version"], 1)
        self.assertTrue(t["queued"])

        # start_run promotes planned -> working and increments version.
        r1 = start_run(self.conn, self.home, t["id"], session_id="s-1")
        t_after_start = get_task(self.conn, t["id"])
        assert t_after_start is not None
        self.assertEqual(t_after_start["state"], "working")
        self.assertEqual(t_after_start["version"], 2)
        self.assertFalse(t_after_start["queued"])
        self.assertEqual(t_after_start["lifecycle_state"], "running")

        # finish_run(succeeded) keeps task in working (never awaiting_review).
        finish_run(self.conn, self.home, r1["run_id"], status="succeeded")
        t_after_ok = get_task(self.conn, t["id"])
        assert t_after_ok is not None
        self.assertEqual(t_after_ok["state"], "working")
        self.assertEqual(t_after_ok["lifecycle_state"], "running")
        self.assertEqual(t_after_ok["version"], 3)
        self.assertEqual(get_run(self.conn, r1["run_id"])["status"], "succeeded")

        # finish_run(failed) keeps task in working (never failed); failure facts live on task_runs.
        r2 = start_run(self.conn, self.home, t["id"], session_id="s-2")
        finish_run(self.conn, self.home, r2["run_id"], status="failed", error="unit test failed")
        t_after_fail = get_task(self.conn, t["id"])
        assert t_after_fail is not None
        self.assertEqual(t_after_fail["state"], "working")
        self.assertEqual(t_after_fail["lifecycle_state"], "running")
        run2 = get_run(self.conn, r2["run_id"])
        assert run2 is not None
        self.assertEqual(run2["status"], "failed")
        self.assertEqual(run2["consecutive_errors"], 1)
        self.assertEqual(run2["last_error"], "unit test failed")

    def test_list_tasks_state_filter(self) -> None:
        t1 = create_task(self.conn, self.home, "alpha", "待办", code="L1", state="planned")
        t2 = create_task(self.conn, self.home, "alpha", "进行中", code="L2", state="working")
        t3 = create_task(self.conn, self.home, "alpha", "等待中", code="L3", state="waiting", state_note="等CI")
        t4 = create_task(self.conn, self.home, "alpha", "取消项", code="L4", state="working")
        complete_task(self.conn, self.home, t4["id"], status="canceled")

        self.assertEqual([x["id"] for x in list_tasks(self.conn, "alpha", state="planned")], [t1["id"]])
        self.assertEqual([x["id"] for x in list_tasks(self.conn, "alpha", state="cancelled")], [t4["id"]])
        self.assertEqual(
            {x["id"] for x in list_tasks(self.conn, "alpha", state=["working", "waiting"])},
            {t2["id"], t3["id"]},
        )

    def test_reconciles_legacy_direct_sql_writes_to_status_and_queued(self) -> None:
        # Simulate pre-M3 sync or legacy v1-v10 direct SQL INSERT/UPDATE that touches status/queued without state.
        self.conn.execute(
            "INSERT INTO tasks(id, lead_name, code, title, status, queued, created_at_ms, updated_at_ms) "
            "VALUES ('t-leg-cancel', 'alpha', 'LC1', '旧写入取消单', 'cancelled', 0, 1000, 1000)"
        )
        t_cancel = get_task(self.conn, "t-leg-cancel")
        assert t_cancel is not None
        self.assertEqual(t_cancel["state"], "canceled")
        self.assertEqual(t_cancel["status"], "cancelled")

        t_act = create_task(self.conn, self.home, "alpha", "旧更新完成单", code="LC2", state="working")
        self.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (t_act["id"],))
        t_done = get_task(self.conn, t_act["id"])
        assert t_done is not None
        self.assertEqual(t_done["state"], "done")
        self.assertEqual(t_done["status"], "done")


if __name__ == "__main__":
    unittest.main()
