"""Incremental Outbox sync client with 3-tier privacy domains & hard redline scrubbing.

Privacy domains (strictest wins: `local_only` < `metadata_only` < `shared`):
  - `local_only`:    Events NEVER leave the machine.
  - `metadata_only`: Only sanitized IDs, titles, statuses, counts, and timestamps.
  - `shared`:        Full portable collaboration fields (bounded brief, options, relative evidence refs).

Hard redlines enforced across ALL domains (including `shared`):
  - Never transmit source code snippets / diffs, full conversation transcripts, full logs,
    machine-local absolute paths (`workspace`, `owner_cwd`, `/Users/...`, `/home/...`, `C:\\...`),
    `local.md` contents/paths, or protected device UDIDs/serials.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .errors import ERROR_INVALID_ARGS, ERROR_LEASE_EXPIRED, KernelError
from .layers import load_local_rules
from .policy import parse_policy_document
from .schema import bump_rev, schedule_projection, tx
from .store_comms import get_meta, set_meta
from .store_runs import list_outbox_events
from .sync import get_or_create_host_id
from .sync_envelope import sanitize_summary_path
from .utils import OUTBOX_DOMAINS, jdumps, jloads, now_ms, resolve_home

HUB_CONFIG_META_KEY = "hub.config"
HUB_DOMAINS_META_KEY = "hub.domains"
HUB_PULL_CURSOR_META_KEY = "hub.pull_cursor"
HUB_APPLIED_EVENTS_META_KEY = "hub.applied_events"
MAX_APPLIED_EVENT_HISTORY = 2000

_DOMAIN_RANK: dict[str, int] = {
    "local_only": 0,
    "metadata_only": 1,
    "shared": 2,
}

# Hard-blocked keys stripped unconditionally in every domain.
_FORBIDDEN_KEY_NORMS: frozenset[str] = frozenset({
    "workspace", "ownercwd", "cwd", "rootpath", "home", "homedir", "localpath",
    "ownersession", "sessionid", "conversationid", "agentid",
    "localmd", "localrules", "devleadlocal",
    "transcript", "rawtranscript", "messages", "conversationhistory", "chatlog", "prompt",
    "sourcecode", "codesnippet", "snippet", "diff", "patch", "filecontent", "rawfile",
    "fulllog", "rawlog", "logcontent", "logpath", "stdout", "stderr", "stacktrace",
    "udid", "deviceudid", "deviceserial", "serial", "serialnumber", "protecteddevices",
    "token", "bearertoken", "secret", "password", "apikey", "authorization",
})

# Keys permitted in `metadata_only` payload (strict allowlist).
_METADATA_ONLY_KEYS: frozenset[str] = frozenset({
    "leadName", "lead_name", "name", "role", "code", "title", "status",
    "lifecycleState", "lifecycle_state", "taskType", "task_type",
    "verificationLevel", "verification_level", "healthObservation", "health_observation",
    "healthStatus", "health_status", "taskId", "task_id", "decisionId", "decision_id",
    "decisionUuid", "decisionKey", "key", "optionId", "selectedOption", "optionCount",
    "version", "expectedVersion", "deliveryState", "delivery_state", "deliveryId",
    "requestId", "undoUntilMs", "sinceMs", "updatedAtMs", "expiresAtMs", "counts",
    "stateVersion", "revision", "issueId", "harness", "ownerLead", "reason",
    "memoryId", "scope", "projectId", "kind", "sourceRef", "supersededBy", "validUntilMs",
})

# Hard redline content scrubbers.
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_DIFF_BLOCK_RE = re.compile(r"(?m)^(?:diff --git .*|@@ -\d+,\d+ \+\d+,\d+ @@.*)$")
_UNIX_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:Users|home|private|var|tmp|opt|etc|root|Volumes|mnt|srv)/[^\s\"'`<>)}\],;]+"
)
_WIN_ABS_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\s\"'`<>)}\],;]+")
_LOCAL_MD_REF_RE = re.compile(r"(?:\.dev-lead\.local\.md|\blocal\.md\b)", re.IGNORECASE)
_IOS_UDID_RE = re.compile(
    r"\b(?:[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}|[0-9A-Fa-f]{40})\b"
)


def _norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key or "").strip().lower())


def normalize_domain(raw: str | None, default: str = "metadata_only") -> str:
    clean = str(raw or "").strip().lower()
    if clean in OUTBOX_DOMAINS:
        return clean
    return default


def collect_protected_device_tokens(
    home: str | Path | None = None,
    extra: list[str] | tuple[str, ...] | set[str] | None = None,
) -> set[str]:
    """Collect protected device UDIDs/serials from `<home>/local.md`, `preferences.md`, and overrides."""
    tokens: set[str] = set()
    for item in extra or ():
        s = str(item or "").strip()
        if len(s) >= 4:
            tokens.add(s)
    if home is not None:
        home_path = resolve_home(home)
        try:
            local_doc = load_local_rules(home_path)
            if local_doc.get("exists") and local_doc.get("text"):
                parsed = parse_policy_document(local_doc["text"], source="local.md")
                for dev in parsed.get("protected_devices") or ():
                    if len(str(dev).strip()) >= 4:
                        tokens.add(str(dev).strip())
        except Exception:
            pass
        pref_path = home_path / "preferences.md"
        if pref_path.is_file():
            try:
                parsed = parse_policy_document(pref_path.read_text(encoding="utf-8", errors="replace"), source="preferences.md")
                for dev in parsed.get("protected_devices") or ():
                    if len(str(dev).strip()) >= 4:
                        tokens.add(str(dev).strip())
            except Exception:
                pass
    return tokens


def _scrub_string(text: str, protected_tokens: set[str], *, max_len: int = 800) -> str:
    s = str(text or "")
    if not s:
        return ""
    s = _FENCED_CODE_RE.sub("[code-redacted]", s)
    s = _DIFF_BLOCK_RE.sub("[diff-redacted]", s)
    s = _UNIX_ABS_PATH_RE.sub("[path-redacted]", s)
    s = _WIN_ABS_PATH_RE.sub("[path-redacted]", s)
    s = _LOCAL_MD_REF_RE.sub("[local-redacted]", s)
    s = _IOS_UDID_RE.sub("[device-redacted]", s)
    for tok in protected_tokens:
        if tok and tok in s:
            s = s.replace(tok, "[device-redacted]")
    if len(s) > max_len:
        s = s[:max_len].rstrip() + "…"
    return s


def _scrub_value(val: Any, protected_tokens: set[str], *, depth: int = 0) -> Any:
    if depth > 6:
        return ""
    if isinstance(val, str):
        return _scrub_string(val, protected_tokens)
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    if isinstance(val, list):
        return [_scrub_value(item, protected_tokens, depth=depth + 1) for item in val[:50]]
    if isinstance(val, dict):
        cleaned: dict[str, Any] = {}
        for k, v in val.items():
            nk = _norm_key(k)
            if nk in _FORBIDDEN_KEY_NORMS:
                continue
            if nk == "summarypath":
                safe_p = sanitize_summary_path(v)
                if safe_p:
                    cleaned[str(k)] = _scrub_string(safe_p, protected_tokens, max_len=240)
                continue
            cleaned[str(k)] = _scrub_value(v, protected_tokens, depth=depth + 1)
        return cleaned
    return _scrub_string(str(val), protected_tokens)


def get_hub_domain_config(conn: sqlite3.Connection) -> dict[str, Any]:
    parsed = jloads(get_meta(conn, HUB_DOMAINS_META_KEY, "{}"), {})
    if not isinstance(parsed, dict):
        parsed = {}
    default_dom = normalize_domain(parsed.get("default"), default="metadata_only")
    instances = parsed.get("instances") if isinstance(parsed.get("instances"), dict) else {}
    projects = parsed.get("projects") if isinstance(parsed.get("projects"), dict) else {}
    return {
        "default": default_dom,
        "instances": {str(k): normalize_domain(v, default_dom) for k, v in instances.items()},
        "projects": {str(k): normalize_domain(v, default_dom) for k, v in projects.items()},
    }


def set_hub_domain_config(
    conn: sqlite3.Connection,
    *,
    default: str | None = None,
    instance_domains: dict[str, str] | None = None,
    project_domains: dict[str, str] | None = None,
) -> dict[str, Any]:
    cfg = get_hub_domain_config(conn)
    if default is not None:
        clean_def = str(default).strip().lower()
        if clean_def not in OUTBOX_DOMAINS:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid privacy domain: {default!r}")
        cfg["default"] = clean_def
    for k, v in (instance_domains or {}).items():
        clean_v = str(v).strip().lower()
        if clean_v not in OUTBOX_DOMAINS:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid privacy domain for instance {k!r}: {v!r}")
        cfg["instances"][str(k).strip()] = clean_v
    for k, v in (project_domains or {}).items():
        clean_v = str(v).strip().lower()
        if clean_v not in OUTBOX_DOMAINS:
            raise KernelError(ERROR_INVALID_ARGS, f"Invalid privacy domain for project {k!r}: {v!r}")
        cfg["projects"][str(k).strip()] = clean_v
    set_meta(conn, HUB_DOMAINS_META_KEY, jdumps(cfg))
    return cfg


def resolve_effective_domain(
    event: dict[str, Any],
    *,
    domain_config: dict[str, Any] | None = None,
) -> str:
    """Resolve effective outbound privacy domain for an event (strictest applicable rule wins)."""
    cfg = domain_config or {"default": "metadata_only", "instances": {}, "projects": {}}
    ev_dom = normalize_domain(event.get("domain"), default="metadata_only")
    if ev_dom == "local_only":
        return "local_only"

    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    lead = str(payload.get("leadName") or payload.get("lead_name") or payload.get("name") or "").strip()
    if not lead and event.get("entity_type") == "instance":
        lead = str(event.get("entity_id") or "").strip()
    project_id = str(payload.get("projectId") or payload.get("project_id") or "").strip()

    inst_map = cfg.get("instances") if isinstance(cfg.get("instances"), dict) else {}
    proj_map = cfg.get("projects") if isinstance(cfg.get("projects"), dict) else {}
    configured_candidates: list[str] = []
    if lead and lead in inst_map:
        configured_candidates.append(normalize_domain(inst_map[lead]))
    if project_id and project_id in proj_map:
        configured_candidates.append(normalize_domain(proj_map[project_id]))
    if not configured_candidates:
        configured_candidates.append(normalize_domain(cfg.get("default"), default="metadata_only"))

    # Pick strictest configured domain among project/instance settings; never upgrade local_only.
    strictest_cfg = min(configured_candidates, key=lambda d: _DOMAIN_RANK.get(d, 0))
    return strictest_cfg


def sanitize_outbox_event(
    event: dict[str, Any],
    *,
    domain: str,
    home: str | Path | None = None,
    protected_devices: list[str] | tuple[str, ...] | set[str] | None = None,
) -> dict[str, Any] | None:
    """Apply 3-tier domain policy and unconditional hard-redline scrubbing to an outbox event.

    Returns `None` for `local_only` events (must never leave the machine).
    """
    eff_domain = normalize_domain(domain, default="local_only")
    if eff_domain == "local_only":
        return None

    protected_tokens = collect_protected_device_tokens(home=home, extra=protected_devices)
    raw_payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    scrubbed_all = _scrub_value(raw_payload, protected_tokens)
    if not isinstance(scrubbed_all, dict):
        scrubbed_all = {}

    if eff_domain == "metadata_only":
        payload_out: dict[str, Any] = {}
        for k, v in scrubbed_all.items():
            if k in _METADATA_ONLY_KEYS:
                if k == "title" and isinstance(v, str):
                    payload_out[k] = v[:140]
                else:
                    payload_out[k] = v
        # Preserve option count without leaking detailed body/options in metadata_only mode.
        if "options" in raw_payload and isinstance(raw_payload.get("options"), list) and "optionCount" not in payload_out:
            payload_out["optionCount"] = len(raw_payload["options"])
    else:
        payload_out = scrubbed_all
        # In shared mode, keep decision body concise (<= 3 lines / 600 chars) and scrub fenced code in bodyLines too.
        if "body" in payload_out and isinstance(payload_out["body"], str):
            lines = [ln.strip() for ln in payload_out["body"].splitlines() if ln.strip()][:6]
            payload_out["body"] = "\n".join(lines)[:600]
            if "bodyLines" in payload_out:
                payload_out["bodyLines"] = lines
        elif "bodyLines" in payload_out and isinstance(payload_out["bodyLines"], list):
            joined = _scrub_string("\n".join(str(x) for x in payload_out["bodyLines"]), protected_tokens, max_len=600)
            payload_out["bodyLines"] = [ln.strip() for ln in joined.splitlines() if ln.strip()][:6]
        if "evidences" in payload_out and isinstance(payload_out["evidences"], list):
            safe_evs: list[dict[str, Any]] = []
            for ev in payload_out["evidences"][:10]:
                if not isinstance(ev, dict):
                    continue
                ev_copy = {
                    k: v for k, v in ev.items()
                    if k in ("kind", "label", "title", "summary", "result", "verificationLevel")
                }
                if "path" in ev:
                    sp = sanitize_summary_path(ev.get("path"))
                    if sp:
                        ev_copy["path"] = sp
                safe_evs.append(ev_copy)
            payload_out["evidences"] = safe_evs

    entity_id = _scrub_string(str(event.get("entity_id") or ""), protected_tokens, max_len=160)
    return {
        "event_id": str(event.get("event_id") or "").strip(),
        "host_id": str(event.get("host_id") or "").strip(),
        "domain": eff_domain,
        "entity_type": str(event.get("entity_type") or "").strip(),
        "entity_id": entity_id,
        "op": str(event.get("op") or "").strip(),
        "epoch": int(event.get("epoch") or 0),
        "expected_revision": str(event.get("expected_revision") or "").strip(),
        "payload": payload_out,
        "created_at_ms": int(event.get("created_at_ms") or now_ms()),
    }


def _hub_http_json(
    method: str,
    hub_url: str,
    path: str,
    token: str,
    *,
    body: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    base = str(hub_url or "").strip().rstrip("/")
    if not base:
        raise KernelError(ERROR_INVALID_ARGS, "hub_url must not be empty")
    url = f"{base}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {"ok": True}
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            exc.close()
        except Exception:
            pass
        try:
            parsed = json.loads(raw_err) if raw_err.strip() else {}
        except json.JSONDecodeError:
            parsed = {}
        err_code = str(parsed.get("errorCode") or ("LEASE_EXPIRED" if exc.code == 409 else f"HTTP_{exc.code}"))
        msg = str(parsed.get("error") or f"Hub HTTP {exc.code}: {raw_err[:200]}")
        raise KernelError(err_code, msg, details={**(parsed.get("details") or {}), "httpStatus": exc.code}) from exc


def _load_applied_event_ids(conn: sqlite3.Connection) -> list[str]:
    parsed = jloads(get_meta(conn, HUB_APPLIED_EVENTS_META_KEY, "[]"), [])
    return [str(x) for x in parsed if isinstance(x, str)] if isinstance(parsed, list) else []


def _save_applied_event_ids(conn: sqlite3.Connection, ids: list[str]) -> None:
    trimmed = ids[-MAX_APPLIED_EVENT_HISTORY:]
    set_meta(conn, HUB_APPLIED_EVENTS_META_KEY, jdumps(trimmed))


def _ensure_instance_row(conn: sqlite3.Connection, lead_name: str, ts: int, *, payload: dict[str, Any] | None = None) -> None:
    clean = str(lead_name or "").strip()
    if not clean:
        return
    p = payload or {}
    existing = conn.execute("SELECT name FROM instances WHERE name = ?", (clean,)).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO instances (
                name, role, scope, repos_json, keywords_json, header, workspace,
                monitors_json, key_decisions_json, rules_md, updated_at_text, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, '', '[]', ?, ?, '', ?, ?)
            """,
            (
                clean,
                str(p.get("role") or "lead"),
                str(p.get("scope") or ""),
                jdumps(p.get("repos") or []),
                jdumps(p.get("keywords") or []),
                str(p.get("header") or ""),
                jdumps(p.get("key_decisions") or []),
                str(p.get("rules_md") or ""),
                ts,
                ts,
            ),
        )
    elif payload:
        conn.execute(
            """
            UPDATE instances
            SET role = COALESCE(NULLIF(?, ''), role),
                scope = CASE WHEN ? != '' THEN ? ELSE scope END,
                header = CASE WHEN ? != '' THEN ? ELSE header END,
                updated_at_ms = MAX(updated_at_ms, ?)
            WHERE name = ?
            """,
            (
                str(p.get("role") or ""),
                str(p.get("scope") or ""), str(p.get("scope") or ""),
                str(p.get("header") or ""), str(p.get("header") or ""),
                ts, clean,
            ),
        )


