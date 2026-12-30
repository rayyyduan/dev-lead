#!/usr/bin/env bash
set -euo pipefail

LINK_ALL_CLIENTS="${DEV_LEAD_LINK_ALL_CLIENTS:-0}"
LINK_PLUGIN="${DEV_LEAD_LINK_PLUGIN:-0}"
NATIVE_HOOK="${DEV_LEAD_NATIVE_HOOK:-0}"
NO_MCP="${DEV_LEAD_NO_MCP:-0}"
NO_RELOAD_SIDECAR="${DEV_LEAD_NO_RELOAD_SIDECAR:-0}"
FORCE_RELOAD_SIDECAR="${DEV_LEAD_FORCE_RELOAD_SIDECAR:-0}"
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
  --no-reload-sidecar
                    Skip sending SIGTERM to reload an active dev-lead-panel sidecar process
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
    --no-reload-sidecar)
      NO_RELOAD_SIDECAR=1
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

is_real_host_install_target() {
  python3 - "${HOME:-}" "${CONFIG_DIR}" "${DEV_LEAD_HOME_DIR}" <<'PY'
import os, pwd, sys

home_env, config_dir, dev_lead_home = sys.argv[1], sys.argv[2], sys.argv[3]
if not home_env or not config_dir or not dev_lead_home:
    sys.exit(1)
try:
    real_home = pwd.getpwuid(os.getuid()).pw_dir
except Exception:
    sys.exit(1)
if not real_home:
    sys.exit(1)


def norm(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))


real_home_norm = norm(real_home)
expected_cfg = norm(os.path.join(real_home_norm, ".gemini", "config"))
expected_dl = norm(os.path.join(real_home_norm, ".local", "share", "dev-lead"))
ok = (
    norm(home_env) == real_home_norm
    and norm(config_dir) == expected_cfg
    and norm(dev_lead_home) == expected_dl
)
sys.exit(0 if ok else 1)
PY
}

reload_panel_sidecar() {
  if [ "${NO_RELOAD_SIDECAR}" = "1" ]; then
    return 0
  fi
  # Only signal the host Sidecar when installing into the real OS user's default
  # Antigravity config and dev-lead home (unless explicitly forced for testing).
  if [ "${FORCE_RELOAD_SIDECAR}" != "1" ]; then
    if ! is_real_host_install_target; then
      return 0
    fi
  fi
  if ! command -v lsof >/dev/null 2>&1 || ! command -v ps >/dev/null 2>&1; then
    return 0
  fi

  local repo_panel_dir="${SCRIPT_DIR}/plugins/dev-lead-panel/sidecars/panel"
  local installed_panel_dir="${PLUGIN_DST}/sidecars/panel"
  local repo_panel_cwd=""
  local installed_panel_cwd=""
  local default_config_dir="${HOME}/.gemini/config"

  if [ -d "${repo_panel_dir}" ]; then
    repo_panel_cwd="$(cd "${repo_panel_dir}" 2>/dev/null && pwd -P || true)"
  fi
  if [ -d "${installed_panel_dir}" ]; then
    installed_panel_cwd="$(cd "${installed_panel_dir}" 2>/dev/null && pwd -P || true)"
  fi

  local -a target_cwds=()
  if [ -n "${installed_panel_cwd}" ]; then
    target_cwds+=("${installed_panel_cwd}")
  fi
  if [ -n "${repo_panel_cwd}" ]; then
    if [ "${CONFIG_DIR}" = "${default_config_dir}" ] || [ "${installed_panel_cwd}" = "${repo_panel_cwd}" ] || [ "${LINK_PLUGIN}" = "1" ]; then
      if [ "${installed_panel_cwd}" != "${repo_panel_cwd}" ]; then
        target_cwds+=("${repo_panel_cwd}")
      fi
    fi
  fi

  if [ "${#target_cwds[@]}" -eq 0 ]; then
    return 0
  fi

  local line pid args proc_cwd matched target reloaded=0
  while IFS= read -r line; do
    line="${line#"${line%%[![:space:]]*}"}"
    [ -z "${line}" ] && continue
    pid="${line%%[[:space:]]*}"
    args="${line#*"${pid}"}"
    args="${args#"${args%%[![:space:]]*}"}"
    case "${pid}" in
      ''|*[!0-9]*) continue ;;
    esac
    if [ "${pid}" = "$$" ] || [ "${pid}" = "${PPID:-0}" ]; then
      continue
    fi
    case "${args}" in
      *server.mjs*) ;;
      *) continue ;;
    esac
    if ! printf '%s\n' "${args}" | grep -Eq '(Antigravity Helper|(^|[[:space:]/])node)[[:space:]]+([^[:space:]]+[[:space:]]+)*([^[:space:]]*/)?server\.mjs([[:space:]]|$)'; then
      continue
    fi
    proc_cwd="$(lsof -a -p "${pid}" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1 || true)"
    [ -z "${proc_cwd}" ] && continue
    matched=0
    for target in "${target_cwds[@]}"; do
      if [ "${proc_cwd}" = "${target}" ]; then
        matched=1
        break
      fi
    done
    if [ "${matched}" = "1" ]; then
      if kill -TERM "${pid}" 2>/dev/null; then
        reloaded=$((reloaded + 1))
      fi
    fi
  done < <(ps -eww -o pid=,args= 2>/dev/null || true)

  if [ "${reloaded}" -gt 0 ]; then
    echo "Reloaded dev-lead-panel sidecar (${reloaded} process(es) signaled via SIGTERM)."
  fi
  return 0
}

upgrade_legacy_launchd_plist() {
  [ "$(uname -s)" = "Darwin" ] || return 0
  if [ -z "${DEV_LEAD_LAUNCHD_DIR:-}" ]; then
    if ! is_real_host_install_target; then
      return 0
    fi
  fi
  local plist_path="${DEV_LEAD_LAUNCHD_DIR:-${HOME}/Library/LaunchAgents}/com.dev-lead.service.plist"
  [ -f "${plist_path}" ] || return 0
  if ! grep -Fq '<string>core.service</string>' "${plist_path}"; then
    return 0
  fi
  local service_sh="${SCRIPT_DIR}/scripts/dev-lead-service.sh"
  [ -f "${service_sh}" ] || return 0
  local launchd_label="com.dev-lead.service"
  local launchd_target="gui/$(id -u)/${launchd_label}"
  local is_loaded=0
  if command -v launchctl >/dev/null 2>&1; then
    if launchctl print "${launchd_target}" >/dev/null 2>&1 || launchctl list "${launchd_label}" >/dev/null 2>&1; then
      is_loaded=1
    fi
  fi
  echo "Detected legacy LaunchAgent plist (${plist_path} -> core.service); upgrading to hooks.service_runner..."
  if [ "${is_loaded}" = "1" ]; then
    if ! bash "${service_sh}" install-launchd --home "${DEV_LEAD_HOME_DIR}" --load; then
      echo "Warning: failed to auto-upgrade LaunchAgent plist; run './scripts/dev-lead-service.sh install-launchd --load' manually." >&2
    fi
  else
    if ! bash "${service_sh}" install-launchd --home "${DEV_LEAD_HOME_DIR}"; then
      echo "Warning: failed to auto-upgrade LaunchAgent plist; run './scripts/dev-lead-service.sh install-launchd' manually." >&2
    fi
  fi
  return 0
}

if [ -f "${INSTALLER_PY}" ]; then
  python3 "${INSTALLER_PY}" install \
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
  upgrade_legacy_launchd_plist
  reload_panel_sidecar
  exit 0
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

upgrade_legacy_launchd_plist
reload_panel_sidecar
