#!/usr/bin/env python3
"""Zero-dependency repository standards verifier for dev-lead.

Checks:
  - Conventional Commit messages (--commit-msg / --commit-text / --commit-range)
  - Branch naming conventions (--branch; allows main, master, dev, HEAD, <type>/<topic>)
  - Version consistency across plugin.json, package.json, and server.mjs (--versions)
  - Release tag SemVer & 3-way version consistency (--tag vX.Y.Z)
  - SSOT sync between skills/dev-lead/SKILL.md and hooks/dev-lead-hook.py (--ssot)
  - Staged file hygiene for pre-commit (--staged / --staged-files)
  - Source file line-count ratchet (--file-size; <= 500 lines new, shrink-only legacy baselines)
  - All repository checks together (--all: --versions + --ssot + --file-size + current branch)
"""

from __future__ import annotations

import argparse
import ast
import difflib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

ALLOWED_COMMIT_TYPES: tuple[str, ...] = (
    "feat",
    "fix",
    "refactor",
    "perf",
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
    "hook",
    "harness",
    "registry",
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
MAX_STAGED_FILE_BYTES = 1024 * 1024  # 1 MiB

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

ALLOWED_STATIC_BRANCHES: frozenset[str] = frozenset({"main", "master", "dev", "HEAD"})
BRANCH_NAME_RE = re.compile(
    r"^(feat|fix|refactor|perf|ui|polish|docs|test|chore|ci|build|release)/[a-z0-9][a-z0-9._-]{1,62}$"
)

SEMVER_RE = re.compile(
    r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
TAG_SEMVER_RE = re.compile(
    r"^v(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)$"
)
SERVICE_VERSION_RE = re.compile(
    r"""^\s*(?:export\s+)?const\s+SERVICE_VERSION\s*=\s*(['"])([^'"]+)\1\s*;?\s*$""",
    re.MULTILINE,
)
RECOVERY_RULES_BLOCK_RE = re.compile(
    r"<!--\s*dev-lead:recovery-rules:start\s*-->(.*?)<!--\s*dev-lead:recovery-rules:end\s*-->",
    re.DOTALL,
)

FORBIDDEN_STAGED_BASENAMES: frozenset[str] = frozenset(
    {
        ".owner",
        ".owner.json",
        ".env",
        ".panel-url",
        ".snooze.json",
        ".pending-ack.json",
        ".install-meta.json",
        ".update-check.json",
        ".ds_store",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
    }
)
ALLOWED_ENV_TEMPLATES: frozenset[str] = frozenset(
    {
        ".env.example",
        ".env.sample",
        ".env.template",
    }
)
FORBIDDEN_STAGED_SUFFIXES: tuple[str, ...] = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
)

DEFAULT_MAX_SOURCE_LINES = 500

FILE_SIZE_SCAN_GLOBS: tuple[str, ...] = (
    "core/**/*.py",
    "hooks/**/*.py",
    "scripts/**/*.py",
    "plugins/dev-lead-panel/sidecars/panel/**/*.mjs",
    "plugins/dev-lead-panel/sidecars/panel/**/*.js",
    "plugins/dev-lead-panel/sidecars/panel/**/*.css",
)

FILE_SIZE_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "tests/",
    "site/dist/",
    ".git/",
    "node_modules/",
)

FILE_SIZE_EXCLUDED_PARTS: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".git",
        "node_modules",
    }
)

# Ratchet baselines for historical files that already exceeded 500 lines.
# Values must only decrease during refactoring; never raise a baseline.
LEGACY_LINE_LIMITS: dict[str, int] = {
    "hooks/dev-lead-hook.py": 1807,
    "hooks/harness_adapters.py": 792,
    "hooks/registry.py": 1284,
    "plugins/dev-lead-panel/sidecars/panel/app.js": 1157,
    "plugins/dev-lead-panel/sidecars/panel/client/renderer.js": 1466,
    "plugins/dev-lead-panel/sidecars/panel/lib/domain/parser.mjs": 1000,
    "plugins/dev-lead-panel/sidecars/panel/lib/domain/watchdog.mjs": 504,
    "plugins/dev-lead-panel/sidecars/panel/lib/http/router.mjs": 716,
    "plugins/dev-lead-panel/sidecars/panel/lib/infra/updater.mjs": 1400,
    "plugins/dev-lead-panel/sidecars/panel/styles.css": 2835,
    "scripts/build-site.py": 1428,
    "scripts/check-standards.py": 1035,
}


