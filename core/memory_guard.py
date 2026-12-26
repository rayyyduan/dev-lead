"""Pure domain guardrails for long-term memory governance (Python 3.12 stdlib only)."""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import uuid
from typing import Any

from .schema import tx
from .utils import MEMORY_KINDS, MEMORY_SCOPES, now_ms as _now_ms

MAX_MEMORY_TOKENS = 240
TOMBSTONE_PREVIEW_MAX_CHARS = 120
CONSOLIDATION_META_KEY = "memory_last_consolidate_ms"
DEFAULT_CONSOLIDATION_INTERVAL_MS = 86_400_000
DEFAULT_CONSOLIDATION_MIN_CANDIDATES = 5

ERROR_EMPTY_CONTENT = "MEMORY_EMPTY_CONTENT"
ERROR_TOKEN_LIMIT_EXCEEDED = "MEMORY_ENTRY_TOO_LARGE"
ERROR_SECRET_DETECTED = "MEMORY_SECRET_DETECTED"
ERROR_TOMBSTONE_MATCH = "MEMORY_TOMBSTONE_MATCH"

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff]")
_WHITESPACE_RE = re.compile(r"\s+")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?\n])|\n+")

_PLACEHOLDER_SECRET_VALUES: frozenset[str] = frozenset({
    "redacted", "placeholder", "changeme", "example", "example_key", "your_token",
    "your_api_key", "your_secret", "required", "optional", "disabled", "undefined", "localhost",
})
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END\s+[A-Z0-9 ]*PRIVATE KEY-----|[\s\S]*)")),
    ("openai_api_key", re.compile(r"\bsk-(?:proj-|live-|test-|ant-(?:api\d+-)?)?[A-Za-z0-9_-]{12,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}\b")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("ipc_token_assignment", re.compile(r"(?i)(?:['\"])?\bipc_token\b(?:['\"])?\s*[:=]\s*['\"]?([A-Za-z0-9._~+/=-]{6,})['\"]?")),
    ("secret_assignment", re.compile(
        r"(?i)(?:['\"])?\b(?:api[_-]?key|apikey|api[_-]?secret|access[_-]?token|refresh[_-]?token|"
        r"csrf[_-]?token|secret[_-]?key|client[_-]?secret|auth[_-]?token|private[_-]?token|"
        r"private[_-]?key|webhook[_-]?secret|password|passwd|token)\b(?:['\"])?\s*[:=]\s*['\"]?([A-Za-z0-9._~+/=-]{8,})['\"]?"
    )),
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)^(?:ipc_token|api[_-]?key|apikey|api[_-]?secret|access[_-]?token|refresh[_-]?token|"
    r"csrf[_-]?token|secret[_-]?key|client[_-]?secret|auth[_-]?token|private[_-]?token|"
    r"private[_-]?key|webhook[_-]?secret|password|passwd|secret|token)$"
)
_NEGATIVE_POLARITY_RE = re.compile(r"(?i)(?:不要|别再|别用|禁止|严禁|不能|切勿|绝不|避免|弃用|不再使用|\b(?:never|don't|do not|avoid|forbid|stop using|must not|cannot)\b)")
_AFFIRMATIVE_POLARITY_RE = re.compile(r"(?i)(?:必须|总是|统一|默认|一律|务必|优先|采用|\b(?:always|must|prefer|default to|use)\b)")
_QUESTION_CUE_RE = re.compile(r"(?i)(?:[?？]$|^(?:请问|为什么|怎么|如何|是不是|能不能|要不要|可以吗)|(?:吗|呢|么)[?？]?$|^(?:what|why|how|when|where|who|can|could|should|would|is|are|do(?!\s+not\b)|does|did)\b)")
_GREETING_ONLY_RE = re.compile(r"(?i)^(?:hi|hello|hey|ok|okay|thanks|thank you|thx|yes|no|yep|nope|sure|got it|好的|好吧|明白|收到|谢谢|感谢|继续|可以|没问题|嗯|行|了解|开始吧)[!！.。~～]*$")
_CANDIDATE_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("zh_forbid_replace", "rejected_option", re.compile(r"(?:不要用|别再用|别用).{1,60}(?:改用|换成|统一用|直接用|用)")),
    ("zh_redline", "decision", re.compile(r"(?:我的红线|红线是|长期约定|硬性要求|一律)")),
    ("zh_forbid", "rejected_option", re.compile(r"(?:别再|不要再|严禁|绝不要|绝对不要|禁止|以后不要|以后别)")),
    ("zh_remember_prefer", "preference", re.compile(r"(?:记住以后|记住[，,:：]|以后统一|以后默认|以后都|统一使用|每次都要|我偏好)")),
    ("en_replace", "rejected_option", re.compile(r"(?i)\bstop\s+using\b|\b(?:don't|do not)\s+use\b.+\buse\b")),
    ("en_never", "rejected_option", re.compile(r"(?i)\b(?:never\s+(?:use|run|commit|push|modify|touch|delete|skip|write|call)|(?:don't|do not)\s+use)\b")),
    ("en_always_prefer", "preference", re.compile(r"(?i)\b(?:remember\s+to|from now on|always\s+(?:use|run|prefer|keep|check|include|write)|prefer\s+\S+\s+over|my rule is|hard rule)\b")),
)
_SIMILARITY_STOP_WORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "not", "use",
    "always", "never", "must", "should", "dont", "以后", "不要", "别再", "统一", "必须",
})
_TOMBSTONE_STR_COLS: tuple[str, ...] = (
    "tombstone_id", "original_memory_id", "scope", "project_id",
    "lead_name", "content_hash", "content_preview", "source_ref", "reason",
)


