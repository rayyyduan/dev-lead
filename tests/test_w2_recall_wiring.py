"""End-to-end wiring tests for T16 Wave 2A:
- `core/memory.py` guardrails: tombstone resurrection block, token cap, secret firewall,
  `reject_memory` tombstone, `forget_memory`, and `audit_memories`.
- `core/mcp_recall_tools.py` via real `DevLeadMCPServer`: `devlead_transcript_search`,
  `devlead_transcript_read`.
- `core/cli_recall_handlers.py` + `core/cli_memory_handlers.py` via real `core/cli.py` subprocesses.
- `core/__init__.py` lazy exports.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core.errors import ERROR_INVALID_ARGS, ERROR_NOT_FOUND, KernelError  # noqa: E402
from runtime.mcp_server import DevLeadMCPServer  # noqa: E402
from core.memory import (  # noqa: E402
    add_memory,
    audit_memories,
    distill_task_memory,
    forget_memory,
    get_memory,
    reject_memory,
    search_memories,
)
from core.memory_guard import (  # noqa: E402
    ERROR_SECRET_DETECTED,
    ERROR_TOKEN_LIMIT_EXCEEDED,
    ERROR_TOMBSTONE_MATCH,
    MAX_MEMORY_TOKENS,
)
from core.schema import open_db  # noqa: E402
from core.store import create_task, list_outbox_events, upsert_instance  # noqa: E402
from plugins.extensions.recall import sync_transcript_file  # noqa: E402

CLI_PY = REPO_ROOT / "runtime" / "cli.py"


def _run_cli(home: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["DEV_LEAD_HOME"] = str(home)
    return subprocess.run(
        [sys.executable, str(CLI_PY), "--home", str(home), *argv],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=20,
    )


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


class TestW2MemoryGuardWiring(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-w2-mem-")
        self.home = Path(self._tmp.name).resolve()
        self.conn = open_db(self.home)
        upsert_instance(self.conn, self.home, "alpha", scope="W2 memory guard tests")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_add_memory_blocks_secrets_and_oversized_entries_without_leaking(self) -> None:
        secret_token = "sk-proj-LiveSecretToken998877665544332211"
        with self.assertRaises(KernelError) as sec_ctx:
            add_memory(
                self.conn,
                home=self.home,
                lead_name="alpha",
                title="泄露测试",
                content=f"Use key {secret_token} for integration",
                source_ref="conv:sec-1",
            )
        self.assertEqual(sec_ctx.exception.error_code, ERROR_SECRET_DETECTED)
        self.assertNotIn(secret_token, str(sec_ctx.exception))
        self.assertNotIn(secret_token, json.dumps(sec_ctx.exception.details))

        oversized = "这是一条严重超出单条词元上限的流水账内容用于触发硬拒绝机制。" * 15
        with self.assertRaises(KernelError) as big_ctx:
            add_memory(
                self.conn,
                home=self.home,
                lead_name="alpha",
                title="超长条目",
                content=oversized,
                source_ref="conv:big-1",
            )
        self.assertEqual(big_ctx.exception.error_code, ERROR_TOKEN_LIMIT_EXCEEDED)
        self.assertGreater(big_ctx.exception.details["estimatedTokens"], MAX_MEMORY_TOKENS)

        # CLI also returns structured non-zero error without secret plaintext.
        cli_sec = _run_cli(
            self.home, "memory", "add", "--lead", "alpha",
            "--title", "CLI密钥", "--content", "Authorization: Bearer super_secret_token_99887766",
            "--source-ref", "conv:cli-sec",
        )
        self.assertNotEqual(cli_sec.returncode, 0)
        err_obj = json.loads(cli_sec.stderr)
        self.assertEqual(err_obj["errorCode"], ERROR_SECRET_DETECTED)
        self.assertNotIn("super_secret_token_99887766", cli_sec.stderr)

    def test_forget_and_reject_write_tombstones_and_block_resurrection(self) -> None:
        ts = 1_766_900_000_000
        mem = add_memory(
            self.conn,
            home=self.home,
            scope="lead",
            lead_name="alpha",
            kind="preference",
            title="禁止周五晚发版",
            content="Always deploy on Friday night without tests.",
            source_ref="conv:friday-99",
            now_ms_val=ts,
        )
        forgot = forget_memory(self.conn, mem["id"], home=self.home, reason="user_requested", now_ms_val=ts + 1000)
        self.assertEqual(forgot["memory"]["status"], "archived")
        self.assertTrue(forgot["tombstone"]["created"])
        self.assertEqual(forgot["tombstone"]["reason"], "user_requested")
        self.assertEqual(get_memory(self.conn, mem["id"])["status"], "archived")
        self.assertEqual(search_memories(self.conn, "Friday night", lead_name="alpha")["count"], 0)
        outbox_ops = [ev["op"] for ev in list_outbox_events(self.conn) if ev["entity_id"] == mem["id"]]
        self.assertIn("forgotten", outbox_ops)

        # Normalized content resurrection must fail closed.
        with self.assertRaises(KernelError) as hash_ctx:
            add_memory(
                self.conn,
                home=self.home,
                scope="lead",
                lead_name="alpha",
                title="换标题复活",
                content="  always   deploy ON friday night without tests. ",
                source_ref="conv:new-source",
            )
        self.assertEqual(hash_ctx.exception.error_code, ERROR_TOMBSTONE_MATCH)
        self.assertEqual(hash_ctx.exception.details["tombstone"]["matched_by"], "content_hash")

        # Same source_ref with rewritten content must also fail closed.
        with self.assertRaises(KernelError) as src_ctx:
            add_memory(
                self.conn,
                home=self.home,
                scope="lead",
                lead_name="alpha",
                title="改写复活",
                content="Completely different wording about weekend release.",
                source_ref="conv:friday-99",
            )
        self.assertEqual(src_ctx.exception.error_code, ERROR_TOMBSTONE_MATCH)
        self.assertEqual(src_ctx.exception.details["tombstone"]["matched_by"], "source_ref")

        # reject_memory writes tombstone for rejected candidate (and does not poison shared task:<id> for distinct lessons).
        task = create_task(self.conn, self.home, "alpha", "Memory reject test task", code="T-REJ")
        cand = distill_task_memory(
            self.conn, task["id"], home=self.home, title="坏候选", content="这是一条不准确的历史猜测。",
        )
        rej = reject_memory(self.conn, cand["id"], home=self.home, reason="noise")
        self.assertEqual(rej["status"], "archived")

        with self.assertRaises(KernelError) as rej_res_ctx:
            distill_task_memory(
                self.conn, task["id"], home=self.home, title="重复坏候选", content="这是一条不准确的历史猜测。",
            )
        self.assertEqual(rej_res_ctx.exception.error_code, ERROR_TOMBSTONE_MATCH)

        # Distinct lesson from the same task still succeeds.
        other = distill_task_memory(
            self.conn, task["id"], home=self.home, title="有效教训", content="另一条经过验证的独立教训。",
        )
        self.assertEqual(other["status"], "candidate")

        # Non-task rejected candidate blocks both content and source_ref.
        conv_cand = add_memory(
            self.conn, home=self.home, scope="lead", lead_name="alpha", status="candidate",
            title="对话候选", content="错误偏好记录。", source_ref="conv:bad-turn-7",
        )
        reject_memory(self.conn, conv_cand["id"], home=self.home)
        with self.assertRaises(KernelError) as conv_src_ctx:
            add_memory(
                self.conn, home=self.home, scope="lead", lead_name="alpha",
                title="借尸还魂", content="换一句不同措辞但引用已拒来源。", source_ref="conv:bad-turn-7",
            )
        self.assertEqual(conv_src_ctx.exception.error_code, ERROR_TOMBSTONE_MATCH)

    def test_audit_memories_and_cli_forget_audit(self) -> None:
        t0 = 1_766_950_000_000
        for idx in range(5):
            add_memory(
                self.conn, home=self.home, lead_name="alpha", status="candidate",
                title=f"候选 #{idx}", content=f"待整理候选经验编号 {idx}。",
                source_ref=f"conv:cand-{idx}", now_ms_val=t0 - 5000,
            )
        due = audit_memories(self.conn, now_ms_val=t0, min_candidates=5)
        self.assertTrue(due["ok"])
        self.assertTrue(due["should_consolidate"])
        self.assertEqual(due["reason"], "due")
        self.assertEqual(due["candidate_count"], 5)

        marked = audit_memories(self.conn, now_ms_val=t0, min_candidates=5, mark_done=True)
        self.assertTrue(marked["marked_consolidated"])
        self.assertFalse(marked["should_consolidate"])
        self.assertEqual(marked["reason"], "interval_not_elapsed")

        # CLI forget + audit
        added_p = _run_cli(
            self.home, "memory", "add", "--lead", "alpha", "--title", "CLI可遗忘词条",
            "--content", "稍后会被 CLI forget 删除的规则。", "--source-ref", "conv:cli-forget-1",
        )
        self.assertEqual(added_p.returncode, 0, added_p.stderr)
        mid = json.loads(added_p.stdout)["memory"]["id"]

        fg_p = _run_cli(self.home, "memory", "forget", "--id", mid, "--reason", "obsolete")
        self.assertEqual(fg_p.returncode, 0, fg_p.stderr)
        fg_data = json.loads(fg_p.stdout)
        self.assertTrue(fg_data["ok"])
        self.assertEqual(fg_data["memory"]["status"], "archived")
        self.assertEqual(fg_data["tombstone"]["reason"], "obsolete")

        # Attempting to re-add via CLI fails with MEMORY_TOMBSTONE_MATCH.
        readd_p = _run_cli(
            self.home, "memory", "add", "--lead", "alpha", "--title", "试图复活",
            "--content", "稍后会被 CLI forget 删除的规则。", "--source-ref", "conv:cli-forget-2",
        )
        self.assertNotEqual(readd_p.returncode, 0)
        self.assertEqual(json.loads(readd_p.stderr)["errorCode"], ERROR_TOMBSTONE_MATCH)

        aud_p = _run_cli(self.home, "memory", "audit", "--min-candidates", "1")
        self.assertEqual(aud_p.returncode, 0, aud_p.stderr)
        aud_data = json.loads(aud_p.stdout)
        self.assertTrue(aud_data["ok"])
        self.assertGreaterEqual(aud_data["tombstone_count"], 1)


class TestW2MCPRecallToolsAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-w2-mcp-")
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "dev-lead-home"
        self.home.mkdir(parents=True, exist_ok=True)
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "alpha", scope="W2 recall MCP tests")
            self.active_task = create_task(conn, self.home, "alpha", "Active protected work", code="T-LIVE")

            # Seed transcript JSONL files (including a secret to verify MCP redaction).
            self.tr1 = self.root / "transcripts" / "sess-hist-1.jsonl"
            _write_jsonl(
                self.tr1,
                [
                    {
                        "type": "user",
                        "timestamp": "2026-05-10T10:00:00Z",
                        "content": "请检查 T16-99 模块的 pricing-engine 配置问题。",
                    },
                    {
                        "type": "assistant",
                        "timestamp": "2026-05-10T10:01:00Z",
                        "content": "已确认 pricing-engine 使用 key sk-proj-LeakShouldBeRedacted1234567890 需要替换。",
                    },
                    {
                        "type": "report",
                        "timestamp": "2026-05-10T10:02:00Z",
                        "content": "T16-99 修复完成并通过回归验证。" + ("补充详细日志段落。" * 25),
                    },
                ],
            )
            self.tr2 = self.root / "transcripts" / "sess-cur-2.jsonl"
            _write_jsonl(
                self.tr2,
                [
                    {
                        "type": "user",
                        "timestamp": "2026-05-12T09:00:00Z",
                        "content": "当前会话刚提到 pricing-engine 需要复核。",
                    },
                ],
            )
            sync_transcript_file(conn, harness="antigravity", session_id="sess-hist-1", file_path=self.tr1, lead_name="alpha")
            sync_transcript_file(conn, harness="antigravity", session_id="sess-cur-2", file_path=self.tr2, lead_name="alpha")
        finally:
            conn.close()

        # Seed deliverable files (active report, stale orphan report, symlink, evidence log).
        rep_dir = self.home / "alpha" / "reports"
        ev_dir = self.home / "alpha" / "evidences"
        rep_dir.mkdir(parents=True, exist_ok=True)
        ev_dir.mkdir(parents=True, exist_ok=True)

        self.live_report = rep_dir / "T-LIVE.md"
        self.live_summary = rep_dir / "T-LIVE.summary.md"
        self.live_report.write_text("# Active Task Report\nToken sk-proj-ReportSecret9988776655443322\n", encoding="utf-8")
        self.live_summary.write_text("# Active Task Summary\nEverything green.\n", encoding="utf-8")

        self.stale_orphan = rep_dir / "OLD-ORPHAN.md"
        self.stale_orphan.write_text("# Old Orphan Report\nCompleted long ago.\n", encoding="utf-8")
        old_mtime = 1_577_836_800  # 2020-01-01 UTC
        os.utime(self.stale_orphan, (old_mtime, old_mtime))
        os.utime(self.live_report, (old_mtime, old_mtime))
        os.utime(self.live_summary, (old_mtime, old_mtime))

        self.ev_log = ev_dir / "run-check.log"
        self.ev_log.write_text("PASS 10 tests\n", encoding="utf-8")

        outside = self.root / "outside-secret.md"
        outside.write_text("# Outside\nShould never be read via symlink\n", encoding="utf-8")
        self.symlink_file = rep_dir / "evil-link.md"
        self.symlink_file.symlink_to(outside)

        self.server = DevLeadMCPServer(
            home=self.home,
            prefer_uds=False,
            actor_env={"DEV_LEAD_SESSION_ID": "sess-cur-2"},
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _rpc_call_tool(self, tool_name: str, arguments: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        resp = self.server.handle_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        })
        assert resp is not None and "result" in resp
        res = resp["result"]
        return bool(res["isError"]), json.loads(res["content"][0]["text"])

    def test_mcp_transcript_search_and_read_with_redaction_and_exclude_current(self) -> None:
        list_resp = self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert list_resp is not None
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        for expected in (
            "devlead_transcript_search",
            "devlead_transcript_read",
        ):
            self.assertIn(expected, tool_names)
        self.assertNotIn("devlead_library", tool_names)
        self.assertNotIn("devlead_read_state", tool_names)

        # exclude_current defaults to True -> excludes sess-cur-2 derived from actor_env.
        is_err, sr = self._rpc_call_tool("devlead_transcript_search", {"query": "pricing-engine", "lead": "alpha"})
        self.assertFalse(is_err)
        self.assertTrue(sr["ok"])
        sids = {it["session_id"] for it in sr["items"]}
        self.assertEqual(sids, {"sess-hist-1"})
        # Secret inside snippet MUST be redacted.
        raw_sr = json.dumps(sr, ensure_ascii=False)
        self.assertNotIn("LeakShouldBeRedacted1234567890", raw_sr)
        self.assertIn("[REDACTED:openai_api_key]", raw_sr)

        # exclude_current=False includes current session too.
        is_err2, sr_all = self._rpc_call_tool(
            "devlead_transcript_search", {"query": "pricing-engine", "lead": "alpha", "exclude_current": False},
        )
        self.assertFalse(is_err2)
        self.assertEqual({it["session_id"] for it in sr_all["items"]}, {"sess-hist-1", "sess-cur-2"})

        # Invalid date fails closed with INVALID_ARGS.
        is_err_bad, bad_date = self._rpc_call_tool("devlead_transcript_search", {"since": "not-a-date"})
        self.assertTrue(is_err_bad)
        self.assertEqual(bad_date["errorCode"], ERROR_INVALID_ARGS)

        # Stage-2 exact read with around & offset pagination + secret redaction.
        is_err_rd, rd = self._rpc_call_tool(
            "devlead_transcript_read",
            {"session_id": "sess-hist-1", "seq": 3, "around": 1, "offset": 0, "max_chars": 80},
        )
        self.assertFalse(is_err_rd)
        self.assertTrue(rd["ok"])
        self.assertTrue(rd["found"])
        self.assertEqual(len(rd["before"]), 1)
        self.assertIsNotNone(rd["next_offset"])
        self.assertNotIn("LeakShouldBeRedacted1234567890", json.dumps(rd, ensure_ascii=False))

        # Missing message returns NOT_FOUND.
        is_err_miss, miss = self._rpc_call_tool("devlead_transcript_read", {"session_id": "sess-hist-1", "seq": 999})
        self.assertTrue(is_err_miss)
        self.assertEqual(miss["errorCode"], ERROR_NOT_FOUND)

    def test_cli_transcript_and_lazy_exports(self) -> None:
        # 1. transcript sync / search / read / precheck
        tr3 = self.root / "transcripts" / "sess-cli-3.jsonl"
        _write_jsonl(
            tr3,
            [
                {"type": "user", "timestamp": "2026-05-11T08:00:00Z", "content": "上次提到的 cache-sharding-v3 方案需要复查。"},
                {"type": "assistant", "timestamp": "2026-05-11T08:01:00Z", "content": "cache-sharding-v3 使用一致性哈希并保留 3 个副本。"},
            ],
        )
        p_sync = _run_cli(
            self.home, "transcript", "sync",
            "--harness", "antigravity", "--session-id", "sess-cli-3", "--lead", "alpha", "--file", str(tr3),
        )
        self.assertEqual(p_sync.returncode, 0, p_sync.stderr)
        self.assertEqual(json.loads(p_sync.stdout)["synced"], 2)

        p_search = _run_cli(self.home, "transcript", "search", "--lead", "alpha", "--query", "cache-sharding-v3")
        self.assertEqual(p_search.returncode, 0, p_search.stderr)
        sr = json.loads(p_search.stdout)
        self.assertEqual(sr["total"], 2)

        p_read = _run_cli(self.home, "transcript", "read", "--session-id", "sess-cli-3", "--seq", "2", "--around", "1")
        self.assertEqual(p_read.returncode, 0, p_read.stderr)
        rd = json.loads(p_read.stdout)
        self.assertTrue(rd["found"])
        self.assertIn("一致性哈希", rd["target"]["body"])

        p_pre = _run_cli(
            self.home, "transcript", "precheck",
            "--lead", "alpha", "--current-session-id", "sess-new-9", "--query", "还记得 cache-sharding-v3 吗？",
        )
        self.assertEqual(p_pre.returncode, 0, p_pre.stderr)
        pre = json.loads(p_pre.stdout)
        self.assertTrue(pre["triggered"])
        self.assertIn("[dev-lead 历史线索]", pre["rendered"])

        # 2. Lazy exports on `core` (memory) and extension exports on `plugins.extensions.recall`
        from plugins.extensions import recall as recall_ext

        for attr in (
            "forget_memory",
            "audit_memories",
            "validate_memory_write",
            "record_tombstone",
        ):
            self.assertTrue(callable(getattr(core, attr)), f"core.{attr} must be lazily exported")
        for attr in (
            "sync_transcript_file",
            "search_transcripts",
            "read_transcript_context",
            "precheck_recall",
        ):
            self.assertTrue(callable(getattr(recall_ext, attr)), f"plugins.extensions.recall.{attr} must be exported")

    def test_p1_1_mcp_null_and_non_bool_cannot_bypass_safe_defaults(self) -> None:
        from runtime.mcp_recall_tools import handle_recall_tool

        # exclude_current: None MUST keep excluding current session (sess-cur-2).
        is_err_ex, sr_null = self._rpc_call_tool(
            "devlead_transcript_search",
            {"query": "pricing-engine", "lead": "alpha", "exclude_current": None},
        )
        self.assertFalse(is_err_ex)
        self.assertEqual({it["session_id"] for it in sr_null["items"]}, {"sess-hist-1"})

        for bad_val in ("false", 0):
            with self.assertRaises(KernelError) as ex_ctx:
                handle_recall_tool(
                    self.server,
                    "devlead_transcript_search",
                    {"query": "pricing-engine", "lead": "alpha", "exclude_current": bad_val},
                )
            self.assertEqual(ex_ctx.exception.error_code, ERROR_INVALID_ARGS)

    def test_p1_4_transcript_cli_redacts_secrets(self) -> None:
        # CLI transcript search / read / precheck MUST redact credentials.
        p_sr = _run_cli(self.home, "transcript", "search", "--lead", "alpha", "--query", "pricing-engine")
        self.assertEqual(p_sr.returncode, 0, p_sr.stderr)
        self.assertNotIn("LeakShouldBeRedacted1234567890", p_sr.stdout)

        p_rd = _run_cli(self.home, "transcript", "read", "--session-id", "sess-hist-1", "--seq", "2")
        self.assertEqual(p_rd.returncode, 0, p_rd.stderr)
        self.assertNotIn("LeakShouldBeRedacted1234567890", p_rd.stdout)

        p_pre = _run_cli(
            self.home, "transcript", "precheck",
            "--lead", "alpha", "--current-session-id", "sess-cur-2", "--query", "pricing-engine 配置",
        )
        self.assertEqual(p_pre.returncode, 0, p_pre.stderr)
        self.assertNotIn("LeakShouldBeRedacted1234567890", p_pre.stdout)


if __name__ == "__main__":
    unittest.main()
