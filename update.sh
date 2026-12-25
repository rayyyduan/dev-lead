#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: ./update.sh [options]

Safely check and apply fast-forward updates for dev-lead, and sync the
installed Antigravity sidecar plugin using options saved in .install-meta.json.

Options:
  --check          Check remote updates and local plugin drift without modifying files
  --apply          Apply fast-forward update and sync installed plugin (default mode)
  --json           Output machine-readable JSON
  --force-sync     Re-run ./install.sh to sync installed plugin without fetching/merging remote
  --remote NAME    Git remote name to check/pull from (default: origin)
  -h, --help       Show this help message

Environment:
  DEV_LEAD_HOME            State directory (default: ~/.local/share/dev-lead)
  DEV_LEAD_UPDATE_BRANCH   Override allowed branch (default: main or master)
  DEV_LEAD_UPDATE_REMOTE   Override default git remote (default: origin)
EOF
}

main() {
  local CHECK_ONLY=0
  local APPLY_EXPLICIT=0
  local JSON_OUT=0
  local FORCE_SYNC=0
  local REMOTE="${DEV_LEAD_UPDATE_REMOTE:-origin}"

  while [ "$#" -gt 0 ]; do
    case "$1" in
      --check)
        CHECK_ONLY=1
        ;;
      --apply)
        APPLY_EXPLICIT=1
        ;;
      --json)
        JSON_OUT=1
        ;;
      --force-sync)
        FORCE_SYNC=1
        ;;
      --remote)
        if [ "$#" -lt 2 ]; then
          echo "Error: --remote requires an argument" >&2
          usage >&2
          exit 2
        fi
        shift
        REMOTE="$1"
        ;;
      --remote=*)
        REMOTE="${1#--remote=}"
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        echo "Unknown option: $1" >&2
        usage >&2
        exit 2
        ;;
    esac
    shift
  done

  if [ "${CHECK_ONLY}" = "1" ] && [ "${APPLY_EXPLICIT}" = "1" ]; then
    echo "Error: --check and --apply cannot be used together." >&2
    exit 2
  fi

  if [ "${CHECK_ONLY}" = "1" ] && [ "${FORCE_SYNC}" = "1" ]; then
    echo "Error: --check and --force-sync cannot be used together." >&2
    exit 2
  fi

  if [ "${APPLY_EXPLICIT}" = "1" ] && [ "${FORCE_SYNC}" = "1" ]; then
    echo "Error: --apply and --force-sync cannot be used together." >&2
    exit 2
  fi

  if ! command -v python3 >/dev/null 2>&1; then
    echo "Error: python3 is required to run update.sh." >&2
    exit 1
  fi

  local SCRIPT_DIR
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  local DEV_LEAD_HOME_DIR="${DEV_LEAD_HOME:-${HOME}/.local/share/dev-lead}"

  python3 - "${SCRIPT_DIR}" "${DEV_LEAD_HOME_DIR}" "${CHECK_ONLY}" "${JSON_OUT}" "${FORCE_SYNC}" "${REMOTE}" <<'PY'
import json
import os
import re
import subprocess
import sys
from pathlib import Path

script_dir = Path(sys.argv[1]).resolve()
dev_lead_home = Path(sys.argv[2]).expanduser()
check_only = sys.argv[3] == "1"
json_out = sys.argv[4] == "1"
force_sync = sys.argv[5] == "1"
remote = sys.argv[6].strip() or "origin"

SAFE_REMOTE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
FETCH_TIMEOUT_SEC = 8 if check_only else 15


