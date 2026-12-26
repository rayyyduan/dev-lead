#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PYTHON_BIN="${DEV_LEAD_PYTHON:-python3}"

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

exec "${PYTHON_BIN}" -u "${REPO_DIR}/core/mcp_server.py" "$@"
