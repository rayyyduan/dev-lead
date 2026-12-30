#!/usr/bin/env python3
"""Comprehensive integration tests for Phase 3: async cursor pump, patrols, actions, PreTurn alerts & 3 builtin plugins.

Covers:
  - `builtin.github-intake` with mock `gh` CLI: `effects.intake` hits `UNIQUE(ext_ref)` dedupe + stale PR UI card
  - `builtin.webhook-notifier` with real local `http.server`: cursor checkpointing, `.pump.lock` single-flight,
    3-strike outage circuit breaker without losing events, half-open recovery, and `trigger_async_pump` re-entrancy guard
  - `builtin.repo-health-patrol`: >450-line file warning, doc cliché regression, merged orphan branch & extra worktree,
    plus `plugin action` strict `allowedActions` whitelist enforcement
  - `hooks/dev-lead-hook.py` `pre_turn` pure SQL read-only consumption of `plugin_ui_state` with dedupe (no spam)
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import (  # noqa: E402
    append_event,
    bind_session,
    claim_owner,
    create_task,
    list_tasks,
    open_db,
    upsert_instance,
)
from runtime.plugins import (  # noqa: E402
    CIRCUIT_BASE_COOLDOWN_MS,
    PUMP_LOCK_FILENAME,
    get_plugin_cursor,
    get_plugin_record,
    pump_events,
    put_plugin_ui_state,
    query_ui_state_by_slot,
    run_patrols,
    run_plugin_action,
    sync_plugins,
    trigger_async_pump,
)

CLI_PATH = REPO_ROOT / "runtime" / "cli.py"
BUILTIN_DIR = REPO_ROOT / "plugins" / "builtin"
HOOK_PATH = REPO_ROOT / "hooks" / "dev-lead-hook.py"


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("dev_lead_hook_phase3_test", HOOK_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _find_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _git(cwd: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@dev-lead.local",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@dev-lead.local",
    }
    subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=True)


class _WebhookCaptureServer:
    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.fail_status: int | None = None
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                if parent.fail_status is not None:
                    self.send_response(parent.fail_status)
                    self.end_headers()
                    return
                parent.received.append(json.loads(raw.decode("utf-8")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}/hook"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestGithubIntakeIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self._env_patch = mock.patch.dict(os.environ, {"DEV_LEAD_DISABLE_ASYNC_PUMP": "1"})
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _create_mock_gh(self) -> Path:
        stale_iso = (datetime.now(timezone.utc) - timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        script = self.root / "mock-gh.py"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['issue', 'list']:\n"
            "    print(json.dumps([\n"
            "        {'number': 101, 'title': 'Existing tracked bug', 'url': 'https://github.com/rayyyduan/dev-lead/issues/101', 'body': 'already tracked'},\n"
            "        {'number': 102, 'title': 'Fresh assigned feature', 'url': 'https://github.com/rayyyduan/dev-lead/issues/102', 'body': 'new work'},\n"
            "    ]))\n"
            "elif args[:2] == ['pr', 'list']:\n"
            "    print(json.dumps([\n"
            f"        {{'number': 55, 'title': 'Stale plugin PR', 'url': 'https://github.com/rayyyduan/dev-lead/pull/55', 'updatedAt': '{stale_iso}', 'author': {{'login': 'alice'}}}},\n"
            f"        {{'number': 56, 'title': 'Fresh PR', 'url': 'https://github.com/rayyyduan/dev-lead/pull/56', 'updatedAt': '{fresh_iso}', 'author': {{'login': 'bob'}}}},\n"
            "    ]))\n"
            "else:\n"
            "    print('[]')\n",
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        if os.name == "nt":
            wrapper = self.root / "mock-gh.cmd"
            wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
            return wrapper
        return script

    def test_github_intake_dedupe_stale_pr_patrol_and_panel_action(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "dev-core", scope="kernel")
            create_task(
                conn, self.home, "dev-core", "Already owned #101",
                ext_ref="github:rayyyduan/dev-lead#101",
            )
        finally:
            conn.close()

        sync_plugins(self.home, builtin_dir=BUILTIN_DIR)
        mock_gh = self._create_mock_gh()
        env = {
            **os.environ,
            "DEV_LEAD_GH_BIN": str(mock_gh),
            "DEV_LEAD_GITHUB_REPOS": "rayyyduan/dev-lead",
            "DEV_LEAD_DISABLE_ASYNC_PUMP": "1",
        }

        # 1. Run `core/cli.py x github-sync` -> #101 deduped by UNIQUE(ext_ref), #102 inserted, stale PR card written
        proc = subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), "x", "github-sync", "--repo", "rayyyduan/dev-lead"],
            capture_output=True, text=True, encoding="utf-8", env=env, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        intake_applied = out["effects"]["applied"]["intake"]
        self.assertEqual(len(intake_applied), 2)
        by_ref = {item["extRef"]: item for item in intake_applied}
        self.assertTrue(by_ref["github:rayyyduan/dev-lead#101"]["deduped"])
        self.assertFalse(by_ref["github:rayyyduan/dev-lead#102"]["deduped"])

        conn = open_db(self.home)
        try:
            tasks = list_tasks(conn, "dev-core")
            self.assertEqual(len(tasks), 2)
            cards = query_ui_state_by_slot(conn, "overview_card", plugin_id="builtin.github-intake")
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["card_id"], "github-stale-prs")
            self.assertEqual(cards[0]["severity"], "warn")
            self.assertIn("#55", cards[0]["fallback_text"])
            self.assertNotIn("#56", cards[0]["fallback_text"])
        finally:
            conn.close()

        # 2. Patrol interval throttling + --force override
        with mock.patch.dict(os.environ, env):
            p1 = run_patrols(self.home, plugin_id="builtin.github-intake", now_ms_val=10_000_000)
            self.assertEqual(p1["ranCount"], 1)
            p2 = run_patrols(self.home, plugin_id="builtin.github-intake", now_ms_val=10_005_000)
            self.assertEqual(p2["ranCount"], 0)
            self.assertEqual(p2["results"][0]["status"], "skipped_interval")
            p3 = run_patrols(self.home, plugin_id="builtin.github-intake", force=True, now_ms_val=10_005_000)
            self.assertEqual(p3["ranCount"], 1)

            # 3. Allowlisted panel action `refresh_now` succeeds; undeclared action is blocked
            act = run_plugin_action(self.home, "builtin.github-intake", "refresh_now", payload={"repos": ["rayyyduan/dev-lead"]})
            self.assertTrue(act["ok"])
            with self.assertRaises(PermissionError):
                run_plugin_action(self.home, "builtin.github-intake", "drop_database")


class TestWebhookNotifierPumpAndCircuitBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.webhook = _WebhookCaptureServer()

    def tearDown(self) -> None:
        self.webhook.close()
        self._tmp.cleanup()

    def test_cursor_resume_single_flight_lock_outage_circuit_and_recovery(self) -> None:
        with mock.patch.dict(os.environ, {"DEV_LEAD_DISABLE_ASYNC_PUMP": "1"}):
            sync_plugins(self.home, builtin_dir=BUILTIN_DIR)
            conn = open_db(self.home)
            try:
                append_event(conn, self.home, "dev-core", "instance_create", {"ignored": True})
                ev_dec = append_event(conn, self.home, "dev-core", "decision_created", {"title": "Approve Phase 3"})
                ev_stall = append_event(conn, self.home, "dev-core", "task_stalled", {"title": "Stalled task"})
            finally:
                conn.close()

            # Single-flight `.pump.lock` skips cleanly if another worker holds the lock (POSIX flock + Windows msvcrt)
            from runtime.plugins.pump import _acquire_pump_lock, _release_pump_lock

            lock_fd = _acquire_pump_lock(self.home)
            self.assertIsNotNone(lock_fd)
            assert lock_fd is not None
            try:
                locked_res = pump_events(self.home, plugin_id="builtin.webhook-notifier")
                self.assertEqual(locked_res.get("skipped"), "locked")
            finally:
                _release_pump_lock(lock_fd)

            # Normal delivery pushes ONLY subscribed events & advances cursor + updates UI health card
            with mock.patch.dict(os.environ, {"DEV_LEAD_WEBHOOK_URL": self.webhook.url}):
                r1 = pump_events(self.home, plugin_id="builtin.webhook-notifier", now_ms_val=1_000_000)
            self.assertEqual(r1["deliveredCount"], 2)
            self.assertEqual(len(self.webhook.received), 1)
            sent_types = [e["eventType"] for e in self.webhook.received[0]["events"]]
            self.assertEqual(sent_types, ["decision_created", "task_stalled"])

            conn = open_db(self.home)
            try:
                self.assertEqual(get_plugin_cursor(conn, "builtin.webhook-notifier", "events"), str(ev_stall["id"]))
                cards = query_ui_state_by_slot(conn, "overview_card", plugin_id="builtin.webhook-notifier")
                self.assertEqual(len(cards), 1)
                self.assertIn("累计 2 条", cards[0]["title"])

                # Emit a critical event while webhook endpoint is unreachable
                ev_alert = append_event(conn, self.home, "dev-core", "patrol_alert", {"title": "Critical alert"})
            finally:
                conn.close()

            dead_url = f"http://127.0.0.1:{_find_unused_port()}/down"
            with mock.patch.dict(os.environ, {"DEV_LEAD_WEBHOOK_URL": dead_url}):
                f1 = pump_events(self.home, plugin_id="builtin.webhook-notifier", now_ms_val=2_000_000)
                f2 = pump_events(self.home, plugin_id="builtin.webhook-notifier", now_ms_val=2_001_000)
                f3 = pump_events(self.home, plugin_id="builtin.webhook-notifier", now_ms_val=2_002_000)
                f4 = pump_events(self.home, plugin_id="builtin.webhook-notifier", now_ms_val=2_003_000)

            self.assertEqual(f1["results"][0]["status"], "failed")
            self.assertEqual(f2["results"][0]["status"], "failed")
            self.assertEqual(f3["results"][0]["status"], "tripped")
            self.assertEqual(f4["results"][0]["status"], "skipped_tripped")

            # Cursor MUST still point to ev_stall (NOT ev_alert) so zero events are lost!
            conn = open_db(self.home)
            try:
                self.assertEqual(get_plugin_cursor(conn, "builtin.webhook-notifier", "events"), str(ev_stall["id"]))
                self.assertEqual(get_plugin_record(conn, "builtin.webhook-notifier")["status"], "tripped")
            finally:
                conn.close()

            # After cooldown expires & endpoint recovers, half-open probe delivers ev_alert & restores enabled
            after_cooldown = 2_002_000 + CIRCUIT_BASE_COOLDOWN_MS + 1000
            with mock.patch.dict(os.environ, {"DEV_LEAD_WEBHOOK_URL": self.webhook.url}):
                rec_res = pump_events(self.home, plugin_id="builtin.webhook-notifier", now_ms_val=after_cooldown)
            self.assertEqual(rec_res["deliveredCount"], 1)
            self.assertEqual(len(self.webhook.received), 2)
            self.assertEqual(self.webhook.received[1]["events"][0]["id"], ev_alert["id"])

            conn = open_db(self.home)
            try:
                self.assertEqual(get_plugin_cursor(conn, "builtin.webhook-notifier", "events"), str(ev_alert["id"]))
                self.assertEqual(get_plugin_record(conn, "builtin.webhook-notifier")["status"], "enabled")
            finally:
                conn.close()

    def test_trigger_async_pump_guards_reentrancy_and_spawns_detached(self) -> None:
        with mock.patch.dict(os.environ, {"DEV_LEAD_DISABLE_ASYNC_PUMP": "1"}):
            sync_plugins(self.home, builtin_dir=BUILTIN_DIR)
            self.assertFalse(trigger_async_pump(self.home))

        with mock.patch.dict(os.environ, {"DEV_LEAD_IN_PUMP": "1", "DEV_LEAD_DISABLE_ASYNC_PUMP": "0"}):
            self.assertFalse(trigger_async_pump(self.home))

        with mock.patch.dict(os.environ, {"DEV_LEAD_IN_PUMP": "0", "DEV_LEAD_DISABLE_ASYNC_PUMP": "0"}):
            with mock.patch("runtime.plugins.pump.subprocess.Popen") as spy_popen:
                conn = open_db(self.home)
                try:
                    append_event(conn, self.home, "dev-core", "decision_created", {"title": "Async fire"})
                finally:
                    conn.close()
                self.assertEqual(spy_popen.call_count, 1)
                _, kwargs = spy_popen.call_args
                if os.name == "nt":
                    expected_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                    self.assertEqual(kwargs["creationflags"], expected_flags)
                else:
                    self.assertTrue(kwargs["start_new_session"])
                self.assertEqual(kwargs["env"]["DEV_LEAD_IN_PUMP"], "1")
                self.assertEqual(kwargs["env"]["PYTHONUTF8"], "1")
                self.assertEqual(kwargs["env"]["PYTHONIOENCODING"], "utf-8")


class TestRepoHealthPatrolAndPreTurnHook(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self._env_patch = mock.patch.dict(os.environ, {"DEV_LEAD_DISABLE_ASYNC_PUMP": "1"})
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_repo_health_patrol_detects_issues_and_cli_action_enforces_whitelist(self) -> None:
        repo = self.root / "sample_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        (repo / "app.py").write_text("x = 1\n" * 465, encoding="utf-8")
        cliche_sentence = "这套架构\u4e0d\u662f简单拼凑\u800c\u662f全面重构。\n"
        (repo / "README.md").write_text(f"# Demo\n\n{cliche_sentence}", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "feat: initial commit")
        # Create a merged orphan branch & an extra linked worktree
        _git(repo, "branch", "feat/old-merged")
        extra_wt = self.root / "extra_wt"
        _git(repo, "worktree", "add", "-b", "feat/wt-extra", str(extra_wt), "HEAD")

        sync_plugins(self.home, builtin_dir=BUILTIN_DIR)

        # CLI `plugin action builtin.repo-health-patrol run_now` succeeds & writes UI card
        proc_ok = subprocess.run(
            [
                sys.executable, str(CLI_PATH), "--home", str(self.home),
                "plugin", "action", "builtin.repo-health-patrol", "run_now",
                "--payload", json.dumps({"repo": str(repo)}),
            ],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        out = json.loads(proc_ok.stdout)
        self.assertEqual(len(out["result"]["largeFiles"]), 1)
        self.assertEqual(len(out["result"]["docCliches"]), 1)
        self.assertIn("feat/old-merged", out["result"]["orphanBranches"])
        self.assertEqual(len(out["result"]["extraWorktrees"]), 1)

        conn = open_db(self.home)
        try:
            cards = query_ui_state_by_slot(conn, "overview_card", plugin_id="builtin.repo-health-patrol")
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["severity"], "warn")
            self.assertIn("大文件 1", cards[0]["fallback_text"])
        finally:
            conn.close()

        # Undeclared action is blocked by CLI whitelist (exit code 1)
        proc_bad = subprocess.run(
            [
                sys.executable, str(CLI_PATH), "--home", str(self.home),
                "plugin", "action", "builtin.repo-health-patrol", "rm_rf_repo",
            ],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertNotEqual(proc_bad.returncode, 0)
        self.assertIn("白名单", proc_bad.stderr)

    def test_pre_turn_hook_reads_plugin_ui_state_readonly_and_dedupes_alerts(self) -> None:
        hook_mod = _load_hook_module()
        sync_plugins(self.home, builtin_dir=BUILTIN_DIR)
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "dev-core", scope="kernel")
            claim_owner(conn, self.home, "dev-core", "conv-hook-001", harness="antigravity")
            bind_session(
                conn, self.home, "conv-hook-001", "dev-core", harness="antigravity",
                hook_state={"initialized_lead": "dev-core", "last_checkpoint_step": -1, "last_prefs_hash": ""},
            )
            # Align prefs hash so prefs sync notice does not muddy assertion
            _, _, prefs_hash = hook_mod.hm.ensure_prefs(self.home)
            bind_session(
                conn, self.home, "conv-hook-001", "dev-core", harness="antigravity",
                hook_state={"initialized_lead": "dev-core", "last_checkpoint_step": -1, "last_prefs_hash": prefs_hash},
            )
            cur_ts = int(datetime.now(timezone.utc).timestamp() * 1000)
            put_plugin_ui_state(
                conn, "builtin.repo-health-patrol", "overview_card", "repo-health-patrol",
                kind="alert_list", title="仓库健康巡检（2 项提醒）",
                fallback_text="app.py 465 行接近上限；存在 1 个孤儿分支。",
                severity="warn", ttl_sec=3600, now_ms_val=cur_ts,
            )
            # Expired alert must NOT be surfaced by PreTurn
            put_plugin_ui_state(
                conn, "builtin.repo-health-patrol", "overview_card", "expired-card",
                kind="alert_list", title="已过期告警",
                fallback_text="不应出现",
                severity="danger", expires_at_ms=cur_ts - 1000, now_ms_val=cur_ts - 2000,
            )
        finally:
            conn.close()

        payload = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "conv-hook-001",
            "lastUserInput": "继续推进",
            "cwd": str(self.root),
        }

        # Turn 1: injects patrol alert once (with zero subprocess calls!) and skips expired card
        with mock.patch("subprocess.run") as spy_sub:
            out1 = hook_mod.process_hook_payload(payload, home=self.home, harness="antigravity")
            self.assertEqual(spy_sub.call_count, 0)
        text1 = json.dumps(out1, ensure_ascii=False)
        self.assertIn("插件巡检提醒", text1)
        self.assertIn("app.py 465 行接近上限", text1)
        self.assertNotIn("已过期告警", text1)

        # Turn 2: same alert timestamp -> deduped, NOT repeated!
        out2 = hook_mod.process_hook_payload(payload, home=self.home, harness="antigravity")
        self.assertNotIn("插件巡检提醒", json.dumps(out2, ensure_ascii=False))

        # Turn 3: alert updated with newer timestamp -> notifies cleanly again!
        conn = open_db(self.home)
        try:
            put_plugin_ui_state(
                conn, "builtin.repo-health-patrol", "overview_card", "repo-health-patrol",
                kind="alert_list", title="仓库健康巡检（3 项提醒）",
                fallback_text="新增 1 处超 450 行预警。",
                severity="warn", ttl_sec=3600, now_ms_val=cur_ts + 5000,
            )
        finally:
            conn.close()
        out3 = hook_mod.process_hook_payload(payload, home=self.home, harness="antigravity")
        text3 = json.dumps(out3, ensure_ascii=False)
        self.assertIn("插件巡检提醒", text3)
        self.assertIn("新增 1 处超 450 行预警", text3)


if __name__ == "__main__":
    unittest.main()
