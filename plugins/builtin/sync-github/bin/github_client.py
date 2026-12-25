"""GitHub REST API and `gh api` transport helpers for `builtin.sync-github`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterable

HTTP_TIMEOUT_SEC = 15.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 64 * 1024
DEFAULT_API_BASE_URL = "https://api.github.com"

_ENV_SECRET_KEYS = ("DEV_LEAD_SYNC_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(bearer|basic|token)\s+[^\s,;'\")\}\]]+"
)
_URL_CRED_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")
_GH_TOKEN_RE = re.compile(r"\b(gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})\b")
_HTTP_STATUS_LINE_RE = re.compile(r"^HTTP/\d(?:\.\d)?\s+(\d{3})\b")
_STDERR_HTTP_RE = re.compile(r"\bHTTP\s+(\d{3})\b")


@dataclass(frozen=True)
class ApiResponse:
    """Normalized HTTP response returned by either `urllib` or `gh api`."""

    status: int
    body: bytes
    headers: dict[str, str]

    def json_or_none(self) -> Any:
        if not self.body:
            return None
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None


def collect_env_secrets() -> list[str]:
    """Collect active GitHub token values from environment for output redaction."""
    values: list[str] = []
    for key in _ENV_SECRET_KEYS:
        val = os.environ.get(key, "").strip()
        if val:
            values.append(val)
    return values


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub tokens, Authorization headers, and embedded URL credentials from text."""
    out = str(text or "")
    candidates: set[str] = set()
    for raw in (*collect_env_secrets(), *extra_secrets):
        s = str(raw or "").strip()
        if len(s) >= 4:
            candidates.add(s)
            candidates.add(urllib.parse.quote(s, safe=""))
            candidates.add(urllib.parse.quote_plus(s))
    for secret in sorted(candidates, key=len, reverse=True):
        out = out.replace(secret, "[已脱敏]")
    out = _AUTH_HEADER_RE.sub(r"\1\2 [已脱敏]", out)
    out = _URL_CRED_RE.sub(r"\1[已脱敏]:[已脱敏]@", out)
    out = _GH_TOKEN_RE.sub("[已脱敏]", out)
    return out[:600]


def is_loopback_host(hostname: str) -> bool:
    """Return True for localhost and loopback IP addresses."""
    host = (hostname or "").strip().lower().strip("[]")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _url_origin(parsed: urllib.parse.SplitResult) -> tuple[str, str, int]:
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    default_port = 443 if scheme == "https" else 80
    return scheme, host, (parsed.port if parsed.port is not None else default_port)


def validate_base_url(
    raw_url: str,
    *,
    allow_insecure_http: bool,
    for_config: bool = True,
) -> tuple[str, urllib.parse.SplitResult]:
    """Enforce HTTPS by default and reject embedded credentials, control chars, or invalid schemes."""
    raw_str = str(raw_url or "")
    if _has_control_chars(raw_str):
        raise ValueError("apiBaseUrl 禁止包含控制字符。")
    text = raw_str.strip() or DEFAULT_API_BASE_URL
    parsed = urllib.parse.urlsplit(text)
    scheme = parsed.scheme.lower()
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("apiBaseUrl 禁止内嵌用户名或密码，请删除 URL 凭据并改用环境变量配置 Token。")
    hostname = parsed.hostname or ""
    if scheme not in ("https", "http") or not hostname or hostname.startswith("-") or any(c.isspace() for c in hostname):
        raise ValueError("apiBaseUrl 必须是合法的 https:// 地址（本地调试可显式开启 allowInsecureHttp 使用 http://）。")
    if scheme == "http" and not allow_insecure_http:
        raise ValueError("默认强制使用 HTTPS，已拒绝明文 http:// 地址；如仅在本地联调，请显式设置 allowInsecureHttp=true。")
    if for_config:
        if "?" in text or "#" in text or parsed.query or parsed.fragment:
            raise ValueError("apiBaseUrl 禁止包含查询参数（?）或锚点（#）。")
        raw_segs = [seg for seg in parsed.path.split("/") if seg]
        if any(seg in (".", "..") or urllib.parse.unquote(seg) in (".", "..") for seg in raw_segs):
            raise ValueError("apiBaseUrl 路径中禁止包含 '.' 或 '..' 目录穿越片段。")
    return text.rstrip("/"), parsed


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_insecure_http: bool) -> None:
        super().__init__()
        self._allow_insecure_http = allow_insecure_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        _, dst = validate_base_url(resolved, allow_insecure_http=self._allow_insecure_http, for_config=False)
        src = urllib.parse.urlsplit(req.full_url)
        if src.scheme.lower() == "https" and dst.scheme.lower() != "https":
            raise ValueError("安全拦截：禁止从 HTTPS 降级重定向至明文 HTTP 地址，请核对服务端配置。")
        if _url_origin(src) != _url_origin(dst):
            raise ValueError("安全拦截：禁止跨 Origin 重定向以防 GitHub Token 泄露，请核对 apiBaseUrl 配置。")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _read_bounded(stream: Any, *, limit: int = MAX_RESPONSE_BYTES, headers: Any = None) -> bytes:
    if headers is not None:
        raw_len = headers.get("Content-Length")
        if raw_len is not None:
            try:
                if int(str(raw_len).strip()) > limit:
                    raise RuntimeError(f"远端响应体积超过 {limit // (1024 * 1024)} MiB 上限，已中止读取。")
            except ValueError:
                pass
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise RuntimeError(f"远端响应体积超过 {limit // (1024 * 1024)} MiB 上限，已中止读取。")
        chunks.append(chunk)
    return b"".join(chunks)


