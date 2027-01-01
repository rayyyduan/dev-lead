"""Synchronous kernel quality linter for decision creation and updates.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import re
from typing import Any

from .errors import ERROR_INVALID_ARGS, KernelError

__all__ = [
    "BODY_MIN_LEN",
    "BODY_WARN_LEN",
    "MAX_LINT_WARNINGS",
    "OPTIONS_MAX_COUNT",
    "OPTIONS_MIN_COUNT",
    "TITLE_MAX_LEN",
    "TITLE_MIN_LEN",
    "is_placeholder_text",
    "lint_decision",
    "normalize_decision_label",
    "normalize_decision_title",
]

TITLE_MIN_LEN = 4
TITLE_MAX_LEN = 80
BODY_MIN_LEN = 8
BODY_WARN_LEN = 400
OPTIONS_MIN_COUNT = 2
OPTIONS_MAX_COUNT = 4
MAX_LINT_WARNINGS = 2

_WS_RE = re.compile(r"\s+")

_EXACT_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "tbd",
        "todo",
        "tba",
        "n/a",
        "na",
        "none",
        "null",
        "placeholder",
        "untitled",
        "待定",
        "待补充",
        "待填写",
        "待确认",
        "未定",
        "占位",
        "占位符",
        "暂无",
    }
)

_GENERIC_OPTION_PLACEHOLDER_RE = re.compile(
    r"^(?:选项|option|opt|choice)\s*[a-z0-9一二三四五六七八九十]+$",
    re.IGNORECASE,
)
_TODO_PLACEHOLDER_RE = re.compile(
    r"^(?:tbd|todo|tba|placeholder)\s*[:：\-]?\s*\d*$",
    re.IGNORECASE,
)
_PUNCT_ONLY_RE = re.compile(r"^[\.\u2026\?？!！\-_~·。，,、]+$")

_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_TASK_ID_RE = re.compile(r"\bt-[0-9a-f]{10}\b", re.IGNORECASE)
_DECISION_UUID_RE = re.compile(r"(?<![0-9a-zA-Z])dec-[0-9a-zA-Z_-]*", re.IGNORECASE)
_BARE_HASH_RE = re.compile(r"(?<![0-9a-zA-Z])[0-9a-f]{12,}(?![0-9a-zA-Z])", re.IGNORECASE)


def normalize_decision_title(title: str) -> str:
    """Collapse whitespace and lowercase a decision title for deduplication."""
    return _WS_RE.sub(" ", str(title or "")).strip().lower()


def normalize_decision_label(label: str) -> str:
    """Collapse whitespace and lowercase an option label for deduplication."""
    return _WS_RE.sub(" ", str(label or "")).strip().lower()


def _non_ws_len(text: str) -> int:
    return len(_WS_RE.sub("", str(text or "")))


def is_placeholder_text(text: str) -> bool:
    """Return True if `text` is a bare placeholder token (TBD/TODO/待定/选项A/option 1/...)."""
    norm = normalize_decision_label(text)
    if not norm:
        return True
    stripped = norm.strip("[]【】()（）<>《》\"'“”‘’")
    if not stripped:
        return True
    if stripped in _EXACT_PLACEHOLDERS:
        return True
    if _GENERIC_OPTION_PLACEHOLDER_RE.match(stripped):
        return True
    if _TODO_PLACEHOLDER_RE.match(stripped):
        return True
    if _PUNCT_ONLY_RE.match(stripped):
        return True
    return False


def _contains_internal_jargon(text: str) -> bool:
    raw = str(text or "")
    return bool(
        _UUID_RE.search(raw)
        or _TASK_ID_RE.search(raw)
        or _DECISION_UUID_RE.search(raw)
        or _BARE_HASH_RE.search(raw)
    )


def lint_decision(
    title: str,
    body: str = "",
    options: list[dict[str, Any]] | None = None,
    *,
    allow_freeform: bool = False,
) -> list[str]:
    """Validate decision quality before persistence.

    Raises `KernelError(ERROR_INVALID_ARGS)` on hard-rule violations.
    Returns up to 2 soft warning messages (`lintWarnings`) on non-blocking quality issues.
    """
    clean_title = str(title or "").strip()
    title_len = _non_ws_len(clean_title)
    if title_len < TITLE_MIN_LEN or title_len > TITLE_MAX_LEN:
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"标题请用 {TITLE_MIN_LEN}–{TITLE_MAX_LEN} 字一句说清要拍板的事（当前去空白长度：{title_len}）",
            details={"rule": "title_length", "length": title_len, "min": TITLE_MIN_LEN, "max": TITLE_MAX_LEN},
        )
    if is_placeholder_text(clean_title):
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"标题禁止使用空泛占位词（{clean_title!r}），请改成具体人话问题",
            details={"rule": "placeholder_title", "title": clean_title},
        )

    clean_body = str(body or "").strip()
    body_len = _non_ws_len(clean_body)
    if body_len < BODY_MIN_LEN:
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"背景摘要过短（去空白须 ≥ {BODY_MIN_LEN} 字，当前 {body_len} 字），请补充 1–2 句人话说明现状与影响",
            details={"rule": "body_too_short", "length": body_len, "min": BODY_MIN_LEN},
        )

    opts = list(options) if options is not None else []
    if not allow_freeform and not (OPTIONS_MIN_COUNT <= len(opts) <= OPTIONS_MAX_COUNT):
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"请提供 {OPTIONS_MIN_COUNT}–{OPTIONS_MAX_COUNT} 个明确选项（当前 {len(opts)} 个；若确需自由输入请显式传 allow_freeform=True）",
            details={"rule": "options_count", "count": len(opts), "min": OPTIONS_MIN_COUNT, "max": OPTIONS_MAX_COUNT},
        )

    seen_labels: set[str] = set()
    seen_keys: set[str] = set()
    recommended_count = 0
    jargon_hit = _contains_internal_jargon(clean_title)

    for idx, item in enumerate(opts):
        if not isinstance(item, dict):
            raise KernelError(
                ERROR_INVALID_ARGS,
                f"options[{idx}] 必须为对象结构",
                details={"rule": "option_type", "index": idx},
            )
        label = str(item.get("label") or "").strip()
        if not label:
            raise KernelError(
                ERROR_INVALID_ARGS,
                f"第 {idx + 1} 个选项的 label 不能为空",
                details={"rule": "option_empty_label", "index": idx},
            )
        if is_placeholder_text(label):
            raise KernelError(
                ERROR_INVALID_ARGS,
                f"选项禁止使用空泛占位词（{label!r}），请改成具体人话方案",
                details={"rule": "placeholder_option", "index": idx, "label": label},
            )
        norm_lbl = normalize_decision_label(label)
        if norm_lbl in seen_labels:
            raise KernelError(
                ERROR_INVALID_ARGS,
                f"选项文案重复：{label!r}，请确保每个选项清晰区分",
                details={"rule": "duplicate_option_label", "index": idx, "label": label},
            )
        seen_labels.add(norm_lbl)

        raw_key = str(item.get("key") or "").strip()
        if raw_key:
            norm_key = raw_key.lower()
            if norm_key in seen_keys:
                raise KernelError(
                    ERROR_INVALID_ARGS,
                    f"选项标识 key 重复：{raw_key!r}",
                    details={"rule": "duplicate_option_key", "index": idx, "key": raw_key},
                )
            seen_keys.add(norm_key)

        if bool(item.get("recommended", False)):
            recommended_count += 1
        if not jargon_hit and _contains_internal_jargon(label):
            jargon_hit = True

    if recommended_count > 1:
        raise KernelError(
            ERROR_INVALID_ARGS,
            f"最多只能标记 1 个推荐选项（当前标记了 {recommended_count} 个）",
            details={"rule": "multiple_recommended", "recommendedCount": recommended_count},
        )

    warnings: list[str] = []
    if jargon_hit:
        warnings.append("标题或选项包含内部 ID/长哈希（如 UUID/t-xxx/dec-），建议改用人话描述")
    if len(clean_body) > BODY_WARN_LEN:
        warnings.append(f"背景摘要偏长（{len(clean_body)} 字 > {BODY_WARN_LEN} 字），建议精简到 2–4 句重点")
    if OPTIONS_MIN_COUNT <= len(opts) <= OPTIONS_MAX_COUNT and recommended_count == 0:
        warnings.append("当前 2–4 个选项均未标记推荐项，建议为最稳妥方案标上 recommended=True")
    return warnings[:MAX_LINT_WARNINGS]
