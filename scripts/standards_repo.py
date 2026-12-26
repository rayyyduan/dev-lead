"""Version sync, release tag, staged hygiene, and SSOT validators for check-standards.py."""

from __future__ import annotations

import ast
import difflib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath

from standards_git import CheckResult
from standards_plugins import check_plugin_min_kernel_versions

MAX_STAGED_FILE_BYTES = 1024 * 1024  # 1 MiB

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
KERNEL_VERSION_RE = re.compile(
    r"""^\s*KERNEL_VERSION\s*=\s*(['"])([^'"]+)\1\s*(?:#.*)?$""",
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
        "wecom-bridge.json",
        ".snooze.json",
        ".pending-ack.json",
        ".install-meta.json",
        ".update-check.json",
        ".dev-lead.local.md",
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


def _extract_repo_versions(repo_root: Path) -> tuple[dict[str, str], list[str]]:
    plugin_json = repo_root / "plugins" / "dev-lead-panel" / "plugin.json"
    package_json = repo_root / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "package.json"
    server_mjs = repo_root / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "server.mjs"
    core_utils = repo_root / "core" / "utils.py"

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
                errors.append(f"could not find SERVICE_VERSION constant in {server_label}")
            else:
                extracted[server_label] = match.group(2).strip()

    include_kernel = core_utils.is_file() or (repo_root / "core").is_dir()
    if include_kernel:
        kernel_label = "core/utils.py"
        if not core_utils.is_file():
            errors.append(f"missing version file: {kernel_label}")
        else:
            try:
                kernel_text = core_utils.read_text(encoding="utf-8")
            except OSError as exc:
                errors.append(f"failed to read {kernel_label}: {exc}")
            else:
                match = KERNEL_VERSION_RE.search(kernel_text)
                if not match:
                    errors.append(f"could not find KERNEL_VERSION constant in {kernel_label}")
                else:
                    extracted[kernel_label] = match.group(2).strip()

    for label, version in extracted.items():
        if not SEMVER_RE.match(version):
            errors.append(f"invalid semver version {version!r} in {label} (expected X.Y.Z)")

    expected_count = 4 if include_kernel else 3
    if len(extracted) == expected_count and len(set(extracted.values())) != 1:
        summary = ", ".join(f"{k}={v}" for k, v in extracted.items())
        errors.append(f"version mismatch across manifests: {summary}")

    return extracted, errors


def check_versions(repo_root: Path) -> CheckResult:
    result = CheckResult(name="versions")
    extracted, errors = _extract_repo_versions(repo_root)
    result.errors.extend(errors)
    if result.ok and extracted:
        version = next(iter(extracted.values()))
        checked_plugins, plugin_errors = check_plugin_min_kernel_versions(repo_root, version)
        result.errors.extend(plugin_errors)
        if result.ok:
            sources = "core/utils.py, plugin.json, package.json, and server.mjs" if "core/utils.py" in extracted else "plugin.json, package.json, and server.mjs"
            suffix = f" ({checked_plugins} plugin manifest minKernelVersion ok)" if checked_plugins else ""
            result.detail = f"{version} synced across {sources}{suffix}"
    return result


def check_tag(tag_name: str, repo_root: Path) -> CheckResult:
    result = CheckResult(name=f"tag ({tag_name})")
    raw_tag = (tag_name or "").strip()
    match = TAG_SEMVER_RE.match(raw_tag)
    if not match:
        result.errors.append(f"invalid release tag {raw_tag!r}; expected SemVer tag 'vX.Y.Z' (e.g. v0.0.1)")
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

    sources = "core/utils.py, plugin.json, package.json, and server.mjs" if "core/utils.py" in extracted else "plugin.json, package.json, and server.mjs"
    result.detail = f"{raw_tag} matches {sources} ({repo_version})"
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
    return bool(parts and parts[0] == ".githooks" and posix.suffix in ("", ".sh"))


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
        parts = header.lstrip(":").split()
        if len(parts) < 5:
            continue
        new_mode = parts[1]
        status = parts[4]
        if status.startswith(("R", "C")):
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


def _find_bash_executable() -> str | None:
    if os.name != "nt":
        return shutil.which("bash") or "bash"
    candidates: list[Path] = []
    git_exe = shutil.which("git")
    if git_exe:
        git_root = Path(git_exe).resolve().parent.parent
        candidates.extend([git_root / "bin" / "bash.exe", git_root / "usr" / "bin" / "bash.exe"])
    candidates.extend([Path(r"C:\Program Files\Git\bin\bash.exe"), Path(r"C:\Program Files\Git\usr\bin\bash.exe")])
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


def check_staged_files(
    repo_root: Path,
    *,
    explicit_files: list[str] | None = None,
    max_file_bytes: int = MAX_STAGED_FILE_BYTES,
) -> CheckResult:
    """Validate staged files (or explicit paths) for sensitive/runtime files, size, CRLF, and bash -n."""
    result = CheckResult(name="staged")
    targets: list[tuple[str, bytes | None, bool]] = []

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
    bash_bin = _find_bash_executable()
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
            if bash_bin:
                syntax_proc = subprocess.run([bash_bin, "-n"], input=data, capture_output=True, check=False)
                if syntax_proc.returncode != 0:
                    stderr = syntax_proc.stderr.decode("utf-8", errors="replace").strip()
                    result.errors.append(f"{rel_path}: bash -n syntax check failed: {stderr}")
            else:
                result.warnings.append(f"{rel_path}: bash not found; skipped bash -n syntax check")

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
