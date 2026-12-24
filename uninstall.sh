#!/usr/bin/env bash
set -euo pipefail

CONFIG_DIR="${ANTIGRAVITY_CONFIG_DIR:-${HOME}/.gemini/config}"
SKILL_DST="${DEV_LEAD_SKILL_DIR:-${CONFIG_DIR}/skills/dev-lead}"
HOOK_DST="${CONFIG_DIR}/hooks/dev-lead-hook.py"
HOOKS_JSON="${CONFIG_DIR}/hooks.json"
PLUGIN_DST="${CONFIG_DIR}/plugins/dev-lead-panel"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required to uninstall dev-lead." >&2
  exit 1
fi

echo "Uninstalling dev-lead ..."

# 1. Remove Skill
if [ -e "${SKILL_DST}" ] || [ -L "${SKILL_DST}" ]; then
  rm -rf "${SKILL_DST}"
  echo "  [removed] Skill  ${SKILL_DST}"
else
  echo "  [skip]    Skill  not installed"
fi

# 2. Remove Hook script and ONLY the "dev-lead" key from hooks.json
if [ -e "${HOOK_DST}" ] || [ -L "${HOOK_DST}" ]; then
  rm -f "${HOOK_DST}"
  echo "  [removed] Hook   ${HOOK_DST}"
else
  echo "  [skip]    Hook   script not installed"
fi

if [ -f "${HOOKS_JSON}" ]; then
  python3 - "${HOOKS_JSON}" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

hooks_json = Path(sys.argv[1])
raw = hooks_json.read_text(encoding="utf-8").strip()
if not raw:
    raise SystemExit(0)

data = json.loads(raw)
if not isinstance(data, dict):
    raise SystemExit(f"Expected JSON object in {hooks_json}")

if "dev-lead" not in data:
    raise SystemExit(0)

del data["dev-lead"]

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
  echo "  [updated] ${HOOKS_JSON} (removed \"dev-lead\" entry only)"
fi

# 3. Remove Antigravity Sidecar UI Plugin
if [ -e "${PLUGIN_DST}" ] || [ -L "${PLUGIN_DST}" ]; then
  rm -rf "${PLUGIN_DST}"
  echo "  [removed] Plugin ${PLUGIN_DST}"
else
  echo "  [skip]    Plugin not installed"
fi

echo ""
echo "Uninstall complete. Your state data under \${DEV_LEAD_HOME:-~/.local/share/dev-lead} was preserved."