def normalize_memory_content(text: str) -> str:
    """Normalize whitespace, zero-width characters, and letter casing for stable hashing."""
    return _WHITESPACE_RE.sub(" ", _ZERO_WIDTH_RE.sub("", str(text or ""))).strip().lower()


def compute_content_hash(text: str) -> str:
    """Return deterministic SHA-256 hex digest of normalized content (empty string if blank)."""
    norm = normalize_memory_content(text)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest() if norm else ""


def estimate_memory_tokens(text: str) -> int:
    """Estimate token count accounting for both CJK characters and English words/identifiers."""
    src = str(text or "").strip()
    if not src:
        return 0
    cjk = len(_CJK_CHAR_RE.findall(src))
    other_non_ascii = max(0, sum(ord(ch) > 127 for ch in src) - cjk)
    ascii_text = src.encode("ascii", "ignore").decode("ascii")
    ascii_non_ws = len(_WHITESPACE_RE.sub("", ascii_text))
    ascii_words = len(_ASCII_WORD_RE.findall(ascii_text))
    ascii_tokens = max(int(math.ceil(ascii_words * 1.3)), int(math.ceil(ascii_non_ws / 3.8)))
    return int(math.ceil(cjk + other_non_ascii * 0.75)) + ascii_tokens


def _is_non_placeholder_secret_val(raw_val: str, *, min_len: int = 6) -> bool:
    val = str(raw_val or "").strip().strip("'\"").rstrip(".,;:")
    low = val.lower()
    if len(val) < min_len or low in _PLACEHOLDER_SECRET_VALUES or len(set(low)) <= 1:
        return False
    return not (val.startswith("[REDACTED") and val.endswith("]"))


def _is_real_secret_match(rule_name: str, match: re.Match[str]) -> bool:
    if rule_name in ("ipc_token_assignment", "secret_assignment"):
        min_len = 6 if rule_name == "ipc_token_assignment" else 8
        return _is_non_placeholder_secret_val(match.group(1) or "", min_len=min_len)
    return True


def detect_sensitive_secret(text: str) -> str | None:
    """Return the matched credential rule name if `text` contains a secret, else None."""
    src = str(text or "")
    for rule_name, pattern in _SECRET_PATTERNS if src else ():
        if any(_is_real_secret_match(rule_name, m) for m in pattern.finditer(src)):
            return rule_name
    return None


