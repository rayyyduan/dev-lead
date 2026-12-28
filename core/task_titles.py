"""Deterministic task short-title derivation, Markdown stripping, and summary enrichment.

Zero external dependencies — Python 3.12 standard library only.
Pure functions designed for single-source-of-truth overview snapshots and unit tests.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

MAX_SHORT_TITLE_CHARS = 32
DEFAULT_DERIVED_MAX_CHARS = 12
_SOFT_TOLERANCE = 1.5

_LEADING_BLOCK_RE = re.compile(
    r"^(?:#{1,6}\s+|>\s*|[-*•▸►]\s+|\d+[.)、]\s+|\[[ xX]\]\s+)"
)
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_BOLD_STAR_RE = re.compile(r"\*\*([^*]+)\*\*")
_MD_BOLD_UNDER_RE = re.compile(r"(?<!\w)__([^_]+)__(?!\w)")
_MD_STRIKE_RE = re.compile(r"~~([^~]+)~~")
_MD_CODE_RE = re.compile(r"`([^`]+)`")
_MD_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^\s*](?:[^*]*?[^\s*])?)\*(?!\*)")

_LEADING_CODE_RE = re.compile(
    r"^(?:\[\s*[TPDW]\d+(?:-[A-Za-z0-9]+)?\s*\]|[TPDW]\d+(?:-[A-Za-z0-9]+)?)\s*(?:[：:·\-—]\s*|\s+(?=完成[：:]))",
    re.IGNORECASE,
)
_LEADING_STATUS_TAG_RE = re.compile(
    r"^\[\s*(?:VERIFIED|DONE|PASS|FAIL|OK|WIP|TODO|FIXED|APPROVE|APPROVED|REJECT|REJECTED)\s*\]\s*",
    re.IGNORECASE,
)
_COMPOUND_ACTION_HEADER_RE = re.compile(
    r"^(?:实现|修复|开发|补齐|改造|调研|排查)\s*[+/&]\s*(?:单测|测试|验证|修复|重构|评审)\s*[：:]\s*"
)
_BARE_ROW_LOCATOR_RE = re.compile(r"^第\s*[\d+、,\s-]+\s*[行条项]$")
_PAREN_RE = re.compile(r"（[^（）]*）|\([^()]*\)")
_URL_IN_PAREN_RE = re.compile(r"[（(]\s*https?://[^）)]+[）)]", re.IGNORECASE)
_BARE_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_LONG_PATH_RE = re.compile(
    r"(?:^|(?<=\s))(?:/[^\s/]+){2,}/([^\s/]+)|(?:^|(?<=\s))(?:[A-Za-z0-9._-]+/){2,}([A-Za-z0-9._-]+\.[A-Za-z0-9]+)"
)
_SCOPE_LOCATOR_PREFIX_RE = re.compile(
    r"^(?:[A-Za-z0-9._-]+/[A-Za-z0-9._/-]+)\s*(?:下的|中的|里的|上的|内)\s*"
)
_BARE_REF_OR_PATH_RE = re.compile(
    r"^(?:[A-Za-z0-9._-]+/[A-Za-z0-9._/-]+|/[^\s]+|[0-9a-f]{7,40}(?:\.\.[0-9a-f]{7,40})?)$",
    re.IGNORECASE,
)

# Verbose leading phrases stripped iteratively when guarded and enough core content remains.
_LEADING_FILLERS: tuple[str, ...] = (
    "排查并修复",
    "定位并修复",
    "调研并修复",
    "分析并修复",
    "核查并修复",
    "核对并修复",
    "按仓内规范",
    "按规范",
    "根据需求",
    "为每个",
    "给每个",
    "针对",
    "排查",
    "修复",
    "实施",
    "落地",
    "吸收",
    "支持",
    "刷新",
    "补齐",
    "优化",
    "重构",
    "完善",
    "增强",
    "新增",
    "增加",
    "实现",
    "调研",
    "盘点",
    "探索",
    "梳理",
    "拉取",
    "升级",
    "打通",
    "接入",
    "迁移",
    "清理",
    "统一",
    "改造",
    "处理",
    "解决",
    "推进",
    "完成",
    "检查",
)
# Characters / noun suffixes that turn a leading verb into a compound phrase or noun (must NOT strip).
_FORBIDDEN_AFTER_FILLER_CHARS = frozenset("+/&|｜·与和及并、，,；;的了后前中时度率性化者项表板")
_FORBIDDEN_AFTER_FILLER_WORDS: tuple[str, ...] = (
    "方案", "方式", "流程", "指南", "规范", "文档", "报告",
    "能力", "机制", "策略", "列表", "统计", "记录", "逻辑",
)

_SHORT_LABEL_PREFIX_RE = re.compile(
    r"^(?:注|说明|背景|结论|摘要|标题|来源|主题|问题|目标|已完成|完成)\s*[：:]\s*",
    re.IGNORECASE,
)
_STRONG_SPLIT_RE = re.compile(r"：|(?<!https)(?<!http):\s+|\s*——\s*|\s*—\s*|\s*[|｜]\s*|\s+\+\s+")
_SECONDARY_SPLIT_RE = re.compile(r"、|，|,\s+|；|;\s+|。|\s+并(?=[^\s])|(?<=[\u4e00-\u9fff])并(?=[\u4e00-\u9fff]{2})")
_TERTIARY_CONJ_SPLIT_RE = re.compile(r"(?<=[\u4e00-\u9fffA-Za-z0-9])\s*[与和及]\s*(?=[\u4e00-\u9fffA-Za-z0-9]{2})")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_#./:@+-]+|\s+|.")
_DANGLING_TAIL_CHARS = frozenset("与和及并的至到中下在对把将以或为了等")
_DANGLING_TAIL_PUNCT = " \t·•-—–/_:：、，,;；+＋&｜|([（【「《“\"'"

_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:verdict|status|状态|验证级别|来源|报告|详报|commit|新\s*commit|worktree|分支|文件路径|报告路径)\s*[：:]",
    re.IGNORECASE,
)
_SUMMARY_CODE_DONE_RE = re.compile(
    r"^[TPDW]\d+(?:-[A-Za-z0-9]+)?\s*(?:已完成|完成|通过|结单|收官)\s*[：:]\s*",
    re.IGNORECASE,
)
_TASK_PARENT_PREFIX_RE = re.compile(r"^((?:T|P|D|W)\d+)[-_](.+)$", re.IGNORECASE)
_PURE_NUMERIC_SUBTASK_RE = re.compile(r"^((?:T|P|D|W)\d+)[-_](\d+)$", re.IGNORECASE)
_NUMERIC_SUB_INDEX_RE = re.compile(r"^((?:T|P|D|W)\d+)[-_](\d+)(?:[-_]|$)", re.IGNORECASE)

STAGE_SUFFIX_LABELS: dict[str, str] = {
    "review": "审查",
    "rev": "审查",
    "audit": "复审",
    "fix": "修复",
    "bugfix": "修复",
    "hotfix": "热修",
    "scout": "调研",
    "research": "调研",
    "explore": "调研",
    "check": "核查",
    "verify": "验收",
    "qa": "核查",
    "test": "测试",
    "ship": "发版",
    "release": "发版",
    "publish": "发版",
    "impl": "实现",
    "dev": "实现",
    "assets": "素材",
    "ardot": "设计",
    "design": "设计",
}


def normalize_short_title(raw: str | None, *, max_len: int = MAX_SHORT_TITLE_CHARS) -> str:
    """Normalize an explicit user/agent-provided `short_title` (strip, collapse spaces, bound length)."""
    cleaned = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not cleaned:
        return ""
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[:max_len].strip()
    return cleaned


def visual_width(text: str) -> float:
    """Estimate CJK-normalized visual width (wide=1.0, ASCII=0.5, whitespace=0.25)."""
    width = 0.0
    for ch in text:
        if ch.isspace():
            width += 0.25
        elif unicodedata.east_asian_width(ch) in ("W", "F"):
            width += 1.0
        else:
            width += 0.5
    return width


def strip_markdown_inline(text: str | None) -> str:
    """Strip inline Markdown formatting and leading list/heading markers into clean plain text."""
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not s:
        return ""
    for _ in range(4):
        nxt = _LEADING_BLOCK_RE.sub("", s).strip()
        if nxt == s:
            break
        s = nxt
    s = _MD_IMAGE_RE.sub(r"\1", s)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _MD_BOLD_STAR_RE.sub(r"\1", s)
    s = _MD_BOLD_UNDER_RE.sub(r"\1", s)
    s = _MD_STRIKE_RE.sub(r"\1", s)
    s = _MD_CODE_RE.sub(r"\1", s)
    s = _MD_ITALIC_STAR_RE.sub(r"\1", s)
    s = s.replace("**", "").replace("`", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _strip_dangling_tail(text: str, *, min_width: float = 3.0) -> str:
    s = text.strip()
    while s:
        trimmed = s.rstrip(_DANGLING_TAIL_PUNCT)
        if trimmed != s:
            s = trimmed
            continue
        if len(s) >= 2 and s[-1] in _DANGLING_TAIL_CHARS:
            cand = s[:-1].rstrip(_DANGLING_TAIL_PUNCT)
            if visual_width(cand) >= min_width:
                s = cand
                continue
        break
    return s


def _compress_long_paths(text: str) -> str:
    """Replace multi-segment filesystem paths with their basename so they never swallow core topic words."""
    return _LONG_PATH_RE.sub(lambda m: m.group(1) or m.group(2) or m.group(0), text)


def _truncate_visual_boundary(text: str, max_width: float, *, ellipsis: bool = False) -> str:
    """Truncate cleanly at CJK/English word boundary within `max_width` (never splitting ASCII words)."""
    if visual_width(text) <= max_width + 1e-9:
        return _strip_dangling_tail(text)
    budget = max(3.5, max_width - 0.5) if ellipsis else max_width
    tokens = _TOKEN_RE.findall(text)
    parts: list[str] = []
    acc = 0.0
    truncated = False
    for tok in tokens:
        w = visual_width(tok)
        if acc + w <= budget + 1e-9:
            parts.append(tok)
            acc += w
            continue
        truncated = True
        if not parts:
            buf: list[str] = []
            cur = 0.0
            for ch in tok:
                cw = visual_width(ch)
                if cur + cw > budget + 1e-9 and buf:
                    break
                buf.append(ch)
                cur += cw
            parts.append("".join(buf))
        break
    result = "".join(parts).strip()
    cleaned = _strip_dangling_tail(result) or result.rstrip(_DANGLING_TAIL_PUNCT) or result
    if ellipsis and truncated and not cleaned.endswith("…"):
        return f"{cleaned}…"
    return cleaned


def _can_strip_filler(text: str, prefix: str) -> str | None:
    """Guard prefix stripping so compound/inflected words like `实现+单测` or `支持率` are never mangled."""
    if not text.startswith(prefix):
        return None
    after = text[len(prefix) :]
    if not after:
        return None
    if after[0] in _FORBIDDEN_AFTER_FILLER_CHARS:
        return None
    for word in _FORBIDDEN_AFTER_FILLER_WORDS:
        if after.startswith(word):
            return None
    rem = after.lstrip(" ：:·-—")
    if not rem or rem[0] in _FORBIDDEN_AFTER_FILLER_CHARS:
        return None
    if visual_width(rem) < 3.0:
        return None
    return rem


def derive_short_title(
    title: str | None,
    *,
    short_title: str | None = "",
    max_chars: int = DEFAULT_DERIVED_MAX_CHARS,
) -> str:
    """Derive a crisp 4-12 visual-width short title from explicit `short_title` or full `title`."""
    explicit = normalize_short_title(short_title)
    if explicit:
        return explicit

    text = strip_markdown_inline(title)
    if not text:
        return ""
    text = _URL_IN_PAREN_RE.sub("", text).strip()
    text = _BARE_URL_RE.sub("", text).strip()
    text = _compress_long_paths(text)
    text = re.sub(r"\s+", " ", text).strip()

    no_code = _LEADING_CODE_RE.sub("", text).strip()
    if no_code and visual_width(no_code) >= 3.0:
        text = no_code

    no_label = _SHORT_LABEL_PREFIX_RE.sub("", text).strip()
    if no_label and visual_width(no_label) >= 3.0:
        text = no_label

    no_tag = _LEADING_STATUS_TAG_RE.sub("", text).strip()
    if no_tag and visual_width(no_tag) >= 3.0:
        text = no_tag

    no_compound = _COMPOUND_ACTION_HEADER_RE.sub("", text).strip()
    if no_compound and visual_width(no_compound) >= 3.0:
        text = no_compound

    # Strip parenthetical remarks unless removing them leaves too little or only a bare row index (`第 5+6 行`).
    for _ in range(3):
        candidate = re.sub(r"\s+", " ", _PAREN_RE.sub("", text)).strip()
        if candidate == text:
            break
        if visual_width(candidate) >= 3.0 and not _BARE_ROW_LOCATOR_RE.match(candidate):
            text = candidate
        else:
            text = re.sub(r"\s+", " ", re.sub(r"[（）()]", " ", text)).strip()
            break

    # Iteratively strip guarded verbose lead-in verbs (up to 2 passes).
    for _ in range(2):
        changed = False
        for prefix in _LEADING_FILLERS:
            rem = _can_strip_filler(text, prefix)
            if rem is not None:
                text = rem
                changed = True
                break
        if not changed:
            break

    # Drop leading `<branch/path> 下的/中的` scope locator when a real human subject follows.
    no_scope = _SCOPE_LOCATOR_PREFIX_RE.sub("", text).strip()
    if no_scope != text and visual_width(no_scope) >= 4.0:
        text = no_scope

    limit = max(4.0, float(max_chars))
    soft_limit = limit + _SOFT_TOLERANCE

    # Prefer cutting at primary/secondary/conjunction clause delimiters when exceeding soft_limit.
    if visual_width(text) > soft_limit:
        segments = [seg.strip() for seg in _STRONG_SPLIT_RE.split(text) if seg.strip()]
        if len(segments) > 1:
            for seg in segments:
                if visual_width(seg) >= 3.0:
                    text = seg
                    break

    if visual_width(text) > soft_limit:
        segments = [seg.strip() for seg in _SECONDARY_SPLIT_RE.split(text) if seg.strip()]
        if len(segments) > 1 and visual_width(segments[0]) >= 3.5:
            text = segments[0]

    if visual_width(text) > soft_limit:
        segments = [seg.strip() for seg in _TERTIARY_CONJ_SPLIT_RE.split(text) if seg.strip()]
        if len(segments) > 1 and visual_width(segments[0]) >= 4.0:
            text = segments[0]

    if visual_width(text) > soft_limit:
        for tail in ("描述", "问题", "现状"):
            if text.endswith(tail) and visual_width(text[: -len(tail)]) >= 3.5:
                text = text[: -len(tail)].strip()
                break

    if visual_width(text) <= soft_limit + 1e-9:
        return _strip_dangling_tail(text)

    return _truncate_visual_boundary(text, limit, ellipsis=True)


def _extract_stage_label(base_id: str, matched_code: str) -> str:
    """Return Chinese stage suffix label when `base_id` adds a known stage beyond `matched_code`."""
    base_low = base_id.strip().lower()
    code_low = matched_code.strip().lower()
    if not base_low or (code_low and base_low == code_low):
        return ""
    remainder = base_low
    if code_low and base_low.startswith(code_low) and len(base_low) > len(code_low) and base_low[len(code_low)] in "-_":
        remainder = base_low[len(code_low) + 1 :]
    else:
        m_parent = _TASK_PARENT_PREFIX_RE.match(base_low)
        if m_parent:
            remainder = m_parent.group(2)
    parts = [p for p in re.split(r"[-_]+", remainder) if p]
    if not parts:
        return ""
    # Check trailing token first (e.g. `T17-fix-review` -> `review`), then earlier tokens (`T22-review-f3-spec` -> `review`).
    ordered = [parts[-1], *parts[:-1]]
    for token in ordered:
        label = STAGE_SUFFIX_LABELS.get(token)
        if label:
            return label
    return ""


def _compose_summary_title(base_short: str, stage_label: str) -> str:
    clean_base = base_short.strip()
    clean_stage = stage_label.strip()
    if not clean_base:
        return clean_stage
    if not clean_stage:
        return clean_base
    if clean_stage in clean_base:
        return clean_base
    return f"{clean_base} · {clean_stage}"


def _derive_orphan_summary_title(preview: str, *, base_id: str = "", max_chars: int = DEFAULT_DERIVED_MAX_CHARS) -> str:
    """Extract a concise human-readable topic from a summary file when no SQLite task matches."""
    raw_lines = [ln.strip() for ln in str(preview or "").splitlines() if ln.strip()]
    ref_fallback = ""
    if raw_lines:
        if raw_lines[0].startswith("#"):
            heading = strip_markdown_inline(raw_lines[0])
            heading = _SUMMARY_CODE_DONE_RE.sub("", heading).strip()
            derived = derive_short_title(heading, max_chars=max_chars)
            if derived and not _BARE_REF_OR_PATH_RE.match(derived):
                return derived
            if derived:
                ref_fallback = derived

        fallback_line = ""
        for raw in raw_lines[:8]:
            cleaned = strip_markdown_inline(raw)
            if not cleaned:
                continue
            if not fallback_line:
                fallback_line = cleaned
            if _BOILERPLATE_LINE_RE.match(cleaned):
                continue
            cleaned = _SUMMARY_CODE_DONE_RE.sub("", cleaned).strip()
            m_cnb = re.match(r"^CNB\s+Issue\s*[：:]\s*(#\d+)", cleaned, re.IGNORECASE)
            if m_cnb:
                return f"CNB {m_cnb.group(1)}"
            derived = derive_short_title(cleaned, max_chars=max_chars)
            if not derived:
                continue
            if _BARE_REF_OR_PATH_RE.match(derived):
                if not ref_fallback:
                    ref_fallback = derived
                continue
            return derived

        if fallback_line:
            val = _BOILERPLATE_LINE_RE.sub("", fallback_line).strip()
            derived = derive_short_title(val or fallback_line, max_chars=max_chars)
            if derived and not _BARE_REF_OR_PATH_RE.match(derived):
                return derived
            if derived and not ref_fallback:
                ref_fallback = derived

    if ref_fallback:
        return ref_fallback

    slug = re.sub(r"^[TPDW]\d+(?:-\d+)?[-_]+", "", str(base_id or "").strip(), flags=re.IGNORECASE)
    if slug and not slug.isdigit():
        return _truncate_visual_boundary(slug.replace("_", " ").replace("-", " "), float(max_chars), ellipsis=True)
    return ""


def _build_clean_preview(preview: str, *, short_title: str = "") -> str:
    """Return a clean single-line plain-text teaser stripped of raw Markdown tokens."""
    raw_lines = [ln.strip() for ln in str(preview or "").splitlines() if ln.strip()]
    if not raw_lines:
        return ""
    first_clean = strip_markdown_inline(raw_lines[0])
    if raw_lines[0].startswith("#") and short_title and first_clean == short_title and len(raw_lines) > 1:
        second_clean = strip_markdown_inline(raw_lines[1])
        if second_clean:
            return second_clean
    return first_clean


def _task_priority_key(task: dict[str, Any]) -> tuple[int, int, str]:
    status = str(task.get("status") or "").lower()
    rank = 0 if status == "active" else (1 if status == "done" else 2)
    return (rank, -int(task.get("updated_at_ms") or 0), str(task.get("id") or ""))


def _match_task_for_summary(
    fname: str,
    base_id: str,
    tasks_sorted: list[dict[str, Any]],
) -> dict[str, Any] | None:
    fname_low = fname.strip().lower()
    base_low = base_id.strip().lower()

    # Priority 1: exact `summary_path` filename match
    for task in tasks_sorted:
        sp = str(task.get("summary_path") or "").strip()
        if sp and Path(sp).name.lower() == fname_low:
            return task

    # Priority 2: exact `code` match (case-insensitive)
    for task in tasks_sorted:
        code = str(task.get("code") or "").strip().lower()
        if code and code == base_low:
            return task

    # Priority 3: longest `code` prefix match (`T17-review` -> `T17`, `T36-8` -> parent `T36` if present)
    best_prefix_task: dict[str, Any] | None = None
    best_prefix_len = 0
    for task in tasks_sorted:
        code = str(task.get("code") or "").strip().lower()
        if not code:
            continue
        if base_low.startswith(f"{code}-") or base_low.startswith(f"{code}_"):
            if len(code) > best_prefix_len:
                best_prefix_len = len(code)
                best_prefix_task = task
    if best_prefix_task is not None:
        return best_prefix_task

    # Priority 3b: same parent-prefix stage fallback (e.g. `T25-check` -> `T25-1`, `T22-review-f3-spec` -> `T22-f3-fix`).
    # NEVER cross-bind an independent numeric subtask (`T36-8`) to a different numeric sibling (`T36-9`).
    if _PURE_NUMERIC_SUBTASK_RE.match(base_low):
        return None
    m_parent = _TASK_PARENT_PREFIX_RE.match(base_low)
    if not m_parent:
        return None
    parent = m_parent.group(1).lower()
    tail_tokens = [p for p in re.split(r"[-_]+", m_parent.group(2)) if p]
    if not any(tok in STAGE_SUFFIX_LABELS for tok in tail_tokens):
        return None

    m_base_sub = _NUMERIC_SUB_INDEX_RE.match(base_low)
    base_sub_num = m_base_sub.group(2) if m_base_sub else None
    non_stage_tokens = {tok for tok in tail_tokens if tok not in STAGE_SUFFIX_LABELS}

    best_sibling: dict[str, Any] | None = None
    best_overlap = -1
    for task in tasks_sorted:
        code = str(task.get("code") or "").strip().lower()
        if not (code.startswith(f"{parent}-") or code.startswith(f"{parent}_")):
            continue
        if base_sub_num is not None:
            m_code_sub = _NUMERIC_SUB_INDEX_RE.match(code)
            if m_code_sub and m_code_sub.group(2) != base_sub_num:
                continue
        code_tokens = set(re.split(r"[-_]+", code[len(parent) + 1 :]))
        overlap = len(non_stage_tokens & code_tokens)
        if overlap > best_overlap:
            best_overlap = overlap
            best_sibling = task
    return best_sibling


def enrich_recent_summaries(
    conn: sqlite3.Connection | None,
    home_path: str | Path,
    lead_name: str,
    summaries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach `shortTitle`, `taskCode`, `taskTitle`, and `cleanPreview` to each summary item."""
    _ = home_path
    if not summaries:
        return []
    from .store import list_tasks

    tasks = list_tasks(conn, lead_name) if conn is not None else []
    tasks_sorted = sorted(tasks, key=_task_priority_key)

    enriched: list[dict[str, Any]] = []
    for item in summaries:
        fname = str(item.get("file") or "").strip()
        base_id = fname[: -len(".summary.md")] if fname.endswith(".summary.md") else Path(fname).stem
        preview = str(item.get("preview") or "")
        matched = _match_task_for_summary(fname, base_id, tasks_sorted)

        task_code: str | None = None
        task_title: str | None = None
        if matched is not None:
            raw_code = str(matched.get("code") or "").strip()
            raw_title = str(matched.get("title") or "").strip()
            task_code = raw_code or str(matched.get("id") or "") or None
            task_title = raw_title or None
            base_short = derive_short_title(raw_title, short_title=str(matched.get("short_title") or ""))
            stage_label = _extract_stage_label(base_id, raw_code)
            short_title = _compose_summary_title(base_short, stage_label)
        else:
            short_title = _derive_orphan_summary_title(preview, base_id=base_id)

        clean_preview = _build_clean_preview(preview, short_title=short_title)
        enriched.append({
            **item,
            "shortTitle": short_title,
            "taskCode": task_code,
            "taskTitle": task_title,
            "cleanPreview": clean_preview,
        })
    return enriched


__all__ = [
    "DEFAULT_DERIVED_MAX_CHARS",
    "MAX_SHORT_TITLE_CHARS",
    "STAGE_SUFFIX_LABELS",
    "derive_short_title",
    "enrich_recent_summaries",
    "normalize_short_title",
    "strip_markdown_inline",
    "visual_width",
]