@dataclass
class CheckResult:
    name: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    detail: str = ""

    @property
    def ok(self) -> bool:
        return not self.errors


def default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def extract_commit_subject(raw_message: str, *, strip_comments: bool = True) -> str:
    """Extract the first effective subject line from a commit message."""
    lines = raw_message.splitlines()
    for line in lines:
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
            f"invalid branch name {name!r}; expected 'main', 'master', 'dev', 'HEAD', or "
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
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return None, f"failed to detect current git branch: {err}"
    return proc.stdout.strip(), None


def _extract_repo_versions(repo_root: Path) -> tuple[dict[str, str], list[str]]:
    plugin_json = repo_root / "plugins" / "dev-lead-panel" / "plugin.json"
    package_json = (
        repo_root / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "package.json"
    )
    server_mjs = (
        repo_root / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "server.mjs"
    )

    extracted: dict[str, str] = {}
    errors: list[str] = []

    for label, path in (
        ("plugins/dev-lead-panel/plugin.json", plugin_json),
        ("plugins/dev-lead-panel/sidecars/panel/package.json", package_json),
    ):
        if not path.is_file():
            errors.append(f"missing version file: {label}")
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"failed to parse JSON in {label}: {exc}")
            continue
        version = data.get("version")
        if not isinstance(version, str) or not version.strip():
            errors.append(f"missing or empty 'version' string in {label}")
            continue
        extracted[label] = version.strip()

    server_label = "plugins/dev-lead-panel/sidecars/panel/server.mjs"
    if not server_mjs.is_file():
        errors.append(f"missing version file: {server_label}")
    else:
        try:
            server_text = server_mjs.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"failed to read {server_label}: {exc}")
        else:
            match = SERVICE_VERSION_RE.search(server_text)
            if not match:
                errors.append(
                    f"could not find SERVICE_VERSION constant in {server_label}"
                )
            else:
                extracted[server_label] = match.group(2).strip()

    for label, version in extracted.items():
        if not SEMVER_RE.match(version):
            errors.append(
                f"invalid semver version {version!r} in {label} (expected X.Y.Z)"
            )

    if len(extracted) == 3:
        unique_versions = set(extracted.values())
        if len(unique_versions) != 1:
            summary = ", ".join(f"{k}={v}" for k, v in extracted.items())
            errors.append(f"version mismatch across manifests: {summary}")

    return extracted, errors


def check_versions(repo_root: Path) -> CheckResult:
    result = CheckResult(name="versions")
    extracted, errors = _extract_repo_versions(repo_root)
    result.errors.extend(errors)
    if result.ok and len(extracted) == 3:
        version = next(iter(extracted.values()))
        result.detail = (
            f"{version} synced across plugin.json, package.json, and server.mjs"
        )
    return result


def check_tag(tag_name: str, repo_root: Path) -> CheckResult:
    result = CheckResult(name=f"tag ({tag_name})")
    raw_tag = (tag_name or "").strip()
    match = TAG_SEMVER_RE.match(raw_tag)
    if not match:
        result.errors.append(
            f"invalid release tag {raw_tag!r}; expected SemVer tag 'vX.Y.Z' (e.g. v0.4.0)"
        )
        return result

    expected_version = match.group(1)
    extracted, version_errors = _extract_repo_versions(repo_root)
    result.errors.extend(version_errors)
    if version_errors:
        return result

    repo_version = next(iter(extracted.values()))
    if repo_version != expected_version:
        summary = ", ".join(f"{k}={v}" for k, v in extracted.items())
        result.errors.append(
            f"release tag {raw_tag!r} expects version {expected_version!r}, "
            f"but manifests declare {repo_version!r} ({summary})"
        )
        return result

    result.detail = (
        f"{raw_tag} matches plugin.json, package.json, and server.mjs ({repo_version})"
    )
    return result


