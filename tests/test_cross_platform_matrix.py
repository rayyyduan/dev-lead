#!/usr/bin/env python3
"""Cross-platform (Linux / macOS / Windows) x 4-client (Antigravity / Claude / Codex / Cursor) QA matrix.

Exercises real end-to-end flows with zero external dependencies across all 3 operating systems:
  1. Manifest-driven `plugins/harnesses/installer.py` sandbox install/uninstall for all 4 clients
     (idempotency, sibling config preservation, targeted single-client isolation, uninstall cleanup).
  2. Real subprocess `hooks/dev-lead-hook.py` matrix across all 4 clients' native JSON schemas:
     PreTurn creation + style degradation + SQLite inbox exact-once drain + plugin UI alerts +
     PreToolUse 4 core hard gates + builtin `git-safety-gate` & `protected-device-guard` plugins.
  3. Cross-OS path/URI sanitization, Windows env scrubbing & UTF-8 enforcement, and cross-platform
     single-flight `.pump.lock` + detached spawn semantics.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core import utils as cu  # noqa: E402
from core.gate import _resolve_candidate_path, evaluate_pre_tool_use  # noqa: E402
from runtime.plugins import (  # noqa: E402
    WINDOWS_SAFE_BASE_ENV_KEYS,
    build_sanitized_env,
    put_plugin_ui_state,
    sync_plugins,
    trigger_async_pump,
)
from runtime.plugins.pump import _acquire_pump_lock, _release_pump_lock  # noqa: E402
from plugins.extensions.sync.envelope import (  # noqa: E402
    portable_instance_view,
    portable_task_view,
    sanitize_inbox_meta,
    sanitize_summary_path,
)

HOOK_PATH = REPO_ROOT / "hooks" / "dev-lead-hook.py"
INSTALLER_PATH = REPO_ROOT / "plugins" / "harnesses" / "installer.py"
BUILTIN_DIR = REPO_ROOT / "plugins" / "builtin"

FOUR_CLIENTS: tuple[str, ...] = ("antigravity", "claude", "codex", "cursor")


def _extract_claude_cmds(entries: list[Any]) -> list[str]:
    cmds: list[str] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("hooks"), list):
            for sub in item["hooks"]:
                if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                    cmds.append(sub["command"])
        elif isinstance(item.get("command"), str):
            cmds.append(item["command"])
    return cmds


def _run_hook_subprocess(
    home: Path,
    harness: str,
    payload: dict[str, Any],
    *,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    env = dict(os.environ)
    env["DEV_LEAD_HOME"] = str(home)
    env["DEV_LEAD_DISABLE_ASYNC_PUMP"] = "1"
    env.pop("DEV_LEAD_STYLE", None)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, str(HOOK_PATH), "--harness", harness],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    return json.loads(proc.stdout)


def _pre_turn_payload(harness: str, session_id: str, prompt: str, cwd: str) -> dict[str, Any]:
    if harness == "antigravity":
        return {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": session_id,
            "lastUserInput": prompt,
            "cwd": cwd,
        }
    if harness == "claude":
        return {
            "hook_event_name": "UserPromptSubmit",
            "session_id": session_id,
            "prompt": prompt,
            "cwd": cwd,
        }
    if harness == "codex":
        return {
            "hook_event_name": "UserPromptSubmit",
            "thread_id": session_id,
            "prompt": prompt,
            "cwd": cwd,
        }
    if harness == "cursor":
        return {
            "hook_event_name": "beforeSubmitPrompt",
            "conversation_id": session_id,
            "workspace_roots": [cwd],
            "prompt": prompt,
        }
    raise ValueError(f"Unexpected harness: {harness}")


def _pre_tool_payload(harness: str, session_id: str, tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    if harness == "antigravity":
        return {
            "hookEventName": "PreToolUse",
            "conversationId": session_id,
            "toolCall": {"id": "tc-matrix-1", "name": tool_name, "args": tool_input},
        }
    if harness == "claude":
        return {
            "hook_event_name": "PreToolUse",
            "session_id": session_id,
            "tool_name": tool_name,
            "tool_input": tool_input,
        }
    if harness == "codex":
        return {
            "hook_event_name": "PreToolUse",
            "thread_id": session_id,
            "tool_name": tool_name,
            "tool_input": tool_input,
        }
    if harness == "cursor":
        return {
            "hook_event_name": "preToolUse",
            "conversation_id": session_id,
            "tool_name": tool_name,
            "tool_input": tool_input,
        }
    raise ValueError(f"Unexpected harness: {harness}")


def _extract_pre_turn_text(harness: str, out: dict[str, Any]) -> str:
    if harness == "antigravity":
        steps = out.get("injectSteps") or []
        return "\n".join(str((s.get("systemMessage") or {}).get("systemMessage") or "") for s in steps)
    if harness in ("claude", "codex"):
        return str((out.get("hookSpecificOutput") or {}).get("additionalContext") or "")
    if harness == "cursor":
        return str(out.get("additional_context") or "")
    return ""


def _extract_deny_reason(harness: str, out: dict[str, Any]) -> str | None:
    if harness == "antigravity":
        return str(out.get("reason") or "") if out.get("decision") == "deny" else None
    if harness in ("claude", "codex"):
        hso = out.get("hookSpecificOutput") or {}
        return str(hso.get("permissionDecisionReason") or "") if hso.get("permissionDecision") == "deny" else None
    if harness == "cursor":
        return str(out.get("agent_message") or out.get("user_message") or "") if out.get("permission") == "deny" else None
    return None


class TestFourClientInstallerMatrix(unittest.TestCase):
    """Cross-platform (Windows / macOS / Linux) sandbox tests of `plugins/harnesses/installer.py`."""

    def _run_installer(
        self,
        action: str,
        *,
        fake_home: Path,
        dev_lead_home: Path,
        harness_spec: str = "all",
    ) -> subprocess.CompletedProcess[str]:
        config_dir = fake_home / ".gemini" / "config"
        skill_dst = fake_home / ".agents" / "skills" / "dev-lead"
        cmd = [
            sys.executable,
            str(INSTALLER_PATH),
            action,
            "--repo-dir", str(REPO_ROOT),
            "--home-dir", str(fake_home),
            "--dev-lead-home", str(dev_lead_home),
            "--config-dir", str(config_dir),
            "--skill-dst", str(skill_dst),
        ]
        if action == "install":
            cmd.extend(["--hook-src", str(HOOK_PATH), "--harness-spec", harness_spec])
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )

    def test_all_four_clients_idempotent_install_and_non_destructive_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            dev_lead_home = fake_home / ".local" / "share" / "dev-lead"
            cfg_dir = fake_home / ".gemini" / "config"

            # Pre-seed user sibling configs across all 4 clients + persistent dev-lead state.
            agy_hooks = cfg_dir / "hooks.json"
            agy_hooks.parent.mkdir(parents=True, exist_ok=True)
            agy_hooks.write_text(
                json.dumps({"user-agy": {"PreInvocation": [{"type": "command", "command": "echo agy"}]}}, indent=2) + "\n",
                encoding="utf-8",
            )
            claude_settings = fake_home / ".claude" / "settings.json"
            claude_settings.parent.mkdir(parents=True, exist_ok=True)
            claude_settings.write_text(
                json.dumps(
                    {
                        "model": "claude-sonnet-4-6",
                        "hooks": {
                            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo claude-user"}]}],
                            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo claude-guard"}]}],
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            cursor_hooks = fake_home / ".cursor" / "hooks.json"
            cursor_hooks.parent.mkdir(parents=True, exist_ok=True)
            cursor_hooks.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "customFlag": True,
                        "hooks": {"beforeSubmitPrompt": [{"command": "echo cursor-user"}]},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            codex_hooks = fake_home / ".codex" / "hooks.json"
            codex_hooks.parent.mkdir(parents=True, exist_ok=True)
            codex_hooks.write_text(
                json.dumps(
                    {
                        "user-codex": {"note": "keep-me"},
                        "dev-lead": {
                            "UserPromptSubmit": [{"type": "command", "command": "/old/dev-lead-hook.py --harness codex", "timeout": 5}],
                        },
                        "hooks": {
                            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo codex-user"}]}],
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            user_state = dev_lead_home / "alpha" / "state.md"
            user_state.parent.mkdir(parents=True, exist_ok=True)
            user_state.write_text("# alpha\n", encoding="utf-8")

            # Install twice (idempotency check across Linux / macOS / Windows).
            for _ in range(2):
                self._run_installer("install", fake_home=fake_home, dev_lead_home=dev_lead_home, harness_spec="all")

            # Verify canonical + client skills contain SKILL.md (whether symlinked or Windows copytree fallback).
            self.assertTrue((fake_home / ".agents" / "skills" / "dev-lead" / "SKILL.md").is_file())
            for client_dir in (".claude", ".cursor", ".codex"):
                self.assertTrue((fake_home / client_dir / "skills" / "dev-lead" / "SKILL.md").is_file())

            # Verify sidecar plugin installed for Antigravity host.
            self.assertTrue((cfg_dir / "plugins" / "dev-lead-panel" / "plugin.json").is_file())

            # Verify all 4 client hook configs merged cleanly with zero duplicates and preserved siblings.
            expected_hook = str(HOOK_PATH.resolve())
            expected_quoted = shlex.quote(expected_hook)

            agy_data = json.loads(agy_hooks.read_text(encoding="utf-8"))
            self.assertIn("user-agy", agy_data)
            self.assertEqual(agy_data["dev-lead"]["PreInvocation"][0]["command"], expected_hook)
            self.assertEqual(
                agy_data["dev-lead"]["PreToolUse"][0]["matcher"],
                "^(run_command|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content|delete_file|move_file|rename_file|apply_patch|invoke_subagent|send_message|manage_subagents)$",
            )

            claude_data = json.loads(claude_settings.read_text(encoding="utf-8"))
            self.assertEqual(claude_data["model"], "claude-sonnet-4-6")
            self.assertIn("echo claude-user", _extract_claude_cmds(claude_data["hooks"]["UserPromptSubmit"]))
            self.assertIn("echo claude-guard", _extract_claude_cmds(claude_data["hooks"]["PreToolUse"]))
            for ev in ("UserPromptSubmit", "SessionStart", "PreToolUse"):
                dl_cmds = [c for c in _extract_claude_cmds(claude_data["hooks"][ev]) if "dev-lead-hook.py" in c]
                self.assertEqual(dl_cmds, [f"{expected_quoted} --harness claude"])
            claude_pre_dl = [
                item for item in claude_data["hooks"]["PreToolUse"]
                if isinstance(item, dict) and any("dev-lead-hook.py" in str(sub.get("command", "")) for sub in (item.get("hooks") or []))
            ]
            self.assertEqual(len(claude_pre_dl), 1)
            self.assertEqual(claude_pre_dl[0].get("matcher"), "^(Bash|Write|Edit|MultiEdit|NotebookEdit|Task|Agent|SendMessage)$")

            cursor_data = json.loads(cursor_hooks.read_text(encoding="utf-8"))
            self.assertTrue(cursor_data["customFlag"])
            for ev in ("beforeSubmitPrompt", "sessionStart", "preToolUse"):
                cmds = [e["command"] for e in cursor_data["hooks"][ev] if isinstance(e, dict)]
                self.assertEqual([c for c in cmds if "dev-lead-hook.py" in c], [f"{expected_quoted} --harness cursor"])

            codex_data = json.loads(codex_hooks.read_text(encoding="utf-8"))
            self.assertEqual(codex_data["user-codex"], {"note": "keep-me"})
            self.assertNotIn("dev-lead", codex_data)
            self.assertIn("echo codex-user", _extract_claude_cmds(codex_data["hooks"]["PreToolUse"]))
            for ev in ("UserPromptSubmit", "SessionStart", "PreToolUse"):
                dl_cmds = [c for c in _extract_claude_cmds(codex_data["hooks"][ev]) if "dev-lead-hook.py" in c]
                self.assertEqual(dl_cmds, [f"{expected_quoted} --harness codex"])
            self.assertIsInstance(codex_data["hooks"]["UserPromptSubmit"][0].get("hooks"), list)
            self.assertEqual(codex_data["hooks"]["SessionStart"][0].get("matcher"), "compact")
            codex_pre_dl = [
                item for item in codex_data["hooks"]["PreToolUse"]
                if isinstance(item, dict) and any("dev-lead-hook.py" in str(sub.get("command", "")) for sub in (item.get("hooks") or []))
            ]
            self.assertEqual(len(codex_pre_dl), 1)
            self.assertEqual(
                codex_pre_dl[0].get("matcher"),
                "^(Bash|exec_command|unified_exec|shell|apply_patch|write_file|edit_file|spawn_agent|send_input)$",
            )

            meta = json.loads((dev_lead_home / ".install-meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["harnesses"], ["antigravity", "claude", "cursor", "codex"])

            # Uninstall twice (idempotency check) -> removes ONLY dev-lead artifacts, preserves user configs & state.
            for _ in range(2):
                self._run_installer("uninstall", fake_home=fake_home, dev_lead_home=dev_lead_home)

            self.assertFalse((fake_home / ".agents" / "skills" / "dev-lead").exists())
            for client_dir in (".claude", ".cursor", ".codex"):
                p = fake_home / client_dir / "skills" / "dev-lead"
                self.assertFalse(p.exists() or p.is_symlink())
            self.assertFalse((cfg_dir / "plugins" / "dev-lead-panel").exists())

            self.assertIn("user-agy", json.loads(agy_hooks.read_text(encoding="utf-8")))
            self.assertNotIn("dev-lead", json.loads(agy_hooks.read_text(encoding="utf-8")))
            self.assertNotIn("dev-lead-hook.py", claude_settings.read_text(encoding="utf-8"))
            self.assertIn("echo claude-user", claude_settings.read_text(encoding="utf-8"))
            self.assertNotIn("dev-lead-hook.py", cursor_hooks.read_text(encoding="utf-8"))
            self.assertIn("echo cursor-user", cursor_hooks.read_text(encoding="utf-8"))
            codex_after = json.loads(codex_hooks.read_text(encoding="utf-8"))
            self.assertEqual(codex_after["user-codex"], {"note": "keep-me"})
            self.assertNotIn("dev-lead", codex_after)
            self.assertNotIn("dev-lead-hook.py", codex_hooks.read_text(encoding="utf-8"))
            self.assertEqual(_extract_claude_cmds(codex_after["hooks"]["PreToolUse"]), ["echo codex-user"])
            self.assertTrue(user_state.is_file())

    def test_codex_legacy_dev_lead_key_migration_and_user_key_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            dev_lead_home = fake_home / ".local" / "share" / "dev-lead"
            codex_hooks = fake_home / ".codex" / "hooks.json"
            codex_hooks.parent.mkdir(parents=True, exist_ok=True)

            # Case 1: Legacy-only ~/.codex/hooks.json (no "hooks" key yet) -> direct uninstall cleans legacy "dev-lead".
            codex_hooks.write_text(
                json.dumps(
                    {
                        "customTopKey": "keep-1",
                        "dev-lead": {
                            "PreToolUse": [
                                {"matcher": "*", "hooks": [{"type": "command", "command": "/old/dev-lead-hook.py --harness codex", "timeout": 5}]}
                            ]
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            self._run_installer("uninstall", fake_home=fake_home, dev_lead_home=dev_lead_home)
            after_direct_uninstall = json.loads(codex_hooks.read_text(encoding="utf-8"))
            self.assertEqual(after_direct_uninstall, {"customTopKey": "keep-1"})

            # Case 2: User-owned unrelated "dev-lead" dict (no dev-lead-hook.py command) must NEVER be touched.
            user_owned = {
                "dev-lead": {"note": "my own unrelated key", "command": "/usr/local/bin/my-tool"},
                "customTopKey": "keep-2",
            }
            codex_hooks.write_text(json.dumps(user_owned, indent=2) + "\n", encoding="utf-8")
            self._run_installer("install", fake_home=fake_home, dev_lead_home=dev_lead_home, harness_spec="codex")
            after_install = json.loads(codex_hooks.read_text(encoding="utf-8"))
            self.assertEqual(after_install["dev-lead"], user_owned["dev-lead"])
            self.assertEqual(after_install["customTopKey"], "keep-2")
            self.assertIn("UserPromptSubmit", after_install["hooks"])

            self._run_installer("uninstall", fake_home=fake_home, dev_lead_home=dev_lead_home)
            after_uninstall = json.loads(codex_hooks.read_text(encoding="utf-8"))
            self.assertEqual(after_uninstall["dev-lead"], user_owned["dev-lead"])
            self.assertEqual(after_uninstall["customTopKey"], "keep-2")
            self.assertNotIn("dev-lead-hook.py", codex_hooks.read_text(encoding="utf-8"))

    def test_targeted_single_client_install_isolates_other_three(self) -> None:
        config_files = {
            "antigravity": lambda h: h / ".gemini" / "config" / "hooks.json",
            "claude": lambda h: h / ".claude" / "settings.json",
            "cursor": lambda h: h / ".cursor" / "hooks.json",
            "codex": lambda h: h / ".codex" / "hooks.json",
        }
        for target_client in FOUR_CLIENTS:
            with self.subTest(client=target_client), tempfile.TemporaryDirectory() as tmpdir:
                fake_home = Path(tmpdir)
                dev_lead_home = fake_home / ".local" / "share" / "dev-lead"
                self._run_installer("install", fake_home=fake_home, dev_lead_home=dev_lead_home, harness_spec=target_client)
                for client, path_fn in config_files.items():
                    if client == target_client:
                        self.assertTrue(path_fn(fake_home).is_file(), f"{client} config should be written")
                    else:
                        self.assertFalse(path_fn(fake_home).exists(), f"{client} config must remain untouched")
                meta = json.loads((dev_lead_home / ".install-meta.json").read_text(encoding="utf-8"))
                self.assertEqual(meta["harnesses"], [target_client])


class TestFourClientHookAndGateMatrix(unittest.TestCase):
    """Real subprocess Hook E2E matrix covering all 4 clients x PreTurn + 4 hard gates + 2 safety plugins."""

    def test_four_clients_pre_turn_inbox_alerts_and_all_six_gates(self) -> None:
        for harness in FOUR_CLIENTS:
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                home = root / "dev-lead-home"
                ws = root / "repo-ws"
                ws.mkdir(parents=True, exist_ok=True)
                sid_cur = f"{harness}-sess-cur-01"
                sid_old = f"{harness}-sess-old-00"
                lead_name = f"lead-{harness}"

                # 1. PreTurn creates instance via real subprocess with UTF-8 Chinese input & style check.
                out1 = _run_hook_subprocess(
                    home, harness, _pre_turn_payload(harness, sid_cur, f"/dev-lead {lead_name}", str(ws)),
                )
                txt1 = _extract_pre_turn_text(harness, out1)
                self.assertIn(f"实例={lead_name}", txt1)
                if harness == "cursor":
                    self.assertIs(out1.get("continue"), True)
                if harness in ("claude", "codex"):
                    self.assertEqual((out1.get("hookSpecificOutput") or {}).get("hookEventName"), "UserPromptSubmit")
                if harness == "antigravity":
                    self.assertIn(r"\color{#", txt1)
                else:
                    self.assertNotIn(r"\color{#", txt1)

                # 2. Seed sibling lead, old session binding, active ext_ref, inbox message, protected device, and UI alert.
                sync_plugins(home, builtin_dir=BUILTIN_DIR)
                (home / "preferences.md").write_text(
                    "# 全局偏好\n\n## 受保护设备\n- 受保护设备：`PIXEL-TEST-88`\n",
                    encoding="utf-8",
                )
                conn = core.open_db(home)
                try:
                    core.bind_session(conn, home, sid_old, lead_name, harness=harness)
                    core.upsert_instance(conn, home, "sibling-lead", scope="兄弟域")
                    core.claim_owner(conn, home, "sibling-lead", "sibling-sess-99", harness="antigravity")
                    core.create_task(
                        conn, home, "sibling-lead", "处理单号 #512",
                        code="T512", ext_ref="github:rayyyduan/dev-lead#512",
                    )
                    core.enqueue_inbox(conn, home, lead_name, "[拍板 P1] 确认三平台发布", source="panel")
                    put_plugin_ui_state(
                        conn, "builtin.repo-health-patrol", "overview_card", "patrol-matrix",
                        kind="alert_list", title="巡检提醒", fallback_text="检测到 1 个大文件",
                        severity="warn", ttl_sec=3600, now_ms_val=int(datetime.now(timezone.utc).timestamp() * 1000),
                    )
                finally:
                    conn.close()

                # 3. Next PreTurn drains SQLite inbox exactly once + surfaces plugin UI alert once.
                out2 = _run_hook_subprocess(
                    home, harness, _pre_turn_payload(harness, sid_cur, "同步下进展", str(ws)),
                )
                txt2 = _extract_pre_turn_text(harness, out2)
                self.assertIn("[拍板 P1] 确认三平台发布", txt2)
                self.assertIn("插件巡检提醒", txt2)
                if harness == "cursor":
                    self.assertIs(out2.get("continue"), True)

                out3 = _run_hook_subprocess(
                    home, harness, _pre_turn_payload(harness, sid_cur, "再看一次", str(ws)),
                )
                txt3 = _extract_pre_turn_text(harness, out3)
                self.assertNotIn("[拍板 P1] 确认三平台发布", txt3)
                self.assertNotIn("插件巡检提醒", txt3)
                if harness == "cursor":
                    self.assertEqual(out3, {"continue": True})
                else:
                    self.assertEqual(out3, {})

                # 4. PreToolUse Gate 1 (owner_mismatch): old session denied on write, allowed on read.
                g1_deny = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(harness, sid_old, "write_to_file", {"TargetFile": str(ws / "a.txt")}),
                )
                self.assertIsNotNone(_extract_deny_reason(harness, g1_deny), f"{harness} Gate 1 must deny")
                g1_read = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(harness, sid_old, "view_file", {"AbsolutePath": str(ws / "a.txt")}),
                )
                self.assertIsNone(_extract_deny_reason(harness, g1_read), f"{harness} Gate 1 must allow read")

                # 5. PreToolUse Gate 2 (readonly_projection): direct write to own state.md & dev-lead.db denied.
                own_state = str(home / lead_name / "state.md")
                g2_state = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(harness, sid_cur, "write_to_file", {"TargetFile": own_state}),
                )
                self.assertIsNotNone(_extract_deny_reason(harness, g2_state), f"{harness} Gate 2 state.md must deny")
                g2_db = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(
                        harness, sid_cur, "run_command", {"CommandLine": f"sqlite3 {home / 'dev-lead.db'} 'DELETE FROM tasks'"},
                    ),
                )
                self.assertIsNotNone(_extract_deny_reason(harness, g2_db), f"{harness} Gate 2 DB must deny")

                # 6. PreToolUse Gate 3 (cross_lead_boundary): reading sibling lead denied, preferences.md allowed.
                g3_deny = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(
                        harness, sid_cur, "view_file", {"AbsolutePath": str(home / "sibling-lead" / "state.md")},
                    ),
                )
                self.assertIsNotNone(_extract_deny_reason(harness, g3_deny), f"{harness} Gate 3 sibling must deny")
                g3_prefs = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(
                        harness, sid_cur, "view_file", {"AbsolutePath": str(home / "preferences.md")},
                    ),
                )
                self.assertIsNone(_extract_deny_reason(harness, g3_prefs), f"{harness} Gate 3 preferences.md must allow")

                # 7. PreToolUse Gate 4 (ext_ref_collision): dispatching sibling's active issue denied.
                g4_deny = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(
                        harness, sid_cur, "invoke_subagent", {"Prompt": "处理 https://github.com/rayyyduan/dev-lead/issues/512"},
                    ),
                )
                reason_g4 = _extract_deny_reason(harness, g4_deny)
                self.assertIsNotNone(reason_g4, f"{harness} Gate 4 collision must deny")
                assert reason_g4 is not None
                self.assertIn("handoff", reason_g4)

                # 8. Builtin declarative plugin (`builtin.git-safety-gate`): force push blocked, git status allowed.
                git_deny = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(
                        harness, sid_cur, "run_command", {"CommandLine": "git push --force origin main"},
                    ),
                )
                self.assertIsNotNone(_extract_deny_reason(harness, git_deny), f"{harness} git-safety-gate must deny force push")
                git_ok = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(harness, sid_cur, "run_command", {"CommandLine": "git status"}),
                )
                self.assertIsNone(_extract_deny_reason(harness, git_ok), f"{harness} git-safety-gate must allow git status")

                # 9. Builtin inproc plugin (`builtin.protected-device-guard`): protected target blocked, probe allowed.
                dev_deny = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(
                        harness, sid_cur, "run_command", {"CommandLine": "adb -s PIXEL-TEST-88 reboot"},
                    ),
                )
                self.assertIsNotNone(_extract_deny_reason(harness, dev_deny), f"{harness} protected-device-guard must deny")
                dev_ok = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(harness, sid_cur, "run_command", {"CommandLine": "adb devices"}),
                )
                self.assertIsNone(_extract_deny_reason(harness, dev_ok), f"{harness} protected-device-guard must allow probe")

    def test_multi_client_shell_and_write_tool_names_enforced_by_plugin_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            home = root / "dev-lead-home"
            ws = root / "ws"
            ws.mkdir(parents=True, exist_ok=True)

            _run_hook_subprocess(home, "codex", _pre_turn_payload("codex", "cx-tools-1", "/dev-lead tools-lead", str(ws)))
            sync_plugins(home, builtin_dir=BUILTIN_DIR)

            for harness, sid, tool_name, field in (
                ("claude", "cx-tools-1", "PowerShell", "command"),
                ("claude", "cx-tools-1", "pwsh", "command"),
                ("codex", "cx-tools-1", "exec_command", "cmd"),
                ("codex", "cx-tools-1", "unified_exec", "cmd"),
            ):
                deny_fp = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(harness, sid, tool_name, {field: "git push --force origin main"}),
                )
                self.assertIsNotNone(_extract_deny_reason(harness, deny_fp), f"{tool_name} force push must be denied")
                allow_st = _run_hook_subprocess(
                    home, harness, _pre_tool_payload(harness, sid, tool_name, {field: "git status"}),
                )
                self.assertIsNone(_extract_deny_reason(harness, allow_st), f"{tool_name} git status must be allowed")

            for tool_name in ("StrReplace", "Delete"):
                deny_env = _run_hook_subprocess(
                    home, "cursor", _pre_tool_payload("cursor", "cx-tools-1", tool_name, {"path": str(ws / ".env")}),
                )
                self.assertIsNotNone(_extract_deny_reason("cursor", deny_env), f"{tool_name} .env write must be denied")
                allow_ex = _run_hook_subprocess(
                    home, "cursor", _pre_tool_payload("cursor", "cx-tools-1", tool_name, {"path": str(ws / ".env.example")}),
                )
                self.assertIsNone(_extract_deny_reason("cursor", allow_ex), f"{tool_name} .env.example must be allowed")


class TestCrossPlatformTransportPathsEnvAndLocking(unittest.TestCase):
    """Cross-platform unit coverage for transport specs, paths/URIs, env sanitization, and locking."""

    def test_four_client_transport_specs_and_badges(self) -> None:
        specs = cu.collect_harness_specs()
        for client in FOUR_CLIENTS:
            self.assertIn(client, specs)
            ts = specs[client]["transportSpec"]
            if client == "antigravity":
                self.assertEqual(ts["mode"], "agentapi")
                self.assertEqual(ts["fallbackMode"], "inbox_queued")
                self.assertTrue(ts.get("requiresConversationId", True))
                self.assertFalse(specs[client]["badge"]["show"])
            else:
                self.assertEqual(ts["mode"], "inbox_queued")
                self.assertFalse(ts.get("requiresConversationId", False))
                self.assertTrue(specs[client]["badge"]["show"])

    def test_cross_os_path_sanitization_and_gate_uri_handling(self) -> None:
        # Absolute Linux, macOS, Windows drive, UNC, and parent-traversal paths MUST be stripped on all OSes.
        for unsafe in (
            "/home/alice/dev-lead/a/reports/T1.summary.md",
            "/Users/alice/.local/share/dev-lead/a/reports/T1.summary.md",
            r"C:\Users\alice\dev-lead\a\reports\T1.summary.md",
            "D:/work/repo/reports/T1.summary.md",
            r"\\fileserver\share\reports\T1.summary.md",
            "~/reports/T1.summary.md",
            "../outside.summary.md",
            r"reports\..\..\secret.md",
        ):
            self.assertEqual(sanitize_summary_path(unsafe), "", f"Must strip unsafe path: {unsafe!r}")

        # Safe relative report paths normalize Windows backslashes to POSIX forward slashes.
        self.assertEqual(sanitize_summary_path(r"reports\T1-1.summary.md"), "reports/T1-1.summary.md")
        self.assertEqual(sanitize_summary_path("reports/T1-1.summary.md"), "reports/T1-1.summary.md")

        # Portable views strip machine-local paths/sessions across platforms.
        inst_view = portable_instance_view({
            "name": "win-lead", "role": "lead", "scope": "跨平台测试",
            "workspace": r"C:\Users\alice\repo", "owner_session": "sess-win-1", "owner_cwd": r"C:\Users\alice\repo",
            "updated_at_ms": 1000,
        })
        assert inst_view is not None
        self.assertNotIn("workspace", inst_view)
        self.assertNotIn("owner_session", inst_view)

        task_view = portable_task_view({
            "id": "t1", "lead_name": "win-lead", "title": "修复 Windows 路径",
            "summary_path": r"reports\T1.summary.md", "agent_id": "local-agent-9", "updated_at_ms": 1000,
        })
        assert task_view is not None
        self.assertEqual(task_view["summary_path"], "reports/T1.summary.md")
        self.assertNotIn("agent_id", task_view)

        cleaned_meta = sanitize_inbox_meta({"cwd": r"C:\repo", "workspace": "/Users/a/repo", "ticket": "ISSUE-42"})
        self.assertEqual(cleaned_meta, {"ticket": "ISSUE-42"})

        # Gate candidate path resolution handles file:// URIs and shell commands targeting state.md.
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir).resolve()
            conn = core.open_db(home)
            try:
                core.upsert_instance(conn, home, "lead-x", scope="测试")
                core.claim_owner(conn, home, "lead-x", "sess-x", harness="claude")
            finally:
                conn.close()
            state_file = (home / "lead-x" / "state.md").resolve()
            resolved_uri = _resolve_candidate_path(state_file.as_uri())
            self.assertEqual(resolved_uri, state_file)
            deny_uri = evaluate_pre_tool_use(home, "sess-x", "claude", "write_to_file", {"TargetFile": state_file.as_uri()})
            self.assertEqual(deny_uri["decision"], "DENY")
            self.assertEqual(deny_uri["rule"], "readonly_projection")
            # Forward-slash variant inside shell redirection is also caught on Windows & POSIX.
            deny_slash = evaluate_pre_tool_use(
                home, "sess-x", "claude", "run_command", {"CommandLine": f"echo bad >> {state_file.as_posix()}"},
            )
            self.assertEqual(deny_slash["decision"], "DENY")
            self.assertEqual(deny_slash["rule"], "readonly_projection")

    def test_sanitized_env_utf8_and_windows_base_keys(self) -> None:
        fake_home = Path(tempfile.gettempdir()) / "dev-lead-env-test"
        base_env = {
            "PATH": "/usr/bin",
            "HOME": "/home/tester",
            "SYSTEMROOT": r"C:\Windows",
            "COMSPEC": r"C:\Windows\System32\cmd.exe",
            "USERPROFILE": r"C:\Users\tester",
            "TEMP": r"C:\Temp",
            "TMP": r"C:\Temp",
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "WINDIR": r"C:\Windows",
            "APPDATA": r"C:\Users\tester\AppData\Roaming",
            "LOCALAPPDATA": r"C:\Users\tester\AppData\Local",
            "OPENAI_API_KEY": "sk-must-strip",
            "ANTIGRAVITY_SIDECAR_UI_TOKEN": "tok-must-strip",
            "APPROVED_KEY": "ok-val",
        }
        rec = {"id": "local.probe", "permissions_approved": {"env": ["APPROVED_KEY", "ANTIGRAVITY_SIDECAR_UI_TOKEN"]}}

        # Verify UTF-8 vars always forced & secrets always stripped on current OS.
        cleaned_cur = build_sanitized_env(fake_home, rec, base_env=base_env)
        self.assertEqual(cleaned_cur["PYTHONUTF8"], "1")
        self.assertEqual(cleaned_cur["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(cleaned_cur["APPROVED_KEY"], "ok-val")
        self.assertNotIn("OPENAI_API_KEY", cleaned_cur)
        self.assertNotIn("ANTIGRAVITY_SIDECAR_UI_TOKEN", cleaned_cur)

        # Simulate Windows (`os.name == "nt"`): verify every required Windows base key is preserved.
        with mock.patch("runtime.plugins.effects.os.name", "nt"):
            cleaned_win = build_sanitized_env(fake_home, rec, base_env=base_env)
        for key in WINDOWS_SAFE_BASE_ENV_KEYS:
            self.assertEqual(cleaned_win.get(key), base_env[key], f"Windows base key {key} must be preserved")
        self.assertEqual(cleaned_win["PYTHONUTF8"], "1")
        self.assertEqual(cleaned_win["PYTHONIOENCODING"], "utf-8")
        self.assertNotIn("OPENAI_API_KEY", cleaned_win)
        self.assertNotIn("ANTIGRAVITY_SIDECAR_UI_TOKEN", cleaned_win)

    def test_cross_platform_pump_lock_and_detached_spawn_flags(self) -> None:
        from runtime.plugins.pump import _detached_popen_kwargs

        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            fd1 = _acquire_pump_lock(home)
            self.assertIsNotNone(fd1)
            assert fd1 is not None
            try:
                # Second non-blocking acquire while held MUST return None (no deadlock, no crash).
                fd2 = _acquire_pump_lock(home)
                self.assertIsNone(fd2)
            finally:
                _release_pump_lock(fd1)

            # After release, lock can be acquired cleanly again.
            fd3 = _acquire_pump_lock(home)
            self.assertIsNotNone(fd3)
            assert fd3 is not None
            _release_pump_lock(fd3)

            # Verify detached spawn kwargs for both Windows and POSIX modes + live trigger_async_pump.
            win_kw = _detached_popen_kwargs({"DEV_LEAD_IN_PUMP": "1"}, os_name="nt")
            self.assertIn("creationflags", win_kw)
            self.assertNotIn("start_new_session", win_kw)
            posix_kw = _detached_popen_kwargs({"DEV_LEAD_IN_PUMP": "1"}, os_name="posix")
            self.assertTrue(posix_kw.get("start_new_session"))
            self.assertNotIn("creationflags", posix_kw)

            with mock.patch.dict(os.environ, {"DEV_LEAD_DISABLE_ASYNC_PUMP": "1"}):
                sync_plugins(home, builtin_dir=BUILTIN_DIR)
            with (
                mock.patch.dict(os.environ, {"DEV_LEAD_DISABLE_ASYNC_PUMP": "0", "DEV_LEAD_IN_PUMP": "0"}),
                mock.patch("runtime.plugins.pump.subprocess.Popen") as spy_live,
            ):
                self.assertTrue(trigger_async_pump(home))
                _, live_kw = spy_live.call_args
                self.assertEqual(live_kw["env"]["DEV_LEAD_IN_PUMP"], "1")
                self.assertEqual(live_kw["env"]["PYTHONUTF8"], "1")
                self.assertEqual(live_kw["env"]["PYTHONIOENCODING"], "utf-8")
                if os.name == "nt":
                    self.assertIn("creationflags", live_kw)
                else:
                    self.assertTrue(live_kw.get("start_new_session"))


if __name__ == "__main__":
    unittest.main()
