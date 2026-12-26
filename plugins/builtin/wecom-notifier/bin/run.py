#!/usr/bin/env python3
"""Async WeCom notifier plugin (`subprocess_stdio` + stdlib `urllib.request`).

Reads local `wb-wecom` config (`~/.config/workbuddy-app-tools/wecom.json`), bypasses system
proxies via `ProxyHandler({})`, enforces loopback-only IPC targets, and posts cleaned
UTF-8 bounded Markdown notifications to `/v1/send/report`.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import hashlib, ipaddress, json, os, re, socket, sys
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_IPC_HOST, DEFAULT_IPC_PORT, DEFAULT_IPC_PATH = "127.0.0.1", 18791, "/v1/send/report"
DEFAULT_TIMEOUT_SEC, DEFAULT_MAX_BYTES, HARD_MAX_BYTES = 4.0, 3800, 4000
DEFAULT_CONFIG_REL = Path(".config") / "workbuddy-app-tools" / "wecom.json"

_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[^\s\"',;]+")
_KATEX_TRIGGER_RE = re.compile(r"\\(?:color|textcolor|text|texttt|textbf|textit|mathbf|mathrm)\s*\{")
_TWO_ARG_CMD_RE = re.compile(r"\\(?:color|textcolor)\s*(?=\{)")
_ONE_ARG_CMD_RE = re.compile(r"\\(?:text|texttt|textbf|textit|mathbf|mathrm)\s*(?=\{)")
_SIZE_CMD_RE = re.compile(r"\\(?:tiny|scriptsize|footnotesize|small|normalsize|large|Large|LARGE|huge|Huge)(?![A-Za-z])[ \t]*")
_SPACING_CMD_RE = re.compile(r"\\(?:qquad|quad|[;,:! ])")
_ESCAPED_SYMBOL_RE = re.compile(r"\\([%#_$&{}])")
_DISPLAY_MATH_RE = re.compile(r"\$\$(.*?)\$\$", re.S)
_INLINE_MATH_RE = re.compile(r"\$([^\n$]+?)\$")
_FENCED_CODE_RE = re.compile(r"(^|\n)(`{3,}|~{3,})[^\n]*\n.*?\n\2(?=\n|$)", re.S)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


class _PluginError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _redact_secret(text: str, secret: str = "") -> str:
    cleaned = str(text or "")
    if secret and len(secret) >= 4:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return _BEARER_RE.sub(r"\1[REDACTED]", cleaned)


def _is_loopback_host(hostname: str) -> bool:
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


def _validate_and_normalize_ipc_url(raw_url: str) -> str:
    clean = str(raw_url or "").strip()
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        raise _PluginError("INVALID_IPC_URL", f"企微 IPC 地址必须使用 http:// 或 https://：{clean!r}")
    if parsed.username is not None or parsed.password is not None:
        raise _PluginError("INVALID_IPC_URL", "企微 IPC 地址禁止内嵌认证信息")
    if not _is_loopback_host(parsed.hostname or ""):
        raise _PluginError("NON_LOOPBACK_URL", f"拒绝向非回环地址发送企微 IPC 请求（防止 token 泄漏）：{parsed.hostname or '<empty>'}")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise _PluginError("INVALID_IPC_URL", f"企微 IPC 端口无效：{exc}") from exc
    if parsed.path in ("", "/"):
        parsed = parsed._replace(path=DEFAULT_IPC_PATH)
    return urllib.parse.urlunparse(parsed)


def _resolve_config_path(config: dict[str, Any]) -> Path:
    for raw in (os.environ.get("DEV_LEAD_WECOM_CONFIG", ""), config.get("configPath", "")):
        if isinstance(raw, str) and raw.strip():
            return Path(raw.strip()).expanduser()
    env_dir = os.environ.get("WB_WECOM_CONFIG_DIR", "").strip()
    return (Path(env_dir).expanduser() / "wecom.json") if env_dir else (Path.home() / DEFAULT_CONFIG_REL)


def _load_wecom_config(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, "config_not_found"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, "invalid_config"
    return (data, None) if isinstance(data, dict) else (None, "invalid_config")


def _resolve_ipc_url(config: dict[str, Any], wecom_cfg: dict[str, Any]) -> str:
    override = os.environ.get("DEV_LEAD_WECOM_IPC_URL", "").strip() or str(config.get("ipcUrl") or "").strip()
    if override:
        return _validate_and_normalize_ipc_url(override)
    raw_host = str(wecom_cfg.get("ipc_host") or DEFAULT_IPC_HOST).strip() or DEFAULT_IPC_HOST
    raw_port = wecom_cfg.get("ipc_port", DEFAULT_IPC_PORT)
    try:
        port = -1 if isinstance(raw_port, bool) else int(raw_port)
    except (TypeError, ValueError) as exc:
        raise _PluginError("INVALID_IPC_URL", "wecom.json 中的 ipc_port 无效") from exc
    if not (1 <= port <= 65535):
        raise _PluginError("INVALID_IPC_URL", f"wecom.json 中的 ipc_port 无效或超出范围：{raw_port!r}")
    host_part = f"[{raw_host}]" if (":" in raw_host and not raw_host.startswith("[")) else raw_host
    return _validate_and_normalize_ipc_url(f"http://{host_part}:{port}{DEFAULT_IPC_PATH}")


def _read_balanced_group(src: str, open_idx: int) -> tuple[str, int] | None:
    if open_idx >= len(src) or src[open_idx] != "{":
        return None
    depth, i, n = 0, open_idx, len(src)
    while i < n:
        ch = src[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[open_idx + 1 : i], i + 1
        i += 1
    return None


def _unwrap_latex_commands(expr: str) -> str:
    out: list[str] = []
    i, n = 0, len(expr)
    while i < n:
        if expr[i] == "\\":
            m2 = _TWO_ARG_CMD_RE.match(expr, i)
            if m2:
                arg1 = _read_balanced_group(expr, m2.end())
                if arg1 is not None:
                    nxt = arg1[1]
                    while nxt < n and expr[nxt].isspace():
                        nxt += 1
                    arg2 = _read_balanced_group(expr, nxt)
                    if arg2 is not None:
                        out.append(_unwrap_latex_commands(arg2[0]))
                        i = arg2[1]
                        continue
                    i = arg1[1]
                    continue
            m1 = _ONE_ARG_CMD_RE.match(expr, i)
            if m1:
                arg1 = _read_balanced_group(expr, m1.end())
                if arg1 is not None:
                    out.append(_unwrap_latex_commands(arg1[0]))
                    i = arg1[1]
                    continue
        out.append(expr[i])
        i += 1
    return "".join(out)


def _clean_math_body(body: str) -> str:
    work = _unwrap_latex_commands(body)
    work = _SIZE_CMD_RE.sub("", work)
    work = _SPACING_CMD_RE.sub(" ", work)
    work = _ESCAPED_SYMBOL_RE.sub(r"\1", work)
    return re.sub(r"[ \t]{2,}", " ", work).strip()


def _strip_katex(text: str) -> str:
    cleaned = str(text or "")
    if not cleaned.strip():
        return ""
    placeholders: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        placeholders.append(match.group(0))
        return f"\x00CODEBLOCK_{len(placeholders) - 1}\x00"

    def _replace_math(match: re.Match[str]) -> str:
        return _clean_math_body(match.group(1)) if _KATEX_TRIGGER_RE.search(match.group(1)) else match.group(0)

    protected = _INLINE_CODE_RE.sub(_stash, _FENCED_CODE_RE.sub(_stash, cleaned))
    protected = _INLINE_MATH_RE.sub(_replace_math, _DISPLAY_MATH_RE.sub(_replace_math, protected))
    return re.sub(r"\x00CODEBLOCK_(\d+)\x00", lambda m: placeholders[int(m.group(1))], protected).strip()


def _truncate_utf8(text: str, max_bytes: int = DEFAULT_MAX_BYTES) -> str:
    limit = max(64, min(int(max_bytes), HARD_MAX_BYTES))
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    suffix = "\n...(内容已截断)"
    suffix_bytes = suffix.encode("utf-8")
    budget = max(1, limit - len(suffix_bytes))
    cut = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    return f"{cut}{suffix}"


def _format_option_lines(raw_options: Any) -> list[str]:
    if not isinstance(raw_options, list) or not raw_options:
        return []
    lines: list[str] = []
    for idx, opt in enumerate(raw_options[:4]):
        if isinstance(opt, dict):
            key = str(opt.get("key") or opt.get("id") or chr(65 + idx)).strip()
            label = _strip_katex(str(opt.get("label") or opt.get("title") or opt.get("text") or "").strip())
            if not label:
                continue
            rec = "（推荐）" if opt.get("recommended") else ""
            lines.append(f"  - {key}. {label}{rec}")
        elif isinstance(opt, str) and opt.strip():
            lines.append(f"  - {_strip_katex(opt.strip())}")
    if len(raw_options) > 4:
        lines.append(f"  - 另有 {len(raw_options) - 4} 个选项")
    return lines


def _format_single_event(ev: dict[str, Any]) -> list[str]:
    ev_type = str(ev.get("eventType") or "event").strip()
    lead = _strip_katex(str(ev.get("leadName") or "_global").strip()) or "_global"
    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    title = _strip_katex(str(p.get("title") or p.get("message") or p.get("summary") or ev_type).strip())

    if ev_type == "decision_created":
        dec_id = _strip_katex(str(p.get("decisionId") or p.get("decision_id") or "").strip())
        issue_id = _strip_katex(str(p.get("issueId") or "").strip())
        id_part = f" {dec_id}" if dec_id else ""
        issue_part = f"（#{issue_id}）" if issue_id else ""
        lines = [f"- **[{lead}]{id_part}** {title}{issue_part}"]
        summary = _strip_katex(str(p.get("summary") or p.get("body") or "").strip())
        if summary and summary != title:
            first_line = summary.splitlines()[0].strip()[:140]
            if first_line:
                lines.append(f"  - 摘要：{first_line}")
        opt_lines = _format_option_lines(p.get("options"))
        if opt_lines:
            lines.extend(opt_lines)
        elif p.get("optionCount"):
            lines.append(f"  - 选项数：{p['optionCount']} 个")
        return lines

    if ev_type == "task_completed":
        code = _strip_katex(str(p.get("code") or "").strip())
        vlevel = _strip_katex(str(p.get("verificationLevel") or "").strip())
        return [f"- **[{lead}] 任务完成{f' {code}' if code else ''}**：{title}{f'（验证：{vlevel}）' if vlevel else ''}"]
    if ev_type == "task_stalled":
        code = _strip_katex(str(p.get("code") or "").strip())
        return [f"- **[{lead}] 任务停滞{f' {code}' if code else ''}**：{title}"]
    if ev_type == "patrol_alert":
        return [f"- **[{lead}] 巡检告警**：{title}"]
    return [f"- **[{lead}] {ev_type}**：{title}"]


def _format_events_markdown(
    events: list[dict[str, Any]], *, is_ping: bool = False, max_bytes: int = DEFAULT_MAX_BYTES,
) -> str:
    if is_ping:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return _truncate_utf8(
            f"### dev-lead 企微连通性测试\n- 状态：连接正常（{now_str}）\n> 来自 builtin.wecom-notifier 手动探测。",
            max_bytes=max_bytes,
        )

    has_decision = any(str(e.get("eventType") or "") == "decision_created" for e in events)
    if len(events) == 1 and has_decision:
        lead = _strip_katex(str(events[0].get("leadName") or "_global").strip()) or "_global"
        lines = [f"### dev-lead 待拍板提醒（{lead}）"]
    else:
        lines = [f"### dev-lead 通知（{len(events)} 条）"]

    for ev in events[:8]:
        lines.extend(_format_single_event(ev))
    if len(events) > 8:
        lines.append(f"- 另有 {len(events) - 8} 条事件，请在 dev-lead 面板查看。")
    if has_decision:
        first_dec = next(
            (str((e.get("payload") or {}).get("decisionId") or "").strip() for e in events if e.get("eventType") == "decision_created"),
            "",
        )
        hint_id = first_dec or "P#"
        lines.append(f"> 提示：可在决策面板拍板，或在企微直接回复「拍板 {hint_id} A」。")

    return _truncate_utf8("\n".join(lines), max_bytes=max_bytes)


def _build_dedupe_key(op: str, payload: dict[str, Any], events: list[dict[str, Any]]) -> str:
    if op == "panel.action":
        ts_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        return f"dev-lead:wecom:ping:{ts_ms}"
    from_c = str(payload.get("fromCursor") or 0)
    to_c = str(payload.get("toCursor") or 0)
    ids = [str(ev.get("id") or idx) for idx, ev in enumerate(events)]
    digest = hashlib.sha256(f"{from_c}:{to_c}:{','.join(ids)}".encode("utf-8")).hexdigest()[:12]
    return f"dev-lead:wecom:events:{from_c}-{to_c}-{digest}"


def _post_wecom_report(
    url: str, ipc_token: str, body: dict[str, Any], *, timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {ipc_token}",
        "User-Agent": "dev-lead-wecom-notifier/1.0",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    # Bypass system HTTP(S) proxy so local loopback IPC traffic is never hijacked.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            status, raw_resp = int(getattr(resp, "status", 200)), resp.read(4096)
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read(256).decode("utf-8", errors="replace").strip()
        except Exception:
            err_body = ""
        detail = _redact_secret(f"wb-wecom IPC 返回 HTTP {exc.code}" + (f"：{err_body}" if err_body else ""), ipc_token)
        raise _PluginError(f"HTTP_{exc.code}", detail) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise _PluginError("IPC_TIMEOUT", _redact_secret(f"连接 wb-wecom IPC 超时（{timeout_sec}s）", ipc_token)) from exc
    except (urllib.error.URLError, OSError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise _PluginError("IPC_TIMEOUT", _redact_secret(f"连接 wb-wecom IPC 超时（{timeout_sec}s）", ipc_token)) from exc
        raise _PluginError("IPC_UNREACHABLE", _redact_secret(f"无法连接 wb-wecom IPC：{reason}", ipc_token)) from exc

    if not (200 <= status < 300):
        raise _PluginError(f"HTTP_{status}", f"wb-wecom IPC 返回非 2xx 状态码：{status}")
    try:
        parsed = json.loads(raw_resp.decode("utf-8")) if raw_resp.strip() else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}


def _fail_response(code: str, message: str, *, secret: str = "") -> dict[str, Any]:
    return {
        "protocolVersion": "1.0", "ok": False, "errorCode": code,
        "error": _redact_secret(message, secret), "result": {"errorCode": code, "delivered": 0},
    }


def _skip_or_fail(op: str, skip_reason: str, fail_code: str, fail_msg: str) -> dict[str, Any]:
    if op == "panel.action":
        return _fail_response(fail_code, fail_msg)
    return {"protocolVersion": "1.0", "ok": True, "result": {"skipped": skip_reason, "delivered": 0}}


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    op = str(req.get("operation") or "notifier.deliver")
    config = req.get("config") if isinstance(req.get("config"), dict) else {}
    payload = req.get("payload") if isinstance(req.get("payload"), dict) else {}
    kv = req.get("kvSnapshot") if isinstance(req.get("kvSnapshot"), dict) else {}

    if os.environ.get("DEV_LEAD_WECOM_NOTIFY", "").strip().lower() in ("0", "false", "off", "no"):
        return _skip_or_fail(op, "disabled_by_env", "DISABLED", "企微通知已通过 DEV_LEAD_WECOM_NOTIFY 关闭。")

    cfg_path = _resolve_config_path(config)
    wecom_cfg, skip_reason = _load_wecom_config(cfg_path)
    if wecom_cfg is None:
        return _skip_or_fail(op, skip_reason or "config_not_found", "CONFIG_MISSING", f"未找到可用的企微配置文件：{cfg_path.name}（{skip_reason}）")

    ipc_token = str(wecom_cfg.get("ipc_token") or "").strip()
    if not ipc_token:
        return _skip_or_fail(op, "no_ipc_token", "TOKEN_MISSING", "企微配置缺少 ipc_token，无法发送测试通知。")

    try:
        ipc_url = _resolve_ipc_url(config, wecom_cfg)
        timeout_sec = float(max(1, min(int(config.get("timeoutSec") or DEFAULT_TIMEOUT_SEC), 15)))
        max_bytes = max(512, min(int(config.get("maxBytes") or DEFAULT_MAX_BYTES), HARD_MAX_BYTES))
        is_ping = op == "panel.action"
        if is_ping:
            events: list[dict[str, Any]] = [
                {"id": 0, "leadName": "_global", "eventType": "wecom_test_ping", "payload": {"title": "面板手动测试连通性"}}
            ]
        else:
            raw_events = payload.get("events")
            events = [e for e in raw_events if isinstance(e, dict)] if isinstance(raw_events, list) else []
            if not events:
                return {"protocolVersion": "1.0", "ok": True, "result": {"delivered": 0}}

        markdown = _format_events_markdown(events, is_ping=is_ping, max_bytes=max_bytes)
        dedupe_key = _build_dedupe_key(op, payload, events)
        body = {"format": "markdown", "markdown": markdown, "source": "dev-lead", "dedupe_key": dedupe_key}
        http_status, ipc_resp = _post_wecom_report(ipc_url, ipc_token, body, timeout_sec=timeout_sec)
    except _PluginError as exc:
        return _fail_response(exc.code, str(exc), secret=ipc_token)
    except Exception as exc:
        return _fail_response("INTERNAL_ERROR", f"企微通知执行异常：{exc}", secret=ipc_token)

    prev_stats = kv.get("delivery_stats") if isinstance(kv.get("delivery_stats"), dict) else {}
    total_delivered = int(prev_stats.get("totalDelivered") or 0) + len(events)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fallback = f"企微 IPC 投递正常：本次送达 {len(events)} 条，累计 {total_delivered} 条（HTTP {http_status}）。"

    return {
        "protocolVersion": "1.0", "ok": True,
        "result": {
            "channel": "wecom_ipc", "httpStatus": http_status, "delivered": len(events),
            "totalDelivered": total_delivered, "dedupeKey": dedupe_key,
            "markdownBytes": len(markdown.encode("utf-8")), "ipcOk": bool(ipc_resp.get("ok", True)),
            "deliveredAt": now_iso,
        },
        "effects": {
            "uiSlots": [{
                "slot": "overview_card", "cardId": "wecom-notifier-health", "schemaVersion": 1,
                "kind": "stat_row", "title": f"企微通知健康（累计 {total_delivered} 条）",
                "fallbackText": fallback, "severity": "info", "ttlSec": 86400,
                "data": {
                    "channel": "wecom_ipc", "httpStatus": http_status, "lastDelivered": len(events),
                    "totalDelivered": total_delivered, "deliveredAt": now_iso,
                    "stats": [
                        {"label": "本次送达", "value": str(len(events))},
                        {"label": "累计送达", "value": str(total_delivered)},
                        {"label": "通道", "value": "wb-wecom IPC"},
                        {"label": "状态", "value": f"HTTP {http_status}"},
                    ],
                },
            }],
            "kvPut": [{
                "key": "delivery_stats", "schemaVersion": 1,
                "value": {"totalDelivered": total_delivered, "lastStatus": http_status, "deliveredAt": now_iso},
            }],
        },
    }


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        raw = sys.stdin.read()
        req = json.loads(raw) if raw.strip() else {}
        resp = handle_request(req if isinstance(req, dict) else {})
    except Exception as exc:
        resp = _fail_response("INVALID_REQUEST", f"插件请求解析失败：{exc}")
    print(json.dumps(resp, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