def _is_forbidden_staged_path(rel_path: str) -> str | None:
    posix = PurePosixPath(rel_path.replace("\\", "/"))
    name_lower = posix.name.lower()

    if name_lower in FORBIDDEN_STAGED_BASENAMES:
        return f"forbidden runtime/sensitive file {rel_path!r}"

    if name_lower.startswith(".env.") and name_lower not in ALLOWED_ENV_TEMPLATES:
        return f"forbidden environment secret file {rel_path!r}"

    for suffix in FORBIDDEN_STAGED_SUFFIXES:
        if name_lower.endswith(suffix):
            return f"forbidden key/certificate file {rel_path!r} ({suffix})"

    return None


def _is_shell_script_path(rel_path: str) -> bool:
    posix = PurePosixPath(rel_path.replace("\\", "/"))
    if posix.suffix == ".sh":
        return True
    parts = posix.parts
    if parts and parts[0] == ".githooks" and posix.suffix in ("", ".sh"):
        return True
    return False


def _list_git_staged_entries(repo_root: Path) -> tuple[list[tuple[str, str]], str | None]:
    """Return list of (rel_path, new_mode) for staged A/C/M/R files in git index."""
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "diff",
            "--cached",
            "--raw",
            "--diff-filter=ACMR",
            "-z",
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        return [], f"git diff --cached failed: {err}"

    raw = proc.stdout
    if not raw:
        return [], None

    tokens = raw.split(b"\x00")
    entries: list[tuple[str, str]] = []
    idx = 0
    while idx < len(tokens):
        header_bytes = tokens[idx]
        idx += 1
        if not header_bytes:
            continue
        header = header_bytes.decode("utf-8", errors="surrogateescape")
        # Format: :<old_mode> <new_mode> <old_sha> <new_sha> <status>
        parts = header.lstrip(":").split()
        if len(parts) < 5:
            continue
        new_mode = parts[1]
        status = parts[4]
        if status.startswith(("R", "C")):
            # Two path tokens follow: old path, then new path
            if idx + 1 >= len(tokens):
                break
            new_path = tokens[idx + 1].decode("utf-8", errors="surrogateescape")
            idx += 2
            entries.append((new_path, new_mode))
        else:
            if idx >= len(tokens):
                break
            path = tokens[idx].decode("utf-8", errors="surrogateescape")
            idx += 1
            entries.append((path, new_mode))

    return entries, None


def _read_staged_blob(repo_root: Path, rel_path: str) -> tuple[bytes | None, str | None]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "blob", f":{rel_path}"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return None, f"failed to read staged blob for {rel_path!r}: {err}"
    return proc.stdout, None


