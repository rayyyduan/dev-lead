#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${ANTIGRAVITY_CONFIG_DIR:-${HOME}/.gemini/config}"
SKILL_DST="${DEV_LEAD_SKILL_DIR:-${CONFIG_DIR}/skills/dev-lead}"
HOOKS_DIR="${CONFIG_DIR}/hooks"
HOOK_DST="${HOOKS_DIR}/dev-lead-hook.py"
HOOKS_JSON="${CONFIG_DIR}/hooks.json"
PLUGIN_DST="${CONFIG_DIR}/plugins/dev-lead-panel"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required to install dev-lead." >&2
  exit 1
fi

echo "Installing dev-lead from ${SCRIPT_DIR} ..."

# 1. Install Skill
mkdir -p "$(dirname "${SKILL_DST}")"
rm -rf "${SKILL_DST}"
cp -R "${SCRIPT_DIR}/skills/dev-lead" "${SKILL_DST}"
echo "  [ok] Skill  -> ${SKILL_DST}"

# 2. Install Hook script and register only the "dev-lead" key in hooks.json
mkdir -p "${HOOKS_DIR}"
cp "${SCRIPT_DIR}/hooks/dev-lead-hook.py" "${HOOK_DST}"
chmod +x "${HOOK_DST}"

python3 - "${HOOKS_JSON}" "${HOOK_DST}" <<'PY'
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
echo "  [ok] Hook   -> ${HOOK_DST} (registered in ${HOOKS_JSON})"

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
