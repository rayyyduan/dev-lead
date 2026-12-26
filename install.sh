#!/usr/bin/env bash
set -euo pipefail

LINK_ALL_CLIENTS="${DEV_LEAD_LINK_ALL_CLIENTS:-0}"
LINK_PLUGIN="${DEV_LEAD_LINK_PLUGIN:-0}"
NATIVE_HOOK="${DEV_LEAD_NATIVE_HOOK:-0}"
NO_MCP="${DEV_LEAD_NO_MCP:-0}"
HARNESS_SPEC="${DEV_LEAD_HARNESS:-auto}"

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --harness <list>  Comma-separated harness plugin IDs/aliases to install, or
                    auto / all (default: auto). Discovered dynamically from
                    plugins/builtin/ and $DEV_LEAD_HOME/plugins/ manifests.
  --all-clients     Install skills & hooks for all discovered harness plugins
                    (plus ~/.codebuddy skill symlink) even if directories do
                    not exist yet
  --link-plugin     Symlink plugins/dev-lead-panel instead of copying (handy for live repo dev)
  --native-hook     Build and register the Go native hook binary ($DEV_LEAD_HOME/bin/dev-lead-hook)
                    for <=10ms UDS hot-path dispatch (falls back to Python when service is stopped)
  --no-mcp          Skip registering the local stdio MCP server ("dev-lead") in client MCP configs
  -h, --help        Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --harness)
      if [ "$#" -lt 2 ]; then
        echo "Error: --harness requires a value (e.g. auto, all, or comma-separated harness IDs)" >&2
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
    --native-hook)
      NATIVE_HOOK=1
      ;;
    --no-mcp)
      NO_MCP=1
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
CUSTOM_SKILL_DIR=0
if [ -n "${DEV_LEAD_SKILL_DIR:-}" ]; then
  CUSTOM_SKILL_DIR=1
fi
HOOK_SRC="${SCRIPT_DIR}/hooks/dev-lead-hook.py"
PLUGIN_SRC="${SCRIPT_DIR}/plugins/dev-lead-panel"
PLUGIN_DST="${CONFIG_DIR}/plugins/dev-lead-panel"
DEV_LEAD_HOME_DIR="${DEV_LEAD_HOME:-${HOME}/.local/share/dev-lead}"
INSTALLER_PY="${SCRIPT_DIR}/plugins/harnesses/installer.py"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required to install dev-lead." >&2
  exit 1
fi

if [ -f "${INSTALLER_PY}" ]; then
  exec python3 "${INSTALLER_PY}" install \
    --repo-dir "${SCRIPT_DIR}" \
    --home-dir "${HOME}" \
    --dev-lead-home "${DEV_LEAD_HOME_DIR}" \
    --config-dir "${CONFIG_DIR}" \
    --skill-dst "${SKILL_DST}" \
    --hook-src "${HOOK_SRC}" \
    --harness-spec "${HARNESS_SPEC}" \
    --link-all-clients "${LINK_ALL_CLIENTS}" \
    --link-plugin "${LINK_PLUGIN}" \
    --custom-skill-dir "${CUSTOM_SKILL_DIR}" \
    --native-hook "${NATIVE_HOOK}" \
    --no-mcp "${NO_MCP}"
fi

# Minimal fallback when install.sh runs inside a stripped test sandbox without plugins/harnesses/.
mkdir -p "$(dirname "${SKILL_DST}")"
rm -rf "${SKILL_DST}"
ln -sfn "${SKILL_SRC}" "${SKILL_DST}"

if [ "${CUSTOM_SKILL_DIR}" = "0" ] && [ "${LINK_ALL_CLIENTS}" = "1" ]; then
  for _extra in ".claude" ".codebuddy" ".cursor" ".codex"; do
    mkdir -p "${HOME}/${_extra}/skills"
    rm -rf "${HOME}/${_extra}/skills/dev-lead"
    ln -sfn "../../.agents/skills/dev-lead" "${HOME}/${_extra}/skills/dev-lead"
  done
fi

if [ -d "${PLUGIN_SRC}" ]; then
  mkdir -p "$(dirname "${PLUGIN_DST}")"
  rm -rf "${PLUGIN_DST}"
  if [ "${LINK_PLUGIN}" = "1" ]; then
    ln -sfn "${PLUGIN_SRC}" "${PLUGIN_DST}"
  else
    cp -R "${PLUGIN_SRC}" "${PLUGIN_DST}"
  fi
  [ -f "${PLUGIN_DST}/sidecars/panel/server.mjs" ] && chmod +x "${PLUGIN_DST}/sidecars/panel/server.mjs"
fi

python3 - "${DEV_LEAD_HOME_DIR}/.install-meta.json" "${SCRIPT_DIR}" "${CONFIG_DIR}" "${SKILL_DST}" "${LINK_ALL_CLIENTS}" "${LINK_PLUGIN}" <<'PY'
import json, os, subprocess, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path

meta_path, repo_dir = Path(sys.argv[1]).expanduser(), Path(sys.argv[2]).resolve()
config_dir = Path(os.path.abspath(os.path.expanduser(sys.argv[3])))
skill_dst = Path(os.path.abspath(os.path.expanduser(sys.argv[4])))
link_all, link_plugin = sys.argv[5] == "1", sys.argv[6] == "1"

ver, commit = "", ""
pj = repo_dir / "plugins" / "dev-lead-panel" / "plugin.json"
if pj.is_file():
    try:
        ver = str(json.loads(pj.read_text(encoding="utf-8")).get("version") or "").strip()
    except Exception:
        ver = ""
try:
    p = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5, check=False)
    if p.returncode == 0:
        commit = p.stdout.strip()
except Exception:
    commit = ""

meta = {
    "repoDir": str(repo_dir), "configDir": str(config_dir), "skillDst": str(skill_dst),
    "linkAllClients": link_all, "linkPlugin": link_plugin, "harnesses": ["antigravity"],
    "installedVersion": ver, "installedCommit": commit,
    "installedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
meta_path.parent.mkdir(parents=True, exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".install-meta.json.", suffix=".tmp", dir=str(meta_path.parent))
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, meta_path)
except Exception:
    Path(tmp).unlink(missing_ok=True)
    raise
PY
