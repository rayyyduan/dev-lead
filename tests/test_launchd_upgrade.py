"""Isolated regression tests for legacy macOS launchd plist self-healing.

Covers `install.sh` and `scripts/dev-lead-service.sh` upgrading legacy
`com.dev-lead.service.plist` entries (`<string>core.service</string>` ->
`<string>hooks.service_runner</string>`) strictly inside temporary sandboxes
with stubbed `launchctl` and `uname` — never touching host `~/Library/LaunchAgents`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "install.sh"
SERVICE_SH = REPO_ROOT / "scripts" / "dev-lead-service.sh"
CLI_PY = REPO_ROOT / "runtime" / "cli.py"

LEGACY_PLIST_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<plist version=\"1.0\">\n"
    "<dict>\n"
    "  <key>Label</key><string>com.dev-lead.service</string>\n"
    "  <key>ProgramArguments</key>\n"
    "  <array>\n"
    f"    <string>{sys.executable}</string>\n"
    "    <string>-m</string>\n"
    "    <string>core.service</string>\n"
    "  </array>\n"
    "</dict>\n"
    "</plist>\n"
)


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _service_status(home_dir: Path, env: dict[str, str]) -> dict:
    proc = subprocess.run(
        [sys.executable, str(CLI_PY), "--home", str(home_dir), "service", "status"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        return json.loads(proc.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return {"running": False, "raw": proc.stdout, "stderr": proc.stderr}


def _stop_service(home_dir: Path, env: dict[str, str]) -> None:
    subprocess.run(
        [sys.executable, str(CLI_PY), "--home", str(home_dir), "service", "stop"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@unittest.skipIf(os.name == "nt", "POSIX shell launchd self-heal tests require bash")
class TestLegacyLaunchdPlistSelfHeal(unittest.TestCase):
    def _make_sandbox(self, tmp: str, *, uname_value: str = "Darwin") -> dict[str, Path | dict[str, str]]:
        root = Path(tmp)
        fake_bin = root / "bin"
        fake_home = root / "h"
        fake_launchd = fake_home / "Library" / "LaunchAgents"
        fake_cfg = fake_home / ".gemini" / "config"
        fake_dl = fake_home / ".local" / "share" / "dev-lead"
        for d in (fake_bin, fake_launchd, fake_cfg, fake_dl):
            d.mkdir(parents=True, exist_ok=True)

        _write_executable(fake_bin / "uname", f"#!/usr/bin/env bash\necho '{uname_value}'\n")
        # Default stub prevents any setup command from ever touching host `/bin/launchctl`.
        _write_executable(fake_bin / "launchctl", "#!/usr/bin/env bash\nexit 1\n")
        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        env["HOME"] = str(fake_home)
        env["DEV_LEAD_HOME"] = str(fake_dl)
        env["ANTIGRAVITY_CONFIG_DIR"] = str(fake_cfg)
        env["DEV_LEAD_LAUNCHD_DIR"] = str(fake_launchd)
        env["DEV_LEAD_NO_RELOAD_SIDECAR"] = "1"
        env["DEV_LEAD_NO_MCP"] = "1"
        env["DEV_LEAD_PYTHON"] = sys.executable
        return {
            "root": root,
            "bin": fake_bin,
            "home": fake_home,
            "launchd": fake_launchd,
            "dl": fake_dl,
            "plist": fake_launchd / "com.dev-lead.service.plist",
            "log": root / "launchctl.log",
            "env": env,
        }

    def test_restart_stops_running_old_service_before_loading_upgraded_plist(self) -> None:
        """P1 regression: running old service holds .service.lock; restart must stop it first."""
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="dlu-") as tmp:
            sb = self._make_sandbox(tmp, uname_value="Darwin")
            env: dict[str, str] = sb["env"]  # type: ignore[assignment]
            dl: Path = sb["dl"]  # type: ignore[assignment]
            plist: Path = sb["plist"]  # type: ignore[assignment]
            log_file: Path = sb["log"]  # type: ignore[assignment]
            fake_bin: Path = sb["bin"]  # type: ignore[assignment]

            # Start a real running service BEFORE putting legacy plist in place,
            # so `.service.lock` is genuinely held by `old_pid`.
            start_proc = subprocess.run(
                ["bash", str(SERVICE_SH), "start", "--home", str(dl)],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            try:
                self.assertEqual(start_proc.returncode, 0, start_proc.stdout + start_proc.stderr)
                before = _service_status(dl, env)
                self.assertTrue(before.get("running"), before)
                old_pid = int(before["pid"])

                # Place legacy plist pointing to core.service.
                plist.write_text(LEGACY_PLIST_XML, encoding="utf-8")

                # Stub launchctl: `bootout` fails/does not kill (forcing fallback `service stop`
                # and `wait_for_pid_exit`), and `load -w` spawns the upgraded `hooks.service_runner`.
                _write_executable(
                    fake_bin / "launchctl",
                    (
                        "#!/usr/bin/env bash\n"
                        f"echo \"$@\" >> '{log_file}'\n"
                        "case \"$1\" in\n"
                        "  print|list) exit 0 ;;\n"
                        "  bootout) exit 1 ;;\n"
                        "  unload) exit 0 ;;\n"
                        "  load)\n"
                        f"    nohup env DEV_LEAD_HOME='{dl}' PYTHONPATH='{REPO_ROOT}' "
                        f"'{sys.executable}' -m hooks.service_runner --home '{dl}' >/dev/null 2>&1 </dev/null &\n"
                        "    exit 0\n"
                        "    ;;\n"
                        "esac\n"
                        "exit 0\n"
                    ),
                )

                res = subprocess.run(
                    ["bash", str(SERVICE_SH), "restart", "--home", str(dl)],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("restarted via upgraded launchd plist", res.stdout)

                new_xml = plist.read_text(encoding="utf-8")
                self.assertIn("<string>hooks.service_runner</string>", new_xml)
                self.assertNotIn("<string>core.service</string>", new_xml)

                after = _service_status(dl, env)
                self.assertTrue(after.get("running"), after)
                self.assertNotEqual(int(after["pid"]), old_pid)

                calls = log_file.read_text(encoding="utf-8").splitlines()
                bootout_idx = next(i for i, c in enumerate(calls) if c.startswith("bootout "))
                load_idx = next(i for i, c in enumerate(calls) if c.startswith("load -w "))
                self.assertLess(bootout_idx, load_idx, calls)
            finally:
                _stop_service(dl, env)

    def test_install_sh_upgrades_loaded_legacy_plist_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="dlu-") as tmp:
            sb = self._make_sandbox(tmp, uname_value="Darwin")
            env: dict[str, str] = sb["env"]  # type: ignore[assignment]
            dl: Path = sb["dl"]  # type: ignore[assignment]
            plist: Path = sb["plist"]  # type: ignore[assignment]
            log_file: Path = sb["log"]  # type: ignore[assignment]
            fake_bin: Path = sb["bin"]  # type: ignore[assignment]

            # Start real running service to prove `install.sh` -> `install-launchd --load`
            # releases `.service.lock` before loading the upgraded plist.
            start_proc = subprocess.run(
                ["bash", str(SERVICE_SH), "start", "--home", str(dl)],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            try:
                self.assertEqual(start_proc.returncode, 0, start_proc.stdout + start_proc.stderr)
                old_pid = int(_service_status(dl, env)["pid"])
                plist.write_text(LEGACY_PLIST_XML, encoding="utf-8")

                _write_executable(
                    fake_bin / "launchctl",
                    (
                        "#!/usr/bin/env bash\n"
                        f"echo \"$@\" >> '{log_file}'\n"
                        "case \"$1\" in\n"
                        "  print|list) exit 0 ;;\n"
                        "  bootout|unload) exit 0 ;;\n"
                        "  load)\n"
                        f"    nohup env DEV_LEAD_HOME='{dl}' PYTHONPATH='{REPO_ROOT}' "
                        f"'{sys.executable}' -m hooks.service_runner --home '{dl}' >/dev/null 2>&1 </dev/null &\n"
                        "    exit 0\n"
                        "    ;;\n"
                        "esac\n"
                        "exit 0\n"
                    ),
                )

                proc = subprocess.run(
                    ["bash", str(INSTALL_SH), "--harness", "antigravity"],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                new_xml = plist.read_text(encoding="utf-8")
                self.assertIn("<string>hooks.service_runner</string>", new_xml)
                self.assertNotIn("<string>core.service</string>", new_xml)
                calls = log_file.read_text(encoding="utf-8")
                self.assertIn("bootout ", calls)
                self.assertIn("load -w ", calls)

                # Wait briefly for the spawned upgraded service and verify no lock conflict.
                after = _service_status(dl, env)
                for _ in range(40):
                    if after.get("running") and int(after.get("pid") or 0) != old_pid:
                        break
                    import time
                    time.sleep(0.05)
                    after = _service_status(dl, env)
                self.assertTrue(after.get("running"), after)
                self.assertNotEqual(int(after["pid"]), old_pid)

                # Second run must be a pure idempotent no-op (zero launchctl calls).
                log_file.write_text("", encoding="utf-8")
                proc2 = subprocess.run(
                    ["bash", str(INSTALL_SH), "--harness", "antigravity"],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
                self.assertEqual(log_file.read_text(encoding="utf-8").strip(), "")
            finally:
                _stop_service(dl, env)

    def test_install_sh_rewrites_unloaded_legacy_plist_without_loading(self) -> None:
        """P3 regression: stopped/unloaded legacy plist is rewritten without `--load`."""
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="dlu-") as tmp:
            sb = self._make_sandbox(tmp, uname_value="Darwin")
            env: dict[str, str] = sb["env"]  # type: ignore[assignment]
            plist: Path = sb["plist"]  # type: ignore[assignment]
            log_file: Path = sb["log"]  # type: ignore[assignment]
            fake_bin: Path = sb["bin"]  # type: ignore[assignment]

            plist.write_text(LEGACY_PLIST_XML, encoding="utf-8")
            _write_executable(
                fake_bin / "launchctl",
                (
                    "#!/usr/bin/env bash\n"
                    f"echo \"$@\" >> '{log_file}'\n"
                    "case \"$1\" in\n"
                    "  print|list) exit 1 ;;\n"
                    "esac\n"
                    "exit 0\n"
                ),
            )

            proc = subprocess.run(
                ["bash", str(INSTALL_SH), "--harness", "antigravity"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            new_xml = plist.read_text(encoding="utf-8")
            self.assertIn("<string>hooks.service_runner</string>", new_xml)
            self.assertNotIn("<string>core.service</string>", new_xml)

            calls = log_file.read_text(encoding="utf-8")
            self.assertNotIn("load ", calls)
            self.assertNotIn("bootout ", calls)

    def test_install_sh_preserves_custom_plist_and_skips_non_darwin(self) -> None:
        custom_xml = "<plist><dict><key>Label</key><string>custom</string></dict></plist>\n"
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="dlu-") as tmp:
            sb = self._make_sandbox(tmp, uname_value="Darwin")
            env: dict[str, str] = sb["env"]  # type: ignore[assignment]
            plist: Path = sb["plist"]  # type: ignore[assignment]
            log_file: Path = sb["log"]  # type: ignore[assignment]
            fake_bin: Path = sb["bin"]  # type: ignore[assignment]

            plist.write_text(custom_xml, encoding="utf-8")
            _write_executable(fake_bin / "launchctl", f"#!/usr/bin/env bash\necho \"$@\" >> '{log_file}'\nexit 0\n")

            proc = subprocess.run(
                ["bash", str(INSTALL_SH), "--harness", "antigravity"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(plist.read_text(encoding="utf-8"), custom_xml)
            self.assertFalse(log_file.exists())

        with tempfile.TemporaryDirectory(dir="/tmp", prefix="dlu-") as tmp:
            sb = self._make_sandbox(tmp, uname_value="Linux")
            env = sb["env"]  # type: ignore[assignment]
            plist = sb["plist"]  # type: ignore[assignment]
            log_file = sb["log"]  # type: ignore[assignment]
            fake_bin = sb["bin"]  # type: ignore[assignment]

            plist.write_text(LEGACY_PLIST_XML, encoding="utf-8")
            _write_executable(fake_bin / "launchctl", f"#!/usr/bin/env bash\necho \"$@\" >> '{log_file}'\nexit 0\n")

            proc = subprocess.run(
                ["bash", str(INSTALL_SH), "--harness", "antigravity"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(plist.read_text(encoding="utf-8"), LEGACY_PLIST_XML)
            self.assertFalse(log_file.exists())


if __name__ == "__main__":
    unittest.main()
