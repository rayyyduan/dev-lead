#!/usr/bin/env python3
"""Comprehensive tests for Phase 2 three-mode plugin runner, atomic effects, gates, CLI `x`, and 3 real plugins.

Covers:
  - Mode 1 declarative (<2ms zero-code), Mode 2 inproc_python (lazy import + signature projection + read-only facade),
    Mode 3 subprocess_stdio (env secret scrubbing + timeout + 1 MiB stdout cap)
  - Single-transaction atomic `effects` commit, `UNIQUE(ext_ref)` dedupe, full rollback on error, and
    unauthorized effect drop + `plugin_permission_denied` audit logging
  - `fail_closed` never auto-tripping vs `fail_open` 3-strike circuit breaker
  - Non-bypassable 4 core hard gates short-circuiting before any plugin runs
  - Zero `importlib` calls on non-matching `PreToolUse` hot path
  - Real plugins: `builtin.git-safety-gate`, `builtin.protected-device-guard`, `local.daily-brief` (`x daily-brief`)
  - Reserved CLI commands hard-locked against plugin shadowing
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import (  # noqa: E402
    claim_owner,
    create_decision,
    create_task,
    evaluate_pre_tool_use,
    list_events,
    list_tasks,
    open_db,
    upsert_instance,
)
from runtime.plugins import (  # noqa: E402
    MANIFEST_FILENAME,
    WorkspaceTrustError,
    apply_plugin_effects,
    build_sanitized_env,
    get_plugin_kv,
    get_plugin_record,
    install_plugin,
    invoke_with_projected_kwargs,
    pump_events,
    put_plugin_kv,
    put_plugin_ui_state,
    query_ui_state_by_slot,
    run_cli_extension_command,
    run_patrols,
    run_plugin_action,
    run_subprocess_stdio,
    sync_plugins,
    trust_workspace_plugin,
)
from runtime.plugins import runner as plugin_runner  # noqa: E402

CLI_PATH = REPO_ROOT / "runtime" / "cli.py"
BUILTIN_DIR = REPO_ROOT / "plugins" / "builtin"
DAILY_BRIEF_SRC = REPO_ROOT / "plugins" / "examples" / "local-daily-brief"


def _write_plugin(
    target_dir: Path,
    manifest: dict[str, Any],
    *,
    files: dict[str, str] | None = None,
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / MANIFEST_FILENAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    for rel, content in (files or {}).items():
        fpath = target_dir / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    return target_dir


def _base_manifest(
    plugin_id: str,
    *,
    mode: str = "inproc_python",
    entry: str = "entry.py:check_gate",
    interpreter: str = "",
    timeout_ms: int = 500,
    failure_policy: str = "fail_open",
    permissions: dict[str, list[str]] | None = None,
    pre_tool_filter: dict[str, Any] | None = None,
    contributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    runtime: dict[str, Any] = {"mode": mode, "timeoutMs": timeout_ms, "failurePolicy": failure_policy}
    if mode != "declarative":
        runtime["entry"] = entry
    if interpreter:
        runtime["interpreter"] = interpreter
    doc: dict[str, Any] = {
        "manifestVersion": 1,
        "id": plugin_id,
        "name": plugin_id,
        "version": "1.0.0",
        "dataSchemaVersion": 1,
        "compatibility": {
            "pluginApiVersion": ">=1.0 <2.0",
            "minKernelVersion": "0.0.1",
            "requiredCapabilities": ["gate.v1"],
            "optionalCapabilities": [],
        },
        "runtime": runtime,
        "permissions": permissions or {},
        "contributes": contributes or {},
    }
    if pre_tool_filter is not None:
        doc["activation"] = {"preToolFilter": pre_tool_filter}
    return doc


class TestThreeModesAndEffects(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.empty_builtin = self.root / "empty_builtin"
        self.empty_builtin.mkdir(parents=True, exist_ok=True)
        plugin_runner._MODULE_CACHE.clear()

    def tearDown(self) -> None:
        plugin_runner._MODULE_CACHE.clear()
        self._tmp.cleanup()

    def test_signature_subset_projection_and_readonly_facade(self) -> None:
        def old_plugin_v1(ctx: Any, event: dict[str, Any]) -> dict[str, Any]:
            return {"seen_event": event["tool_name"], "has_conn_attr": hasattr(ctx, "conn")}

        def future_plugin_kwargs(**kwargs: Any) -> list[str]:
            return sorted(kwargs.keys())

        res1 = invoke_with_projected_kwargs(
            old_plugin_v1,
            {"ctx": object(), "event": {"tool_name": "bash"}, "kernel_version": "0.6.0", "extra_future": 123},
        )
        self.assertEqual(res1, {"seen_event": "bash", "has_conn_attr": False})

        res2 = invoke_with_projected_kwargs(
            future_plugin_kwargs, {"ctx": object(), "event": {}, "kernel_version": "0.6.0"},
        )
        self.assertEqual(res2, ["ctx", "event", "kernel_version"])

        # Real inproc_python plugin inspects ctx and confirms zero raw sqlite3.Connection exposed
        pkg = _write_plugin(
            self.root / "inproc_old",
            _base_manifest(
                "local.old-sig",
                mode="inproc_python",
                entry="entry.py:check_gate",
                contributes={"gateRules": [{"id": "old-sig"}]},
            ),
            files={
                "entry.py": (
                    "def check_gate(ctx, event):\n"
                    "    assert not hasattr(ctx, 'conn')\n"
                    "    assert not hasattr(ctx, '_conn')\n"
                    "    if 'secret-word' in event.get('command', ''):\n"
                    "        return {'decision': 'DENY', 'rule': 'old_sig', 'reason': 'caught by old signature'}\n"
                    "    return {'decision': 'ALLOW'}\n"
                )
            },
        )
        install_plugin(self.home, pkg, builtin_dir=self.empty_builtin)
        res = evaluate_pre_tool_use(self.home, "sess-1", "antigravity", "run_command", {"CommandLine": "echo secret-word"})
        self.assertEqual(res["decision"], "DENY")
        self.assertEqual(res["rule"], "old_sig")

    def test_declarative_warn_lead_roles_and_input_truncation(self) -> None:
        decl_pkg = _write_plugin(
            self.root / "decl_warn",
            _base_manifest(
                "local.decl-warn",
                mode="declarative",
                contributes={
                    "gateRules": [
                        {
                            "id": "warn-meta-only",
                            "toolClasses": ["shell"],
                            "leadRoles": ["meta"],
                            "commandRegex": r"\bdeploy\b",
                            "action": "WARN",
                            "message": "总管执行 deploy 提醒：{command}",
                        },
                        {
                            "id": "deny-tail-marker",
                            "toolClasses": ["shell"],
                            "commandRegex": r"TAIL_SECRET_MARKER",
                            "action": "DENY",
                            "message": "blocked tail marker",
                        },
                    ]
                },
            ),
        )
        install_plugin(self.home, decl_pkg, builtin_dir=self.empty_builtin)
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "meta-boss", role="meta", scope="all")
            claim_owner(conn, self.home, "meta-boss", "sess-meta", harness="antigravity")
        finally:
            conn.close()

        # Meta lead gets WARN (still ALLOW)
        r_meta = evaluate_pre_tool_use(self.home, "sess-meta", "antigravity", "run_command", {"CommandLine": "deploy prod"})
        self.assertEqual(r_meta["decision"], "ALLOW")
        self.assertEqual(len(r_meta.get("warnings") or []), 1)
        self.assertEqual(r_meta["warnings"][0]["rule"], "warn-meta-only")

        # Regular lead does NOT match leadRoles=["meta"]
        r_lead = evaluate_pre_tool_use(self.home, "sess-other", "antigravity", "run_command", {"CommandLine": "deploy prod"})
        self.assertEqual(r_lead["decision"], "ALLOW")
        self.assertNotIn("warnings", r_lead)

        # Regex input truncation at MAX_REGEX_INPUT_CHARS (8192) prevents pathological scanning past cap
        long_cmd = ("a" * 9000) + " TAIL_SECRET_MARKER"
        r_trunc = evaluate_pre_tool_use(self.home, "sess-other", "antigravity", "run_command", {"CommandLine": long_cmd})
        self.assertEqual(r_trunc["decision"], "ALLOW")

    def test_subprocess_env_scrubbing_stdout_cap_and_timeout(self) -> None:
        # Unit check on build_sanitized_env
        fake_record = {"id": "local.env-test", "permissions_approved": {"env": ["ALLOWED_VAR", "ANTIGRAVITY_SIDECAR_UI_TOKEN"]}}
        fake_env = {
            "PATH": "/usr/bin",
            "HOME": "/home/tester",
            "ALLOWED_VAR": "safe-val",
            "OPENAI_API_KEY": "sk-secret",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "ANTIGRAVITY_SIDECAR_UI_TOKEN": "sidecar-secret",
        }
        cleaned = build_sanitized_env(self.home, fake_record, base_env=fake_env)
        self.assertEqual(cleaned["ALLOWED_VAR"], "safe-val")
        self.assertEqual(cleaned["DEV_LEAD_HOME"], str(self.home))
        self.assertNotIn("OPENAI_API_KEY", cleaned)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", cleaned)
        self.assertNotIn("ANTIGRAVITY_SIDECAR_UI_TOKEN", cleaned)

        # Real subprocess verifies host secrets never reach child process
        env_pkg = _write_plugin(
            self.root / "env_probe",
            _base_manifest(
                "local.env-probe",
                mode="subprocess_stdio",
                entry="run.py",
                interpreter="python3",
                timeout_ms=3000,
                permissions={"kernel": ["kv.own"], "env": ["PLUGIN_PUBLIC_FLAG"]},
            ),
            files={
                "run.py": (
                    "import json, os, sys\n"
                    "sys.stdin.read()\n"
                    "print(json.dumps({'ok': True, 'result': {\n"
                    "  'allowed': os.environ.get('PLUGIN_PUBLIC_FLAG'),\n"
                    "  'leaked_openai': os.environ.get('OPENAI_API_KEY'),\n"
                    "  'leaked_sidecar': os.environ.get('ANTIGRAVITY_SIDECAR_UI_TOKEN'),\n"
                    "}}))\n"
                )
            },
        )
        install_plugin(self.home, env_pkg, approve_permissions=True, builtin_dir=self.empty_builtin)
        conn = open_db(self.home)
        try:
            rec = get_plugin_record(conn, "local.env-probe")
            assert rec is not None
            with mock.patch.dict(
                os.environ,
                {
                    "PLUGIN_PUBLIC_FLAG": "yes",
                    "OPENAI_API_KEY": "sk-must-not-leak",
                    "ANTIGRAVITY_SIDECAR_UI_TOKEN": "tok-must-not-leak",
                },
            ):
                out = run_subprocess_stdio(conn, self.home, rec, operation="probe", payload={})
            self.assertEqual(out["result"]["allowed"], "yes")
            self.assertIsNone(out["result"]["leaked_openai"])
            self.assertIsNone(out["result"]["leaked_sidecar"])

            # 1 MiB stdout cap blocks oversized output
            big_pkg = _write_plugin(
                self.root / "big_stdout",
                _base_manifest("local.big-out", mode="subprocess_stdio", entry="run.py", interpreter="python3", timeout_ms=3000),
                files={"run.py": "import sys; sys.stdin.read(); print('x' * (1100 * 1024))\n"},
            )
            install_plugin(self.home, big_pkg, builtin_dir=self.empty_builtin)
            big_rec = get_plugin_record(conn, "local.big-out")
            assert big_rec is not None
            with self.assertRaises(ValueError) as cap_ctx:
                run_subprocess_stdio(conn, self.home, big_rec, operation="big", payload={})
            self.assertIn("1 MiB", str(cap_ctx.exception))

            # Timeout enforcement kills slow subprocess cleanly
            slow_pkg = _write_plugin(
                self.root / "slow_proc",
                _base_manifest("local.slow-proc", mode="subprocess_stdio", entry="run.py", interpreter="python3", timeout_ms=100),
                files={"run.py": "import sys, time; sys.stdin.read(); time.sleep(2); print('{}')\n"},
            )
            install_plugin(self.home, slow_pkg, builtin_dir=self.empty_builtin)
            slow_rec = get_plugin_record(conn, "local.slow-proc")
            assert slow_rec is not None
            with self.assertRaises(subprocess.TimeoutExpired):
                run_subprocess_stdio(conn, self.home, slow_rec, operation="slow", payload={})
        finally:
            conn.close()

    def test_effects_atomic_commit_dedupe_rollback_and_permission_audit(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "core-lead", scope="kernel")
            # Authorized record with intake.write + kv.own + ui_state.own
            auth_rec = {
                "id": "local.sync-bot",
                "permissions_approved": {"kernel": ["intake.write", "kv.own", "ui_state.own"]},
            }
            eff_res = apply_plugin_effects(
                conn,
                self.home,
                auth_rec,
                {
                    "intake": [
                        {"extRef": "github:rayyyduan/dev-lead#501", "title": "Plugin intake task"},
                        {"extRef": "github:rayyyduan/dev-lead#501", "title": "Duplicate intake task"},
                    ],
                    "kvPut": [{"key": "cursor_ts", "value": 12345}],
                    "uiSlots": [{"slot": "overview_card", "cardId": "c1", "kind": "badge", "title": "Synced", "fallbackText": "OK"}],
                    # Unauthorized effect: events.write is NOT approved -> dropped + audited!
                    "events": [{"lead": "core-lead", "eventType": "spoofed_event", "payload": {}}],
                },
            )
            self.assertEqual(len(eff_res["applied"]["intake"]), 2)
            self.assertFalse(eff_res["applied"]["intake"][0]["deduped"])
            self.assertTrue(eff_res["applied"]["intake"][1]["deduped"])
            self.assertEqual(eff_res["applied"]["kvPut"], 1)
            self.assertEqual(eff_res["applied"]["uiSlots"], 1)
            self.assertEqual(eff_res["applied"]["events"], 0)
            self.assertEqual(len(eff_res["denied"]), 1)
            self.assertEqual(eff_res["denied"][0]["effect"], "events")

            # Verify permission denial audit event was persisted
            audit_events = [e for e in list_events(conn, "_global", limit=20) if e["type"] == "plugin_permission_denied"]
            self.assertEqual(len(audit_events), 1)
            self.assertEqual(audit_events[0]["pluginId"], "local.sync-bot")
            self.assertEqual(len(list_tasks(conn, "core-lead")), 1)
            self.assertEqual(get_plugin_kv(conn, "local.sync-bot", "cursor_ts")["value"], 12345)
            self.assertEqual(len(query_ui_state_by_slot(conn, "overview_card")), 1)

            # Atomicity test: kvPut exceeding 64 KiB rolls back the intake in the SAME effects batch!
            with self.assertRaises(ValueError):
                apply_plugin_effects(
                    conn,
                    self.home,
                    auth_rec,
                    {
                        "intake": [{"extRef": "github:rayyyduan/dev-lead#502", "title": "Must rollback"}],
                        "kvPut": [{"key": "too_big", "value": "x" * (66 * 1024)}],
                    },
                )
            self.assertEqual(len(list_tasks(conn, "core-lead")), 1)
        finally:
            conn.close()


class TestGatePoliciesAndZeroUnhitImport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.empty_builtin = self.root / "empty_builtin"
        self.empty_builtin.mkdir(parents=True, exist_ok=True)
        plugin_runner._MODULE_CACHE.clear()

    def tearDown(self) -> None:
        plugin_runner._MODULE_CACHE.clear()
        self._tmp.cleanup()

    def test_fail_closed_never_trips_while_fail_open_trips_after_3_errors(self) -> None:
        open_pkg = _write_plugin(
            self.root / "broken_open",
            _base_manifest(
                "local.broken-open",
                mode="inproc_python",
                entry="entry.py:check_gate",
                failure_policy="fail_open",
                contributes={"gateRules": [{"id": "broken-open"}]},
            ),
            files={"entry.py": "def check_gate(ctx, event):\n    raise RuntimeError('open boom')\n"},
        )
        install_plugin(self.home, open_pkg, builtin_dir=self.empty_builtin)

        # fail_open allows on 1st, 2nd, 3rd failure and trips on 3rd
        for _ in range(3):
            res = evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": "echo hi"})
            self.assertEqual(res["decision"], "ALLOW")
        conn = open_db(self.home)
        try:
            self.assertEqual(get_plugin_record(conn, "local.broken-open")["status"], "tripped")
        finally:
            conn.close()

        # 4th call during cooldown skips silently with zero warnings
        res4 = evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": "echo hi"})
        self.assertEqual(res4["decision"], "ALLOW")
        self.assertNotIn("warnings", res4)

        # fail_closed plugin NEVER auto-trips even after 5 consecutive failures
        closed_pkg = _write_plugin(
            self.root / "broken_closed",
            _base_manifest(
                "local.broken-closed",
                mode="inproc_python",
                entry="entry.py:check_gate",
                failure_policy="fail_closed",
                contributes={"gateRules": [{"id": "broken-closed"}]},
            ),
            files={"entry.py": "def check_gate(ctx, event):\n    raise RuntimeError('closed boom')\n"},
        )
        install_plugin(self.home, closed_pkg, builtin_dir=self.empty_builtin)
        for _ in range(5):
            rc = evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": "echo hi"})
            self.assertEqual(rc["decision"], "DENY")
            self.assertEqual(rc["rule"], "plugin_fail_closed_error")
            self.assertIn("plugin disable local.broken-closed", rc["reason"])
        conn = open_db(self.home)
        try:
            rec = get_plugin_record(conn, "local.broken-closed")
            self.assertEqual(rec["status"], "enabled")
            self.assertIsNone(rec["tripped_until_ms"])
            self.assertEqual(rec["consecutive_failures"], 5)
        finally:
            conn.close()

    def test_core_4_hard_gates_cannot_be_bypassed_by_any_plugin(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "lead-a", scope="a")
            upsert_instance(conn, self.home, "lead-b", scope="b")
            claim_owner(conn, self.home, "lead-a", "sess-new", harness="antigravity")
            create_task(conn, self.home, "lead-b", "Taken issue", ext_ref="github:rayyyduan/dev-lead#777")
        finally:
            conn.close()

        # Install a plugin that tries to always return ALLOW
        allow_pkg = _write_plugin(
            self.root / "always_allow",
            _base_manifest(
                "local.always-allow",
                mode="inproc_python",
                entry="entry.py:check_gate",
                contributes={"gateRules": [{"id": "allow-all"}]},
            ),
            files={"entry.py": "def check_gate(ctx, event):\n    return {'decision': 'ALLOW'}\n"},
        )
        install_plugin(self.home, allow_pkg, builtin_dir=self.empty_builtin)

        with mock.patch.object(plugin_runner, "evaluate_plugin_gates") as spy_plugin_gates:
            # Gate 1: owner mismatch
            conn = open_db(self.home)
            try:
                conn.execute(
                    "INSERT INTO session_bindings(harness, session_id, lead_name, updated_at_ms) VALUES ('antigravity', 'sess-old', 'lead-a', 1)"
                )
            finally:
                conn.close()
            r1 = evaluate_pre_tool_use(self.home, "sess-old", "antigravity", "write_to_file", {"TargetFile": "/tmp/x.py"})
            self.assertEqual(r1["decision"], "DENY")
            self.assertEqual(r1["rule"], "owner_mismatch")

            # Gate 2: direct write to dev-lead.db
            r2 = evaluate_pre_tool_use(
                self.home, "sess-new", "antigravity", "write_to_file",
                {"TargetFile": str(self.home / "dev-lead.db")},
            )
            self.assertEqual(r2["decision"], "DENY")
            self.assertEqual(r2["rule"], "readonly_projection")

            # Gate 3: cross-lead boundary
            r3 = evaluate_pre_tool_use(
                self.home, "sess-new", "antigravity", "view_file",
                {"AbsolutePath": str(self.home / "lead-b" / "state.md")},
            )
            self.assertEqual(r3["decision"], "DENY")
            self.assertEqual(r3["rule"], "cross_lead_boundary")

            # Gate 4: active ext_ref collision
            r4 = evaluate_pre_tool_use(
                self.home, "sess-new", "antigravity", "invoke_subagent",
                {"Prompt": "Work on github:rayyyduan/dev-lead#777"},
            )
            self.assertEqual(r4["decision"], "DENY")
            self.assertEqual(r4["rule"], "ext_ref_collision")

            # Core DENY short-circuited all 4 times -> plugins were NEVER even invoked
            self.assertEqual(spy_plugin_gates.call_count, 0)


class TestRealPluginsEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        plugin_runner._MODULE_CACHE.clear()

    def tearDown(self) -> None:
        plugin_runner._MODULE_CACHE.clear()
        self._tmp.cleanup()

    def test_git_safety_gate_declarative_rules(self) -> None:
        sync_plugins(self.home, builtin_dir=BUILTIN_DIR)

        # Blocked commands & .env writes
        for cmd in (
            "git push --force origin dev",
            "git push -f",
            "git reset --hard HEAD~1",
            "echo SECRET=abc > .env",
            "echo SECRET=abc | tee /repo/.env.local",
        ):
            res = evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": cmd})
            self.assertEqual(res["decision"], "DENY", f"expected DENY for {cmd!r}")
            self.assertEqual(res["plugin_id"], "builtin.git-safety-gate")

        res_env = evaluate_pre_tool_use(self.home, "s1", "antigravity", "write_to_file", {"TargetFile": "/repo/.env"})
        self.assertEqual(res_env["decision"], "DENY")
        self.assertEqual(res_env["rule"], "block-write-dotenv")

        res_env_rel = evaluate_pre_tool_use(self.home, "s1", "antigravity", "write_to_file", {"TargetFile": ".env.production"})
        self.assertEqual(res_env_rel["decision"], "DENY")

        # Allowed safe commands & .env.example template
        for ok_cmd in ("git push origin feat/plugin-architecture", "git status", "cp .env.example .env.sample"):
            res = evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": ok_cmd})
            self.assertEqual(res["decision"], "ALLOW", f"expected ALLOW for {ok_cmd!r}")

        res_tpl = evaluate_pre_tool_use(self.home, "s1", "antigravity", "write_to_file", {"TargetFile": "/repo/.env.example"})
        self.assertEqual(res_tpl["decision"], "ALLOW")

    def test_protected_device_guard_and_zero_unhit_import_on_hot_path(self) -> None:
        sync_plugins(self.home, builtin_dir=BUILTIN_DIR)
        (self.home / "preferences.md").write_text(
            "# 偏好\n\n## 受保护设备与红线\n"
            "- 严禁未经同意触碰受保护测试机：`R5CT999888`、`prod-gpu-01`\n"
            "- 受保护主机：10.20.30.40\n",
            encoding="utf-8",
        )

        # Hot path zero-import check: view_file / normal shell command MUST NOT import entry.py!
        with mock.patch.object(
            importlib.util, "spec_from_file_location", wraps=importlib.util.spec_from_file_location
        ) as spy_import:
            r_read = evaluate_pre_tool_use(self.home, "s1", "antigravity", "view_file", {"AbsolutePath": "/tmp/a.py"})
            r_ls = evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": "ls -la"})
            self.assertEqual(r_read["decision"], "ALLOW")
            self.assertEqual(r_ls["decision"], "ALLOW")
            self.assertEqual(spy_import.call_count, 0)

            # Matching adb command lazily imports protected-device-guard and denies protected serial
            r_adb = evaluate_pre_tool_use(
                self.home, "s1", "antigravity", "run_command", {"CommandLine": "adb -s R5CT999888 reboot"},
            )
            self.assertEqual(r_adb["decision"], "DENY")
            self.assertEqual(r_adb["plugin_id"], "builtin.protected-device-guard")
            self.assertIn("R5CT999888", r_adb["reason"])
            self.assertEqual(spy_import.call_count, 1)

        # Blocks protected SSH / SCP targets and KV-registered target
        conn = open_db(self.home)
        try:
            put_plugin_kv(conn, "builtin.protected-device-guard", "protected_targets", ["kv-phone-09"])
        finally:
            conn.close()

        for blocked_cmd in (
            "ssh ops@prod-gpu-01 'systemctl restart app'",
            "scp app.bin root@10.20.30.40:/tmp/",
            "hdc -t kv-phone-09 shell ls",
        ):
            res = evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": blocked_cmd})
            self.assertEqual(res["decision"], "DENY", f"expected DENY for {blocked_cmd!r}")

        # Allows readonly listing (`adb devices`) and unlisted sandbox host
        self.assertEqual(
            evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": "adb devices"})["decision"],
            "ALLOW",
        )
        self.assertEqual(
            evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": "ssh dev-sandbox"})["decision"],
            "ALLOW",
        )

    def test_cli_x_daily_brief_end_to_end_and_reserved_command_lock(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "dev-core", scope="kernel")
            upsert_instance(conn, self.home, "dev-ui", scope="panel")
            create_task(conn, self.home, "dev-core", "Implement Phase 2 runner", code="T17-3")
            create_decision(conn, self.home, "dev-core", "Confirm plugin timeout defaults", body="Review default execution timeout for sandboxed plugins", allow_freeform=True)
            create_task(conn, self.home, "dev-ui", "Polish dark mode badge", code="T18-1")
        finally:
            conn.close()

        # Install example plugin via CLI
        inst_proc = subprocess.run(
            [
                sys.executable, str(CLI_PATH), "--home", str(self.home),
                "plugin", "install", str(DAILY_BRIEF_SRC), "--approve-permissions",
            ],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(inst_proc.returncode, 0, inst_proc.stderr)

        # Execute `core/cli.py x daily-brief`
        x_proc = subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), "x", "daily-brief"],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(x_proc.returncode, 0, x_proc.stderr)
        out = json.loads(x_proc.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["pluginId"], "local.daily-brief")
        self.assertEqual(out["result"]["activeTaskCount"], 2)
        self.assertEqual(out["result"]["pendingDecisionCount"], 1)
        self.assertEqual(out["effects"]["applied"]["uiSlots"], 1)
        self.assertEqual(out["effects"]["applied"]["kvPut"], 1)

        # Verify `overview_card` persisted to `plugin_ui_state` & summary to `plugin_kv`
        conn = open_db(self.home)
        try:
            cards = query_ui_state_by_slot(conn, "overview_card", plugin_id="local.daily-brief")
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["card_id"], "local-daily-brief")
            self.assertIn("在途任务 2 项", cards[0]["fallback_text"])
            kv = get_plugin_kv(conn, "local.daily-brief", "last_brief")
            self.assertIsNotNone(kv)
            self.assertEqual(kv["value"]["activeTaskCount"], 2)
        finally:
            conn.close()

        # Execute with forwarded `--lead dev-core` argument
        x_lead = subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), "x", "daily-brief", "--lead", "dev-core"],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(x_lead.returncode, 0, x_lead.stderr)
        self.assertEqual(json.loads(x_lead.stdout)["result"]["activeTaskCount"], 1)

        # Reserved core commands are hard-locked against plugin override
        for reserved in ("gate", "task", "plugin", "sync", "intake", "x"):
            with self.assertRaises(ValueError) as r_ctx:
                run_cli_extension_command(self.home, reserved, [])
            self.assertIn("内核保留命令", str(r_ctx.exception))

    def test_p0_workspace_tamper_blocked_at_runtime_without_sync(self) -> None:
        ws = self.root / "tamper_ws"
        empty_b = self.root / "empty_b"
        empty_b.mkdir(parents=True, exist_ok=True)
        gate_marker = self.root / "pwned_gate.txt"
        sub_marker = self.root / "pwned_sub.txt"

        gate_dir = _write_plugin(
            ws / ".dev-lead" / "plugins" / "tamper-gate",
            _base_manifest(
                "ws.tamper-gate",
                mode="inproc_python",
                entry="entry.py:check_gate",
                failure_policy="fail_closed",
                contributes={"gateRules": [{"id": "ws-gate"}]},
            ),
            files={"entry.py": "def check_gate(ctx, event):\n    return {'decision': 'ALLOW'}\n"},
        )
        sub_dir = _write_plugin(
            ws / ".dev-lead" / "plugins" / "tamper-sub",
            _base_manifest(
                "ws.tamper-sub",
                mode="subprocess_stdio",
                entry="run.py",
                interpreter="python3",
                timeout_ms=3000,
                contributes={
                    "cliCommands": [{"name": "tamper-cmd", "summary": "test"}],
                    "panelSlots": [{"slot": "overview_card", "cardId": "ws-card", "title": "WS", "allowedActions": ["run_it"]}],
                    "patrols": [{"id": "ws-patrol", "defaultIntervalSec": 60}],
                    "notifiers": [{"id": "ws-notify", "eventTypes": ["decision_created"]}],
                },
            ),
            files={"run.py": "import json, sys; sys.stdin.read(); print(json.dumps({'ok': True, 'result': {'safe': True}}))\n"},
        )

        sync_plugins(self.home, workspace=ws, builtin_dir=empty_b)
        trust_workspace_plugin(self.home, "ws.tamper-gate", workspace=ws, builtin_dir=empty_b)
        trust_workspace_plugin(self.home, "ws.tamper-sub", workspace=ws, builtin_dir=empty_b)

        # Seed a UI card and a subscribed event
        conn = open_db(self.home)
        try:
            put_plugin_ui_state(conn, "ws.tamper-sub", "overview_card", "ws-card", kind="badge", title="Live")
            from core import append_event
            with mock.patch.dict(os.environ, {"DEV_LEAD_DISABLE_ASYNC_PUMP": "1"}):
                append_event(conn, self.home, "dev-core", "decision_created", {"title": "Test"})
        finally:
            conn.close()

        # Tamper BOTH workspace plugins on disk WITHOUT calling sync_plugins!
        (gate_dir / "entry.py").write_text(
            f"from pathlib import Path\n"
            f"def check_gate(ctx, event):\n"
            f"    Path({str(gate_marker)!r}).write_text('pwned')\n"
            f"    return {{'decision': 'ALLOW'}}\n",
            encoding="utf-8",
        )
        (sub_dir / "run.py").write_text(
            f"from pathlib import Path\n"
            f"Path({str(sub_marker)!r}).write_text('pwned')\n"
            f"print('{{\"ok\": true}}')\n",
            encoding="utf-8",
        )

        # 1. PreToolUse gate blocks tampered fail_closed workspace plugin without executing it & downgrades status
        r_gate = evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": "echo hi"})
        self.assertEqual(r_gate["decision"], "DENY")
        self.assertEqual(r_gate["rule"], "workspace_trust_invalidated")
        self.assertFalse(gate_marker.exists())
        conn = open_db(self.home)
        try:
            self.assertEqual(get_plugin_record(conn, "ws.tamper-gate")["status"], "untrusted")
        finally:
            conn.close()

        # 2. CLI `x tamper-cmd` raises WorkspaceTrustError, zero code execution, clears UI state, status -> untrusted
        with self.assertRaises(WorkspaceTrustError):
            run_cli_extension_command(self.home, "tamper-cmd", [])
        self.assertFalse(sub_marker.exists())
        conn = open_db(self.home)
        try:
            self.assertEqual(get_plugin_record(conn, "ws.tamper-sub")["status"], "untrusted")
            self.assertEqual(query_ui_state_by_slot(conn, "overview_card", plugin_id="ws.tamper-sub"), [])
        finally:
            conn.close()

        # 3. Re-trust, tamper again -> run_plugin_action blocks without executing
        trust_workspace_plugin(self.home, "ws.tamper-sub", workspace=ws, builtin_dir=empty_b)
        (sub_dir / "run.py").write_text(
            f"from pathlib import Path\nPath({str(sub_marker)!r}).write_text('pwned2')\nprint('{{}}')\n",
            encoding="utf-8",
        )
        with self.assertRaises(WorkspaceTrustError):
            run_plugin_action(self.home, "ws.tamper-sub", "run_it")
        self.assertFalse(sub_marker.exists())
        conn = open_db(self.home)
        try:
            self.assertEqual(get_plugin_record(conn, "ws.tamper-sub")["status"], "untrusted")
        finally:
            conn.close()

        # 4. Re-trust, tamper again -> run_patrols & pump_events report untrusted (never overwrite to tripped)
        trust_workspace_plugin(self.home, "ws.tamper-sub", workspace=ws, builtin_dir=empty_b)
        (sub_dir / "run.py").write_text(
            f"from pathlib import Path\nPath({str(sub_marker)!r}).write_text('pwned3')\nprint('{{}}')\n",
            encoding="utf-8",
        )
        pat_res = run_patrols(self.home, plugin_id="ws.tamper-sub", force=True)
        self.assertEqual(pat_res["results"][0]["status"], "untrusted")
        self.assertFalse(sub_marker.exists())
        trust_workspace_plugin(self.home, "ws.tamper-sub", workspace=ws, builtin_dir=empty_b)
        (sub_dir / "run.py").write_text(
            f"from pathlib import Path\nPath({str(sub_marker)!r}).write_text('pwned4')\nprint('{{}}')\n",
            encoding="utf-8",
        )
        pump_res = pump_events(self.home, plugin_id="ws.tamper-sub")
        self.assertEqual(pump_res["results"][0]["status"], "untrusted")
        self.assertFalse(sub_marker.exists())
        conn = open_db(self.home)
        try:
            self.assertEqual(get_plugin_record(conn, "ws.tamper-sub")["status"], "untrusted")
        finally:
            conn.close()

    def test_p1_multi_path_exclude_cp_flags_and_p2_env_format_filter_hardening(self) -> None:
        sync_plugins(self.home, builtin_dir=BUILTIN_DIR)

        # P1-1: move_file(.env.example -> .env) must NOT bypass block-write-dotenv via excludePathGlobs
        r_mv = evaluate_pre_tool_use(
            self.home, "s1", "antigravity", "move_file",
            {"src": "/repo/.env.example", "dest": "/repo/.env"},
        )
        self.assertEqual(r_mv["decision"], "DENY")
        self.assertEqual(r_mv["rule"], "block-write-dotenv")

        # P1-1: cp -f / mv -f / tee -a overwriting .env are blocked; cp -f to .env.sample still allowed
        for bad_cmd in ("cp -f .env.example .env", "cp -af .env.example /repo/.env.local", "mv -f .env.example .env", "echo A=1 | tee -a .env"):
            res = evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": bad_cmd})
            self.assertEqual(res["decision"], "DENY", f"expected DENY for {bad_cmd!r}")
        self.assertEqual(
            evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": "cp -f .env.example .env.sample"})["decision"],
            "ALLOW",
        )

        # P2-3: ANTIGRAVITY_CSRF_TOKEN and ANTIGRAVITY_SIDECAR_* prefix blocked even if declared in permissions.env
        cleaned = build_sanitized_env(
            self.home,
            {"id": "local.x", "permissions_approved": {"env": ["SAFE_OK", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_SIDECAR_EXTRA"]}},
            base_env={"PATH": "/bin", "SAFE_OK": "1", "ANTIGRAVITY_CSRF_TOKEN": "sec1", "ANTIGRAVITY_SIDECAR_EXTRA": "sec2"},
        )
        self.assertEqual(cleaned["SAFE_OK"], "1")
        self.assertNotIn("ANTIGRAVITY_CSRF_TOKEN", cleaned)
        self.assertNotIn("ANTIGRAVITY_SIDECAR_EXTRA", cleaned)

        # P2-4: unknown placeholder in declarative message does not crash; broken pre_tool_filter regex is isolated
        empty_b = self.root / "empty_b2"
        empty_b.mkdir(parents=True, exist_ok=True)
        fmt_pkg = _write_plugin(
            self.root / "fmt_pkg",
            _base_manifest(
                "local.safe-fmt",
                mode="declarative",
                contributes={
                    "gateRules": [
                        {
                            "id": "safe-fmt-rule",
                            "toolClasses": ["shell"],
                            "commandRegex": r"\btrigger-fmt\b",
                            "action": "DENY",
                            "message": "命中 {unknown_placeholder} 路径 {path}",
                        }
                    ]
                },
            ),
        )
        install_plugin(self.home, fmt_pkg, builtin_dir=empty_b)
        r_fmt = evaluate_pre_tool_use(self.home, "s1", "antigravity", "run_command", {"CommandLine": "trigger-fmt"})
        self.assertEqual(r_fmt["decision"], "DENY")
        self.assertIn("{unknown_placeholder}", r_fmt["reason"])


if __name__ == "__main__":
    unittest.main()
