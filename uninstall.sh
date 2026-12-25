#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${ANTIGRAVITY_CONFIG_DIR:-${HOME}/.gemini/config}"
SKILL_DST="${DEV_LEAD_SKILL_DIR:-${HOME}/.agents/skills/dev-lead}"
CUSTOM_SKILL_DIR=0
if [ -n "${DEV_LEAD_SKILL_DIR:-}" ]; then
  CUSTOM_SKILL_DIR=1
fi
PLUGIN_DST="${CONFIG_DIR}/plugins/dev-lead-panel"
DEV_LEAD_HOME_DIR="${DEV_LEAD_HOME:-${HOME}/.local/share/dev-lead}"
INSTALLER_PY="${SCRIPT_DIR}/plugins/harnesses/installer.py"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required to uninstall dev-lead." >&2
  exit 1
fi

if [ -f "${INSTALLER_PY}" ]; then
  exec python3 "${INSTALLER_PY}" uninstall \
    --repo-dir "${SCRIPT_DIR}" \
    --home-dir "${HOME}" \
    --dev-lead-home "${DEV_LEAD_HOME_DIR}" \
    --config-dir "${CONFIG_DIR}" \
    --skill-dst "${SKILL_DST}" \
    --custom-skill-dir "${CUSTOM_SKILL_DIR}"
fi

# Minimal fallback when uninstall.sh runs inside a stripped sandbox without plugins/harnesses/.
if [ -e "${SKILL_DST}" ] || [ -L "${SKILL_DST}" ]; then
  rm -rf "${SKILL_DST}"
fi
if [ -e "${PLUGIN_DST}" ] || [ -L "${PLUGIN_DST}" ]; then
  rm -rf "${PLUGIN_DST}"
fi
echo "Uninstall complete. Your state data under \${DEV_LEAD_HOME:-~/.local/share/dev-lead} was preserved."
