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

cli_status() {
  if [ -n "${SOCKET_PATH}" ]; then
    "${PYTHON_BIN}" "${REPO_DIR}/core/cli.py" --home "${DEV_LEAD_HOME_DIR}" service status --socket "${SOCKET_PATH}"
  else
    "${PYTHON_BIN}" "${REPO_DIR}/core/cli.py" --home "${DEV_LEAD_HOME_DIR}" service status
  fi
}

is_running() {
  local out
  out="$(cli_status 2>/dev/null || true)"
  printf '%s' "${out}" | grep -q '"running": true'
}

cmd_start() {
  if is_running; then
    echo "dev-lead-service is already running (${EFF_SOCKET})"
    cli_status
    return 0
  fi

  (umask 077 && : > "${LOG_FILE}")
  if [ -n "${SOCKET_PATH}" ]; then
    nohup env DEV_LEAD_HOME="${DEV_LEAD_HOME_DIR}" DEV_LEAD_SOCKET="${SOCKET_PATH}" PYTHONPATH="${REPO_DIR}" \
      "${PYTHON_BIN}" -m core.service --home "${DEV_LEAD_HOME_DIR}" --socket "${SOCKET_PATH}" \
      >>"${LOG_FILE}" 2>&1 </dev/null &
  else
    nohup env DEV_LEAD_HOME="${DEV_LEAD_HOME_DIR}" PYTHONPATH="${REPO_DIR}" \
      "${PYTHON_BIN}" -m core.service --home "${DEV_LEAD_HOME_DIR}" \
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
  if [ -n "${SOCKET_PATH}" ]; then
    "${PYTHON_BIN}" "${REPO_DIR}/core/cli.py" --home "${DEV_LEAD_HOME_DIR}" service stop --socket "${SOCKET_PATH}"
  else
    "${PYTHON_BIN}" "${REPO_DIR}/core/cli.py" --home "${DEV_LEAD_HOME_DIR}" service stop
  fi
}

cmd_install_launchd() {
  local agents_dir="${DEV_LEAD_LAUNCHD_DIR:-${HOME}/Library/LaunchAgents}"
  local plist_path="${agents_dir}/com.dev-lead.service.plist"
  local py_abs
  py_abs="$(command -v "${PYTHON_BIN}")"
  mkdir -p "${agents_dir}"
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
    <string>core.service</string>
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
    launchctl unload "${plist_path}" >/dev/null 2>&1 || true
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
ExecStart=${py_abs} -m core.service --home ${DEV_LEAD_HOME_DIR}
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
    cmd_stop >/dev/null 2>&1 || true
    cmd_start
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
