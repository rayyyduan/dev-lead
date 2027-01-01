"""Shell command classifier for PreToolUse Gate 4 (`ext_ref_collision`) safety boundaries.

Exempts ONLY verifiable pure-communication, read-only query, and explicit control commands
while strictly blocking compound command injection, output redirections, dangerous flags, and
mutating/dispatch operations across `&&`, `||`, `;`, `|`, newlines, `$(...)`, and backticks.

Zero external dependencies — Python 3.12 standard library only.
Layer 1 (`core/`): strictly zero imports from `plugins`, `hooks`, or `runtime`.
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Iterable

from .extensions import get_extra_gate_exempt_commands
from .gate_shell_lex import split_shell_segments, tokenize_and_check_redirs
from .utils import jloads

__all__ = [
    "is_ext_ref_collision_exempt",
    "is_ext_ref_collision_exempt_shell",
    "split_shell_segments",
]

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", re.DOTALL)
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PYTHON_BIN_RE = re.compile(r"^python3?(?:\.\d+)?(?:\.exe)?$", re.IGNORECASE)
_SAFE_CMD_TOK_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")

_SAFE_PYTHON_FLAGS: frozenset[str] = frozenset({
    "-u", "-B", "-E", "-I", "-s", "-S", "-O", "-OO", "-q",
})
_DEV_LEAD_EXEMPT_SINGLE_SUBCMDS: frozenset[str] = frozenset({
    "overview-snapshot", "decisions-snapshot", "doctor", "gate", "handoff",
})
_DEV_LEAD_EXEMPT_SUBCMD_ACTIONS: dict[str, frozenset[str]] = {
    "comm": frozenset({"reply", "send", "history", "status", "chats", "list", "bindings", "channels", "owners", "runtimes"}),
    "task": frozenset({"list", "get", "receipt"}),
    "decision": frozenset({"list"}),
    "events": frozenset({"list"}),
    "context": frozenset({"build"}),
    "memory": frozenset({"search", "list", "audit"}),
    "transcript": frozenset({"search", "read", "precheck"}),
    "session": frozenset({"list"}),
    "instance": frozenset({"list", "get", "get-owner"}),
    "lease": frozenset({"list", "verify"}),
    "delivery": frozenset({"list"}),
    "policy": frozenset({"eval"}),
    "service": frozenset({"status"}),
    "plugin": frozenset({"list"}),
}
_PURE_READONLY_CMDS: frozenset[str] = frozenset({
    "echo", "printf", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep",
    "ls", "pwd", "true", "false", "read", "test", "[", "cut", "tr",
    "basename", "dirname", "realpath",
})
_GIT_SAFE_PRE_FLAGS: frozenset[str] = frozenset({"--no-pager", "-P", "--bare", "--no-optional-locks"})
_GIT_READONLY_SUBCMDS: frozenset[str] = frozenset({
    "status", "log", "show", "diff", "rev-parse", "ls-files", "describe",
})
_GIT_FORBIDDEN_POST_PREFIXES: tuple[str, ...] = (
    "--ext-diff", "--textconv", "--output=", "--exec=", "--upload-pack=",
)
_GIT_FORBIDDEN_POST_EXACT: frozenset[str] = frozenset({
    "--ext-diff", "--textconv", "--output", "-o", "--exec", "--upload-pack",
})
_RG_FORBIDDEN_PREFIXES: tuple[str, ...] = ("--pre=", "--pre-glob=", "--hostname-bin=")
_RG_FORBIDDEN_EXACT: frozenset[str] = frozenset({"--pre", "--pre-glob", "--hostname-bin"})
_SORT_FORBIDDEN_PREFIXES: tuple[str, ...] = ("--output=", "--compress-program=")
_SORT_FORBIDDEN_EXACT: frozenset[str] = frozenset({"--output", "--compress-program"})
_EXEMPT_COMM_MCP_SUFFIXES: tuple[str, ...] = ("devlead_message_reply", "devlead_message_send")


def _load_db_channel_exempt_commands(conn: sqlite3.Connection | None) -> list[tuple[str, ...]]:
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT manifest_json FROM plugins WHERE status IN ('enabled', 'enabled_degraded') "
            "AND manifest_json LIKE '%\"sendCliCommands\"%'"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    out: list[tuple[str, ...]] = []
    for row in rows:
        manifest = jloads(row["manifest_json"], {})
        contribs = manifest.get("contributes") if isinstance(manifest, dict) else None
        channels = contribs.get("channels") if isinstance(contribs, dict) else None
        if not isinstance(channels, list):
            continue
        for ch in channels:
            cmds = ch.get("sendCliCommands") if isinstance(ch, dict) else None
            if not isinstance(cmds, list):
                continue
            for entry in cmds:
                if isinstance(entry, list):
                    toks = tuple(str(t).strip().lower() for t in entry if isinstance(t, str) and _SAFE_CMD_TOK_RE.match(str(t).strip().lower()))
                    if toks and len(toks) == len(entry):
                        out.append(toks)
    return out


def _normalize_extra_prefixes(
    conn: sqlite3.Connection | None,
    extra: Iterable[tuple[str, ...] | str] | None,
) -> tuple[tuple[str, ...], ...]:
    items: list[tuple[str, ...]] = list(get_extra_gate_exempt_commands())
    items.extend(_load_db_channel_exempt_commands(conn))
    for raw in extra or ():
        parts = raw.split() if isinstance(raw, str) else list(raw)
        toks = tuple(str(t).strip().lower() for t in parts if str(t).strip())
        if toks and all(_SAFE_CMD_TOK_RE.match(t) for t in toks):
            items.append(toks)
    return tuple(dict.fromkeys(items))


def _match_dev_lead_cli(argv: list[str]) -> bool | None:
    """Return True/False if `argv` is a dev-lead CLI invocation, or None if not dev-lead CLI."""
    base = os.path.basename(argv[0]).lower()
    rest: list[str] | None = None
    if _PYTHON_BIN_RE.match(base):
        idx = 1
        while idx < len(argv) and argv[idx].startswith("-"):
            if argv[idx] == "-m":
                break
            if argv[idx] not in _SAFE_PYTHON_FLAGS:
                return False
            idx += 1
        if idx + 1 < len(argv) and argv[idx] == "-m":
            if argv[idx + 1] not in ("core.cli", "runtime.cli"):
                return False
            rest = argv[idx + 2 :]
        elif idx < len(argv):
            norm_script = argv[idx].replace("\\", "/").lower()
            if norm_script in ("core/cli.py", "runtime/cli.py") or norm_script.endswith(("/core/cli.py", "/runtime/cli.py")):
                rest = argv[idx + 1 :]
        if rest is None:
            return None
    elif base == "dev-lead":
        rest = argv[1:]
    elif base == "comm":
        rest = argv
    else:
        return None

    def _next_pos(idx: int) -> tuple[str, int]:
        while idx < len(rest):
            tok = rest[idx]
            if tok == "--home":
                idx += 2; continue
            if tok.startswith("--home="):
                idx += 1; continue
            return ("", idx) if tok.startswith("-") else (tok.lower(), idx + 1)
        return "", idx

    subcmd, idx = _next_pos(0)
    if not subcmd:
        return False
    if subcmd in _DEV_LEAD_EXEMPT_SINGLE_SUBCMDS:
        return True
    allowed_actions = _DEV_LEAD_EXEMPT_SUBCMD_ACTIONS.get(subcmd)
    if allowed_actions is None:
        return False
    action, _ = _next_pos(idx)
    return bool(action and action in allowed_actions)


def _match_git_readonly(argv: list[str]) -> bool:
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "-C":
            i += 2; continue
        if tok in _GIT_SAFE_PRE_FLAGS:
            i += 1; continue
        if tok.startswith("-"):
            return False
        if tok.lower() not in _GIT_READONLY_SUBCMDS:
            return False
        for post in argv[i + 1 :]:
            low = post.lower()
            if low in _GIT_FORBIDDEN_POST_EXACT or low.startswith(_GIT_FORBIDDEN_POST_PREFIXES):
                return False
        return True
    return False


def _match_guarded_readonly(base: str, argv: list[str]) -> bool:
    """Validate read-only utilities that possess file-write or command-execution flags."""
    if base == "rg":
        for tok in argv[1:]:
            if tok == "--":
                break
            low = tok.lower()
            if low in _RG_FORBIDDEN_EXACT or low.startswith(_RG_FORBIDDEN_PREFIXES):
                return False
        return True
    if base == "sort":
        for tok in argv[1:]:
            if tok == "--":
                break
            low = tok.lower()
            if low in _SORT_FORBIDDEN_EXACT or low.startswith(_SORT_FORBIDDEN_PREFIXES):
                return False
            if tok.startswith("-") and not tok.startswith("--") and "o" in tok[1:]:
                return False
        return True
    if base == "uniq":
        pos_count = 0
        past_sep = False
        for tok in argv[1:]:
            if not past_sep and tok == "--":
                past_sep = True; continue
            if not past_sep and tok.startswith("-") and tok != "-":
                continue
            pos_count += 1
            if pos_count > 1:
                return False
        return True
    return False


def _match_extra_prefix(argv: list[str], extra_prefixes: tuple[tuple[str, ...], ...]) -> bool:
    if not extra_prefixes:
        return False
    base = os.path.basename(argv[0]).lower()
    for pref in extra_prefixes:
        if base != pref[0]:
            continue
        if len(pref) == 1:
            return True
        idx = 1
        while idx < len(argv) and argv[idx].startswith("-") and "=" in argv[idx]:
            idx += 1
        tail = [t.lower() for t in argv[idx : idx + len(pref) - 1]]
        if tuple(tail) == pref[1:]:
            return True
    return False


def _is_exempt_segment(seg: str, extra_prefixes: tuple[tuple[str, ...], ...]) -> bool:
    tokens = tokenize_and_check_redirs(seg)
    if not tokens:
        return False
    i = 0
    while i < len(tokens) and _ENV_ASSIGN_RE.match(tokens[i]):
        i += 1
    if i == len(tokens):
        return True
    argv = tokens[i:]
    base = os.path.basename(argv[0]).lower()
    if base in ("export", "local", "readonly", "unset"):
        return all(_ENV_ASSIGN_RE.match(t) or _IDENT_RE.match(t) for t in argv[1:])
    if base == "env":
        j = 1
        while j < len(argv) and _ENV_ASSIGN_RE.match(argv[j]):
            j += 1
        if j >= len(argv):
            return True
        argv = argv[j:]
        base = os.path.basename(argv[0]).lower()

    dl_match = _match_dev_lead_cli(argv)
    if dl_match is not None:
        return dl_match
    if base in _PURE_READONLY_CMDS:
        return True
    if base == "git":
        return _match_git_readonly(argv)
    if base in ("rg", "sort", "uniq"):
        return _match_guarded_readonly(base, argv)
    return _match_extra_prefix(argv, extra_prefixes)


def is_ext_ref_collision_exempt_shell(
    shell_cmd: str,
    *,
    conn: sqlite3.Connection | None = None,
    extra_exempt_commands: Iterable[tuple[str, ...] | str] | None = None,
    _depth: int = 0,
) -> bool:
    """Return True iff every segment (and nested `$(...)`) in `shell_cmd` is strictly exempt."""
    if _depth > 3:
        return False
    parsed = split_shell_segments(shell_cmd)
    if parsed is None:
        return False
    segments, substs = parsed
    extra_prefixes = _normalize_extra_prefixes(conn, extra_exempt_commands)
    for inner in substs:
        if not is_ext_ref_collision_exempt_shell(
            inner, conn=conn, extra_exempt_commands=extra_prefixes, _depth=_depth + 1,
        ):
            return False
    return all(_is_exempt_segment(seg, extra_prefixes) for seg in segments)


def is_ext_ref_collision_exempt(
    tool_name: str,
    shell_cmd: str,
    *,
    is_shell: bool,
    conn: sqlite3.Connection | None = None,
    extra_exempt_commands: Iterable[tuple[str, ...] | str] | None = None,
) -> bool:
    """Evaluate Gate 4 exemption for a shell command or pure communication MCP tool."""
    if is_shell:
        return is_ext_ref_collision_exempt_shell(
            shell_cmd, conn=conn, extra_exempt_commands=extra_exempt_commands,
        )
    low = str(tool_name or "").strip().lower()
    return any(low == s or low.endswith(f"__{s}") or low.endswith(f":{s}") for s in _EXEMPT_COMM_MCP_SUFFIXES)