def detect_sensitive_in_obj(obj: Any) -> str | None:
    """Recursively detect sensitive credentials in strings or sensitive dict key/value pairs."""
    if isinstance(obj, str):
        return detect_sensitive_secret(obj)
    if isinstance(obj, list):
        for item in obj:
            if (rule := detect_sensitive_in_obj(item)) is not None:
                return rule
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_s = str(k).strip()
            if (rule := detect_sensitive_secret(key_s)) is not None:
                return rule
            if _SENSITIVE_KEY_RE.match(key_s) and isinstance(v, str):
                min_len = 6 if key_s.lower() == "ipc_token" else 8
                if _is_non_placeholder_secret_val(v, min_len=min_len):
                    return "ipc_token_assignment" if key_s.lower() == "ipc_token" else "secret_assignment"
            if (rule := detect_sensitive_in_obj(v)) is not None:
                return rule
    return None


def _redaction_marker(rule_name: str, *, tagged: bool) -> str:
    if tagged:
        return f"[REDACTED:{rule_name}]"
    return "[REDACTED_PRIVATE_KEY]" if rule_name == "private_key_block" else "[REDACTED]"


def redact_sensitive_text(text: str, *, tagged: bool = True) -> str:
    """Replace any detected credentials in `text` with opaque redaction markers."""
    redacted = str(text or "")
    for rule_name, pattern in _SECRET_PATTERNS if redacted else ():
        marker = _redaction_marker(rule_name, tagged=tagged)
        redacted = pattern.sub(
            lambda m, r=rule_name, mk=marker: mk if _is_real_secret_match(r, m) else m.group(0),
            redacted,
        )
    return redacted


def redact_sensitive_obj(obj: Any, *, tagged: bool = True, text_transform: Any = None) -> Any:
    """Recursively redact sensitive credentials in strings and sensitive dict keys."""
    if isinstance(obj, str):
        out = redact_sensitive_text(obj, tagged=tagged)
        return text_transform(out) if text_transform is not None else out
    if isinstance(obj, list):
        return [redact_sensitive_obj(x, tagged=tagged, text_transform=text_transform) for x in obj]
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_s = str(k)
            if _SENSITIVE_KEY_RE.match(key_s.strip()) and isinstance(v, str):
                min_len = 6 if key_s.strip().lower() == "ipc_token" else 8
                if _is_non_placeholder_secret_val(v, min_len=min_len):
                    rule = "ipc_token_assignment" if key_s.strip().lower() == "ipc_token" else "secret_assignment"
                    cleaned[key_s] = _redaction_marker(rule, tagged=tagged)
                    continue
            cleaned[key_s] = redact_sensitive_obj(v, tagged=tagged, text_transform=text_transform)
        return cleaned
    return obj


