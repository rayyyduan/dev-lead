#!/usr/bin/env python3
"""S3-compatible cloud state sync backend plugin (`builtin.sync-s3`, `subprocess_stdio`).

Pure stdlib AWS SigV4 implementation supporting AWS S3, Cloudflare R2, MinIO,
Aliyun OSS, Tencent COS, and Backblaze B2.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_BIN_DIR = str(Path(__file__).resolve().parent)
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

from sigv4 import (  # noqa: E402
    build_s3_url,
    clean_etag,
    is_loopback_host,
    redact_text,
    sign_s3_request,
    url_origin,
    validate_endpoint_url,
)

HTTP_TIMEOUT_SEC = 15.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 64 * 1024
MAX_XML_BYTES = 64 * 1024


class _UnsafeXmlError(ValueError):
    """Raised when XML contains forbidden DTD/ENTITY declarations or exceeds safe size."""


@dataclass(frozen=True)
class S3Response:
    status: int
    body: bytes
    headers: dict[str, str]


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_insecure_http: bool) -> None:
        super().__init__()
        self._allow_insecure_http = allow_insecure_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        dst = validate_endpoint_url(resolved, allow_insecure_http=self._allow_insecure_http, for_config=False)
        src = urllib.parse.urlsplit(req.full_url)
        if src.scheme.lower() == "https" and dst.scheme.lower() != "https":
            raise ValueError("安全拦截：禁止从 HTTPS 降级重定向至明文 HTTP 地址，请核对 S3 端点配置。")
        if url_origin(src) != url_origin(dst):
            raise ValueError("安全拦截：禁止跨 Origin 重定向以防 S3 签名凭据泄露，请核对 endpoint 与 region 配置。")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _read_bounded(stream: Any, *, limit: int = MAX_RESPONSE_BYTES, headers: Any = None) -> bytes:
    if headers is not None:
        raw_len = headers.get("Content-Length")
        if raw_len is not None:
            try:
                if int(str(raw_len).strip()) > limit:
                    raise RuntimeError(f"远端对象体积超过 {limit // (1024 * 1024)} MiB 上限，已中止读取。")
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
            raise RuntimeError(f"远端对象体积超过 {limit // (1024 * 1024)} MiB 上限，已中止读取。")
        chunks.append(chunk)
    return b"".join(chunks)


def _safe_parse_xml(body: bytes, *, max_bytes: int = MAX_XML_BYTES) -> ET.Element:
    if len(body) > max_bytes:
        raise _UnsafeXmlError("XML 响应体超过安全上限，已拒绝解析。")

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise _UnsafeXmlError("拒绝含 DTD 或实体声明的不安全 XML 内容。")

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _forbid
    parser.EntityDeclHandler = _forbid
    parser.UnparsedEntityDeclHandler = _forbid
    parser.ExternalEntityRefHandler = _forbid
    parser.NotationDeclHandler = _forbid
    try:
        parser.Parse(body, True)
    except _UnsafeXmlError:
        raise
    except expat.ExpatError as exc:
        raise ET.ParseError(str(exc)) from exc
    return ET.fromstring(body)


def _parse_s3_error_xml(body: bytes) -> tuple[str, str]:
    if not body:
        return "", ""
    try:
        root = _safe_parse_xml(body)
    except _UnsafeXmlError:
        return "UnsafeXML", "远端返回了包含 DTD/实体声明的不安全 XML 错误体，已拒绝解析。"
    except ET.ParseError:
        return "", body.decode("utf-8", errors="replace").strip()
    code, msg = "", ""
    for elem in root.iter():
        tag = elem.tag.split("}", 1)[-1]
        if tag == "Code" and not code:
            code = (elem.text or "").strip()
        elif tag == "Message" and not msg:
            msg = (elem.text or "").strip()
    return code, msg


def _resolve_credentials() -> tuple[str, str, str]:
    access_key = (
        os.environ.get("DEV_LEAD_SYNC_S3_ACCESS_KEY_ID", "").strip()
        or os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
    )
    secret_key = (
        os.environ.get("DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY", "").strip()
        or os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
    )
    session_token = (
        os.environ.get("DEV_LEAD_SYNC_S3_SESSION_TOKEN", "").strip()
        or os.environ.get("AWS_SESSION_TOKEN", "").strip()
    )
    if not access_key or not secret_key:
        raise ValueError(
            "缺少 S3 鉴权环境变量，请设置 DEV_LEAD_SYNC_S3_ACCESS_KEY_ID 与 "
            "DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY（或 AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY）。"
        )
    return access_key, secret_key, session_token


def _parse_config(config: dict[str, Any]) -> dict[str, Any]:
    raw_bucket = str(config.get("bucket") or "")
    raw_key = str(config.get("key") or "dev-lead/state.v1.json")
    raw_region = str(config.get("region") or "us-east-1")
    raw_endpoint = str(config.get("endpoint") or "")
    raw_path_style = config.get("pathStyle")
    path_style = raw_path_style if isinstance(raw_path_style, bool) else None
    allow_http = config.get("allowInsecureHttp") is True

    url, parsed = build_s3_url(
        bucket=raw_bucket,
        key=raw_key,
        region=raw_region,
        endpoint=raw_endpoint,
        path_style=path_style,
        allow_insecure_http=allow_http,
    )
    bucket = raw_bucket.strip()
    key = raw_key.strip() or "dev-lead/state.v1.json"
    region = raw_region.strip() or "us-east-1"
    endpoint = raw_endpoint.strip()
    access_key, secret_key, session_token = _resolve_credentials()
    return {
        "bucket": bucket,
        "key": key.lstrip("/"),
        "region": region,
        "endpoint": endpoint,
        "url": url,
        "parsed": parsed,
        "allow_insecure_http": allow_http,
        "access_key": access_key,
        "secret_key": secret_key,
        "session_token": session_token,
    }


def _send_signed(
    cfg: dict[str, Any],
    method: str,
    *,
    payload: bytes = b"",
    extra_headers: dict[str, str] | None = None,
) -> S3Response:
    signed_headers = sign_s3_request(
        method=method,
        url=cfg["url"],
        region=cfg["region"],
        access_key_id=cfg["access_key"],
        secret_access_key=cfg["secret_key"],
        payload=payload,
        extra_headers=extra_headers,
        session_token=cfg["session_token"],
    )
    signed_headers["User-Agent"] = "dev-lead-sync-s3/1.0"
    data = payload if method.upper() in ("PUT", "POST") else None

    opener = urllib.request.build_opener(_SafeRedirectHandler(cfg["allow_insecure_http"]))
    req = urllib.request.Request(cfg["url"], data=data, headers=signed_headers, method=method.upper())
    secrets = [cfg["secret_key"], cfg["session_token"]]
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT_SEC) as resp:
            body = b"" if method.upper() == "HEAD" else _read_bounded(resp, headers=resp.headers)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return S3Response(status=int(getattr(resp, "status", 200)), body=body, headers=resp_headers)
    except urllib.error.HTTPError as exc:
        try:
            err_body = b"" if method.upper() == "HEAD" else exc.read(MAX_ERROR_BODY_BYTES)
        except Exception:
            err_body = b""
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        return S3Response(status=int(exc.code), body=err_body, headers=resp_headers)
    except urllib.error.URLError as exc:
        reason = redact_text(str(exc.reason), secrets)
        raise RuntimeError(f"无法连接 S3 对象存储：{reason}，请检查 endpoint、网络或代理配置。") from exc
    except TimeoutError as exc:
        raise RuntimeError(f"请求 S3 对象存储超时（>{int(HTTP_TIMEOUT_SEC)}s），请检查网络连通性后重试。") from exc


def _s3_error_message(resp: S3Response, action: str, cfg: dict[str, Any]) -> str:
    code, msg = _parse_s3_error_xml(resp.body)
    secrets = [cfg["secret_key"], cfg["session_token"]]
    clean_msg = redact_text(msg, secrets) if msg else ""
    code_part = f"（{code}）" if code else ""

    if resp.status in (401, 403):
        hint = f"S3 鉴权或权限校验失败（HTTP {resp.status}{code_part}），请检查 Access Key、Secret Key、Region 与桶读写权限。"
    elif resp.status == 404:
        hint = f"找不到目标 S3 存储桶或对象（HTTP 404{code_part}）：bucket={cfg['bucket']}，请核对桶名与 endpoint。"
    else:
        hint = f"S3 {action}失败（HTTP {resp.status}{code_part}）。"
    return f"{hint} 远端说明：{clean_msg}" if clean_msg else hint


def _op_probe(cfg: dict[str, Any]) -> dict[str, Any]:
    warnings: list[str] = []
    parsed = cfg["parsed"]
    if parsed.scheme.lower() == "http" and not is_loopback_host(parsed.hostname or ""):
        warnings.append("当前通过明文 HTTP 连接非本机 S3 端点，请求内容与状态快照存在窃听和篡改风险，请尽快切换为 HTTPS。")

    resp = _send_signed(cfg, "HEAD")
    if resp.status == 200:
        rev = clean_etag(resp.headers.get("etag"))
        return {
            "reachable": True,
            "remoteExists": True,
            "remoteRev": rev,
            "warnings": warnings,
            "detail": f"S3 存储桶 {cfg['bucket']}/{cfg['key']} 连通正常（ETag {rev[:12]}）。",
        }
    if resp.status == 404:
        return {
            "reachable": True,
            "remoteExists": False,
            "remoteRev": "",
            "warnings": warnings,
            "detail": f"S3 存储桶 {cfg['bucket']} 可达，远端对象 {cfg['key']} 尚未初始化。",
        }
    raise RuntimeError(_s3_error_message(resp, "连通探测", cfg))


def _op_fetch(cfg: dict[str, Any]) -> dict[str, Any]:
    resp = _send_signed(cfg, "GET")
    if resp.status == 404:
        code, _ = _parse_s3_error_xml(resp.body)
        if code == "NoSuchBucket":
            raise RuntimeError(_s3_error_message(resp, "拉取远端状态", cfg))
        return {"exists": False, "remoteRev": "", "envelope": None}
    if resp.status != 200:
        raise RuntimeError(_s3_error_message(resp, "拉取远端状态", cfg))
    try:
        envelope = json.loads(resp.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"S3 远端状态文件不是合法 JSON，请检查对象是否损坏：{exc}") from exc
    if not isinstance(envelope, dict):
        raise RuntimeError("S3 远端状态文件顶层必须是 JSON 对象。")
    return {
        "exists": True,
        "remoteRev": clean_etag(resp.headers.get("etag")),
        "envelope": envelope,
    }


def _op_put(cfg: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    envelope = payload.get("envelope")
    if not isinstance(envelope, dict):
        raise ValueError("sync.put 缺少合法的 envelope JSON 对象。")
    expected_rev = clean_etag(str(payload.get("expectedRev") or ""))
    body_bytes = (json.dumps(envelope, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

    extra_headers: dict[str, str] = {"Content-Type": "application/json; charset=utf-8"}
    if expected_rev:
        extra_headers["If-Match"] = f'"{expected_rev}"'
    else:
        extra_headers["If-None-Match"] = "*"

    resp = _send_signed(cfg, "PUT", payload=body_bytes, extra_headers=extra_headers)
    if resp.status in (200, 201, 204):
        new_rev = clean_etag(resp.headers.get("etag"))
        return {
            "conflict": False,
            "remoteRev": new_rev,
            "detail": f"已写入 S3 {cfg['bucket']}/{cfg['key']}（ETag {new_rev[:12]}）。",
        }
    if resp.status in (412, 409):
        return {
            "conflict": True,
            "remoteRev": "",
            "detail": f"S3 对象版本已变化（HTTP {resp.status} 条件写入冲突），请先拉取合并后再重试。",
        }
    if resp.status == 501:
        cond_header = "If-Match" if expected_rev else "If-None-Match"
        raise RuntimeError(
            f"当前 S3 兼容服务端返回 HTTP 501，暂不支持条件写入请求头 {cond_header}；"
            "请确认服务端版本是否支持 S3 条件写（如 AWS S3 / R2 / 新版 MinIO），避免并发覆盖。"
        )
    raise RuntimeError(_s3_error_message(resp, "推送远端状态", cfg))


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Dispatch `sync.probe`, `sync.fetch`, and `sync.put` with strict secret redaction."""
    secrets: list[str] = []
    try:
        op = str(req.get("operation") or "").strip()
        config = req.get("config") if isinstance(req.get("config"), dict) else {}
        payload = req.get("payload") if isinstance(req.get("payload"), dict) else {}
        cfg = _parse_config(config)
        secrets = [cfg["secret_key"], cfg["session_token"]]

        if op == "sync.probe":
            result = _op_probe(cfg)
        elif op == "sync.fetch":
            result = _op_fetch(cfg)
        elif op == "sync.put":
            result = _op_put(cfg, payload)
        else:
            return {"protocolVersion": "1.0", "ok": False, "error": f"不支持的同步操作：{op or '(空)'}"}
        return {"protocolVersion": "1.0", "ok": True, "result": result}
    except Exception as exc:
        return {"protocolVersion": "1.0", "ok": False, "error": redact_text(str(exc), secrets)}


def main() -> int:
    for s in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    try:
        raw = sys.stdin.read()
        req = json.loads(raw) if raw.strip() else {}
        resp = handle_request(req if isinstance(req, dict) else {})
    except Exception as exc:
        resp = {"protocolVersion": "1.0", "ok": False, "error": redact_text(f"解析插件输入失败：{exc}")}
    print(json.dumps(resp, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
