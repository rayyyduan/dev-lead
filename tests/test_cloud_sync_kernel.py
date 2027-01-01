"""Comprehensive unit and integration tests for Layer 1 cloud state sync kernel and sync.v1 plugins.

Covers:
  - Portable snapshot export & local-field/secret stripping (Schema v2 unchanged)
  - Bidirectional lossless merge across two machines (preserving local workspace/monitors/owner/agent_id)
  - Concurrent active task UNIQUE(ext_ref) conflict convergence with zero IntegrityError
  - Tombstone anti-resurrection (instance/task/decision) + 90-day pruning
  - preferences.md 3-way merge & zero-data-loss conflict backup
  - Forward-compat Fail-Closed guard (minReaderEnvelopeVersion > 1), SHA-256 tamper rejection, unknown fields
  - Plaintext secret rejection in `sync configure`, standards_plugins syncBackends checks, timeout & stdout caps
  - CAS optimistic concurrency auto pull-merge-retry (success + max-retry cap)
  - 4th custom user-layer sync.v1 plugin end-to-end via CLI & panel `action=sync_now` loop
  - Offline `sync export` / `sync import` (--dry-run & apply)
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "runtime" / "cli.py"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from runtime.plugins import (  # noqa: E402
    CORE_RESERVED_COMMANDS,
    KNOWN_CONTRIBUTES_KEYS,
    MAX_INPROC_TIMEOUT_MS,
    MAX_SUBPROCESS_TIMEOUT_MS,
    MAX_SYNC_STDOUT_BYTES,
    SUPPORTED_CAPABILITIES,
    ManifestError,
    get_plugin_record,
    install_plugin,
    parse_manifest,
    run_cli_extension_command,
    run_plugin_action,
    run_subprocess_stdio,
)
from core.store_comms import list_sync_tombstones, prune_sync_tombstones  # noqa: E402
from plugins.extensions.sync import (  # noqa: E402
    ENVELOPE_VERSION,
    PRE_SYNC_BACKUP_FILENAME,
    SyncEnvelopeError,
    SyncIntegrityError,
    SyncVersionError,
    apply_remote_snapshot,
    assert_no_secret_config_keys,
    configure_sync_backend,
    engine as sync_engine,
    envelope as sync_envelope,
    export_snapshot,
    get_sync_last_state,
    get_sync_status,
    list_sync_backends,
    probe_sync,
    pull_sync,
    push_sync,
    set_sync_last_state,
    sync_now,
    validate_envelope,
)
from plugins.extensions.sync.envelope import compute_payload_sha256  # noqa: E402


CUSTOM_MIRROR_RUNNER = '''#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path


def main() -> int:
    req = json.loads(sys.stdin.read() or "{}")
    op = req.get("operation", "")
    cfg = req.get("config") or {}
    payload = req.get("payload") or {}
    store_path = Path(str(cfg["targetFile"]))
    conflict_file = Path(str(cfg["conflictBudgetFile"])) if cfg.get("conflictBudgetFile") else None

    if op == "sync.probe":
        exists = store_path.is_file()
        rev = ""
        if exists:
            data = json.loads(store_path.read_text(encoding="utf-8"))
            rev = str(data.get("rev", ""))
        print(json.dumps({
            "ok": True,
            "result": {
                "reachable": True,
                "remoteExists": exists,
                "remoteRev": rev,
                "warnings": [],
                "detail": "ok",
                "sawCustomToken": bool(os.environ.get("CUSTOM_SYNC_TOKEN")),
                "sawLeakedSecret": bool(os.environ.get("OPENAI_API_KEY")),
            },
        }))
        return 0

    if op == "sync.fetch":
        if not store_path.is_file():
            print(json.dumps({"ok": True, "result": {"exists": False, "remoteRev": "", "envelope": None}}))
            return 0
        data = json.loads(store_path.read_text(encoding="utf-8"))
        print(json.dumps({
            "ok": True,
            "result": {"exists": True, "remoteRev": str(data.get("rev", "")), "envelope": data.get("envelope")},
        }))
        return 0

    if op == "sync.put":
        expected = str(payload.get("expectedRev") or "")
        cur_data = json.loads(store_path.read_text(encoding="utf-8")) if store_path.is_file() else None
        cur_rev = str(cur_data.get("rev", "")) if cur_data else ""

        if cur_data is not None and expected != cur_rev:
            print(json.dumps({
                "ok": True,
                "result": {"conflict": True, "remoteRev": cur_rev, "detail": f"rev mismatch: {expected} != {cur_rev}"},
            }))
            return 0

        if conflict_file and conflict_file.is_file():
            budget = int(conflict_file.read_text(encoding="utf-8").strip() or "0")
            if budget > 0:
                conflict_file.write_text(str(budget - 1), encoding="utf-8")
                print(json.dumps({
                    "ok": True,
                    "result": {"conflict": True, "remoteRev": cur_rev, "detail": "simulated concurrent update"},
                }))
                return 0

        next_num = (int(cur_rev.split("-", 1)[1]) + 1) if cur_rev.startswith("rev-") else 1
        next_rev = f"rev-{next_num}"
        store_path.parent.mkdir(parents=True, exist_ok=True)
        store_path.write_text(json.dumps({
            "rev": next_rev,
            "message": payload.get("message", ""),
            "envelope": payload.get("envelope"),
        }, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"ok": True, "result": {"conflict": False, "remoteRev": next_rev, "detail": "saved"}}))
        return 0

    print(json.dumps({"ok": False, "error": f"unsupported operation: {op}"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _write_custom_sync_plugin(
    pkg_dir: Path,
    *,
    plugin_id: str = "local.file-mirror",
    backend_id: str = "file-mirror",
    label: str = "本地文件镜像同步",
    script_body: str = CUSTOM_MIRROR_RUNNER,
    timeout_ms: int = 20000,
) -> Path:
    (pkg_dir / "bin").mkdir(parents=True, exist_ok=True)
    manifest = {
        "manifestVersion": 1,
        "id": plugin_id,
        "name": label,
        "version": "1.0.0",
        "description": "Test 4th user-layer sync.v1 backend plugin",
        "dataSchemaVersion": 1,
        "compatibility": {
            "pluginApiVersion": ">=1.0 <2.0",
            "minKernelVersion": "0.0.1",
            "requiredCapabilities": ["sync.v1"],
            "optionalCapabilities": ["ui_state.v1", "panel.slot.v1"],
        },
        "runtime": {
            "mode": "subprocess_stdio",
            "entry": "bin/run.py",
            "interpreter": "python3",
            "timeoutMs": timeout_ms,
            "failurePolicy": "fail_open",
        },
        "permissions": {
            "kernel": ["ui_state.own", "kv.own"],
            "env": ["CUSTOM_SYNC_TOKEN"],
        },
        "contributes": {
            "syncBackends": [
                {
                    "id": backend_id,
                    "label": label,
                    "description": "Custom mirror for tests",
                    "requiredEnvVars": [],
                    "optionalEnvVars": ["CUSTOM_SYNC_TOKEN"],
                }
            ],
            "panelSlots": [
                {
                    "slot": "overview_card",
                    "cardId": "cloud-sync",
                    "title": "云端状态同步",
                    "allowedActions": ["sync_now"],
                }
            ],
        },
        "configSchema": {
            "type": "object",
            "required": ["targetFile"],
            "properties": {
                "targetFile": {"type": "string", "minLength": 1},
                "conflictBudgetFile": {"type": "string"},
                "key": {"type": "string"},
            },
        },
    }
    (pkg_dir / "dev-lead-plugin.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (pkg_dir / "bin" / "run.py").write_text(script_body, encoding="utf-8")
    return pkg_dir


def _run_cli(home: Path, *args: str, env_extra: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    env = dict(os.environ)
    env["DEV_LEAD_DISABLE_ASYNC_PUMP"] = "1"
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(CLI_PATH), "--home", str(home), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    raw = proc.stdout.strip() if proc.returncode == 0 else proc.stderr.strip()
    return proc.returncode, json.loads(raw)


def _load_standards_module():
    spec = importlib.util.spec_from_file_location("check_standards_sync_test", REPO_ROOT / "scripts" / "check-standards.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestCloudSyncKernel(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home_a = self.root / "machine-a"
        self.home_b = self.root / "machine-b"
        self.empty_builtin = self.root / "empty-builtin"
        self.empty_builtin.mkdir(parents=True, exist_ok=True)
        os.environ["DEV_LEAD_DISABLE_ASYNC_PUMP"] = "1"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_protocol_extensions_and_standards_validation(self) -> None:
        self.assertIn("sync.v1", SUPPORTED_CAPABILITIES)
        self.assertIn("syncBackends", KNOWN_CONTRIBUTES_KEYS)
        self.assertIn("sync", CORE_RESERVED_COMMANDS)
        self.assertEqual(MAX_SYNC_STDOUT_BYTES, 4 * 1024 * 1024)
        self.assertEqual(MAX_SUBPROCESS_TIMEOUT_MS, 60000)

        with self.assertRaises(ValueError):
            run_cli_extension_command(self.home_a, "sync", [])

        # Timeout bounds: subprocess_stdio up to 60000ms ok, >60000ms rejected; inproc >5000ms rejected
        base = {
            "manifestVersion": 1, "id": "local.timeout-check", "name": "t", "version": "1.0.0",
            "compatibility": {"pluginApiVersion": ">=1.0 <2.0", "requiredCapabilities": ["sync.v1"]},
            "runtime": {"mode": "subprocess_stdio", "entry": "bin/run.py", "timeoutMs": 60000},
        }
        parsed = parse_manifest(base)
        self.assertEqual(parsed.runtime_timeout_ms, 60000)

        too_slow_sub = {**base, "runtime": {"mode": "subprocess_stdio", "entry": "bin/run.py", "timeoutMs": 60001}}
        with self.assertRaises(ManifestError):
            parse_manifest(too_slow_sub)

        too_slow_inproc = {**base, "runtime": {"mode": "inproc_python", "entry": "a.py:f", "timeoutMs": MAX_INPROC_TIMEOUT_MS + 1}}
        with self.assertRaises(ManifestError):
            parse_manifest(too_slow_inproc)

        # standards_plugins syncBackends check
        std_mod = _load_standards_module()
        fake_repo = self.root / "fake-repo"
        good_dir = fake_repo / "plugins" / "builtin" / "sync-ok"
        _write_custom_sync_plugin(good_dir, plugin_id="builtin.sync-ok", backend_id="ok-cloud", label="正常后端")
        self.assertTrue(std_mod.check_plugin_manifests(fake_repo).ok)

        bad_manifest = json.loads((good_dir / "dev-lead-plugin.json").read_text(encoding="utf-8"))
        bad_manifest["contributes"]["syncBackends"] = [{"id": "BAD ID!", "label": ""}]
        (good_dir / "dev-lead-plugin.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
        bad_res = std_mod.check_plugin_manifests(fake_repo)
        self.assertFalse(bad_res.ok)
        self.assertTrue(any("syncBackends" in e for e in bad_res.errors))

    def test_export_strips_local_fields_and_preserves_schema_version(self) -> None:
        conn = core.open_db(self.home_a)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), core.SCHEMA_VERSION)
            core.upsert_instance(
                conn, self.home_a, "alpha", scope="核心后端", repos=["org/api"], keywords=["auth"],
                header="🐱", workspace="/Users/alice/secret-local-work", monitors=["local-monitor-pid-99"],
                key_decisions=["保持零外部依赖"],
            )
            core.claim_owner(conn, self.home_a, "alpha", "conv-local-session-777", cwd="/Users/alice/cwd-secret")
            core.create_task(
                conn, self.home_a, "alpha", "相对路径任务", task_id="t-rel",
                ext_ref="https://github.com/org/api/issues/11", agent_id="local-agent-xyz",
                summary_path="reports/t-rel.summary.md",
            )
            core.create_task(
                conn, self.home_a, "alpha", "绝对路径任务", task_id="t-abs",
                agent_id="local-agent-999", summary_path="/Users/alice/private/report.md",
            )
            dec = core.create_decision(conn, self.home_a, "alpha", "数据库选型确认", decision_id="D-1", body="评估本地单机嵌入式数据库方案与长期维护成本", allow_freeform=True)
            core.set_pending_ack(conn, self.home_a, dec["id"], owner="conv-local-session-777", delivery="direct")
            core.enqueue_inbox(
                conn, self.home_a, "alpha", "处理告警",
                meta={"priority": "high", "cwd": "/Users/alice/secret", "sessionId": "sess-secret-1"},
            )
            core.append_event(conn, self.home_a, "alpha", "local_only_event", {"secretPath": "/etc/local"})
            (self.home_a / "preferences.md").write_text("偏好：简洁回复\n", encoding="utf-8")

            env = export_snapshot(conn, self.home_a)
            raw_json = json.dumps(env, ensure_ascii=False)
            self.assertEqual(env["envelopeVersion"], ENVELOPE_VERSION)
            self.assertEqual(env["minReaderEnvelopeVersion"], 1)
            self.assertEqual(env["schemaVersion"], core.SCHEMA_VERSION)
            self.assertEqual(env["encryption"], {"alg": "none"})
            self.assertEqual(env["contentSha256"], compute_payload_sha256(env["payload"]))
            self.assertTrue(env["sourceHostId"].startswith("host-"))

            for forbidden in (
                "/Users/alice/secret-local-work",
                "/Users/alice/cwd-secret",
                "/Users/alice/private/report.md",
                "local-monitor-pid-99",
                "conv-local-session-777",
                "local-agent-xyz",
                "local-agent-999",
                "pending_ack",
                "sess-secret-1",
                "local_only_event",
            ):
                self.assertNotIn(forbidden, raw_json)

            tasks_by_id = {t["id"]: t for t in env["payload"]["tasks"]}
            self.assertEqual(tasks_by_id["t-rel"]["summary_path"], "reports/t-rel.summary.md")
            self.assertEqual(tasks_by_id["t-abs"]["summary_path"], "")
            self.assertNotIn("agent_id", tasks_by_id["t-rel"])
            self.assertEqual(env["payload"]["inbox"][0]["meta"], {"priority": "high"})
        finally:
            conn.close()

    def test_two_machine_merge_preserves_local_fields_and_monotonic_states(self) -> None:
        conn_a = core.open_db(self.home_a)
        conn_b = core.open_db(self.home_b)
        try:
            # Shared instance with distinct machine-local fields
            core.upsert_instance(
                conn_a, self.home_a, "alpha", scope="旧范围", workspace="/mac-a/alpha",
                monitors=["mon-a"], updated_at_ms=1000,
            )
            core.claim_owner(conn_a, self.home_a, "alpha", "sess-mac-a", cwd="/mac-a/cwd")
            core.upsert_instance(
                conn_b, self.home_b, "alpha", scope="B更新后的新范围", repos=["org/new-repo"],
                workspace="/linux-b/alpha", monitors=["mon-b"], updated_at_ms=2000,
            )
            core.claim_owner(conn_b, self.home_b, "alpha", "sess-linux-b", cwd="/linux-b/cwd")
            core.upsert_instance(conn_b, self.home_b, "beta", scope="新实例", updated_at_ms=2000)

            # Tasks: A has t-a & t-shared(active @1500), B has t-b & t-shared(done @1500 -> done beats active at tie!)
            core.create_task(conn_a, self.home_a, "alpha", "A任务", task_id="t-a", agent_id="ag-a", created_at_ms=1100)
            core.create_task(conn_a, self.home_a, "alpha", "共享任务", task_id="t-shared", agent_id="ag-local-keep", created_at_ms=1500)
            core.create_task(conn_b, self.home_b, "beta", "B任务", task_id="t-b", created_at_ms=1200)
            core.create_task(conn_b, self.home_b, "alpha", "共享任务", task_id="t-shared", status="done", created_at_ms=1500)

            # Decision: A resolved D-1 earlier, B still pending & snoozed later -> resolved must NEVER roll back!
            d_a = core.create_decision(conn_a, self.home_a, "alpha", "上线窗口确认", decision_id="D-1", id="dec-shared-d1", body="确认本轮迭代在今晚还是明早发布上线", allow_freeform=True)
            core.resolve_decision(conn_a, self.home_a, d_a["id"], selected_option="今晚发版")
            conn_a.execute("UPDATE decisions SET updated_at_ms = 2000, resolved_at_ms = 2000 WHERE id = ?", (d_a["id"],))
            d_b = core.create_decision(conn_b, self.home_b, "alpha", "上线窗口确认", decision_id="D-1", id="dec-shared-d1", body="确认本轮迭代在今晚还是明早发布上线", allow_freeform=True)
            conn_b.execute("UPDATE decisions SET updated_at_ms = 5000, snoozed_until_ms = 9000 WHERE id = ?", (d_b["id"],))

            # Inbox: same id consumed on B, unread on A -> monotonic consumed_at_ms
            core.enqueue_inbox(conn_a, self.home_a, "alpha", "同步提醒", entry_id="inb-shared", created_at_ms=1000)
            core.enqueue_inbox(conn_b, self.home_b, "alpha", "同步提醒", entry_id="inb-shared", created_at_ms=1000)
            core.drain_inbox(conn_b, self.home_b, "alpha", now_ms_val=3000)

            snap_b = export_snapshot(conn_b, self.home_b)
            # Dry-run must NOT touch DB or create backup
            dry = apply_remote_snapshot(conn_a, self.home_a, snap_b, dry_run=True)
            self.assertTrue(dry["dryRun"])
            self.assertFalse(dry["applied"])
            self.assertIsNone(core.get_instance(conn_a, "beta"))
            self.assertFalse((self.home_a / PRE_SYNC_BACKUP_FILENAME).exists())

            # Real apply
            res = apply_remote_snapshot(conn_a, self.home_a, snap_b, dry_run=False)
            self.assertTrue(res["applied"])
            bak_path = self.home_a / PRE_SYNC_BACKUP_FILENAME
            self.assertTrue(bak_path.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(bak_path.stat().st_mode), 0o600)

            alpha_a = core.get_instance(conn_a, "alpha")
            assert alpha_a is not None
            self.assertEqual(alpha_a["scope"], "B更新后的新范围")
            self.assertEqual(alpha_a["repos"], ["org/new-repo"])
            # Local fields untouched!
            self.assertEqual(alpha_a["workspace"], "/mac-a/alpha")
            self.assertEqual(alpha_a["monitors"], ["mon-a"])
            self.assertEqual(alpha_a["owner_session"], "sess-mac-a")
            self.assertEqual(alpha_a["owner_cwd"], "/mac-a/cwd")

            # beta created and state.md projected
            self.assertIsNotNone(core.get_instance(conn_a, "beta"))
            self.assertTrue((self.home_a / "beta" / "state.md").is_file())
            self.assertIn("B任务", (self.home_a / "beta" / "state.md").read_text(encoding="utf-8"))

            # Equal timestamp tie: done beat active AND local agent_id preserved
            shared_task = core.get_task(conn_a, "t-shared")
            assert shared_task is not None
            self.assertEqual(shared_task["status"], "done")
            self.assertEqual(shared_task["agent_id"], "ag-local-keep")

            # Resolved decision NOT rolled back by newer pending snooze
            dec_after = core.get_decision(conn_a, "alpha::D-1")
            assert dec_after is not None
            self.assertEqual(dec_after["status"], "resolved")
            self.assertEqual(dec_after["resolved_option"], "今晚发版")

            # Inbox consumed monotonically
            self.assertEqual(core.list_inbox(conn_a, "alpha", unread_only=True), [])

            # Audit event logged
            events = core.list_events(conn_a, "_global", limit=5)
            self.assertTrue(any(e["type"] == "sync_pulled" for e in events))
        finally:
            conn_a.close()
            conn_b.close()

    def test_concurrent_ext_ref_conflict_converges_without_integrity_error(self) -> None:
        conn_a = core.open_db(self.home_a)
        conn_b = core.open_db(self.home_b)
        try:
            core.upsert_instance(conn_a, self.home_a, "alpha", updated_at_ms=1000)
            core.upsert_instance(conn_b, self.home_b, "alpha", updated_at_ms=1000)
            core.create_task(
                conn_a, self.home_a, "alpha", "本地先建的单", task_id="t-local-1",
                ext_ref="github:org/repo#42", created_at_ms=1000,
            )
            conn_a.execute("UPDATE tasks SET updated_at_ms = 1000 WHERE id = 't-local-1'")
            core.create_task(
                conn_b, self.home_b, "alpha", "远端并发建的单", task_id="t-remote-2",
                ext_ref="https://github.com/org/repo/issues/42", created_at_ms=1100,
            )
            conn_b.execute("UPDATE tasks SET updated_at_ms = 2000 WHERE id = 't-remote-2'")

            snap_b = export_snapshot(conn_b, self.home_b)
            res = apply_remote_snapshot(conn_a, self.home_a, snap_b)
            self.assertTrue(res["applied"])
            self.assertEqual(len(res["conflicts"]), 1)
            conf = res["conflicts"][0]
            self.assertEqual(conf["kind"], "task_ext_ref_conflict")
            self.assertEqual(conf["winnerTaskId"], "t-remote-2")
            self.assertEqual(conf["cancelledTaskId"], "t-local-1")

            winner = core.get_task(conn_a, "t-remote-2")
            loser = core.get_task(conn_a, "t-local-1")
            assert winner is not None and loser is not None
            self.assertEqual(winner["status"], "active")
            self.assertEqual(loser["status"], "cancelled")
            self.assertEqual(core.get_active_task_by_ext_ref(conn_a, "github:org/repo#42")["id"], "t-remote-2")
        finally:
            conn_a.close()
            conn_b.close()

    def test_tombstones_prevent_resurrection_and_prune_after_90_days(self) -> None:
        conn_a = core.open_db(self.home_a)
        conn_b = core.open_db(self.home_b)
        try:
            for c, h in ((conn_a, self.home_a), (conn_b, self.home_b)):
                core.upsert_instance(c, h, "alpha", updated_at_ms=1000)
                core.upsert_instance(c, h, "to-drop", updated_at_ms=1000)
                core.create_task(c, h, "alpha", "要删的任务", task_id="t-drop", created_at_ms=1000)
                core.create_decision(c, h, "alpha", "要删的拍板", decision_id="D-drop", id="dec-drop-1", body="用于测试跨机器删除后墓碑同步不复活的样例决策", allow_freeform=True)
                c.execute("UPDATE tasks SET updated_at_ms = 1000 WHERE id = 't-drop'")
                c.execute("UPDATE decisions SET updated_at_ms = 1000 WHERE id = 'dec-drop-1'")

            # Delete on A
            self.assertTrue(core.delete_task(conn_a, self.home_a, "t-drop"))
            self.assertTrue(core.delete_decision(conn_a, self.home_a, "alpha::D-drop"))
            self.assertTrue(core.delete_instance(conn_a, self.home_a, "to-drop"))

            tombs = list_sync_tombstones(conn_a)
            self.assertEqual({(t["kind"], t["key"]) for t in tombs}, {
                ("instance", "to-drop"), ("task", "t-drop"), ("decision", "dec-drop-1"),
            })

            # Stale snapshot from B must NOT resurrect deleted records on A
            snap_b = export_snapshot(conn_b, self.home_b)
            apply_remote_snapshot(conn_a, self.home_a, snap_b)
            self.assertIsNone(core.get_instance(conn_a, "to-drop"))
            self.assertIsNone(core.get_task(conn_a, "t-drop"))
            self.assertIsNone(core.get_decision(conn_a, "alpha::D-drop"))

            # Pushing A's snapshot to B deletes them on B as well
            snap_a = export_snapshot(conn_a, self.home_a)
            apply_remote_snapshot(conn_b, self.home_b, snap_a)
            self.assertIsNone(core.get_instance(conn_b, "to-drop"))
            self.assertIsNone(core.get_task(conn_b, "t-drop"))
            self.assertIsNone(core.get_decision(conn_b, "alpha::D-drop"))

            # 90-day pruning drops expired tombstones
            now_ref = 200 * 24 * 60 * 60 * 1000
            old_ts = now_ref - (91 * 24 * 60 * 60 * 1000)
            fresh_ts = now_ref - (5 * 24 * 60 * 60 * 1000)
            pruned = prune_sync_tombstones(
                [
                    {"kind": "task", "key": "old-t", "deletedAtMs": old_ts},
                    {"kind": "task", "key": "new-t", "deletedAtMs": fresh_ts},
                ],
                now_ms_val=now_ref,
            )
            self.assertEqual([t["key"] for t in pruned], ["new-t"])
        finally:
            conn_a.close()
            conn_b.close()

    def test_preferences_3way_fast_forward_and_conflict_backup(self) -> None:
        conn_a = core.open_db(self.home_a)
        conn_b = core.open_db(self.home_b)
        try:
            pref_a = self.home_a / "preferences.md"
            pref_b = self.home_b / "preferences.md"
            pref_a.write_text("v1 baseline\n", encoding="utf-8")
            pref_b.write_text("v1 baseline\n", encoding="utf-8")
            snap_base = export_snapshot(conn_a, self.home_a)
            base_sha = snap_base["payload"]["preferences"]["sha256"]
            set_sync_last_state(conn_a, {"preferencesSha256": base_sha})

            # Fast-forward: only B edits -> adopted cleanly with zero conflict
            pref_b.write_text("v2 from B\n", encoding="utf-8")
            snap_b2 = export_snapshot(conn_b, self.home_b)
            res_ff = apply_remote_snapshot(conn_a, self.home_a, snap_b2)
            self.assertEqual(res_ff["conflicts"], [])
            self.assertEqual(pref_a.read_text(encoding="utf-8"), "v2 from B\n")
            set_sync_last_state(conn_a, {"preferencesSha256": res_ff["mergedPreferencesSha256"]})

            # Divergent edits on both A and B -> conflict keeps newer (B) & backs up A verbatim
            pref_a.write_text("v3 local edit on A\n", encoding="utf-8")
            os.utime(pref_a, (1_700_000_000, 1_700_000_000))
            pref_b.write_text("v3 remote edit on B\n", encoding="utf-8")
            os.utime(pref_b, (1_700_005_000, 1_700_005_000))
            snap_b3 = export_snapshot(conn_b, self.home_b)
            res_conf = apply_remote_snapshot(conn_a, self.home_a, snap_b3, now_ms_val=1_700_006_000_000)

            self.assertEqual(len(res_conf["conflicts"]), 1)
            c = res_conf["conflicts"][0]
            self.assertEqual(c["kind"], "preferences_conflict")
            self.assertEqual(c["winner"], "remote")
            self.assertEqual(pref_a.read_text(encoding="utf-8"), "v3 remote edit on B\n")
            backup = Path(c["backupPath"])
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.read_text(encoding="utf-8"), "v3 local edit on A\n")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        finally:
            conn_a.close()
            conn_b.close()

    def test_forward_compat_guard_sha256_integrity_and_unknown_fields(self) -> None:
        conn = core.open_db(self.home_a)
        try:
            core.upsert_instance(conn, self.home_a, "alpha", scope="稳定状态")
            env = export_snapshot(conn, self.home_a)

            # High minReaderEnvelopeVersion -> Fail-Closed
            future_breaking = {**env, "envelopeVersion": 2, "minReaderEnvelopeVersion": 2}
            with self.assertRaises(SyncVersionError) as ver_ctx:
                apply_remote_snapshot(conn, self.home_a, future_breaking)
            self.assertIn("update.sh", str(ver_ctx.exception))

            # Tampered payload -> SHA-256 mismatch rejected
            tampered = json.loads(json.dumps(env))
            tampered["payload"]["instances"][0]["scope"] = "被篡改"
            with self.assertRaises(SyncIntegrityError):
                apply_remote_snapshot(conn, self.home_a, tampered)

            # Unknown future fields with minReaderEnvelopeVersion == 1 -> tolerated
            future_compat_payload = {
                **env["payload"],
                "futureSection": {"enabled": True},
                "instances": [{**env["payload"]["instances"][0], "futureField": "ignored-safely"}],
            }
            future_compat = {
                **env,
                "envelopeVersion": 2,
                "minReaderEnvelopeVersion": 1,
                "futureTopField": 123,
                "payload": future_compat_payload,
                "contentSha256": compute_payload_sha256(future_compat_payload),
            }
            res = apply_remote_snapshot(conn, self.home_a, future_compat)
            self.assertTrue(res["applied"])
        finally:
            conn.close()

    def test_configure_blocks_plaintext_secrets_and_allows_non_secret_key(self) -> None:
        pkg = _write_custom_sync_plugin(self.root / "pkg-secret-test")
        install_plugin(self.home_a, pkg, approve_permissions=True, builtin_dir=self.empty_builtin)
        mirror_file = str(self.root / "cloud.json")

        for bad_cfg in (
            {"targetFile": mirror_file, "token": "ghp_plaintext"},
            {"targetFile": mirror_file, "secret_key": "aws-secret"},
            {"targetFile": mirror_file, "access_key": "AKIA123"},
            {"targetFile": mirror_file, "password": "hunter2"},
            {"targetFile": mirror_file, "nested": {"api_key": "leak"}},
        ):
            with self.assertRaises(ValueError) as ctx:
                configure_sync_backend(self.home_a, backend="file-mirror", config=bad_cfg)
            self.assertIn("CUSTOM_SYNC_TOKEN", str(ctx.exception))

        # Non-sensitive S3-style object `key` is allowed!
        ok_res = configure_sync_backend(
            self.home_a, backend="file-mirror", config={"targetFile": mirror_file, "key": "dev-lead/state.v1.json"},
        )
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["config"]["key"], "dev-lead/state.v1.json")
        # Direct unit helper also works
        assert_no_secret_config_keys({"bucket": "b", "key": "state.json"})

    def test_sync_stdout_cap_allows_large_snapshots_up_to_4mib(self) -> None:
        big_script = (
            "import json, sys\n"
            "req = json.loads(sys.stdin.read())\n"
            "size = int((req.get('payload') or {}).get('size', 100))\n"
            "print(json.dumps({'ok': True, 'result': {'blob': 'a' * size}}))\n"
        )
        pkg = _write_custom_sync_plugin(self.root / "pkg-big-snap", plugin_id="local.big-sync", backend_id="big", script_body=big_script)
        install_plugin(self.home_a, pkg, approve_permissions=True, builtin_dir=self.empty_builtin)
        conn = core.open_db(self.home_a)
        try:
            rec = get_plugin_record(conn, "local.big-sync")
            assert rec is not None
            # 1.5 MiB passes for sync.fetch (4 MiB cap)
            out = run_subprocess_stdio(conn, self.home_a, rec, operation="sync.fetch", payload={"size": 1500 * 1024}, apply_effects=False)
            self.assertEqual(len(out["result"]["blob"]), 1500 * 1024)
            # > 4 MiB still blocked against OOM
            with self.assertRaises(ValueError) as cap_ctx:
                run_subprocess_stdio(conn, self.home_a, rec, operation="sync.fetch", payload={"size": 4300 * 1024}, apply_effects=False)
            self.assertIn("4 MiB", str(cap_ctx.exception))
        finally:
            conn.close()

    def test_cas_conflict_auto_pull_merge_retry_and_exhaustion(self) -> None:
        pkg = _write_custom_sync_plugin(self.root / "pkg-cas")
        install_plugin(self.home_a, pkg, approve_permissions=True, builtin_dir=self.empty_builtin)
        install_plugin(self.home_b, pkg, approve_permissions=True, builtin_dir=self.empty_builtin)
        mirror = self.root / "shared-cloud.json"
        budget = self.root / "conflict-budget.txt"

        configure_sync_backend(self.home_a, backend="file-mirror", config={"targetFile": str(mirror), "conflictBudgetFile": str(budget)})
        configure_sync_backend(self.home_b, backend="file-mirror", config={"targetFile": str(mirror)})

        # Initialize shared baseline via A
        conn_a = core.open_db(self.home_a)
        core.upsert_instance(conn_a, self.home_a, "alpha", scope="init")
        core.create_task(conn_a, self.home_a, "alpha", "初始任务", task_id="t-0")
        conn_a.close()
        first_push = push_sync(self.home_a)
        self.assertEqual(first_push["remoteRev"], "rev-1")

        # B pulls rev-1, adds t-b, pushes rev-2
        pull_sync(self.home_b)
        conn_b = core.open_db(self.home_b)
        core.create_task(conn_b, self.home_b, "alpha", "B机并发任务", task_id="t-b-race")
        conn_b.close()
        b_push = push_sync(self.home_b)
        self.assertEqual(b_push["remoteRev"], "rev-2")

        # A (still holding expectedRev=rev-1) adds t-a and also faces 1 extra simulated conflict -> auto pull-merge-retry!
        conn_a = core.open_db(self.home_a)
        core.create_task(conn_a, self.home_a, "alpha", "A机并发任务", task_id="t-a-race")
        conn_a.close()
        budget.write_text("1", encoding="utf-8")

        a_push = push_sync(self.home_a)
        self.assertTrue(a_push["ok"])
        self.assertTrue(a_push["mergedBeforeRetry"])
        self.assertGreaterEqual(a_push["retries"], 2)
        self.assertEqual(a_push["remoteRev"], "rev-3")

        # Both tasks survive locally AND in remote cloud!
        conn_a = core.open_db(self.home_a)
        self.assertIsNotNone(core.get_task(conn_a, "t-a-race"))
        self.assertIsNotNone(core.get_task(conn_a, "t-b-race"))
        conn_a.close()
        remote_ids = {t["id"] for t in json.loads(mirror.read_text(encoding="utf-8"))["envelope"]["payload"]["tasks"]}
        self.assertEqual(remote_ids, {"t-0", "t-a-race", "t-b-race"})

        # Exhausting max_retries=3 fails safely without overwriting remote
        budget.write_text("10", encoding="utf-8")
        with self.assertRaises(RuntimeError) as err_ctx:
            push_sync(self.home_a, max_retries=3)
        self.assertIn("3 次版本冲突", str(err_ctx.exception))

    def test_fourth_custom_plugin_cli_panel_sync_now_and_card_cleanup(self) -> None:
        pkg1 = _write_custom_sync_plugin(self.root / "pkg-4th", plugin_id="local.file-mirror", backend_id="file-mirror", label="自定义同步镜像")
        pkg2 = _write_custom_sync_plugin(self.root / "pkg-5th", plugin_id="local.alt-mirror", backend_id="alt-mirror", label="备用同步镜像")
        install_plugin(self.home_a, pkg1, approve_permissions=True, builtin_dir=self.empty_builtin)
        install_plugin(self.home_a, pkg2, approve_permissions=True, builtin_dir=self.empty_builtin)
        install_plugin(self.home_b, pkg1, approve_permissions=True, builtin_dir=self.empty_builtin)
        mirror = str(self.root / "fourth-cloud.json")

        # Unconfigured status: zero network
        rc, st = _run_cli(self.home_a, "sync", "status")
        self.assertEqual(rc, 0)
        self.assertFalse(st["configured"])

        # Backends list discovers custom user-layer plugin with zero kernel changes
        rc, bl = _run_cli(self.home_a, "sync", "backends")
        self.assertEqual(rc, 0)
        self.assertIn("file-mirror", [b["backendId"] for b in bl["backends"]])

        # Configure via CLI --set
        rc, cfg_out = _run_cli(self.home_a, "sync", "configure", "--backend", "file-mirror", "--set", f"targetFile={mirror}")
        self.assertEqual(rc, 0)
        self.assertEqual(cfg_out["activeBackend"], "local.file-mirror")

        # Probe verifies env sanitization (declared CUSTOM_SYNC_TOKEN passes, undeclared OPENAI_API_KEY blocked)
        rc, pr = _run_cli(
            self.home_a, "sync", "probe",
            env_extra={"CUSTOM_SYNC_TOKEN": "ok-tok", "OPENAI_API_KEY": "sk-must-not-leak"},
        )
        self.assertEqual(rc, 0)
        self.assertTrue(pr["probe"]["reachable"])
        self.assertTrue(pr["probe"]["sawCustomToken"])
        self.assertFalse(pr["probe"]["sawLeakedSecret"])

        # Push from A via CLI
        conn_a = core.open_db(self.home_a)
        core.upsert_instance(conn_a, self.home_a, "alpha", scope="从A推上云")
        core.create_task(conn_a, self.home_a, "alpha", "任务A", task_id="t-from-a")
        conn_a.close()
        rc, pushed = _run_cli(self.home_a, "sync", "push", "--message", "initial push")
        self.assertEqual(rc, 0)
        self.assertTrue(pushed["pushed"])

        # Configure B & trigger bidirectional sync via Panel `action == "sync_now"`!
        configure_sync_backend(self.home_b, backend="file-mirror", config={"targetFile": mirror})
        conn_b = core.open_db(self.home_b)
        core.upsert_instance(conn_b, self.home_b, "gamma", scope="B机独立实例")
        core.create_task(conn_b, self.home_b, "gamma", "任务B", task_id="t-from-b")
        conn_b.close()

        # Un-allowlisted panel action still rejected
        with self.assertRaises(PermissionError):
            run_plugin_action(self.home_b, "local.file-mirror", "hack_db")

        # Allowlisted `sync_now` pulls A's alpha + pushes B's gamma!
        act_res = run_plugin_action(self.home_b, "local.file-mirror", "sync_now")
        self.assertTrue(act_res["ok"])
        self.assertTrue(act_res["result"]["pulled"])
        self.assertTrue(act_res["result"]["pushed"])

        # Sync status reflects completed bidirectional sync on B
        st_b = get_sync_status(self.home_b)
        self.assertTrue(st_b["configured"])
        self.assertEqual(st_b["activeBackend"], "local.file-mirror")
        self.assertEqual(st_b["lastState"]["lastDirection"], "now")

        # A runs CLI `sync now` -> receives gamma without redundant push on second run
        rc, now1 = _run_cli(self.home_a, "sync", "now")
        self.assertEqual(rc, 0)
        self.assertTrue(now1["pulled"])
        self.assertFalse(now1["pushed"])  # Already matches remote after pull!
        conn_a = core.open_db(self.home_a)
        self.assertIsNotNone(core.get_instance(conn_a, "gamma"))
        self.assertIsNotNone(core.get_task(conn_a, "t-from-b"))
        conn_a.close()

        # Switching backend updates activeBackend and resets stale remoteRev cleanly
        configure_sync_backend(self.home_a, backend="alt-mirror", config={"targetFile": str(self.root / "alt.json")})
        st_after_switch = get_sync_status(self.home_a)
        self.assertEqual(st_after_switch["activeBackend"], "local.alt-mirror")
        self.assertEqual(st_after_switch["lastState"].get("remoteRev", ""), "")

        # Disabling sync clears activeBackend cleanly
        rc, dis = _run_cli(self.home_a, "sync", "configure", "--disable")
        self.assertEqual(rc, 0)
        self.assertTrue(dis["disabled"])
        self.assertFalse(get_sync_status(self.home_a)["configured"])

    def test_offline_cli_export_and_import_roundtrip(self) -> None:
        conn_a = core.open_db(self.home_a)
        core.upsert_instance(conn_a, self.home_a, "offline-lead", scope="离线回放测试", workspace="/local/only")
        core.create_task(conn_a, self.home_a, "offline-lead", "离线任务", task_id="t-off-1")
        core.create_decision(conn_a, self.home_a, "offline-lead", "离线拍板同步确认", decision_id="D-off-1", body="用于验证离线导出与导入完整回放的样例决策", allow_freeform=True)
        conn_a.close()
        (self.home_a / "preferences.md").write_text("离线偏好\n", encoding="utf-8")

        out_file = self.root / "offline-snap.json"
        rc, exp = _run_cli(self.home_a, "sync", "export", "--out", str(out_file))
        self.assertEqual(rc, 0)
        self.assertTrue(out_file.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(out_file.stat().st_mode), 0o600)
        self.assertEqual(exp["counts"]["instances"], 1)

        # Dry-run import on B leaves B untouched
        rc, dry = _run_cli(self.home_b, "sync", "import", "--in", str(out_file), "--dry-run")
        self.assertEqual(rc, 0)
        self.assertTrue(dry["dryRun"])
        self.assertFalse(dry["applied"])
        conn_b = core.open_db(self.home_b)
        self.assertIsNone(core.get_instance(conn_b, "offline-lead"))
        conn_b.close()

        # Real import applies cleanly and updates preferences + state.md + last_state
        rc, imp = _run_cli(self.home_b, "sync", "import", "--in", str(out_file))
        self.assertEqual(rc, 0)
        self.assertTrue(imp["applied"])
        conn_b = core.open_db(self.home_b)
        try:
            inst = core.get_instance(conn_b, "offline-lead")
            assert inst is not None
            self.assertEqual(inst["workspace"], "")
            self.assertIsNotNone(core.get_task(conn_b, "t-off-1"))
            self.assertIsNotNone(core.get_decision(conn_b, "offline-lead::D-off-1"))
            self.assertEqual(get_sync_last_state(conn_b)["lastDirection"], "import")
        finally:
            conn_b.close()
        self.assertEqual((self.home_b / "preferences.md").read_text(encoding="utf-8"), "离线偏好\n")
        self.assertTrue((self.home_b / "offline-lead" / "state.md").is_file())

    def test_k_p1_1_secret_keys_url_userinfo_tokens_and_nested_inbox_meta(self) -> None:
        # Reject auth/basicAuth/pass/passphrase/authKey/signingKey/sshKey while allowing authMode and S3 key
        for bad_cfg in (
            {"auth": "something"},
            {"basicAuth": "u:p"},
            {"nested": {"pass": "my-pass"}},
            {"passphrase": "xyz"},
            {"authKey": "abc"},
            {"signingKey": "abc"},
            {"sshKey": "abc"},
            {"baseUrl": "https://alice:SuperSecretPass@dav.example.com/dav"},
            {"endpoint": "https://AKIA1234567890ABCDEF:SecretKey456@s3.example.com"},
            {"repo": "ghp_1234567890abcdef123456"},
            {"note": "Bearer eyJhbGciOiJIUzI1NiJ9.secret"},
        ):
            with self.assertRaises(ValueError) as ctx:
                assert_no_secret_config_keys(bad_cfg, env_hints=["DEV_LEAD_SYNC_TEST_TOKEN"])
            err_text = str(ctx.exception)
            self.assertIn("DEV_LEAD_SYNC_TEST_TOKEN", err_text)
            for secret_val in ("SuperSecretPass", "SecretKey456", "ghp_1234567890abcdef123456", "eyJhbGciOiJIUzI1NiJ9"):
                self.assertNotIn(secret_val, err_text)

        # Safe config keys remain allowed
        assert_no_secret_config_keys({
            "authMode": "auto", "key": "dev-lead/state.v1.json", "repo": "org/repo",
            "baseUrl": "https://dav.example.com/dav", "username": "alice", "bypass": False,
        })

        # Recursive case-insensitive inbox meta sanitization & malformed payload rejection
        conn = core.open_db(self.home_a)
        try:
            core.upsert_instance(conn, self.home_a, "alpha")
            core.enqueue_inbox(
                conn, self.home_a, "alpha", "测试嵌套脱敏",
                meta={
                    "priority": "p1",
                    "Owner_Session": "sess-top",
                    "nested": {"owner_cwd": "/secret/cwd", "AGENT_ID": "ag-99", "keep": "yes"},
                    "listMeta": [{"ConversationId": "conv-1", "ok": True}],
                },
            )
            env = export_snapshot(conn, self.home_a)
            raw_json = json.dumps(env, ensure_ascii=False)
            for leaked in ("sess-top", "/secret/cwd", "ag-99", "conv-1"):
                self.assertNotIn(leaked, raw_json)
            self.assertEqual(
                env["payload"]["inbox"][0]["meta"],
                {"priority": "p1", "nested": {"keep": "yes"}, "listMeta": [{"ok": True}]},
            )
            # Malformed payload list field rejected cleanly
            bad_payload = {**env["payload"], "tasks": "not-a-list"}
            bad_env = {**env, "payload": bad_payload, "contentSha256": compute_payload_sha256(bad_payload)}
            with self.assertRaises(SyncEnvelopeError):
                validate_envelope(bad_env)
        finally:
            conn.close()

    def test_k_p1_2_clock_skew_cascade_handoff_and_inbox_tombstones(self) -> None:
        conn_a = core.open_db(self.home_a)
        conn_b = core.open_db(self.home_b)
        try:
            # 1) Clock skew (+10s ahead on B): A deletes task & decision -> must NOT resurrect!
            future_ms = core.utils.now_ms() + 10_000
            for c, h in ((conn_a, self.home_a), (conn_b, self.home_b)):
                core.upsert_instance(c, h, "lead1", updated_at_ms=future_ms)
                core.upsert_instance(c, h, "lead2", updated_at_ms=future_ms)
                core.create_task(c, h, "lead1", "时钟偏移任务", task_id="t-skew", created_at_ms=future_ms)
                c.execute("UPDATE tasks SET updated_at_ms = ? WHERE id = 't-skew'", (future_ms,))
                core.create_decision(c, h, "lead1", "时钟偏移决议", decision_id="D-skew", id="dec-skew-1", body="用于验证时钟偏移场景下删除墓碑单调递增行为", allow_freeform=True)
                c.execute("UPDATE decisions SET updated_at_ms = ? WHERE id = 'dec-skew-1'", (future_ms,))
                core.create_task(c, h, "lead1", "将被移交并级联删除", task_id="t-handoff", created_at_ms=1000)
                c.execute("UPDATE tasks SET updated_at_ms = 1000 WHERE id = 't-handoff'")
                core.enqueue_inbox(c, h, "lead2", "旧实例收件箱消息", entry_id="inb-old-lead2", created_at_ms=1500)

            self.assertTrue(core.delete_task(conn_a, self.home_a, "t-skew"))
            self.assertTrue(core.delete_decision(conn_a, self.home_a, "lead1::D-skew"))

            # 2) Handoff t-handoff from lead1 -> lead2 on A, then delete_instance("lead2")
            conn_a.execute("UPDATE tasks SET lead_name = 'lead2', updated_at_ms = 2000 WHERE id = 't-handoff'")
            self.assertTrue(core.delete_instance(conn_a, self.home_a, "lead2"))

            # 3) Recreate same-named instance lead2 on A at a later timestamp
            recreate_ts = future_ms + 50_000
            core.upsert_instance(conn_a, self.home_a, "lead2", scope="重建的新实例", updated_at_ms=recreate_ts)
            core.enqueue_inbox(conn_a, self.home_a, "lead2", "新实例消息", entry_id="inb-new-lead2", created_at_ms=recreate_ts + 1)

            # Apply B's stale snapshot onto A: t-skew, D-skew, t-handoff, and inb-old-lead2 must ALL stay deleted!
            snap_b = export_snapshot(conn_b, self.home_b)
            apply_remote_snapshot(conn_a, self.home_a, snap_b)
            self.assertIsNone(core.get_task(conn_a, "t-skew"))
            self.assertIsNone(core.get_decision(conn_a, "lead1::D-skew"))
            self.assertIsNone(core.get_task(conn_a, "t-handoff"))
            inbox_ids_a = {item["id"] for item in core.list_inbox(conn_a, "lead2", unread_only=False)}
            self.assertEqual(inbox_ids_a, {"inb-new-lead2"})

            # Apply A's snapshot onto B: B also removes t-skew, D-skew, t-handoff, and inb-old-lead2!
            snap_a = export_snapshot(conn_a, self.home_a)
            apply_remote_snapshot(conn_b, self.home_b, snap_a)
            self.assertIsNone(core.get_task(conn_b, "t-skew"))
            self.assertIsNone(core.get_decision(conn_b, "lead1::D-skew"))
            self.assertIsNone(core.get_task(conn_b, "t-handoff"))
            inbox_ids_b = {item["id"] for item in core.list_inbox(conn_b, "lead2", unread_only=False)}
            self.assertEqual(inbox_ids_b, {"inb-new-lead2"})
        finally:
            conn_a.close()
            conn_b.close()

    def test_k_p1_3_atomic_tx_recomputed_pref_sha_and_same_ms_conflict_backups(self) -> None:
        conn_a = core.open_db(self.home_a)
        conn_b = core.open_db(self.home_b)
        try:
            core.upsert_instance(conn_a, self.home_a, "alpha")
            core.upsert_instance(conn_b, self.home_b, "alpha")

            # Verify apply_remote_snapshot reads local_state INSIDE BEGIN IMMEDIATE (after backup)
            seen_in_tx: list[bool] = []
            orig_compute = sync_engine._compute_merge_plan

            def _spy_compute(conn: sqlite3.Connection, home_path: Path, payload: dict[str, Any], ref_ms: int):
                seen_in_tx.append(conn.in_transaction)
                return orig_compute(conn, home_path, payload, ref_ms)

            # Forged remote preferences.sha256 must be ignored (recomputed from content!)
            pref_a = self.home_a / "preferences.md"
            pref_b = self.home_b / "preferences.md"
            pref_a.write_text("local-v1\n", encoding="utf-8")
            os.utime(pref_a, (1_700_000_000, 1_700_000_000))
            pref_b.write_text("remote-v1\n", encoding="utf-8")
            os.utime(pref_b, (1_700_001_000, 1_700_001_000))

            snap_b = export_snapshot(conn_b, self.home_b)
            # Forge remote preferences.sha256 to match local_sha! Recomputed hash must still detect divergence.
            forged_payload = json.loads(json.dumps(snap_b["payload"]))
            forged_payload["preferences"]["sha256"] = sync_envelope.compute_text_sha256("local-v1\n")
            forged_env = {**snap_b, "payload": forged_payload, "contentSha256": compute_payload_sha256(forged_payload)}

            fixed_ts = 1_700_009_000_123
            with mock.patch("plugins.extensions.sync.engine._compute_merge_plan", side_effect=_spy_compute):
                res1 = apply_remote_snapshot(conn_a, self.home_a, forged_env, now_ms_val=fixed_ts)
            self.assertEqual(seen_in_tx, [True])
            self.assertEqual(len(res1["conflicts"]), 1)
            bak1 = Path(res1["conflicts"][0]["backupPath"])
            self.assertEqual(bak1.name, f"preferences.conflict-{fixed_ts}.md")
            self.assertEqual(bak1.read_text(encoding="utf-8"), "local-v1\n")
            self.assertEqual(pref_a.read_text(encoding="utf-8"), "remote-v1\n")
            # Baseline preferencesSha256 refreshed immediately inside tx!
            self.assertEqual(
                get_sync_last_state(conn_a)["preferencesSha256"],
                sync_envelope.compute_text_sha256("remote-v1\n"),
            )

            # Second conflict in the EXACT same millisecond must NOT overwrite bak1!
            pref_a.write_text("local-v2\n", encoding="utf-8")
            os.utime(pref_a, (1_700_002_000, 1_700_002_000))
            pref_b.write_text("remote-v2\n", encoding="utf-8")
            os.utime(pref_b, (1_700_003_000, 1_700_003_000))
            snap_b2 = export_snapshot(conn_b, self.home_b)
            res2 = apply_remote_snapshot(conn_a, self.home_a, snap_b2, now_ms_val=fixed_ts)
            self.assertEqual(len(res2["conflicts"]), 1)
            bak2 = Path(res2["conflicts"][0]["backupPath"])
            self.assertEqual(bak2.name, f"preferences.conflict-{fixed_ts}-1.md")
            self.assertEqual(bak1.read_text(encoding="utf-8"), "local-v1\n")
            self.assertEqual(bak2.read_text(encoding="utf-8"), "local-v2\n")
        finally:
            conn_a.close()
            conn_b.close()

    def test_sync_op_error_redacts_secrets_before_sqlite_persistence(self) -> None:
        secret_tok = "ghp_LeakedCustomPluginToken1234567890"
        secret_bearer = "Bearer eyJhbGciOiJIUzI1NiJ9.SuperSecretPayloadToken"
        secret_pw = "UltraSecretDavPass99"
        leaky_script = (
            "import sys\n"
            f"sys.stderr.write('upload failed to https://alice:{secret_pw}@dav.example.com/dav ' "
            f"'with {secret_tok} and {secret_bearer}\\n')\n"
            "raise SystemExit(1)\n"
        )
        pkg = _write_custom_sync_plugin(
            self.root / "pkg-leaky-sync",
            plugin_id="local.leaky-sync",
            backend_id="leaky",
            script_body=leaky_script,
        )
        install_plugin(self.home_a, pkg, approve_permissions=True, builtin_dir=self.empty_builtin)
        configure_sync_backend(self.home_a, backend="leaky", config={"targetFile": str(self.root / "unused.json")})

        with self.assertRaises(RuntimeError):
            probe_sync(self.home_a)

        conn = core.open_db(self.home_a)
        try:
            rec = get_plugin_record(conn, "local.leaky-sync")
            assert rec is not None
            last_state = get_sync_last_state(conn)
            for persisted in (rec["last_error"], str(last_state.get("lastError") or "")):
                self.assertIn("[REDACTED", persisted)
                self.assertNotIn(secret_tok, persisted)
                self.assertNotIn(secret_pw, persisted)
                self.assertNotIn("SuperSecretPayloadToken", persisted)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
