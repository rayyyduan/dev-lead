"""Four-layer orthogonal rule loader with pure-filesystem git worktree resolution.

Layers (increasing specificity, later layers override earlier ones):
  L1 Global:   `<home>/preferences.md` (cloud-synced)
  L2 Local:    `<home>/local.md` (machine-local, never synced)
  L3 Repo:     `<worktree_root>/.dev-lead.md` + `<worktree_root|main_repo_root>/.dev-lead.local.md`
  L4 Instance: SQLite `instances.rules_md` (cloud-synced with instance)

Zero external dependencies and zero `git` subprocess calls — Python 3.12 stdlib only.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from .utils import resolve_home

DEFAULT_MAX_LOCAL_CHARS = 4000
DEFAULT_MAX_REPO_SHARED_CHARS = 6000
DEFAULT_MAX_REPO_LOCAL_CHARS = 4000
DEFAULT_MAX_INSTANCE_RULES_CHARS = 4000

REPO_SHARED_FILENAME = ".dev-lead.md"
REPO_LOCAL_FILENAME = ".dev-lead.local.md"
LOCAL_RULES_FILENAME = "local.md"
PREFS_FILENAME = "preferences.md"


def _resolve_budget(default_chars: int, override: int | None = None) -> int:
    if override is not None and override > 0:
        return int(override)
    env_raw = os.environ.get("DEV_LEAD_MAX_LAYER_CHARS", "").strip()
    if env_raw.isdigit() and int(env_raw) > 0:
        return int(env_raw)
    return int(default_chars)


def _sha256_short(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16] if data else ""


def _truncate_lines(text: str, max_chars: int, source_label: str) -> tuple[str, bool]:
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    lines = text.splitlines()
    kept: list[str] = []
    total = 0
    for line in lines:
        add_len = len(line) + (1 if kept else 0)
        if kept and total + add_len > max_chars:
            break
        if not kept and len(line) > max_chars:
            kept.append(line[:max_chars])
            break
        kept.append(line)
        total += add_len
    notice = f"…（内容过长已截断，完整版见 {source_label}）"
    joined = "\n".join(kept).rstrip()
    return f"{joined}\n{notice}", True


def read_bounded_text(path: str | Path, max_chars: int) -> dict[str, Any]:
    """Read UTF-8 text from `path`, truncating safely on line boundaries when exceeding `max_chars`."""
    target = Path(path)
    if not target.is_file():
        return {"exists": False, "path": str(target), "text": "", "sha256": "", "truncated": False}
    try:
        raw_bytes = target.read_bytes()
    except OSError:
        return {"exists": False, "path": str(target), "text": "", "sha256": "", "truncated": False}
    raw_text = raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()
    if not raw_text:
        return {"exists": True, "path": str(target), "text": "", "sha256": "", "truncated": False}
    bounded, truncated = _truncate_lines(raw_text, max_chars, str(target))
    return {
        "exists": True,
        "path": str(target),
        "text": bounded,
        "sha256": _sha256_short(raw_bytes),
        "truncated": truncated,
    }


def _parse_gitdir_file(dot_git_file: Path) -> Path | None:
    try:
        content = dot_git_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("gitdir:"):
            raw_target = stripped.split(":", 1)[1].strip()
            if not raw_target:
                return None
            cand = Path(raw_target)
            resolved = cand if cand.is_absolute() else (dot_git_file.parent / cand)
            try:
                return resolved.resolve()
            except OSError:
                return resolved
    return None


def _resolve_main_root_from_gitdir(worktree_root: Path, gitdir: Path) -> Path:
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            raw_common = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            raw_common = ""
        if raw_common:
            common_cand = Path(raw_common)
            common_path = common_cand if common_cand.is_absolute() else (gitdir / common_cand)
            try:
                common_dir = common_path.resolve()
            except OSError:
                common_dir = common_path
            if common_dir.name == ".git" and common_dir.parent.is_dir():
                return common_dir.parent
            if common_dir.is_dir():
                return common_dir
    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
        return gitdir.parent.parent.parent
    return worktree_root


def resolve_git_roots(cwd: str | Path | None) -> tuple[Path | None, Path | None]:
    """Resolve `(worktree_root, main_repo_root)` purely from `.git` / `commondir` without spawning `git`."""
    raw = str(cwd or "").strip()
    if not raw:
        return None, None
    try:
        start = Path(raw).expanduser().resolve()
    except OSError:
        return None, None
    if not start.exists():
        return None, None
    cur = start.parent if start.is_file() else start
    for directory in (cur, *cur.parents):
        dot_git = directory / ".git"
        if dot_git.is_dir():
            return directory, directory
        if dot_git.is_file():
            gitdir = _parse_gitdir_file(dot_git)
            if gitdir is None:
                return directory, directory
            main_root = _resolve_main_root_from_gitdir(directory, gitdir)
            return directory, main_root
    return None, None


def _find_nearest_non_git_rule(start_dir: Path, filename: str) -> Path | None:
    try:
        home_boundary = Path.home().resolve()
    except OSError:
        home_boundary = None
    for directory in (start_dir, *start_dir.parents):
        cand = directory / filename
        if cand.is_file():
            return cand
        if home_boundary is not None and directory == home_boundary:
            break
    return None


def load_local_rules(home: str | Path, *, max_chars: int | None = None) -> dict[str, Any]:
    """Load machine-local `<home>/local.md` (never synced to cloud)."""
    path = resolve_home(home) / LOCAL_RULES_FILENAME
    return read_bounded_text(path, _resolve_budget(DEFAULT_MAX_LOCAL_CHARS, max_chars))


def load_repo_rules(
    cwd: str | Path | None,
    *,
    max_shared_chars: int | None = None,
    max_local_chars: int | None = None,
) -> dict[str, Any]:
    """Load `.dev-lead.md` and `.dev-lead.local.md` (with worktree -> main repo fallback)."""
    raw = str(cwd or "").strip()
    empty_doc = {"exists": False, "path": "", "text": "", "sha256": "", "truncated": False}
    if not raw:
        return {
            "cwd": "", "worktree_root": "", "main_repo_root": "",
            "shared": dict(empty_doc), "local": dict(empty_doc),
            "inherited_local_from_main": False, "hash": "",
        }

    wt_root, main_root = resolve_git_roots(raw)
    shared_path: Path | None = None
    local_path: Path | None = None
    inherited_local = False

    if wt_root is not None:
        cand_shared = wt_root / REPO_SHARED_FILENAME
        if cand_shared.is_file():
            shared_path = cand_shared
        cand_local = wt_root / REPO_LOCAL_FILENAME
        if cand_local.is_file():
            local_path = cand_local
        elif main_root is not None and main_root != wt_root:
            main_local = main_root / REPO_LOCAL_FILENAME
            if main_local.is_file():
                local_path = main_local
                inherited_local = True
    else:
        try:
            start = Path(raw).expanduser().resolve()
        except OSError:
            start = None
        if start is not None and start.exists():
            start_dir = start.parent if start.is_file() else start
            shared_path = _find_nearest_non_git_rule(start_dir, REPO_SHARED_FILENAME)
            local_path = _find_nearest_non_git_rule(start_dir, REPO_LOCAL_FILENAME)

    shared_doc = (
        read_bounded_text(shared_path, _resolve_budget(DEFAULT_MAX_REPO_SHARED_CHARS, max_shared_chars))
        if shared_path is not None else dict(empty_doc)
    )
    local_doc = (
        read_bounded_text(local_path, _resolve_budget(DEFAULT_MAX_REPO_LOCAL_CHARS, max_local_chars))
        if local_path is not None else dict(empty_doc)
    )

    combined_hash = ""
    if shared_doc["text"] or local_doc["text"]:
        sig = f"shared:{shared_doc['path']}:{shared_doc['sha256']}|local:{local_doc['path']}:{local_doc['sha256']}"
        combined_hash = _sha256_short(sig.encode("utf-8"))

    return {
        "cwd": raw,
        "worktree_root": str(wt_root) if wt_root is not None else "",
        "main_repo_root": str(main_root) if main_root is not None else "",
        "shared": shared_doc,
        "local": local_doc,
        "inherited_local_from_main": inherited_local,
        "hash": combined_hash,
    }


def collect_rule_layers(
    home: str | Path,
    *,
    cwd: str | Path = "",
    instance: dict[str, Any] | None = None,
    prefs_path: Path | None = None,
    prefs_text: str | None = None,
    prefs_hash: str | None = None,
    max_local_chars: int | None = None,
    max_shared_chars: int | None = None,
    max_repo_local_chars: int | None = None,
    max_instance_chars: int | None = None,
) -> dict[str, Any]:
    """Collect all 4 orthogonal rule layers in priority order (L1 -> L2 -> L3 -> L4)."""
    home_path = resolve_home(home)
    if prefs_text is not None:
        p_path = prefs_path or (home_path / PREFS_FILENAME)
        p_clean = str(prefs_text).strip()
        p_sha = (
            str(prefs_hash)
            if prefs_hash is not None
            else (_sha256_short(p_clean.encode("utf-8")) if p_clean else "")
        )
        prefs_doc = {
            "exists": p_path.is_file() or bool(p_clean),
            "path": str(p_path),
            "text": p_clean,
            "sha256": p_sha,
            "truncated": False,
        }
    else:
        prefs_doc = read_bounded_text(home_path / PREFS_FILENAME, 0)

    local_doc = load_local_rules(home_path, max_chars=max_local_chars)

    effective_cwd = str(cwd or "").strip()
    if not effective_cwd and isinstance(instance, dict):
        effective_cwd = str(instance.get("workspace") or instance.get("owner_cwd") or "").strip()
    repo_doc = load_repo_rules(
        effective_cwd,
        max_shared_chars=max_shared_chars,
        max_local_chars=max_repo_local_chars,
    )

    inst_name = str(instance.get("name") or "").strip() if isinstance(instance, dict) else ""
    raw_inst_rules = str(instance.get("rules_md") or "").replace("\r\n", "\n").strip() if isinstance(instance, dict) else ""
    if raw_inst_rules:
        inst_budget = _resolve_budget(DEFAULT_MAX_INSTANCE_RULES_CHARS, max_instance_chars)
        label = str(home_path / inst_name / "state.md") if inst_name else "instance.rules_md"
        bounded_inst, inst_trunc = _truncate_lines(raw_inst_rules, inst_budget, label)
        inst_doc = {
            "exists": True,
            "name": inst_name,
            "text": bounded_inst,
            "sha256": _sha256_short(raw_inst_rules.encode("utf-8")),
            "truncated": inst_trunc,
        }
    else:
        inst_doc = {"exists": False, "name": inst_name, "text": "", "sha256": "", "truncated": False}

    return {
        "preferences": prefs_doc,
        "local": local_doc,
        "repo": repo_doc,
        "instance": inst_doc,
    }


__all__ = [
    "DEFAULT_MAX_INSTANCE_RULES_CHARS",
    "DEFAULT_MAX_LOCAL_CHARS",
    "DEFAULT_MAX_REPO_LOCAL_CHARS",
    "DEFAULT_MAX_REPO_SHARED_CHARS",
    "LOCAL_RULES_FILENAME",
    "PREFS_FILENAME",
    "REPO_LOCAL_FILENAME",
    "REPO_SHARED_FILENAME",
    "collect_rule_layers",
    "load_local_rules",
    "load_repo_rules",
    "read_bounded_text",
    "resolve_git_roots",
]
