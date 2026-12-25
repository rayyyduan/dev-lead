"""WebDAV HTTP/XML transport and credential redaction helpers for `builtin.sync-webdav`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import base64
import ipaddress
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from dataclasses import dataclass
from typing import Any, Iterable

HTTP_TIMEOUT_SEC = 15.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 64 * 1024
MAX_XML_BYTES = 256 * 1024


class _UnsafeXmlError(ValueError):
    """Raised when XML contains forbidden DTD/ENTITY declarations or exceeds safe size."""

PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:"><d:prop><d:getetag/><d:resourcetype/></d:prop></d:propfind>'
)

_ENV_SECRET_KEYS = ("DEV_LEAD_SYNC_WEBDAV_TOKEN", "DEV_LEAD_SYNC_WEBDAV_PASSWORD")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(bearer|basic)\s+[^\s,;'\")\}\]]+"
)
_URL_CRED_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")


@dataclass(frozen=True)
class DavResponse:
    status: int
    body: bytes
    headers: dict[str, str]


def clean_etag(raw: str | None) -> str:
    """Strip surrounding quotes and weak prefix (`W/`) from an ETag."""
    text = str(raw or "").strip()
    if text.startswith(("W/", "w/")):
        text = text[2:].strip()
    return text.strip('"').strip()


def is_loopback_host(hostname: str) -> bool:
    """Return True for localhost and loopback IP addresses."""
    host = (hostname or "").strip().lower().strip("[]")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def collect_env_secrets() -> list[str]:
    values: list[str] = []
    for key in _ENV_SECRET_KEYS:
        val = os.environ.get(key, "").strip()
        if val:
            values.append(val)
    return values


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub Bearer tokens, Basic passwords/Base64 strings, and embedded URL credentials."""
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
    return out[:600]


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
    """Validate WebDAV URL, enforcing HTTPS by default and forbidding inline credentials or traversal."""
    raw_str = str(raw_url or "")
    if _has_control_chars(raw_str):
        raise ValueError("baseUrl 禁止包含控制字符。")
    text = raw_str.strip()
    if not text:
        raise ValueError("缺少必填配置项 baseUrl（例如 https://dav.jianguoyun.com/dav/dev-lead）。")
    parsed = urllib.parse.urlsplit(text)
    scheme = parsed.scheme.lower()
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("baseUrl 禁止内嵌用户名或密码，请删除 URL 凭据并改用环境变量配置密码或 Token。")
    hostname = parsed.hostname or ""
    if scheme not in ("https", "http") or not hostname or hostname.startswith("-") or any(c.isspace() for c in hostname):
        raise ValueError("baseUrl 必须是合法的 https:// 地址（本地调试可显式开启 allowInsecureHttp 使用 http://）。")
    if scheme == "http" and not allow_insecure_http:
        raise ValueError("默认强制使用 HTTPS，已拒绝明文 http:// 地址；如仅在本地联调，请显式设置 allowInsecureHttp=true。")
    if for_config:
        if "?" in text or "#" in text or parsed.query or parsed.fragment:
            raise ValueError("baseUrl 禁止包含查询参数（?）或锚点（#）。")
        raw_segs = [seg for seg in parsed.path.split("/") if seg]
        if any(seg in (".", "..") or urllib.parse.unquote(seg) in (".", "..") for seg in raw_segs):
            raise ValueError("baseUrl 路径中禁止包含 '.' 或 '..' 目录穿越片段。")
    return text.rstrip("/"), parsed


def build_auth_header(config: dict[str, Any]) -> tuple[str, list[str], str]:
    """Build Authorization header from env vars (Bearer first, otherwise Basic Auth)."""
    bearer = os.environ.get("DEV_LEAD_SYNC_WEBDAV_TOKEN", "").strip()
    if bearer:
        return f"Bearer {bearer}", [bearer], "bearer"

    password = os.environ.get("DEV_LEAD_SYNC_WEBDAV_PASSWORD", "").strip()
    if not password:
        raise ValueError(
            "未检测到 WebDAV 鉴权环境变量，请设置 DEV_LEAD_SYNC_WEBDAV_TOKEN（Bearer 模式），"
            "或设置 DEV_LEAD_SYNC_WEBDAV_PASSWORD 与用户名（Basic 模式）。"
        )
    username = (
        os.environ.get("DEV_LEAD_SYNC_WEBDAV_USERNAME", "").strip()
        or str(config.get("username") or "").strip()
    )
    if not username:
        raise ValueError(
            "使用 WebDAV Basic 鉴权时缺少用户名，请设置环境变量 DEV_LEAD_SYNC_WEBDAV_USERNAME 或配置 config.username。"
        )
    raw_pair = f"{username}:{password}".encode("utf-8")
    b64_cred = base64.b64encode(raw_pair).decode("ascii")
    return f"Basic {b64_cred}", [password, b64_cred], "basic"


