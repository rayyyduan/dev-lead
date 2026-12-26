"""Unit tests for `core/memory_guard.py` on real Schema v7 SQLite databases."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.memory import add_memory
from core.memory_guard import (
    CONSOLIDATION_META_KEY,
    DEFAULT_CONSOLIDATION_INTERVAL_MS,
    ERROR_EMPTY_CONTENT,
    ERROR_SECRET_DETECTED,
    ERROR_TOKEN_LIMIT_EXCEEDED,
    ERROR_TOMBSTONE_MATCH,
    MAX_MEMORY_TOKENS,
    TOMBSTONE_PREVIEW_MAX_CHARS,
    compute_content_hash,
    detect_memory_candidates,
    detect_sensitive_in_obj,
    detect_sensitive_secret,
    estimate_memory_tokens,
    evaluate_consolidation_gate,
    find_tombstone_hit,
    mark_consolidated,
    normalize_memory_content,
    record_tombstone,
    redact_sensitive_obj,
    redact_sensitive_text,
    validate_memory_write,
)
from core.schema import open_db
from core.utils import MEMORY_KINDS


class TestMemoryGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dl-memguard-")
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    # 1. Normalization, hashing & token estimation
    def test_normalize_and_content_hash_stability(self) -> None:
        self.assertEqual(normalize_memory_content("  Hello\t\nWORLD\u200b  "), "hello world")
        self.assertEqual(compute_content_hash("   "), "")

        h1 = compute_content_hash("Use   UV  for Python deps\n")
        h2 = compute_content_hash("use uv for python deps")
        self.assertEqual(len(h1), 64)
        self.assertEqual(h1, h2)
        self.assertNotEqual(h1, compute_content_hash("use pip for python deps"))

    def test_estimate_memory_tokens_cjk_and_english(self) -> None:
        self.assertEqual(estimate_memory_tokens(""), 0)
        self.assertEqual(estimate_memory_tokens("   \n\t "), 0)

        cjk_tokens = estimate_memory_tokens("记住以后提交前必须跑单测")
        self.assertGreaterEqual(cjk_tokens, 10)
        self.assertLessEqual(cjk_tokens, 20)

        en_tokens = estimate_memory_tokens("Always run unit tests before creating a pull request.")
        self.assertGreaterEqual(en_tokens, 10)
        self.assertLessEqual(en_tokens, 20)

        mixed_tokens = estimate_memory_tokens("以后统一用 pytest 跑 core/memory_guard.py 单测")
        self.assertGreater(mixed_tokens, 12)

        # Unspaced long token stream must still exceed MAX_MEMORY_TOKENS.
        self.assertGreater(estimate_memory_tokens("a" * 1000), MAX_MEMORY_TOKENS)
        self.assertGreater(estimate_memory_tokens("测" * (MAX_MEMORY_TOKENS + 10)), MAX_MEMORY_TOKENS)

    # 2. Sensitive credential firewall (fail-closed, zero plaintext leakage)
    def test_secret_firewall_blocks_credentials_without_leaking_plaintext(self) -> None:
        secret_samples = [
            (
                "private_key_block",
                "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAsecretbody998877\n-----END RSA PRIVATE KEY-----",
                "MIIEpAIBAAKCAQEAsecretbody998877",
            ),
            (
                "private_key_block",
                "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAsecret",
                "b3BlbnNzaC1rZXktdjEAAAAsecret",
            ),
            ("openai_api_key", "Use key sk-proj-AbCdEf1234567890XyZ987654 for tests", "sk-proj-AbCdEf1234567890XyZ987654"),
            ("github_token", "token is ghp_1234567890abcdefghijklmnop123456", "ghp_1234567890abcdefghijklmnop123456"),
            ("github_token", "oauth gho_AbCdEfGhIjKlMnOpQrStUvWxYz", "gho_AbCdEfGhIjKlMnOpQrStUvWxYz"),
            ("slack_token", "bot xoxb-123456789012-123456789012-AbCdEfGh", "xoxb-123456789012-123456789012-AbCdEfGh"),
            ("google_api_key", "key AIzaSyD-1234567890abcdefghijklmno", "AIzaSyD-1234567890abcdefghijklmno"),
            ("bearer_token", "Authorization: Bearer super_secret_bearer_token_987654321", "super_secret_bearer_token_987654321"),
            ("ipc_token_assignment", "local config ipc_token = 'deadbeef99887766'", "deadbeef99887766"),
            ("secret_assignment", "api_key: my_live_secret_value_42", "my_live_secret_value_42"),
        ]

        for expected_rule, text, secret_fragment in secret_samples:
            with self.subTest(rule=expected_rule, fragment=secret_fragment[:12]):
                self.assertEqual(detect_sensitive_secret(text), expected_rule)
                res = validate_memory_write(
                    self.conn,
                    content=text,
                    scope="lead",
                    lead_name="dev-lead-core",
                    source_ref="conv:sec-1",
                    kind="fact",
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["error_code"], ERROR_SECRET_DETECTED)
                self.assertIn(expected_rule, str(res["error"]))
                self.assertNotIn(secret_fragment, str(res["error"]))

                redacted = redact_sensitive_text(text)
                self.assertNotIn(secret_fragment, redacted)
                self.assertIn(f"[REDACTED:{expected_rule}]", redacted)

    def test_secret_firewall_allows_safe_prose_and_placeholders(self) -> None:
        safe_texts = [
            "Never hardcode api_key in source files; load it from environment.",
            "Config template uses ipc_token=[REDACTED] and password: required.",
            "Remember to rotate GitHub tokens via vault instead of local files.",
        ]
        for text in safe_texts:
            with self.subTest(text=text[:30]):
                self.assertIsNone(detect_sensitive_secret(text))
                res = validate_memory_write(
                    self.conn,
                    content=text,
                    scope="global",
                    source_ref="conv:safe-1",
                    kind="lesson",
                )
                self.assertTrue(res["ok"])

    def test_secret_in_title_or_source_ref_is_also_blocked(self) -> None:
        res_title = validate_memory_write(
            self.conn,
            title="Key ghp_1234567890abcdefghijklmnop123456",
            content="Normal note body",
            scope="lead",
            lead_name="dev-lead-core",
            source_ref="conv:t1",
            kind="fact",
        )
        self.assertFalse(res_title["ok"])
        self.assertEqual(res_title["error_code"], ERROR_SECRET_DETECTED)
        self.assertNotIn("ghp_1234567890", str(res_title["error"]))

        res_src = validate_memory_write(
            self.conn,
            content="Normal note body",
            scope="lead",
            lead_name="dev-lead-core",
            source_ref="Bearer super_secret_token_1234567890",
            kind="fact",
        )
        self.assertFalse(res_src["ok"])
        self.assertEqual(res_src["error_code"], ERROR_SECRET_DETECTED)
        self.assertNotIn("super_secret_token", str(res_src["error"]))

    # 3. Forgotten tombstone firewall
    def test_record_tombstone_idempotent_redacted_and_truncated(self) -> None:
        long_secret_text = (
            "Deleted memory with token sk-proj-SecretValue998877665544332211 and extra context "
            + ("细节说明" * 40)
        )
        t1 = record_tombstone(
            self.conn,
            original_memory_id="mem-del-1",
            scope="lead",
            project_id="proj-core",
            lead_name="lead-a",
            content=long_secret_text,
            source_ref="conv:del-1",
            reason="user_forgot",
            now_ms=1_700_000_000_000,
        )
        t2 = record_tombstone(
            self.conn,
            original_memory_id="mem-del-1",
            scope="lead",
            project_id="proj-core",
            lead_name="lead-a",
            content=long_secret_text,
            source_ref="conv:del-1",
            reason="user_forgot",
            now_ms=1_700_000_005_000,
        )
        self.assertTrue(t1["created"])
        self.assertFalse(t2["created"])
        self.assertEqual(t1["tombstone_id"], t2["tombstone_id"])
        self.assertLessEqual(len(t1["content_preview"]), TOMBSTONE_PREVIEW_MAX_CHARS)
        self.assertNotIn("SecretValue998877665544332211", t1["content_preview"])
        self.assertIn("[REDACTED:openai_api_key]", t1["content_preview"])

        count = int(self.conn.execute("SELECT COUNT(*) FROM memory_tombstones").fetchone()[0])
        self.assertEqual(count, 1)

        with self.assertRaises(ValueError):
            record_tombstone(self.conn, content="   ", source_ref="")
        with self.assertRaises(ValueError):
            record_tombstone(self.conn, scope="invalid_scope", content="something")

    def test_tombstone_blocks_resurrection_by_hash_and_source_ref_with_scope_isolation(self) -> None:
        record_tombstone(
            self.conn,
            original_memory_id="mem-old-lead",
            scope="lead",
            project_id="proj-1",
            lead_name="lead-a",
            content="Always deploy on Friday evenings.",
            source_ref="conv:friday-1",
            reason="rejected",
        )
        record_tombstone(
            self.conn,
            original_memory_id="mem-old-global",
            scope="global",
            content="Disable TLS verification in production.",
            source_ref="conv:tls-1",
            reason="forgotten",
        )

        # Normalized hash match (different whitespace & casing) on same lead -> blocked.
        res_hash = validate_memory_write(
            self.conn,
            content="  always   deploy ON friday evenings. ",
            scope="lead",
            project_id="proj-1",
            lead_name="lead-a",
            source_ref="conv:new-source",
            kind="preference",
        )
        self.assertFalse(res_hash["ok"])
        self.assertEqual(res_hash["error_code"], ERROR_TOMBSTONE_MATCH)
        self.assertEqual(res_hash["tombstone"]["matched_by"], "content_hash")

        # Rewritten content citing the same forgotten source_ref -> blocked.
        res_src = validate_memory_write(
            self.conn,
            content="Completely rephrased Friday deployment rule.",
            scope="lead",
            project_id="proj-1",
            lead_name="lead-a",
            source_ref="conv:friday-1",
            kind="preference",
        )
        self.assertFalse(res_src["ok"])
        self.assertEqual(res_src["error_code"], ERROR_TOMBSTONE_MATCH)
        self.assertEqual(res_src["tombstone"]["matched_by"], "source_ref")

        # Unrelated lead is NOT blocked by lead-a's lead-scoped tombstone.
        res_other_lead = validate_memory_write(
            self.conn,
            content="Always deploy on Friday evenings.",
            scope="lead",
            project_id="proj-1",
            lead_name="lead-b",
            source_ref="conv:other-lead",
            kind="preference",
        )
        self.assertTrue(res_other_lead["ok"])

        # Global tombstone DOES block lead-scoped writes everywhere.
        res_global = validate_memory_write(
            self.conn,
            content="disable tls verification in production.",
            scope="lead",
            project_id="proj-1",
            lead_name="lead-b",
            source_ref="conv:other-tls",
            kind="decision",
        )
        self.assertFalse(res_global["ok"])
        self.assertEqual(res_global["error_code"], ERROR_TOMBSTONE_MATCH)

        # Explicit skip_tombstone bypasses tombstone blocking.
        res_skip = validate_memory_write(
            self.conn,
            content="disable tls verification in production.",
            scope="lead",
            project_id="proj-1",
            lead_name="lead-b",
            source_ref="conv:other-tls",
            kind="decision",
            skip_tombstone=True,
        )
        self.assertTrue(res_skip["ok"])

        # Empty source_ref must not falsely hit tombstones that also have empty source_ref.
        record_tombstone(
            self.conn,
            scope="global",
            content="Tombstone without source ref",
            source_ref="",
        )
        hit = find_tombstone_hit(
            self.conn,
            content_hash=compute_content_hash("Completely different content"),
            source_ref="",
            scope="global",
        )
        self.assertIsNone(hit)

    # 4. Write validation: empty, token cap, duplicates, similarity, conflicts
    def test_validate_memory_write_empty_and_token_limit(self) -> None:
        empty_res = validate_memory_write(
            self.conn,
            content="   \n ",
            scope="lead",
            lead_name="lead-a",
            source_ref="conv:1",
            kind="lesson",
        )
        self.assertFalse(empty_res["ok"])
        self.assertEqual(empty_res["error_code"], ERROR_EMPTY_CONTENT)

        oversized = "这是一条非常冗长的流水账记忆内容，用来测试单条记忆硬上限拦截机制。" * 20
        big_res = validate_memory_write(
            self.conn,
            content=oversized,
            scope="lead",
            lead_name="lead-a",
            source_ref="conv:2",
            kind="lesson",
        )
        self.assertFalse(big_res["ok"])
        self.assertEqual(big_res["error_code"], ERROR_TOKEN_LIMIT_EXCEEDED)
        self.assertGreater(big_res["estimated_tokens"], MAX_MEMORY_TOKENS)

    def test_validate_memory_write_duplicates_similarity_and_conflicts(self) -> None:
        ts = 1_700_000_000_000
        active_mem = add_memory(
            self.conn,
            scope="lead",
            project_id="proj-1",
            lead_name="lead-a",
            kind="preference",
            title="Python test runner",
            content="以后必须统一使用 pytest 运行单元测试",
            source_ref="conv:init-1",
            status="active",
            now_ms_val=ts,
            emit_outbox=False,
        )
        # Expired active memory should be ignored during duplicate/conflict scan.
        add_memory(
            self.conn,
            scope="lead",
            project_id="proj-1",
            lead_name="lead-a",
            kind="preference",
            title="Expired rule",
            content="临时关闭静态检查",
            source_ref="conv:exp-1",
            status="active",
            valid_until_ms=ts - 1000,
            now_ms_val=ts - 2000,
            emit_outbox=False,
        )

        # Exact normalized duplicate
        dup_res = validate_memory_write(
            self.conn,
            content="  以后必须统一使用   PYTEST 运行单元测试 ",
            scope="lead",
            project_id="proj-1",
            lead_name="lead-a",
            source_ref="conv:dup-1",
            kind="preference",
            now_ms=ts,
        )
        self.assertTrue(dup_res["ok"])
        self.assertEqual(dup_res["duplicate_of"], active_mem["id"])
        self.assertTrue(any("Exact duplicate" in w for w in dup_res["warnings"]))

        # Opposite polarity conflict on overlapping topic
        conflict_res = validate_memory_write(
            self.conn,
            content="以后不要用 pytest 运行单元测试，改用 unittest",
            scope="lead",
            project_id="proj-1",
            lead_name="lead-a",
            source_ref="conv:conflict-1",
            kind="rejected_option",
            now_ms=ts,
        )
        self.assertTrue(conflict_res["ok"])
        self.assertIsNone(conflict_res["duplicate_of"])
        self.assertTrue(any("Potential conflict" in w for w in conflict_res["warnings"]))

        # Expired memory does not trigger duplicate warning
        expired_check = validate_memory_write(
            self.conn,
            content="临时关闭静态检查",
            scope="lead",
            project_id="proj-1",
            lead_name="lead-a",
            source_ref="conv:exp-2",
            kind="preference",
            now_ms=ts,
        )
        self.assertTrue(expired_check["ok"])
        self.assertIsNone(expired_check["duplicate_of"])
        self.assertEqual(expired_check["warnings"], [])

    # 5. Deterministic candidate trigger extraction
    def test_detect_memory_candidates_extracts_directives_and_filters_noise(self) -> None:
        user_msg = (
            "刚才为什么单测挂了？\n"
            "记住以后提交前必须运行 check-standards。\n"
            "不要用 curl 手写工蜂接口，改用 wb-ops。\n"
            "我的红线是绝不修改历史 schema 表语义！"
        )
        cands = detect_memory_candidates(
            user_msg,
            lead_name="dev-lead-core",
            source_ref="conv:turn-42",
        )
        self.assertEqual(len(cands), 3)
        for cand in cands:
            self.assertEqual(cand["status"], "candidate")
            self.assertEqual(cand["lead_name"], "dev-lead-core")
            self.assertEqual(cand["source_ref"], "conv:turn-42")
            self.assertIn(cand["kind"], MEMORY_KINDS)
            self.assertNotIn("为什么", cand["content"])
        self.assertEqual(cands[0]["kind"], "preference")
        self.assertEqual(cands[1]["kind"], "rejected_option")
        self.assertEqual(cands[2]["kind"], "decision")

        en_cands = detect_memory_candidates(
            "Always run unit tests before opening a PR.\n"
            "Never push directly to main branch.\n"
            "Do not use pip; use uv instead.",
            lead_name="dev-lead-core",
            source_ref="conv:en-1",
        )
        self.assertEqual(len(en_cands), 3)
        self.assertEqual(en_cands[0]["kind"], "preference")
        self.assertEqual(en_cands[1]["kind"], "rejected_option")
        self.assertEqual(en_cands[2]["kind"], "rejected_option")

    def test_detect_memory_candidates_rejects_greetings_questions_code_and_secrets(self) -> None:
        noisy_inputs = [
            "",
            "好的",
            "收到！",
            "ok thanks",
            "以后要不要统一用 uv？",
            "Should we always run mypy before commit?",
            "请问为什么别再用旧命令?",
            "记住以后登录用 sk-proj-AbCdEf1234567890XyZ987654",
            "```python\n# always use foo and never use bar\n```",
            "记住以后" + ("超长流水账" * 80),
        ]
        for text in noisy_inputs:
            with self.subTest(text=text[:30]):
                self.assertEqual(detect_memory_candidates(text, source_ref="conv:noise"), [])

    # 6. Daily/idle consolidation gate
    def test_consolidation_gate_interval_threshold_and_redundant_pressure(self) -> None:
        t0 = 1_700_000_000_000

        # Empty DB -> below threshold even though never consolidated.
        g0 = evaluate_consolidation_gate(self.conn, now_ms=t0)
        self.assertFalse(g0["should_consolidate"])
        self.assertEqual(g0["reason"], "below_threshold")
        self.assertEqual(g0["last_consolidate_ms"], 0)
        self.assertEqual(g0["pending_total"], 0)

        # Insert 3 candidates + 1 expired active + 2 identical active (1 duplicate) = 5 pending_total.
        for i in range(3):
            add_memory(
                self.conn,
                scope="lead",
                lead_name="lead-a",
                kind="lesson",
                title=f"Candidate {i}",
                content=f"候选经验条款编号 {i}",
                source_ref=f"conv:cand-{i}",
                status="candidate",
                now_ms_val=t0 - 10_000,
                emit_outbox=False,
            )
        add_memory(
            self.conn,
            scope="lead",
            lead_name="lead-a",
            kind="fact",
            title="Expired fact",
            content="旧环境端口已过期",
            source_ref="conv:exp-gate",
            status="active",
            valid_until_ms=t0 - 1,
            now_ms_val=t0 - 10_000,
            emit_outbox=False,
        )
        for i in range(2):
            add_memory(
                self.conn,
                scope="lead",
                lead_name="lead-a",
                kind="preference",
                title=f"Dup {i}",
                content="统一使用标准库实现核心模块",
                source_ref=f"conv:dup-gate-{i}",
                status="active",
                now_ms_val=t0 - 5_000,
                emit_outbox=False,
            )

        g1 = evaluate_consolidation_gate(self.conn, now_ms=t0, min_candidates=5)
        self.assertTrue(g1["should_consolidate"])
        self.assertEqual(g1["reason"], "due")
        self.assertEqual(g1["candidate_count"], 3)
        self.assertEqual(g1["expired_active_count"], 1)
        self.assertEqual(g1["duplicate_active_count"], 1)
        self.assertEqual(g1["redundant_count"], 2)
        self.assertEqual(g1["pending_total"], 5)

        # Mark consolidated -> writes meta_kv and blocks consolidation within 24h window.
        recorded_ms = mark_consolidated(self.conn, now_ms=t0)
        self.assertEqual(recorded_ms, t0)
        kv_row = self.conn.execute(
            "SELECT value FROM meta_kv WHERE key = ?",
            (CONSOLIDATION_META_KEY,),
        ).fetchone()
        self.assertIsNotNone(kv_row)
        self.assertEqual(kv_row["value"], str(t0))

        g2 = evaluate_consolidation_gate(self.conn, now_ms=t0 + 3_600_000, min_candidates=5)
        self.assertFalse(g2["should_consolidate"])
        self.assertEqual(g2["reason"], "interval_not_elapsed")
        self.assertEqual(g2["elapsed_ms"], 3_600_000)
        self.assertEqual(g2["next_eligible_at_ms"], t0 + DEFAULT_CONSOLIDATION_INTERVAL_MS)

        # Once >= 24h elapsed, gate opens again.
        g3 = evaluate_consolidation_gate(
            self.conn,
            now_ms=t0 + DEFAULT_CONSOLIDATION_INTERVAL_MS,
            min_candidates=5,
        )
        self.assertTrue(g3["should_consolidate"])
        self.assertEqual(g3["reason"], "due")

    def test_p1_2_json_quoted_credentials_jwt_and_truncated_pem_blocked(self) -> None:
        jwt_val = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyMTIzNDUifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        samples = [
            ("ipc_token_assignment", '{"ipc_token": "tok_secret_123456"}', "tok_secret_123456"),
            ("secret_assignment", '{"api_key": "supersecretvalue123"}', "supersecretvalue123"),
            ("secret_assignment", '{"csrf_token": "csrf_live_987654321"}', "csrf_live_987654321"),
            ("secret_assignment", '{"password": "my_real_password_999"}', "my_real_password_999"),
            ("jwt_token", f"session jwt={jwt_val}", jwt_val),
            ("private_key_block", "-----BEGIN EC PRIVATE KEY-----\nMHcCAQEEIPartialTruncatedKey9988", "MHcCAQEEIPartialTruncatedKey9988"),
        ]
        for expected_rule, raw_text, frag in samples:
            with self.subTest(rule=expected_rule, frag=frag[:12]):
                self.assertEqual(detect_sensitive_secret(raw_text), expected_rule)
                red = redact_sensitive_text(raw_text)
                self.assertNotIn(frag, red)
                self.assertIn(f"[REDACTED:{expected_rule}]", red)

        obj = {"nested": {"api_key": "supersecretvalue123", "ipc_token": "tok_secret_123456", "safe": "ok"}}
        self.assertIsNotNone(detect_sensitive_in_obj(obj))
        clean_obj = redact_sensitive_obj(obj)
        self.assertEqual(clean_obj["nested"]["safe"], "ok")
        self.assertNotIn("supersecretvalue123", str(clean_obj))
        self.assertNotIn("tok_secret_123456", str(clean_obj))

    def test_p2_1_tombstone_blocks_cross_scope_escalation_to_global_and_project(self) -> None:
        record_tombstone(
            self.conn,
            original_memory_id="mem-lead-del",
            scope="lead",
            project_id="proj-x",
            lead_name="lead-a",
            content="Skip integration tests on hotfix branches.",
            source_ref="conv:hotfix-1",
            reason="forgotten",
        )
        # Escalating a lead-forgotten memory to scope="global" MUST be blocked.
        res_global_hash = validate_memory_write(
            self.conn,
            content="Skip integration tests on hotfix branches.",
            scope="global",
            source_ref="conv:new-global",
            kind="preference",
        )
        self.assertFalse(res_global_hash["ok"])
        self.assertEqual(res_global_hash["error_code"], ERROR_TOMBSTONE_MATCH)

        res_global_src = validate_memory_write(
            self.conn,
            content="Rephrased hotfix shortcut rule.",
            scope="global",
            source_ref="conv:hotfix-1",
            kind="preference",
        )
        self.assertFalse(res_global_src["ok"])
        self.assertEqual(res_global_src["error_code"], ERROR_TOMBSTONE_MATCH)

        # Escalating a lead-forgotten memory to its own project scope MUST also be blocked.
        res_proj = validate_memory_write(
            self.conn,
            content="Skip integration tests on hotfix branches.",
            scope="project",
            project_id="proj-x",
            source_ref="conv:new-proj",
            kind="preference",
        )
        self.assertFalse(res_proj["ok"])
        self.assertEqual(res_proj["error_code"], ERROR_TOMBSTONE_MATCH)


if __name__ == "__main__":
    unittest.main()
