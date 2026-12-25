"""Pure stdlib AWS Signature Version 4 signer and URL/security helpers for `builtin.sync-s3`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import urllib.parse
from datetime import datetime, timezone
from typing import Iterable

ALGORITHM = "AWS4-HMAC-SHA256"
_ENV_SECRET_KEYS = (
    "DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY",
    "AWS_SECRET_ACCESS_KEY",
    "DEV_LEAD_SYNC_S3_SESSION_TOKEN",
    "AWS_SESSION_TOKEN",
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(aws4-hmac-sha256|bearer|basic)\s+[^\n\r\"'\}\]]+"
)
_SIG_RE = re.compile(r"(?i)(signature=)([0-9a-f]{16,})")
_URL_CRED_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")
_SPACE_RE = re.compile(r"[ \t]+")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def clean_etag(raw: str | None) -> str:
    """Strip surrounding quotes and weak indicator (`W/`) from an HTTP ETag."""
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
    """Scrub secret keys, session tokens, signatures, and embedded URL credentials."""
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
    out = _SIG_RE.sub(r"\1[已脱敏]", out)
    out = _URL_CRED_RE.sub(r"\1[已脱敏]:[已脱敏]@", out)
    return out[:600]


_BUCKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_REGION_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def url_origin(parsed: urllib.parse.SplitResult) -> tuple[str, str, int]:
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    default_port = 443 if scheme == "https" else 80
    return scheme, host, (parsed.port if parsed.port is not None else default_port)


def validate_endpoint_url(
    raw_url: str,
    *,
    allow_insecure_http: bool,
    for_config: bool = True,
) -> urllib.parse.SplitResult:
    """Validate an S3 URL, enforcing HTTPS unless `allow_insecure_http` is True."""
    raw_str = str(raw_url or "")
    if _has_control_chars(raw_str):
        raise ValueError("endpoint 禁止包含控制字符。")
    text = raw_str.strip()
    if not text:
        raise ValueError("endpoint 不能为空。")
    parsed = urllib.parse.urlsplit(text)
    scheme = parsed.scheme.lower()
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("endpoint 禁止内嵌用户名或密码，请仅通过环境变量配置 S3 Access Key 与 Secret Key。")
    hostname = parsed.hostname or ""
    if scheme not in ("https", "http") or not hostname or hostname.startswith("-") or any(c.isspace() for c in hostname):
        raise ValueError("endpoint 必须是合法的 https:// 地址（本地调试可显式开启 allowInsecureHttp 使用 http://）。")
    if scheme == "http" and not allow_insecure_http:
        raise ValueError("默认强制使用 HTTPS，已拒绝明文 http:// 端点；如仅在本地联调，请显式设置 allowInsecureHttp=true。")
    if for_config:
        if "?" in text or "#" in text or parsed.query or parsed.fragment:
            raise ValueError("endpoint 禁止包含查询参数（?）或锚点（#）。")
        raw_segs = [seg for seg in parsed.path.split("/") if seg]
        if any(seg in (".", "..") or urllib.parse.unquote(seg) in (".", "..") for seg in raw_segs):
            raise ValueError("endpoint 路径中禁止包含 '.' 或 '..' 目录穿越片段。")
    return parsed


def _format_host(scheme: str, hostname: str, port: int | None) -> str:
    host = f"[{hostname}]" if (":" in hostname and not hostname.startswith("[")) else hostname
    if (scheme == "https" and port in (None, 443)) or (scheme == "http" and port in (None, 80)):
        return host
    return f"{host}:{port}"


def build_s3_url(
    *,
    bucket: str,
    key: str,
    region: str,
    endpoint: str = "",
    path_style: bool | None = None,
    allow_insecure_http: bool = False,
) -> tuple[str, urllib.parse.SplitResult]:
    """Build an S3 object URL supporting both path-style and virtual-hosted-style addressing."""
    raw_bucket = str(bucket or "")
    if _has_control_chars(raw_bucket):
        raise ValueError("配置项 bucket 禁止包含控制字符。")
    clean_bucket = raw_bucket.strip()
    if not clean_bucket or not _BUCKET_RE.match(clean_bucket) or ".." in clean_bucket:
        raise ValueError("配置项 bucket 格式不合法：须以字母或数字开头，仅允许字母/数字/./_/-（最长 63 位）且不含 '..'。")
    raw_key = str(key or "dev-lead/state.v1.json")
    if _has_control_chars(raw_key):
        raise ValueError("配置项 key 禁止包含控制字符。")
    clean_key = raw_key.strip().replace("\\", "/").lstrip("/")
    key_parts = [seg for seg in clean_key.split("/") if seg]
    if not key_parts or any(seg in (".", "..") for seg in key_parts):
        raise ValueError("配置项 key 必须是合法的对象键名，且不能包含 '..'。")
    raw_region = str(region or "us-east-1")
    if _has_control_chars(raw_region):
        raise ValueError("配置项 region 禁止包含控制字符。")
    clean_region = raw_region.strip()
    if not clean_region or not _REGION_RE.match(clean_region):
        raise ValueError("配置项 region 格式不合法：仅允许小写字母、数字和连字符（例如 us-east-1、auto）。")

    enc_key = "/".join(urllib.parse.quote(seg, safe="-_.~") for seg in key_parts)
    enc_bucket = urllib.parse.quote(clean_bucket, safe="-_.~")
    raw_endpoint = str(endpoint or "")
    if _has_control_chars(raw_endpoint):
        raise ValueError("endpoint 禁止包含控制字符。")
    clean_endpoint = raw_endpoint.strip()
    use_path_style = path_style if isinstance(path_style, bool) else bool(clean_endpoint)

    if not clean_endpoint:
        scheme = "https"
        if use_path_style:
            url = f"{scheme}://s3.{clean_region}.amazonaws.com/{enc_bucket}/{enc_key}"
        else:
            url = f"{scheme}://{clean_bucket}.s3.{clean_region}.amazonaws.com/{enc_key}"
        return url, urllib.parse.urlsplit(url)

    parsed_ep = validate_endpoint_url(clean_endpoint, allow_insecure_http=allow_insecure_http, for_config=True)
    scheme = parsed_ep.scheme.lower()
    base_path = parsed_ep.path.rstrip("/")
    hostname = parsed_ep.hostname or ""
    port = parsed_ep.port

    if use_path_style:
        netloc = _format_host(scheme, hostname, port)
        url = f"{scheme}://{netloc}{base_path}/{enc_bucket}/{enc_key}"
    else:
        vhost_netloc = _format_host(scheme, f"{clean_bucket}.{hostname}", port)
        url = f"{scheme}://{vhost_netloc}{base_path}/{enc_key}"
    return url, urllib.parse.urlsplit(url)


def canonical_uri(raw_path: str) -> str:
    """Compute S3 SigV4 canonical URI segment-by-segment, preserving encoded `%2F`."""
    if not raw_path:
        return "/"
    norm = raw_path if raw_path.startswith("/") else f"/{raw_path}"
    return "/".join(urllib.parse.quote(urllib.parse.unquote(seg), safe="-_.~") for seg in norm.split("/"))


def canonical_query_string(raw_query: str) -> str:
    """Compute SigV4 canonical query string preserving literal `+` as `%2B`."""
    if not raw_query:
        return ""
    encoded: list[tuple[str, str]] = []
    for part in raw_query.split("&"):
        if not part:
            continue
        if "=" in part:
            raw_k, raw_v = part.split("=", 1)
        else:
            raw_k, raw_v = part, ""
        k = urllib.parse.quote(urllib.parse.unquote(raw_k), safe="-_.~")
        v = urllib.parse.quote(urllib.parse.unquote(raw_v), safe="-_.~")
        encoded.append((k, v))
    encoded.sort(key=lambda item: (item[0], item[1]))
    return "&".join(f"{k}={v}" for k, v in encoded)


def compute_host_header(parsed: urllib.parse.SplitResult) -> str:
    return _format_host(parsed.scheme.lower(), parsed.hostname or "", parsed.port)


def sign_s3_request(
    *,
    method: str,
    url: str,
    region: str,
    access_key_id: str,
    secret_access_key: str,
    payload: bytes = b"",
    extra_headers: dict[str, str] | None = None,
    session_token: str = "",
    service: str = "s3",
    now: datetime | None = None,
) -> dict[str, str]:
    """Return HTTP headers signed with AWS Signature Version 4 (`AWS4-HMAC-SHA256`)."""
    dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")

    parsed = urllib.parse.urlsplit(url)
    host_val = compute_host_header(parsed)
    payload_hash = sha256_hex(payload)

    canonical_map: dict[str, str] = {
        "host": host_val,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    wire_headers: dict[str, str] = {
        "Host": host_val,
        "X-Amz-Content-Sha256": payload_hash,
        "X-Amz-Date": amz_date,
    }
    if session_token:
        canonical_map["x-amz-security-token"] = _SPACE_RE.sub(" ", session_token.strip())
        wire_headers["X-Amz-Security-Token"] = session_token.strip()

    for raw_k, raw_v in (extra_headers or {}).items():
        k_lower = str(raw_k).strip().lower()
        v_clean = _SPACE_RE.sub(" ", str(raw_v).strip())
        if not k_lower:
            continue
        canonical_map[k_lower] = v_clean
        wire_headers[str(raw_k).strip()] = v_clean

    sorted_items = sorted(canonical_map.items(), key=lambda item: item[0])
    canonical_headers = "".join(f"{k}:{v}\n" for k, v in sorted_items)
    signed_headers = ";".join(k for k, _ in sorted_items)

    canonical_request = "\n".join([
        method.upper(),
        canonical_uri(parsed.path),
        canonical_query_string(parsed.query),
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        ALGORITHM,
        amz_date,
        credential_scope,
        sha256_hex(canonical_request.encode("utf-8")),
    ])

    k_date = _hmac_sha256(f"AWS4{secret_access_key}".encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    wire_headers["Authorization"] = (
        f"{ALGORITHM} Credential={access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return wire_headers
