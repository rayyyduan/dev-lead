#!/usr/bin/env python3
"""Manifest-driven Harness installer and uninstaller for `install.sh` and `uninstall.sh`.

Discovers all harness plugins dynamically from `plugins/builtin/` and optional
`$DEV_LEAD_HOME/plugins/` without hardcoded client lists or config paths.
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugins.harnesses.hook_config import (  # noqa: E402
    atomic_write_json,
    expand_home,
    install_hook_for_harness,
    resolve_config_path,
    uninstall_hook_for_harness,
)
from plugins.harnesses.loader import discover_harness_manifests  # noqa: E402
from plugins.harnesses.mcp_config import (  # noqa: E402
    MCP_MANAGED_HARNESSES,
    install_claude_agents,
    install_mcp_for_harness,
    uninstall_claude_agents,
    uninstall_mcp_for_harness,
)

EXTRA_SKILL_ONLY_DIRS: tuple[str, ...] = ("~/.codebuddy",)


def _discover_ordered_harnesses(repo_dir: Path, dev_lead_home: Path) -> list[dict[str, Any]]:
    contribs = discover_harness_manifests(
        builtin_dir=repo_dir / "plugins" / "builtin",
        home=dev_lead_home,
        include_user=True,
    )
    return sorted(
        contribs,
        key=lambda c: (int(c.get("installOrder", 50)), int(c.get("detectPriority", 50)), c["harnessId"]),
    )


def _resolve_client_dir(meta: dict[str, Any], key: str, home_dir: Path) -> Path | None:
    if not meta.get("sidecarPlugin"):
        env_var = str(meta.get("configDirEnv") or "").strip()
        if env_var:
            override = os.environ.get(env_var, "").strip()
            if override:
                return expand_home(override, home_dir)
    raw = str(meta.get(key) or "").strip()
    return expand_home(raw, home_dir) if raw else None


def _resolve_selected_harnesses(
    ordered: list[dict[str, Any]],
    harness_spec: str,
    home_dir: Path,
    link_all_clients: bool,
) -> tuple[list[dict[str, Any]], bool]:
    by_id = {c["harnessId"]: c for c in ordered}
    aliases: dict[str, str] = {}
    for c in ordered:
        hid = c["harnessId"]
        aliases[hid] = hid
        for alias in c.get("aliases") or []:
            key = str(alias or "").strip().lower()
            if key and key not in aliases:
                aliases[key] = hid

    tokens = [t.strip().lower() for t in str(harness_spec or "").split(",") if t.strip()]
    if not tokens:
        print("Error: --harness must specify at least one harness.", file=sys.stderr)
        raise SystemExit(2)

    is_auto = False
    is_all = False
    selected_ids: list[str] = []

    def _add(hid: str) -> None:
        if hid not in selected_ids:
            selected_ids.append(hid)

    for tok in tokens:
        if tok == "auto":
            is_auto = True
            for c in ordered:
                if (c.get("installMeta") or {}).get("defaultSelectedInAuto"):
                    _add(c["harnessId"])
        elif tok == "all":
            is_all = True
            for c in ordered:
                _add(c["harnessId"])
        elif tok in aliases:
            _add(aliases[tok])
        else:
            supported = ", ".join([*by_id.keys(), "auto", "all"])
            print(f"Error: Unknown harness '{tok}'. Supported: {supported}", file=sys.stderr)
            raise SystemExit(2)

    if is_auto:
        for c in ordered:
            meta = c.get("installMeta") or {}
            auto_dir = _resolve_client_dir(meta, "autoDetectDir", home_dir)
            if link_all_clients or (auto_dir is not None and auto_dir.is_dir()):
                _add(c["harnessId"])

    if is_auto or is_all:
        order_idx = {c["harnessId"]: idx for idx, c in enumerate(ordered)}
        selected_ids.sort(key=lambda hid: order_idx.get(hid, 999))

    return [by_id[hid] for hid in selected_ids], is_auto


def _remove_path(path: Path) -> None:
    if path.is_symlink():
        try:
            path.unlink()
        except OSError:
            path.rmdir()
    elif path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _chmod_exec(path: Path) -> None:
    if path.is_file():
        try:
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass


def _link_dir_or_copy(link_path: Path, target: Path, *, copy_src: Path) -> bool:
    """Create a directory symlink (falling back to copytree on Windows without symlink privileges)."""
    try:
        link_path.symlink_to(target, target_is_directory=True)
        return True
    except OSError:
        if os.name != "nt":
            raise
        shutil.copytree(copy_src, link_path, symlinks=True)
        return False


def _link_client_skill(tool_dir: Path, skill_src: Path, skill_dst: Path | None = None) -> None:
    skills_dir = tool_dir / "skills"
    link_path = skills_dir / "dev-lead"
    skills_dir.mkdir(parents=True, exist_ok=True)
    if link_path.is_symlink() or link_path.exists():
        _remove_path(link_path)
    if skill_dst is not None:
        try:
            rel_target = Path(os.path.relpath(skill_dst, skills_dir))
        except ValueError:
            rel_target = skill_dst
    else:
        rel_target = Path("..", "..", ".agents", "skills", "dev-lead")
    linked = _link_dir_or_copy(link_path, rel_target, copy_src=skill_src)
    suffix = f" -> {rel_target}" if linked else " (copied; symlink privilege unavailable)"
    print(f"  [ok] Link   -> {link_path}{suffix}")


def _read_git_head(repo_dir: Path) -> str:
    try:
        top = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
        if top.returncode == 0 and Path(top.stdout.strip()).resolve() == repo_dir:
            head = subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
            )
            if head.returncode == 0:
                return head.stdout.strip()
    except Exception:
        pass
    return ""


def _build_native_hook(repo_dir: Path, dev_lead_home: Path) -> Path | None:
    """Compile Go native `dev-lead-hook` binary into `<dev_lead_home>/bin/dev-lead-hook`."""
    go_dir = repo_dir / "native" / "dev-lead-hook"
    if not (go_dir / "go.mod").is_file():
        print(f"  [warn] Native -> {go_dir} not found; falling back to Python hook", file=sys.stderr)
        return None
    go_bin = shutil.which("go")
    if not go_bin:
        print("  [warn] Native -> 'go' toolchain not found in PATH; falling back to Python hook", file=sys.stderr)
        return None
    bin_name = "dev-lead-hook.exe" if os.name == "nt" else "dev-lead-hook"
    out_path = dev_lead_home / "bin" / bin_name
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ldflags = f"-s -w -X main.defaultRepoDir={repo_dir}"
    proc = subprocess.run(
        [go_bin, "build", "-ldflags", ldflags, "-o", str(out_path), "."],
        cwd=str(go_dir),
        env={**os.environ, "CGO_ENABLED": "0"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if proc.returncode != 0 or not out_path.is_file():
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()[0][:200]
        print(f"  [warn] Native -> go build failed ({detail}); falling back to Python hook", file=sys.stderr)
        return None
    _chmod_exec(out_path)
    print(f"  [ok] Native -> {out_path}")
    return out_path


def _write_install_meta(
    meta_path: Path, repo_dir: Path, config_dir: Path, skill_dst: Path,
    link_all: bool, link_plugin: bool, harnesses: list[str],
    native_hook: bool = False, native_hook_bin: str = "", mcp_enabled: bool = True,
) -> None:
    installed_version = ""
    pj = repo_dir / "plugins" / "dev-lead-panel" / "plugin.json"
    if pj.is_file():
        try:
            parsed = json.loads(pj.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("version"), str):
                installed_version = parsed["version"].strip()
        except Exception:
            installed_version = ""
    meta = {
        "repoDir": str(repo_dir),
        "configDir": str(config_dir),
        "skillDst": str(skill_dst),
        "linkAllClients": link_all,
        "linkPlugin": link_plugin,
        "harnesses": harnesses,
        "nativeHook": bool(native_hook),
        "nativeHookBin": str(native_hook_bin or ""),
        "mcpEnabled": bool(mcp_enabled),
        "installedVersion": installed_version,
        "installedCommit": _read_git_head(repo_dir),
        "installedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    atomic_write_json(meta_path, meta, mode=0o600)
    print(f"  [ok] Meta   -> {meta_path}")


def _sync_builtin_plugins_after_install(repo_dir: Path, dev_lead_home: Path) -> None:
    """Fail-open invoke `runtime/cli.py plugin sync` so builtin safety gates activate on fresh installs."""
    cli_path = repo_dir / "runtime" / "cli.py"
    if not cli_path.is_file():
        cli_path = repo_dir / "core" / "cli.py"
    if not cli_path.is_file():
        print(f"  [skip] Plugins -> {repo_dir / 'runtime' / 'cli.py'} not found (sandbox/minimal layout)")
        return
    env = {
        **os.environ,
        "DEV_LEAD_HOME": str(dev_lead_home),
        "DEV_LEAD_DISABLE_ASYNC_PUMP": "1",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    try:
        proc = subprocess.run(
            [sys.executable, str(cli_path), "--home", str(dev_lead_home), "plugin", "sync"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            enabled_count: int | None = None
            try:
                parsed = json.loads((proc.stdout or "").strip() or "{}")
                if isinstance(parsed, dict):
                    plugins_list = parsed.get("plugins")
                    if isinstance(plugins_list, list):
                        enabled_count = sum(1 for p in plugins_list if isinstance(p, dict) and p.get("status") == "enabled")
                    elif isinstance(parsed.get("enabledCount"), int):
                        enabled_count = parsed["enabledCount"]
            except json.JSONDecodeError:
                pass
            suffix = f" ({enabled_count} enabled)" if enabled_count is not None else ""
            print(f"  [ok] Plugins -> synced builtin plugins{suffix}")
        else:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()[0][:200]
            print(f"  [warn] Plugins -> plugin sync skipped (fail-open): {detail}", file=sys.stderr)
    except Exception as exc:
        print(f"  [warn] Plugins -> plugin sync skipped (fail-open): {exc}", file=sys.stderr)


def cmd_install(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo_dir).resolve()
    home_dir = Path(os.path.abspath(os.path.expanduser(args.home_dir)))
    dev_lead_home = Path(os.path.abspath(os.path.expanduser(args.dev_lead_home)))
    config_dir = Path(os.path.abspath(os.path.expanduser(args.config_dir)))
    skill_dst = Path(os.path.abspath(os.path.expanduser(args.skill_dst)))
    hook_src = str(Path(args.hook_src).resolve())
    link_all, link_plugin, custom_skill = args.link_all_clients == "1", args.link_plugin == "1", args.custom_skill_dir == "1"
    want_native = getattr(args, "native_hook", "0") == "1"
    skip_mcp = getattr(args, "no_mcp", "0") == "1"
    native_hook_active = False
    native_hook_bin = ""
    if want_native:
        built = _build_native_hook(repo_dir, dev_lead_home)
        if built is not None:
            hook_src = str(built)
            native_hook_active = True
            native_hook_bin = str(built)

    ordered = _discover_ordered_harnesses(repo_dir, dev_lead_home)
    selected, is_auto = _resolve_selected_harnesses(ordered, args.harness_spec, home_dir, link_all)
    selected_ids = [c["harnessId"] for c in selected]
    selected_set = set(selected_ids)
    has_sidecar_host = any((c.get("installMeta") or {}).get("sidecarPlugin") for c in selected)

    print(f"Installing dev-lead from {repo_dir} (harnesses: {','.join(selected_ids)}) ...")

    skill_src = repo_dir / "skills" / "dev-lead"
    skill_dst.parent.mkdir(parents=True, exist_ok=True)
    _remove_path(skill_dst)
    _link_dir_or_copy(skill_dst, skill_src, copy_src=skill_src)
    print(f"  [ok] Skill  -> {skill_dst} -> {skill_src}")

    if not custom_skill:
        for c in ordered:
            meta = c.get("installMeta") or {}
            cdir = _resolve_client_dir(meta, "clientSkillDir", home_dir)
            if cdir is not None:
                if c["harnessId"] in selected_set:
                    _link_client_skill(cdir, skill_src, skill_dst)
                else:
                    print(f"  [skip] Link -> {cdir} (not selected/detected)")
            if c["harnessId"] in selected_set and meta.get("legacySkillSubpath"):
                legacy_skill = config_dir / str(meta["legacySkillSubpath"])
                if legacy_skill != skill_dst and (legacy_skill.is_symlink() or legacy_skill.exists()):
                    _remove_path(legacy_skill)

        for extra_raw in EXTRA_SKILL_ONLY_DIRS:
            extra_dir = expand_home(extra_raw, home_dir)
            if link_all or (is_auto and extra_dir.is_dir()):
                _link_client_skill(extra_dir, skill_src, skill_dst)
            else:
                print(f"  [skip] Link -> {extra_dir} (directory not found; pass --all-clients to force)")

    _chmod_exec(Path(hook_src))
    panel_launcher = repo_dir / "scripts" / "dev-lead-panel.sh"
    _chmod_exec(panel_launcher)
    service_launcher = repo_dir / "scripts" / "dev-lead-service.sh"
    _chmod_exec(service_launcher)
    mcp_launcher = repo_dir / "scripts" / "dev-lead-mcp.sh"
    _chmod_exec(mcp_launcher)

    for c in selected:
        meta = c.get("installMeta") or {}
        if meta.get("legacyHookSubpath"):
            legacy_hook = config_dir / str(meta["legacyHookSubpath"])
            if str(legacy_hook) != hook_src and (legacy_hook.is_symlink() or legacy_hook.exists()):
                _remove_path(legacy_hook)
        install_hook_for_harness(c, hook_src, resolve_config_path(c, home_dir, config_dir))
        if not skip_mcp:
            install_mcp_for_harness(c["harnessId"], repo_dir, dev_lead_home, home_dir, config_dir)

    if skip_mcp:
        print("  [skip] MCP    -> skipped by --no-mcp")

    if "claude" in selected_set:
        install_claude_agents(repo_dir, home_dir)

    plugin_src = repo_dir / "plugins" / "dev-lead-panel"
    plugin_dst = config_dir / "plugins" / "dev-lead-panel"
    if has_sidecar_host:
        plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        _remove_path(plugin_dst)
        if link_plugin:
            _chmod_exec(plugin_src / "sidecars" / "panel" / "server.mjs")
            linked = _link_dir_or_copy(plugin_dst, plugin_src, copy_src=plugin_src)
            note = "(symlinked)" if linked else "(copied; symlink privilege unavailable)"
            print(f"  [ok] Plugin -> {plugin_dst} -> {plugin_src} {note}")
        else:
            shutil.copytree(plugin_src, plugin_dst, symlinks=True)
            _chmod_exec(plugin_dst / "sidecars" / "panel" / "server.mjs")
            print(f"  [ok] Plugin -> {plugin_dst} (copied; re-run ./install.sh after git pull or pass --link-plugin)")
    else:
        print("  [skip] Plugin -> sidecar host harness not selected")

    _write_install_meta(
        dev_lead_home / ".install-meta.json", repo_dir, config_dir, skill_dst, link_all, link_plugin, selected_ids,
        native_hook=native_hook_active, native_hook_bin=native_hook_bin, mcp_enabled=not skip_mcp,
    )
    _sync_builtin_plugins_after_install(repo_dir, dev_lead_home)
    print("\nInstallation complete!")
    print("  - Start a Dev Lead instance in chat: /dev-lead <name>  (or /dev-lead --name <中文名>)")
    if has_sidecar_host:
        print("  - Open the side panel in Antigravity Desktop App: [Dev Lead](sidecar://dev-lead-panel/panel/)")
    print(f"  - Launch standalone browser panel (Claude Code / Cursor / Codex / CLI): {panel_launcher} --open")
    print("  - State files live in: ${DEV_LEAD_HOME:-~/.local/share/dev-lead}")
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo_dir).resolve()
    home_dir = Path(os.path.abspath(os.path.expanduser(args.home_dir)))
    dev_lead_home = Path(os.path.abspath(os.path.expanduser(args.dev_lead_home)))
    config_dir = Path(os.path.abspath(os.path.expanduser(args.config_dir)))
    skill_dst = Path(os.path.abspath(os.path.expanduser(args.skill_dst)))
    custom_skill = args.custom_skill_dir == "1"

    ordered = _discover_ordered_harnesses(repo_dir, dev_lead_home)
    print("Uninstalling dev-lead ...")

    if skill_dst.is_symlink() or skill_dst.exists():
        _remove_path(skill_dst)
        print(f"  [removed] Skill  {skill_dst}")
    else:
        print("  [skip]    Skill  not installed")

    if not custom_skill:
        skill_dirs = [
            cdir
            for c in ordered
            if (cdir := _resolve_client_dir(c.get("installMeta") or {}, "clientSkillDir", home_dir)) is not None
        ]
        skill_dirs.extend(expand_home(raw, home_dir) for raw in EXTRA_SKILL_ONLY_DIRS)
        for tool_dir in skill_dirs:
            link_path = tool_dir / "skills" / "dev-lead"
            if link_path.is_symlink() or (os.name == "nt" and link_path.is_dir() and (link_path / "SKILL.md").is_file()):
                _remove_path(link_path)
                print(f"  [removed] Link   {link_path}")
        for c in ordered:
            legacy_sub = str((c.get("installMeta") or {}).get("legacySkillSubpath") or "").strip()
            if legacy_sub:
                legacy_skill = config_dir / legacy_sub
                if legacy_skill != skill_dst and (legacy_skill.is_symlink() or legacy_skill.exists()):
                    _remove_path(legacy_skill)
                    print(f"  [removed] Legacy {legacy_skill}")

    for c in ordered:
        legacy_hook_sub = str((c.get("installMeta") or {}).get("legacyHookSubpath") or "").strip()
        if legacy_hook_sub:
            legacy_hook = config_dir / legacy_hook_sub
            if legacy_hook.is_symlink() or legacy_hook.exists():
                _remove_path(legacy_hook)
                print(f"  [removed] Hook   {legacy_hook}")
        uninstall_hook_for_harness(c, resolve_config_path(c, home_dir, config_dir))

    for hid in MCP_MANAGED_HARNESSES:
        uninstall_mcp_for_harness(hid, home_dir, config_dir)

    uninstall_claude_agents(home_dir)

    plugin_dst = config_dir / "plugins" / "dev-lead-panel"
    if plugin_dst.is_symlink() or plugin_dst.exists():
        _remove_path(plugin_dst)
        print(f"  [removed] Plugin {plugin_dst}")
    else:
        print("  [skip]    Plugin not installed")

    print("\nUninstall complete. Your state data under ${DEV_LEAD_HOME:-~/.local/share/dev-lead} was preserved.")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Manifest-driven dev-lead harness installer/uninstaller")
    sub = parser.add_subparsers(dest="action", required=True)

    p_in = sub.add_parser("install")
    for flag in ("--repo-dir", "--home-dir", "--dev-lead-home", "--config-dir", "--skill-dst", "--hook-src"):
        p_in.add_argument(flag, required=True)
    p_in.add_argument("--harness-spec", default="auto")
    p_in.add_argument("--link-all-clients", default="0")
    p_in.add_argument("--link-plugin", default="0")
    p_in.add_argument("--custom-skill-dir", default="0")
    p_in.add_argument("--native-hook", default="0")
    p_in.add_argument("--no-mcp", default="0")

    p_un = sub.add_parser("uninstall")
    for flag in ("--repo-dir", "--home-dir", "--dev-lead-home", "--config-dir", "--skill-dst"):
        p_un.add_argument(flag, required=True)
    p_un.add_argument("--custom-skill-dir", default="0")

    args = parser.parse_args(argv)
    return cmd_install(args) if args.action == "install" else cmd_uninstall(args)


if __name__ == "__main__":
    raise SystemExit(main())
