"""Commit message and branch name validators for scripts/check-standards.py."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

ALLOWED_COMMIT_TYPES: tuple[str, ...] = (
    "feat",
    "fix",
    "refactor",
    "perf",
    "style",
    "ui",
    "polish",
    "docs",
    "test",
    "chore",
    "ci",
    "build",
    "revert",
)

RECOMMENDED_SCOPES: tuple[str, ...] = (
    "core",
    "hook",
    "harness",
    "panel",
    "ui",
    "updater",
    "watchdog",
    "skill",
    "install",
    "docs",
    "ci",
    "standards",
)

RECOMMENDED_SUBJECT_MAX_LEN = 72
HARD_SUBJECT_MAX_LEN = 100

SCISSOR_LINE_RE = re.compile(r"^# -+ >8 -+\s*$")
MERGE_COMMIT_RE = re.compile(r"^Merge\s+\S")
REVERT_COMMIT_RE = re.compile(r'^Revert\s+"[^"\n]+"(?:\s.*)?$')
COMMIT_HEADER_RE = re.compile(
    r"^(?P<type>[A-Za-z0-9_-]+)(?:\((?P<scope>[^)\n]*)\))?(?P<breaking>!)?(?P<sep>:\s*)(?P<desc>.*)$"
)
SCOPE_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]*(?:,[a-z0-9][a-z0-9._/-]*)*$")

PLACEHOLDER_SUBJECTS: frozenset[str] = frozenset(
    {
        "wip",
        "tmp",
        "temp",
        "test",
        "testing",
        "update",
        "updates",
        "updated",
        "fix",
        "fixes",
        "fixed",
        "fix bug",
        "bug fix",
        "bugfix",
        "misc",
        "stuff",
        "changes",
        "change",
        "todo",
        "tbd",
        "asdf",
        "xxx",
        "commit",
        "save",
        "修改",
        "更新",
        "测试",
        "临时",
        "提交",
        "修复",
        "修复bug",
        "修bug",
    }
)
PLACEHOLDER_NUMBERED_RE = re.compile(
    r"^(?:wip|tmp|temp|test|testing|update|fix|misc|todo|tbd)\s*#?\d+$",
    re.IGNORECASE,
)

ALLOWED_STATIC_BRANCHES: frozenset[str] = frozenset({"main", "master", "dev", "gh-pages", "HEAD"})
BRANCH_NAME_RE = re.compile(
    r"^(feat|fix|refactor|perf|style|ui|polish|docs|test|chore|ci|build|release)/[a-z0-9][a-z0-9._-]{1,62}$"
)


@dataclass
class CheckResult:
    name: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    detail: str = ""

    @property
    def ok(self) -> bool:
        return not self.errors


def extract_commit_subject(raw_message: str, *, strip_comments: bool = True) -> str:
    """Extract the first effective subject line from a commit message."""
    for line in raw_message.splitlines():
        if strip_comments and SCISSOR_LINE_RE.match(line):
            break
        if strip_comments and line.startswith("#"):
            continue
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def validate_commit_message(
    raw_message: str, *, strip_comments: bool = True
) -> CheckResult:
    """Validate a commit message against dev-lead Conventional Commit rules."""
    result = CheckResult(name="commit-msg")
    subject = extract_commit_subject(raw_message, strip_comments=strip_comments)

    if not subject:
        result.errors.append("commit subject must not be empty")
        return result

    if MERGE_COMMIT_RE.match(subject):
        result.detail = f"auto-allowed merge commit: {subject}"
        return result

    if REVERT_COMMIT_RE.match(subject):
        result.detail = f"auto-allowed revert commit: {subject}"
        return result

    if len(subject) > HARD_SUBJECT_MAX_LEN:
        result.errors.append(
            f"commit subject exceeds {HARD_SUBJECT_MAX_LEN} chars "
            f"({len(subject)} chars; recommended <= {RECOMMENDED_SUBJECT_MAX_LEN}): {subject!r}"
        )
    elif len(subject) > RECOMMENDED_SUBJECT_MAX_LEN:
        result.warnings.append(
            f"commit subject is {len(subject)} chars "
            f"(recommended <= {RECOMMENDED_SUBJECT_MAX_LEN}): {subject!r}"
        )

    match = COMMIT_HEADER_RE.match(subject)
    if not match:
        result.errors.append(
            "commit subject must follow Conventional Commits format "
            "'<type>(<scope>): <subject>' or '<type>: <subject>' "
            f"(allowed types: {', '.join(ALLOWED_COMMIT_TYPES)})"
        )
        return result

    commit_type = match.group("type")
    scope = match.group("scope")
    sep = match.group("sep")
    desc = match.group("desc")

    if commit_type not in ALLOWED_COMMIT_TYPES:
        result.errors.append(
            f"invalid commit type {commit_type!r}; "
            f"allowed types: {', '.join(ALLOWED_COMMIT_TYPES)}"
        )

    if scope is not None and not SCOPE_RE.match(scope):
        result.errors.append(
            f"invalid commit scope {scope!r}; use lowercase kebab-case or "
            "comma-separated scopes without spaces (e.g. panel,install)"
        )

    if sep != ": ":
        result.errors.append(
            "expected exactly one space after ':' (e.g. 'feat(panel): concise summary')"
        )

    desc_stripped = desc.strip()
    if not desc_stripped:
        result.errors.append("commit description after ':' must not be empty")
    else:
        if desc_stripped.endswith(".") or desc_stripped.endswith("。"):
            result.errors.append(
                "commit subject must not end with a trailing period ('.' or '。')"
            )
        desc_norm = re.sub(r"\s+", " ", desc_stripped.lower()).strip(
            " .!?:;-_。！？；："
        )
        if (
            len(desc_norm) < 2
            or desc_norm in PLACEHOLDER_SUBJECTS
            or PLACEHOLDER_NUMBERED_RE.match(desc_norm)
        ):
            result.errors.append(
                f"commit description {desc_stripped!r} is too vague/placeholder; "
                "describe the concrete change"
            )

    if result.ok:
        result.detail = subject
    return result


def validate_commit_file(path: Path) -> CheckResult:
    result = CheckResult(name=f"commit-msg ({path})")
    if not path.is_file():
        result.errors.append(f"commit message file not found: {path}")
        return result
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        result.errors.append(f"failed to read commit message file {path}: {exc}")
        return result
    inner = validate_commit_message(raw, strip_comments=True)
    inner.name = result.name
    return inner


def validate_commit_range(rev_range: str, repo_root: Path) -> CheckResult:
    result = CheckResult(name=f"commit-range ({rev_range})")
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "log", "--format=%H%x1f%s", rev_range],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout).strip()
        result.errors.append(f"git log failed for range {rev_range!r}: {stderr}")
        return result

    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        result.detail = "0 commits in range"
        return result

    checked = 0
    for line in lines:
        if "\x1f" not in line:
            continue
        sha, subject = line.split("\x1f", 1)
        checked += 1
        short_sha = sha[:8]
        item = validate_commit_message(subject, strip_comments=False)
        for warning in item.warnings:
            result.warnings.append(f"{short_sha}: {warning}")
        for error in item.errors:
            result.errors.append(f"{short_sha} ({subject!r}): {error}")

    if result.ok:
        result.detail = f"{checked} commit(s) valid"
    return result


def validate_branch_name(branch_name: str) -> CheckResult:
    result = CheckResult(name=f"branch ({branch_name})")
    name = (branch_name or "").strip()
    if not name:
        result.errors.append("branch name must not be empty")
        return result

    if name in ALLOWED_STATIC_BRANCHES:
        result.detail = f"allowed static branch/ref: {name}"
        return result

    if ".." in name:
        result.errors.append(f"invalid branch name {name!r}: must not contain '..'")
        return result

    if not BRANCH_NAME_RE.match(name):
        result.errors.append(
            f"invalid branch name {name!r}; expected 'main', 'master', 'dev', 'gh-pages', 'HEAD', or "
            "'<type>/<short-kebab-topic>' matching "
            f"{BRANCH_NAME_RE.pattern}"
        )
        return result

    result.detail = f"valid branch name: {name}"
    return result


def detect_current_branch(repo_root: Path) -> tuple[str | None, str | None]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return None, f"failed to detect current git branch: {err}"
    return proc.stdout.strip(), None
