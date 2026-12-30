"""Unit tests for core/transcript_search.py (zero-LLM cross-session search & precheck)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from core.schema import V7_FTS_DDL_STATEMENTS, open_db
from core.schema_extensions import apply_v7_ddl
from plugins.extensions.recall.transcript_search import (
    POINTER_TOKEN_BUDGET,
    RECALL_HEADER,
    _estimate_tokens,
    extract_date_window,
    extract_query_terms,
    parse_local_date_ms,
    precheck_recall,
    read_transcript_context,
    render_recall_pointers,
    search_transcripts,
    sync_transcript_file,
)


def _write_jsonl(path: Path, records: list[dict[str, object]], *, trailing_newline: bool = True) -> None:
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in records)
    if trailing_newline and text:
        text += "\n"
    path.write_text(text, encoding="utf-8")


def _append_jsonl(path: Path, records: list[dict[str, object]], *, trailing_newline: bool = True) -> None:
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in records)
    if trailing_newline and text:
        text += "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text)


class TestTranscriptSearch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-ts-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_incremental_sync_byte_offset_and_partial_line(self) -> None:
        tfile = self.home / "agy-s1.jsonl"
        _write_jsonl(
            tfile,
            [
                {"type": "USER_INPUT", "content": "排查 pricing-engine 超时", "timestamp": 1766700001000},
                {"type": "ASSISTANT_RESPONSE", "content": "已派 scout 检查连接池", "timestamp": 1766700002000},
            ],
        )
        res1 = sync_transcript_file(self.conn, harness="antigravity", session_id="s1", file_path=tfile, lead_name="core")
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["synced"], 2)
        self.assertEqual(res1["last_seq"], 2)
        self.assertFalse(res1["reset"])
        self.assertEqual(res1["byte_offset"], tfile.stat().st_size)

        # Second call with no changes is a fast no-op.
        res2 = sync_transcript_file(self.conn, harness="antigravity", session_id="s1", file_path=tfile, lead_name="core")
        self.assertEqual(res2["synced"], 0)
        self.assertEqual(res2["byte_offset"], res1["byte_offset"])

        # Partial write without newline must NOT advance cursor past incomplete JSON.
        with tfile.open("ab") as fh:
            fh.write(b'{"type":"REPORT","content":"partial')
        res3 = sync_transcript_file(self.conn, harness="antigravity", session_id="s1", file_path=tfile, lead_name="core")
        self.assertEqual(res3["synced"], 0)
        self.assertEqual(res3["byte_offset"], res1["byte_offset"])

        # Complete the partial line + append another line -> both synced cleanly.
        with tfile.open("ab") as fh:
            fh.write(b' report done","timestamp":1766700003000}\n')
        _append_jsonl(tfile, [{"type": "USER_INPUT", "content": "收到，继续验证", "timestamp": 1766700004000}])
        res4 = sync_transcript_file(self.conn, harness="antigravity", session_id="s1", file_path=tfile, lead_name="core")
        self.assertEqual(res4["synced"], 2)
        self.assertEqual(res4["last_seq"], 4)
        self.assertEqual(res4["byte_offset"], tfile.stat().st_size)

        rows = self.conn.execute(
            "SELECT seq, role, body FROM transcript_messages WHERE session_id = 's1' ORDER BY seq ASC"
        ).fetchall()
        self.assertEqual([(r["seq"], r["role"]) for r in rows], [(1, "user"), (2, "assistant"), (3, "report"), (4, "user")])
        self.assertEqual(rows[2]["body"], "partial report done")

    def test_sync_rotation_reset_and_byte_time_budgets(self) -> None:
        tfile = self.home / "rot.jsonl"
        _write_jsonl(
            tfile,
            [
                {"role": "user", "content": "第一条很长的原始记录 " + "A" * 80, "timestamp": 1766700001000},
                {"role": "assistant", "content": "第二条很长的原始记录 " + "B" * 80, "timestamp": 1766700002000},
            ],
        )
        r1 = sync_transcript_file(self.conn, harness="claude", session_id="s-rot", file_path=tfile, lead_name="core")
        self.assertEqual(r1["synced"], 2)
        self.assertGreater(r1["byte_offset"], 200)

        # Truncate / rotate file smaller than saved byte_offset -> safe reset to 0.
        _write_jsonl(tfile, [{"role": "user", "content": "轮转后新消息 rotate-token", "timestamp": 1766700010000}])
        self.assertLess(tfile.stat().st_size, r1["byte_offset"])
        r2 = sync_transcript_file(self.conn, harness="claude", session_id="s-rot", file_path=tfile, lead_name="core")
        self.assertTrue(r2["reset"])
        self.assertEqual(r2["synced"], 1)
        self.assertEqual(r2["byte_offset"], tfile.stat().st_size)
        self.assertEqual(r2["last_seq"], 3)

        # Hard max_bytes budget stops mid-file and resumes without loss or duplication.
        bfile = self.home / "budget.jsonl"
        _write_jsonl(
            bfile,
            [{"role": "user", "content": f"line-{i} payload {'X' * 40}", "timestamp": 1766700000000 + i} for i in range(4)],
        )
        b1 = sync_transcript_file(self.conn, harness="codex", session_id="s-bud", file_path=bfile, max_bytes=160)
        self.assertTrue(b1["has_more"])
        self.assertEqual(b1["budget_hit"], "bytes")
        self.assertGreaterEqual(b1["synced"], 1)
        b2 = sync_transcript_file(self.conn, harness="codex", session_id="s-bud", file_path=bfile, max_bytes=4096)
        self.assertFalse(b2["has_more"])
        self.assertEqual(b1["synced"] + b2["synced"], 4)

        # Oversized single line (> max_bytes) is skipped instead of deadlocking the cursor.
        ofile = self.home / "oversized.jsonl"
        _write_jsonl(
            ofile,
            [
                {"role": "user", "content": "G" * 500, "timestamp": 1766700001000},
                {"role": "user", "content": "after-oversized-ok", "timestamp": 1766700002000},
            ],
        )
        o1 = sync_transcript_file(self.conn, harness="codex", session_id="s-over", file_path=ofile, max_bytes=100)
        self.assertEqual(o1["budget_hit"], "bytes")
        self.assertGreater(o1["byte_offset"], 500)
        o2 = sync_transcript_file(self.conn, harness="codex", session_id="s-over", file_path=ofile, max_bytes=4096)
        self.assertEqual(o2["synced"], 1)

        # Deterministic time_budget_ms stop after first line.
        t_budget = self.home / "time-budget.jsonl"
        _write_jsonl(
            t_budget,
            [{"role": "user", "content": f"timed-{i}", "timestamp": 1766700000000 + i} for i in range(3)],
        )
        with mock.patch("plugins.extensions.recall.transcript_search.time.monotonic", side_effect=[100.0, 100.2, 100.3]):
            t1 = sync_transcript_file(self.conn, harness="claude", session_id="s-time", file_path=t_budget, time_budget_ms=10)
        self.assertEqual(t1["budget_hit"], "time")
        self.assertEqual(t1["synced"], 1)
        self.assertTrue(t1["has_more"])
        t2 = sync_transcript_file(self.conn, harness="claude", session_id="s-time", file_path=t_budget, time_budget_ms=5000)
        self.assertEqual(t2["synced"], 2)
        self.assertFalse(t2["has_more"])

    def test_noise_filtering_skips_tool_result_base64_thinking_and_system_wrappers(self) -> None:
        tfile = self.home / "noisy.jsonl"
        b64_blob = "iVBORw0KGgoAAAANSUhEUgAAAAUA" + ("A" * 200)
        _write_jsonl(
            tfile,
            [
                {"type": "CHECKPOINT", "status": "DONE", "step_index": 1},
                {"type": "TOOL_USE", "name": "run_command", "content": "should_not_index_tool_use"},
                {"type": "TOOL_RESULT", "content": "should_not_index_tool_result_blob"},
                {"type": "THINKING", "content": "internal_thought_only"},
                {"type": "token_usage_record", "payload": {"total_tokens": 9999}},
                {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta_prompt_noise"}},
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "huge_claude_tool_result"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": 1766700005000,
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "secret_chain_of_thought"},
                            {"type": "tool_use", "id": "tu1", "name": "bash", "input": {"cmd": "ls"}},
                            {"type": "text", "text": "定位到 pricing-engine 死锁根因"},
                        ],
                    },
                },
                {
                    "type": "user",
                    "timestamp": 1766700006000,
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64_blob}},
                            {"type": "text", "text": f"看截图报错 data:image/png;base64,{b64_blob} <thinking>hide_me</thinking>"},
                        ],
                    },
                },
                {"type": "USER_INPUT", "content": "<SYSTEM_MESSAGE>injected wrapper only</SYSTEM_MESSAGE>"},
                {"type": "USER_INPUT", "content": "[dev-lead 历史线索]\n- [2026-12-25 | old#1 | user] echo"},
                {"type": "event_msg", "payload": {"type": "context_compacted"}},
                {"type": "event_msg", "timestamp": 1766700007000, "payload": {"type": "user_message", "message": "Codex 用户消息"}},
                {"type": "response_item", "payload": {"type": "function_call_output", "output": "codex_tool_noise"}},
                {
                    "type": "response_item",
                    "timestamp": 1766700008000,
                    "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Codex 助手结论"}]},
                },
            ],
        )

        res = sync_transcript_file(self.conn, harness="claude", session_id="s-noise", file_path=tfile, lead_name="core")
        self.assertEqual(res["synced"], 4)
        rows = self.conn.execute(
            "SELECT role, body, search_tokens FROM transcript_messages WHERE session_id = 's-noise' ORDER BY seq ASC"
        ).fetchall()
        bodies = [r["body"] for r in rows]
        self.assertEqual(bodies, ["定位到 pricing-engine 死锁根因", "看截图报错", "Codex 用户消息", "Codex 助手结论"])

        all_indexed = " ".join(r["body"] + " " + r["search_tokens"] for r in rows)
        for forbidden in ("tool_result", "tool_use", "secret_chain_of_thought", "iVBOR", "hide_me", "meta_prompt_noise", "codex_tool_noise"):
            self.assertNotIn(forbidden, all_indexed)

    def test_entity_first_masked_extraction_and_local_date_parsing(self) -> None:
        query = "上次 T16-W1-2 在 core/transcript_search.py 里 pricing-engine 报 SQLITE_BUSY 502 v7.0.1，PR#42 熔断降级方案"
        terms = extract_query_terms(query)
        by_text = {t.text: t.kind for t in terms}

        for ent in ("T16-W1-2", "PR#42", "SQLITE_BUSY", "core/transcript_search.py", "pricing-engine", "v7.0.1", "502"):
            self.assertEqual(by_text.get(ent), "entity", f"missing entity {ent} in {terms}")
        # Masked sub-parts must NOT be re-extracted as weaker words.
        for masked_part in ("pricing", "engine", "transcript", "search", "sqlite", "busy"):
            self.assertNotIn(masked_part, {t.text.lower() for t in terms})
        # High-value CJK bigrams kept, stopwords stripped.
        self.assertIn("熔断", by_text)
        self.assertNotIn("上次", by_text)

        # Pure greetings / stopwords yield zero terms.
        self.assertEqual(extract_query_terms("你好，今天怎么样，谢谢帮我看看"), [])
        self.assertLessEqual(len(extract_query_terms(query, max_terms=4)), 4)

        # Local date parsing anchored to Saturday 2026-12-26 15:30:00 local time.
        ref_dt = datetime(2026, 12, 26, 15, 30, 0)
        ref_ms = int(ref_dt.timestamp() * 1000)

        day_start = parse_local_date_ms("2026-12-26", end_of_day=False, now_ms_val=ref_ms)
        day_end = parse_local_date_ms("2026-12-26", end_of_day=True, now_ms_val=ref_ms)
        self.assertEqual(day_end - day_start, 86_400_000 - 1)
        self.assertEqual(parse_local_date_ms("今天", end_of_day=False, now_ms_val=ref_ms), day_start)
        self.assertEqual(parse_local_date_ms("today", end_of_day=True, now_ms_val=ref_ms), day_end)

        y_start = int(datetime(2026, 12, 25, 0, 0, 0).timestamp() * 1000)
        y_end = int(datetime(2026, 12, 26, 0, 0, 0).timestamp() * 1000) - 1
        self.assertEqual(parse_local_date_ms("昨天", end_of_day=False, now_ms_val=ref_ms), y_start)
        self.assertEqual(parse_local_date_ms("yesterday", end_of_day=True, now_ms_val=ref_ms), y_end)

        ago3_start = int(datetime(2026, 12, 23, 0, 0, 0).timestamp() * 1000)
        self.assertEqual(parse_local_date_ms("3天前", end_of_day=False, now_ms_val=ref_ms), ago3_start)
        self.assertEqual(parse_local_date_ms("3 days ago", end_of_day=False, now_ms_val=ref_ms), ago3_start)

        # Previous week for Sat 2026-12-26 is Mon 2026-12-14 .. Sun 2026-12-20.
        lw_start = int(datetime(2026, 12, 14, 0, 0, 0).timestamp() * 1000)
        lw_end = int((datetime(2026, 12, 20, 0, 0, 0) + timedelta(days=1)).timestamp() * 1000) - 1
        self.assertEqual(parse_local_date_ms("上周", end_of_day=False, now_ms_val=ref_ms), lw_start)
        self.assertEqual(parse_local_date_ms("last week", end_of_day=True, now_ms_val=ref_ms), lw_end)

        since_w, until_w, cleaned = extract_date_window("昨天讨论的 pricing-engine 故障", now_ms_val=ref_ms)
        self.assertEqual((since_w, until_w), (y_start, y_end))
        self.assertNotIn("昨天", cleaned)
        self.assertIn("pricing-engine", cleaned)

        s_abs, u_abs, _ = extract_date_window("2026-12-26 的评审纪要", now_ms_val=ref_ms)
        self.assertEqual((s_abs, u_abs), (day_start, day_end))

        with self.assertRaises(ValueError):
            parse_local_date_ms("not-a-valid-date", now_ms_val=ref_ms)

    def _seed_session(self, session_id: str, messages: list[tuple[str, str, int]], *, lead_name: str = "core", harness: str = "antigravity") -> None:
        tfile = self.home / f"{harness}-{session_id}.jsonl"
        _write_jsonl(
            tfile,
            [{"role": role, "content": body, "timestamp": ts} for role, body, ts in messages],
        )
        res = sync_transcript_file(self.conn, harness=harness, session_id=session_id, file_path=tfile, lead_name=lead_name)
        self.assertTrue(res["ok"])

    def test_precheck_recall_scarcity_gate_self_match_and_fail_open(self) -> None:
        base_ts = 1766700000000
        # 6 sessions share generic word `部署` and ubiquitous entity `common-service` (df=6 > 5 -> must NOT trigger).
        for idx in range(1, 7):
            self._seed_session(
                f"sess-common-{idx}",
                [("user", f"第 {idx} 次常规部署 common-service 检查完成", base_ts + idx * 1000)],
            )
        # Rare entity `pricing-engine` in 2 sessions (df=2 <= 5 -> triggers).
        self._seed_session("sess-rare-1", [("assistant", "pricing-engine 连接池改为 16", base_ts + 20_000)])
        self._seed_session("sess-rare-2", [("user", "复盘 pricing-engine 熔断降级预案，顺便记录单字排查", base_ts + 30_000)])
        # Current session contains `current-only-token` which must be excluded to prevent self-match.
        self._seed_session("sess-cur", [("user", "刚提的 current-only-token 需求", base_ts + 40_000)])

        # 1. Greetings / generic stopwords -> zero noise.
        r_greet = precheck_recall(self.conn, "你好，今天帮我看看情况", current_session_id="sess-cur")
        self.assertFalse(r_greet["triggered"])
        self.assertEqual(r_greet["rendered"], "")

        # 2. High-DF common entity / common word (df=6 > RARE_MAX_SESSIONS=5) -> skipped.
        r_common = precheck_recall(self.conn, "查看 common-service 部署日志", current_session_id="sess-cur")
        self.assertFalse(r_common["triggered"])

        # 2b. Noisy session with 35 messages + 5 other sessions (total df=6 > 5) -> still skipped!
        self._seed_session(
            "sess-noisy-flood",
            [("assistant", f"flood-entity 第 {i} 次出现", base_ts + 50_000 + i) for i in range(35)],
        )
        for idx in range(1, 6):
            self._seed_session(f"sess-flood-extra-{idx}", [("user", f"flood-entity extra {idx}", base_ts + 500 + idx)])
        r_flood = precheck_recall(self.conn, "查一下 flood-entity", current_session_id="sess-cur")
        self.assertFalse(r_flood["triggered"])

        # 3. Single ordinary word without cue -> not trusted (zero false positive).
        r_single = precheck_recall(self.conn, "排查", current_session_id="sess-cur")
        self.assertFalse(r_single["triggered"])

        # 4. Single rare word WITH recall cue -> triggers.
        r_cue = precheck_recall(self.conn, "上次说过的排查", current_session_id="sess-cur")
        self.assertTrue(r_cue["triggered"])
        self.assertEqual(r_cue["hits"][0]["session_id"], "sess-rare-2")

        # 5. Compound low-frequency CJK words (df <= 2) -> triggers.
        r_compound = precheck_recall(self.conn, "熔断降级", current_session_id="sess-cur")
        self.assertTrue(r_compound["triggered"])
        self.assertEqual(r_compound["hits"][0]["session_id"], "sess-rare-2")

        # 6. Rare entity -> triggers and ranks newest first.
        r_entity = precheck_recall(self.conn, "pricing-engine 现在表现如何", current_session_id="sess-cur")
        self.assertTrue(r_entity["triggered"])
        self.assertEqual(r_entity["hits"][0]["session_id"], "sess-rare-2")
        self.assertTrue(r_entity["rendered"].startswith(RECALL_HEADER))

        # 7. Self-match exclusion for current_session_id.
        r_self = precheck_recall(self.conn, "current-only-token", current_session_id="sess-cur")
        self.assertFalse(r_self["triggered"])
        r_self_allowed = precheck_recall(self.conn, "current-only-token", current_session_id="sess-cur", exclude_current=False)
        self.assertTrue(r_self_allowed["triggered"])

        # 8. Fail-Open on DB error.
        closed_conn = sqlite3.connect(":memory:")
        closed_conn.close()
        r_err = precheck_recall(closed_conn, "pricing-engine", current_session_id="sess-cur")
        self.assertTrue(r_err["ok"])
        self.assertFalse(r_err["triggered"])
        self.assertTrue(r_err["trace"]["failed"])

    def test_truncation_marker_and_400_token_budget(self) -> None:
        base_ts = 1766700000000
        long_bodies = [
            f"第{i}次讨论 quota-guard 策略：" + ("中文超长架构评审细节记录" * 45)
            for i in range(1, 4)
        ]
        for idx, body in enumerate(long_bodies, 1):
            self._seed_session(f"sess-long-{idx}", [("assistant", body, base_ts + idx * 5000)])

        res = precheck_recall(self.conn, "quota-guard", current_session_id="sess-now", max_hits=3, token_budget=POINTER_TOKEN_BUDGET)
        self.assertTrue(res["triggered"])
        self.assertEqual(len(res["hits"]), 3)
        self.assertLessEqual(res["estimated_tokens"], POINTER_TOKEN_BUDGET)
        self.assertLessEqual(_estimate_tokens(res["rendered"]), POINTER_TOKEN_BUDGET)
        self.assertTrue(res["rendered"].startswith(RECALL_HEADER))
        for hit in res["hits"]:
            self.assertTrue(hit["truncated"])
            self.assertIn(f"(原文 {hit['body_chars']} 字)", hit["snippet"])
            self.assertIn(f"(原文 {hit['body_chars']} 字)", res["rendered"])

        # Tight budget shrinks snippets and/or drops trailing hits while strictly staying <= budget.
        tight = render_recall_pointers(res["hits"], token_budget=110)
        self.assertTrue(tight.startswith(RECALL_HEADER))
        self.assertLessEqual(_estimate_tokens(tight), 110)

        # Short body does NOT falsely emit `(原文 N 字)`.
        short_rendered = render_recall_pointers(
            [{"session_id": "s-short", "seq": 1, "role": "user", "created_at_ms": base_ts, "body": "简短原话", "body_chars": 4, "snippet": "简短原话"}],
            token_budget=400,
        )
        self.assertIn("简短原话", short_rendered)
        self.assertNotIn("(原文", short_rendered)

    def test_two_stage_search_filters_cursor_and_read_context_pagination(self) -> None:
        d1 = int(datetime(2026, 12, 24, 10, 0, 0).timestamp() * 1000)
        d2 = int(datetime(2026, 12, 25, 14, 0, 0).timestamp() * 1000)
        long_target = "TARGET_START_" + ("核心架构决策段落内容0123456789" * 260) + "_TARGET_END"
        self.assertGreater(len(long_target), 5000)

        self._seed_session(
            "sess-a",
            [
                ("user", "seq1 前情提要 alpha-router", d1),
                ("assistant", "seq2 分析 alpha-router 延迟", d1 + 1000),
                ("report", long_target, d2),
                ("user", "seq4 确认 alpha-router 上线", d2 + 1000),
                ("assistant", "seq5 alpha-router 监控正常", d2 + 2000),
            ],
            lead_name="lead-a",
        )
        self._seed_session("sess-b", [("user", "另一组 beta-worker 与 alpha-router 联动", d2 + 3000)], lead_name="lead-b")

        # Stage-1: FTS5 search + metadata filters + cursor pagination.
        p1 = search_transcripts(self.conn, query="alpha-router", lead_name="lead-a", limit=2)
        self.assertEqual(p1["mode"], "fts5")
        self.assertEqual(p1["total"], 4)
        self.assertEqual(p1["count"], 2)
        self.assertIsNotNone(p1["next_cursor"])

        p2 = search_transcripts(self.conn, query="alpha-router", lead_name="lead-a", limit=2, cursor=p1["next_cursor"])
        self.assertEqual(p2["count"], 2)
        self.assertIsNone(p2["next_cursor"])
        self.assertEqual({x["seq"] for x in p1["items"] + p2["items"]}, {1, 2, 4, 5})

        # Date filter, role filter, exclude_session_id, and relaxed OR fallback.
        by_date = search_transcripts(self.conn, query="alpha-router", since="2026-12-25", until="2026-12-25", exclude_session_id="sess-b")
        self.assertEqual({x["seq"] for x in by_date["items"]}, {4, 5})

        by_role = search_transcripts(self.conn, query="核心架构决策", role="report")
        self.assertEqual(by_role["count"], 1)
        self.assertTrue(by_role["items"][0]["truncated"])
        self.assertIn(f"(原文 {len(long_target)} 字)", by_role["items"][0]["snippet"])

        relaxed = search_transcripts(self.conn, query="beta-worker nonexistenttermxyz")
        self.assertTrue(relaxed["relaxed"])
        self.assertEqual(relaxed["count"], 1)

        # Stage-2: read_transcript_context ± around + offset pagination reconstructs exact full body.
        r_page1 = read_transcript_context(self.conn, session_id="sess-a", seq=3, around=2, offset=0, max_chars=2400)
        self.assertTrue(r_page1["ok"])
        self.assertTrue(r_page1["found"])
        self.assertEqual([m["seq"] for m in r_page1["before"]], [1, 2])
        self.assertEqual([m["seq"] for m in r_page1["after"]], [4, 5])
        self.assertEqual(r_page1["next_offset"], 2400)

        reconstructed = r_page1["target"]["body"]
        nxt = r_page1["next_offset"]
        while nxt is not None:
            pg = read_transcript_context(self.conn, session_id="sess-a", seq=3, around=0, offset=nxt, max_chars=2400)
            reconstructed += pg["target"]["body"]
            nxt = pg["next_offset"]
        self.assertEqual(reconstructed, long_target)

        # Explicit OR query and metadata-only scan mode.
        or_res = search_transcripts(self.conn, query="beta-worker OR seq1")
        self.assertEqual(or_res["count"], 2)
        scan_res = search_transcripts(self.conn, lead_name="lead-b")
        self.assertEqual(scan_res["mode"], "scan")
        self.assertEqual(scan_res["count"], 1)

        # Missing message returns clean found=False.
        missing = read_transcript_context(self.conn, session_id="sess-a", seq=999)
        self.assertFalse(missing["ok"])
        self.assertFalse(missing["found"])

        # Missing transcript file returns clean ok=False.
        miss_sync = sync_transcript_file(self.conn, harness="antigravity", session_id="s-miss", file_path=self.home / "nope.jsonl")
        self.assertFalse(miss_sync["ok"])
        self.assertEqual(miss_sync["synced"], 0)

    def test_fts5_unavailable_graceful_like_fallback(self) -> None:
        raw = sqlite3.connect(":memory:", isolation_level=None)
        raw.row_factory = sqlite3.Row
        try:
            raw.execute("BEGIN IMMEDIATE")
            fake_fts_missing = (
                "CREATE VIRTUAL TABLE IF NOT EXISTS transcript_messages_fts "
                "USING fts5_unavailable_sim(search_tokens)",
                *V7_FTS_DDL_STATEMENTS[1:],
            )
            self.assertFalse(apply_v7_ddl(raw, fts_statements=fake_fts_missing))
            raw.execute("COMMIT")

            tfile = self.home / "no-fts.jsonl"
            _write_jsonl(
                tfile,
                [
                    {"role": "user", "content": "无 FTS5 环境测试 fallback-engine 熔断降级", "timestamp": 1766700001000},
                    {"role": "assistant", "content": "确认 fallback-engine 降级路径正常", "timestamp": 1766700002000},
                ],
            )
            sync_res = sync_transcript_file(raw, harness="codex", session_id="s-nofts", file_path=tfile, lead_name="core")
            self.assertEqual(sync_res["synced"], 2)

            s_res = search_transcripts(raw, query="fallback-engine 熔断")
            self.assertEqual(s_res["mode"], "like")
            self.assertEqual(s_res["count"], 1)
            self.assertEqual(s_res["items"][0]["seq"], 1)

            p_res = precheck_recall(raw, "检查 fallback-engine 表现", current_session_id="s-other")
            self.assertTrue(p_res["triggered"])
            self.assertEqual(p_res["hits"][0]["session_id"], "s-nofts")
            self.assertTrue(p_res["rendered"].startswith(RECALL_HEADER))

            c_res = read_transcript_context(raw, session_id="s-nofts", seq=1, around=1)
            self.assertTrue(c_res["found"])
            self.assertEqual([m["seq"] for m in c_res["messages"]], [1, 2])
        finally:
            raw.close()

    def test_p1_4_and_p2_2_credential_redaction_and_zero_byte_cursor_reset(self) -> None:
        # P1-4: Secrets redacted on ingest AND across search / read / precheck / render_recall_pointers.
        jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        tfile = self.home / "secrets.jsonl"
        _write_jsonl(
            tfile,
            [
                {
                    "role": "user",
                    "content": (
                        f"排查 billing-gateway-99 问题，带 key sk-proj-TranscriptLeak1234567890 "
                        f"和 {jwt_tok} 以及 {{\"api_key\": \"json_secret_value_88\"}}"
                    ),
                    "timestamp": 1766700001000,
                },
            ],
        )
        sync_res = sync_transcript_file(self.conn, harness="antigravity", session_id="s-sec", file_path=tfile, lead_name="core")
        self.assertEqual(sync_res["synced"], 1)

        # Even raw DB row must already be redacted at ingest.
        raw_body = str(
            self.conn.execute("SELECT body FROM transcript_messages WHERE session_id = 's-sec'").fetchone()["body"]
        )
        for leak in ("TranscriptLeak1234567890", jwt_tok, "json_secret_value_88"):
            self.assertNotIn(leak, raw_body)

        # Simulate a legacy pre-existing unredacted row in DB -> search/read/precheck MUST still redact on output.
        self.conn.execute(
            "INSERT INTO transcript_messages(harness, session_id, lead_name, seq, role, created_at_ms, body, body_chars, search_tokens) "
            "VALUES ('antigravity', 's-legacy', 'core', 1, 'assistant', 1766700002000, ?, 120, 'legacy-secret-entity bearer')",
            ("legacy-secret-entity Bearer legacy_bearer_secret_99887766 -----BEGIN RSA PRIVATE KEY-----\nMIIELegacy99",),
        )
        sr = search_transcripts(self.conn, query="legacy-secret-entity")
        self.assertNotIn("legacy_bearer_secret_99887766", json.dumps(sr))
        self.assertNotIn("MIIELegacy99", json.dumps(sr))

        rd = read_transcript_context(self.conn, session_id="s-legacy", seq=1)
        self.assertNotIn("legacy_bearer_secret_99887766", json.dumps(rd))
        self.assertNotIn("MIIELegacy99", json.dumps(rd))

        pre = precheck_recall(self.conn, "请核对 legacy-secret-entity 状态", current_session_id="s-cur")
        self.assertTrue(pre["triggered"])
        self.assertNotIn("legacy_bearer_secret_99887766", pre["rendered"])
        self.assertNotIn("MIIELegacy99", pre["rendered"])

        # P2-2: Truncating a transcript file to 0 bytes persists byte_offset=0, last_seq=0 in transcript_cursors.
        zfile = self.home / "zero-trunc.jsonl"
        _write_jsonl(
            zfile,
            [
                {"role": "user", "content": "第一条消息 " + ("X" * 60), "timestamp": 1766700001000},
                {"role": "assistant", "content": "第二条消息 " + ("Y" * 60), "timestamp": 1766700002000},
            ],
        )
        z1 = sync_transcript_file(self.conn, harness="claude", session_id="s-zero", file_path=zfile, lead_name="core")
        self.assertEqual(z1["synced"], 2)
        old_offset = z1["byte_offset"]
        self.assertGreater(old_offset, 100)

        # Truncate to 0 bytes -> cursor row MUST be persisted as (0, 0).
        zfile.write_bytes(b"")
        z2 = sync_transcript_file(self.conn, harness="claude", session_id="s-zero", file_path=zfile, lead_name="core")
        self.assertTrue(z2["ok"])
        self.assertTrue(z2["reset"])
        self.assertEqual(z2["byte_offset"], 0)
        self.assertEqual(z2["last_seq"], 0)
        cur = self.conn.execute(
            "SELECT byte_offset, last_seq FROM transcript_cursors WHERE harness = 'claude' AND session_id = 's-zero'"
        ).fetchone()
        self.assertEqual((int(cur["byte_offset"]), int(cur["last_seq"])), (0, 0))

        # Re-growing past the previous offset syncs from byte 0 without skipping or UNIQUE collision.
        _write_jsonl(
            zfile,
            [{"role": "user", "content": "zero-after-regrow-marker " + ("Z" * (old_offset + 50)), "timestamp": 1766700009000}],
        )
        z3 = sync_transcript_file(self.conn, harness="claude", session_id="s-zero", file_path=zfile, lead_name="core")
        self.assertTrue(z3["ok"])
        self.assertEqual(z3["synced"], 1)
        self.assertEqual(z3["byte_offset"], zfile.stat().st_size)
        found = search_transcripts(self.conn, query="zero-after-regrow-marker", session_id="s-zero")
        self.assertEqual(found["count"], 1)


if __name__ == "__main__":
    unittest.main()
