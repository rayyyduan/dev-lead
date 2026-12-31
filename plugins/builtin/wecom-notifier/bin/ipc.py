"""Local loopback IPC client for `wb-wecom` (`/v1/send/report`).

Reads `wecom.json` on demand, enforces strict loopback-only targets, bypasses
system HTTP proxies via `urllib.request.ProxyHandler({})`, and redacts
`ipc_token` / `Bearer` secrets across every error path.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_IPC_HOST = "127.0.0.1"
DEFAULT_IPC_PORT = 18791
DEFAULT_IPC_PATH = "/v1/send/report"
DEFAULT_TIMEOUT_SEC = 4.0
DEFAULT_CONFIG_REL = Path(".config") / "workbuddy-app-tools" / "wecom.json"

_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[^\s\"',;]+")


class IpcError(RuntimeError):
    """Structured IPC transport/config error with machine-readable error code."""

    def __init__(self, code: str, message: str, *, status_code: int | None = None, remote_code: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.remote_code = str(remote_code or "").strip()


def redact_secret(text: str, secret: str = "") -> str:
    cleaned = str(text or "")
    if secret and len(secret) >= 4:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return _BEARER_RE.sub(r"\1[REDACTED]", cleaned)


def is_wecom_disabled_by_env() -> bool:
    return os.environ.get("DEV_LEAD_WECOM_NOTIFY", "").strip().lower() in ("0", "false", "off", "no")


def is_loopback_host(hostname: str) -> bool:
    host = str(hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    v4 = getattr(ip, "ipv4_mapped", None)
    return bool(ip.is_loopback or (v4 is not None and v4.is_loopback))


def validate_and_normalize_ipc_url(raw_url: str) -> str:
    clean = str(raw_url or "").strip()
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        raise IpcError("INVALID_IPC_URL", f"企微 IPC 地址必须使用 http:// 或 https://：{clean!r}")
    if parsed.username is not None or parsed.password is not None:
        raise IpcError("INVALID_IPC_URL", "企微 IPC 地址禁止内嵌认证信息")
    if not is_loopback_host(parsed.hostname or ""):
        raise IpcError(
            "NON_LOOPBACK_URL",
            f"拒绝向非回环地址发送企微 IPC 请求（防止 token 泄漏）：{parsed.hostname or '<empty>'}",
        )
    try:
        _ = parsed.port
    except ValueError as exc:
        raise IpcError("INVALID_IPC_URL", f"企微 IPC 端口无效：{exc}") from exc
    if parsed.path in ("", "/"):
        parsed = parsed._replace(path=DEFAULT_IPC_PATH)
    return urllib.parse.urlunparse(parsed)


def resolve_config_path(config: dict[str, Any]) -> Path:
    for raw in (os.environ.get("DEV_LEAD_WECOM_CONFIG", ""), config.get("configPath", "")):
        if isinstance(raw, str) and raw.strip():
            return Path(raw.strip()).expanduser()
    env_dir = os.environ.get("WB_WECOM_CONFIG_DIR", "").strip()
    return (Path(env_dir).expanduser() / "wecom.json") if env_dir else (Path.home() / DEFAULT_CONFIG_REL)


def load_wecom_config(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, "config_not_found"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, "invalid_config"
    return (data, None) if isinstance(data, dict) else (None, "invalid_config")


def resolve_ipc_url(config: dict[str, Any], wecom_cfg: dict[str, Any]) -> str:
    override = os.environ.get("DEV_LEAD_WECOM_IPC_URL", "").strip() or str(config.get("ipcUrl") or "").strip()
    if override:
        return validate_and_normalize_ipc_url(override)
    raw_host = str(wecom_cfg.get("ipc_host") or DEFAULT_IPC_HOST).strip() or DEFAULT_IPC_HOST
    raw_port = wecom_cfg.get("ipc_port", DEFAULT_IPC_PORT)
    try:
        port = -1 if isinstance(raw_port, bool) else int(raw_port)
    except (TypeError, ValueError) as exc:
        raise IpcError("INVALID_IPC_URL", "wecom.json 中的 ipc_port 无效") from exc
    if not (1 <= port <= 65535):
        raise IpcError("INVALID_IPC_URL", f"wecom.json 中的 ipc_port 无效或超出范围：{raw_port!r}")
    host_part = f"[{raw_host}]" if (":" in raw_host and not raw_host.startswith("[")) else raw_host
    return validate_and_normalize_ipc_url(f"http://{host_part}:{port}{DEFAULT_IPC_PATH}")


def probe_wecom_ipc_config(config: dict[str, Any]) -> dict[str, Any]:
    """Check local config readiness without ever returning `ipc_token`."""
    if is_wecom_disabled_by_env():
        return {"ready": False, "reason": "disabled_by_env"}
    cfg_path = resolve_config_path(config)
    wecom_cfg, skip_reason = load_wecom_config(cfg_path)
    if wecom_cfg is None:
        return {"ready": False, "reason": skip_reason or "config_not_found"}
    if not str(wecom_cfg.get("ipc_token") or "").strip():
        return {"ready": False, "reason": "no_ipc_token"}
    try:
        resolve_ipc_url(config, wecom_cfg)
    except IpcError as exc:
        return {"ready": False, "reason": exc.code.lower()}
    return {"ready": True, "reason": ""}


def derive_ipc_base_url(raw_url: str) -> str:
    """Derive validated loopback origin (`scheme://host[:port]`) from any IPC URL."""
    safe_url = validate_and_normalize_ipc_url(raw_url)
    parsed = urllib.parse.urlparse(safe_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def build_ipc_endpoint_url(base_or_ipc_url: str, path: str) -> str:
    """Combine a validated loopback origin with an API path (e.g. `/v1/channels/send`)."""
    clean_path = str(path or "").strip()
    if not clean_path.startswith("/"):
        raise IpcError("INVALID_IPC_URL", f"企微 IPC 路径必须以 '/' 开头：{path!r}")
    origin = derive_ipc_base_url(base_or_ipc_url)
    return validate_and_normalize_ipc_url(f"{origin}{clean_path}")


def _send_ipc_request(
    url: str,
    method: str,
    ipc_token: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    max_response_bytes: int = 65536,
    strict_json: bool = False,
) -> tuple[int, dict[str, Any]]:
    safe_url = validate_and_normalize_ipc_url(url)
    headers = {
        "Authorization": f"Bearer {ipc_token}",
        "User-Agent": "dev-lead-wecom-notifier/1.1",
    }
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(safe_url, data=data, headers=headers, method=method)
    # Bypass system HTTP(S) proxy so local loopback IPC traffic is never hijacked.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            status = int(getattr(resp, "status", 200))
            raw_resp = resp.read(max_response_bytes + 1) if strict_json else resp.read(max_response_bytes)
    except urllib.error.HTTPError as exc:
        raw_err = ""
        remote_code = ""
        try:
            raw_err = exc.read(1024).decode("utf-8", errors="replace").strip()
            parsed_err = json.loads(raw_err) if raw_err.startswith("{") else None
            if isinstance(parsed_err, dict):
                remote_code = str(parsed_err.get("code") or parsed_err.get("error_code") or "").strip()
        except Exception:
            pass
        err_body = raw_err[:256]
        detail = redact_secret(
            f"wb-wecom IPC 返回 HTTP {exc.code}" + (f"：{err_body}" if err_body else ""),
            ipc_token,
        )
        raise IpcError(f"HTTP_{exc.code}", detail, status_code=int(exc.code), remote_code=remote_code) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise IpcError("IPC_TIMEOUT", redact_secret(f"连接 wb-wecom IPC 超时（{timeout_sec}s）", ipc_token)) from exc
    except (urllib.error.URLError, OSError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise IpcError("IPC_TIMEOUT", redact_secret(f"连接 wb-wecom IPC 超时（{timeout_sec}s）", ipc_token)) from exc
        raise IpcError("IPC_UNREACHABLE", redact_secret(f"无法连接 wb-wecom IPC：{reason}", ipc_token)) from exc

    if not (200 <= status < 300):
        raise IpcError(f"HTTP_{status}", f"wb-wecom IPC 返回非 2xx 状态码：{status}", status_code=status)
    if strict_json and len(raw_resp) > max_response_bytes:
        raise IpcError("RESPONSE_TOO_LARGE", f"wb-wecom IPC 响应超过上限（{max_response_bytes} 字节），已拒绝截断解析")
    if not raw_resp.strip():
        return status, {}
    try:
        parsed = json.loads(raw_resp.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        if strict_json:
            raise IpcError("INVALID_IPC_RESPONSE", redact_secret(f"wb-wecom IPC 返回非法 JSON：{exc}", ipc_token)) from exc
        parsed = {}
    if not isinstance(parsed, dict):
        if strict_json:
            raise IpcError("INVALID_IPC_RESPONSE", "wb-wecom IPC 响应必须为 JSON 对象")
        parsed = {}
    return status, parsed


def post_ipc_json(
    base_url: str,
    path: str,
    token: str,
    payload: dict[str, Any],
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    *,
    max_bytes: int = 65536,
) -> tuple[int, dict[str, Any]]:
    """POST JSON payload to a loopback `wb-wecom` IPC endpoint (strict JSON & truncation detection)."""
    url = build_ipc_endpoint_url(base_url, path)
    return _send_ipc_request(url, "POST", token, payload=payload, timeout_sec=timeout_sec, max_response_bytes=max(1024, int(max_bytes)), strict_json=True)


def get_ipc_json(
    base_url: str,
    path: str,
    token: str,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    *,
    max_bytes: int = 65536,
) -> tuple[int, dict[str, Any]]:
    """GET JSON response from a loopback `wb-wecom` IPC endpoint (strict JSON & truncation detection)."""
    url = build_ipc_endpoint_url(base_url, path)
    return _send_ipc_request(url, "GET", token, payload=None, timeout_sec=timeout_sec, max_response_bytes=max(1024, int(max_bytes)), strict_json=True)


def post_wecom_report(
    url: str,
    ipc_token: str,
    body: dict[str, Any],
    *,
    chatid: str | None = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[int, dict[str, Any]]:
    payload = dict(body)
    effective_chatid = chatid if chatid is not None else payload.get("chatid")
    if effective_chatid is not None:
        clean_cid = str(effective_chatid).strip()
        if clean_cid:
            payload["chatid"] = clean_cid
        else:
            payload.pop("chatid", None)
    return _send_ipc_request(url, "POST", ipc_token, payload=payload, timeout_sec=timeout_sec, max_response_bytes=4096)
