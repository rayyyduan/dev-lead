"""Unit tests and latency benchmark for `core/turn_guard.py`."""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugins.extensions.recall import turn_guard  # noqa: E402
from plugins.extensions.recall.turn_guard import (  # noqa: E402
    ENV_TURN_GUARD_MODE,
    TurnBudgetTracker,
    check_silent_close,
    classify_first_lookup,
    is_counted_tool,
)


class TestToolClassification(unittest.TestCase):
    def test_free_coordination_and_status_tools(self) -> None:
        free_cases = [
            ("devlead_overview", {}),
            ("devlead_task_update", {"task_id": "T1"}),
            ("mcp_dev-lead_devlead_sessions", {}),
            ("mcp__dev-lead__devlead_decision_open", {}),
            ("update_focus", {"focus": "checking"}),
            ("update_steps", {}),
            ("manage_subagents", {"Action": "list"}),
            ("invoke_subagent", {"Role": "Scout"}),
            ("send_message", {"Recipient": "abc", "Message": "hi"}),
            ("ask_question", {"question": "confirm?"}),
            ("working_state", {"action": "add"}),
            ("working_state", {"action": "update"}),
            ("working_state", {"action": "close"}),
            ("", {}),
        ]
        for name, args in free_cases:
            with self.subTest(tool=name, args=args):
                self.assertFalse(is_counted_tool(name, args))

    def test_free_short_readonly_shell_queries(self) -> None:
        free_cmds = [
            "git status",
            "git status -sb",
            "git -C /tmp/repo status --porcelain",
            "git rev-parse --abbrev-ref HEAD",
            "git rev-parse HEAD",
            "git branch --show-current",
            "git diff --stat",
            "python3 core/cli.py overview",
            "python3 /Users/dev/dev-lead/core/cli.py --home /tmp/h task list",
            "dev-lead overview",
            "pwd",
        ]
        for cmd in free_cmds:
            with self.subTest(cmd=cmd):
                self.assertFalse(is_counted_tool("run_command", {"CommandLine": cmd}))
                self.assertFalse(is_counted_tool("Bash", {"command": cmd}))

    def test_counted_heavy_and_compound_tools(self) -> None:
        counted_cases = [
            ("run_command", {"CommandLine": "python3 -m unittest discover -s tests"}),
            ("run_command", {"CommandLine": "pytest -q"}),
            ("run_command", {"CommandLine": "git status && pytest"}),
            ("run_command", {"CommandLine": "python3 core/cli.py overview; npm test"}),
            ("run_command", {"CommandLine": "git status | grep foo"}),
            ("run_command", {"CommandLine": "git log --since=2026-01-01"}),
            ("write_file", {"Path": "/tmp/a.py", "Content": "x"}),
            ("edit_file", {"Path": "/tmp/a.py", "Target": "a", "Replacement": "b"}),
            ("browser", {"url": "https://example.com"}),
            ("read_file", {"Path": "/tmp/a.py"}),
            ("working_state", {"action": "list"}),
        ]
        for name, args in counted_cases:
            with self.subTest(tool=name, args=args):
                self.assertTrue(is_counted_tool(name, args))


