"""WeCom Markdown formatting, KaTeX stripping, code protection, and UTF-8 byte truncation.

Single source of truth for both legacy async notifications (`notifier.deliver`)
and unified `channel.v1` outbound messages/replies (`channel.deliver`).
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

DEFAULT_MAX_BYTES = 3800
HARD_MAX_BYTES = 4000
DEFAULT_TRUNCATION_SUFFIX = "\n...(内容已截断)"

_KATEX_TRIGGER_RE = re.compile(r"\\(?:color|textcolor|text|texttt|textbf|textit|mathbf|mathrm)\s*\{")
_TWO_ARG_CMD_RE = re.compile(r"\\(?:color|textcolor)\s*(?=\{)")
_ONE_ARG_CMD_RE = re.compile(r"\\(?:text|texttt|textbf|textit|mathbf|mathrm)\s*(?=\{)")
_SIZE_CMD_RE = re.compile(
    r"\\(?:tiny|scriptsize|footnotesize|small|normalsize|large|Large|LARGE|huge|Huge)(?![A-Za-z])[ \t]*"
)
_SPACING_CMD_RE = re.compile(r"\\(?:qquad|quad|[;,:! ])")
_ESCAPED_SYMBOL_RE = re.compile(r"\\([%#_$&{}])")
_DISPLAY_MATH_RE = re.compile(r"\$\$(.*?)\$\$", re.S)
_INLINE_MATH_RE = re.compile(r"\$([^\n$]+?)\$")
_FENCED_CODE_RE = re.compile(r"(^|\n)(`{3,}|~{3,})[^\n]*\n.*?\n\2(?=\n|$)", re.S)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_NON_WEB_LINK_RE = re.compile(r"\[([^\]]+)\]\(([a-zA-Z][a-zA-Z0-9+.-]*):\/\/[^)\s]+\)")
_FENCE_OPEN_RE = re.compile(r"^```", re.M)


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


def _rewrite_non_web_links(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        scheme = match.group(2).lower()
        if scheme in ("http", "https"):
            return match.group(0)
        label = match.group(1).strip()
        if not label:
            return ""
        return label if "`" in label else f"`{label}`"

    return _NON_WEB_LINK_RE.sub(_replace, text)


def strip_katex(text: str) -> str:
    """Strip dev-lead KaTeX styling and local links while preserving code blocks and normal math."""
    cleaned = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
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
    protected = _rewrite_non_web_links(protected)
    restored = re.sub(r"\x00CODEBLOCK_(\d+)\x00", lambda m: placeholders[int(m.group(1))], protected)
    return re.sub(r"\n{3,}", "\n\n", restored).strip()


def _slice_utf8_bytes(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    return text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")


def truncate_utf8(
    text: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    *,
    suffix: str = DEFAULT_TRUNCATION_SUFFIX,
) -> str:
    """Truncate text to <= min(max_bytes, 4000) UTF-8 bytes without breaking multibyte chars or code fences."""
    limit = max(64, min(int(max_bytes), HARD_MAX_BYTES))
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text

    suffix_bytes = suffix.encode("utf-8")
    if len(suffix_bytes) >= limit:
        return _slice_utf8_bytes(text, limit)

    budget = limit - len(suffix_bytes)
    prefix = _slice_utf8_bytes(text, budget)

    last_nl = prefix.rfind("\n")
    if last_nl > 0 and last_nl >= int(len(prefix) * 0.6):
        prefix = prefix[:last_nl]

    if len(_FENCE_OPEN_RE.findall(prefix)) % 2 == 1:
        fence_close = "\n```"
        close_bytes = len(fence_close.encode("utf-8"))
        if len(prefix.encode("utf-8")) + close_bytes + len(suffix_bytes) > limit:
            prefix = _slice_utf8_bytes(prefix, max(0, limit - len(suffix_bytes) - close_bytes))
        prefix = f"{prefix.rstrip()}{fence_close}"
    else:
        prefix = prefix.rstrip()

    combined = f"{prefix}{suffix}"
    if len(combined.encode("utf-8")) <= limit:
        return combined
    return f"{_slice_utf8_bytes(prefix, max(0, limit - len(suffix_bytes))).rstrip()}{suffix}"


def format_channel_message(content: dict[str, Any] | str | None, *, max_bytes: int = DEFAULT_MAX_BYTES) -> str:
    """Format a standard `channel.deliver` content payload into WeCom-safe bounded Markdown."""
    if isinstance(content, str):
        raw_text = content
        title = ""
    elif isinstance(content, dict):
        raw_text = str(content.get("markdown") or content.get("text") or "")
        title = str(content.get("title") or "").strip()
    else:
        return ""

    cleaned = strip_katex(raw_text)
    if title:
        clean_title = strip_katex(title)
        if clean_title and not cleaned.startswith(f"### {clean_title}"):
            cleaned = f"### {clean_title}\n{cleaned}" if cleaned else f"### {clean_title}"
    if not cleaned:
        return ""
    return truncate_utf8(cleaned, max_bytes=max_bytes)


def format_option_lines(raw_options: Any) -> list[str]:
    if not isinstance(raw_options, list) or not raw_options:
        return []
    lines: list[str] = []
    for idx, opt in enumerate(raw_options[:4]):
        if isinstance(opt, dict):
            key = str(opt.get("key") or opt.get("id") or chr(65 + idx)).strip()
            label = strip_katex(str(opt.get("label") or opt.get("title") or opt.get("text") or "").strip())
            if not label:
                continue
            rec = "（推荐）" if opt.get("recommended") else ""
            lines.append(f"  - {key}. {label}{rec}")
        elif isinstance(opt, str) and opt.strip():
            lines.append(f"  - {strip_katex(opt.strip())}")
    if len(raw_options) > 4:
        lines.append(f"  - 另有 {len(raw_options) - 4} 个选项")
    return lines


def format_single_event(ev: dict[str, Any]) -> list[str]:
    ev_type = str(ev.get("eventType") or "event").strip()
    lead = strip_katex(str(ev.get("leadName") or "_global").strip()) or "_global"
    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    title = strip_katex(str(p.get("title") or p.get("message") or p.get("summary") or ev_type).strip())

    if ev_type == "decision_created":
        dec_id = strip_katex(str(p.get("decisionId") or p.get("decision_id") or "").strip())
        issue_id = strip_katex(str(p.get("issueId") or "").strip())
        id_part = f" {dec_id}" if dec_id else ""
        issue_part = f"（#{issue_id}）" if issue_id else ""
        lines = [f"- **[{lead}]{id_part}** {title}{issue_part}"]
        summary = strip_katex(str(p.get("summary") or p.get("body") or "").strip())
        if summary and summary != title:
            first_line = summary.splitlines()[0].strip()[:140]
            if first_line:
                lines.append(f"  - 摘要：{first_line}")
        opt_lines = format_option_lines(p.get("options"))
        if opt_lines:
            lines.extend(opt_lines)
        elif p.get("optionCount"):
            lines.append(f"  - 选项数：{p['optionCount']} 个")
        return lines

    if ev_type == "task_completed":
        code = strip_katex(str(p.get("code") or "").strip())
        vlevel = strip_katex(str(p.get("verificationLevel") or "").strip())
        return [
            f"- **[{lead}] 任务完成{f' {code}' if code else ''}**：{title}{f'（验证：{vlevel}）' if vlevel else ''}"
        ]
    if ev_type == "task_stalled":
        code = strip_katex(str(p.get("code") or "").strip())
        return [f"- **[{lead}] 任务停滞{f' {code}' if code else ''}**：{title}"]
    if ev_type == "patrol_alert":
        return [f"- **[{lead}] 巡检告警**：{title}"]
    return [f"- **[{lead}] {ev_type}**：{title}"]


def format_events_markdown(
    events: list[dict[str, Any]], *, is_ping: bool = False, max_bytes: int = DEFAULT_MAX_BYTES,
) -> str:
    if is_ping:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return truncate_utf8(
            f"### dev-lead 企微连通性测试\n- 状态：连接正常（{now_str}）\n> 来自 builtin.wecom-notifier 手动探测。",
            max_bytes=max_bytes,
        )

    has_decision = any(str(e.get("eventType") or "") == "decision_created" for e in events)
    if len(events) == 1 and has_decision:
        lead = strip_katex(str(events[0].get("leadName") or "_global").strip()) or "_global"
        lines = [f"### dev-lead 待拍板提醒（{lead}）"]
    else:
        lines = [f"### dev-lead 通知（{len(events)} 条）"]

    for ev in events[:8]:
        lines.extend(format_single_event(ev))
    if len(events) > 8:
        lines.append(f"- 另有 {len(events) - 8} 条事件，请在 dev-lead 面板查看。")
    if has_decision:
        first_dec = next(
            (
                str((e.get("payload") or {}).get("decisionId") or "").strip()
                for e in events
                if e.get("eventType") == "decision_created"
            ),
            "",
        )
        hint_id = first_dec or "P#"
        lines.append(f"> 提示：可在决策面板拍板，或在企微直接回复「拍板 {hint_id} A」。")

    return truncate_utf8("\n".join(lines), max_bytes=max_bytes)
