#!/usr/bin/env bash
set -euo pipefail

LINK_ALL_CLIENTS="${DEV_LEAD_LINK_ALL_CLIENTS:-0}"
LINK_PLUGIN="${DEV_LEAD_LINK_PLUGIN:-0}"
HARNESS_SPEC="${DEV_LEAD_HARNESS:-auto}"

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --harness <list>  Comma-separated harnesses to install:
                    antigravity,claude,cursor,codex,auto,all (default: auto)
                    auto = always install Antigravity + ~/.agents/skills/dev-lead,
                    plus auto-detect existing ~/.claude, ~/.cursor, ~/.codex
  --all-clients     Install skills & hooks for all supported clients (antigravity,
                    claude, cursor, codex, plus ~/.codebuddy skill symlink) even if
                    their directories do not exist yet
  --link-plugin     Symlink plugins/dev-lead-panel instead of copying (handy for live repo dev)
  -h, --help        Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --harness)
      if [ "$#" -lt 2 ]; then
        echo "Error: --harness requires a value (e.g. antigravity,claude,cursor,codex)" >&2
        usage >&2
        exit 2
      fi
      shift
      HARNESS_SPEC="$1"
      ;;
    --harness=*)
      HARNESS_SPEC="${1#--harness=}"
      if [ -z "${HARNESS_SPEC}" ]; then
        echo "Error: --harness requires a non-empty value" >&2
        usage >&2
        exit 2
      fi
      ;;
    --all-clients)
      LINK_ALL_CLIENTS=1
      ;;
    --link-plugin)
      LINK_PLUGIN=1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${ANTIGRAVITY_CONFIG_DIR:-${HOME}/.gemini/config}"
SKILL_SRC="${SCRIPT_DIR}/skills/dev-lead"
SKILL_DST="${DEV_LEAD_SKILL_DIR:-${HOME}/.agents/skills/dev-lead}"
HOOK_SRC="${SCRIPT_DIR}/hooks/dev-lead-hook.py"
HOOKS_JSON="${CONFIG_DIR}/hooks.json"
PLUGIN_SRC="${SCRIPT_DIR}/plugins/dev-lead-panel"
PLUGIN_DST="${CONFIG_DIR}/plugins/dev-lead-panel"
PANEL_LAUNCHER="${SCRIPT_DIR}/scripts/dev-lead-panel.sh"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required to install dev-lead." >&2
  exit 1
fi

# Resolve effective harnesses from --harness and --all-clients
HARNESS_AUTO=0
WANT_ANTIGRAVITY=0
WANT_CLAUDE=0
WANT_CURSOR=0
WANT_CODEX=0

IFS=',' read -r -a _RAW_HARNESSES <<< "${HARNESS_SPEC}"
_PARSED_COUNT=0
for _raw in "${_RAW_HARNESSES[@]}"; do
  _item="$(printf '%s' "${_raw}" | tr '[:upper:]' '[:lower:]' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  if [ -z "${_item}" ]; then
    continue
  fi
  _PARSED_COUNT=$((_PARSED_COUNT + 1))
  case "${_item}" in
    auto)
      HARNESS_AUTO=1
      WANT_ANTIGRAVITY=1
      ;;
    all)
      WANT_ANTIGRAVITY=1
      WANT_CLAUDE=1
      WANT_CURSOR=1
      WANT_CODEX=1
      ;;
    antigravity|agy)
      WANT_ANTIGRAVITY=1
      ;;
    claude|claude-code|claude_code|claudecode)
      WANT_CLAUDE=1
      ;;
    cursor)
      WANT_CURSOR=1
      ;;
    codex|openai-codex)
      WANT_CODEX=1
      ;;
    *)
      echo "Error: Unknown harness '${_item}'. Supported: antigravity, claude, cursor, codex, auto, all" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ "${_PARSED_COUNT}" -eq 0 ]; then
  echo "Error: --harness must specify at least one harness." >&2
  usage >&2
  exit 2
fi

if [ "${HARNESS_AUTO}" = "1" ]; then
  if [ "${LINK_ALL_CLIENTS}" = "1" ] || [ -d "${HOME}/.claude" ]; then
    WANT_CLAUDE=1
  fi
  if [ "${LINK_ALL_CLIENTS}" = "1" ] || [ -d "${HOME}/.cursor" ]; then
    WANT_CURSOR=1
  fi
  if [ "${LINK_ALL_CLIENTS}" = "1" ] || [ -d "${HOME}/.codex" ]; then
    WANT_CODEX=1
  fi