class TestFirstLookupClassification(unittest.TestCase):
    def test_detects_heavy_tests_builds_searches_and_surveys(self) -> None:
        heavy_cases = [
            ("run_command", {"CommandLine": "python3 -m unittest discover -s tests -v"}, "heavy_test"),
            ("bash", {"command": "pytest tests/"}, "heavy_test"),
            ("run_command", {"CommandLine": "npm test"}, "heavy_test"),
            ("run_command", {"CommandLine": "flutter test --coverage"}, "heavy_test"),
            ("run_command", {"CommandLine": "npm run build"}, "heavy_build"),
            ("run_command", {"CommandLine": "flutter build ipa"}, "heavy_build"),
            ("run_command", {"CommandLine": "docker build -t app ."}, "heavy_build"),
            ("run_command", {"CommandLine": "cd repo && cargo build"}, "heavy_build"),
            ("run_command", {"CommandLine": "rg 'TurnBudget' core/"}, "wide_search"),
            ("run_command", {"CommandLine": "grep -rn 'TODO' ."}, "wide_search"),
            ("run_command", {"CommandLine": "find . -name '*.py'"}, "wide_search"),
            (
                "bash",
                {"command": "git log --since=2026-01-01 --oneline && gh pr list --state=merged"},
                "survey",
            ),
            ("skill", {"name": "media:image-generator"}, "deliverable"),
            ("skill", {"name": "tts"}, "deliverable"),
        ]
        for tool, args, expected_kind in heavy_cases:
            with self.subTest(tool=tool, expected=expected_kind):
                match = classify_first_lookup(tool, args)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(match["kind"], expected_kind)
                self.assertTrue(match["reason"])

    def test_hard_exempts_light_reads_status_and_doc_skills(self) -> None:
        exempt_cases = [
            ("read_file", {"Path": "/repo/README.md"}),
            ("view_file", {"AbsolutePath": "/repo/core/gate.py"}),
            ("list_dir", {"DirectoryPath": "/repo/core"}),
            ("run_command", {"CommandLine": "git status"}),
            ("run_command", {"CommandLine": "git rev-parse HEAD"}),
            ("run_command", {"CommandLine": "python3 core/cli.py overview"}),
            ("run_command", {"CommandLine": "cat README.md"}),
            ("run_command", {"CommandLine": "cat test"}),
            ("run_command", {"CommandLine": "ls build"}),
            ("run_command", {"CommandLine": "git checkout build"}),
            ("run_command", {"CommandLine": "git branch build"}),
            ("run_command", {"CommandLine": "echo foo test"}),
            ("run_command", {"CommandLine": "grep 'SCHEMA_VERSION' core/utils.py"}),
            ("skill", {"name": "pptx-generator"}),
            ("skill", {"name": "plugin:docx-maker"}),
            ("skill", {"name": "pdf-creator"}),
            ("skill", {"name": "xlsx-generator"}),
            ("invoke_subagent", {"Role": "Scout"}),
        ]
        for tool, args in exempt_cases:
            with self.subTest(tool=tool, args=args):
                self.assertIsNone(classify_first_lookup(tool, args))


