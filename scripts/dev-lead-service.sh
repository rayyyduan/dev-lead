#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
DEV_LEAD_HOME_DIR="${DEV_LEAD_HOME:-${HOME}/.local/share/dev-lead}"
PYTHON_BIN="${DEV_LEAD_PYTHON:-python3}"

usage() {
  cat <<'EOF'
Usage: ./scripts/dev-lead-service.sh <command> [options]

Manage the local resident dev-lead UDS control plane (zero LLM, zero external deps).

Commands:
  start             Start dev-lead-service in the background and wait until healthy
  stop              Gracefully stop dev-lead-service and remove socket/pid
  restart           Stop (if running) and start dev-lead-service
  status            Print JSON health/latency status of dev-lead-service
  install-launchd   Write macOS LaunchAgent plist (~/.Library/LaunchAgents)
  install-systemd   Write Linux systemd user unit (~/.config/systemd/user)

Options:
  --home <dir>      Override DEV_LEAD_HOME (default: ~/.local/share/dev-lead)
  --socket <path>   Override Unix domain socket path
  --load            Also register/start after install-launchd or install-systemd
  -h, --help        Show this help message
EOF
}

ACTION="${1:-}"
if [ -z "${ACTION}" ] || [ "${ACTION}" = "-h" ] || [ "${ACTION}" = "--help" ]; then
  usage
  exit 0
fi
shift

SOCKET_PATH="${DEV_LEAD_SOCKET:-}"
DO_LOAD=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --home)
      shift
      DEV_LEAD_HOME_DIR="$1"
      ;;
    --home=*)
      DEV_LEAD_HOME_DIR="${1#--home=}"
      ;;
    --socket)
      shift
      SOCKET_PATH="$1"
      ;;
    --socket=*)
      SOCKET_PATH="${1#--socket=}"
      ;;
    --load)
      DO_LOAD=1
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

if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
  echo "Error: ${PYTHON_BIN} is required to run dev-lead-service." >&2
  exit 1
fi

mkdir -p "${DEV_LEAD_HOME_DIR}"
LOG_FILE="${DEV_LEAD_HOME_DIR}/.service.log"
PID_FILE="${DEV_LEAD_HOME_DIR}/.service.pid"
EFF_SOCKET="${SOCKET_PATH:-${DEV_LEAD_HOME_DIR}/dev-lead.sock}"
LAUNCHD_LABEL="com.dev-lead.service"
LAUNCHD_DOMAIN="gui/$(id -u)"
LAUNCHD_TARGET="${LAUNCHD_DOMAIN}/${LAUNCHD_LABEL}"
LAUNCHD_PLIST="${DEV_LEAD_LAUNCHD_DIR:-${HOME}/Library/LaunchAgents}/${LAUNCHD_LABEL}.plist"

canonical_path() {
  local target="$1"
  if [ -d "${target}" ]; then
    (cd "${target}" 2>/dev/null && pwd -P) || printf '%s' "${target}"
  else
    "${PYTHON_BIN}" -c 'import os, sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "${target}" 2>/dev/null || printf '%s' "${target}"
  fi
}

is_default_darwin_launchd_scope() {
  [ "$(uname -s)" = "Darwin" ] || return 1
  command -v launchctl >/dev/null 2>&1 || return 1
  [ -z "${SOCKET_PATH}" ] || return 1
  local default_home="${HOME}/.local/share/dev-lead"
  local norm_home norm_default
  norm_home="$(canonical_path "${DEV_LEAD_HOME_DIR}")"
  norm_default="$(canonical_path "${default_home}")"
  [ "${norm_home}" = "${norm_default}" ]
}

plist_uses_legacy_entry() {
  [ -f "${LAUNCHD_PLIST}" ] || return 1
  grep -Fq '<string>core.service</string>' "${LAUNCHD_PLIST}"
}

is_launchd_managed() {
  is_default_darwin_launchd_scope || return 1
  if launchctl print "${LAUNCHD_TARGET}" >/dev/null 2>&1; then
    return 0
  fi
  launchctl list "${LAUNCHD_LABEL}" >/dev/null 2>&1
}