fi

INSTALLED_HARNESSES=()
if [ "${WANT_ANTIGRAVITY}" = "1" ]; then
  INSTALLED_HARNESSES+=("antigravity")
fi
if [ "${WANT_CLAUDE}" = "1" ]; then
  INSTALLED_HARNESSES+=("claude")
fi
if [ "${WANT_CURSOR}" = "1" ]; then
  INSTALLED_HARNESSES+=("cursor")
fi
if [ "${WANT_CODEX}" = "1" ]; then
  INSTALLED_HARNESSES+=("codex")
fi
INSTALLED_HARNESSES_CSV="$(IFS=','; echo "${INSTALLED_HARNESSES[*]}")"

echo "Installing dev-lead from ${SCRIPT_DIR} (harnesses: ${INSTALLED_HARNESSES_CSV}) ..."

# 1. Link canonical Skill into ~/.agents/skills/dev-lead (and selected/detected client symlinks)
mkdir -p "$(dirname "${SKILL_DST}")"
if [ -L "${SKILL_DST}" ] || [ -e "${SKILL_DST}" ]; then
  rm -rf "${SKILL_DST}"
fi
ln -sfn "${SKILL_SRC}" "${SKILL_DST}"
echo "  [ok] Skill  -> ${SKILL_DST} -> ${SKILL_SRC}"

link_client_skill() {
  local tool_dir="$1"
  local skills_dir="${tool_dir}/skills"
  local link_path="${skills_dir}/dev-lead"
  mkdir -p "${skills_dir}"
  if [ -d "${link_path}" ] && [ ! -L "${link_path}" ]; then
    rm -rf "${link_path}"
  fi
  ln -sfn "../../.agents/skills/dev-lead" "${link_path}"
  echo "  [ok] Link   -> ${link_path} -> ../../.agents/skills/dev-lead"
}

if [ -z "${DEV_LEAD_SKILL_DIR:-}" ]; then
  if [ "${WANT_CLAUDE}" = "1" ]; then
    link_client_skill "${HOME}/.claude"
  else
    echo "  [skip] Link -> ${HOME}/.claude (not selected/detected)"
  fi

  if [ "${LINK_ALL_CLIENTS}" = "1" ] || { [ "${HARNESS_AUTO}" = "1" ] && [ -d "${HOME}/.codebuddy" ]; }; then
    link_client_skill "${HOME}/.codebuddy"
  else
    echo "  [skip] Link -> ${HOME}/.codebuddy (directory not found; pass --all-clients to force)"
  fi

  if [ "${WANT_CURSOR}" = "1" ]; then
    link_client_skill "${HOME}/.cursor"
  else
    echo "  [skip] Link -> ${HOME}/.cursor (not selected/detected)"
  fi

  if [ "${WANT_CODEX}" = "1" ]; then
    link_client_skill "${HOME}/.codex"
  else
    echo "  [skip] Link -> ${HOME}/.codex (not selected/detected)"
  fi

  # Remove any stale duplicate copy under ~/.gemini/config/skills/dev-lead
  if [ "${WANT_ANTIGRAVITY}" = "1" ]; then
    LEGACY_SKILL_DST="${CONFIG_DIR}/skills/dev-lead"
    if [ "${LEGACY_SKILL_DST}" != "${SKILL_DST}" ] && { [ -L "${LEGACY_SKILL_DST}" ] || [ -e "${LEGACY_SKILL_DST}" ]; }; then
      rm -rf "${LEGACY_SKILL_DST}"
    fi
  fi
fi

# 2. Register native Hooks non-destructively for every selected/detected harness
chmod +x "${HOOK_SRC}"
if [ -f "${PANEL_LAUNCHER}" ]; then
  chmod +x "${PANEL_LAUNCHER}"
fi

if [ "${WANT_ANTIGRAVITY}" = "1" ]; then
  LEGACY_HOOK_DST="${CONFIG_DIR}/hooks/dev-lead-hook.py"
  if [ "${LEGACY_HOOK_DST}" != "${HOOK_SRC}" ] && { [ -L "${LEGACY_HOOK_DST}" ] || [ -e "${LEGACY_HOOK_DST}" ]; }; then
    rm -f "${LEGACY_HOOK_DST}"
  fi
fi

python3 - "${HOOK_SRC}" "${HOOKS_JSON}" "${HOME}" "${INSTALLED_HARNESSES_CSV}" "${SCRIPT_DIR}" <<'PY'
import json
import os
import shlex
import stat
import sys
import tempfile
from pathlib import Path