def check_staged_files(
    repo_root: Path,
    *,
    explicit_files: list[str] | None = None,
    max_file_bytes: int = MAX_STAGED_FILE_BYTES,
) -> CheckResult:
    """Validate staged files (or explicit paths) for sensitive/runtime files, size, CRLF, and bash -n."""
    result = CheckResult(name="staged")
    targets: list[tuple[str, bytes | None, bool]] = []
    # Tuple fields: (display_rel_path, content_bytes_or_None_if_non_regular, check_content)

    if explicit_files is not None:
        for raw_item in explicit_files:
            item_path = Path(raw_item)
            abs_path = item_path if item_path.is_absolute() else (repo_root / item_path)
            try:
                rel_display = abs_path.resolve().relative_to(repo_root.resolve()).as_posix()
            except ValueError:
                rel_display = item_path.as_posix()
            if not abs_path.exists():
                result.errors.append(f"staged file not found: {raw_item}")
                continue
            if abs_path.is_symlink() or abs_path.is_dir():
                targets.append((rel_display, None, False))
                continue
            try:
                data = abs_path.read_bytes()
            except OSError as exc:
                result.errors.append(f"failed to read {rel_display}: {exc}")
                continue
            targets.append((rel_display, data, True))
    else:
        entries, list_err = _list_git_staged_entries(repo_root)
        if list_err:
            result.errors.append(list_err)
            return result
        for rel_path, mode in entries:
            if mode in ("120000", "160000"):
                targets.append((rel_path, None, False))
                continue
            data, blob_err = _read_staged_blob(repo_root, rel_path)
            if blob_err:
                result.errors.append(blob_err)
                continue
            targets.append((rel_path, data, True))

    checked_shell_scripts = 0
    for rel_path, data, check_content in targets:
        forbidden_reason = _is_forbidden_staged_path(rel_path)
        if forbidden_reason:
            result.errors.append(
                f"{forbidden_reason}; unstage it and keep secrets/runtime state out of git"
            )

        if not check_content or data is None:
            continue

        if len(data) > max_file_bytes:
            size_mib = len(data) / (1024 * 1024)
            limit_mib = max_file_bytes / (1024 * 1024)
            result.errors.append(
                f"{rel_path}: file size {size_mib:.2f} MiB exceeds {limit_mib:.2f} MiB limit"
            )

        if _is_shell_script_path(rel_path):
            checked_shell_scripts += 1
            if b"\r\n" in data:
                result.errors.append(
                    f"{rel_path}: contains CRLF (\\r\\n) line endings; convert to LF before committing"
                )
            syntax_proc = subprocess.run(
                ["bash", "-n"],
                input=data,
                capture_output=True,
                check=False,
            )
            if syntax_proc.returncode != 0:
                stderr = syntax_proc.stderr.decode("utf-8", errors="replace").strip()
                result.errors.append(
                    f"{rel_path}: bash -n syntax check failed: {stderr}"
                )

    if result.ok:
        result.detail = (
            f"{len(targets)} file(s) checked ({checked_shell_scripts} shell script(s) syntax-checked)"
        )
    return result


def _extract_skill_recovery_rules(skill_path: Path) -> tuple[list[str] | None, str | None]:
    if not skill_path.is_file():
        return None, f"missing SSOT file: {skill_path}"
    try:
        content = skill_path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"failed to read {skill_path}: {exc}"
    match = RECOVERY_RULES_BLOCK_RE.search(content)
    if not match:
        return (
            None,
            "missing SSOT markers <!-- dev-lead:recovery-rules:start --> ... "
            f"<!-- dev-lead:recovery-rules:end --> in {skill_path}",
        )
    rules = [line.strip() for line in match.group(1).splitlines() if line.strip()]
    if not rules:
        return None, f"SSOT recovery rules block is empty in {skill_path}"
    return rules, None


def _extract_hook_fallback_rules(hook_path: Path) -> tuple[list[str] | None, str | None]:
    if not hook_path.is_file():
        return None, f"missing hook file: {hook_path}"
    try:
        source = hook_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(hook_path))
    except (OSError, SyntaxError) as exc:
        return None, f"failed to parse {hook_path}: {exc}"

    value_node: ast.AST | None = None
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == "FALLBACK_RECOVERY_RULES":
                value_node = node.value
                break
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "FALLBACK_RECOVERY_RULES":
                    value_node = node.value
                    break
            if value_node is not None:
                break

    if value_node is None:
        return None, f"FALLBACK_RECOVERY_RULES not found in {hook_path}"

    try:
        value = ast.literal_eval(value_node)
    except (ValueError, SyntaxError) as exc:
        return None, f"FALLBACK_RECOVERY_RULES must be a literal list[str]: {exc}"

    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) for item in value)
    ):
        return (
            None,
            f"FALLBACK_RECOVERY_RULES must be a non-empty list[str] in {hook_path}",
        )
    return value, None


