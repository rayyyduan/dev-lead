"""W3 Hot-Path Revolution tests: UDS service, Go native hook (P95 <= 10ms), budgeted context, capabilities/doctor, policy engine, and Sidecar UDS channel."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
import runtime  # noqa: E402
from core.context_builder import build_recovery_context, estimate_tokens  # noqa: E402
from core.policy import evaluate_policy, merge_policies, parse_policy_document  # noqa: E402
from runtime.service import DevLeadServiceServer, query_service_status, send_service_request  # noqa: E402
from plugins.harnesses import get_plugin, list_plugins  # noqa: E402

CLI_PATH = REPO_ROOT / "runtime" / "cli.py"
SERVICE_SH = REPO_ROOT / "scripts" / "dev-lead-service.sh"
INSTALL_SH = REPO_ROOT / "install.sh"
GO_DIR = REPO_ROOT / "native" / "dev-lead-hook"
KERNEL_CLIENT_MJS = REPO_ROOT / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "lib" / "infra" / "kernel-client.mjs"


def _make_short_tempdir(prefix: str = "dlw3-") -> tempfile.TemporaryDirectory[str]:
    # Keep Unix domain socket path well below macOS 104-byte AF_UNIX sun_path limit.
    return tempfile.TemporaryDirectory(prefix=prefix, dir="/tmp")


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


class TestHotPathServiceAndGoHook(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = _make_short_tempdir("dlw3s-")
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.server: DevLeadServiceServer | None = None
        self.thread: threading.Thread | None = None

    def tearDown(self) -> None:
        if self.server is not None:
            try:
                self.server.shutdown()
            except Exception:
                pass
            if self.thread is not None:
                self.thread.join(timeout=3)
            self.server.cleanup()
        self._tmp.cleanup()

    def _start_service(self) -> DevLeadServiceServer:
        srv = DevLeadServiceServer(self.home)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        self.server = srv
        self.thread = t
        return srv

    def _seed_instance(self, lead: str = "hot-lead", session_id: str = "sess-hot-1") -> None:
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, lead, scope="热路径压测与策略校验", workspace=str(self.root / "ws"))
            core.claim_owner(conn, self.home, lead, session_id, harness="antigravity", cwd=str(self.root / "ws"))
            core.bind_session(conn, self.home, session_id, lead, harness="antigravity")
            core.create_task(conn, self.home, lead, "验证热路径稳定性", code="T1")
        finally:
            conn.close()

    def test_uds_service_all_rpcs_and_cleanup(self) -> None:
        self._seed_instance()
        srv = self._start_service()

        sock_path = self.home / "dev-lead.sock"
        pid_path = self.home / ".service.pid"
        self.assertTrue(sock_path.exists())
        self.assertEqual(stat.S_IMODE(sock_path.stat().st_mode), 0o600)
        self.assertEqual(int(pid_path.read_text(encoding="utf-8").strip()), os.getpid())

        # 1. health
        h = send_service_request(self.home, {"op": "health"})
        self.assertTrue(h["ok"])
        self.assertEqual(h["pid"], os.getpid())
        self.assertGreaterEqual(h["schemaVersion"], 4)

        # 2. hook (ALLOW + DENY)
        allow_resp = send_service_request(
            self.home,
            {
                "op": "hook",
                "args": ["--harness", "antigravity"],
                "stdin": {
                    "hookEventName": "PreToolUse",
                    "conversationId": "sess-hot-1",
                    "toolCall": {"name": "write_file", "args": {"TargetFile": str(self.root / "ws" / "ok.py")}},
                },
            },
        )
        self.assertTrue(allow_resp["ok"])
        self.assertEqual(allow_resp["output"], {})

        deny_resp = send_service_request(
            self.home,
            {
                "op": "hook",
                "args": ["--harness", "antigravity"],
                "stdin": {
                    "hookEventName": "PreToolUse",
                    "conversationId": "sess-hot-1",
                    "toolCall": {"name": "write_file", "args": {"TargetFile": str(self.home / "hot-lead" / "state.md")}},
                },
            },
        )
        self.assertTrue(deny_resp["ok"])
        self.assertEqual(deny_resp["output"].get("decision"), "deny")
        self.assertIn("只读投影", deny_resp["output"].get("reason", ""))

        # 3. gate
        gate_resp = send_service_request(
            self.home,
            {
                "op": "gate",
                "session_id": "sess-hot-1",
                "harness": "antigravity",
                "tool_name": "write_file",
                "tool_input": {"TargetFile": str(self.home / "hot-lead" / "state.md")},
            },
        )
        self.assertTrue(gate_resp["ok"])
        self.assertEqual(gate_resp["result"]["decision"], "DENY")

        # 4. context_build
        ctx_resp = send_service_request(self.home, {"op": "context_build", "lead_name": "hot-lead", "token_budget": 1500})
        self.assertTrue(ctx_resp["ok"])
        self.assertLessEqual(ctx_resp["result"]["estimatedTokens"], 1500)

        # 5. policy_eval
        pol_resp = send_service_request(self.home, {"op": "policy_eval", "action": "read", "lead_name": "hot-lead"})
        self.assertTrue(pol_resp["ok"])
        self.assertEqual(pol_resp["result"]["decision"], "ALLOW")

        # 6. cli (read + structured error)
        cli_ok = send_service_request(self.home, {"op": "cli", "args": ["overview-snapshot"]})
        self.assertTrue(cli_ok["ok"])
        self.assertIn("instances", cli_ok["result"])

        cli_err = send_service_request(self.home, {"op": "cli", "args": ["decision-snooze", "--key", "hot-lead::P999", "--duration", "15m"]})
        self.assertFalse(cli_err["ok"])
        self.assertEqual(cli_err["errorCode"], "NOT_FOUND")

        # 7. shutdown cleans up socket & pid
        shut = send_service_request(self.home, {"op": "shutdown"})
        self.assertTrue(shut["ok"])
        assert self.thread is not None
        self.thread.join(timeout=3)
        srv.cleanup()
        self.server = None
        self.assertFalse(sock_path.exists())
        self.assertFalse(pid_path.exists())

    def test_go_native_hook_50_runs_p95_under_10ms_and_python_fallback(self) -> None:
        go_bin = shutil.which("go")
        if not go_bin:
            self.skipTest("go toolchain not installed")

        self._seed_instance()
        native_bin = self.root / "dev-lead-hook"
        build = subprocess.run(
            [go_bin, "build", "-ldflags", f"-s -w -X main.defaultRepoDir={REPO_ROOT}", "-o", str(native_bin), "."],
            cwd=str(GO_DIR),
            env={**os.environ, "CGO_ENABLED": "0"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(build.returncode, 0, f"go build failed: {build.stderr}")

        svc_proc = subprocess.Popen(
            [sys.executable, "-m", "runtime.service", "--home", str(self.home)],
            cwd=str(REPO_ROOT),
            env={**os.environ, "DEV_LEAD_HOME": str(self.home), "PYTHONPATH": str(REPO_ROOT)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            ready = False
            for _ in range(100):
                if (self.home / "dev-lead.sock").exists():
                    try:
                        if send_service_request(self.home, {"op": "health"}, timeout=0.2).get("ok"):
                            ready = True
                            break
                    except Exception:
                        pass
                time.sleep(0.02)
            self.assertTrue(ready, "dev-lead-service subprocess did not become ready")

            env = {**os.environ, "DEV_LEAD_HOME": str(self.home)}
            allow_payload = json.dumps({
                "hookEventName": "PreToolUse",
                "conversationId": "sess-hot-1",
                "toolCall": {"name": "write_file", "args": {"TargetFile": str(self.root / "ws" / "ok.py")}},
            }).encode("utf-8")
            deny_payload = json.dumps({
                "hookEventName": "PreToolUse",
                "conversationId": "sess-hot-1",
                "toolCall": {"name": "write_file", "args": {"TargetFile": str(self.home / "hot-lead" / "state.md")}},
            }).encode("utf-8")

            # Measure 50 consecutive PreToolUse hook spawns using Node's native libuv spawnSync
            # (matching real Antigravity / Claude Code / Cursor host invocation without Python subprocess overhead).
            if shutil.which("node"):
                bench_js = f"""