def read_json_dict(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def read_plugin_version(plugin_dir: Path) -> str:
    data = read_json_dict(plugin_dir / "plugin.json")
    val = data.get("version")
    return val.strip() if isinstance(val, str) else ""


def run_git(repo_dir: Path, args: list[str], timeout: int = 8) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"git {' '.join(args)} timed out after {timeout}s"
    except FileNotFoundError:
        return 127, "", "git executable not found"
    except Exception as exc:
        return 1, "", str(exc)


def run_install(repo_dir: Path, meta: dict) -> tuple[bool, str]:
    install_script = repo_dir / "install.sh"
    if not install_script.is_file():
        return False, f"install.sh not found in {repo_dir}"

    link_all = bool(meta.get("linkAllClients"))
    link_plugin = bool(meta.get("linkPlugin"))
    raw_harnesses = meta.get("harnesses")
    harnesses = (
        [str(h).strip() for h in raw_harnesses if isinstance(h, str) and str(h).strip()]
        if isinstance(raw_harnesses, list)
        else []
    )
    cmd = ["bash", str(install_script)]
    if link_all:
        cmd.append("--all-clients")
    if link_plugin:
        cmd.append("--link-plugin")
    if harnesses and not link_all:
        cmd.extend(["--harness", ",".join(harnesses)])

    env = dict(os.environ)
    env["DEV_LEAD_HOME"] = str(dev_lead_home)
    env["DEV_LEAD_LINK_ALL_CLIENTS"] = "1" if link_all else "0"
    env["DEV_LEAD_LINK_PLUGIN"] = "1" if link_plugin else "0"
    if harnesses and not link_all:
        env["DEV_LEAD_HARNESS"] = ",".join(harnesses)
    elif link_all:
        env.pop("DEV_LEAD_HARNESS", None)

    config_dir = str(meta.get("configDir") or "").strip()
    if config_dir and not env.get("ANTIGRAVITY_CONFIG_DIR"):
        env["ANTIGRAVITY_CONFIG_DIR"] = config_dir

    skill_dst = str(meta.get("skillDst") or "").strip()
    if skill_dst and not env.get("DEV_LEAD_SKILL_DIR"):
        suffix = "/.agents/skills/dev-lead"
        if skill_dst.endswith(suffix):
            derived_home = skill_dst[: -len(suffix)]
            if derived_home and Path(derived_home).is_dir():
                env["HOME"] = derived_home
                env.pop("DEV_LEAD_SKILL_DIR", None)
            else:
                env["DEV_LEAD_SKILL_DIR"] = skill_dst
        else:
            env["DEV_LEAD_SKILL_DIR"] = skill_dst

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception as exc:
        return False, str(exc)

    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        return False, output or f"install.sh exited with status {proc.returncode}"
    return True, output


def short_sha(sha: str) -> str:
    return sha[:7] if sha else "-"


def emit(result: dict, exit_code: int = 0) -> None:
    if json_out:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = result.get("status", "unknown")
        branch = result.get("branch") or "-"
        from_v = result.get("fromVersion") or result.get("installedVersion") or "-"
        to_v = result.get("toVersion") or result.get("localVersion") or "-"
        from_c = short_sha(result.get("fromCommit") or result.get("installedCommit") or "")
        to_c = short_sha(result.get("toCommit") or result.get("localCommit") or "")
        if status == "updated":
            print(f"[updated] dev-lead updated on {branch}: v{from_v} ({from_c}) -> v{to_v} ({to_c})")
            print("  Restart sidecar panel to load the new version.")
        elif status == "synced_local":
            print(f"[synced_local] synced installed plugin from local repo: v{from_v} ({from_c}) -> v{to_v} ({to_c})")
            print("  Restart sidecar panel to load the synced plugin.")
        elif status == "update_available":
            rem_c = short_sha(result.get("remoteCommit") or "")
            rem_v = result.get("remoteVersion") or ""
            ver_part = f" (v{rem_v})" if rem_v else ""
            print(f"[update_available] {result.get('behindCount', 0)} new commit(s) on {remote}/{branch} -> {rem_c}{ver_part}")
            print("  Run ./update.sh to apply the fast-forward update.")
        elif status == "drift_detected":
            print(f"[drift_detected] local repo v{to_v} ({to_c}) differs from installed copy v{from_v} ({from_c})")
            print("  Run ./update.sh (or ./update.sh --force-sync) to sync the installed plugin.")
        elif status == "up_to_date":
            print(f"[up_to_date] dev-lead is up to date on {branch} (v{to_v}, {to_c})")
        elif status == "skipped_dirty":
            print(f"[skipped_dirty] working tree has uncommitted changes in {result.get('repoDir')}; update skipped.")
        elif status == "skipped_diverged":
            print(
                f"[skipped_diverged] local branch {branch} has diverged from {remote}/{branch} "
                f"(ahead {result.get('aheadCount', 0)}, behind {result.get('behindCount', 0)}); refusing non-fast-forward pull."
            )
        elif status == "skipped_branch":
            print(f"[skipped_branch] current branch '{branch}' is not an allowed update branch; update skipped.")
        else:
            err = result.get("error") or ""
            print(f"[{status}] {err}".strip())
    raise SystemExit(exit_code)


meta_path = dev_lead_home / ".install-meta.json"
meta = read_json_dict(meta_path)
has_meta = bool(meta)

meta_repo_raw = str(meta.get("repoDir") or "").strip()
if meta_repo_raw and Path(meta_repo_raw).is_dir():
    repo_dir = Path(meta_repo_raw).resolve()
else:
    repo_dir = script_dir

link_plugin = bool(meta.get("linkPlugin"))
link_all_clients = bool(meta.get("linkAllClients"))
installed_version = str(meta.get("installedVersion") or "").strip()
installed_commit = str(meta.get("installedCommit") or "").strip()
local_version = read_plugin_version(repo_dir / "plugins" / "dev-lead-panel")

installed_plugin_version = ""
meta_config_dir = str(meta.get("configDir") or "").strip()
if not link_plugin and meta_config_dir:
    installed_plugin_version = read_plugin_version(Path(meta_config_dir) / "plugins" / "dev-lead-panel")

base_result = {
    "ok": False,
    "status": "unknown",
    "repoDir": str(repo_dir),
    "branch": "",
    "remote": remote,
    "isClean": None,
    "available": False,
    "driftDetected": False,
    "canFastForward": False,
    "behindCount": 0,
    "aheadCount": 0,
    "localCommit": "",
    "remoteCommit": "",
    "remoteVersion": "",
    "localVersion": local_version,
    "installedVersion": installed_version,
    "installedCommit": installed_commit,
    "fromCommit": installed_commit,
    "toCommit": "",
    "fromVersion": installed_version or local_version,
    "toVersion": local_version,
    "linkPlugin": link_plugin,
    "linkAllClients": link_all_clients,
    "restartRecommended": False,
    "error": "",
}

if not SAFE_REMOTE_RE.match(remote):
    base_result["status"] = "error"
    base_result["error"] = f"Invalid git remote name: {remote}"
    emit(base_result, 2)

# Inspect git state if repo_dir is a git repository toplevel.
rc_top, top_out, _ = run_git(repo_dir, ["rev-parse", "--show-toplevel"])
is_git_repo = rc_top == 0 and bool(top_out) and Path(top_out).resolve() == repo_dir

local_commit = ""
branch = ""
is_clean = None
if is_git_repo:
    rc_head, head_out, _ = run_git(repo_dir, ["rev-parse", "HEAD"])
    if rc_head == 0:
        local_commit = head_out
    rc_br, br_out, _ = run_git(repo_dir, ["symbolic-ref", "--short", "-q", "HEAD"])
    if rc_br == 0:
        branch = br_out
    rc_st, st_out, _ = run_git(repo_dir, ["status", "--porcelain"])
    if rc_st == 0:
        is_clean = len(st_out) == 0

from_commit = installed_commit or local_commit
from_version = installed_version or local_version
drift_detected = bool(
    has_meta
    and not link_plugin
    and (
        (installed_commit and local_commit and local_commit != installed_commit)
        or (installed_version and local_version and local_version != installed_version)
        or (installed_plugin_version and local_version and local_version != installed_plugin_version)
    )
)

base_result.update(
    {
        "branch": branch,
        "isClean": is_clean,
        "localCommit": local_commit,
        "fromCommit": from_commit,
        "toCommit": local_commit,
        "fromVersion": from_version,
        "toVersion": local_version,
        "driftDetected": drift_detected,
    }
)

# Mode 1: --force-sync (re-sync installed plugin without fetching/merging remote)
if force_sync:
    ok_install, install_msg = run_install(repo_dir, meta)
    if not ok_install:
        base_result["status"] = "error"
        base_result["error"] = install_msg
        emit(base_result, 1)
    to_version = read_plugin_version(repo_dir / "plugins" / "dev-lead-panel")
    base_result.update(
        {
            "ok": True,
            "status": "synced_local",
            "available": False,
            "driftDetected": False,
            "toCommit": local_commit,
            "toVersion": to_version,
            "installedCommit": local_commit,
            "installedVersion": to_version,
            "restartRecommended": True,
        }
    )
    emit(base_result, 0)

if not is_git_repo:
    base_result["status"] = "skipped_not_git"
    base_result["error"] = f"{repo_dir} is not a git repository"
    emit(base_result, 0)

# Guardrail 1: Allowed branch (main/master or DEV_LEAD_UPDATE_BRANCH override)
override_branch = os.environ.get("DEV_LEAD_UPDATE_BRANCH", "").strip()
allowed_branches = [override_branch] if override_branch else ["main", "master"]
if not branch or branch not in allowed_branches:
    base_result["ok"] = check_only
    base_result["status"] = "skipped_branch"
    base_result["available"] = False
    base_result["error"] = (
        f"Current branch '{branch or 'detached HEAD'}' is not in allowed branches ({', '.join(allowed_branches)})"
    )
    emit(base_result, 0)

# Guardrail 2 (apply mode): Refuse immediately if working tree is dirty (never fetch/merge/overwrite)
if not check_only and is_clean is False:
    base_result["ok"] = False
    base_result["status"] = "skipped_dirty"
    base_result["error"] = "Working tree has uncommitted changes"
    emit(base_result, 0)

# Check remote configuration
rc_rem, _, err_rem = run_git(repo_dir, ["remote", "get-url", remote])
if rc_rem != 0:
    if not check_only and drift_detected:
        ok_install, install_msg = run_install(repo_dir, meta)
        if not ok_install:
            base_result["status"] = "error"
            base_result["error"] = install_msg
            emit(base_result, 1)
        to_version = read_plugin_version(repo_dir / "plugins" / "dev-lead-panel")
        base_result.update(
            {
                "ok": True,
                "status": "synced_local",
                "available": False,
                "driftDetected": False,
                "toCommit": local_commit,
                "toVersion": to_version,
                "installedCommit": local_commit,
                "installedVersion": to_version,
                "restartRecommended": True,
            }
        )
        emit(base_result, 0)
    base_result["ok"] = check_only
    base_result["available"] = drift_detected
    base_result["status"] = "drift_detected" if (check_only and drift_detected) else "skipped_no_remote"
    base_result["error"] = err_rem or f"Git remote '{remote}' is not configured"
    emit(base_result, 0)

# Fetch remote branch quietly (no interactive prompts)
rc_fetch, _, err_fetch = run_git(repo_dir, ["fetch", "--quiet", remote, branch], timeout=FETCH_TIMEOUT_SEC)
if rc_fetch != 0:
    base_result["ok"] = False
    base_result["available"] = drift_detected
    base_result["status"] = "drift_detected" if (check_only and drift_detected and is_clean) else "offline"
    base_result["error"] = err_fetch or f"Failed to fetch {remote}/{branch}"
    emit(base_result, 0 if check_only else 1)

# Resolve remote commit ref
remote_ref = f"refs/remotes/{remote}/{branch}"
rc_ref, remote_commit, _ = run_git(repo_dir, ["rev-parse", "--verify", remote_ref])
if rc_ref != 0 or not remote_commit:
    remote_ref = "FETCH_HEAD"
    rc_ref, remote_commit, err_ref = run_git(repo_dir, ["rev-parse", "--verify", remote_ref])
    if rc_ref != 0 or not remote_commit:
        base_result["ok"] = False
        base_result["status"] = "skipped_no_remote"
        base_result["error"] = err_ref or f"Unable to resolve remote commit for {remote}/{branch}"
        emit(base_result, 0)

rc_cnt, cnt_out, err_cnt = run_git(repo_dir, ["rev-list", "--left-right", "--count", f"HEAD...{remote_commit}"])
if rc_cnt != 0:
    base_result["ok"] = False
    base_result["status"] = "error"
    base_result["error"] = err_cnt or "Failed to compute ahead/behind commit counts"
    emit(base_result, 1)

parts = cnt_out.split()
ahead_count = int(parts[0]) if len(parts) >= 1 and parts[0].isdigit() else 0
behind_count = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0

can_fast_forward = False
diverged = False
if behind_count > 0:
    if ahead_count == 0:
        rc_anc, _, _ = run_git(repo_dir, ["merge-base", "--is-ancestor", "HEAD", remote_commit])
        if rc_anc == 0:
            can_fast_forward = True
        else:
            diverged = True
    else:
        diverged = True

remote_version = ""
if behind_count > 0:
    rc_show, show_out, _ = run_git(repo_dir, ["show", f"{remote_commit}:plugins/dev-lead-panel/plugin.json"])
    if rc_show == 0 and show_out:
        try:
            parsed = json.loads(show_out)
            if isinstance(parsed, dict) and isinstance(parsed.get("version"), str):
                remote_version = parsed["version"].strip()
        except Exception:
            remote_version = ""

base_result.update(
    {
        "remoteCommit": remote_commit,
        "remoteVersion": remote_version,
        "aheadCount": ahead_count,
        "behindCount": behind_count,
        "canFastForward": can_fast_forward,
    }
)

# Mode 2: --check (read-only status report)
if check_only:
    available = bool((not diverged) and ((behind_count > 0 and can_fast_forward) or drift_detected))
    if diverged:
        status = "skipped_diverged"
    elif is_clean is False and available:
        status = "skipped_dirty"
    elif behind_count > 0 and can_fast_forward:
        status = "update_available"
    elif drift_detected:
        status = "drift_detected"
    else:
        status = "up_to_date"
    base_result.update({"ok": True, "status": status, "available": available})
    emit(base_result, 0)

# Mode 3: Apply update with strict ff-only guardrail
if diverged:
    base_result.update(
        {
            "ok": False,
            "status": "skipped_diverged",
            "available": False,
            "restartRecommended": False,
            "error": "Local branch has diverged from remote; fast-forward not possible",
        }
    )
    emit(base_result, 0)

if behind_count > 0 and can_fast_forward:
    rc_merge, _, err_merge = run_git(repo_dir, ["merge", "--ff-only", remote_commit], timeout=15)
    if rc_merge != 0:
        base_result.update(
            {
                "ok": False,
                "status": "skipped_diverged",
                "error": err_merge or "git merge --ff-only failed",
                "restartRecommended": False,
            }
        )
        emit(base_result, 0)

    _, to_commit, _ = run_git(repo_dir, ["rev-parse", "HEAD"])
    to_version = read_plugin_version(repo_dir / "plugins" / "dev-lead-panel")
    ok_install, install_msg = run_install(repo_dir, meta)
    if not ok_install:
        base_result.update(
            {
                "ok": False,
                "status": "error",
                "toCommit": to_commit or remote_commit,
                "toVersion": to_version,
                "error": install_msg,
                "restartRecommended": False,
            }
        )
        emit(base_result, 1)

    base_result.update(
        {
            "ok": True,
            "status": "updated",
            "available": False,
            "driftDetected": False,
            "behindCount": 0,
            "aheadCount": 0,
            "canFastForward": False,
            "localCommit": to_commit or remote_commit,
            "toCommit": to_commit or remote_commit,
            "localVersion": to_version,
            "toVersion": to_version,
            "installedCommit": to_commit or remote_commit,
            "installedVersion": to_version,
            "restartRecommended": True,
        }
    )
    emit(base_result, 0)

# No new remote commits; check local plugin copy drift
if drift_detected:
    ok_install, install_msg = run_install(repo_dir, meta)
    if not ok_install:
        base_result.update(
            {
                "ok": False,
                "status": "error",
                "error": install_msg,
                "restartRecommended": False,
            }
        )
        emit(base_result, 1)
    to_version = read_plugin_version(repo_dir / "plugins" / "dev-lead-panel")
    base_result.update(
        {
            "ok": True,
            "status": "synced_local",
            "available": False,
            "driftDetected": False,
            "toCommit": local_commit,
            "toVersion": to_version,
            "installedCommit": local_commit,
            "installedVersion": to_version,
            "restartRecommended": True,
        }
    )
    emit(base_result, 0)

base_result.update(
    {
        "ok": True,
        "status": "up_to_date",
        "available": False,
        "driftDetected": False,
        "restartRecommended": False,
    }
)
emit(base_result, 0)
PY
}

main "$@"
