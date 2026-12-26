#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
HUB_DATA_DIR="${DEV_LEAD_HUB_DATA_DIR:-${HOME}/.local/share/dev-lead-hub}"
HUB_HOST="${DEV_LEAD_HUB_HOST:-127.0.0.1}"
HUB_PORT="${DEV_LEAD_HUB_PORT:-8765}"
HUB_TOKEN="${DEV_LEAD_HUB_TOKEN:-}"
PYTHON_BIN="${DEV_LEAD_PYTHON:-python3}"

usage() {
  cat <<'EOF'
Usage: ./scripts/dev-lead-hub.sh <command> [options]

Manage the private shared dev-lead coordination Hub (HTTP/SSE + SQLite WAL, zero LLM).

Commands:
  start             Start dev-lead-hub in the background and wait until healthy
  stop              Gracefully stop dev-lead-hub via PID file
  restart           Stop (if running) and start dev-lead-hub
  status            Print JSON health & cursor status of dev-lead-hub
  install-systemd   Write Linux systemd user unit (~/.config/systemd/user)

Options:
  --data-dir <dir>  Override Hub data directory (default: ~/.local/share/dev-lead-hub)
  --host <addr>     Bind host address (default: 127.0.0.1)
  --port <port>     Bind TCP port (default: 8765)
  --token <secret>  Override Bearer token (else read/auto-generate <data-dir>/.hub.token)
  --load            Also enable/start after install-systemd
  -h, --help        Show this help message
EOF
}

ACTION="${1:-}"
if [ -z "${ACTION}" ] || [ "${ACTION}" = "-h" ] || [ "${ACTION}" = "--help" ]; then
  usage
  exit 0
fi
shift

DO_LOAD=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --data-dir)
      shift
      HUB_DATA_DIR="$1"
      ;;
    --data-dir=*)
      HUB_DATA_DIR="${1#--data-dir=}"
      ;;
    --host)
      shift
      HUB_HOST="$1"
      ;;
    --host=*)
      HUB_HOST="${1#--host=}"
      ;;
    --port)
      shift
      HUB_PORT="$1"
      ;;
    --port=*)
      HUB_PORT="${1#--port=}"
      ;;
    --token)
      shift
      HUB_TOKEN="$1"
      ;;
    --token=*)
      HUB_TOKEN="${1#--token=}"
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
  echo "Error: ${PYTHON_BIN} is required to run dev-lead-hub." >&2
  exit 1
fi

mkdir -p "${HUB_DATA_DIR}"
LOG_FILE="${HUB_DATA_DIR}/.hub.log"
PID_FILE="${HUB_DATA_DIR}/.hub.pid"
TOKEN_FILE="${HUB_DATA_DIR}/.hub.token"
HUB_URL="http://${HUB_HOST}:${HUB_PORT}"

resolve_token() {
  if [ -n "${HUB_TOKEN}" ]; then
    printf '%s' "${HUB_TOKEN}"
    return 0
  fi
  if [ -f "${TOKEN_FILE}" ]; then
    tr -d '\r\n' < "${TOKEN_FILE}"
    return 0
  fi
  return 1
}

cli_status() {
  local tok
  tok="$(resolve_token || true)"
  if [ -z "${tok}" ]; then
    echo '{"ok": false, "running": false, "error": "hub token not initialized"}'
    return 1
  fi
  "${PYTHON_BIN}" "${REPO_DIR}/core/cli.py" hub status --hub-url "${HUB_URL}" --token "${tok}"
}

is_running() {
  local out
  out="$(cli_status 2>/dev/null || true)"
  printf '%s' "${out}" | grep -q '"ok": true'
}

