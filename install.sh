#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${ANTIGRAVITY_CONFIG_DIR:-${HOME}/.gemini/config}"
SKILL_SRC="${SCRIPT_DIR}/skills/dev-lead"
SKILL_DST="${DEV_LEAD_SKILL_DIR:-${HOME}/.agents/skills/dev-lead}"
HOOK_SRC="${SCRIPT_DIR}/hooks/dev-lead-hook.py"
HOOKS_JSON="${CONFIG_DIR}/hooks.json"
PLUGIN_DST="${CONFIG_DIR}/plugins/dev-lead-panel"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required to install dev-lead." >&2
  exit 1
fi

echo "Installing dev-lead from ${SCRIPT_DIR} ..."

# 1. Link canonical Skill into ~/.agents/skills/dev-lead (and multi-client symlinks)
mkdir -p "$(dirname "${SKILL_DST}")"
if [ -L "${SKILL_DST}" ] || [ -e "${SKILL_DST}" ]; then
  rm -rf "${SKILL_DST}"
fi
ln -sfn "${SKILL_SRC}" "${SKILL_DST}"
echo "  [ok] Skill  -> ${SKILL_DST} -> ${SKILL_SRC}"

if [ -z "${DEV_LEAD_SKILL_DIR:-}" ]; then
  for tool_dir in "${HOME}/.claude" "${HOME}/.codebuddy" "${HOME}/.cursor" "${HOME}/.codex"; do
    skills_dir="${tool_dir}/skills"
    mkdir -p "${skills_dir}"
    link_path="${skills_dir}/dev-lead"
    if [ -d "${link_path}" ] && [ ! -L "${link_path}" ]; then
      rm -rf "${link_path}"
    fi
    ln -sfn "../../.agents/skills/dev-lead" "${link_path}"
    echo "  [ok] Link   -> ${link_path} -> ../../.agents/skills/dev-lead"
  done
  # Remove any stale duplicate copy under ~/.gemini/config/skills/dev-lead
  LEGACY_SKILL_DST="${CONFIG_DIR}/skills/dev-lead"
  if [ "${LEGACY_SKILL_DST}" != "${SKILL_DST}" ] && { [ -L "${LEGACY_SKILL_DST}" ] || [ -e "${LEGACY_SKILL_DST}" ]; }; then
    rm -rf "${LEGACY_SKILL_DST}"
  fi
fi

# 2. Register only the "dev-lead" key in hooks.json pointing directly to repo hook script
chmod +x "${HOOK_SRC}"
LEGACY_HOOK_DST="${CONFIG_DIR}/hooks/dev-lead-hook.py"
if [ "${LEGACY_HOOK_DST}" != "${HOOK_SRC}" ] && { [ -L "${LEGACY_HOOK_DST}" ] || [ -e "${LEGACY_HOOK_DST}" ]; }; then
  rm -f "${LEGACY_HOOK_DST}"
fi

python3 - "${HOOKS_JSON}" "${HOOK_SRC}" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

hooks_json = Path(sys.argv[1])
hook_cmd = sys.argv[2]

data = {}
if hooks_json.is_file():
    raw = hooks_json.read_text(encoding="utf-8").strip()
    if raw:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise SystemExit(f"Expected JSON object in {hooks_json}")
        data = parsed

data["dev-lead"] = {
    "PreInvocation": [
        {
            "type": "command",
            "command": hook_cmd,
            "timeout": 5,
        }
    ],
    "PreToolUse": [
        {
            "matcher": "*",
            "hooks": [
                {
                    "type": "command",
                    "command": hook_cmd,
                    "timeout": 5,
                }
            ],
        }
    ],
}

hooks_json.parent.mkdir(parents=True, exist_ok=True)
fd, tmp_name = tempfile.mkstemp(prefix=".hooks.json.", suffix=".tmp", dir=str(hooks_json.parent))
tmp_path = Path(tmp_name)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, hooks_json)
except Exception:
    tmp_path.unlink(missing_ok=True)
    raise
PY
echo "  [ok] Hook   -> ${HOOK_SRC} (registered in ${HOOKS_JSON})"

# 3. Install Antigravity Sidecar UI Plugin
mkdir -p "$(dirname "${PLUGIN_DST}")"
rm -rf "${PLUGIN_DST}"
cp -R "${SCRIPT_DIR}/plugins/dev-lead-panel" "${PLUGIN_DST}"
chmod +x "${PLUGIN_DST}/sidecars/panel/server.mjs"
echo "  [ok] Plugin -> ${PLUGIN_DST}"

echo ""
echo "Installation complete!"
echo "  - Start a Dev Lead instance in chat: /dev-lead <name>"
echo "  - Open the side panel in Antigravity Desktop App: [Dev Lead](sidecar://dev-lead-panel/panel/)"
echo "  - State files live in: \${DEV_LEAD_HOME:-~/.local/share/dev-lead}"
