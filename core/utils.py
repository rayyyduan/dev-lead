"""Shared stateless utilities, constants, timestamps, and `ext_ref` normalization.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

KERNEL_VERSION = "0.5.0"
SCHEMA_VERSION = 1
DB_FILENAME = "dev-lead.db"
REV_FILENAME = ".rev"
PROJECTION_MARKER = "<!-- dev-lead:projection:readonly -->"

DEFAULT_HARNESS = "antigravity"
VALID_HARNESSES: tuple[str, ...] = ("antigravity", "claude", "codex", "cursor")
ROLE_LEAD = "lead"
ROLE_META = "meta"
VALID_ROLES: tuple[str, ...] = (ROLE_LEAD, ROLE_META)
PENDING_ACK_TTL_MS = 10 * 60 * 1000

SAFE_NAME_RE = re.compile(r"^[^\s/\\.][^\s/\\]{0,47}$")
CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{3,127}$")
_CANON_EXT_REF_RE = re.compile(r"^([a-z0-9.-]+):([a-z0-9._-]+(?:/[a-z0-9._-]+)+)([#!])(\d+)$", re.IGNORECASE)
_REPO_EXT_REF_RE = re.compile(r"^([a-z0-9._-]+(?:/[a-z0-9._-]+)+)([#!])(\d+)$", re.IGNORECASE)
_BARE_ISSUE_RE = re.compile(r"^(?:issue|pr|mr|bug|ticket|单号|工单)?\s*#(\d+)$", re.IGNORECASE)
_TICKET_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,15}-\d+$")

_URL_EXTRACT_RE = re.compile(r"https?://[^\s<>\"'`)\]，。；;]+", re.IGNORECASE)
_CANON_EXTRACT_RE = re.compile(
    r"(?<![A-Za-z0-9._/-])((?:github|gitlab|cnb):[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+[#!]\d+)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_REPO_EXTRACT_RE = re.compile(
    r"(?<![A-Za-z0-9._/:@-])([A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*[#!]\d+)(?![A-Za-z0-9])"
)
_HASH_EXTRACT_RE = re.compile(r"(?:^|[\s(`\"'\[（【·•\-—–])#(\d+)(?=$|[\s)`\"'\]）】,.，。;；:：·•])")

_HARNESS_ALIASES: dict[str, str] = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "claude": "claude",
    "claude-code": "claude",
    "claude_code": "claude",
    "claudecode": "claude",
    "codex": "codex",
    "openai-codex": "codex",
    "cursor": "cursor",
}


def resolve_home(home: str | Path | None = None) -> Path:
    if home is not None and str(home).strip():
        return Path(str(home).strip()).expanduser().resolve()
    env_home = os.environ.get("DEV_LEAD_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".local" / "share" / "dev-lead").resolve()


def db_path_for(home: str | Path) -> Path:
    return resolve_home(home) / DB_FILENAME


def rev_path_for(home: str | Path) -> Path:
    return resolve_home(home) / REV_FILENAME


def is_valid_instance_name(name: str | None) -> bool:
    return isinstance(name, str) and bool(name) and ".." not in name and bool(SAFE_NAME_RE.match(name))


def is_valid_conv_id(conv_id: str | None) -> bool:
    return isinstance(conv_id, str) and bool(conv_id) and ".." not in conv_id and bool(CONV_ID_RE.match(conv_id))


def normalize_harness(raw: str | None, fallback: str = DEFAULT_HARNESS) -> str:
    if isinstance(raw, str):
        mapped = _HARNESS_ALIASES.get(raw.strip().lower())
        if mapped:
            return mapped
    return fallback


def normalize_role(raw: str | None) -> str:
    cleaned = re.sub(r"（[^）]*）|\([^)]*\)", "", str(raw or "")).strip().strip("*_`\"' ").lower()
    if cleaned == ROLE_META or cleaned.startswith("meta ") or cleaned.startswith("meta-") or "总管" in cleaned:
        return ROLE_META
    return ROLE_LEAD


def jloads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def jdumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def now_ms() -> int:
    return int(time.time() * 1000)


def ms_to_iso(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def ms_to_local_minute(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0).strftime("%Y-%m-%d %H:%M")


def parse_timestamp_ms(raw: str | int | float | None, now_ms_val: int | None = None) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(round(raw))
        return val * 1000 if 0 < val < 10_000_000_000 else val
    token = str(raw).strip()
    if not token:
        return None
    if token.isdigit():
        val = int(token)
        return val * 1000 if 0 < val < 10_000_000_000 else val

    if re.match(r"^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$", token, re.I):
        iso_str = token.replace(" ", "T")
        if iso_str.endswith(("Z", "z")):
            iso_str = iso_str[:-1] + "+00:00"
        elif re.search(r"[+-]\d{4}$", iso_str):
            iso_str = iso_str[:-2] + ":" + iso_str[-2:]
        try:
            return int(round(datetime.fromisoformat(iso_str).timestamp() * 1000))
        except ValueError:
            return None

    m_full = re.match(r"^(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?$", token)
    if m_full:
        try:
            dt = datetime(
                int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3)),
                int(m_full.group(4)), int(m_full.group(5)), int(m_full.group(6) or 0),
            )
            return int(round(dt.timestamp() * 1000))
        except ValueError:
            return None

    m_short = re.match(r"^(\d{2})-(\d{2})\s+(\d{2}):(\d{2})$", token)
    if m_short:
        ref_ms = now_ms() if now_ms_val is None else now_ms_val
        year = datetime.fromtimestamp(ref_ms / 1000.0).year
        mo, dy, hr, mn = (int(m_short.group(i)) for i in (1, 2, 3, 4))
        try:
            ms = int(round(datetime(year, mo, dy, hr, mn).timestamp() * 1000))
        except ValueError:
            return None
        if ms - ref_ms > 24 * 60 * 60 * 1000:
            try:
                ms = int(round(datetime(year - 1, mo, dy, hr, mn).timestamp() * 1000))
            except ValueError:
                return None
        return ms
    return None


def compute_snooze_until_ms(
    duration: str | None = None,
    until_ms: int | None = None,
    now_ms_val: int | None = None,
) -> int | None:
    ref_ms = now_ms() if now_ms_val is None else int(now_ms_val)
    if isinstance(until_ms, (int, float)) and not isinstance(until_ms, bool) and until_ms > ref_ms:
        return int(round(until_ms))
    dur = str(duration or "").strip().lower()
    if dur == "15m":
        return ref_ms + 15 * 60 * 1000
    if dur == "1h":
        return ref_ms + 60 * 60 * 1000
    if dur == "tomorrow":
        dt = datetime.fromtimestamp(ref_ms / 1000.0) + timedelta(days=1)
        dt = dt.replace(hour=9, minute=0, second=0, microsecond=0)
        return int(round(dt.timestamp() * 1000))
    return None


def format_decision_message(
    decision_id: str = "",
    title: str = "",
    selected_option: str = "",
    note: str = "",
) -> str:
    opt = str(selected_option or "").strip()
    extra = str(note or "").strip()
    if not opt and not extra:
        return ""
    content = f"{opt}；补充：{extra}" if (opt and extra) else (opt or extra)
    id_str, title_str = str(decision_id or "").strip(), str(title or "").strip()
    if id_str and title_str:
        tag = f"[拍板 {id_str} · {title_str}]"
    elif id_str:
        tag = f"[拍板 {id_str}]"
    elif title_str:
        tag = f"[拍板 {title_str}]"
    else:
        tag = "[拍板]"
    return f"{tag} {content}"


def normalize_ext_ref(raw: str | None) -> str:
    """Normalize GitHub/GitLab/CNB issue/PR URLs, `owner/repo#123`, `#123`, or ticket IDs."""
    text = str(raw or "").strip().strip("`\"'<>")
    if not text:
        return ""
    if re.match(r"^(?:github\.com|gitlab\.com|cnb\.cool)/", text, re.IGNORECASE):
        text = "https://" + text

    if re.match(r"^https?://", text, re.IGNORECASE):
        parsed = urlparse(text)
        host = (parsed.hostname or "").lower()
        path = parsed.path.strip("/")
        if host in ("github.com", "www.github.com"):
            m = re.match(r"^([^/]+/[^/]+)/(?:issues|pull|pulls)/(\d+)(?:/.*)?$", path, re.IGNORECASE)
            if m:
                return f"github:{m.group(1).lower()}#{m.group(2)}"
        if host == "cnb.cool" or host.endswith(".cnb.cool"):
            m = re.match(r"^(.+?)/-/(issues|pulls|pull|merge_requests)/(\d+)(?:/.*)?$", path, re.IGNORECASE)
            if m:
                sep = "#" if m.group(2).lower() == "issues" else "!"
                return f"cnb:{m.group(1).lower()}{sep}{m.group(3)}"
        m_gl = re.match(r"^(.+?)/-/(issues|merge_requests|pulls)/(\d+)(?:/.*)?$", path, re.IGNORECASE)
        if m_gl:
            provider = "gitlab" if (host == "gitlab.com" or "gitlab" in host) else (host or "gitlab")
            sep = "#" if m_gl.group(2).lower() == "issues" else "!"
            return f"{provider}:{m_gl.group(1).lower()}{sep}{m_gl.group(3)}"
        m_gen = re.match(r"^([^/]+/[^/]+)/(issues|pull|pulls|merge_requests)/(\d+)(?:/.*)?$", path, re.IGNORECASE)
        if m_gen and host:
            provider = "gitlab" if "gitlab" in host else ("github" if "github" in host else host)
            sep = "#" if m_gen.group(2).lower() == "issues" or provider == "github" else "!"
            return f"{provider}:{m_gen.group(1).lower()}{sep}{m_gen.group(3)}"
        return f"{parsed.scheme.lower()}://{host}/{path}".rstrip("/")

    m_canon = _CANON_EXT_REF_RE.match(text)
    if m_canon:
        return f"{m_canon.group(1).lower()}:{m_canon.group(2).lower()}{m_canon.group(3)}{m_canon.group(4)}"
    m_repo = _REPO_EXT_REF_RE.match(text)
    if m_repo:
        return f"{m_repo.group(1).lower()}{m_repo.group(2)}{m_repo.group(3)}"
    m_bare = _BARE_ISSUE_RE.match(text)
    if m_bare:
        return f"#{m_bare.group(1)}"
    if _TICKET_KEY_RE.match(text.upper()):
        return text.upper()
    return text


def extract_ext_refs(text: str) -> list[str]:
    """Extract normalized external refs (URLs, canonical refs, owner/repo#N, #N) from free text."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        norm = normalize_ext_ref(val)
        if norm and norm not in seen:
            seen.add(norm)
            found.append(norm)

    for m in _URL_EXTRACT_RE.finditer(text):
        norm = normalize_ext_ref(m.group(0).rstrip(".,;:!?"))
        if re.search(r"[#!]\d+$", norm):
            _add(norm)
    for m in _CANON_EXTRACT_RE.finditer(text):
        _add(m.group(1))
    for m in _REPO_EXTRACT_RE.finditer(text):
        _add(m.group(1))
    for m in _HASH_EXTRACT_RE.finditer(text):
        _add(f"#{m.group(1)}")
    return found


def ext_refs_match(ref_a: str, ref_b: str) -> bool:
    """Compare two normalized ext_refs, allowing `provider:owner/repo#N` <-> `owner/repo#N`."""
    a, b = normalize_ext_ref(ref_a), normalize_ext_ref(ref_b)
    if not a or not b:
        return False
    if a == b:
        return True
    if ":" in a and ":" not in b and not b.startswith("#"):
        return a.split(":", 1)[1] == b
    if ":" in b and ":" not in a and not a.startswith("#"):
        return b.split(":", 1)[1] == a
    return False


def chmod_private(path: Path, mode: int = 0o600) -> None:
    try:
        if path.exists():
            os.chmod(path, mode)
    except OSError:
        pass


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        chmod_private(tmp_path, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        chmod_private(path, mode)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
