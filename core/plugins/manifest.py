"""Tolerant `dev-lead-plugin.json` manifest parser, stdlib config schema validator, and tree SHA-256.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from core.utils import KERNEL_VERSION

MANIFEST_FILENAME = "dev-lead-plugin.json"
MANIFEST_VERSION = 1
PLUGIN_API_VERSION = "1.0"

SUPPORTED_CAPABILITIES: frozenset[str] = frozenset({
    "harness.v1", "gate.v1", "intake.v1", "kv.v1", "cursor.v1",
    "events.v1", "ui_state.v1", "panel.slot.v1", "cli.command.v1",
    "patrol.v1", "notifier.v1", "sync.v1", "channel.v1",
})

_VER_CORE_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_API_TOKEN_RE = re.compile(r"^(>=|<=|!=|==|=|>|<|\^|~)?\s*([^\s,]+)$")
_WILDCARD_RE = re.compile(r"[*xX]")


@dataclass(frozen=True)
class CompatibilityResult:
    """Lightweight compatibility check result between a manifest and the running kernel."""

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
            "status": self.status, "compatible": self.compatible, "reasons": list(self.reasons),
            "missingRequired": list(self.missing_required), "missingOptional": list(self.missing_optional),
            "unknownFields": list(self.unknown_fields), "unknownContributes": list(self.unknown_contributes),
            "grantedCapabilities": list(self.granted_capabilities),
        }


def parse_version(raw: str) -> tuple[int, int, int]:
    """Parse `X.Y` or `X.Y.Z` into a 3-tuple."""
    match = _VER_CORE_RE.match(str(raw or "").strip())
    if not match:
        raise ValueError(f"无效版本号：{raw!r}（预期格式为 X.Y 或 X.Y.Z）")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def _split_api_tokens(spec: str) -> list[str]:
    return [t for t in re.split(r"[\s,]+", re.sub(r"(>=|<=|!=|==|=|>|<|\^|~)\s+", r"\1", spec.strip())) if t]


def validate_api_version_spec(spec: str) -> str | None:
    """Validate `compatibility.pluginApiVersion` (forbids empty, `*`/`x` wildcards, or missing upper bound)."""
    raw = str(spec or "").strip()
    if not raw:
        return "compatibility.pluginApiVersion 不能为空，请写明兼容区间（例如 '>=1.0 <2.0' 或 '^1.0'）"
    if _WILDCARD_RE.search(raw):
        return f"compatibility.pluginApiVersion ({raw!r}) 禁止使用 '*' 或 'x' 通配符，请写明明确兼容区间（例如 '>=1.0 <2.0'）"
    tokens = _split_api_tokens(raw)
    has_upper = False
    for tok in tokens:
        m = _API_TOKEN_RE.match(tok)
        if not m:
            return f"compatibility.pluginApiVersion 含非法区间片段：{tok!r}"
        op, ver_str = m.group(1) or "", m.group(2)
        try:
            parse_version(ver_str)
        except ValueError as exc:
            return f"compatibility.pluginApiVersion 解析失败：{exc}"
        has_upper = has_upper or op in ("", "=", "==", "<", "<=", "^", "~")
    if not has_upper:
        return f"compatibility.pluginApiVersion ({raw!r}) 缺少版本上限，请补充上界（例如 '>=1.0 <2.0' 或 '^1.0'）"
    return None


def _api_spec_matches(version: str, spec: str) -> bool:
    if validate_api_version_spec(spec) is not None:
        return False
    v = parse_version(version)
    for tok in _split_api_tokens(spec):
        m = _API_TOKEN_RE.match(tok)
        if not m:
            return False
        op, t = m.group(1) or "", parse_version(m.group(2))
        if op == "~":
            upper = (t[0], t[1] + 1, 0)
        elif op == "^":
            upper = (t[0] + 1, 0, 0) if t[0] > 0 else ((0, t[1] + 1, 0) if t[1] > 0 else (0, 0, t[2] + 1))
        else:
            upper = (t[0] + 1, 0, 0) if t[0] > 0 else (0, t[1] + 1, 0)
        ops = {">=": v >= t, ">": v > t, "<=": v <= t, "<": v < t, "=": v == t, "==": v == t, "!=": v != t}
        if not ops.get(op, t <= v < upper):
            return False
    return True


def evaluate_compatibility(
    manifest: Any, *, kernel_version: str | None = None, plugin_api_version: str | None = None,
    supported_manifest_version: int | None = None, supported_capabilities: Iterable[str] | None = None,
) -> CompatibilityResult:
    """Lightweight manifest compatibility check (manifestVersion, API version, kernel bounds, capabilities)."""
    cur_k = KERNEL_VERSION if kernel_version is None else str(kernel_version)
    cur_api = PLUGIN_API_VERSION if plugin_api_version is None else str(plugin_api_version)
    max_m = MANIFEST_VERSION if supported_manifest_version is None else int(supported_manifest_version)
    caps = SUPPORTED_CAPABILITIES if supported_capabilities is None else frozenset(supported_capabilities)
    unk_f = tuple(getattr(manifest, "unknown_fields", ()) or ())
    unk_c = tuple(getattr(manifest, "unknown_contributes", ()) or ())
    m_ver = int(getattr(manifest, "manifest_version", 0))
    if m_ver > max_m:
        return CompatibilityResult(
            status="incompatible", compatible=False, unknown_fields=unk_f, unknown_contributes=unk_c,
            reasons=(f"插件清单协议版本 v{m_ver} 高于当前内核支持上限 v{max_m}，请先运行 ./update.sh 升级 dev-lead。",),
        )

    errors: list[str] = []
    api_spec = str(getattr(manifest, "plugin_api_version", "") or "")
    if (spec_err := validate_api_version_spec(api_spec)):
        errors.append(spec_err)
    elif not _api_spec_matches(cur_api, api_spec):
        errors.append(f"插件要求 pluginApiVersion={api_spec}，当前内核支持 {cur_api}，请升级 dev-lead 或更换兼容版本。")

    cur_kt = parse_version(cur_k)
    for attr, check_fn, msg in (
        ("min_kernel_version", lambda a, b: a < b, "插件最低要求内核版本 {b}，当前内核为 {cur}，请运行 ./update.sh 升级。"),
        ("max_kernel_version", lambda a, b: a > b, "插件最高仅支持内核版本 {b}，当前内核为 {cur}，请升级该插件。"),
    ):
        bound = str(getattr(manifest, attr, "") or "").strip()
        if bound:
            try:
                if check_fn(cur_kt, parse_version(bound)):
                    errors.append(msg.format(b=bound, cur=cur_k))
            except ValueError as exc:
                errors.append(f"{attr} 无效：{exc}")

    req = tuple(getattr(manifest, "required_capabilities", ()) or ())
    opt = tuple(getattr(manifest, "optional_capabilities", ()) or ())
    miss_req = tuple(c for c in req if c not in caps)
    miss_opt = tuple(c for c in opt if c not in caps)
    granted = tuple(c for c in (*req, *opt) if c in caps)
    if miss_req:
        errors.append(f"当前内核缺少插件必需能力：{', '.join(miss_req)}，请升级 dev-lead。")
    if errors:
        return CompatibilityResult(
            status="incompatible", compatible=False, reasons=tuple(errors),
            missing_required=miss_req, missing_optional=miss_opt,
            unknown_fields=unk_f, unknown_contributes=unk_c, granted_capabilities=granted,
        )

    notes = tuple(
        n for cond, n in (
            (miss_opt, f"已跳过当前内核尚未支持的可选能力：{', '.join(miss_opt)}，核心能力正常运行。"),
            (unk_c, f"已跳过当前内核未识别的扩展点：{', '.join(unk_c)}，其余扩展点正常生效。"),
            (unk_f, f"已忽略清单中未识别的新字段：{', '.join(unk_f)}。"),
        ) if cond
    )
    return CompatibilityResult(
        status="enabled_degraded" if notes else "enabled", compatible=True, reasons=notes,
        missing_optional=miss_opt, unknown_fields=unk_f, unknown_contributes=unk_c, granted_capabilities=granted,
    )

PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,23}\.[a-z0-9][a-z0-9-]{1,47}$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")

VALID_RUNTIME_MODES: tuple[str, ...] = ("declarative", "inproc_python", "subprocess_stdio")
VALID_FAILURE_POLICIES: tuple[str, ...] = ("fail_open", "fail_closed")

KNOWN_TOP_LEVEL_FIELDS: frozenset[str] = frozenset({
    "manifestVersion", "id", "name", "version", "description", "author",
    "dataSchemaVersion", "compatibility", "runtime", "permissions",
    "activation", "contributes", "configSchema", "rules",
})
KNOWN_CONTRIBUTES_KEYS: frozenset[str] = frozenset({
    "harnesses", "gateRules", "intakeSources", "notifiers", "patrols", "cliCommands", "panelSlots", "syncBackends", "channels",
})
MAX_INPROC_TIMEOUT_MS = 5000
MAX_SUBPROCESS_TIMEOUT_MS = 60000
_HASH_IGNORED_PARTS: frozenset[str] = frozenset({"__pycache__", ".git"})
_HASH_IGNORED_NAMES: frozenset[str] = frozenset({".DS_Store"})
_HASH_IGNORED_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo")


class ManifestError(ValueError):
    """Raised when `dev-lead-plugin.json` violates structural or security rules."""


@dataclass(frozen=True)
class PluginManifest:
    """Normalized, tolerant representation of `dev-lead-plugin.json`."""

    manifest_version: int
    id: str
    name: str
    version: str
    description: str = ""
    author: str = ""
    data_schema_version: int = 1
    plugin_api_version: str = ""
    min_kernel_version: str = ""
    max_kernel_version: str = ""
    required_capabilities: tuple[str, ...] = field(default_factory=tuple)
    optional_capabilities: tuple[str, ...] = field(default_factory=tuple)
    runtime_mode: str = "declarative"
    runtime_entry: str = ""
    runtime_interpreter: str = ""
    runtime_timeout_ms: int = 50
    failure_policy: str = "fail_open"
    permissions: dict[str, list[str]] = field(default_factory=dict)
    pre_tool_filter: dict[str, Any] = field(default_factory=dict)
    contributes: dict[str, Any] = field(default_factory=dict)
    config_schema: dict[str, Any] = field(default_factory=dict)
    rules: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    unknown_fields: tuple[str, ...] = field(default_factory=tuple)
    unknown_contributes: tuple[str, ...] = field(default_factory=tuple)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_executable(self) -> bool:
        return self.runtime_mode != "declarative"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "manifestVersion": self.manifest_version, "id": self.id, "name": self.name,
            "version": self.version, "description": self.description, "author": self.author,
            "dataSchemaVersion": self.data_schema_version,
            "compatibility": {
                "pluginApiVersion": self.plugin_api_version,
                "minKernelVersion": self.min_kernel_version or None,
                "maxKernelVersion": self.max_kernel_version or None,
                "requiredCapabilities": list(self.required_capabilities),
                "optionalCapabilities": list(self.optional_capabilities),
            },
            "runtime": {
                "mode": self.runtime_mode, "entry": self.runtime_entry,
                "interpreter": self.runtime_interpreter, "timeoutMs": self.runtime_timeout_ms,
                "failurePolicy": self.failure_policy,
            },
            "permissions": {k: list(v) for k, v in self.permissions.items()},
            "preToolFilter": dict(self.pre_tool_filter), "contributes": dict(self.contributes),
            "configSchema": dict(self.config_schema), "unknownFields": list(self.unknown_fields),
            "unknownContributes": list(self.unknown_contributes),
        }
        if self.rules:
            out["rules"] = [dict(r) for r in self.rules]
        return out


def validate_plugin_id(plugin_id: Any) -> str | None:
    """Validate `<namespace>.<kebab-name>` plugin ID format."""
    if not isinstance(plugin_id, str) or not plugin_id.strip():
        return "插件 id 必须为非空字符串（格式：<namespace>.<kebab-name>，如 local.my-tool）"
    if not PLUGIN_ID_RE.match(plugin_id):
        return f"插件 id {plugin_id!r} 不符合规范：必须为小写 <namespace>.<kebab-name>（如 builtin.git-safety）"
    return None


def _as_str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise ManifestError(f"{field_name} 必须是非空字符串数组")
    return [x.strip() for x in value]


def _normalize_permissions(raw_perms: Any) -> dict[str, list[str]]:
    if raw_perms is None:
        return {}
    if not isinstance(raw_perms, dict):
        raise ManifestError("permissions 必须是 JSON 对象")
    out: dict[str, list[str]] = {}
    for category, items in raw_perms.items():
        if isinstance(category, str) and category.strip() and isinstance(items, list):
            out[category.strip()] = sorted({str(x).strip() for x in items if isinstance(x, str) and x.strip()})
    return out


def _normalize_pre_tool_filter(activation: Any) -> dict[str, Any]:
    if not isinstance(activation, dict):
        return {}
    raw_filter = activation.get("preToolFilter")
    if raw_filter is None:
        raw_filter = activation.get("pre_tool_filter")
    if raw_filter is None:
        return {}
    if not isinstance(raw_filter, dict):
        raise ManifestError("activation.preToolFilter 必须是 JSON 对象")
    out: dict[str, Any] = {}
    for key in ("toolClasses", "toolKinds", "toolNames", "pathGlobs"):
        if raw_filter.get(key) is not None:
            out[key] = _as_str_list(raw_filter[key], f"activation.preToolFilter.{key}")
    for regex_key in ("commandRegex", "textRegex"):
        if raw_filter.get(regex_key) is not None:
            pat = raw_filter[regex_key]
            if not isinstance(pat, str):
                raise ManifestError(f"activation.preToolFilter.{regex_key} 必须是字符串")
            try:
                re.compile(pat)
            except re.error as exc:
                raise ManifestError(f"activation.preToolFilter.{regex_key} 正则无效：{exc}") from exc
            out[regex_key] = pat
    return out


def _validate_rel_entry(entry: Any) -> str:
    if not isinstance(entry, str) or not entry.strip():
        raise ManifestError("可执行插件必须提供非空 runtime.entry 相对路径")
    cleaned = entry.strip().replace("\\", "/")
    if cleaned.startswith("/") or ".." in Path(cleaned).parts:
        raise ManifestError(f"runtime.entry ({entry!r}) 必须是插件目录内的安全相对路径")
    return cleaned


def _parse_runtime(raw: dict[str, Any], prefix: str) -> tuple[str, str, str, int, str]:
    runtime = raw.get("runtime") if raw.get("runtime") is not None else {"mode": "declarative"}
    if not isinstance(runtime, dict):
        raise ManifestError(f"{prefix}runtime 必须是 JSON 对象")
    mode = str(runtime.get("mode") or "declarative").strip()
    if mode not in VALID_RUNTIME_MODES:
        raise ManifestError(f"{prefix}runtime.mode ({mode!r}) 无效，可选值：{', '.join(VALID_RUNTIME_MODES)}")
    entry = _validate_rel_entry(runtime.get("entry")) if mode != "declarative" else str(runtime.get("entry") or "").strip()
    interpreter = str(runtime.get("interpreter") or "").strip()
    timeout_ms = runtime.get("timeoutMs", 15000 if mode == "subprocess_stdio" else 50)
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
        raise ManifestError(f"{prefix}runtime.timeoutMs 必须是正整数")
    max_timeout = MAX_SUBPROCESS_TIMEOUT_MS if mode == "subprocess_stdio" else MAX_INPROC_TIMEOUT_MS
    if timeout_ms > max_timeout:
        raise ManifestError(f"{prefix}runtime.timeoutMs ({timeout_ms}) 超过 {mode} 模式上限 {max_timeout}ms")
    policy = str(runtime.get("failurePolicy") or "fail_open").strip()
    if policy not in VALID_FAILURE_POLICIES:
        raise ManifestError(f"{prefix}runtime.failurePolicy ({policy!r}) 无效，可选值：fail_open / fail_closed")
    return mode, entry, interpreter, timeout_ms, policy


def parse_manifest(raw: Any, *, source_path: str | Path | None = None) -> PluginManifest:
    """Parse `dev-lead-plugin.json` tolerantly (ignoring unknown keys/contributes)."""
    prefix = f"{source_path}: " if source_path else ""
    if not isinstance(raw, dict):
        raise ManifestError(f"{prefix}清单顶层必须是 JSON 对象")
    m_ver = raw.get("manifestVersion")
    if isinstance(m_ver, bool) or not isinstance(m_ver, int) or m_ver < 1:
        raise ManifestError(f"{prefix}manifestVersion 必须是正整数（当前支持 v{MANIFEST_VERSION}）")
    plugin_id = raw.get("id")
    id_err = validate_plugin_id(plugin_id)
    if id_err:
        raise ManifestError(f"{prefix}{id_err}")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ManifestError(f"{prefix}name 不能为空")
    version = str(raw.get("version") or "").strip()
    if not SEMVER_RE.match(version):
        raise ManifestError(f"{prefix}version ({version!r}) 必须是合法 SemVer（例如 1.0.0）")

    unknown_fields = tuple(sorted(k for k in raw.keys() if k not in KNOWN_TOP_LEVEL_FIELDS))
    raw_contrib = raw.get("contributes") if isinstance(raw.get("contributes"), dict) else {}
    unknown_contrib = tuple(sorted(k for k in raw_contrib.keys() if k not in KNOWN_CONTRIBUTES_KEYS))
    known_contrib = {k: v for k, v in raw_contrib.items() if k in KNOWN_CONTRIBUTES_KEYS}

    if m_ver > MANIFEST_VERSION:
        return PluginManifest(
            manifest_version=m_ver, id=str(plugin_id), name=name, version=version,
            description=str(raw.get("description") or "").strip(),
            author=str(raw.get("author") or "").strip(),
            contributes=known_contrib, unknown_fields=unknown_fields,
            unknown_contributes=unknown_contrib, raw=dict(raw),
        )

    data_schema_ver = raw.get("dataSchemaVersion", 1)
    if isinstance(data_schema_ver, bool) or not isinstance(data_schema_ver, int) or data_schema_ver < 1:
        raise ManifestError(f"{prefix}dataSchemaVersion 必须是正整数")
    compat = raw.get("compatibility")
    if not isinstance(compat, dict):
        raise ManifestError(f"{prefix}缺少 compatibility 对象")
    api_spec = str(compat.get("pluginApiVersion") or "").strip()
    api_err = validate_api_version_spec(api_spec)
    if api_err:
        raise ManifestError(f"{prefix}{api_err}")

    min_k = str(compat.get("minKernelVersion") or "").strip()
    max_k = str(compat.get("maxKernelVersion") or "").strip()
    for label, val in (("minKernelVersion", min_k), ("maxKernelVersion", max_k)):
        if val:
            try:
                parse_version(val)
            except ValueError as exc:
                raise ManifestError(f"{prefix}compatibility.{label} 无效：{exc}") from exc

    mode, entry, interpreter, timeout_ms, policy = _parse_runtime(raw, prefix)
    config_schema = raw.get("configSchema") if raw.get("configSchema") is not None else {}
    if not isinstance(config_schema, dict):
        raise ManifestError(f"{prefix}configSchema 必须是 JSON 对象")
    raw_rules = raw.get("rules") if isinstance(raw.get("rules"), list) else []
    rules = tuple(r for r in raw_rules if isinstance(r, dict))

    return PluginManifest(
        manifest_version=m_ver, id=str(plugin_id), name=name, version=version,
        description=str(raw.get("description") or "").strip(),
        author=str(raw.get("author") or "").strip(),
        data_schema_version=data_schema_ver, plugin_api_version=api_spec,
        min_kernel_version=min_k, max_kernel_version=max_k,
        required_capabilities=tuple(_as_str_list(compat.get("requiredCapabilities"), "compatibility.requiredCapabilities")),
        optional_capabilities=tuple(_as_str_list(compat.get("optionalCapabilities"), "compatibility.optionalCapabilities")),
        runtime_mode=mode, runtime_entry=entry, runtime_interpreter=interpreter,
        runtime_timeout_ms=timeout_ms, failure_policy=policy,
        permissions=_normalize_permissions(raw.get("permissions")),
        pre_tool_filter=_normalize_pre_tool_filter(raw.get("activation")),
        contributes=known_contrib, config_schema=dict(config_schema), rules=rules,
        unknown_fields=unknown_fields, unknown_contributes=unknown_contrib, raw=dict(raw),
    )


def load_manifest(plugin_dir: str | Path) -> PluginManifest:
    """Read and parse `<plugin_dir>/dev-lead-plugin.json`."""
    manifest_path = Path(plugin_dir) / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise ManifestError(f"插件目录缺少清单文件：{manifest_path}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"解析清单文件失败 ({manifest_path})：{exc}") from exc
    return parse_manifest(data, source_path=manifest_path)


def _check_schema_value(val: Any, prop: dict[str, Any], path: str, errors: list[str]) -> None:
    expected = prop.get("type")
    type_ok = {
        "string": isinstance(val, str),
        "integer": isinstance(val, int) and not isinstance(val, bool),
        "number": isinstance(val, (int, float)) and not isinstance(val, bool),
        "boolean": isinstance(val, bool),
        "array": isinstance(val, list),
        "object": isinstance(val, dict),
    }
    if expected in type_ok and not type_ok[expected]:
        errors.append(f"{path} 类型应为 {expected}")
        return
    if expected == "string":
        if "minLength" in prop and len(val) < int(prop["minLength"]):
            errors.append(f"{path} 长度不能小于 {prop['minLength']}")
        if "maxLength" in prop and len(val) > int(prop["maxLength"]):
            errors.append(f"{path} 长度不能超过 {prop['maxLength']}")
    elif expected == "array" and isinstance(prop.get("items"), dict):
        for idx, item in enumerate(val):
            _check_schema_value(item, prop["items"], f"{path}[{idx}]", errors)
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if "minimum" in prop and val < prop["minimum"]:
            errors.append(f"{path} 不能小于 {prop['minimum']}")
        if "maximum" in prop and val > prop["maximum"]:
            errors.append(f"{path} 不能大于 {prop['maximum']}")
    if isinstance(prop.get("enum"), list) and val not in prop["enum"]:
        errors.append(f"{path} 取值必须在 {prop['enum']!r} 范围内")


def validate_config(config: dict[str, Any] | None, schema: dict[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    """Validate config against minimal stdlib JSON Schema subset; ignore unknown config keys."""
    if config is None:
        normalized: dict[str, Any] = {}
    elif isinstance(config, dict):
        normalized = dict(config)
    else:
        return {}, ["插件配置必须是 JSON 对象"]
    if not schema or not isinstance(schema, dict):
        return normalized, []

    errors: list[str] = []
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    for key, prop in props.items():
        if key not in normalized and isinstance(prop, dict) and "default" in prop:
            normalized[key] = prop["default"]
    for req_key in (schema.get("required") if isinstance(schema.get("required"), list) else []):
        if req_key not in normalized or normalized[req_key] is None:
            errors.append(f"缺少必填配置项：{req_key}")
    for key, val in normalized.items():
        if isinstance(props.get(key), dict):
            _check_schema_value(val, props[key], key, errors)
    return normalized, errors


def compute_plugin_tree_sha256(plugin_dir: str | Path) -> str:
    """Compute a deterministic SHA-256 fingerprint of all files in `plugin_dir`."""
    root = Path(plugin_dir).resolve()
    if not root.is_dir():
        raise ManifestError(f"插件目录不存在：{plugin_dir}")
    entries: list[tuple[str, Path]] = []
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part in _HASH_IGNORED_PARTS for part in rel.parts):
            continue
        if path.name in _HASH_IGNORED_NAMES or path.name.endswith(_HASH_IGNORED_SUFFIXES):
            continue
        if path.is_symlink():
            resolved = path.resolve()
            if not resolved.is_relative_to(root):
                raise ManifestError(f"插件目录含越界符号链接，已拒绝计算指纹：{rel.as_posix()}")
            if resolved.is_dir():
                continue
        if path.is_file():
            entries.append((rel.as_posix(), path))
    entries.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    for rel_posix, file_path in entries:
        data = file_path.read_bytes()
        digest.update(f"F:{rel_posix}:{len(data)}\0".encode("utf-8"))
        digest.update(data)
    return digest.hexdigest()


__all__ = [
    "CompatibilityResult", "KNOWN_CONTRIBUTES_KEYS", "KNOWN_TOP_LEVEL_FIELDS",
    "MANIFEST_FILENAME", "MANIFEST_VERSION", "MAX_INPROC_TIMEOUT_MS",
    "MAX_SUBPROCESS_TIMEOUT_MS", "ManifestError", "PLUGIN_API_VERSION",
    "PLUGIN_ID_RE", "PluginManifest", "SEMVER_RE", "SUPPORTED_CAPABILITIES",
    "VALID_FAILURE_POLICIES", "VALID_RUNTIME_MODES", "compute_plugin_tree_sha256",
    "evaluate_compatibility", "load_manifest", "parse_manifest", "parse_version",
    "validate_api_version_spec", "validate_config", "validate_plugin_id",
]