def request_urllib(
    method: str,
    url: str,
    *,
    token: str,
    allow_insecure_http: bool,
    json_body: dict[str, Any] | None = None,
    timeout_sec: float = HTTP_TIMEOUT_SEC,
) -> ApiResponse:
    """Execute a GitHub REST API request with stdlib `urllib.request`."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "dev-lead-sync-github/1.0",
    }
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_insecure_http))
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            body = _read_bounded(resp, limit=MAX_RESPONSE_BYTES, headers=resp.headers)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return ApiResponse(status=int(getattr(resp, "status", 200)), body=body, headers=resp_headers)
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read(MAX_ERROR_BODY_BYTES)
        except Exception:
            err_body = b""
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        return ApiResponse(status=int(exc.code), body=err_body, headers=resp_headers)
    except urllib.error.URLError as exc:
        reason = redact_text(str(exc.reason), [token])
        raise RuntimeError(f"无法连接 GitHub API：{reason}，请检查网络、代理设置或 apiBaseUrl。") from exc
    except TimeoutError as exc:
        raise RuntimeError(f"请求 GitHub API 超时（>{int(timeout_sec)}s），请检查网络连通性后重试。") from exc


def _parse_gh_http_output(raw_stdout: bytes, raw_stderr: bytes, returncode: int) -> ApiResponse:
    remaining = raw_stdout
    if remaining[:32].decode("ascii", errors="ignore").startswith("HTTP/"):
        status = 200 if returncode == 0 else 500
        headers: dict[str, str] = {}
        while remaining[:32].decode("ascii", errors="ignore").startswith("HTTP/"):
            sep = b"\r\n\r\n" if b"\r\n\r\n" in remaining else b"\n\n"
            head_bytes, found_sep, body = remaining.partition(sep)
            lines = head_bytes.decode("iso-8859-1", errors="replace").splitlines()
            if lines:
                match = _HTTP_STATUS_LINE_RE.match(lines[0].strip())
                if match:
                    status = int(match.group(1))
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            remaining = body
            if not found_sep or not remaining[:32].decode("ascii", errors="ignore").startswith("HTTP/"):
                break
        return ApiResponse(status=status, body=remaining, headers=headers)

    if returncode == 0:
        return ApiResponse(status=200, body=raw_stdout, headers={})

    stderr_text = raw_stderr.decode("utf-8", errors="replace").strip()
    m = _STDERR_HTTP_RE.search(stderr_text)
    if m:
        body = raw_stdout if raw_stdout.strip() else stderr_text.encode("utf-8")
        return ApiResponse(status=int(m.group(1)), body=body, headers={})
    detail = redact_text(stderr_text or raw_stdout.decode("utf-8", errors="replace").strip() or f"退出码 {returncode}")
    raise RuntimeError(f"调用本机 gh CLI 失败：{detail}；请确认已安装 gh 且执行过 gh auth login。")


def request_gh_cli(
    method: str,
    endpoint: str,
    *,
    api_base_url: str,
    parsed_base: urllib.parse.SplitResult,
    json_body: dict[str, Any] | None = None,
    timeout_sec: float = HTTP_TIMEOUT_SEC,
) -> ApiResponse:
    """Execute a GitHub API request through local `gh api -i`."""
    raw_ep = str(endpoint or "")
    if _has_control_chars(raw_ep):
        raise ValueError("非法的 GitHub API 路径参数，已拒绝执行 gh api。")
    clean_ep = raw_ep.strip()
    if (
        not clean_ep
        or clean_ep.startswith("-")
        or any(ch.isspace() for ch in clean_ep)
    ):
        raise ValueError("非法的 GitHub API 路径参数，已拒绝执行 gh api。")
    ep_path = urllib.parse.urlsplit(clean_ep).path
    if any(seg in (".", "..") or urllib.parse.unquote(seg) in (".", "..") for seg in ep_path.split("/") if seg):
        raise ValueError("GitHub API 路径中禁止包含目录穿越片段。")

    gh_bin = os.environ.get("DEV_LEAD_GH_BIN", "").strip() or "gh"
    cmd = [
        gh_bin, "api", "-i", "-X", method.upper(),
        "-H", "Accept: application/vnd.github+json",
        "-H", "X-GitHub-Api-Version: 2022-11-28",
    ]
    if api_base_url != DEFAULT_API_BASE_URL and parsed_base.hostname and parsed_base.hostname.lower() != "api.github.com":
        host = parsed_base.hostname.strip()
        if host.startswith("-") or _has_control_chars(host) or any(ch.isspace() for ch in host):
            raise ValueError("apiBaseUrl 主机名非法，已拒绝透传给 gh api。")
        cmd.append(f"--hostname={host}")
    if json_body is not None:
        cmd.extend(["--input", "-"])
    cmd.extend(["--", clean_ep])

    stdin_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "未检测到 GitHub Token 环境变量（DEV_LEAD_SYNC_GITHUB_TOKEN / GITHUB_TOKEN / GH_TOKEN），"
            "且本机未找到 gh 命令；请配置 Token 环境变量或安装并登录 gh CLI。"
        ) from exc

    try:
        raw_out, raw_err = proc.communicate(input=stdin_bytes, timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.communicate()
        raise RuntimeError(f"调用 gh api 超时（>{int(timeout_sec)}s），请检查网络连通性。") from exc

    if len(raw_out) > MAX_RESPONSE_BYTES + 65536:
        raise RuntimeError("gh api 返回内容超过 4 MiB 上限，已中止解析。")
    return _parse_gh_http_output(raw_out, raw_err[:MAX_ERROR_BODY_BYTES], proc.returncode)
