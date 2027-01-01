"""Industrial hard-kernel tests for W2 (Schema v4, 10-state tasks, runs, leases, evidences, two-state decisions)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core import (  # noqa: E402
    ERROR_DECISION_CONFLICT,
    ERROR_EVIDENCE_MISSING,
    ERROR_INVALID_STATE_TRANSITION,
    ERROR_LEASE_EXPIRED,
    KernelError,
    MIN_READER_SCHEMA_VERSION,
    SCHEMA_VERSION,
    SchemaVersionError,
    ack_delivery,
    acquire_lease,
    archive_task,
    build_task_receipt,
    claim_deliveries,
    complete_task,
    compute_workspace_revision,
    create_decision,
    create_task,
    evaluate_task_verification,
    finish_delivery,
    finish_run,
    get_decision,
    get_task,
    heartbeat_run,
    list_deliveries,
    list_leases,
    list_outbox_events,
    list_runs,
    list_tasks,
    open_db,
    release_lease,
    renew_lease,
    retry_expired_deliveries,
    start_run,
    submit_decision_delivery,
    tx,
    undo_decision_delivery,
    update_task,
    upsert_instance,
    verify_lease,
)
from core.schema import CORE_DDL_STATEMENTS, INSTANCE_RULES_DDL_STATEMENTS, PLUGIN_DDL_STATEMENTS  # noqa: E402
from runtime import evaluate_instance_health  # noqa: E402

CLI_PATH = REPO_ROOT / "runtime" / "cli.py"


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CLI_PATH), "--home", str(home), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Dev Lead Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Dev Lead Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), env=env, check=True)
    (repo_dir / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo_dir), env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), env=env, check=True)


class HardKernelTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_1_schema_v4_idempotent_migration_hot_backup_and_bidirectional_compat(self) -> None:
        # Build a realistic legacy Schema v3 DB first.
        db_path = self.home / core.DB_FILENAME
        raw = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            for stmt in CORE_DDL_STATEMENTS + PLUGIN_DDL_STATEMENTS + INSTANCE_RULES_DDL_STATEMENTS:
                raw.execute(stmt)
            raw.execute("DROP TABLE tasks")
            raw.execute(
                """
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY,
                    lead_name TEXT NOT NULL,
                    code TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    queued INTEGER NOT NULL DEFAULT 0,
                    agent_id TEXT NOT NULL DEFAULT '',
                    model_tier TEXT NOT NULL DEFAULT '',
                    summary_path TEXT NOT NULL DEFAULT '',
                    depends_on_json TEXT NOT NULL DEFAULT '[]',
                    sublines_json TEXT NOT NULL DEFAULT '[]',
                    ext_ref TEXT,
                    raw_text TEXT NOT NULL DEFAULT '',
                    started_at_ms INTEGER,
                    created_at_ms INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL,
                    completed_at_ms INTEGER
                )
                """
            )
            raw.execute("PRAGMA user_version=3")
            ts = 1_766_700_000_000
            raw.execute(
                "INSERT INTO instances(name, role, scope, created_at_ms, updated_at_ms) VALUES ('work', 'lead', 'core', ?, ?)",
                (ts, ts),
            )
            raw.execute(
                "INSERT INTO tasks(id, lead_name, code, title, status, queued, created_at_ms, updated_at_ms) "
                "VALUES ('t-run', 'work', 'T1', 'Active task', 'active', 0, ?, ?)",
                (ts, ts),
            )
            raw.execute(
                "INSERT INTO tasks(id, lead_name, code, title, status, queued, created_at_ms, updated_at_ms) "
                "VALUES ('t-q', 'work', 'T2', 'Queued task', 'active', 1, ?, ?)",
                (ts, ts),
            )
            raw.execute(
                "INSERT INTO tasks(id, lead_name, code, title, status, queued, created_at_ms, updated_at_ms, completed_at_ms) "
                "VALUES ('t-done', 'work', 'T3', 'Done task', 'done', 0, ?, ?, ?)",
                (ts, ts, ts),
            )
            raw.execute(
                "INSERT INTO decisions(id, lead_name, decision_id, title, status, since_ms, created_at_ms, updated_at_ms) "
                "VALUES ('dec-1', 'work', 'P1', 'Ship v2?', 'pending', ?, ?, ?)",
                (ts, ts, ts),
            )
        finally:
            raw.close()

        # Upgrade v3 -> v12 automatically with 0600 hot backup.
        conn = open_db(self.home)
        try:
            self.assertGreaterEqual(SCHEMA_VERSION, 12)
            self.assertEqual(MIN_READER_SCHEMA_VERSION, SCHEMA_VERSION)
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            for expected in ("task_runs", "evidences", "leases", "decision_deliveries", "outbox_events"):
                self.assertIn(expected, tables)

            self.assertEqual(get_task(conn, "t-run")["state"], "working")
            self.assertEqual(get_task(conn, "t-q")["state"], "planned")
            self.assertEqual(get_task(conn, "t-done")["state"], "done")
            self.assertEqual(get_task(conn, "t-run")["task_type"], "general")
            self.assertEqual(get_task(conn, "t-run")["verification_level"], "UNVERIFIED")
            self.assertEqual(get_decision(conn, "dec-1")["version"], 1)
        finally:
            conn.close()

        bak = self.home / f"{core.DB_FILENAME}.bak-v3"
        self.assertTrue(bak.is_file())
        if os.name != "nt":
            self.assertEqual(bak.stat().st_mode & 0o777, 0o600)

        # Idempotent re-migration when user_version is rolled back to 3.
        raw2 = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            raw2.execute("PRAGMA user_version=3")
        finally:
            raw2.close()
        conn2 = open_db(self.home)
        try:
            self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
        finally:
            conn2.close()

        # Zero backward-compat reader guard: outdated kernel v1 reader is fail-closed rejected.
        with self.assertRaises(SchemaVersionError):
            open_db(self.home, kernel_schema_version=1)

    def test_2_ten_concurrent_threads_writes_and_deliveries_zero_loss(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "stress", scope="concurrency")
        finally:
            conn.close()

        errors: list[Exception] = []
        created_task_ids: list[str] = []
        created_delivery_ids: list[str] = []
        lock = threading.Lock()
        n_threads = 10
        ops_per_thread = 12

        def worker(tid: int) -> None:
            wconn = open_db(self.home, busy_timeout_ms=10_000)
            try:
                for i in range(ops_per_thread):
                    task = create_task(
                        wconn, self.home, "stress", f"Concurrent task {tid}-{i}",
                        code=f"W{tid}-{i}", task_type="general",
                    )
                    run = start_run(wconn, self.home, task["id"], session_id=f"sess-{tid}")
                    heartbeat_run(wconn, self.home, run["run_id"], activity=True, progress=True)
                    dec = create_decision(wconn, self.home, "stress", f"Decision {tid}-{i}", body="Concurrent stress test decision background", allow_freeform=True)
                    sub = submit_decision_delivery(
                        wconn, self.home, dec["id"], option_id="Approve",
                        request_id=f"req-{tid}-{i}", enqueue_inbox_compat=False,
                    )
                    with lock:
                        created_task_ids.append(task["id"])
                        created_delivery_ids.append(sub["delivery"]["delivery_id"])
            except Exception as exc:
                with lock:
                    errors.append(exc)
            finally:
                wconn.close()

        threads = [threading.Thread(target=worker, args=(idx,)) for idx in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [], f"Unexpected concurrency errors: {errors!r}")
        expected_total = n_threads * ops_per_thread
        self.assertEqual(len(created_task_ids), expected_total)
        self.assertEqual(len(created_delivery_ids), expected_total)

        vconn = open_db(self.home)
        try:
            self.assertEqual(len(list_tasks(vconn, "stress")), expected_total)
            self.assertEqual(len(list_runs(vconn, lead_name="stress", limit=500)), expected_total)
            self.assertEqual(len(list_deliveries(vconn, lead_name="stress", limit=500)), expected_total)
            self.assertGreaterEqual(len(list_outbox_events(vconn, limit=1000)), expected_total * 2)
            # Post-commit rollback guard: aborted transaction must NOT touch `.rev`.
            rev_before = (self.home / ".rev").read_text(encoding="utf-8").strip()
            with self.assertRaises(RuntimeError):
                with tx(vconn):
                    create_task(vconn, self.home, "stress", "Rolled back task", task_id="t-abort")
                    raise RuntimeError("boom")
            self.assertIsNone(get_task(vconn, "t-abort"))
            self.assertEqual((self.home / ".rev").read_text(encoding="utf-8").strip(), rev_before)
        finally:
            vconn.close()

    def test_3_evidence_gate_cli_run_revision_invalidation_and_receipt(self) -> None:
        repo_dir = Path(self._tmp.name) / "repo"
        _init_git_repo(repo_dir)
        rev1 = compute_workspace_revision(repo_dir)
        self.assertTrue(len(rev1) >= 40)
        self.assertEqual(compute_workspace_revision(self.home), "")

        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "app", scope="product")
        finally:
            conn.close()

        # 1. Create code, ui, and docs tasks via CLI (`--type`).
        c_res = json.loads(_run_cli(self.home, "task", "create", "--lead", "app", "--code", "T-CODE", "--title", "Fix parser", "--type", "code").stdout)
        u_res = json.loads(_run_cli(self.home, "task", "create", "--lead", "app", "--code", "T-UI", "--title", "Polish button", "--type", "ui").stdout)
        d_res = json.loads(_run_cli(self.home, "task", "create", "--lead", "app", "--code", "T-DOCS", "--title", "Update FAQ", "--type", "docs").stdout)
        code_id, ui_id, docs_id = c_res["task"]["id"], u_res["task"]["id"], d_res["task"]["id"]

        # 2. Missing evidence blocks `code` and `ui` completion with `EVIDENCE_MISSING`.
        bad_code = _run_cli(self.home, "task", "complete", "--task-id", code_id, "--cwd", str(repo_dir))
        self.assertEqual(bad_code.returncode, 1)
        self.assertEqual(json.loads(bad_code.stderr)["errorCode"], ERROR_EVIDENCE_MISSING)

        bad_ui = _run_cli(self.home, "task", "complete", "--task-id", ui_id, "--cwd", str(repo_dir))
        self.assertEqual(bad_ui.returncode, 1)
        self.assertEqual(json.loads(bad_ui.stderr)["errorCode"], ERROR_EVIDENCE_MISSING)

        # Docs task is allowed without test/runtime evidence.
        ok_docs = _run_cli(self.home, "task", "complete", "--task-id", docs_id)
        self.assertEqual(ok_docs.returncode, 0, ok_docs.stderr)
        self.assertEqual(json.loads(ok_docs.stdout)["task"]["state"], "done")

        # 3. Deterministic `core/cli.py run` stores SHA-256 log (0600) + DB evidence + compact JSON.
        run_proc = _run_cli(
            self.home, "run", "--lead", "app", "--task-id", code_id, "--kind", "test", "--cwd", str(repo_dir),
            "--", sys.executable, "-c", "for i in range(20): print(f'line-{i}')",
        )
        self.assertEqual(run_proc.returncode, 0, run_proc.stderr)
        run_out = json.loads(run_proc.stdout)
        self.assertTrue(run_out["ok"])
        self.assertEqual(run_out["exit_code"], 0)
        self.assertEqual(run_out["result"], "pass")
        self.assertEqual(run_out["revision"], rev1)
        self.assertLessEqual(len(run_out["summary_lines"]), 10)
        log_file = Path(run_out["log_path"])
        self.assertTrue(log_file.is_file())
        if os.name != "nt":
            self.assertEqual(log_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(hashlib.sha256(log_file.read_bytes()).hexdigest(), run_out["sha256"])

        # 4. Modifying a file changes workspace revision -> old evidence automatically becomes stale!
        (repo_dir / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
        rev2 = compute_workspace_revision(repo_dir)
        self.assertNotEqual(rev1, rev2)

        conn = open_db(self.home)
        try:
            ev_check = evaluate_task_verification(conn, code_id, current_revision=rev2)
            self.assertEqual(ev_check["level"], "UNVERIFIED")
            self.assertEqual(len(ev_check["stale_evidences"]), 1)
            self.assertTrue(ev_check["stale_evidences"][0]["stale"])
        finally:
            conn.close()

        stale_complete = _run_cli(self.home, "task", "complete", "--task-id", code_id, "--cwd", str(repo_dir))
        self.assertEqual(stale_complete.returncode, 1)
        stale_err = json.loads(stale_complete.stderr)
        self.assertEqual(stale_err["errorCode"], ERROR_EVIDENCE_MISSING)
        self.assertEqual(len(stale_err["details"]["staleEvidences"]), 1)

        # 5. Re-run test on rev2 -> completion succeeds and `task receipt` reports full credentials.
        run2 = _run_cli(
            self.home, "run", "--lead", "app", "--task-id", code_id, "--kind", "test", "--cwd", str(repo_dir),
            "--", sys.executable, "-c", "print('rev2 tests passed')",
        )
        self.assertEqual(run2.returncode, 0, run2.stderr)
        self.assertEqual(json.loads(run2.stdout)["revision"], rev2)

        done_code = _run_cli(self.home, "task", "deliver", "--task-id", code_id, "--cwd", str(repo_dir))
        self.assertEqual(done_code.returncode, 0, done_code.stderr)
        done_task = json.loads(done_code.stdout)["task"]
        self.assertEqual(done_task["state"], "done")
        self.assertEqual(done_task["verification_level"], "ACCEPTED")

        receipt_proc = _run_cli(self.home, "task", "receipt", "--task-id", code_id, "--cwd", str(repo_dir))
        self.assertEqual(receipt_proc.returncode, 0, receipt_proc.stderr)
        receipt = json.loads(receipt_proc.stdout)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["verificationLevel"], "ACCEPTED")
        self.assertTrue(receipt["gateSatisfied"])
        self.assertEqual(len(receipt["evidences"]), 1)
        self.assertEqual(len(receipt["staleEvidences"]), 1)

        # Archive delivered task works; archiving non-delivered fails with INVALID_STATE_TRANSITION.
        arch_ok = _run_cli(self.home, "task", "archive", "--task-id", code_id)
        self.assertEqual(arch_ok.returncode, 0, arch_ok.stderr)
        arch_task = json.loads(arch_ok.stdout)["task"]
        self.assertEqual(arch_task["state"], "done")
        self.assertIsNotNone(arch_task["archived_at_ms"])
        arch_bad = _run_cli(self.home, "task", "archive", "--task-id", ui_id)
        self.assertEqual(arch_bad.returncode, 1)
        self.assertEqual(json.loads(arch_bad.stderr)["errorCode"], ERROR_INVALID_STATE_TRANSITION)

        # 6. UI task requires `runtime` evidence (test evidence alone is NOT enough).
        _run_cli(
            self.home, "run", "--lead", "app", "--task-id", ui_id, "--kind", "test", "--cwd", str(repo_dir),
            "--", sys.executable, "-c", "print('unit only')",
        )
        ui_still_blocked = _run_cli(self.home, "task", "complete", "--task-id", ui_id, "--cwd", str(repo_dir))
        self.assertEqual(ui_still_blocked.returncode, 1)
        self.assertEqual(json.loads(ui_still_blocked.stderr)["errorCode"], ERROR_EVIDENCE_MISSING)

        _run_cli(
            self.home, "run", "--lead", "app", "--task-id", ui_id, "--kind", "runtime", "--cwd", str(repo_dir),
            "--", sys.executable, "-c", "print('runtime recording ok')",
        )
        ui_ok = _run_cli(self.home, "task", "complete", "--task-id", ui_id, "--cwd", str(repo_dir))
        self.assertEqual(ui_ok.returncode, 0, ui_ok.stderr)

        # 7. `--force` bypasses missing evidence and records `completion_gate_bypassed` audit event.
        f_res = json.loads(_run_cli(self.home, "task", "create", "--lead", "app", "--code", "T-FORCE", "--title", "Force task", "--type", "code").stdout)
        f_done = _run_cli(self.home, "task", "complete", "--task-id", f_res["task"]["id"], "--force")
        self.assertEqual(f_done.returncode, 0, f_done.stderr)
        conn = open_db(self.home)
        try:
            evs = [e for e in core.list_events(conn, "app", limit=50) if e["type"] == "completion_gate_bypassed"]
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0]["taskId"], f_res["task"]["id"])
        finally:
            conn.close()

    def test_4_lease_epoch_preemption_and_stale_epoch_rejection(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "ops", scope="leases")
            task = create_task(conn, self.home, "ops", "Exclusive work", code="T-LEASE")
            t0 = core.utils.now_ms()

            l1 = acquire_lease(
                conn, self.home, "task", task["id"],
                owner_host="mac-1", owner_session="sess-A", owner_lead="ops", ttl_ms=30_000, now_ms_val=t0,
            )
            self.assertEqual(l1["epoch"], 1)

            # Competing session without force is rejected with LEASE_EXPIRED.
            with self.assertRaises(KernelError) as ctx:
                acquire_lease(
                    conn, self.home, "task", task["id"],
                    owner_host="linux-2", owner_session="sess-B", owner_lead="ops", ttl_ms=30_000, now_ms_val=t0 + 1000,
                )
            self.assertEqual(ctx.exception.error_code, ERROR_LEASE_EXPIRED)

            # Forced takeover increments epoch monotonically (1 -> 2).
            l2 = acquire_lease(
                conn, self.home, "task", task["id"],
                owner_host="linux-2", owner_session="sess-B", owner_lead="ops", ttl_ms=30_000, force=True, now_ms_val=t0 + 2000,
            )
            self.assertEqual(l2["epoch"], 2)

            # Stale epoch=1 is rejected across verify, renew, release, and guarded task writes.
            with self.assertRaises(KernelError) as v_ctx:
                verify_lease(conn, "task", task["id"], epoch=1, now_ms_val=t0 + 3000)
            self.assertEqual(v_ctx.exception.error_code, ERROR_LEASE_EXPIRED)

            with self.assertRaises(KernelError) as r_ctx:
                renew_lease(conn, self.home, "task", task["id"], epoch=1, owner_session="sess-A", now_ms_val=t0 + 3000)
            self.assertEqual(r_ctx.exception.error_code, ERROR_LEASE_EXPIRED)

            with self.assertRaises(KernelError) as u_ctx:
                update_task(conn, self.home, task["id"], title="Stale write", lease_epoch=1)
            self.assertEqual(u_ctx.exception.error_code, ERROR_LEASE_EXPIRED)

            with self.assertRaises(KernelError) as c_ctx:
                complete_task(conn, self.home, task["id"], lease_epoch=1)
            self.assertEqual(c_ctx.exception.error_code, ERROR_LEASE_EXPIRED)

            # Current epoch=2 succeeds and preserves monotonic epoch across release -> re-acquire (2 -> 3).
            renewed = renew_lease(conn, self.home, "task", task["id"], epoch=2, owner_session="sess-B", ttl_ms=60_000, now_ms_val=t0 + 4000)
            self.assertEqual(renewed["epoch"], 2)
            updated = update_task(conn, self.home, task["id"], title="Valid epoch 2 write", lease_epoch=2)
            self.assertEqual(updated["title"], "Valid epoch 2 write")
            self.assertTrue(release_lease(conn, self.home, "task", task["id"], epoch=2, owner_session="sess-B", now_ms_val=t0 + 5000))
            self.assertEqual(list_leases(conn, resource_type="task", active_only=True, now_ms_val=t0 + 5000), [])

            l3 = acquire_lease(conn, self.home, "task", task["id"], owner_host="mac-1", owner_session="sess-C", now_ms_val=t0 + 6000)
            self.assertEqual(l3["epoch"], 3)
        finally:
            conn.close()

        # Verify CLI `lease` subcommands end-to-end.
        acq = json.loads(_run_cli(self.home, "lease", "acquire", "--resource-type", "device", "--resource-id", "sim-ios-1", "--owner-session", "s1", "--owner-lead", "ops").stdout)
        self.assertEqual(acq["lease"]["epoch"], 1)
        lst = json.loads(_run_cli(self.home, "lease", "list", "--resource-type", "device").stdout)
        self.assertEqual(len(lst["leases"]), 1)
        rel = json.loads(_run_cli(self.home, "lease", "release", "--resource-type", "device", "--resource-id", "sim-ios-1", "--epoch", "1").stdout)
        self.assertTrue(rel["released"])

    def test_5_two_state_decisions_idempotency_ab_change_server_undo_and_crash_reclaim(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "pay", scope="payments")
            dec = create_decision(conn, self.home, "pay", "Choose rollout strategy?", decision_id="P1", body="Select canary vs full rollout for payment gateway", options=[{"key": "A", "label": "Canary 10% rollout", "recommended": True}, {"key": "B", "label": "Full immediate rollout"}])
            t0 = 1_766_700_000_000

            # 1. Submit option A with request_id + expected_version=1.
            s1 = submit_decision_delivery(
                conn, self.home, dec["id"], option_id="Option A", request_id="req-A",
                expected_version=1, undo_window_ms=5000, now_ms_val=t0,
            )
            self.assertFalse(s1["idempotent"])
            self.assertEqual(s1["decision"]["version"], 2)
            self.assertEqual(s1["delivery"]["state"], "queued")
            del_a_id = s1["delivery"]["delivery_id"]

            # 2. Same request_id retry is strictly idempotent.
            s1_dup = submit_decision_delivery(
                conn, self.home, dec["id"], option_id="Option A", request_id="req-A",
                expected_version=1, undo_window_ms=5000, now_ms_val=t0 + 500,
            )
            self.assertTrue(s1_dup["idempotent"])
            self.assertEqual(s1_dup["delivery"]["delivery_id"], del_a_id)
            self.assertEqual(get_decision(conn, dec["id"])["version"], 2)

            # 3. Different request_id 3s later changing A -> B SUCCEEDS and supersedes A!
            s2 = submit_decision_delivery(
                conn, self.home, dec["id"], option_id="Option B", request_id="req-B",
                expected_version=2, undo_window_ms=5000, now_ms_val=t0 + 3000,
            )
            self.assertFalse(s2["idempotent"])
            self.assertEqual(s2["decision"]["version"], 3)
            del_b_id = s2["delivery"]["delivery_id"]
            all_dels = {d["delivery_id"]: d for d in list_deliveries(conn, lead_name="pay")}
            self.assertEqual(all_dels[del_a_id]["state"], "undone")
            self.assertEqual(all_dels[del_b_id]["state"], "queued")

            # 4. Stale expected_version returns DECISION_CONFLICT.
            with self.assertRaises(KernelError) as conf:
                submit_decision_delivery(
                    conn, self.home, dec["id"], option_id="Option C", request_id="req-stale",
                    expected_version=1, now_ms_val=t0 + 3500,
                )
            self.assertEqual(conf.exception.error_code, ERROR_DECISION_CONFLICT)

            # 5. Server-side 5s undo rolls back cleanly and persists across DB reopen!
            undone = undo_decision_delivery(conn, self.home, delivery_id=del_b_id, reason="changed mind", now_ms_val=t0 + 6000)
            self.assertEqual(undone["delivery"]["state"], "undone")
            self.assertEqual(undone["decision"]["status"], "pending")
            self.assertIsNone(undone["decision"]["pending_ack"])
        finally:
            conn.close()

        # Reopen DB to prove undo state survived process restart.
        conn2 = open_db(self.home)
        try:
            reopened_dec = get_decision(conn2, "pay::P1")
            self.assertEqual(reopened_dec["status"], "pending")
            self.assertEqual(reopened_dec["delivery_state"], "undone")

            # 6. Crash / un-acked claim expiry auto-reclaims with zero lost instructions.
            t1 = 1_766_700_100_000
            s3 = submit_decision_delivery(
                conn2, self.home, reopened_dec["id"], option_id="Option Final",
                request_id="req-final", expected_version=reopened_dec["version"],
                undo_window_ms=5000, now_ms_val=t1,
            )
            del_final_id = s3["delivery"]["delivery_id"]

            # Undo after 5s window fails with DECISION_CONFLICT.
            with self.assertRaises(KernelError) as exp_undo:
                undo_decision_delivery(conn2, self.home, delivery_id=del_final_id, now_ms_val=t1 + 6000)
            self.assertEqual(exp_undo.exception.error_code, ERROR_DECISION_CONFLICT)

            # Consumer 1 claims with 2s TTL then crashes without acking.
            c1 = claim_deliveries(conn2, self.home, "pay", claimed_by="sess-crashed", ttl_ms=2000, now_ms_val=t1 + 1000)
            self.assertEqual(len(c1), 1)
            self.assertEqual(c1[0]["delivery_id"], del_final_id)
            self.assertEqual(c1[0]["attempt_count"], 1)

            # While lease is still live, Consumer 2 cannot steal it.
            self.assertEqual(claim_deliveries(conn2, self.home, "pay", claimed_by="sess-2", ttl_ms=2000, now_ms_val=t1 + 2000), [])

            # Once lease expires, Consumer 2 automatically reclaims it (attempt_count=2) and executes!
            requeued = retry_expired_deliveries(conn2, self.home, lead_name="pay", now_ms_val=t1 + 3500)
            self.assertEqual(len(requeued), 1)
            c2 = claim_deliveries(conn2, self.home, "pay", claimed_by="sess-2", ttl_ms=5000, now_ms_val=t1 + 3600)
            self.assertEqual(len(c2), 1)
            self.assertEqual(c2[0]["attempt_count"], 2)
            self.assertEqual(c2[0]["claimed_by"], "sess-2")

            acked = ack_delivery(conn2, self.home, del_final_id, claimed_by="sess-2", now_ms_val=t1 + 3700)
            self.assertEqual(acked["state"], "executing")
            # Cannot undo once executing.
            with self.assertRaises(KernelError) as exec_undo:
                undo_decision_delivery(conn2, self.home, delivery_id=del_final_id, now_ms_val=t1 + 3800)
            self.assertEqual(exec_undo.exception.error_code, ERROR_DECISION_CONFLICT)

            done_del = finish_delivery(conn2, self.home, del_final_id, state="applied", resolve=True, now_ms_val=t1 + 4000)
            self.assertEqual(done_del["state"], "applied")
            self.assertEqual(get_decision(conn2, "pay::P1")["status"], "resolved")
        finally:
            conn2.close()

    def test_6_stale_summary_rejected_honest_health_and_update_done_blocked(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "wd", scope="watchdog")
            t_old = 1_766_600_000_000
            t_run = 1_766_700_000_000
            now_val = t_run + 60_000

            # Write leftover summary with mtime BEFORE run started.
            rep_dir = self.home / "wd" / "reports"
            rep_dir.mkdir(parents=True, exist_ok=True)
            stale_sum = rep_dir / "T1.summary.md"
            stale_sum.write_text("Old leftover summary\n", encoding="utf-8")
            os.utime(stale_sum, (t_old / 1000.0, t_old / 1000.0))

            # Task T1 with active run -> stale summary MUST NOT trigger ready_to_collect!
            t1 = create_task(conn, self.home, "wd", "Re-run task", code="T1", agent_id="ag-1")
            r1 = start_run(conn, self.home, t1["id"], session_id="s1", now_ms_val=t_run)
            heartbeat_run(conn, self.home, r1["run_id"], activity=True, now_ms_val=t_run + 30_000)

            # Task T2 with no run heartbeat -> honestly reports `unknown` + `lastSeenMs=None`.
            create_task(conn, self.home, "wd", "Unobserved task", code="T2", agent_id="ag-2", started_at_ms=t_run)

            # Task T3 with 3 consecutive errors -> `unreachable`.
            t3 = create_task(conn, self.home, "wd", "Flaky task", code="T3", agent_id="ag-3")
            r3 = start_run(conn, self.home, t3["id"], session_id="s3", now_ms_val=t_run)
            for idx in range(3):
                heartbeat_run(conn, self.home, r3["run_id"], error=f"err-{idx}", now_ms_val=t_run + 1000 * (idx + 1))

            # Task T4 planned -> `idle`.
            create_task(conn, self.home, "wd", "Queued task", code="T4", state="planned", started_at_ms=t_run)

            # Task T5 overdue (past next_check_ms) -> `overdue`.
            t5 = create_task(conn, self.home, "wd", "Overdue task", code="T5", agent_id="ag-5")
            start_run(conn, self.home, t5["id"], session_id="s5", next_check_ms=t_run + 10_000, now_ms_val=t_run)

            health = evaluate_instance_health(conn, self.home, "wd", now_ms_val=now_val)
            by_code = {item["code"]: item for item in health["tasks"]}

            self.assertNotEqual(by_code["T1"]["healthStatus"], "ready_to_collect")
            self.assertEqual(by_code["T1"]["staleSummaryIgnored"], "reports/T1.summary.md")
            self.assertEqual(by_code["T1"]["healthObservation"], "observed_running")
            self.assertEqual(by_code["T1"]["lastSeenMs"], t_run + 30_000)

            self.assertEqual(by_code["T2"]["healthObservation"], "unknown")
            self.assertIsNone(by_code["T2"]["lastSeenMs"])

            self.assertEqual(by_code["T3"]["healthObservation"], "unreachable")
            self.assertEqual(by_code["T4"]["healthObservation"], "idle")
            self.assertEqual(by_code["T5"]["healthObservation"], "overdue")

            # Now update summary mtime AFTER run started -> becomes ready_to_collect!
            fresh_sec = (t_run + 45_000) / 1000.0
            os.utime(stale_sum, (fresh_sec, fresh_sec))
            health2 = evaluate_instance_health(conn, self.home, "wd", now_ms_val=now_val)
            by_code2 = {item["code"]: item for item in health2["tasks"]}
            self.assertEqual(by_code2["T1"]["healthStatus"], "ready_to_collect")
            self.assertIsNone(by_code2["T1"]["staleSummaryIgnored"])

            # Schema v12 6-state kernel: finish_run keeps task in `working`,
            # while run completion facts live on `task_runs`.
            finish_run(conn, self.home, r1["run_id"], status="succeeded", now_ms_val=now_val)
            t1_after = get_task(conn, t1["id"])
            self.assertEqual(t1_after["state"], "working")
            self.assertEqual(core.get_run(conn, r1["run_id"])["status"], "succeeded")

            # Generic update_task(..., state='done') is blocked with INVALID_STATE_TRANSITION.
            with self.assertRaises(KernelError) as u_ctx:
                update_task(conn, self.home, t1["id"], state="done")
            self.assertEqual(u_ctx.exception.error_code, ERROR_INVALID_STATE_TRANSITION)
        finally:
            conn.close()

        # CLI `task update --state done` is also blocked with INVALID_STATE_TRANSITION.
        cli_bad = _run_cli(self.home, "task", "update", "--task-id", t1["id"], "--state", "done")
        self.assertEqual(cli_bad.returncode, 1)
        self.assertEqual(json.loads(cli_bad.stderr)["errorCode"], ERROR_INVALID_STATE_TRANSITION)

    def test_7_hook_delivery_claim_and_reclaim_on_consumer_crash(self) -> None:
        import importlib.util as iu

        hook_path = REPO_ROOT / "hooks" / "dev-lead-hook.py"
        spec = iu.spec_from_file_location("_test_dev_lead_hook_w2", hook_path)
        assert spec is not None and spec.loader is not None
        hook_mod = iu.module_from_spec(spec)
        spec.loader.exec_module(hook_mod)

        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "hk", scope="hook delivery")
            core.claim_owner(conn, self.home, "hk", "sess-hk-1", harness="claude")
            dec = create_decision(conn, self.home, "hk", "Deploy canary?", decision_id="P1", body="Confirm canary deployment schedule for hook test", options=[{"key": "A", "label": "Go canary", "recommended": True}, {"key": "B", "label": "Hold release"}])
            sub = submit_decision_delivery(
                conn, self.home, dec["id"], option_id="Go canary", request_id="req-hk-1",
                delivery="inbox_queued", enqueue_inbox_compat=True,
            )
            del_id = sub["delivery"]["delivery_id"]
        finally:
            conn.close()

        # First hook turn claims the delivery (single message, no duplicate from compat inbox).
        res1 = hook_mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "sess-hk-1", "prompt": "status"},
            home=self.home,
            harness="claude",
        )
        ctx1 = res1.get("hookSpecificOutput", {}).get("additionalContext", "")
        self.assertIn("Go canary", ctx1)
        self.assertIn(f"delivery={del_id}", ctx1)
        self.assertEqual(ctx1.count("Go canary"), 1)

        # Simulate consumer crash before ack -> force claim expiry -> next hook turn reclaims cleanly!
        conn2 = open_db(self.home)
        try:
            with tx(conn2):
                conn2.execute(
                    "UPDATE decision_deliveries SET claim_expires_at_ms = 1 WHERE delivery_id = ?",
                    (del_id,),
                )
        finally:
            conn2.close()

        res2 = hook_mod.process_hook_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "sess-hk-1", "prompt": "retry"},
            home=self.home,
            harness="claude",
        )
        ctx2 = res2.get("hookSpecificOutput", {}).get("additionalContext", "")
        self.assertIn("Go canary", ctx2)
        self.assertIn(f"delivery={del_id}", ctx2)

        conn3 = open_db(self.home)
        try:
            dels = list_deliveries(conn3, lead_name="hk")
            self.assertEqual(dels[0]["attempt_count"], 2)
        finally:
            conn3.close()


if __name__ == "__main__":
    unittest.main()
