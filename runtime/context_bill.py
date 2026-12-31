"""Startup Context Bill analyzer for `dev-lead doctor`.

Measures always-loaded startup context overhead (`SKILL.md`, `preferences.md`,
`local.md`) separately from on-demand `references/*.md` cards using the exact
same deterministic estimator (`core.context_builder.estimate_tokens`) as the
kernel recovery context builder.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Any

from core.context_builder import estimate_tokens
from core.utils import resolve_home

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_MD_BUDGET_TOKENS = 4500
MAX_MEASURE_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap for doctor file reads

_RECOVERY_BLOCK_RE = re.compile(
    r"<!--\s*dev-lead:recovery-rules:start\s*-->(.*?)<!--\s*dev-lead:recovery-rules:end\s*-->",
    re.DOTALL,
)


def _count_lines(text: str) -> int:
    if not text:
        return 0
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.count("\n") + (0 if normalized.endswith("\n") else 1)


def _measure_file(path: Path | None, *, max_bytes: int = MAX_MEASURE_BYTES) -> tuple[dict[str, Any], str]:
    if path is None or not path.is_file():
        return {
            "path": str(path) if path is not None else "",
            "exists": False,
            "lines": 0,
            "bytes": 0,
            "tokens": 0,
            "truncated": False,
        }, ""
    cap = max(1, int(max_bytes))
    try:
        st_size = int(path.stat().st_size)
        truncated = st_size > cap
        if truncated:
            with path.open("rb") as fh:
                raw = fh.read(cap)
        else:
            raw = path.read_bytes()
    except OSError:
        return {
            "path": str(path),
            "exists": False,
            "lines": 0,
            "bytes": 0,
            "tokens": 0,
            "truncated": False,
        }, ""
    text = raw.decode("utf-8", errors="ignore")
    sample_tokens = estimate_tokens(text)
    if truncated and raw:
        tokens = max(sample_tokens, int(round(sample_tokens * (st_size / len(raw)))))
        total_bytes = st_size
    else:
        tokens = sample_tokens
        total_bytes = len(raw)
    return {
        "path": str(path),
        "exists": True,
        "lines": _count_lines(text),
        "bytes": total_bytes,
        "tokens": tokens,
        "truncated": truncated,
    }, text


def _resolve_skill_dir(repo_root: Path | None = None, skill_dir: Path | None = None) -> Path:
    if skill_dir is not None:
        return skill_dir.expanduser().resolve()
    if repo_root is not None:
        return repo_root.expanduser().resolve() / "skills" / "dev-lead"
    override = os.environ.get("DEV_LEAD_SKILL_DIR", "").strip()
    if override:
        cand = Path(override).expanduser().resolve()
        if (cand / "SKILL.md").is_file() or cand.is_dir():
            return cand
    repo_cand = REPO_ROOT / "skills" / "dev-lead"
    if (repo_cand / "SKILL.md").is_file():
        return repo_cand
    return (Path.home() / ".agents" / "skills" / "dev-lead").resolve()


def _extract_hook_fallback_rules_ast(hook_path: Path) -> list[str]:
    if not hook_path.is_file():
        return []
    try:
        tree = ast.parse(hook_path.read_text(encoding="utf-8", errors="ignore"), filename=str(hook_path))
    except (OSError, SyntaxError):
        return []
    value_node: ast.AST | None = None
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "FALLBACK_RECOVERY_RULES":
            value_node = node.value
            break
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "FALLBACK_RECOVERY_RULES" for t in node.targets):
                value_node = node.value
                break
    if value_node is None:
        return []
    try:
        val = ast.literal_eval(value_node)
    except (ValueError, SyntaxError):
        return []
    if isinstance(val, list) and all(isinstance(x, str) for x in val):
        return [x.strip() for x in val if x.strip()]
    return []


def _measure_recovery_rules(skill_text: str, repo_root: Path) -> dict[str, Any]:
    rules: list[str] = []
    source = "none"
    if skill_text:
        match = _RECOVERY_BLOCK_RE.search(skill_text)
        if match:
            rules = [ln.strip() for ln in match.group(1).splitlines() if ln.strip()]
            if rules:
                source = "skill_md_ssot"
    if not rules:
        fallback = _extract_hook_fallback_rules_ast(repo_root / "hooks" / "dev-lead-hook.py")
        if fallback:
            rules = fallback
            source = "hook_fallback"
    joined = "\n".join(rules)
    return {
        "source": source,
        "ruleCount": len(rules),
        "bytes": len(joined.encode("utf-8")),
        "tokens": estimate_tokens(joined),
    }


def _measure_references(refs_dir: Path, *, max_bytes: int = MAX_MEASURE_BYTES) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    total_lines = 0
    total_bytes = 0
    total_tokens = 0
    if refs_dir.is_dir():
        try:
            refs_root = refs_dir.resolve()
        except OSError:
            refs_root = None
        if refs_root is not None:
            for path in sorted(refs_dir.glob("*.md"), key=lambda p: p.name):
                try:
                    resolved = path.resolve(strict=True)
                    if not resolved.is_relative_to(refs_root) or not resolved.is_file():
                        continue
                except (OSError, ValueError):
                    continue
                stat, _ = _measure_file(resolved, max_bytes=max_bytes)
                files.append({
                    "name": path.name,
                    "lines": stat["lines"],
                    "bytes": stat["bytes"],
                    "tokens": stat["tokens"],
                    "truncated": stat["truncated"],
                })
                total_lines += stat["lines"]
                total_bytes += stat["bytes"]
                total_tokens += stat["tokens"]
    return {
        "dir": str(refs_dir),
        "onDemand": True,
        "countedInStartup": False,
        "count": len(files),
        "totalLines": total_lines,
        "totalBytes": total_bytes,
        "totalTokens": total_tokens,
        "files": files,
    }


def build_context_bill(
    home: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
    skill_dir: str | Path | None = None,
    skill_budget_tokens: int = SKILL_MD_BUDGET_TOKENS,
) -> dict[str, Any]:
    """Compute startup context token bill and on-demand reference breakdown."""
    resolved_home = resolve_home(home)
    eff_repo = Path(repo_root).expanduser().resolve() if repo_root is not None else REPO_ROOT
    eff_skill_dir = _resolve_skill_dir(
        repo_root=eff_repo if repo_root is not None else None,
        skill_dir=Path(skill_dir) if skill_dir is not None else None,
    )

    skill_stat, skill_text = _measure_file(eff_skill_dir / "SKILL.md")
    budget = max(1, int(skill_budget_tokens))
    if not skill_stat["exists"]:
        skill_status = "missing"
        skill_hint = f"未找到 {eff_skill_dir / 'SKILL.md'}，请检查技能安装路径"
    elif skill_stat["tokens"] > budget:
        skill_status = "warn"
        skill_hint = (
            f"SKILL.md 约 {skill_stat['tokens']} tok，超出参考预算 {budget} tok，"
            "建议将低频细则下沉到 references/ 按需卡片"
        )
    else:
        skill_status = "ok"
        skill_hint = ""
    skill_entry = {
        **skill_stat,
        "budgetTokens": budget,
        "status": skill_status,
        "hint": skill_hint,
    }

    recovery_entry = _measure_recovery_rules(skill_text, eff_repo)
    prefs_entry, _ = _measure_file(resolved_home / "preferences.md")
    local_entry, _ = _measure_file(resolved_home / "local.md")
    refs_entry = _measure_references(eff_skill_dir / "references")

    prefs_and_local_tokens = prefs_entry["tokens"] + local_entry["tokens"]
    total_startup_tokens = skill_entry["tokens"] + prefs_and_local_tokens
    overall_status = "warn" if skill_status in ("warn", "missing") else "ok"

    summary = (
        f"启动账单 ~{total_startup_tokens} tok "
        f"(SKILL ~{skill_entry['tokens']} tok + 偏好/本机 ~{prefs_and_local_tokens} tok；"
        f"按需卡片 {refs_entry['count']} 份 ~{refs_entry['totalTokens']} tok 不计入启动)"
    )
    if skill_status == "warn":
        summary += f" [WARN: SKILL 超 {budget} tok 预算]"
    elif skill_status == "missing":
        summary += " [WARN: 缺少 SKILL.md]"

    return {
        "status": overall_status,
        "estimator": "core.context_builder.estimate_tokens",
        "skillMd": skill_entry,
        "recoveryRules": recovery_entry,
        "globalPreferences": prefs_entry,
        "localRules": local_entry,
        "references": refs_entry,
        "totalStartupTokens": total_startup_tokens,
        "onDemandTokens": refs_entry["totalTokens"],
        "summary": summary,
    }


__all__ = ["MAX_MEASURE_BYTES", "SKILL_MD_BUDGET_TOKENS", "build_context_bill"]
