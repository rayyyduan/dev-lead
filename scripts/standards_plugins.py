"""Plugin manifest (`dev-lead-plugin.json`) validator for scripts/check-standards.py.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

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

_EXCLUDED_PARTS: frozenset[str] = frozenset({"__pycache__", ".git", "node_modules", ".staging", ".backup"})
_SYNC_BACKEND_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_SEMVER_CORE_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")


def _load_manifest_parser():
    repo_root = Path(__file__).resolve().parent.parent
    repo_str = str(repo_root)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
    from core.plugins.manifest import ManifestError, parse_manifest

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


def check_plugin_manifests(repo_root: Path) -> CheckResult:
    """Validate every `dev-lead-plugin.json` manifest in the repository."""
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

    if result.ok:
        result.detail = f"{len(targets)} plugin manifest(s) validated"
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


__all__ = ["PLUGIN_MANIFEST_SCAN_GLOBS", "check_plugin_manifests", "check_plugin_min_kernel_versions"]
