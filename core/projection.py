"""One-way read-only Markdown projection (`<home>/<name>/state.md`).

Renders canonical SQLite kernel state into a human-readable `<home>/<name>/state.md`
stamped with `<!-- dev-lead:projection:readonly -->` and written atomically (mode 0600).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .schema import (
    PROJECTION_MARKER,
    ROLE_META,
    atomic_write_text,
    is_valid_instance_name,
    ms_to_local_minute,
    resolve_home,
)
from .task_state import normalize_task_state, resolve_row_state
from .task_titles import TASK_STATE_META


def _loads_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def _format_decision_lines(dec: dict[str, Any]) -> list[str]:
    dec_id = str(dec.get("decision_id") or "").strip()
    title = str(dec.get("title") or "").strip()
    since_ms = dec.get("since_ms")
    since_tag = f" `since:{ms_to_local_minute(int(since_ms))}`" if isinstance(since_ms, int) and since_ms > 0 else ""

    issue_id = str(dec.get("issue_id") or "").strip()
    issue_url = str(dec.get("issue_url") or "").strip()
    issue_tag = ""
    if issue_id and issue_url:
        issue_tag = f" [{issue_id}]({issue_url})"
    elif issue_id:
        issue_tag = f" `{issue_id}`"
    btid = str(dec.get("task_id") or "").strip()
    task_tag = f" `task:{btid}`" if btid else ""

    head = f"- **{dec_id} · {title}**{task_tag}{issue_tag}{since_tag}" if dec_id else f"- **{title}**{task_tag}{issue_tag}{since_tag}"
    lines = [head]

    body_lines = dec.get("body_lines") or []
    if not body_lines and dec.get("body"):
        body_lines = [ln.strip() for ln in str(dec["body"]).splitlines() if ln.strip()]
    for b_line in body_lines:
        cleaned = str(b_line).strip()
        if cleaned:
            lines.append(f"  - 背景：{cleaned}" if len(lines) == 1 else f"  - {cleaned}")

    evidences = dec.get("evidences") or []
    ev_links: list[str] = []
    for ev in evidences:
        if not isinstance(ev, dict):
            continue
        label = str(ev.get("label") or ev.get("kind") or "证据").strip()
        target = str(ev.get("rawTarget") or ev.get("url") or ev.get("path") or "").strip()
        if label and target:
            ev_links.append(f"[{label}]({target})")
    if ev_links:
        lines.append(f"  - 证据：{' | '.join(ev_links)}")

    options = dec.get("options") or []
    opt_parts: list[str] = []
    for opt in options:
        if isinstance(opt, dict):
            label = str(opt.get("label") or "").strip()
            if not label:
                continue
            opt_parts.append(f"★ {label}" if opt.get("recommended") else label)
        elif isinstance(opt, str) and opt.strip():
            opt_parts.append(opt.strip())
    if opt_parts:
        lines.append(f"  - 选项：{' | '.join(opt_parts)}")

    return lines


def _format_task_lines(task: dict[str, Any]) -> list[str]:
    code = str(task.get("code") or "").strip()
    title = str(task.get("title") or "").strip()
    parts: list[str] = []
    if code:
        parts.append(f"**{code}** {title}" if title else f"**{code}**")
    else:
        parts.append(title or str(task.get("id") or "未命名任务"))

    state = normalize_task_state(
        task.get("state"),
        lifecycle_state=task.get("lifecycle_state"),
        status=task.get("status"),
        queued=task.get("queued"),
    )
    state_label = TASK_STATE_META.get(state, (state, "", 9))[0]
    ver = int(task.get("version") or 1)
    state_note = str(task.get("state_note") or "").strip()

    meta: list[str] = [f"`{state}`({state_label}·v{ver})"]
    if state_note:
        meta.append(state_note)
    if task.get("ext_ref"):
        meta.append(f"`{task['ext_ref']}`")
    if task.get("agent_id"):
        tier = " [flash]" if str(task.get("model_tier") or "").lower() == "flash" else ""
        meta.append(f"`agent={task['agent_id']}{tier}`")
    deps = task.get("depends_on") or []
    if deps:
        meta.append(f"`after:{', '.join(str(d) for d in deps)}`")
    started_at_ms = task.get("started_at_ms")
    if isinstance(started_at_ms, int) and started_at_ms > 0:
        meta.append(f"`started:{ms_to_local_minute(started_at_ms)}`")
    if task.get("summary_path"):
        meta.append(f"`{task['summary_path']}`")

    suffix = f"（{' | '.join(meta)}）" if meta else ""
    lines = [f"- {parts[0]}{suffix}"]
    for sub in task.get("sublines") or []:
        cleaned = str(sub).strip()
        if cleaned:
            lines.append(f"  - {cleaned}")
    return lines


def render_state_markdown(
    instance: dict[str, Any],
    active_tasks: list[dict[str, Any]],
    pending_decisions: list[dict[str, Any]],
) -> str:
    """Render a pure human-readable read-only Markdown view of one instance."""
    name = str(instance["name"])
    header = str(instance.get("header") or "").strip()
    role = str(instance.get("role") or "lead").strip().lower()
    scope = str(instance.get("scope") or "").strip() or "（待补充）"
    repos = [str(r).strip() for r in (instance.get("repos") or []) if str(r).strip()]
    keywords = [str(k).strip() for k in (instance.get("keywords") or []) if str(k).strip()]
    updated_at_ms = int(instance.get("updated_at_ms") or 0)
    updated_text = (
        ms_to_local_minute(updated_at_ms)
        if updated_at_ms > 0
        else str(instance.get("updated_at_text") or "").strip()
    )
    workspace = str(instance.get("workspace") or "").strip() or "（待补充）"
    monitors = [str(m).strip() for m in (instance.get("monitors") or []) if str(m).strip()]
    key_decisions = [str(d).strip() for d in (instance.get("key_decisions") or []) if str(d).strip()]
    rules_md = str(instance.get("rules_md") or "").strip()

    lines: list[str] = [PROJECTION_MARKER, f"# {name}", ""]
    if header:
        lines.append(f"专属前缀：{header}")
    if role == ROLE_META:
        lines.append("角色：meta")
    lines.append(f"负责范围：{scope}")
    if repos:
        lines.append(f"适用仓库：{', '.join(repos)}")
    if keywords:
        lines.append(f"关键词：{', '.join(keywords)}")
    if updated_text:
        lines.append(f"更新时间：{updated_text}")

    lines.extend(["", "## 环境与监听", f"- 工作目录：{workspace}"])
    if monitors:
        for mon in monitors:
            lines.append(f"- 当前监听：{mon}")
    else:
        lines.append("- 当前监听：（无）")

    lines.extend(["", "## 待拍板"])
    if pending_decisions:
        for dec in pending_decisions:
            lines.extend(_format_decision_lines(dec))
    else:
        lines.append("- （无）")

    lines.extend(["", "## 进行中"])
    if active_tasks:
        for task in active_tasks:
            lines.extend(_format_task_lines(task))
    else:
        lines.append("- （无）")

    lines.extend(["", "## 关键决策"])
    if key_decisions:
        for kd in key_decisions:
            lines.append(f"- {kd}")
    else:
        lines.append("- （无）")

    if rules_md:
        lines.extend(["", "## 专属角色与规则", rules_md])

    return "\n".join(lines) + "\n"


def render_state_md(conn: sqlite3.Connection, home: str | Path, instance_name: str) -> Path:
    """Query DB for `instance_name` and atomically write read-only `<home>/<name>/state.md` (0600)."""
    if not is_valid_instance_name(instance_name):
        raise ValueError(f"Invalid instance name: {instance_name!r}")

    row = conn.execute("SELECT * FROM instances WHERE name = ?", (instance_name,)).fetchone()
    if row is None:
        raise FileNotFoundError(f"Instance not found in DB: {instance_name}")

    row_keys = row.keys()
    inst_dict: dict[str, Any] = {
        "name": row["name"],
        "role": row["role"],
        "scope": row["scope"],
        "repos": _loads_list(row["repos_json"]),
        "keywords": _loads_list(row["keywords_json"]),
        "header": row["header"],
        "workspace": row["workspace"],
        "monitors": _loads_list(row["monitors_json"]),
        "key_decisions": _loads_list(row["key_decisions_json"]),
        "rules_md": str(row["rules_md"] or "") if "rules_md" in row_keys else "",
        "updated_at_text": row["updated_at_text"],
        "updated_at_ms": int(row["updated_at_ms"]),
    }

    task_rows = conn.execute(
        "SELECT * FROM tasks WHERE lead_name = ? AND status = 'active' ORDER BY created_at_ms ASC, id ASC",
        (instance_name,),
    ).fetchall()
    active_tasks = [
        {
            "id": r["id"],
            "code": r["code"],
            "title": r["title"],
            "state": resolve_row_state(r),
            "state_note": str(r["state_note"] or "") if "state_note" in r.keys() else "",
            "version": int(r["version"] or 1) if "version" in r.keys() else 1,
            "ext_ref": r["ext_ref"],
            "agent_id": r["agent_id"],
            "model_tier": r["model_tier"],
            "summary_path": r["summary_path"],
            "depends_on": _loads_list(r["depends_on_json"]),
            "sublines": _loads_list(r["sublines_json"]),
            "queued": bool(r["queued"]),
            "started_at_ms": r["started_at_ms"],
        }
        for r in task_rows
    ]

    dec_rows = conn.execute(
        "SELECT * FROM decisions WHERE lead_name = ? AND status = 'pending' ORDER BY since_ms ASC, decision_id ASC",
        (instance_name,),
    ).fetchall()
    pending_decisions = [
        {
            "id": r["id"],
            "decision_id": r["decision_id"],
            "task_id": str(r["task_id"] or "") if "task_id" in r.keys() else "",
            "title": r["title"],
            "body": r["body"],
            "body_lines": _loads_list(r["body_lines_json"]),
            "issue_id": r["issue_id"],
            "issue_url": r["issue_url"],
            "options": _loads_list(r["options_json"]),
            "evidences": _loads_list(r["evidences_json"]),
            "since_ms": int(r["since_ms"]),
        }
        for r in dec_rows
    ]

    content = render_state_markdown(inst_dict, active_tasks, pending_decisions)
    home_path = resolve_home(home)
    inst_dir = home_path / instance_name
    (inst_dir / "reports").mkdir(parents=True, exist_ok=True)
    state_path = inst_dir / "state.md"
    atomic_write_text(state_path, content, mode=0o600)
    return state_path


def is_readonly_projection_file(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            first_line = handle.readline().strip()
        return first_line == PROJECTION_MARKER
    except OSError:
        return False