def check_ssot(repo_root: Path) -> CheckResult:
    result = CheckResult(name="ssot")
    skill_path = repo_root / "skills" / "dev-lead" / "SKILL.md"
    hook_path = repo_root / "hooks" / "dev-lead-hook.py"

    skill_rules, skill_err = _extract_skill_recovery_rules(skill_path)
    hook_rules, hook_err = _extract_hook_fallback_rules(hook_path)

    if skill_err:
        result.errors.append(skill_err)
    if hook_err:
        result.errors.append(hook_err)
    if skill_rules is None or hook_rules is None:
        return result

    if skill_rules != hook_rules:
        diff = "\n".join(
            difflib.unified_diff(
                skill_rules,
                hook_rules,
                fromfile="skills/dev-lead/SKILL.md (SSOT)",
                tofile="hooks/dev-lead-hook.py (FALLBACK_RECOVERY_RULES)",
                lineterm="",
            )
        )
        result.errors.append(
            "SSOT recovery rules drift between skills/dev-lead/SKILL.md and "
            f"hooks/dev-lead-hook.py:\n{diff}"
        )
        return result

    result.detail = (
        f"{len(skill_rules)} recovery rule(s) synced between SKILL.md and dev-lead-hook.py"
    )
    return result


def _count_file_lines(path: Path) -> int:
    text = path.read_text(encoding="utf-8")
    if not text:
        return 0
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.count("\n") + (0 if normalized.endswith("\n") else 1)


def _iter_file_size_targets(repo_root: Path) -> list[tuple[str, Path]]:
    seen: set[str] = set()
    targets: list[tuple[str, Path]] = []
    for pattern in FILE_SIZE_SCAN_GLOBS:
        for path in sorted(repo_root.glob(pattern)):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                rel_path = path.relative_to(repo_root)
            except ValueError:
                continue
            rel_posix = rel_path.as_posix()
            if any(rel_posix.startswith(prefix) for prefix in FILE_SIZE_EXCLUDED_PREFIXES):
                continue
            if any(part in FILE_SIZE_EXCLUDED_PARTS for part in rel_path.parts):
                continue
            if rel_posix not in seen:
                seen.add(rel_posix)
                targets.append((rel_posix, path))
    targets.sort(key=lambda item: item[0])
    return targets


