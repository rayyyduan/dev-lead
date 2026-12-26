"""4-track version contracts, range matching, capability negotiation, and `versions.json` fallback.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from core.utils import KERNEL_VERSION, MIN_READER_SCHEMA_VERSION, SCHEMA_VERSION

MANIFEST_FILENAME = "dev-lead-plugin.json"
MANIFEST_VERSION = 1
PLUGIN_API_VERSION = "1.0"

SUPPORTED_CAPABILITIES: frozenset[str] = frozenset({
    "harness.v1", "gate.v1", "intake.v1", "kv.v1", "cursor.v1",
    "events.v1", "ui_state.v1", "panel.slot.v1", "cli.command.v1",
    "patrol.v1", "notifier.v1", "sync.v1", "channel.v1",
})

_VER_CORE_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_COMP_RE = re.compile(r"^(>=|<=|!=|==|=|>|<|\^|~)?\s*([^\s,]+)$")
_WILDCARD_RE = re.compile(r"[*xX]")


@dataclass(frozen=True)
class CompatibilityResult:
    """Negotiation result between a plugin manifest and the running kernel."""

    status: str  # "enabled" | "enabled_degraded" | "incompatible"
    compatible: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)
    missing_required: tuple[str, ...] = field(default_factory=tuple)
    missing_optional: tuple[str, ...] = field(default_factory=tuple)
    unknown_fields: tuple[str, ...] = field(default_factory=tuple)
    unknown_contributes: tuple[str, ...] = field(default_factory=tuple)
    granted_capabilities: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "compatible": self.compatible,
            "reasons": list(self.reasons),
            "missingRequired": list(self.missing_required),
            "missingOptional": list(self.missing_optional),
            "unknownFields": list(self.unknown_fields),
            "unknownContributes": list(self.unknown_contributes),
            "grantedCapabilities": list(self.granted_capabilities),
        }


def parse_version(raw: str) -> tuple[int, int, int]:
    """Parse `X.Y` or `X.Y.Z` (ignoring optional pre-release/build tags) into a 3-tuple."""
    match = _VER_CORE_RE.match(str(raw or "").strip())
    if not match:
        raise ValueError(f"无效版本号：{raw!r}（预期格式为 X.Y 或 X.Y.Z）")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def compare_versions(ver_a: str, ver_b: str) -> int:
    """Compare two version strings; return -1, 0, or 1."""
    a, b = parse_version(ver_a), parse_version(ver_b)
    return -1 if a < b else (1 if a > b else 0)


def _split_range_tokens(spec: str) -> list[str]:
    normalized = re.sub(r"(>=|<=|!=|==|=|>|<|\^|~)\s+", r"\1", spec.strip())
    return [tok for tok in re.split(r"[\s,]+", normalized) if tok]


def validate_api_version_spec(spec: str) -> str | None:
    """Validate `pluginApiVersion`; forbid `*`/`x` wildcards and open ranges without upper bound."""
    raw = str(spec or "").strip()
    if not raw:
        return "compatibility.pluginApiVersion 不能为空，请写明兼容区间（例如 '>=1.0 <2.0' 或 '^1.0'）"
    if _WILDCARD_RE.search(raw):
        return (
            f"compatibility.pluginApiVersion ({raw!r}) 禁止使用 '*' 或 'x' 通配符，"
            "请写明明确兼容区间（例如 '>=1.0 <2.0' 或 '^1.0'）"
        )
    tokens = _split_range_tokens(raw)
    if not tokens:
        return "compatibility.pluginApiVersion 不能为空"

    has_upper_bound = False
    for token in tokens:
        m = _COMP_RE.match(token)
        if not m:
            return f"compatibility.pluginApiVersion 含非法区间片段：{token!r}"
        op, ver_str = m.group(1) or "", m.group(2)
        try:
            parse_version(ver_str)
        except ValueError as exc:
            return f"compatibility.pluginApiVersion 解析失败：{exc}"
        if op in ("", "=", "==", "<", "<=", "^", "~"):
            has_upper_bound = True
    if not has_upper_bound:
        return f"compatibility.pluginApiVersion ({raw!r}) 缺少版本上限，请补充上界（例如 '>=1.0 <2.0' 或 '^1.0'）"
    return None


def _match_single_comparator(ver: tuple[int, int, int], op: str, target_raw: str) -> bool:
    target = parse_version(target_raw)
    if op == ">=":
        return ver >= target
    if op == ">":
        return ver > target
    if op == "<=":
        return ver <= target
    if op == "<":
        return ver < target
    if op in ("=", "=="):
        return ver == target
    if op == "!=":
        return ver != target
    if op == "~":
        return target <= ver < (target[0], target[1] + 1, 0)
    if op == "^":
        upper = (
            (target[0] + 1, 0, 0) if target[0] > 0
            else ((0, target[1] + 1, 0) if target[1] > 0 else (0, 0, target[2] + 1))
        )
        return target <= ver < upper
    # Bare version "1.0": compatible within the same major version (>= target, < next major).
    upper = (target[0] + 1, 0, 0) if target[0] > 0 else (0, target[1] + 1, 0)
    return target <= ver < upper


def match_version_range(version: str, spec: str) -> bool:
    """Return True if `version` satisfies all comparators in `spec`."""
    if validate_api_version_spec(spec) is not None:
        return False
    ver_tuple = parse_version(version)
    for token in _split_range_tokens(spec):
        m = _COMP_RE.match(token)
        if not m or not _match_single_comparator(ver_tuple, m.group(1) or "", m.group(2)):
            return False
    return True


def evaluate_compatibility(
    manifest: Any,
    *,
    kernel_version: str | None = None,
    plugin_api_version: str | None = None,
    supported_manifest_version: int | None = None,
    supported_capabilities: Iterable[str] | None = None,
) -> CompatibilityResult:
    """Evaluate 4-track version and capability compatibility for a parsed PluginManifest."""
    cur_kernel = KERNEL_VERSION if kernel_version is None else str(kernel_version)
    cur_api = PLUGIN_API_VERSION if plugin_api_version is None else str(plugin_api_version)
    max_manifest = MANIFEST_VERSION if supported_manifest_version is None else int(supported_manifest_version)
    caps = SUPPORTED_CAPABILITIES if supported_capabilities is None else frozenset(supported_capabilities)

    unknown_fields = tuple(getattr(manifest, "unknown_fields", ()) or ())
    unknown_contributes = tuple(getattr(manifest, "unknown_contributes", ()) or ())
    m_ver = int(getattr(manifest, "manifest_version", 0))

    if m_ver > max_manifest:
        return CompatibilityResult(
            status="incompatible",
            compatible=False,
            reasons=(
                f"插件清单协议版本 v{m_ver} 高于当前内核支持上限 v{max_manifest}，请先运行 ./update.sh 升级 dev-lead。",
            ),
            unknown_fields=unknown_fields,
            unknown_contributes=unknown_contributes,
        )

    errors: list[str] = []
    api_spec = str(getattr(manifest, "plugin_api_version", "") or "")
    spec_err = validate_api_version_spec(api_spec)
    if spec_err:
        errors.append(spec_err)
    elif not match_version_range(cur_api, api_spec):
        errors.append(
            f"插件要求 pluginApiVersion={api_spec}，当前内核支持 {cur_api}，请升级 dev-lead 或更换兼容版本。"
        )

    for attr, cmp_sign, msg_tpl in (
        ("min_kernel_version", -1, "插件最低要求内核版本 {v}，当前内核为 {cur}，请运行 ./update.sh 升级。"),
        ("max_kernel_version", 1, "插件最高仅支持内核版本 {v}，当前内核为 {cur}，请升级该插件。"),
    ):
        bound = str(getattr(manifest, attr, "") or "").strip()
        if bound:
            try:
                if compare_versions(cur_kernel, bound) == cmp_sign:
                    errors.append(msg_tpl.format(v=bound, cur=cur_kernel))
            except ValueError as exc:
                errors.append(f"{attr} 无效：{exc}")

    req_caps = tuple(getattr(manifest, "required_capabilities", ()) or ())
    opt_caps = tuple(getattr(manifest, "optional_capabilities", ()) or ())
    missing_req = tuple(c for c in req_caps if c not in caps)
    missing_opt = tuple(c for c in opt_caps if c not in caps)
    granted = tuple(c for c in (*req_caps, *opt_caps) if c in caps)

    if missing_req:
        errors.append(f"当前内核缺少插件必需能力：{', '.join(missing_req)}，请升级 dev-lead。")
    if errors:
        return CompatibilityResult(
            status="incompatible", compatible=False, reasons=tuple(errors),
            missing_required=missing_req, missing_optional=missing_opt,
            unknown_fields=unknown_fields, unknown_contributes=unknown_contributes,
            granted_capabilities=granted,
        )

    notes: list[str] = []
    if missing_opt:
        notes.append(f"已跳过当前内核尚未支持的可选能力：{', '.join(missing_opt)}，核心能力正常运行。")
    if unknown_contributes:
        notes.append(f"已跳过当前内核未识别的扩展点：{', '.join(unknown_contributes)}，其余扩展点正常生效。")
    if unknown_fields:
        notes.append(f"已忽略清单中未识别的新字段：{', '.join(unknown_fields)}。")

    return CompatibilityResult(
        status="enabled_degraded" if notes else "enabled",
        compatible=True,
        reasons=tuple(notes),
        missing_optional=missing_opt,
        unknown_fields=unknown_fields,
        unknown_contributes=unknown_contributes,
        granted_capabilities=granted,
    )


def resolve_compatible_version(
    versions_source: dict[str, Any] | str | Path,
    *,
    kernel_version: str | None = None,
    plugin_api_version: str | None = None,
) -> dict[str, Any]:
    """Find the highest plugin version compatible with the running kernel from `versions.json`."""
    cur_kernel = KERNEL_VERSION if kernel_version is None else str(kernel_version)
    cur_api = PLUGIN_API_VERSION if plugin_api_version is None else str(plugin_api_version)

    if isinstance(versions_source, (str, Path)):
        path = Path(versions_source)
        if not path.is_file():
            return {"found": False, "pluginVersion": None, "candidatesChecked": 0, "reason": f"未找到兼容版本映射表：{path}"}
        try:
            raw_map = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {"found": False, "pluginVersion": None, "candidatesChecked": 0, "reason": f"解析 versions.json 失败：{exc}"}
    else:
        raw_map = versions_source

    if not isinstance(raw_map, dict):
        return {"found": False, "pluginVersion": None, "candidatesChecked": 0, "reason": "versions.json 顶层必须是 JSON 对象"}

    candidates: list[tuple[tuple[int, int, int], str, str, str]] = []
    for p_ver, rule in raw_map.items():
        try:
            parsed_p = parse_version(str(p_ver))
        except ValueError:
            continue
        if isinstance(rule, str):
            candidates.append((parsed_p, str(p_ver), rule.strip(), ""))
        elif isinstance(rule, dict):
            candidates.append((
                parsed_p, str(p_ver),
                str(rule.get("minKernelVersion") or "").strip(),
                str(rule.get("pluginApiVersion") or "").strip(),
            ))

    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, p_ver, min_k, api_spec in candidates:
        if min_k:
            try:
                if compare_versions(cur_kernel, min_k) < 0:
                    continue
            except ValueError:
                continue
        if api_spec and not match_version_range(cur_api, api_spec):
            continue
        return {
            "found": True, "pluginVersion": p_ver,
            "minKernelVersion": min_k or None, "pluginApiVersion": api_spec or None,
            "candidatesChecked": len(candidates),
        }

    return {
        "found": False, "pluginVersion": None, "candidatesChecked": len(candidates),
        "reason": f"versions.json 中没有适配当前内核 {cur_kernel}（API {cur_api}）的历史版本。",
    }


__all__ = [
    "CompatibilityResult", "KERNEL_VERSION", "MANIFEST_FILENAME", "MANIFEST_VERSION",
    "MIN_READER_SCHEMA_VERSION", "PLUGIN_API_VERSION", "SCHEMA_VERSION",
    "SUPPORTED_CAPABILITIES", "compare_versions", "evaluate_compatibility",
    "match_version_range", "parse_version", "resolve_compatible_version",
    "validate_api_version_spec",
]