class TestTurnBudgetTracker(unittest.TestCase):
    def test_first_lookup_soft_warn_fires_once_and_exempts_light_reads(self) -> None:
        tracker = TurnBudgetTracker(hard_block=False)
        # Light doc reads never trigger first-lookup warning
        r1 = tracker.check_pre_tool("lead-a", "s1", "read_file", {"Path": "/repo/README.md"})
        self.assertEqual(r1["action"], "allow")
        self.assertEqual(r1["counted_calls"], 1)

        # Heavy test before dispatch triggers one-shot soft reminder
        r2 = tracker.check_pre_tool("lead-a", "s1", "run_command", {"CommandLine": "pytest -q"})
        self.assertEqual(r2["action"], "warn")
        self.assertEqual(r2["rule"], "first_lookup_heavy")
        self.assertEqual(r2["first_lookup_kind"], "heavy_test")
        self.assertEqual(r2["counted_calls"], 2)

        # Subsequent heavy command in same turn does NOT repeat first_lookup_heavy
        tracker2 = TurnBudgetTracker(hard_block=False)
        first = tracker2.check_pre_tool("lead-a", "s2", "run_command", {"CommandLine": "pytest"})
        self.assertEqual(first["rule"], "first_lookup_heavy")
        second = tracker2.check_pre_tool("lead-a", "s2", "run_command", {"CommandLine": "npm run build"})
        self.assertEqual(second["action"], "allow")
        self.assertIsNone(second["rule"])

    def test_dispatch_exempts_first_lookup_and_stays_free(self) -> None:
        tracker = TurnBudgetTracker(hard_block=True)
        # Direct subagent dispatch tool
        d1 = tracker.check_pre_tool("lead-a", "s1", "invoke_subagent", {"Role": "Worker"})
        self.assertEqual(d1["action"], "allow")
        self.assertTrue(d1["dispatched"])
        self.assertEqual(d1["counted_calls"], 0)
        self.assertEqual(d1["free_calls"], 1)

        # Heavy command after dispatch is exempt from first-lookup reminder
        c1 = tracker.check_pre_tool("lead-a", "s1", "run_command", {"CommandLine": "pytest"})
        self.assertEqual(c1["action"], "allow")
        self.assertIsNone(c1["rule"])

        # Explicit record_subagent_dispatch also exempts
        tracker.reset_turn("lead-a", "s2", "t1")
        snap = tracker.record_subagent_dispatch("lead-a", "s2")
        self.assertTrue(snap["dispatched"])
        c2 = tracker.check_pre_tool("lead-a", "s2", "run_command", {"CommandLine": "flutter test"})
        self.assertEqual(c2["action"], "allow")

    def test_soft_and_hard_thresholds_normal_and_review_turns(self) -> None:
        # Soft mode: warns at 3..5 and still warns (never denies) at 6
        soft_tracker = TurnBudgetTracker(hard_block=False)
        actions = [
            soft_tracker.check_pre_tool("lead-a", "s1", "read_file", {"Path": f"/f{i}.py"})
            for i in range(6)
        ]
        self.assertEqual([r["action"] for r in actions], ["allow", "allow", "warn", "warn", "warn", "warn"])
        self.assertEqual(actions[2]["rule"], "turn_budget_soft_warn")
        self.assertTrue(actions[2]["first_warn"])
        self.assertFalse(actions[3]["first_warn"])
        self.assertEqual(actions[5]["rule"], "turn_budget_limit_soft")
        self.assertEqual(actions[5]["counted_calls"], 6)

        # Review turn uses review_warn_at=4
        review_tracker = TurnBudgetTracker(hard_block=False)
        review_tracker.reset_turn("lead-a", "s-rev", "t1", is_review_turn=True)
        rev_actions = [
            review_tracker.check_pre_tool("lead-a", "s-rev", "read_file", {"Path": f"/r{i}.py"})
            for i in range(4)
        ]
        self.assertEqual([r["action"] for r in rev_actions], ["allow", "allow", "allow", "warn"])
        self.assertEqual(rev_actions[3]["rule"], "turn_budget_soft_warn")

        # Hard mode via hard_block=True: denies at 6th counted call, but free tools still allowed
        hard_tracker = TurnBudgetTracker(hard_block=True)
        hard_results = [
            hard_tracker.check_pre_tool("lead-a", "s-hard", "edit_file", {"Path": f"/e{i}.py"})
            for i in range(6)
        ]
        self.assertEqual([r["action"] for r in hard_results], ["allow", "allow", "warn", "warn", "warn", "deny"])
        self.assertEqual(hard_results[5]["rule"], "turn_budget_hard_block")
        self.assertEqual(hard_results[5]["counted_calls"], 5)
        self.assertEqual(hard_results[5]["blocked_calls"], 1)

        # Free dispatch/status tools stay allowed even after hitting hard cap
        self.assertEqual(hard_tracker.check_pre_tool("lead-a", "s-hard", "invoke_subagent", {})["action"], "allow")
        self.assertEqual(hard_tracker.check_pre_tool("lead-a", "s-hard", "devlead_overview", {})["action"], "allow")
        self.assertEqual(
            hard_tracker.check_pre_tool("lead-a", "s-hard", "run_command", {"CommandLine": "git status"})["action"],
            "allow",
        )

    def test_env_var_controls_default_mode(self) -> None:
        with patch.dict(os.environ, {ENV_TURN_GUARD_MODE: "hard"}, clear=False):
            env_tracker = TurnBudgetTracker()
            for _ in range(5):
                env_tracker.check_pre_tool("lead-a", "s-env", "read_file", {"Path": "/x.py"})
            r6 = env_tracker.check_pre_tool("lead-a", "s-env", "read_file", {"Path": "/x.py"})
            self.assertEqual(r6["action"], "deny")
            self.assertEqual(r6["mode"], "hard")

        with patch.dict(os.environ, {ENV_TURN_GUARD_MODE: "off"}, clear=False):
            off_tracker = TurnBudgetTracker()
            for _ in range(8):
                res = off_tracker.check_pre_tool("lead-a", "s-off", "run_command", {"CommandLine": "pytest"})
                self.assertEqual(res["action"], "allow")
                self.assertEqual(res["mode"], "off")

    def test_explicit_turn_guard_mode_overrides_env_without_cross_thread_bleed(self) -> None:
        tracker = TurnBudgetTracker()
        # Explicit per-call mode overrides env var cleanly without mutating os.environ.
        with patch.dict(os.environ, {ENV_TURN_GUARD_MODE: "soft"}, clear=False):
            for _ in range(5):
                r = tracker.check_pre_tool("lead-a", "s-hard-ov", "edit_file", {"Path": "/a.py"}, turn_guard_mode="hard")
                self.assertNotEqual(r["action"], "deny")
            r6 = tracker.check_pre_tool("lead-a", "s-hard-ov", "edit_file", {"Path": "/a.py"}, turn_guard_mode="hard")
            self.assertEqual(r6["action"], "deny")
            self.assertEqual(r6["mode"], "hard")

        # Concurrent mixed hard/soft/off sessions share one tracker with zero mode contamination.
        barrier = threading.Barrier(6)
        failures: list[str] = []

        def worker(idx: int) -> None:
            mode = "hard" if idx % 2 == 0 else "soft"
            sid = f"conc-mode-{idx}"
            barrier.wait()
            for call_no in range(1, 9):
                res = tracker.check_pre_tool("lead-conc", sid, "write_file", {"Path": f"/f{call_no}.py"}, turn_guard_mode=mode)
                if res["mode"] != mode:
                    failures.append(f"{sid}#{call_no}: expected mode={mode}, got {res['mode']}")
                if mode == "soft" and res["action"] == "deny":
                    failures.append(f"{sid}#{call_no}: soft session unexpectedly denied")
                if mode == "hard" and call_no >= 6 and res["action"] != "deny":
                    failures.append(f"{sid}#{call_no}: hard session expected deny, got {res['action']}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(failures, [])

    def test_reset_turn_and_turn_key_transition(self) -> None:
        tracker = TurnBudgetTracker(hard_block=True)
        for _ in range(5):
            tracker.check_pre_tool("lead-a", "s1", "read_file", {"Path": "/a.py"}, turn_key="t1")
        tracker.record_tool_result("lead-a", "s1", "run_command", ok=False, error_key="E1")
        tracker.record_tool_result("lead-a", "s1", "run_command", ok=False, error_key="E1")
        self.assertTrue(tracker.snapshot("lead-a", "s1")["pivot_recommended"])

        # Explicit reset_turn wipes all per-turn counters
        snap = tracker.reset_turn("lead-a", "s1", "t2")
        self.assertEqual(snap["counted_calls"], 0)
        self.assertEqual(snap["consecutive_errors"], 0)
        self.assertFalse(snap["pivot_recommended"])
        self.assertEqual(snap["turn_key"], "t2")

        # Auto-reset when turn_key changes in check_pre_tool
        for _ in range(3):
            tracker.check_pre_tool("lead-a", "s1", "read_file", {"Path": "/b.py"}, turn_key="t2")
        fresh = tracker.check_pre_tool("lead-a", "s1", "read_file", {"Path": "/c.py"}, turn_key="t3")
        self.assertEqual(fresh["action"], "allow")
        self.assertEqual(fresh["counted_calls"], 1)

    def test_consecutive_errors_trigger_pivot_and_reset_on_ok(self) -> None:
        tracker = TurnBudgetTracker(hard_block=False)
        # 2x same error -> pivot_recommended=True
        s1 = tracker.record_tool_result("lead-a", "s1", "run_command", ok=False, error_key="TimeoutError")
        self.assertFalse(s1["pivot_recommended"])
        s2 = tracker.record_tool_result("lead-a", "s1", "run_command", ok=False, error_key="timeouterror")
        self.assertTrue(s2["pivot_recommended"])
        self.assertIn("换路", s2["pivot_hint"])

        pre = tracker.check_pre_tool("lead-a", "s1", "read_file", {"Path": "/a.py"})
        self.assertEqual(pre["action"], "warn")
        self.assertEqual(pre["rule"], "consecutive_errors_pivot")
        self.assertTrue(pre["pivot_recommended"])

        # Success clears error streak
        s3 = tracker.record_tool_result("lead-a", "s1", "run_command", ok=True)
        self.assertFalse(s3["pivot_recommended"])
        self.assertEqual(s3["consecutive_errors"], 0)

        # 3x distinct errors -> pivot_recommended=True
        tracker.record_tool_result("lead-a", "s1", "run_command", ok=False, error_message="err-1")
        mid = tracker.record_tool_result("lead-a", "s1", "run_command", ok=False, error_message="err-2")
        self.assertFalse(mid["pivot_recommended"])
        third = tracker.record_tool_result("lead-a", "s1", "run_command", ok=False, error_message="err-3")
        self.assertTrue(third["pivot_recommended"])
        self.assertEqual(third["consecutive_errors"], 3)

    def test_silent_close_guard(self) -> None:
        tracker = TurnBudgetTracker()
        # Empty turn without summary -> no warning
        empty = check_silent_close("lead-a", "s-empty", has_final_summary=False, tracker=tracker)
        self.assertFalse(empty["silent_close"])
        self.assertEqual(empty["action"], "allow")

        # Substantive turn without final summary -> one-shot warning
        tracker.check_pre_tool("lead-a", "s-work", "invoke_subagent", {"Role": "Scout"})
        warn1 = check_silent_close("lead-a", "s-work", has_final_summary=False, tracker=tracker)
        self.assertTrue(warn1["silent_close"])
        self.assertEqual(warn1["action"], "warn")
        self.assertEqual(warn1["rule"], "silent_close_guard")

        # Second check in same turn does not loop
        warn2 = tracker.check_silent_close("lead-a", "s-work", has_final_summary=False)
        self.assertFalse(warn2["silent_close"])
        self.assertTrue(warn2["already_warned"])

        # With final summary -> always allow
        tracker.reset_turn("lead-a", "s-ok", "t1")
        tracker.record_review_conclusion("lead-a", "s-ok")
        ok_res = tracker.check_silent_close("lead-a", "s-ok", has_final_summary=True)
        self.assertFalse(ok_res["silent_close"])
        self.assertEqual(ok_res["action"], "allow")

    def test_lru_eviction_and_thread_safety(self) -> None:
        tracker = TurnBudgetTracker(max_sessions=3)
        tracker.check_pre_tool("lead", "s1", "read_file", {"Path": "/1"})
        tracker.check_pre_tool("lead", "s2", "read_file", {"Path": "/2"})
        tracker.check_pre_tool("lead", "s3", "read_file", {"Path": "/3"})
        # Touch s1 so s2 becomes LRU
        tracker.snapshot("lead", "s1")
        tracker.check_pre_tool("lead", "s4", "read_file", {"Path": "/4"})

        self.assertEqual(len(tracker), 3)
        self.assertEqual(tracker.snapshot("lead", "s1")["counted_calls"], 1)
        self.assertEqual(tracker.snapshot("lead", "s2")["counted_calls"], 0)  # evicted
        self.assertEqual(tracker.snapshot("lead", "s3")["counted_calls"], 1)
        self.assertEqual(tracker.snapshot("lead", "s4")["counted_calls"], 1)

        # Multi-threaded stress on bounded LRU
        conc_tracker = TurnBudgetTracker(max_sessions=16)
        errors: list[Exception] = []

        def worker(tid: int) -> None:
            try:
                for idx in range(50):
                    sid = f"s-{tid}-{idx % 10}"
                    conc_tracker.check_pre_tool("lead", sid, "read_file", {"Path": "/a.py"})
                    conc_tracker.record_tool_result("lead", sid, "read_file", ok=(idx % 3 != 0), error_key="E")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertLessEqual(len(conc_tracker), 16)

    def test_zero_sqlite_io_and_latency_under_0_2ms(self) -> None:
        self.assertNotIn("sqlite3", turn_guard.__dict__)
        tracker = TurnBudgetTracker(hard_block=False, max_sessions=512)
        payloads = [
            ("devlead_overview", {}),
            ("run_command", {"CommandLine": "git status"}),
            ("read_file", {"Path": "/repo/core/gate.py"}),
            ("run_command", {"CommandLine": "python3 -m unittest discover -s tests"}),
            ("edit_file", {"Path": "/repo/core/turn_guard.py", "Target": "a", "Replacement": "b"}),
        ]
        # Warm-up
        for tool, args in payloads:
            tracker.check_pre_tool("bench", "warmup", tool, args)

        n = 1000
        start = time.perf_counter()
        for i in range(n):
            tool, args = payloads[i % len(payloads)]
            tracker.check_pre_tool("bench", f"sess-{i % 64}", tool, args)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        avg_ms = elapsed_ms / n
        self.assertLess(avg_ms, 0.2, f"Expected <0.2ms/call, got {avg_ms:.4f}ms ({elapsed_ms:.2f}ms for {n} calls)")


if __name__ == "__main__":
    unittest.main()
