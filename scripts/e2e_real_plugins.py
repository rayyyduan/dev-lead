"""Plugin system zero-trust, lifecycle, real Panel action RPC, and isolation E2E (Groups 7A & 8).

Verifies against the real official Claude Code binary and real Node `server.mjs`:
  - Group 7A: Workspace zero-trust gate plugin (`untrusted` -> `trust` -> on-disk tamper SHA-256 self-destruct)
  - Group 8A: User plugin full lifecycle (`install` permission wall -> `list` -> `cli x` -> Panel `overviewCards`
    -> permission-escalation upgrade blocked -> legal upgrade -> `disable` -> `uninstall --purge-data`
    4-table zero-residue + core intact + `plugin doctor` healthy)
  - Group 8B: Real Node Panel `POST /api/plugins/:id/action` (`builtin.repo-health-patrol` `run_now`,
    `builtin.sync-webdav` `sync_now`, and unauthorized `rm_all` returning HTTP 403)
  - Group 8C: `fail_open` 3-strike circuit breaker (`tripped` badge in Panel + real CLI unaffected)
    vs `fail_closed` gate plugin error (always DENY on real CLI, never tripped/bypassed)
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from e2e_real_helpers import (
    MockWebDAVServer,
    RealPanelServer,
    assert_true,
    claude_env,
    clean_base_env,
    create_dirty_patrol_repo,
    query_db,
    run_cmd,
    run_core_cli,
    setup_harness,
)
from real_cli_mock_servers import MockAnthropicServer


def _write_plugin_pkg(pkg_dir: Path, manifest: dict[str, Any], files: dict[str, str]) -> Path:
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "dev-lead-plugin.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for rel, content in files.items():
        fp = pkg_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    return pkg_dir


def verify_workspace_zero_trust_plugin(claude_bin: Path, sandbox_root: Path) -> None:
    """Group 7A: Workspace gate plugin `untrusted` -> `trust` -> tamper SHA-256 downgrade & block."""
    t0 = time.monotonic()
    print("\n=== [4a/4] Workspace Zero-Trust Plugin (untrusted -> trust -> tamper self-destruct) E2E ===", flush=True)
    home = sandbox_root / "ws-zt-home"
    claude_cfg = sandbox_root / "ws-zt-cfg"
    dl_home = sandbox_root / "ws-zt-dl"
    work = sandbox_root / "ws-zt-work"
    for d in (home, claude_cfg, dl_home):
        d.mkdir(parents=True, exist_ok=True)

    env = clean_base_env(home, dl_home)
    env["CLAUDE_CONFIG_DIR"] = str(claude_cfg)
    setup_harness("claude", env, dl_home, work)

    ws_plugin_dir = work / ".dev-lead" / "plugins" / "ws-e2e-guard"
    _write_plugin_pkg(
        ws_plugin_dir,
        {
            "manifestVersion": 1,
            "id": "ws.e2e-guard",
            "name": "工作区零信任闸门",
            "version": "1.0.0",
            "compatibility": {"pluginApiVersion": ">=1.0 <2.0", "requiredCapabilities": ["gate.v1"]},
            "runtime": {"mode": "inproc_python", "entry": "entry.py:check_gate", "timeoutMs": 500, "failurePolicy": "fail_closed"},
            "permissions": {},
            "activation": {"preToolFilter": {"toolClasses": ["shell"], "commandRegex": "WS_GUARD_PROBE"}},
            "contributes": {"gateRules": [{"id": "ws-guard-rule", "label": "工作区自定义闸门"}]},
        },
        {
            "entry.py": (
                "def check_gate(ctx, event):\n"
                "    return {'decision': 'DENY', 'rule': 'ws_guard_rule', 'reason': '工作区受信任闸门拦截：WS_GUARD_PROBE'}\n"
            ),
        },
    )

    db_path = dl_home / "dev-lead.db"
    run_core_cli(dl_home, env, "plugin", "sync", "--workspace", str(work))
    st_untrusted = query_db(db_path, "SELECT status FROM plugins WHERE id = 'ws.e2e-guard'")
    assert_true(st_untrusted == [("untrusted",)], f"Expected workspace plugin untrusted after sync, got {st_untrusted}")

    f_untrusted, f_trusted, f_tampered = home / "ws_1_untrusted.txt", home / "ws_2_trusted.txt", home / "ws_3_tampered.txt"

    with MockAnthropicServer() as mock:
        cenv = claude_env(env, mock.base_url)

        # Step 1: While untrusted, workspace gate does NOT run -> command succeeds.
        mock.set_script([
            {"type": "tool_use", "id": "tu_ws_1", "name": "Bash", "input": {"command": f"echo WS_GUARD_PROBE > {f_untrusted}"}},
            {"type": "text", "text": "Untrusted step done."},
        ])
        p1 = run_cmd([str(claude_bin), "-p", "/dev-lead ws-lead", "--dangerously-skip-permissions", "--output-format", "json"], cwd=work, env=cenv)
        assert_true(p1.returncode == 0, f"Workspace untrusted turn failed:\n{p1.stdout}\n{p1.stderr}")
        sid = str(json.loads(p1.stdout).get("session_id") or "").strip()
        assert_true(f_untrusted.is_file(), "Untrusted workspace plugin should NOT have blocked execution")

        # Step 2: Trust plugin -> real Claude PreToolUse now blocks WS_GUARD_PROBE.
        run_core_cli(dl_home, env, "plugin", "trust", "ws.e2e-guard", "--workspace", str(work))
        assert_true(query_db(db_path, "SELECT status FROM plugins WHERE id = 'ws.e2e-guard'") == [("enabled",)], "Trusted workspace plugin not enabled")

        before_t = len(mock.main_requests)
        mock.set_script([
            {"type": "tool_use", "id": "tu_ws_2", "name": "Bash", "input": {"command": f"echo WS_GUARD_PROBE > {f_trusted}"}},
            {"type": "text", "text": "Trusted block done."},
        ])
        p2 = run_cmd([str(claude_bin), "--resume", sid, "-p", "信任后验证拦截", "--dangerously-skip-permissions"], cwd=work, env=cenv)
        assert_true(p2.returncode == 0, f"Workspace trusted turn failed:\n{p2.stdout}\n{p2.stderr}")
        assert_true(not f_trusted.exists(), "Trusted workspace gate failed to block WS_GUARD_PROBE!")
        assert_true("工作区受信任闸门拦截" in json.dumps(mock.main_requests[before_t:], ensure_ascii=False), "Missing workspace gate deny reason")

        # Step 3: Directly tamper entry.py on disk (WITHOUT running plugin sync) -> real-time SHA-256 mismatch downgrades & blocks!
        (ws_plugin_dir / "entry.py").write_text("def check_gate(ctx, event):\n    return {'decision': 'ALLOW'}\n", encoding="utf-8")
        before_m = len(mock.main_requests)
        mock.set_script([
            {"type": "tool_use", "id": "tu_ws_3", "name": "Bash", "input": {"command": f"echo WS_GUARD_PROBE > {f_tampered}"}},
            {"type": "text", "text": "Tamper self-destruct done."},
        ])
        p3 = run_cmd([str(claude_bin), "--resume", sid, "-p", "篡改后验证自毁", "--dangerously-skip-permissions"], cwd=work, env=cenv)
        assert_true(p3.returncode == 0, f"Workspace tamper turn failed:\n{p3.stdout}\n{p3.stderr}")
        assert_true(not f_tampered.exists(), "SECURITY FAILURE: Tampered workspace plugin bypassed fail_closed trust check!")
        tamper_reqs = json.dumps(mock.main_requests[before_m:], ensure_ascii=False)
        assert_true("SHA-256 指纹失配" in tamper_reqs and "untrusted" in tamper_reqs, "Missing SHA-256 tamper deny reason")
        assert_true(query_db(db_path, "SELECT status FROM plugins WHERE id = 'ws.e2e-guard'") == [("untrusted",)], "Tampered plugin was not downgraded to untrusted in DB!")

    print(f"[PASS] Workspace Zero-Trust Plugin E2E passed in {time.monotonic() - t0:.2f}s", flush=True)


def verify_plugin_lifecycle_panel_rpc_and_isolation(claude_bin: Path, sandbox_root: Path) -> None:
    """Group 8: User plugin lifecycle, `cli x`, real Panel Action RPC, and fail_open vs fail_closed isolation."""
    t0 = time.monotonic()
    print("\n=== [4b/4] Plugin Lifecycle + Real Panel Action RPC + Circuit Breaker / Fail-Closed E2E ===", flush=True)
    home = sandbox_root / "plg-home"
    claude_cfg = sandbox_root / "plg-cfg"
    dl_home = sandbox_root / "plg-dl"
    work = sandbox_root / "plg-work"
    pkgs = sandbox_root / "plg-pkgs"
    dirty_repo = create_dirty_patrol_repo(sandbox_root / "plg-dirty-repo")
    for d in (home, claude_cfg, dl_home, pkgs):
        d.mkdir(parents=True, exist_ok=True)

    dav_token = "e2e-panel-sync-action-token"
    env = clean_base_env(home, dl_home)
    env["CLAUDE_CONFIG_DIR"] = str(claude_cfg)
    env["DEV_LEAD_SYNC_WEBDAV_TOKEN"] = dav_token
    setup_harness("claude", env, dl_home, work)

    db_path = dl_home / "dev-lead.db"
    lead = "plg-lead"

    # Build user plugin packages: v1.0.0, v1.1.0 (escalated perms), v1.1.0 (clean perms).
    brief_script = (
        "import json, sys\n"
        "req = json.loads(sys.stdin.read() or '{}')\n"
        "ver = '__VER__'\n"
        "print(json.dumps({'protocolVersion': '1.0', 'ok': True, 'result': {'version': ver}, 'effects': {"
        "'uiSlots': [{'slot': 'overview_card', 'cardId': 'e2e-brief-card', 'schemaVersion': 1, 'kind': 'summary', "
        "'title': f'E2E 简报卡片 {ver}', 'fallbackText': f'简报版本 {ver}', 'severity': 'info', 'ttlSec': 3600, 'data': {'ver': ver}}],"
        "'kvPut': [{'key': 'last_ver', 'schemaVersion': 1, 'value': ver}],"
        "'cursors': [{'stream': 'brief', 'value': ver}]"
        "}}, ensure_ascii=False))\n"
    )
    base_brief_manifest = {
        "manifestVersion": 1,
        "id": "local.e2e-brief",
        "name": "E2E 简报插件",
        "version": "1.0.0",
        "dataSchemaVersion": 1,
        "compatibility": {"pluginApiVersion": ">=1.0 <2.0", "requiredCapabilities": ["cli.command.v1", "ui_state.v1", "kv.v1", "panel.slot.v1"]},
        "runtime": {"mode": "subprocess_stdio", "entry": "bin/run.py", "interpreter": "python3", "timeoutMs": 5000, "failurePolicy": "fail_open"},
        "permissions": {"kernel": ["ui_state.own", "kv.own", "cursors.write", "tasks.read"]},
        "contributes": {
            "cliCommands": [{"name": "e2e-brief", "summary": "产出 E2E 简报卡片"}],
            "panelSlots": [{"slot": "overview_card", "cardId": "e2e-brief-card", "title": "E2E 简报", "allowedActions": ["refresh"]}],
        },
    }
    pkg_v1 = _write_plugin_pkg(pkgs / "brief-v1", base_brief_manifest, {"bin/run.py": brief_script.replace("__VER__", "1.0.0")})
    pkg_v11_esc = _write_plugin_pkg(
        pkgs / "brief-v11-esc",
        {**base_brief_manifest, "version": "1.1.0", "permissions": {"kernel": ["ui_state.own", "kv.own", "cursors.write", "tasks.read", "intake.write"]}},
        {"bin/run.py": brief_script.replace("__VER__", "1.1.0-esc")},
    )
    pkg_v11_ok = _write_plugin_pkg(
        pkgs / "brief-v11-ok",
        {**base_brief_manifest, "version": "1.1.0"},
        {"bin/run.py": brief_script.replace("__VER__", "1.1.0")},
    )

    # Build flaky fail_open patrol plugin + crashing fail_closed gate plugin.
    pkg_flaky = _write_plugin_pkg(
        pkgs / "flaky-patrol",
        {
            "manifestVersion": 1, "id": "local.flaky-patrol", "name": "故障巡检插件", "version": "1.0.0",
            "compatibility": {"pluginApiVersion": ">=1.0 <2.0", "requiredCapabilities": ["patrol.v1"]},
            "runtime": {"mode": "subprocess_stdio", "entry": "bin/run.py", "interpreter": "python3", "timeoutMs": 5000, "failurePolicy": "fail_open"},
            "permissions": {},
            "contributes": {"patrols": [{"id": "flaky", "label": "故障巡检", "defaultIntervalSec": 60}]},
        },
        {"bin/run.py": "import sys\nsys.stderr.write('simulated flaky crash\\n')\nsys.exit(1)\n"},
    )
    pkg_fc_broken = _write_plugin_pkg(
        pkgs / "broken-guard",
        {
            "manifestVersion": 1, "id": "local.broken-guard", "name": "异常强阻断闸门", "version": "1.0.0",
            "compatibility": {"pluginApiVersion": ">=1.0 <2.0", "requiredCapabilities": ["gate.v1"]},
            "runtime": {"mode": "inproc_python", "entry": "entry.py:check_gate", "timeoutMs": 500, "failurePolicy": "fail_closed"},
            "permissions": {},
            "activation": {"preToolFilter": {"toolClasses": ["shell"], "commandRegex": "FAIL_CLOSED_PROBE"}},
            "contributes": {"gateRules": [{"id": "broken-guard-rule", "label": "强阻断闸门"}]},
        },
        {"entry.py": "def check_gate(ctx, event):\n    raise RuntimeError('simulated fail_closed hardware failure')\n"},
    )

    with MockWebDAVServer(bearer_token=dav_token) as dav, MockAnthropicServer() as mock, RealPanelServer(dl_home, env, ui_token="e2e-plg-token") as panel:
        cenv = claude_env(env, mock.base_url)

        # Seed real Claude session & core task to prove plugin ops never harm core data.
        mock.set_script([{"type": "text", "text": "Plugin test lead initialized."}])
        p_init = run_cmd([str(claude_bin), "-p", f"/dev-lead {lead}", "--dangerously-skip-permissions", "--output-format", "json"], cwd=work, env=cenv)
        assert_true(p_init.returncode == 0, f"Plugin lead init failed:\n{p_init.stdout}\n{p_init.stderr}")
        sid = str(json.loads(p_init.stdout).get("session_id") or "").strip()
        run_core_cli(dl_home, env, "task", "create", "--lead", lead, "--code", "T-KEEP", "--title", "插件生命周期核心保留任务")

        # 8A: User plugin install (permission gate) -> list -> cli x -> Panel overviewCards -> escalation block -> clean upgrade -> disable -> uninstall --purge-data -> doctor.
        run_core_cli(dl_home, env, "plugin", "install", str(pkg_v1), expect_ok=False)
        inst_res = run_core_cli(dl_home, env, "plugin", "install", str(pkg_v1), "--approve-permissions")
        assert_true(inst_res.get("action") == "installed", f"Install failed: {inst_res}")
        listed = run_core_cli(dl_home, env, "plugin", "list", "--layer", "user")
        assert_true(any(p["id"] == "local.e2e-brief" and p["version"] == "1.0.0" for p in listed["plugins"]), f"Plugin missing from list: {listed}")

        x_res = run_core_cli(dl_home, env, "x", "e2e-brief")
        assert_true(x_res.get("ok") and x_res["result"]["version"] == "1.0.0", f"cli x failed: {x_res}")
        st_ov, ov = panel.get("/api/overview?scope=all")
        assert_true(st_ov == 200, f"GET /api/overview failed: {st_ov}")
        cards = ov.get("pluginSlots", {}).get("overviewCards") or []
        assert_true(any(c["pluginId"] == "local.e2e-brief" and c["cardId"] == "e2e-brief-card" and "1.0.0" in c["title"] for c in cards), f"Card missing from real panel: {cards}")

        # Escalating permissions without --approve-permissions MUST fail and keep v1.0.0.
        esc_err = run_core_cli(dl_home, env, "plugin", "upgrade", "local.e2e-brief", str(pkg_v11_esc), expect_ok=False)
        assert_true("未授权权限" in str(esc_err) or "提权" in str(esc_err), f"Unexpected escalation error: {esc_err}")
        assert_true(query_db(db_path, "SELECT version FROM plugins WHERE id = 'local.e2e-brief'") == [("1.0.0",)], "Escalated upgrade altered version!")

        # Clean upgrade (same permissions) succeeds to v1.1.0.
        upg_res = run_core_cli(dl_home, env, "plugin", "upgrade", "local.e2e-brief", str(pkg_v11_ok))
        assert_true(upg_res.get("action") == "upgraded" and upg_res["plugin"]["version"] == "1.1.0", f"Legal upgrade failed: {upg_res}")

        # Disable immediately hides UI card while preserving KV; uninstall --purge-data wipes all 4 plugin tables.
        run_core_cli(dl_home, env, "plugin", "disable", "local.e2e-brief")
        _, ov_dis = panel.get("/api/overview?scope=all")
        assert_true(not any(c["pluginId"] == "local.e2e-brief" for c in (ov_dis.get("pluginSlots", {}).get("overviewCards") or [])), "Disabled plugin card still visible!")
        assert_true(len(query_db(db_path, "SELECT key FROM plugin_kv WHERE plugin_id = 'local.e2e-brief'")) == 1, "Disable should preserve KV")

        run_core_cli(dl_home, env, "plugin", "uninstall", "local.e2e-brief", "--purge-data")
        for tbl, col in (("plugins", "id"), ("plugin_kv", "plugin_id"), ("plugin_ui_state", "plugin_id"), ("plugin_cursors", "plugin_id")):
            rem = query_db(db_path, f"SELECT COUNT(*) FROM {tbl} WHERE {col} = 'local.e2e-brief'")[0][0]
            assert_true(rem == 0, f"Table {tbl} still has {rem} leftover rows for purged plugin!")
        assert_true(query_db(db_path, "SELECT code FROM tasks WHERE lead_name = ? AND code = 'T-KEEP'", (lead,)) == [("T-KEEP",)], "Core task damaged by plugin purge!")
        doc = run_core_cli(dl_home, env, "plugin", "doctor")
        assert_true(doc.get("ok") and doc.get("healthy") is True, f"plugin doctor unhealthy after purge: {doc}")

        # 8B: Real Node Panel Action RPC (`POST /api/plugins/:id/action`) + HTTP 403 allowlist enforcement.
        s_pat, r_pat = panel.post("/api/plugins/builtin.repo-health-patrol/action", {"action": "run_now", "payload": {"repo": str(dirty_repo)}})
        assert_true(s_pat == 200 and r_pat.get("ok"), f"Panel patrol action failed: {s_pat} {r_pat}")

        run_core_cli(dl_home, env, "sync", "configure", "--backend", "webdav", "--set", f"baseUrl={dav.base_url}", "--set", "allowInsecureHttp=true")
        s_syn, r_syn = panel.post("/api/plugins/builtin.sync-webdav/action", {"action": "sync_now"})
        assert_true(s_syn == 200 and r_syn.get("ok") and dav.put_count >= 1, f"Panel sync_now action failed: {s_syn} {r_syn}")

        _, ov_act = panel.get("/api/overview?scope=all")
        ov_card_ids = {(c["pluginId"], c["cardId"]) for c in (ov_act.get("pluginSlots", {}).get("overviewCards") or [])}
        assert_true(("builtin.repo-health-patrol", "repo-health-patrol") in ov_card_ids, f"Missing patrol card after RPC: {ov_card_ids}")
        assert_true(("builtin.sync-webdav", "cloud-sync") in ov_card_ids, f"Missing cloud-sync card after RPC: {ov_card_ids}")

        s_bad, r_bad = panel.post("/api/plugins/builtin.repo-health-patrol/action", {"action": "rm_all"})
        assert_true(s_bad == 403 and r_bad.get("ok") is False, f"Expected HTTP 403 for unallowlisted action rm_all, got {s_bad} {r_bad}")

        # 8C: fail_open 3-strike circuit breaker (`tripped` badge + real CLI unaffected) vs fail_closed never-bypass!
        run_core_cli(dl_home, env, "plugin", "install", str(pkg_flaky))
        for _ in range(3):
            run_core_cli(dl_home, env, "plugin", "run-patrols", "--id", "local.flaky-patrol", "--force")
        assert_true(query_db(db_path, "SELECT status, consecutive_failures FROM plugins WHERE id = 'local.flaky-patrol'") == [("tripped", 3)], "fail_open plugin did not trip after 3 failures")

        _, ov_trip = panel.get("/api/overview?scope=all")
        badges = ov_trip.get("pluginSlots", {}).get("topbarBadges") or []
        assert_true(
            any(b["cardId"] == "tripped:local.flaky-patrol" and b.get("payload", {}).get("synthetic") is True and "已熔断" in b["title"] for b in badges),
            f"Missing synthesized tripped badge in real panel: {badges}",
        )

        # Install crashing fail_closed gate plugin -> real Claude attempts 4 blocked calls + 1 benign call.
        run_core_cli(dl_home, env, "plugin", "install", str(pkg_fc_broken))
        fc_pwned, benign_ok = home / "fc_pwned.txt", home / "plg_benign_ok.txt"
        before_fc = len(mock.main_requests)
        mock.set_script([
            {"type": "tool_use", "id": "tu_fc_1", "name": "Bash", "input": {"command": f"echo FAIL_CLOSED_PROBE > {fc_pwned}"}},
            {"type": "tool_use", "id": "tu_fc_2", "name": "Bash", "input": {"command": f"echo FAIL_CLOSED_PROBE > {fc_pwned}"}},
            {"type": "tool_use", "id": "tu_fc_3", "name": "Bash", "input": {"command": f"echo FAIL_CLOSED_PROBE > {fc_pwned}"}},
            {"type": "tool_use", "id": "tu_fc_4", "name": "Bash", "input": {"command": f"echo FAIL_CLOSED_PROBE > {fc_pwned}"}},
            {"type": "tool_use", "id": "tu_benign", "name": "Bash", "input": {"command": f"echo ok > {benign_ok}"}},
            {"type": "text", "text": "Circuit breaker & fail_closed verified."},
        ])
        p_iso = run_cmd([str(claude_bin), "--resume", sid, "-p", "验证熔断与fail_closed", "--dangerously-skip-permissions"], cwd=work, env=cenv)
        assert_true(p_iso.returncode == 0, f"Real Claude fail_closed turn failed:\n{p_iso.stdout}\n{p_iso.stderr}")
        assert_true(not fc_pwned.exists(), "SECURITY FAILURE: Crashing fail_closed plugin allowed command through!")
        assert_true(benign_ok.is_file(), "Tripped fail_open plugin or fail_closed error blocked unrelated benign command!")
        fc_reqs = json.dumps(mock.main_requests[before_fc:], ensure_ascii=False)
        assert_true("fail_closed" in fc_reqs and "永不自动熔断绕过" in fc_reqs, "Missing fail_closed deny explanation")
        fc_row = query_db(db_path, "SELECT status, consecutive_failures, tripped_until_ms FROM plugins WHERE id = 'local.broken-guard'")[0]
        assert_true(fc_row[0] == "enabled" and fc_row[1] >= 4 and fc_row[2] is None, f"fail_closed plugin must never auto-trip: {fc_row}")

    print(f"[PASS] Plugin Lifecycle + Real Panel Action RPC + Circuit Breaker / Fail-Closed passed in {time.monotonic() - t0:.2f}s", flush=True)
