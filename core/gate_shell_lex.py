"""Quote- and comment-aware POSIX shell lexer for PreToolUse Gate 4 safety boundaries.

Splits compound shell commands into segments, recursively extracts `$(...)` substitutions,
strips quoted/unquoted heredocs strictly outside quotes and `#` comments per POSIX rules,
and rejects unclosed quotes, backticks, process substitutions, and unquoted output redirections.

Zero external dependencies — Python 3.12 standard library only.
Layer 1 (`core/`): strictly zero imports from `plugins`, `hooks`, or `runtime`.
"""

from __future__ import annotations

__all__ = [
    "split_shell_segments",
    "tokenize_and_check_redirs",
]

_HEREDOC_DELIM_STOP = frozenset(" \t\r\n;|&<>()")


def _parse_heredoc_delim(line: str, pos: int) -> tuple[str, bool, int] | None:
    """Parse a heredoc delimiter word starting at `pos`; return `(delim, is_quoted, end_pos)`."""
    n = len(line)
    while pos < n and line[pos] in (" ", "\t"):
        pos += 1
    if pos >= n or line[pos] in _HEREDOC_DELIM_STOP:
        return None
    chars: list[str] = []
    is_quoted = False
    while pos < n and line[pos] not in _HEREDOC_DELIM_STOP:
        ch = line[pos]
        if ch == "'":
            is_quoted = True
            pos += 1
            while pos < n and line[pos] != "'":
                chars.append(line[pos]); pos += 1
            if pos >= n:
                return None
            pos += 1
        elif ch == '"':
            is_quoted = True
            pos += 1
            while pos < n and line[pos] != '"':
                if line[pos] == "\\" and pos + 1 < n:
                    chars.append(line[pos + 1]); pos += 2
                else:
                    chars.append(line[pos]); pos += 1
            if pos >= n:
                return None
            pos += 1
        elif ch == "\\":
            if pos + 1 >= n:
                return None
            is_quoted = True
            chars.append(line[pos + 1]); pos += 2
        else:
            chars.append(ch); pos += 1
    delim = "".join(chars)
    return (delim, is_quoted, pos) if delim else None


def _extract_cmd_subst(text: str, start: int) -> tuple[str, int] | None:
    """Extract balanced `$(...)` starting at `start` (pointing at `$`); return `(inner, end_idx)`."""
    i, n, depth = start + 2, len(text), 1
    in_sq = in_dq = False
    while i < n:
        ch = text[i]
        if in_sq:
            if ch == "'":
                in_sq = False
        elif in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2; continue
            if ch == '"':
                in_dq = False
            elif ch == "`":
                return None
        else:
            if ch == "\\" and i + 1 < n:
                i += 2; continue
            if ch == "$" and i + 1 < n and text[i + 1] == "'":
                return None
            if ch == "'":
                in_sq = True
            elif ch == '"':
                in_dq = True
            elif ch == "`":
                return None
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return text[start + 2 : i], i + 1
        i += 1
    return None


def _extract_unquoted_heredoc_substs(body: str) -> list[str] | None:
    """Extract `$(...)` commands from an unquoted heredoc body; Fail-Closed on backticks/unclosed `$(`."""
    substs: list[str] = []
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            i += 2; continue
        if ch == "`":
            return None
        if ch == "$" and i + 1 < n and body[i + 1] == "(":
            ext = _extract_cmd_subst(body, i)
            if ext is None:
                return None
            substs.append(ext[0]); i = ext[1]; continue
        i += 1
    return substs


def _preprocess_heredocs(cmd: str) -> tuple[str, list[str]] | None:
    """Strip heredoc bodies strictly when `<<`/`<<-` appears outside quotes and `#` comments.

    Tracks nested `$(...)` quote contexts so `comm reply ... "$(cat <<'EOF'...)"` works while
    `comm reply ... "note <<'true'"` and `# <<'true'` are NEVER misread as heredocs.
    Erases matched `<<'DELIM'` spans from header lines so recursive checks on `$(...)` stay clean.
    """
    if "<<" not in cmd:
        return cmd, []
    lines = cmd.splitlines()
    out_lines: list[str] = []
    hd_substs: list[str] = []
    # Stack entries: [in_sq, in_dq, paren_depth] — base frame has paren_depth=0; `$(` pushes a fresh frame.
    stack: list[list[int]] = [[0, 0, 0]]
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        idx += 1
        out_chars: list[str] = []
        pending_hds: list[tuple[str, bool, bool]] = []
        i, n = 0, len(line)
        while i < n:
            ch = line[i]
            in_sq, in_dq, pdepth = stack[-1]
            if in_sq:
                out_chars.append(ch)
                if ch == "'":
                    stack[-1][0] = 0
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                out_chars.append(line[i : i + 2]); i += 2; continue
            if ch == "$" and i + 1 < n and line[i + 1] == "(":
                out_chars.append("$(")
                stack.append([0, 0, 1])
                i += 2
                continue
            if in_dq:
                out_chars.append(ch)
                if ch == '"':
                    stack[-1][1] = 0
                i += 1
                continue
            if ch == "$" and i + 1 < n and line[i + 1] == "'":
                return None
            if ch == "'":
                stack[-1][0] = 1; out_chars.append(ch); i += 1; continue
            if ch == '"':
                stack[-1][1] = 1; out_chars.append(ch); i += 1; continue
            if ch == "#" and (not out_chars or out_chars[-1].isspace() or out_chars[-1] in (";", "|", "&", "(")):
                out_chars.append(line[i:])
                break
            if pdepth > 0 and ch == "(":
                stack[-1][2] += 1; out_chars.append(ch); i += 1; continue
            if pdepth > 0 and ch == ")":
                stack[-1][2] -= 1
                if stack[-1][2] == 0:
                    stack.pop()
                out_chars.append(ch); i += 1; continue
            if ch == "<" and i + 1 < n and line[i + 1] == "<":
                if i + 2 < n and line[i + 2] == "<":
                    out_chars.append("<<<"); i += 3; continue
                strip_tabs = (i + 2 < n and line[i + 2] == "-")
                delim_start = i + (3 if strip_tabs else 2)
                parsed = _parse_heredoc_delim(line, delim_start)
                if parsed is None:
                    return None
                delim, is_quoted, end_pos = parsed
                pending_hds.append((delim, strip_tabs, is_quoted))
                out_chars.append(" ")
                i = end_pos
                continue
            out_chars.append(ch); i += 1

        out_lines.append("".join(out_chars))
        for delim, strip_tabs, is_quoted in pending_hds:
            body_lines: list[str] = []
            closed = False
            while idx < len(lines):
                cand = lines[idx]
                idx += 1
                if (cand.lstrip("\t") if strip_tabs else cand) == delim:
                    closed = True
                    break
                body_lines.append(cand)
            if not closed:
                return None
            if not is_quoted:
                extracted = _extract_unquoted_heredoc_substs("\n".join(body_lines))
                if extracted is None:
                    return None
                hd_substs.extend(extracted)
    return "\n".join(out_lines), hd_substs


