"""Non-destructive, idempotent MCP server registration & Claude Code agent symlinking.

Manages ONLY the `"dev-lead"` key inside each client's `mcpServers` object:
  - Antigravity: `<config_dir>/mcp_config.json` (defaults to `~/.gemini/config/mcp_config.json`)
  - Cursor:      `~/.cursor/mcp.json`
  - Claude Code: `~/.claude.json`

Preserves all existing MCP servers, credentials, and unrelated top-level keys untouched.
Also symlinks `plugins/dev-lead-panel/agents/devlead_*.md` into `~/.claude/agents/`
when Claude Code harness is installed, removing only `devlead_*.md` on uninstall.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any

from .hook_config import atomic_write_json, expand_home, load_json_dict

DEV_LEAD_MCP_KEY = "dev-lead"
DEV_LEAD_AGENT_GLOB = "devlead_*.md"
MCP_MANAGED_HARNESSES: tuple[str, ...] = ("antigravity", "cursor", "claude")


def resolve_mcp_config_path(harness_id: str, home_dir: Path, config_dir: Path) -> Path | None:
    """Return the client's native MCP JSON config path for `harness_id`, or `None` if unmanaged."""
    hid = str(harness_id or "").strip().lower()
    if hid == "antigravity":
        return config_dir / "mcp_config.json"
    if hid == "cursor":
        return home_dir / ".cursor" / "mcp.json"
    if hid == "claude":
        return home_dir / ".claude.json"
    return None


def build_mcp_server_entry(repo_dir: Path, dev_lead_home: Path) -> dict[str, Any]:
    """Build the stdio MCP server configuration entry for `dev-lead`."""
    resolved_repo = repo_dir.resolve()
    env_map = {"DEV_LEAD_HOME": str(dev_lead_home)}
    if os.name == "nt":
        return {
            "command": sys.executable,
            "args": ["-u", str(resolved_repo / "hooks" / "mcp_runner.py")],
            "env": env_map,
        }
    return {
        "command": str(resolved_repo / "scripts" / "dev-lead-mcp.sh"),
        "args": [],
        "env": env_map,
    }


def install_mcp_for_harness(
    harness_id: str,
    repo_dir: Path,
    dev_lead_home: Path,
    home_dir: Path,
    config_dir: Path,
) -> Path | None:
    """Idempotently register `mcpServers["dev-lead"]` without touching any other server or key."""
    path = resolve_mcp_config_path(harness_id, home_dir, config_dir)
    if path is None:
        return None
    data = load_json_dict(path) or {}
    mcp_servers = data.get("mcpServers")
    if mcp_servers is None:
        mcp_servers = {}
        data["mcpServers"] = mcp_servers
    elif not isinstance(mcp_servers, dict):
        raise SystemExit(f"Expected JSON object at 'mcpServers' in {path}")

    mcp_servers[DEV_LEAD_MCP_KEY] = build_mcp_server_entry(repo_dir, dev_lead_home)
    atomic_write_json(path, data)
    print(f"  [ok] MCP    -> {harness_id} ({path})")
    return path


def uninstall_mcp_for_harness(harness_id: str, home_dir: Path, config_dir: Path) -> bool:
    """Remove ONLY `mcpServers["dev-lead"]` while keeping all other servers and keys intact."""
    path = resolve_mcp_config_path(harness_id, home_dir, config_dir)
    if path is None or not path.is_file():
        return False
    data = load_json_dict(path)
    if data is None:
        return False
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict) or DEV_LEAD_MCP_KEY not in mcp_servers:
        return False

    del mcp_servers[DEV_LEAD_MCP_KEY]
    atomic_write_json(path, data)
    print(f'  [updated] {harness_id} {path} (removed "{DEV_LEAD_MCP_KEY}" MCP entry only)')
    return True


def resolve_claude_agents_dir(home_dir: Path) -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = expand_home(override, home_dir) if override else (home_dir / ".claude")
    return base / "agents"


def install_claude_agents(repo_dir: Path, home_dir: Path) -> list[Path]:
    """Symlink (or copy on Windows) `plugins/dev-lead-panel/agents/devlead_*.md` into `~/.claude/agents/`."""
    src_dir = repo_dir.resolve() / "plugins" / "dev-lead-panel" / "agents"
    if not src_dir.is_dir():
        return []
    agent_files = sorted(p for p in src_dir.glob(DEV_LEAD_AGENT_GLOB) if p.is_file())
    if not agent_files:
        return []

    dst_dir = resolve_claude_agents_dir(home_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    installed: list[Path] = []
    for src_file in agent_files:
        dst_path = dst_dir / src_file.name
        if dst_path.is_symlink() or dst_path.exists():
            if dst_path.is_dir() and not dst_path.is_symlink():
                shutil.rmtree(dst_path)
            else:
                dst_path.unlink()
        try:
            dst_path.symlink_to(src_file)
            print(f"  [ok] Agent  -> {dst_path} -> {src_file}")
        except OSError:
            if os.name != "nt":
                raise
            shutil.copy2(src_file, dst_path)
            print(f"  [ok] Agent  -> {dst_path} (copied; symlink privilege unavailable)")
        installed.append(dst_path)
    return installed


def uninstall_claude_agents(home_dir: Path) -> list[Path]:
    """Remove only `devlead_*.md` agent entries from `~/.claude/agents/`, preserving all other user agents."""
    dst_dir = resolve_claude_agents_dir(home_dir)
    if not dst_dir.is_dir():
        return []
    removed: list[Path] = []
    for path in sorted(dst_dir.glob(DEV_LEAD_AGENT_GLOB)):
        if path.is_symlink() or path.is_file():
            path.unlink()
            print(f"  [removed] Agent  {path}")
            removed.append(path)
    return removed


__all__ = [
    "DEV_LEAD_AGENT_GLOB",
    "DEV_LEAD_MCP_KEY",
    "MCP_MANAGED_HARNESSES",
    "build_mcp_server_entry",
    "install_claude_agents",
    "install_mcp_for_harness",
    "resolve_claude_agents_dir",
    "resolve_mcp_config_path",
    "uninstall_claude_agents",
    "uninstall_mcp_for_harness",
]
