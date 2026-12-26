"""Comprehensive unit tests for `core/library.py` and `core/read_state.py`."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from core.errors import ERROR_INVALID_ARGS, KernelError
from core.library import (
    collect_diagnostic_bundle,
    list_library_items,
    redact_secrets,
    tidy_workspace,
)
from core.read_state import (
    ERROR_REVISION_CONFLICT,
    MAX_ID_LENGTH,
    MAX_STATE_BYTES,
    get_read_state,
    list_read_states,
    save_read_state,
)
from core.schema import open_db
from core.store import (
    acquire_lease,
    append_event,
    claim_owner,
    complete_task,
    create_decision,
    create_task,
    finish_run,
    start_run,
    upsert_instance,
)
from core.utils import now_ms
from core.verification import record_evidence

_DAY_MS = 24 * 60 * 60 * 1000


def _set_mtime_ms(path: Path, ts_ms: int) -> None:
    sec = ts_ms / 1000.0
    os.utime(path, (sec, sec))


class TestLibrary(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-lib-")
        self._outside_tmp = tempfile.TemporaryDirectory(prefix="dl-outside-")
        self.home = Path(self._tmp.name)
        self.outside = Path(self._outside_tmp.name)
        self.conn = open_db(self.home)
        upsert_instance(self.conn, self.home, "lead-a", scope="core", project=False)
        upsert_instance(self.conn, self.home, "lead-b", scope="ui", project=False)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()
        self._outside_tmp.cleanup()

    def test_list_library_items_aggregation_filtering_and_disk_only_mode(self) -> None:
        base_ts = now_ms() - 60_000
        task = create_task(
            self.conn,
            self.home,
            "lead-a",
            "Implement library index",
            code="T16-W1-4",
            task_type="code",
            revision="abc1234",
            summary_path="reports/T16-W1-4.summary.md",
            project=False,
        )
        rep_dir = self.home / "lead-a" / "reports"
        rep_dir.mkdir(parents=True, exist_ok=True)
        rep_full = rep_dir / "T16-W1-4.md"
        rep_sum = rep_dir / "T16-W1-4.summary.md"
        rep_full.write_text("# Full Report T16\nDetailed notes with /Users/alice/secret.\n", encoding="utf-8")
        rep_sum.write_text("# T16 Brief\nImplemented library and read_state.\n", encoding="utf-8")
        _set_mtime_ms(rep_full, base_ts + 1000)
        _set_mtime_ms(rep_sum, base_ts + 2000)

        rep_b_dir = self.home / "lead-b" / "reports"
        rep_b_dir.mkdir(parents=True, exist_ok=True)
        only_sum = rep_b_dir / "UI-9.summary.md"
        only_sum.write_text("# UI Demo\nSummary only report.\n", encoding="utf-8")
        _set_mtime_ms(only_sum, base_ts + 500)

        ev_dir = self.home / "lead-a" / "evidences"
        ev_dir.mkdir(parents=True, exist_ok=True)
        video_file = ev_dir / "demo-flow.mp4"
        video_file.write_bytes(b"\x00\x00\x00\x18ftypmp42demo")
        _set_mtime_ms(video_file, base_ts + 5000)

        record_evidence(
            self.conn,
            self.home,
            task_id=task["id"],
            lead_name="lead-a",
            kind="runtime",
            revision="abc1234",
            artifact_ref="evidences/demo-flow.mp4",
            summary="E2E UI video verified",
            result="pass",
            observed_at_ms=base_ts + 5000,
        )
        record_evidence(
            self.conn,
            self.home,
            task_id=task["id"],
            lead_name="lead-a",
            kind="test",
            revision="abc1234",
            command="python3 -m unittest",
            exit_code=0,
            raw_output="Ran 12 tests OK\n",
            summary="Unit test pass",
            observed_at_ms=base_ts + 3000,
        )
        # DB-only external path evidence must sanitize host user path
        record_evidence(
            self.conn,
            self.home,
            task_id=task["id"],
            lead_name="lead-a",
            kind="artifact",
            revision="abc1234",
            artifact_ref="/Users/bob/recordings/external.mp4",
            summary="External recording ref",
            result="info",
            observed_at_ms=base_ts + 100,
        )

        res = list_library_items(self.home, self.conn)
        self.assertTrue(res["ok"])
        self.assertEqual(res["total"], 5)
        items = res["items"]
        # Reverse chronological ordering
        mtimes = [it["mtime_ms"] for it in items]
        self.assertEqual(mtimes, sorted(mtimes, reverse=True))

        # Check video evidence enriched with task metadata
        vid = next(it for it in items if it["name"] == "demo-flow.mp4")
        self.assertEqual(vid["kind"], "evidence")
        self.assertEqual(vid["media_type"], "video")
        self.assertEqual(vid["task_id"], task["id"])
        self.assertEqual(vid["revision"], "abc1234")
        self.assertEqual(vid["verification_level"], "RUNTIME_VERIFIED")
        self.assertEqual(vid["rel_path"], "lead-a/evidences/demo-flow.mp4")

        # Check paired report + summary aggregated into one item
        rep = next(it for it in items if it["id"] == "report:lead-a:T16-W1-4")
        self.assertTrue(rep["has_report"])
        self.assertTrue(rep["has_summary"])
        self.assertEqual(rep["rel_path"], "lead-a/reports/T16-W1-4.md")
        self.assertEqual(rep["summary_path"], "lead-a/reports/T16-W1-4.summary.md")
        self.assertEqual(rep["task_id"], task["id"])
        self.assertEqual(rep["revision"], "abc1234")

        # Check path sanitization for DB-only external ref
        ext = next(it for it in items if it["name"] == "external.mp4")
        self.assertNotIn("/Users/bob", ext["rel_path"])
        self.assertIn("<HOME>/recordings/external.mp4", ext["rel_path"])

        # Filter by lead, kind, and query
        only_reports = list_library_items(self.home, self.conn, lead_name="lead-a", kind="report")
        self.assertEqual(only_reports["total"], 1)
        only_videos = list_library_items(self.home, self.conn, kind="video", query="demo-flow abc1234")
        self.assertEqual(only_videos["total"], 1)
        self.assertEqual(only_videos["items"][0]["name"], "demo-flow.mp4")

        # Works cleanly without DB connection (conn=None)
        disk_only = list_library_items(self.home, None, lead_name="lead-a")
        self.assertTrue(disk_only["ok"])
        self.assertEqual(disk_only["total"], 3)  # 1 report pair + demo-flow.mp4 + sha256.log

        # Reject path-traversal lead_name
        with self.assertRaises(KernelError) as ctx:
            list_library_items(self.home, self.conn, lead_name="../etc")
        self.assertEqual(ctx.exception.error_code, ERROR_INVALID_ARGS)

    def test_symlink_escape_rejected_by_lstat_across_library_and_bundle(self) -> None:
        secret_file = self.outside / "secret.md"
        secret_file.write_text("# TOP SECRET\nDO_NOT_LEAK_OUTSIDE_CONTENT\n", encoding="utf-8")
        outside_dir = self.outside / "ev_dir"
        outside_dir.mkdir(parents=True, exist_ok=True)
        (outside_dir / "leak.log").write_text("OUTSIDE_LOG_LEAK\n", encoding="utf-8")

        rep_dir = self.home / "lead-a" / "reports"
        rep_dir.mkdir(parents=True, exist_ok=True)
        (rep_dir / "legit.summary.md").write_text("# Legit\nSafe content.\n", encoding="utf-8")
        os.symlink(secret_file, rep_dir / "escape.summary.md")
        os.symlink(outside_dir, self.home / "lead-a" / "evidences")

        lib = list_library_items(self.home, self.conn, lead_name="lead-a")
        names = [it["name"] for it in lib["items"]]
        self.assertIn("legit", names)
        self.assertNotIn("escape", names)
        self.assertNotIn("leak.log", names)
        self.assertNotIn("DO_NOT_LEAK_OUTSIDE_CONTENT", json.dumps(lib))
        skipped_paths = {s["path"] for s in lib["skipped"] if s["reason"] == "symlink_skipped"}
        self.assertIn("lead-a/reports/escape.summary.md", skipped_paths)
        self.assertIn("lead-a/evidences", skipped_paths)

        bundle = collect_diagnostic_bundle(self.home, self.conn, lead_name="lead-a")
        bundle_json = json.dumps(bundle, ensure_ascii=False)
        self.assertNotIn("DO_NOT_LEAK_OUTSIDE_CONTENT", bundle_json)
        self.assertNotIn("OUTSIDE_LOG_LEAK", bundle_json)
        self.assertTrue(any(s["reason"] == "symlink_skipped" for s in bundle["skipped"]))

    def test_collect_diagnostic_bundle_normal_redaction_timeout_and_byte_cap(self) -> None:
        ref_now = 1_750_000_000_000
        # Seed active task, failed run with secrets, pending decision, report with secrets, recent event
        t1 = create_task(
            self.conn,
            self.home,
            "lead-a",
            "Fix auth token=supersecret999999",
            code="T-AUTH",
            created_at_ms=ref_now - 2 * _DAY_MS,
            project=False,
        )
        run1 = start_run(self.conn, self.home, t1["id"], now_ms_val=ref_now - _DAY_MS, project=False)
        finish_run(
            self.conn,
            self.home,
            run1["run_id"],
            status="failed",
            error="Failed with Bearer eyJhbGciOiJIUzI1NiJ9.payload12345 and sk-ant-secretkey1234567890",
            now_ms_val=ref_now - _DAY_MS + 5000,
            project=False,
        )
        create_decision(
            self.conn,
            self.home,
            "lead-a",
            "Rotate key?",
            decision_id="D-1",
            body="Found ghp_1234567890abcdefghijklmnop in /Users/rayyyduan/work/app",
            since_ms=ref_now - _DAY_MS,
            project=False,
        )
        append_event(
            self.conn,
            self.home,
            "lead-a",
            "alert",
            {"note": "api_key=my_secret_value_12345"},
            ts_ms=ref_now - 10_000,
            bump=False,
        )
        rep_dir = self.home / "lead-a" / "reports"
        rep_dir.mkdir(parents=True, exist_ok=True)
        for i in range(4):
            p = rep_dir / f"R{i}.summary.md"
            p.write_text(
                f"# Report {i}\n"
                f"Private block:\n-----BEGIN RSA PRIVATE KEY-----\nMIIEFAKEKEY\n-----END RSA PRIVATE KEY-----\n"
                f"Detail {'x' * 300}\n",
                encoding="utf-8",
            )
            _set_mtime_ms(p, ref_now - (i + 1) * 60_000)

        # 1. Normal full collection within generous budget (must be 100% read-only)
        ev_count_before = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        files_before = sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*"))
        bundle = collect_diagnostic_bundle(
            self.home,
            self.conn,
            lead_name="lead-a",
            days=7,
            budget_ms=5000,
            max_bytes=512 * 1024,
            now_ms_fn=lambda: ref_now,
        )
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], ev_count_before)
        self.assertEqual(sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*")), files_before)
        self.assertTrue(bundle["ok"])
        self.assertFalse(bundle["timed_out"])
        self.assertFalse(bundle["byte_limited"])
        self.assertEqual(bundle["pending"], [])
        self.assertEqual(bundle["sections"]["summary"]["active_tasks"], 1)
        self.assertEqual(bundle["sections"]["summary"]["pending_decisions"], 1)
        self.assertEqual(len(bundle["sections"]["failed_runs"]), 1)
        self.assertEqual(len(bundle["sections"]["reports"]), 4)
        self.assertGreaterEqual(len(bundle["sections"]["events"]), 1)

        # Verify ZERO secrets or host paths leaked
        dumped = json.dumps(bundle, ensure_ascii=False)
        for secret in (
            "supersecret999999",
            "eyJhbGciOiJIUzI1NiJ9.payload12345",
            "sk-ant-secretkey1234567890",
            "ghp_1234567890abcdefghijklmnop",
            "my_secret_value_12345",
            "MIIEFAKEKEY",
            "/Users/rayyyduan",
        ):
            self.assertNotIn(secret, dumped)
        self.assertIn("[REDACTED]", dumped)
        self.assertIn("[REDACTED_PRIVATE_KEY]", dumped)
        self.assertIn("<HOME>/work/app", dumped)

        # 2. Immediate budget exhaustion (budget_ms=0) -> all sections recorded in pending[]
        timed = collect_diagnostic_bundle(
            self.home,
            self.conn,
            lead_name="lead-a",
            days=7,
            budget_ms=0,
            now_ms_fn=lambda: ref_now,
        )
        self.assertTrue(timed["timed_out"])
        self.assertEqual(timed["sections"], {})
        self.assertEqual(len(timed["pending"]), 6)
        self.assertTrue(all(p["reason"] == "timeout" for p in timed["pending"]))

        # 3. Partial mid-run timeout via advancing clock -> early stages present, later in pending[]
        tick = {"t": ref_now}

        def _advancing_clock() -> int:
            val = tick["t"]
            tick["t"] += 15
            return val

        partial = collect_diagnostic_bundle(
            self.home,
            self.conn,
            lead_name="lead-a",
            days=7,
            budget_ms=40,
            now_ms_fn=_advancing_clock,
        )
        self.assertTrue(partial["timed_out"])
        self.assertIn("summary", partial["sections"])
        self.assertGreater(len(partial["pending"]), 0)
        self.assertTrue(any(p["reason"] == "timeout" for p in partial["pending"]))

        # 4. Tight byte cap -> byte_limited=True, used_bytes <= max_bytes, overflow in pending[]
        capped = collect_diagnostic_bundle(
            self.home,
            self.conn,
            lead_name="lead-a",
            days=7,
            budget_ms=5000,
            max_bytes=900,
            now_ms_fn=lambda: ref_now,
        )
        self.assertTrue(capped["byte_limited"])
        self.assertLessEqual(capped["used_bytes"], 900)
        self.assertTrue(any(p["reason"] == "max_bytes_exceeded" for p in capped["pending"]))

    def test_tidy_workspace_dry_run_default_and_hard_protections(self) -> None:
        ref_now = 1_750_000_000_000
        old_ms = ref_now - 30 * _DAY_MS
        recent_ms = ref_now - 2 * _DAY_MS

        # Active owner session on lead-a
        claim_owner(self.conn, self.home, "lead-a", "sess-owner-live", updated_at_ms=ref_now - 1000)

        # 1. Active task + report + evidence log (all old > 30d -> MUST be protected!)
        t_active = create_task(
            self.conn,
            self.home,
            "lead-a",
            "Active task",
            code="T-LIVE",
            summary_path="reports/T-LIVE.summary.md",
            created_at_ms=old_ms,
            project=False,
        )
        ev_active = record_evidence(
            self.conn,
            self.home,
            task_id=t_active["id"],
            lead_name="lead-a",
            kind="test",
            raw_output="active log output\n",
            observed_at_ms=old_ms,
        )
        active_log_path = Path(ev_active["log_path"])
        _set_mtime_ms(active_log_path, old_ms)

        # 2. Done task WITH active unexpired lease (old > 30d -> MUST be protected by active_lease!)
        t_leased = create_task(
            self.conn,
            self.home,
            "lead-a",
            "Done but leased task",
            code="T-LEASED",
            summary_path="reports/T-LEASED.summary.md",
            created_at_ms=old_ms,
            project=False,
        )
        ev_leased = record_evidence(
            self.conn,
            self.home,
            task_id=t_leased["id"],
            lead_name="lead-a",
            kind="test",
            raw_output="leased log output\n",
            observed_at_ms=old_ms,
        )
        leased_log_path = Path(ev_leased["log_path"])
        _set_mtime_ms(leased_log_path, old_ms)
        complete_task(self.conn, self.home, t_leased["id"], force=True, project=False)
        acquire_lease(
            self.conn,
            self.home,
            "task",
            t_leased["id"],
            owner_lead="lead-a",
            owner_session="worker-9",
            ttl_ms=600_000,
            now_ms_val=ref_now,
        )

        # 3. Owner session linked run & report (old > 30d -> MUST be protected by active_owner_session!)
        t_done_owner = create_task(
            self.conn,
            self.home,
            "lead-a",
            "Owner session historical task",
            code="T-OWN-OLD",
            created_at_ms=old_ms,
            project=False,
        )
        run_owner = start_run(
            self.conn,
            self.home,
            t_done_owner["id"],
            session_id="sess-owner-live",
            summary_path="reports/owner-run-note.md",
            now_ms_val=old_ms,
            project=False,
        )
        finish_run(self.conn, self.home, run_owner["run_id"], status="succeeded", now_ms_val=old_ms + 1000, project=False)
        complete_task(self.conn, self.home, t_done_owner["id"], force=True, project=False)

        # Create files on disk
        lead_dir = self.home / "lead-a"
        rep_dir = lead_dir / "reports"
        ev_dir = lead_dir / "evidences"
        rep_dir.mkdir(parents=True, exist_ok=True)
        ev_dir.mkdir(parents=True, exist_ok=True)

        f_active_rep = rep_dir / "T-LIVE.summary.md"
        f_leased_rep = rep_dir / "T-LEASED.summary.md"
        f_owner_rep = rep_dir / "owner-run-note.md"
        f_owner_tmp = lead_dir / "sess-owner-live.tmp"
        f_recent_orphan = rep_dir / "recent-orphan.summary.md"
        f_stale_orphan_md = rep_dir / "OLD-ORPHAN.md"
        f_stale_orphan_sum = rep_dir / "OLD-ORPHAN.summary.md"
        f_stale_tmp = lead_dir / "scratch.tmp"
        f_stale_bak = rep_dir / "state.bak-2025"
        f_stale_log = ev_dir / "orphan-old.log"
        f_outside = self.outside / "must-not-delete.md"

        for f, body, ts in (
            (f_active_rep, "# Active Task\nKeep me.\n", old_ms),
            (f_leased_rep, "# Leased Task\nKeep me.\n", old_ms),
            (f_owner_rep, "# Owner Session Report\nKeep me.\n", old_ms),
            (f_owner_tmp, "owner temp state", old_ms),
            (f_recent_orphan, "# Recent Orphan\nInside retention.\n", recent_ms),
            (f_stale_orphan_md, "# Old Orphan Report\n" + ("Long archived text.\n" * 20), old_ms),
            (f_stale_orphan_sum, "# Old Orphan Brief\nShort brief.\n", old_ms),
            (f_stale_tmp, "stale temp bytes 12345", old_ms),
            (f_stale_bak, "stale backup bytes 67890", old_ms),
            (f_stale_log, "stale orphan log line\n" * 5, old_ms),
            (f_outside, "outside file must survive", old_ms),
        ):
            f.write_text(body, encoding="utf-8")
            _set_mtime_ms(f, ts)

        os.symlink(f_outside, rep_dir / "symlink-orphan.md")

        # Default call MUST be dry_run=True and mutate nothing
        dry = tidy_workspace(self.home, self.conn, lead_name="lead-a", retention_days=14, now_ms_val=ref_now)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["cleaned_count"], 0)
        self.assertEqual(dry["freed_bytes"], 0)
        self.assertEqual(dry["archive_paths"], [])
        self.assertEqual(dry["candidate_count"], 5)
        expected_reclaim = sum(
            p.stat().st_size for p in (f_stale_orphan_md, f_stale_orphan_sum, f_stale_tmp, f_stale_bak, f_stale_log)
        )
        self.assertEqual(dry["reclaimable_bytes"], expected_reclaim)

        # Verify protection reasons explicitly recorded
        prot_by_path = {p["path"]: p["reason"] for p in dry["protected"]}
        self.assertEqual(prot_by_path["lead-a/reports/T-LIVE.summary.md"], "active_task")
        self.assertEqual(prot_by_path[f"lead-a/evidences/{active_log_path.name}"], "active_task")
        self.assertEqual(prot_by_path["lead-a/reports/T-LEASED.summary.md"], "active_lease")
        self.assertEqual(prot_by_path[f"lead-a/evidences/{leased_log_path.name}"], "active_lease")
        self.assertEqual(prot_by_path["lead-a/reports/owner-run-note.md"], "active_owner_session")
        self.assertEqual(prot_by_path["lead-a/sess-owner-live.tmp"], "active_owner_session")
        self.assertEqual(prot_by_path["lead-a/reports/recent-orphan.summary.md"], "within_retention_window")

        # Symlink recorded in skipped
        self.assertTrue(any(s["path"] == "lead-a/reports/symlink-orphan.md" for s in dry["skipped"]))

        # All files still exist after dry_run
        for p in (f_stale_orphan_md, f_stale_orphan_sum, f_stale_tmp, f_stale_bak, f_stale_log):
            self.assertTrue(p.exists())

        # Execute real tidy (dry_run=False)
        applied = tidy_workspace(
            self.home, self.conn, lead_name="lead-a", retention_days=14, dry_run=False, now_ms_val=ref_now
        )
        self.assertTrue(applied["ok"])
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["cleaned_count"], 5)
        self.assertEqual(applied["freed_bytes"], expected_reclaim)
        self.assertEqual(applied["archive_paths"], ["lead-a/reports/archive/tidy-summary.md"])

        # Stale candidates removed; compact archive summary created
        for p in (f_stale_orphan_md, f_stale_orphan_sum, f_stale_tmp, f_stale_bak, f_stale_log):
            self.assertFalse(p.exists())
        archive_file = rep_dir / "archive" / "tidy-summary.md"
        self.assertTrue(archive_file.is_file())
        archive_text = archive_file.read_text(encoding="utf-8")
        self.assertIn("OLD-ORPHAN.md", archive_text)
        self.assertLess(len(archive_text.encode("utf-8")), expected_reclaim)

        # ALL protected files and outside symlink target MUST survive intact!
        for p in (
            f_active_rep,
            active_log_path,
            f_leased_rep,
            leased_log_path,
            f_owner_rep,
            f_owner_tmp,
            f_recent_orphan,
            f_outside,
        ):
            self.assertTrue(p.exists(), f"Protected asset was unexpectedly removed: {p}")

        # Second pass must be idempotent (archive/tidy-summary.md is never re-cleaned)
        second = tidy_workspace(
            self.home, self.conn, lead_name="lead-a", retention_days=14, dry_run=False, now_ms_val=ref_now
        )
        self.assertEqual(second["candidate_count"], 0)
        self.assertEqual(second["cleaned_count"], 0)
        self.assertTrue(archive_file.is_file())

        # Once the lease expires (ref_now past TTL), the previously leased done task's files become eligible
        after_expiry = tidy_workspace(
            self.home,
            self.conn,
            lead_name="lead-a",
            retention_days=14,
            dry_run=True,
            now_ms_val=ref_now + 700_000,
        )
        cand_paths = {c["path"] for c in after_expiry["candidates"]}
        self.assertIn("lead-a/reports/T-LEASED.summary.md", cand_paths)
        self.assertNotIn("lead-a/reports/T-LIVE.summary.md", cand_paths)

    def test_redact_secrets_helper(self) -> None:
        raw = "Authorization: Bearer abcdef1234567890 token=mysecret9999 /home/dev/proj"
        clean = redact_secrets(raw)
        self.assertNotIn("abcdef1234567890", clean)
        self.assertNotIn("mysecret9999", clean)
        self.assertNotIn("/home/dev", clean)
        self.assertIn("<HOME>/proj", clean)

        # P1-2: JSON quoted keys, ipc_token, webhook_secret, JWT, truncated PEM without END
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        extended = (
            '{"api_key": "supersecretvalue123", "ipc_token": "tok_secret_123456", "csrf_token": "csrf_987654321"} '
            f"webhook_secret=whsec_live_12345678 {jwt}\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIETruncatedNoEndLine998877"
        )
        clean_ext = redact_secrets(extended)
        for leak in (
            "supersecretvalue123",
            "tok_secret_123456",
            "csrf_987654321",
            "whsec_live_12345678",
            jwt,
            "MIIETruncatedNoEndLine998877",
        ):
            self.assertNotIn(leak, clean_ext)
        self.assertIn("[REDACTED_PRIVATE_KEY]", clean_ext)

    def test_p1_3_tidy_fail_closed_on_db_error_and_symlink_archive_and_p2_3_short_task_code(self) -> None:
        ref_now = 1_766_900_000_000
        old_ms = ref_now - 30 * 24 * 60 * 60 * 1000
        upsert_instance(self.conn, self.home, "lead-a", scope="Protect short codes")
        create_task(self.conn, self.home, "lead-a", "Short code active task", code="T1")
        create_task(self.conn, self.home, "lead-a", "Wave active task", code="W1")

        rep_dir = self.home / "lead-a" / "reports"
        rep_dir.mkdir(parents=True, exist_ok=True)
        t1_note = rep_dir / "T1-analysis.md"
        t1_under = rep_dir / "T1_notes.md"
        w1_rep = rep_dir / "W1-summary.md"
        t10_old = rep_dir / "T10-old.md"
        orphan = rep_dir / "OLD-ORPHAN.md"
        for fpath in (t1_note, t1_under, w1_rep, t10_old, orphan):
            fpath.write_text(f"# {fpath.stem}\nBody.\n", encoding="utf-8")
            os.utime(fpath, (old_ms / 1000.0, old_ms / 1000.0))

        # P2-3: 2-char active task codes protect T1-analysis/T1_notes/W1-summary but NOT T10-old/OLD-ORPHAN.
        preview = tidy_workspace(self.home, self.conn, lead_name="lead-a", retention_days=14, dry_run=True, now_ms_val=ref_now)
        prot_paths = {p["path"] for p in preview["protected"]}
        cand_paths = {c["path"] for c in preview["candidates"]}
        self.assertIn("lead-a/reports/T1-analysis.md", prot_paths)
        self.assertIn("lead-a/reports/T1_notes.md", prot_paths)
        self.assertIn("lead-a/reports/W1-summary.md", prot_paths)
        self.assertIn("lead-a/reports/T10-old.md", cand_paths)
        self.assertIn("lead-a/reports/OLD-ORPHAN.md", cand_paths)

        # P1-3a: Symlink `archive` directory MUST abort deleting orphan reports and report error.
        outside_dir = Path(self._tmp.name) / "outside-archive"
        outside_dir.mkdir(parents=True, exist_ok=True)
        (rep_dir / "archive").symlink_to(outside_dir)
        sym_res = tidy_workspace(self.home, self.conn, lead_name="lead-a", retention_days=14, dry_run=False, now_ms_val=ref_now)
        self.assertFalse(sym_res["ok"])
        self.assertEqual(sym_res["cleaned_count"], 0)
        self.assertTrue(len(sym_res["errors"]) >= 1)
        self.assertTrue(orphan.exists())
        self.assertTrue(t10_old.exists())
        self.assertTrue(any(s["reason"] == "archive_blocked" for s in sym_res["skipped"]))
        (rep_dir / "archive").unlink()

        # P1-2: Dict-keyed credentials in events.payload_json MUST be redacted in diagnostic bundle.
        append_event(
            self.conn,
            self.home,
            "lead-a",
            "debug_evt",
            {"password": "event_pwd_secret_99", "ipc_token": "evt_ipc_tok_88", "ok": True},
            ts_ms=ref_now - 1000,
        )
        b_evt = collect_diagnostic_bundle(self.home, self.conn, lead_name="lead-a", days=7, now_ms_fn=lambda: ref_now)
        dumped_evt = json.dumps(b_evt, ensure_ascii=False)
        self.assertNotIn("event_pwd_secret_99", dumped_evt)
        self.assertNotIn("evt_ipc_tok_88", dumped_evt)

        # P1-3b: SQLite OperationalError during protection scan MUST Fail-Closed and delete ZERO files.
        broken_conn = sqlite3.connect(":memory:")
        try:
            with self.assertRaises(KernelError):
                tidy_workspace(self.home, broken_conn, lead_name="lead-a", retention_days=14, dry_run=False, now_ms_val=ref_now)
            self.assertTrue(orphan.exists())
            self.assertTrue(t1_note.exists())
        finally:
            broken_conn.close()


class TestReadState(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-rs-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_cas_new_row_update_conflict_and_monotonic_observed_through_ms(self) -> None:
        scope = "lead:dev-lead-core:reports"

        # Empty initial read
        init = get_read_state(self.conn, scope_key=scope, reader_id="panel-1")
        self.assertTrue(init["ok"])
        self.assertFalse(init["found"])
        self.assertEqual(init["revision"], 0)
        self.assertEqual(init["observed_through_ms"], 0)
        self.assertEqual(init["global_observed_through_ms"], 0)

        # Creating a brand-new row with base_revision=1 must fail with REVISION_CONFLICT
        bad_new = save_read_state(
            self.conn,
            scope_key=scope,
            reader_id="panel-1",
            state={"seen": ["R1"]},
            base_revision=1,
            observed_through_ms=1000,
        )
        self.assertFalse(bad_new["ok"])
        self.assertTrue(bad_new["conflict"])
        self.assertEqual(bad_new["error_code"], ERROR_REVISION_CONFLICT)
        self.assertEqual(bad_new["current_revision"], 0)
        self.assertEqual(bad_new["state"], {})
        self.assertFalse(get_read_state(self.conn, scope_key=scope, reader_id="panel-1")["found"])

        # Creating with base_revision=0 succeeds -> revision=1
        r1 = save_read_state(
            self.conn,
            scope_key=scope,
            reader_id="panel-1",
            state={"seen": ["R1"]},
            base_revision=0,
            observed_through_ms=2000,
            now_ms_val=10_000,
        )
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["conflict"])
        self.assertEqual(r1["revision"], 1)
        self.assertEqual(r1["observed_through_ms"], 2000)
        self.assertEqual(r1["global_observed_through_ms"], 2000)

        # Matching base_revision=1 succeeds -> revision=2; smaller observed_through_ms does NOT regress
        r2 = save_read_state(
            self.conn,
            scope_key=scope,
            reader_id="panel-1",
            state=json.dumps({"seen": ["R1", "R2"]}),
            base_revision=1,
            observed_through_ms=1500,
            now_ms_val=11_000,
        )
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["revision"], 2)
        self.assertEqual(r2["state"], {"seen": ["R1", "R2"]})
        self.assertEqual(r2["observed_through_ms"], 2000)  # monotonic max(2000, 1500)

        # Stale base_revision=1 must fail with REVISION_CONFLICT and NOT overwrite server state
        conflict = save_read_state(
            self.conn,
            scope_key=scope,
            reader_id="panel-1",
            state={"seen": ["STALE"]},
            base_revision=1,
            observed_through_ms=9999,
            now_ms_val=12_000,
        )
        self.assertFalse(conflict["ok"])
        self.assertTrue(conflict["conflict"])
        self.assertEqual(conflict["error_code"], ERROR_REVISION_CONFLICT)
        self.assertEqual(conflict["expected_revision"], 1)
        self.assertEqual(conflict["current_revision"], 2)
        self.assertEqual(conflict["state"], {"seen": ["R1", "R2"]})
        self.assertEqual(conflict["observed_through_ms"], 2000)

        # Confirm DB state was not silently overwritten
        after = get_read_state(self.conn, scope_key=scope, reader_id="panel-1")
        self.assertEqual(after["revision"], 2)
        self.assertEqual(after["state"], {"seen": ["R1", "R2"]})
        self.assertEqual(after["observed_through_ms"], 2000)

        # Two separate SQLite connections racing on the same base_revision=2: first wins, second gets REVISION_CONFLICT
        conn2 = open_db(self.home)
        try:
            win = save_read_state(
                self.conn,
                scope_key=scope,
                reader_id="panel-1",
                state={"seen": ["R1", "R2", "R3"]},
                base_revision=2,
                observed_through_ms=3000,
            )
            self.assertTrue(win["ok"])
            self.assertEqual(win["revision"], 3)

            lose = save_read_state(
                conn2,
                scope_key=scope,
                reader_id="panel-1",
                state={"seen": ["R1", "R2", "R3-CONCURRENT"]},
                base_revision=2,
                observed_through_ms=4000,
            )
            self.assertFalse(lose["ok"])
            self.assertTrue(lose["conflict"])
            self.assertEqual(lose["error_code"], ERROR_REVISION_CONFLICT)
            self.assertEqual(lose["current_revision"], 3)
            self.assertEqual(lose["state"], {"seen": ["R1", "R2", "R3"]})
        finally:
            conn2.close()

    def test_cross_device_global_high_water_mark(self) -> None:
        scope = "lead:dev-lead-core:decisions"
        save_read_state(
            self.conn,
            scope_key=scope,
            reader_id="desktop-panel",
            state={"last": "D1"},
            base_revision=0,
            observed_through_ms=3000,
        )
        save_read_state(
            self.conn,
            scope_key=scope,
            reader_id="mobile-wecom",
            state={"last": "D5"},
            base_revision=None,
            observed_through_ms=9500,
        )

        # Desktop sees its own state (3000) plus global high-water mark (9500) from mobile
        desktop = get_read_state(self.conn, scope_key=scope, reader_id="desktop-panel")
        self.assertTrue(desktop["found"])
        self.assertEqual(desktop["observed_through_ms"], 3000)
        self.assertEqual(desktop["global_observed_through_ms"], 9500)
        self.assertEqual(desktop["reader_count"], 2)

        # Brand new reader or empty reader_id still sees global high-water mark 9500
        fresh = get_read_state(self.conn, scope_key=scope, reader_id="tablet-new")
        self.assertFalse(fresh["found"])
        self.assertEqual(fresh["global_observed_through_ms"], 9500)

        scope_only = get_read_state(self.conn, scope_key=scope)
        self.assertFalse(scope_only["found"])
        self.assertEqual(scope_only["global_observed_through_ms"], 9500)
        self.assertEqual(scope_only["reader_count"], 2)

        all_readers = list_read_states(self.conn, scope_key=scope)
        self.assertEqual([r["reader_id"] for r in all_readers], ["mobile-wecom", "desktop-panel"])

    def test_payload_size_limit_and_invalid_inputs_fail_closed(self) -> None:
        scope = "lead:core:bounds"

        # Exactly within 256 KiB succeeds
        ok_blob = "a" * (MAX_STATE_BYTES - 32)
        ok_res = save_read_state(self.conn, scope_key=scope, reader_id="r1", state={"blob": ok_blob})
        self.assertTrue(ok_res["ok"])

        # > 256 KiB dict rejected Fail-Closed
        too_big_dict = {"blob": "b" * (MAX_STATE_BYTES + 1)}
        with self.assertRaises(KernelError) as ctx_dict:
            save_read_state(self.conn, scope_key=scope, reader_id="r1", state=too_big_dict)
        self.assertEqual(ctx_dict.exception.error_code, ERROR_INVALID_ARGS)

        # > 256 KiB JSON string rejected Fail-Closed
        too_big_str = json.dumps({"blob": "c" * MAX_STATE_BYTES})
        with self.assertRaises(KernelError) as ctx_str:
            save_read_state(self.conn, scope_key=scope, reader_id="r1", state=too_big_str)
        self.assertEqual(ctx_str.exception.error_code, ERROR_INVALID_ARGS)

        # Multi-byte UTF-8 exceeding 256 KiB rejected
        too_big_utf8 = {"blob": "中" * (MAX_STATE_BYTES // 2)}
        with self.assertRaises(KernelError):
            save_read_state(self.conn, scope_key=scope, reader_id="r1", state=too_big_utf8)

        # Non-object JSON & malformed JSON rejected
        for bad_state in ([1, 2, 3], "not-json", '["array"]', "123", '{"x": NaN}', None, 42):
            with self.assertRaises(KernelError):
                save_read_state(self.conn, scope_key=scope, reader_id="r1", state=bad_state)  # type: ignore[arg-type]

        # Invalid IDs, negative/bool ints rejected
        with self.assertRaises(KernelError):
            save_read_state(self.conn, scope_key="", reader_id="r1", state={})
        with self.assertRaises(KernelError):
            save_read_state(self.conn, scope_key=scope, reader_id="", state={})
        with self.assertRaises(KernelError):
            save_read_state(self.conn, scope_key="x" * (MAX_ID_LENGTH + 1), reader_id="r1", state={})
        with self.assertRaises(KernelError):
            save_read_state(self.conn, scope_key=scope, reader_id="r1", state={}, base_revision=-1)
        with self.assertRaises(KernelError):
            save_read_state(self.conn, scope_key=scope, reader_id="r1", state={}, base_revision=True)  # type: ignore[arg-type]
        with self.assertRaises(KernelError):
            save_read_state(self.conn, scope_key=scope, reader_id="r1", state={}, observed_through_ms=-5)

    def test_p1_2_read_state_blocks_json_credentials_and_jwt_fail_closed(self) -> None:
        from core.memory_guard import ERROR_SECRET_DETECTED

        scope = "lead:core:sec"
        secret_payloads = [
            ({"api_key": "supersecretvalue123"}, "supersecretvalue123"),
            ({"password": "my_real_password_999"}, "my_real_password_999"),
            ({"ipc_token": "tok_secret_123456"}, "tok_secret_123456"),
            ({"csrf_token": "csrf_live_987654321"}, "csrf_live_987654321"),
            ('{"nested": {"api_key": "quoted_secret_val_99"}}', "quoted_secret_val_99"),
            ({"note": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"}, "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"),
            ({"pem": "-----BEGIN RSA PRIVATE KEY-----\nMIIETruncatedKeyBody9988"}, "MIIETruncatedKeyBody9988"),
        ]
        for payload, secret_frag in secret_payloads:
            with self.subTest(frag=secret_frag[:12]):
                with self.assertRaises(KernelError) as ctx:
                    save_read_state(self.conn, scope_key=scope, reader_id="r1", state=payload)
                self.assertEqual(ctx.exception.error_code, ERROR_SECRET_DETECTED)
                self.assertNotIn(secret_frag, str(ctx.exception))
        self.assertFalse(get_read_state(self.conn, scope_key=scope, reader_id="r1")["found"])


if __name__ == "__main__":
    unittest.main()
