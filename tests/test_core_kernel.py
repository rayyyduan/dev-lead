#!/usr/bin/env python3
"""Comprehensive tests for Layer 1 SQLite WAL kernel (`core/`).

Covers schema/WAL/0600/`.rev`, CRUD & one-way readonly projection, pure-read
no-disk-write guarantee, v0.4.0 lossless idempotent migration, 5-state Watchdog
(including `after:` no-false-stall), real 8-process `intake` race, multi-process
concurrent `enqueue_inbox`+`drain_inbox` stress test, 4 `PreToolUse` hard gates,
and end-to-end `core/cli.py` JSON snapshot compatibility.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import (  # noqa: E402
    PROJECTION_MARKER,
    append_event,
    bind_session,
    build_decisions_snapshot,
    build_overview_snapshot,
    bump_rev,
    claim_owner,
    clear_pending_ack,
    complete_task,
    create_decision,
    create_task,
    dispatch_to_lead,
    drain_inbox,
    enqueue_inbox,
    ensure_migrated,
    evaluate_instance_health,
    evaluate_pre_tool_use,
    format_compact_directory,
    format_meta_directory,
    get_active_task_by_ext_ref,
    get_decision,
    get_instance,
    get_meta,
    get_owner,
    get_session_binding,
    handoff,
    intake,
    is_readonly_projection_file,
    list_decisions,
    list_events,
    list_inbox,
    list_tasks,
    mark_session_renamed,
    match_leads,
    normalize_ext_ref,
    open_db,
    render_state_md,
    resolve_decision,
    set_pending_ack,
    snooze_decision,
    unsnooze_decision,
    update_decision,
    upsert_instance,
)

CLI_PATH = REPO_ROOT / "core" / "cli.py"


def _worker_race_intake(home_str: str, ext_ref: str, target_lead: str, worker_idx: int, barrier: object, out_q: object) -> None:
    try:
        barrier.wait(timeout=15)  # type: ignore[attr-defined]
        res = intake(
            home_str,
            ext_ref,
            f"Concurrent Issue #{worker_idx}",
            target_lead=target_lead,
            body=f"payload from worker {worker_idx}",
            source="race_test",
        )
        out_q.put(("ok", res))  # type: ignore[attr-defined]
    except Exception as exc:  # pragma: no cover
        out_q.put(("err", repr(exc)))  # type: ignore[attr-defined]


def _worker_inbox_producer(home_str: str, lead_name: str, producer_id: int, count: int, barrier: object, out_q: object) -> None:
    try:
        barrier.wait(timeout=15)  # type: ignore[attr-defined]
        conn = open_db(home_str)
        created_ids: list[str] = []
        try:
            for i in range(count):
                item = enqueue_inbox(
                    conn,
                    home_str,
                    lead_name,
                    f"msg-p{producer_id}-{i}",
                    source="stress",
                    entry_id=f"p{producer_id}-m{i}",
                )
                created_ids.append(item["id"])
        finally:
            conn.close()
        out_q.put(("prod", created_ids))  # type: ignore[attr-defined]
    except Exception as exc:  # pragma: no cover
        out_q.put(("err", repr(exc)))  # type: ignore[attr-defined]


def _worker_inbox_consumer(home_str: str, lead_name: str, rounds: int, barrier: object, out_q: object) -> None:
    try:
        barrier.wait(timeout=15)  # type: ignore[attr-defined]
        conn = open_db(home_str)
        drained_ids: list[str] = []
        try:
            for _ in range(rounds):
                items = drain_inbox(conn, home_str, lead_name)
                drained_ids.extend(it["id"] for it in items)
                time.sleep(0.002)
        finally:
            conn.close()
        out_q.put(("cons", drained_ids))  # type: ignore[attr-defined]
    except Exception as exc:  # pragma: no cover
        out_q.put(("err", repr(exc)))  # type: ignore[attr-defined]


class TestSchemaAndProjection(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_pragmas_0600_and_rev_increment(self) -> None:
        conn = open_db(self.home)
        try:
            self.assertEqual(str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
            self.assertEqual(int(conn.execute("PRAGMA foreign_keys").fetchone()[0]), 1)
            self.assertEqual(int(conn.execute("PRAGMA busy_timeout").fetchone()[0]), 5000)
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), 2)

            if os.name != "nt":
                db_mode = stat.S_IMODE((self.home / "dev-lead.db").stat().st_mode)
                self.assertEqual(db_mode, 0o600)

            r1 = bump_rev(conn, self.home)
            r2 = bump_rev(conn, self.home)
            self.assertEqual(r1, 1)
            self.assertEqual(r2, 2)
            rev_file = self.home / ".rev"
            self.assertEqual(rev_file.read_text(encoding="utf-8"), "2\n")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(rev_file.stat().st_mode), 0o600)
            self.assertEqual(get_meta(conn, "rev"), "2")
        finally:
            conn.close()

    def test_normalize_ext_ref_formats_and_idempotence(self) -> None:
        cases = {
            "https://github.com/RayyyDuan/dev-lead/issues/123": "github:rayyyduan/dev-lead#123",
            "https://github.com/RayyyDuan/dev-lead/issues/123?tab=comments#ic-1": "github:rayyyduan/dev-lead#123",
            "https://github.com/RayyyDuan/dev-lead/pull/45/files": "github:rayyyduan/dev-lead#45",
            "https://gitlab.com/Group/Sub/Repo/-/issues/78": "gitlab:group/sub/repo#78",
            "https://gitlab.com/Group/Repo/-/merge_requests/99/diffs": "gitlab:group/repo!99",
            "https://cnb.cool/Org/Repo/-/issues/88": "cnb:org/repo#88",
            "https://cnb.cool/Org/Repo/-/pulls/88": "cnb:org/repo!88",
            "Owner/Repo#123": "owner/repo#123",
            "Owner/Repo!45": "owner/repo!45",
            "Issue #42": "#42",
            "#42": "#42",
            "PROJ-108": "PROJ-108",
        }
        for raw, expected in cases.items():
            norm = normalize_ext_ref(raw)
            self.assertEqual(norm, expected, f"raw={raw!r}")
            self.assertEqual(normalize_ext_ref(norm), expected, f"idempotence failed for {norm!r}")

    def test_crud_projection_stable_decision_id_and_pure_reads(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(
                conn, self.home, "web",
                scope="前端面板与交互体验",
                repos=["/repo/web"],
                keywords=["panel", "css"],
                header="> 🐱：测试前缀",
                workspace="/repo/web",
                monitors=["CI main branch"],
                key_decisions=["采用零外部依赖原生 ESM"],
            )
            claim_owner(conn, self.home, "web", "conv-alpha-1234", harness="antigravity", cwd="/repo/web")
            owner = get_owner(conn, "web")
            self.assertEqual(owner["owner_session"], "conv-alpha-1234")
            binding = get_session_binding(conn, "conv-alpha-1234", harness="antigravity")
            self.assertEqual(binding["lead_name"], "web")
            self.assertEqual(binding["renamed_for"], "")
            mark_session_renamed(conn, self.home, "conv-alpha-1234", "web", harness="antigravity")
            self.assertEqual(get_session_binding(conn, "conv-alpha-1234")["renamed_for"], "web")

            t1 = create_task(
                conn, self.home, "web", "修复面板主题",
                code="T1", ext_ref="https://github.com/org/web/issues/10",
                agent_id="agent-1", model_tier="flash",
            )
            # Partial unique index blocks duplicate active ext_ref even across leads.
            upsert_instance(conn, self.home, "api", scope="后端服务")
            with self.assertRaises(sqlite3.IntegrityError):
                create_task(conn, self.home, "api", "撞单任务", ext_ref="github:org/web#10")

            # After completion, same ext_ref can be claimed again.
            complete_task(conn, self.home, t1["id"], status="done")
            t2 = create_task(conn, self.home, "api", "复开单号", code="T2", ext_ref="github:org/web#10")
            self.assertEqual(get_active_task_by_ext_ref(conn, "github:org/web#10")["id"], t2["id"])

            # Decision stable id survives title edit without breaking snooze/pending_ack.
            dec = create_decision(
                conn, self.home, "web", "是否启用极简主题",
                decision_id="P1", body="对比两套方案",
                options=[{"label": "方案 A", "recommended": True}, {"label": "方案 B", "recommended": False}],
                since_ms=1_700_000_000_000,
            )
            snooze_decision(conn, self.home, dec["id"], until_ms=1_700_000_060_000, now_ms_val=1_700_000_000_000)
            edited = update_decision(conn, self.home, dec["id"], title="是否启用双色极简主题（文案微调）")
            self.assertEqual(edited["id"], dec["id"])
            self.assertEqual(edited["snoozed_until_ms"], 1_700_000_060_000)

            # One-way readonly state.md projection exists with 0600 and marker.
            state_path = render_state_md(conn, self.home, "web")
            self.assertTrue(is_readonly_projection_file(state_path))
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
            state_text = state_path.read_text(encoding="utf-8")
            self.assertTrue(state_text.startswith(PROJECTION_MARKER))
            self.assertIn("是否启用双色极简主题（文案微调）", state_text)
            self.assertIn("采用零外部依赖原生 ESM", state_text)

            # Pure reads NEVER touch `.rev` or write to disk even when snooze/pending_ack expired!
            set_pending_ack(conn, self.home, dec["id"], delivery="inbox_queued", selected_option="方案 A", ttl_ms=1000, now_ms_val=1_700_000_000_000)
            rev_before = (self.home / ".rev").read_text(encoding="utf-8")
            mtime_before = (self.home / ".rev").stat().st_mtime_ns
            snap_expired = build_decisions_snapshot(self.home, conversation_id="conv-alpha-1234", now_ms_val=1_700_000_999_000)
            self.assertEqual(snap_expired["inFlightCount"], 0)
            self.assertEqual(len(snap_expired["decisions"]), 1)
            self.assertEqual((self.home / ".rev").read_text(encoding="utf-8"), rev_before)
            self.assertEqual((self.home / ".rev").stat().st_mtime_ns, mtime_before)
            # Verify DB still holds raw pending_ack (pure read did NOT mutate DB!)
            self.assertIsNotNone(get_decision(conn, dec["id"])["pending_ack"])

            # Clear pending ack & resolve.
            self.assertEqual(clear_pending_ack(conn, self.home, dec["key"]), 1)
            resolved = resolve_decision(conn, self.home, dec["id"], selected_option="方案 A", note="批准")
            self.assertEqual(resolved["status"], "resolved")
            self.assertEqual(list_decisions(conn, "web", status="pending"), [])
        finally:
            conn.close()


class TestMigrationAndWatchdog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_v04_lossless_migration_and_idempotency(self) -> None:
        lead_dir = self.home / "web"
        (lead_dir / "reports").mkdir(parents=True)
        now_val = int(time.time() * 1000)
        future_ms = now_val + 3_600_000

        state_md = """# web

