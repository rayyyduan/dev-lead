#!/usr/bin/env python3
"""GitHub cloud state sync backend plugin (`builtin.sync-github`, `subprocess_stdio`).

Supports GitHub REST Contents API via env token or local `gh` CLI with SHA-based CAS.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

_BIN_DIR = str(Path(__file__).resolve().parent)
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

from github_client import (  # noqa: E402
    ApiResponse,
    DEFAULT_API_BASE_URL,
    is_loopback_host,
    redact_text,
    request_gh_cli,
    request_urllib,
    validate_base_url,
)

_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")
_SHA_AT_RE = re.compile(r"\bis at ([0-9a-f]{40})\b", re.IGNORECASE)
_CONFLICT_HINTS = ("sha", "does not match", "wasn't supplied", "already exists", "is at", "conflict")


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _clean_rel_path(raw_path: Any, default: str = "dev-lead/state.v1.json") -> str:
    raw_str = str(raw_path or default)
    if _has_control_chars(raw_str):
        raise ValueError("配置项 path 禁止包含控制字符。")
    norm = raw_str.strip().replace("\\", "/").lstrip("/")
    segments = [seg for seg in norm.split("/") if seg]
    if not segments or any(seg in (".", "..") for seg in segments):
        raise ValueError("配置项 path 必须是仓库内的合法相对路径，且不能包含 '..'。")
    return "/".join(segments)


def _parse_config(config: dict[str, Any]) -> dict[str, Any]:
    raw_repo = str(config.get("repo") or "")
    if _has_control_chars(raw_repo):
        raise ValueError("配置项 repo 禁止包含控制字符。")
    repo = raw_repo.strip()
    if not repo or not _REPO_RE.match(repo) or ".." in repo:
        raise ValueError("缺少合法的 repo 配置，请填写 owner/repo 格式（字母或数字开头，不含 '..'）。")
    owner, repo_name = repo.split("/", 1)
    if owner in (".", "..") or repo_name in (".", "..") or owner.endswith(".") or repo_name.endswith("."):
        raise ValueError("缺少合法的 repo 配置，请填写 owner/repo 格式（例如 your-name/dev-lead-state）。")
    raw_branch = str(config.get("branch") or "main")
    if _has_control_chars(raw_branch):
        raise ValueError("配置项 branch 禁止包含控制字符。")
    branch = raw_branch.strip()
    if (
        not branch
        or branch.startswith(("-", ".", "/"))
        or ".." in branch
        or any(ch.isspace() or ch in ("?", "#", "\\") for ch in branch)
    ):
        raise ValueError("配置项 branch 不合法：不能为空，且不能以 '-' 开头或包含空白、'..'、控制字符。")
    rel_path = _clean_rel_path(config.get("path"))
    allow_http = config.get("allowInsecureHttp") is True
    raw_api_val = str(config.get("apiBaseUrl") or "")
    if _has_control_chars(raw_api_val):
        raise ValueError("apiBaseUrl 禁止包含控制字符。")
    raw_api = raw_api_val.strip() or DEFAULT_API_BASE_URL
    api_base_url, parsed_base = validate_base_url(raw_api, allow_insecure_http=allow_http)

    auth_mode = str(config.get("authMode") or "auto").strip().lower()
    if auth_mode not in ("auto", "token", "gh"):
        raise ValueError("配置项 authMode 仅支持 auto、token 或 gh。")

    token = ""
    for env_key in ("DEV_LEAD_SYNC_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            token = val
            break

    if auth_mode == "token":
        if not token:
            raise ValueError(
                "authMode=token 时缺少 GitHub Token，请设置环境变量 "
                "DEV_LEAD_SYNC_GITHUB_TOKEN（或 GITHUB_TOKEN / GH_TOKEN），或将 authMode 改为 auto。"
            )
        resolved_auth = "token"
    elif auth_mode == "gh":
        resolved_auth = "gh"
    else:
        resolved_auth = "token" if token else "gh"

    return {
        "repo": repo,
        "branch": branch,
        "path": rel_path,
        "encoded_path": "/".join(urllib.parse.quote(seg, safe="") for seg in rel_path.split("/")),
        "encoded_branch": urllib.parse.quote(branch, safe=""),
        "api_base_url": api_base_url,
        "parsed_base": parsed_base,
        "allow_insecure_http": allow_http,
        "resolved_auth": resolved_auth,
        "token": token,
    }


def _call_api(cfg: dict[str, Any], method: str, endpoint: str, *, json_body: dict[str, Any] | None = None) -> ApiResponse:
    if cfg["resolved_auth"] == "token":
        url = f"{cfg['api_base_url']}/{endpoint.lstrip('/')}"
        return request_urllib(
            method, url, token=cfg["token"],
            allow_insecure_http=cfg["allow_insecure_http"], json_body=json_body,
        )
    return request_gh_cli(
        method, endpoint.lstrip("/"),
        api_base_url=cfg["api_base_url"], parsed_base=cfg["parsed_base"], json_body=json_body,
    )


def _api_error_message(resp: ApiResponse, action: str, cfg: dict[str, Any]) -> str:
    data = resp.json_or_none()
    raw_msg = ""
    if isinstance(data, dict):
        raw_msg = str(data.get("message") or "")
    elif resp.body:
        raw_msg = resp.body.decode("utf-8", errors="replace").strip()
    clean_msg = redact_text(raw_msg, [cfg["token"]]) if raw_msg else ""

    if resp.status == 401:
        hint = "GitHub 鉴权失败（HTTP 401），请检查 Token 是否过期或重新执行 gh auth login。"
    elif resp.status == 403:
        hint = "GitHub 权限不足或触发限流（HTTP 403），请确认凭据具备仓库 Contents 读写权限。"
    elif resp.status == 404:
        hint = f"找不到目标仓库或分支（HTTP 404）：{cfg['repo']}@{cfg['branch']}，请核对仓库名、分支名及私有仓库权限。"
    else:
        hint = f"GitHub {action}失败（HTTP {resp.status}）。"
    return f"{hint} 远端说明：{clean_msg}" if clean_msg else hint


def _decode_content_envelope(cfg: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    raw_b64 = str(data.get("content") or "").strip()
    sha = str(data.get("sha") or "").strip()
    if not raw_b64 and sha:
        if not _SHA_HEX_RE.match(sha):
            raise RuntimeError("GitHub 远端返回的文件 SHA 格式非法，已拒绝请求 Blob 接口。")
        blob_resp = _call_api(cfg, "GET", f"repos/{cfg['repo']}/git/blobs/{sha}")
        if blob_resp.status != 200:
            raise RuntimeError(_api_error_message(blob_resp, "读取大文件 Blob", cfg))
        blob_data = blob_resp.json_or_none()
        if isinstance(blob_data, dict):
            raw_b64 = str(blob_data.get("content") or "").strip()
    if not raw_b64:
        raise RuntimeError("远端状态文件内容为空，无法解析快照。")
    try:
        decoded = base64.b64decode(raw_b64.encode("ascii"))
        envelope = json.loads(decoded.decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"远端状态文件解码或 JSON 解析失败，请检查文件是否损坏：{exc}") from exc
    if not isinstance(envelope, dict):
        raise RuntimeError("远端状态文件顶层必须是 JSON 对象。")
    return envelope


def _op_probe(cfg: dict[str, Any]) -> dict[str, Any]:
    warnings: list[str] = []
    parsed_base = cfg["parsed_base"]
    if parsed_base.scheme.lower() == "http" and not is_loopback_host(parsed_base.hostname or ""):
        warnings.append("当前通过明文 HTTP 连接非本机 GitHub API，Token 与状态快照存在泄露风险，请尽快改用 HTTPS。")

    repo_resp = _call_api(cfg, "GET", f"repos/{cfg['repo']}")
    if repo_resp.status != 200:
        raise RuntimeError(_api_error_message(repo_resp, "检查仓库连通性", cfg))
    repo_info = repo_resp.json_or_none()
    if isinstance(repo_info, dict) and repo_info.get("private") is False:
        warnings.append(
            f"仓库 {cfg['repo']} 当前是公开仓库（public），状态快照可能暴露任务标题与决策记录，强烈建议改用私有仓库。"
        )

    endpoint = f"repos/{cfg['repo']}/contents/{cfg['encoded_path']}?ref={cfg['encoded_branch']}"
    file_resp = _call_api(cfg, "GET", endpoint)
    if file_resp.status == 404:
        return {
            "reachable": True,
            "remoteExists": False,
            "remoteRev": "",
            "warnings": warnings,
            "detail": f"GitHub 仓库 {cfg['repo']} 连通正常（鉴权：{cfg['resolved_auth']}），远端尚未初始化状态文件。",
        }
    if file_resp.status != 200:
        raise RuntimeError(_api_error_message(file_resp, "探测状态文件", cfg))

    file_data = file_resp.json_or_none()
    if isinstance(file_data, list):
        raise RuntimeError(f"配置的 path ({cfg['path']}) 指向仓库目录，请修改为具体 JSON 文件路径。")
    remote_rev = str(file_data.get("sha") or "").strip() if isinstance(file_data, dict) else ""
    return {
        "reachable": True,
        "remoteExists": True,
        "remoteRev": remote_rev,
        "warnings": warnings,
        "detail": f"GitHub 仓库 {cfg['repo']}@{cfg['branch']}:{cfg['path']} 连通正常（SHA {remote_rev[:8]}）。",
    }


def _op_fetch(cfg: dict[str, Any]) -> dict[str, Any]:
    endpoint = f"repos/{cfg['repo']}/contents/{cfg['encoded_path']}?ref={cfg['encoded_branch']}"
    resp = _call_api(cfg, "GET", endpoint)
    if resp.status == 404:
        return {"exists": False, "remoteRev": "", "envelope": None}
    if resp.status != 200:
        raise RuntimeError(_api_error_message(resp, "拉取远端状态", cfg))
    data = resp.json_or_none()
    if not isinstance(data, dict):
        raise RuntimeError("GitHub Contents API 返回格式异常（预期为文件对象）。")
    remote_rev = str(data.get("sha") or "").strip()
    envelope = _decode_content_envelope(cfg, data)
    return {"exists": True, "remoteRev": remote_rev, "envelope": envelope}


def _is_github_conflict(resp: ApiResponse) -> tuple[bool, str]:
    if resp.status == 409:
        return True, ""
    if resp.status != 422:
        return False, ""
    data = resp.json_or_none()
    raw = json.dumps(data, ensure_ascii=False) if data is not None else resp.body.decode("utf-8", errors="replace")
    lower = raw.lower()
    if any(hint in lower for hint in _CONFLICT_HINTS):
        m = _SHA_AT_RE.search(raw)
        return True, (m.group(1) if m else "")
    return False, ""


def _op_put(cfg: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    envelope = payload.get("envelope")
    if not isinstance(envelope, dict):
        raise ValueError("sync.put 缺少合法的 envelope JSON 对象。")
    expected_rev = str(payload.get("expectedRev") or "").strip()
    message = str(payload.get("message") or "").strip() or "chore(dev-lead): sync cloud state"

    serialized = (json.dumps(envelope, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    body: dict[str, Any] = {
        "message": message,
        "content": base64.b64encode(serialized).decode("ascii"),
        "branch": cfg["branch"],
    }
    if expected_rev:
        body["sha"] = expected_rev

    endpoint = f"repos/{cfg['repo']}/contents/{cfg['encoded_path']}"
    resp = _call_api(cfg, "PUT", endpoint, json_body=body)
    if resp.status in (200, 201):
        data = resp.json_or_none()
        content_obj = data.get("content") if isinstance(data, dict) and isinstance(data.get("content"), dict) else {}
        new_rev = str(content_obj.get("sha") or "").strip()
        return {
            "conflict": False,
            "remoteRev": new_rev,
            "detail": f"已写入 GitHub {cfg['repo']}@{cfg['branch']}:{cfg['path']}（SHA {new_rev[:8]}）。",
        }

    is_conflict, remote_rev = _is_github_conflict(resp)
    if is_conflict:
        return {
            "conflict": True,
            "remoteRev": remote_rev,
            "detail": f"GitHub 远端文件版本已更新（HTTP {resp.status} SHA 冲突），请先拉取合并后再重试。",
        }
    raise RuntimeError(_api_error_message(resp, "推送远端状态", cfg))


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Dispatch `sync.probe`, `sync.fetch`, and `sync.put` with strict error redaction."""
    cfg_token = ""
    try:
        op = str(req.get("operation") or "").strip()
        config = req.get("config") if isinstance(req.get("config"), dict) else {}
        payload = req.get("payload") if isinstance(req.get("payload"), dict) else {}
        cfg = _parse_config(config)
        cfg_token = cfg["token"]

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
        return {"protocolVersion": "1.0", "ok": False, "error": redact_text(str(exc), [cfg_token])}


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