def apply_pulled_events(
    conn: sqlite3.Connection,
    home: str | Path,
    events: list[dict[str, Any]],
    *,
    local_host_id: str = "",
) -> dict[str, Any]:
    """Idempotently apply remote Hub outbox events into local SQLite without re-emitting outbox loops."""
    applied_list = _load_applied_event_ids(conn)
    applied_set = set(applied_list)
    applied_count = 0
    skipped_count = 0
    affected_leads: set[str] = set()
    ts_now = now_ms()

    with tx(conn):
        for ev in events:
            eid = str(ev.get("event_id") or "").strip()
            if not eid or eid in applied_set:
                skipped_count += 1
                continue
            src_host = str(ev.get("host_id") or "").strip()
            if local_host_id and src_host == local_host_id:
                skipped_count += 1
                continue

            etype = str(ev.get("entity_type") or "").strip().lower()
            ent_id = str(ev.get("entity_id") or "").strip()
            op = str(ev.get("op") or "").strip().lower()
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            ev_ts = int(ev.get("created_at_ms") or ts_now)
            lead = str(payload.get("leadName") or payload.get("lead_name") or "").strip()

            if etype == "instance":
                inst_name = str(payload.get("name") or ent_id).strip()
                if inst_name:
                    _ensure_instance_row(conn, inst_name, ev_ts, payload=payload)
                    affected_leads.add(inst_name)
            elif etype == "task" and ent_id:
                if lead:
                    _ensure_instance_row(conn, lead, ev_ts)
                    affected_leads.add(lead)
                existing = conn.execute("SELECT * FROM tasks WHERE id = ?", (ent_id,)).fetchone()
                life = str(payload.get("lifecycleState") or payload.get("lifecycle_state") or "").strip()
                status = str(payload.get("status") or "").strip()
                if not status:
                    if life in ("delivered", "archived") or op in ("delivered", "archived"):
                        status = "done"
                    elif life == "cancelled" or op == "cancelled":
                        status = "cancelled"
                    else:
                        status = "active"
                if not life:
                    life = "delivered" if status == "done" else ("cancelled" if status == "cancelled" else "running")
                vlevel = str(payload.get("verificationLevel") or payload.get("verification_level") or "UNVERIFIED").strip()
                title = str(payload.get("title") or (existing["title"] if existing else ent_id)).strip()
                code = str(payload.get("code") or (existing["code"] if existing else "")).strip()
                task_type = str(payload.get("taskType") or payload.get("task_type") or (existing["task_type"] if existing else "general")).strip()
                rev = str(ev.get("expected_revision") or payload.get("revision") or (existing["revision"] if existing else "")).strip()
                summary_path = sanitize_summary_path(payload.get("summaryPath") or payload.get("summary_path") or (existing["summary_path"] if existing else ""))
                if existing is None and lead:
                    conn.execute(
                        """
                        INSERT INTO tasks (
                            id, lead_name, code, title, status, lifecycle_state, task_type,
                            verification_level, current_run_id, revision, summary_path,
                            depends_on_json, sublines_json, raw_text, queued,
                            created_at_ms, updated_at_ms, completed_at_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, '[]', '', ?, ?, ?, ?)
                        """,
                        (
                            ent_id, lead, code, title, status, life, task_type, vlevel, rev,
                            summary_path, jdumps(payload.get("dependsOn") or []),
                            1 if life == "queued" else 0, ev_ts, ev_ts,
                            ev_ts if status != "active" else None,
                        ),
                    )
                elif existing is not None:
                    conn.execute(
                        """
                        UPDATE tasks
                        SET code = CASE WHEN ? != '' THEN ? ELSE code END,
                            title = CASE WHEN ? != '' THEN ? ELSE title END,
                            status = ?, lifecycle_state = ?, task_type = ?,
                            verification_level = CASE WHEN ? != '' THEN ? ELSE verification_level END,
                            revision = CASE WHEN ? != '' THEN ? ELSE revision END,
                            summary_path = CASE WHEN ? != '' THEN ? ELSE summary_path END,
                            updated_at_ms = MAX(updated_at_ms, ?),
                            completed_at_ms = CASE WHEN ? != 'active' THEN COALESCE(completed_at_ms, ?) ELSE completed_at_ms END
                        WHERE id = ?
                        """,
                        (
                            code, code, title, title, status, life, task_type,
                            vlevel, vlevel, rev, rev, summary_path, summary_path,
                            ev_ts, status, ev_ts, ent_id,
                        ),
                    )
            elif etype == "decision" and ent_id:
                if lead:
                    _ensure_instance_row(conn, lead, ev_ts)
                    affected_leads.add(lead)
                dec_code = str(payload.get("decisionId") or payload.get("decision_id") or "").strip()
                if not dec_code and "::" in str(payload.get("key") or ""):
                    dec_code = str(payload["key"]).split("::", 1)[1].strip()
                existing = conn.execute("SELECT * FROM decisions WHERE id = ?", (ent_id,)).fetchone()
                if existing is None and lead and dec_code:
                    existing = conn.execute(
                        "SELECT * FROM decisions WHERE lead_name = ? AND decision_id = ?",
                        (lead, dec_code),
                    ).fetchone()
                status = str(payload.get("status") or ("resolved" if op == "resolved" else ("cancelled" if op == "cancelled" else "pending"))).strip()
                ver = int(payload.get("version") or 1)
                title = str(payload.get("title") or (existing["title"] if existing else dec_code or ent_id)).strip()
                body = str(payload.get("body") or (existing["body"] if existing else ""))
                body_lines = payload.get("bodyLines") if isinstance(payload.get("bodyLines"), list) else (
                    jloads(existing["body_lines_json"], []) if existing else [ln.strip() for ln in body.splitlines() if ln.strip()]
                )
                options = payload.get("options") if isinstance(payload.get("options"), list) else (
                    jloads(existing["options_json"], []) if existing else []
                )
                if existing is None and lead and dec_code:
                    conn.execute(
                        """
                        INSERT INTO decisions (
                            id, lead_name, decision_id, title, body, body_lines_json,
                            issue_id, issue_url, options_json, evidences_json, raw_markdown,
                            status, since_ms, since_source, version, delivery_state,
                            resolved_option, resolved_note, created_at_ms, updated_at_ms, resolved_at_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, 'sync', ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ent_id, lead, dec_code, title, body, jdumps(body_lines),
                            str(payload.get("issueId") or ""), str(payload.get("issueUrl") or ""),
                            jdumps(options), jdumps(payload.get("evidences") or []),
                            status, int(payload.get("sinceMs") or ev_ts), ver,
                            str(payload.get("deliveryState") or ""),
                            str(payload.get("resolvedOption") or ""), str(payload.get("resolvedNote") or ""),
                            ev_ts, ev_ts, ev_ts if status != "pending" else None,
                        ),
                    )
                elif existing is not None:
                    conn.execute(
                        """
                        UPDATE decisions
                        SET title = CASE WHEN ? != '' THEN ? ELSE title END,
                            body = CASE WHEN ? != '' THEN ? ELSE body END,
                            body_lines_json = CASE WHEN ? != '[]' THEN ? ELSE body_lines_json END,
                            options_json = CASE WHEN ? != '[]' THEN ? ELSE options_json END,
                            status = ?,
                            version = MAX(version, ?),
                            delivery_state = CASE WHEN ? != '' THEN ? ELSE delivery_state END,
                            resolved_option = CASE WHEN ? != '' THEN ? ELSE resolved_option END,
                            resolved_note = CASE WHEN ? != '' THEN ? ELSE resolved_note END,
                            updated_at_ms = MAX(updated_at_ms, ?),
                            resolved_at_ms = CASE WHEN ? != 'pending' THEN COALESCE(resolved_at_ms, ?) ELSE resolved_at_ms END
                        WHERE id = ?
                        """,
                        (
                            title, title, body, body, jdumps(body_lines), jdumps(body_lines),
                            jdumps(options), jdumps(options), status, ver,
                            str(payload.get("deliveryState") or ""), str(payload.get("deliveryState") or ""),
                            str(payload.get("resolvedOption") or ""), str(payload.get("resolvedOption") or ""),
                            str(payload.get("resolvedNote") or ""), str(payload.get("resolvedNote") or ""),
                            ev_ts, status, ev_ts, existing["id"],
                        ),
                    )
            elif etype == "decision_delivery" and ent_id:
                dec_uuid = str(payload.get("decisionUuid") or "").strip()
                dec_key = str(payload.get("decisionKey") or "").strip()
                if not lead and "::" in dec_key:
                    lead = dec_key.split("::", 1)[0].strip()
                if lead:
                    _ensure_instance_row(conn, lead, ev_ts)
                    affected_leads.add(lead)
                req_id = str(payload.get("requestId") or f"hub-{ent_id}").strip()
                opt_id = str(payload.get("optionId") or payload.get("selectedOption") or "").strip()
                note = str(payload.get("note") or "").strip()
                ver = int(payload.get("version") or 1)
                undo_until = int(payload.get("undoUntilMs") or 0)
                state = op if op in ("queued", "claimed", "executing", "applied", "failed", "undone") else "queued"
                conn.execute(
                    """
                    INSERT INTO decision_deliveries (
                        delivery_id, decision_uuid, decision_key, lead_name, option_id, note,
                        request_id, expected_version, state, undo_until_ms, claimed_by,
                        claim_expires_at_ms, attempt_count, last_error, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', NULL, 0, ?, ?, ?)
                    ON CONFLICT(delivery_id) DO UPDATE SET
                        state = excluded.state,
                        undo_until_ms = CASE WHEN excluded.undo_until_ms > 0 THEN excluded.undo_until_ms ELSE decision_deliveries.undo_until_ms END,
                        last_error = CASE WHEN excluded.last_error != '' THEN excluded.last_error ELSE decision_deliveries.last_error END,
                        updated_at_ms = MAX(decision_deliveries.updated_at_ms, excluded.updated_at_ms)
                    """,
                    (
                        ent_id, dec_uuid, dec_key, lead, opt_id, note, req_id, max(1, ver - 1),
                        state, undo_until, str(payload.get("error") or payload.get("reason") or ""),
                        ev_ts, ev_ts,
                    ),
                )
                if dec_uuid:
                    if state == "undone":
                        conn.execute(
                            "UPDATE decisions SET status = 'pending', pending_ack_json = NULL, delivery_state = 'undone', version = MAX(version, ?), updated_at_ms = MAX(updated_at_ms, ?) WHERE id = ?",
                            (ver, ev_ts, dec_uuid),
                        )
                    else:
                        conn.execute(
                            "UPDATE decisions SET delivery_state = ?, version = MAX(version, ?), updated_at_ms = MAX(updated_at_ms, ?) WHERE id = ?",
                            (state, ver, ev_ts, dec_uuid),
                        )
            elif etype == "lease" and ":" in ent_id:
                rtype, rid = ent_id.split(":", 1)
                epoch = int(ev.get("epoch") or 1)
                expires = int(payload.get("expiresAtMs") or 0) if op != "released" else 0
                conn.execute(
                    """
                    INSERT INTO leases (
                        resource_type, resource_id, owner_host, owner_session, owner_lead,
                        epoch, acquired_at_ms, expires_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(resource_type, resource_id) DO UPDATE SET
                        owner_host = CASE WHEN excluded.epoch >= leases.epoch THEN excluded.owner_host ELSE leases.owner_host END,
                        owner_session = CASE WHEN excluded.epoch >= leases.epoch THEN excluded.owner_session ELSE leases.owner_session END,
                        owner_lead = CASE WHEN excluded.epoch >= leases.epoch THEN excluded.owner_lead ELSE leases.owner_lead END,
                        epoch = MAX(leases.epoch, excluded.epoch),
                        expires_at_ms = CASE WHEN excluded.epoch >= leases.epoch THEN excluded.expires_at_ms ELSE leases.expires_at_ms END,
                        updated_at_ms = MAX(leases.updated_at_ms, excluded.updated_at_ms)
                    """,
                    (
                        rtype, rid, src_host, str(payload.get("ownerSession") or ""),
                        str(payload.get("ownerLead") or ""), epoch, ev_ts, expires, ev_ts,
                    ),
                )

            applied_set.add(eid)
            applied_list.append(eid)
            applied_count += 1

        if applied_count > 0:
            _save_applied_event_ids(conn, applied_list)
            bump_rev(conn, home)
            for lead_name in sorted(affected_leads):
                schedule_projection(conn, home, lead_name)

    return {
        "ok": True,
        "appliedCount": applied_count,
        "skippedCount": skipped_count,
        "affectedLeads": sorted(affected_leads),
    }


def push_outbox(
    conn: sqlite3.Connection,
    hub_url: str,
    token: str,
    *,
    home: str | Path | None = None,
    host_id: str = "",
    domain_config: dict[str, Any] | None = None,
    protected_devices: list[str] | tuple[str, ...] | set[str] | None = None,
    limit: int = 200,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Push unsynced local `outbox_events` to the Hub after privacy-domain & hard-redline filtering."""
    eff_host = str(host_id or "").strip() or get_or_create_host_id(conn)
    eff_cfg = domain_config if domain_config is not None else get_hub_domain_config(conn)
    pending = list_outbox_events(conn, unsynced_only=True, limit=limit)

    outbound: list[dict[str, Any]] = []
    outbound_seqs: list[int] = []
    local_only_seqs: list[int] = []

    for ev in pending:
        eff_domain = resolve_effective_domain(ev, domain_config=eff_cfg)
        if eff_domain == "local_only":
            local_only_seqs.append(int(ev["seq"]))
            continue
        sanitized = sanitize_outbox_event(
            {**ev, "host_id": eff_host},
            domain=eff_domain,
            home=home,
            protected_devices=protected_devices,
        )
        if sanitized is None:
            local_only_seqs.append(int(ev["seq"]))
            continue
        outbound.append(sanitized)
        outbound_seqs.append(int(ev["seq"]))

    ts = now_ms()
    if not outbound:
        if local_only_seqs:
            with tx(conn):
                placeholders = ",".join("?" for _ in local_only_seqs)
                conn.execute(f"UPDATE outbox_events SET synced_at_ms = ? WHERE seq IN ({placeholders})", [ts, *local_only_seqs])
        return {
            "ok": True,
            "hostId": eff_host,
            "pushedCount": 0,
            "deduplicatedCount": 0,
            "localOnlySkippedCount": len(local_only_seqs),
            "cursor": int(get_meta(conn, HUB_PULL_CURSOR_META_KEY, "0") or 0),
        }

    resp = _hub_http_json(
        "POST",
        hub_url,
        "/api/v1/events/push",
        token,
        body={"hostId": eff_host, "events": outbound},
        timeout=timeout,
    )
    all_done_seqs = outbound_seqs + local_only_seqs
    with tx(conn):
        placeholders = ",".join("?" for _ in all_done_seqs)
        conn.execute(f"UPDATE outbox_events SET synced_at_ms = ? WHERE seq IN ({placeholders})", [ts, *all_done_seqs])

    return {
        "ok": True,
        "hostId": eff_host,
        "pushedCount": int(resp.get("acceptedCount", len(outbound))),
        "deduplicatedCount": int(resp.get("deduplicatedCount", 0)),
        "localOnlySkippedCount": len(local_only_seqs),
        "cursor": int(resp.get("cursor", 0)),
        "response": resp,
    }


def pull_events(
    conn: sqlite3.Connection,
    hub_url: str,
    token: str,
    *,
    home: str | Path,
    host_id: str = "",
    domain: str | None = None,
    since: int | None = None,
    limit: int = 200,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Pull incremental events from other machines / mobile Hub and apply them locally."""
    eff_host = str(host_id or "").strip() or get_or_create_host_id(conn)
    cursor_before = int(get_meta(conn, HUB_PULL_CURSOR_META_KEY, "0") or 0) if since is None else int(since)
    query: dict[str, str] = {
        "since": str(max(0, cursor_before)),
        "host_id": eff_host,
        "limit": str(max(1, min(int(limit), 500))),
    }
    if domain:
        query["domain"] = str(domain).strip().lower()
    qs = urllib.parse.urlencode(query)
    resp = _hub_http_json("GET", hub_url, f"/api/v1/events/pull?{qs}", token, timeout=timeout)
    events = resp.get("events") if isinstance(resp.get("events"), list) else []
    applied = apply_pulled_events(conn, home, events, local_host_id=eff_host)
    next_cursor = max(cursor_before, int(resp.get("cursor") or cursor_before))
    if next_cursor > cursor_before:
        set_meta(conn, HUB_PULL_CURSOR_META_KEY, str(next_cursor))
    return {
        "ok": True,
        "hostId": eff_host,
        "since": cursor_before,
        "cursor": next_cursor,
        "pulledCount": len(events),
        "appliedCount": applied["appliedCount"],
        "skippedCount": applied["skippedCount"],
        "affectedLeads": applied["affectedLeads"],
        "hasMore": bool(resp.get("hasMore")),
    }


def sync_with_hub(
    conn: sqlite3.Connection,
    hub_url: str,
    token: str,
    *,
    home: str | Path,
    host_id: str = "",
    domain_config: dict[str, Any] | None = None,
    protected_devices: list[str] | tuple[str, ...] | set[str] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Perform incremental push then pull against the private coordination Hub."""
    pushed = push_outbox(
        conn, hub_url, token, home=home, host_id=host_id,
        domain_config=domain_config, protected_devices=protected_devices, timeout=timeout,
    )
    pulled = pull_events(
        conn, hub_url, token, home=home, host_id=pushed["hostId"], timeout=timeout,
    )
    return {
        "ok": True,
        "hostId": pushed["hostId"],
        "push": pushed,
        "pull": pulled,
        "cursor": max(int(pushed.get("cursor") or 0), int(pulled.get("cursor") or 0)),
    }


def hub_status(hub_url: str, token: str, *, timeout: float = 5.0) -> dict[str, Any]:
    return _hub_http_json("GET", hub_url, "/api/v1/health", token, timeout=timeout)


def hub_lease_acquire(
    hub_url: str,
    token: str,
    *,
    resource_type: str,
    resource_id: str,
    owner_host: str = "",
    owner_session: str = "",
    owner_lead: str = "",
    ttl_ms: int = 120_000,
    expected_epoch: int | None = None,
    force: bool = False,
    timeout: float = 5.0,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "resourceType": resource_type,
        "resourceId": resource_id,
        "ownerHost": owner_host,
        "ownerSession": owner_session,
        "ownerLead": owner_lead,
        "ttlMs": int(ttl_ms),
        "force": bool(force),
    }
    if expected_epoch is not None:
        body["expectedEpoch"] = int(expected_epoch)
    return _hub_http_json("POST", hub_url, "/api/v1/leases/acquire", token, body=body, timeout=timeout)


def hub_lease_renew(
    hub_url: str,
    token: str,
    *,
    resource_type: str,
    resource_id: str,
    epoch: int,
    owner_host: str = "",
    owner_session: str = "",
    ttl_ms: int = 120_000,
    timeout: float = 5.0,
) -> dict[str, Any]:
    return _hub_http_json(
        "POST",
        hub_url,
        "/api/v1/leases/renew",
        token,
        body={
            "resourceType": resource_type,
            "resourceId": resource_id,
            "epoch": int(epoch),
            "ownerHost": owner_host,
            "ownerSession": owner_session,
            "ttlMs": int(ttl_ms),
        },
        timeout=timeout,
    )


def hub_lease_release(
    hub_url: str,
    token: str,
    *,
    resource_type: str,
    resource_id: str,
    epoch: int | None = None,
    owner_session: str = "",
    force: bool = False,
    timeout: float = 5.0,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "resourceType": resource_type,
        "resourceId": resource_id,
        "ownerSession": owner_session,
        "force": bool(force),
    }
    if epoch is not None:
        body["epoch"] = int(epoch)
    return _hub_http_json("POST", hub_url, "/api/v1/leases/release", token, body=body, timeout=timeout)


__all__ = [
    "HUB_APPLIED_EVENTS_META_KEY",
    "HUB_CONFIG_META_KEY",
    "HUB_DOMAINS_META_KEY",
    "HUB_PULL_CURSOR_META_KEY",
    "apply_pulled_events",
    "collect_protected_device_tokens",
    "get_hub_domain_config",
    "hub_lease_acquire",
    "hub_lease_release",
    "hub_lease_renew",
    "hub_status",
    "normalize_domain",
    "pull_events",
    "push_outbox",
    "resolve_effective_domain",
    "sanitize_outbox_event",
    "set_hub_domain_config",
    "sync_with_hub",
]