hook_src = sys.argv[1]
antigravity_hooks_json = Path(sys.argv[2])
home_dir = Path(sys.argv[3])
harnesses = [h.strip() for h in sys.argv[4].split(",") if h.strip()]
repo_dir = Path(sys.argv[5]).resolve()

DEV_LEAD_MARKER = "dev-lead-hook.py"

_get_plugin = None
if (repo_dir / "plugins" / "harnesses").is_dir():
    sys.path.insert(0, str(repo_dir))
    try:
        from plugins.harnesses import get_plugin as _get_plugin
    except Exception:
        _get_plugin = None


def is_dev_lead_cmd(value) -> bool:
    return isinstance(value, str) and DEV_LEAD_MARKER in value


def format_harness_cmd(harness: str) -> str:
    return f"{shlex.quote(hook_src)} --harness {harness}"


def get_spec(harness: str) -> dict:
    if _get_plugin is not None:
        return _get_plugin(harness).hook_config_spec(hook_src)
    # Fallback specs when install.sh runs inside a minimal stripped sandbox.
    if harness == "antigravity":
        return {
            "format": "keyed_object",
            "root_key": "dev-lead",
            "events": {
                "PreInvocation": [{"type": "command", "command": hook_src, "timeout": 5}],
                "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": hook_src, "timeout": 5}]}],
            },
        }
    cmd = format_harness_cmd(harness)
    if harness == "claude":
        leaf = {"type": "command", "command": cmd, "timeout": 5}
        return {
            "format": "settings_hooks_array",
            "events": {
                "UserPromptSubmit": [{"hooks": [dict(leaf)]}],
                "SessionStart": [{"matcher": "compact", "hooks": [dict(leaf)]}],
                "PreToolUse": [{"matcher": "*", "hooks": [dict(leaf)]}],
            },
        }
    if harness == "cursor":
        return {
            "format": "versioned_hooks_array",
            "version": 1,
            "events": {
                "beforeSubmitPrompt": [{"command": cmd}],
                "preToolUse": [{"command": cmd}],
            },
        }
    leaf = {"type": "command", "command": cmd, "timeout": 5}
    return {
        "format": "keyed_object",
        "root_key": "dev-lead",
        "events": {
            "UserPromptSubmit": [dict(leaf)],
            "SessionStart": [{"matcher": "compact", "hooks": [dict(leaf)]}],
            "PreToolUse": [{"matcher": "*", "hooks": [dict(leaf)]}],
        },
    }


def load_json_dict(path: Path) -> dict:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise SystemExit(f"Expected JSON object in {path}")
    return parsed


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = None
    if path.is_file():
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


def _upsert_claude_event(hooks: dict, event_name: str, target_entry: dict, path: Path) -> None:
    existing = hooks.get(event_name)
    if existing is None:
        entries = []
    elif isinstance(existing, list):
        entries = existing
    else:
        raise SystemExit(f"Expected JSON array at hooks.{event_name} in {path}")

    new_entries = []
    replaced = False
    for item in entries:
        if isinstance(item, dict) and isinstance(item.get("hooks"), list):
            kept_sub = []
            had_dev_lead = False
            for sub in item["hooks"]:
                if isinstance(sub, dict) and is_dev_lead_cmd(sub.get("command")):
                    had_dev_lead = True
                else:
                    kept_sub.append(sub)
            if not had_dev_lead:
                new_entries.append(item)
            elif kept_sub:
                preserved = dict(item)
                preserved["hooks"] = kept_sub
                new_entries.append(preserved)
            else:
                if not replaced:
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


def install_harness(harness: str, path: Path) -> None:
    spec = get_spec(harness)
    fmt = spec.get("format")
    events = spec.get("events") or {}
    data = load_json_dict(path)

    if fmt == "keyed_object":
        root_key = str(spec.get("root_key") or "dev-lead")
        data[root_key] = events
    elif fmt == "settings_hooks_array":
        hooks = data.get("hooks")
        if hooks is None:
            hooks = {}
            data["hooks"] = hooks
        elif not isinstance(hooks, dict):
            raise SystemExit(f"Expected JSON object at 'hooks' in {path}")
        for event_name, target_list in events.items():
            for target_entry in target_list:
                _upsert_claude_event(hooks, event_name, dict(target_entry), path)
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