def _safe_parse_xml(xml_bytes: bytes, *, max_bytes: int = MAX_XML_BYTES) -> ET.Element:
    if len(xml_bytes) > max_bytes:
        raise _UnsafeXmlError("PROPFIND XML 响应体超过安全上限，已拒绝解析。")

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise _UnsafeXmlError("WebDAV PROPFIND 响应包含 DTD 或实体声明，已拒绝解析以防实体扩展攻击。")

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _forbid
    parser.EntityDeclHandler = _forbid
    parser.UnparsedEntityDeclHandler = _forbid
    parser.ExternalEntityRefHandler = _forbid
    parser.NotationDeclHandler = _forbid
    try:
        parser.Parse(xml_bytes, True)
    except _UnsafeXmlError:
        raise
    except expat.ExpatError as exc:
        raise ET.ParseError(str(exc)) from exc
    return ET.fromstring(xml_bytes)


def extract_propfind_etag(xml_bytes: bytes) -> str:
    """Safely extract `<getetag>` from a WebDAV 207 Multi-Status XML response (blocks DTD/XXE)."""
    if not xml_bytes:
        return ""
    try:
        root = _safe_parse_xml(xml_bytes)
    except _UnsafeXmlError:
        raise
    except ET.ParseError:
        return ""
    for elem in root.iter():
        tag = elem.tag.split("}", 1)[-1].lower()
        if tag == "getetag" and elem.text and elem.text.strip():
            return clean_etag(elem.text)
    return ""


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_insecure_http: bool, follow_redirects: bool) -> None:
        super().__init__()
        self._allow_insecure_http = allow_insecure_http
        self._follow_redirects = follow_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not self._follow_redirects:
            return None
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        _, dst = validate_base_url(resolved, allow_insecure_http=self._allow_insecure_http, for_config=False)
        src = urllib.parse.urlsplit(req.full_url)
        if src.scheme.lower() == "https" and dst.scheme.lower() != "https":
            raise ValueError("安全拦截：禁止从 HTTPS 降级重定向至明文 HTTP 地址，请核对 WebDAV 服务配置。")
        if _url_origin(src) != _url_origin(dst):
            raise ValueError("安全拦截：禁止跨 Origin 重定向以防 WebDAV 凭据泄露，请核对 baseUrl 配置。")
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


def send_webdav_request(
    method: str,
    url: str,
    *,
    auth_header: str,
    secrets: list[str],
    allow_insecure_http: bool,
    body: bytes | None = None,
    extra_headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
    timeout_sec: float = HTTP_TIMEOUT_SEC,
) -> DavResponse:
    """Execute a WebDAV HTTP request with bounded body reading and timeout protection."""
    headers: dict[str, str] = {
        "Authorization": auth_header,
        "User-Agent": "dev-lead-sync-webdav/1.0",
    }
    if extra_headers:
        headers.update(extra_headers)

    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_insecure_http, follow_redirects))
    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            resp_body = b"" if method.upper() == "HEAD" else _read_bounded(resp, headers=resp.headers)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return DavResponse(status=int(getattr(resp, "status", 200)), body=resp_body, headers=resp_headers)
    except urllib.error.HTTPError as exc:
        try:
            err_body = b"" if method.upper() == "HEAD" else exc.read(MAX_ERROR_BODY_BYTES)
        except Exception:
            err_body = b""
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        return DavResponse(status=int(exc.code), body=err_body, headers=resp_headers)
    except urllib.error.URLError as exc:
        reason = redact_text(str(exc.reason), secrets)
        raise RuntimeError(f"无法连接 WebDAV 服务：{reason}，请检查 baseUrl、网络或代理配置。") from exc
    except TimeoutError as exc:
        raise RuntimeError(f"请求 WebDAV 服务超时（>{int(timeout_sec)}s），请检查网络连通性后重试。") from exc
