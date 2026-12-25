#!/usr/bin/env bash
set -euo pipefail

CONFIG_DIR="${ANTIGRAVITY_CONFIG_DIR:-${HOME}/.gemini/config}"
SKILL_DST="${DEV_LEAD_SKILL_DIR:-${HOME}/.agents/skills/dev-lead}"
LEGACY_SKILL_DST="${CONFIG_DIR}/skills/dev-lead"
LEGACY_HOOK_DST="${CONFIG_DIR}/hooks/dev-lead-hook.py"
HOOKS_JSON="${CONFIG_DIR}/hooks.json"
PLUGIN_DST="${CONFIG_DIR}/plugins/dev-lead-panel"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required to uninstall dev-lead." >&2
  exit 1
fi

echo "Uninstalling dev-lead ..."

# 1. Remove Skill & multi-client symlinks
if [ -e "${SKILL_DST}" ] || [ -L "${SKILL_DST}" ]; then
  rm -rf "${SKILL_DST}"
  echo "  [removed] Skill  ${SKILL_DST}"
else
  echo "  [skip]    Skill  not installed"
fi

if [ -z "${DEV_LEAD_SKILL_DIR:-}" ]; then
  for tool_dir in "${HOME}/.claude" "${HOME}/.codebuddy" "${HOME}/.cursor" "${HOME}/.codex"; do
    link_path="${tool_dir}/skills/dev-lead"
    if [ -L "${link_path}" ]; then
      rm -f "${link_path}"
      echo "  [removed] Link   ${link_path}"
    fi
  done
  if [ "${LEGACY_SKILL_DST}" != "${SKILL_DST}" ] && { [ -e "${LEGACY_SKILL_DST}" ] || [ -L "${LEGACY_SKILL_DST}" ]; }; then
    rm -rf "${LEGACY_SKILL_DST}"
    echo "  [removed] Legacy ${LEGACY_SKILL_DST}"
  fi
fi

# 2. Remove legacy Hook copy (if any) and ONLY dev-lead hook entries across all harnesses
if [ -e "${LEGACY_HOOK_DST}" ] || [ -L "${LEGACY_HOOK_DST}" ]; then
  rm -f "${LEGACY_HOOK_DST}"
  echo "  [removed] Hook   ${LEGACY_HOOK_DST}"
fi

python3 - "${HOOKS_JSON}" "${HOME}" <<'PY'
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

antigravity_hooks_json = Path(sys.argv[1])
home_dir = Path(sys.argv[2])
DEV_LEAD_MARKER = "dev-lead-hook.py"


def is_dev_lead_cmd(value) -> bool:
    return isinstance(value, str) and DEV_LEAD_MARKER in value


def load_json_dict(path: Path) -> dict | None:
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise SystemExit(f"Expected JSON object in {path}")
    return parsed


def atomic_write_json(path: Path, data: dict) -> None:
    existing_mode = None
    try:
        existing_mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        existing_mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if existing_mode is not None:
            os.fchmod(fd, existing_mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def uninstall_keyed_hooks(path: Path, label: str) -> None:
    data = load_json_dict(path)
    if data is None or "dev-lead" not in data:
        return
    del data["dev-lead"]
    atomic_write_json(path, data)
    print(f'  [updated] {label} {path} (removed "dev-lead" entry only)')


def uninstall_claude(path: Path) -> None:
    data = load_json_dict(path)
    if data is None:
        return
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return

    changed = False
    for event_name, entries in list(hooks.items()):
        if not isinstance(entries, list):
            continue
        new_entries = []
        event_changed = False
        for item in entries:
            if isinstance(item, dict) and isinstance(item.get("hooks"), list):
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
                    # Preserve pre-existing empty group that did not contain dev-lead.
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
        print(f"  [updated] claude {path} (removed dev-lead-hook.py entries only)")


def uninstall_cursor(path: Path) -> None:
    data = load_json_dict(path)
    if data is None:
        return
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return

    changed = False
    for event_name, entries in list(hooks.items()):
        if not isinstance(entries, list):
            continue
        new_entries = [
            item
            for item in entries
            if not (isinstance(item, dict) and is_dev_lead_cmd(item.get("command")))
        ]
        if len(new_entries) != len(entries):
            changed = True
            if new_entries:
                hooks[event_name] = new_entries
            else:
                del hooks[event_name]

    if changed:
        atomic_write_json(path, data)
        print(f"  [updated] cursor {path} (removed dev-lead-hook.py entries only)")


uninstall_keyed_hooks(antigravity_hooks_json, "antigravity")
uninstall_claude(home_dir / ".claude" / "settings.json")
uninstall_cursor(home_dir / ".cursor" / "hooks.json")
uninstall_keyed_hooks(home_dir / ".codex" / "hooks.json", "codex")
PY

# 3. Remove Antigravity Sidecar UI Plugin
if [ -e "${PLUGIN_DST}" ] || [ -L "${PLUGIN_DST}" ]; then
  rm -rf "${PLUGIN_DST}"
  echo "  [removed] Plugin ${PLUGIN_DST}"
else
  echo "  [skip]    Plugin not installed"
fi

echo ""
echo "Uninstall complete. Your state data under \${DEV_LEAD_HOME:-~/.local/share/dev-lead} was preserved."