专属前缀：> 🐱：小橘看着呢
负责范围：前端面板与状态流转
适用仓库：/repo/web
关键词：panel, css, sse
更新时间：2026-12-25 06:00

## 环境与监听
- 工作目录：/repo/web
- 当前监听：PR #42 CI

## 待拍板
- **P1 · 确认发布节奏** [#42](https://github.com/org/web/issues/42) `since:2026-12-25 05:00`
  - 背景：测试已全绿，是否今晚发布
  - 证据：[详报](reports/T1.md)
  - 选项：★ 今晚发布 | 明早发布
- **P2 · 是否开启深色默认** `since:2026-12-25 05:10`
  - 选项：深色 | 跟随系统

## 进行中
- **T1** 修复深色主题闪屏（`agent=sub-1 [flash]` | `started:2026-12-25 05:30` | `reports/T1.summary.md` | https://github.com/org/web/issues/42）
- **T2** 补齐截图验收（`after:T1` | 排期中）

## 关键决策
- 坚持原生 ESM 零构建
"""
        (lead_dir / "state.md").write_text(state_md, encoding="utf-8")
        (lead_dir / ".owner").write_text("conv-legacy-1\n", encoding="utf-8")
        (lead_dir / ".owner.json").write_text(
            json.dumps({"conversationId": "conv-legacy-1", "harness": "claude", "cwd": "/repo/web"}),
            encoding="utf-8",
        )
        (lead_dir / "events.jsonl").write_text(
            json.dumps({"ts": now_val - 60_000, "iso": "2026-12-25T05:59:00Z", "type": "decision_sent", "decisionId": "P1"}) + "\n"
            + json.dumps({"ts": "2026-12-25T06:00:00Z", "type": "meta_dispatched", "sender": "boss", "title": "跨端任务"}) + "\n",
            encoding="utf-8",
        )
        (lead_dir / "inbox.jsonl").write_text(
            json.dumps({"id": "inb-1", "source": "panel", "message": "[拍板 P1] 今晚发布", "decisionId": "P1", "ts": now_val}) + "\n"
            + json.dumps({"id": "inb-old", "source": "panel", "message": "already read", "consumed": True}) + "\n",
            encoding="utf-8",
        )
        (self.home / ".snooze.json").write_text(
            json.dumps({"web::P2": {"untilMs": future_ms, "duration": "1h", "leadName": "web", "decisionId": "P2"}}),
            encoding="utf-8",
        )
        (self.home / ".pending-ack.json").write_text(
            json.dumps({"web::P1": {"sentAtMs": now_val - 5000, "expiresAtMs": future_ms, "delivery": "inbox_queued", "selectedOption": "今晚发布"}}),
            encoding="utf-8",
        )
        sess_dir = self.home / ".sessions" / "claude" / "conv-legacy-1"
        sess_dir.mkdir(parents=True)
        (sess_dir / ".dev-lead").write_text("web\n", encoding="utf-8")
        (sess_dir / ".dev-lead-hook.json").write_text(json.dumps({"renamed_lead": "web"}), encoding="utf-8")

        res1 = ensure_migrated(self.home)
        self.assertTrue(res1["ok"] and res1["migrated"] and not res1["already_migrated"])
        self.assertEqual(res1["instances"], 1)
        self.assertEqual(res1["tasks"], 2)
        self.assertEqual(res1["decisions"], 2)
        self.assertEqual(res1["snoozes"], 1)
        self.assertEqual(res1["pending_acks"], 1)
        self.assertEqual(res1["events"], 2)
        self.assertEqual(res1["inbox"], 1)
        self.assertEqual(res1["sessions"], 1)

        # Original files MUST remain intact (lossless non-destructive migration).
        self.assertEqual((lead_dir / "state.md").read_text(encoding="utf-8"), state_md)
        self.assertTrue((lead_dir / ".owner.json").is_file())
        self.assertTrue((self.home / ".snooze.json").is_file())
        self.assertTrue((self.home / ".pending-ack.json").is_file())

        # Second call MUST be idempotent no-op.
        res2 = ensure_migrated(self.home)
        self.assertTrue(res2["ok"] and res2["already_migrated"] and not res2["migrated"])

        conn = open_db(self.home)
        try:
            self.assertEqual(get_meta(conn, "migrated_v04"), "1")
            inst = get_instance(conn, "web")
            self.assertEqual(inst["owner_harness"], "claude")
            self.assertEqual(inst["owner_session"], "conv-legacy-1")
            self.assertEqual(inst["keywords"], ["panel", "css", "sse"])
            self.assertEqual(len(list_tasks(conn, "web", status="active")), 2)
            self.assertEqual(len(list_decisions(conn, "web", status="pending")), 2)
            self.assertEqual(len(list_inbox(conn, "web", unread_only=True)), 1)
            # Both numeric and ISO string events migrated with valid integer ms timestamps (never 1970!).
            evs = list_events(conn, "web", limit=10)
            self.assertEqual(len(evs), 2)
            for ev in evs:
                self.assertIsInstance(ev["ts"], int)
                self.assertGreater(ev["ts"], 1_700_000_000_000)
            self.assertEqual(get_session_binding(conn, "conv-legacy-1", harness="claude")["renamed_for"], "web")
        finally:
            conn.close()

    def test_watchdog_5_states_and_after_never_false_stalls(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "core-lead", scope="核心架构")
            t0 = 1_766_640_000_000
            now_val = t0 + 180 * 60 * 1000  # 3 hours later (well past 25m stall threshold!)

            # Prerequisite T0 already completed.
            t_done = create_task(conn, self.home, "core-lead", "已完成前置", code="T0", created_at_ms=t0)
            complete_task(conn, self.home, t_done["id"], status="done")

            # Pending decision P1 for dependency check.
            create_decision(conn, self.home, "core-lead", "等待拍板", decision_id="P1", since_ms=t0)

            # 1. ready_to_collect (summary file exists on disk — wins even after 3h!)
            create_task(conn, self.home, "core-lead", "简报已落盘", code="T1", agent_id="a1", started_at_ms=t0, created_at_ms=t0)
            reports_dir = self.home / "core-lead" / "reports"
            reports_dir.mkdir(parents=True, exist_ok=True)
            (reports_dir / "T1.summary.md").write_text("Done summary\n", encoding="utf-8")

            # 2. blocked on active task T4 (3 hours elapsed — MUST be blocked, NOT stalled!)
            create_task(conn, self.home, "core-lead", "等待 T4", code="T2", depends_on=["T4"], started_at_ms=t0, created_at_ms=t0)

            # 2b. blocked on pending decision P1 (3 hours elapsed — MUST be blocked, NOT stalled!)
            create_task(conn, self.home, "core-lead", "等待 P1", code="T2B", depends_on=["P1"], started_at_ms=t0, created_at_ms=t0)

            # 3. next_ready (depends on T0 which is DONE, waiting/no agent, 3 hours elapsed — MUST be next_ready, NOT stalled!)
            create_task(conn, self.home, "core-lead", "可启动后续", code="T3", depends_on=["T0"], queued=True, started_at_ms=t0, created_at_ms=t0)

            # 4. stalled (running 3 hours, no summary, no blocking deps)
            create_task(conn, self.home, "core-lead", "真停滞任务", code="T4", agent_id="a4", started_at_ms=t0, created_at_ms=t0)

            # 5. active (started 5 min ago)
            create_task(conn, self.home, "core-lead", "正常活跃任务", code="T5", agent_id="a5", started_at_ms=now_val - 5 * 60 * 1000, created_at_ms=now_val - 5 * 60 * 1000)

            # Unlinked orphan summary
            (reports_dir / "ORPHAN-99.summary.md").write_text("orphan\n", encoding="utf-8")

            health = evaluate_instance_health(conn, self.home, "core-lead", now_ms_val=now_val)
            by_code = {t["code"]: t for t in health["tasks"]}
            self.assertEqual(by_code["T1"]["healthStatus"], "ready_to_collect")
            self.assertEqual(by_code["T1"]["readySummaryFile"], "reports/T1.summary.md")
            self.assertEqual(by_code["T2"]["healthStatus"], "blocked")
            self.assertEqual(by_code["T2"]["blockingDeps"], ["T4"])
            self.assertEqual(by_code["T2B"]["healthStatus"], "blocked")
            self.assertEqual(by_code["T2B"]["blockingDeps"], ["P1"])
            self.assertEqual(by_code["T3"]["healthStatus"], "next_ready")
            self.assertEqual(by_code["T4"]["healthStatus"], "stalled")
            self.assertEqual(by_code["T5"]["healthStatus"], "active")

            self.assertEqual(health["readyToCollectCount"], 1)
            self.assertEqual(health["blockedCount"], 2)
            self.assertEqual(health["nextReadyCount"], 1)
            self.assertEqual(health["stalledCount"], 1)
            self.assertEqual(health["activeCount"], 1)
            self.assertEqual(health["alertCount"], 2)
            self.assertTrue(health["needsAttention"])
            self.assertEqual(health["orphanSummaryCount"], 1)
        finally:
            conn.close()


class TestConcurrencyAndRouting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "lead-a", scope="支付结算与对账", repos=["/repo/pay"], keywords=["payment", "billing"])
            upsert_instance(conn, self.home, "lead-b", scope="前端工作台与主题", repos=["/repo/ui"], keywords=["panel", "theme"])
            upsert_instance(conn, self.home, "meta-boss", role="meta", scope="全局总管")
        finally:
            conn.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_multiprocess_8_way_intake_race_strictly_one_winner(self) -> None:
        ctx = mp.get_context("spawn")
        n_workers = 8
        barrier = ctx.Barrier(n_workers)
        out_q = ctx.Queue()
        variants = [
            "https://github.com/org/pay/issues/999",
            "https://github.com/ORG/PAY/issues/999?from=ci",
            "github:org/pay#999",
            "https://github.com/org/pay/pull/999",
        ]
        procs = [
            ctx.Process(
                target=_worker_race_intake,
                args=(str(self.home), variants[i % len(variants)], "lead-a" if i % 2 == 0 else "lead-b", i, barrier, out_q),
            )
            for i in range(n_workers)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=20)
            self.assertEqual(p.exitcode, 0)

        results = []
        for _ in range(n_workers):
            kind, payload = out_q.get(timeout=5)
            self.assertEqual(kind, "ok", f"worker failed: {payload}")
            results.append(payload)

        self.assertEqual(len(results), 8)
        self.assertTrue(all(r["ok"] for r in results))
        winners = [r for r in results if not r["deduped"]]
        deduped = [r for r in results if r["deduped"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(deduped), 7)

        winner_lead = winners[0]["owner_lead"]
        winner_task_id = winners[0]["task_id"]
        for d in deduped:
            self.assertEqual(d["owner_lead"], winner_lead)
            self.assertEqual(d["task_id"], winner_task_id)

        conn = open_db(self.home)
        try:
            active = list_tasks(conn, status="active")
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0]["ext_ref"], "github:org/pay#999")
            self.assertEqual(len(list_inbox(conn, winner_lead, unread_only=True)), 1)
        finally:
            conn.close()

    def test_multiprocess_concurrent_inbox_enqueue_and_drain_zero_loss(self) -> None:
        ctx = mp.get_context("spawn")
        n_producers, per_producer, n_consumers = 4, 25, 3
        barrier = ctx.Barrier(n_producers + n_consumers)
        out_q = ctx.Queue()
        procs = [
            ctx.Process(
                target=_worker_inbox_producer,
                args=(str(self.home), "lead-a", p, per_producer, barrier, out_q),
            )
            for p in range(n_producers)
        ] + [
            ctx.Process(
                target=_worker_inbox_consumer,
                args=(str(self.home), "lead-a", 40, barrier, out_q),
            )
            for _ in range(n_consumers)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=20)
            self.assertEqual(p.exitcode, 0)

        produced: list[str] = []
        consumed: list[str] = []
        for _ in range(len(procs)):
            kind, payload = out_q.get(timeout=5)
            self.assertNotEqual(kind, "err", f"worker failed: {payload}")
            if kind == "prod":
                produced.extend(payload)
            else:
                consumed.extend(payload)

        # Drain any remaining messages produced after consumers exited their loops.
        conn = open_db(self.home)
        try:
            tail = drain_inbox(conn, self.home, "lead-a")
            consumed.extend(it["id"] for it in tail)
            self.assertEqual(list_inbox(conn, "lead-a", unread_only=True), [])
        finally:
            conn.close()

        expected_total = n_producers * per_producer
        self.assertEqual(len(produced), expected_total)
        self.assertEqual(len(consumed), expected_total, "Must deliver every message exactly once (0 lost, 0 dup)")
        self.assertEqual(set(consumed), set(produced))

    def test_db_routing_handoff_and_dispatch(self) -> None:
        self.assertFalse((self.home / "registry.json").exists())
        matches = match_leads(self.home, query_text="修复 payment 结算问题", cwd="/repo/pay/sub")
        self.assertGreaterEqual(len(matches), 1)
        self.assertEqual(matches[0]["name"], "lead-a")
        self.assertGreaterEqual(matches[0]["score"], 70)

        compact = format_compact_directory(self.home, exclude_lead="lead-a")
        self.assertIn("`lead-b`", compact)
        self.assertNotIn("`lead-a`", compact)
        meta_dir = format_meta_directory(self.home, exclude_lead="meta-boss")
        self.assertIn("告警 0", meta_dir)

        # Intake + Handoff + Dispatch collision protection.
        r_in = intake(self.home, "https://github.com/org/pay/issues/500", "修复对账延迟")
        self.assertEqual(r_in["owner_lead"], "lead-a")

        r_coll = dispatch_to_lead(self.home, "meta-boss", "lead-b", "重复派单", ext_ref="github:org/pay#500")
        self.assertFalse(r_coll["ok"])
        self.assertTrue(r_coll["collision"])
        self.assertEqual(r_coll["owner_lead"], "lead-a")

        r_ho = handoff(self.home, "github:org/pay#500", "lead-a", "lead-b", note="交由前端联调")
        self.assertTrue(r_ho["ok"])
        self.assertEqual(r_ho["to_lead"], "lead-b")

        conn = open_db(self.home)
        try:
            self.assertEqual(get_active_task_by_ext_ref(conn, "github:org/pay#500")["lead_name"], "lead-b")
            self.assertIn("修复对账延迟", (self.home / "lead-b" / "state.md").read_text(encoding="utf-8"))
            self.assertNotIn("修复对账延迟", (self.home / "lead-a" / "state.md").read_text(encoding="utf-8"))
            self.assertTrue(any(e["type"] == "task_handed_off_out" for e in list_events(conn, "lead-a")))
            self.assertTrue(any(e["type"] == "task_handed_off_in" for e in list_events(conn, "lead-b")))
        finally:
            conn.close()


class TestPreToolUseHardGates(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "lead-a", scope="后端")
            upsert_instance(conn, self.home, "lead-b", scope="前端")
            upsert_instance(conn, self.home, "meta-boss", role="meta", scope="全局总管")
            claim_owner(conn, self.home, "lead-a", "sess-a-cur", harness="antigravity")
            bind_session(conn, self.home, "sess-a-old", "lead-a", harness="antigravity")
            claim_owner(conn, self.home, "lead-b", "sess-b-cur", harness="claude")
            claim_owner(conn, self.home, "meta-boss", "sess-meta-cur", harness="antigravity")
            self.task_a = create_task(
                conn, self.home, "lead-a", "处理工单 #777",
                code="T777", ext_ref="https://github.com/rayyyduan/dev-lead/issues/777",
            )
            (self.home / "preferences.md").write_text("# prefs\n", encoding="utf-8")
            (self.home / "lead-b" / "reports" / "T9.summary.md").write_text("summary\n", encoding="utf-8")
            (self.home / "lead-b" / "reports" / "T9.md").write_text("full report\n", encoding="utf-8")
        finally:
            conn.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_gate1_owner_mismatch(self) -> None:
        deny = evaluate_pre_tool_use(self.home, "sess-a-old", "antigravity", "write_to_file", {"TargetFile": "/tmp/ok.txt"})
        self.assertEqual(deny["decision"], "DENY")
        self.assertEqual(deny["rule"], "owner_mismatch")

        allow_read = evaluate_pre_tool_use(self.home, "sess-a-old", "antigravity", "view_file", {"AbsolutePath": "/tmp/ok.txt"})
        self.assertEqual(allow_read["decision"], "ALLOW")

        allow_owner = evaluate_pre_tool_use(self.home, "sess-a-cur", "antigravity", "write_to_file", {"TargetFile": "/tmp/ok.txt"})
        self.assertEqual(allow_owner["decision"], "ALLOW")

    def test_gate2_readonly_projection_and_db_protection(self) -> None:
        own_state = str(self.home / "lead-a" / "state.md")
        deny_state = evaluate_pre_tool_use(self.home, "sess-a-cur", "antigravity", "replace_file_content", {"TargetFile": own_state})
        self.assertEqual(deny_state["decision"], "DENY")
        self.assertEqual(deny_state["rule"], "readonly_projection")
        self.assertIn("core/cli.py", deny_state["reason"])

        # Shell redirection & sed -i to state.md must also be blocked, while shell cat on own state.md is allowed.
        for cmd in (f"echo hack >> {own_state}", f"sed -i 's/a/b/' {own_state}"):
            res = evaluate_pre_tool_use(self.home, "sess-a-cur", "antigravity", "run_command", {"CommandLine": cmd})
            self.assertEqual(res["decision"], "DENY", f"expected DENY for {cmd}")
            self.assertEqual(res["rule"], "readonly_projection")

        allow_cat_own = evaluate_pre_tool_use(
            self.home, "sess-a-cur", "antigravity", "run_command", {"CommandLine": f"cat {own_state}"},
        )
        self.assertEqual(allow_cat_own["decision"], "ALLOW")

        allow_read_own = evaluate_pre_tool_use(self.home, "sess-a-cur", "antigravity", "view_file", {"AbsolutePath": own_state})
        self.assertEqual(allow_read_own["decision"], "ALLOW")

        deny_db = evaluate_pre_tool_use(
            self.home, "sess-a-cur", "antigravity", "run_command",
            {"CommandLine": f"sqlite3 {self.home / 'dev-lead.db'} 'DELETE FROM tasks'"},
        )
        self.assertEqual(deny_db["decision"], "DENY")
        self.assertEqual(deny_db["rule"], "readonly_projection")

        # Unbound session must still be blocked from directly overwriting readonly-marked state.md.
        deny_unbound = evaluate_pre_tool_use(self.home, "", "antigravity", "write_to_file", {"TargetFile": own_state})
        self.assertEqual(deny_unbound["decision"], "DENY")
        self.assertEqual(deny_unbound["rule"], "readonly_projection")

    def test_gate3_cross_lead_isolation_and_exemptions(self) -> None:
        other_state = str(self.home / "lead-b" / "state.md")
        other_sum = str(self.home / "lead-b" / "reports" / "T9.summary.md")
        other_full = str(self.home / "lead-b" / "reports" / "T9.md")
        traversal = str(self.home / "lead-a" / ".." / "lead-b" / "state.md")
        prefs = str(self.home / "preferences.md")

        # Domain lead cannot read/write sibling, shell cat sibling, or traverse path.
        for tool, path in (("view_file", other_state), ("view_file", other_sum), ("view_file", traversal), ("write_to_file", other_sum)):
            res = evaluate_pre_tool_use(self.home, "sess-a-cur", "antigravity", tool, {"AbsolutePath": path})
            self.assertEqual(res["decision"], "DENY", f"expected DENY for {tool} {path}")
            self.assertEqual(res["rule"], "cross_lead_boundary")
        deny_shell_cat = evaluate_pre_tool_use(
            self.home, "sess-a-cur", "antigravity", "run_command", {"CommandLine": f"cat {other_state}"},
        )
        self.assertEqual(deny_shell_cat["decision"], "DENY")
        self.assertEqual(deny_shell_cat["rule"], "cross_lead_boundary")

        # preferences.md always allowed.
        self.assertEqual(evaluate_pre_tool_use(self.home, "sess-a-cur", "antigravity", "view_file", {"AbsolutePath": prefs})["decision"], "ALLOW")
        self.assertEqual(evaluate_pre_tool_use(self.home, "sess-a-cur", "antigravity", "write_to_file", {"TargetFile": prefs})["decision"], "ALLOW")

        # Meta-lead may ONLY read-only `reports/*.summary.md`, never state.md / full report / write.
        self.assertEqual(evaluate_pre_tool_use(self.home, "sess-meta-cur", "antigravity", "view_file", {"AbsolutePath": other_sum})["decision"], "ALLOW")
        self.assertEqual(evaluate_pre_tool_use(self.home, "sess-meta-cur", "antigravity", "view_file", {"AbsolutePath": other_state})["rule"], "cross_lead_boundary")
        self.assertEqual(evaluate_pre_tool_use(self.home, "sess-meta-cur", "antigravity", "view_file", {"AbsolutePath": other_full})["rule"], "cross_lead_boundary")
        self.assertEqual(evaluate_pre_tool_use(self.home, "sess-meta-cur", "antigravity", "write_to_file", {"TargetFile": other_sum})["rule"], "cross_lead_boundary")

    def test_gate4_active_ext_ref_anti_collision(self) -> None:
        # lead-b dispatching subagent for lead-a's active ext_ref (URL or shorthand) -> DENY!
        for prompt in (
            "Please fix https://github.com/rayyyduan/dev-lead/issues/777 now",
            "Investigate rayyyduan/dev-lead#777 root cause",
        ):
            res = evaluate_pre_tool_use(
                self.home, "sess-b-cur", "claude", "invoke_subagent",
                {"Subagents": [{"Role": "Fixer", "Prompt": prompt}]},
            )
            self.assertEqual(res["decision"], "DENY")
            self.assertEqual(res["rule"], "ext_ref_collision")
            self.assertEqual(res["owner_lead"], "lead-a")
            self.assertIn("handoff", res["reason"])

        # Owner lead-a itself is ALLOWED.
        self.assertEqual(
            evaluate_pre_tool_use(
                self.home, "sess-a-cur", "antigravity", "invoke_subagent",
                {"Prompt": "Continue fixing https://github.com/rayyyduan/dev-lead/issues/777"},
            )["decision"],
            "ALLOW",
        )

        # Explicit handoff CLI invocation is ALLOWED.
        self.assertEqual(
            evaluate_pre_tool_use(
                self.home, "sess-b-cur", "claude", "run_command",
                {"CommandLine": f"python3 core/cli.py --home {self.home} handoff --ext-ref github:rayyyduan/dev-lead#777 --from lead-a --to lead-b"},
            )["decision"],
            "ALLOW",
        )

        # After completion, lead-b is ALLOWED.
        conn = open_db(self.home)
        try:
            complete_task(conn, self.home, self.task_a["id"], status="done")
        finally:
            conn.close()
        self.assertEqual(
            evaluate_pre_tool_use(
                self.home, "sess-b-cur", "claude", "invoke_subagent",
                {"Prompt": "Revisit https://github.com/rayyyduan/dev-lead/issues/777"},
            )["decision"],
            "ALLOW",
        )

    def test_multi_client_tool_classification_and_gates(self) -> None:
        from core.gate import _classify_tool

        own_state = str(self.home / "lead-a" / "state.md")
        other_state = str(self.home / "lead-b" / "state.md")

        for shell_tool in ("PowerShell", "pwsh", "exec_command", "unified_exec"):
            self.assertEqual(_classify_tool(shell_tool, {}), (True, False, True), shell_tool)
            # Gate 1: stale owner blocked
            self.assertEqual(
                evaluate_pre_tool_use(self.home, "sess-a-old", "claude", shell_tool, {"command": "echo hi"})["rule"],
                "owner_mismatch",
            )
            # Gate 2: shell write to own state.md blocked; read-only inspection allowed
            key = "cmd" if shell_tool in ("exec_command", "unified_exec") else "command"
            write_cmd = f"Set-Content {own_state} hack" if shell_tool.lower() in ("powershell", "pwsh") else f"echo hack >> {own_state}"
            self.assertEqual(
                evaluate_pre_tool_use(self.home, "sess-a-cur", "codex", shell_tool, {key: write_cmd})["rule"],
                "readonly_projection",
            )
            read_cmd = f"Get-Content {own_state}" if shell_tool.lower() in ("powershell", "pwsh") else f"cat {own_state}"
            self.assertEqual(
                evaluate_pre_tool_use(self.home, "sess-a-cur", "codex", shell_tool, {key: read_cmd})["decision"],
                "ALLOW",
            )
            # Gate 3: cross-lead read blocked even for read-only shell command
            other_read = f"Get-Content {other_state}" if shell_tool.lower() in ("powershell", "pwsh") else f"cat {other_state}"
            self.assertEqual(
                evaluate_pre_tool_use(self.home, "sess-a-cur", "codex", shell_tool, {key: other_read})["rule"],
                "cross_lead_boundary",
            )

        other_sum = str(self.home / "lead-b" / "reports" / "T9.summary.md")
        for write_tool in ("StrReplace", "Delete"):
            self.assertEqual(_classify_tool(write_tool, {}), (True, False, False), write_tool)
            self.assertEqual(
                evaluate_pre_tool_use(self.home, "sess-a-old", "cursor", write_tool, {"path": "/tmp/a.py"})["rule"],
                "owner_mismatch",
            )
            self.assertEqual(
                evaluate_pre_tool_use(self.home, "sess-a-cur", "cursor", write_tool, {"path": own_state})["rule"],
                "readonly_projection",
            )
            self.assertEqual(
                evaluate_pre_tool_use(self.home, "sess-a-cur", "cursor", write_tool, {"path": other_sum})["rule"],
                "cross_lead_boundary",
            )


class TestCliEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, *args: str, stdin_text: str | None = None) -> dict:
        proc = subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"CLI failed: args={args}\nstdout={proc.stdout}\nstderr={proc.stderr}")
        return json.loads(proc.stdout)

    def test_cli_full_rpc_workflow_and_snapshot_contracts(self) -> None:
        self.assertTrue(self._run_cli("migrate")["ok"])
        self.assertTrue(
            self._run_cli(
                "instance", "upsert", "--name", "web", "--scope", "前端工作台",
                "--repo", "/repo/web", "--keyword", "panel,css", "--workspace", "/repo/web", "--monitor", "CI watch",
            )["ok"]
        )
        self.assertTrue(self._run_cli("instance", "upsert", "--name", "api", "--scope", "后端接口")["ok"])
        self.assertTrue(self._run_cli("instance", "claim-owner", "--name", "web", "--session-id", "conv-cli-01")["ok"])

        t_res = self._run_cli("task", "create", "--lead", "web", "--code", "T10", "--title", "重构工作台", "--agent-id", "ag-1", "--model-tier", "flash")
        self.assertTrue(t_res["ok"])
        d_res = self._run_cli(
            "decision", "create", "--lead", "web", "--decision-id", "P1", "--title", "是否发布 v0.5",
            "--body", "内核全绿", "--issue-id", "#15", "--issue-url", "https://github.com/org/repo/issues/15",
            "--options-json", json.dumps([{"label": "立即发布", "recommended": True}, {"label": "延后", "recommended": False}]),
        )
        self.assertTrue(d_res["ok"])

        # Verify /api/decisions contract compatibility.
        dec_snap = self._run_cli("decisions-snapshot", "--conversation-id", "conv-cli-01", "--panel-url", "http://127.0.0.1:9999/?token=t")
        for req_key in (
            "ok", "nowMs", "conversationId", "currentLead", "matchSource", "scope", "activeLeadFilter",
            "panelUrl", "instances", "decisions", "snoozedCount", "snoozedItems", "nextSnoozeUntilMs",
            "inFlightCount", "inFlightItems", "totalPendingAll", "otherInstancesPendingCount",
            "totalInProgress", "totalInProgressAll", "totalAlerts", "totalAlertsAll",
        ):
            self.assertIn(req_key, dec_snap, f"Missing /api/decisions key: {req_key}")
        self.assertEqual(dec_snap["currentLead"], "web")
        self.assertEqual(len(dec_snap["decisions"]), 1)
        self.assertEqual(dec_snap["decisions"][0]["issue"], {"id": "#15", "url": "https://github.com/org/repo/issues/15"})

        # Snooze & unsnooze via CLI.
        self.assertTrue(self._run_cli("decision-snooze", "--key", "web::P1", "--duration", "1h")["ok"])
        self.assertEqual(self._run_cli("decisions-snapshot", "--conversation-id", "conv-cli-01")["snoozedCount"], 1)
        self.assertEqual(self._run_cli("decision-snooze", "--key", "web::P1", "--unsnooze")["restoredCount"], 1)

        # Submit decision -> inFlight + inbox + audit event.
        sub = self._run_cli("decision-submit", "--key", "web::P1", "--option", "立即发布", "--delivery", "inbox_queued")
        self.assertTrue(sub["ok"] and sub["inboxId"])
        self.assertEqual(self._run_cli("decisions-snapshot", "--conversation-id", "conv-cli-01")["inFlightCount"], 1)
        self.assertEqual(self._run_cli("pending-ack-clear", "--key", "web::P1")["clearedCount"], 1)

        # Verify /api/overview contract compatibility.
        ov_snap = self._run_cli("overview-snapshot", "--conversation-id", "conv-cli-01")
        for req_key in (
            "ok", "nowMs", "conversationId", "currentLead", "matchSource", "scope", "activeLeadFilter",
            "instances", "totalInProgress", "totalInProgressAll", "totalMonitors", "totalMonitorsAll",
            "totalAlerts", "totalAlertsAll",
        ):
            self.assertIn(req_key, ov_snap, f"Missing /api/overview key: {req_key}")
        web_ov = ov_snap["instances"][0]
        self.assertEqual(web_ov["workspace"], "/repo/web")
        self.assertEqual(web_ov["monitors"], ["CI watch"])
        self.assertIn("health", web_ov)
        self.assertGreaterEqual(len(web_ov["recentEvents"]), 2)
        self.assertIsInstance(web_ov["recentEvents"][0]["ts"], int)

        # Intake -> Handoff -> Inbox drain -> Gate via CLI (including stdin JSON).
        in1 = self._run_cli("intake", "--ext-ref", "https://github.com/org/repo/issues/88", "--title", "紧急热修", "--target-lead", "web")
        in2 = self._run_cli("intake", "--ext-ref", "github:org/repo#88", "--title", "重复上报", "--target-lead", "api")
        self.assertFalse(in1["deduped"])
        self.assertTrue(in2["deduped"])
        self.assertEqual(in2["owner_lead"], "web")

        self.assertTrue(self._run_cli("handoff", "--ext-ref", "github:org/repo#88", "--from", "web", "--to", "api", "--note", "后端处理")["ok"])
        drained = self._run_cli("inbox-drain", "--lead", "api")
        self.assertEqual(drained["count"], 1)
        self.assertEqual(self._run_cli("inbox-drain", "--lead", "api")["count"], 0)

        gate_deny = self._run_cli(
            "gate", "--session-id", "conv-cli-01", "--harness", "antigravity", "--tool-name", "invoke_subagent",
            stdin_text=json.dumps({"Prompt": "Fix github:org/repo#88"}),
        )
        self.assertEqual(gate_deny["decision"], "DENY")
        self.assertEqual(gate_deny["rule"], "ext_ref_collision")

    def test_empty_home_pure_reads_never_create_db_or_rev(self) -> None:
        dec = build_decisions_snapshot(self.home)
        ov = build_overview_snapshot(self.home)
        self.assertTrue(dec["ok"] and dec["instances"] == [] and dec["decisions"] == [])
        self.assertTrue(ov["ok"] and ov["instances"] == [])
        self.assertFalse((self.home / "dev-lead.db").exists())
        self.assertFalse((self.home / ".rev").exists())


if __name__ == "__main__":
    unittest.main()
