"""Builtin channel manifest metadata helpers for Layer 2 -> Layer 1 registration.

Reads declarative `contributes.channels[*].sendCliCommands` from builtin plugin manifests
so Layer 1 (`core/`) stays free of channel-specific CLI names while Gate 4 still recognizes
pure outbound channel send commands.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .manifest import MANIFEST_FILENAME

DEFAULT_BUILTIN_PLUGINS_DIR = Path(__file__).resolve().parent.parent.parent / "plugins" / "builtin"
_SAFE_CMD_TOK_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
_EXEMPT_COMMANDS_CACHE: tuple[tuple[str, ...], ...] | None = None


def get_builtin_channel_exempt_commands() -> tuple[tuple[str, ...], ...]:
    """Read optional `contributes.channels[*].sendCliCommands` from builtin plugin manifests."""
    global _EXEMPT_COMMANDS_CACHE
    if _EXEMPT_COMMANDS_CACHE is not None:
        return _EXEMPT_COMMANDS_CACHE
    found: list[tuple[str, ...]] = []
    b_dir = DEFAULT_BUILTIN_PLUGINS_DIR
    if b_dir.is_dir():
        for child in sorted(b_dir.iterdir(), key=lambda p: p.name):
            mf = child / MANIFEST_FILENAME
            if not child.is_dir() or child.name.startswith(".") or not mf.is_file():
                continue
            try:
                raw = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            contribs = raw.get("contributes") if isinstance(raw, dict) else None
            channels = contribs.get("channels") if isinstance(contribs, dict) else None
            if not isinstance(channels, list):
                continue
            for ch in channels:
                cmds = ch.get("sendCliCommands") if isinstance(ch, dict) else None
                if not isinstance(cmds, list):
                    continue
                for entry in cmds:
                    if not isinstance(entry, list) or not entry:
                        continue
                    toks = tuple(
                        str(t).strip().lower()
                        for t in entry
                        if isinstance(t, str) and _SAFE_CMD_TOK_RE.match(str(t).strip().lower())
                    )
                    if len(toks) == len(entry):
                        found.append(toks)
    _EXEMPT_COMMANDS_CACHE = tuple(dict.fromkeys(found))
    return _EXEMPT_COMMANDS_CACHE


__all__ = ["get_builtin_channel_exempt_commands"]
