"""Unit tests for T20: Schema v8 `tasks.short_title`, pure Markdown stripping, and structural summary-task join."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from runtime.mcp_server import DevLeadMCPServer
from core.schema import (
    CORE_DDL_STATEMENTS,
    HARD_KERNEL_DDL_STATEMENTS,
    INSTANCE_RULES_DDL_STATEMENTS,
    MEMORY_DDL_STATEMENTS,
    MESSAGE_CENTER_DDL_STATEMENTS,
    MIN_READER_SCHEMA_VERSION,
    PLUGIN_DDL_STATEMENTS,
    SCHEMA_VERSION,
    SchemaVersionError,
    _V4_COLUMN_EXTENSIONS,
    _V6_COLUMN_EXTENSIONS,
    open_db,
)
from core.schema_extensions import apply_v7_ddl
from runtime.snapshots import build_overview_snapshot
from core.store import complete_task, create_task, get_task, update_task, upsert_instance
from core.task_titles import (
    MAX_SHORT_TITLE_CHARS,
    build_unified_instance_tasks,
    enrich_recent_summaries,
    normalize_short_title,
    strip_markdown_inline,
)
from core.utils import DB_FILENAME, now_ms

REPO_ROOT = Path(__file__).resolve().parent.parent


def _build_v7_db(db_path: Path) -> None:
    """Create a realistic Schema v7 SQLite DB (without `tasks.short_title`) containing seed rows."""
    raw = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        raw.execute("PRAGMA foreign_keys=ON")
        raw.execute("PRAGMA journal_mode=WAL")
        for stmts in (
            CORE_DDL_STATEMENTS,
            PLUGIN_DDL_STATEMENTS,
            INSTANCE_RULES_DDL_STATEMENTS,
            HARD_KERNEL_DDL_STATEMENTS,
            MEMORY_DDL_STATEMENTS,
            MESSAGE_CENTER_DDL_STATEMENTS,
        ):
            for stmt in stmts:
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
                lifecycle_state TEXT NOT NULL DEFAULT 'running',
                queued INTEGER NOT NULL DEFAULT 0,
                task_type TEXT NOT NULL DEFAULT 'general',
                verification_level TEXT NOT NULL DEFAULT 'UNVERIFIED',
                agent_id TEXT NOT NULL DEFAULT '',
                model_tier TEXT NOT NULL DEFAULT '',
                summary_path TEXT NOT NULL DEFAULT '',
                depends_on_json TEXT NOT NULL DEFAULT '[]',
                sublines_json TEXT NOT NULL DEFAULT '[]',
                ext_ref TEXT,
                raw_text TEXT NOT NULL DEFAULT '',
                started_at_ms INTEGER,
                started_source TEXT NOT NULL DEFAULT '',
                created_at_ms INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL,
                completed_at_ms INTEGER
            )
            """
        )
        for tbl, col, alter_sql in (*_V4_COLUMN_EXTENSIONS, *_V6_COLUMN_EXTENSIONS):
            cols = {r[1] for r in raw.execute(f"PRAGMA table_info({tbl})").fetchall()}
            if col not in cols:
                raw.execute(alter_sql)
        apply_v7_ddl(raw)

        ts = now_ms()
        raw.execute(
            "INSERT INTO instances(name, role, scope, created_at_ms, updated_at_ms) "
            "VALUES ('lead-v7', 'lead', 'core', ?, ?)",
            (ts, ts),
        )
        raw.execute(
            "INSERT INTO tasks(id, lead_name, code, title, status, created_at_ms, updated_at_ms) "
            "VALUES ('t-legacy-1', 'lead-v7', 'T17', '排查并修复 Dev Lead 侧栏面板主体白屏问题', 'active', ?, ?)",
            (ts, ts),
        )
        raw.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES "
            "('schema_version', '7', ?), ('min_reader_schema_version', '1', ?), ('rev', '1', ?)",
            (ts, ts, ts),
        )
        raw.execute("PRAGMA user_version=7")
    finally:
        raw.close()


