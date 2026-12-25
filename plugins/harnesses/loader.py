"""Dynamic manifest discovery and cached module loader for Harness plugins.

Reads `dev-lead-plugin.json` manifests from `plugins/builtin/` (and optional
user layer `$DEV_LEAD_HOME/plugins/`) using Python 3.12 stdlib only.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

from .base import HarnessPlugin

MANIFEST_FILENAME = "dev-lead-plugin.json"
BUILTIN_PLUGINS_DIR = Path(__file__).resolve().parent.parent / "builtin"
BUILTIN_NAMESPACE_PREFIX = "builtin."
_IGNORED_DIRS = frozenset({".staging", ".backup", "__pycache__", ".git"})

_SIBLING_CONTRIB_CACHE: dict[Path, dict[str, Any]] = {}


def _safe_module_key(plugin_id: str, entry_path: Path) -> str:
    raw = plugin_id.strip() if plugin_id.strip() else entry_path.parent.name
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", raw)
    return f"dev_lead_ext.{cleaned}"


def _read_manifest_json(plugin_dir: Path) -> dict[str, Any] | None:
    manifest_path = plugin_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    if not isinstance(raw.get("id"), str) or not raw["id"].strip():
        return None
    return raw


def _extract_contribs(raw: dict[str, Any], plugin_dir: Path, layer: str) -> list[dict[str, Any]]:
    contributes = raw.get("contributes")
    if not isinstance(contributes, dict):
        return []
    harnesses = contributes.get("harnesses")
    if isinstance(harnesses, dict):
        items = [harnesses]
    elif isinstance(harnesses, list):
        items = [item for item in harnesses if isinstance(item, dict)]
    else:
        return []

    runtime = raw.get("runtime") if isinstance(raw.get("runtime"), dict) else {}
    plugin_id = str(raw.get("id") or "").strip()
    out: list[dict[str, Any]] = []
    for item in items:
        harness_id = str(item.get("harnessId") or item.get("id") or "").strip().lower()
        if not harness_id:
            continue
        aliases = [
            str(a).strip().lower()
            for a in (item.get("aliases") if isinstance(item.get("aliases"), list) else [])
            if isinstance(a, str) and a.strip()
        ]
        detect_priority = int(item.get("detectPriority", 50)) if isinstance(item.get("detectPriority"), int) else 50
        install_meta = dict(item.get("installMeta")) if isinstance(item.get("installMeta"), dict) else {}
        install_order = item.get("installOrder", install_meta.get("installOrder", detect_priority))
        install_order_int = int(install_order) if isinstance(install_order, int) else detect_priority
        out.append({
            "pluginId": plugin_id,
            "layer": layer,
            "pluginDir": str(plugin_dir.resolve()),
            "runtimeMode": str(runtime.get("mode") or "declarative").strip(),
            "runtimeEntry": str(runtime.get("entry") or "").strip(),
            "harnessId": harness_id,
            "aliases": aliases,
            "detectPriority": detect_priority,
            "installOrder": install_order_int,
            "badge": dict(item.get("badge")) if isinstance(item.get("badge"), dict) else {},
            "transportSpec": dict(item.get("transportSpec")) if isinstance(item.get("transportSpec"), dict) else {},
            "installMeta": install_meta,
            "hookConfigSpec": dict(item.get("hookConfigSpec")) if isinstance(item.get("hookConfigSpec"), dict) else {},
        })
    return out


def read_sibling_harness_contrib(entry_file: str | Path) -> dict[str, Any]:
    """Load the first `contributes.harnesses` entry from a plugin's sibling `dev-lead-plugin.json`."""
    plugin_dir = Path(entry_file).resolve().parent
    cached = _SIBLING_CONTRIB_CACHE.get(plugin_dir)
    if cached is not None:
        return dict(cached)
    raw = _read_manifest_json(plugin_dir)
    if raw is None:
        return {}
    contribs = _extract_contribs(raw, plugin_dir, "builtin")
    if not contribs:
        return {}
    _SIBLING_CONTRIB_CACHE[plugin_dir] = contribs[0]
    return dict(contribs[0])


