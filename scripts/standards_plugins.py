"""Plugin manifest (`dev-lead-plugin.json`) validator for scripts/check-standards.py.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

from standards_git import CheckResult

PLUGIN_MANIFEST_SCAN_GLOBS: tuple[str, ...] = (
    "plugins/builtin/**/dev-lead-plugin.json",
    "plugins/examples/**/dev-lead-plugin.json",
    ".dev-lead/plugins/**/dev-lead-plugin.json",
)
EXTENSION_MANIFEST_SCAN_GLOB = "plugins/extensions/**/dev-lead-extension.json"

_EXCLUDED_PARTS: frozenset[str] = frozenset({"__pycache__", ".git", "node_modules"})
_SYNC_BACKEND_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_SEMVER_CORE_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_EXT_ID_RE = re.compile(r"^ext\.[a-z][a-z0-9._-]{0,63}$")
_EXT_CAP_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_EXT_FUNC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXT_MODULE_RE = re.compile(r"^plugins\.(?:extensions|harnesses)(?:\.[a-z][a-z0-9_]*)*$")


def _load_manifest_parser():
    repo_root = Path(__file__).resolve().parent.parent
    repo_str = str(repo_root)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
    from runtime.plugins.manifest import ManifestError, parse_manifest

    return ManifestError, parse_manifest


def _validate_sync_backends(rel_posix: str, contributes: dict, errors: list[str]) -> None:
    if "syncBackends" not in contributes:
        return
    raw_backends = contributes.get("syncBackends")
    if not isinstance(raw_backends, list) or not raw_backends:
        errors.append(f"{rel_posix}: contributes.syncBackends 必须是非空数组")
        return
    seen_backend_ids: set[str] = set()
    for idx, item in enumerate(raw_backends):
        prefix = f"{rel_posix}: contributes.syncBackends[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} 必须是 JSON 对象")
            continue
        bid = item.get("id")
        if not isinstance(bid, str) or not _SYNC_BACKEND_ID_RE.match(bid.strip()):
            errors.append(f"{prefix}.id ({bid!r}) 无效，必须为小写字母开头的标识符（如 github / s3 / webdav）")
        else:
            clean_id = bid.strip()
            if clean_id in seen_backend_ids:
                errors.append(f"{prefix}.id ({clean_id!r}) 在同一清单内重复声明")
            seen_backend_ids.add(clean_id)
        label = item.get("label")
        if not isinstance(label, str) or not label.strip():
            errors.append(f"{prefix}.label 必须为非空字符串")
        for env_field in ("requiredEnvVars", "optionalEnvVars"):
            raw_envs = item.get(env_field)
            if raw_envs is not None and (
                not isinstance(raw_envs, list) or not all(isinstance(v, str) and v.strip() for v in raw_envs)
            ):
                errors.append(f"{prefix}.{env_field} 必须是非空字符串数组")


def _iter_plugin_manifests(repo_root: Path) -> list[tuple[str, Path]]:
    seen: set[str] = set()
    targets: list[tuple[str, Path]] = []
    for pattern in PLUGIN_MANIFEST_SCAN_GLOBS:
        for path in sorted(repo_root.glob(pattern)):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                rel = path.relative_to(repo_root)
            except ValueError:
                continue
            if any(part in _EXCLUDED_PARTS for part in rel.parts):
                continue
            rel_posix = rel.as_posix()
            if rel_posix not in seen:
                seen.add(rel_posix)
                targets.append((rel_posix, path))
    targets.sort(key=lambda item: item[0])
    return targets


def _iter_extension_manifests(repo_root: Path) -> list[tuple[str, Path]]:
    targets: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for path in sorted(repo_root.glob(EXTENSION_MANIFEST_SCAN_GLOB)):
        try:
            rel = path.relative_to(repo_root)
        except ValueError:
            continue
        if any(part in _EXCLUDED_PARTS for part in rel.parts):
            continue
        rel_posix = rel.as_posix()
        if rel_posix not in seen:
            seen.add(rel_posix)
            targets.append((rel_posix, path))
    targets.sort(key=lambda item: item[0])
    return targets


def _validate_extension_manifests(repo_root: Path, errors: list[str]) -> int:
    ext_root = (repo_root / "plugins" / "extensions").resolve()
    targets = _iter_extension_manifests(repo_root)
    seen_ids: dict[str, str] = {}

    for rel_posix, abs_path in targets:
        if abs_path.is_symlink() or abs_path.parent.is_symlink():
            errors.append(f"{rel_posix}: symlinked extension manifest or directory is forbidden")
            continue
        ext_dir = abs_path.parent.resolve()
        if not ext_dir.is_relative_to(ext_root):
            errors.append(f"{rel_posix}: extension directory escapes plugins/extensions/")
            continue
        try:
            raw = json.loads(abs_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{rel_posix}: failed to parse JSON: {exc}")
            continue
        if not isinstance(raw, dict):
            errors.append(f"{rel_posix}: extension manifest must be a JSON object")
            continue

        mv = raw.get("manifestVersion")
        if isinstance(mv, bool) or mv != 1:
            errors.append(f"{rel_posix}: manifestVersion must be 1 (got {mv!r})")

        ext_id = str(raw.get("id") or "").strip()
        if not _EXT_ID_RE.match(ext_id):
            errors.append(f"{rel_posix}: invalid extension id {ext_id!r} (expected 'ext.<slug>')")
        elif ext_id in seen_ids:
            errors.append(f"{rel_posix}: duplicate extension id {ext_id!r} (already in {seen_ids[ext_id]})")
        else:
            seen_ids[ext_id] = rel_posix

        provides = raw.get("provides")
        if not isinstance(provides, list) or not provides or not all(
            isinstance(p, str) and _EXT_CAP_RE.match(p.strip()) for p in provides
        ):
            errors.append(f"{rel_posix}: provides must be a non-empty array of valid capability names")

        entry_mod = str(raw.get("entryModule") or "").strip()
        if not _EXT_MODULE_RE.match(entry_mod):
            errors.append(
                f"{rel_posix}: entryModule {entry_mod!r} must be under plugins.extensions.* or plugins.harnesses.*"
            )

        entry = str(raw.get("entry") or "").strip()
        if ":" not in entry:
            errors.append(f"{rel_posix}: entry {entry!r} must use '<rel_file.py>:<func_name>' format")
            continue
        rel_file, func_name = entry.split(":", 1)
        rel_clean = rel_file.strip().replace("\\", "/")
        func_clean = func_name.strip()
        rel_parts = Path(rel_clean).parts
        if not rel_clean.endswith(".py") or rel_clean.startswith("/") or any(p in ("", ".", "..") for p in rel_parts):
            errors.append(f"{rel_posix}: invalid entry file path {entry!r}")
            continue
        if not _EXT_FUNC_RE.match(func_clean):
            errors.append(f"{rel_posix}: invalid entry callable name {func_clean!r}")
            continue

        cur = abs_path.parent
        symlink_hit = False
        for part in rel_parts:
            cur = cur / part
            if cur.is_symlink():
                errors.append(f"{rel_posix}: symlinked entry path {cur.name!r} is forbidden")
                symlink_hit = True
                break
        if symlink_hit:
            continue

        entry_path = cur.resolve()
        if not entry_path.is_relative_to(ext_dir) or not entry_path.is_relative_to(ext_root) or not entry_path.is_file():
            errors.append(f"{rel_posix}: entry {entry!r} does not exist inside {abs_path.parent.name}/")
            continue

        try:
            tree = ast.parse(entry_path.read_text(encoding="utf-8"), filename=str(entry_path))
        except (OSError, SyntaxError) as exc:
            errors.append(f"{rel_posix}: failed to parse entry file {rel_clean!r}: {exc}")
            continue
        defined = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        if func_clean not in defined:
            errors.append(f"{rel_posix}: entry callable {func_clean!r} not defined in {rel_clean}")

    return len(targets)


def check_plugin_manifests(repo_root: Path) -> CheckResult:
    """Validate every `dev-lead-plugin.json` and `dev-lead-extension.json` manifest in the repository."""
    result = CheckResult(name="plugin-manifests")
    ManifestError, parse_manifest = _load_manifest_parser()
    targets = _iter_plugin_manifests(repo_root)
    seen_ids: dict[str, str] = {}

    for rel_posix, abs_path in targets:
        try:
            raw = json.loads(abs_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            result.errors.append(f"{rel_posix}: failed to parse JSON: {exc}")
            continue

        try:
            manifest = parse_manifest(raw, source_path=rel_posix)
        except ManifestError as exc:
            result.errors.append(str(exc))
            continue

        if manifest.id in seen_ids:
            result.errors.append(
                f"{rel_posix}: duplicate plugin id {manifest.id!r} (already declared in {seen_ids[manifest.id]})"
            )
        else:
            seen_ids[manifest.id] = rel_posix

        if rel_posix.startswith("plugins/builtin/") and not manifest.id.startswith("builtin."):
            result.errors.append(
                f"{rel_posix}: builtin plugin id {manifest.id!r} must use the 'builtin.' namespace prefix"
            )

        if manifest.is_executable and manifest.runtime_entry:
            entry_rel = manifest.runtime_entry.split(":", 1)[0]
            plugin_dir = abs_path.parent.resolve()
            entry_path = (plugin_dir / entry_rel).resolve()
            if not entry_path.is_relative_to(plugin_dir) or not entry_path.is_file():
                result.errors.append(
                    f"{rel_posix}: runtime.entry {manifest.runtime_entry!r} does not exist inside {abs_path.parent.name}/"
                )

        _validate_sync_backends(rel_posix, manifest.contributes, result.errors)

    ext_count = _validate_extension_manifests(repo_root, result.errors)

    if result.ok:
        result.detail = f"{len(targets)} plugin manifest(s) and {ext_count} extension manifest(s) validated"
    return result


def _parse_semver_core(raw: str) -> tuple[int, int, int] | None:
    match = _SEMVER_CORE_RE.match(str(raw or "").strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def check_plugin_min_kernel_versions(repo_root: Path, kernel_version: str) -> tuple[int, list[str]]:
    """Verify every builtin/example plugin manifest declares minKernelVersion <= kernel_version."""
    cur_tuple = _parse_semver_core(kernel_version)
    if cur_tuple is None:
        return 0, []
    checked = 0
    errors: list[str] = []
    for rel_posix, abs_path in _iter_plugin_manifests(repo_root):
        if not rel_posix.startswith(("plugins/builtin/", "plugins/examples/")):
            continue
        try:
            raw = json.loads(abs_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        compat = raw.get("compatibility")
        if not isinstance(compat, dict):
            continue
        min_k = str(compat.get("minKernelVersion") or "").strip()
        if not min_k:
            continue
        checked += 1
        min_tuple = _parse_semver_core(min_k)
        if min_tuple is None:
            errors.append(f"{rel_posix}: invalid compatibility.minKernelVersion {min_k!r}")
        elif min_tuple > cur_tuple:
            errors.append(
                f"{rel_posix}: compatibility.minKernelVersion ({min_k}) exceeds KERNEL_VERSION ({kernel_version})"
            )
    return checked, errors


__all__ = [
    "EXTENSION_MANIFEST_SCAN_GLOB",
    "PLUGIN_MANIFEST_SCAN_GLOBS",
    "check_plugin_manifests",
    "check_plugin_min_kernel_versions",
]
