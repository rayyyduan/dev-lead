#!/usr/bin/env bash
set -euo pipefail

PORT="${DEV_LEAD_PANEL_PORT:-${ANTIGRAVITY_SIDECAR_WEB_PORT:-0}}"
OPEN_BROWSER=0
PRINT_URL=0
BACKGROUND=0

usage() {
  cat <<'EOF'
Usage: ./scripts/dev-lead-panel.sh [options]

Launch the standalone Dev Lead Decision Workbench web panel on 127.0.0.1
without requiring Antigravity Desktop App (for Claude Code / Cursor / Codex / CLI).

Options:
  -p, --port <port>   Loopback port on 127.0.0.1 (default: DEV_LEAD_PANEL_PORT or 0 = random free port)
  --open              Open the panel URL in the default browser once ready (macOS open / Linux xdg-open)
  --print-url         Print only the ready panel URL to stdout (logs go to stderr or log file)
  -d, --background    Start detached in the background, wait until ready, and exit 0
  -h, --help          Show this help message

Environment:
  DEV_LEAD_HOME                  State directory (default: ~/.local/share/dev-lead)
  DEV_LEAD_PANEL_PORT            Default loopback port (default: 0 = random free port)
  ANTIGRAVITY_SIDECAR_UI_TOKEN   Auth token (auto-generated random 24-byte hex if unset)
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    -p|--port)
      if [ "$#" -lt 2 ]; then
        echo "Error: $1 requires a port number (0-65535)" >&2
        usage >&2
        exit 2
      fi
      shift
      PORT="$1"
      ;;
    --port=*)
      PORT="${1#--port=}"
      ;;
    --open)
      OPEN_BROWSER=1
      ;;
    --print-url)
      PRINT_URL=1
      ;;
    -d|--background|--daemon)
      BACKGROUND=1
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

if ! printf '%s' "${PORT}" | grep -Eq '^[0-9]+$' || [ "${PORT}" -lt 0 ] || [ "${PORT}" -gt 65535 ]; then
  echo "Error: Invalid port '${PORT}'. Must be an integer between 0 and 65535." >&2
  exit 2
fi

if ! command -v node >/dev/null 2>&1; then
  echo "Error: node (Node.js) is required to run the Dev Lead panel." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SERVER_PATH="${REPO_DIR}/plugins/dev-lead-panel/sidecars/panel/server.mjs"

if [ ! -f "${SERVER_PATH}" ]; then
  echo "Error: Panel server not found at ${SERVER_PATH}" >&2
  exit 1
fi

DEV_LEAD_HOME_DIR="${DEV_LEAD_HOME:-${HOME}/.local/share/dev-lead}"
mkdir -p "${DEV_LEAD_HOME_DIR}"

UI_TOKEN="${ANTIGRAVITY_SIDECAR_UI_TOKEN:-}"
if [ -z "${UI_TOKEN}" ]; then
  UI_TOKEN="$(node -e "process.stdout.write(require('node:crypto').randomBytes(24).toString('hex'))")"
fi
ENCODED_TOKEN="$(node -e "process.stdout.write(encodeURIComponent(process.argv[1]))" "${UI_TOKEN}")"

PANEL_URL_FILE="${DEV_LEAD_HOME_DIR}/.panel-url"
PID_FILE="${DEV_LEAD_HOME_DIR}/.panel-standalone.pid"
LOG_FILE="${DEV_LEAD_HOME_DIR}/.panel-standalone.log"

open_url() {
  local url="$1"
  if [ "$(uname -s)" = "Darwin" ] && command -v open >/dev/null 2>&1; then
    open "${url}" >/dev/null 2>&1 &
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "${url}" >/dev/null 2>&1 &
  else
    echo "[dev-lead-panel] Warning: neither 'open' nor 'xdg-open' found; open manually: ${url}" >&2
  fi
}

wait_for_panel_url() {
  local pid="$1"
  local attempts=160
  local i=0
  local candidate=""
  local expected_suffix="/?token=${ENCODED_TOKEN}"
  local expected_exact=""
  if [ "${PORT}" -ne 0 ]; then
    expected_exact="http://127.0.0.1:${PORT}${expected_suffix}"
  fi

  while [ "${i}" -lt "${attempts}" ]; do
    if ! kill -0 "${pid}" 2>/dev/null; then
      return 2
    fi
    if [ -f "${PANEL_URL_FILE}" ]; then
      candidate="$(tr -d '\r\n' < "${PANEL_URL_FILE}" 2>/dev/null || true)"
      if [ -n "${expected_exact}" ]; then
        if [ "${candidate}" = "${expected_exact}" ]; then
          PANEL_URL="${candidate}"
          return 0
        fi
      else
        case "${candidate}" in
          "http://127.0.0.1:"*"${expected_suffix}")
            PANEL_URL="${candidate}"
            return 0
            ;;
        esac
      fi
    fi
    sleep 0.05
    i=$((i + 1))
  done
  return 1
}

