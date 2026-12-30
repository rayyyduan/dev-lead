"""True `PreToolUse` runtime hard gate (Fail-Closed on ownership, projection, boundary, collision).

Enforces four non-bypassable invariants before tool execution:
  1. Owner mismatch: denies write/dispatch tools when session lost ownership of bound lead.
  2. Read-only projection / DB protection: blocks direct writes to `<home>/<lead>/state.md`
     (when readonly-marked or DB-managed) and `<home>/dev-lead.db`.
  3. Cross-lead isolation: blocks reading/writing `<home>/<B>/` when bound to `<A>`
     (allowing shared/runtime home entries like `preferences.md`, `local.md`, `projects/`,
     `machines/`; meta-lead may read-only `reports/*.summary.md`).
  4. Active `ext_ref` anti-collision: blocks dispatching/writing an external ref currently
     actively owned by another lead, returning the exact `handoff` CLI hint.
"""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from .errors import GateSecurityError
from .extensions import get_default_turn_tracker, get_plugin_gate_evaluator
from .projection import is_readonly_projection_file
from .schema import open_db
from .store import get_instance, get_owner, get_session_binding, list_tasks
from .utils import (
    DB_FILENAME,
    DEFAULT_HARNESS,
    INSTANCE_DIR_MARKERS,
    ROLE_META,
    db_path_for,
    ext_refs_match,
    extract_ext_refs,
    is_non_instance_home_entry,
    jloads,
    normalize_harness,
    resolve_home,
)

_READ_TOOLS = frozenset({
    "read", "read_file", "view_file", "view_file_outline", "view_code_item",
    "list_dir", "find_by_name", "grep_search", "glob", "grep", "ls", "cat", "open_file",
})
_DISPATCH_TOOLS = frozenset({
    "invoke_subagent", "task", "agent", "dispatch_agent", "spawn_agent", "send_message",
})
_SHELL_TOOLS = frozenset({
    "run_command", "bash", "shell", "exec", "terminal", "execute_command", "command",
    "powershell", "pwsh", "exec_command", "unified_exec",
})
_WRITE_TOOLS = frozenset({
    "write", "write_file", "write_to_file", "edit", "edit_file", "replace_file_content",
    "multi_replace_file_content", "notebook_edit", "apply_patch", "patch",
    "strreplace", "delete",
    "delete_file", "remove_file", "mkdir", "move_file", "rename_file",
}) | _DISPATCH_TOOLS | _SHELL_TOOLS

_PATH_KEYS = frozenset({
    "path", "file_path", "filepath", "targetfile", "absolutepath", "target_file",
    "absolute_path", "directory", "directorypath", "searchpath", "dir", "file",
    "files", "paths", "destination", "src", "dest",
})
_SHELL_WRITE_RE = re.compile(
    r"(?:>>?|<<|\b(?:tee|sed\s+-i|rm|mv|cp|truncate|touch|chmod|sqlite3|python3?\s+-c"
    r"|set-content|add-content|out-file|remove-item|move-item|copy-item|clear-content)\b)",
    re.IGNORECASE,
)
_CORE_CLI_CONTROL_RE = re.compile(r"(?:core|runtime)[/\\]cli\.py\b.*\b(?:handoff|intake|gate)\b", re.IGNORECASE)
_TOKEN_PATH_RE = re.compile(r"""(?:["']([^"'\n]+)["']|([^\s"'`|&;<>()]+))""")


def _classify_tool(tool_name: str, tool_input: Any) -> tuple[bool, bool, bool]:
    """Return (is_write, is_dispatch, is_shell)."""
    low = str(tool_name or "").strip().lower()
    is_dispatch = low in _DISPATCH_TOOLS
    is_shell = low in _SHELL_TOOLS
    if low == "manage_subagents":
        action = str(tool_input.get("Action") or tool_input.get("action") or "").strip().lower() if isinstance(tool_input, dict) else ""
        return (action != "list"), False, False
    if low in _READ_TOOLS:
        return False, False, False
    if low in _WRITE_TOOLS:
        return True, is_dispatch, is_shell
    if any(v in low for v in ("write", "edit", "replace", "patch", "delete", "remove", "create", "exec", "run", "shell", "bash", "invoke", "spawn", "dispatch", "send")):
        return True, is_dispatch, is_shell
    return False, False, False


