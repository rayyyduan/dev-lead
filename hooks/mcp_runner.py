#!/usr/bin/env python3
"""Layer 2 MCP launcher: registers builtin harnesses & extensions before starting `runtime.mcp_server`.

Keeps dependency direction strictly unidirectional (`hooks/` -> `plugins/` -> `runtime/` -> `core/`).
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from runtime import mcp_server as runtime_mcp_server  # noqa: E402
from plugins.extensions import register_all_extensions  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    register_all_extensions()
    return runtime_mcp_server.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
