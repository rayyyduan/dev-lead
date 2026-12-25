#!/usr/bin/env python3
"""End-to-end tests for the 3 builtin cloud sync backend plugins using local ThreadingHTTPServer mocks.

Covers:
  - Manifest & configSchema hygiene (zero secret fields, <= 450 lines, zero AI clichés)
  - `builtin.sync-github`: Contents API probe (private + public repo warning), fetch (404 & 200),
    put (create, update, 409 & 422 SHA conflict), `gh` CLI mode & `auto` fallback, HTTPS enforcement,
    non-loopback HTTP warning, 4 MiB cap, and zero token leakage on error
  - `builtin.sync-s3`: official AWS SigV4 vector, path-style & virtual-hosted URL construction,
    independent server-side SigV4 verification, session token, probe/fetch/put/412/409/501,
    HTTPS enforcement, non-loopback HTTP warning, 4 MiB cap, and zero secret key leakage
  - `builtin.sync-webdav`: Basic & Bearer Auth, MKCOL step-by-step directory creation (201/405/301),
    HEAD & PROPFIND 207 fallback, fetch/put/If-Match 412/423 conflict, PUT without ETag fallback,
    HTTPS & inline-password rejection, non-loopback HTTP warning, 4 MiB cap, and zero credential leakage
  - Two-machine full-pipeline E2E (`core/plugins/sync_runner.py` + two independent `$DEV_LEAD_HOME`s)
    against GitHub / S3(SigV4) / WebDAV: independent tasks, `ext_ref` collision convergence, decision
    resolution sync, tombstone deletion anti-resurrection, CAS 409/412 auto pull-merge-retry, and
    `cloud-sync` overview card persistence
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core.plugins.effects import build_sanitized_env  # noqa: E402
from core.plugins.manifest import load_manifest, validate_config  # noqa: E402
from core.plugins.store import query_ui_state_by_slot  # noqa: E402
from core.plugins.sync_runner import (  # noqa: E402
    configure_sync_backend,
    probe_sync,
    push_sync,
    sync_now,
)

BUILTIN_DIR = REPO_ROOT / "plugins" / "builtin"
GITHUB_PLUGIN_DIR = BUILTIN_DIR / "sync-github"
S3_PLUGIN_DIR = BUILTIN_DIR / "sync-s3"
WEBDAV_PLUGIN_DIR = BUILTIN_DIR / "sync-webdav"

CLICHE_RE = re.compile(
    r"不是.{0,20}而是|不只是.{0,20}更是|不再是.{0,20}而是|与其说.{0,20}不如说|不仅是.{0,20}更是"
)
SENSITIVE_SCHEMA_KEYS = frozenset({
    "token", "secret", "password", "passwd", "accesskey", "secretkey",
    "access_key", "secret_key", "access_key_id", "secret_access_key", "session_token",
})


def _sample_envelope(rev_tag: str = "v1") -> dict[str, Any]:
    return {
        "envelopeVersion": 1,
        "minReaderEnvelopeVersion": 1,
        "kernelVersion": "0.6.0",
        "schemaVersion": 2,
        "exportedAtMs": 1766660000000,
        "sourceHostId": "host-test-01",
        "encryption": {"alg": "none"},
        "contentSha256": hashlib.sha256(rev_tag.encode("utf-8")).hexdigest(),
        "payload": {
            "preferences": {"text": f"# 偏好 {rev_tag}\n", "updatedAtMs": 1766660000000},
            "instances": [{"name": "core-lead", "scope": "核心架构"}],
            "tasks": [{"id": f"t-{rev_tag}", "title": f"测试任务 {rev_tag}", "status": "active"}],
            "decisions": [],
            "inbox": [],
            "tombstones": [],
        },
    }


def _invoke_plugin(
    plugin_dir: Path,
    operation: str,
    *,
    config: dict[str, Any],
    payload: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> tuple[dict[str, Any], str, str]:
    """Run `<plugin_dir>/bin/run.py` through kernel `build_sanitized_env` and `subprocess_stdio`."""
    manifest = load_manifest(plugin_dir)
    entry = plugin_dir / "bin" / "run.py"
    home_dir = Path(tempfile.gettempdir()) / "dev-lead-test-home"
    req = {
        "protocolVersion": "1.0",
        "pluginId": manifest.id,
        "operation": operation,
        "home": str(home_dir),
        "config": config,
        "payload": payload or {},
    }
    raw_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", tempfile.gettempdir()),
        "LANG": "C.UTF-8",
        "UNDECLARED_LEAK_TOKEN": "should-never-reach-plugin",
    }
    if os.name == "nt":
        for win_key in ("SYSTEMROOT", "COMSPEC", "USERPROFILE", "TEMP", "TMP", "PATHEXT", "WINDIR", "APPDATA", "LOCALAPPDATA"):
            if win_key in os.environ:
                raw_env[win_key] = os.environ[win_key]
    if env:
        raw_env.update(env)
    sanitized_env = build_sanitized_env(
        home_dir,
        {"permissions_approved": manifest.permissions},
        base_env=raw_env,
    )
    proc = subprocess.run(
        [sys.executable, str(entry)],
        input=json.dumps(req, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        timeout=20,
        env=sanitized_env,
        cwd=str(plugin_dir),
        check=False,
    )
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        raise AssertionError(f"Plugin {plugin_dir.name} exited with {proc.returncode}: stderr={stderr_text!r}")
    return json.loads(stdout_text), stdout_text, stderr_text


def _start_mock_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, str, threading.Thread]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", thread


def _stop_mock_server(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _req_path_and_query(raw_path: str) -> tuple[str, dict[str, list[str]], str]:
    parsed = urllib.parse.urlsplit(raw_path)
    return parsed.path, urllib.parse.parse_qs(parsed.query), parsed.query


# ---------------------------------------------------------------------------
# Mock Server 1: GitHub Contents API
# ---------------------------------------------------------------------------
class _GithubMockState:
    def __init__(self, expected_token: str = "ghp_mock_secret_token_9999999999") -> None:
        self.expected_token = expected_token
        self.private = True
        self.files: dict[tuple[str, str], tuple[bytes, str]] = {}  # (branch, path) -> (raw_bytes, sha)
        self.conflict_status = 409
        self.echo_secret_status = 0
        self.oversize_fetch = False
        self.requests: list[tuple[str, str]] = []


def _make_github_handler(state: _GithubMockState) -> type[BaseHTTPRequestHandler]:
    class GithubHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, data: Any) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if state.echo_secret_status:
                self._send_json(
                    state.echo_secret_status,
                    {"message": f"Debug leak test auth={auth} raw={state.expected_token}"},
                )
                return False
            if auth != f"Bearer {state.expected_token}":
                self._send_json(401, {"message": f"Bad credentials for {auth}"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            path, qs, _ = _req_path_and_query(self.path)
            state.requests.append(("GET", path))
            if not self._check_auth():
                return
            if path == "/repos/acme/dev-lead-state":
                self._send_json(200, {"full_name": "acme/dev-lead-state", "private": state.private})
                return
            prefix = "/repos/acme/dev-lead-state/contents/"
            if path.startswith(prefix):
                if state.oversize_fetch:
                    big = b"{" + b"a" * (4 * 1024 * 1024 + 4096) + b"}"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(big)))
                    self.end_headers()
                    try:
                        self.wfile.write(big)
                    except OSError:
                        pass
                    return
                rel = urllib.parse.unquote(path[len(prefix):])
                branch = (qs.get("ref") or ["main"])[0]
                item = state.files.get((branch, rel))
                if item is None:
                    self._send_json(404, {"message": "Not Found"})
                    return
                raw_bytes, sha = item
                self._send_json(
                    200,
                    {
                        "type": "file",
                        "path": rel,
                        "sha": sha,
                        "encoding": "base64",
                        "content": base64.b64encode(raw_bytes).decode("ascii") + "\n",
                    },
                )
                return
            self._send_json(404, {"message": "Not Found"})

        def do_PUT(self) -> None:  # noqa: N802
            path, _, _ = _req_path_and_query(self.path)
            state.requests.append(("PUT", path))
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            prefix = "/repos/acme/dev-lead-state/contents/"
            if not path.startswith(prefix):
                self._send_json(404, {"message": "Not Found"})
                return
            rel = urllib.parse.unquote(path[len(prefix):])
            branch = str(body.get("branch") or "main")
            provided_sha = str(body.get("sha") or "")
            existing = state.files.get((branch, rel))
            if existing is not None and provided_sha != existing[1]:
                if state.conflict_status == 422:
                    self._send_json(
                        422,
                        {"message": f"{rel} does not match: is at {existing[1]} but expected {provided_sha or 'none'}"},
                    )
                else:
                    self._send_json(409, {"message": "sha conflict"})
                return
            if existing is None and provided_sha:
                self._send_json(422, {"message": "sha was supplied for a new file"})
                return
            raw_bytes = base64.b64decode(str(body["content"]).encode("ascii"))
            new_sha = hashlib.sha1(raw_bytes).hexdigest()
            state.files[(branch, rel)] = (raw_bytes, new_sha)
            self._send_json(201 if existing is None else 200, {"content": {"path": rel, "sha": new_sha}})

    return GithubHandler


# ---------------------------------------------------------------------------
# Mock Server 2: S3 with Independent AWS SigV4 Verification
# ---------------------------------------------------------------------------
class _S3MockState:
    def __init__(
        self,
        access_key: str = "AKIAMOCKSYNC123456",
        secret_key: str = "wJalrXUtnFEMI/K7MDENG/mockSecretKey987654321",
        region: str = "us-east-1",
        session_token: str = "",
    ) -> None:
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region
        self.session_token = session_token
        self.objects: dict[str, tuple[bytes, str]] = {}  # uri_path -> (raw_bytes, etag)
        self.conflict_code = 412
        self.reject_if_none_match_501 = False
        self.echo_secret_on_403 = False
        self.oversize_fetch = False
        self.verified_requests: list[dict[str, Any]] = []


def _verify_sigv4_independent(
    method: str,
    raw_path: str,
    headers: Any,
    body: bytes,
    state: _S3MockState,
) -> tuple[bool, str]:
    """Independently verify AWS SigV4 signature on the server side."""
    auth = str(headers.get("Authorization") or "")
    prefix = "AWS4-HMAC-SHA256 "
    if not auth.startswith(prefix):
        return False, "Missing AWS4-HMAC-SHA256 Authorization header"
    parts: dict[str, str] = {}
    for seg in auth[len(prefix):].split(","):
        if "=" in seg:
            k, v = seg.strip().split("=", 1)
            parts[k.strip()] = v.strip()
    cred = parts.get("Credential", "")
    signed_hdrs_str = parts.get("SignedHeaders", "")
    got_sig = parts.get("Signature", "")
    cred_bits = cred.split("/")
    if len(cred_bits) != 5 or cred_bits[0] != state.access_key or cred_bits[2] != state.region or cred_bits[3] != "s3" or cred_bits[4] != "aws4_request":
        return False, "Credential scope mismatch"
    date_stamp = cred_bits[1]

    amz_date = str(headers.get("X-Amz-Date") or "")
    if not amz_date.startswith(date_stamp):
        return False, "X-Amz-Date mismatch"
    expected_payload_hash = hashlib.sha256(body).hexdigest()
    got_payload_hash = str(headers.get("X-Amz-Content-Sha256") or "")
    if got_payload_hash != expected_payload_hash:
        return False, "X-Amz-Content-Sha256 mismatch"
    if state.session_token:
        got_tok = str(headers.get("X-Amz-Security-Token") or "")
        if got_tok != state.session_token or "x-amz-security-token" not in signed_hdrs_str.split(";"):
            return False, "X-Amz-Security-Token missing or unsigned"

    uri_path, _, raw_query = _req_path_and_query(raw_path)
    decoded_path = urllib.parse.unquote(uri_path or "/")
    canon_uri = "/".join(urllib.parse.quote(s, safe="-_.~") for s in decoded_path.split("/"))
    if not canon_uri.startswith("/"):
        canon_uri = "/" + canon_uri

    q_pairs = urllib.parse.parse_qsl(raw_query, keep_blank_values=True)
    enc_q = sorted((urllib.parse.quote(k, safe="-_.~"), urllib.parse.quote(v, safe="-_.~")) for k, v in q_pairs)
    canon_qs = "&".join(f"{k}={v}" for k, v in enc_q)

    lower_hdrs = {k.lower(): re.sub(r"[ \t]+", " ", v.strip()) for k, v in headers.items()}
    signed_names = signed_hdrs_str.split(";")
    if "host" not in signed_names or "x-amz-date" not in signed_names or "x-amz-content-sha256" not in signed_names:
        return False, "Missing mandatory signed headers"
    canon_hdrs = "".join(f"{h}:{lower_hdrs.get(h, '')}\n" for h in signed_names)

    canon_req = f"{method.upper()}\n{canon_uri}\n{canon_qs}\n{canon_hdrs}\n{signed_hdrs_str}\n{got_payload_hash}"
    scope = f"{date_stamp}/{state.region}/s3/aws4_request"
    string_to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canon_req.encode('utf-8')).hexdigest()}"

    def _h(k: bytes, m: str) -> bytes:
        return hmac.new(k, m.encode("utf-8"), hashlib.sha256).digest()

    k_signing = _h(_h(_h(_h(f"AWS4{state.secret_key}".encode("utf-8"), date_stamp), state.region), "s3"), "aws4_request")
    expected_sig = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, got_sig):
        return False, "SignatureDoesNotMatch"
    return True, ""


def _make_s3_handler(state: _S3MockState) -> type[BaseHTTPRequestHandler]:
    class S3Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_xml_error(self, status: int, code: str, message: str, *, head_only: bool = False) -> None:
            xml = f"<Error><Code>{code}</Code><Message>{message}</Message></Error>".encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(xml)))
            self.end_headers()
            if not head_only:
                self.wfile.write(xml)

        def _check_sig(self, method: str, body: bytes, *, head_only: bool = False) -> bool:
            ok, reason = _verify_sigv4_independent(method, self.path, self.headers, body, state)
            if not ok:
                msg = reason
                if state.echo_secret_on_403:
                    msg = f"{reason} secret={state.secret_key} session={state.session_token} auth={self.headers.get('Authorization', '')}"
                self._send_xml_error(403, "SignatureDoesNotMatch", msg, head_only=head_only)
                return False
            uri_path, _, _ = _req_path_and_query(self.path)
            state.verified_requests.append({
                "method": method,
                "path": uri_path,
                "host": self.headers.get("Host", ""),
                "if_match": self.headers.get("If-Match"),
                "if_none_match": self.headers.get("If-None-Match"),
            })
            return True

        def do_HEAD(self) -> None:  # noqa: N802
            if not self._check_sig("HEAD", b"", head_only=True):
                return
            uri_path, _, _ = _req_path_and_query(self.path)
            item = state.objects.get(uri_path)
            if item is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            raw, etag = item
            self.send_response(200)
            self.send_header("ETag", f'"{etag}"')
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_sig("GET", b""):
                return
            if state.oversize_fetch:
                big = b"{" + b"x" * (4 * 1024 * 1024 + 2048) + b"}"
                self.send_response(200)
                self.send_header("ETag", '"bigetag"')
                self.end_headers()
                try:
                    self.wfile.write(big)
                except OSError:
                    pass
                return
            uri_path, _, _ = _req_path_and_query(self.path)
            item = state.objects.get(uri_path)
            if item is None:
                self._send_xml_error(404, "NoSuchKey", "The specified key does not exist.")
                return
            raw, etag = item
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("ETag", f'"{etag}"')
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_PUT(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            if not self._check_sig("PUT", body):
                return
            uri_path, _, _ = _req_path_and_query(self.path)
            existing = state.objects.get(uri_path)
            if_none_match = self.headers.get("If-None-Match")
            if_match = self.headers.get("If-Match")

            if if_none_match == "*" and state.reject_if_none_match_501:
                self._send_xml_error(501, "NotImplemented", "If-None-Match header is not implemented.")
                return
            if if_none_match == "*" and existing is not None:
                self._send_xml_error(state.conflict_code, "PreconditionFailed", "Object already exists.")
                return
            if if_match is not None:
                expected_etag = if_match.strip().strip('"')
                if existing is None or existing[1] != expected_etag:
                    self._send_xml_error(state.conflict_code, "PreconditionFailed", "ETag mismatch.")
                    return
            new_etag = hashlib.md5(body).hexdigest()
            state.objects[uri_path] = (body, new_etag)
            self.send_response(200)
            self.send_header("ETag", f'"{new_etag}"')
            self.send_header("Content-Length", "0")
            self.end_headers()

    return S3Handler


# ---------------------------------------------------------------------------
# Mock Server 3: WebDAV (Basic & Bearer Auth, MKCOL, PROPFIND, HEAD, GET, PUT)
# ---------------------------------------------------------------------------
class _WebdavMockState:
    def __init__(
        self,
        username: str = "alice@example.com",
        password: str = "dav-app-pass-super-secret-777",
        bearer_token: str = "dav-bearer-token-secret-888",
    ) -> None:
        self.username = username
        self.password = password
        self.bearer_token = bearer_token
        self.dirs: set[str] = {"/dav", "/dav/dev-lead"}
        self.files: dict[str, tuple[bytes, str]] = {}
        self.mkcol_calls: list[str] = []
        self.mkcol_301_paths: set[str] = {"/dav/dev-lead"}
        self.head_405 = False
        self.omit_put_etag = False
        self.simulate_423_locked = False
        self.echo_secret_on_401 = False
        self.oversize_fetch = False


def _make_webdav_handler(state: _WebdavMockState) -> type[BaseHTTPRequestHandler]:
    expected_b64 = base64.b64encode(f"{state.username}:{state.password}".encode("utf-8")).decode("ascii")

    class WebdavHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_bytes(self, status: int, body: bytes, ctype: str = "text/plain; charset=utf-8", extra: dict[str, str] | None = None, head_only: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if not head_only and body:
                self.wfile.write(body)

        def _check_auth(self, *, head_only: bool = False) -> bool:
            auth = self.headers.get("Authorization", "")
            if auth in (f"Basic {expected_b64}", f"Bearer {state.bearer_token}"):
                return True
            msg = "Unauthorized"
            if state.echo_secret_on_401:
                msg = f"Unauthorized auth={auth} pass={state.password} b64={expected_b64} bearer={state.bearer_token}"
            self._send_bytes(401, msg.encode("utf-8"), head_only=head_only)
            return False

        def do_MKCOL(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            uri_path, _, _ = _req_path_and_query(self.path)
            clean = uri_path.rstrip("/") or "/"
            state.mkcol_calls.append(clean)
            if clean in state.mkcol_301_paths:
                self._send_bytes(301, b"", extra={"Location": f"{clean}/"})
                return
            if clean in state.dirs:
                self._send_bytes(405, b"Method Not Allowed")
                return
            parent = clean.rsplit("/", 1)[0] or "/"
            if parent not in state.dirs:
                self._send_bytes(409, b"Parent collection missing")
                return
            state.dirs.add(clean)
            self._send_bytes(201, b"Created")

        def do_PROPFIND(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                self.rfile.read(length)
            uri_path, _, _ = _req_path_and_query(self.path)
            clean = uri_path.rstrip("/") or "/"
            if clean in state.files:
                _, etag = state.files[clean]
                xml = (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<d:multistatus xmlns:d="DAV:"><d:response>'
                    f"<d:href>{clean}</d:href>"
                    f'<d:propstat><d:prop><d:getetag>"{etag}"</d:getetag></d:prop>'
                    "<d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
                    "</d:response></d:multistatus>"
                ).encode("utf-8")
                self._send_bytes(207, xml, ctype="application/xml; charset=utf-8")
                return
            if clean in state.dirs:
                xml = (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<d:multistatus xmlns:d="DAV:"><d:response>'
                    f"<d:href>{clean}/</d:href>"
                    "<d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>"
                    "<d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
                    "</d:response></d:multistatus>"
                ).encode("utf-8")
                self._send_bytes(207, xml, ctype="application/xml; charset=utf-8")
                return
            self._send_bytes(404, b"Not Found")

        def do_HEAD(self) -> None:  # noqa: N802
            if not self._check_auth(head_only=True):
                return
            if state.head_405:
                self._send_bytes(405, b"", head_only=True)
                return
            uri_path, _, _ = _req_path_and_query(self.path)
            item = state.files.get(uri_path)
            if item is None:
                self._send_bytes(404, b"", head_only=True)
                return
            raw, etag = item
            self._send_bytes(200, b"", extra={"ETag": f'"{etag}"', "Content-Length": str(len(raw))}, head_only=True)

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            if state.oversize_fetch:
                big = b"{" + b"z" * (4 * 1024 * 1024 + 2048) + b"}"
                self.send_response(200)
                self.send_header("ETag", '"big"')
                self.send_header("Content-Length", str(len(big)))
                self.end_headers()
                try:
                    self.wfile.write(big)
                except OSError:
                    pass
                return
            uri_path, _, _ = _req_path_and_query(self.path)
            item = state.files.get(uri_path)
            if item is None:
                self._send_bytes(404, b"Not Found")
                return
            raw, etag = item
            self._send_bytes(200, raw, ctype="application/json", extra={"ETag": f'"{etag}"'})

        def do_PUT(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            uri_path, _, _ = _req_path_and_query(self.path)
            parent = uri_path.rsplit("/", 1)[0] or "/"
            if parent not in state.dirs:
                self._send_bytes(409, b"Parent collection does not exist")
                return
            if state.simulate_423_locked:
                self._send_bytes(423, b"Resource Locked")
                return
            existing = state.files.get(uri_path)
            if_match = self.headers.get("If-Match")
            if if_match is not None:
                expected = if_match.strip().strip('"')
                if existing is None or existing[1] != expected:
                    self._send_bytes(412, b"Precondition Failed")
                    return
            new_etag = hashlib.sha256(body).hexdigest()[:24]
            state.files[uri_path] = (body, new_etag)
            extra = {} if state.omit_put_etag else {"ETag": f'"{new_etag}"'}
            self._send_bytes(201 if existing is None else 204, b"", extra=extra)

    return WebdavHandler


# ---------------------------------------------------------------------------
# Test Suites
# ---------------------------------------------------------------------------
class TestCloudSyncManifests(unittest.TestCase):
    def test_all_three_manifests_protocol_hygiene_and_line_caps(self) -> None:
        expected_specs = [
            (GITHUB_PLUGIN_DIR, "builtin.sync-github", "github", "repo"),
            (S3_PLUGIN_DIR, "builtin.sync-s3", "s3", "bucket"),
            (WEBDAV_PLUGIN_DIR, "builtin.sync-webdav", "webdav", "baseUrl"),
        ]
        for pdir, expected_id, backend_id, required_key in expected_specs:
            manifest = load_manifest(pdir)
            self.assertEqual(manifest.manifest_version, 1)
            self.assertEqual(manifest.id, expected_id)
            self.assertEqual(manifest.plugin_api_version, ">=1.0 <2.0")
            self.assertEqual(manifest.min_kernel_version, "0.0.1")
            self.assertEqual(manifest.required_capabilities, ("sync.v1",))
            self.assertEqual(manifest.optional_capabilities, ("ui_state.v1", "panel.slot.v1"))
            self.assertEqual(manifest.runtime_mode, "subprocess_stdio")
            self.assertEqual(manifest.runtime_entry, "bin/run.py")
            self.assertEqual(manifest.runtime_interpreter, "python3")
            self.assertEqual(manifest.runtime_timeout_ms, 20000)
            self.assertEqual(manifest.failure_policy, "fail_open")

            self.assertIn("ui_state.own", manifest.permissions.get("kernel", []))
            self.assertIn("kv.own", manifest.permissions.get("kernel", []))
            for proxy_var in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
                self.assertIn(proxy_var, manifest.permissions.get("env", []))
            if backend_id == "github":
                self.assertEqual(manifest.permissions.get("exec"), ["gh"])

            raw_contrib = manifest.raw.get("contributes", {})
            backends = raw_contrib.get("syncBackends", [])
            self.assertEqual(len(backends), 1)
            self.assertEqual(backends[0]["id"], backend_id)
            self.assertTrue(backends[0]["label"])
            self.assertTrue(backends[0]["description"])
            self.assertIsInstance(backends[0]["requiredEnvVars"], list)
            self.assertIsInstance(backends[0]["optionalEnvVars"], list)

            slots = raw_contrib.get("panelSlots", [])
            self.assertEqual(len(slots), 1)
            self.assertEqual(slots[0]["slot"], "overview_card")
            self.assertEqual(slots[0]["cardId"], "cloud-sync")
            self.assertEqual(slots[0]["allowedActions"], ["sync_now"])

            # Zero sensitive keys allowed in configSchema
            props = manifest.config_schema.get("properties", {})
            for key in props:
                self.assertNotIn(key.lower(), SENSITIVE_SCHEMA_KEYS)
            _, missing_errs = validate_config({}, manifest.config_schema)
            self.assertTrue(any(required_key in e for e in missing_errs))

            # Every Python file <= 450 lines & zero AI clichés across all plugin files
            for fpath in sorted(pdir.rglob("*")):
                if fpath.is_file() and fpath.suffix in (".py", ".json"):
                    text = fpath.read_text(encoding="utf-8")
                    self.assertIsNone(CLICHE_RE.search(text), f"AI cliché found in {fpath}")
                    if fpath.suffix == ".py":
                        lines = text.splitlines()
                        self.assertLessEqual(len(lines), 450, f"{fpath} has {len(lines)} lines > 450")

        # Verify S3 schema does NOT force default pathStyle=false so custom endpoint auto-enables it
        s3_manifest = load_manifest(S3_PLUGIN_DIR)
        norm_s3, errs_s3 = validate_config(
            {"bucket": "my-bkt", "endpoint": "https://r2.example.com"}, s3_manifest.config_schema
        )
        self.assertEqual(errs_s3, [])
        self.assertNotIn("pathStyle", norm_s3)


class TestSyncGithubBackend(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _GithubMockState()
        self.server, self.base_url, self.thread = _start_mock_server(_make_github_handler(self.state))

    def tearDown(self) -> None:
        _stop_mock_server(self.server, self.thread)

    def _cfg(self, **overrides: Any) -> dict[str, Any]:
        cfg: dict[str, Any] = {
            "repo": "acme/dev-lead-state",
            "branch": "main",
            "path": "dev-lead/state.v1.json",
            "apiBaseUrl": self.base_url,
            "authMode": "token",
            "allowInsecureHttp": True,
        }
        cfg.update(overrides)
        return cfg

    def test_probe_fetch_put_update_and_conflict(self) -> None:
        env = {"DEV_LEAD_SYNC_GITHUB_TOKEN": self.state.expected_token}

        # 1. probe private repo before file exists
        r_probe, _, _ = _invoke_plugin(GITHUB_PLUGIN_DIR, "sync.probe", config=self._cfg(), env=env)
        self.assertTrue(r_probe["ok"])
        self.assertTrue(r_probe["result"]["reachable"])
        self.assertFalse(r_probe["result"]["remoteExists"])
        self.assertEqual(r_probe["result"]["remoteRev"], "")
        self.assertEqual(r_probe["result"]["warnings"], [])

        # 2. fetch on 404
        r_fetch0, _, _ = _invoke_plugin(GITHUB_PLUGIN_DIR, "sync.fetch", config=self._cfg(), env=env)
        self.assertTrue(r_fetch0["ok"])
        self.assertEqual(r_fetch0["result"], {"exists": False, "remoteRev": "", "envelope": None})

        # 3. put create
        env1 = _sample_envelope("gh-v1")
        r_put1, _, _ = _invoke_plugin(
            GITHUB_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env1, "expectedRev": "", "message": "init state"}, env=env,
        )
        self.assertTrue(r_put1["ok"])
        self.assertFalse(r_put1["result"]["conflict"])
        rev1 = r_put1["result"]["remoteRev"]
        self.assertEqual(len(rev1), 40)

        # 4. fetch 200
        r_fetch1, _, _ = _invoke_plugin(GITHUB_PLUGIN_DIR, "sync.fetch", config=self._cfg(), env=env)
        self.assertTrue(r_fetch1["ok"])
        self.assertTrue(r_fetch1["result"]["exists"])
        self.assertEqual(r_fetch1["result"]["remoteRev"], rev1)
        self.assertEqual(r_fetch1["result"]["envelope"], env1)

        # 5. put update with matching SHA
        env2 = _sample_envelope("gh-v2")
        r_put2, _, _ = _invoke_plugin(
            GITHUB_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env2, "expectedRev": rev1, "message": "update state"}, env=env,
        )
        self.assertTrue(r_put2["ok"])
        self.assertFalse(r_put2["result"]["conflict"])
        rev2 = r_put2["result"]["remoteRev"]
        self.assertNotEqual(rev1, rev2)

        # 6. put conflict HTTP 409
        self.state.conflict_status = 409
        r_c409, _, _ = _invoke_plugin(
            GITHUB_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env1, "expectedRev": rev1, "message": "stale"}, env=env,
        )
        self.assertTrue(r_c409["ok"])
        self.assertTrue(r_c409["result"]["conflict"])

        # 7. put conflict HTTP 422 sha mismatch
        self.state.conflict_status = 422
        r_c422, _, _ = _invoke_plugin(
            GITHUB_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env1, "expectedRev": rev1, "message": "stale 422"}, env=env,
        )
        self.assertTrue(r_c422["ok"])
        self.assertTrue(r_c422["result"]["conflict"])
        self.assertEqual(r_c422["result"]["remoteRev"], rev2)

    def test_probe_warns_on_public_repo(self) -> None:
        self.state.private = False
        env = {"GITHUB_TOKEN": self.state.expected_token}
        r_probe, _, _ = _invoke_plugin(GITHUB_PLUGIN_DIR, "sync.probe", config=self._cfg(), env=env)
        self.assertTrue(r_probe["ok"])
        self.assertTrue(any("公开仓库" in w for w in r_probe["result"]["warnings"]))

    def test_gh_cli_mode_and_auto_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_gh = Path(td) / "fake-gh"
            fake_gh.write_text(
                f"""#!{sys.executable}