def check_file_sizes(
    repo_root: Path,
    *,
    max_lines: int = DEFAULT_MAX_SOURCE_LINES,
    legacy_limits: dict[str, int] | None = None,
) -> CheckResult:
    """Enforce <= 500 lines for new source files and shrink-only ceilings for legacy files."""
    result = CheckResult(name="file-size")
    effective_legacy = LEGACY_LINE_LIMITS if legacy_limits is None else legacy_limits
    targets = _iter_file_size_targets(repo_root)

    legacy_checked = 0
    for rel_path, abs_path in targets:
        try:
            line_count = _count_file_lines(abs_path)
        except (OSError, UnicodeDecodeError) as exc:
            result.errors.append(f"{rel_path}: failed to read file for line-count check: {exc}")
            continue

        if rel_path in effective_legacy:
            legacy_checked += 1
            ceiling = effective_legacy[rel_path]
            if line_count > ceiling:
                delta = line_count - ceiling
                result.errors.append(
                    f"{rel_path}: {line_count} lines exceeds legacy baseline {ceiling} "
                    f"(+{delta}); legacy files are shrink-only (never grow) — "
                    "refactor by splitting into smaller layered/pluggable modules instead of adding lines"
                )
        elif line_count > max_lines:
            delta = line_count - max_lines
            result.errors.append(
                f"{rel_path}: {line_count} lines exceeds hard limit of {max_lines} lines "
                f"(+{delta}); split into layered/pluggable modules (<= {max_lines} lines each)"
            )

    if result.ok:
        result.detail = (
            f"{len(targets)} source file(s) checked "
            f"(limit <= {max_lines} lines; {legacy_checked} legacy baseline(s) intact)"
        )
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate dev-lead commit messages, branch names, release tags, "
            "staged files, versions, SSOT sync, and source file line limits."
        )
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root directory (defaults to parent of scripts/)",
    )
    parser.add_argument(
        "--commit-msg",
        type=Path,
        default=None,
        help="Path to a commit message file (e.g. .git/COMMIT_EDITMSG)",
    )
    parser.add_argument(
        "--commit-text",
        type=str,
        default=None,
        help="Validate a commit message string directly",
    )
    parser.add_argument(
        "--commit-range",
        type=str,
        default=None,
        help="Validate all commit subjects in a git revision range (e.g. origin/main..HEAD)",
    )
    parser.add_argument(
        "--branch",
        type=str,
        default=None,
        help="Validate a git branch name",
    )
    parser.add_argument(
        "--tag",
        type=str,
        default=None,
        help="Validate a SemVer release tag (vX.Y.Z) against plugin.json, package.json, and server.mjs",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Validate git staged files (sensitive/runtime files, >1 MiB, shell CRLF, bash -n)",
    )
    parser.add_argument(
        "--staged-files",
        nargs="*",
        default=None,
        help="Validate explicit file paths with staged-file rules without touching git index",
    )
    parser.add_argument(
        "--versions",
        action="store_true",
        help="Verify plugin.json, package.json, and server.mjs versions match",
    )
    parser.add_argument(
        "--ssot",
        action="store_true",
        help="Verify SKILL.md SSOT recovery rules match hooks/dev-lead-hook.py fallback",
    )
    parser.add_argument(
        "--file-size",
        action="store_true",
        help="Verify source file line counts (<= 500 lines new, shrink-only legacy baselines)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Run --versions, --ssot, --file-size, and current git branch name validation",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    has_action = any(
        [
            args.commit_msg is not None,
            args.commit_text is not None,
            args.commit_range is not None,
            args.branch is not None,
            args.tag is not None,
            args.staged,
            args.staged_files is not None,
            args.versions,
            args.ssot,
            args.file_size,
            args.all,
        ]
    )
    if not has_action:
        parser.print_help(sys.stderr)
        return 2

    repo_root = (args.repo_root or default_repo_root()).resolve()
    results: list[CheckResult] = []

    if args.commit_msg is not None:
        results.append(validate_commit_file(args.commit_msg))

    if args.commit_text is not None:
        results.append(validate_commit_message(args.commit_text, strip_comments=False))

    if args.commit_range is not None:
        results.append(validate_commit_range(args.commit_range, repo_root))

    if args.branch is not None:
        results.append(validate_branch_name(args.branch))
    elif args.all:
        current_branch, err = detect_current_branch(repo_root)
        if err is not None:
            res = CheckResult(name="branch (current)")
            res.errors.append(err)
            results.append(res)
        else:
            results.append(validate_branch_name(current_branch or ""))

    if args.versions or args.all:
        results.append(check_versions(repo_root))

    if args.tag is not None:
        results.append(check_tag(args.tag, repo_root))

    if args.ssot or args.all:
        results.append(check_ssot(repo_root))

    if args.file_size or args.all:
        results.append(check_file_sizes(repo_root))

    if args.staged_files is not None:
        results.append(check_staged_files(repo_root, explicit_files=args.staged_files))
    elif args.staged:
        results.append(check_staged_files(repo_root, explicit_files=None))

    failed = False
    for res in results:
        for warn in res.warnings:
            print(f"[WARN] {res.name}: {warn}", file=sys.stderr)
        if res.ok:
            detail_suffix = f" — {res.detail}" if res.detail else ""
            print(f"[PASS] {res.name}{detail_suffix}")
        else:
            failed = True
            for err in res.errors:
                print(f"[FAIL] {res.name}: {err}", file=sys.stderr)

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
