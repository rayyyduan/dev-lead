#!/usr/bin/env python3
"""Zero-dependency repository standards verifier for dev-lead.

Checks:
  - Conventional Commit messages (--commit-msg / --commit-text / --commit-range)
  - Branch naming conventions (--branch; allows main, master, dev, HEAD, <type>/<topic>)
  - Version consistency across core/utils.py, plugin.json, package.json, and server.mjs (--versions)
  - Release tag SemVer & 4-way version consistency (--tag vX.Y.Z)
  - SSOT sync between skills/dev-lead/SKILL.md and hooks/dev-lead-hook.py (--ssot)
  - Staged file hygiene for pre-commit (--staged / --staged-files)
  - Source file line-count hard cap (--file-size; <= 500 lines + shrink-only LEGACY_LINE_LIMITS ratchet)
  - AST layer dependency direction (--layer-deps; forbids `core/` importing `plugins|hooks|runtime`)
  - Microkernel business/tool term ban (--core-terms; forbids hardcoded business/tool words in `core/`)
  - All repository checks together (--all: --versions + --ssot + --file-size + --plugin-manifests + --layer-deps + --core-terms + current branch)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from standards_architecture import (  # noqa: E402
    CORE_SCAN_GLOB,
    FORBIDDEN_CORE_BUSINESS_TERMS,
    FORBIDDEN_CORE_IMPORT_ROOTS,
    FORBIDDEN_RUNTIME_IMPORT_PREFIXES,
    LEGACY_CORE_BUSINESS_TERMS,
    LEGACY_LAYER_VIOLATIONS,
    RUNTIME_SCAN_GLOB,
    check_core_business_terms,
    check_layer_dependencies,
)
from standards_git import (  # noqa: E402
    ALLOWED_COMMIT_TYPES,
    ALLOWED_STATIC_BRANCHES,
    BRANCH_NAME_RE,
    HARD_SUBJECT_MAX_LEN,
    PLACEHOLDER_SUBJECTS,
    RECOMMENDED_SCOPES,
    RECOMMENDED_SUBJECT_MAX_LEN,
    CheckResult,
    detect_current_branch,
    extract_commit_subject,
    validate_branch_name,
    validate_commit_file,
    validate_commit_message,
    validate_commit_range,
)
from standards_plugins import (  # noqa: E402
    PLUGIN_MANIFEST_SCAN_GLOBS,
    check_plugin_manifests,
)
from standards_repo import (  # noqa: E402
    ALLOWED_ENV_TEMPLATES,
    FORBIDDEN_STAGED_BASENAMES,
    FORBIDDEN_STAGED_SUFFIXES,
    KERNEL_VERSION_RE,
    MAX_STAGED_FILE_BYTES,
    SEMVER_RE,
    SERVICE_VERSION_RE,
    TAG_SEMVER_RE,
    check_ssot,
    check_staged_files,
    check_tag,
    check_versions,
)

__all__ = [
    "ALLOWED_COMMIT_TYPES",
    "ALLOWED_ENV_TEMPLATES",
    "ALLOWED_STATIC_BRANCHES",
    "BRANCH_NAME_RE",
    "CheckResult",
    "CORE_SCAN_GLOB",
    "DEFAULT_MAX_SOURCE_LINES",
    "FILE_SIZE_EXCLUDED_PARTS",
    "FILE_SIZE_EXCLUDED_PREFIXES",
    "FILE_SIZE_SCAN_GLOBS",
    "FORBIDDEN_CORE_BUSINESS_TERMS",
    "FORBIDDEN_CORE_IMPORT_ROOTS",
    "FORBIDDEN_RUNTIME_IMPORT_PREFIXES",
    "FORBIDDEN_STAGED_BASENAMES",
    "FORBIDDEN_STAGED_SUFFIXES",
    "HARD_SUBJECT_MAX_LEN",
    "KERNEL_VERSION_RE",
    "LEGACY_CORE_BUSINESS_TERMS",
    "LEGACY_LAYER_VIOLATIONS",
    "LEGACY_LINE_LIMITS",
    "MAX_STAGED_FILE_BYTES",
    "PLACEHOLDER_SUBJECTS",
    "PLUGIN_MANIFEST_SCAN_GLOBS",
    "RECOMMENDED_SCOPES",
    "RECOMMENDED_SUBJECT_MAX_LEN",
    "RUNTIME_SCAN_GLOB",
    "SEMVER_RE",
    "SERVICE_VERSION_RE",
    "TAG_SEMVER_RE",
    "build_parser",
    "check_core_business_terms",
    "check_file_sizes",
    "check_layer_dependencies",
    "check_plugin_manifests",
    "check_ssot",
    "check_staged_files",
    "check_tag",
    "check_versions",
    "default_repo_root",
    "detect_current_branch",
    "extract_commit_subject",
    "main",
    "validate_branch_name",
    "validate_commit_file",
    "validate_commit_message",
    "validate_commit_range",
]

DEFAULT_MAX_SOURCE_LINES = 500

FILE_SIZE_SCAN_GLOBS: tuple[str, ...] = (
    "core/**/*.py",
    "runtime/**/*.py",
    "hooks/**/*.py",
    "plugins/harnesses/**/*.py",
    "plugins/extensions/**/*.py",
    "plugins/builtin/**/*.py",
    "plugins/examples/**/*.py",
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

# Shrink-only ratchet for existing high-cohesion files (501-950 lines).
# Any new file or unlisted file must stay <= 500 lines; listed files may never grow by even 1 line.
LEGACY_LINE_LIMITS: dict[str, int] = {
    "core/context_builder.py": 528,
    "core/gate.py": 559,
    "core/layers.py": 529,
    "core/memory.py": 876,
    "core/schema.py": 840,
    "core/store.py": 801,
    "core/store_decisions.py": 905,
    "core/store_runs.py": 764,
    "core/utils.py": 814,
    "core/verification.py": 661,
    "hooks/dev-lead-hook.py": 779,
    "plugins/extensions/recall/transcript_search.py": 632,
    "plugins/extensions/sync/engine.py": 936,
    "plugins/extensions/sync/merge.py": 537,
    "plugins/harnesses/installer.py": 507,
    "runtime/cli_handlers.py": 760,
    "runtime/drivers/base.py": 571,
    "runtime/mcp_server.py": 835,
    "runtime/message_center/center.py": 702,
    "runtime/message_center/dispatcher.py": 700,
    "runtime/message_center/models.py": 713,
    "runtime/message_center/routing.py": 566,
    "runtime/message_center/rpc.py": 813,
    "runtime/message_center/store.py": 785,
    "runtime/message_center/transports.py": 932,
    "runtime/plugins/manifest.py": 528,
    "runtime/plugins/runner.py": 521,
    "runtime/service.py": 933,
    "runtime/watchdog.py": 593,
}


def default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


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
    """Enforce <= 500 lines for source files and shrink-only legacy ceilings."""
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
        help="Validate a SemVer release tag (vX.Y.Z) against core/utils.py, plugin.json, package.json, and server.mjs",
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
        help="Verify core/utils.py, plugin.json, package.json, server.mjs, and plugin minKernelVersion match",
    )
    parser.add_argument(
        "--ssot",
        action="store_true",
        help="Verify SKILL.md SSOT recovery rules match hooks/dev-lead-hook.py fallback",
    )
    parser.add_argument(
        "--file-size",
        action="store_true",
        help="Verify source file line counts (<= 500 lines + shrink-only LEGACY_LINE_LIMITS ratchet)",
    )
    parser.add_argument(
        "--plugin-manifests",
        action="store_true",
        help="Validate all dev-lead-plugin.json manifests in the repository",
    )
    parser.add_argument(
        "--layer-deps",
        action="store_true",
        help="Verify AST layer dependency direction (forbids core/ importing plugins|hooks|runtime)",
    )
    parser.add_argument(
        "--core-terms",
        action="store_true",
        help="Verify core/ contains no new hardcoded business/personal-tool terms",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Run --versions, --ssot, --file-size, --plugin-manifests, --layer-deps, --core-terms, and current git branch validation",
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
            args.plugin_manifests,
            args.layer_deps,
            args.core_terms,
            args.all,
        ]
    )
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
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

    if args.plugin_manifests or args.all:
        results.append(check_plugin_manifests(repo_root))

    if args.layer_deps or args.all:
        results.append(check_layer_dependencies(repo_root))

    if args.core_terms or args.all:
        results.append(check_core_business_terms(repo_root))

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
