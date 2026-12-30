"""Shared zero-dependency helpers, real Panel server runner, and Mock WebDAV server for real-CLI E2E."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PANEL_SERVER_MJS = REPO_ROOT / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "server.mjs"
_LISTEN_RE = re.compile(r"listening on (http://127\.0\.0\.1:\d+)")


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def clean_base_env(home_dir: Path, dl_home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["DEV_LEAD_HOME"] = str(dl_home)
    env["DEV_LEAD_DISABLE_ASYNC_PUMP"] = "1"
    for key in (
        "ANTIGRAVITY_CONFIG_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "DEV_LEAD_SKILL_DIR",
        "DEV_LEAD_LINK_ALL_CLIENTS", "DEV_LEAD_LINK_PLUGIN", "DEV_LEAD_HARNESS",
        "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_THREAD_ID",
        "DEV_LEAD_CLAUDE_CLI_DISPATCH", "DEV_LEAD_CLAUDE_BIN", "DEV_LEAD_CLAUDE_WAKEUP_ARGS",
        "DEV_LEAD_CODEX_CLI_DISPATCH", "DEV_LEAD_CODEX_BIN", "DEV_LEAD_CODEX_WAKEUP_ARGS",
        "DEV_LEAD_SYNC_WEBDAV_TOKEN", "DEV_LEAD_SYNC_WEBDAV_USERNAME", "DEV_LEAD_SYNC_WEBDAV_PASSWORD",
        "DEV_LEAD_TOKEN_WARN", "DEV_LEAD_STYLE",
    ):
        env.pop(key, None)
    return env


def claude_env(base_env: dict[str, str], base_url: str) -> dict[str, str]:
    return {
        **base_env,
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_API_KEY": "sk-ant-test-dummy-ci-key",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "DISABLE_AUTOUPDATER": "1",
    }


def write_codex_config(codex_home: Path, base_url: str) -> None:
    (codex_home / "config.toml").write_text(
        f'model_provider = "mock_local"\nmodel = "gpt-5.4"\n\n'
        f'[model_providers.mock_local]\nname = "Mock Local"\n'
        f'base_url = "{base_url}"\nenv_key = "OPENAI_API_KEY"\n'
        f'wire_api = "responses"\nrequest_max_retries = 0\nstream_max_retries = 0\n',
        encoding="utf-8",
    )


def run_cmd(cmd: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 90) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False)


def run_core_cli(dl_home: Path, env: dict[str, str], *args: str, expect_ok: bool = True) -> dict[str, Any]:
    proc = run_cmd([sys.executable, str(REPO_ROOT / "runtime" / "cli.py"), "--home", str(dl_home), *args], cwd=REPO_ROOT, env=env, timeout=40)
    raw = (proc.stdout or proc.stderr).strip()
    parsed = json.loads(raw) if raw.startswith("{") else {"ok": proc.returncode == 0, "raw": raw}
    if expect_ok:
        assert_true(proc.returncode == 0, f"runtime/cli.py {' '.join(args)} failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    else:
        assert_true(proc.returncode != 0, f"runtime/cli.py {' '.join(args)} unexpectedly succeeded:\n{proc.stdout}")
    return parsed


def setup_harness(harness: str, env: dict[str, str], dl_home: Path, work: Path) -> None:
    work.mkdir(parents=True, exist_ok=True)
    if not (work / ".git").exists():
        subprocess.run(["git", "init", "-q"], cwd=work, stdin=subprocess.DEVNULL, check=True)
    inst = run_cmd(["bash", str(REPO_ROOT / "install.sh"), "--harness", harness], cwd=REPO_ROOT, env=env, timeout=30)
    assert_true(inst.returncode == 0, f"install.sh --harness {harness} failed:\n{inst.stdout}\n{inst.stderr}")
    run_core_cli(dl_home, env, "plugin", "sync")


def query_db(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def extract_codex_thread_id(stdout: str) -> str:
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "thread.started":
            tid = str(ev.get("thread_id") or "").strip()
            if tid:
                return tid
    return ""


def latest_claude_turn_delta(prev_req: dict[str, Any] | None, cur_req: dict[str, Any]) -> str:
    """Return JSON text of newly appended messages/system entries in the latest Claude request."""
    cur_msgs = cur_req.get("messages") or []
    prev_len = len(prev_req.get("messages") or []) if isinstance(prev_req, dict) else 0
    delta = cur_msgs[prev_len:] if prev_len < len(cur_msgs) else cur_msgs[-1:]
    return json.dumps(delta, ensure_ascii=False)


def latest_codex_input_delta(prev_req: dict[str, Any] | None, cur_req: dict[str, Any]) -> str:
    """Return JSON text of newly appended input entries in the latest Codex request."""
    cur_in = cur_req.get("input") or []
    prev_len = len(prev_req.get("input") or []) if isinstance(prev_req, dict) else 0
    delta = cur_in[prev_len:] if prev_len < len(cur_in) else cur_in[-1:]
    return json.dumps(delta, ensure_ascii=False)


def create_stub_adb(bin_dir: Path, log_file: Path) -> Path:
    """Create a harmless stub `adb` executable recording all invocations to `log_file`."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    adb = bin_dir / "adb"
    adb.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log_file}"\n'
        'echo "List of devices attached"\n'
        'echo "emulator-5554\tdevice"\n',
        encoding="utf-8",
    )
    os.chmod(adb, os.stat(adb).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return adb


def create_dirty_patrol_repo(repo_dir: Path) -> Path:
    """Create a tiny git repo with an oversized source file (>450 lines) so `repo-health-patrol` emits `warn`."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, stdin=subprocess.DEVNULL, check=True)
    (repo_dir / "oversized_e2e.py").write_text("# line\n" * 465, encoding="utf-8")
    return repo_dir


def poll_until(predicate: Any, *, timeout: float = 25.0, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def http_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 25.0,
) -> tuple[int, dict[str, Any]]:
    headers: dict[str, str] = {}
    if token:
        headers["X-Sidecar-Token"] = token
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw}
        return int(exc.code), parsed


class RealPanelServer:
    """Context manager running the authentic Node `plugins/dev-lead-panel/sidecars/panel/server.mjs`."""

    def __init__(self, dl_home: Path, env: dict[str, str], *, ui_token: str = "e2e-panel-token") -> None:
        self.dl_home = dl_home
        self.env = {
            **env,
            "DEV_LEAD_HOME": str(dl_home),
            "ANTIGRAVITY_SIDECAR_UI_TOKEN": ui_token,
            "ANTIGRAVITY_SIDECAR_WEB_PORT": "0",
            "DEV_LEAD_AUTO_UPDATE": "off",
        }
        self.ui_token = ui_token
        self.base_url: str = ""
        self._proc: subprocess.Popen[str] | None = None
        self._lines: list[str] = []

    def __enter__(self) -> RealPanelServer:
        self._proc = subprocess.Popen(
            ["node", str(PANEL_SERVER_MJS)],
            cwd=REPO_ROOT,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert self._proc.stdout is not None
        ready = threading.Event()

        def _reader() -> None:
            assert self._proc is not None and self._proc.stdout is not None
            for line in self._proc.stdout:
                self._lines.append(line.rstrip())
                match = _LISTEN_RE.search(line)
                if match and not self.base_url:
                    self.base_url = match.group(1)
                    ready.set()

        threading.Thread(target=_reader, daemon=True).start()
        assert_true(ready.wait(timeout=15.0), f"Panel server.mjs failed to start:\n" + "\n".join(self._lines))
        return self

    def get(self, path: str, *, with_auth: bool = True) -> tuple[int, dict[str, Any]]:
        return http_json(self.base_url, path, method="GET", token=self.ui_token if with_auth else None)

    def post(self, path: str, body: dict[str, Any], *, with_auth: bool = True) -> tuple[int, dict[str, Any]]:
        return http_json(self.base_url, path, method="POST", token=self.ui_token if with_auth else None, body=body)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5)
            self._proc = None


class MockWebDAVServer:
    """Minimal pure-stdlib RFC 4918 WebDAV server with Bearer auth and ETag `If-Match` CAS."""

    def __init__(self, *, bearer_token: str = "e2e-webdav-secret") -> None:
        self.bearer_token = bearer_token
        self.files: dict[str, tuple[bytes, str]] = {}
        self.dirs: set[str] = {"/", "/dav", "/dav/dev-lead"}
        self.put_count: int = 0
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self.port: int = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/dav/dev-lead"

    def __enter__(self) -> MockWebDAVServer:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                del fmt, args

            def _check_auth(self) -> bool:
                if self.headers.get("Authorization") != f"Bearer {parent.bearer_token}":
                    self._send(401, "text/plain", b"Unauthorized")
                    return False
                return True

            def _send(self, code: int, ct: str, data: bytes, extra: dict[str, str] | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD" and data:
                    self.wfile.write(data)

            def do_MKCOL(self) -> None:
                if not self._check_auth():
                    return
                p = self.path.rstrip("/") or "/"
                with parent._lock:
                    if p in parent.dirs:
                        self._send(405, "text/plain", b"exists")
                    else:
                        parent.dirs.add(p)
                        self._send(201, "text/plain", b"created")

            def do_PROPFIND(self) -> None:
                if not self._check_auth():
                    return
                p = self.path.rstrip("/") or "/"
                with parent._lock:
                    if p in parent.files:
                        etag = parent.files[p][1]
                        xml = f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response><d:propstat><d:prop><d:getetag>"{etag}"</d:getetag></d:prop></d:propstat></d:response></d:multistatus>'
                        self._send(207, "application/xml", xml.encode("utf-8"), {"ETag": f'"{etag}"'})
                        return
                    if p in parent.dirs:
                        self._send(207, "application/xml", b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"/>')
                        return
                self._send(404, "text/plain", b"not found")

            def do_HEAD(self) -> None:
                if not self._check_auth():
                    return
                p = self.path.rstrip("/") or "/"
                with parent._lock:
                    entry = parent.files.get(p)
                if entry is None:
                    self._send(404, "text/plain", b"")
                else:
                    self._send(200, "application/json", b"", {"ETag": f'"{entry[1]}"'})

            def do_GET(self) -> None:
                if not self._check_auth():
                    return
                p = self.path.rstrip("/") or "/"
                with parent._lock:
                    entry = parent.files.get(p)
                if entry is None:
                    self._send(404, "text/plain", b"not found")
                else:
                    self._send(200, "application/json", entry[0], {"ETag": f'"{entry[1]}"'})

            def do_PUT(self) -> None:
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                p = self.path.rstrip("/") or "/"
                if_match = (self.headers.get("If-Match") or "").strip().strip('"')
                with parent._lock:
                    existing = parent.files.get(p)
                    if if_match and (existing is None or existing[1] != if_match):
                        self._send(412, "text/plain", b"Precondition Failed")
                        return
                    etag = hashlib.sha256(body).hexdigest()[:16]
                    parent.files[p] = (body, etag)
                    parent.put_count += 1
                self._send(201, "text/plain", b"stored", {"ETag": f'"{etag}"'})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._httpd.server_address[1])
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
