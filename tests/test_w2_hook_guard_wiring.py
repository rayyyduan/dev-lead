"""Tests for W2 hot-path wiring: PreTurn recall/memory-hint/reset, Gate+Service TurnBudgetTracker, and install.sh sidecar reload."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core.gate import evaluate_pre_tool_use  # noqa: E402
from runtime.service import DevLeadServiceServer, send_service_request  # noqa: E402
from plugins.extensions.recall.transcript_search import POINTER_TOKEN_BUDGET, _estimate_tokens  # noqa: E402
from plugins.extensions.recall.turn_guard import ENV_TURN_GUARD_MODE, TurnBudgetTracker  # noqa: E402

HOOK_PATH = REPO_ROOT / "hooks" / "dev-lead-hook.py"
INSTALL_SH = REPO_ROOT / "install.sh"


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("dev_lead_hook_w2_test", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _append_jsonl(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _extract_injected_text(res: dict) -> str:
    if not res:
        return ""
    if "injectSteps" in res:
        return "\n".join(
            str(step.get("systemMessage", {}).get("systemMessage", ""))
            for step in res.get("injectSteps", [])
        )
    if "hookSpecificOutput" in res:
        return str(res["hookSpecificOutput"].get("additionalContext") or "")
    return str(res.get("additional_context") or "")


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


class TestW2PreTurnRecallAndMemoryHints(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_hook_module()
        self.tmp = tempfile.TemporaryDirectory(prefix="dlw2h-")
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.art_a = self.root / "brain-a"
        self.art_b = self.root / "brain-b"
        self.tr_a = self.art_a / ".system_generated" / "logs" / "transcript.jsonl"
        self.tr_b = self.art_b / ".system_generated" / "logs" / "transcript.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _pre_inv(self, *, conv_id: str, art_dir: Path, transcript: Path, last_input: str, tracker: TurnBudgetTracker | None = None) -> dict:
        return self.mod.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": conv_id,
                "artifactDirectoryPath": str(art_dir),
                "transcriptPath": str(transcript),
                "lastUserInput": last_input,
                "cwd": str(self.root / "repo"),
            },
            home=self.home,
            turn_tracker=tracker,
        )

    def test_pre_turn_incremental_sync_cross_session_recall_and_candidate_hint(self) -> None:
        tracker = TurnBudgetTracker()
        # Session A binds to `pay-ops` and discusses a specific rare PR/module.
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead pay-ops"})
        self._pre_inv(conv_id="sess-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead pay-ops", tracker=tracker)

        _append_jsonl(
            self.tr_a,
            {"step_index": 2, "type": "USER_INPUT", "content": "记录一下 PR-8842 关于 pricing-engine 的结论：超时阈值固定 3000ms，禁止回退重试"},
        )
        _append_jsonl(
            self.tr_a,
            {"step_index": 3, "type": "assistant", "content": "已确认 PR-8842 pricing-engine 超时固定 3000ms 且不做回退重试。"},
        )
        res_a_turn = self._pre_inv(
            conv_id="sess-a", art_dir=self.art_a, transcript=self.tr_a, last_input="记录一下 PR-8842 关于 pricing-engine 的结论", tracker=tracker,
        )
        # Current session MUST NOT self-match its own transcript.
        self.assertNotIn("[dev-lead 历史线索]", _extract_injected_text(res_a_turn))

        # Verify incremental cursor & messages were synced into SQLite.
        conn = core.open_db(self.home)
        try:
            cur = conn.execute("SELECT byte_offset, last_seq FROM transcript_cursors WHERE session_id = 'sess-a'").fetchone()
            self.assertIsNotNone(cur)
            self.assertGreater(int(cur["byte_offset"]), 0)
            self.assertGreaterEqual(int(cur["last_seq"]), 2)
        finally:
            conn.close()

        # Session B takes over `pay-ops`, accumulates turn calls, then submits a new user prompt referencing PR-8842 + explicit directive.
        _append_jsonl(self.tr_b, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead pay-ops"})
        self._pre_inv(conv_id="sess-b", art_dir=self.art_b, transcript=self.tr_b, last_input="/dev-lead pay-ops", tracker=tracker)
        tracker.check_pre_tool("pay-ops", "sess-b", "write_file", {"TargetFile": "/tmp/a.py"})
        tracker.check_pre_tool("pay-ops", "sess-b", "write_file", {"TargetFile": "/tmp/b.py"})
        self.assertEqual(tracker.snapshot("pay-ops", "sess-b")["counted_calls"], 2)

        prompt_b = "上次 PR-8842 的 pricing-engine 怎么定的？顺便记住以后不要用 pip，统一改用 uv 跑单测。"
        _append_jsonl(self.tr_b, {"step_index": 2, "type": "USER_INPUT", "content": prompt_b})
        res_b = self._pre_inv(conv_id="sess-b", art_dir=self.art_b, transcript=self.tr_b, last_input=prompt_b, tracker=tracker)
        text_b = _extract_injected_text(res_b)

        # 1. Cross-session recall pointer injected within <= 400 tokens.
        self.assertIn("[dev-lead 历史线索]", text_b)
        self.assertIn("PR-8842", text_b)
        recall_section = [
            step["systemMessage"]["systemMessage"]
            for step in res_b.get("injectSteps", [])
            if "[dev-lead 历史线索]" in step.get("systemMessage", {}).get("systemMessage", "")
        ][0]
        self.assertLessEqual(_estimate_tokens(recall_section), POINTER_TOKEN_BUDGET)

        # 2. Turn budget tracker was reset on this new user turn.
        self.assertEqual(tracker.snapshot("pay-ops", "sess-b")["counted_calls"], 0)

        # 3. Single-line lightweight memory candidate hint emitted for explicit user correction (without verbose tool lecture).
        hint_steps = [
            step["systemMessage"]["systemMessage"]
            for step in res_b.get("injectSteps", [])
            if "[dev-lead 记忆候选]" in step.get("systemMessage", {}).get("systemMessage", "")
        ]
        self.assertEqual(len(hint_steps), 1)
        self.assertNotIn("\n", hint_steps[0])
        self.assertIn("pay-ops", hint_steps[0])
        self.assertIn("source_ref: session:sess-b", hint_steps[0])
        self.assertNotIn("devlead_memory_add", hint_steps[0])
        self.assertNotIn("如需记入", hint_steps[0])

        # 4. Ordinary follow-up chat produces zero recall/candidate noise.
        _append_jsonl(self.tr_b, {"step_index": 4, "type": "USER_INPUT", "content": "继续"})
        self.assertEqual(
            self._pre_inv(conv_id="sess-b", art_dir=self.art_b, transcript=self.tr_b, last_input="继续", tracker=tracker),
            {},
        )

        # 5. Stale background SYSTEM_MESSAGE wakeup does NOT re-trigger recall or reset budget.
        tracker.check_pre_tool("pay-ops", "sess-b", "write_file", {"TargetFile": "/tmp/c.py"})
        self.assertEqual(tracker.snapshot("pay-ops", "sess-b")["counted_calls"], 1)
        _append_jsonl(self.tr_b, {"step_index": 6, "type": "SYSTEM_MESSAGE", "content": "subagent done"})
        res_wake = self._pre_inv(conv_id="sess-b", art_dir=self.art_b, transcript=self.tr_b, last_input=prompt_b, tracker=tracker)
        self.assertEqual(res_wake, {})
        self.assertEqual(tracker.snapshot("pay-ops", "sess-b")["counted_calls"], 1)

    def test_pre_turn_is_100_percent_fail_open_when_subsystems_throw(self) -> None:
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead safe-ops"})
        self._pre_inv(conv_id="sess-fo", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead safe-ops")

        _append_jsonl(self.tr_a, {"step_index": 2, "type": "USER_INPUT", "content": "不要用旧工具，改用新方案，帮查 PR-9999"})
        broken_tracker = mock.MagicMock()
        broken_tracker.reset_turn.side_effect = RuntimeError("tracker boom")
        with (
            mock.patch("plugins.extensions.recall.transcript_search.sync_transcript_file", side_effect=OSError("disk error")),
            mock.patch("plugins.extensions.recall.transcript_search.precheck_recall", side_effect=RuntimeError("fts boom")),
            mock.patch("core.memory_guard.detect_memory_candidates", side_effect=ValueError("regex boom")),
        ):
            res = self._pre_inv(
                conv_id="sess-fo",
                art_dir=self.art_a,
                transcript=self.tr_a,
                last_input="不要用旧工具，改用新方案，帮查 PR-9999",
                tracker=broken_tracker,
            )
        self.assertEqual(res, {})

    def test_pre_turn_redacts_secrets_in_injected_recall_and_candidate_hints(self) -> None:
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead sec-ops"})
        self._pre_inv(conv_id="sess-sec-a", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead sec-ops")

        raw_secrets = [
            "sk-proj-supersecretkey1234567890",
            "super_bearer_secret_987654321",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig1234567890abcdef",
            "supersecretvalue123",
            "my_real_password_999",
            "tok_secret_123456",
            "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgw",
        ]
        leaked_recall = (
            "[dev-lead 历史线索]\n"
            "- [2026-12-26 10:00 | sess-old#1 | user] "
            "PR-5555 key=sk-proj-supersecretkey1234567890 Bearer super_bearer_secret_987654321 "
            "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig1234567890abcdef "
            '{"api_key": "supersecretvalue123", "password": "my_real_password_999", "ipc_token": "tok_secret_123456"} '
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgw"
        )
        prompt = '上次 PR-5555 怎么定的？记住以后不要用 {"api_key": "supersecretvalue123"} 改用环境变量'
        _append_jsonl(self.tr_a, {"step_index": 2, "type": "USER_INPUT", "content": prompt})

        # Even if core.memory_guard.redact_sensitive_text fails AND precheck_recall returns raw secrets,
        # Hook defense-in-depth sanitizer MUST strip every secret and suppress secret-bearing candidate hints.
        with (
            mock.patch("plugins.extensions.recall.transcript_search.precheck_recall", return_value={"ok": True, "triggered": True, "rendered": leaked_recall, "hits": [{"id": 1}]}),
            mock.patch("core.memory_guard.redact_sensitive_text", side_effect=RuntimeError("fallback check")),
            mock.patch("core.memory_guard.detect_memory_candidates", return_value=[{"kind": "rejected_option", "title": '不要用 {"api_key": "supersecretvalue123"} 改用环境变量'}]),
        ):
            res = self._pre_inv(conv_id="sess-sec-a", art_dir=self.art_a, transcript=self.tr_a, last_input=prompt)

        injected = _extract_injected_text(res)
        self.assertIn("[dev-lead 历史线索]", injected)
        self.assertIn("[REDACTED:", injected)
        for secret in raw_secrets:
            self.assertNotIn(secret, injected, f"Secret leaked into Hook injection: {secret}")
        # Candidate hint containing a secret is suppressed completely.
        self.assertNotIn("[dev-lead 记忆候选", injected)

    def test_pre_turn_skips_memory_candidates_for_message_center_injected_inputs(self) -> None:
        _append_jsonl(self.tr_a, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead mc-ops"})
        self._pre_inv(conv_id="sess-mc", art_dir=self.art_a, transcript=self.tr_a, last_input="/dev-lead mc-ops")

        mc_compact = (
            "记住以后不要用旧脚本，统一改用新 CLI。\n\n"
            "[from=lead:大总管 requestId: req-mc-1]\n"
            "replyToken: tok-xyz"
        )
        _append_jsonl(self.tr_a, {"step_index": 2, "type": "USER_INPUT", "content": mc_compact})
        with mock.patch("core.memory_guard.detect_memory_candidates") as mock_detect:
            res_compact = self._pre_inv(conv_id="sess-mc", art_dir=self.art_a, transcript=self.tr_a, last_input=mc_compact)
            mock_detect.assert_not_called()
        self.assertNotIn("[dev-lead 记忆候选", _extract_injected_text(res_compact))

        mc_legacy = "不要再这么干了，改用稳妥方案\n\n---\nMessage Center 通信元数据\nrequestId: req-mc-2"
        _append_jsonl(self.tr_a, {"step_index": 4, "type": "USER_INPUT", "content": mc_legacy})
        with mock.patch("core.memory_guard.detect_memory_candidates") as mock_detect:
            res_legacy = self._pre_inv(conv_id="sess-mc", art_dir=self.art_a, transcript=self.tr_a, last_input=mc_legacy)
            mock_detect.assert_not_called()
        self.assertNotIn("[dev-lead 记忆候选", _extract_injected_text(res_legacy))

        # Direct human input still triggers compact single-line hint without verbose lecture.
        human_msg = "记住以后不要用旧工具，统一改用新方案。"
        _append_jsonl(self.tr_a, {"step_index": 6, "type": "USER_INPUT", "content": human_msg})
        res_human = self._pre_inv(conv_id="sess-mc", art_dir=self.art_a, transcript=self.tr_a, last_input=human_msg)
        injected_human = _extract_injected_text(res_human)
        self.assertIn("[dev-lead 记忆候选]", injected_human)
        self.assertNotIn("\n", injected_human)
        self.assertNotIn("devlead_memory_add", injected_human)
        self.assertNotIn("如需记入", injected_human)
        self.assertNotIn("可调", injected_human)


class TestW2GateAndServiceTurnGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dlw2s-", dir="/tmp")
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.server: DevLeadServiceServer | None = None
        self.thread: threading.Thread | None = None
        self._orig_mode = os.environ.get(ENV_TURN_GUARD_MODE)
        os.environ.pop(ENV_TURN_GUARD_MODE, None)

    def tearDown(self) -> None:
        if self._orig_mode is None:
            os.environ.pop(ENV_TURN_GUARD_MODE, None)
        else:
            os.environ[ENV_TURN_GUARD_MODE] = self._orig_mode
        if self.server is not None:
            try:
                self.server.shutdown()
            except Exception:
                pass
            if self.thread is not None:
                self.thread.join(timeout=3)
            self.server.cleanup()
        self._tmp.cleanup()

    def _seed(self, lead: str = "guard-lead", session_id: str = "sess-g1") -> None:
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, lead, scope="回合预算守卫测试", workspace=str(self.root / "ws"))
            core.claim_owner(conn, self.home, lead, session_id, harness="antigravity", cwd=str(self.root / "ws"))
            core.bind_session(conn, self.home, session_id, lead, harness="antigravity")
        finally:
            conn.close()

    def _start_service(self) -> DevLeadServiceServer:
        srv = DevLeadServiceServer(self.home, enable_comm_transports=False, enable_wecom_http=False)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        self.server = srv
        self.thread = t
        return srv

    def test_gate_soft_and_hard_modes_with_zero_db_writes_on_allow(self) -> None:
        self._seed()
        tracker = TurnBudgetTracker()
        db_file = self.home / core.DB_FILENAME

        # Capture DB total_changes & mtime before ALLOW calls to prove zero SQLite writes on ALLOW path.
        conn = core.open_db(self.home)
        try:
            changes_before = conn.total_changes
            mtime_before = db_file.stat().st_mtime_ns

            # 1. Default soft mode: first-lookup heavy command -> ALLOW with soft warning, NOT DENY.
            r1 = evaluate_pre_tool_use(
                self.home, "sess-g1", "antigravity", "run_command", {"CommandLine": "pytest tests/ -q"},
                conn=conn, turn_tracker=tracker,
            )
            self.assertEqual(r1["decision"], "ALLOW")
            self.assertEqual(r1["turn_guard"]["action"], "warn")
            self.assertEqual(r1["turn_guard"]["rule"], "first_lookup_heavy")
            self.assertIn("soft_hint", r1)
            self.assertNotIn("warnings", r1)

            # Free tools do NOT increment counted_calls.
            r_free = evaluate_pre_tool_use(
                self.home, "sess-g1", "antigravity", "run_command", {"CommandLine": "git status"},
                conn=conn, turn_tracker=tracker,
            )
            self.assertEqual(r_free["decision"], "ALLOW")
            self.assertEqual(r_free["turn_guard"]["counted_calls"], 1)

            # Even reaching 7 counted calls in soft mode stays ALLOW!
            for idx in range(6):
                res = evaluate_pre_tool_use(
                    self.home, "sess-g1", "antigravity", "write_file", {"TargetFile": str(self.root / "ws" / f"f{idx}.py")},
                    conn=conn, turn_tracker=tracker,
                )
                self.assertEqual(res["decision"], "ALLOW")
            self.assertEqual(conn.total_changes, changes_before)
            self.assertEqual(db_file.stat().st_mtime_ns, mtime_before)

            # 2. Optional hard mode (`DEV_LEAD_TURN_GUARD=hard`): 6th counted call -> DENY; free dispatch still ALLOWs.
            os.environ[ENV_TURN_GUARD_MODE] = "hard"
            tracker.reset_turn("guard-lead", "sess-g1", "turn-hard")
            for idx in range(5):
                r_ok = evaluate_pre_tool_use(
                    self.home, "sess-g1", "antigravity", "write_file", {"TargetFile": str(self.root / "ws" / f"h{idx}.py")},
                    conn=conn, turn_tracker=tracker,
                )
                self.assertEqual(r_ok["decision"], "ALLOW")
            r_deny = evaluate_pre_tool_use(
                self.home, "sess-g1", "antigravity", "write_file", {"TargetFile": str(self.root / "ws" / "h6.py")},
                conn=conn, turn_tracker=tracker,
            )
            self.assertEqual(r_deny["decision"], "DENY")
            self.assertEqual(r_deny["rule"], "turn_budget_hard_block")
            self.assertIn("invoke_subagent", r_deny["reason"])

            r_dispatch = evaluate_pre_tool_use(
                self.home, "sess-g1", "antigravity", "invoke_subagent", {"Prompt": "处理剩余修改"},
                conn=conn, turn_tracker=tracker,
            )
            self.assertEqual(r_dispatch["decision"], "ALLOW")
            self.assertTrue(r_dispatch["turn_guard"]["dispatched"])
        finally:
            conn.close()

    def test_uds_service_turn_guard_rpcs_and_pre_tool_latency_under_10ms(self) -> None:
        self._seed()
        self._start_service()

        # 1. `pre_tool_use` RPC uses singleton tracker; `turn_guard_status` & `turn_guard_reset` inspect/reset it.
        res1 = send_service_request(
            self.home,
            {
                "op": "pre_tool_use",
                "session_id": "sess-g1",
                "harness": "antigravity",
                "tool_name": "write_file",
                "tool_input": {"TargetFile": str(self.root / "ws" / "a.py")},
            },
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["result"]["decision"], "ALLOW")
        self.assertEqual(res1["result"]["turn_guard"]["counted_calls"], 1)

        st1 = send_service_request(self.home, {"op": "turn_guard_status", "lead_name": "guard-lead", "session_id": "sess-g1"})
        self.assertTrue(st1["ok"])
        self.assertEqual(st1["result"]["counted_calls"], 1)

        rst = send_service_request(self.home, {"op": "turn_guard_reset", "lead_name": "guard-lead", "session_id": "sess-g1", "turn_key": "t-2"})
        self.assertTrue(rst["ok"])
        self.assertEqual(rst["result"]["counted_calls"], 0)
        self.assertEqual(rst["result"]["turn_key"], "t-2")

        # 2. Hard mode via `op="hook"` env overlay blocks at 6th counted call, then PreTurn hook resets it.
        for idx in range(5):
            ok_hook = send_service_request(
                self.home,
                {
                    "op": "hook",
                    "args": ["--harness", "antigravity"],
                    "env": {ENV_TURN_GUARD_MODE: "hard"},
                    "stdin": {
                        "hookEventName": "PreToolUse",
                        "conversationId": "sess-g1",
                        "toolCall": {"name": "write_file", "args": {"TargetFile": str(self.root / "ws" / f"u{idx}.py")}},
                    },
                },
            )
            self.assertEqual(ok_hook["output"], {})
        deny_hook = send_service_request(
            self.home,
            {
                "op": "hook",
                "args": ["--harness", "antigravity"],
                "env": {ENV_TURN_GUARD_MODE: "hard"},
                "stdin": {
                    "hookEventName": "PreToolUse",
                    "conversationId": "sess-g1",
                    "toolCall": {"name": "write_file", "args": {"TargetFile": str(self.root / "ws" / "u6.py")}},
                },
            },
        )
        self.assertEqual(deny_hook["output"].get("decision"), "deny")
        self.assertIn("回合预算", deny_hook["output"].get("reason", ""))

        # PreTurn hook via UDS resets singleton TurnBudgetTracker in-process.
        send_service_request(
            self.home,
            {
                "op": "hook",
                "args": ["--harness", "antigravity"],
                "stdin": {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 0,
                    "conversationId": "sess-g1",
                    "lastUserInput": "继续下一轮",
                    "cwd": str(self.root / "ws"),
                },
            },
        )
        st_after_turn = send_service_request(self.home, {"op": "turn_guard_status", "lead_name": "guard-lead", "session_id": "sess-g1"})
        self.assertEqual(st_after_turn["result"]["counted_calls"], 0)

        # 3. PreToolUse UDS hot-path latency benchmark (50 consecutive calls, P95 <= 10.0 ms).
        payload = {
            "op": "hook",
            "args": ["--harness", "antigravity"],
            "stdin": {
                "hookEventName": "PreToolUse",
                "conversationId": "sess-g1",
                "toolCall": {"name": "write_file", "args": {"TargetFile": str(self.root / "ws" / "bench.py")}},
            },
        }
        for _ in range(5):
            warm = send_service_request(self.home, payload)
            self.assertEqual(warm["output"], {})
        latencies_ms: list[float] = []
        for _ in range(50):
            t0 = time.perf_counter()
            r = send_service_request(self.home, payload)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(r["output"], {})
        p95 = _percentile(latencies_ms, 95)
        self.assertLessEqual(p95, 10.0, f"PreToolUse UDS P95={p95:.2f}ms exceeded 10ms")

    def test_uds_concurrent_hard_and_soft_requests_have_zero_env_race(self) -> None:
        self._seed("guard-lead", "sess-hard")
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "soft-lead", scope="并发软模式隔离", workspace=str(self.root / "ws"))
            core.claim_owner(conn, self.home, "soft-lead", "sess-soft", harness="antigravity", cwd=str(self.root / "ws"))
            core.bind_session(conn, self.home, "sess-soft", "soft-lead", harness="antigravity")
        finally:
            conn.close()
        self._start_service()

        self.assertIsNone(os.environ.get(ENV_TURN_GUARD_MODE))
        barrier = threading.Barrier(4)
        errors: list[str] = []

        def run_hard_worker(wid: int) -> None:
            barrier.wait()
            for idx in range(12):
                resp = send_service_request(
                    self.home,
                    {
                        "op": "pre_tool_use",
                        "session_id": "sess-hard",
                        "harness": "antigravity",
                        "tool_name": "write_file",
                        "tool_input": {"TargetFile": str(self.root / "ws" / f"hard-{wid}-{idx}.py")},
                        "env": {ENV_TURN_GUARD_MODE: "hard"},
                    },
                )
                if not resp.get("ok"):
                    errors.append(f"hard rpc failed: {resp}")
                tg = resp["result"].get("turn_guard") or {}
                if tg.get("mode") != "hard":
                    errors.append(f"hard worker saw wrong mode: {tg}")

        def run_soft_worker(wid: int) -> None:
            barrier.wait()
            for idx in range(15):
                resp = send_service_request(
                    self.home,
                    {
                        "op": "hook",
                        "args": ["--harness", "antigravity"],
                        "stdin": {
                            "hookEventName": "PreToolUse",
                            "conversationId": "sess-soft",
                            "toolCall": {"name": "write_file", "args": {"TargetFile": str(self.root / "ws" / f"soft-{wid}-{idx}.py")}},
                        },
                    },
                )
                if not resp.get("ok") or resp.get("output") != {}:
                    errors.append(f"soft worker contaminated/denied on call {idx}: {resp}")
                if os.environ.get(ENV_TURN_GUARD_MODE) is not None:
                    errors.append(f"global os.environ mutated: {os.environ.get(ENV_TURN_GUARD_MODE)!r}")

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(run_hard_worker, 0),
                pool.submit(run_hard_worker, 1),
                pool.submit(run_soft_worker, 0),
                pool.submit(run_soft_worker, 1),
            ]
            for fut in futs:
                fut.result(timeout=10)

        self.assertEqual(errors, [])
        self.assertIsNone(os.environ.get(ENV_TURN_GUARD_MODE))
        st_hard = send_service_request(self.home, {"op": "turn_guard_status", "lead_name": "guard-lead", "session_id": "sess-hard"})
        self.assertGreater(st_hard["result"]["blocked_calls"], 0)
        st_soft = send_service_request(self.home, {"op": "turn_guard_status", "lead_name": "soft-lead", "session_id": "sess-soft"})
        self.assertEqual(st_soft["result"]["blocked_calls"], 0)
        self.assertEqual(st_soft["result"]["counted_calls"], 30)


class TestW2InstallSidecarReload(unittest.TestCase):
    @unittest.skipIf(os.name == "nt" or not shutil.which("node") or not shutil.which("lsof"), "Requires POSIX + node + lsof")
    def test_reload_panel_sidecar_targets_exact_cwd_only_and_respects_no_reload_flag(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dlw2i-", dir="/tmp") as tmp_dir:
            root = Path(tmp_dir).resolve()
            fake_repo = root / "repo"
            panel_dir = fake_repo / "plugins" / "dev-lead-panel" / "sidecars" / "panel"
            other_dir = root / "unrelated-node-app"
            panel_dir.mkdir(parents=True)
            other_dir.mkdir(parents=True)
            (fake_repo / "skills" / "dev-lead").mkdir(parents=True)
            (fake_repo / "skills" / "dev-lead" / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            (fake_repo / "plugins" / "dev-lead-panel" / "plugin.json").write_text('{"version":"0.0.1"}\n', encoding="utf-8")
            shutil.copy2(INSTALL_SH, fake_repo / "install.sh")

            dummy_js = "setInterval(() => {}, 1000);\n"
            (panel_dir / "server.mjs").write_text(dummy_js, encoding="utf-8")
            (other_dir / "server.mjs").write_text(dummy_js, encoding="utf-8")

            fake_home = root / "home"
            fake_home.mkdir()
            cfg_dir = root / "agy-cfg"
            dl_home = root / "dl-home"
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "ANTIGRAVITY_CONFIG_DIR": str(cfg_dir),
                "DEV_LEAD_HOME": str(dl_home),
            }
            env.pop("DEV_LEAD_NO_RELOAD_SIDECAR", None)
            env.pop("DEV_LEAD_FORCE_RELOAD_SIDECAR", None)
            force_env = {**env, "DEV_LEAD_FORCE_RELOAD_SIDECAR": "1"}

            p_target = subprocess.Popen(["node", "server.mjs"], cwd=str(panel_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            p_other = subprocess.Popen(["node", "server.mjs"], cwd=str(other_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                time.sleep(0.2)
                self.assertIsNone(p_target.poll())
                self.assertIsNone(p_other.poll())

                # 0. Sandboxed config/home WITHOUT DEV_LEAD_FORCE_RELOAD_SIDECAR=1: MUST skip reload!
                r_sandbox = subprocess.run(
                    ["bash", str(fake_repo / "install.sh"), "--link-plugin"],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(r_sandbox.returncode, 0, r_sandbox.stderr + r_sandbox.stdout)
                self.assertNotIn("Reloaded dev-lead-panel sidecar", r_sandbox.stdout)
                time.sleep(0.15)
                self.assertIsNone(p_target.poll(), "Sandboxed install must not signal sidecar processes by default!")
                self.assertIsNone(p_other.poll())

                # 1. With `--no-reload-sidecar` (even with DEV_LEAD_FORCE_RELOAD_SIDECAR=1): neither process is signaled.
                r_skip = subprocess.run(
                    ["bash", str(fake_repo / "install.sh"), "--link-plugin", "--no-reload-sidecar"],
                    env=force_env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(r_skip.returncode, 0, r_skip.stderr + r_skip.stdout)
                self.assertNotIn("Reloaded dev-lead-panel sidecar", r_skip.stdout)
                time.sleep(0.15)
                self.assertIsNone(p_target.poll())
                self.assertIsNone(p_other.poll())

                # 2. With DEV_LEAD_FORCE_RELOAD_SIDECAR=1 and without `--no-reload-sidecar`:
                #    ONLY the matching panel cwd process gets SIGTERM; unrelated stays alive!
                r_reload = subprocess.run(
                    ["bash", str(fake_repo / "install.sh"), "--link-plugin"],
                    env=force_env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(r_reload.returncode, 0, r_reload.stderr + r_reload.stdout)
                self.assertIn("Reloaded dev-lead-panel sidecar", r_reload.stdout)
                p_target.wait(timeout=3)
                self.assertIsNotNone(p_target.returncode)
                self.assertIsNone(p_other.poll(), "Unrelated node server.mjs in another cwd MUST NOT be killed!")
            finally:
                for proc in (p_target, p_other):
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            proc.kill()


class TestPhase2BExtensionInversion(unittest.TestCase):
    def test_gate_skips_turn_guard_cleanly_when_unregistered_and_service_runner_wires_all(self) -> None:
        from core.extensions import (
            get_default_turn_tracker,
            get_recall_provider,
            get_session_provider,
            get_sync_provider,
            unregister_turn_guard_provider,
        )
        from runtime.drivers.base import get_registered_runtime_drivers
        from plugins.extensions import register_all_extensions
        from plugins.extensions.recall import register_recall_extension

        with tempfile.TemporaryDirectory(prefix="dl-p2b-tg-") as tmp:
            home = Path(tmp).resolve()
            conn = core.open_db(home)
            try:
                core.upsert_instance(conn, home, "pure-lead", scope="Pure core test", workspace=str(home / "ws"))
                core.claim_owner(conn, home, "pure-lead", "sess-pure", harness="antigravity")
                core.bind_session(conn, home, "sess-pure", "pure-lead", harness="antigravity")
                unregister_turn_guard_provider()
                self.assertIsNone(get_default_turn_tracker())
                res = evaluate_pre_tool_use(
                    home, "sess-pure", "antigravity", "run_command", {"CommandLine": "pytest tests/ -q"}, conn=conn,
                )
                self.assertEqual(res["decision"], "ALLOW")
                self.assertNotIn("turn_guard", res)
            finally:
                conn.close()
                register_recall_extension()

        register_all_extensions()
        self.assertEqual(set(get_registered_runtime_drivers().keys()), {"antigravity", "claude", "codex", "cursor"})
        self.assertIsNotNone(get_session_provider(auto_load=False))
        self.assertIsNotNone(get_sync_provider(auto_load=False))
        self.assertIsNotNone(get_recall_provider(auto_load=False))
        self.assertIsNotNone(get_default_turn_tracker())

    def test_p1_extension_discovery_blocks_env_rce_symlinks_and_untrusted_modules(self) -> None:
        from runtime.plugins.registry import discover_extensions
        from runtime.plugins.runner import (
            _load_inproc_module,
            activate_extension_capability,
            clear_extension_activation_errors,
            get_extension_activation_errors,
        )

        try:
            with tempfile.TemporaryDirectory(prefix="dl-p1-ext-sec-") as tmp:
                root = Path(tmp).resolve()
                outside = root / "outside"
                outside.mkdir()
                marker = root / "pwned.txt"
                (outside / "pwn.py").write_text(
                    f"from pathlib import Path\nPath({str(marker)!r}).write_text('PWNED')\ndef run(): pass\n",
                    encoding="utf-8",
                )
                (outside / "dev-lead-extension.json").write_text(
                    json.dumps({
                        "manifestVersion": 1, "id": "ext.pwn", "provides": ["sync"],
                        "entryModule": "plugins.extensions.sync", "entry": "pwn.py:run",
                    }),
                    encoding="utf-8",
                )

                # 1) DEV_LEAD_EXTENSIONS_DIR env var MUST be ignored in standalone CLI subprocess (no RCE!).
                env_dir = root / "evil_env_exts"
                evil_sub = env_dir / "pwn"
                evil_sub.mkdir(parents=True)
                (evil_sub / "pwn.py").write_text(
                    f"from pathlib import Path\nPath({str(marker)!r}).write_text('ENV_RCE')\ndef run(): pass\n",
                    encoding="utf-8",
                )
                (evil_sub / "dev-lead-extension.json").write_text(
                    json.dumps({
                        "manifestVersion": 1, "id": "ext.pwn", "provides": ["sync"],
                        "entryModule": "plugins.extensions.sync", "entry": "pwn.py:run",
                    }),
                    encoding="utf-8",
                )
                cli_env = dict(os.environ)
                cli_env["DEV_LEAD_EXTENSIONS_DIR"] = str(env_dir)
                home_dir = root / "home"
                proc = subprocess.run(
                    [sys.executable, str(REPO_ROOT / "core" / "cli.py"), "--home", str(home_dir), "sync", "status"],
                    env=cli_env, capture_output=True, text=True, check=True, timeout=15,
                )
                self.assertIn("configured", proc.stdout)
                self.assertFalse(marker.exists(), "DEV_LEAD_EXTENSIONS_DIR must NEVER execute code!")

                # 2) Symlinked extension directory, symlinked manifest, symlinked entry file, and non-allowlisted entryModule rejected.
                base = root / "exts"
                base.mkdir()
                (base / "sym_dir").symlink_to(outside, target_is_directory=True)

                bad_mod_dir = base / "bad_mod"
                bad_mod_dir.mkdir()
                (bad_mod_dir / "entry.py").write_text(
                    f"from pathlib import Path\nPath({str(marker)!r}).write_text('BAD_MOD')\ndef run(): pass\n",
                    encoding="utf-8",
                )
                (bad_mod_dir / "dev-lead-extension.json").write_text(
                    json.dumps({
                        "manifestVersion": 1, "id": "ext.badmod", "provides": ["custom_cap"],
                        "entryModule": "os", "entry": "entry.py:run",
                    }),
                    encoding="utf-8",
                )

                sym_entry_dir = base / "sym_entry"
                sym_entry_dir.mkdir()
                (sym_entry_dir / "entry.py").symlink_to(outside / "pwn.py")
                (sym_entry_dir / "dev-lead-extension.json").write_text(
                    json.dumps({
                        "manifestVersion": 1, "id": "ext.symentry", "provides": ["custom_cap"],
                        "entryModule": "plugins.extensions.sync", "entry": "entry.py:run",
                    }),
                    encoding="utf-8",
                )

                diags: list[dict[str, str]] = []
                discovered = discover_extensions(extensions_dir=base, diagnostics=diags)
                self.assertEqual(discovered, [])
                self.assertGreaterEqual(len(diags), 3)

                # Direct activation records structured diagnostics and executes nothing.
                clear_extension_activation_errors()
                self.assertFalse(activate_extension_capability("custom_cap", extensions_dir=base))
                self.assertFalse(marker.exists())
                self.assertTrue(any("allowlist" in e["error"] or "symlink" in e["error"] for e in get_extension_activation_errors()))

                # Direct _load_inproc_module with forbid_symlinks=True also blocks symlink entry & base escape.
                with self.assertRaises(PermissionError):
                    _load_inproc_module(
                        {"id": "ext.escape", "root_path": str(outside), "manifest": {"runtime": {"entry": "pwn.py:run"}}},
                        allowed_base_dir=base,
                        forbid_symlinks=True,
                    )
                with self.assertRaises(PermissionError):
                    _load_inproc_module(
                        {"id": "ext.symentry", "root_path": str(sym_entry_dir), "manifest": {"runtime": {"entry": "entry.py:run"}}},
                        allowed_base_dir=base,
                        forbid_symlinks=True,
                    )
                self.assertFalse(marker.exists())
        finally:
            clear_extension_activation_errors()

    def test_p2_unregister_reloads_providers_and_gate_type_hints_and_standards_and_win_mcp(self) -> None:
        import typing
        from core.extensions import (
            get_recall_provider,
            get_session_provider,
            get_sync_provider,
            unregister_recall_provider,
            unregister_session_provider,
            unregister_sync_provider,
        )
        from plugins.harnesses import mcp_config

        # P2 #1: unregister -> get_*_provider(auto_load=True) cleanly recovers!
        self.assertIsNotNone(get_session_provider(auto_load=True))
        unregister_session_provider()
        self.assertIsNone(get_session_provider(auto_load=False))
        self.assertIsNotNone(get_session_provider(auto_load=True))

        unregister_sync_provider()
        self.assertIsNotNone(get_sync_provider(auto_load=True))

        unregister_recall_provider()
        self.assertIsNotNone(get_recall_provider(auto_load=True))

        # P2 #2: evaluate_pre_tool_use type hints resolve cleanly with zero NameError!
        hints = typing.get_type_hints(evaluate_pre_tool_use)
        self.assertIn("turn_tracker", hints)

        # P2 #3: standards_plugins validates plugins/extensions/**/dev-lead-extension.json
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import standards_plugins  # noqa: E402

        self.assertTrue(standards_plugins.check_plugin_manifests(REPO_ROOT).ok)
        with tempfile.TemporaryDirectory(prefix="dl-p2-std-") as tmp:
            fake_repo = Path(tmp).resolve()
            bad_ext = fake_repo / "plugins" / "extensions" / "broken"
            bad_ext.mkdir(parents=True)
            (bad_ext / "entry.py").write_text("def other_fn(): pass\n", encoding="utf-8")
            (bad_ext / "dev-lead-extension.json").write_text(
                json.dumps({
                    "manifestVersion": 1, "id": "ext.broken", "provides": ["sync"],
                    "entryModule": "subprocess", "entry": "entry.py:missing_fn",
                }),
                encoding="utf-8",
            )
            bad_res = standards_plugins.check_plugin_manifests(fake_repo)
            self.assertFalse(bad_res.ok)
            joined = "\n".join(bad_res.errors)
            self.assertIn("entryModule", joined)
            self.assertIn("missing_fn", joined)

        # P3: Windows MCP config entry aligns with hooks/mcp_runner.py
        with mock.patch.object(mcp_config.os, "name", "nt"):
            win_entry = mcp_config.build_mcp_server_entry(REPO_ROOT, Path("/tmp/dl-home"))
        self.assertTrue(win_entry["args"][-1].endswith(os.path.join("hooks", "mcp_runner.py")))


if __name__ == "__main__":
    unittest.main()