cmd_start() {
  if is_running; then
    echo "dev-lead-hub is already running (${HUB_URL})"
    cli_status
    return 0
  fi

  (umask 077 && : > "${LOG_FILE}")
  if [ -n "${HUB_TOKEN}" ]; then
    nohup env DEV_LEAD_HUB_DATA_DIR="${HUB_DATA_DIR}" DEV_LEAD_HUB_TOKEN="${HUB_TOKEN}" PYTHONPATH="${REPO_DIR}" \
      "${PYTHON_BIN}" -m core.hub --data-dir "${HUB_DATA_DIR}" --host "${HUB_HOST}" --port "${HUB_PORT}" \
      >>"${LOG_FILE}" 2>&1 </dev/null &
  else
    nohup env DEV_LEAD_HUB_DATA_DIR="${HUB_DATA_DIR}" PYTHONPATH="${REPO_DIR}" \
      "${PYTHON_BIN}" -m core.hub --data-dir "${HUB_DATA_DIR}" --host "${HUB_HOST}" --port "${HUB_PORT}" \
      >>"${LOG_FILE}" 2>&1 </dev/null &
  fi
  local hub_pid=$!

  local i=0
  while [ "${i}" -lt 80 ]; do
    if ! kill -0 "${hub_pid}" 2>/dev/null; then
      echo "Error: dev-lead-hub exited prematurely. Log (${LOG_FILE}):" >&2
      tail -n 20 "${LOG_FILE}" >&2 || true
      exit 1
    fi
    if is_running; then
      echo "dev-lead-hub started (PID: ${hub_pid}, url: ${HUB_URL}, data_dir: ${HUB_DATA_DIR})"
      return 0
    fi
    sleep 0.05
    i=$((i + 1))
  done

  echo "Error: timed out waiting for dev-lead-hub at ${HUB_URL}" >&2
  tail -n 20 "${LOG_FILE}" >&2 || true
  exit 1
}

cmd_stop() {
  if [ ! -f "${PID_FILE}" ]; then
    echo '{"ok": true, "stopped": false, "reason": "not running"}'
    return 0
  fi
  local pid
  pid="$(tr -d '[:space:]' < "${PID_FILE}")"
  if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
    kill -TERM "${pid}" 2>/dev/null || true
    local i=0
    while [ "${i}" -lt 40 ]; do
      if ! kill -0 "${pid}" 2>/dev/null; then
        break
      fi
      sleep 0.05
      i=$((i + 1))
    done
    if kill -0 "${pid}" 2>/dev/null; then
      kill -KILL "${pid}" 2>/dev/null || true
    fi
    rm -f "${PID_FILE}"
    echo "{\"ok\": true, \"stopped\": true, \"pid\": ${pid}}"
    return 0
  fi
  rm -f "${PID_FILE}"
  echo '{"ok": true, "stopped": false, "reason": "stale pid cleaned"}'
}

cmd_install_systemd() {
  local unit_dir="${DEV_LEAD_SYSTEMD_DIR:-${HOME}/.config/systemd/user}"
  local unit_path="${unit_dir}/dev-lead-hub.service"
  local py_abs
  py_abs="$(command -v "${PYTHON_BIN}")"
  mkdir -p "${unit_dir}"
  cat > "${unit_path}" <<EOF
[Unit]
Description=dev-lead Private Shared Coordination Hub (HTTP/SSE)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${REPO_DIR}
Environment=DEV_LEAD_HUB_DATA_DIR=${HUB_DATA_DIR}
Environment=DEV_LEAD_HUB_HOST=${HUB_HOST}
Environment=DEV_LEAD_HUB_PORT=${HUB_PORT}
Environment=PYTHONPATH=${REPO_DIR}
Environment=PYTHONUTF8=1
ExecStart=${py_abs} -m core.hub --data-dir ${HUB_DATA_DIR} --host ${HUB_HOST} --port ${HUB_PORT}
Restart=on-failure
RestartSec=2

[Install]
WantedBy=default.target
EOF
  echo "systemd user unit written: ${unit_path}"
  if [ "${DO_LOAD}" = "1" ] && command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload
    systemctl --user enable --now dev-lead-hub.service
    echo "systemd user service enabled and started."
  else
    echo "To enable now: systemctl --user daemon-reload && systemctl --user enable --now dev-lead-hub.service"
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
  install-systemd)
    cmd_install_systemd
    ;;
  *)
    echo "Unknown command: ${ACTION}" >&2
    usage >&2
    exit 2
    ;;
esac