stop_for_launchd_reload() {
  local plist_path="$1"
  local old_pid=""
  old_pid="$(running_pid)"
  if [ -z "${old_pid}" ] && [ -f "${PID_FILE}" ]; then
    old_pid="$(tr -dc '0-9' < "${PID_FILE}" 2>/dev/null || true)"
  fi
  if command -v launchctl >/dev/null 2>&1; then
    if ! launchctl bootout "${LAUNCHD_TARGET}" >/dev/null 2>&1; then
      if [ -f "${plist_path}" ]; then
        launchctl unload "${plist_path}" >/dev/null 2>&1 || true
      fi
    fi
  fi
  if [ -n "${old_pid}" ]; then
    wait_for_pid_exit "${old_pid}" || true
  fi
  if is_running; then
    local still_pid=""
    still_pid="$(running_pid)"
    "${PYTHON_BIN}" "${REPO_DIR}/runtime/cli.py" --home "${DEV_LEAD_HOME_DIR}" service stop >/dev/null 2>&1 || true
    if [ -n "${still_pid}" ]; then
      wait_for_pid_exit "${still_pid}" || true
    fi
    if [ -n "${old_pid}" ] && [ "${old_pid}" != "${still_pid}" ]; then
      wait_for_pid_exit "${old_pid}" || true
    fi
  fi
}

upgrade_legacy_launchd_plist() {
  echo "Detected legacy LaunchAgent plist (${LAUNCHD_PLIST} -> core.service); upgrading to hooks.service_runner..."
  DO_LOAD=1 cmd_install_launchd
}

cli_status() {
  if [ -n "${SOCKET_PATH}" ]; then
    "${PYTHON_BIN}" "${REPO_DIR}/runtime/cli.py" --home "${DEV_LEAD_HOME_DIR}" service status --socket "${SOCKET_PATH}"
  else
    "${PYTHON_BIN}" "${REPO_DIR}/runtime/cli.py" --home "${DEV_LEAD_HOME_DIR}" service status
  fi
}

extract_pid_from_status() {
  local raw="$1"
  printf '%s\n' "${raw}" | sed -n 's/.*"pid":[[:space:]]*\([0-9][0-9]*\).*/\1/p' | head -n 1
}

running_pid() {
  local out
  out="$(cli_status 2>/dev/null || true)"
  if printf '%s' "${out}" | grep -q '"running": true'; then
    extract_pid_from_status "${out}"
  fi
}

is_running() {
  local out
  out="$(cli_status 2>/dev/null || true)"
  printf '%s' "${out}" | grep -q '"running": true'
}

wait_for_pid_exit() {
  local pid="$1"
  [ -n "${pid}" ] || return 0
  case "${pid}" in
    *[!0-9]*) return 0 ;;
  esac
  local i=0
  while [ "${i}" -lt 100 ]; do
    if ! kill -0 "${pid}" 2>/dev/null; then
      return 0
    fi
    sleep 0.05
    i=$((i + 1))
  done
  return 1
}

cmd_start() {
  if is_running; then
    echo "dev-lead-service is already running (${EFF_SOCKET})"
    cli_status
    return 0
  fi

  if is_default_darwin_launchd_scope && plist_uses_legacy_entry; then
    upgrade_legacy_launchd_plist
    local i=0 out="" new_pid=""
    while [ "${i}" -lt 120 ]; do
      out="$(cli_status 2>/dev/null || true)"
      if printf '%s' "${out}" | grep -q '"running": true'; then
        new_pid="$(extract_pid_from_status "${out}")"
        echo "dev-lead-service started via upgraded launchd plist (PID: ${new_pid:-unknown}, socket: ${EFF_SOCKET})"
        return 0
      fi
      sleep 0.05
      i=$((i + 1))
    done
    echo "Error: timed out waiting for upgraded launchd dev-lead-service at ${EFF_SOCKET}" >&2
    tail -n 20 "${LOG_FILE}" >&2 || true
    exit 1
  fi

  if is_launchd_managed; then
    launchctl kickstart "${LAUNCHD_TARGET}"
    local i=0 out="" new_pid=""
    while [ "${i}" -lt 120 ]; do
      out="$(cli_status 2>/dev/null || true)"
      if printf '%s' "${out}" | grep -q '"running": true'; then
        new_pid="$(extract_pid_from_status "${out}")"
        echo "dev-lead-service started via launchd (PID: ${new_pid:-unknown}, socket: ${EFF_SOCKET})"
        return 0
      fi
      sleep 0.05
      i=$((i + 1))
    done
    echo "Error: timed out waiting for launchd-managed dev-lead-service at ${EFF_SOCKET}" >&2
    tail -n 20 "${LOG_FILE}" >&2 || true
    exit 1
  fi

  (umask 077 && : > "${LOG_FILE}")
  if [ -n "${SOCKET_PATH}" ]; then
    nohup env DEV_LEAD_HOME="${DEV_LEAD_HOME_DIR}" DEV_LEAD_SOCKET="${SOCKET_PATH}" PYTHONPATH="${REPO_DIR}" \
      "${PYTHON_BIN}" -m hooks.service_runner --home "${DEV_LEAD_HOME_DIR}" --socket "${SOCKET_PATH}" \
      >>"${LOG_FILE}" 2>&1 </dev/null &
  else
    nohup env DEV_LEAD_HOME="${DEV_LEAD_HOME_DIR}" PYTHONPATH="${REPO_DIR}" \
      "${PYTHON_BIN}" -m hooks.service_runner --home "${DEV_LEAD_HOME_DIR}" \
      >>"${LOG_FILE}" 2>&1 </dev/null &
  fi
  local svc_pid=$!

  local i=0
  while [ "${i}" -lt 80 ]; do
    if ! kill -0 "${svc_pid}" 2>/dev/null; then
      echo "Error: dev-lead-service exited prematurely. Log (${LOG_FILE}):" >&2
      tail -n 20 "${LOG_FILE}" >&2 || true
      exit 1
    fi
    if is_running; then
      echo "dev-lead-service started (PID: ${svc_pid}, socket: ${EFF_SOCKET})"
      return 0
    fi
    sleep 0.05
    i=$((i + 1))
  done

  echo "Error: timed out waiting for dev-lead-service at ${EFF_SOCKET}" >&2
  tail -n 20 "${LOG_FILE}" >&2 || true
  exit 1
}