import sys, urllib.request, urllib.error

args = sys.argv[1:]
method = "GET"
read_stdin = False
endpoint = ""
saw_sep = False
i = 0
while i < len(args):
    tok = args[i]
    if tok == "--":
        saw_sep = True
        endpoint = args[i + 1] if i + 1 < len(args) else ""
        break
    elif tok in ("-X", "--method"):
        method = args[i + 1]; i += 2
    elif tok == "--input":
        read_stdin = (args[i + 1] == "-"); i += 2
    elif tok in ("-H", "--header", "--hostname"):
        i += 2
    elif tok.startswith("--hostname="):
        i += 1
    elif tok in ("api", "-i", "--include"):
        i += 1
    else:
        endpoint = tok; i += 1
if not saw_sep:
    sys.stderr.write("missing -- separator before endpoint\\n")
    sys.exit(2)

data = sys.stdin.buffer.read() if read_stdin else None
url = "{self.base_url}/" + endpoint.lstrip("/")
req = urllib.request.Request(
    url, data=data, method=method,
    headers={{"Authorization": "Bearer {self.state.expected_token}", "Content-Type": "application/json"}},
)
try:
    with urllib.request.urlopen(req, timeout=5) as resp:
        body = resp.read()
        sys.stdout.buffer.write(f"HTTP/1.1 {{resp.status}} OK\\r\\nContent-Type: application/json\\r\\n\\r\\n".encode() + body)
        sys.exit(0)
