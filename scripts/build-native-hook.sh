#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
DEV_LEAD_HOME_DIR="${DEV_LEAD_HOME:-${HOME}/.local/share/dev-lead}"
OUT_PATH="${1:-${DEV_LEAD_HOME_DIR}/bin/dev-lead-hook}"

if ! command -v go >/dev/null 2>&1; then
  echo "Error: go toolchain is required to build native dev-lead-hook." >&2
  exit 1
fi

mkdir -p "$(dirname "${OUT_PATH}")"
(
  cd "${REPO_DIR}/native/dev-lead-hook"
  CGO_ENABLED=0 go build -ldflags "-s -w -X main.defaultRepoDir=${REPO_DIR}" -o "${OUT_PATH}" .
)
chmod +x "${OUT_PATH}"
echo "${OUT_PATH}"
