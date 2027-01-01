"""Tests for the dev-lead-panel Sidecar server and sandboxed install/uninstall scripts."""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
import core  # noqa: E402
SERVER_PATH = REPO_ROOT / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "server.mjs"
HOOK_SRC = REPO_ROOT / "hooks" / "dev-lead-hook.py"
INSTALL_SH = REPO_ROOT / "install.sh"
UNINSTALL_SH = REPO_ROOT / "uninstall.sh"
UPDATE_SH = REPO_ROOT / "update.sh"
PANEL_LAUNCHER_SH = REPO_ROOT / "scripts" / "dev-lead-panel.sh"


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        try:
            return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()
        finally:
            err.close()


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class SidecarServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dev_lead_home = self.root / "dev-lead-home"
        self.token = "poc-test-secret-token-12345"

        # Seed a mock dev-lead instance directly in SQLite WAL plus summary and media payload.
        inst = self.dev_lead_home / "daily-bugs"
        (inst / "reports").mkdir(parents=True, exist_ok=True)
        conn = core.open_db(self.dev_lead_home)
        try:
            core.upsert_instance(
                conn, self.dev_lead_home, "daily-bugs",
                header="> 🐱：测试猫语",
                workspace="/tmp/demo",
                key_decisions=["采用最小改动方案"],
            )
            core.claim_owner(conn, self.dev_lead_home, "daily-bugs", "conv-demo-0001", harness="antigravity", cwd="/tmp/demo")
            core.create_decision(
                conn, self.dev_lead_home, "daily-bugs", "方案 A vs 方案 B（推荐 A）",
                decision_id="P1",
                body="两套修复路径在改动面与回归风险上存在差异，请拍板",
                allow_freeform=True,
            )
            core.create_task(conn, self.dev_lead_home, "daily-bugs", "修复边界空指针", code="T1")
        finally:
            conn.close()
        (inst / "reports" / "T1-1.summary.md").write_text("结论：已验证通过\n", encoding="utf-8")
        self.media_bytes = bytes(range(256)) * 16  # 4096 bytes
        self.media_file = inst / "reports" / "demo-clip.mp4"
        self.media_file.write_bytes(self.media_bytes)

        # Create a mock ANTIGRAVITY_AGENTAPI_EXE script to verify exact CLI arguments & env.
        self.mock_log = self.root / "mock-agentapi.jsonl"
        self.mock_exe = self.root / "mock-language-server.py"
        self.mock_exe.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            f"log_path = {str(self.mock_log)!r}\n"
            "args = sys.argv[1:]\n"
            "with open(log_path, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'args': args, 'project_id': os.environ.get('ANTIGRAVITY_PROJECT_ID', '')}) + '\\n')\n"
            "if len(args) >= 2 and args[0] == 'agentapi' and args[1] == 'get-conversation-metadata':\n"
            "    print(json.dumps({'response': {'conversationMetadata': {'metadata': {'projectId': 'proj-mock-777'}}}}))\n"
            "    sys.exit(0)\n"
            "if len(args) >= 2 and args[0] == 'agentapi' and args[1] == 'send-message':\n"
            "    print(json.dumps({'response': {'delivered': True}}))\n"
            "    sys.exit(0)\n"
            "print(json.dumps({'error': 'unexpected invocation'}))\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        self.mock_exe.chmod(self.mock_exe.stat().st_mode | stat.S_IXUSR)
        mock_exe_bin = self.mock_exe
        if os.name == "nt":
            mock_cmd = self.root / "mock-language-server.cmd"
            mock_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{self.mock_exe}" %*\r\n', encoding="utf-8")
            mock_exe_bin = mock_cmd

        self.port = _pick_free_port()
        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(self.dev_lead_home)
        env["ANTIGRAVITY_SIDECAR_WEB_PORT"] = str(self.port)
        env["ANTIGRAVITY_SIDECAR_UI_TOKEN"] = self.token
        env["ANTIGRAVITY_AGENTAPI_EXE"] = str(mock_exe_bin)
        env["ANTIGRAVITY_LS_ADDRESS"] = "127.0.0.1:9999"
        env["ANTIGRAVITY_CSRF_TOKEN"] = "mock-csrf"

        self.proc = subprocess.Popen(
            ["node", str(SERVER_PATH)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.panel_url = self._wait_for_panel_url()

    def tearDown(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        self.tmp.cleanup()

    def _wait_for_panel_url(self) -> str:
        panel_url_file = self.dev_lead_home / ".panel-url"
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if panel_url_file.is_file():
                url = panel_url_file.read_text(encoding="utf-8").strip()
                if url.startswith("http://127.0.0.1:"):
                    return url
            if self.proc.poll() is not None:
                stderr = self.proc.stderr.read() if self.proc.stderr else ""
                raise RuntimeError(f"server.mjs exited early ({self.proc.returncode}): {stderr}")
            time.sleep(0.05)
        raise TimeoutError("Timed out waiting for .panel-url")

    def test_health_token_state_range_and_decide(self) -> None:
        # 1. /health accessible without token on the exact host-assigned port; .panel-url includes token & 0600 mode
        expected_panel_url = f"http://127.0.0.1:{self.port}/?token={self.token}"
        self.assertEqual(self.panel_url, expected_panel_url)
        if os.name != "nt":
            panel_url_mode = stat.S_IMODE((self.dev_lead_home / ".panel-url").stat().st_mode)
            self.assertEqual(panel_url_mode, 0o600)
        base_url = f"http://127.0.0.1:{self.port}"
        status, _, body = _http_request(f"{base_url}/health")
        self.assertEqual(status, 200)
        health = json.loads(body)
        self.assertTrue(health["ok"])
        self.assertEqual(health["port"], self.port)
        self.assertTrue(health["tokenRequired"])

        # 2. Root HTML, /preload.js, /boot-guard.js & /app.bundle.js accessible without token (zero inline/module scripts)
        status_html, hdrs_html, body_html = _http_request(f"{base_url}/")
        self.assertEqual(status_html, 200)
        self.assertIn("text/html", hdrs_html.get("content-type", ""))
        self.assertIn(b"/preload.js", body_html)
        self.assertIn(b"/boot-guard.js", body_html)
        self.assertIn(b"/app.bundle.js", body_html)
        html_text = body_html.decode("utf-8")
        self.assertNotRegex(html_text, r'type\s*=\s*["\']module["\']')
        inline_scripts = [
            m for m in re.finditer(r"<script\b([^>]*)>([\s\S]*?)</script>", html_text, re.IGNORECASE)
            if "src=" not in m.group(1) or m.group(2).strip()
        ]
        self.assertEqual(inline_scripts, [], "index.html must not contain inline scripts")

        status_pre, _, body_pre = _http_request(f"{base_url}/preload.js")
        self.assertEqual(status_pre, 200)
        self.assertIn(b"window.sidecar", body_pre)

        status_guard, hdrs_guard, body_guard = _http_request(f"{base_url}/boot-guard.js")
        self.assertEqual(status_guard, 200)
        self.assertIn("application/javascript", hdrs_guard.get("content-type", ""))
        self.assertIn(b"__DEV_LEAD_PANEL_BOOTED__", body_guard)

        status_bundle, hdrs_bundle, body_bundle = _http_request(f"{base_url}/app.bundle.js")
        self.assertEqual(status_bundle, 200)
        self.assertIn("application/javascript", hdrs_bundle.get("content-type", ""))
        self.assertIn(b"__devLeadRequire", body_bundle)

        # 3. Protected GET /api/state fails 401 without token or with wrong token
        status_no_tok, _, _ = _http_request(f"{base_url}/api/state?conversationId=conv-demo-0001")
        self.assertEqual(status_no_tok, 401)
        status_bad_tok, _, _ = _http_request(
            f"{base_url}/api/state?conversationId=conv-demo-0001",
            headers={"X-Sidecar-Token": "wrong-token"},
        )
        self.assertEqual(status_bad_tok, 401)

        # 4. Protected GET /api/state succeeds with valid header token & matches instance
        status_ok, _, state_body = _http_request(
            f"{base_url}/api/state?conversationId=conv-demo-0001",
            headers={"X-Sidecar-Token": self.token},
        )
        self.assertEqual(status_ok, 200)
        state = json.loads(state_body)
        self.assertEqual(state["matchedInstance"], "daily-bugs")
        self.assertEqual(state["matchSource"], "owner")
        self.assertEqual(state["state"]["pendingDecisions"], ["P1：方案 A vs 方案 B（推荐 A）"])

        # 5. Protected POST /api/decide fails 401 without token
        payload = json.dumps({"conversationId": "conv-demo-0001", "message": "选方案 A"}).encode("utf-8")
        status_post_no_tok, _, _ = _http_request(
            f"{base_url}/api/decide",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=payload,
        )
        self.assertEqual(status_post_no_tok, 401)

        # 6. Protected POST /api/decide succeeds with token, calls agentapi --as-user & resolves projectId
        status_post_ok, _, post_body = _http_request(
            f"{base_url}/api/decide",
            method="POST",
            headers={"Content-Type": "application/json", "X-Sidecar-Token": self.token},
            body=payload,
        )
        self.assertEqual(status_post_ok, 200)
        decide_res = json.loads(post_body)
        self.assertTrue(decide_res["ok"])
        self.assertEqual(decide_res["projectId"], "proj-mock-777")

        calls = [json.loads(line) for line in self.mock_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["args"], ["agentapi", "get-conversation-metadata", "conv-demo-0001"])
        self.assertEqual(calls[1]["args"], ["agentapi", "send-message", "--as-user", "conv-demo-0001", "选方案 A"])
        self.assertEqual(calls[1]["project_id"], "proj-mock-777")

        # 7. GET /api/file with Range header returns 206 Partial Content
        rel_media = "reports/demo-clip.mp4"
        status_206, hdrs_206, chunk = _http_request(
            f"{base_url}/api/file?lead=daily-bugs&path={rel_media}&token={self.token}",
            headers={"Range": "bytes=100-199"},
        )
        self.assertEqual(status_206, 206)
        self.assertEqual(hdrs_206.get("accept-ranges"), "bytes")
        self.assertEqual(hdrs_206.get("content-range"), f"bytes 100-199/{len(self.media_bytes)}")
        self.assertEqual(hdrs_206.get("content-length"), "100")
        self.assertEqual(hdrs_206.get("content-type"), "video/mp4")
        self.assertEqual(chunk, self.media_bytes[100:200])

        # 8. Out-of-bounds Range returns 416
        status_416, hdrs_416, _ = _http_request(
            f"{base_url}/api/file?lead=daily-bugs&path={rel_media}",
            headers={"X-Sidecar-Token": self.token, "Range": "bytes=99999-100000"},
        )
        self.assertEqual(status_416, 416)
        self.assertEqual(hdrs_416.get("content-range"), f"bytes */{len(self.media_bytes)}")

        # 9. Path traversal, dotfiles, and non-whitelisted files (state.md) are blocked on /api/file (403); legacy /api/media is gone (404)
        for blocked in ("../../etc/passwd", "../.panel-url", "state.md"):
            status_blk, _, _ = _http_request(
                f"{base_url}/api/file?lead=daily-bugs&path={blocked}",
                headers={"X-Sidecar-Token": self.token},
            )
            self.assertEqual(status_blk, 403, f"/api/file must block {blocked}")
        status_legacy, _, _ = _http_request(
            f"{base_url}/api/media?path=daily-bugs/{rel_media}",
            headers={"X-Sidecar-Token": self.token},
        )
        self.assertEqual(status_legacy, 404, "legacy /api/media endpoint should be removed")

        # 10. Graceful shutdown cleans up .panel-url (POSIX SIGTERM; Windows TerminateProcess cannot be caught)
        self.proc.terminate()
        self.proc.wait(timeout=5)
        if os.name != "nt":
            self.assertFalse((self.dev_lead_home / ".panel-url").exists())


@unittest.skipIf(
    os.name == "nt",
    "Unix bash installer/launcher scripts (.sh) run on POSIX; cross-platform installer.py tested in test_cross_platform_matrix.py",
)
class InstallUninstallSandboxTest(unittest.TestCase):
    def test_idempotent_install_and_clean_uninstall_preserve_siblings_and_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            cfg = fake_home / ".gemini" / "config"
            (cfg / "plugins" / "other-plugin").mkdir(parents=True, exist_ok=True)
            (cfg / "plugins" / "other-plugin" / "plugin.json").write_text('{"name":"other-plugin"}\n', encoding="utf-8")
            (cfg / "hooks.json").write_text(
                json.dumps({"other-hook": {"PreInvocation": [{"type": "command", "command": "/bin/true"}]}}, indent=2)
                + "\n",
                encoding="utf-8",
            )
            user_data = fake_home / ".local" / "share" / "dev-lead" / "my-proj" / "state.md"
            user_data.parent.mkdir(parents=True, exist_ok=True)
            user_data.write_text("# my-proj\n", encoding="utf-8")

            # Only pre-create .claude and .cursor; .codebuddy and .codex should NOT be polluted by default.
            (fake_home / ".claude").mkdir(parents=True, exist_ok=True)
            (fake_home / ".cursor").mkdir(parents=True, exist_ok=True)

            env = dict(os.environ)
            env["HOME"] = str(fake_home)
            env.pop("ANTIGRAVITY_CONFIG_DIR", None)
            env.pop("CLAUDE_CONFIG_DIR", None)
            env.pop("CODEX_HOME", None)
            env.pop("DEV_LEAD_HOME", None)
            env.pop("DEV_LEAD_SKILL_DIR", None)
            env.pop("DEV_LEAD_LINK_ALL_CLIENTS", None)
            env.pop("DEV_LEAD_LINK_PLUGIN", None)
            env.pop("DEV_LEAD_HARNESS", None)

            # Run default install.sh twice (idempotency check)
            for _ in range(2):
                subprocess.run(["bash", str(INSTALL_SH)], env=env, check=True, capture_output=True, text=True)

            agents_skill = fake_home / ".agents" / "skills" / "dev-lead"
            self.assertTrue(agents_skill.is_symlink())
            self.assertEqual(agents_skill.resolve(), (REPO_ROOT / "skills" / "dev-lead").resolve())
            self.assertTrue((agents_skill / "SKILL.md").is_file())

            for existing_client in (".claude", ".cursor"):
                client_link = fake_home / existing_client / "skills" / "dev-lead"
                self.assertTrue(client_link.is_symlink())
                self.assertEqual(client_link.resolve(), (REPO_ROOT / "skills" / "dev-lead").resolve())
            for absent_client in (".codebuddy", ".codex"):
                self.assertFalse((fake_home / absent_client).exists())

            plugin_dst = cfg / "plugins" / "dev-lead-panel"
            self.assertTrue((plugin_dst / "plugin.json").is_file())
            self.assertFalse(plugin_dst.is_symlink())
            self.assertTrue((plugin_dst / "sidecars" / "panel" / "sidecar.json").is_file())
            self.assertTrue((plugin_dst / "sidecars" / "panel" / "lib" / "http" / "router.mjs").is_file())
            self.assertTrue((plugin_dst / "sidecars" / "panel" / "client" / "store.js").is_file())
            self.assertTrue((cfg / "plugins" / "other-plugin" / "plugin.json").is_file())

            hooks_after_install = json.loads((cfg / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("other-hook", hooks_after_install)
            self.assertIn("dev-lead", hooks_after_install)
            self.assertEqual(
                hooks_after_install["dev-lead"]["PreInvocation"][0]["command"],
                str(REPO_ROOT / "hooks" / "dev-lead-hook.py"),
            )

            # Installed hook script works directly when invoked via stdin/stdout
            hook_proc = subprocess.run(
                [hooks_after_install["dev-lead"]["PreInvocation"][0]["command"]],
                input="{}",
                text=True,
                capture_output=True,
                env=env,
                check=True,
            )
            self.assertEqual(json.loads(hook_proc.stdout), {})

            # Test --all-clients and --link-plugin flags
            subprocess.run(
                ["bash", str(INSTALL_SH), "--all-clients", "--link-plugin"],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            for client in (".claude", ".codebuddy", ".cursor", ".codex"):
                client_link = fake_home / client / "skills" / "dev-lead"
                self.assertTrue(client_link.is_symlink())
                self.assertEqual(client_link.resolve(), (REPO_ROOT / "skills" / "dev-lead").resolve())
            self.assertTrue(plugin_dst.is_symlink())
            self.assertEqual(plugin_dst.resolve(), (REPO_ROOT / "plugins" / "dev-lead-panel").resolve())

            # Run uninstall.sh twice (idempotency check)
            for _ in range(2):
                subprocess.run(["bash", str(UNINSTALL_SH)], env=env, check=True, capture_output=True, text=True)

            self.assertFalse(agents_skill.exists() or agents_skill.is_symlink())
            for client in (".claude", ".codebuddy", ".cursor", ".codex"):
                client_link = fake_home / client / "skills" / "dev-lead"
                self.assertFalse(client_link.exists() or client_link.is_symlink())
            self.assertFalse(plugin_dst.exists() or plugin_dst.is_symlink())
            self.assertTrue((REPO_ROOT / "plugins" / "dev-lead-panel" / "plugin.json").is_file())
            self.assertTrue((cfg / "plugins" / "other-plugin" / "plugin.json").is_file())
            self.assertTrue(user_data.is_file())
            self.assertTrue((REPO_ROOT / "hooks" / "dev-lead-hook.py").is_file())

            hooks_after_uninstall = json.loads((cfg / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("other-hook", hooks_after_uninstall)
            self.assertNotIn("dev-lead", hooks_after_uninstall)

    @staticmethod
    def _clean_sandbox_env(fake_home: Path) -> dict[str, str]:
        env = dict(os.environ)
        env["HOME"] = str(fake_home)
        for key in (
            "ANTIGRAVITY_CONFIG_DIR",
            "DEV_LEAD_HOME",
            "DEV_LEAD_SKILL_DIR",
            "DEV_LEAD_LINK_ALL_CLIENTS",
            "DEV_LEAD_LINK_PLUGIN",
            "DEV_LEAD_HARNESS",
            "DEV_LEAD_PANEL_PORT",
            "DEV_LEAD_NO_RELOAD_SIDECAR",
            "DEV_LEAD_FORCE_RELOAD_SIDECAR",
            "ANTIGRAVITY_SIDECAR_WEB_PORT",
            "ANTIGRAVITY_SIDECAR_UI_TOKEN",
        ):
            env.pop(key, None)
        return env

    @staticmethod
    def _extract_claude_commands(entries: list) -> list[str]:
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

    def test_multi_harness_non_destructive_idempotent_install_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            env = self._clean_sandbox_env(fake_home)

            # Seed pre-existing user configs in all 4 harness directories + persistent state data.
            agy_hooks = fake_home / ".gemini" / "config" / "hooks.json"
            agy_hooks.parent.mkdir(parents=True, exist_ok=True)
            agy_hooks.write_text(
                json.dumps(
                    {"other-agy-hook": {"PreInvocation": [{"type": "command", "command": "/bin/agy-user"}]}},
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            claude_settings = fake_home / ".claude" / "settings.json"
            claude_settings.parent.mkdir(parents=True, exist_ok=True)
            claude_settings.write_text(
                json.dumps(
                    {
                        "model": "claude-opus-4-6",
                        "permissions": {"allow": ["Bash(git status)"]},
                        "hooks": {
                            "UserPromptSubmit": [
                                {"hooks": [{"type": "command", "command": "/usr/local/bin/claude-user-prompt"}]}
                            ],
                            "SessionStart": [
                                {
                                    "matcher": "startup",
                                    "hooks": [{"type": "command", "command": "/usr/local/bin/claude-user-start"}],
                                }
                            ],
                            "PreToolUse": [
                                {
                                    "matcher": "Bash",
                                    "hooks": [{"type": "command", "command": "/usr/local/bin/claude-bash-guard"}],
                                },
                                {
                                    "matcher": "*",
                                    "hooks": [
                                        {"type": "command", "command": "/usr/local/bin/claude-mixed-user"},
                                        {"type": "command", "command": "/stale/path/dev-lead-hook.py --harness claude"},
                                    ],
                                },
                            ],
                            "PostToolUse": [
                                {"matcher": "*", "hooks": [{"type": "command", "command": "/usr/local/bin/claude-post"}]}
                            ],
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
                        "customCursorKey": "preserve-me",
                        "hooks": {
                            "beforeSubmitPrompt": [
                                {"command": "/usr/local/bin/cursor-user-prompt"},
                                {"command": "/stale/path/dev-lead-hook.py --harness cursor"},
                            ],
                            "preToolUse": [{"command": "/usr/local/bin/cursor-user-tool"}],
                            "afterFileEdit": [{"command": "/usr/local/bin/cursor-fmt"}],
                        },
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
                        "user-codex-hook": {"keep": True},
                        "dev-lead": {
                            "UserPromptSubmit": [
                                {"type": "command", "command": "/stale/path/dev-lead-hook.py --harness codex", "timeout": 5}
                            ]
                        },
                        "hooks": {
                            "PreToolUse": [
                                {"matcher": "Bash", "hooks": [{"type": "command", "command": "/usr/local/bin/codex-audit"}]}
                            ]
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            user_state = fake_home / ".local" / "share" / "dev-lead" / "alpha" / "state.md"
            user_state.parent.mkdir(parents=True, exist_ok=True)
            user_state.write_text("# alpha\n", encoding="utf-8")

            # Run default install.sh twice -> auto-detects all 4 harnesses, idempotent, zero duplicates.
            for _ in range(2):
                subprocess.run(["bash", str(INSTALL_SH)], env=env, check=True, capture_output=True, text=True)

            expected_claude_cmd = f"{shlex.quote(str(HOOK_SRC))} --harness claude"
            expected_cursor_cmd = f"{shlex.quote(str(HOOK_SRC))} --harness cursor"
            expected_codex_cmd = f"{shlex.quote(str(HOOK_SRC))} --harness codex"

            # 1) Antigravity hooks.json
            agy_data = json.loads(agy_hooks.read_text(encoding="utf-8"))
            self.assertIn("other-agy-hook", agy_data)
            self.assertEqual(agy_data["dev-lead"]["PreInvocation"][0]["command"], str(HOOK_SRC))
            self.assertEqual(
                agy_data["dev-lead"]["PreToolUse"][0]["matcher"],
                "^(run_command|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content|delete_file|move_file|rename_file|apply_patch|invoke_subagent|send_message|manage_subagents)$",
            )

            # 2) Claude Code settings.json
            claude_data = json.loads(claude_settings.read_text(encoding="utf-8"))
            self.assertEqual(claude_data["model"], "claude-opus-4-6")
            self.assertEqual(claude_data["permissions"], {"allow": ["Bash(git status)"]})
            self.assertEqual(
                self._extract_claude_commands(claude_data["hooks"]["PostToolUse"]),
                ["/usr/local/bin/claude-post"],
            )
            for ev, expected_user_cmds in (
                ("UserPromptSubmit", ["/usr/local/bin/claude-user-prompt"]),
                ("SessionStart", ["/usr/local/bin/claude-user-start"]),
                ("PreToolUse", ["/usr/local/bin/claude-bash-guard", "/usr/local/bin/claude-mixed-user"]),
            ):
                cmds = self._extract_claude_commands(claude_data["hooks"][ev])
                for user_cmd in expected_user_cmds:
                    self.assertIn(user_cmd, cmds)
                dl_cmds = [c for c in cmds if "dev-lead-hook.py" in c]
                self.assertEqual(dl_cmds, [expected_claude_cmd], f"Expected single idempotent entry in Claude {ev}")
            claude_pre_dl = [
                item for item in claude_data["hooks"]["PreToolUse"]
                if isinstance(item, dict) and any("dev-lead-hook.py" in str(sub.get("command", "")) for sub in (item.get("hooks") or []))
            ]
            self.assertEqual(len(claude_pre_dl), 1)
            self.assertEqual(claude_pre_dl[0]["matcher"], "^(Bash|Write|Edit|MultiEdit|NotebookEdit|Task|Agent|SendMessage)$")

            # 3) Cursor hooks.json
            cursor_data = json.loads(cursor_hooks.read_text(encoding="utf-8"))
            self.assertEqual(cursor_data["version"], 1)
            self.assertEqual(cursor_data["customCursorKey"], "preserve-me")
            self.assertEqual(cursor_data["hooks"]["afterFileEdit"], [{"command": "/usr/local/bin/cursor-fmt"}])
            for ev, user_cmd in (
                ("beforeSubmitPrompt", "/usr/local/bin/cursor-user-prompt"),
                ("sessionStart", None),
                ("preToolUse", "/usr/local/bin/cursor-user-tool"),
            ):
                entries = cursor_data["hooks"][ev]
                cmds = [e["command"] for e in entries if isinstance(e, dict) and "command" in e]
                if user_cmd is not None:
                    self.assertIn(user_cmd, cmds)
                dl_cmds = [c for c in cmds if "dev-lead-hook.py" in c]
                self.assertEqual(dl_cmds, [expected_cursor_cmd], f"Expected single idempotent entry in Cursor {ev}")

            # 4) Codex hooks.json (settings_hooks_array + legacy "dev-lead" key smoothly stripped)
            codex_data = json.loads(codex_hooks.read_text(encoding="utf-8"))
            self.assertEqual(codex_data["user-codex-hook"], {"keep": True})
            self.assertNotIn("dev-lead", codex_data)
            self.assertIn("/usr/local/bin/codex-audit", self._extract_claude_commands(codex_data["hooks"]["PreToolUse"]))
            for ev in ("UserPromptSubmit", "SessionStart", "PreToolUse"):
                dl_cmds = [c for c in self._extract_claude_commands(codex_data["hooks"][ev]) if "dev-lead-hook.py" in c]
                self.assertEqual(dl_cmds, [expected_codex_cmd], f"Expected single idempotent entry in Codex {ev}")
            self.assertEqual(codex_data["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"], expected_codex_cmd)
            self.assertEqual(codex_data["hooks"]["SessionStart"][0]["matcher"], "compact")
            codex_pre_dl = [
                item for item in codex_data["hooks"]["PreToolUse"]
                if isinstance(item, dict) and any("dev-lead-hook.py" in str(sub.get("command", "")) for sub in (item.get("hooks") or []))
            ]
            self.assertEqual(len(codex_pre_dl), 1)
            self.assertEqual(
                codex_pre_dl[0]["matcher"],
                "^(Bash|exec_command|unified_exec|shell|apply_patch|write_file|edit_file|spawn_agent|send_input)$",
            )

            # 5) .install-meta.json records harnesses list cleanly
            meta_path = fake_home / ".local" / "share" / "dev-lead" / ".install-meta.json"
            self.assertEqual(stat.S_IMODE(meta_path.stat().st_mode), 0o600)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["harnesses"], ["antigravity", "claude", "cursor", "codex"])

            # 6) Every registered external command executes cleanly with stdin/stdout contract
            for cmd_str in (expected_claude_cmd, expected_cursor_cmd, expected_codex_cmd):
                proc = subprocess.run(
                    shlex.split(cmd_str),
                    input="{}",
                    text=True,
                    capture_output=True,
                    env=env,
                    check=True,
                )
                self.assertEqual(json.loads(proc.stdout), {})

            # Run uninstall.sh twice -> removes ONLY dev-lead entries, preserves all user configs & data.
            for _ in range(2):
                subprocess.run(["bash", str(UNINSTALL_SH)], env=env, check=True, capture_output=True, text=True)

            agy_after = json.loads(agy_hooks.read_text(encoding="utf-8"))
            self.assertIn("other-agy-hook", agy_after)
            self.assertNotIn("dev-lead", agy_after)

            claude_after = json.loads(claude_settings.read_text(encoding="utf-8"))
            self.assertEqual(claude_after["model"], "claude-opus-4-6")
            self.assertEqual(claude_after["permissions"], {"allow": ["Bash(git status)"]})
            self.assertNotIn("dev-lead-hook.py", claude_settings.read_text(encoding="utf-8"))
            self.assertEqual(
                self._extract_claude_commands(claude_after["hooks"]["UserPromptSubmit"]),
                ["/usr/local/bin/claude-user-prompt"],
            )
            self.assertEqual(
                self._extract_claude_commands(claude_after["hooks"]["SessionStart"]),
                ["/usr/local/bin/claude-user-start"],
            )
            self.assertEqual(
                self._extract_claude_commands(claude_after["hooks"]["PreToolUse"]),
                ["/usr/local/bin/claude-bash-guard", "/usr/local/bin/claude-mixed-user"],
            )
            self.assertEqual(
                self._extract_claude_commands(claude_after["hooks"]["PostToolUse"]),
                ["/usr/local/bin/claude-post"],
            )

            cursor_after = json.loads(cursor_hooks.read_text(encoding="utf-8"))
            self.assertEqual(cursor_after["version"], 1)
            self.assertEqual(cursor_after["customCursorKey"], "preserve-me")
            self.assertNotIn("dev-lead-hook.py", cursor_hooks.read_text(encoding="utf-8"))
            self.assertEqual(
                cursor_after["hooks"]["beforeSubmitPrompt"], [{"command": "/usr/local/bin/cursor-user-prompt"}]
            )
            self.assertNotIn("sessionStart", cursor_after["hooks"])
            self.assertEqual(cursor_after["hooks"]["preToolUse"], [{"command": "/usr/local/bin/cursor-user-tool"}])
            self.assertEqual(cursor_after["hooks"]["afterFileEdit"], [{"command": "/usr/local/bin/cursor-fmt"}])

            codex_after = json.loads(codex_hooks.read_text(encoding="utf-8"))
            self.assertEqual(codex_after["user-codex-hook"], {"keep": True})
            self.assertNotIn("dev-lead", codex_after)
            self.assertNotIn("dev-lead-hook.py", codex_hooks.read_text(encoding="utf-8"))
            self.assertEqual(
                self._extract_claude_commands(codex_after["hooks"]["PreToolUse"]),
                ["/usr/local/bin/codex-audit"],
            )

            # Skill symlinks removed; user state data preserved.
            self.assertFalse((fake_home / ".agents" / "skills" / "dev-lead").exists())
            for client in (".claude", ".cursor", ".codex"):
                link = fake_home / client / "skills" / "dev-lead"
                self.assertFalse(link.exists() or link.is_symlink())
            self.assertTrue(user_state.is_file())
            self.assertEqual(user_state.read_text(encoding="utf-8"), "# alpha\n")

    def test_explicit_harness_claude_cursor_exact_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            env = self._clean_sandbox_env(fake_home)

            # Pre-seed .codex and .gemini/config so we prove --harness claude,cursor does NOT touch them.
            codex_hooks = fake_home / ".codex" / "hooks.json"
            codex_hooks.parent.mkdir(parents=True, exist_ok=True)
            codex_orig = json.dumps({"other-codex": {"PreToolUse": []}}, indent=2) + "\n"
            codex_hooks.write_text(codex_orig, encoding="utf-8")

            agy_hooks = fake_home / ".gemini" / "config" / "hooks.json"
            agy_hooks.parent.mkdir(parents=True, exist_ok=True)
            agy_orig = json.dumps({"other-agy": {"PreInvocation": []}}, indent=2) + "\n"
            agy_hooks.write_text(agy_orig, encoding="utf-8")

            # Run --harness claude,cursor twice (even though ~/.claude and ~/.cursor do not exist yet).
            for _ in range(2):
                subprocess.run(
                    ["bash", str(INSTALL_SH), "--harness", "claude,cursor"],
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )

            # Canonical skill + claude & cursor skills and hooks installed.
            self.assertTrue((fake_home / ".agents" / "skills" / "dev-lead").is_symlink())
            for client in (".claude", ".cursor"):
                link = fake_home / client / "skills" / "dev-lead"
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.resolve(), (REPO_ROOT / "skills" / "dev-lead").resolve())

            claude_data = json.loads((fake_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            for ev in ("UserPromptSubmit", "SessionStart", "PreToolUse"):
                cmds = self._extract_claude_commands(claude_data["hooks"][ev])
                self.assertEqual(cmds, [f"{shlex.quote(str(HOOK_SRC))} --harness claude"])

            cursor_data = json.loads((fake_home / ".cursor" / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(cursor_data["version"], 1)
            for ev in ("beforeSubmitPrompt", "sessionStart", "preToolUse"):
                self.assertEqual(
                    cursor_data["hooks"][ev],
                    [{"command": f"{shlex.quote(str(HOOK_SRC))} --harness cursor"}],
                )

            # Codex and Antigravity MUST remain untouched!
            self.assertEqual(codex_hooks.read_text(encoding="utf-8"), codex_orig)
            self.assertFalse((fake_home / ".codex" / "skills" / "dev-lead").exists())
            self.assertEqual(agy_hooks.read_text(encoding="utf-8"), agy_orig)
            self.assertFalse((fake_home / ".gemini" / "config" / "plugins" / "dev-lead-panel").exists())

            # Metadata records exact selected harnesses.
            meta_path = fake_home / ".local" / "share" / "dev-lead" / ".install-meta.json"
            meta = json.loads(meta_path.read_text("utf-8"))
            self.assertEqual(meta["harnesses"], ["claude", "cursor"])
            self.assertFalse(meta["linkAllClients"])

            # update.sh --force-sync reuses harnesses from .install-meta.json without touching codex/antigravity.
            sync_proc = subprocess.run(
                ["bash", str(UPDATE_SH), "--force-sync", "--json"],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            sync_res = json.loads(sync_proc.stdout)
            self.assertTrue(sync_res["ok"])
            self.assertEqual(sync_res["status"], "synced_local")
            self.assertEqual(codex_hooks.read_text(encoding="utf-8"), codex_orig)
            self.assertEqual(agy_hooks.read_text(encoding="utf-8"), agy_orig)
            self.assertFalse((fake_home / ".gemini" / "config" / "plugins" / "dev-lead-panel").exists())
            meta_after_sync = json.loads(meta_path.read_text("utf-8"))
            self.assertEqual(meta_after_sync["harnesses"], ["claude", "cursor"])

            # update.sh --apply --json outputs clean structured JSON (even on feature branch -> skipped_branch).
            apply_proc = subprocess.run(
                ["bash", str(UPDATE_SH), "--apply", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(apply_proc.returncode, 0, apply_proc.stderr)
            apply_res = json.loads(apply_proc.stdout)
            self.assertIn("status", apply_res)
            self.assertIn("repoDir", apply_res)

            # Conflicting flags --check + --apply fail cleanly with exit code 2.
            conflict = subprocess.run(
                ["bash", str(UPDATE_SH), "--check", "--apply", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(conflict.returncode, 2)

            # Invalid harness value fails cleanly with exit code 2.
            bad = subprocess.run(
                ["bash", str(INSTALL_SH), "--harness", "not-a-harness"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bad.returncode, 2)

    def test_shell_scripts_syntax_and_executable(self) -> None:
        self.assertTrue(os.access(PANEL_LAUNCHER_SH, os.X_OK), "scripts/dev-lead-panel.sh must be executable")
        subprocess.run(
            ["bash", "-n", str(INSTALL_SH), str(UNINSTALL_SH), str(UPDATE_SH), str(PANEL_LAUNCHER_SH)],
            check=True,
            capture_output=True,
            text=True,
        )
        # Deleted legacy monoliths must stay gone and unreferenced by shell scripts.
        self.assertFalse((REPO_ROOT / "hooks" / "harness_adapters.py").exists())
        self.assertFalse((REPO_ROOT / "hooks" / "registry.py").exists())
        self.assertTrue((REPO_ROOT / "plugins" / "harnesses" / "registry.py").is_file())
        for script_path in (INSTALL_SH, UNINSTALL_SH, UPDATE_SH):
            text = script_path.read_text(encoding="utf-8")
            self.assertNotIn("harness_adapters.py", text)
            self.assertNotIn("hooks/registry.py", text)

    def test_standalone_panel_launcher_foreground_and_background(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            dev_lead_home = root / "dev-lead-home"
            env = self._clean_sandbox_env(root)
            env["DEV_LEAD_HOME"] = str(dev_lead_home)

            # 1) --help succeeds and documents expected flags.
            help_res = subprocess.run(
                [str(PANEL_LAUNCHER_SH), "--help"],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            for flag in ("--port", "--open", "--print-url"):
                self.assertIn(flag, help_res.stdout)

            # 2) Invalid port exits with status 2.
            bad_port = subprocess.run(
                [str(PANEL_LAUNCHER_SH), "--port", "99999"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bad_port.returncode, 2)

            # 3) Foreground launch with auto-generated 24-byte hex token & random free port via --print-url.
            fg_proc = subprocess.Popen(
                [str(PANEL_LAUNCHER_SH), "--print-url"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert fg_proc.stdout is not None
                url_line = fg_proc.stdout.readline().strip()
                self.assertTrue(url_line.startswith("http://127.0.0.1:"), f"Unexpected URL line: {url_line!r}")
                parsed = urllib.parse.urlparse(url_line)
                qs = urllib.parse.parse_qs(parsed.query)
                token = qs.get("token", [""])[0]
                self.assertRegex(token, r"^[0-9a-f]{48}$")
                self.assertEqual((dev_lead_home / ".panel-url").read_text(encoding="utf-8").strip(), url_line)
                self.assertEqual(stat.S_IMODE((dev_lead_home / ".panel-url").stat().st_mode), 0o600)

                base_url = f"http://127.0.0.1:{parsed.port}"
                st_health, _, health_body = _http_request(f"{base_url}/health")
                self.assertEqual(st_health, 200)
                self.assertTrue(json.loads(health_body)["ok"])

                st_unauth, _, _ = _http_request(f"{base_url}/api/state")
                self.assertEqual(st_unauth, 401)
                st_auth, _, _ = _http_request(f"{base_url}/api/state", headers={"X-Sidecar-Token": token})
                self.assertEqual(st_auth, 200)
            finally:
                if fg_proc.poll() is None:
                    fg_proc.terminate()
                    try:
                        fg_proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        fg_proc.kill()
                        fg_proc.wait(timeout=5)
                if fg_proc.stdout:
                    fg_proc.stdout.close()
                if fg_proc.stderr:
                    fg_proc.stderr.close()

            self.assertFalse((dev_lead_home / ".panel-url").exists())

            # 4) Background launch with explicit --port, --print-url, and --open (using mock opener on PATH).
            mock_bin = root / "mock-bin"
            mock_bin.mkdir(parents=True, exist_ok=True)
            opened_record = root / "opened-url.txt"
            for opener_name in ("xdg-open", "open"):
                opener = mock_bin / opener_name
                opener.write_text(
                    f'#!/usr/bin/env bash\nprintf "%s\\n" "$1" > {shlex.quote(str(opened_record))}\n',
                    encoding="utf-8",
                )
                opener.chmod(0o755)

            bg_port = _pick_free_port()
            bg_env = dict(env)
            bg_env["PATH"] = f"{mock_bin}:{os.environ.get('PATH', '')}"
            bg_pid: int | None = None
            try:
                bg_res = subprocess.run(
                    [str(PANEL_LAUNCHER_SH), "--background", "--port", str(bg_port), "--print-url", "--open"],
                    env=bg_env,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                bg_url = bg_res.stdout.strip()
                self.assertTrue(bg_url.startswith(f"http://127.0.0.1:{bg_port}/?token="))
                bg_token = urllib.parse.parse_qs(urllib.parse.urlparse(bg_url).query)["token"][0]
                self.assertRegex(bg_token, r"^[0-9a-f]{48}$")

                pid_file = dev_lead_home / ".panel-standalone.pid"
                self.assertTrue(pid_file.is_file())
                bg_pid = int(pid_file.read_text(encoding="utf-8").strip())

                # Wait briefly for background mock opener to write opened_record.
                deadline = time.time() + 3.0
                while time.time() < deadline and not opened_record.is_file():
                    time.sleep(0.05)
                self.assertTrue(opened_record.is_file(), "--open should invoke platform opener with .panel-url")
                self.assertEqual(opened_record.read_text(encoding="utf-8").strip(), bg_url)

                st_bg, _, bg_body = _http_request(f"http://127.0.0.1:{bg_port}/health")
                self.assertEqual(st_bg, 200)
                self.assertEqual(json.loads(bg_body)["port"], bg_port)
            finally:
                if bg_pid is not None:
                    try:
                        os.kill(bg_pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    deadline = time.time() + 5.0
                    while time.time() < deadline:
                        try:
                            os.kill(bg_pid, 0)
                            time.sleep(0.05)
                        except ProcessLookupError:
                            break
            self.assertFalse((dev_lead_home / ".panel-url").exists())

    def test_manifest_driven_fifth_harness_install_uninstall_and_update_plugin_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            env = self._clean_sandbox_env(fake_home)
            dev_lead_home = fake_home / ".local" / "share" / "dev-lead"

            # Drop a virtual 5th client plugin manifest under $DEV_LEAD_HOME/plugins/ (zero edits to install.sh!).
            ws_plugin_dir = dev_lead_home / "plugins" / "harness-windsurf"
            ws_plugin_dir.mkdir(parents=True, exist_ok=True)
            (ws_plugin_dir / "dev-lead-plugin.json").write_text(
                json.dumps(
                    {
                        "manifestVersion": 1,
                        "id": "local.harness-windsurf",
                        "name": "Windsurf Harness",
                        "version": "1.0.0",
                        "compatibility": {"pluginApiVersion": ">=1.0 <2.0", "requiredCapabilities": ["harness.v1"]},
                        "runtime": {"mode": "declarative"},
                        "contributes": {
                            "harnesses": [
                                {
                                    "harnessId": "windsurf",
                                    "aliases": ["codeium"],
                                    "detectPriority": 15,
                                    "installOrder": 50,
                                    "badge": {"id": "windsurf", "label": "Windsurf", "tone": "windsurf", "show": True},
                                    "transportSpec": {"mode": "inbox_queued", "defaultDelivery": "inbox_queued"},
                                    "installMeta": {
                                        "installOrder": 50,
                                        "defaultSelectedInAuto": False,
                                        "autoDetectDir": "~/.windsurf",
                                        "clientSkillDir": "~/.windsurf",
                                        "sidecarPlugin": False,
                                    },
                                    "hookConfigSpec": {
                                        "configPath": "~/.windsurf/hooks.json",
                                        "format": "keyed_object",
                                        "rootKey": "dev-lead",
                                        "commandTemplate": "{quoted_hook_cmd} --harness windsurf",
                                        "events": {
                                            "beforePrompt": [{"type": "command", "command": "{command}", "timeout": 5}],
                                        },
                                    },
                                }
                            ]
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            # Pre-seed user sibling hook in ~/.windsurf/hooks.json to prove non-destructive merge/removal.
            ws_hooks = fake_home / ".windsurf" / "hooks.json"
            ws_hooks.parent.mkdir(parents=True, exist_ok=True)
            ws_hooks.write_text(json.dumps({"user-ws": {"beforePrompt": []}}, indent=2) + "\n", encoding="utf-8")

            # Install via alias `--harness codeium` twice (idempotent, touches ONLY windsurf!).
            for _ in range(2):
                subprocess.run(
                    ["bash", str(INSTALL_SH), "--harness", "codeium"],
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )

            ws_data = json.loads(ws_hooks.read_text(encoding="utf-8"))
            self.assertIn("user-ws", ws_data)
            self.assertEqual(
                ws_data["dev-lead"]["beforePrompt"][0]["command"],
                f"{shlex.quote(str(HOOK_SRC))} --harness windsurf",
            )
            ws_skill = fake_home / ".windsurf" / "skills" / "dev-lead"
            self.assertTrue(ws_skill.is_symlink())
            self.assertEqual(ws_skill.resolve(), (REPO_ROOT / "skills" / "dev-lead").resolve())
            meta = json.loads((dev_lead_home / ".install-meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["harnesses"], ["windsurf"])

            # update.sh --force-sync refreshes SQLite plugin index idempotently!
            for _ in range(2):
                sync_proc = subprocess.run(
                    ["bash", str(UPDATE_SH), "--force-sync", "--json"],
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                sync_res = json.loads(sync_proc.stdout)
                self.assertTrue(sync_res["ok"])
                self.assertTrue(sync_res["pluginSync"]["ok"])
                self.assertGreaterEqual(sync_res["pluginSync"]["syncedCount"], 5)

            # Uninstall cleanly removes ONLY windsurf's dev-lead entry & symlink while keeping user data/manifest.
            subprocess.run(["bash", str(UNINSTALL_SH)], env=env, check=True, capture_output=True, text=True)
            ws_after = json.loads(ws_hooks.read_text(encoding="utf-8"))
            self.assertIn("user-ws", ws_after)
            self.assertNotIn("dev-lead", ws_after)
            self.assertFalse(ws_skill.exists() or ws_skill.is_symlink())
            self.assertTrue((ws_plugin_dir / "dev-lead-plugin.json").is_file())

    def test_update_sh_plugin_sync_fail_open_does_not_block_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fake_home = root / "home"
            fake_repo = root / "repo"
            dev_lead_home = fake_home / ".local" / "share" / "dev-lead"
            (fake_repo / "skills" / "dev-lead").mkdir(parents=True)
            (fake_repo / "hooks").mkdir(parents=True)
            (fake_repo / "plugins" / "dev-lead-panel" / "sidecars" / "panel").mkdir(parents=True)
            (fake_repo / "core").mkdir(parents=True)

            for src_file in (INSTALL_SH, UPDATE_SH):
                dst = fake_repo / src_file.name
                dst.write_text(src_file.read_text(encoding="utf-8"), encoding="utf-8")
                dst.chmod(0o755)
            (fake_repo / "skills" / "dev-lead" / "SKILL.md").write_text("# test\n", encoding="utf-8")
            (fake_repo / "hooks" / "dev-lead-hook.py").write_text("#!/usr/bin/env python3\nprint('{}')\n", encoding="utf-8")
            (fake_repo / "plugins" / "dev-lead-panel" / "plugin.json").write_text('{"name":"dev-lead-panel","version":"0.5.0"}\n', encoding="utf-8")
            (fake_repo / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "server.mjs").write_text("// stub\n", encoding="utf-8")
            # Deliberately failing core/cli.py to prove update.sh fails open on plugin sync error!
            (fake_repo / "core" / "cli.py").write_text("import sys; sys.stderr.write('simulated sync failure\\n'); sys.exit(1)\n", encoding="utf-8")

            env = self._clean_sandbox_env(fake_home)
            env["DEV_LEAD_HOME"] = str(dev_lead_home)
            subprocess.run(["bash", str(fake_repo / "install.sh")], env=env, check=True, capture_output=True, text=True)

            proc = subprocess.run(
                ["bash", str(fake_repo / "update.sh"), "--force-sync", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            res = json.loads(proc.stdout)
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "synced_local")
            self.assertFalse(res["pluginSync"]["ok"])
            self.assertIn("simulated sync failure", res["pluginSync"]["warning"])

    def test_custom_codex_home_and_claude_config_dir_install_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fake_home = root / "home"
            custom_claude = root / "ext" / "claude-cfg"
            custom_codex = root / "ext" / "codex-cfg"
            fake_home.mkdir(parents=True)
            custom_claude.mkdir(parents=True)
            custom_codex.mkdir(parents=True)

            env = self._clean_sandbox_env(fake_home)
            env["CLAUDE_CONFIG_DIR"] = str(custom_claude)
            env["CODEX_HOME"] = str(custom_codex)

            # Auto-detect must discover custom CLAUDE_CONFIG_DIR and CODEX_HOME without touching ~/.claude or ~/.codex.
            subprocess.run(["bash", str(INSTALL_SH), "--harness", "auto"], env=env, check=True, capture_output=True, text=True)

            claude_cfg = custom_claude / "settings.json"
            codex_cfg = custom_codex / "hooks.json"
            self.assertTrue(claude_cfg.is_file())
            self.assertTrue(codex_cfg.is_file())
            self.assertFalse((fake_home / ".claude").exists())
            self.assertFalse((fake_home / ".codex").exists())

            claude_skill = custom_claude / "skills" / "dev-lead"
            codex_skill = custom_codex / "skills" / "dev-lead"
            self.assertTrue(claude_skill.is_symlink() or claude_skill.is_dir())
            self.assertTrue(codex_skill.is_symlink() or codex_skill.is_dir())
            self.assertEqual(claude_skill.resolve(), (REPO_ROOT / "skills" / "dev-lead").resolve())
            self.assertEqual(codex_skill.resolve(), (REPO_ROOT / "skills" / "dev-lead").resolve())

            claude_data = json.loads(claude_cfg.read_text(encoding="utf-8"))
            codex_data = json.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertIn("dev-lead-hook.py", json.dumps(claude_data))
            self.assertIn("dev-lead-hook.py", json.dumps(codex_data))

            # Uninstall cleans hooks and skill links inside custom directories.
            subprocess.run(["bash", str(UNINSTALL_SH)], env=env, check=True, capture_output=True, text=True)
            self.assertNotIn("dev-lead-hook.py", claude_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("dev-lead-hook.py", codex_cfg.read_text(encoding="utf-8"))
            self.assertFalse(claude_skill.exists() or claude_skill.is_symlink())
            self.assertFalse(codex_skill.exists() or codex_skill.is_symlink())

    @staticmethod
    def _find_host_sidecar_pids() -> set[int]:
        """Return PIDs of currently running real-repo dev-lead-panel sidecars (if any)."""
        panel_cwd = str((REPO_ROOT / "plugins" / "dev-lead-panel" / "sidecars" / "panel").resolve())
        ps_res = subprocess.run(
            ["ps", "-eww", "-o", "pid=,args="],
            capture_output=True,
            text=True,
            check=False,
        )
        if ps_res.returncode != 0:
            return set()
        pids: set[int] = set()
        for raw_line in ps_res.stdout.splitlines():
            line = raw_line.strip()
            if not line or "server.mjs" not in line:
                continue
            parts = line.split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            pid = int(parts[0])
            args = parts[1]
            if not re.search(
                r"(Antigravity Helper|(^|[\s/])node)\s+(\S+\s+)*(\S*/)?server\.mjs(\s|$)",
                args,
            ):
                continue
            lsof_res = subprocess.run(
                ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                capture_output=True,
                text=True,
                check=False,
            )
            cwd_lines = [ln[1:] for ln in lsof_res.stdout.splitlines() if ln.startswith("n")]
            if cwd_lines and os.path.realpath(cwd_lines[0]) == panel_cwd:
                pids.add(pid)
        return pids

    def test_sandboxed_install_link_plugin_never_reloads_host_sidecar(self) -> None:
        import pwd

        real_home = pwd.getpwuid(os.getuid()).pw_dir
        pids_before = self._find_host_sidecar_pids()

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            sentinel_log = root / "sentinel-calls.log"
            sentinel_bin = root / "sentinel-bin"
            sentinel_bin.mkdir(parents=True)
            for tool_name in ("lsof", "ps", "kill"):
                wrapper = sentinel_bin / tool_name
                wrapper.write_text(
                    "#!/usr/bin/env bash\n"
                    f'printf "%s %s\\n" {shlex.quote(tool_name)} "$*" >> {shlex.quote(str(sentinel_log))}\n'
                    "exit 0\n",
                    encoding="utf-8",
                )
                wrapper.chmod(0o755)

            # 1) End-to-end `install.sh --link-plugin` with fake HOME (default CONFIG_DIR/DEV_LEAD_HOME under fake HOME)
            fake_home_1 = root / "fake-home-1"
            fake_home_1.mkdir()
            env_fake_home = self._clean_sandbox_env(fake_home_1)
            env_fake_home_sentinel = {**env_fake_home, "PATH": f"{sentinel_bin}:{env_fake_home.get('PATH', '')}"}
            res_1 = subprocess.run(
                ["bash", str(INSTALL_SH), "--harness", "antigravity", "--link-plugin"],
                env=env_fake_home_sentinel,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertNotIn("Reloaded dev-lead-panel sidecar", res_1.stdout)
            self.assertFalse(
                sentinel_log.exists(),
                f"Sandboxed fake-HOME install must not invoke ps/lsof/kill, got: "
                f"{sentinel_log.read_text(encoding='utf-8') if sentinel_log.exists() else ''}",
            )

            # 2) End-to-end `install.sh --link-plugin` with custom ANTIGRAVITY_CONFIG_DIR + custom DEV_LEAD_HOME
            fake_home_2 = root / "fake-home-2"
            fake_home_2.mkdir()
            custom_cfg = root / "custom-agy-cfg"
            custom_dl = root / "custom-dl-home"
            env_custom = self._clean_sandbox_env(fake_home_2)
            env_custom["ANTIGRAVITY_CONFIG_DIR"] = str(custom_cfg)
            env_custom["DEV_LEAD_HOME"] = str(custom_dl)
            env_custom_sentinel = {**env_custom, "PATH": f"{sentinel_bin}:{env_custom.get('PATH', '')}"}
            res_2 = subprocess.run(
                ["bash", str(INSTALL_SH), "--harness", "antigravity", "--link-plugin"],
                env=env_custom_sentinel,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertNotIn("Reloaded dev-lead-panel sidecar", res_2.stdout)
            self.assertFalse(sentinel_log.exists(), "Custom config/dev-lead-home install must not invoke ps/lsof/kill")

            # Also run once with real PATH to verify real host Sidecar PID(s) remain untouched.
            res_real_path = subprocess.run(
                ["bash", str(INSTALL_SH), "--harness", "antigravity", "--link-plugin"],
                env=env_custom,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertNotIn("Reloaded dev-lead-panel sidecar", res_real_path.stdout)

            # 3) Unit-check the gate directly when real OS HOME is kept, but EITHER CONFIG_DIR OR DEV_LEAD_HOME differs
            #    (extracted read-only so real ~/.gemini/config and ~/.local/share/dev-lead are never modified).
            install_src = INSTALL_SH.read_text(encoding="utf-8")
            fn_start = install_src.index("is_real_host_install_target()")
            fn_end = install_src.index("\nif [ -f \"${INSTALLER_PY}\" ]; then")
            fn_block = install_src[fn_start:fn_end]

            for label, cfg_val, dl_val in (
                ("real-home + custom-config-dir", str(custom_cfg), str(Path(real_home) / ".local" / "share" / "dev-lead")),
                ("real-home + custom-dev-lead-home", str(Path(real_home) / ".gemini" / "config"), str(custom_dl)),
            ):
                gate_script = (
                    "set -euo pipefail\n"
                    f"SCRIPT_DIR={shlex.quote(str(REPO_ROOT))}\n"
                    f"CONFIG_DIR={shlex.quote(cfg_val)}\n"
                    f"PLUGIN_DST={shlex.quote(str(Path(cfg_val) / 'plugins' / 'dev-lead-panel'))}\n"
                    f"DEV_LEAD_HOME_DIR={shlex.quote(dl_val)}\n"
                    "LINK_PLUGIN=1\n"
                    "NO_RELOAD_SIDECAR=0\n"
                    "FORCE_RELOAD_SIDECAR=0\n"
                    f"{fn_block}\n"
                    "reload_panel_sidecar\n"
                )
                gate_env = dict(os.environ)
                gate_env["HOME"] = real_home
                gate_env["PATH"] = f"{sentinel_bin}:{os.environ.get('PATH', '')}"
                gate_res = subprocess.run(
                    ["bash", "-c", gate_script],
                    env=gate_env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertNotIn("Reloaded dev-lead-panel sidecar", gate_res.stdout, label)
                self.assertFalse(sentinel_log.exists(), f"{label} must skip before ps/lsof/kill")

        pids_after = self._find_host_sidecar_pids()
        self.assertEqual(
            pids_before,
            pids_after,
            f"Real host dev-lead-panel Sidecar PIDs MUST NOT churn during sandboxed install tests: "
            f"before={pids_before}, after={pids_after}",
        )


if __name__ == "__main__":
    unittest.main()