def split_shell_segments(cmd: str) -> tuple[list[str], list[str]] | None:
    """Split shell command into `(segments, nested_subst_cmds)` outside quotes. Fail-Closed (`None`) on errors."""
    pre = _preprocess_heredocs(str(cmd or ""))
    if pre is None:
        return None
    text, hd_substs = pre[0].strip(), pre[1]
    if not text:
        return None

    segments: list[str] = []
    substs: list[str] = list(hd_substs)
    buf: list[str] = []
    in_sq = in_dq = False
    i, n = 0, len(text)

    def _push_seg() -> None:
        seg = "".join(buf).strip()
        if seg:
            segments.append(seg)
        buf.clear()

    while i < n:
        ch = text[i]
        if in_sq:
            buf.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(text[i : i + 2]); i += 2; continue
        if ch == "`":
            return None
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            ext = _extract_cmd_subst(text, i)
            if ext is None:
                return None
            substs.append(ext[0]); buf.append("__SUB__"); i = ext[1]; continue
        if in_dq:
            buf.append(ch)
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "'":
            return None
        if ch == "'":
            in_sq = True; buf.append(ch); i += 1; continue
        if ch == '"':
            in_dq = True; buf.append(ch); i += 1; continue
        if ch in ("<", ">", "=") and i + 1 < n and text[i + 1] == "(":
            return None
        if ch == "#" and (not buf or buf[-1].isspace()):
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch in (";", "\n"):
            _push_seg(); i += 1; continue
        if ch == "|":
            _push_seg(); i += 2 if (i + 1 < n and text[i + 1] in ("|", "&")) else 1; continue
        if ch == "&":
            if buf and buf[-1] == ">":
                buf.append(ch); i += 1; continue
            if i + 1 < n and text[i + 1] == ">":
                buf.append("&>"); i += 2; continue
            _push_seg(); i += 2 if (i + 1 < n and text[i + 1] == "&") else 1; continue
        buf.append(ch); i += 1

    if in_sq or in_dq:
        return None
    _push_seg()
    return (segments, substs) if segments else None


def tokenize_and_check_redirs(seg: str) -> list[str] | None:
    """Tokenize a single shell segment and reject any unquoted output redirection except `2>/dev/null` / `2>&1`."""
    tokens: list[str] = []
    cur: list[str] = []
    in_sq = in_dq = has_tok = False
    i, n = 0, len(seg)

    def _flush() -> None:
        nonlocal has_tok
        if has_tok:
            tokens.append("".join(cur))
            cur.clear()
            has_tok = False

    while i < n:
        ch = seg[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            else:
                cur.append(ch)
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                cur.append(seg[i + 1]); i += 2; continue
            if ch == '"':
                in_dq = False
            else:
                cur.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            cur.append(seg[i + 1]); has_tok = True; i += 2; continue
        if ch == "'":
            in_sq = True; has_tok = True; i += 1; continue
        if ch == '"':
            in_dq = True; has_tok = True; i += 1; continue
        if ch.isspace():
            _flush(); i += 1; continue
        if ch == "<":
            if i + 1 < n and seg[i + 1] == ">":
                return None
            if i + 2 < n and seg[i + 1] == "<" and seg[i + 2] == "<":
                _flush(); i += 3; continue
            if i + 1 < n and seg[i + 1] == "<":
                return None
            _flush(); i += 1; continue
        if ch == ">":
            fd = "".join(cur) if (has_tok and "".join(cur).isdigit()) else ""
            if fd:
                cur.clear(); has_tok = False
            else:
                _flush()
            if fd == "2" and i + 1 < n and seg[i + 1] == "&" and i + 2 < n and seg[i + 2] == "1":
                i += 3; continue
            if fd == "2" and not (i + 1 < n and seg[i + 1] == ">"):
                j = i + 1
                while j < n and seg[j].isspace():
                    j += 1
                if seg[j:].startswith("/dev/null") and (j + 9 == n or seg[j + 9].isspace()):
                    i = j + 9; continue
            return None
        if ch == "&" and i + 1 < n and seg[i + 1] == ">":
            return None
        cur.append(ch); has_tok = True; i += 1

    if in_sq or in_dq:
        return None
    _flush()
    return tokens if tokens else None