def _collect_strings(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        if obj.strip():
            out.append(obj)
    elif isinstance(obj, dict):
        for val in obj.values():
            _collect_strings(val, out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_strings(item, out)


def _extract_shell_command(tool_input: Any) -> str:
    if isinstance(tool_input, str):
        return tool_input
    if isinstance(tool_input, dict):
        for k in ("CommandLine", "command", "cmd", "script", "input"):
            val = tool_input.get(k)
            if isinstance(val, str) and val.strip():
                return val
    return ""


def _resolve_candidate_path(raw: str, base_cwd: str = "") -> Path | None:
    s = str(raw or "").strip()
    if not s or s.startswith(("http://", "https://", "git://")):
        return None
    if s.startswith("file://"):
        s = s[7:]
        if re.match(r"^/[A-Za-z]:[/\\]", s):
            s = s[1:]
    expanded = os.path.expanduser(s)
    if not os.path.isabs(expanded):
        if base_cwd:
            expanded = os.path.join(base_cwd, expanded)
        else:
            return None
    try:
        return Path(os.path.normpath(expanded)).resolve()
    except OSError:
        return Path(os.path.normpath(expanded))


def _extract_target_paths(tool_input: Any, is_shell: bool, home_path: Path) -> list[tuple[Path, bool]]:
    """Return list of (resolved_path, is_write_access_for_shell) mentioned in `tool_input`."""
    cwd = ""
    if isinstance(tool_input, dict):
        raw_cwd = tool_input.get("Cwd") or tool_input.get("cwd") or ""
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            cwd = os.path.expanduser(raw_cwd.strip())

    paths: list[tuple[Path, bool]] = []
    seen: set[tuple[str, bool]] = set()

    def _add(raw_str: str, write_hint: bool) -> None:
        resolved = _resolve_candidate_path(raw_str, cwd)
        if resolved is None:
            return
        key = (str(resolved), write_hint)
        if key not in seen:
            seen.add(key)
            paths.append((resolved, write_hint))

    if isinstance(tool_input, dict):
        for k, v in tool_input.items():
            if k.lower() in _PATH_KEYS:
                if isinstance(v, str):
                    _add(v, True)
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, str):
                            _add(item, True)

    if is_shell:
        cmd = _extract_shell_command(tool_input)
        shell_writes = bool(_SHELL_WRITE_RE.search(cmd))
        home_str = str(home_path)
        home_posix_low = home_path.as_posix().lower()
        for m in _TOKEN_PATH_RE.finditer(cmd):
            tok = (m.group(1) or m.group(2) or "").strip()
            if not tok:
                continue
            # Strip shell redirection prefix like `>/path/to/file` or `file=/path`
            if "=" in tok and not tok.startswith(("/", "~")) and not os.path.isabs(tok):
                tok = tok.split("=", 1)[1].strip()
            tok = tok.lstrip(">").strip()
            tok_posix_low = tok.replace("\\", "/").lower()
            if (
                os.path.isabs(tok)
                or tok.startswith(("/", "~/", "~\\", "./", ".\\", "../", "..\\"))
                or bool(re.match(r"^[A-Za-z]:[/\\]", tok))
                or home_str in tok
                or home_posix_low in tok_posix_low
                or DB_FILENAME in tok
                or "state.md" in tok
            ):
                _add(tok, shell_writes)
    return paths


def _resolve_bound_lead(conn: sqlite3.Connection | None, session_id: str, harness: str, home_path: Path) -> str | None:
    if conn is None or not session_id:
        return None
    binding = get_session_binding(conn, session_id, harness=harness, home=home_path) or get_session_binding(conn, session_id)
    if binding:
        return str(binding["lead_name"])
    row = conn.execute("SELECT name FROM instances WHERE owner_session = ? LIMIT 1", (session_id,)).fetchone()
    return str(row["name"]) if row is not None else None


def _is_db_managed_state(conn: sqlite3.Connection | None, target: Path, lead_name: str) -> bool:
    if is_readonly_projection_file(target):
        return True
    if conn is None:
        return False
    return get_instance(conn, lead_name) is not None


def _find_other_instance(conn: sqlite3.Connection | None, first: str, bound_lead: str) -> str | None:
    if conn is None or not first:
        return None
    exact = get_instance(conn, first)
    if exact is not None:
        name = str(exact["name"])
        return name if name != bound_lead else None
    row = conn.execute(
        "SELECT name FROM instances WHERE LOWER(name) = LOWER(?) AND LOWER(name) != LOWER(?) LIMIT 1",
        (first, bound_lead),
    ).fetchone()
    return str(row["name"]) if row is not None else None


def _is_disk_instance_dir(candidate: Path) -> bool:
    if not candidate.is_dir():
        return False
    for marker in INSTANCE_DIR_MARKERS:
        try:
            os.lstat(candidate / marker)
            return True
        except FileNotFoundError:
            continue
        except OSError:
            # Fail-Closed if a non-reserved directory cannot be inspected.
            return True
    return False


def _deny(rule: str, reason: str, lead_name: str | None, **extra: Any) -> dict[str, Any]:
    return {"decision": "DENY", "rule": rule, "reason": reason, "lead_name": lead_name, **extra}


def _check_unregistered_plugin_gates(
    conn: sqlite3.Connection,
    bound_lead: str | None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Fail-Closed safeguard when pure kernel runs without a registered runtime plugin gate evaluator."""
    try:
        rows = conn.execute(
            "SELECT id, failure_policy, manifest_json FROM plugins "
            "WHERE status IN ('enabled', 'enabled_degraded') "
            "AND (manifest_json LIKE '%\"gateRules\"%' OR manifest_json LIKE '%\"rules\"%') "
            "ORDER BY source_layer, id"
        ).fetchall()
    except sqlite3.OperationalError:
        return None, []
    fail_closed_ids: list[str] = []
    fail_open_ids: list[str] = []
    for row in rows:
        manifest = jloads(row["manifest_json"], {})
        if not isinstance(manifest, dict):
            continue
        has_gates = bool(
            manifest.get("rules")
            or ((manifest.get("contributes") or {}).get("gateRules") if isinstance(manifest.get("contributes"), dict) else None)
        )
        if not has_gates:
            continue
        pid = str(row["id"] or "").strip()
        if not pid:
            continue
        policy = str(row["failure_policy"] or manifest.get("failurePolicy") or "fail_open").strip().lower()
        if policy == "fail_closed":
            fail_closed_ids.append(pid)
        else:
            fail_open_ids.append(pid)
    if fail_closed_ids:
        return (
            _deny(
                "plugin_gate_unavailable",
                f"未加载 runtime 插件执行器，无法评估已启用的 fail_closed 安全闸门插件"
                f"（{', '.join(fail_closed_ids)}）；为防止静默放行高敏安全闸门已按 fail-closed 拦截，"
                "请先加载 `runtime` 或经 `hooks/service_runner.py` / `runtime/cli.py` 执行。",
                bound_lead,
                plugin_ids=fail_closed_ids,
            ),
            [],
        )
    if fail_open_ids:
        return (
            None,
            [
                {
                    "pluginId": pid,
                    "rule": "plugin_gate_unavailable",
                    "message": f"未加载 runtime 插件执行器，已按 fail_open 跳过闸门插件 {pid}。",
                }
                for pid in fail_open_ids
            ],
        )
    return None, []


def evaluate_pre_tool_use(
    home: str | Path,
    session_id: str,
    harness: str,
    tool_name: str,
    tool_input: Any,
    *,
    conn: sqlite3.Connection | None = None,
    cwd: str = "",
    turn_tracker: Any = None,
    turn_key: str | None = None,
    is_review_turn: bool | None = None,
    turn_guard_mode: str | None = None,
) -> dict[str, Any]:
    """Evaluate 4 core hard gates, plugin gates, hard policy/lease rules, and in-memory turn guard."""
    home_path = resolve_home(home)
    sid = str(session_id or "").strip()
    norm_harness = normalize_harness(harness, DEFAULT_HARNESS, home=home_path)
    is_write, is_dispatch, is_shell = _classify_tool(tool_name, tool_input)
    shell_cmd = _extract_shell_command(tool_input) if is_shell else ""

    owns_conn = conn is None
    if conn is None and db_path_for(home_path).is_file():
        conn = open_db(home_path)
    try:
        bound_lead = _resolve_bound_lead(conn, sid, norm_harness, home_path)
        bound_inst = get_instance(conn, bound_lead) if (conn is not None and bound_lead) else None
        bound_role = str(bound_inst["role"]).lower() if bound_inst else "lead"

        # Gate 1: Ownership mismatch blocks mutating / dispatch tools.
        if bound_lead and conn is not None and is_write:
            owner_info = get_owner(conn, bound_lead)
            owner_sid = str(owner_info.get("owner_session") or "") if owner_info else ""
            if owner_sid and owner_sid != sid:
                return _deny(
                    "owner_mismatch",
                    f"大管家实例 [{bound_lead}] 已由新会话（{owner_sid[:8]}）接管，"
                    f"当前旧会话（{sid[:8]}）已失去写操作控制权；如需重新接管请执行 `/dev-lead {bound_lead}`。",
                    bound_lead,
                    owner_session=owner_sid,
                )

        # Extract candidate filesystem targets inside `<home>`.
        targets = _extract_target_paths(tool_input, is_shell, home_path)
        db_files = {DB_FILENAME, f"{DB_FILENAME}-wal", f"{DB_FILENAME}-shm", f"{DB_FILENAME}-journal"}

        for target, shell_write_flag in targets:
            try:
                rel = target.relative_to(home_path)
            except ValueError:
                if os.name == "nt":
                    try:
                        rel = Path(os.path.normcase(str(target))).relative_to(Path(os.path.normcase(str(home_path))))
                    except ValueError:
                        continue
                else:
                    continue
            parts = rel.parts
            if not parts:
                continue

            effective_write = (is_write and not is_shell) or (is_shell and shell_write_flag)

            # Gate 2: Protect `dev-lead.db` and read-only / DB-managed `state.md` from direct modification.
            if effective_write and len(parts) == 1 and parts[0] in db_files:
                return _deny(
                    "readonly_projection",
                    f"禁止直接修改内核数据库 `{target.name}`；请改用内核 CLI："
                    f"`python3 core/cli.py --home {home_path} <subcmd>`。",
                    bound_lead,
                    target=str(target),
                )
            if effective_write and len(parts) == 2 and not parts[0].startswith(".") and parts[1] == "state.md":
                if _is_db_managed_state(conn, target, parts[0]):
                    return _deny(
                        "readonly_projection",
                        f"`{parts[0]}/state.md` 是只读投影文件（单一事实源在 `dev-lead.db`），禁止直接手改；"
                        f"请使用 `python3 core/cli.py --home {home_path} task|decision|instance ...` 更新状态。",
                        bound_lead,
                        target=str(target),
                    )

            # Gate 3: Cross-lead isolation (DB truth first; shared/runtime home entries allowed; meta read-only reports/*.summary.md).
            if bound_lead:
                first = parts[0]
                if first == bound_lead:
                    continue
                db_other = _find_other_instance(conn, first, bound_lead)
                if db_other is None:
                    if first.lower() == bound_lead.lower() or is_non_instance_home_entry(first, conn=conn):
                        continue
                is_known_other = db_other is not None or _is_disk_instance_dir(home_path / first)
                if is_known_other:
                    other_lead = db_other or first
                    is_meta_summary_read = (
                        bound_role == ROLE_META
                        and not effective_write
                        and len(parts) == 3
                        and parts[1] == "reports"
                        and parts[2].endswith(".summary.md")
                    )
                    if not is_meta_summary_read:
                        hint = (
                            "总管（role=meta）仅允许只读其他大管家的 `reports/*.summary.md`"
                            if bound_role == ROLE_META
                            else f"实例 `{bound_lead}` 禁止跨界读写 `{other_lead}` 目录"
                        )
                        return _deny(
                            "cross_lead_boundary",
                            f"跨管家越界拦截：{hint}（目标：`{rel.as_posix()}`）。如需协作请通过 `core/cli.py dispatch` 或 `handoff`。",
                            bound_lead,
                            target_lead=other_lead,
                            target=str(target),
                        )

        # Gate 4: Active `ext_ref` collision block on dispatch/write operations.
        if bound_lead and conn is not None and (is_dispatch or is_write):
            if not (is_shell and _CORE_CLI_CONTROL_RE.search(shell_cmd)):
                text_chunks: list[str] = []
                _collect_strings(tool_input, text_chunks)
                refs = extract_ext_refs("\n".join(text_chunks))
                if refs:
                    active_others = [t for t in list_tasks(conn, status="active") if t["lead_name"] != bound_lead and t["ext_ref"]]
                    for cand in refs:
                        for other_task in active_others:
                            if ext_refs_match(cand, other_task["ext_ref"]):
                                owner_lead = other_task["lead_name"]
                                active_ref = other_task["ext_ref"]
                                return _deny(
                                    "ext_ref_collision",
                                    f"防撞单硬拦：外部单号 `{active_ref}` 当前正由大管家 `{owner_lead}` 活跃处理"
                                    f"（任务 `{other_task['code'] or other_task['id']}`），禁止 `{bound_lead}` 重复派发/改动。"
                                    f"如需接手请先执行：`python3 core/cli.py --home {home_path} handoff --ext-ref {active_ref} --from {owner_lead} --to {bound_lead}`。",
                                    bound_lead,
                                    ext_ref=active_ref,
                                    owner_lead=owner_lead,
                                    task_id=other_task["id"],
                                )

        raw_paths: list[str] = [str(p) for p, _ in targets]
        if isinstance(tool_input, dict):
            for k, v in tool_input.items():
                if k.lower() in _PATH_KEYS:
                    if isinstance(v, str) and v.strip():
                        raw_paths.append(v.strip())
                    elif isinstance(v, list):
                        raw_paths.extend(str(item).strip() for item in v if isinstance(item, str) and item.strip())
        dedup_paths = list(dict.fromkeys(raw_paths))

        plugin_warnings: list[Any] = []
        # Plugin gate rules execute ONLY after all 4 core hard gates have passed (plugins can never override core DENY).
        plugin_gate_evaluator = get_plugin_gate_evaluator()
        if conn is not None:
            if callable(plugin_gate_evaluator):
                tool_classes: list[str] = []
                if is_shell:
                    tool_classes.append("shell")
                if is_dispatch:
                    tool_classes.append("dispatch")
                if is_write:
                    tool_classes.append("write")
                if not tool_classes:
                    tool_classes.append("read")

                plugin_event = {
                    "tool_name": tool_name,
                    "tool_classes": tool_classes,
                    "command": shell_cmd,
                    "target_paths": dedup_paths,
                    "tool_input": tool_input,
                    "lead_name": bound_lead,
                    "lead_role": bound_role,
                    "harness": norm_harness,
                    "session_id": sid,
                }
                plugin_res = plugin_gate_evaluator(conn, home_path, plugin_event)
                if isinstance(plugin_res, dict) and plugin_res.get("decision") == "DENY":
                    return plugin_res
                if isinstance(plugin_res, dict) and plugin_res.get("warnings"):
                    plugin_warnings = list(plugin_res["warnings"])
            else:
                deny_unavail, warn_unavail = _check_unregistered_plugin_gates(conn, bound_lead)
                if deny_unavail is not None:
                    return deny_unavail
                if warn_unavail:
                    plugin_warnings.extend(warn_unavail)

        # Structured hard policy + active lease conflict guard.
        from .policy import evaluate_policy, infer_policy_action

        tool_cwd = str(cwd or "").strip()
        if not tool_cwd and isinstance(tool_input, dict):
            tool_cwd = str(tool_input.get("Cwd") or tool_input.get("cwd") or "").strip()
        inferred_action = infer_policy_action(tool_name, tool_input, shell_cmd)
        policy_res = evaluate_policy(
            conn,
            home_path,
            action=inferred_action,
            lead_name=bound_lead or "",
            session_id=sid,
            tool_name=tool_name,
            command=shell_cmd,
            target_paths=dedup_paths,
            cwd=tool_cwd,
        )
        if policy_res.get("decision") == "DENY":
            return _deny(
                "policy_denied",
                str(policy_res.get("reason") or ""),
                bound_lead,
                error_code=policy_res.get("errorCode") or "",
                matched_rules=policy_res.get("matchedRules") or [],
            )
        if policy_res.get("decision") == "REQUIRE_DECISION":
            return _deny(
                "policy_require_decision",
                str(policy_res.get("reason") or ""),
                bound_lead,
                error_code=policy_res.get("errorCode") or "",
                matched_rules=policy_res.get("matchedRules") or [],
            )

        # Optional in-memory turn budget & first-lookup guard (zero DB writes, <0.1ms, Fail-Open).
        # Naturally skipped with zero coupling when no turn_guard extension is registered.
        turn_guard_res: dict[str, Any] | None = None
        tracker = turn_tracker if turn_tracker is not None else get_default_turn_tracker()
        if bound_lead and sid and tracker is not None:
            try:
                turn_guard_res = tracker.check_pre_tool(
                    bound_lead,
                    sid,
                    tool_name,
                    tool_input,
                    turn_key=turn_key,
                    is_review_turn=is_review_turn,
                    turn_guard_mode=turn_guard_mode,
                )
            except Exception:
                turn_guard_res = None
            if turn_guard_res and turn_guard_res.get("action") == "deny":
                return _deny(
                    str(turn_guard_res.get("rule") or "turn_budget_hard_block"),
                    str(turn_guard_res.get("reason") or ""),
                    bound_lead,
                    turn_guard=turn_guard_res,
                )

        allow_out: dict[str, Any] = {"decision": "ALLOW", "rule": None, "reason": "", "lead_name": bound_lead}
        if plugin_warnings:
            allow_out["warnings"] = plugin_warnings
        if turn_guard_res is not None:
            allow_out["turn_guard"] = turn_guard_res
            if turn_guard_res.get("action") == "warn" and turn_guard_res.get("reason"):
                allow_out["soft_hint"] = str(turn_guard_res["reason"])
        return allow_out
    finally:
        if owns_conn and conn is not None:
            conn.close()