_PATHS = {
    "antigravity": antigravity_hooks_json,
    "claude": home_dir / ".claude" / "settings.json",
    "cursor": home_dir / ".cursor" / "hooks.json",
    "codex": home_dir / ".codex" / "hooks.json",
}
for h in harnesses:
    if h in _PATHS:
        install_harness(h, _PATHS[h])
PY

# 3. Install Antigravity Sidecar UI Plugin (only when Antigravity harness is selected)
if [ "${WANT_ANTIGRAVITY}" = "1" ]; then
  mkdir -p "$(dirname "${PLUGIN_DST}")"
  if [ -L "${PLUGIN_DST}" ] || [ -e "${PLUGIN_DST}" ]; then
    rm -rf "${PLUGIN_DST}"
  fi

  if [ "${LINK_PLUGIN}" = "1" ]; then
    chmod +x "${PLUGIN_SRC}/sidecars/panel/server.mjs"
    ln -sfn "${PLUGIN_SRC}" "${PLUGIN_DST}"
    echo "  [ok] Plugin -> ${PLUGIN_DST} -> ${PLUGIN_SRC} (symlinked)"
  else
    cp -R "${PLUGIN_SRC}" "${PLUGIN_DST}"
    chmod +x "${PLUGIN_DST}/sidecars/panel/server.mjs"
    echo "  [ok] Plugin -> ${PLUGIN_DST} (copied; re-run ./install.sh after git pull or pass --link-plugin)"
  fi
else
  echo "  [skip] Plugin -> Antigravity harness not selected"
fi

# 4. Record installation metadata atomically for auto-update & drift detection
DEV_LEAD_HOME_DIR="${DEV_LEAD_HOME:-${HOME}/.local/share/dev-lead}"
INSTALL_META_JSON="${DEV_LEAD_HOME_DIR}/.install-meta.json"
python3 - "${INSTALL_META_JSON}" "${SCRIPT_DIR}" "${CONFIG_DIR}" "${SKILL_DST}" "${LINK_ALL_CLIENTS}" "${LINK_PLUGIN}" "${INSTALLED_HARNESSES_CSV}" <<'PY'
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

meta_path = Path(sys.argv[1]).expanduser()
repo_dir = Path(sys.argv[2]).resolve()
config_dir = Path(os.path.abspath(os.path.expanduser(sys.argv[3])))
skill_dst = Path(os.path.abspath(os.path.expanduser(sys.argv[4])))
link_all_clients = sys.argv[5] == "1"
link_plugin = sys.argv[6] == "1"
harnesses = [h.strip() for h in sys.argv[7].split(",") if h.strip()]

installed_version = ""
plugin_json = repo_dir / "plugins" / "dev-lead-panel" / "plugin.json"
if plugin_json.is_file():
    try:
        parsed = json.loads(plugin_json.read_text(encoding="utf-8"))
        if isinstance(parsed, dict) and isinstance(parsed.get("version"), str):
            installed_version = parsed["version"].strip()
    except Exception:
        installed_version = ""

installed_commit = ""
try:
    top_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if top_proc.returncode == 0 and Path(top_proc.stdout.strip()).resolve() == repo_dir:
        head_proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if head_proc.returncode == 0:
            installed_commit = head_proc.stdout.strip()
except Exception:
    installed_commit = ""

meta = {
    "repoDir": str(repo_dir),
    "configDir": str(config_dir),
    "skillDst": str(skill_dst),
    "linkAllClients": link_all_clients,
    "linkPlugin": link_plugin,
    "harnesses": harnesses,
    "installedVersion": installed_version,
    "installedCommit": installed_commit,
    "installedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}

meta_path.parent.mkdir(parents=True, exist_ok=True)
fd, tmp_name = tempfile.mkstemp(prefix=".install-meta.json.", suffix=".tmp", dir=str(meta_path.parent))
tmp_path = Path(tmp_name)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, meta_path)
except Exception:
    tmp_path.unlink(missing_ok=True)
    raise
PY
echo "  [ok] Meta   -> ${INSTALL_META_JSON}"

echo ""
echo "Installation complete!"
echo "  - Start a Dev Lead instance in chat: /dev-lead <name>  (or /dev-lead --name <中文名>)"
if [ "${WANT_ANTIGRAVITY}" = "1" ]; then
  echo "  - Open the side panel in Antigravity Desktop App: [Dev Lead](sidecar://dev-lead-panel/panel/)"
fi
echo "  - Launch standalone browser panel (Claude Code / Cursor / Codex / CLI): ${PANEL_LAUNCHER} --open"
echo "  - State files live in: \${DEV_LEAD_HOME:-~/.local/share/dev-lead}"
