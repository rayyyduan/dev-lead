"""Real Node Panel auto-wakeup, Cross-Machine Cloud Sync relay, and Uninstall E2E (Groups 2, 6, 7B).

Verifies:
  - Group 2: Authentic `node plugins/dev-lead-panel/sidecars/panel/server.mjs` HTTP `POST /api/decide`
    -> `transport.mjs` detached async wakeup of real `claude` and real `codex`
    -> Mock model server receives decision token, SQLite `inbox` consumed, `GET /api/decisions` cleared
  - Group 6: Machine A (real Claude) -> Mock WebDAV cloud sync -> Machine B (real Codex) takeover
    with full task/decision/preference relay and zero cross-machine local session/path leakage
  - Group 7B: `./uninstall.sh` removes all `dev-lead` hooks & symlinks while preserving user hooks & state
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from e2e_real_helpers import (
    REPO_ROOT,
    MockWebDAVServer,
    RealPanelServer,
    assert_true,
    claude_env,
    clean_base_env,
    extract_codex_thread_id,
    poll_until,
    query_db,
    run_cmd,
    run_core_cli,
    setup_harness,
    write_codex_config,
)
from real_cli_mock_servers import MockAnthropicServer, MockOpenAIResponsesServer


def verify_panel_auto_wakeup(claude_bin: Path, codex_bin: Path, sandbox_root: Path) -> None:
    """Group 2: Real Node panel `POST /api/decide` -> `transport.mjs` auto-wakeup real Claude & Codex."""
    t0 = time.monotonic()
    print("\n=== [3a/4] Real Node Panel -> transport.mjs Auto-Wakeup (Claude + Codex) E2E ===", flush=True)
    home = sandbox_root / "panel-home"
    claude_cfg = sandbox_root / "panel-claude-cfg"
    codex_home = sandbox_root / "panel-codex-home"
    dl_home = sandbox_root / "panel-dl"
    work_c = sandbox_root / "panel-work-claude"
    work_x = sandbox_root / "panel-work-codex"
    for d in (home, claude_cfg, codex_home, dl_home):
        d.mkdir(parents=True, exist_ok=True)

    env = clean_base_env(home, dl_home)
    env["CLAUDE_CONFIG_DIR"] = str(claude_cfg)
    env["CODEX_HOME"] = str(codex_home)
    setup_harness("claude,codex", env, dl_home, work_c)
    work_x.mkdir(parents=True, exist_ok=True)
    run_cmd(["git", "init", "-q"], cwd=work_x, env=env, timeout=20)

    db_path = dl_home / "dev-lead.db"
    lead_c, lead_x = "panel-claude", "panel-codex"

    with MockAnthropicServer() as mock_c, MockOpenAIResponsesServer() as mock_x:
        write_codex_config(codex_home, mock_x.base_url)
        cenv = claude_env(env, mock_c.base_url)
        xenv = {**env, "OPENAI_API_KEY": "sk-test-dummy-ci-key", "OPENAI_BASE_URL": mock_x.base_url}

        # Seed real Claude session & pending decision.
        mock_c.set_script([{"type": "text", "text": "Claude panel lead ready."}])
        p_c = run_cmd([str(claude_bin), "-p", f"/dev-lead {lead_c}", "--dangerously-skip-permissions", "--output-format", "json"], cwd=work_c, env=cenv)
        assert_true(p_c.returncode == 0, f"Panel Claude seed failed:\n{p_c.stdout}\n{p_c.stderr}")
        sid_c = str(json.loads(p_c.stdout).get("session_id") or "").strip()
        assert_true(bool(sid_c), "Missing Claude session_id for panel test")
        run_core_cli(dl_home, env, "decision", "create", "--lead", lead_c, "--decision-id", "D-CL-1", "--title", "Claude 面板自动唤醒验证")

        # Seed real Codex session & pending decision.
        mock_x.set_script([{"type": "text", "text": "Codex panel lead ready."}])
        p_x = run_cmd(
            [str(codex_bin), "exec", "-C", str(work_x), "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", "--json", f"/dev-lead {lead_x}"],
            cwd=work_x, env=xenv,
        )
        assert_true(p_x.returncode == 0, f"Panel Codex seed failed:\n{p_x.stdout}\n{p_x.stderr}")
        tid_x = extract_codex_thread_id(p_x.stdout)
        assert_true(bool(tid_x), "Missing Codex thread_id for panel test")
        run_core_cli(dl_home, env, "decision", "create", "--lead", lead_x, "--decision-id", "D-CX-1", "--title", "Codex 面板自动唤醒验证")

        panel_env = {
            **cenv,
            "OPENAI_API_KEY": "sk-test-dummy-ci-key",
            "OPENAI_BASE_URL": mock_x.base_url,
            "DEV_LEAD_CLAUDE_CLI_DISPATCH": "1",
            "DEV_LEAD_CLAUDE_BIN": str(claude_bin),
            "DEV_LEAD_CODEX_CLI_DISPATCH": "1",
            "DEV_LEAD_CODEX_BIN": str(codex_bin),
        }

        with RealPanelServer(dl_home, panel_env, ui_token="e2e-real-panel-secret") as panel:
            # Unauthorized access must be rejected.
            unauth_code, _ = panel.get("/api/decisions?scope=all", with_auth=False)
            assert_true(unauth_code in (401, 403), f"Expected 401/403 without token, got {unauth_code}")

            st0, dec0 = panel.get("/api/decisions?scope=all")
            assert_true(st0 == 200 and dec0.get("ok"), f"GET /api/decisions failed: {st0} {dec0}")
            pending_keys_0 = {d["key"] for d in dec0.get("decisions") or []}
            assert_true({f"{lead_c}::D-CL-1", f"{lead_x}::D-CX-1"}.issubset(pending_keys_0), f"Missing seeded decisions: {pending_keys_0}")

            # 1) POST /api/decide -> transport.mjs asynchronously spawns real `claude`.
            tok_c = "PANEL_AUTO_WAKE_CLAUDE_777"
            before_c = len(mock_c.main_requests)
            mock_c.set_script([{"type": "text", "text": "Claude received panel decision."}])
            sc, rc = panel.post("/api/decide", {
                "leadName": lead_c, "decisionId": "D-CL-1", "title": "Claude 面板自动唤醒验证",
                "selectedOption": "方案A", "note": tok_c,
            })
            assert_true(sc == 200 and rc.get("ok") and rc.get("harness") == "claude", f"POST /api/decide (claude) failed: {sc} {rc}")
            assert_true(rc.get("delivery") == "inbox_queued" and rc.get("result", {}).get("wakeupSpawned") is True, f"Claude wakeup not spawned: {rc}")
            inbox_c = str(rc["result"]["inboxId"])

            assert_true(mock_c.wait_for_requests(before_c + 1, timeout=30.0), "Real Claude did not wake up from transport.mjs within 30s!")
            assert_true(tok_c in json.dumps(mock_c.main_requests[-1], ensure_ascii=False), f"Woken Claude request missing token {tok_c}")
            assert_true(
                poll_until(lambda: bool(query_db(db_path, "SELECT consumed_at_ms FROM inbox WHERE id = ? AND consumed_at_ms IS NOT NULL", (inbox_c,))), timeout=10.0),
                "Claude inbox row not marked consumed after panel wakeup",
            )
            assert_true(len(query_db(db_path, "SELECT id FROM events WHERE lead_name = ? AND event_type = 'inbox_delivered'", (lead_c,))) >= 1, "Missing Claude inbox_delivered event")

            # 2) POST /api/decide -> transport.mjs asynchronously spawns real `codex`.
            tok_x = "PANEL_AUTO_WAKE_CODEX_888"
            before_x = len(mock_x.requests)
            mock_x.set_script([{"type": "text", "text": "Codex received panel decision."}])
            sx, rx = panel.post("/api/decide", {
                "leadName": lead_x, "decisionId": "D-CX-1", "title": "Codex 面板自动唤醒验证",
                "selectedOption": "方案B", "note": tok_x,
            })
            assert_true(sx == 200 and rx.get("ok") and rx.get("harness") == "codex", f"POST /api/decide (codex) failed: {sx} {rx}")
            assert_true(rx.get("delivery") == "inbox_queued" and rx.get("result", {}).get("wakeupSpawned") is True, f"Codex wakeup not spawned: {rx}")
            inbox_x = str(rx["result"]["inboxId"])

            assert_true(mock_x.wait_for_requests(before_x + 1, timeout=30.0), "Real Codex did not wake up from transport.mjs within 30s!")
            assert_true(tok_x in json.dumps(mock_x.requests[-1], ensure_ascii=False), f"Woken Codex request missing token {tok_x}")
            assert_true(
                poll_until(lambda: bool(query_db(db_path, "SELECT consumed_at_ms FROM inbox WHERE id = ? AND consumed_at_ms IS NOT NULL", (inbox_x,))), timeout=10.0),
                "Codex inbox row not marked consumed after panel wakeup",
            )
            assert_true(len(query_db(db_path, "SELECT id FROM events WHERE lead_name = ? AND event_type = 'inbox_delivered'", (lead_x,))) >= 1, "Missing Codex inbox_delivered event")

            # 3) Panel GET /api/decisions confirms both pending decisions are cleared from active queue.
            st1, dec1 = panel.get("/api/decisions?scope=all")
            assert_true(st1 == 200 and dec1.get("ok"), f"GET /api/decisions after decide failed: {st1} {dec1}")
            assert_true(len(dec1.get("decisions") or []) == 0, f"Expected cleared pending queue, got: {dec1.get('decisions')}")
            assert_true(int(dec1.get("inFlightCount") or 0) == 2, f"Expected 2 in-flight decisions, got {dec1.get('inFlightCount')}")

    print(f"[PASS] Real Node Panel -> transport.mjs auto-wakeup (Claude + Codex) passed in {time.monotonic() - t0:.2f}s", flush=True)


def verify_cross_machine_cloud_relay(claude_bin: Path, codex_bin: Path, sandbox_root: Path) -> None:
    """Group 6: Machine A (real Claude) -> Mock WebDAV -> Machine B (real Codex) takeover."""
    t0 = time.monotonic()
    print("\n=== [3b/4] Cross-Machine Cloud Sync Relay (Machine A Claude -> WebDAV -> Machine B Codex) E2E ===", flush=True)
    dav_token = "e2e-cloud-relay-bearer-99"
    lead = "relay-lead"

    home_a, cfg_a, dl_a, work_a = (sandbox_root / f"relay-a-{n}" for n in ("home", "cfg", "dl", "work"))
    home_b, cfg_b, dl_b, work_b = (sandbox_root / f"relay-b-{n}" for n in ("home", "cfg", "dl", "work"))
    for d in (home_a, cfg_a, dl_a, home_b, cfg_b, dl_b):
        d.mkdir(parents=True, exist_ok=True)

    env_a = clean_base_env(home_a, dl_a)
    env_a["CLAUDE_CONFIG_DIR"] = str(cfg_a)
    env_a["DEV_LEAD_SYNC_WEBDAV_TOKEN"] = dav_token
    setup_harness("claude", env_a, dl_a, work_a)

    env_b = clean_base_env(home_b, dl_b)
    env_b["CODEX_HOME"] = str(cfg_b)
    env_b["DEV_LEAD_SYNC_WEBDAV_TOKEN"] = dav_token
    setup_harness("codex", env_b, dl_b, work_b)

    with MockWebDAVServer(bearer_token=dav_token) as dav, MockAnthropicServer() as mock_a, MockOpenAIResponsesServer() as mock_b:
        cenv_a = claude_env(env_a, mock_a.base_url)
        mock_a.set_script([{"type": "text", "text": "Machine A Claude created relay-lead."}])
        p_a = run_cmd([str(claude_bin), "-p", f"/dev-lead {lead}", "--dangerously-skip-permissions", "--output-format", "json"], cwd=work_a, env=cenv_a)
        assert_true(p_a.returncode == 0, f"Machine A Claude failed:\n{p_a.stdout}\n{p_a.stderr}")
        sid_a = str(json.loads(p_a.stdout).get("session_id") or "").strip()
        assert_true(bool(sid_a), "Machine A missing Claude session_id")

        run_core_cli(dl_a, env_a, "task", "create", "--lead", lead, "--code", "T-RELAY-1", "--title", "跨机接力任务A")
        run_core_cli(dl_a, env_a, "decision", "create", "--lead", lead, "--decision-id", "D-RELAY-1", "--title", "跨机拍板：是否全量切流？")
        pref_a = dl_a / "preferences.md"
        pref_a.write_text(pref_a.read_text(encoding="utf-8") + "\n- 跨机云同步暗号：CLOUD_RELAY_PREF_TOKEN_99\n", encoding="utf-8")

        run_core_cli(
            dl_a, env_a, "sync", "configure", "--backend", "webdav",
            "--set", f"baseUrl={dav.base_url}", "--set", "allowInsecureHttp=true",
        )
        push_res = run_core_cli(dl_a, env_a, "sync", "now")
        assert_true(push_res.get("ok") and push_res.get("pushed") is True and dav.put_count >= 1, f"Machine A sync now failed: {push_res}")

        # Machine B pulls from same WebDAV backend into fresh $DEV_LEAD_HOME.
        run_core_cli(
            dl_b, env_b, "sync", "configure", "--backend", "webdav",
            "--set", f"baseUrl={dav.base_url}", "--set", "allowInsecureHttp=true",
        )
        pull_res = run_core_cli(dl_b, env_b, "sync", "pull")
        assert_true(pull_res.get("ok") and pull_res.get("applied") is True, f"Machine B sync pull failed: {pull_res}")

        # Verify local-only session/path fields were stripped on Machine B prior to takeover.
        pre_owner_b = query_db(dl_b / "dev-lead.db", "SELECT owner_session, owner_cwd, workspace FROM instances WHERE name = ?", (lead,))
        assert_true(pre_owner_b == [("", "", "")], f"Machine A local fields leaked to Machine B: {pre_owner_b}")

        # Machine B takes over with real Codex and receives full tasks, decisions, and preferences.
        write_codex_config(cfg_b, mock_b.base_url)
        xenv_b = {**env_b, "OPENAI_API_KEY": "sk-test-dummy-ci-key"}
        mock_b.set_script([{"type": "text", "text": "Machine B Codex took over relay-lead."}])
        p_b = run_cmd(
            [str(codex_bin), "exec", "-C", str(work_b), "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", "--json", f"/dev-lead {lead}"],
            cwd=work_b, env=xenv_b,
        )
        assert_true(p_b.returncode == 0, f"Machine B Codex takeover failed:\n{p_b.stdout}\n{p_b.stderr}")
        tid_b = extract_codex_thread_id(p_b.stdout)
        assert_true(bool(tid_b) and tid_b != sid_a, f"Machine B thread_id invalid: {tid_b!r}")

        req_b = json.dumps(mock_b.requests[0], ensure_ascii=False)
        for kw in (lead, "T-RELAY-1", "跨机接力任务A", "D-RELAY-1", "跨机拍板：是否全量切流？", "CLOUD_RELAY_PREF_TOKEN_99"):
            assert_true(kw in req_b, f"Machine B Codex request missing relayed content: {kw!r}")

        owner_a = query_db(dl_a / "dev-lead.db", "SELECT owner_session, owner_harness, owner_cwd FROM instances WHERE name = ?", (lead,))[0]
        owner_b = query_db(dl_b / "dev-lead.db", "SELECT owner_session, owner_harness, owner_cwd FROM instances WHERE name = ?", (lead,))[0]
        assert_true(owner_a[0] == sid_a and owner_a[1] == "claude" and str(work_a.resolve()) in owner_a[2], f"Machine A owner corrupted: {owner_a}")
        assert_true(owner_b[0] == tid_b and owner_b[1] == "codex" and str(work_b.resolve()) in owner_b[2], f"Machine B owner mismatch: {owner_b}")
        assert_true(owner_a[0] != owner_b[0] and owner_a[2] != owner_b[2], "Machine A and Machine B local session/path mixed!")

    print(f"[PASS] Cross-Machine Cloud Sync Relay (Claude -> WebDAV -> Codex) passed in {time.monotonic() - t0:.2f}s", flush=True)


def verify_uninstall_zero_destruction(sandbox_root: Path) -> None:
    """Group 7B: `./uninstall.sh` removes dev-lead cleanly without harming user hooks or state."""
    t0 = time.monotonic()
    print("\n=== [3c/4] Zero-Destruction ./uninstall.sh Verification ===", flush=True)
    home = sandbox_root / "uninst-home"
    claude_cfg = sandbox_root / "uninst-claude-cfg"
    codex_home = sandbox_root / "uninst-codex-home"
    dl_home = sandbox_root / "uninst-dl"
    work = sandbox_root / "uninst-work"
    for d in (home, claude_cfg, codex_home, dl_home):
        d.mkdir(parents=True, exist_ok=True)

    user_claude_settings = {
        "theme": "solarized-dark",
        "hooks": {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo user-claude-ups"}]}],
            "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "echo user-claude-ptu"}]}],
        },
    }
    user_codex_hooks = {
        "customFlag": True,
        "hooks": {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo user-codex-ups"}]}],
            "PreToolUse": [{"matcher": ".*", "hooks": [{"type": "command", "command": "echo user-codex-ptu"}]}],
        },
    }
    (claude_cfg / "settings.json").write_text(json.dumps(user_claude_settings, indent=2) + "\n", encoding="utf-8")
    (codex_home / "hooks.json").write_text(json.dumps(user_codex_hooks, indent=2) + "\n", encoding="utf-8")

    env = clean_base_env(home, dl_home)
    env["CLAUDE_CONFIG_DIR"] = str(claude_cfg)
    env["CODEX_HOME"] = str(codex_home)
    setup_harness("claude,codex", env, dl_home, work)
    run_core_cli(dl_home, env, "instance", "upsert", "--name", "keep-my-data", "--scope", "卸载后必须保留")

    assert_true("dev-lead-hook.py" in (claude_cfg / "settings.json").read_text(encoding="utf-8"), "Claude hook not installed")
    assert_true("dev-lead-hook.py" in (codex_home / "hooks.json").read_text(encoding="utf-8"), "Codex hook not installed")

    uninst = run_cmd(["bash", str(REPO_ROOT / "uninstall.sh")], cwd=REPO_ROOT, env=env, timeout=30)
    assert_true(uninst.returncode == 0, f"uninstall.sh failed:\n{uninst.stdout}\n{uninst.stderr}")

    cl_after = json.loads((claude_cfg / "settings.json").read_text(encoding="utf-8"))
    cx_after = json.loads((codex_home / "hooks.json").read_text(encoding="utf-8"))
    assert_true("dev-lead-hook.py" not in json.dumps(cl_after), f"Claude settings still has dev-lead hook: {cl_after}")
    assert_true("dev-lead-hook.py" not in json.dumps(cx_after), f"Codex hooks.json still has dev-lead hook: {cx_after}")
    assert_true(cl_after.get("theme") == "solarized-dark" and "user-claude-ups" in json.dumps(cl_after) and "user-claude-ptu" in json.dumps(cl_after), f"Claude user hooks damaged: {cl_after}")
    assert_true(cx_after.get("customFlag") is True and "user-codex-ups" in json.dumps(cx_after) and "user-codex-ptu" in json.dumps(cx_after), f"Codex user hooks damaged: {cx_after}")
    assert_true(not (home / ".agents" / "skills" / "dev-lead").exists(), "Global skill symlink not removed")
    assert_true(not (claude_cfg / "skills" / "dev-lead").exists(), "Claude skill symlink not removed")
    assert_true(not (codex_home / "skills" / "dev-lead").exists(), "Codex skill symlink not removed")
    assert_true(query_db(dl_home / "dev-lead.db", "SELECT name FROM instances WHERE name = 'keep-my-data'") == [("keep-my-data",)], "uninstall.sh damaged DEV_LEAD_HOME state!")

    print(f"[PASS] Zero-Destruction ./uninstall.sh passed in {time.monotonic() - t0:.2f}s", flush=True)
