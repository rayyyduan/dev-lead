#!/usr/bin/env python3
"""Progressive Dev-Lead Registry (pure Python 3.12 stdlib, zero external deps).

Implements a 3-layer progressive disclosure index for multi-instance dev-lead:
  - L1 (Picker / Routing): lightweight metadata index (`registry.json`) + zero-token
    deterministic matching by `cwd` (repo path), `keywords`, `name`, and `scope`.
  - L2 (Active Sibling Awareness): 1-line-per-lead compact directory injected into
    active recovery anchors so sibling `state.md` files are never read cross-instance.
  - L3 (Activated / Taken Over): full `state.md` loaded only for the bound instance.

Markdown (`<home>/<name>/state.md`) always remains the Single Source of Truth;
`<home>/registry.json` (mode 0600) is a pure derived cache rebuilt on demand.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePath
from typing import Any, Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]


REGISTRY_VERSION = 1
DEFAULT_HARNESS = "antigravity"
ROLE_LEAD = "lead"
ROLE_META = "meta"
VALID_ROLES = {ROLE_LEAD, ROLE_META}
DEFAULT_STALL_MINUTES = 25

_SAFE_NAME_RE = re.compile(r"^[^\s/\\.][^\s/\\]{0,47}$")
_SECTION_HEADER_RE = re.compile(r"^##\s+(.+)$")
_ENV_SECTION_RE = re.compile(r"^环境与监听(?:\s|$|[（(])|^环境(?:\s|$|[（(])")
_PENDING_SECTION_RE = re.compile(r"^待拍板(?:\s|$|[（(])")
_IN_PROGRESS_SECTION_RE = re.compile(r"^进行中(?:\s|$|[（(])")
_TOP_BULLET_RE = re.compile(r"^ {0,1}(?:[-*]|\d+[.)])\s+(.+)$")
_ANY_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+")
_FENCE_RE = re.compile(r"^\s*```")

_SUMMARY_PATH_RE = re.compile(r"(?:^|[\s(`\"'[：:/])(reports/[^\s)`\"'<>|，。；;\\]+?\.summary\.md)")
_STARTED_TOKEN_RE = re.compile(
    r"`?\bstarted\s*[:：]\s*(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?|\d{2}-\d{2}\s+\d{2}:\d{2})`?",
    re.IGNORECASE,
)
_LEADING_TASK_ID_RE = re.compile(
    r"^(?:\*\*|`)?(P\d+|T\d+(?:-\d+)?|D\d+)(?:\*\*|`)?(?=\s|$|[:：·•\-—–|｜（(])",
    re.IGNORECASE,
)
_EXEC_ID_RE = re.compile(r"\b((?:T|P|D)\d+-\d+)\b", re.IGNORECASE)
_TASK_ID_RE = re.compile(r"\b((?:T|P|D)\d+(?:-\d+)?)\b", re.IGNORECASE)

_CMD_PREFIX_RE = re.compile(r"^(?:/compact\s+)?/dev-lead(?:\s+|$)", re.IGNORECASE)
_PAREN_REMARK_RE = re.compile(r"（[^）]*）|\([^)]*\)")
_REPO_SPLIT_RE = re.compile(r"[,，、;；]+")
_KEYWORD_SPLIT_RE = re.compile(r"[,，、/／;；\s]+")
_ASCII_ONLY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$", re.IGNORECASE)
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,}", re.IGNORECASE)
_CJK_CHUNK_RE = re.compile(r"[\u4e00-\u9fff]+")
_CJK_EDGE_PARTICLES = "与和及的等或之"

_PLACEHOLDER_RE = re.compile(
    r"^(?:"
    r"[（(]\s*(?:待补充|待填|待定|可选|无|暂无|空|none|n/a|tbd|todo|optional)[^）)]*[）)]"
    r"|<\s*(?:待补充|待填|待定|可选|无|暂无|none|tbd|todo|optional)[^>]*>"
    r"|(?:待补充|待填|待定|可选|无|暂无|空|none|n/a|tbd|todo|optional)"
    r"|(?:待补充|待填|可选)\s*[，,:：].*"
    r"|[-—–_~.·]+"
    r")$",
    re.IGNORECASE,
)

_ITEM_PLACEHOLDER_RE = re.compile(
    r"^(?:[（(]\s*(?:无|暂无|空|none|n/a)\s*[）)]"
    r"|暂无(?:监听|任务|进行中|待拍板)?"
    r"|无(?:监听|任务|进行中|待拍板)?"
    r"|空|none|n/a|-|—|–|\.{3})$",
    re.IGNORECASE,
)

_SCOPE_ASCII_STOP = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "this",
        "that",
        "into",
        "onto",
        "about",
        "all",
        "any",
        "etc",
        "via",
        "per",
        "not",
        "but",
        "are",
        "was",
        "dev",
        "lead",
    }
)

_SCOPE_CJK_STOP = frozenset(
    {
        "负责",
        "范围",
        "处理",
        "问题",
        "相关",
        "以及",
        "其他",
        "所有",
        "日常",
        "通用",
        "维护",
        "管理",
        "支持",
        "工作",
        "任务",
        "大管家",
        "实例",
        "边界",
        "一句",
        "说明",
        "职责",
        "主要",
        "包括",
        "涵盖",
        "涉及",
        "用于",
        "进行",
    }
)


def _compile_field_re(labels: tuple[str, ...]) -> re.Pattern[str]:
    joined = "|".join(re.escape(lb) for lb in labels)
    return re.compile(
        rf"^\s*(?:[-*]\s+)?(?:\*\*)?(?:{joined})\s*(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*(.*?)\s*$",
        re.IGNORECASE,
    )


_ROLE_FIELD_RE = _compile_field_re(("角色", "role"))
_SCOPE_FIELD_RE = _compile_field_re(("负责范围", "scope"))
_REPOS_FIELD_RE = _compile_field_re(("适用仓库", "repos"))
_WORKDIR_FIELD_RE = _compile_field_re(("工作目录",))
_KEYWORDS_FIELD_RE = _compile_field_re(("关键词", "keywords"))


def _strip_wrappers(text: str) -> str:
    val = (text or "").strip()
    while len(val) >= 4 and val.startswith("**") and val.endswith("**") and "**" not in val[2:-2]:
        val = val[2:-2].strip()
    while len(val) >= 4 and val.startswith("__") and val.endswith("__") and "__" not in val[2:-2]:
        val = val[2:-2].strip()
    while len(val) >= 2 and val[0] == val[-1] and val[0] in ("`", '"', "'") and val[0] not in val[1:-1]:
        val = val[1:-1].strip()
    return val


def _is_placeholder(text: str) -> bool:
    cleaned = _strip_wrappers(text)
    if not cleaned:
        return True
    return bool(_PLACEHOLDER_RE.match(cleaned))


def _looks_like_path(text: str) -> bool:
    s = _strip_wrappers(text)
    if not s:
        return False
    if s.startswith(("/", "~/", "~\\", "./", "../")):
        return True
    return bool(re.match(r"^[A-Za-z]:[/\\]", s))


def _clean_repo_value(raw: str) -> list[str]:
    if _is_placeholder(raw):
        return []
    without_parens = _PAREN_REMARK_RE.sub(" ", raw)
    repos: list[str] = []
    seen: set[str] = set()
    for chunk in _REPO_SPLIT_RE.split(without_parens):
        part = chunk.strip()
        if not part:
            continue
        # Handle inline pipe commentary like `/workspace/app | 分支 main`, while keeping piped paths if any.
        sub_parts = [p.strip() for p in re.split(r"[|｜]", part) if p.strip()]
        candidates: list[str] = []
        if len(sub_parts) > 1:
            candidates.append(sub_parts[0])
            for extra in sub_parts[1:]:
                if _looks_like_path(extra):
                    candidates.append(extra)
        elif sub_parts:
            candidates.append(sub_parts[0])

        for cand in candidates:
            cleaned = _strip_wrappers(cand).strip()
            if not cleaned or _is_placeholder(cleaned):
                continue
            if len(cleaned) > 1 and cleaned.endswith("/") and not re.match(r"^[A-Za-z]:/$", cleaned):
                cleaned = cleaned.rstrip("/")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                repos.append(cleaned)
    return repos


def _clean_keywords_value(raw: str) -> list[str]:
    if _is_placeholder(raw):
        return []
    keywords: list[str] = []
    seen_lower: set[str] = set()
    for token in _KEYWORD_SPLIT_RE.split(raw):
        cleaned = _strip_wrappers(token).strip()
        if not cleaned or _is_placeholder(cleaned):
            continue
        low = cleaned.lower()
        if low not in seen_lower:
            seen_lower.add(low)
            keywords.append(cleaned)
    return keywords


def _split_sections(state_text: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    header_lines: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    current_title: str | None = None
    current_lines: list[str] = []
    in_fence = False

    for raw_line in (state_text or "").splitlines():
        if _FENCE_RE.match(raw_line):
            in_fence = not in_fence
            if current_title is None:
                header_lines.append(raw_line)
            else:
                current_lines.append(raw_line)
            continue

        if not in_fence:
            sec_match = _SECTION_HEADER_RE.match(raw_line.strip())
            if sec_match:
                if current_title is not None:
                    sections.append((current_title, current_lines))
                current_title = sec_match.group(1).strip()
                current_lines = []
                continue

        if current_title is None:
            header_lines.append(raw_line)
        else:
            current_lines.append(raw_line)

    if current_title is not None:
        sections.append((current_title, current_lines))
    return header_lines, sections


def _normalize_role(raw: str) -> str:
    cleaned = _strip_wrappers(_PAREN_REMARK_RE.sub("", raw or "")).strip().lower()
    if not cleaned:
        return ROLE_LEAD
    if cleaned == ROLE_META or cleaned.startswith(f"{ROLE_META} ") or cleaned.startswith(f"{ROLE_META}-") or "总管" in cleaned:
        return ROLE_META
    return ROLE_LEAD


def parse_scope_card(state_text: str) -> dict[str, Any]:
    """Tolerantly extract top-level scope card (`role`, `scope`, `repos`, `keywords`) from `state.md`.

    Falls back to `## 环境与监听` -> `工作目录：` when explicit `适用仓库：` is absent so
    existing instances gain directory-based routing without manual migration.
    """
    header_lines, sections = _split_sections(state_text)

    role = ROLE_LEAD
    role_found = False
    scope = ""
    repos: list[str] = []
    keywords: list[str] = []
    header_workdirs: list[str] = []

    for line in header_lines:
        if not role_found:
            m_role = _ROLE_FIELD_RE.match(line)
            if m_role:
                cand_role = _strip_wrappers(m_role.group(1))
                if cand_role and not _is_placeholder(cand_role):
                    role = _normalize_role(cand_role)
                    role_found = True
                continue

        if not scope:
            m = _SCOPE_FIELD_RE.match(line)
            if m:
                cand = _strip_wrappers(m.group(1))
                if cand and not _is_placeholder(cand):
                    scope = cand
                continue

        m = _REPOS_FIELD_RE.match(line)
        if m:
            for r in _clean_repo_value(m.group(1)):
                if r not in repos:
                    repos.append(r)
            continue

        m = _KEYWORDS_FIELD_RE.match(line)
        if m:
            seen_kw = {k.lower() for k in keywords}
            for kw in _clean_keywords_value(m.group(1)):
                if kw.lower() not in seen_kw:
                    seen_kw.add(kw.lower())
                    keywords.append(kw)
            continue

        m = _WORKDIR_FIELD_RE.match(line)
        if m:
            for r in _clean_repo_value(m.group(1)):
                if r not in header_workdirs:
                    header_workdirs.append(r)

    env_explicit_repos: list[str] = []
    env_workdirs: list[str] = []
    for title, sec_lines in sections:
        if not _ENV_SECTION_RE.match(title):
            continue
        for line in sec_lines:
            m_repo = _REPOS_FIELD_RE.match(line)
            if m_repo:
                for r in _clean_repo_value(m_repo.group(1)):
                    if r not in env_explicit_repos:
                        env_explicit_repos.append(r)
                continue
            m_wd = _WORKDIR_FIELD_RE.match(line)
            if m_wd:
                for r in _clean_repo_value(m_wd.group(1)):
                    if r not in env_workdirs:
                        env_workdirs.append(r)

    if not repos:
        if env_explicit_repos:
            repos = env_explicit_repos
        elif env_workdirs:
            repos = env_workdirs
        elif header_workdirs:
            repos = header_workdirs

    return {
        "role": role,
        "scope": scope,
        "repos": repos,
        "keywords": keywords,
    }


def _count_section_items(sections: list[tuple[str, list[str]]], header_re: re.Pattern[str]) -> int:
    count = 0
    for title, sec_lines in sections:
        if not header_re.match(title):
            continue
        in_fence = False
        in_comment = False
        for raw_line in sec_lines:
            stripped = raw_line.strip()
            if _FENCE_RE.match(raw_line):
                in_fence = not in_fence
                continue
            if in_fence or not stripped:
                continue
            if in_comment:
                if "-->" in stripped:
                    in_comment = False
                continue
            if stripped.startswith("<!--"):
                if "-->" not in stripped[4:]:
                    in_comment = True
                continue

            m = _TOP_BULLET_RE.match(raw_line)
            if not m:
                continue
            item_text = m.group(1).strip()
            item_text = re.sub(r"^\[[ xX]\]\s*", "", item_text).strip()
            if not item_text or _ITEM_PLACEHOLDER_RE.match(item_text) or _is_placeholder(item_text):
                continue
            count += 1
    return count


def _get_stall_threshold_seconds() -> float:
    raw = os.environ.get("DEV_LEAD_STALL_MINUTES", "").strip()
    if raw:
        try:
            minutes = float(raw)
            if math.isfinite(minutes) and minutes > 0:
                return minutes * 60.0
        except ValueError:
            pass
    return float(DEFAULT_STALL_MINUTES * 60)


def _parse_started_ts(raw_text: str, now_ts: float) -> float | None:
    if not raw_text:
        return None
    match = _STARTED_TOKEN_RE.search(raw_text)
    if not match:
        return None
    token = match.group(1).strip()
    if not token:
        return None

    if re.match(
        r"^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$",
        token,
        re.IGNORECASE,
    ):
        iso_str = token.replace(" ", "T")
        if iso_str.endswith(("Z", "z")):
            iso_str = iso_str[:-1] + "+00:00"
        elif re.search(r"[+-]\d{4}$", iso_str):
            iso_str = iso_str[:-2] + ":" + iso_str[-2:]
        try:
            return datetime.fromisoformat(iso_str).timestamp()
        except ValueError:
            return None

    full_local = re.match(r"^(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?$", token)
    if full_local:
        try:
            return datetime(
                int(full_local.group(1)),
                int(full_local.group(2)),
                int(full_local.group(3)),
                int(full_local.group(4)),
                int(full_local.group(5)),
                int(full_local.group(6) or 0),
            ).timestamp()
        except ValueError:
            return None

    short_local = re.match(r"^(\d{2})-(\d{2})\s+(\d{2}):(\d{2})$", token)
    if short_local:
        mo, d, h, mi = (
            int(short_local.group(1)),
            int(short_local.group(2)),
            int(short_local.group(3)),
            int(short_local.group(4)),
        )
        year = datetime.fromtimestamp(now_ts).year
        try:
            ts = datetime(year, mo, d, h, mi).timestamp()
        except ValueError:
            return None
        if ts - now_ts > 86_400:
            try:
                ts = datetime(year - 1, mo, d, h, mi).timestamp()
            except ValueError:
                return None
        return ts
    return None


def _extract_in_progress_blocks(sections: list[tuple[str, list[str]]]) -> list[list[str]]:
    blocks: list[list[str]] = []
    for title, sec_lines in sections:
        if not _IN_PROGRESS_SECTION_RE.match(title):
            continue
        in_fence = False
        in_comment = False
        current: list[str] | None = None
        for raw_line in sec_lines:
            stripped = raw_line.strip()
            if _FENCE_RE.match(raw_line):
                in_fence = not in_fence
                continue
            if in_fence or not stripped:
                continue
            if in_comment:
                if "-->" in stripped:
                    in_comment = False
                continue
            if stripped.startswith("<!--"):
                if "-->" not in stripped[4:]:
                    in_comment = True
                continue
            if _TOP_BULLET_RE.match(raw_line):
                if current:
                    blocks.append(current)
                current = [raw_line]
            elif current is not None:
                current.append(raw_line)
        if current:
            blocks.append(current)
    return blocks


def _count_instance_alerts(
    inst_dir: Path,
    state_mtime: float,
    sections: list[tuple[str, list[str]]],
    now_ts: float | None = None,
) -> int:
    """Fast zero-import count of ready-to-collect summaries + stalled in-progress tasks."""
    blocks = _extract_in_progress_blocks(sections)
    if not blocks:
        return 0

    resolved_now = time.time() if now_ts is None else float(now_ts)
    stall_sec = _get_stall_threshold_seconds()
    reports_dir = inst_dir / "reports"

    summary_names_lower: set[str] = set()
    summary_bases_lower: set[str] = set()
    if reports_dir.is_dir():
        try:
            for p in reports_dir.glob("*.summary.md"):
                if not p.is_file() or p.name.startswith("."):
                    continue
                summary_names_lower.add(p.name.lower())
                base = p.name[: -len(".summary.md")]
                if base:
                    summary_bases_lower.add(base.lower())
        except OSError:
            pass

    alerts = 0
    for block_lines in blocks:
        first_line = _ANY_BULLET_PREFIX_RE.sub("", block_lines[0]).strip()
        first_line = re.sub(r"^\[[ xX]\]\s*", "", first_line).strip()
        if not first_line or _ITEM_PLACEHOLDER_RE.match(first_line) or _is_placeholder(first_line):
            continue

        raw = "\n".join(block_lines)
        matched_summary = False

        sum_match = _SUMMARY_PATH_RE.search(raw)
        if sum_match and ".." not in sum_match.group(1):
            if Path(sum_match.group(1)).name.lower() in summary_names_lower:
                matched_summary = True
        else:
            id_match = _LEADING_TASK_ID_RE.match(first_line)
            task_id = id_match.group(1).lower() if id_match else None
            if task_id:
                if task_id in summary_bases_lower:
                    matched_summary = True
                elif "-" not in task_id:
                    prefix = f"{task_id}-"
                    for exec_id in _EXEC_ID_RE.findall(raw):
                        if exec_id.lower().startswith(prefix) and exec_id.lower() in summary_bases_lower:
                            matched_summary = True
                            break
            else:
                for cand in _EXEC_ID_RE.findall(raw) + _TASK_ID_RE.findall(raw):
                    if cand.lower() in summary_bases_lower:
                        matched_summary = True
                        break

        if matched_summary:
            alerts += 1
            continue

        explicit_start = _parse_started_ts(raw, resolved_now)
        effective_start = explicit_start if explicit_start is not None else state_mtime
        if resolved_now - effective_start >= stall_sec:
            alerts += 1

    return alerts


def _read_owner_info(inst_dir: Path) -> tuple[str, str]:
    owner = ""
    harness = DEFAULT_HARNESS

    owner_file = inst_dir / ".owner"
    if owner_file.is_file():
        try:
            owner = owner_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            owner = ""

    meta_file = inst_dir / ".owner.json"
    if meta_file.is_file():
        try:
            parsed = json.loads(meta_file.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(parsed, dict):
                if not owner:
                    owner = str(parsed.get("conversationId") or "").strip()
                raw_harness = str(parsed.get("harness") or "").strip()
                if raw_harness:
                    harness = raw_harness
        except (OSError, json.JSONDecodeError):
            pass

    return owner, harness


def _iso_utc_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scan_registry(home: Path) -> dict[str, Any]:
    leads: list[dict[str, Any]] = []
    if home.is_dir():
        try:
            entries = sorted(home.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        now_ts = time.time()
        for entry in entries:
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            state_path = entry / "state.md"
            if not state_path.is_file():
                continue
            try:
                state_text = state_path.read_text(encoding="utf-8", errors="ignore")
                mtime = state_path.stat().st_mtime
            except OSError:
                continue

            card = parse_scope_card(state_text)
            _, sections = _split_sections(state_text)
            pending_count = _count_section_items(sections, _PENDING_SECTION_RE)
            in_progress_count = _count_section_items(sections, _IN_PROGRESS_SECTION_RE)
            alert_count = _count_instance_alerts(entry, mtime, sections, now_ts=now_ts) if in_progress_count > 0 else 0
            owner, harness = _read_owner_info(entry)

            leads.append(
                {
                    "name": entry.name,
                    "role": card["role"],
                    "scope": card["scope"],
                    "repos": card["repos"],
                    "keywords": card["keywords"],
                    "harness": harness,
                    "owner": owner,
                    "pending_count": pending_count,
                    "in_progress_count": in_progress_count,
                    "alert_count": alert_count,
                    "updated_at": _iso_utc_from_ts(mtime),
                }
            )

    return {
        "version": REGISTRY_VERSION,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "leads": leads,
    }


def _atomic_write_private_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def rebuild_registry(home: Path) -> dict[str, Any]:
    """Scan all valid `<home>/<name>/state.md` instances and atomically write 0600 `registry.json`."""
    registry = _scan_registry(home)
    _atomic_write_private_json(home / "registry.json", registry)
    return registry


def load_or_rebuild_registry(home: Path) -> dict[str, Any]:
    """Refresh and return the latest lightweight registry (fail-open fallback to cached/in-memory)."""
    if not home.is_dir():
        return {
            "version": REGISTRY_VERSION,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "leads": [],
        }
    try:
        return rebuild_registry(home)
    except OSError:
        reg_path = home / "registry.json"
        if reg_path.is_file():
            try:
                parsed = json.loads(reg_path.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(parsed, dict) and isinstance(parsed.get("leads"), list):
                    return parsed
            except (OSError, json.JSONDecodeError):
                pass
        return _scan_registry(home)


def _normalize_path(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    return os.path.normpath(os.path.expanduser(cleaned))


def _cwd_matches_repo(cwd_norm: str, repo_raw: str) -> tuple[bool, int]:
    if not cwd_norm:
        return False, 0
    repo_norm = _normalize_path(repo_raw)
    if not repo_norm or repo_norm in ("/", ".", "\\"):
        return False, 0
    if cwd_norm == repo_norm:
        return True, len(repo_norm)
    try:
        if PurePath(cwd_norm).is_relative_to(PurePath(repo_norm)):
            return True, len(repo_norm)
    except ValueError:
        pass
    return False, 0


def _term_in_query(term: str, query_lower: str) -> bool:
    low = (term or "").strip().lower()
    if not low or not query_lower:
        return False
    if _ASCII_ONLY_RE.match(low):
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(low)}(?![a-z0-9])", query_lower))
    return low in query_lower


def _match_scope_fragments(
    scope: str,
    query_lower: str,
    *,
    already_matched_lower: set[str],
    max_fragments: int = 3,
) -> list[str]:
    if not scope or not query_lower:
        return []

    matched: list[str] = []
    seen_lower: set[str] = set(already_matched_lower)

    # 1. ASCII/alphanumeric terms from scope (e.g. `413`, `upload`, `oauth`).
    for tok in _ASCII_TOKEN_RE.findall(scope):
        low = tok.lower()
        if low in _SCOPE_ASCII_STOP or low in seen_lower:
            continue
        if _term_in_query(low, query_lower):
            seen_lower.add(low)
            matched.append(tok)
            if len(matched) >= max_fragments:
                return matched

    # 2. CJK maximal non-overlapping fragment matches (length >= 2) per contiguous CJK chunk.
    for chunk in _CJK_CHUNK_RE.findall(scope):
        chunk_len = len(chunk)
        if chunk_len < 2:
            continue
        idx = 0
        while idx <= chunk_len - 2:
            best_end = 0
            if chunk[idx : idx + 2] in query_lower:
                end = idx + 2
                while end < chunk_len and chunk[idx : end + 1] in query_lower:
                    end += 1
                best_end = end
            if best_end:
                frag = chunk[idx:best_end].strip(_CJK_EDGE_PARTICLES)
                if len(frag) >= 2 and frag not in _SCOPE_CJK_STOP and frag not in seen_lower:
                    seen_lower.add(frag)
                    matched.append(frag)
                    if len(matched) >= max_fragments:
                        return matched
                idx = best_end
            else:
                idx += 1

    return matched


def match_leads(
    registry: dict[str, Any],
    *,
    query_text: str = "",
    cwd: str = "",
) -> list[dict[str, Any]]:
    """Zero-token deterministic lead routing & scoring.

    Scoring weights:
      - `cwd` exact match or subdirectory inside any `repos` entry: +50
      - Each `keywords` hit in `query_text` (case-insensitive): +20
      - `name` hit in `query_text`: +25
      - Each distinct `scope` fragment hit in `query_text` (up to 3): +10
    """
    leads = registry.get("leads") if isinstance(registry, dict) else None
    if not isinstance(leads, list) or not leads:
        return []

    effective_query = _CMD_PREFIX_RE.sub("", (query_text or "").strip(), count=1).strip()
    query_lower = effective_query.lower()
    cwd_norm = _normalize_path(cwd)

    scored: list[tuple[tuple[int, int, int, str], dict[str, Any]]] = []
    for entry in leads:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue

        score = 0
        reasons: list[str] = []
        best_repo_len = 0
        already_matched_lower: set[str] = set()

        # 1. Directory / repository match (+50)
        repos = entry.get("repos") or []
        if cwd_norm and isinstance(repos, list):
            for repo in repos:
                hit, repo_len = _cwd_matches_repo(cwd_norm, str(repo))
                if hit and repo_len > best_repo_len:
                    best_repo_len = repo_len
            if best_repo_len > 0:
                score += 50
                reasons.append("repo")

        # 2. Keyword matches (+20 each, case-insensitive)
        keywords = entry.get("keywords") or []
        if query_lower and isinstance(keywords, list):
            seen_kw_lower: set[str] = set()
            for kw in keywords:
                kw_clean = str(kw).strip()
                kw_low = kw_clean.lower()
                if not kw_clean or kw_low in seen_kw_lower:
                    continue
                if _term_in_query(kw_clean, query_lower):
                    seen_kw_lower.add(kw_low)
                    already_matched_lower.add(kw_low)
                    score += 20
                    reasons.append(f"keyword:{kw_clean}")

        # 3. Instance name match (+25)
        if query_lower and _term_in_query(name, query_lower):
            already_matched_lower.add(name.lower())
            score += 25
            reasons.append(f"name:{name}")

        # 4. Scope fragment matches (+10 each, excluding already matched keywords/name)
        scope = str(entry.get("scope") or "").strip()
        if query_lower and scope:
            for frag in _match_scope_fragments(scope, query_lower, already_matched_lower=already_matched_lower):
                score += 10
                reasons.append(f"scope:{frag}")

        if score <= 0:
            continue

        candidate = dict(entry)
        candidate["score"] = score
        candidate["matched_reasons"] = reasons
        sort_key = (-score, -best_repo_len, -len(reasons), name)
        scored.append((sort_key, candidate))

    scored.sort(key=lambda pair: pair[0])
    return [candidate for _, candidate in scored]


def _one_line(text: str, max_len: int = 60) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def format_compact_directory(
    registry: dict[str, Any],
    *,
    exclude_lead: str = "",
    max_entries: int = 12,
) -> str:
    """Format strictly 1-line-per-lead compact metadata directory (~20-30 tokens/lead)."""
    if max_entries <= 0:
        return ""
    leads = registry.get("leads") if isinstance(registry, dict) else None
    if not isinstance(leads, list) or not leads:
        return ""

    excluded = (exclude_lead or "").strip()
    filtered = [
        entry
        for entry in leads
        if isinstance(entry, dict)
        and str(entry.get("name") or "").strip()
        and str(entry.get("name") or "").strip() != excluded
    ]
    if not filtered:
        return ""

    lines: list[str] = []
    shown = filtered[:max_entries]
    for entry in shown:
        name = _one_line(str(entry.get("name") or ""), max_len=48)
        scope_val = _one_line(str(entry.get("scope") or ""), max_len=60) or "（未声明）"
        parts = [f"负责：{scope_val}"]

        repos = [
            _one_line(str(r), max_len=80)
            for r in (entry.get("repos") or [])
            if str(r).strip()
        ]
        if repos:
            repo_display = ", ".join(repos[:2])
            if len(repos) > 2:
                repo_display += f" 等{len(repos)}个"
            parts.append(f"仓库：{repo_display}")

        keywords = [
            _one_line(str(k), max_len=24)
            for k in (entry.get("keywords") or [])
            if str(k).strip()
        ]
        if keywords:
            kw_display = ", ".join(keywords[:5])
            if len(keywords) > 5:
                kw_display += "…"
            parts.append(f"关键词：{kw_display}")

        pending = int(entry.get("pending_count") or 0)
        in_prog = int(entry.get("in_progress_count") or 0)
        parts.append(f"待拍板 {pending} / 在途 {in_prog}")

        lines.append(f"- `{name}`（{' | '.join(parts)}）")

    overflow = len(filtered) - len(shown)
    if overflow > 0:
        lines.append(f"- … 其余 {overflow} 个大管家已省略（见 `registry.json`）")

    return "\n".join(lines)


def format_meta_directory(
    registry: dict[str, Any],
    *,
    exclude_lead: str = "",
    max_entries: int = 24,
) -> str:
    """Format L1 global directory for Meta-Lead showing scope, repos, harness, pending, in-progress, and alerts."""
    if max_entries <= 0:
        return ""
    leads = registry.get("leads") if isinstance(registry, dict) else None
    if not isinstance(leads, list) or not leads:
        return ""

    excluded = (exclude_lead or "").strip()
    filtered = [
        entry
        for entry in leads
        if isinstance(entry, dict)
        and str(entry.get("name") or "").strip()
        and str(entry.get("name") or "").strip() != excluded
    ]
    if not filtered:
        return ""

    lines: list[str] = []
    shown = filtered[:max_entries]
    for entry in shown:
        name = _one_line(str(entry.get("name") or ""), max_len=48)
        role = str(entry.get("role") or ROLE_LEAD).strip().lower()
        role_tag = " [meta]" if role == ROLE_META else ""
        scope_val = _one_line(str(entry.get("scope") or ""), max_len=60) or "（未声明）"
        parts = [f"负责：{scope_val}"]

        repos = [
            _one_line(str(r), max_len=80)
            for r in (entry.get("repos") or [])
            if str(r).strip()
        ]
        if repos:
            repo_display = ", ".join(repos[:2])
            if len(repos) > 2:
                repo_display += f" 等{len(repos)}个"
            parts.append(f"仓库：{repo_display}")

        harness = _one_line(str(entry.get("harness") or DEFAULT_HARNESS), max_len=24) or DEFAULT_HARNESS
        parts.append(f"harness：{harness}")

        pending = int(entry.get("pending_count") or 0)
        in_prog = int(entry.get("in_progress_count") or 0)
        alerts = int(entry.get("alert_count") or 0)
        parts.append(f"待拍板 {pending} / 在途 {in_prog} / 告警 {alerts}")

        lines.append(f"- `{name}`{role_tag}（{' | '.join(parts)}）")

    overflow = len(filtered) - len(shown)
    if overflow > 0:
        lines.append(f"- … 其余 {overflow} 个大管家已省略（见 `registry.json`）")

    return "\n".join(lines)


def _is_valid_instance_name(name: str) -> bool:
    if not name or ".." in name:
        return False
    return bool(_SAFE_NAME_RE.match(name))


@contextmanager
def _state_lock(home: Path) -> Iterator[None]:
    home.mkdir(parents=True, exist_ok=True)
    lock_file = home / ".lock"
    with lock_file.open("a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            yield


def _atomic_append_private_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = b""
    if path.is_file():
        existing = path.read_bytes()
    prefix = existing + (b"\n" if existing and not existing.endswith(b"\n") else b"")
    new_line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(prefix + new_line)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _silent_append_event_jsonl(path: Path, event: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line_bytes = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        fd = os.open(str(path), flags, 0o600)
        try:
            os.write(fd, line_bytes)
            try:
                os.fsync(fd)
            except OSError:
                pass
        finally:
            os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError:
        pass


def dispatch_to_lead(
    home: Path,
    *,
    target_lead: str,
    message: str,
    sender_lead: str = "meta",
    task_id: str = "",
    depends_on: list[str] | None = None,
) -> dict[str, Any]:
    """Validate target instance, atomically append 0600 dispatch to `inbox.jsonl`, and audit in `events.jsonl`."""
    target_clean = (target_lead or "").strip()
    if not _is_valid_instance_name(target_clean):
        raise ValueError(f"Invalid target dev-lead instance name: {target_lead!r}")

    target_dir = home / target_clean
    if not (target_dir / "state.md").is_file():
        raise FileNotFoundError(f"Target dev-lead instance does not exist: {target_clean}")

    msg_clean = (message or "").strip()
    if not msg_clean:
        raise ValueError("Dispatch message must not be empty")

    sender_clean = (sender_lead or "meta").strip() or "meta"
    task_id_clean = (task_id or "").strip()
    deps_clean = [str(d).strip() for d in (depends_on or []) if str(d).strip()]

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry_id = f"meta-{uuid.uuid4().hex[:12]}"

    inbox_entry: dict[str, Any] = {
        "id": entry_id,
        "source": "meta_dispatch",
        "sender": sender_clean,
        "target": target_clean,
        "message": msg_clean,
        "createdAt": now_iso,
    }
    if task_id_clean:
        inbox_entry["taskId"] = task_id_clean
    if deps_clean:
        inbox_entry["dependsOn"] = deps_clean

    event_entry: dict[str, Any] = {
        "ts": now_iso,
        "type": "meta_dispatched",
        "id": entry_id,
        "lead": target_clean,
        "sender": sender_clean,
        "message": msg_clean,
    }
    if task_id_clean:
        event_entry["taskId"] = task_id_clean
    if deps_clean:
        event_entry["dependsOn"] = deps_clean

    inbox_path = target_dir / "inbox.jsonl"
    events_path = target_dir / "events.jsonl"

    with _state_lock(home):
        _atomic_append_private_jsonl(inbox_path, inbox_entry)
        _silent_append_event_jsonl(events_path, event_entry)

    return {
        "ok": True,
        **inbox_entry,
        "inbox_path": str(inbox_path),
        "events_path": str(events_path),
    }


def _resolve_default_home(explicit_home: str | None = None) -> Path:
    if explicit_home and explicit_home.strip():
        return Path(explicit_home.strip()).expanduser()
    override = os.environ.get("DEV_LEAD_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "dev-lead"


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="registry.py",
        description="Progressive Dev-Lead Registry CLI (list / route / dispatch).",
    )
    parser.add_argument("--home", default=None, help="Override DEV_LEAD_HOME directory.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_list = subparsers.add_parser("list", help="List registered dev-lead instances.")
    p_list.add_argument("--json", action="store_true", help="Output raw registry JSON.")
    p_list.add_argument("--home", default=argparse.SUPPRESS, help="Override DEV_LEAD_HOME directory.")

    p_route = subparsers.add_parser("route", help="Route a query/cwd to best matching dev-lead instances.")
    p_route.add_argument("--query", default="", help="Natural-language task query.")
    p_route.add_argument("--cwd", default="", help="Current working directory.")
    p_route.add_argument("--json", action="store_true", help="Output matched candidates as JSON.")
    p_route.add_argument("--home", default=argparse.SUPPRESS, help="Override DEV_LEAD_HOME directory.")

    p_dispatch = subparsers.add_parser("dispatch", help="Dispatch a task message to a target dev-lead inbox.")
    p_dispatch.add_argument("--to", required=True, dest="target_lead", help="Target dev-lead instance name.")
    p_dispatch.add_argument("--message", required=True, help="Task instruction message.")
    p_dispatch.add_argument("--from", default="meta", dest="sender_lead", help="Sender instance name (default: meta).")
    p_dispatch.add_argument("--task", default="", dest="task_id", help="Optional task ID.")
    p_dispatch.add_argument(
        "--depends-on",
        action="append",
        default=[],
        dest="depends_on",
        help="Optional prerequisite task ID(s), comma-separated or repeated.",
    )
    p_dispatch.add_argument("--json", action="store_true", help="Output dispatch receipt as JSON.")
    p_dispatch.add_argument("--home", default=argparse.SUPPRESS, help="Override DEV_LEAD_HOME directory.")

    args = parser.parse_args(argv)
    home = _resolve_default_home(getattr(args, "home", None))

    if args.command == "list":
        reg_data = load_or_rebuild_registry(home)
        if args.json:
            print(json.dumps(reg_data, ensure_ascii=False, indent=2))
        else:
            rendered = format_meta_directory(reg_data)
            print(rendered if rendered else "(暂无大管家实例)")
        return 0

    if args.command == "route":
        reg_data = load_or_rebuild_registry(home)
        matches = match_leads(reg_data, query_text=args.query, cwd=args.cwd)
        if args.json:
            print(json.dumps(matches, ensure_ascii=False, indent=2))
        elif not matches:
            print("(无匹配候选)")
        else:
            for cand in matches:
                reasons = ", ".join(cand.get("matched_reasons") or [])
                scope = cand.get("scope") or "（未声明）"
                print(f"- `{cand['name']}` (score={cand['score']} | {reasons} | 负责：{scope})")
        return 0

    if args.command == "dispatch":
        deps: list[str] = []
        for raw_dep in args.depends_on or []:
            for part in re.split(r"[,，\s]+", str(raw_dep)):
                if part.strip():
                    deps.append(part.strip())
        try:
            receipt = dispatch_to_lead(
                home,
                target_lead=args.target_lead,
                message=args.message,
                sender_lead=args.sender_lead,
                task_id=args.task_id,
                depends_on=deps or None,
            )
        except (ValueError, FileNotFoundError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(receipt, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())

