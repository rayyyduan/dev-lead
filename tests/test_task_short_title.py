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

from core.mcp_server import DevLeadMCPServer
from core.schema import (
    CORE_DDL_STATEMENTS,
    HARD_KERNEL_DDL_STATEMENTS,
    INSTANCE_RULES_DDL_STATEMENTS,
    MEMORY_DDL_STATEMENTS,
    MESSAGE_CENTER_DDL_STATEMENTS,
    MIN_READER_SCHEMA_VERSION,
    PLUGIN_DDL_STATEMENTS,
    SCHEMA_VERSION,
    _V4_COLUMN_EXTENSIONS,
    _V6_COLUMN_EXTENSIONS,
    open_db,
)
from core.schema_extensions import apply_v7_ddl
from core.snapshots import build_overview_snapshot
from core.store import complete_task, create_task, get_task, update_task, upsert_instance
from core.task_titles import (
    MAX_SHORT_TITLE_CHARS,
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
        for _tbl, _col, alter_sql in _V4_COLUMN_EXTENSIONS:
            raw.execute(alter_sql)
        for tbl, col, alter_sql in _V6_COLUMN_EXTENSIONS:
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
        self.assertGreaterEqual(SCHEMA_VERSION, 8)
        self.assertEqual(MIN_READER_SCHEMA_VERSION, 1)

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
            conn_old = open_db(self.home, kernel_schema_version=old_ver)
            try:
                self.assertEqual(int(conn_old.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            finally:
                conn_old.close()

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


if __name__ == "__main__":
    unittest.main()
