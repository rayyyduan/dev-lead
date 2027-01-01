"""Regression tests for W1 hardening (8 P0/P1 fixes & performance optimizations)."""

from __future__ import annotations

import http.server
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
import runtime  # noqa: E402
from core import utils as cu  # noqa: E402
from core.errors import GateSecurityError  # noqa: E402
from runtime.plugins import apply_plugin_effects, list_plugins, pump_events, sync_plugins  # noqa: E402
from runtime.router import intake_in_tx  # noqa: E402

CLI_PATH = REPO_ROOT / "runtime" / "cli.py"
HOOK_PATH = REPO_ROOT / "hooks" / "dev-lead-hook.py"
INSTALLER_PATH = REPO_ROOT / "plugins" / "harnesses" / "installer.py"
BUILTIN_DIR = REPO_ROOT / "plugins" / "builtin"


def _run_cli(home: Path, *args: str, env_extra: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    env = {**os.environ, "DEV_LEAD_DISABLE_ASYNC_PUMP": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(CLI_PATH), "--home", str(home), *args],
        capture_output=True, text=True, encoding="utf-8", env=env, check=False,
    )
    raw = proc.stdout.strip() if proc.returncode == 0 else proc.stderr.strip()
    return proc.returncode, json.loads(raw)


def _load_hook_module(mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _CaptureWebhook:
    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                parent.received.append(json.loads(raw.decode("utf-8")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hook"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestW1Hardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self._env = mock.patch.dict(os.environ, {"DEV_LEAD_DISABLE_ASYNC_PUMP": "1"})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_1_dispatch_without_ext_ref_creates_real_task_and_projects_state(self) -> None:
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "boss", role="meta", scope="总管")
            core.upsert_instance(conn, self.home, "build", scope="构建速度优化")
        finally:
            conn.close()

        res = runtime.dispatch_to_lead(
            self.home, "boss", "build", "调查公司大仓最近构建速度变慢的原因",
            body="明天下午给我结论",
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["task_id"].startswith("t-"))

        conn = core.open_db(self.home)
        try:
            task = core.get_task(conn, res["task_id"])
            self.assertIsNotNone(task)
            assert task is not None
            self.assertEqual(task["lead_name"], "build")
            self.assertEqual(task["status"], "active")
            self.assertEqual(task["title"], "调查公司大仓最近构建速度变慢的原因")
            self.assertEqual(task["sublines"], ["明天下午给我结论"])

            inbox = core.list_inbox(conn, "build", unread_only=True)
            self.assertEqual(len(inbox), 1)
            self.assertEqual(inbox[0]["task_id"], res["task_id"])

            events = core.list_events(conn, "build", limit=5)
            dispatched = [e for e in events if e["type"] == "meta_dispatched"]
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0]["taskId"], res["task_id"])

            # Existing task_id on same lead reuses that task instead of creating a duplicate
            res2 = runtime.dispatch_to_lead(
                self.home, "boss", "build", "补充排查链接耗时", task_id=res["task_id"],
            )
            self.assertEqual(res2["task_id"], res["task_id"])
            self.assertEqual(len(core.list_tasks(conn, "build")), 1)
        finally:
            conn.close()

        state_md = (self.home / "build" / "state.md").read_text(encoding="utf-8")
        self.assertIn("调查公司大仓最近构建速度变慢的原因", state_md)

    def test_2_unified_intake_in_tx_and_canonical_ext_ref_with_legacy_compat(self) -> None:
        # Full GitHub URL and owner/repo#123 unify to the exact same canonical ref
        self.assertEqual(
            cu.normalize_ext_ref("https://github.com/Acme/Pay/issues/123"),
            cu.normalize_ext_ref("Acme/Pay#123"),
        )
        self.assertEqual(cu.normalize_ext_ref("Acme/Pay#123"), "github:acme/pay#123")

        # Bare #123 scoped by repo prevents cross-repo collisions
        self.assertEqual(cu.normalize_ext_ref("#123", repo="acme/repo-a"), "github:acme/repo-a#123")
        self.assertEqual(cu.normalize_ext_ref("#123", repo="acme/repo-b"), "github:acme/repo-b#123")
        self.assertNotEqual(
            cu.normalize_ext_ref("#123", repo="/ws/service-a"),
            cu.normalize_ext_ref("#123", repo="/ws/service-b"),
        )

        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "pay", scope="支付")
            # 1) CLI intake via full GitHub URL, then plugin effects.intake via owner/repo#123 -> deduped!
            r1 = runtime.intake(self.home, "https://github.com/acme/pay/issues/123", "修复扣款重复", target_lead="pay")
            self.assertFalse(r1["deduped"])
            self.assertEqual(r1["ext_ref"], "github:acme/pay#123")

            fake_rec = {"id": "test.intake", "permissions_approved": {"kernel": ["intake.write"]}}
            eff = apply_plugin_effects(
                conn, self.home, fake_rec,
                {"intake": [{"extRef": "acme/pay#123", "title": "同单号简写重复接入", "targetLead": "pay"}]},
            )
            self.assertEqual(len(eff["applied"]["intake"]), 1)
            self.assertTrue(eff["applied"]["intake"][0]["deduped"])
            self.assertEqual(eff["applied"]["intake"][0]["taskId"], r1["task_id"])

            # 2) Legacy DB row storing unprefixed `legacy/repo#99` is still matched & deduped!
            conn.execute(
                "INSERT INTO tasks (id, lead_name, code, title, status, ext_ref, created_at_ms, updated_at_ms) "
                "VALUES ('t-legacy-99', 'pay', '', '历史任务', 'active', 'legacy/repo#99', 1000, 1000)"
            )
            found = core.get_active_task_by_ext_ref(conn, "https://github.com/legacy/repo/issues/99")
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found["id"], "t-legacy-99")

            r_leg = intake_in_tx(
                conn, self.home, "https://github.com/legacy/repo/issues/99", "重复接入历史单", target_lead="pay",
            )
            self.assertTrue(r_leg["deduped"])
            self.assertEqual(r_leg["task_id"], "t-legacy-99")
        finally:
            conn.close()

    def test_3_key_decisions_append_dedupe_without_overwriting_history(self) -> None:
        rc1, out1 = _run_cli(self.home, "instance", "upsert", "--name", "web", "--add-key-decision", "采用原生 ESM")
        self.assertEqual(rc1, 0, out1)
        self.assertEqual(out1["instance"]["key_decisions"], ["采用原生 ESM"])

        rc2, out2 = _run_cli(self.home, "instance", "upsert", "--name", "web", "--add-key-decision", "保持零外部依赖")
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(out2["instance"]["key_decisions"], ["保持零外部依赖", "采用原生 ESM"])

        # Legacy single `--key-decision` without `--replace-key-decisions` also safely appends!
        rc3, out3 = _run_cli(self.home, "instance", "upsert", "--name", "web", "--key-decision", "SQLite WAL 单一事实源")
        self.assertEqual(rc3, 0, out3)
        self.assertEqual(
            out3["instance"]["key_decisions"],
            ["SQLite WAL 单一事实源", "保持零外部依赖", "采用原生 ESM"],
        )

        # Deduplicates and moves re-added decision to head without creating duplicates
        rc4, out4 = _run_cli(self.home, "instance", "upsert", "--name", "web", "--add-key-decision", "采用原生 ESM")
        self.assertEqual(rc4, 0, out4)
        self.assertEqual(
            out4["instance"]["key_decisions"],
            ["采用原生 ESM", "SQLite WAL 单一事实源", "保持零外部依赖"],
        )

        # Explicit `--replace-key-decisions` replaces the list
        rc5, out5 = _run_cli(
            self.home, "instance", "upsert", "--name", "web",
            "--replace-key-decisions", "--key-decision", "仅保留这一条",
        )
        self.assertEqual(rc5, 0, out5)
        self.assertEqual(out5["instance"]["key_decisions"], ["仅保留这一条"])

        # Mutually exclusive flags return structured INVALID_ARGS
        rc6, out6 = _run_cli(
            self.home, "instance", "upsert", "--name", "web",
            "--replace-key-decisions", "--add-key-decision", "冲突参数",
        )
        self.assertEqual(rc6, 1)
        self.assertEqual(out6["errorCode"], "INVALID_ARGS")

    def test_4_cross_machine_offline_duplicate_decision_id_keeps_both_and_renumbers(self) -> None:
        home_a = self.root / "mac-a"
        home_b = self.root / "linux-b"
        conn_a = core.open_db(home_a)
        conn_b = core.open_db(home_b)
        try:
            core.upsert_instance(conn_a, home_a, "work", scope="研发", updated_at_ms=1000)
            core.upsert_instance(conn_b, home_b, "work", scope="研发", updated_at_ms=1000)

            # Both machines offline create `P12` with DIFFERENT stable UUIDs
            d_a = core.create_decision(conn_a, home_a, "work", "今天是否发布新版本", decision_id="P12", body="主干测试已全部通过，确认今天是否执行发布", allow_freeform=True, since_ms=1000)
            conn_a.execute("UPDATE decisions SET created_at_ms = 1000, updated_at_ms = 1000 WHERE id = ?", (d_a["id"],))

            d_b = core.create_decision(conn_b, home_b, "work", "是否接受数据库迁移方案", decision_id="P12", body="需要确认离线双机场景下的数据库迁移方案", allow_freeform=True, since_ms=2000)
            conn_b.execute("UPDATE decisions SET created_at_ms = 2000, updated_at_ms = 2000 WHERE id = ?", (d_b["id"],))

            from plugins.extensions.sync import apply_remote_snapshot, export_snapshot

            snap_b = export_snapshot(conn_b, home_b)
            snap_a = export_snapshot(conn_a, home_a)

            # Direction 1: A pulls B -> both survive, A keeps P12, B renumbered to P13
            res_a = apply_remote_snapshot(conn_a, home_a, snap_b)
            self.assertTrue(res_a["applied"])
            decs_a = core.list_decisions(conn_a, "work", status=None)
            self.assertEqual(len(decs_a), 2)
            by_id_a = {d["id"]: d for d in decs_a}
            self.assertEqual(by_id_a[d_a["id"]]["decision_id"], "P12")
            self.assertEqual(by_id_a[d_b["id"]]["decision_id"], "P13")
            self.assertEqual(len(res_a["conflicts"]), 1)
            conf = res_a["conflicts"][0]
            self.assertEqual(conf["kind"], "decision_id_conflict")
            self.assertEqual(conf["originalDecisionId"], "P12")
            self.assertEqual(conf["newDecisionId"], "P13")
            self.assertEqual(conf["winnerId"], d_a["id"])
            self.assertEqual(conf["reassignedId"], d_b["id"])

            # Direction 2: B pulls A -> B's local P12 is safely renumbered to P13 without UNIQUE collision!
            res_b = apply_remote_snapshot(conn_b, home_b, snap_a)
            self.assertTrue(res_b["applied"])
            decs_b = core.list_decisions(conn_b, "work", status=None)
            self.assertEqual(len(decs_b), 2)
            by_id_b = {d["id"]: d for d in decs_b}
            self.assertEqual(by_id_b[d_a["id"]]["decision_id"], "P12")
            self.assertEqual(by_id_b[d_b["id"]]["decision_id"], "P13")
        finally:
            conn_a.close()
            conn_b.close()

    def test_5a_fresh_install_auto_syncs_builtin_safety_gates_and_sandbox_fails_open(self) -> None:
        fake_home = self.root / "fake-user-home"
        dev_lead_home = self.root / "fresh-dev-lead-home"
        config_dir = fake_home / ".gemini" / "config"
        skill_dst = fake_home / ".agents" / "skills" / "dev-lead"

        proc = subprocess.run(
            [
                sys.executable, str(INSTALLER_PATH), "install",
                "--repo-dir", str(REPO_ROOT),
                "--home-dir", str(fake_home),
                "--dev-lead-home", str(dev_lead_home),
                "--config-dir", str(config_dir),
                "--skill-dst", str(skill_dst),
                "--hook-src", str(HOOK_PATH),
                "--harness-spec", "antigravity",
            ],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("synced builtin plugins", proc.stdout)

        # Immediately after fresh install (WITHOUT manual `plugin sync`), builtin gates are enabled & enforce DENY!
        plugins = {p["id"]: p for p in list_plugins(dev_lead_home)}
        self.assertEqual(plugins["builtin.git-safety-gate"]["status"], "enabled")
        self.assertEqual(plugins["builtin.protected-device-guard"]["status"], "enabled")

        gate_res = core.evaluate_pre_tool_use(
            dev_lead_home, "sess-1", "antigravity", "run_command", {"CommandLine": "git push --force origin main"},
        )
        self.assertEqual(gate_res["decision"], "DENY")
        self.assertEqual(gate_res.get("plugin_id"), "builtin.git-safety-gate")

        # Sandbox repo without `core/cli.py` must fail-open cleanly
        mini_repo = self.root / "mini-repo"
        (mini_repo / "skills" / "dev-lead").mkdir(parents=True)
        (mini_repo / "skills" / "dev-lead" / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        (mini_repo / "plugins" / "dev-lead-panel" / "sidecars" / "panel").mkdir(parents=True)
        (mini_repo / "plugins" / "dev-lead-panel" / "plugin.json").write_text('{"version":"0.0.1"}\n', encoding="utf-8")
        (mini_repo / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "server.mjs").write_text("// ok\n", encoding="utf-8")
        # Copy builtin harness manifest so installer discovers antigravity
        import shutil
        shutil.copytree(REPO_ROOT / "plugins" / "builtin" / "harness-antigravity", mini_repo / "plugins" / "builtin" / "harness-antigravity")
        proc_mini = subprocess.run(
            [
                sys.executable, str(INSTALLER_PATH), "install",
                "--repo-dir", str(mini_repo),
                "--home-dir", str(self.root / "mini-home"),
                "--dev-lead-home", str(self.root / "mini-dl-home"),
                "--config-dir", str(self.root / "mini-home" / ".gemini" / "config"),
                "--skill-dst", str(self.root / "mini-home" / ".agents" / "skills" / "dev-lead"),
                "--hook-src", str(HOOK_PATH),
                "--harness-spec", "antigravity",
            ],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(proc_mini.returncode, 0, proc_mini.stderr)
        self.assertIn("[skip] Plugins", proc_mini.stdout)

    def test_5b_real_event_producers_deliver_to_webhook_notifier(self) -> None:
        webhook = _CaptureWebhook()
        try:
            sync_plugins(self.home, builtin_dir=BUILTIN_DIR)
            conn = core.open_db(self.home)
            try:
                core.upsert_instance(conn, self.home, "ops", scope="运维")
                # 1) create_decision emits `decision_created`
                core.create_decision(conn, self.home, "ops", "是否开启灰度", body="新版本已完成压测，确认是否开启小流量灰度", allow_freeform=True)
                # 2) complete_task emits `task_completed`
                t1 = core.create_task(conn, self.home, "ops", "修复监控脚本", code="T1")
                core.complete_task(conn, self.home, t1["id"])
                # 3) evaluate_instance_health(..., emit_stalled_events=True) emits `task_stalled` ONCE (anti-spam!)
                t_stall = core.create_task(conn, self.home, "ops", "超时构建任务", code="T2", started_at_ms=1_000_000)
                runtime.evaluate_instance_health(
                    conn, self.home, "ops", now_ms_val=3_000_000, stall_threshold_ms=1_500_000, emit_stalled_events=True,
                )
                runtime.evaluate_instance_health(
                    conn, self.home, "ops", now_ms_val=3_060_000, stall_threshold_ms=1_500_000, emit_stalled_events=True,
                )
                ev_types = [e["type"] for e in core.list_events(conn, "ops", limit=20)]
                self.assertEqual(ev_types.count("decision_created"), 1)
                self.assertEqual(ev_types.count("task_completed"), 1)
                self.assertEqual(ev_types.count("task_stalled"), 1)
                self.assertIsNotNone(t_stall["id"])
            finally:
                conn.close()

            with mock.patch.dict(os.environ, {"DEV_LEAD_WEBHOOK_URL": webhook.url, "DEV_LEAD_WEBHOOK_KIND": "generic"}):
                pumped = pump_events(self.home, plugin_id="builtin.webhook-notifier")
            self.assertEqual(pumped["deliveredCount"], 3)
            self.assertEqual(len(webhook.received), 1)
            delivered_types = [e["eventType"] for e in webhook.received[0]["events"]]
            self.assertEqual(delivered_types, ["decision_created", "task_completed", "task_stalled"])
        finally:
            webhook.close()

    def test_5c_hook_pre_tool_use_security_tiering(self) -> None:
        hook_mod = _load_hook_module("dev_lead_hook_w1_sec_test")
        pre_tool_payload = json.dumps({
            "hookEventName": "PreToolUse",
            "conversationId": "conv-sec-1",
            "toolName": "run_command",
            "toolInput": {"CommandLine": "rm -rf /"},
        })
        pre_turn_payload = json.dumps({
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "conv-sec-1",
            "lastUserInput": "hello",
        })

        # 1) PreInvocation exception -> fail_open `{}`
        with mock.patch.object(hook_mod, "process_hook_payload", side_effect=RuntimeError("db glitch")), \
                mock.patch.object(sys, "stdin", io.StringIO(pre_turn_payload)), \
                mock.patch.object(sys, "stdout", new_callable=io.StringIO) as out_buf:
            rc = hook_mod.main([])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out_buf.getvalue()), {})

        # 2) PreToolUse explicit GateSecurityError -> ALWAYS fail_closed (DENY)!
        with mock.patch.object(hook_mod, "process_hook_payload", side_effect=GateSecurityError("明确安全拦截")), \
                mock.patch.object(sys, "stdin", io.StringIO(pre_tool_payload)), \
                mock.patch.object(sys, "stdout", new_callable=io.StringIO) as out_buf, \
                mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err_buf:
            rc = hook_mod.main(["--harness", "antigravity"])
            self.assertEqual(rc, 0)
            parsed = json.loads(out_buf.getvalue())
            self.assertEqual(str(parsed.get("decision") or "").lower(), "deny")
            self.assertIn("明确安全拦截", parsed.get("reason", ""))
            self.assertIn("GateSecurityError", err_buf.getvalue())

        # 3) PreToolUse unknown outer error -> default logs diagnostic & fail_open; DEV_LEAD_GATE_STRICT=1 -> fail_closed!
        with mock.patch.dict(os.environ, {"DEV_LEAD_GATE_STRICT": "0"}), \
                mock.patch.object(hook_mod, "process_hook_payload", side_effect=RuntimeError("unexpected crash")), \
                mock.patch.object(sys, "stdin", io.StringIO(pre_tool_payload)), \
                mock.patch.object(sys, "stdout", new_callable=io.StringIO) as out_buf, \
                mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err_buf:
            rc = hook_mod.main(["--harness", "antigravity"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out_buf.getvalue()), {})
            self.assertIn("unexpected crash", err_buf.getvalue())

        with mock.patch.dict(os.environ, {"DEV_LEAD_GATE_STRICT": "1"}), \
                mock.patch.object(hook_mod, "process_hook_payload", side_effect=RuntimeError("unexpected crash")), \
                mock.patch.object(sys, "stdin", io.StringIO(pre_tool_payload)), \
                mock.patch.object(sys, "stdout", new_callable=io.StringIO) as out_buf, \
                mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err_buf:
            rc = hook_mod.main(["--harness", "antigravity"])
            self.assertEqual(rc, 0)
            parsed = json.loads(out_buf.getvalue())
            self.assertEqual(str(parsed.get("decision") or "").lower(), "deny")
            self.assertIn("DEV_LEAD_GATE_STRICT=1", parsed.get("reason", ""))
            self.assertIn("unexpected crash", err_buf.getvalue())

    def test_6_cli_structured_error_codes(self) -> None:
        # NOT_FOUND
        rc1, err1 = _run_cli(self.home, "decision-snooze", "--lead", "ghost", "--decision-id", "P99", "--duration", "15m")
        self.assertEqual(rc1, 1)
        self.assertEqual(err1["errorCode"], "NOT_FOUND")

        # INVALID_ARGS
        rc2, err2 = _run_cli(self.home, "decision-snooze", "--lead", "ghost", "--decision-id", "P99", "--duration", "bad")
        self.assertEqual(rc2, 1)
        self.assertEqual(err2["errorCode"], "INVALID_ARGS")

        # DUPLICATE (active ext_ref unique constraint)
        _run_cli(self.home, "instance", "upsert", "--name", "web")
        _run_cli(self.home, "task", "create", "--lead", "web", "--title", "first", "--ext-ref", "org/repo#7")
        rc3, err3 = _run_cli(self.home, "task", "create", "--lead", "web", "--title", "dup", "--ext-ref", "https://github.com/org/repo/issues/7")
        self.assertEqual(rc3, 1)
        self.assertEqual(err3["errorCode"], "DUPLICATE")

        # FORBIDDEN + PLUGIN_UNAVAILABLE
        sync_plugins(self.home, builtin_dir=BUILTIN_DIR)
        rc4, err4 = _run_cli(self.home, "plugin", "action", "--id", "builtin.github-intake", "--action", "illegal_act")
        self.assertEqual(rc4, 1)
        self.assertEqual(err4["errorCode"], "FORBIDDEN")

        _run_cli(self.home, "plugin", "disable", "builtin.github-intake")
        rc5, err5 = _run_cli(self.home, "plugin", "action", "--id", "builtin.github-intake", "--action", "refresh_now")
        self.assertEqual(rc5, 1)
        self.assertEqual(err5["errorCode"], "PLUGIN_UNAVAILABLE")

    def test_7_lazy_imports_cached_normalize_harness_and_readonly_empty_drain(self) -> None:
        # 1) Importing `core` in fresh process does NOT eagerly load `runtime`, `runtime.plugins`, `plugins.extensions.sync`, or `runtime.watchdog`
        proc = subprocess.run(
            [
                sys.executable, "-B", "-c",
                "import json, sys, core; print(json.dumps({m: (m in sys.modules) for m in ('runtime', 'runtime.plugins', 'plugins.extensions.sync', 'runtime.watchdog')}))",
            ],
            cwd=str(REPO_ROOT), capture_output=True, text=True, check=True,
        )
        loaded = json.loads(proc.stdout)
        self.assertEqual(loaded, {"runtime": False, "runtime.plugins": False, "plugins.extensions.sync": False, "runtime.watchdog": False})

        # 1b) Zero-downtime `core/cli.py` trampoline forwards seamlessly to `runtime/cli.py`
        tramp = subprocess.run(
            [sys.executable, str(REPO_ROOT / "core" / "cli.py"), "--home", str(self.home), "doctor"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, check=True,
        )
        tramp_res = json.loads(tramp.stdout)
        self.assertTrue(tramp_res.get("ok"), tramp_res)

        # 2) `normalize_harness` resolves builtin aliases via static map without scanning disk
        with mock.patch.object(cu, "collect_harness_specs", side_effect=AssertionError("should not scan disk")):
            self.assertEqual(cu.normalize_harness("claude-code"), "claude")
            self.assertEqual(cu.normalize_harness("agy"), "antigravity")
            self.assertEqual(cu.normalize_harness("cursor-ide"), "cursor")
            self.assertEqual(cu.normalize_harness("openai-codex"), "codex")

        # 3) `drain_inbox` on empty inbox executes read-only SELECT and never starts `BEGIN IMMEDIATE`
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "quiet", scope="静默测试")
            sql_log: list[str] = []
            conn.set_trace_callback(sql_log.append)
            items = core.drain_inbox(conn, self.home, "quiet")
            conn.set_trace_callback(None)
            self.assertEqual(items, [])
            self.assertFalse(any("BEGIN IMMEDIATE" in stmt.upper() for stmt in sql_log), sql_log)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
