"""Tests for the dev-lead-panel Sidecar server and sandboxed install/uninstall scripts."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = REPO_ROOT / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "server.mjs"
INSTALL_SH = REPO_ROOT / "install.sh"
UNINSTALL_SH = REPO_ROOT / "uninstall.sh"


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

        # Seed a mock dev-lead instance with state.md, .owner, summary, and media payload.
        inst = self.dev_lead_home / "daily-bugs"
        (inst / "reports").mkdir(parents=True, exist_ok=True)
        (inst / ".owner").write_text("conv-demo-0001\n", encoding="utf-8")
        (inst / "state.md").write_text(
            "# daily-bugs\n\n"
            "专属前缀：> 🐱：测试猫语\n"
            "更新时间：2026-12-24 12:00\n\n"
            "## 环境与监听\n"
            "- 工作目录：/tmp/demo\n\n"
            "## 待拍板\n"
            "- P1：方案 A vs 方案 B（推荐 A）\n\n"
            "## 进行中\n"
            "- T1：修复边界空指针\n\n"
            "## 关键决策\n"
            "- 采用最小改动方案\n",
            encoding="utf-8",
        )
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

        self.port = _pick_free_port()
        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(self.dev_lead_home)
        env["ANTIGRAVITY_SIDECAR_WEB_PORT"] = str(self.port)
        env["ANTIGRAVITY_SIDECAR_UI_TOKEN"] = self.token
        env["ANTIGRAVITY_AGENTAPI_EXE"] = str(self.mock_exe)
        env["ANTIGRAVITY_LS_ADDRESS"] = "127.0.0.1:9999"
        env["ANTIGRAVITY_CSRF_TOKEN"] = "mock-csrf"

        self.proc = subprocess.Popen(
            ["node", str(SERVER_PATH)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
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
        panel_url_mode = stat.S_IMODE((self.dev_lead_home / ".panel-url").stat().st_mode)
        self.assertEqual(panel_url_mode, 0o600)
        base_url = f"http://127.0.0.1:{self.port}"
        status, _, body = _http_request(f"{base_url}/health")
        self.assertEqual(status, 200)
        health = json.loads(body)
        self.assertTrue(health["ok"])
        self.assertEqual(health["port"], self.port)
        self.assertTrue(health["tokenRequired"])

        # 2. Root HTML & /preload.js accessible without token
        status_html, hdrs_html, body_html = _http_request(f"{base_url}/")
        self.assertEqual(status_html, 200)
        self.assertIn("text/html", hdrs_html.get("content-type", ""))
        self.assertIn(b"/preload.js", body_html)

        status_pre, _, body_pre = _http_request(f"{base_url}/preload.js")
        self.assertEqual(status_pre, 200)
        self.assertIn(b"window.sidecar", body_pre)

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

        # 7. GET /api/media with Range header returns 206 Partial Content
        rel_media = "daily-bugs/reports/demo-clip.mp4"
        status_206, hdrs_206, chunk = _http_request(
            f"{base_url}/api/media?path={rel_media}&token={self.token}",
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
            f"{base_url}/api/media?path={rel_media}",
            headers={"X-Sidecar-Token": self.token, "Range": "bytes=99999-100000"},
        )
        self.assertEqual(status_416, 416)
        self.assertEqual(hdrs_416.get("content-range"), f"bytes */{len(self.media_bytes)}")

        # 9. Path traversal outside DEV_LEAD_HOME is blocked
        status_trav, _, _ = _http_request(
            f"{base_url}/api/media?path=../../etc/passwd",
            headers={"X-Sidecar-Token": self.token},
        )
        self.assertEqual(status_trav, 404)

        # 10. Graceful shutdown cleans up .panel-url
        self.proc.terminate()
        self.proc.wait(timeout=5)
        self.assertFalse((self.dev_lead_home / ".panel-url").exists())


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

            env = dict(os.environ)
            env["HOME"] = str(fake_home)
            env.pop("ANTIGRAVITY_CONFIG_DIR", None)
            env.pop("DEV_LEAD_SKILL_DIR", None)

            # Run install.sh twice (idempotency check)
            for _ in range(2):
                subprocess.run(["bash", str(INSTALL_SH)], env=env, check=True, capture_output=True, text=True)

            agents_skill = fake_home / ".agents" / "skills" / "dev-lead"
            self.assertTrue(agents_skill.is_symlink())
            self.assertEqual(agents_skill.resolve(), (REPO_ROOT / "skills" / "dev-lead").resolve())
            self.assertTrue((agents_skill / "SKILL.md").is_file())
            for client in (".claude", ".codebuddy", ".cursor", ".codex"):
                client_link = fake_home / client / "skills" / "dev-lead"
                self.assertTrue(client_link.is_symlink())
                self.assertEqual(client_link.resolve(), (REPO_ROOT / "skills" / "dev-lead").resolve())

            self.assertTrue((cfg / "plugins" / "dev-lead-panel" / "plugin.json").is_file())
            self.assertTrue((cfg / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "sidecar.json").is_file())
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

            # Run uninstall.sh twice (idempotency check)
            for _ in range(2):
                subprocess.run(["bash", str(UNINSTALL_SH)], env=env, check=True, capture_output=True, text=True)

            self.assertFalse(agents_skill.exists() or agents_skill.is_symlink())
            for client in (".claude", ".codebuddy", ".cursor", ".codex"):
                client_link = fake_home / client / "skills" / "dev-lead"
                self.assertFalse(client_link.exists() or client_link.is_symlink())
            self.assertFalse((cfg / "plugins" / "dev-lead-panel").exists())
            self.assertTrue((cfg / "plugins" / "other-plugin" / "plugin.json").is_file())
            self.assertTrue(user_data.is_file())
            self.assertTrue((REPO_ROOT / "hooks" / "dev-lead-hook.py").is_file())

            hooks_after_uninstall = json.loads((cfg / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("other-hook", hooks_after_uninstall)
            self.assertNotIn("dev-lead", hooks_after_uninstall)


if __name__ == "__main__":
    unittest.main()