def _scan_dir_for_harnesses(base_dir: Path, layer: str) -> list[dict[str, Any]]:
    if not base_dir.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for child in sorted(base_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.name in _IGNORED_DIRS or child.name.startswith("."):
            continue
        raw = _read_manifest_json(child)
        if raw is None:
            continue
        found.extend(_extract_contribs(raw, child, layer))
    return found


def discover_harness_manifests(
    *,
    builtin_dir: str | Path | None = None,
    home: str | Path | None = None,
    include_user: bool = True,
) -> list[dict[str, Any]]:
    """Discover harness plugin manifests from builtin layer and optional user `$DEV_LEAD_HOME/plugins`."""
    b_dir = Path(builtin_dir).expanduser().resolve() if builtin_dir else BUILTIN_PLUGINS_DIR.resolve()
    by_harness: dict[str, dict[str, Any]] = {}
    builtin_plugin_ids: set[str] = set()
    builtin_harnesses: set[str] = set()

    for contrib in _scan_dir_for_harnesses(b_dir, "builtin"):
        pid = contrib["pluginId"]
        hid = contrib["harnessId"]
        if hid in by_harness:
            continue
        builtin_plugin_ids.add(pid)
        builtin_harnesses.add(hid)
        by_harness[hid] = contrib

    if include_user and home is not None and str(home).strip():
        user_plugins_dir = (Path(home).expanduser().resolve() / "plugins").resolve()
        for contrib in _scan_dir_for_harnesses(user_plugins_dir, "user"):
            pid = contrib["pluginId"]
            hid = contrib["harnessId"]
            if pid in builtin_plugin_ids or pid.startswith(BUILTIN_NAMESPACE_PREFIX):
                continue
            if hid in builtin_harnesses or hid in by_harness:
                continue
            by_harness[hid] = contrib

    return sorted(by_harness.values(), key=lambda c: (int(c["detectPriority"]), c["harnessId"]))


def load_entry_symbol(plugin_dir: str | Path, entry_spec: str, plugin_id: str = "") -> Any:
    """Load `entry.py[:Symbol]` from `plugin_dir` into a stable `dev_lead_ext.*` module cache."""
    root = Path(plugin_dir).resolve()
    rel_part, _, symbol_name = str(entry_spec or "").partition(":")
    rel_clean = rel_part.strip().replace("\\", "/")
    if not rel_clean or rel_clean.startswith("/") or ".." in Path(rel_clean).parts:
        raise ValueError(f"非法插件入口路径：{entry_spec!r}")
    entry_path = (root / rel_clean).resolve()
    if not entry_path.is_relative_to(root) or not entry_path.is_file():
        raise FileNotFoundError(f"插件入口文件不存在：{entry_path}")

    mod_name = _safe_module_key(plugin_id, entry_path)
    existing_mod = sys.modules.get(mod_name)
    existing_file = getattr(existing_mod, "__file__", "") if existing_mod is not None else ""
    if existing_mod is not None and existing_file and Path(existing_file).resolve() == entry_path:
        module = existing_mod
    else:
        spec = importlib.util.spec_from_file_location(mod_name, entry_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载插件入口模块：{entry_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)

    if symbol_name.strip():
        target = getattr(module, symbol_name.strip(), None)
        if target is None:
            raise AttributeError(f"插件入口 {entry_path} 缺少符号：{symbol_name.strip()}")
        return target

    for attr in vars(module).values():
        if isinstance(attr, type) and issubclass(attr, HarnessPlugin) and attr is not HarnessPlugin:
            return attr
    raise AttributeError(f"插件入口 {entry_path} 未定义 HarnessPlugin 实现")


def instantiate_harness_from_contrib(contrib: dict[str, Any]) -> HarnessPlugin | None:
    """Instantiate a `HarnessPlugin` from a manifest contrib descriptor when `inproc_python`."""
    if contrib.get("runtimeMode") != "inproc_python" or not contrib.get("runtimeEntry"):
        return None
    symbol = load_entry_symbol(contrib["pluginDir"], contrib["runtimeEntry"], contrib.get("pluginId", ""))
    inst = symbol() if isinstance(symbol, type) and issubclass(symbol, HarnessPlugin) else symbol
    if callable(inst) and not isinstance(inst, HarnessPlugin):
        inst = inst()
    if not isinstance(inst, HarnessPlugin):
        raise TypeError(f"插件 {contrib.get('pluginId')!r} 入口未返回 HarnessPlugin 实例")
    inst._manifest_contrib = dict(contrib)
    if contrib.get("pluginId"):
        inst.plugin_id = str(contrib["pluginId"])
    if isinstance(contrib.get("installOrder"), int):
        inst.install_order = int(contrib["installOrder"])
    return inst


def load_builtin_harness_class(dir_name: str, symbol_name: str) -> type[HarnessPlugin]:
    """Load a builtin harness class using the shared `dev_lead_ext.*` module cache."""
    plugin_dir = BUILTIN_PLUGINS_DIR / dir_name
    raw = _read_manifest_json(plugin_dir)
    plugin_id = str(raw.get("id") or f"builtin.{dir_name}") if raw else f"builtin.{dir_name}"
    entry = str((raw.get("runtime") or {}).get("entry") or f"entry.py:{symbol_name}") if raw else f"entry.py:{symbol_name}"
    cls = load_entry_symbol(plugin_dir, entry, plugin_id)
    if not (isinstance(cls, type) and issubclass(cls, HarnessPlugin)):
        raise TypeError(f"{plugin_dir} 未导出合法 HarnessPlugin 类 {symbol_name}")
    return cls


__all__ = [
    "BUILTIN_PLUGINS_DIR",
    "MANIFEST_FILENAME",
    "discover_harness_manifests",
    "instantiate_harness_from_contrib",
    "load_builtin_harness_class",
    "load_entry_symbol",
    "read_sibling_harness_contrib",
]
