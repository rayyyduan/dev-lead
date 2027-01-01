"""W5 tests: Schema v5 structured memory, CJK/EN FTS5 recall (>=90%), token cap, and 100k/50k scale benchmarks."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core.context_builder import build_recovery_context, estimate_tokens  # noqa: E402
from core.errors import ERROR_INVALID_ARGS, KernelError  # noqa: E402
from core.memory import (  # noqa: E402
    add_memory,
    distill_task_memory,
    get_memory,
    list_memories,
    promote_memory,
    reject_memory,
    search_memories,
    supersede_memory,
    tokenize_for_fts,
)
from core.schema import (  # noqa: E402
    CORE_DDL_STATEMENTS,
    HARD_KERNEL_DDL_STATEMENTS,
    INSTANCE_RULES_DDL_STATEMENTS,
    MIN_READER_SCHEMA_VERSION,
    PLUGIN_DDL_STATEMENTS,
    SCHEMA_VERSION,
    SchemaVersionError,
    _V4_COLUMN_EXTENSIONS,
    open_db,
)
from core.store import create_task, list_outbox_events, list_tasks, upsert_instance  # noqa: E402
from core.task_state import ACTIVE_TASK_STATES  # noqa: E402

CLI_PATH = REPO_ROOT / "runtime" / "cli.py"


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


class TestStructuredMemoryAndFTS5(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dlw5-mem-")
        self.home = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_schema_v5_idempotent_migration_hot_backup_and_v1_compat(self) -> None:
        # Build a Schema v4 DB first.
        db_path = self.home / core.DB_FILENAME
        raw = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            for stmt in CORE_DDL_STATEMENTS + PLUGIN_DDL_STATEMENTS + INSTANCE_RULES_DDL_STATEMENTS + HARD_KERNEL_DDL_STATEMENTS:
                raw.execute(stmt)
            for tbl, col, alter_sql in _V4_COLUMN_EXTENSIONS:
                existing_cols = {r[1] for r in raw.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if col not in existing_cols:
                    raw.execute(alter_sql)
            raw.execute("PRAGMA user_version=4")
            ts = 1_766_800_000_000
            raw.execute(
                "INSERT INTO instances(name, role, scope, created_at_ms, updated_at_ms) VALUES ('work', 'lead', 'core', ?, ?)",
                (ts, ts),
            )
            raw.execute(
                "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES ('min_reader_schema_version', '1', ?)",
                (ts,),
            )
        finally:
            raw.close()

        conn = open_db(self.home)
        try:
            self.assertGreaterEqual(SCHEMA_VERSION, 12)
            self.assertEqual(MIN_READER_SCHEMA_VERSION, SCHEMA_VERSION)
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertIn("memories", tables)
            self.assertIn("memories_fts", tables)
        finally:
            conn.close()

        bak = self.home / f"{core.DB_FILENAME}.bak-v4"
        self.assertTrue(bak.is_file())
        if os.name != "nt":
            self.assertEqual(bak.stat().st_mode & 0o777, 0o600)

        # Idempotent re-migration when user_version is set back to 4.
        raw2 = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            raw2.execute("PRAGMA user_version=4")
        finally:
            raw2.close()
        conn2 = open_db(self.home)
        try:
            self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
        finally:
            conn2.close()

        # Zero backward-compat: outdated v1 reader is rejected fail-closed.
        with self.assertRaises(SchemaVersionError):
            open_db(self.home, kernel_schema_version=1)

    def test_source_ref_required_and_supersede_and_token_budget(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "core-lead", scope="核心控制面")

            # Empty source_ref must be rejected with INVALID_ARGS.
            with self.assertRaises(KernelError) as ctx:
                add_memory(
                    conn,
                    home=self.home,
                    lead_name="core-lead",
                    kind="lesson",
                    title="缺少来源的记忆",
                    content="不应该允许写入",
                    source_ref="   ",
                )
            self.assertEqual(ctx.exception.error_code, ERROR_INVALID_ARGS)

            # CLI rejection with INVALID_ARGS as well.
            bad_cli = self._run_cli(
                "memory", "add", "--lead", "core-lead", "--kind", "lesson",
                "--title", "无来源", "--content", "应被拒", "--source-ref", "",
            )
            self.assertNotEqual(bad_cli.returncode, 0)
            self.assertEqual(json.loads(bad_cli.stderr)["errorCode"], ERROR_INVALID_ARGS)

            # Explicit privacy domain respected on outbox_events.
            old = add_memory(
                conn,
                home=self.home,
                scope="lead",
                lead_name="core-lead",
                kind="decision",
                title="Hook 冷启动优化方案（旧版）",
                content="旧方案打算用常驻 Python HTTP 服务加速 PreToolUse，暂未采用 Go 原生二进制。",
                source_ref="adr:0003",
                tags=["hook", "冷启动"],
                domain="local_only",
                now_ms_val=1_766_800_000_000,
            )
            outbox_rows = list_outbox_events(conn, domain="local_only")
            self.assertTrue(any(ev["entity_type"] == "memory" and ev["entity_id"] == old["id"] for ev in outbox_rows))

            # Supersede atomically: old becomes superseded, new ranks first in default recall.
            sup = supersede_memory(
                conn,
                old["id"],
                home=self.home,
                title="Hook 冷启动优化方案（最终版）",
                content="最终采用本地 UDS 常驻控制面 + Go 原生二进制 dev-lead-hook，实现 PreToolUse P95 小于 10ms，停服自动回退 Python。",
                source_ref="adr:0007",
                tags=["hook", "冷启动", "go", "uds"],
                now_ms_val=1_766_800_010_000,
            )
            self.assertEqual(sup["old"]["status"], "superseded")
            self.assertEqual(sup["old"]["superseded_by"], sup["new"]["id"])
            self.assertEqual(get_memory(conn, old["id"])["status"], "superseded")

            res_default = search_memories(conn, "冷启动 Hook", lead_name="core-lead", limit=5)
            ids_default = [item["id"] for item in res_default["items"]]
            self.assertIn(sup["new"]["id"], ids_default)
            self.assertNotIn(old["id"], ids_default)
            self.assertEqual(ids_default[0], sup["new"]["id"])

            res_with_sup = search_memories(conn, "冷启动 Hook", lead_name="core-lead", limit=5, include_superseded=True)
            ids_all = [item["id"] for item in res_with_sup["items"]]
            self.assertIn(sup["new"]["id"], ids_all)
            self.assertIn(old["id"], ids_all)

            # Expired memory is excluded from default search.
            add_memory(
                conn,
                home=self.home,
                scope="lead",
                lead_name="core-lead",
                kind="env_change",
                title="临时测试机维护窗口冷启动异常",
                content="已过期的维护窗口记录。",
                source_ref="ops:maint-1",
                valid_until_ms=1_766_700_000_000,
                now_ms_val=1_766_600_000_000,
            )
            res_exp = search_memories(conn, "维护窗口", lead_name="core-lead", now_ms_val=1_766_800_020_000)
            self.assertEqual(res_exp["count"], 0)

            # Hard <= 500 token budget enforcement even with very long matched memories.
            for idx in range(8):
                add_memory(
                    conn,
                    home=self.home,
                    scope="lead",
                    lead_name="core-lead",
                    kind="lesson",
                    title=f"大规模超长预算测试记忆 #{idx}",
                    content=("这是一段用于测试硬控 500 Token 召回预算的超长复盘正文内容，包含关键字超长预算。" * 18),
                    source_ref=f"report:budget-{idx}",
                    max_tokens=1000,
                )
            budget_res = search_memories(conn, "超长预算", lead_name="core-lead", limit=8, token_budget=500)
            self.assertGreaterEqual(budget_res["count"], 1)
            self.assertLessEqual(budget_res["estimatedTokens"], 500)
            self.assertLessEqual(estimate_tokens(budget_res["text"]), 500)
            self.assertTrue(budget_res["truncated"])

            # Distill task memory defaults to `candidate` (excluded until promoted) + context.build <= 500 token recall.
            task = create_task(conn, self.home, "core-lead", "修复受保护设备误触并验证冷启动", code="T99")
            distilled = distill_task_memory(
                conn,
                task["id"],
                home=self.home,
                kind="lesson",
                title="真机设备隔离与冷启动验收教训",
                content="涉及真机与模拟器一律经 sim-mgr 分配隔离，避免碰触受保护设备并附完整录屏证据。",
                tags=["sim-mgr", "受保护设备"],
            )
            self.assertEqual(distilled["source_ref"], f"task:{task['id']}")
            self.assertEqual(distilled["status"], "candidate")
            self.assertEqual(search_memories(conn, "真机设备隔离", lead_name="core-lead")["count"], 0)
            self.assertEqual(
                search_memories(conn, "真机设备隔离", lead_name="core-lead", include_candidates=True)["count"],
                1,
            )

            promoted = promote_memory(conn, distilled["id"], home=self.home)
            self.assertEqual(promoted["status"], "active")

            ctx_out = build_recovery_context(conn, self.home, lead_name="core-lead", token_budget=2500)
            self.assertTrue(ctx_out["ok"])
            self.assertLessEqual(ctx_out["estimatedTokens"], 2500)
            self.assertIn("memories", ctx_out["sections"])
            self.assertLessEqual(ctx_out["sections"]["memories"]["tokens"], 500)
            self.assertIn("真机设备隔离", ctx_out["text"])

            # Rejected candidate is archived and never surfaced in default search.
            rej_cand = distill_task_memory(
                conn,
                task["id"],
                home=self.home,
                kind="lesson",
                title="临时无效经验候选",
                content="不成熟经验应被归档拒绝。",
            )
            rejected = reject_memory(conn, rej_cand["id"], home=self.home)
            self.assertEqual(rejected["status"], "archived")
            self.assertEqual(search_memories(conn, "临时无效经验", lead_name="core-lead", include_candidates=True)["count"], 0)
        finally:
            conn.close()

    def test_12_mixed_cjk_en_queries_top5_recall_at_least_90_percent(self) -> None:
        conn = open_db(self.home)
        try:
            corpus = [
                ("m01", "preference", "受保护设备真机操作铁律", "严禁通过 adb 或 idevice 碰触 local.md 里登记的受保护测试机 UDID，只读列举才允许放行。", ["device", "安全"]),
                ("m02", "decision", "手机端 4 区极简拍板工作台", "移动端视口小于 720px 自动进入四区极简首页，只放待我决定、出现异常、待我验收与折叠任务，绝不放聊天写码框。", ["mobile", "pwa"]),
                ("m03", "lesson", "Go 原生 Hook 消除 Python 冷启动延迟", "通过本地 UDS 常驻控制面 dev-lead-service 搭配 Go 原生二进制 dev-lead-hook，将 PreToolUse 热路径延迟压到 P95 小于 10ms。", ["hook", "performance"]),
                ("m04", "decision", "乐观锁与服务端 5 秒真撤销机制", "decision-submit 强制校验 expected_version 与 request_id 幂等键，并保留服务端 5 秒可撤销窗口防止误点拍板。", ["decision", "undo"]),
                ("m05", "lesson", "SQLite WAL 事务后置投影避免写锁抖动", "state.md 与 .rev 的原子 fsync 统一推迟到 COMMIT 之后执行，避免并发线程在 BEGIN IMMEDIATE 写锁内阻塞。", ["sqlite", "wal"]),
                ("m06", "rejected_option", "放弃前端 5 秒进程内 Map 吞单去重", "曾经在 api-handlers.mjs 写过 5 秒内存 Map 去重，会误吞用户 3 秒内 A 改选 B 的真实拍板，已彻底移除改用内核幂等键。", ["rejected", "panel"]),
                ("m07", "env_change", "Worktree 自动回溯主仓本地规则文件", "纯文件系统解析 .git 与 commondir，子 worktree 无需调用 git 子进程即可继承主仓 .dev-lead.local.md 个人规范。", ["worktree", "rules"]),
                ("m08", "fact", "代码与 UI 任务结单强制证据门禁", "code 任务至少需要匹配当前 git revision 的 TEST_VERIFIED，ui 任务必须拿到 RUNTIME_VERIFIED 录屏证据，否则返回 EVIDENCE_MISSING。", ["verification", "gate"]),
                ("m09", "decision", "私有协调 Hub 三级隐私分域脱敏策略", "支持 local_only、metadata_only 与 shared 三级隐私域，任何模式下绝不把源码 diff、完整 transcript 或本机绝对路径发出本机。", ["hub", "privacy"]),
                ("m10", "lesson", "跨机 Lease 单调递增 epoch 防脑裂", "多台开发机抢占同一任务或测试设备时通过 Hub 分配单调递增 epoch 租约，旧机器提交一律返回 409 LEASE_EXPIRED。", ["lease", "multi-host"]),
                ("m11", "preference", "高信噪比合并通知只提醒三类关键事件", "常规任务推进保持静默，仅对 decision_waiting、run_exception、ready_for_review 折叠推送并在自愈后自动撤回。", ["notifications", "ux"]),
                ("m12", "fact", "FTS5 中英文双字切词解决中文召回盲区", "在 search_tokens 列生成英文标识符拆分与中文 CJK bigram 词元，配合 BM25 排序兼顾精确匹配与高召回率。", ["fts5", "memory"]),
            ]
            for mid, kind, title, content, tags in corpus:
                add_memory(
                    conn,
                    memory_id=mid,
                    scope="project",
                    project_id="dev-lead",
                    lead_name="dev-lead-core",
                    kind=kind,
                    title=title,
                    content=content,
                    source_ref=f"doc:{mid}",
                    tags=tags,
                    emit_outbox=False,
                )
            # Add 40 distractor memories to prevent trivial recall.
            for i in range(40):
                add_memory(
                    conn,
                    memory_id=f"noise-{i:02d}",
                    scope="project",
                    project_id="dev-lead",
                    lead_name="dev-lead-core",
                    kind="fact",
                    title=f"常规构建缓存清理记录 #{i}",
                    content=f"第 {i} 次日常巡检完成，磁盘空间与静态检查均处于正常基线区间。",
                    source_ref=f"patrol:{i}",
                    tags=["patrol", "routine"],
                    emit_outbox=False,
                )

            queries = [
                ("受保护设备", "m01"),
                ("手机端拍板", "m02"),
                ("冷启动 PreToolUse", "m03"),
                ("5 秒真撤销 expected_version", "m04"),
                ("WAL 写锁 后置投影", "m05"),
                ("Map 去重 A 改选 B", "m06"),
                ("worktree commondir 主仓规则", "m07"),
                ("EVIDENCE_MISSING RUNTIME_VERIFIED", "m08"),
                ("隐私分域 local_only transcript", "m09"),
                ("Lease epoch 409 LEASE_EXPIRED", "m10"),
                ("高信噪比 通知撤回 decision_waiting", "m11"),
                ("FTS5 bigram 中文召回", "m12"),
            ]

            hits = 0
            misses: list[tuple[str, str, list[str]]] = []
            for q, expected_id in queries:
                res = search_memories(conn, q, project_id="dev-lead", lead_name="dev-lead-core", limit=5, token_budget=500)
                top_ids = [item["id"] for item in res["items"]]
                self.assertLessEqual(res["estimatedTokens"], 500)
                if expected_id in top_ids:
                    hits += 1
                else:
                    misses.append((q, expected_id, top_ids))

            recall = hits / len(queries)
            self.assertGreaterEqual(
                recall,
                0.90,
                f"Top-5 recall {recall:.1%} ({hits}/{len(queries)}) < 90%; misses={misses}",
            )
        finally:
            conn.close()

    def test_cli_memory_lifecycle_and_hotpath_zero_workspace_plugin_scan(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "ops-lead", scope="运维与交付")
            core.claim_owner(conn, self.home, "ops-lead", "sess-ops-1", harness="antigravity")
            core.bind_session(conn, self.home, "sess-ops-1", "ops-lead", harness="antigravity")
            t = create_task(conn, self.home, "ops-lead", "验证记忆 CLI 链路", code="T1")
        finally:
            conn.close()

        add_p = self._run_cli(
            "memory", "add", "--lead", "ops-lead", "--kind", "preference",
            "--title", "发布前必须跑完标准校验", "--content", "推送前先过 check-standards 与全量测试。",
            "--source-ref", "pref:release", "--tag", "release,gate",
        )
        self.assertEqual(add_p.returncode, 0, add_p.stderr)
        added = json.loads(add_p.stdout)["memory"]

        search_p = self._run_cli("memory", "search", "--lead", "ops-lead", "--query", "标准校验 release")
        self.assertEqual(search_p.returncode, 0, search_p.stderr)
        search_res = json.loads(search_p.stdout)
        self.assertEqual(search_res["items"][0]["id"], added["id"])

        sup_p = self._run_cli(
            "memory", "supersede", "--old-id", added["id"],
            "--title", "发布前必须跑完标准校验与 Go 单测",
            "--content", "推送前须过 check-standards、Python unittest、Node test 与 Go test。",
            "--source-ref", "pref:release-v2",
        )
        self.assertEqual(sup_p.returncode, 0, sup_p.stderr)
        sup_res = json.loads(sup_p.stdout)
        self.assertEqual(sup_res["old"]["status"], "superseded")

        dist_p = self._run_cli(
            "memory", "distill", "--task-id", t["id"], "--kind", "lesson",
            "--title", "CLI 闭环校验通过", "--content", "所有 memory 子命令均可返回稳定 JSON。",
        )
        self.assertEqual(dist_p.returncode, 0, dist_p.stderr)
        dist_mem = json.loads(dist_p.stdout)["memory"]
        self.assertEqual(dist_mem["source_ref"], f"task:{t['id']}")
        self.assertEqual(dist_mem["status"], "candidate")

        prom_p = self._run_cli("memory", "promote", "--id", dist_mem["id"])
        self.assertEqual(prom_p.returncode, 0, prom_p.stderr)
        self.assertEqual(json.loads(prom_p.stdout)["memory"]["status"], "active")

        list_p = self._run_cli("memory", "list", "--lead", "ops-lead")
        self.assertEqual(list_p.returncode, 0, list_p.stderr)
        self.assertEqual(json.loads(list_p.stdout)["count"], 2)

        # Verify PreToolUse hot path never invokes workspace plugin marketplace discovery.
        from runtime.plugins import registry as plug_reg

        with mock.patch.object(plug_reg, "discover_plugins", side_effect=AssertionError("hot path must not scan plugins")):
            res = core.evaluate_pre_tool_use(
                self.home,
                "sess-ops-1",
                "antigravity",
                "write_file",
                {"TargetFile": str(self.home.parent / "safe.py")},
            )
            self.assertEqual(res["decision"], "ALLOW")


class TestIndustrialScale100kTasks50kMemories(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dlw5-scale-")
        self.home = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_100k_tasks_and_50k_memories_hot_query_p95_under_100ms(self) -> None:
        conn = open_db(self.home)
        try:
            t_seed_start = time.perf_counter()
            base_ts = 1_766_000_000_000
            leads = [f"lead-{i:02d}" for i in range(10)]
            for ld in leads:
                upsert_instance(conn, self.home, ld, scope=f"领域 {ld}", project=False)

            # Bulk-insert 100,000 tasks (99,950 historical done + 50 active across 10 leads).
            conn.execute("BEGIN IMMEDIATE")
            task_rows = []
            for i in range(100_000):
                ld = leads[i % 10]
                is_active = i >= 99_950
                state = "working" if is_active else "done"
                ts = base_ts + i * 10
                task_rows.append((
                    f"task-{i:06d}",
                    ld,
                    f"T{i}",
                    f"规模压测任务 #{i} 处理模块 mod-{i % 50}",
                    state,
                    "code",
                    "ACCEPTED" if not is_active else "UNVERIFIED",
                    ts,
                    ts,
                    None if is_active else ts + 5,
                    None if is_active else ts + 5,
                ))
            conn.executemany(
                """
                INSERT INTO tasks (
                    id, lead_name, code, title, state, task_type,
                    verification_level, created_at_ms, updated_at_ms, completed_at_ms, archived_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                task_rows,
            )

            # Bulk-insert 50,000 memories + FTS5 index (12 high-signal target records + 49,988 diverse realistic rows).
            domains = [
                ("蓝牙连接重试", "bluetooth retry backoff", "蓝牙 连接 接重 重试"),
                ("支付回调验签", "payment webhook hmac", "支付 付回 回调 调验 验签"),
                ("编译缓存命中", "bazel build cache", "编译 译缓 缓存 存命 命中"),
                ("内存泄漏排查", "oom heap profiler", "内存 存泄 泄漏 漏排 排查"),
                ("数据库索引优化", "sqlite index vacuum", "数据 据库 库索 索引 引优 优化"),
                ("登录态刷新策略", "oauth token refresh", "登录 录态 态刷 刷新 新策 策略"),
                ("灰度发布回滚", "canary rollout revert", "灰度 度发 发布 布回 回滚"),
                ("日志脱敏管道", "log scrubber redaction", "日志 志脱 脱敏 敏管 管道"),
                ("推送通道限流", "push rate limiter", "推送 送通 通道 道限 限流"),
                ("离线队列补偿", "offline outbox retry", "离线 线队 队列 列补 补偿"),
            ]
            mem_rows = []
            fts_rows = []
            for i in range(49_988):
                dom_zh, dom_en, dom_bg = domains[i % len(domains)]
                ld = leads[i % 10]
                mid = f"mem-{i:05d}"
                title = f"{dom_zh} 经验记录 #{i}"
                content = f"批次 {i // 100} 处理 {dom_en} 场景第 {i} 条经验沉淀，保持稳定运行。"
                stoks = f"{dom_en} {dom_bg} b{i // 100} m{i}"
                ts = base_ts + i * 10
                mem_rows.append((
                    mid, "lead", "scale-proj", ld, "lesson", title, content, f"task:task-{i:06d}",
                    '["scale"]', None, "", "active", stoks, ts, ts,
                ))
                fts_rows.append((mid, title, content, stoks, "scale"))

            # Inject 12 distinctive needle memories at the tail of the 50,000 corpus.
            needles = [
                ("needle-01", "受保护设备真机防误触铁律", "严禁通过 adb 或 idevice 操作受保护真机 UDID 00008130-ABCD。", "protected,device"),
                ("needle-02", "手机端四区极简拍板决策台", "视口小于 720px 自动进入手机端拍板首页，支持 5 秒撤回与弱网幂等。", "mobile,pwa"),
                ("needle-03", "Go 原生 Hook 冷启动延迟优化", "通过本地 UDS 常驻服务与 Go 二进制把 PreToolUse 冷启动压到 10ms 以内。", "go,uds,hook"),
                ("needle-04", "跨机 Lease 单调递增 epoch 防脑裂", "多台机器抢占同一 worktree 时由 Hub 签发递增 epoch，过期返回 LEASE_EXPIRED。", "lease,hub"),
            ]
            for idx, (mid, title, content, tags_txt) in enumerate(needles):
                stoks = tokenize_for_fts(f"{title} {content} {tags_txt}", include_unigrams=True)
                ts = base_ts + 600_000 + idx
                mem_rows.append((
                    mid, "lead", "scale-proj", "lead-00", "decision", title, content, f"adr:scale-{idx}",
                    json.dumps(tags_txt.split(",")), None, "", "active", stoks, ts, ts,
                ))
                fts_rows.append((mid, title, content, stoks, tags_txt.replace(",", " ")))

            # Pad to exact 50,000 rows.
            for j in range(50_000 - len(mem_rows)):
                mid = f"mem-pad-{j:02d}"
                title = f"补充归档基线记录 #{j}"
                content = f"用于补足 50000 条记忆规模基线的归档记录 #{j}。"
                stoks = tokenize_for_fts(f"{title} {content}", include_unigrams=True)
                ts = base_ts + 700_000 + j
                mem_rows.append((
                    mid, "lead", "scale-proj", "lead-01", "fact", title, content, f"pad:{j}",
                    "[]", None, "", "active", stoks, ts, ts,
                ))
                fts_rows.append((mid, title, content, stoks, ""))

            conn.executemany(
                """
                INSERT INTO memories (
                    id, scope, project_id, lead_name, kind, title, content, source_ref,
                    tags_json, valid_until_ms, superseded_by, status, search_tokens,
                    created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                mem_rows,
            )
            conn.executemany(
                "INSERT INTO memories_fts (memory_id, title, content, search_tokens, tags_text) VALUES (?, ?, ?, ?, ?)",
                fts_rows,
            )
            conn.execute("COMMIT")
            seed_ms = (time.perf_counter() - t_seed_start) * 1000.0

            self.assertEqual(int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]), 100_000)
            self.assertEqual(int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]), 50_000)

            # 1. Measure 30 hot task queries (lead + active states) over 100,000 tasks.
            task_latencies: list[float] = []
            for i in range(30):
                ld = leads[i % 10]
                t0 = time.perf_counter()
                active = list_tasks(conn, ld, state=ACTIVE_TASK_STATES)
                task_latencies.append((time.perf_counter() - t0) * 1000.0)
                self.assertEqual(len(active), 5)

            task_p50 = _percentile(task_latencies, 50)
            task_p95 = _percentile(task_latencies, 95)
            task_p99 = _percentile(task_latencies, 99)
            self.assertLessEqual(
                task_p95,
                100.0,
                f"100k hot task query P95={task_p95:.2f}ms exceeded 100ms (P50={task_p50:.2f}ms, P99={task_p99:.2f}ms)",
            )

            # 2. Measure 30 FTS5 CJK/EN queries over 50,000 memories.
            fts_queries = [
                ("受保护设备真机", "needle-01"),
                ("手机端拍板 5秒撤回", "needle-02"),
                ("PreToolUse 冷启动 UDS", "needle-03"),
                ("Lease epoch LEASE_EXPIRED", "needle-04"),
                ("bluetooth retry b12", None),
                ("支付回调 hmac b45", None),
            ]
            fts_latencies: list[float] = []
            for i in range(30):
                q, expect_id = fts_queries[i % len(fts_queries)]
                t0 = time.perf_counter()
                res = search_memories(conn, q, lead_name="lead-00", limit=5, token_budget=500)
                fts_latencies.append((time.perf_counter() - t0) * 1000.0)
                self.assertLessEqual(res["estimatedTokens"], 500)
                if expect_id is not None:
                    self.assertIn(expect_id, [item["id"] for item in res["items"]])

            fts_p50 = _percentile(fts_latencies, 50)
            fts_p95 = _percentile(fts_latencies, 95)
            fts_p99 = _percentile(fts_latencies, 99)
            self.assertLessEqual(
                fts_p95,
                100.0,
                f"50k FTS5 query P95={fts_p95:.2f}ms exceeded 100ms (P50={fts_p50:.2f}ms, P99={fts_p99:.2f}ms)",
            )
            if os.environ.get("DEV_LEAD_PRINT_BENCH") == "1":
                print(
                    json.dumps(
                        {
                            "seedMs": round(seed_ms, 2),
                            "tasks100k": {"p50Ms": round(task_p50, 3), "p95Ms": round(task_p95, 3), "p99Ms": round(task_p99, 3)},
                            "fts50k": {"p50Ms": round(fts_p50, 3), "p95Ms": round(fts_p95, 3), "p99Ms": round(fts_p99, 3)},
                        }
                    )
                )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