cmd_stop() {
  if is_launchd_managed; then
    local old_pid=""
    old_pid="$(running_pid)"
    if ! launchctl bootout "${LAUNCHD_TARGET}" >/dev/null 2>&1; then
      if [ -f "${LAUNCHD_PLIST}" ]; then
        launchctl unload "${LAUNCHD_PLIST}" >/dev/null 2>&1 || true
      fi
    fi
    if [ -n "${old_pid}" ]; then
      wait_for_pid_exit "${old_pid}" || true
    fi
    if is_running; then
      "${PYTHON_BIN}" "${REPO_DIR}/runtime/cli.py" --home "${DEV_LEAD_HOME_DIR}" service stop >/dev/null 2>&1 || true
      if [ -n "${old_pid}" ]; then
        wait_for_pid_exit "${old_pid}" || true
      fi
    fi
    echo "dev-lead-service stopped via launchd (${LAUNCHD_TARGET})"
    return 0
  fi

  local old_pid="" fallback_pid="" stop_out=""
  old_pid="$(running_pid)"
  if [ -z "${old_pid}" ] && [ -f "${PID_FILE}" ]; then
    fallback_pid="$(tr -dc '0-9' < "${PID_FILE}" 2>/dev/null || true)"
  fi
  if [ -n "${SOCKET_PATH}" ]; then
    stop_out="$("${PYTHON_BIN}" "${REPO_DIR}/runtime/cli.py" --home "${DEV_LEAD_HOME_DIR}" service stop --socket "${SOCKET_PATH}")"
  else
    stop_out="$("${PYTHON_BIN}" "${REPO_DIR}/runtime/cli.py" --home "${DEV_LEAD_HOME_DIR}" service stop)"
  fi
  printf '%s\n' "${stop_out}"
  if [ -n "${old_pid}" ]; then
    wait_for_pid_exit "${old_pid}" || true
  elif [ -n "${fallback_pid}" ] && printf '%s' "${stop_out}" | grep -q '"stopped": true'; then
    wait_for_pid_exit "${fallback_pid}" || true
  fi
}

