#!/usr/bin/env python3
"""WebDAV cloud state sync backend plugin (`builtin.sync-webdav`, `subprocess_stdio`).

Compatible with Jianguoyun, Nextcloud, Synology, and standard RFC 4918 WebDAV servers.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import sys
import urllib.parse
from pathlib import Path
from typing import Any

_BIN_DIR = str(Path(__file__).resolve().parent)
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

from webdav_client import (  # noqa: E402
    DavResponse,
    PROPFIND_BODY,
    build_auth_header,
    clean_etag,
    extract_propfind_etag,
    is_loopback_host,
    redact_text,
    send_webdav_request,
    validate_base_url,
)

_MKCOL_TOLERATED_STATUSES = frozenset({200, 201, 204, 301, 405, 409})


def _clean_rel_segments(raw_path: Any, default: str = "state.v1.json") -> list[str]:
    raw_str = str(raw_path or default)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_str):
        raise ValueError("配置项 path 禁止包含控制字符。")
    norm = raw_str.strip().replace("\\", "/").lstrip("/")
    segments = [seg for seg in norm.split("/") if seg]
    if not segments or any(seg in (".", "..") for seg in segments):
        raise ValueError("配置项 path 必须是相对 baseUrl 的合法文件路径，且不能包含 '..'。")
    return segments


def _parse_config(config: dict[str, Any]) -> dict[str, Any]:
    allow_http = config.get("allowInsecureHttp") is True
    base_url, parsed_base = validate_base_url(str(config.get("baseUrl") or ""), allow_insecure_http=allow_http)
    segments = _clean_rel_segments(config.get("path"))
    encoded_segments = [urllib.parse.quote(seg, safe="-_.~") for seg in segments]
    target_url = f"{base_url}/{'/'.join(encoded_segments)}"
    auth_header, secrets, auth_kind = build_auth_header(config)

    return {
        "base_url": base_url,
        "parsed_base": parsed_base,
        "segments": segments,
        "encoded_segments": encoded_segments,
        "rel_path": "/".join(segments),
        "target_url": target_url,
        "allow_insecure_http": allow_http,
        "auth_header": auth_header,
        "secrets": secrets,
        "auth_kind": auth_kind,
    }


def _dav_error_message(resp: DavResponse, action: str, cfg: dict[str, Any]) -> str:
    raw = resp.body.decode("utf-8", errors="replace").strip() if resp.body else ""
    clean = redact_text(raw, cfg["secrets"]) if raw else ""
    if resp.status == 401:
        hint = "WebDAV 鉴权失败（HTTP 401），请检查用户名、应用专用密码或 Bearer Token 是否正确。"
    elif resp.status == 403:
        hint = "WebDAV 权限不足（HTTP 403），请确认当前账号对目标目录具备读写权限。"
    elif resp.status == 409:
        hint = "WebDAV 父目录不存在或无法创建（HTTP 409），请核对 baseUrl 目录层级与写权限。"
    else:
        hint = f"WebDAV {action}失败（HTTP {resp.status}）。"
    return f"{hint} 远端说明：{clean}" if clean else hint


def _request(
    cfg: dict[str, Any],
    method: str,
    url: str,
    *,
    body: bytes | None = None,
    extra_headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
) -> DavResponse:
    return send_webdav_request(
        method,
        url,
        auth_header=cfg["auth_header"],
        secrets=cfg["secrets"],
        allow_insecure_http=cfg["allow_insecure_http"],
        body=body,
        extra_headers=extra_headers,
        follow_redirects=follow_redirects,
    )


def _op_probe(cfg: dict[str, Any]) -> dict[str, Any]:
    warnings: list[str] = []
    parsed_base = cfg["parsed_base"]
    if parsed_base.scheme.lower() == "http" and not is_loopback_host(parsed_base.hostname or ""):
        warnings.append("当前通过明文 HTTP 连接非本机 WebDAV 地址，密码或 Token 存在明文泄露风险，请尽快改用 HTTPS。")

    head_resp = _request(cfg, "HEAD", cfg["target_url"])
    if head_resp.status in (200, 204):
        rev = clean_etag(head_resp.headers.get("etag"))
        return {
            "reachable": True,
            "remoteExists": True,
            "remoteRev": rev,
            "warnings": warnings,
            "detail": f"WebDAV 文件 {cfg['rel_path']} 连通正常（鉴权：{cfg['auth_kind']}，ETag {rev[:12]}）。",
        }
    if head_resp.status in (401, 403):
        raise RuntimeError(_dav_error_message(head_resp, "连通探测", cfg))

    if head_resp.status == 405:
        pf_file = _request(
            cfg, "PROPFIND", cfg["target_url"], body=PROPFIND_BODY,
            extra_headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
            follow_redirects=False,
        )
        if pf_file.status in (200, 207):
            rev = clean_etag(pf_file.headers.get("etag")) or extract_propfind_etag(pf_file.body)
            return {
                "reachable": True,
                "remoteExists": True,
                "remoteRev": rev,
                "warnings": warnings,
                "detail": f"WebDAV PROPFIND 探测正常（鉴权：{cfg['auth_kind']}，ETag {rev[:12]}）。",
            }
        if pf_file.status == 404:
            return {
                "reachable": True,
                "remoteExists": False,
                "remoteRev": "",
                "warnings": warnings,
                "detail": f"WebDAV 服务连通正常（鉴权：{cfg['auth_kind']}），远端尚未初始化状态文件。",
            }
        raise RuntimeError(_dav_error_message(pf_file, "PROPFIND 探测", cfg))

    if head_resp.status == 404:
        pf_base = _request(
            cfg, "PROPFIND", f"{cfg['base_url']}/", body=PROPFIND_BODY,
            extra_headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
            follow_redirects=False,
        )
        if pf_base.status in (401, 403):
            raise RuntimeError(_dav_error_message(pf_base, "目录鉴权探测", cfg))
        if pf_base.status in (200, 204, 207, 301, 405):
            return {
                "reachable": True,
                "remoteExists": False,
                "remoteRev": "",
                "warnings": warnings,
                "detail": f"WebDAV 目录可达（鉴权：{cfg['auth_kind']}），远端状态文件 {cfg['rel_path']} 尚未初始化。",
            }
        if pf_base.status == 404:
            return {
                "reachable": True,
                "remoteExists": False,
                "remoteRev": "",
                "warnings": warnings,
                "detail": f"WebDAV 服务可达（鉴权：{cfg['auth_kind']}），目标目录尚未创建，首次推送将自动 MKCOL 建目录。",
            }
        raise RuntimeError(_dav_error_message(pf_base, "目录探测", cfg))

    raise RuntimeError(_dav_error_message(head_resp, "连通探测", cfg))


def _op_fetch(cfg: dict[str, Any]) -> dict[str, Any]:
    resp = _request(cfg, "GET", cfg["target_url"])
    if resp.status == 404:
        return {"exists": False, "remoteRev": "", "envelope": None}
    if resp.status != 200:
        raise RuntimeError(_dav_error_message(resp, "拉取远端状态", cfg))
    try:
        envelope = json.loads(resp.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"WebDAV 远端状态文件解析 JSON 失败，请检查文件是否损坏：{exc}") from exc
    if not isinstance(envelope, dict):
        raise RuntimeError("WebDAV 远端状态文件顶层必须是 JSON 对象。")
    return {
        "exists": True,
        "remoteRev": clean_etag(resp.headers.get("etag")),
        "envelope": envelope,
    }


def _ensure_parent_dirs(cfg: dict[str, Any]) -> None:
    base_path = cfg["parsed_base"].path.strip("/")
    if base_path:
        base_resp = _request(cfg, "MKCOL", cfg["base_url"], follow_redirects=False)
        if base_resp.status == 401:
            raise RuntimeError(_dav_error_message(base_resp, "创建根目录", cfg))
        if base_resp.status not in (*_MKCOL_TOLERATED_STATUSES, 403):
            raise RuntimeError(_dav_error_message(base_resp, "创建根目录", cfg))

    parent_segments = cfg["encoded_segments"][:-1]
    current_url = cfg["base_url"]
    for seg in parent_segments:
        current_url = f"{current_url}/{seg}"
        mk_resp = _request(cfg, "MKCOL", current_url, follow_redirects=False)
        if mk_resp.status not in _MKCOL_TOLERATED_STATUSES:
            raise RuntimeError(_dav_error_message(mk_resp, f"创建父目录 {seg}", cfg))


def _op_put(cfg: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    envelope = payload.get("envelope")
    if not isinstance(envelope, dict):
        raise ValueError("sync.put 缺少合法的 envelope JSON 对象。")
    expected_rev = clean_etag(str(payload.get("expectedRev") or ""))
    body_bytes = (json.dumps(envelope, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

    _ensure_parent_dirs(cfg)

    extra_headers: dict[str, str] = {"Content-Type": "application/json; charset=utf-8"}
    if expected_rev:
        extra_headers["If-Match"] = f'"{expected_rev}"'

    resp = _request(cfg, "PUT", cfg["target_url"], body=body_bytes, extra_headers=extra_headers)
    if resp.status in (200, 201, 204):
        new_rev = clean_etag(resp.headers.get("etag"))
        if not new_rev:
            try:
                head_after = _request(cfg, "HEAD", cfg["target_url"])
                if head_after.status in (200, 204):
                    new_rev = clean_etag(head_after.headers.get("etag"))
            except Exception:
                pass
        return {
            "conflict": False,
            "remoteRev": new_rev,
            "detail": f"已写入 WebDAV {cfg['rel_path']}（ETag {new_rev[:12]}）。",
        }
    if resp.status in (412, 423):
        return {
            "conflict": True,
            "remoteRev": "",
            "detail": f"WebDAV 远端文件版本冲突或已被锁定（HTTP {resp.status}），请先拉取合并后再重试。",
        }
    raise RuntimeError(_dav_error_message(resp, "推送远端状态", cfg))


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Dispatch `sync.probe`, `sync.fetch`, and `sync.put` with strict credential redaction."""
    secrets: list[str] = []
    try:
        op = str(req.get("operation") or "").strip()
        config = req.get("config") if isinstance(req.get("config"), dict) else {}
        payload = req.get("payload") if isinstance(req.get("payload"), dict) else {}
        cfg = _parse_config(config)
        secrets = cfg["secrets"]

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
