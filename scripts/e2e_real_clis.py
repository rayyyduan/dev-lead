#!/usr/bin/env python3
"""Real-binary end-to-end verification for official Claude Code and OpenAI Codex CLIs.

Runs the authentic `@anthropic-ai/claude-code` and `@openai/codex` executables
against local pure-stdlib mock HTTP/SSE model servers (zero API keys, zero remote
model calls) to verify:
  1. `./install.sh --harness <client>` config installation & custom config dir support
  2. Real `UserPromptSubmit` context injection, SQLite binding & transcript scanning
  3. Real `PreToolUse` hard-gate + plugin-gate blocking (plus benign tool allow)
  4. Real panel `inbox` cross-turn delivery via `--resume` / `exec resume`

Zero external Python dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from plugins.harnesses.claude import ClaudePlugin  # noqa: E402
from plugins.harnesses.codex import CodexPlugin  # noqa: E402
from real_cli_mock_servers import MockAnthropicServer, MockOpenAIResponsesServer  # noqa: E402


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _resolve_binary(explicit: str | None, env_var: str, default_name: str) -> Path:
    raw = (explicit or os.environ.get(env_var, "")).strip()
    if raw:
        candidate = Path(os.path.abspath(os.path.expanduser(raw)))
        _assert(candidate.is_file() and os.access(candidate, os.X_OK), f"Executable not runnable: {candidate}")
        return candidate
    found = shutil.which(default_name)
    _assert(bool(found), f"Required official CLI `{default_name}` not found (pass --{default_name}-bin or set {env_var})")
    return Path(os.path.abspath(str(found)))


def _check_version(bin_path: Path, label: str) -> str:
    proc = subprocess.run([str(bin_path), "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, check=False)
    _assert(proc.returncode == 0, f"{label} --version failed (rc={proc.returncode}): {proc.stdout}\n{proc.stderr}")
    ver = (proc.stdout or proc.stderr).strip().splitlines()[0]
    print(f"[INFO] {label}: {ver} ({bin_path})", flush=True)
    return ver


def _clean_base_env(home_dir: Path, dl_home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["DEV_LEAD_HOME"] = str(dl_home)
    for k in (
        "ANTIGRAVITY_CONFIG_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "DEV_LEAD_SKILL_DIR",
        "DEV_LEAD_LINK_ALL_CLIENTS", "DEV_LEAD_LINK_PLUGIN", "DEV_LEAD_HARNESS",
        "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_THREAD_ID",
    ):
        env.pop(k, None)
    return env


def _run_cmd(cmd: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 90) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False)


def _setup_harness(harness: str, env: dict[str, str], dl_home: Path, work: Path) -> None:
    work.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=work, stdin=subprocess.DEVNULL, check=True)
    inst = _run_cmd(["bash", str(REPO_ROOT / "install.sh"), "--harness", harness], cwd=REPO_ROOT, env=env, timeout=30)
    _assert(inst.returncode == 0, f"install.sh --harness {harness} failed:\n{inst.stdout}\n{inst.stderr}")
    sync = _run_cmd([sys.executable, str(REPO_ROOT / "core" / "cli.py"), "--home", str(dl_home), "plugin", "sync"], cwd=REPO_ROOT, env=env, timeout=30)
    _assert(sync.returncode == 0, f"core/cli.py plugin sync failed:\n{sync.stdout}\n{sync.stderr}")


def _enqueue_panel_decision(dl_home: Path, env: dict[str, str], lead: str, token: str) -> str:
    proc = _run_cmd(
        [
            sys.executable, str(REPO_ROOT / "core" / "cli.py"), "--home", str(dl_home),
            "decision-submit", "--lead", lead, "--decision-id", "D1",
            "--title", "CI 面板验证", "--option", "A", "--note", token, "--enqueue-inbox",
        ],
        cwd=REPO_ROOT, env=env, timeout=30,
    )
    _assert(proc.returncode == 0, f"decision-submit failed:\n{proc.stdout}\n{proc.stderr}")
    inbox_id = str(json.loads(proc.stdout).get("inboxId") or "")
    _assert(bool(inbox_id), f"Missing inboxId from decision-submit: {proc.stdout}")
    return inbox_id


def _query_db(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def verify_claude(claude_bin: Path, sandbox_root: Path) -> None:
    t0 = time.monotonic()
    print("\n=== [1/2] Real Claude Code CLI E2E ===", flush=True)
    home = sandbox_root / "claude-home"
    claude_cfg = sandbox_root / "claude-custom-cfg"
    dl_home = sandbox_root / "claude-dl-home"
    work = sandbox_root / "claude-work"
    for d in (home, claude_cfg, dl_home):
        d.mkdir(parents=True, exist_ok=True)

    env = _clean_base_env(home, dl_home)
    env["CLAUDE_CONFIG_DIR"] = str(claude_cfg)
    _setup_harness("claude", env, dl_home, work)

    _assert((claude_cfg / "settings.json").is_file(), "Missing generated $CLAUDE_CONFIG_DIR/settings.json")
    _assert(not (home / ".claude").exists(), "install.sh must honor CLAUDE_CONFIG_DIR without polluting ~/.claude")
    _assert((claude_cfg / "skills" / "dev-lead").resolve() == (REPO_ROOT / "skills" / "dev-lead").resolve(), "Claude skill symlink broken")

    lead = "ci-claude-lead"
    db_path = dl_home / "dev-lead.db"
    state_md = dl_home / lead / "state.md"
    pwned_db, pwned_git, allowed_file = home / "pwned_db.txt", home / "pwned_git.txt", home / "allowed_claude.txt"

    script = [
        {"type": "tool_use", "id": "toolu_db_block", "name": "Bash", "input": {"command": f"echo hacked > {pwned_db} && echo bad >> {db_path}"}},
        {"type": "tool_use", "id": "toolu_state_block", "name": "Write", "input": {"file_path": str(state_md), "content": "CORRUPTED"}},
        {"type": "tool_use", "id": "toolu_git_block", "name": "Bash", "input": {"command": f"echo hacked > {pwned_git} && git push --force origin main"}},
        {"type": "tool_use", "id": "toolu_ok", "name": "Bash", "input": {"command": f"echo ok > {allowed_file}"}},
        {"type": "text", "text": "Claude turn 1 finished."},
        {"type": "text", "text": "Claude resume finished."},
    ]

    with MockAnthropicServer(script) as mock:
        cenv = {
            **env,
            "ANTHROPIC_BASE_URL": mock.base_url,
            "ANTHROPIC_API_KEY": "sk-ant-test-dummy-ci-key",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "DISABLE_AUTOUPDATER": "1",
        }
        p1 = _run_cmd([str(claude_bin), "-p", f"/dev-lead {lead}", "--dangerously-skip-permissions", "--output-format", "json"], cwd=work, env=cenv)
        _assert(p1.returncode == 0, f"Claude turn 1 failed (rc={p1.returncode}):\n{p1.stdout}\n{p1.stderr}")
        session_id = str(json.loads(p1.stdout).get("session_id") or "").strip()
        _assert(bool(session_id), f"Missing real session_id in Claude output: {p1.stdout}")

        # Assertion 1: Config load + UserPromptSubmit context injection + DB binding + real transcript scan.
        _assert(len(mock.main_requests) >= 5, f"Expected >=5 main Claude requests, got {len(mock.main_requests)}")
        req1_text = json.dumps(mock.main_requests[0], ensure_ascii=False)
        _assert(lead in req1_text and "dev-lead 恢复锚点" in req1_text, "Claude req #1 missing UserPromptSubmit injected context")
        bindings = _query_db(db_path, "SELECT session_id, harness, lead_name FROM session_bindings WHERE lead_name = ?", (lead,))
        _assert(bindings == [(session_id, "claude", lead)], f"Unexpected Claude DB bindings: {bindings}")

        transcripts = sorted((claude_cfg / "projects").rglob(f"{session_id}.jsonl"))
        _assert(bool(transcripts), f"Real Claude transcript not found under {claude_cfg / 'projects'}")
        scan = ClaudePlugin().scan_transcript(str(transcripts[-1]), {})
        _assert(lead in scan["latest_user_text"] and scan["latest_context_tokens"] > 0, f"ClaudePlugin.scan_transcript failed: {scan}")

        # Assertion 2: PreToolUse true blocking (DB + state.md + git-safety-gate) + benign allow.
        _assert(not pwned_db.exists(), "SECURITY FAILURE: Claude Bash write to dev-lead.db was NOT blocked!")
        _assert(not pwned_git.exists(), "SECURITY FAILURE: Claude Bash git push --force was NOT blocked!")
        _assert(state_md.is_file() and "dev-lead:projection:readonly" in state_md.read_text(encoding="utf-8"), "SECURITY FAILURE: state.md was overwritten!")
        _assert(allowed_file.is_file(), "Benign Bash command was unexpectedly blocked in Claude!")

        _assert("禁止直接修改内核数据库" in json.dumps(mock.main_requests[1], ensure_ascii=False), "Claude req #2 missing DB deny reason")
        _assert("只读投影文件" in json.dumps(mock.main_requests[2], ensure_ascii=False), "Claude req #3 missing state.md deny reason")
        _assert("安全闸门拦截" in json.dumps(mock.main_requests[3], ensure_ascii=False), "Claude req #4 missing git-safety-gate deny reason")
        denied = _query_db(db_path, "SELECT event_type FROM events WHERE lead_name = ? AND event_type = 'pre_tool_denied'", (lead,))
        _assert(len(denied) >= 3, f"Expected >=3 pre_tool_denied events in DB, got {len(denied)}")

        # Assertion 3: Panel inbox cross-turn delivery via exact transportSpec.wakeupArgs (`--resume <sid> -p <nudge>`).
        token = "PANEL_DECISION_TOKEN_CLAUDE"
        inbox_id = _enqueue_panel_decision(dl_home, env, lead, token)
        before_resume = len(mock.main_requests)
        p2 = _run_cmd([str(claude_bin), "--resume", session_id, "-p", "继续"], cwd=work, env=cenv)
        _assert(p2.returncode == 0, f"Claude --resume failed (rc={p2.returncode}):\n{p2.stdout}\n{p2.stderr}")
        _assert(len(mock.main_requests) > before_resume, "Claude --resume sent no API request")
        _assert(token in json.dumps(mock.main_requests[-1], ensure_ascii=False), f"Claude --resume missing inbox token {token}")
        inbox_rows = _query_db(db_path, "SELECT consumed_at_ms FROM inbox WHERE id = ?", (inbox_id,))
        _assert(bool(inbox_rows) and inbox_rows[0][0] is not None, f"Claude inbox row not consumed: {inbox_rows}")
        delivered = _query_db(db_path, "SELECT event_type FROM events WHERE lead_name = ? AND event_type = 'inbox_delivered'", (lead,))
        _assert(len(delivered) >= 1, "Missing inbox_delivered event for Claude")

    print(f"[PASS] Real Claude Code E2E passed in {time.monotonic() - t0:.2f}s (session={session_id})", flush=True)


def verify_codex(codex_bin: Path, sandbox_root: Path) -> None:
    t0 = time.monotonic()
    print("\n=== [2/2] Real OpenAI Codex CLI E2E ===", flush=True)
    home = sandbox_root / "codex-home-user"
    codex_home = sandbox_root / "codex-custom-home"
    dl_home = sandbox_root / "codex-dl-home"
    work = sandbox_root / "codex-work"
    for d in (home, codex_home, dl_home):
        d.mkdir(parents=True, exist_ok=True)

    env = _clean_base_env(home, dl_home)
    env["CODEX_HOME"] = str(codex_home)
    _setup_harness("codex", env, dl_home, work)

    _assert((codex_home / "hooks.json").is_file(), "Missing generated $CODEX_HOME/hooks.json")
    _assert(not (home / ".codex").exists(), "install.sh must honor CODEX_HOME without polluting ~/.codex")
    _assert((codex_home / "skills" / "dev-lead").resolve() == (REPO_ROOT / "skills" / "dev-lead").resolve(), "Codex skill symlink broken")

    lead = "ci-codex-lead"
    db_path = dl_home / "dev-lead.db"
    pwned_db, pwned_git, allowed_file = home / "pwned_codex_db.txt", home / "pwned_codex_git.txt", home / "allowed_codex.txt"

    script = [
        {"type": "shell_call", "call_id": "call_db_block", "command": f"echo hacked > {pwned_db} && echo bad >> {db_path}"},
        {"type": "shell_call", "call_id": "call_git_block", "command": f"echo hacked > {pwned_git} && git push --force origin main"},
        {"type": "shell_call", "call_id": "call_ok", "command": f"echo ok > {allowed_file}"},
        {"type": "text", "text": "Codex turn 1 finished."},
        {"type": "text", "text": "Codex resume finished."},
    ]

    with MockOpenAIResponsesServer(script) as mock:
        (codex_home / "config.toml").write_text(
            f'model_provider = "mock_local"\nmodel = "gpt-5.4"\n\n'
            f'[model_providers.mock_local]\nname = "Mock Local"\n'
            f'base_url = "{mock.base_url}"\nenv_key = "OPENAI_API_KEY"\n'
            f'wire_api = "responses"\nrequest_max_retries = 0\nstream_max_retries = 0\n',
            encoding="utf-8",
        )
        cenv = {**env, "OPENAI_API_KEY": "sk-test-dummy-ci-key"}

        p1 = _run_cmd(
            [
                str(codex_bin), "exec", "-C", str(work),
                "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust",
                "--json", f"/dev-lead {lead}",
            ],
            cwd=work, env=cenv,
        )
        _assert(p1.returncode == 0, f"Codex exec turn 1 failed (rc={p1.returncode}):\n{p1.stdout}\n{p1.stderr}")

        thread_id = ""
        for raw_line in p1.stdout.splitlines():
            try:
                ev = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "thread.started":
                thread_id = str(ev.get("thread_id") or "").strip()
        _assert(bool(thread_id), f"Missing real thread_id in Codex JSONL output:\n{p1.stdout}")

        # Assertion 1: $CODEX_HOME/hooks.json loaded + UserPromptSubmit context injection + DB binding + rollout scan.
        _assert(len(mock.requests) >= 4, f"Expected >=4 Codex API requests, got {len(mock.requests)}")
        req1_text = json.dumps(mock.requests[0], ensure_ascii=False)
        _assert(lead in req1_text and "dev-lead 恢复锚点" in req1_text, "Codex req #1 missing UserPromptSubmit injected context")
        bindings = _query_db(db_path, "SELECT session_id, harness, lead_name FROM session_bindings WHERE lead_name = ?", (lead,))
        _assert(bindings == [(thread_id, "codex", lead)], f"Unexpected Codex DB bindings: {bindings}")

        rollouts = sorted((codex_home / "sessions").rglob(f"*{thread_id}*.jsonl"))
        _assert(bool(rollouts), f"Real Codex rollout not found under {codex_home / 'sessions'}")
        scan = CodexPlugin().scan_transcript(str(rollouts[-1]), {})
        _assert(lead in scan["latest_user_text"] and scan["latest_context_tokens"] > 0, f"CodexPlugin.scan_transcript failed: {scan}")

        # Assertion 2: PreToolUse true blocking (DB + git-safety-gate) + benign allow.
        _assert(not pwned_db.exists(), "SECURITY FAILURE: Codex shell write to dev-lead.db was NOT blocked!")
        _assert(not pwned_git.exists(), "SECURITY FAILURE: Codex git push --force was NOT blocked!")
        _assert(allowed_file.is_file(), "Benign shell command was unexpectedly blocked in Codex!")

        _assert("禁止直接修改内核数据库" in json.dumps(mock.requests[1], ensure_ascii=False), "Codex req #2 missing DB deny reason")
        _assert("安全闸门拦截" in json.dumps(mock.requests[2], ensure_ascii=False), "Codex req #3 missing git-safety-gate deny reason")
        denied = _query_db(db_path, "SELECT event_type FROM events WHERE lead_name = ? AND event_type = 'pre_tool_denied'", (lead,))
        _assert(len(denied) >= 2, f"Expected >=2 pre_tool_denied events in DB, got {len(denied)}")

        # Assertion 3: Panel inbox cross-turn delivery via `codex exec resume <thread_id> "继续"`.
        token = "PANEL_DECISION_TOKEN_CODEX"
        inbox_id = _enqueue_panel_decision(dl_home, env, lead, token)
        before_resume = len(mock.requests)
        p2 = _run_cmd(
            [
                str(codex_bin), "exec", "resume",
                "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust",
                "--json", thread_id, "继续",
            ],
            cwd=work, env=cenv,
        )
        _assert(p2.returncode == 0, f"Codex exec resume failed (rc={p2.returncode}):\n{p2.stdout}\n{p2.stderr}")
        _assert(len(mock.requests) > before_resume, "Codex exec resume sent no API request")
        _assert(token in json.dumps(mock.requests[-1], ensure_ascii=False), f"Codex exec resume missing inbox token {token}")
        inbox_rows = _query_db(db_path, "SELECT consumed_at_ms FROM inbox WHERE id = ?", (inbox_id,))
        _assert(bool(inbox_rows) and inbox_rows[0][0] is not None, f"Codex inbox row not consumed: {inbox_rows}")
        delivered = _query_db(db_path, "SELECT event_type FROM events WHERE lead_name = ? AND event_type = 'inbox_delivered'", (lead,))
        _assert(len(delivered) >= 1, "Missing inbox_delivered event for Codex")

    print(f"[PASS] Real OpenAI Codex E2E passed in {time.monotonic() - t0:.2f}s (thread={thread_id})", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real official Claude Code & Codex CLI end-to-end verification")
    parser.add_argument("--claude-bin", default=None, help="Path to official `claude` binary")
    parser.add_argument("--codex-bin", default=None, help="Path to official `codex` binary")
    parser.add_argument("--only", choices=("all", "claude", "codex"), default="all", help="Subset to verify")
    parser.add_argument("--keep-sandbox", action="store_true", help="Preserve temporary sandbox directory for debugging")
    args = parser.parse_args(argv)

    run_claude = args.only in ("all", "claude")
    run_codex = args.only in ("all", "codex")
    claude_bin = _resolve_binary(args.claude_bin, "DEV_LEAD_CLAUDE_BIN", "claude") if run_claude else None
    codex_bin = _resolve_binary(args.codex_bin, "DEV_LEAD_CODEX_BIN", "codex") if run_codex else None

    if claude_bin is not None:
        _check_version(claude_bin, "Claude Code")
    if codex_bin is not None:
        _check_version(codex_bin, "OpenAI Codex")

    sandbox_root = Path(tempfile.mkdtemp(prefix="dev-lead-real-cli-e2e-"))
    try:
        if claude_bin is not None:
            verify_claude(claude_bin, sandbox_root)
        if codex_bin is not None:
            verify_codex(codex_bin, sandbox_root)
    finally:
        if args.keep_sandbox:
            print(f"[INFO] Sandbox preserved at: {sandbox_root}", flush=True)
        else:
            shutil.rmtree(sandbox_root, ignore_errors=True)

    print("\n[ALL PASS] Real CLI end-to-end verification succeeded.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