import {{ spawnSync }} from 'node:child_process';
const bin = {json.dumps(str(native_bin))};
const payload = {json.dumps(allow_payload.decode('utf-8'))};
const env = {{ ...process.env, DEV_LEAD_HOME: {json.dumps(str(self.home))} }};
for (let i = 0; i < 5; i++) {{
  const w = spawnSync(bin, ['--harness', 'antigravity'], {{ input: payload, env }});
  if (w.status !== 0 || String(w.stdout).trim() !== '{{}}') throw new Error('warmup failed');
}}
const ms = [];
for (let i = 0; i < 50; i++) {{
  const t0 = performance.now();
  const r = spawnSync(bin, ['--harness', 'antigravity'], {{ input: payload, env }});
  ms.push(performance.now() - t0);
  if (r.status !== 0 || String(r.stdout).trim() !== '{{}}') throw new Error('unexpected stdout: ' + String(r.stdout));
}}
console.log(JSON.stringify(ms));
"""
                bench_proc = subprocess.run(
                    ["node", "--input-type=module", "-e", bench_js],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                latencies_ms = [float(x) for x in json.loads(bench_proc.stdout.strip())]
            else:
                for _ in range(3):
                    warm = subprocess.run([str(native_bin), "--harness", "antigravity"], input=allow_payload, capture_output=True, env=env, close_fds=False, check=True)
                    self.assertEqual(json.loads(warm.stdout.decode("utf-8")), {})
                latencies_ms = []
                for _ in range(50):
                    t0 = time.perf_counter()
                    proc = subprocess.run([str(native_bin), "--harness", "antigravity"], input=allow_payload, capture_output=True, env=env, close_fds=False, check=True)
                    latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    self.assertEqual(proc.stdout.strip(), b"{}")

            p50 = _percentile(latencies_ms, 50)
            p95 = _percentile(latencies_ms, 95)
            p99 = _percentile(latencies_ms, 99)
            self.assertLessEqual(p95, 10.0, f"Go native PreToolUse P95={p95:.2f}ms exceeded 10ms (P50={p50:.2f}ms, P99={p99:.2f}ms)")

            # Verify DENY via UDS hot path
            deny_uds = subprocess.run([str(native_bin), "--harness", "antigravity"], input=deny_payload, capture_output=True, env=env, check=True)
            self.assertEqual(json.loads(deny_uds.stdout.decode("utf-8")).get("decision"), "deny")
        finally:
            try:
                send_service_request(self.home, {"op": "shutdown"}, timeout=0.5)
            except Exception:
                svc_proc.terminate()
            svc_proc.wait(timeout=3)

        # Service stopped -> Go binary MUST transparently fall back to Python hook with identical behavior.
        deny_fb = subprocess.run([str(native_bin), "--harness", "antigravity"], input=deny_payload, capture_output=True, env=env, check=True)
        self.assertEqual(json.loads(deny_fb.stdout.decode("utf-8")).get("decision"), "deny")
        allow_fb = subprocess.run([str(native_bin), "--harness", "antigravity"], input=allow_payload, capture_output=True, env=env, check=True)
        self.assertEqual(json.loads(allow_fb.stdout.decode("utf-8")), {})

    def test_sidecar_kernel_client_prefers_uds_and_falls_back_to_spawn(self) -> None:
        if not shutil.which("node"):
            self.skipTest("node not installed")
        self._seed_instance()
        self._start_service()

        # Pass an invalid pythonBin so any spawn attempt would fail; proves UDS channel served the RPC.
        node_script = f"""