def _row_to_tombstone(row: sqlite3.Row, *, matched_by: str | None = None, created: bool | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {col: str(row[col]) for col in _TOMBSTONE_STR_COLS}
    out["deleted_at_ms"] = int(row["deleted_at_ms"])
    if matched_by is not None:
        out["matched_by"] = matched_by
    if created is not None:
        out["created"] = created
    return out


def record_tombstone(
    conn: sqlite3.Connection, *, original_memory_id: str = "", scope: str = "global",
    project_id: str = "", lead_name: str = "", content: str = "", source_ref: str = "",
    reason: str = "forgotten", now_ms: int | None = None,
) -> dict[str, Any]:
    """Idempotently record a forgotten-memory tombstone with redacted, truncated preview."""
    clean_scope = str(scope or "global").strip().lower()
    if clean_scope not in MEMORY_SCOPES:
        raise ValueError(f"Invalid tombstone scope: {scope!r}")
    clean_orig, clean_proj, clean_lead = str(original_memory_id or "").strip(), str(project_id or "").strip(), str(lead_name or "").strip()
    clean_source, clean_reason = str(source_ref or "").strip(), str(reason or "forgotten").strip() or "forgotten"
    content_hash = compute_content_hash(content)
    if not content_hash and not clean_source:
        raise ValueError("record_tombstone requires non-empty content or source_ref")

    safe = _WHITESPACE_RE.sub(" ", redact_sensitive_text(content)).strip()
    preview = safe if len(safe) <= TOMBSTONE_PREVIEW_MAX_CHARS else safe[: TOMBSTONE_PREVIEW_MAX_CHARS - 1].rstrip() + "…"
    ts = _now_ms() if now_ms is None else int(now_ms)
    with tx(conn):
        existing = conn.execute(
            "SELECT * FROM memory_tombstones WHERE scope = ? AND project_id = ? AND lead_name = ? "
            "AND content_hash = ? AND source_ref = ? ORDER BY deleted_at_ms DESC LIMIT 1",
            (clean_scope, clean_proj, clean_lead, content_hash, clean_source),
        ).fetchone()
        if existing is not None:
            return _row_to_tombstone(existing, created=False)
        tombstone_id = f"tomb-{ts}-{uuid.uuid4().hex[:8]}"
        conn.execute(
            "INSERT INTO memory_tombstones (tombstone_id, original_memory_id, scope, project_id, lead_name, "
            "content_hash, content_preview, source_ref, reason, deleted_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (tombstone_id, clean_orig, clean_scope, clean_proj, clean_lead, content_hash, preview, clean_source, clean_reason, ts),
        )
        inserted = conn.execute("SELECT * FROM memory_tombstones WHERE tombstone_id = ?", (tombstone_id,)).fetchone()
    return _row_to_tombstone(inserted, created=True)


def find_tombstone_hit(
    conn: sqlite3.Connection, *, content_hash: str, source_ref: str = "",
    scope: str | None = None, project_id: str | None = None, lead_name: str | None = None,
) -> dict[str, Any] | None:
    """Return the latest matching tombstone by `content_hash` or non-empty `source_ref`."""
    clean_hash, clean_source = str(content_hash or "").strip().lower(), str(source_ref or "").strip()
    if not clean_hash and not clean_source:
        return None
    matches, params = [], []
    if clean_hash:
        matches.append("(content_hash = ? AND content_hash != '')")
        params.append(clean_hash)
    if clean_source:
        matches.append("(source_ref = ? AND source_ref != '')")
        params.append(clean_source)
    where = ["(" + " OR ".join(matches) + ")"]

    if scope is not None:
        clean_scope, clean_proj, clean_lead = str(scope).strip().lower(), str(project_id or "").strip(), str(lead_name or "").strip()
        # Writing to `global` is visible across every project and lead, so ANY scope's tombstone must block resurrection.
        if clean_scope != "global":
            branches = ["scope = 'global'"]
            if clean_scope == "project":
                branches.append("(scope = 'project' AND project_id = ?)")
                params.append(clean_proj)
                if clean_proj:
                    branches.append("(scope = 'lead' AND project_id = ?)")
                    params.append(clean_proj)
            else:
                if clean_proj:
                    branches.append("(scope = 'project' AND project_id = ?)")
                    params.append(clean_proj)
                if clean_scope == "lead" or clean_lead:
                    branches.append("(scope = 'lead' AND lead_name = ?)")
                    params.append(clean_lead)
            where.append("(" + " OR ".join(branches) + ")")
    else:
        for col, val in (("project_id", project_id), ("lead_name", lead_name)):
            if val is not None and str(val).strip():
                where.append(f"(scope = 'global' OR {col} = ?)")
                params.append(str(val).strip())

    row = conn.execute(f"SELECT * FROM memory_tombstones WHERE {' AND '.join(where)} ORDER BY deleted_at_ms DESC LIMIT 1", params).fetchone()
    if row is None:
        return None
    hit_h, hit_s = bool(clean_hash and str(row["content_hash"]) == clean_hash), bool(clean_source and str(row["source_ref"]) == clean_source)
    matched_by = "content_hash+source_ref" if (hit_h and hit_s) else ("content_hash" if hit_h else "source_ref")
    return _row_to_tombstone(row, matched_by=matched_by)


def _topic_tokens(text: str) -> set[str]:
    norm = normalize_memory_content(text)
    tokens = {w for w in _ASCII_WORD_RE.findall(norm) if len(w) >= 2 and w not in _SIMILARITY_STOP_WORDS}
    for m in _CJK_RUN_RE.finditer(norm):
        run = m.group(0)
        tokens.update((run,) if len(run) == 1 else (run[i : i + 2] for i in range(len(run) - 1) if run[i : i + 2] not in _SIMILARITY_STOP_WORDS))
    return tokens


def _polarity(text: str) -> int:
    has_neg, has_aff = bool(_NEGATIVE_POLARITY_RE.search(text)), bool(_AFFIRMATIVE_POLARITY_RE.search(text))
    return -1 if (has_neg and not has_aff) else (1 if (has_aff and not has_neg) else 0)


def _scan_active_duplicates_and_conflicts(
    conn: sqlite3.Connection, *, content: str, content_hash: str, scope: str,
    project_id: str, lead_name: str, kind: str, ref_ms: int,
) -> tuple[str | None, list[str]]:
    rows = conn.execute(
        "SELECT id, kind, title, content FROM memories WHERE status = 'active' "
        "AND scope = ? AND project_id = ? AND lead_name = ? AND (valid_until_ms IS NULL OR valid_until_ms > ?) "
        "ORDER BY updated_at_ms DESC LIMIT 200",
        (scope, project_id, lead_name, ref_ms),
    ).fetchall()
    new_tokens, new_pol = _topic_tokens(content), _polarity(content)
    duplicate_of: str | None = None
    warnings: list[str] = []
    for row in rows:
        eid, etitle, econtent = str(row["id"]), str(row["title"] or ""), str(row["content"] or "")
        if compute_content_hash(econtent) == content_hash:
            duplicate_of = duplicate_of or eid
            warnings.append(f"Exact duplicate of active memory {eid} ({etitle}).")
            continue
        etokens = _topic_tokens(econtent)
        if not new_tokens or not etokens:
            continue
        overlap = new_tokens & etokens
        sim = len(overlap) / len(new_tokens | etokens)
        if sim >= 0.72:
            if duplicate_of is None and sim >= 0.85:
                duplicate_of = eid
            warnings.append(f"Highly similar to active memory {eid} ({etitle}, similarity={sim:.2f}).")
            continue
        epol = _polarity(econtent)
        same_family = str(row["kind"] or "") == kind or kind in ("preference", "decision", "rejected_option")
        if same_family and new_pol != 0 and epol != 0 and new_pol != epol and (sim >= 0.3 or len(overlap) >= 2):
            warnings.append(f"Potential conflict with active memory {eid} ({etitle}): opposite directive on overlapping topic; consider superseding it.")
    return duplicate_of, warnings


def validate_memory_write(
    conn: sqlite3.Connection, *, content: str, scope: str = "lead", project_id: str = "",
    lead_name: str = "", source_ref: str = "", kind: str = "lesson", title: str = "",
    skip_tombstone: bool = False, max_tokens: int = MAX_MEMORY_TOKENS, now_ms: int | None = None,
) -> dict[str, Any]:
    """Run fail-closed write validation and return structured diagnostics without leaking secrets."""
    clean_content, clean_title = str(content or "").strip(), str(title or "").strip()
    clean_scope, clean_proj = str(scope or "lead").strip().lower(), str(project_id or "").strip()
    clean_lead, clean_source = str(lead_name or "").strip(), str(source_ref or "").strip()
    clean_kind = str(kind or "lesson").strip().lower()
    content_hash = compute_content_hash(clean_content)
    estimated_tokens = estimate_memory_tokens(f"{clean_title}\n{clean_content}" if clean_title else clean_content)

    def _fail(code: str, message: str, *, tombstone: dict[str, Any] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False, "error_code": code, "error": message, "content_hash": content_hash,
            "estimated_tokens": estimated_tokens, "duplicate_of": None, "warnings": [],
        }
        if tombstone is not None:
            out["tombstone"] = tombstone
        return out

    if not clean_content:
        return _fail(ERROR_EMPTY_CONTENT, "Memory content must not be empty.")
    if estimated_tokens > int(max_tokens):
        return _fail(ERROR_TOKEN_LIMIT_EXCEEDED, f"Memory entry exceeds single-entry token cap ({estimated_tokens} > {int(max_tokens)}).")
    for candidate_text in (clean_content, clean_title, clean_source):
        secret_rule = detect_sensitive_secret(candidate_text)
        if secret_rule is not None:
            return _fail(ERROR_SECRET_DETECTED, f"Refused to store sensitive credential ({secret_rule}); secrets cannot enter long-term memory.")
    if not skip_tombstone:
        hit = find_tombstone_hit(conn, content_hash=content_hash, source_ref=clean_source, scope=clean_scope, project_id=clean_proj, lead_name=clean_lead)
        if hit is not None:
            return _fail(ERROR_TOMBSTONE_MATCH, f"Forgotten memory cannot be restored (matched tombstone {hit['tombstone_id']} via {hit['matched_by']}).", tombstone=hit)

    duplicate_of, warnings = _scan_active_duplicates_and_conflicts(
        conn, content=clean_content, content_hash=content_hash, scope=clean_scope,
        project_id=clean_proj, lead_name=clean_lead,
        kind=clean_kind if clean_kind in MEMORY_KINDS else "lesson",
        ref_ms=_now_ms() if now_ms is None else int(now_ms),
    )
    return {
        "ok": True, "error_code": None, "error": None, "content_hash": content_hash,
        "estimated_tokens": estimated_tokens, "duplicate_of": duplicate_of, "warnings": warnings,
    }


def detect_memory_candidates(
    user_text: str, *, lead_name: str = "", source_ref: str = "", max_candidates: int = 3,
) -> list[dict[str, Any]]:
    """Deterministically extract candidate memory suggestions from explicit user directives."""
    raw = str(user_text or "").strip()
    if not raw:
        return []
    clean_lead, clean_source = str(lead_name or "").strip(), str(source_ref or "").strip()
    seen_hashes: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for part in _SENTENCE_SPLIT_RE.split(_FENCED_CODE_RE.sub("\n", raw)):
        segment = _WHITESPACE_RE.sub(" ", part).strip()
        if (
            len(segment) < 6 or _GREETING_ONLY_RE.match(segment)
            or _QUESTION_CUE_RE.search(segment) or detect_sensitive_secret(segment) is not None
        ):
            continue
        tokens = estimate_memory_tokens(segment)
        matched = next(((n, k) for n, k, p in _CANDIDATE_RULES if p.search(segment)), None) if 0 < tokens <= MAX_MEMORY_TOKENS else None
        content_hash = compute_content_hash(segment) if matched else ""
        if not matched or not content_hash or content_hash in seen_hashes:
            continue
        seen_hashes.add(content_hash)
        trimmed = segment.strip(" \t\r\n。！？!?,，;；:：")
        candidates.append({
            "kind": matched[1], "title": trimmed if len(trimmed) <= 44 else trimmed[:43].rstrip() + "…",
            "content": segment, "content_hash": content_hash, "source_ref": clean_source,
            "lead_name": clean_lead, "status": "candidate", "trigger": matched[0], "estimated_tokens": tokens,
        })
        if len(candidates) >= max(1, int(max_candidates)):
            break
    return candidates


def evaluate_consolidation_gate(
    conn: sqlite3.Connection, *, now_ms: int | None = None,
    min_interval_ms: int = DEFAULT_CONSOLIDATION_INTERVAL_MS,
    min_candidates: int = DEFAULT_CONSOLIDATION_MIN_CANDIDATES,
) -> dict[str, Any]:
    """Evaluate whether daily/idle memory consolidation should run based on elapsed time and pressure."""
    ref_ms = _now_ms() if now_ms is None else int(now_ms)
    eff_interval, eff_min = max(0, int(min_interval_ms)), max(1, int(min_candidates))
    kv = conn.execute("SELECT value FROM meta_kv WHERE key = ?", (CONSOLIDATION_META_KEY,)).fetchone()
    try:
        last_ms = max(0, int(str(kv["value"]).strip())) if (kv and kv["value"] is not None) else 0
    except ValueError:
        last_ms = 0
    elapsed_ms = (ref_ms - last_ms) if last_ms > 0 else None
    interval_ok = (last_ms <= 0) or (ref_ms - last_ms >= eff_interval)

    counts = conn.execute(
        "SELECT SUM(CASE WHEN status = 'candidate' THEN 1 ELSE 0 END) AS cands, "
        "SUM(CASE WHEN status = 'active' AND valid_until_ms IS NOT NULL AND valid_until_ms <= ? THEN 1 ELSE 0 END) AS exp "
        "FROM memories",
        (ref_ms,),
    ).fetchone()
    candidate_count = int(counts["cands"] or 0) if counts else 0
    expired_active_count = int(counts["exp"] or 0) if counts else 0

    seen_keys: set[tuple[str, str, str, str]] = set()
    duplicate_active_count = 0
    for row in conn.execute(
        "SELECT scope, project_id, lead_name, content FROM memories "
        "WHERE status = 'active' AND (valid_until_ms IS NULL OR valid_until_ms > ?)", (ref_ms,)
    ).fetchall():
        h = compute_content_hash(str(row["content"] or ""))
        if not h:
            continue
        key = (str(row["scope"]), str(row["project_id"]), str(row["lead_name"]), h)
        duplicate_active_count += int(key in seen_keys)
        seen_keys.add(key)

    redundant_count = expired_active_count + duplicate_active_count
    pending_total = candidate_count + redundant_count
    should = interval_ok and pending_total >= eff_min
    reason = "due" if should else ("interval_not_elapsed" if not interval_ok else "below_threshold")
    return {
        "should_consolidate": should, "reason": reason, "last_consolidate_ms": last_ms,
        "now_ms": ref_ms, "elapsed_ms": elapsed_ms, "min_interval_ms": eff_interval,
        "next_eligible_at_ms": (last_ms + eff_interval) if last_ms > 0 else ref_ms,
        "candidate_count": candidate_count, "redundant_count": redundant_count,
        "expired_active_count": expired_active_count, "duplicate_active_count": duplicate_active_count,
        "pending_total": pending_total, "min_candidates": eff_min,
    }


def mark_consolidated(conn: sqlite3.Connection, now_ms: int | None = None) -> int:
    """Persist the latest consolidation timestamp in `meta_kv`."""
    ref_ms = _now_ms() if now_ms is None else int(now_ms)
    with tx(conn):
        conn.execute(
            "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at_ms = excluded.updated_at_ms",
            (CONSOLIDATION_META_KEY, str(ref_ms), ref_ms),
        )
    return ref_ms


__all__ = [
    "CONSOLIDATION_META_KEY", "DEFAULT_CONSOLIDATION_INTERVAL_MS", "DEFAULT_CONSOLIDATION_MIN_CANDIDATES",
    "ERROR_EMPTY_CONTENT", "ERROR_SECRET_DETECTED", "ERROR_TOKEN_LIMIT_EXCEEDED", "ERROR_TOMBSTONE_MATCH",
    "MAX_MEMORY_TOKENS", "TOMBSTONE_PREVIEW_MAX_CHARS", "compute_content_hash",
    "detect_memory_candidates", "detect_sensitive_in_obj", "detect_sensitive_secret", "estimate_memory_tokens",
    "evaluate_consolidation_gate", "find_tombstone_hit", "mark_consolidated",
    "normalize_memory_content", "record_tombstone", "redact_sensitive_obj", "redact_sensitive_text", "validate_memory_write",
]
