#!/usr/bin/env python3
"""Real-binary full-capability E2E suite for official Claude Code, OpenAI Codex, and Node Panel.

Runs authentic `@anthropic-ai/claude-code`, `@openai/codex`, and `server.mjs` against
local pure-stdlib mock HTTP/SSE model & WebDAV servers (zero API keys, zero network calls)
to cover all 8 core product capability groups:
  1. High-watermark context warning + real compaction recovery (Claude `/compact` & Codex rollout)
  2. Real Node Panel `POST /api/decide` -> `transport.mjs` auto-wakeup of real Claude & Codex
  3. All 4 core PreToolUse hard gates (DB/state.md, cross-lead boundary, ext_ref + handoff, owner preemption)
  4. `preferences.md` hot-reload sync + `protected-device-guard` (`fail_closed`)
  5. Watchdog `ready_to_collect` + real `repo-health-patrol` alert into `PreTurn` + anti-spam dedup
  6. Cross-machine cross-client cloud sync relay (Machine A Claude -> WebDAV -> Machine B Codex)
  7. Workspace zero-trust plugin (`untrusted` -> `trust` -> tamper SHA-256 self-destruct) + `./uninstall.sh`
  8. User plugin lifecycle (`install`/`list`/`cli x`/`upgrade`/`disable`/`uninstall --purge-data`/`doctor`),
     real Panel `POST /api/plugins/:id/action` allowlist (HTTP 403), and `fail_open` vs `fail_closed` isolation

Zero external Python dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from e2e_real_helpers import assert_true  # noqa: E402
from e2e_real_panel_sync import (  # noqa: E402
    verify_cross_machine_cloud_relay,
    verify_panel_auto_wakeup,
    verify_uninstall_zero_destruction,
)
from e2e_real_plugins import (  # noqa: E402
    verify_plugin_lifecycle_panel_rpc_and_isolation,
    verify_workspace_zero_trust_plugin,
)
from e2e_real_scenarios import (  # noqa: E402
    verify_claude_core_and_gates,
    verify_codex_core_and_gates,
)


def _resolve_binary(explicit: str | None, env_var: str, default_name: str) -> Path:
    raw = (explicit or os.environ.get(env_var, "")).strip()
    if raw:
        candidate = Path(os.path.abspath(os.path.expanduser(raw)))
        assert_true(candidate.is_file() and os.access(candidate, os.X_OK), f"Executable not runnable: {candidate}")
        return candidate
    found = shutil.which(default_name)
    assert_true(bool(found), f"Required official CLI `{default_name}` not found (pass --{default_name}-bin or set {env_var})")
    return Path(os.path.abspath(str(found)))


def _check_version(bin_path: Path, label: str) -> str:
    proc = subprocess.run([str(bin_path), "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, check=False)
    assert_true(proc.returncode == 0, f"{label} --version failed (rc={proc.returncode}): {proc.stdout}\n{proc.stderr}")
    ver = (proc.stdout or proc.stderr).strip().splitlines()[0]
    print(f"[INFO] {label}: {ver} ({bin_path})", flush=True)
    return ver


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real official Claude Code, Codex CLI & Node Panel E2E suite")
    parser.add_argument("--claude-bin", default=None, help="Path to official `claude` binary")
    parser.add_argument("--codex-bin", default=None, help="Path to official `codex` binary")
    parser.add_argument(
        "--only",
        choices=("all", "claude", "codex", "panel-sync", "plugins"),
        default="all",
        help="Subset of suites to run",
    )
    parser.add_argument("--keep-sandbox", action="store_true", help="Preserve temporary sandbox directory for debugging")
    args = parser.parse_args(argv)

    need_claude = args.only in ("all", "claude", "panel-sync", "plugins")
    need_codex = args.only in ("all", "codex", "panel-sync")
    claude_bin = _resolve_binary(args.claude_bin, "DEV_LEAD_CLAUDE_BIN", "claude") if need_claude else None
    codex_bin = _resolve_binary(args.codex_bin, "DEV_LEAD_CODEX_BIN", "codex") if need_codex else None

    if claude_bin is not None:
        _check_version(claude_bin, "Claude Code")
    if codex_bin is not None:
        _check_version(codex_bin, "OpenAI Codex")

    t_all = time.monotonic()
    sandbox_root = Path(tempfile.mkdtemp(prefix="dev-lead-real-cli-e2e-"))
    try:
        if args.only in ("all", "claude"):
            assert claude_bin is not None
            verify_claude_core_and_gates(claude_bin, sandbox_root)
        if args.only in ("all", "codex"):
            assert codex_bin is not None
            verify_codex_core_and_gates(codex_bin, sandbox_root)
        if args.only in ("all", "panel-sync"):
            assert claude_bin is not None and codex_bin is not None
            verify_panel_auto_wakeup(claude_bin, codex_bin, sandbox_root)
            verify_cross_machine_cloud_relay(claude_bin, codex_bin, sandbox_root)
            verify_uninstall_zero_destruction(sandbox_root)
        if args.only in ("all", "plugins"):
            assert claude_bin is not None
            verify_workspace_zero_trust_plugin(claude_bin, sandbox_root)
            verify_plugin_lifecycle_panel_rpc_and_isolation(claude_bin, sandbox_root)
    finally:
        if args.keep_sandbox:
            print(f"[INFO] Sandbox preserved at: {sandbox_root}", flush=True)
        else:
            shutil.rmtree(sandbox_root, ignore_errors=True)

    print(f"\n[ALL PASS] Full-capability Real CLI + Panel E2E suite succeeded in {time.monotonic() - t_all:.2f}s.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
