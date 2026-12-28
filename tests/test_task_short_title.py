"""Unit tests for T20: Schema v8 `tasks.short_title`, short-title derivation, Markdown stripping, and overview enrichment."""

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
    derive_short_title,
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

        # Reset user_version to 7 and re-open -> idempotent migration without error or data loss.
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

        # Older v1 and v7 readers remain compatible because MIN_READER_SCHEMA_VERSION == 1.
        for old_ver in (1, 7):
            conn_old = open_db(self.home, kernel_schema_version=old_ver)
            try:
                self.assertEqual(int(conn_old.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            finally:
                conn_old.close()

    def test_store_cli_and_mcp_read_write_short_title(self) -> None:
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

        # CLI create & update with --short-title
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
                "为每个任务与简报增加几字小标题（显式字段 + 自动提炼）",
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

        # CLI --short-title "" clears explicit override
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

        # MCP devlead_task_capture & devlead_task_update with short_title + clearing override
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
        upd = mcp.call_tool(
            "devlead_task_update",
            {"task_id": cap["task"]["id"], "short_title": "消息重试策略"},
        )
        self.assertEqual(upd["task"]["short_title"], "消息重试策略")
        upd_clear = mcp.call_tool(
            "devlead_task_update",
            {"task_id": cap["task"]["id"], "short_title": ""},
        )
        self.assertEqual(upd_clear["task"]["short_title"], "")

    def test_derive_short_title_edge_cases(self) -> None:
        # 1. Explicit short_title always wins
        self.assertEqual(
            derive_short_title("非常长的完整任务描述", short_title="  自定义小标题  "),
            "自定义小标题",
        )
        # 2. Prefix + paren + filler cleanup
        self.assertEqual(
            derive_short_title("排查并修复 Dev Lead 侧栏面板主体白屏问题"),
            "Dev Lead 侧栏面板主体白屏",
        )
        self.assertEqual(
            derive_short_title("支持企微群聊入站保真回传原群（兼容单聊，来源大总管 req-123）"),
            "企微群聊入站保真回传原群",
        )
        self.assertEqual(
            derive_short_title("实施 CNB 7067 引用卡片 UI 刷新、Shiply 开关、Debug 展厅页与全套单测"),
            "CNB 7067 引用卡片 UI 刷新",
        )
        self.assertEqual(
            derive_short_title("刷新 Dev Lead 面板 UI 文字对比度与阅读清晰度（暗/亮双主题）"),
            "Dev Lead 面板 UI 文字对比度",
        )
        self.assertEqual(
            derive_short_title("按仓内规范重写 CNB #7038 客观问题描述与标签"),
            "重写 CNB #7038 客观问题描述",
        )
        # 3. Scope locator & long filesystem path compression (never swallow core subject)
        self.assertEqual(
            derive_short_title("盘点 feature/agent_sdk 下的 Agent SDK 层级设计与依赖结构"),
            "Agent SDK 层级设计与依赖结构",
        )
        self.assertEqual(
            derive_short_title("检查 /Users/rayyyduan/Documents/UGit/dev-lead/core/schema.py 迁移逻辑"),
            "schema.py 迁移逻辑",
        )
        # 4. P1-1 prefix-stripping guard: never mangle compound headers or inflected nouns
        self.assertEqual(
            derive_short_title("实现+单测：第 5+6 行（相册视频预览 Ardot 41207:3 三态播放器）"),
            "第 5+6 行 相册视频预览…",
        )
        self.assertEqual(derive_short_title("修复与验证登录态刷新异常"), "修复与验证登录态刷新异常")
        self.assertEqual(derive_short_title("优化/重构渲染管道"), "优化/重构渲染管道")
        self.assertEqual(derive_short_title("支持率统计报表"), "支持率统计报表")
        self.assertEqual(derive_short_title("完成度看板升级"), "完成度看板升级")
        self.assertEqual(derive_short_title("升级方案评审"), "升级方案评审")
        # 5. P2-4 soft tolerance avoids cutting trailing char on 12.5-13.5 full sentences; true truncation appends `…`
        self.assertEqual(derive_short_title("CNB #7028 上传手机文件失败"), "CNB #7028 上传手机文件失败")
        self.assertEqual(derive_short_title("微信输入法冷启首次弹出延迟"), "微信输入法冷启首次弹出延迟")
        cargo = derive_short_title("CargoKit Android Debug 重复编 Rust 根治与改前改后 A/B 实测")
        self.assertTrue(cargo.endswith("…"))
        self.assertNotIn("重…", cargo)
        # 6. Short title where stripping prefix would leave too little keeps readable text
        self.assertEqual(derive_short_title("修复 Bug"), "修复 Bug")
        # 7. Empty/whitespace safe
        self.assertEqual(derive_short_title("   "), "")
        # 8. Single ultra-long underscored ASCII token truncates with `…` and zero trailing `_` or `/`
        long_tok = derive_short_title("a_b_c_d_e_f_g_h_i_j_k_l_m_n_o_p_q")
        self.assertTrue(long_tok.endswith("…"))
        self.assertFalse(long_tok[:-1].endswith(("_", "/")))
        # 9. Normalization clips at MAX_SHORT_TITLE_CHARS
        self.assertEqual(len(normalize_short_title("字" * 50)), MAX_SHORT_TITLE_CHARS)

    def test_strip_markdown_inline(self) -> None:
        self.assertEqual(
            strip_markdown_inline("- **来源**：内部自建单 `3fa503a016` 见 [详报](reports/T17.md)"),
            "来源：内部自建单 3fa503a016 见 详报",
        )
        self.assertEqual(
            strip_markdown_inline("1. __重要__ 与 ~~旧方案~~ 以及 `feature/agent_sdk_v2`"),
            "重要 与 旧方案 以及 feature/agent_sdk_v2",
        )
        self.assertEqual(
            strip_markdown_inline("## > [ ] **标题** ![图](a.png)"),
            "标题 图",
        )
        # Must NOT strip underscores inside identifiers
        self.assertEqual(
            strip_markdown_inline("检查 feature/agent_sdk 与 foo_bar_baz 的依赖"),
            "检查 feature/agent_sdk 与 foo_bar_baz 的依赖",
        )

    def test_overview_snapshot_in_progress_and_summary_enrichment(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "core-lead")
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

            t18 = create_task(
                conn,
                self.home,
                "core-lead",
                "修复登录态刷新异常问题",
                code="T18",
                short_title="登录态修复",
            )
            complete_task(conn, self.home, t18["id"], force=True)

            t25 = create_task(
                conn,
                self.home,
                "core-lead",
                "按仓内规范重写 CNB #7038 客观问题描述与标签",
                code="T25-1",
            )
            complete_task(conn, self.home, t25["id"], force=True)

            create_task(
                conn,
                self.home,
                "core-lead",
                "实施 CNB 7067 引用卡片 UI 刷新、Shiply 开关与单测",
                code="T20",
            )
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
            # Exact summary_path match + stage suffix `review` -> `侧栏面板白屏 · 审查`
            ("T17-review.summary.md", "Verdict: **APPROVE** | `TEST_VERIFIED`\n- 审查通过", 5000),
            # Prefix match + duplicate stage word avoided (`登录态修复` already contains `修复`)
            ("T18-fix.summary.md", "- **改动**：补齐 token 刷新锁\n- 单测全绿", 4000),
            # Exact code match (`t25-1` case-insensitive) + sibling code prefix (`T25-check` -> `T25-1`)
            ("T25-check.summary.md", "- **来源**：内部自建单 `3fa503a016`\n- 核查完成", 3000),
            # Orphan summary without matching task -> skips `Verdict:` boilerplate and extracts heading/subject
            ("T99-orphan.summary.md", "Verdict: APPROVE\n- **结论**：[相册下拉动画](https://example.com) 零闪烁", 2000),
        ]
        for fname, content, mtime_sec in files_spec:
            p = reports_dir / fname
            p.write_text(content, encoding="utf-8")
            os.utime(p, (mtime_sec, mtime_sec))
            # Add matching full report for T17-review
            if fname == "T17-review.summary.md":
                (reports_dir / "T17-review.md").write_text("# 详报\n", encoding="utf-8")

        snap = build_overview_snapshot(self.home, scope_param="all")
        inst = next(i for i in snap["instances"] if i["name"] == "core-lead")

        # 1. inProgress[].shortTitle
        by_code = {t["code"]: t for t in inst["inProgress"]}
        self.assertEqual(by_code["T20"]["shortTitle"], "CNB 7067 引用卡片 UI 刷新")
        self.assertEqual(by_code["T21"]["shortTitle"], "显式短标题")

        # 2. recentSummaries enrichment & backward-compatible fields
        sums = {s["file"]: s for s in inst["recentSummaries"]}
        self.assertEqual(sums["T17-review.summary.md"]["shortTitle"], "侧栏面板白屏 · 审查")
        self.assertEqual(sums["T17-review.summary.md"]["taskCode"], "T17")
        self.assertEqual(sums["T17-review.summary.md"]["taskTitle"], "排查并修复 Dev Lead 侧栏面板主体白屏问题")
        self.assertEqual(sums["T17-review.summary.md"]["cleanPreview"], "Verdict: APPROVE | TEST_VERIFIED")
        self.assertEqual(sums["T17-review.summary.md"]["reportFile"], "reports/T17-review.md")
        self.assertIn("**APPROVE**", sums["T17-review.summary.md"]["preview"])

        # Avoid duplicate `修复 · 修复`
        self.assertEqual(sums["T18-fix.summary.md"]["shortTitle"], "登录态修复")
        self.assertEqual(sums["T18-fix.summary.md"]["taskCode"], "T18")
        self.assertEqual(sums["T18-fix.summary.md"]["cleanPreview"], "改动：补齐 token 刷新锁")

        # Sibling code match (`T25-check` -> `T25-1`) with `核查` suffix
        self.assertEqual(sums["T25-check.summary.md"]["shortTitle"], "重写 CNB #7038 客观问题描述 · 核查")
        self.assertEqual(sums["T25-check.summary.md"]["taskCode"], "T25-1")
        self.assertEqual(sums["T25-check.summary.md"]["cleanPreview"], "来源：内部自建单 3fa503a016")

        # Orphan summary fallback (skips `Verdict:`, strips link & `结论：`)
        self.assertIsNone(sums["T99-orphan.summary.md"]["taskCode"])
        self.assertIsNone(sums["T99-orphan.summary.md"]["taskTitle"])
        self.assertEqual(sums["T99-orphan.summary.md"]["shortTitle"], "相册下拉动画 零闪烁")
        self.assertEqual(sums["T99-orphan.summary.md"]["cleanPreview"], "Verdict: APPROVE")

        # Direct call with conn=None degrades gracefully & skips bare branch-only line for human subject
        no_db = enrich_recent_summaries(
            None,
            self.home,
            "core-lead",
            [
                {"file": "T42-ui-polish.summary.md", "mtimeMs": 2, "preview": "# 侧栏卡片排版\n正文第二行", "reportFile": None},
                {"file": "T43.summary.md", "mtimeMs": 1, "preview": "feature/agent_sdk\n- **横向分包干净、红线守住**：验证通过", "reportFile": None},
            ],
        )
        self.assertEqual(no_db[0]["shortTitle"], "侧栏卡片排版")
        self.assertEqual(no_db[0]["cleanPreview"], "正文第二行")
        self.assertEqual(no_db[1]["shortTitle"], "横向分包干净、红线守住")

    def test_no_cross_bind_numeric_siblings_and_middle_stage_token(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "review-lead")
            # Only sibling T36-9 exists (no T36 and no T36-8) -> T36-8 MUST NOT bind to T36-9!
            t36_9 = create_task(conn, self.home, "review-lead", "PA 资料库附件发单", code="T36-9")
            complete_task(conn, self.home, t36_9["id"], force=True)

            # Parent T50 exists -> T50-2 IS allowed to match parent T50.
            t50 = create_task(conn, self.home, "review-lead", "输入框键盘联动治理", code="T50")
            complete_task(conn, self.home, t50["id"], force=True)

            # Middle stage token (`T22-review-f3-spec` -> `T22-f3-fix` with ` · 审查`).
            t22_fix = create_task(conn, self.home, "review-lead", "Wave F3 终审双轴修复", code="T22-f3-fix")
            complete_task(conn, self.home, t22_fix["id"], force=True)

            enriched = enrich_recent_summaries(
                conn,
                self.home,
                "review-lead",
                [
                    {"file": "T36-8.summary.md", "mtimeMs": 300, "preview": "结论：独立复审通过，全部 P1 已闭环", "reportFile": None},
                    {"file": "T50-2.summary.md", "mtimeMs": 200, "preview": "- 键盘复现视频就绪", "reportFile": None},
                    {"file": "T22-review-f3-spec.summary.md", "mtimeMs": 100, "preview": "Verdict: REQUEST_CHANGES", "reportFile": None},
                ],
            )
        finally:
            conn.close()

        by_file = {item["file"]: item for item in enriched}
        self.assertIsNone(by_file["T36-8.summary.md"]["taskCode"])
        self.assertEqual(by_file["T36-8.summary.md"]["shortTitle"], "独立复审通过，全部 P1 已闭环")

        self.assertEqual(by_file["T50-2.summary.md"]["taskCode"], "T50")
        self.assertEqual(by_file["T50-2.summary.md"]["shortTitle"], "输入框键盘联动治理")

        self.assertEqual(by_file["T22-review-f3-spec.summary.md"]["taskCode"], "T22-f3-fix")
        self.assertEqual(by_file["T22-review-f3-spec.summary.md"]["shortTitle"], "Wave F3 终审双轴修复 · 审查")


if __name__ == "__main__":
    unittest.main()
