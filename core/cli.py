#!/usr/bin/env python3
"""Zero-downtime CLI trampoline forwarding `core/cli.py` to `runtime/cli.py`."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    _target = str(Path(__file__).resolve().parent.parent / "runtime" / "cli.py")
    if os.name == "nt":
        raise SystemExit(subprocess.run([sys.executable, _target, *sys.argv[1:]], check=False).returncode)
    os.execv(sys.executable, [sys.executable, _target, *sys.argv[1:]])
