#!/usr/bin/env python3
"""Layer 2 resident service launcher: registers extensions & injects `hooks/dev-lead-hook.py`.

Keeps dependency direction strictly unidirectional (`hooks/` -> `plugins/` -> `runtime/` -> `core/`):
`runtime/service.py` never imports or path-loads `hooks/` or `plugins/`.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from runtime import service as runtime_service  # noqa: E402
from plugins.extensions import register_all_extensions  # noqa: E402


def _load_and_register_hook() -> None:
    hook_path = Path(__file__).resolve().parent / "dev-lead-hook.py"
    spec = importlib.util.spec_from_file_location("_dev_lead_hook_runtime", hook_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load hook runtime from {hook_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    prewarm = getattr(mod, "prewarm", None)
    if callable(prewarm):
        prewarm()
    runtime_service.register_hook_handler(mod)


def main(argv: list[str] | None = None) -> int:
    register_all_extensions()
    _load_and_register_hook()
    return runtime_service.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