PANEL_URL=""
SERVER_PID=""

if [ "${BACKGROUND}" = "1" ]; then
  (umask 077 && : > "${LOG_FILE}")
  nohup env \
    DEV_LEAD_HOME="${DEV_LEAD_HOME_DIR}" \
    ANTIGRAVITY_SIDECAR_WEB_PORT="${PORT}" \
    ANTIGRAVITY_SIDECAR_UI_TOKEN="${UI_TOKEN}" \
    node "${SERVER_PATH}" >>"${LOG_FILE}" 2>&1 </dev/null &
  SERVER_PID=$!

  if ! wait_for_panel_url "${SERVER_PID}"; then
    wait_rc=$?
    if kill -0 "${SERVER_PID}" 2>/dev/null; then
      kill -TERM "${SERVER_PID}" 2>/dev/null || true
      wait "${SERVER_PID}" 2>/dev/null || true
    fi
    if [ "${wait_rc}" -eq 2 ]; then
      echo "Error: Dev Lead panel exited prematurely. Log (${LOG_FILE}):" >&2
    else
      echo "Error: Timed out waiting for ${PANEL_URL_FILE}. Log (${LOG_FILE}):" >&2
    fi
    if [ -f "${LOG_FILE}" ]; then
      tail -n 20 "${LOG_FILE}" >&2 || true
    fi
    exit 1
  fi

  (umask 077 && printf '%s\n' "${SERVER_PID}" > "${PID_FILE}")

  if [ "${OPEN_BROWSER}" = "1" ]; then
    open_url "${PANEL_URL}"
  fi

  if [ "${PRINT_URL}" = "1" ]; then
    printf '%s\n' "${PANEL_URL}"
  else
    echo "Dev Lead panel started in background (PID: ${SERVER_PID})"
    echo "  URL : ${PANEL_URL}"
    echo "  Log : ${LOG_FILE}"
    echo "  Stop: kill ${SERVER_PID}"
  fi
  exit 0
fi

# Foreground mode: launch server as child process so we can report/open URL and forward signals cleanly
STOPPING=0
cleanup_fg() {
  if [ "${STOPPING}" = "1" ]; then
    return
  fi
  STOPPING=1
  if [ -n "${SERVER_PID}" ] && kill -0 "${SERVER_PID}" 2>/dev/null; then
    kill -TERM "${SERVER_PID}" 2>/dev/null || true
    wait "${SERVER_PID}" 2>/dev/null || true
  fi
}

on_signal_fg() {
  cleanup_fg
  exit 0
}

trap on_signal_fg INT TERM
trap cleanup_fg EXIT

if [ "${PRINT_URL}" = "1" ]; then
  env \
    DEV_LEAD_HOME="${DEV_LEAD_HOME_DIR}" \
    ANTIGRAVITY_SIDECAR_WEB_PORT="${PORT}" \
    ANTIGRAVITY_SIDECAR_UI_TOKEN="${UI_TOKEN}" \
    node "${SERVER_PATH}" 1>&2 &
  SERVER_PID=$!
else
  env \
    DEV_LEAD_HOME="${DEV_LEAD_HOME_DIR}" \
    ANTIGRAVITY_SIDECAR_WEB_PORT="${PORT}" \
    ANTIGRAVITY_SIDECAR_UI_TOKEN="${UI_TOKEN}" \
    node "${SERVER_PATH}" &
  SERVER_PID=$!
fi

if ! wait_for_panel_url "${SERVER_PID}"; then
  wait_rc=$?
  cleanup_fg
  if [ "${wait_rc}" -eq 2 ]; then
    echo "Error: Dev Lead panel exited prematurely." >&2
  else
    echo "Error: Timed out waiting for ${PANEL_URL_FILE}." >&2
  fi
  exit 1
fi

if [ "${PRINT_URL}" = "1" ]; then
  printf '%s\n' "${PANEL_URL}"
else
  echo "Dev Lead panel ready: ${PANEL_URL}"
  echo "Press Ctrl+C to stop."
fi

if [ "${OPEN_BROWSER}" = "1" ]; then
  open_url "${PANEL_URL}"
fi

WAIT_RC=0
wait "${SERVER_PID}" || WAIT_RC=$?
SERVER_PID=""
exit "${WAIT_RC}"