except urllib.error.HTTPError as exc:
    body = exc.read()
    sys.stdout.buffer.write(f"HTTP/1.1 {{exc.code}} ERR\\r\\nContent-Type: application/json\\r\\n\\r\\n".encode() + body)
    sys.stderr.write(f"gh: HTTP {{exc.code}}\\n")
    sys.exit(1)
""",
                encoding="utf-8",
            )
            fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)
            gh_bin = fake_gh
            if os.name == "nt":
                gh_cmd = Path(td) / "fake-gh.cmd"
                gh_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{fake_gh}" %*\r\n', encoding="utf-8")
                gh_bin = gh_cmd

            # authMode=auto with NO token env var falls back cleanly to gh CLI
            env = {"DEV_LEAD_GH_BIN": str(gh_bin)}
            cfg = self._cfg(authMode="auto", apiBaseUrl="https://api.github.com", allowInsecureHttp=False)
            r_probe, _, _ = _invoke_plugin(GITHUB_PLUGIN_DIR, "sync.probe", config=cfg, env=env)
            self.assertTrue(r_probe["ok"], r_probe)
            self.assertTrue(r_probe["result"]["reachable"])
            self.assertIn("gh", r_probe["result"]["detail"])

            env_data = _sample_envelope("gh-cli-v1")
            r_put, _, _ = _invoke_plugin(
                GITHUB_PLUGIN_DIR, "sync.put", config=cfg,
                payload={"envelope": env_data, "expectedRev": "", "message": "via gh"}, env=env,
            )
            self.assertTrue(r_put["ok"], r_put)
            self.assertFalse(r_put["result"]["conflict"])

            r_fetch, _, _ = _invoke_plugin(GITHUB_PLUGIN_DIR, "sync.fetch", config=cfg, env=env)
            self.assertTrue(r_fetch["ok"])
            self.assertEqual(r_fetch["result"]["envelope"], env_data)

    def test_https_enforcement_non_loopback_warning_redaction_and_size_cap(self) -> None:
        env = {"DEV_LEAD_SYNC_GITHUB_TOKEN": self.state.expected_token}

        # Reject plaintext HTTP by default
        r_http, _, _ = _invoke_plugin(
            GITHUB_PLUGIN_DIR, "sync.probe", config=self._cfg(allowInsecureHttp=False), env=env
        )
        self.assertFalse(r_http["ok"])
        self.assertIn("HTTPS", r_http["error"])

        # Reject embedded credentials without leaking password
        inline_secret = "super-secret-inline-pass-9876"
        r_cred, out_cred, err_cred = _invoke_plugin(
            GITHUB_PLUGIN_DIR, "sync.probe",
            config=self._cfg(apiBaseUrl=f"https://alice:{inline_secret}@api.github.com"), env=env,
        )
        self.assertFalse(r_cred["ok"])
        self.assertNotIn(inline_secret, out_cred + err_cred)

        # Non-loopback HTTP with allowInsecureHttp=True routed via HTTP_PROXY warns about plaintext
        proxy_env = {**env, "HTTP_PROXY": self.base_url}
        r_warn, _, _ = _invoke_plugin(
            GITHUB_PLUGIN_DIR, "sync.probe",
            config=self._cfg(apiBaseUrl="http://mock-ghe.example", allowInsecureHttp=True),
            env=proxy_env,
        )
        self.assertTrue(r_warn["ok"], r_warn)
        self.assertTrue(any("明文 HTTP" in w for w in r_warn["result"]["warnings"]))

        # Error reflection NEVER leaks token
        self.state.echo_secret_status = 500
        r_err, out_err, err_err = _invoke_plugin(GITHUB_PLUGIN_DIR, "sync.probe", config=self._cfg(), env=env)
        self.assertFalse(r_err["ok"])
        self.assertNotIn(self.state.expected_token, out_err + err_err)
        self.state.echo_secret_status = 0

        # >4 MiB response rejected safely
        self.state.oversize_fetch = True
        r_big, _, _ = _invoke_plugin(GITHUB_PLUGIN_DIR, "sync.fetch", config=self._cfg(), env=env)
        self.assertFalse(r_big["ok"])
        self.assertIn("4 MiB", r_big["error"])


class TestSyncS3Backend(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _S3MockState()
        self.server, self.base_url, self.thread = _start_mock_server(_make_s3_handler(self.state))

    def tearDown(self) -> None:
        _stop_mock_server(self.server, self.thread)

    def _load_sigv4(self) -> Any:
        spec = importlib.util.spec_from_file_location("test_s3_sigv4", S3_PLUGIN_DIR / "bin" / "sigv4.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _cfg(self, **overrides: Any) -> dict[str, Any]:
        cfg: dict[str, Any] = {
            "bucket": "dev-lead-bucket",
            "key": "dev-lead/state.v1.json",
            "region": "us-east-1",
            "endpoint": self.base_url,
            "allowInsecureHttp": True,
        }
        cfg.update(overrides)
        return cfg

    def _env(self, **extra: str) -> dict[str, str]:
        env = {
            "DEV_LEAD_SYNC_S3_ACCESS_KEY_ID": self.state.access_key,
            "DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY": self.state.secret_key,
        }
        env.update(extra)
        return env

    def test_official_aws_sigv4_vector_and_url_styles(self) -> None:
        sigv4 = self._load_sigv4()
        # Official AWS S3 SigV4 GET Object test vector
        headers = sigv4.sign_s3_request(
            method="GET",
            url="https://examplebucket.s3.amazonaws.com/test.txt",
            region="us-east-1",
            access_key_id="AKIAIOSFODNN7EXAMPLE",
            secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            payload=b"",
            extra_headers={"Range": "bytes=0-9"},
            now=datetime(2013, 5, 24, 0, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIn(
            "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
            headers["Authorization"],
        )

        # Default AWS S3 -> virtual-hosted-style
        u_aws, _ = sigv4.build_s3_url(bucket="my-bucket", key="dev-lead/state.v1.json", region="ap-southeast-1")
        self.assertEqual(u_aws, "https://my-bucket.s3.ap-southeast-1.amazonaws.com/dev-lead/state.v1.json")

        # Custom endpoint with pathStyle omitted -> defaults to path-style
        u_r2, _ = sigv4.build_s3_url(
            bucket="my-bucket", key="dev-lead/state.v1.json", region="auto",
            endpoint="https://acct.r2.cloudflarestorage.com",
        )
        self.assertEqual(u_r2, "https://acct.r2.cloudflarestorage.com/my-bucket/dev-lead/state.v1.json")

        # Custom endpoint with explicit pathStyle=False -> virtual-hosted-style
        u_oss, _ = sigv4.build_s3_url(
            bucket="my-bucket", key="dev-lead/state.v1.json", region="cn-hangzhou",
            endpoint="https://oss-cn-hangzhou.aliyuncs.com", path_style=False,
        )
        self.assertEqual(u_oss, "https://my-bucket.oss-cn-hangzhou.aliyuncs.com/dev-lead/state.v1.json")

    def test_sigv4_probe_fetch_put_update_conflict_and_501(self) -> None:
        env = self._env()

        # 1. probe on 404 -> reachable, remoteExists=False
        r_probe0, _, _ = _invoke_plugin(S3_PLUGIN_DIR, "sync.probe", config=self._cfg(), env=env)
        self.assertTrue(r_probe0["ok"], r_probe0)
        self.assertTrue(r_probe0["result"]["reachable"])
        self.assertFalse(r_probe0["result"]["remoteExists"])
        self.assertEqual(r_probe0["result"]["warnings"], [])

        # 2. fetch on 404
        r_fetch0, _, _ = _invoke_plugin(S3_PLUGIN_DIR, "sync.fetch", config=self._cfg(), env=env)
        self.assertTrue(r_fetch0["ok"])
        self.assertEqual(r_fetch0["result"], {"exists": False, "remoteRev": "", "envelope": None})

        # 3. put create sends If-None-Match: *
        env1 = _sample_envelope("s3-v1")
        r_put1, _, _ = _invoke_plugin(
            S3_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env1, "expectedRev": "", "message": "create"}, env=env,
        )
        self.assertTrue(r_put1["ok"], r_put1)
        self.assertFalse(r_put1["result"]["conflict"])
        rev1 = r_put1["result"]["remoteRev"]
        self.assertTrue(rev1 and '"' not in rev1)
        self.assertEqual(self.state.verified_requests[-1]["if_none_match"], "*")
        self.assertEqual(self.state.verified_requests[-1]["path"], "/dev-lead-bucket/dev-lead/state.v1.json")

        # 4. fetch 200 strips ETag quotes
        r_fetch1, _, _ = _invoke_plugin(S3_PLUGIN_DIR, "sync.fetch", config=self._cfg(), env=env)
        self.assertTrue(r_fetch1["ok"])
        self.assertTrue(r_fetch1["result"]["exists"])
        self.assertEqual(r_fetch1["result"]["remoteRev"], rev1)
        self.assertEqual(r_fetch1["result"]["envelope"], env1)

        # 5. put update sends If-Match: "<rev1>"
        env2 = _sample_envelope("s3-v2")
        r_put2, _, _ = _invoke_plugin(
            S3_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env2, "expectedRev": rev1, "message": "update"}, env=env,
        )
        self.assertTrue(r_put2["ok"], r_put2)
        self.assertFalse(r_put2["result"]["conflict"])
        self.assertEqual(self.state.verified_requests[-1]["if_match"], f'"{rev1}"')

        # 6. stale ETag -> 412 conflict=True
        r_c412, _, _ = _invoke_plugin(
            S3_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env1, "expectedRev": rev1, "message": "stale"}, env=env,
        )
        self.assertTrue(r_c412["ok"])
        self.assertTrue(r_c412["result"]["conflict"])

        # 7. 409 conflict=True
        self.state.conflict_code = 409
        r_c409, _, _ = _invoke_plugin(
            S3_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env1, "expectedRev": "", "message": "race create"}, env=env,
        )
        self.assertTrue(r_c409["ok"])
        self.assertTrue(r_c409["result"]["conflict"])

        # 8. 501 Not Implemented on If-None-Match yields graceful Chinese message
        self.state.reject_if_none_match_501 = True
        r_501, _, _ = _invoke_plugin(
            S3_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env1, "expectedRev": "", "message": "501 test"}, env=env,
        )
        self.assertFalse(r_501["ok"])
        self.assertIn("501", r_501["error"])
        self.assertIn("If-None-Match", r_501["error"])

    def test_session_token_virtual_host_proxy_redaction_and_size_cap(self) -> None:
        # Session token + AWS_* fallback env vars
        self.state.session_token = "FwoGZXIvYXdzE_mock_session_token_999"
        aws_env = {
            "AWS_ACCESS_KEY_ID": self.state.access_key,
            "AWS_SECRET_ACCESS_KEY": self.state.secret_key,
            "AWS_SESSION_TOKEN": self.state.session_token,
        }
        r_tok, _, _ = _invoke_plugin(S3_PLUGIN_DIR, "sync.probe", config=self._cfg(), env=aws_env)
        self.assertTrue(r_tok["ok"], r_tok)

        # Reject plaintext HTTP by default
        r_http, _, _ = _invoke_plugin(
            S3_PLUGIN_DIR, "sync.probe", config=self._cfg(allowInsecureHttp=False), env=aws_env
        )
        self.assertFalse(r_http["ok"])
        self.assertIn("HTTPS", r_http["error"])

        # Non-loopback virtual-hosted HTTP routed via HTTP_PROXY warns + signs virtual host cleanly
        proxy_env = {**aws_env, "HTTP_PROXY": self.base_url}
        r_vh, _, _ = _invoke_plugin(
            S3_PLUGIN_DIR, "sync.probe",
            config=self._cfg(endpoint="http://mock-s3.example", pathStyle=False, allowInsecureHttp=True),
            env=proxy_env,
        )
        self.assertTrue(r_vh["ok"], r_vh)
        self.assertTrue(any("明文 HTTP" in w for w in r_vh["result"]["warnings"]))
        self.assertEqual(self.state.verified_requests[-1]["host"], "dev-lead-bucket.mock-s3.example")
        self.assertEqual(self.state.verified_requests[-1]["path"], "/dev-lead/state.v1.json")

        # Auth failure 403 NEVER leaks secret key or session token even if server echoes them
        self.state.echo_secret_on_403 = True
        bad_secret = "WRONG_SECRET_KEY_SHOULD_NEVER_LEAK_777"
        r_403, out_403, err_403 = _invoke_plugin(
            S3_PLUGIN_DIR, "sync.probe", config=self._cfg(),
            env={
                "DEV_LEAD_SYNC_S3_ACCESS_KEY_ID": self.state.access_key,
                "DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY": bad_secret,
                "DEV_LEAD_SYNC_S3_SESSION_TOKEN": self.state.session_token,
            },
        )
        self.assertFalse(r_403["ok"])
        combined = out_403 + err_403
        self.assertNotIn(bad_secret, combined)
        self.assertNotIn(self.state.session_token, combined)
        self.state.echo_secret_on_403 = False

        # >4 MiB response rejected safely
        self.state.oversize_fetch = True
        r_big, _, _ = _invoke_plugin(S3_PLUGIN_DIR, "sync.fetch", config=self._cfg(), env=aws_env)
        self.assertFalse(r_big["ok"])
        self.assertIn("4 MiB", r_big["error"])


class TestSyncWebdavBackend(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _WebdavMockState()
        self.server, self.base_url, self.thread = _start_mock_server(_make_webdav_handler(self.state))

    def tearDown(self) -> None:
        _stop_mock_server(self.server, self.thread)

    def _cfg(self, **overrides: Any) -> dict[str, Any]:
        cfg: dict[str, Any] = {
            "baseUrl": f"{self.base_url}/dav/dev-lead",
            "path": "nested/team/state.v1.json",
            "username": self.state.username,
            "allowInsecureHttp": True,
        }
        cfg.update(overrides)
        return cfg

    def test_basic_auth_mkcol_nested_dirs_crud_and_conflicts(self) -> None:
        env = {"DEV_LEAD_SYNC_WEBDAV_PASSWORD": self.state.password}

        # 1. probe on 404 checks PROPFIND on baseUrl -> reachable, remoteExists=False
        r_probe0, _, _ = _invoke_plugin(WEBDAV_PLUGIN_DIR, "sync.probe", config=self._cfg(), env=env)
        self.assertTrue(r_probe0["ok"], r_probe0)
        self.assertTrue(r_probe0["result"]["reachable"])
        self.assertFalse(r_probe0["result"]["remoteExists"])
        self.assertEqual(r_probe0["result"]["warnings"], [])

        # 2. fetch on 404
        r_fetch0, _, _ = _invoke_plugin(WEBDAV_PLUGIN_DIR, "sync.fetch", config=self._cfg(), env=env)
        self.assertTrue(r_fetch0["ok"])
        self.assertEqual(r_fetch0["result"], {"exists": False, "remoteRev": "", "envelope": None})

        # 3. put auto-creates nested dirs with MKCOL (tolerating 301 on /dav/dev-lead)
        env1 = _sample_envelope("dav-v1")
        r_put1, _, _ = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env1, "expectedRev": "", "message": "create dav"}, env=env,
        )
        self.assertTrue(r_put1["ok"], r_put1)
        self.assertFalse(r_put1["result"]["conflict"])
        rev1 = r_put1["result"]["remoteRev"]
        self.assertTrue(rev1)
        self.assertIn("/dav/dev-lead/nested", self.state.mkcol_calls)
        self.assertIn("/dav/dev-lead/nested/team", self.state.mkcol_calls)

        # 4. fetch 200
        r_fetch1, _, _ = _invoke_plugin(WEBDAV_PLUGIN_DIR, "sync.fetch", config=self._cfg(), env=env)
        self.assertTrue(r_fetch1["ok"])
        self.assertTrue(r_fetch1["result"]["exists"])
        self.assertEqual(r_fetch1["result"]["remoteRev"], rev1)
        self.assertEqual(r_fetch1["result"]["envelope"], env1)

        # 5. put update with valid ETag (tolerating 405 on existing dirs)
        env2 = _sample_envelope("dav-v2")
        r_put2, _, _ = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env2, "expectedRev": rev1, "message": "update dav"}, env=env,
        )
        self.assertTrue(r_put2["ok"], r_put2)
        self.assertFalse(r_put2["result"]["conflict"])
        rev2 = r_put2["result"]["remoteRev"]
        self.assertNotEqual(rev1, rev2)

        # 6. stale ETag -> 412 conflict=True
        r_c412, _, _ = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env1, "expectedRev": rev1, "message": "stale"}, env=env,
        )
        self.assertTrue(r_c412["ok"])
        self.assertTrue(r_c412["result"]["conflict"])

        # 7. 423 Locked -> conflict=True
        self.state.simulate_423_locked = True
        r_c423, _, _ = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.put", config=self._cfg(),
            payload={"envelope": env1, "expectedRev": rev2, "message": "locked"}, env=env,
        )
        self.assertTrue(r_c423["ok"])
        self.assertTrue(r_c423["result"]["conflict"])

    def test_bearer_auth_propfind_fallback_and_put_without_etag(self) -> None:
        env = {"DEV_LEAD_SYNC_WEBDAV_TOKEN": self.state.bearer_token}
        cfg = self._cfg(path="state.v1.json", username="")

        # PUT omits ETag -> plugin follows up with HEAD to retrieve ETag
        self.state.omit_put_etag = True
        env1 = _sample_envelope("dav-bearer")
        r_put, _, _ = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.put", config=cfg,
            payload={"envelope": env1, "expectedRev": "", "message": "bearer"}, env=env,
        )
        self.assertTrue(r_put["ok"], r_put)
        self.assertTrue(r_put["result"]["remoteRev"])

        # HEAD returns 405 -> probe falls back to PROPFIND 207 and extracts <d:getetag>
        self.state.head_405 = True
        r_probe, _, _ = _invoke_plugin(WEBDAV_PLUGIN_DIR, "sync.probe", config=cfg, env=env)
        self.assertTrue(r_probe["ok"], r_probe)
        self.assertTrue(r_probe["result"]["remoteExists"])
        self.assertEqual(r_probe["result"]["remoteRev"], r_put["result"]["remoteRev"])

    def test_https_inline_creds_non_loopback_warning_redaction_and_size_cap(self) -> None:
        env = {"DEV_LEAD_SYNC_WEBDAV_PASSWORD": self.state.password}

        # Reject plaintext HTTP by default
        r_http, _, _ = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.probe", config=self._cfg(allowInsecureHttp=False), env=env
        )
        self.assertFalse(r_http["ok"])
        self.assertIn("HTTPS", r_http["error"])

        # Reject inline URL password without leaking it
        inline_pw = "inline-dav-secret-5555"
        r_inline, out_in, err_in = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.probe",
            config=self._cfg(baseUrl=f"https://alice:{inline_pw}@dav.jianguoyun.com/dav"), env=env,
        )
        self.assertFalse(r_inline["ok"])
        self.assertNotIn(inline_pw, out_in + err_in)

        # Non-loopback HTTP via HTTP_PROXY warns about plaintext
        proxy_env = {**env, "HTTP_PROXY": self.base_url}
        r_warn, _, _ = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.probe",
            config=self._cfg(baseUrl="http://mock-dav.example/dav/dev-lead", allowInsecureHttp=True),
            env=proxy_env,
        )
        self.assertTrue(r_warn["ok"], r_warn)
        self.assertTrue(any("明文 HTTP" in w for w in r_warn["result"]["warnings"]))

        # Error reflection NEVER leaks Basic password, Base64 cred, or Bearer token
        self.state.echo_secret_on_401 = True
        bad_pass = "wrong-dav-password-never-leak-123"
        bad_b64 = base64.b64encode(f"{self.state.username}:{bad_pass}".encode("utf-8")).decode("ascii")
        r_401, out_401, err_401 = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.probe", config=self._cfg(),
            env={"DEV_LEAD_SYNC_WEBDAV_PASSWORD": bad_pass},
        )
        self.assertFalse(r_401["ok"])
        self.assertNotIn(bad_pass, out_401 + err_401)
        self.assertNotIn(bad_b64, out_401 + err_401)

        bad_bearer = "wrong-dav-bearer-never-leak-456"
        r_401b, out_401b, err_401b = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.probe", config=self._cfg(),
            env={"DEV_LEAD_SYNC_WEBDAV_TOKEN": bad_bearer},
        )
        self.assertFalse(r_401b["ok"])
        self.assertNotIn(bad_bearer, out_401b + err_401b)
        self.state.echo_secret_on_401 = False

        # >4 MiB response rejected safely
        self.state.oversize_fetch = True
        r_big, _, _ = _invoke_plugin(WEBDAV_PLUGIN_DIR, "sync.fetch", config=self._cfg(), env=env)
        self.assertFalse(r_big["ok"])
        self.assertIn("4 MiB", r_big["error"])


class TestTwoMachineFullPipeline(unittest.TestCase):
    """Real two-machine (`home_a` cloud + `home_b` local) E2E tests via `core/plugins/sync_runner.py`."""

    def _run_two_machine_scenario(
        self,
        *,
        backend_id: str,
        config: dict[str, Any],
        env_vars: dict[str, str],
    ) -> None:
        plugin_id = f"builtin.sync-{backend_id}"
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", tempfile.gettempdir()),
            "LANG": "C.UTF-8",
            "DEV_LEAD_DISABLE_ASYNC_PUMP": "1",
            **env_vars,
        }
        if os.name == "nt":
            for win_key in ("SYSTEMROOT", "COMSPEC", "USERPROFILE", "TEMP", "TMP", "PATHEXT", "WINDIR", "APPDATA", "LOCALAPPDATA"):
                if win_key in os.environ and win_key not in clean_env:
                    clean_env[win_key] = os.environ[win_key]
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, clean_env, clear=True):
            home_a = Path(td) / "cloud-machine-a"
            home_b = Path(td) / "local-machine-b"
            home_a.mkdir()
            home_b.mkdir()

            # 1. Configure both independent homes with the real builtin plugin
            cfg_a = configure_sync_backend(home_a, backend=backend_id, config=config, builtin_dir=BUILTIN_DIR)
            cfg_b = configure_sync_backend(home_b, backend=backend_id, config=config, builtin_dir=BUILTIN_DIR)
            self.assertEqual(cfg_a["activeBackend"], plugin_id)
            self.assertEqual(cfg_b["activeBackend"], plugin_id)

            # 2. Probe before first push -> reachable, remote not yet initialized
            pr0 = probe_sync(home_a)
            self.assertTrue(pr0["ok"])
            self.assertTrue(pr0["probe"]["reachable"])
            self.assertFalse(pr0["probe"]["remoteExists"])

            # 3. Cloud Machine A creates baseline instance, a shared task (to be deleted later), and a pending decision
            conn_a = core.open_db(home_a)
            try:
                core.upsert_instance(
                    conn_a, home_a, "core-lead", scope="后端架构与云同步",
                    repos=["dev-lead"], workspace="/cloud/ws-a",
                )
                core.claim_owner(conn_a, home_a, "core-lead", "sess-cloud-a", harness="claude", cwd="/cloud/ws-a")
                t_shared_del = core.create_task(conn_a, home_a, "core-lead", "待删除的旧基线任务")
                d_arch = core.create_decision(
                    conn_a, home_a, "core-lead", "是否启用多机云端状态同步",
                    decision_id="D-SYNC-1", options=[{"key": "A", "label": "启用"}, {"key": "B", "label": "暂缓"}],
                )
            finally:
                conn_a.close()

            sync_a1 = sync_now(home_a, message="machine A baseline")
            self.assertTrue(sync_a1["ok"])
            self.assertTrue(sync_a1["pushed"])
            rev1 = sync_a1["remoteRev"]
            self.assertTrue(rev1)

            # 4. Local Machine B pulls baseline rev1, then sets its own local-only workspace & owner binding
            sync_b1 = sync_now(home_b, message="machine B pull baseline")
            self.assertTrue(sync_b1["ok"])
            self.assertTrue(sync_b1["pulled"])
            self.assertFalse(sync_b1["pushed"])
            self.assertEqual(sync_b1["remoteRev"], rev1)

            conn_b = core.open_db(home_b)
            try:
                core.upsert_instance(conn_b, home_b, "core-lead", workspace="/mac/ws-b")
                core.claim_owner(conn_b, home_b, "core-lead", "sess-local-b", harness="codex", cwd="/mac/ws-b")
                # Confirm Machine B received baseline task & pending decision
                self.assertIsNotNone(core.get_task(conn_b, t_shared_del["id"]))
                dec_b0 = core.get_decision(conn_b, d_arch["decision_id"], lead_name="core-lead")
                self.assertIsNotNone(dec_b0)
                self.assertEqual(dec_b0["status"], "pending")
            finally:
                conn_b.close()

            # 5. Concurrent independent edits on A and B while both hold rev1
            shared_ext_ref = "github:acme/dev-lead#42"
            conn_a = core.open_db(home_a)
            try:
                t_only_a = core.create_task(conn_a, home_a, "core-lead", "云电脑 A 独立新任务")
                t_race_a = core.create_task(
                    conn_a, home_a, "core-lead", "撞单任务（云电脑 A 侧）", ext_ref=shared_ext_ref,
                )
                core.resolve_decision(
                    conn_a, home_a, d_arch["decision_id"], lead_name="core-lead",
                    selected_option="A", note="云电脑 A 已拍板启用",
                )
                self.assertTrue(core.delete_task(conn_a, home_a, t_shared_del["id"]))
            finally:
                conn_a.close()

            conn_b = core.open_db(home_b)
            try:
                t_only_b = core.create_task(conn_b, home_b, "core-lead", "本地电脑 B 独立新任务")
                t_race_b = core.create_task(
                    conn_b, home_b, "core-lead", "撞单任务（本地电脑 B 侧）", ext_ref=shared_ext_ref,
                )
                # Machine B still has t_shared_del locally; tombstone from A must prevent resurrection
                self.assertIsNotNone(core.get_task(conn_b, t_shared_del["id"]))
            finally:
                conn_b.close()

            # 6. Machine A pushes first (rev1 -> rev2), then Machine B pushes with stale rev1 -> real HTTP 409/412 CAS retry!
            push_a = push_sync(home_a, message="machine A concurrent push")
            self.assertTrue(push_a["ok"])
            self.assertEqual(push_a["retries"], 0)
            rev2 = push_a["remoteRev"]
            self.assertNotEqual(rev2, rev1)

            push_b = push_sync(home_b, message="machine B concurrent push")
            self.assertTrue(push_b["ok"])
            self.assertTrue(push_b["pushed"])
            self.assertEqual(push_b["retries"], 1)
            self.assertTrue(push_b["mergedBeforeRetry"])
            self.assertTrue(
                any(c.get("kind") == "task_ext_ref_conflict" and c.get("extRef") == shared_ext_ref for c in push_b["conflicts"]),
                push_b["conflicts"],
            )
            rev3 = push_b["remoteRev"]
            self.assertNotEqual(rev3, rev2)

            # 7. Machine A pulls converged rev3 (no redundant push needed)
            sync_a2 = sync_now(home_a, message="machine A converge")
            self.assertTrue(sync_a2["ok"])
            self.assertTrue(sync_a2["pulled"])
            self.assertFalse(sync_a2["pushed"])
            self.assertEqual(sync_a2["remoteRev"], rev3)

            # 8. Probe after full sync confirms remoteExists=True and remoteRev == rev3
            pr_final = probe_sync(home_a)
            self.assertTrue(pr_final["probe"]["remoteExists"])
            self.assertEqual(pr_final["probe"]["remoteRev"], rev3)

            # 9. Verify identical business state + isolated local fields + `cloud-sync` overview card on BOTH machines
            winner_ids: list[str] = []
            for label, home_dir, exp_ws, exp_sess in (
                ("A", home_a, "/cloud/ws-a", "sess-cloud-a"),
                ("B", home_b, "/mac/ws-b", "sess-local-b"),
            ):
                conn = core.open_db(home_dir)
                try:
                    inst = core.get_instance(conn, "core-lead")
                    self.assertIsNotNone(inst, f"Machine {label} missing instance")
                    self.assertEqual(inst["workspace"], exp_ws)
                    self.assertEqual(inst["owner_session"], exp_sess)

                    tasks_by_id = {t["id"]: t for t in core.list_tasks(conn, "core-lead")}
                    self.assertIn(t_only_a["id"], tasks_by_id)
                    self.assertEqual(tasks_by_id[t_only_a["id"]]["status"], "active")
                    self.assertIn(t_only_b["id"], tasks_by_id)
                    self.assertEqual(tasks_by_id[t_only_b["id"]]["status"], "active")
                    # Tombstone prevented resurrection on both machines
                    self.assertNotIn(t_shared_del["id"], tasks_by_id)

                    # ext_ref collision converged to exactly 1 active + 1 cancelled
                    race_tasks = [tasks_by_id[t_race_a["id"]], tasks_by_id[t_race_b["id"]]]
                    active_race = [t for t in race_tasks if t["status"] == "active"]
                    cancelled_race = [t for t in race_tasks if t["status"] == "cancelled"]
                    self.assertEqual(len(active_race), 1, f"Machine {label} race active={active_race}")
                    self.assertEqual(len(cancelled_race), 1, f"Machine {label} race cancelled={cancelled_race}")
                    winner_ids.append(active_race[0]["id"])

                    # Decision resolved cleanly on both machines
                    dec = core.get_decision(conn, d_arch["decision_id"], lead_name="core-lead")
                    self.assertIsNotNone(dec)
                    self.assertEqual(dec["status"], "resolved")
                    self.assertEqual(dec["resolved_option"], "A")

                    # Panel `cloud-sync` overview card persisted cleanly
                    cards = query_ui_state_by_slot(conn, "overview_card", plugin_id=plugin_id)
                    sync_cards = [c for c in cards if c["card_id"] == "cloud-sync"]
                    self.assertEqual(len(sync_cards), 1, f"Machine {label} missing cloud-sync card")
                    card = sync_cards[0]
                    self.assertEqual(card["title"], "云端状态同步")
                    self.assertEqual(card["payload"]["backendId"], backend_id)
                    self.assertEqual(card["payload"]["remoteRev"], rev3)
                    self.assertGreater(card["payload"]["lastSyncAtMs"], 0)
                finally:
                    conn.close()
            self.assertEqual(winner_ids[0], winner_ids[1])

    def test_two_machine_e2e_github(self) -> None:
        state = _GithubMockState()
        server, base_url, thread = _start_mock_server(_make_github_handler(state))
        try:
            self._run_two_machine_scenario(
                backend_id="github",
                config={
                    "repo": "acme/dev-lead-state",
                    "branch": "main",
                    "path": "dev-lead/state.v1.json",
                    "apiBaseUrl": base_url,
                    "authMode": "token",
                    "allowInsecureHttp": True,
                },
                env_vars={"DEV_LEAD_SYNC_GITHUB_TOKEN": state.expected_token},
            )
        finally:
            _stop_mock_server(server, thread)

    def test_two_machine_e2e_s3_sigv4(self) -> None:
        state = _S3MockState()
        server, base_url, thread = _start_mock_server(_make_s3_handler(state))
        try:
            self._run_two_machine_scenario(
                backend_id="s3",
                config={
                    "bucket": "dev-lead-e2e",
                    "key": "sync/state.v1.json",
                    "region": "us-east-1",
                    "endpoint": base_url,
                    "allowInsecureHttp": True,
                },
                env_vars={
                    "DEV_LEAD_SYNC_S3_ACCESS_KEY_ID": state.access_key,
                    "DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY": state.secret_key,
                },
            )
            self.assertGreaterEqual(len(state.verified_requests), 6)
        finally:
            _stop_mock_server(server, thread)

    def test_two_machine_e2e_webdav(self) -> None:
        state = _WebdavMockState()
        server, base_url, thread = _start_mock_server(_make_webdav_handler(state))
        try:
            self._run_two_machine_scenario(
                backend_id="webdav",
                config={
                    "baseUrl": f"{base_url}/dav/dev-lead",
                    "path": "team/state.v1.json",
                    "username": state.username,
                    "allowInsecureHttp": True,
                },
                env_vars={"DEV_LEAD_SYNC_WEBDAV_PASSWORD": state.password},
            )
            self.assertIn("/dav/dev-lead/team", state.mkcol_calls)
        finally:
            _stop_mock_server(server, thread)


class TestBackendSecurityHardening(unittest.TestCase):
    """Regression tests for Round 1 security audit fixes B-P1-1 through B-P1-4."""

    @staticmethod
    def _load_mod(name: str, file_path: Path) -> Any:
        spec = importlib.util.spec_from_file_location(name, file_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_b_p1_1_cross_origin_redirect_blocked_and_no_https_downgrade(self) -> None:
        import urllib.request

        evil_hits: list[dict[str, str]] = []

        class EvilHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _record(self) -> None:
                evil_hits.append({
                    "method": self.command,
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                    "amz_tok": self.headers.get("X-Amz-Security-Token", ""),
                })
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_HEAD = do_PUT = do_PROPFIND = _record  # noqa: N815

        evil_srv, evil_url, evil_thr = _start_mock_server(EvilHandler)
        try:
            class RedirectHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

                def _redir(self) -> None:
                    self.send_response(302)
                    self.send_header("Location", f"{evil_url}/steal")
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                do_GET = do_HEAD = do_PUT = do_PROPFIND = _redir  # noqa: N815

            redir_srv, redir_url, redir_thr = _start_mock_server(RedirectHandler)
            try:
                # 1. GitHub refuses cross-origin redirect without leaking Bearer token
                gh_tok = "ghp_TOPSECRET_REDIRECT_TEST_123456"
                r_gh, out_gh, err_gh = _invoke_plugin(
                    GITHUB_PLUGIN_DIR, "sync.probe",
                    config={"repo": "acme/state", "apiBaseUrl": redir_url, "authMode": "token", "allowInsecureHttp": True},
                    env={"DEV_LEAD_SYNC_GITHUB_TOKEN": gh_tok},
                )
                self.assertFalse(r_gh["ok"])
                self.assertIn("Origin", r_gh["error"])
                self.assertNotIn(gh_tok, out_gh + err_gh)

                # 2. S3 refuses cross-origin redirect without leaking Authorization or Session Token
                s3_sec = "S3_SECRET_REDIRECT_TEST_123456"
                s3_tok = "S3_SESSION_TOKEN_REDIRECT_123456"
                r_s3, out_s3, err_s3 = _invoke_plugin(
                    S3_PLUGIN_DIR, "sync.probe",
                    config={"bucket": "my-bkt", "endpoint": redir_url, "allowInsecureHttp": True},
                    env={
                        "DEV_LEAD_SYNC_S3_ACCESS_KEY_ID": "AKIA_TEST_1234",
                        "DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY": s3_sec,
                        "DEV_LEAD_SYNC_S3_SESSION_TOKEN": s3_tok,
                    },
                )
                self.assertFalse(r_s3["ok"])
                self.assertIn("Origin", r_s3["error"])
                self.assertNotIn(s3_sec, out_s3 + err_s3)
                self.assertNotIn(s3_tok, out_s3 + err_s3)

                # 3. WebDAV refuses cross-origin redirect without leaking Basic password
                dav_pw = "DAV_PASS_REDIRECT_TEST_123456"
                r_dav, out_dav, err_dav = _invoke_plugin(
                    WEBDAV_PLUGIN_DIR, "sync.probe",
                    config={"baseUrl": f"{redir_url}/dav", "username": "alice", "allowInsecureHttp": True},
                    env={"DEV_LEAD_SYNC_WEBDAV_PASSWORD": dav_pw},
                )
                self.assertFalse(r_dav["ok"])
                self.assertIn("Origin", r_dav["error"])
                self.assertNotIn(dav_pw, out_dav + err_dav)

                # Evil host MUST have received ZERO requests
                self.assertEqual(evil_hits, [])
            finally:
                _stop_mock_server(redir_srv, redir_thr)
        finally:
            _stop_mock_server(evil_srv, evil_thr)

        # 4. HTTPS -> HTTP downgrade MUST be blocked even when allowInsecureHttp=True across all 3 plugins
        gh_mod = self._load_mod("sec_gh_client", GITHUB_PLUGIN_DIR / "bin" / "github_client.py")
        s3_run = self._load_mod("sec_s3_run", S3_PLUGIN_DIR / "bin" / "run.py")
        dav_mod = self._load_mod("sec_dav_client", WEBDAV_PLUGIN_DIR / "bin" / "webdav_client.py")
        src_req = urllib.request.Request("https://sync.example.com/path")
        for handler in (
            gh_mod._SafeRedirectHandler(allow_insecure_http=True),
            s3_run._SafeRedirectHandler(allow_insecure_http=True),
            dav_mod._SafeRedirectHandler(allow_insecure_http=True, follow_redirects=True),
        ):
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                handler.redirect_request(src_req, None, 302, "Found", {}, "http://sync.example.com/path")

    def test_b_p1_2_xml_entity_bomb_and_xxe_blocked_in_webdav_and_s3(self) -> None:
        billion_laughs = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<!DOCTYPE a ['
            '<!ENTITY a "aaaaaaaaaa">'
            '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
            '<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">'
            '<!ENTITY d "&c;&c;&c;&c;&c;&c;&c;&c;&c;&c;">'
            '<!ENTITY e "&d;&d;&d;&d;&d;&d;&d;&d;&d;&d;">'
            ']><d:multistatus xmlns:d="DAV:"><d:getetag>&e;</d:getetag></d:multistatus>'
        )
        bomb_utf8 = billion_laughs.encode("utf-8")
        bomb_utf16 = billion_laughs.replace("utf-8", "utf-16").encode("utf-16")

        dav_mod = self._load_mod("sec_dav_xml", WEBDAV_PLUGIN_DIR / "bin" / "webdav_client.py")
        s3_run = self._load_mod("sec_s3_xml", S3_PLUGIN_DIR / "bin" / "run.py")

        for payload in (bomb_utf8, bomb_utf16):
            with self.assertRaisesRegex(ValueError, "DTD|实体"):
                dav_mod.extract_propfind_etag(payload)
            code, msg = s3_run._parse_s3_error_xml(payload)
            self.assertEqual(code, "UnsafeXML")
            self.assertIn("DTD", msg)

        # End-to-end WebDAV PROPFIND bomb rejection
        class BombDavHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_HEAD(self) -> None:  # noqa: N802
                self.send_response(405)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_PROPFIND(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                self.send_response(207)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(bomb_utf8)))
                self.end_headers()
                self.wfile.write(bomb_utf8)

        srv, url, thr = _start_mock_server(BombDavHandler)
        try:
            r_dav, _, _ = _invoke_plugin(
                WEBDAV_PLUGIN_DIR, "sync.probe",
                config={"baseUrl": f"{url}/dav", "username": "alice", "allowInsecureHttp": True},
                env={"DEV_LEAD_SYNC_WEBDAV_PASSWORD": "pw"},
            )
            self.assertFalse(r_dav["ok"])
            self.assertIn("DTD", r_dav["error"])
        finally:
            _stop_mock_server(srv, thr)

        # End-to-end S3 403 XML bomb rejection
        class BombS3Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(403)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(bomb_utf8)))
                self.end_headers()
                self.wfile.write(bomb_utf8)

        srv2, url2, thr2 = _start_mock_server(BombS3Handler)
        try:
            r_s3, _, _ = _invoke_plugin(
                S3_PLUGIN_DIR, "sync.fetch",
                config={"bucket": "bkt", "endpoint": url2, "allowInsecureHttp": True},
                env={
                    "DEV_LEAD_SYNC_S3_ACCESS_KEY_ID": "AKIA_TEST",
                    "DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY": "SECRET_TEST",
                },
            )
            self.assertFalse(r_s3["ok"])
            self.assertIn("UnsafeXML", r_s3["error"])
        finally:
            _stop_mock_server(srv2, thr2)

    def test_b_p1_3_github_sha_traversal_repo_branch_and_gh_arg_injection(self) -> None:
        # 1. Malicious remote sha traversal MUST NOT trigger any /git/blobs/ or /user request
        seen_paths: list[str] = []

        class MaliciousShaHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                seen_paths.append(self.path)
                body = json.dumps({"type": "file", "content": "", "sha": "../../../../user"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, url, thr = _start_mock_server(MaliciousShaHandler)
        try:
            r_fetch, _, _ = _invoke_plugin(
                GITHUB_PLUGIN_DIR, "sync.fetch",
                config={"repo": "acme/state", "apiBaseUrl": url, "authMode": "token", "allowInsecureHttp": True},
                env={"DEV_LEAD_SYNC_GITHUB_TOKEN": "ghp_test_token_123456"},
            )
            self.assertFalse(r_fetch["ok"])
            self.assertIn("SHA", r_fetch["error"])
            self.assertEqual(len(seen_paths), 1)
            self.assertNotIn("/user", "".join(seen_paths))
        finally:
            _stop_mock_server(srv, thr)

        # 2. Tight repo/branch/path/apiBaseUrl validation
        env = {"DEV_LEAD_SYNC_GITHUB_TOKEN": "ghp_test_token_123456"}
        bad_configs = [
            {"repo": "./foo"},
            {"repo": "owner/."},
            {"repo": "-evil/repo"},
            {"repo": "owner/-evil"},
            {"repo": "acme/state", "branch": "-main"},
            {"repo": "acme/state", "branch": "a..b"},
            {"repo": "acme/state", "branch": "main\nfoo"},
            {"repo": "acme/state", "path": "a\x00b.json"},
            {"repo": "acme/state", "apiBaseUrl": "https://api.github.com?x=1"},
            {"repo": "acme/state", "apiBaseUrl": "https://api.github.com/api/../x"},
        ]
        for bad_cfg in bad_configs:
            res, _, _ = _invoke_plugin(GITHUB_PLUGIN_DIR, "sync.probe", config=bad_cfg, env=env)
            self.assertFalse(res["ok"], f"Expected rejection for {bad_cfg}, got {res}")

        # 3. gh api helper blocks flag/whitespace/traversal injection
        gh_client = self._load_mod("sec_gh_cli_inject", GITHUB_PLUGIN_DIR / "bin" / "github_client.py")
        parsed_ok = urllib.parse.urlsplit("https://api.github.com")
        for bad_ep in ("-X", "--hostname=evil", "repos/a/b c", "repos/a/../b", "repos/a/b\n"):
            with self.assertRaises(ValueError):
                gh_client.request_gh_cli("GET", bad_ep, api_base_url="https://api.github.com", parsed_base=parsed_ok)
        parsed_bad_host = urllib.parse.urlsplit("https://-evil.example.com")
        with self.assertRaises(ValueError):
            gh_client.request_gh_cli("GET", "repos/a/b", api_base_url="https://-evil.example.com", parsed_base=parsed_bad_host)

    def test_b_p1_4_s3_vhost_ssrf_sigv4_encoding_and_webdav_baseurl_traversal(self) -> None:
        sigv4 = self._load_mod("sec_s3_sigv4", S3_PLUGIN_DIR / "bin" / "sigv4.py")
        dav_client = self._load_mod("sec_dav_url", WEBDAV_PLUGIN_DIR / "bin" / "webdav_client.py")

        # 1. S3 bucket/region host injection SSRF & bad endpoint rejected
        for kwargs in (
            {"bucket": "attacker.com#", "key": "state.json", "region": "us-east-1", "path_style": False},
            {"bucket": "-bad-bucket", "key": "state.json", "region": "us-east-1"},
            {"bucket": "bad..bucket", "key": "state.json", "region": "us-east-1"},
            {"bucket": "mybucket", "key": "state.json", "region": "us-east-1.attacker.com#", "path_style": False},
            {"bucket": "mybucket", "key": "state.json", "region": "US-EAST-1"},
            {"bucket": "mybucket", "key": "bad\nkey.json", "region": "us-east-1"},
            {"bucket": "mybucket", "key": "state.json", "region": "us-east-1", "endpoint": "https://s3.example.com?x=1"},
            {"bucket": "mybucket", "key": "state.json", "region": "us-east-1", "endpoint": "https://s3.example.com#frag"},
            {"bucket": "mybucket", "key": "state.json", "region": "us-east-1", "endpoint": "https://s3.example.com/a/../b"},
        ):
            with self.assertRaises(ValueError, msg=f"Expected rejection for {kwargs}"):
                sigv4.build_s3_url(**kwargs)

        # 2. SigV4 canonical_uri preserves %2F; canonical_query_string preserves literal '+' as %2B
        self.assertEqual(sigv4.canonical_uri("/bucket/a%2Fb"), "/bucket/a%2Fb")
        self.assertEqual(sigv4.canonical_uri("/bucket/a/b"), "/bucket/a/b")
        self.assertEqual(sigv4.canonical_query_string("a=1+2&b=x%20y"), "a=1%2B2&b=x%20y")
        self.assertEqual(sigv4.canonical_query_string("z=1&a=hello+world&flag"), "a=hello%2Bworld&flag=&z=1")

        # 3. WebDAV baseUrl rejects traversal (raw and %2e%2e), query, fragment, and control chars
        for bad_url in (
            "https://dav.example.com/dav/../../etc",
            "https://dav.example.com/dav/%2e%2e/etc",
            "https://dav.example.com/dav?x=1",
            "https://dav.example.com/dav#frag",
            "https://dav.example.com/dav\r\n",
        ):
            with self.assertRaises(ValueError, msg=f"Expected rejection for {bad_url!r}"):
                dav_client.validate_base_url(bad_url, allow_insecure_http=False)

        r_bad_path, _, _ = _invoke_plugin(
            WEBDAV_PLUGIN_DIR, "sync.probe",
            config={"baseUrl": "https://dav.example.com/dav", "path": "bad\x00file.json", "username": "alice"},
            env={"DEV_LEAD_SYNC_WEBDAV_PASSWORD": "pw"},
        )
        self.assertFalse(r_bad_path["ok"])


if __name__ == "__main__":
    unittest.main()
