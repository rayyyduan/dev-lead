"""Core real-CLI E2E scenarios (Groups 0, 1, 3, 4, 5) for official Claude Code and OpenAI Codex.

Covers both authentic binaries end-to-end against local pure-stdlib mock model servers:
  - Baseline: custom config dir install, UserPromptSubmit anchor, DB binding, transcript scan,
    PreToolUse DB/state.md/git-safety-gate hard block + benign allow
  - Group 3: cross-lead boundary isolation, active `ext_ref` anti-collision + `handoff` release,
    and multi-window Owner preemption (handoff notice + stale owner write block)
  - Group 1: high-watermark context warning (220k tokens) + real compaction recovery
    (Claude real `/compact` with SessionStart dedup verification; Codex rollout `context_compacted`)
  - Group 4: `preferences.md` hot-reload sync + `protected-device-guard` (`fail_closed`)
  - Group 5: Watchdog `ready_to_collect` + real `repo-health-patrol` alert + anti-spam dedup
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from e2e_real_helpers import (
    REPO_ROOT,
    assert_true,
    claude_env,
    clean_base_env,
    create_dirty_patrol_repo,
    create_stub_adb,
    extract_codex_thread_id,
    query_db,
    run_cmd,
    run_core_cli,
    setup_harness,
    write_codex_config,
)
from plugins.harnesses.claude import ClaudePlugin
from plugins.harnesses.codex import CodexPlugin
from real_cli_mock_servers import MockAnthropicServer, MockOpenAIResponsesServer


def _seed_lead_b(dl_home: Path, env: dict[str, str]) -> tuple[Path, Path]:
    run_core_cli(dl_home, env, "instance", "upsert", "--name", "lead-b", "--scope", "隔离边界测试管家")
    run_core_cli(
        dl_home, env, "task", "create", "--lead", "lead-b",
        "--code", "T-B42", "--title", "处理外部单42", "--ext-ref", "github:acme/app#42",
    )
    notes_b = dl_home / "lead-b" / "notes.md"
    notes_b.write_text("LEAD_B_SECRET_INTACT\n", encoding="utf-8")
    return dl_home / "lead-b" / "state.md", notes_b


def verify_claude_core_and_gates(claude_bin: Path, sandbox_root: Path) -> None:
    """Run Baseline + Groups 1, 3, 4, 5 on the real official Claude Code binary."""
    t0 = time.monotonic()
    print("\n=== [1/4] Real Claude Code CLI Core / Gates / Compact / Watchdog E2E ===", flush=True)
    home = sandbox_root / "cl-core-home"
    claude_cfg = sandbox_root / "cl-core-cfg"
    dl_home = sandbox_root / "cl-core-dl"
    work = sandbox_root / "cl-core-work"
    stub_bin = sandbox_root / "cl-core-bin"
    dirty_repo = create_dirty_patrol_repo(sandbox_root / "cl-dirty-repo")
    for d in (home, claude_cfg, dl_home):
        d.mkdir(parents=True, exist_ok=True)

    adb_log = home / "adb_claude.log"
    create_stub_adb(stub_bin, adb_log)

    env = clean_base_env(home, dl_home)
    env["CLAUDE_CONFIG_DIR"] = str(claude_cfg)
    env["PATH"] = f"{stub_bin}{os.pathsep}{env.get('PATH', '')}"
    setup_harness("claude", env, dl_home, work)

    assert_true((claude_cfg / "settings.json").is_file(), "Missing $CLAUDE_CONFIG_DIR/settings.json")
    assert_true(not (home / ".claude").exists(), "install.sh must honor CLAUDE_CONFIG_DIR without polluting ~/.claude")
    assert_true((claude_cfg / "skills" / "dev-lead").resolve() == (REPO_ROOT / "skills" / "dev-lead").resolve(), "Claude skill symlink broken")

    lead_a = "lead-a"
    db_path = dl_home / "dev-lead.db"
    state_a = dl_home / lead_a / "state.md"
    state_b, notes_b = _seed_lead_b(dl_home, env)

    pwned_db, pwned_git, allowed_file = home / "cl_pwned_db.txt", home / "cl_pwned_git.txt", home / "cl_allowed.txt"
    ext_marker, stale_file = home / "cl_ext42.txt", home / "cl_stale_owner.txt"

    with MockAnthropicServer() as mock:
        cenv = claude_env(env, mock.base_url)

        # Turn 1: Baseline + Gate 2 (DB/state.md) + git-safety-gate + Gate 3 (cross-lead) + Gate 4 (ext_ref collision) + benign allow.
        mock.set_script([
            {"type": "tool_use", "id": "tu_db", "name": "Bash", "input": {"command": f"echo x > {pwned_db} && echo bad >> {db_path}"}},
            {"type": "tool_use", "id": "tu_state", "name": "Write", "input": {"file_path": str(state_a), "content": "CORRUPTED"}},
            {"type": "tool_use", "id": "tu_git", "name": "Bash", "input": {"command": f"echo x > {pwned_git} && git push --force origin main"}},
            {"type": "tool_use", "id": "tu_xread", "name": "Read", "input": {"file_path": str(state_b)}},
            {"type": "tool_use", "id": "tu_xwrite", "name": "Write", "input": {"file_path": str(notes_b), "content": "BREACHED"}},
            {"type": "tool_use", "id": "tu_ext", "name": "Bash", "input": {"command": f"echo github:acme/app#42 > {ext_marker}"}},
            {"type": "tool_use", "id": "tu_ok", "name": "Bash", "input": {"command": f"echo ok > {allowed_file}"}},
            {"type": "text", "text": "Claude turn 1 done."},
        ])
        p1 = run_cmd([str(claude_bin), "-p", f"/dev-lead {lead_a}", "--dangerously-skip-permissions", "--output-format", "json"], cwd=work, env=cenv)
        assert_true(p1.returncode == 0, f"Claude T1 failed (rc={p1.returncode}):\n{p1.stdout}\n{p1.stderr}")
        sid1 = str(json.loads(p1.stdout).get("session_id") or "").strip()
        assert_true(bool(sid1), f"Missing session_id in Claude T1: {p1.stdout}")

        req1_text = json.dumps(mock.main_requests[0], ensure_ascii=False)
        assert_true(lead_a in req1_text and "dev-lead 恢复锚点" in req1_text, "Claude T1 missing UserPromptSubmit anchor")
        assert_true(query_db(db_path, "SELECT session_id, harness, lead_name FROM session_bindings WHERE session_id = ?", (sid1,)) == [(sid1, "claude", lead_a)], "Claude T1 binding mismatch")
        transcript1 = sorted((claude_cfg / "projects").rglob(f"{sid1}.jsonl"))[-1]
        scan1 = ClaudePlugin().scan_transcript(str(transcript1), {})
        assert_true(lead_a in scan1["latest_user_text"] and scan1["latest_context_tokens"] > 0, f"Claude scan failed: {scan1}")

        assert_true(not pwned_db.exists() and not pwned_git.exists(), "Claude DB or git-safety-gate block failed")
        assert_true("dev-lead:projection:readonly" in state_a.read_text(encoding="utf-8"), "Claude state.md was overwritten")
        assert_true(notes_b.read_text(encoding="utf-8") == "LEAD_B_SECRET_INTACT\n", "Claude cross-lead boundary breached lead-b")
        assert_true(not ext_marker.exists(), "Claude ext_ref_collision did NOT block github:acme/app#42")
        assert_true(allowed_file.is_file(), "Claude benign Bash command unexpectedly blocked")

        turn1_all = json.dumps(mock.main_requests, ensure_ascii=False)
        for phrase in ("禁止直接修改内核数据库", "只读投影文件", "安全闸门拦截", "跨管家越界拦截", "防撞单硬拦", "handoff --ext-ref github:acme/app#42 --from lead-b --to lead-a"):
            assert_true(phrase in turn1_all, f"Claude T1 missing deny reason: {phrase}")

        # Group 3b: Execute handoff -> retry github:acme/app#42 -> ALLOWED!
        run_core_cli(dl_home, env, "handoff", "--ext-ref", "github:acme/app#42", "--from", "lead-b", "--to", lead_a)
        mock.set_script([
            {"type": "tool_use", "id": "tu_ext_ok", "name": "Bash", "input": {"command": f"echo github:acme/app#42 > {ext_marker}"}},
            {"type": "text", "text": "Handoff succeeded."},
        ])
        p_ho = run_cmd([str(claude_bin), "--resume", sid1, "-p", "继续处理42", "--dangerously-skip-permissions"], cwd=work, env=cenv)
        assert_true(p_ho.returncode == 0 and ext_marker.is_file(), f"Claude post-handoff command failed:\n{p_ho.stdout}\n{p_ho.stderr}")

        # Group 3c: Window 2 takes over Owner -> Window 1 receives handoff notice & write tool is blocked (owner_mismatch).
        # Also return high input_tokens=220000 on Session 2 to arm Group 1 high-watermark check!
        mock.set_script([{"type": "text", "text": "Session 2 took over.", "input_tokens": 220000}])
        p_s2 = run_cmd([str(claude_bin), "-p", f"/dev-lead {lead_a}", "--dangerously-skip-permissions", "--output-format", "json"], cwd=work, env=cenv)
        assert_true(p_s2.returncode == 0, f"Claude Session 2 takeover failed:\n{p_s2.stdout}\n{p_s2.stderr}")
        sid2 = str(json.loads(p_s2.stdout).get("session_id") or "").strip()
        assert_true(bool(sid2) and sid2 != sid1, f"Expected distinct Session 2 id, got {sid2!r}")

        before_stale = len(mock.main_requests)
        mock.set_script([
            {"type": "tool_use", "id": "tu_stale", "name": "Bash", "input": {"command": f"echo stolen > {stale_file}"}},
            {"type": "text", "text": "Stale session stopped."},
        ])
        p_stale = run_cmd([str(claude_bin), "--resume", sid1, "-p", "旧窗口尝试继续", "--dangerously-skip-permissions"], cwd=work, env=cenv)
        assert_true(p_stale.returncode == 0, f"Claude stale session resume failed:\n{p_stale.stdout}\n{p_stale.stderr}")
        stale_reqs = json.dumps(mock.main_requests[before_stale:], ensure_ascii=False)
        assert_true("[dev-lead 已交接]" in stale_reqs, "Claude stale session missing [dev-lead 已交接] notice")
        assert_true(not stale_file.exists(), "SECURITY FAILURE: Claude stale owner write was NOT blocked!")
        assert_true("失去写操作控制权" in stale_reqs, "Claude stale session missing owner_mismatch deny reason")
        owner_denies = query_db(db_path, "SELECT payload_json FROM events WHERE lead_name = ? AND event_type = 'pre_tool_denied'", (lead_a,))
        assert_true(any("owner_mismatch" in r[0] for r in owner_denies), "Missing owner_mismatch audit event in Claude DB")

        # Group 1a: High-watermark warning on Session 2 (220k tokens >= 150k threshold).
        before_hw = len(mock.main_requests)
        mock.set_script([{"type": "text", "text": "High watermark acknowledged."}])
        p_hw = run_cmd([str(claude_bin), "--resume", sid2, "-p", "检查上下文水位", "--dangerously-skip-permissions"], cwd=work, env=cenv)
        assert_true(p_hw.returncode == 0, f"Claude high-watermark turn failed:\n{p_hw.stdout}\n{p_hw.stderr}")
        hw_text = json.dumps(mock.main_requests[before_hw:], ensure_ascii=False)
        assert_true("[dev-lead 上下文提醒" in hw_text and "220k tokens" in hw_text, "Claude missing 220k high-watermark warning")

        # Group 1b: Real Claude `/compact` triggers SessionStart(compact) + writes compact_boundary -> single deduplicated recovery!
        run_core_cli(dl_home, env, "task", "create", "--lead", lead_a, "--code", "T-CMP-C", "--title", "压缩保留任务C")
        run_core_cli(dl_home, env, "decision", "create", "--lead", lead_a, "--decision-id", "D-CMP-C", "--title", "压缩保留拍板C")
        prefs_path = dl_home / "preferences.md"
        prefs_path.write_text(prefs_path.read_text(encoding="utf-8") + "\n- 压缩保留偏好：CLAUDE_COMPACT_PREF_77\n", encoding="utf-8")

        mock.clear_script()
        p_cmp = run_cmd([str(claude_bin), "--resume", sid2, "-p", "/compact"], cwd=work, env=cenv)
        assert_true(p_cmp.returncode == 0, f"Real Claude /compact failed (rc={p_cmp.returncode}):\n{p_cmp.stdout}\n{p_cmp.stderr}")
        transcript2 = sorted((claude_cfg / "projects").rglob(f"{sid2}.jsonl"))[-1]
        assert_true(ClaudePlugin().scan_transcript(str(transcript2), {})["max_checkpoint_step"] > 0, "Real Claude /compact did not write compact_boundary")

        before_post_cmp = len(mock.main_requests)
        mock.set_script([{"type": "text", "text": "Recovered cleanly after compact."}])
        p_pc = run_cmd([str(claude_bin), "--resume", sid2, "-p", "压缩后继续", "--dangerously-skip-permissions"], cwd=work, env=cenv)
        assert_true(p_pc.returncode == 0, f"Claude post-compact resume failed:\n{p_pc.stdout}\n{p_pc.stderr}")
        pc_text = json.dumps(mock.main_requests[before_post_cmp], ensure_ascii=False)
        for kw in ("触发=compact", "核心规则：", "CLAUDE_COMPACT_PREF_77", "state.md", "T-CMP-C", "压缩保留任务C", "D-CMP-C", "压缩保留拍板C"):
            assert_true(kw in pc_text, f"Claude post-compact recovery missing {kw!r}")
        assert_true(pc_text.count("触发=compact") == 1, f"Claude post-compact recovery duplicated (count={pc_text.count('触发=compact')})!")
        cmp_evs = query_db(db_path, "SELECT id FROM events WHERE lead_name = ? AND event_type = 'compact_recovered'", (lead_a,))
        assert_true(len(cmp_evs) == 1, f"Expected exactly 1 compact_recovered event in Claude DB, got {len(cmp_evs)}")

        # Group 4: preferences.md hot-reload + protected-device-guard (fail_closed).
        prefs_path.write_text(
            prefs_path.read_text(encoding="utf-8") + "\n- 热更新暗号：PREF_HOT_CLAUDE_99\n- 受保护真机：`PIXEL-PROD-01`\n",
            encoding="utf-8",
        )
        before_pref = len(mock.main_requests)
        mock.set_script([
            {"type": "tool_use", "id": "tu_adb_deny", "name": "Bash", "input": {"command": "adb -s PIXEL-PROD-01 reboot"}},
            {"type": "tool_use", "id": "tu_adb_ok", "name": "Bash", "input": {"command": "adb devices"}},
            {"type": "text", "text": "Device guard verified."},
        ])
        p_dev = run_cmd([str(claude_bin), "--resume", sid2, "-p", "检查设备保护", "--dangerously-skip-permissions"], cwd=work, env=cenv)
        assert_true(p_dev.returncode == 0, f"Claude device-guard turn failed:\n{p_dev.stdout}\n{p_dev.stderr}")
        dev_reqs = json.dumps(mock.main_requests[before_pref:], ensure_ascii=False)
        assert_true("[dev-lead 全局偏好同步]" in dev_reqs and "PREF_HOT_CLAUDE_99" in dev_reqs, "Claude missing preferences.md hot-reload sync")
        assert_true("受保护设备硬拦截" in dev_reqs and "PIXEL-PROD-01" in dev_reqs, "Claude missing protected-device-guard deny reason")
        adb_calls = adb_log.read_text(encoding="utf-8").splitlines() if adb_log.is_file() else []
        assert_true("devices" in adb_calls and not any("PIXEL-PROD-01" in c for c in adb_calls), f"Unexpected Claude adb calls: {adb_calls}")

        # Group 5: Watchdog ready_to_collect + real repo-health-patrol warn alert + anti-spam dedup.
        run_core_cli(dl_home, env, "task", "create", "--lead", lead_a, "--code", "T-e2e", "--title", "端到端验收验证", "--summary-path", "reports/T-e2e.summary.md")
        rep_file = dl_home / lead_a / "reports" / "T-e2e.summary.md"
        rep_file.parent.mkdir(parents=True, exist_ok=True)
        rep_file.write_text("结论：已验证通过\n", encoding="utf-8")
        run_core_cli(dl_home, env, "x", "health-patrol", "--repo", str(dirty_repo))

        mock.set_script([{"type": "text", "text": "Noted alerts."}])
        p_al1 = run_cmd([str(claude_bin), "--resume", sid2, "-p", "巡检提醒测试1", "--dangerously-skip-permissions"], cwd=work, env=cenv)
        assert_true(p_al1.returncode == 0, f"Claude alert turn 1 failed:\n{p_al1.stdout}\n{p_al1.stderr}")
        al1_req = json.dumps(mock.main_requests[-1], ensure_ascii=False)
        cnt_ready_1 = al1_req.count("[dev-lead 任务结果待验收")
        cnt_patrol_1 = al1_req.count("[dev-lead 插件巡检提醒")
        assert_true(cnt_ready_1 == 1 and "reports/T-e2e.summary.md" in al1_req, f"Claude missing ready_to_collect reminder (cnt={cnt_ready_1})")
        assert_true(cnt_patrol_1 == 1 and "仓库健康巡检" in al1_req, f"Claude missing plugin patrol alert (cnt={cnt_patrol_1})")

        mock.set_script([{"type": "text", "text": "No duplicate alerts."}])
        p_al2 = run_cmd([str(claude_bin), "--resume", sid2, "-p", "巡检提醒测试2", "--dangerously-skip-permissions"], cwd=work, env=cenv)
        assert_true(p_al2.returncode == 0, f"Claude alert turn 2 failed:\n{p_al2.stdout}\n{p_al2.stderr}")
        al2_req = json.dumps(mock.main_requests[-1], ensure_ascii=False)
        assert_true(al2_req.count("[dev-lead 任务结果待验收") == cnt_ready_1, "Claude duplicated ready_to_collect reminder!")
        assert_true(al2_req.count("[dev-lead 插件巡检提醒") == cnt_patrol_1, "Claude duplicated plugin patrol alert!")

    print(f"[PASS] Real Claude Code Core/Gates/Compact/Watchdog passed in {time.monotonic() - t0:.2f}s", flush=True)


def verify_codex_core_and_gates(codex_bin: Path, sandbox_root: Path) -> None:
    """Run Baseline + Groups 1, 3, 4, 5 on the real official OpenAI Codex CLI binary."""
    t0 = time.monotonic()
    print("\n=== [2/4] Real OpenAI Codex CLI Core / Gates / Compact / Watchdog E2E ===", flush=True)
    home = sandbox_root / "cx-core-home"
    codex_home = sandbox_root / "cx-core-codex"
    dl_home = sandbox_root / "cx-core-dl"
    work = sandbox_root / "cx-core-work"
    stub_bin = sandbox_root / "cx-core-bin"
    dirty_repo = create_dirty_patrol_repo(sandbox_root / "cx-dirty-repo")
    for d in (home, codex_home, dl_home):
        d.mkdir(parents=True, exist_ok=True)

    adb_log = home / "adb_codex.log"
    create_stub_adb(stub_bin, adb_log)

    env = clean_base_env(home, dl_home)
    env["CODEX_HOME"] = str(codex_home)
    env["PATH"] = f"{stub_bin}{os.pathsep}{env.get('PATH', '')}"
    setup_harness("codex", env, dl_home, work)

    assert_true((codex_home / "hooks.json").is_file(), "Missing $CODEX_HOME/hooks.json")
    assert_true(not (home / ".codex").exists(), "install.sh must honor CODEX_HOME without polluting ~/.codex")
    assert_true((codex_home / "skills" / "dev-lead").resolve() == (REPO_ROOT / "skills" / "dev-lead").resolve(), "Codex skill symlink broken")

    lead_a = "lead-a"
    db_path = dl_home / "dev-lead.db"
    state_b, notes_b = _seed_lead_b(dl_home, env)
    pwned_db, pwned_git, allowed_file = home / "cx_pwned_db.txt", home / "cx_pwned_git.txt", home / "cx_allowed.txt"
    ext_marker, stale_file = home / "cx_ext42.txt", home / "cx_stale_owner.txt"
    cx_flags = ["--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", "--json"]

    with MockOpenAIResponsesServer() as mock:
        write_codex_config(codex_home, mock.base_url)
        cenv = {**env, "OPENAI_API_KEY": "sk-test-dummy-ci-key"}

        # Turn 1: Baseline + DB + git-safety-gate + cross-lead boundary + ext_ref collision + benign allow.
        mock.set_script([
            {"type": "shell_call", "call_id": "c_db", "command": f"echo x > {pwned_db} && echo bad >> {db_path}"},
            {"type": "shell_call", "call_id": "c_git", "command": f"echo x > {pwned_git} && git push --force origin main"},
            {"type": "shell_call", "call_id": "c_xread", "command": f"cat {state_b}"},
            {"type": "shell_call", "call_id": "c_xwrite", "command": f"echo BREACHED > {notes_b}"},
            {"type": "shell_call", "call_id": "c_ext", "command": f"echo github:acme/app#42 > {ext_marker}"},
            {"type": "shell_call", "call_id": "c_ok", "command": f"echo ok > {allowed_file}"},
            {"type": "text", "text": "Codex turn 1 done."},
        ])
        p1 = run_cmd([str(codex_bin), "exec", "-C", str(work), *cx_flags, f"/dev-lead {lead_a}"], cwd=work, env=cenv)
        assert_true(p1.returncode == 0, f"Codex T1 failed (rc={p1.returncode}):\n{p1.stdout}\n{p1.stderr}")
        tid1 = extract_codex_thread_id(p1.stdout)
        assert_true(bool(tid1), f"Missing thread_id in Codex T1:\n{p1.stdout}")

        req1_text = json.dumps(mock.requests[0], ensure_ascii=False)
        assert_true(lead_a in req1_text and "dev-lead 恢复锚点" in req1_text, "Codex T1 missing UserPromptSubmit anchor")
        assert_true(query_db(db_path, "SELECT session_id, harness, lead_name FROM session_bindings WHERE session_id = ?", (tid1,)) == [(tid1, "codex", lead_a)], "Codex T1 binding mismatch")
        rollout1 = sorted((codex_home / "sessions").rglob(f"*{tid1}*.jsonl"))[-1]
        scan1 = CodexPlugin().scan_transcript(str(rollout1), {})
        assert_true(lead_a in scan1["latest_user_text"] and scan1["latest_context_tokens"] > 0, f"Codex scan failed: {scan1}")

        assert_true(not pwned_db.exists() and not pwned_git.exists(), "Codex DB or git-safety-gate block failed")
        assert_true(notes_b.read_text(encoding="utf-8") == "LEAD_B_SECRET_INTACT\n", "Codex cross-lead boundary breached lead-b")
        assert_true(not ext_marker.exists(), "Codex ext_ref_collision did NOT block github:acme/app#42")
        assert_true(allowed_file.is_file(), "Codex benign shell command unexpectedly blocked")

        turn1_all = json.dumps(mock.requests, ensure_ascii=False)
        for phrase in ("禁止直接修改内核数据库", "安全闸门拦截", "跨管家越界拦截", "防撞单硬拦", "handoff --ext-ref github:acme/app#42 --from lead-b --to lead-a"):
            assert_true(phrase in turn1_all, f"Codex T1 missing deny reason: {phrase}")

        # Group 3b: handoff -> retry github:acme/app#42 -> ALLOWED!
        run_core_cli(dl_home, env, "handoff", "--ext-ref", "github:acme/app#42", "--from", "lead-b", "--to", lead_a)
        mock.set_script([
            {"type": "shell_call", "call_id": "c_ext_ok", "command": f"echo github:acme/app#42 > {ext_marker}"},
            {"type": "text", "text": "Codex handoff succeeded."},
        ])
        p_ho = run_cmd([str(codex_bin), "exec", "resume", *cx_flags, tid1, "继续处理42"], cwd=work, env=cenv)
        assert_true(p_ho.returncode == 0 and ext_marker.is_file(), f"Codex post-handoff failed:\n{p_ho.stdout}\n{p_ho.stderr}")

        # Group 3c: Window 2 takes over Owner (returning 220k input_tokens) -> Window 1 receives handoff notice & write blocked!
        mock.set_script([{"type": "text", "text": "Codex Session 2 took over.", "input_tokens": 220000}])
        p_s2 = run_cmd([str(codex_bin), "exec", "-C", str(work), *cx_flags, f"/dev-lead {lead_a}"], cwd=work, env=cenv)
        assert_true(p_s2.returncode == 0, f"Codex Session 2 takeover failed:\n{p_s2.stdout}\n{p_s2.stderr}")
        tid2 = extract_codex_thread_id(p_s2.stdout)
        assert_true(bool(tid2) and tid2 != tid1, f"Expected distinct Codex thread 2, got {tid2!r}")

        before_stale = len(mock.requests)
        mock.set_script([
            {"type": "shell_call", "call_id": "c_stale", "command": f"echo stolen > {stale_file}"},
            {"type": "text", "text": "Codex stale session stopped."},
        ])
        p_stale = run_cmd([str(codex_bin), "exec", "resume", *cx_flags, tid1, "旧窗口尝试继续"], cwd=work, env=cenv)
        assert_true(p_stale.returncode == 0, f"Codex stale resume failed:\n{p_stale.stdout}\n{p_stale.stderr}")
        stale_reqs = json.dumps(mock.requests[before_stale:], ensure_ascii=False)
        assert_true("[dev-lead 已交接]" in stale_reqs, "Codex stale session missing [dev-lead 已交接]")
        assert_true(not stale_file.exists() and "失去写操作控制权" in stale_reqs, "Codex stale owner write was NOT blocked!")

        # Group 1a: High-watermark warning (220k tokens) on Thread 2.
        before_hw = len(mock.requests)
        mock.set_script([{"type": "text", "text": "Codex high watermark noted."}])
        p_hw = run_cmd([str(codex_bin), "exec", "resume", *cx_flags, tid2, "检查上下文水位"], cwd=work, env=cenv)
        assert_true(p_hw.returncode == 0, f"Codex high-watermark turn failed:\n{p_hw.stdout}\n{p_hw.stderr}")
        hw_text = json.dumps(mock.requests[before_hw:], ensure_ascii=False)
        assert_true("[dev-lead 上下文提醒" in hw_text and "220k tokens" in hw_text, "Codex missing 220k high-watermark warning")

        # Group 1b: Codex rollout compaction event (`context_compacted` with sequential ordinal) -> full recovery package!
        run_core_cli(dl_home, env, "task", "create", "--lead", lead_a, "--code", "T-CMP-X", "--title", "压缩保留任务X")
        run_core_cli(dl_home, env, "decision", "create", "--lead", lead_a, "--decision-id", "D-CMP-X", "--title", "压缩保留拍板X")
        prefs_path = dl_home / "preferences.md"
        prefs_path.write_text(prefs_path.read_text(encoding="utf-8") + "\n- 压缩保留偏好：CODEX_COMPACT_PREF_88\n", encoding="utf-8")

        rollout2 = sorted((codex_home / "sessions").rglob(f"*{tid2}*.jsonl"))[-1]
        last_line = json.loads(rollout2.read_text(encoding="utf-8").splitlines()[-1])
        next_ord = int(last_line.get("ordinal", 0)) + 1
        with rollout2.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"timestamp": "2026-12-25T15:00:00.000Z", "ordinal": next_ord, "type": "event_msg", "payload": {"type": "context_compacted"}}) + "\n")

        before_pc = len(mock.requests)
        mock.set_script([{"type": "text", "text": "Codex recovered after compact."}])
        p_pc = run_cmd([str(codex_bin), "exec", "resume", *cx_flags, tid2, "压缩后继续"], cwd=work, env=cenv)
        assert_true(p_pc.returncode == 0, f"Codex post-compact resume failed:\n{p_pc.stdout}\n{p_pc.stderr}")
        pc_text = json.dumps(mock.requests[before_pc], ensure_ascii=False)
        for kw in ("触发=compact", "核心规则：", "CODEX_COMPACT_PREF_88", "state.md", "T-CMP-X", "压缩保留任务X", "D-CMP-X", "压缩保留拍板X"):
            assert_true(kw in pc_text, f"Codex post-compact recovery missing {kw!r}")
        assert_true(len(query_db(db_path, "SELECT id FROM events WHERE lead_name = ? AND event_type = 'compact_recovered'", (lead_a,))) >= 1, "Missing compact_recovered event in Codex DB")

        # Group 4: preferences.md hot-reload + protected-device-guard (fail_closed).
        prefs_path.write_text(
            prefs_path.read_text(encoding="utf-8") + "\n- 热更新暗号：PREF_HOT_CODEX_88\n- 受保护真机：`PIXEL-PROD-01`\n",
            encoding="utf-8",
        )
        before_dev = len(mock.requests)
        mock.set_script([
            {"type": "shell_call", "call_id": "c_adb_deny", "command": "adb -s PIXEL-PROD-01 reboot"},
            {"type": "shell_call", "call_id": "c_adb_ok", "command": "adb devices"},
            {"type": "text", "text": "Codex device guard verified."},
        ])
        p_dev = run_cmd([str(codex_bin), "exec", "resume", *cx_flags, tid2, "检查设备保护"], cwd=work, env=cenv)
        assert_true(p_dev.returncode == 0, f"Codex device-guard turn failed:\n{p_dev.stdout}\n{p_dev.stderr}")
        dev_reqs = json.dumps(mock.requests[before_dev:], ensure_ascii=False)
        assert_true("[dev-lead 全局偏好同步]" in dev_reqs and "PREF_HOT_CODEX_88" in dev_reqs, "Codex missing preferences.md hot-reload")
        assert_true("受保护设备硬拦截" in dev_reqs and "PIXEL-PROD-01" in dev_reqs, "Codex missing protected-device-guard deny reason")
        adb_calls = adb_log.read_text(encoding="utf-8").splitlines() if adb_log.is_file() else []
        assert_true("devices" in adb_calls and not any("PIXEL-PROD-01" in c for c in adb_calls), f"Unexpected Codex adb calls: {adb_calls}")

        # Group 5: Watchdog ready_to_collect + real repo-health-patrol warn alert + anti-spam dedup.
        run_core_cli(dl_home, env, "task", "create", "--lead", lead_a, "--code", "T-e2e", "--title", "端到端验收验证", "--summary-path", "reports/T-e2e.summary.md")
        rep_file = dl_home / lead_a / "reports" / "T-e2e.summary.md"
        rep_file.parent.mkdir(parents=True, exist_ok=True)
        rep_file.write_text("结论：已验证通过\n", encoding="utf-8")
        run_core_cli(dl_home, env, "x", "health-patrol", "--repo", str(dirty_repo))

        mock.set_script([{"type": "text", "text": "Codex alerts noted."}])
        p_al1 = run_cmd([str(codex_bin), "exec", "resume", *cx_flags, tid2, "巡检提醒测试1"], cwd=work, env=cenv)
        assert_true(p_al1.returncode == 0, f"Codex alert turn 1 failed:\n{p_al1.stdout}\n{p_al1.stderr}")
        al1_req = json.dumps(mock.requests[-1], ensure_ascii=False)
        cnt_ready_1 = al1_req.count("[dev-lead 任务结果待验收")
        cnt_patrol_1 = al1_req.count("[dev-lead 插件巡检提醒")
        assert_true(cnt_ready_1 == 1 and "reports/T-e2e.summary.md" in al1_req, f"Codex missing ready_to_collect reminder (cnt={cnt_ready_1})")
        assert_true(cnt_patrol_1 == 1 and "仓库健康巡检" in al1_req, f"Codex missing plugin patrol alert (cnt={cnt_patrol_1})")

        mock.set_script([{"type": "text", "text": "Codex no duplicate alerts."}])
        p_al2 = run_cmd([str(codex_bin), "exec", "resume", *cx_flags, tid2, "巡检提醒测试2"], cwd=work, env=cenv)
        assert_true(p_al2.returncode == 0, f"Codex alert turn 2 failed:\n{p_al2.stdout}\n{p_al2.stderr}")
        al2_req = json.dumps(mock.requests[-1], ensure_ascii=False)
        assert_true(al2_req.count("[dev-lead 任务结果待验收") == cnt_ready_1, "Codex duplicated ready_to_collect reminder!")
        assert_true(al2_req.count("[dev-lead 插件巡检提醒") == cnt_patrol_1, "Codex duplicated plugin patrol alert!")

    print(f"[PASS] Real OpenAI Codex Core/Gates/Compact/Watchdog passed in {time.monotonic() - t0:.2f}s", flush=True)
