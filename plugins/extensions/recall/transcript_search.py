"""Zero-LLM cross-session transcript indexing, search, and scarcity-gated recall precheck.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import base64
import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from core.memory import tokenize_for_fts
from core.memory_guard import redact_sensitive_text
from core.schema import tx
from core.utils import ms_to_local_minute, now_ms, parse_timestamp_ms

__all__ = [
    "DEFAULT_MAX_BYTES", "DEFAULT_TIME_BUDGET_MS", "POINTER_TOKEN_BUDGET", "RARE_MAX_SESSIONS",
    "VERY_RARE_MAX_SESSIONS", "QueryTerm", "extract_date_window", "extract_query_terms",
    "parse_local_date_ms", "precheck_recall", "read_transcript_context", "render_recall_pointers",
    "search_transcripts", "sync_transcript_file",
]

DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_TIME_BUDGET_MS = 50
MAX_BODY_CHARS = 32_768
MAX_TERMS = 12
RARE_MAX_SESSIONS = 5
VERY_RARE_MAX_SESSIONS = 2
POINTER_TOKEN_BUDGET = 400
POINTER_SNIPPET_CHARS = 120
POINTER_MIN_SNIPPET_CHARS = 20
RECALL_HEADER = "[dev-lead 历史线索]"

_VALID_ROLES = frozenset({"user", "assistant", "report"})
_TOP_TYPE_ROLES = {
    "user_input": "user", "user": "user", "user_message": "user", "assistant": "assistant",
    "assistant_response": "assistant", "model_response": "assistant", "notify_user": "assistant",
    "response": "assistant", "assistant_message": "assistant", "agent_message": "assistant",
    "report": "report", "subagent_report": "report", "task_report": "report",
}
_SKIP_TYPES = frozenset({
    "checkpoint", "tool_call", "tool_use", "tool_result", "thinking", "thought", "redacted_thinking",
    "reasoning", "system", "summary", "compact_boundary", "context_compacted", "compacted", "progress",
    "file-history-snapshot", "token_usage_record", "function_call", "function_call_output", "agent_reasoning",
    "heartbeat", "metadata", "tool", "developer", "image", "image_url", "document", "audio", "file",
    "server_tool_use", "web_search_tool_result",
})
_NOISE_PATTERNS = (
    re.compile(r"<(?:thinking|thought|antThinking)>.*?</(?:thinking|thought|antThinking)>", re.S | re.I),
    re.compile(r"<(?:SYSTEM_MESSAGE|system-reminder|local-command-caveat|command-name|continuity)>.*?</(?:SYSTEM_MESSAGE|system-reminder|local-command-caveat|command-name|continuity)>", re.S | re.I),
    re.compile(r"data:[a-z0-9.+-]+/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{32,}", re.I),
    re.compile(r"(?m)^[A-Za-z0-9+/]{160,}={0,2}\s*$"),
)
_SYSTEM_PREFIXES = ("[dev-lead 历史线索]", "<!-- dev-lead:projection:readonly -->", "<system_message>", "<system-reminder>")
_RECALL_CUE_RE = re.compile(r"之前|上次|那天|说过|定的|还记得|记得吗|以前|刚才提过|\b(?:remember|earlier|previously|last\s+time|mentioned\s+before)\b", re.I)
_ENTITY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:tsk|mvs|ses|task)[_-][A-Za-z0-9_-]{2,}\b", re.I),
    re.compile(r"\bT\d+(?:[-_][A-Za-z0-9]+)*\b"),
    re.compile(r"\b(?:PR|MR|ISSUE|BUG|TICKET)[-#]\d+\b", re.I),
    re.compile(r"(?<![A-Za-z0-9_])#\d+\b"),
    re.compile(r"\b[A-Z]{2,}(?:_[A-Z0-9]+)+\b"),
    re.compile(r"(?:[A-Za-z]:)?(?:[\w.-]+[/\\])+[\w.-]+"),
    re.compile(r"\b[\w-]+\.[A-Za-z][A-Za-z0-9]{0,7}\b"),
    re.compile(r"\bv?\d+(?:\.\d+){1,3}(?:-[\w.]+)?\b", re.I),
    re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+\b|\b[a-z]+[A-Z][A-Za-z0-9]*\b|\b[A-Z][a-z]+[A-Z][A-Za-z0-9]*\b"),
    re.compile(r"\b\d{3,}\b"),
)
_ASCII_WORD_RE = re.compile(r"\b[A-Za-z]{4,}\b")
_HAN_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{2,}")
_HAN_PARTICLE_SPLIT_RE = re.compile(r"[的了吗呢吧啊呀哦嘛嗯哈]+")
_SUBTOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")

_COMMON_ZH = frozenset({
    "之前", "上次", "那天", "说过", "定的", "还记得", "记得", "我们", "你们", "他们", "这个", "那个",
    "什么", "怎么", "怎么样", "为什么", "可以", "一下", "现在", "今天", "明天", "昨天", "前天", "上周",
    "本周", "这周", "上月", "本月", "还是", "就是", "已经", "没有", "因为", "所以", "但是", "如果",
    "然后", "时候", "一个", "这样", "那样", "问题", "东西", "知道", "觉得", "需要", "看看", "一起",
    "帮我", "那里", "这里", "你好", "您好", "谢谢", "感谢", "好的", "可以吗", "请问", "帮忙", "查看",
    "处理", "一下吧", "是不是", "有没有", "怎么回事",
})
_COMMON_ZH_RE = re.compile("|".join(sorted(_COMMON_ZH, key=len, reverse=True)))
_COMMON_ASCII = frozenset({
    "this", "that", "with", "from", "have", "what", "when", "where", "which", "please", "hello",
    "thanks", "thank", "just", "some", "more", "very", "like", "help", "check", "look", "make",
    "need", "want", "about", "there", "their", "would", "could", "should", "here", "also", "then",
    "than", "into", "good", "okay", "sure", "today", "yesterday", "week", "month", "days",
})

_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DATE_IN_TEXT_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_REL_DAYS_AGO_RE = re.compile(r"(\d{1,3})\s*(?:天前|days?\s+ago)", re.I)
_REL_LAST_DAYS_RE = re.compile(r"(?:最近|近)\s*(\d{1,3})\s*天|(?:past|last)\s+(\d{1,3})\s+days?", re.I)
_REL_NAMED_RE = re.compile(r"(前天|昨天|今天|上周|上星期|本周|这周|上个月|上月|这个月|本月|\b(?:yesterday|today|last\s+week|this\s+week|last\s+month|this\s+month)\b)", re.I)
_DAY_OFFSETS = {"今天": 0, "today": 0, "昨天": 1, "yesterday": 1, "前天": 2}


@dataclass(frozen=True)
class QueryTerm:
    text: str
    kind: str  # "entity" | "word"


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    return int(math.ceil(non_ascii + (len(text) - non_ascii) / 3.8))


def _local_day_bounds(dt: datetime) -> tuple[int, int]:
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000), int((start + timedelta(days=1)).timestamp() * 1000) - 1


def _resolve_relative_bounds(token: str, ref_dt: datetime) -> tuple[int, int] | None:
    low = token.strip().lower()
    if low in _DAY_OFFSETS:
        return _local_day_bounds(ref_dt - timedelta(days=_DAY_OFFSETS[low]))
    if low in ("本周", "这周", "this week"):
        return _local_day_bounds(ref_dt - timedelta(days=ref_dt.weekday()))[0], _local_day_bounds(ref_dt)[1]
    if low in ("上周", "上星期", "last week"):
        mon = ref_dt - timedelta(days=ref_dt.weekday() + 7)
        return _local_day_bounds(mon)[0], _local_day_bounds(mon + timedelta(days=6))[1]
    if low in ("本月", "这个月", "this month"):
        return _local_day_bounds(ref_dt.replace(day=1))[0], _local_day_bounds(ref_dt)[1]
    if low in ("上月", "上个月", "last month"):
        last_prev = ref_dt.replace(day=1) - timedelta(days=1)
        return _local_day_bounds(last_prev.replace(day=1))[0], _local_day_bounds(last_prev)[1]
    if m := _REL_DAYS_AGO_RE.fullmatch(low):
        return _local_day_bounds(ref_dt - timedelta(days=int(m.group(1))))
    if m := _REL_LAST_DAYS_RE.fullmatch(low):
        days = max(1, int(m.group(1) or m.group(2)))
        return _local_day_bounds(ref_dt - timedelta(days=days - 1))[0], _local_day_bounds(ref_dt)[1]
    return None


def parse_local_date_ms(value: str | int | float | None, *, end_of_day: bool = False, now_ms_val: int | None = None) -> int:
    """Parse YYYY-MM-DD, ISO-8601, or CN/EN relative date into local epoch milliseconds."""
    if value is None:
        raise ValueError("date value is empty")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if (parsed_num := parse_timestamp_ms(value)) is not None:
            return parsed_num
        raise ValueError(f"invalid numeric timestamp: {value!r}")
    text = str(value).strip()
    if not text:
        raise ValueError("date value is empty")
    if m := _DATE_ONLY_RE.match(text):
        lo, hi = _local_day_bounds(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        return hi if end_of_day else lo
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    if (rel := _resolve_relative_bounds(text, datetime.fromtimestamp(ref_ms / 1000.0))) is not None:
        return rel[1] if end_of_day else rel[0]
    if (parsed := parse_timestamp_ms(text, now_ms_val=ref_ms)) is not None:
        return parsed
    raise ValueError(f"invalid date expression: {value!r}")


def extract_date_window(text: str, *, now_ms_val: int | None = None) -> tuple[int | None, int | None, str]:
    """Detect inline CN/EN relative or YYYY-MM-DD date windows -> (since_ms, until_ms, cleaned)."""
    src = str(text or "")
    ref_dt = datetime.fromtimestamp((now_ms() if now_ms_val is None else int(now_ms_val)) / 1000.0)
    for pattern, is_abs in ((_DATE_IN_TEXT_RE, True), (_REL_LAST_DAYS_RE, False), (_REL_DAYS_AGO_RE, False), (_REL_NAMED_RE, False)):
        if m := pattern.search(src):
            matched = m.group(0)
            bounds = _local_day_bounds(datetime(*(int(p) for p in matched.split("-")))) if is_abs else _resolve_relative_bounds(matched, ref_dt)
            if bounds is not None:
                return bounds[0], bounds[1], (src[: m.start()] + " " + src[m.end() :]).strip()
    return None, None, src.strip()


def _extract_visible_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        src = content.get("source")
        if str(content.get("type") or "").strip().lower() in _SKIP_TYPES or (isinstance(src, dict) and str(src.get("type") or "").lower() == "base64"):
            return ""
        return next((content[k] for k in ("text", "content", "message") if isinstance(content.get(k), str)), "")
    if isinstance(content, list):
        return "\n".join(p for item in content if (p := _extract_visible_blocks(item).strip()))
    return ""


def _parse_transcript_entry(obj: dict[str, Any], fallback_ms: int) -> tuple[str, str, int] | None:
    """Return (role, clean_body, created_at_ms) or None for tool/thinking/base64/system noise."""
    if obj.get("isMeta") or obj.get("is_meta"):
        return None
    top_type = str(obj.get("type") or "").strip().lower()
    if top_type in _SKIP_TYPES:
        return None
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else None
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else None

    if top_type == "event_msg" and payload:
        role = _TOP_TYPE_ROLES.get(str(payload.get("type") or "").strip().lower(), "")
        raw_content = payload.get("message") if payload.get("message") is not None else payload.get("content")
    elif top_type == "response_item" and payload and str(payload.get("type") or "").strip().lower() == "message":
        role, raw_content = str(payload.get("role") or "").strip().lower(), payload.get("content")
    else:
        role = _TOP_TYPE_ROLES.get(top_type) or str((msg.get("role") if msg else None) or obj.get("role") or "").strip().lower()
        raw_content = next((v for v in (msg.get("content") if msg else None, obj.get("content"), obj.get("summary"), obj.get("message")) if v is not None), None)

    if role not in _VALID_ROLES:
        return None
    body = _extract_visible_blocks(raw_content)
    for pat in _NOISE_PATTERNS:
        body = pat.sub(" ", body)
    body = redact_sensitive_text(body.strip())
    if not body or any(body.lower().startswith(p) for p in _SYSTEM_PREFIXES):
        return None
    ts_ms = next((ts for box in (obj, payload, msg) if isinstance(box, dict) for k in ("created_at_ms", "createdAtMs", "timestamp", "ts", "time") if box.get(k) is not None and (ts := parse_timestamp_ms(box.get(k))) is not None), fallback_ms)
    return role, body[:MAX_BODY_CHARS], ts_ms


def sync_transcript_file(
    conn: sqlite3.Connection, *, harness: str, session_id: str, file_path: str | Path,
    lead_name: str = "", max_bytes: int = DEFAULT_MAX_BYTES, time_budget_ms: int = DEFAULT_TIME_BUDGET_MS,
) -> dict[str, Any]:
    """Incrementally sync new low-noise JSONL transcript lines with byte/time budgets."""
    def _res(ok: bool, synced: int = 0, skipped: int = 0, reset: bool = False, offset: int = 0, seq: int = 0, more: bool = False, hit: str | None = None) -> dict[str, Any]:
        return {"ok": ok, "synced": synced, "skipped": skipped, "reset": reset, "byte_offset": offset, "last_seq": seq, "has_more": more, "budget_hit": hit}

    clean_h, clean_s, clean_l, tpath = str(harness or "").strip().lower(), str(session_id or "").strip(), str(lead_name or "").strip(), Path(file_path)
    if not clean_h or not clean_s or not tpath.is_file():
        return _res(False)
    cur_row = conn.execute("SELECT byte_offset, last_seq FROM transcript_cursors WHERE harness = ? AND session_id = ?", (clean_h, clean_s)).fetchone()
    byte_offset, last_seq = (int(cur_row["byte_offset"]), int(cur_row["last_seq"])) if cur_row else (0, 0)
    file_size = tpath.stat().st_size
    reset = byte_offset < 0 or file_size < byte_offset
    byte_offset = 0 if reset else byte_offset
    if file_size == byte_offset:
        if reset:
            last_seq = 0
            with tx(conn):
                conn.execute(
                    "INSERT INTO transcript_cursors(harness, session_id, lead_name, file_path, byte_offset, last_seq, updated_at_ms) VALUES (?, ?, ?, ?, 0, 0, ?) "
                    "ON CONFLICT(harness, session_id) DO UPDATE SET lead_name = CASE WHEN excluded.lead_name != '' THEN excluded.lead_name ELSE transcript_cursors.lead_name END, "
                    "file_path = excluded.file_path, byte_offset = 0, last_seq = 0, updated_at_ms = excluded.updated_at_ms",
                    (clean_h, clean_s, clean_l, str(tpath), now_ms()),
                )
        return _res(True, reset=reset, offset=byte_offset, seq=last_seq)

    max_seq_row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM transcript_messages WHERE harness = ? AND session_id = ?",
        (clean_h, clean_s),
    ).fetchone()
    last_seq = max(last_seq, int(max_seq_row[0] or 0) if max_seq_row else 0)

    read_cap = max(1, int(max_bytes))
    with tpath.open("rb") as fh:
        fh.seek(byte_offset)
        chunk = fh.read(read_cap)

    deadline = time.monotonic() + (max(1, int(time_budget_ms)) / 1000.0) if time_budget_ms > 0 else float("inf")
    pos, skipped, budget_hit, fallback_ts = byte_offset, 0, None, now_ms()
    parsed_rows: list[tuple[int, str, int, str, int, str]] = []

    for idx, raw_line in enumerate(chunk.splitlines(keepends=True)):
        if idx > 0 and time.monotonic() >= deadline:
            budget_hit = "time"
            break
        if not raw_line.endswith(b"\n") and pos + len(raw_line) < file_size:
            if idx == 0 and len(chunk) >= read_cap:
                with tpath.open("rb") as skip_fh:
                    skip_fh.seek(pos + len(raw_line))
                    pos += len(raw_line) + len(skip_fh.readline())
                skipped += 1
            budget_hit = "bytes"
            break
        if not (stripped := raw_line.strip()):
            pos += len(raw_line)
            continue
        try:
            obj = json.loads(stripped.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            if not raw_line.endswith(b"\n"):
                break
            skipped += 1
            pos += len(raw_line)
            continue
        pos += len(raw_line)
        if not isinstance(obj, dict) or (parsed := _parse_transcript_entry(obj, fallback_ts)) is None:
            skipped += 1
            continue
        role, body, created_at_ms = parsed
        last_seq += 1
        parsed_rows.append((last_seq, role, created_at_ms, body, len(body), tokenize_for_fts(body, include_unigrams=True)))

    if budget_hit is None and pos < file_size and (pos - byte_offset) >= read_cap:
        budget_hit = "bytes"

    with tx(conn):
        if parsed_rows:
            conn.executemany(
                "INSERT INTO transcript_messages(harness, session_id, lead_name, seq, role, created_at_ms, body, body_chars, search_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(clean_h, clean_s, clean_l, seq, role, ts, body, chars, toks) for seq, role, ts, body, chars, toks in parsed_rows],
            )
        conn.execute(
            "INSERT INTO transcript_cursors(harness, session_id, lead_name, file_path, byte_offset, last_seq, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(harness, session_id) DO UPDATE SET lead_name = CASE WHEN excluded.lead_name != '' THEN excluded.lead_name ELSE transcript_cursors.lead_name END, "
            "file_path = excluded.file_path, byte_offset = excluded.byte_offset, last_seq = excluded.last_seq, updated_at_ms = excluded.updated_at_ms",
            (clean_h, clean_s, clean_l, str(tpath), pos, last_seq, now_ms()),
        )
    return _res(True, len(parsed_rows), skipped, reset, pos, last_seq, pos < file_size, budget_hit)


def extract_query_terms(text: str, *, max_terms: int = MAX_TERMS) -> list[QueryTerm]:
    """Entity-first masked term extraction (zero LLM, CJK+EN)."""
    cap, terms = max(1, int(max_terms)), {}

    def _add(value: str, kind: str) -> None:
        clean = value.strip()
        if clean and (key := clean.lower()) not in terms and len(terms) < cap:
            terms[key] = QueryTerm(text=clean, kind=kind)

    rest = str(text or "")
    for pattern in _ENTITY_PATTERNS:
        for m in pattern.finditer(rest):
            _add(m.group(0), "entity")
        rest = pattern.sub(" ", rest)
    for m in _ASCII_WORD_RE.finditer(rest):
        if m.group(0).lower() not in _COMMON_ASCII:
            _add(m.group(0), "word")
    for seg in _HAN_PARTICLE_SPLIT_RE.split(_COMMON_ZH_RE.sub(" ", rest)):
        for m in _HAN_RUN_RE.finditer(seg):
            run = m.group(0)
            for i in range(len(run) - 1):
                if (bg := run[i : i + 2]) not in _COMMON_ZH:
                    _add(bg, "word")
    return list(terms.values())


def _fts_subtokens(term: str) -> list[str]:
    raw = [m.group(0).lower() for m in _SUBTOKEN_RE.finditer(term)]
    for m in _CJK_RUN_RE.finditer(term):
        run = m.group(0)
        raw.extend([run] if len(run) == 1 else [run[i : i + 2] for i in range(len(run) - 1)])
    return list(dict.fromkeys(raw))[:24]


def _fts_quote(tok: str) -> str:
    return '"' + tok.replace('"', '""') + '"'


def _has_fts5_table(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'transcript_messages_fts'").fetchone() is not None


def _like_escape(term: str) -> str:
    return term.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_snippet(body: str, terms: list[str], limit: int) -> tuple[str, bool]:
    """Build a single-line centered excerpt; always append `(原文 N 字)` when truncated."""
    total, flat = len(body), re.sub(r"\s+", " ", body).strip()
    if total <= limit and len(flat) <= limit:
        return flat, False
    low = flat.lower()
    valid = [pos for t in terms if t and (pos := low.find(t.lower())) >= 0]
    start = max(0, min(max(0, (min(valid) if valid else 0) - limit // 3), max(0, len(flat) - limit)))
    cut = flat[start : start + limit].strip()
    return f"{'…' if start > 0 else ''}{cut}{'…' if start + limit < len(flat) else ''} (原文 {total} 字)", True


def _row_to_hit(row: sqlite3.Row, terms: list[str], snippet_chars: int, *, include_body: bool = False) -> dict[str, Any]:
    body, ts = redact_sensitive_text(str(row["body"])), int(row["created_at_ms"])
    snip, is_trunc = _build_snippet(body, terms, snippet_chars)
    item: dict[str, Any] = {
        "id": int(row["id"]), "harness": row["harness"], "session_id": row["session_id"],
        "lead_name": row["lead_name"], "seq": int(row["seq"]), "role": row["role"],
        "created_at_ms": ts, "time": ms_to_local_minute(ts), "body_chars": int(row["body_chars"]),
        "snippet": snip, "truncated": is_trunc,
    }
    if include_body:
        item["body"] = body
    return item


def _build_meta_filter(
    *, lead_name: str = "", session_id: str = "", harness: str = "", role: str = "",
    since_ms: int | None = None, until_ms: int | None = None, exclude_session_id: str = "",
) -> tuple[list[str], list[Any]]:
    clauses, params = [], []
    for clause, val in (
        ("m.lead_name = ?", str(lead_name).strip()), ("m.session_id = ?", str(session_id).strip()),
        ("m.harness = ?", str(harness).strip().lower()), ("m.role = ?", str(role).strip().lower()),
        ("m.session_id != ?", str(exclude_session_id).strip()),
    ):
        if val:
            clauses.append(clause)
            params.append(val)
    for clause, num in (("m.created_at_ms >= ?", since_ms), ("m.created_at_ms <= ?", until_ms)):
        if num is not None:
            clauses.append(clause)
            params.append(int(num))
    return clauses, params


def render_recall_pointers(hits: list[dict[str, Any]], token_budget: int = POINTER_TOKEN_BUDGET) -> str:
    """Render compact `[dev-lead 历史线索]` pointers strictly within token_budget."""
    if not hits or token_budget <= 0:
        return ""
    budget = int(token_budget)

    def _render_at(items: list[dict[str, Any]], limit: int) -> str:
        lines = [RECALL_HEADER]
        for h in items:
            if isinstance(h.get("body"), str):
                snip, _ = _build_snippet(redact_sensitive_text(h["body"]), list(h.get("matched_terms") or []), limit)
            else:
                existing = redact_sensitive_text(str(h.get("snippet") or ""))
                total = int(h.get("body_chars") or len(existing))
                base = re.sub(r"\s*\(原文 \d+ 字\)\s*$", "", existing).strip()
                snip = (base[:limit].rstrip() + ("…" if len(base) > limit else "") + f" (原文 {total} 字)") if (len(base) > limit or total > len(base)) else base
            t = str(h.get("time") or ms_to_local_minute(int(h.get("created_at_ms", 0))))
            lines.append(f"- [{t} | {h.get('session_id', '')}#{int(h.get('seq', 0))} | {h.get('role', '')}] {snip}")
        return "\n".join(lines)

    active = list(hits)
    while active:
        for limit in range(POINTER_SNIPPET_CHARS, POINTER_MIN_SNIPPET_CHARS - 1, -10):
            if _estimate_tokens(rendered := _render_at(active, limit)) <= budget:
                return rendered
        if len(active) == 1:
            rendered = _render_at(active, POINTER_MIN_SNIPPET_CHARS)
            lo, hi = 0, len(rendered)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                lo, hi = (mid, hi) if _estimate_tokens(rendered[:mid]) <= budget else (lo, mid - 1)
            return rendered[:lo].rstrip()
        active.pop()
    return ""


def _find_term_candidates(
    conn: sqlite3.Connection, term: QueryTerm, *, lead_name: str, harness: str, exclude_session_id: str, use_fts: bool,
) -> tuple[int, list[sqlite3.Row]]:
    meta_c, meta_p = _build_meta_filter(lead_name=lead_name, harness=harness, exclude_session_id=exclude_session_id)
    clauses, params = ["LOWER(m.body) LIKE ? ESCAPE '\\'", *meta_c], [f"%{_like_escape(term.text)}%", *meta_p]
    if not (subtokens := _fts_subtokens(term.text)):
        return 0, []
    cap = RARE_MAX_SESSIONS + 1

    def _query(from_sql: str, where_sql: str, q_params: list[Any]) -> tuple[int, list[sqlite3.Row]]:
        df = len(conn.execute(f"SELECT DISTINCT m.session_id FROM {from_sql} WHERE {where_sql} LIMIT ?", [*q_params, cap]).fetchall())
        if df == 0 or df > RARE_MAX_SESSIONS:
            return df, []
        return df, conn.execute(f"SELECT m.* FROM {from_sql} WHERE {where_sql} ORDER BY m.created_at_ms DESC, m.id DESC LIMIT 30", q_params).fetchall()

    if use_fts:
        try:
            expr = " AND ".join(_fts_quote(t) for t in subtokens)
            return _query("transcript_messages_fts f JOIN transcript_messages m ON m.id = f.rowid", " AND ".join(["transcript_messages_fts MATCH ?", *clauses]), [expr, *params])
        except sqlite3.OperationalError:
            pass
    return _query("transcript_messages m", " AND ".join(clauses), params)


def precheck_recall(
    conn: sqlite3.Connection, query: str, *, current_session_id: str = "", lead_name: str = "",
    max_hits: int = 3, token_budget: int = POINTER_TOKEN_BUDGET, exclude_current: bool = True, harness: str = "",
) -> dict[str, Any]:
    """Zero-LLM, Fail-Open scarcity-gated cross-session recall precheck."""
    def _empty(extracted: int = 0, failed: bool = False) -> dict[str, Any]:
        return {"ok": True, "triggered": False, "hits": [], "rendered": "", "estimated_tokens": 0,
                "trace": {"extracted_terms": extracted, "rare_terms": 0, "trusted": False, "hits": 0, "has_cue": False, "failed": failed}}

    clean_query = str(query or "").strip()
    if not clean_query:
        return _empty()
    extracted_count = 0
    try:
        if not (terms := extract_query_terms(clean_query)):
            return _empty()
        extracted_count = len(terms)
        use_fts, excl_sid = _has_fts5_table(conn), (str(current_session_id or "").strip() if exclude_current else "")
        candidates: dict[int, dict[str, Any]] = {}
        rare_terms = 0
        for term in terms:
            df, rows = _find_term_candidates(conn, term, lead_name=lead_name, harness=harness, exclude_session_id=excl_sid, use_fts=use_fts)
            if 1 <= df <= RARE_MAX_SESSIONS:
                rare_terms += 1
                for row in rows:
                    candidates.setdefault(int(row["id"]), {"row": row, "terms": []})["terms"].append((term, df))

        has_cue = bool(_RECALL_CUE_RE.search(clean_query))
        trusted = [
            c for c in candidates.values()
            if any(t.kind == "entity" and df <= RARE_MAX_SESSIONS for t, df in c["terms"])
            or ((len(c["terms"]) >= 2 or has_cue) and any(df <= VERY_RARE_MAX_SESSIONS for _, df in c["terms"]))
        ]
        trusted.sort(key=lambda c: (any(t.kind == "entity" for t, _ in c["terms"]), len(c["terms"]), int(c["row"]["created_at_ms"])), reverse=True)

        hits = []
        for item in trusted[: max(1, int(max_hits))]:
            matched = [t.text for t, _ in item["terms"]]
            hit = _row_to_hit(item["row"], matched, POINTER_SNIPPET_CHARS, include_body=True)
            hit["matched_terms"] = matched
            hits.append(hit)
        rendered = render_recall_pointers(hits, token_budget=token_budget)
        for h in hits:
            h.pop("body", None)
        return {
            "ok": True, "triggered": bool(hits), "hits": hits, "rendered": rendered, "estimated_tokens": _estimate_tokens(rendered),
            "trace": {"extracted_terms": extracted_count, "rare_terms": rare_terms, "trusted": bool(trusted), "hits": len(hits), "has_cue": has_cue, "failed": False},
        }
    except Exception:
        return _empty(extracted=extracted_count, failed=True)


def _decode_cursor(cursor: str | None) -> int:
    if not cursor or not str(cursor).strip():
        return 0
    tok = str(cursor).strip()
    try:
        return max(0, int(json.loads(base64.urlsafe_b64decode((tok + "=" * (-len(tok) % 4)).encode("ascii")).decode("utf-8")).get("o", 0)))
    except Exception:
        return 0


def search_transcripts(
    conn: sqlite3.Connection, *, query: str = "", lead_name: str = "", session_id: str = "", role: str = "",
    since_ms: int | None = None, until_ms: int | None = None, exclude_session_id: str = "", limit: int = 10,
    cursor: str | None = None, harness: str = "", since: str | None = None, until: str | None = None,
    now_ms_val: int | None = None, snippet_chars: int = 160,
) -> dict[str, Any]:
    """Stage-1 search over indexed transcript messages (FTS5 with automatic LIKE fallback)."""
    eff_since = since_ms if since_ms is not None else (parse_local_date_ms(since, end_of_day=False, now_ms_val=now_ms_val) if since else None)
    eff_until = until_ms if until_ms is not None else (parse_local_date_ms(until, end_of_day=True, now_ms_val=now_ms_val) if until else None)
    eff_limit, offset = max(1, min(int(limit), 100)), _decode_cursor(cursor)
    meta_c, meta_p = _build_meta_filter(lead_name=lead_name, session_id=session_id, harness=harness, role=role, since_ms=eff_since, until_ms=eff_until, exclude_session_id=exclude_session_id)

    clean_query = str(query or "").strip()
    branch_tokens = [bt for b in (re.split(r"\s+OR\s+", clean_query) if clean_query else []) if (bt := _fts_subtokens(b.strip()))]
    highlight_terms = [t for bt in branch_tokens for t in bt]
    mode, relaxed, total, rows = "scan", False, 0, []

    def _exec_page(from_sql: str, where_sql: str, order_sql: str, select_sql: str, params: list[Any]) -> tuple[int, list[sqlite3.Row]]:
        w = f"WHERE {where_sql}" if where_sql else ""
        cnt = int(conn.execute(f"SELECT COUNT(*) FROM {from_sql} {w}", params).fetchone()[0])
        return cnt, conn.execute(f"SELECT {select_sql} FROM {from_sql} {w} ORDER BY {order_sql} LIMIT ? OFFSET ?", [*params, eff_limit + 1, offset]).fetchall()

    if not branch_tokens:
        total, rows = _exec_page("transcript_messages m", " AND ".join(meta_c), "m.created_at_ms DESC, m.id DESC", "m.*", meta_p)
    else:
        used_fts = False
        if _has_fts5_table(conn):
            fts_from = "transcript_messages_fts f JOIN transcript_messages m ON m.id = f.rowid"
            fts_where = " AND ".join(["transcript_messages_fts MATCH ?", *meta_c])
            try:
                strict_expr = " OR ".join("(" + " AND ".join(_fts_quote(t) for t in bt) + ")" for bt in branch_tokens)
                total, rows = _exec_page(fts_from, fts_where, "fts_rank ASC, m.created_at_ms DESC, m.id DESC", "m.*, bm25(transcript_messages_fts) AS fts_rank", [strict_expr, *meta_p])
                if total == 0 and len(highlight_terms) >= 2 and len(branch_tokens) == 1:
                    total, rows = _exec_page(fts_from, fts_where, "fts_rank ASC, m.created_at_ms DESC, m.id DESC", "m.*, bm25(transcript_messages_fts) AS fts_rank", [" OR ".join(_fts_quote(t) for t in highlight_terms), *meta_p])
                    relaxed = total > 0
                mode, used_fts = "fts5", True
            except sqlite3.OperationalError:
                used_fts = False

        if not used_fts:
            mode = "like"

            def _run_like(groups: list[list[str]]) -> tuple[int, list[sqlite3.Row]]:
                or_parts, lparams = [], []
                for grp in groups:
                    and_parts = []
                    for tok in grp:
                        pat = f"%{_like_escape(tok)}%"
                        and_parts.append("(LOWER(m.body) LIKE ? ESCAPE '\\' OR LOWER(m.search_tokens) LIKE ? ESCAPE '\\')")
                        lparams.extend([pat, pat])
                    or_parts.append("(" + " AND ".join(and_parts) + ")")
                return _exec_page("transcript_messages m", " AND ".join(["(" + " OR ".join(or_parts) + ")", *meta_c]), "m.created_at_ms DESC, m.id DESC", "m.*", [*lparams, *meta_p])

            total, rows = _run_like(branch_tokens)
            if total == 0 and len(highlight_terms) >= 2 and len(branch_tokens) == 1:
                total, rows = _run_like([[t] for t in highlight_terms])
                relaxed = total > 0

    next_cursor = base64.urlsafe_b64encode(json.dumps({"o": offset + eff_limit}, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=") if len(rows) > eff_limit else None
    items = [_row_to_hit(r, highlight_terms, max(32, int(snippet_chars))) for r in rows[:eff_limit]]
    return {"ok": True, "query": clean_query, "mode": mode, "relaxed": relaxed, "total": total, "count": len(items), "items": items, "next_cursor": next_cursor}


def read_transcript_context(
    conn: sqlite3.Connection, *, session_id: str, seq: int, around: int = 2, offset: int = 0,
    max_chars: int = 2400, harness: str | None = None,
) -> dict[str, Any]:
    """Stage-2 exact reader for a transcript message ± `around` neighbors with offset pagination."""
    clean_s, target_seq = str(session_id or "").strip(), int(seq)
    eff_around, eff_offset, eff_max = max(0, min(int(around), 10)), max(0, int(offset)), max(64, int(max_chars))
    target = (
        conn.execute("SELECT * FROM transcript_messages WHERE harness = ? AND session_id = ? AND seq = ?", (str(harness).strip().lower(), clean_s, target_seq)).fetchone()
        if harness else conn.execute("SELECT * FROM transcript_messages WHERE session_id = ? AND seq = ? ORDER BY id DESC LIMIT 1", (clean_s, target_seq)).fetchone()
    )
    if target is None:
        return {"ok": False, "found": False, "error": "message_not_found", "session_id": clean_s, "seq": target_seq, "target": None, "before": [], "after": [], "messages": [], "next_offset": None}

    eff_harness = str(target["harness"])
    window = conn.execute("SELECT * FROM transcript_messages WHERE harness = ? AND session_id = ? AND seq BETWEEN ? AND ? ORDER BY seq ASC", (eff_harness, clean_s, target_seq - eff_around, target_seq + eff_around)).fetchall()
    messages, before, after, target_item = [], [], [], None
    for r in window:
        r_seq, body, ts = int(r["seq"]), redact_sensitive_text(str(r["body"])), int(r["created_at_ms"])
        total_chars, is_target = len(body), (r_seq == target_seq)
        if is_target:
            page, nxt = body[eff_offset : eff_offset + eff_max], ((eff_offset + eff_max) if (eff_offset + eff_max) < total_chars else None)
            trunc = nxt is not None or eff_offset > 0
        else:
            trunc = total_chars > eff_max
            page, nxt = (f"{body[:eff_max].rstrip()}… (原文 {total_chars} 字)" if trunc else body), None
        item = {
            "id": int(r["id"]), "harness": r["harness"], "session_id": r["session_id"], "lead_name": r["lead_name"],
            "seq": r_seq, "role": r["role"], "created_at_ms": ts, "time": ms_to_local_minute(ts), "body": page,
            "body_chars": total_chars, "is_target": is_target, "truncated": trunc, "offset": eff_offset if is_target else 0, "next_offset": nxt,
        }
        messages.append(item)
        if r_seq < target_seq:
            before.append(item)
        elif r_seq > target_seq:
            after.append(item)
        else:
            target_item = item
    return {"ok": True, "found": True, "harness": eff_harness, "session_id": clean_s, "seq": target_seq, "target": target_item, "before": before, "after": after, "messages": messages, "next_offset": target_item["next_offset"] if target_item else None}