import {{ createKernelClient }} from {json.dumps(KERNEL_CLIENT_MJS.as_uri())};
const home = {json.dumps(str(self.home))};
const client = createKernelClient({{ devLeadHome: home, pythonBin: '/nonexistent/python-must-not-spawn' }});
const ov = await client.getOverviewSnapshot();
let errCode = '';
try {{
  await client.snoozeDecision({{ key: 'hot-lead::P999', duration: '15m' }});
}} catch (e) {{
  errCode = e.errorCode || e.code || '';
}}
console.log(JSON.stringify({{ leadCount: (ov.instances || []).length, errCode }}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", node_script], capture_output=True, text=True, check=True)
        res = json.loads(proc.stdout.strip())
        self.assertEqual(res["leadCount"], 1)
        self.assertEqual(res["errCode"], "NOT_FOUND")

        # Stop UDS service and verify seamless fallback to Python CLI spawn.
        assert self.server is not None and self.thread is not None
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.server.cleanup()
        self.server = None

        fb_script = f"""
import {{ createKernelClient }} from {json.dumps(KERNEL_CLIENT_MJS.as_uri())};
const client = createKernelClient({{ devLeadHome: {json.dumps(str(self.home))} }});
const ov = await client.getOverviewSnapshot();
console.log(JSON.stringify({{ leadCount: (ov.instances || []).length }}));
"""
        proc_fb = subprocess.run(["node", "--input-type=module", "-e", fb_script], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(proc_fb.stdout.strip())["leadCount"], 1)

    def test_service_shell_script_and_install_native_hook(self) -> None:
        # 1. dev-lead-service.sh start / status / stop / install-launchd / install-systemd
        env = {
            **os.environ,
            "DEV_LEAD_HOME": str(self.home),
            "DEV_LEAD_LAUNCHD_DIR": str(self.root / "launchd"),
            "DEV_LEAD_SYSTEMD_DIR": str(self.root / "systemd"),
        }
        subprocess.run(["bash", str(SERVICE_SH), "start", "--home", str(self.home)], env=env, capture_output=True, text=True, check=True)
        try:
            st = subprocess.run(["bash", str(SERVICE_SH), "status", "--home", str(self.home)], env=env, capture_output=True, text=True, check=True)
            st_json = json.loads(st.stdout)
            self.assertTrue(st_json["running"])
        finally:
            subprocess.run(["bash", str(SERVICE_SH), "stop", "--home", str(self.home)], env=env, capture_output=True, text=True, check=True)

        st_after = query_service_status(self.home)
        self.assertFalse(st_after["running"])

        subprocess.run(["bash", str(SERVICE_SH), "install-launchd", "--home", str(self.home)], env=env, capture_output=True, text=True, check=True)
        subprocess.run(["bash", str(SERVICE_SH), "install-systemd", "--home", str(self.home)], env=env, capture_output=True, text=True, check=True)
        self.assertTrue((self.root / "launchd" / "com.dev-lead.service.plist").is_file())
        self.assertTrue((self.root / "systemd" / "dev-lead-service.service").is_file())

        # 2. install.sh --native-hook in isolated sandbox
        if shutil.which("go"):
            fake_home = self.root / "fake-user-home"
            cfg_dir = self.root / "fake-agy-cfg"
            dl_home = self.root / "fake-dl-home"
            fake_home.mkdir()
            inst_env = {
                **os.environ,
                "HOME": str(fake_home),
                "DEV_LEAD_HOME": str(dl_home),
                "ANTIGRAVITY_CONFIG_DIR": str(cfg_dir),
            }
            proc = subprocess.run(
                ["bash", str(INSTALL_SH), "--harness", "antigravity", "--native-hook"],
                env=inst_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            meta = json.loads((dl_home / ".install-meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["nativeHook"])
            self.assertTrue(Path(meta["nativeHookBin"]).is_file())
            hooks_cfg = json.loads((cfg_dir / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(hooks_cfg["dev-lead"]["PreInvocation"][0]["command"], meta["nativeHookBin"])


class TestContextBuilderCapabilitiesAndPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = _make_short_tempdir("dlw3p-")
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_context_builder_hard_budget_and_explicit_pagination_notices(self) -> None:
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(
                conn,
                self.home,
                "mega-lead",
                scope="超大规模上下文裁剪验证",
                workspace=str(self.root / "repo"),
                key_decisions=[f"关键架构决策 #{i}：坚持零外部依赖与严格证据门禁" for i in range(1, 25)],
                rules_md="\n".join(f"- 专项规则第 {i} 条：禁止跳过测试并保持单一事实源" for i in range(1, 40)),
            )
            for i in range(1, 45):
                core.create_task(
                    conn,
                    self.home,
                    "mega-lead",
                    f"处理高并发模块边界问题 #{i} 并补齐回归测试与验证日志",
                    code=f"T{i}",
                    agent_id=f"agent-{i}",
                    sublines=[f"下一步：完成模块 {i} 的单元测试和压测验证"],
                )
            for i in range(1, 22):
                core.create_decision(
                    conn,
                    self.home,
                    "mega-lead",
                    f"方案分叉待拍板 #{i}：是否启用增量索引缓存？",
                    decision_id=f"P{i}",
                    body="增量索引缓存可降低冷启动扫描耗时，请确认是否开启",
                    options=[{"key": "A", "label": "启用", "recommended": True}, {"key": "B", "label": "暂缓"}],
                )
            for i in range(1, 15):
                core.record_evidence(
                    conn,
                    self.home,
                    lead_name="mega-lead",
                    task_id=f"T{i}",
                    kind="test",
                    command=f"pytest tests/test_mod_{i}.py -q",
                    exit_code=0,
                    result="pass",
                    revision="abc123456789",
                )

            pkg = build_recovery_context(conn, self.home, lead_name="mega-lead", token_budget=2500)
            self.assertTrue(pkg["ok"])
            self.assertLessEqual(pkg["estimatedTokens"], 2500)
            self.assertEqual(pkg["estimatedTokens"], estimate_tokens(pkg["text"]))
            self.assertTrue(pkg["truncated"])
            self.assertIn("省略了", pkg["text"])
            self.assertIn("core/cli.py", pkg["text"])
            self.assertGreater(pkg["omittedCounts"]["active_tasks"], 0)
            self.assertGreater(pkg["omittedCounts"]["decisions_and_blockers"], 0)

            # Verify tight custom budget via CLI as well
            proc = subprocess.run(
                [sys.executable, str(CLI_PATH), "--home", str(self.home), "context", "build", "--lead", "mega-lead", "--budget", "900"],
                capture_output=True,
                text=True,
                check=True,
            )
            cli_pkg = json.loads(proc.stdout)
            self.assertLessEqual(cli_pkg["estimatedTokens"], 900)
            self.assertIn("省略了", cli_pkg["text"])

            # Verify hooks/messages.py build_recovery_message switches to budgeted summary on large state.md
            from hooks import messages as hm

            plugin = get_plugin("antigravity")
            ev = plugin.parse_event({
                "hookEventName": "PreInvocation",
                "conversationId": "sess-mega",
                "lastUserInput": "/dev-lead mega-lead",
                "cwd": str(self.root / "repo"),
            })
            prefs_path, prefs_text, _ = hm.ensure_prefs(self.home)
            health = runtime.evaluate_instance_health(conn, self.home, "mega-lead", emit_stalled_events=False)
            msg = hm.build_recovery_message(
                conn, self.home, plugin, ev, "mega-lead",
                reason="compact", created=False, health=health, needs_rename=False,
                prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
            )
            self.assertIn("当前实例预算摘要", msg)
            self.assertIn("省略了", msg)
            self.assertNotIn("当前实例只读投影", msg)
        finally:
            conn.close()

    def test_four_harness_capabilities_and_doctor_cli(self) -> None:
        required_keys = {
            "supports_katex",
            "supports_user_markdown",
            "supports_token_count",
            "supports_compact_event",
            "supports_native_session_api",
            "supports_pre_tool_use_matcher",
            "delivery_mode",
        }
        names = {p.name for p in list_plugins()}
        self.assertTrue({"antigravity", "claude", "codex", "cursor"}.issubset(names))
        for hid in ("antigravity", "claude", "codex", "cursor"):
            caps = get_plugin(hid).capabilities()
            self.assertTrue(required_keys.issubset(caps.keys()), f"{hid} missing capability keys")

        self.assertTrue(get_plugin("antigravity").capabilities()["supports_katex"])
        self.assertEqual(get_plugin("antigravity").capabilities()["delivery_mode"], "agentapi")
        self.assertFalse(get_plugin("claude").capabilities()["supports_katex"])
        self.assertTrue(get_plugin("claude").capabilities()["supports_compact_event"])
        self.assertFalse(get_plugin("cursor").capabilities()["supports_pre_tool_use_matcher"])

        proc = subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), "doctor"],
            capture_output=True,
            text=True,
            check=True,
        )
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"])
        self.assertTrue(doc["database"]["healthy"])
        self.assertEqual(doc["database"]["journalMode"], "wal")
        self.assertIn("antigravity", doc["harnesses"])
        self.assertIn("claude", doc["harnesses"])
        self.assertIn("codex", doc["harnesses"])
        self.assertIn("cursor", doc["harnesses"])
        for hid in ("antigravity", "claude", "codex", "cursor"):
            self.assertEqual(
                doc["harnesses"][hid],
                get_plugin(hid).capabilities(),
                f"standalone doctor capabilities drifted from plugin.capabilities() for {hid}",
            )
        self.assertIn("service", doc)
        self.assertIn("plugins", doc)

    def test_policy_semantic_merge_external_project_rules_and_lease_enforcement(self) -> None:
        repo_dir = self.root / "app-repo"
        repo_dir.mkdir()
        host_id = "mac-work-01"

        # L1 Global preferences: explicit JSON policy block (soft reply_style + allow_actions + limit)
        (self.home / "preferences.md").write_text(
            "# Global\n"
            "```dev-lead-policy\n"
            '{"soft":{"reply_style":"cat-latex"},'
            '"hard":{"allow_actions":["read","write","execute","commit","merge"],"limits":{"max_files":30}}}\n'
            "```\n",
            encoding="utf-8",
        )
        # L2 Machine-local: overrides soft style, denies push via explicit JSON block, tighter max_files.
        # Free-form Chinese device prose is intentionally NOT scraped by core/policy.py (owned by plugin).
        (self.home / "local.md").write_text(
            "# Local\n"
            "- 受保护设备：`PROD-PHONE-01`\n"
            "```dev-lead-policy\n"
            '{"soft":{"reply_style":"minimal"},'
            '"hard":{"deny_actions":["push"],"deny_paths":["**/secrets/**"],"limits":{"max_files":12}}}\n'
            "```\n",
            encoding="utf-8",
        )
        # L2.5 External machine project mapping + project personal rules
        mach_dir = self.home / "machines" / host_id
        mach_dir.mkdir(parents=True)
        (mach_dir / "projects.json").write_text(
            json.dumps({"projects": {"pay-app": {"roots": [str(repo_dir)]}}}),
            encoding="utf-8",
        )
        proj_dir = self.home / "projects" / "pay-app"
        proj_dir.mkdir(parents=True)
        (proj_dir / "rules.md").write_text(
            "# Pay App External Personal Rules\n"
            "```dev-lead-policy\n"
            '{"hard":{"require_decision_actions":["merge"],"deny_commands":["\\\\bdeploy-prod\\\\b"],"limits":{"max_files":6}}}\n'
            "```\n",
            encoding="utf-8",
        )

        # L4 Instance attempts to relax local bans (`allow_actions` includes `push`, `max_files: 99`)
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(
                conn,
                self.home,
                "pay-lead",
                workspace=str(repo_dir),
                rules_md=(
                    "```dev-lead-policy\n"
                    '{"soft":{"reply_style":"cat-plain"},'
                    '"hard":{"allow_actions":["read","write","execute","merge","push"],'
                    '"limits":{"max_files":99}}}\n'
                    "```\n"
                ),
            )

            # Soft preference: instance wins (`cat-plain`); Hard limit: strictest min wins (`6`).
            res_read = evaluate_policy(
                conn, self.home, action="read", lead_name="pay-lead", host_id=host_id, cwd=str(repo_dir),
            )
            self.assertEqual(res_read["decision"], "ALLOW")
            self.assertEqual(res_read["projectId"], "pay-app")
            self.assertEqual(res_read["softPreferences"]["reply_style"], "cat-plain")
            self.assertEqual(res_read["limits"]["max_files"], 6)

            # Instance CANNOT lift local.md `deny_actions: push`
            res_push = evaluate_policy(
                conn, self.home, action="push", lead_name="pay-lead", host_id=host_id, cwd=str(repo_dir),
            )
            self.assertEqual(res_push["decision"], "DENY")
            self.assertEqual(res_push["errorCode"], "POLICY_DENIED")

            # Instance CANNOT widen `allow_actions` intersection (`commit` was dropped by L4)
            res_commit = evaluate_policy(
                conn, self.home, action="commit", lead_name="pay-lead", host_id=host_id, cwd=str(repo_dir),
            )
            self.assertEqual(res_commit["decision"], "DENY")

            # Explicit JSON `deny_paths` and `deny_commands` enforce DENY
            res_secret = evaluate_policy(
                conn, self.home, action="write", lead_name="pay-lead", host_id=host_id,
                cwd=str(repo_dir), target_paths=[str(repo_dir / "secrets" / "prod.key")],
            )
            self.assertEqual(res_secret["decision"], "DENY")
            self.assertEqual(res_secret["errorCode"], "POLICY_DENIED")

            res_cmd = evaluate_policy(
                conn, self.home, action="execute", lead_name="pay-lead", host_id=host_id,
                cwd=str(repo_dir), command="deploy-prod --force",
            )
            self.assertEqual(res_cmd["decision"], "DENY")
            self.assertEqual(res_cmd["errorCode"], "POLICY_DENIED")

            # Free-form Markdown device prose in local.md is NOT scraped by core/policy.py (owned by plugin)
            res_dev = evaluate_policy(
                conn,
                self.home,
                action="execute",
                lead_name="pay-lead",
                host_id=host_id,
                cwd=str(repo_dir),
                command="adb -s PROD-PHONE-01 install app.apk",
            )
            self.assertEqual(res_dev["decision"], "ALLOW")

            # External project rules require user confirmation for `merge`
            res_merge = evaluate_policy(
                conn, self.home, action="merge", lead_name="pay-lead", host_id=host_id, cwd=str(repo_dir),
            )
            self.assertEqual(res_merge["decision"], "REQUIRE_DECISION")
            self.assertEqual(res_merge["errorCode"], "DECISION_REQUIRED")

            # Active lease on `device:SIM-99` blocks other sessions (both by resource_id and command token), allows owner!
            core.acquire_lease(
                conn, self.home, "device", "SIM-99",
                owner_host=host_id, owner_session="sess-owner", owner_lead="pay-lead", ttl_ms=60_000,
            )
            res_other = evaluate_policy(
                conn, self.home, action="execute", lead_name="pay-lead", host_id=host_id,
                session_id="sess-intruder", resource_id="SIM-99", cwd=str(repo_dir),
            )
            self.assertEqual(res_other["decision"], "DENY")
            self.assertEqual(res_other["errorCode"], "LEASE_CONFLICT")

            res_other_cmd = evaluate_policy(
                conn, self.home, action="execute", lead_name="pay-lead", host_id=host_id,
                session_id="sess-intruder", command="run-sim --target SIM-99", cwd=str(repo_dir),
            )
            self.assertEqual(res_other_cmd["decision"], "DENY")
            self.assertEqual(res_other_cmd["errorCode"], "LEASE_CONFLICT")

            res_owner = evaluate_policy(
                conn, self.home, action="execute", lead_name="pay-lead", host_id=host_id,
                session_id="sess-owner", resource_id="SIM-99", cwd=str(repo_dir),
            )
            self.assertEqual(res_owner["decision"], "ALLOW")

            # Active filesystem path lease blocks mutating write from another session, allows owner
            wt_dir = self.root / "wt-leased"
            wt_dir.mkdir()
            core.acquire_lease(
                conn, self.home, "worktree", str(wt_dir),
                owner_host=host_id, owner_session="sess-owner", owner_lead="pay-lead", ttl_ms=60_000,
            )
            res_wt_other = evaluate_policy(
                conn, self.home, action="write", lead_name="pay-lead", host_id=host_id,
                session_id="sess-intruder", target_paths=[str(wt_dir / "main.py")], cwd=str(wt_dir),
            )
            self.assertEqual(res_wt_other["decision"], "DENY")
            self.assertEqual(res_wt_other["errorCode"], "LEASE_CONFLICT")

            # Direct merge unit check: deny_commands union & limits min across explicit JSON policy blocks
            m = merge_policies([
                parse_policy_document('```policy\n{"hard":{"deny_commands":["rm -rf /"],"limits":{"max_files":10}}}\n```', layer="local", source="local.md"),
                parse_policy_document('```policy\n{"hard":{"limits":{"max_files":50}}}\n```', layer="instance", source="inst"),
            ])
            self.assertIn("rm -rf /", m["hard"]["deny_commands"])
            self.assertEqual(m["hard"]["limits"]["max_files"], 10)

            # CLI `policy eval` smoke check
            cli_pol = subprocess.run(
                [
                    sys.executable, str(CLI_PATH), "--home", str(self.home),
                    "policy", "eval", "--action", "push", "--lead", "pay-lead", "--host-id", host_id, "--cwd", str(repo_dir),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(cli_pol.stdout)["decision"], "DENY")
        finally:
            conn.close()

    def test_plugin_disable_escape_hatch_restored_for_device_and_git_gates(self) -> None:
        from core.gate import evaluate_pre_tool_use
        from runtime.plugins import disable_plugin, sync_plugins

        builtin_dir = REPO_ROOT / "plugins" / "builtin"
        sync_plugins(self.home, builtin_dir=builtin_dir)

        (self.home / "local.md").write_text(
            "# Local\n"
            "- 受保护设备：`PROD-PHONE-01`\n"
            "```dev-lead-policy\n"
            '{"hard":{"deny_commands":["\\\\bcustom-banned-op\\\\b"]}}\n'
            "```\n",
            encoding="utf-8",
        )

        # 1. With builtin plugins enabled, device and git safety gates DENY via plugins.
        r_dev_on = evaluate_pre_tool_use(
            self.home, "sess-1", "antigravity", "run_command", {"CommandLine": "adb -s PROD-PHONE-01 install app.apk"},
        )
        self.assertEqual(r_dev_on["decision"], "DENY")
        self.assertEqual(r_dev_on.get("plugin_id"), "builtin.protected-device-guard")

        r_git_on = evaluate_pre_tool_use(
            self.home, "sess-1", "antigravity", "run_command", {"CommandLine": "git push --force origin dev"},
        )
        self.assertEqual(r_git_on["decision"], "DENY")
        self.assertEqual(r_git_on.get("plugin_id"), "builtin.git-safety-gate")

        # 2. Disabling plugins MUST actually allow those commands (ADR-0004 escape hatch).
        disable_plugin(self.home, "builtin.protected-device-guard")
        disable_plugin(self.home, "builtin.git-safety-gate")

        r_dev_off = evaluate_pre_tool_use(
            self.home, "sess-1", "antigravity", "run_command", {"CommandLine": "adb -s PROD-PHONE-01 install app.apk"},
        )
        self.assertEqual(r_dev_off["decision"], "ALLOW")

        r_git_off = evaluate_pre_tool_use(
            self.home, "sess-1", "antigravity", "run_command", {"CommandLine": "git push --force origin dev"},
        )
        self.assertEqual(r_git_off["decision"], "ALLOW")

        r_reset_off = evaluate_pre_tool_use(
            self.home, "sess-1", "antigravity", "run_command", {"CommandLine": "git reset --hard HEAD~1"},
        )
        self.assertEqual(r_reset_off["decision"], "ALLOW")

        # 3. Explicit JSON policy blocks and active resource leases STILL enforce DENY.
        r_json_pol = evaluate_pre_tool_use(
            self.home, "sess-1", "antigravity", "run_command", {"CommandLine": "custom-banned-op --now"},
        )
        self.assertEqual(r_json_pol["decision"], "DENY")
        self.assertEqual(r_json_pol["rule"], "policy_denied")

        conn = core.open_db(self.home)
        try:
            core.acquire_lease(
                conn, self.home, "device", "LEASED-DEV-7",
                owner_host="local", owner_session="sess-other", owner_lead="lead-a", ttl_ms=60_000,
            )
            r_lease = evaluate_pre_tool_use(
                self.home, "sess-1", "antigravity", "run_command",
                {"CommandLine": "tool --target LEASED-DEV-7"}, conn=conn,
            )
            self.assertEqual(r_lease["decision"], "DENY")
            self.assertEqual(r_lease.get("error_code"), "LEASE_CONFLICT")
        finally:
            conn.close()

    def test_policy_empty_allowlists_fail_closed_and_custom_actions_enforce_paths(self) -> None:
        # 1. Explicit empty `allow_actions: []` MUST Fail-Closed (never silently ignored as None).
        (self.home / "local.md").write_text(
            "```dev-lead-policy\n"
            '{"hard":{"allow_actions":[],"deny_paths":["**/secrets/**"]}}\n'
            "```\n",
            encoding="utf-8",
        )
        res_empty_act = evaluate_policy(None, self.home, action="read")
        self.assertEqual(res_empty_act["decision"], "DENY")
        self.assertEqual(res_empty_act["errorCode"], "POLICY_DENIED")

        # Same-document second block narrowing first block to `[]` MUST yield `[]` (Fail-Closed).
        parsed_narrow = parse_policy_document(
            '```policy\n{"hard":{"allow_actions":["read","write"]}}\n```\n'
            '```policy\n{"hard":{"allow_actions":[]}}\n```\n',
            layer="local",
            source="local.md",
        )
        self.assertEqual(parsed_narrow["hard"]["allow_actions"], [])

        # 2. Explicit empty `allow_paths: []` MUST Fail-Closed for mutating/custom actions.
        (self.home / "local.md").write_text(
            "```dev-lead-policy\n"
            '{"hard":{"allow_paths":[],"deny_paths":["**/secrets/**"]}}\n'
            "```\n",
            encoding="utf-8",
        )
        res_empty_path = evaluate_policy(
            None, self.home, action="deploy", target_paths=["/repo/app/release.yaml"],
        )
        self.assertEqual(res_empty_path["decision"], "DENY")
        self.assertEqual(res_empty_path["errorCode"], "POLICY_DENIED")

        # 3. Custom action (`deploy`, `commit`) MUST NOT bypass `deny_paths` or non-empty `allow_paths`.
        (self.home / "local.md").write_text(
            "```dev-lead-policy\n"
            '{"hard":{"deny_paths":["**/secrets/**"],"allow_paths":["/repo/safe/**"]}}\n'
            "```\n",
            encoding="utf-8",
        )
        for custom_act in ("deploy", "commit"):
            res_deny_p = evaluate_policy(
                None, self.home, action=custom_act, target_paths=["/repo/secrets/prod.key"],
            )
            self.assertEqual(res_deny_p["decision"], "DENY", f"custom action {custom_act!r} bypassed deny_paths")
            self.assertEqual(res_deny_p["errorCode"], "POLICY_DENIED")

            res_outside_allow = evaluate_policy(
                None, self.home, action=custom_act, target_paths=["/repo/other/file.txt"],
            )
            self.assertEqual(res_outside_allow["decision"], "DENY", f"custom action {custom_act!r} bypassed allow_paths")

            res_inside_allow = evaluate_policy(
                None, self.home, action=custom_act, target_paths=["/repo/safe/file.txt"],
            )
            self.assertEqual(res_inside_allow["decision"], "ALLOW")

        # 4. Path lease conflict also enforces custom non-read actions (e.g. `deploy`).
        wt_dir = self.root / "wt-custom-act"
        wt_dir.mkdir()
        conn = core.open_db(self.home)
        try:
            core.acquire_lease(
                conn, self.home, "worktree", str(wt_dir),
                owner_host="local", owner_session="sess-owner", owner_lead="lead-a", ttl_ms=60_000,
            )
            res_wt_custom = evaluate_policy(
                conn, self.home, action="deploy", session_id="sess-other",
                target_paths=[str(wt_dir / "deploy.yaml")], cwd=str(wt_dir),
            )
            self.assertEqual(res_wt_custom["decision"], "DENY")
            self.assertEqual(res_wt_custom["errorCode"], "LEASE_CONFLICT")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