cmd_restart() {
  if is_default_darwin_launchd_scope && plist_uses_legacy_entry; then
    local old_pid=""
    old_pid="$(running_pid)"
    upgrade_legacy_launchd_plist
    local i=0 out="" new_pid=""
    while [ "${i}" -lt 120 ]; do
      out="$(cli_status 2>/dev/null || true)"
      if printf '%s' "${out}" | grep -q '"running": true'; then
        new_pid="$(extract_pid_from_status "${out}")"
        if [ -z "${old_pid}" ] || { [ -n "${new_pid}" ] && [ "${new_pid}" != "${old_pid}" ]; }; then
          echo "dev-lead-service restarted via upgraded launchd plist (PID: ${new_pid:-unknown}, socket: ${EFF_SOCKET})"
          return 0
        fi
      fi
      sleep 0.05
      i=$((i + 1))
    done
    echo "Error: timed out waiting for upgraded launchd dev-lead-service restart at ${EFF_SOCKET}" >&2
    tail -n 20 "${LOG_FILE}" >&2 || true
    exit 1
  fi

  if is_launchd_managed; then
    local old_pid=""
    old_pid="$(running_pid)"
    launchctl kickstart -k "${LAUNCHD_TARGET}"
    local i=0 out="" new_pid=""
    while [ "${i}" -lt 120 ]; do
      out="$(cli_status 2>/dev/null || true)"
      if printf '%s' "${out}" | grep -q '"running": true'; then
        new_pid="$(extract_pid_from_status "${out}")"
        if [ -z "${old_pid}" ] || { [ -n "${new_pid}" ] && [ "${new_pid}" != "${old_pid}" ]; }; then
          echo "dev-lead-service restarted via launchd (PID: ${new_pid:-unknown}, socket: ${EFF_SOCKET})"
          return 0
        fi
      fi
      sleep 0.05
      i=$((i + 1))
    done
    echo "Error: timed out waiting for launchd-managed dev-lead-service restart at ${EFF_SOCKET}" >&2
    tail -n 20 "${LOG_FILE}" >&2 || true
    exit 1
  fi

  cmd_stop >/dev/null 2>&1 || true
  cmd_start
}

cmd_install_launchd() {
  local agents_dir="${DEV_LEAD_LAUNCHD_DIR:-${HOME}/Library/LaunchAgents}"
  local plist_path="${agents_dir}/com.dev-lead.service.plist"
  local py_abs
  py_abs="$(command -v "${PYTHON_BIN}")"
  mkdir -p "${agents_dir}"
  if [ "${DO_LOAD}" = "1" ]; then
    stop_for_launchd_reload "${plist_path}"
  fi
  cat > "${plist_path}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.dev-lead.service</string>
  <key>ProgramArguments</key>
  <array>
    <string>${py_abs}</string>
    <string>-m</string>
    <string>hooks.service_runner</string>
    <string>--home</string>
    <string>${DEV_LEAD_HOME_DIR}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${REPO_DIR}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>DEV_LEAD_HOME</key>
    <string>${DEV_LEAD_HOME_DIR}</string>
    <key>PYTHONPATH</key>
    <string>${REPO_DIR}</string>
    <key>PYTHONUTF8</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>StandardOutPath</key>
  <string>${LOG_FILE}</string>
  <key>StandardErrorPath</key>
  <string>${LOG_FILE}</string>
</dict>
</plist>
EOF
  echo "LaunchAgent plist written: ${plist_path}"
  if [ "${DO_LOAD}" = "1" ] && command -v launchctl >/dev/null 2>&1; then
    launchctl load -w "${plist_path}"
    echo "LaunchAgent loaded."
  else
    echo "To load now: launchctl load -w \"${plist_path}\""
  fi
}

cmd_install_systemd() {
  local unit_dir="${DEV_LEAD_SYSTEMD_DIR:-${HOME}/.config/systemd/user}"
  local unit_path="${unit_dir}/dev-lead-service.service"
  local py_abs
  py_abs="$(command -v "${PYTHON_BIN}")"
  mkdir -p "${unit_dir}"
  cat > "${unit_path}" <<EOF
[Unit]
Description=dev-lead Local UDS Control Plane Service
After=default.target

[Service]
Type=simple
WorkingDirectory=${REPO_DIR}
Environment=DEV_LEAD_HOME=${DEV_LEAD_HOME_DIR}
Environment=PYTHONPATH=${REPO_DIR}
Environment=PYTHONUTF8=1
ExecStart=${py_abs} -m hooks.service_runner --home ${DEV_LEAD_HOME_DIR}
Restart=on-failure
RestartSec=2

[Install]
WantedBy=default.target
EOF
  echo "systemd user unit written: ${unit_path}"
  if [ "${DO_LOAD}" = "1" ] && command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload
    systemctl --user enable --now dev-lead-service.service
    echo "systemd user service enabled and started."
  else
    echo "To enable now: systemctl --user daemon-reload && systemctl --user enable --now dev-lead-service.service"
  fi
}

case "${ACTION}" in
  start)
    cmd_start
    ;;
  stop)
    cmd_stop
    ;;
  restart)
    cmd_restart
    ;;
  status)
    cli_status
    ;;
  install-launchd)
    cmd_install_launchd
    ;;
  install-systemd)
    cmd_install_systemd
    ;;
  *)
    echo "Unknown command: ${ACTION}" >&2
    usage >&2
    exit 2
    ;;
esac
