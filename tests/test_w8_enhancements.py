"""W8 regression tests:
1. Memory `candidate` state, explicit `promote_memory` / `reject_memory`, legacy v5 CHECK upgrade,
   CLI (`promote`/`reject`/`candidates`/`distill --auto-promote`), and MCP (`candidate: bool`).
2. Watchdog `pivotRecommended` / `pivotHint` on `consecutive_errors >= 2` & `>= 3` (zero noise `< 2`).
3. Explicit Teardown lease release (`("task", task_id)`) & remaining `device`/`worktree` warnings
   in `complete_task`, CLI, `build_task_receipt`, and MCP `devlead_task_complete`.
4. Contract integrity for `SKILL.md` (`WHERE`/`DON'T`/审查三问/禁嵌套常驻监听), hook SSOT,
   and `devlead_reviewer.md` (审查三问 + 异构模型复核).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core.errors import ERROR_INVALID_ARGS, ERROR_INVALID_STATE_TRANSITION, KernelError  # noqa: E402
from runtime.mcp_server import DevLeadMCPServer  # noqa: E402
from core.memory import (  # noqa: E402
    add_memory,
    distill_task_memory,
    get_memory,
    list_memories,
    promote_memory,
    reject_memory,
    search_memories,
)
from core.schema import (  # noqa: E402
    CORE_DDL_STATEMENTS,
    HARD_KERNEL_DDL_STATEMENTS,
    INSTANCE_RULES_DDL_STATEMENTS,
    PLUGIN_DDL_STATEMENTS,
    _V4_COLUMN_EXTENSIONS,
    open_db,
)
from core.store import acquire_lease, complete_task, create_task, get_lease, list_leases, upsert_instance  # noqa: E402
from core.store_runs import finish_run, heartbeat_run, start_run  # noqa: E402
from core.verification import build_task_receipt  # noqa: E402
from runtime.watchdog import evaluate_instance_health  # noqa: E402

CLI_PATH = REPO_ROOT / "runtime" / "cli.py"


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CLI_PATH), "--home", str(home), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


class TestW8Enhancements(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dlw8-")
        self.home = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_1_memory_candidate_lifecycle_cli_mcp_and_legacy_v5_upgrade(self) -> None:
        # Simulate an older v5 database whose `memories` table lacks `'candidate'` in its CHECK constraint.
        db_path = self.home / core.DB_FILENAME
        raw = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            for stmt in (
                CORE_DDL_STATEMENTS
                + PLUGIN_DDL_STATEMENTS
                + INSTANCE_RULES_DDL_STATEMENTS
                + HARD_KERNEL_DDL_STATEMENTS
            ):
                raw.execute(stmt)
            for tbl, col, alter_sql in _V4_COLUMN_EXTENSIONS:
                existing_cols = {r[1] for r in raw.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if col not in existing_cols:
                    raw.execute(alter_sql)
            raw.execute(
                """
                CREATE TABLE memories (
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL DEFAULT 'lead' CHECK(scope IN ('global', 'project', 'lead')),
                    project_id TEXT NOT NULL DEFAULT '',
                    lead_name TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL CHECK(kind IN ('preference', 'fact', 'decision', 'lesson', 'rejected_option', 'env_change')),
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source_ref TEXT NOT NULL CHECK(length(trim(source_ref)) > 0),
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    valid_until_ms INTEGER,
                    superseded_by TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'superseded', 'expired', 'archived')),
                    search_tokens TEXT NOT NULL DEFAULT '',
                    created_at_ms INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                )
                """
            )
            raw.execute(
                """
                CREATE VIRTUAL TABLE memories_fts USING fts5(
                    memory_id UNINDEXED, title, content, search_tokens, tags_text, tokenize='unicode61'
                )
                """
            )
            raw.execute("PRAGMA user_version=5")
        finally:
            raw.close()

        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "w8-lead", scope="W8 memory")
            task = create_task(conn, self.home, "w8-lead", "Verify candidate distillation", code="W8-1")

            # 1) distill_task_memory defaults to candidate -> hidden from default search_memories.
            cand = distill_task_memory(
                conn,
                task["id"],
                home=self.home,
                kind="lesson",
                title="候选经验：先确认边界再写码",
                content="写码前先列出 WHERE 可写白名单与 DON'T 禁区，避免误改无关模块。",
                tags=["where", "dont"],
            )
            self.assertEqual(cand["status"], "candidate")
            self.assertEqual(search_memories(conn, "WHERE 白名单", lead_name="w8-lead")["count"], 0)
            res_inc = search_memories(conn, "WHERE 白名单", lead_name="w8-lead", include_candidates=True)
            self.assertEqual(res_inc["count"], 1)
            self.assertEqual(res_inc["items"][0]["id"], cand["id"])
            self.assertIn("[候选]", res_inc["items"][0]["renderedLine"])

            # 2) promote_memory moves candidate -> active and makes it searchable immediately.
            prom = promote_memory(conn, cand["id"], home=self.home)
            self.assertEqual(prom["status"], "active")
            res_active = search_memories(conn, "WHERE 白名单", lead_name="w8-lead")
            self.assertEqual(res_active["count"], 1)
            self.assertEqual(res_active["items"][0]["id"], cand["id"])

            # Rejecting an already active memory fails with INVALID_STATE_TRANSITION.
            with self.assertRaises(KernelError) as rej_err:
                reject_memory(conn, cand["id"], home=self.home)
            self.assertEqual(rej_err.exception.error_code, ERROR_INVALID_STATE_TRANSITION)

            # 3) reject_memory moves candidate -> archived.
            cand2 = add_memory(
                conn,
                home=self.home,
                lead_name="w8-lead",
                kind="rejected_option",
                title="候选噪声经验",
                content="这是未经核实的猜测结论。",
                source_ref=f"task:{task['id']}",
                status="candidate",
            )
            rej = reject_memory(conn, cand2["id"], home=self.home)
            self.assertEqual(rej["status"], "archived")
            self.assertEqual(get_memory(conn, cand2["id"])["status"], "archived")
            self.assertEqual(search_memories(conn, "猜测结论", lead_name="w8-lead", include_candidates=True)["count"], 0)

            # 4) auto_promote=True writes active directly.
            direct = distill_task_memory(
                conn,
                task["id"],
                home=self.home,
                kind="fact",
                title="直通生效事实",
                content="传入 auto_promote 可跳过候选态。",
                auto_promote=True,
            )
            self.assertEqual(direct["status"], "active")
            self.assertEqual(search_memories(conn, "auto_promote", lead_name="w8-lead")["count"], 1)
        finally:
            conn.close()

        # 5) CLI memory candidates / promote / reject / distill --auto-promote
        c_dist = _run_cli(
            self.home, "memory", "distill", "--task-id", task["id"],
            "--title", "CLI 候选词条", "--content", "验证 CLI 晋升与拒绝路径。",
        )
        self.assertEqual(c_dist.returncode, 0, c_dist.stderr)
        cli_cand_id = json.loads(c_dist.stdout)["memory"]["id"]
        self.assertEqual(json.loads(c_dist.stdout)["memory"]["status"], "candidate")

        c_cands = _run_cli(self.home, "memory", "candidates", "--lead", "w8-lead")
        self.assertEqual(c_cands.returncode, 0, c_cands.stderr)
        self.assertIn(cli_cand_id, [m["id"] for m in json.loads(c_cands.stdout)["memories"]])

        c_prom = _run_cli(self.home, "memory", "promote", "--id", cli_cand_id)
        self.assertEqual(c_prom.returncode, 0, c_prom.stderr)
        self.assertEqual(json.loads(c_prom.stdout)["memory"]["status"], "active")

        c_dist_rej = _run_cli(
            self.home, "memory", "distill", "--task-id", task["id"],
            "--title", "CLI 待拒绝词条", "--content", "验证 reject 子命令。",
        )
        cli_rej_id = json.loads(c_dist_rej.stdout)["memory"]["id"]
        c_rej = _run_cli(self.home, "memory", "reject", "--id", cli_rej_id)
        self.assertEqual(c_rej.returncode, 0, c_rej.stderr)
        self.assertEqual(json.loads(c_rej.stdout)["memory"]["status"], "archived")

        c_auto = _run_cli(
            self.home, "memory", "distill", "--task-id", task["id"],
            "--title", "CLI 自动晋升词条", "--content", "自动进入 active。", "--auto-promote",
        )
        self.assertEqual(c_auto.returncode, 0, c_auto.stderr)
        self.assertEqual(json.loads(c_auto.stdout)["memory"]["status"], "active")

        # 6) MCP devlead_memory_add with candidate=True (excluded until promoted)
        mcp = DevLeadMCPServer(home=self.home, prefer_uds=False)
        mcp_cand = mcp.call_tool(
            "devlead_memory_add",
            {
                "lead": "w8-lead",
                "title": "MCP 独特沙盒信号",
                "content": "MCP 传入 candidate=true 时先进入隔离审核队列 ZQ99。",
                "source_ref": "mcp:w8",
                "candidate": True,
            },
        )["memory"]
        self.assertEqual(mcp_cand["status"], "candidate")
        mcp_s1 = mcp.call_tool("devlead_memory_search", {"lead": "w8-lead", "query": "ZQ99"})
        self.assertEqual(mcp_s1["count"], 0)
        mcp_s2 = mcp.call_tool(
            "devlead_memory_search",
            {"lead": "w8-lead", "query": "ZQ99", "include_candidates": True},
        )
        self.assertEqual(mcp_s2["count"], 1)
        self.assertEqual(mcp_s2["items"][0]["id"], mcp_cand["id"])

        with self.assertRaises(KernelError) as bad_mcp:
            mcp.call_tool(
                "devlead_memory_add",
                {
                    "lead": "w8-lead",
                    "title": "冲突参数",
                    "content": "不允许同时传",
                    "source_ref": "mcp:w8",
                    "supersede_id": mcp_cand["id"],
                    "candidate": True,
                },
            )
        self.assertEqual(bad_mcp.exception.error_code, ERROR_INVALID_ARGS)

    def test_2_watchdog_consecutive_errors_pivot_recommendation(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "wd-pivot", scope="pivot")
            t0 = 1_766_900_000_000

            # Task A: 0 errors -> zero noise (no pivotRecommended / pivotHint).
            ta = create_task(conn, self.home, "wd-pivot", "Healthy task", code="TA", agent_id="a0")
            ra = start_run(conn, self.home, ta["id"], session_id="sa", now_ms_val=t0)
            heartbeat_run(conn, self.home, ra["run_id"], activity=True, now_ms_val=t0 + 1000)

            # Task B: 1 error -> still zero noise (< 2).
            tb = create_task(conn, self.home, "wd-pivot", "Single error task", code="TB", agent_id="a1")
            rb = start_run(conn, self.home, tb["id"], session_id="sb", now_ms_val=t0)
            heartbeat_run(conn, self.home, rb["run_id"], error="flake-1", now_ms_val=t0 + 1000)

            # Task C: 2 consecutive errors -> pivotRecommended=True + concise hint.
            tc = create_task(conn, self.home, "wd-pivot", "Two errors task", code="TC", agent_id="a2")
            rc = start_run(conn, self.home, tc["id"], session_id="sc", now_ms_val=t0)
            heartbeat_run(conn, self.home, rc["run_id"], error="err-1", now_ms_val=t0 + 1000)
            heartbeat_run(conn, self.home, rc["run_id"], error="err-2", now_ms_val=t0 + 2000)

            # Task D: 3 consecutive errors across separate failed runs -> >=3 eliminated-path prompt.
            td = create_task(conn, self.home, "wd-pivot", "Three failed runs", code="TD", agent_id="a3")
            rd1 = start_run(conn, self.home, td["id"], session_id="sd1", now_ms_val=t0)
            finish_run(conn, self.home, rd1["run_id"], status="failed", error="path-1 failed", now_ms_val=t0 + 1000)
            rd2 = start_run(conn, self.home, td["id"], session_id="sd2", now_ms_val=t0 + 2000)
            finish_run(conn, self.home, rd2["run_id"], status="failed", error="path-2 failed", now_ms_val=t0 + 3000)
            rd3 = start_run(conn, self.home, td["id"], session_id="sd3", now_ms_val=t0 + 4000)
            finish_run(conn, self.home, rd3["run_id"], status="failed", error="path-3 failed", now_ms_val=t0 + 5000)

            health = evaluate_instance_health(conn, self.home, "wd-pivot", now_ms_val=t0 + 10_000)
            by_code = {item["code"]: item for item in health["tasks"]}

            self.assertNotIn("pivotRecommended", by_code["TA"])
            self.assertNotIn("pivotHint", by_code["TA"])
            self.assertNotIn("pivotRecommended", by_code["TB"])
            self.assertNotIn("pivotHint", by_code["TB"])
            self.assertEqual(health["alertCount"], 0)

            self.assertTrue(by_code["TC"]["pivotRecommended"])
            self.assertEqual(by_code["TC"]["consecutiveErrors"], 2)
            self.assertIn("换", by_code["TC"]["pivotHint"])
            self.assertNotIn("已排除路径", by_code["TC"]["pivotHint"])

            self.assertTrue(by_code["TD"]["pivotRecommended"])
            self.assertEqual(by_code["TD"]["consecutiveErrors"], 3)
            self.assertIn("已排除路径", by_code["TD"]["pivotHint"])
            self.assertIn("path-3 failed", by_code["TD"]["pivotHint"])

            # Recovery via finish_run(status="succeeded") clears consecutive_errors.
            rd4 = start_run(conn, self.home, td["id"], session_id="sd4", now_ms_val=t0 + 6000)
            self.assertEqual(rd4["consecutive_errors"], 3)
            rd4_ok = finish_run(conn, self.home, rd4["run_id"], status="succeeded", now_ms_val=t0 + 7000)
            self.assertEqual(rd4_ok["consecutive_errors"], 0)
            health_after = evaluate_instance_health(conn, self.home, "wd-pivot", now_ms_val=t0 + 10_000)
            td_after = {item["code"]: item for item in health_after["tasks"]}["TD"]
            self.assertNotIn("pivotRecommended", td_after)
        finally:
            conn.close()

    def test_3_teardown_releases_task_lease_and_warns_remaining_device_worktree_leases(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "td-lead", scope="teardown")
            t1 = create_task(conn, self.home, "td-lead", "Deploy build", code="T1", task_type="general")
            t2 = create_task(conn, self.home, "td-lead", "Clean task", code="T2", task_type="general")
            ts = core.utils.now_ms()

            # Acquire task lease + device lease + worktree lease under `td-lead`.
            acquire_lease(conn, self.home, "task", t1["id"], owner_session="s1", owner_lead="td-lead", ttl_ms=120_000, now_ms_val=ts)
            acquire_lease(conn, self.home, "device", "ios-sim-42", owner_session="s1", owner_lead="td-lead", ttl_ms=120_000, now_ms_val=ts)
            acquire_lease(conn, self.home, "worktree", "/tmp/wt-42", owner_session="s1", owner_lead="td-lead", ttl_ms=120_000, now_ms_val=ts)

            # Completing t1 auto-releases ("task", t1["id"]) AND warns about device + worktree leases.
            done1 = complete_task(conn, self.home, t1["id"], lease_epoch=1)
            self.assertEqual(done1["state"], "done")
            task_lease_after = get_lease(conn, "task", t1["id"])
            self.assertIsNotNone(task_lease_after)
            self.assertEqual(task_lease_after["expires_at_ms"], 0)

            self.assertEqual(len(done1["remainingLeases"]), 2)
            rem_pairs = {(ls["resource_type"], ls["resource_id"]) for ls in done1["remainingLeases"]}
            self.assertEqual(rem_pairs, {("device", "ios-sim-42"), ("worktree", "/tmp/wt-42")})
            self.assertIn("teardownWarning", done1)
            self.assertIn("ios-sim-42", done1["teardownWarning"])

            receipt1 = build_task_receipt(conn, t1["id"])
            self.assertEqual(len(receipt1["remainingLeases"]), 2)
            self.assertIn("teardownWarning", receipt1)
            self.assertIn("/tmp/wt-42", receipt1["teardownWarning"])

            # Release remaining device & worktree leases -> completing t2 returns zero teardown noise.
            core.release_lease(conn, self.home, "device", "ios-sim-42", epoch=1)
            core.release_lease(conn, self.home, "worktree", "/tmp/wt-42", epoch=1)
            self.assertEqual(list_leases(conn, owner_lead="td-lead", active_only=True), [])
        finally:
            conn.close()

        cli_done = _run_cli(self.home, "task", "complete", "--task-id", t2["id"])
        self.assertEqual(cli_done.returncode, 0, cli_done.stderr)
        cli_payload = json.loads(cli_done.stdout)
        self.assertNotIn("remainingLeases", cli_payload)
        self.assertNotIn("teardownWarning", cli_payload)

        cli_rec = _run_cli(self.home, "task", "receipt", "--task-id", t2["id"])
        self.assertEqual(cli_rec.returncode, 0, cli_rec.stderr)
        rec_payload = json.loads(cli_rec.stdout)
        self.assertEqual(rec_payload["remainingLeases"], [])
        self.assertNotIn("teardownWarning", rec_payload)

    def test_4_skill_hook_and_reviewer_contract_integrity(self) -> None:
        skill_text = (REPO_ROOT / "skills" / "dev-lead" / "SKILL.md").read_text(encoding="utf-8")
        reviewer_text = (REPO_ROOT / "plugins" / "dev-lead-panel" / "agents" / "devlead_reviewer.md").read_text(encoding="utf-8")
        hook_text = (REPO_ROOT / "hooks" / "dev-lead-hook.py").read_text(encoding="utf-8")

        for token in ("WHERE", "DON'T", "改动审查三问", "严禁子代理嵌套拉起常驻后台监听"):
            self.assertIn(token, skill_text)
        self.assertIn("WHERE", hook_text)
        self.assertIn("改动审查三问", hook_text)

        self.assertIn("改动审查三问", reviewer_text)
        self.assertIn("heterogeneous model", reviewer_text.lower())
        self.assertIn("WHERE", reviewer_text)
        self.assertIn("DON'T", reviewer_text)


if __name__ == "__main__":
    unittest.main()
