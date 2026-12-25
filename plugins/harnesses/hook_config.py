"""Non-destructive, idempotent JSON hook config installer/uninstaller helpers.

Driven purely by declarative `hookConfigSpec` from `dev-lead-plugin.json`.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from .base import render_hook_config_spec

DEV_LEAD_MARKER = "dev-lead-hook.py"


def expand_home(raw_path: str, home_dir: Path) -> Path:
    text = str(raw_path or "").strip()
    if text == "~":
        return home_dir
    if text.startswith(("~/", "~\\")):
        return home_dir / text[2:]
    return Path(text)


def is_dev_lead_cmd(value: Any) -> bool:
    return isinstance(value, str) and DEV_LEAD_MARKER in value


def load_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise SystemExit(f"Expected JSON object in {path}")
    return parsed


def atomic_write_json(path: Path, data: dict[str, Any], *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = mode
    if existing_mode is None and path.is_file():
        try:
            existing_mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            existing_mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if existing_mode is not None and hasattr(os, "fchmod"):
            os.fchmod(fd, existing_mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def resolve_config_path(contrib: dict[str, Any], home_dir: Path, config_dir: Path) -> Path:
    meta = contrib.get("installMeta") if isinstance(contrib.get("installMeta"), dict) else {}
    env_var = str(meta.get("configDirEnv") or "").strip()
    cfg_filename = str(meta.get("configFilename") or "").strip()
    if env_var and cfg_filename:
        override = os.environ.get(env_var, "").strip()
        if override:
            return expand_home(override, home_dir) / cfg_filename
        if meta.get("sidecarPlugin"):
            return config_dir / cfg_filename
    spec = contrib.get("hookConfigSpec") if isinstance(contrib.get("hookConfigSpec"), dict) else {}
    raw_cfg = str(spec.get("configPath") or spec.get("config_path") or "").strip()
    if not raw_cfg:
        raise SystemExit(f"Harness {contrib.get('harnessId')!r} manifest is missing hookConfigSpec.configPath")
    return expand_home(raw_cfg, home_dir)


def _upsert_settings_event(hooks: dict[str, Any], event_name: str, target_entry: dict[str, Any], path: Path) -> None:
    existing = hooks.get(event_name)
    if existing is None:
        entries: list[Any] = []
    elif isinstance(existing, list):
        entries = existing
    else:
        raise SystemExit(f"Expected JSON array at hooks.{event_name} in {path}")

    new_entries: list[Any] = []
    replaced = False
    for item in entries:
        if isinstance(item, dict) and isinstance(item.get("hooks"), list):
            kept_sub = []
            had_dl = False
            for sub in item["hooks"]:
                if isinstance(sub, dict) and is_dev_lead_cmd(sub.get("command")):
                    had_dl = True
                else:
                    kept_sub.append(sub)
            if not had_dl:
                new_entries.append(item)
            elif kept_sub:
                preserved = dict(item)
                preserved["hooks"] = kept_sub
                new_entries.append(preserved)
            elif not replaced:
                new_entries.append(target_entry)
                replaced = True
        elif isinstance(item, dict) and is_dev_lead_cmd(item.get("command")):
            if not replaced:
                new_entries.append(target_entry)
                replaced = True
        else:
            new_entries.append(item)

    if not replaced:
        new_entries.append(target_entry)
    hooks[event_name] = new_entries


def _contains_dev_lead_cmd(obj: Any) -> bool:
    if isinstance(obj, dict):
        if is_dev_lead_cmd(obj.get("command")):
            return True
        return any(_contains_dev_lead_cmd(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_dev_lead_cmd(item) for item in obj)
    return False


def _strip_legacy_dev_lead_key(data: dict[str, Any]) -> bool:
    legacy = data.get("dev-lead")
    if isinstance(legacy, dict) and _contains_dev_lead_cmd(legacy):
        del data["dev-lead"]
        return True
    return False


def install_hook_for_harness(contrib: dict[str, Any], hook_src: str, path: Path) -> None:
    harness = contrib["harnessId"]
    spec = render_hook_config_spec(contrib.get("hookConfigSpec") or {}, harness, hook_src)
    fmt = spec.get("format")
    events = spec.get("events") or {}
    data = load_json_dict(path) or {}

    if fmt == "keyed_object":
        root_key = str(spec.get("root_key") or "dev-lead")
        data[root_key] = events
    elif fmt == "settings_hooks_array":
        _strip_legacy_dev_lead_key(data)
        hooks = data.get("hooks")
        if hooks is None:
            hooks = {}
            data["hooks"] = hooks
        elif not isinstance(hooks, dict):
            raise SystemExit(f"Expected JSON object at 'hooks' in {path}")
        for event_name, target_list in events.items():
            for target_entry in target_list:
                _upsert_settings_event(hooks, event_name, dict(target_entry), path)
    elif fmt == "versioned_hooks_array":
        if "version" not in data:
            data["version"] = spec.get("version", 1)
        hooks = data.get("hooks")
        if hooks is None:
            hooks = {}
            data["hooks"] = hooks
        elif not isinstance(hooks, dict):
            raise SystemExit(f"Expected JSON object at 'hooks' in {path}")
        for event_name, target_list in events.items():
            existing = hooks.get(event_name)
            if existing is None:
                entries = []
            elif isinstance(existing, list):
                entries = existing
            else:
                raise SystemExit(f"Expected JSON array at hooks.{event_name} in {path}")
            target_entry = dict(target_list[0])
            new_entries = []
            replaced = False
            for item in entries:
                if isinstance(item, dict) and is_dev_lead_cmd(item.get("command")):
                    if not replaced:
                        new_entries.append(dict(target_entry))
                        replaced = True
                else:
                    new_entries.append(item)
            if not replaced:
                new_entries.append(dict(target_entry))
            hooks[event_name] = new_entries
    else:
        raise SystemExit(f"Unsupported hook config format {fmt!r} for {harness}")

    atomic_write_json(path, data)
    print(f"  [ok] Hook   -> {harness} ({path})")


def uninstall_hook_for_harness(contrib: dict[str, Any], path: Path) -> None:
    harness = contrib["harnessId"]
    spec = contrib.get("hookConfigSpec") if isinstance(contrib.get("hookConfigSpec"), dict) else {}
    fmt = str(spec.get("format") or "keyed_object")
    data = load_json_dict(path)
    if data is None:
        return

    if fmt == "keyed_object":
        root_key = str(spec.get("rootKey") or spec.get("root_key") or "dev-lead")
        if root_key not in data:
            return
        del data[root_key]
        atomic_write_json(path, data)
        print(f'  [updated] {harness} {path} (removed "{root_key}" entry only)')
        return

    changed = False
    if fmt == "settings_hooks_array" and _strip_legacy_dev_lead_key(data):
        changed = True

    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        for event_name, entries in list(hooks.items()):
            if not isinstance(entries, list):
                continue
            new_entries = []
            event_changed = False
            for item in entries:
                if fmt == "settings_hooks_array" and isinstance(item, dict) and isinstance(item.get("hooks"), list):
                    kept_sub = []
                    for sub in item["hooks"]:
                        if isinstance(sub, dict) and is_dev_lead_cmd(sub.get("command")):
                            event_changed = True
                        else:
                            kept_sub.append(sub)
                    if kept_sub:
                        if event_changed:
                            preserved = dict(item)
                            preserved["hooks"] = kept_sub
                            new_entries.append(preserved)
                        else:
                            new_entries.append(item)
                    elif not item["hooks"]:
                        new_entries.append(item)
                elif isinstance(item, dict) and is_dev_lead_cmd(item.get("command")):
                    event_changed = True
                else:
                    new_entries.append(item)
            if event_changed:
                changed = True
                if new_entries:
                    hooks[event_name] = new_entries
                else:
                    del hooks[event_name]

    if changed:
        atomic_write_json(path, data)
        print(f"  [updated] {harness} {path} (removed dev-lead-hook.py entries only)")


__all__ = [
    "atomic_write_json",
    "expand_home",
    "install_hook_for_harness",
    "is_dev_lead_cmd",
    "load_json_dict",
    "resolve_config_path",
    "uninstall_hook_for_harness",
]