class TestSchemaV8AndShortTitle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-t20-")
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_v7_to_v8_idempotent_migration_and_backward_compat(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 12)
        self.assertEqual(MIN_READER_SCHEMA_VERSION, SCHEMA_VERSION)

        db_path = self.home / DB_FILENAME
        _build_v7_db(db_path)

        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            bak = self.home / f"{DB_FILENAME}.bak-v7"
            self.assertTrue(bak.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)

            cols = [r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()]
            self.assertIn("short_title", cols)
            task = get_task(conn, "t-legacy-1")
            self.assertIsNotNone(task)
            self.assertEqual(task["short_title"], "")
        finally:
            conn.close()

        # Reset user_version to 7 and re-open -> idempotent migration without data loss.
        raw = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            raw.execute("PRAGMA user_version=7")
        finally:
            raw.close()

        conn2 = open_db(self.home)
        try:
            self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            self.assertEqual(get_task(conn2, "t-legacy-1")["title"], "排查并修复 Dev Lead 侧栏面板主体白屏问题")
        finally:
            conn2.close()

        for old_ver in (1, 7):
            with self.assertRaises(SchemaVersionError):
                open_db(self.home, kernel_schema_version=old_ver)

    def test_store_cli_and_mcp_read_write_and_clear_short_title(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "demo")
            created = create_task(
                conn,
                self.home,
                "demo",
                "排查并修复 Dev Lead 侧栏面板主体白屏问题",
                code="T17",
                short_title="  侧栏面板白屏\n  ",
            )
            self.assertEqual(created["short_title"], "侧栏面板白屏")

            overlong = "A" * (MAX_SHORT_TITLE_CHARS + 12)
            updated = update_task(conn, self.home, created["id"], short_title=overlong)
            self.assertEqual(len(updated["short_title"]), MAX_SHORT_TITLE_CHARS)

            cleared = update_task(conn, self.home, created["id"], short_title="")
            self.assertEqual(cleared["short_title"], "")
        finally:
            conn.close()

        out_create = subprocess.check_output(
            [
                sys.executable,
                str(REPO_ROOT / "core" / "cli.py"),
                "--home",
                str(self.home),
                "task",
                "create",
                "--lead",
                "demo",
                "--code",
                "T20",
                "--title",
                "为每个任务与简报增加几字小标题",
                "--short-title",
                "任务小标题",
            ],
            text=True,
        )
        cli_task = json.loads(out_create)["task"]
        self.assertEqual(cli_task["short_title"], "任务小标题")

        out_update = subprocess.check_output(
            [
                sys.executable,
                str(REPO_ROOT / "core" / "cli.py"),
                "--home",
                str(self.home),
                "task",
                "update",
                "--task-id",
                cli_task["id"],
                "--short-title",
                "简报与任务小标题",
            ],
            text=True,
        )
        self.assertEqual(json.loads(out_update)["task"]["short_title"], "简报与任务小标题")

        out_clear = subprocess.check_output(
            [
                sys.executable,
                str(REPO_ROOT / "core" / "cli.py"),
                "--home",
                str(self.home),
                "task",
                "update",
                "--task-id",
                cli_task["id"],
                "--short-title",
                "",
            ],
            text=True,
        )
        self.assertEqual(json.loads(out_clear)["task"]["short_title"], "")

        mcp = DevLeadMCPServer(self.home, prefer_uds=False)
        cap = mcp.call_tool(
            "devlead_task_capture",
            {
                "lead": "demo",
                "code": "T21",
                "title": "重构异步消息中心重试策略与告警节流",
                "short_title": "消息重试节流",
            },
        )
        self.assertEqual(cap["task"]["short_title"], "消息重试节流")
        upd = mcp.call_tool("devlead_task_update", {"task_id": cap["task"]["id"], "short_title": "消息重试策略"})
        self.assertEqual(upd["task"]["short_title"], "消息重试策略")
        upd_clear = mcp.call_tool("devlead_task_update", {"task_id": cap["task"]["id"], "short_title": ""})
        self.assertEqual(upd_clear["task"]["short_title"], "")

    def test_normalize_and_strip_markdown_inline(self) -> None:
        self.assertEqual(normalize_short_title("  企微\n群聊\t回传  "), "企微 群聊 回传")
        self.assertEqual(normalize_short_title("   "), "")
        self.assertEqual(len(normalize_short_title("字" * 50)), MAX_SHORT_TITLE_CHARS)

        self.assertEqual(
            strip_markdown_inline("- **来源**：内部自建单 `3fa503a016` 见 [详报](reports/T17.md)"),
            "来源：内部自建单 3fa503a016 见 详报",
        )
        self.assertEqual(
            strip_markdown_inline("1. __重要__ 与 ~~旧方案~~ 以及 `feature/agent_sdk_v2`"),
            "重要 与 旧方案 以及 feature/agent_sdk_v2",
        )
        self.assertEqual(strip_markdown_inline("## > [ ] **标题** ![图](a.png)"), "标题 图")
        self.assertEqual(
            strip_markdown_inline("检查 feature/agent_sdk 与 foo_bar_baz 的依赖"),
            "检查 feature/agent_sdk 与 foo_bar_baz 的依赖",
        )
        self.assertEqual(strip_markdown_inline(""), "")

    def test_overview_snapshot_structural_join_and_no_title_mangling(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "core-lead")
            # Done task with explicit short_title + explicit summary_path
            t17 = create_task(
                conn,
                self.home,
                "core-lead",
                "排查并修复 Dev Lead 侧栏面板主体白屏问题",
                code="T17",
                short_title="侧栏面板白屏",
                summary_path="reports/T17-review.summary.md",
            )
            complete_task(conn, self.home, t17["id"], force=True)

            # Done task without short_title (legacy task)
            t36_9 = create_task(
                conn,
                self.home,
                "core-lead",
                "CNB #6908 PA 资料库附件蓝问号修复",
                code="T36-9",
            )
            complete_task(conn, self.home, t36_9["id"], force=True)

            # Active task WITHOUT short_title -> shortTitle MUST stay "" and title untouched
            create_task(
                conn,
                self.home,
                "core-lead",
                "实现+单测：第 5+6 行（相册视频预览与三态播放器）",
                code="T20",
            )
            # Active task WITH explicit short_title -> shortTitle returned verbatim
            create_task(
                conn,
                self.home,
                "core-lead",
                "自定义短标题完整描述非常长",
                code="T21",
                short_title="显式短标题",
            )
        finally:
            conn.close()

        reports_dir = self.home / "core-lead" / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        files_spec = [
            # Priority 1: exact summary_path match -> carries explicit short_title
            ("T17-review.summary.md", "Verdict: **APPROVE** | `TEST_VERIFIED`\n- 审查通过", 5000),
            # Priority 3: longest code prefix match (`T17-fix` -> `T17`)
            ("T17-fix.summary.md", "- **改动**：补齐经典脚本打包\n- 单测全绿", 4000),
            # Unmatched numeric sibling (`T36-8` MUST NOT bind to `T36-9`); has `# Heading` -> taskTitle from heading
            ("T36-8.summary.md", "# 独立复审结论\n- **结果**：全部 P1 已闭环", 3000),
            # Unmatched plain summary without heading -> shortTitle="" and taskTitle=None
            ("T99-orphan.summary.md", "- **来源**：[报告](https://example.com) `3fa503a016`", 2000),
        ]
        for fname, content, mtime_sec in files_spec:
            p = reports_dir / fname
            p.write_text(content, encoding="utf-8")
            os.utime(p, (mtime_sec, mtime_sec))
        (reports_dir / "T17-review.md").write_text("# 详报\n", encoding="utf-8")

        snap = build_overview_snapshot(self.home, scope_param="all")
        inst = next(i for i in snap["instances"] if i["name"] == "core-lead")

        # 1. inProgress: unset short_title stays "", title is NEVER sliced or mangled
        by_code = {t["code"]: t for t in inst["inProgress"]}
        self.assertEqual(by_code["T20"]["shortTitle"], "")
        self.assertEqual(by_code["T20"]["title"], "实现+单测：第 5+6 行（相册视频预览与三态播放器）")
        self.assertEqual(by_code["T21"]["shortTitle"], "显式短标题")

        # 2. recentSummaries structural enrichment & backward-compatible fields
        sums = {s["file"]: s for s in inst["recentSummaries"]}
        self.assertEqual(sums["T17-review.summary.md"]["shortTitle"], "侧栏面板白屏")
        self.assertEqual(sums["T17-review.summary.md"]["taskCode"], "T17")
        self.assertEqual(sums["T17-review.summary.md"]["taskTitle"], "排查并修复 Dev Lead 侧栏面板主体白屏问题")
        self.assertEqual(sums["T17-review.summary.md"]["cleanPreview"], "Verdict: APPROVE | TEST_VERIFIED")
        self.assertEqual(sums["T17-review.summary.md"]["reportFile"], "reports/T17-review.md")
        self.assertIn("**APPROVE**", sums["T17-review.summary.md"]["preview"])

        self.assertEqual(sums["T17-fix.summary.md"]["shortTitle"], "侧栏面板白屏")
        self.assertEqual(sums["T17-fix.summary.md"]["taskCode"], "T17")
        self.assertEqual(sums["T17-fix.summary.md"]["cleanPreview"], "改动：补齐经典脚本打包")

        # T36-8 MUST NOT cross-bind to T36-9; `# 独立复审结论` becomes taskTitle and next line becomes cleanPreview
        self.assertIsNone(sums["T36-8.summary.md"]["taskCode"])
        self.assertEqual(sums["T36-8.summary.md"]["shortTitle"], "")
        self.assertEqual(sums["T36-8.summary.md"]["taskTitle"], "独立复审结论")
        self.assertEqual(sums["T36-8.summary.md"]["cleanPreview"], "结果：全部 P1 已闭环")

        # Unmatched non-heading summary -> shortTitle="" and taskTitle=None
        self.assertIsNone(sums["T99-orphan.summary.md"]["taskCode"])
        self.assertEqual(sums["T99-orphan.summary.md"]["shortTitle"], "")
        self.assertIsNone(sums["T99-orphan.summary.md"]["taskTitle"])
        self.assertEqual(sums["T99-orphan.summary.md"]["cleanPreview"], "来源：报告 3fa503a016")

        # Direct call with conn=None degrades gracefully
        no_db = enrich_recent_summaries(
            None,
            "core-lead",
            [{"file": "T42.summary.md", "mtimeMs": 1, "preview": "# 侧栏卡片排版\n正文第二行", "reportFile": None}],
        )
        self.assertEqual(no_db[0]["shortTitle"], "")
        self.assertEqual(no_db[0]["taskTitle"], "侧栏卡片排版")
        self.assertEqual(no_db[0]["cleanPreview"], "正文第二行")

    def test_t21_unified_tasks_status_mapping_sorting_and_report_mounting(self) -> None:
        base_now = 1_770_000_000_000
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "core-lead")

            # 1. Active `planned`
            t_cap = create_task(
                conn, self.home, "core-lead", "收集用户反馈", code="T1",
                state="planned", created_at_ms=base_now - 3_600_000,
            )
            t_queued = create_task(
                conn, self.home, "core-lead", "排队等待执行", code="T2",
                state="planned", created_at_ms=base_now - 3_000_000,
            )

            # 2. Active `working`
            t_run = create_task(
                conn, self.home, "core-lead", "实现总览任务状态清单", code="T3",
                short_title="总览任务状态清单", state="working",
                agent_id="sub-1", model_tier="flash",
                started_at_ms=base_now - 60_000, created_at_ms=base_now - 60_000,
            )
            t_rev = create_task(
                conn, self.home, "core-lead", "复核权限策略", code="T4",
                state="working", agent_id="sub-2",
                started_at_ms=base_now - 45 * 60_000, created_at_ms=base_now - 45 * 60_000,
            )

            # 3. Active attention variants: ready_to_collect, needs_you, waiting, stalled, blocked
            t_ready = create_task(
                conn, self.home, "core-lead", "侧栏面板白屏修复", code="T5",
                state="working", agent_id="sub-3",
                summary_path="reports/T5-review.summary.md",
                started_at_ms=base_now - 180_000, created_at_ms=base_now - 180_000,
            )
            t_wait_dec = create_task(
                conn, self.home, "core-lead", "拍板目录结构方案", code="T6",
                state="working", created_at_ms=base_now - 240_000,
            )
            update_task(conn, self.home, t_wait_dec["id"], state="needs_you", allow_system_transition=True)
            t_wait_ext = create_task(
                conn, self.home, "core-lead", "等企微审批回调", code="T7",
                state="waiting", state_note="等企微审批回调", created_at_ms=base_now - 300_000,
            )
            t_stalled = create_task(
                conn, self.home, "core-lead", "长耗时同步任务", code="T8",
                state="working", agent_id="sub-4",
                started_at_ms=base_now - 40 * 60_000, created_at_ms=base_now - 40 * 60_000,
            )
            t_blocked = create_task(
                conn, self.home, "core-lead", "等待 T3 完成后的收尾", code="T9",
                state="planned", depends_on=["T3"], created_at_ms=base_now - 60_000,
            )

            # 4. Active older working task + 1 canceled + 6 done (> 5 terminal limit!)
            t_fail = create_task(
                conn, self.home, "core-lead", "打包脚本失败", code="T10",
                state="working", created_at_ms=base_now - 50_000,
            )
            t_cancel = create_task(
                conn, self.home, "core-lead", "作废的旧方案", code="T11",
                created_at_ms=base_now - 40_000,
            )
            complete_task(conn, self.home, t_cancel["id"], state="canceled", force=True)

            done_ids: list[str] = []
            for idx in range(1, 7):
                dt = create_task(
                    conn, self.home, "core-lead", f"历史已完成任务 {idx}", code=f"D{idx}",
                    created_at_ms=base_now - (20 - idx) * 60_000,
                )
                complete_task(conn, self.home, dt["id"], state="done", force=True)
                done_ids.append(dt["id"])

            # Pin deterministic updated_at_ms:
            # Make unresolved `failed` T10 OLDER than all 6 done tasks -> P1-1 regression: MUST NOT be evicted by 5-item terminal cap!
            # Top 5 true terminal (done/cancelled) by updated_at_ms DESC: D6, D5, D4, T11 (cancelled), D3 -> D1, D2 fall outside top 5
            terminal_ts = [
                (done_ids[5], base_now - 20_000),  # D6
                (done_ids[4], base_now - 30_000),  # D5
                (done_ids[3], base_now - 40_000),  # D4
                (t_cancel["id"], base_now - 50_000),
                (done_ids[2], base_now - 60_000),  # D3 (5th terminal -> kept)
                (done_ids[1], base_now - 70_000),  # D2 (outside top 5)
                (done_ids[0], base_now - 80_000),  # D1 (outside top 5)
                (t_fail["id"], base_now - 90_000),  # T10 (older than all 6 done tasks, still active -> MUST be kept!)
            ]
            for tid, ts in terminal_ts:
                conn.execute("UPDATE tasks SET updated_at_ms = ? WHERE id = ?", (ts, tid))
            conn.commit()
        finally:
            conn.close()

        reports_dir = self.home / "core-lead" / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)

        # Mount reports:
        # - T5 (active ready_to_collect): 2 reports (impl + review)
        # - D6 (in top-5 terminal): 1 report with companion .md
        # - D1 (historical done outside top-5): 1 report -> MUST NOT leak into orphanSummaries!
        # - 5 truly orphan summaries -> orphanSummaries capped at 4
        report_specs = [
            ("T5-review.summary.md", "# 复核结论\n- **通过**：全部单测绿灯", (base_now - 5_000) / 1000, True),
            ("T5-impl.summary.md", "- **实现**：补齐经典脚本打包", (base_now - 15_000) / 1000, True),
            ("D6.summary.md", "- **验收**：历史交付报告", (base_now - 25_000) / 1000, True),
            ("D1.summary.md", "- **旧报告**：归属老任务 D1", (base_now - 35_000) / 1000, False),
            ("ORPHAN-1.summary.md", "# 独立巡检 1\n- 无对应任务", (base_now - 1_000) / 1000, True),
            ("ORPHAN-2.summary.md", "- 独立报告 2", (base_now - 2_000) / 1000, False),
            ("ORPHAN-3.summary.md", "- 独立报告 3", (base_now - 3_000) / 1000, False),
            ("ORPHAN-4.summary.md", "- 独立报告 4", (base_now - 4_000) / 1000, False),
            ("ORPHAN-5.summary.md", "- 独立报告 5", (base_now - 6_000) / 1000, False),
        ]
        for fname, body, mtime_s, with_md in report_specs:
            p = reports_dir / fname
            p.write_text(body, encoding="utf-8")
            os.utime(p, (mtime_s, mtime_s))
            if with_md:
                base = fname[:-len(".summary.md")]
                (reports_dir / f"{base}.md").write_text(f"# {base}\n", encoding="utf-8")

        snap = build_overview_snapshot(self.home, scope_param="all", now_ms_val=base_now)
        inst = next(i for i in snap["instances"] if i["name"] == "core-lead")

        # Historical completedTaskCount counts all 6 done tasks (excluding failed/cancelled)
        self.assertEqual(inst["completedTaskCount"], 6)

        tasks = inst["tasks"]
        by_code = {t["taskId"]: t for t in tasks}

        # Inclusion scope: 10 active (including older unresolved failed T10) + 5 most recent true terminal = 15 tasks (D1..D2 excluded)
        self.assertEqual(len(tasks), 15)
        for excluded in ("D1", "D2"):
            self.assertNotIn(excluded, by_code)
        for included in ("T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8", "T9", "T10", "T11", "D3", "D4", "D5", "D6"):
            self.assertIn(included, by_code)

        # Verify all 6 authoritative states (`needs_you`/`working`/`waiting`/`planned`/`done`/`canceled`) & light badges
        self.assertEqual(
            (by_code["T1"]["state"], by_code["T1"]["displayStatus"], by_code["T1"]["displayStatusLabel"], by_code["T1"]["displayStatusTone"]),
            ("planned", "planned", "待办", "muted"),
        )
        self.assertEqual(
            (by_code["T2"]["state"], by_code["T2"]["displayStatus"], by_code["T2"]["displayStatusLabel"], by_code["T2"]["displayStatusTone"]),
            ("planned", "planned", "待办", "muted"),
        )
        self.assertEqual(
            (by_code["T3"]["state"], by_code["T3"]["displayStatus"], by_code["T3"]["displayStatusLabel"], by_code["T3"]["displayStatusTone"]),
            ("working", "working", "进行中", "active"),
        )
        self.assertEqual(by_code["T3"]["title"], "总览任务状态清单")
        self.assertEqual(by_code["T3"]["fullTitle"], "实现总览任务状态清单")
        self.assertEqual(by_code["T3"]["modelTier"], "flash")
        self.assertNotIn("sublines", by_code["T3"])
        # M3: task stays in authoritative `working` state; >25m without summary adds light badge `疑似停滞`
        self.assertEqual(
            (by_code["T4"]["state"], by_code["T4"]["displayStatusLabel"], by_code["T4"]["displayStatusTone"], by_code["T4"]["displayStatusDetail"]),
            ("working", "进行中", "active", "疑似停滞"),
        )
        self.assertIsNone(by_code["T4"]["fullTitle"])

        self.assertEqual(
            (by_code["T5"]["state"], by_code["T5"]["displayStatusLabel"], by_code["T5"]["displayStatusTone"], by_code["T5"]["displayStatusDetail"]),
            ("working", "进行中", "active", "待核收"),
        )
        self.assertEqual(
            (by_code["T6"]["state"], by_code["T6"]["displayStatusLabel"], by_code["T6"]["displayStatusTone"]),
            ("needs_you", "待拍板", "amber"),
        )
        self.assertEqual(
            (by_code["T7"]["state"], by_code["T7"]["displayStatusLabel"], by_code["T7"]["displayStatusTone"]),
            ("waiting", "等待中", "amber"),
        )
        self.assertEqual(
            (by_code["T8"]["state"], by_code["T8"]["displayStatusLabel"], by_code["T8"]["displayStatusDetail"]),
            ("working", "进行中", "疑似停滞"),
        )
        self.assertEqual(
            (by_code["T9"]["state"], by_code["T9"]["displayStatusLabel"], by_code["T9"]["displayStatusDetail"]),
            ("planned", "待办", "等 T3"),
        )
        # Schema v11: removed legacy `failed` normalizes to `working` (active, never evicted by 5-item terminal cap).
        self.assertEqual(
            (by_code["T10"]["state"], by_code["T10"]["displayStatusLabel"], by_code["T10"]["displayStatusTone"]),
            ("working", "进行中", "active"),
        )
        self.assertEqual(
            (by_code["D6"]["state"], by_code["D6"]["displayStatusLabel"], by_code["D6"]["displayStatusTone"]),
            ("done", "已完成", "done"),
        )
        self.assertEqual(
            (by_code["T11"]["state"], by_code["T11"]["displayStatusLabel"], by_code["T11"]["displayStatusTone"]),
            ("canceled", "已取消", "muted"),
        )

        # Sorting group order: needs_you -> working -> waiting -> planned -> done -> canceled
        order_rank = {"needs_you": 0, "working": 1, "waiting": 2, "planned": 3, "done": 4, "canceled": 5}
        ranks = [order_rank[t["state"]] for t in tasks]
        self.assertEqual(ranks, sorted(ranks))

        # Report mounting on T5 (2 reports sorted mtimeMs DESC) & D6 (1 report)
        self.assertEqual([r["file"] for r in by_code["T5"]["reports"]], ["T5-review.summary.md", "T5-impl.summary.md"])
        self.assertEqual(by_code["T5"]["latestSummary"]["file"], "T5-review.summary.md")
        self.assertEqual(by_code["T5"]["latestSummary"]["reportFile"], "reports/T5-review.md")
        self.assertEqual(by_code["T5"]["latestSummary"]["cleanPreview"], "通过：全部单测绿灯")
        self.assertEqual(by_code["T5"]["summaryFile"], "reports/T5-review.summary.md")
        self.assertEqual(by_code["D6"]["latestSummary"]["file"], "D6.summary.md")
        self.assertEqual(by_code["D6"]["summaryFile"], "reports/D6.summary.md")

        # Orphan summaries: D1.summary.md MUST NOT appear (owned by historical task D1); capped at 4 newest orphans
        orphan_files = [o["file"] for o in inst["orphanSummaries"]]
        self.assertNotIn("D1.summary.md", orphan_files)
        self.assertEqual(orphan_files, ["ORPHAN-1.summary.md", "ORPHAN-2.summary.md", "ORPHAN-3.summary.md", "ORPHAN-4.summary.md"])
        self.assertEqual(inst["orphanSummaries"][0]["taskTitle"], "独立巡检 1")

        # Legacy fields still preserved
        self.assertIn("inProgress", inst)
        self.assertIn("recentSummaries", inst)
        self.assertEqual(len(inst["recentSummaries"]), 4)

        # P1-1 edge: active task dict omitting `status` key MUST still be included (not dropped)
        missing_status_view = build_unified_instance_tasks(
            [{"id": "t-nostatus", "code": "T99", "title": "缺省 status 的活跃任务", "updated_at_ms": base_now}],
            [],
            [],
        )
        self.assertEqual(len(missing_status_view["tasks"]), 1)
        self.assertEqual(missing_status_view["tasks"][0]["state"], "working")
        self.assertEqual(missing_status_view["tasks"][0]["displayStatus"], "working")


if __name__ == "__main__":
    unittest.main()
