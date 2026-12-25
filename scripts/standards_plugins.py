"""Plugin manifest (`dev-lead-plugin.json`) validator for scripts/check-standards.py.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from standards_git import CheckResult

PLUGIN_MANIFEST_SCAN_GLOBS: tuple[str, ...] = (
    "plugins/builtin/**/dev-lead-plugin.json",
    "plugins/examples/**/dev-lead-plugin.json",
    ".dev-lead/plugins/**/dev-lead-plugin.json",
)

_EXCLUDED_PARTS: frozenset[str] = frozenset({"__pycache__", ".git", "node_modules", ".staging", ".backup"})


def _load_manifest_parser():
    repo_root = Path(__file__).resolve().parent.parent
    repo_str = str(repo_root)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
    from core.plugins.manifest import ManifestError, parse_manifest

    return ManifestError, parse_manifest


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

    if result.ok:
        result.detail = f"{len(targets)} plugin manifest(s) validated"
    return result


__all__ = ["PLUGIN_MANIFEST_SCAN_GLOBS", "check_plugin_manifests"]
