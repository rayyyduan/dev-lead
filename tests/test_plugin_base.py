#!/usr/bin/env python3
"""Tests for the lightweight plugin host: manifest loading, enable/disable, trust wall, doctor, and gates.

Covers:
  - Schema v1 -> v2 migration, 0600 conn.backup() `.bak-v1`, min_reader_schema_version bidirectional guard
  - Manifest parsing, tolerant unknown fields/contributes/config, capability & API version checks
  - KV quotas (64 KiB / 4 MiB), UI state TTL & read-only query, cursors, fail_closed vs fail_open circuit breaker
  - 3-layer discovery, 13 builtin plugin sync, builtin ID protection, workspace untrusted/trust/tamper
  - Local directory install (and .zip rejection), disable (including gate escape hatch), uninstall --purge-data
  - plugin doctor, end-to-end `core/cli.py plugin ...`, and `scripts/check-standards.py` plugin checks
  - Regression guard verifying the 5 removed heavy modules (`staging`, `compat`, `sync_config`, `sync_runner`, `ui_slots`) stay gone
"""

from __future__ import annotations

import importlib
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
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import (  # noqa: E402
    MIN_READER_SCHEMA_VERSION,
    SCHEMA_VERSION,
    SchemaVersionError,
    create_decision,
    create_task,
    evaluate_pre_tool_use,
    list_decisions,
    list_tasks,
    open_db,
    upsert_instance,
)
from runtime.plugins import (  # noqa: E402
    CIRCUIT_BASE_COOLDOWN_MS,
    CIRCUIT_MAX_COOLDOWN_MS,
    MANIFEST_FILENAME,
    ManifestError,
    PermissionApprovalRequiredError,
    PluginQuotaError,
    compute_plugin_tree_sha256,
    disable_plugin,
    doctor_plugins,
    enable_plugin,
    evaluate_compatibility,
    get_plugin_cursor,
    get_plugin_kv,
    get_plugin_record,
    install_plugin,
    is_plugin_circuit_open,
    list_plugin_cursors,
    list_plugin_kv,
    list_plugins,
    parse_manifest,
    purge_expired_ui_state,
    put_plugin_kv,
    put_plugin_ui_state,
    query_ui_state_by_slot,
    record_plugin_failure,
    record_plugin_success,
    set_plugin_cursor,
    sync_plugins,
    trust_workspace_plugin,
    uninstall_plugin,
    validate_api_version_spec,
    validate_config,
)
from core.schema import CORE_DDL_STATEMENTS  # noqa: E402

CLI_PATH = REPO_ROOT / "runtime" / "cli.py"
CHECKER_PATH = REPO_ROOT / "scripts" / "check-standards.py"
BUILTIN_DIR = REPO_ROOT / "plugins" / "builtin"


def _make_manifest(
    plugin_id: str = "local.sample-tool",
    *,
    version: str = "1.0.0",
    manifest_version: int = 1,
    api_version: str = ">=1.0 <2.0",
    min_kernel: str | None = "0.0.1",
    data_schema_version: int = 1,
    req_caps: list[str] | None = None,
    opt_caps: list[str] | None = None,
    runtime_mode: str = "declarative",
    runtime_entry: str = "",
    failure_policy: str = "fail_open",
    permissions: dict[str, list[str]] | None = None,
    pre_tool_filter: dict[str, Any] | None = None,
    contributes: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    compat: dict[str, Any] = {
        "pluginApiVersion": api_version,
        "requiredCapabilities": req_caps or [],
        "optionalCapabilities": opt_caps or [],
    }
    if min_kernel is not None:
        compat["minKernelVersion"] = min_kernel
    runtime: dict[str, Any] = {"mode": runtime_mode, "failurePolicy": failure_policy}
    if runtime_entry:
        runtime["entry"] = runtime_entry
    doc: dict[str, Any] = {
        "manifestVersion": manifest_version,
        "id": plugin_id,
        "name": f"Plugin {plugin_id}",
        "version": version,
        "dataSchemaVersion": data_schema_version,
        "compatibility": compat,
        "runtime": runtime,
        "permissions": permissions or {},
        "contributes": contributes or {},
    }
    if pre_tool_filter is not None:
        doc["activation"] = {"preToolFilter": pre_tool_filter}
    if extra:
        doc.update(extra)
    return doc


def _write_plugin_dir(
    target_dir: Path,
    manifest: dict[str, Any],
    *,
    files: dict[str, str] | None = None,
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / MANIFEST_FILENAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    for rel, content in (files or {}).items():
        fpath = target_dir / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    return target_dir


def _create_v1_database(home: Path) -> Path:
    """Create a realistic v0.5.0 Schema v1 database with core rows and zero plugin tables."""
    home.mkdir(parents=True, exist_ok=True)
    db_path = home / "dev-lead.db"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    for stmt in CORE_DDL_STATEMENTS:
        conn.execute(stmt)
    conn.execute("DROP TABLE tasks")
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            lead_name TEXT NOT NULL,
            code TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            queued INTEGER NOT NULL DEFAULT 0,
            agent_id TEXT NOT NULL DEFAULT '',
            model_tier TEXT NOT NULL DEFAULT '',
            summary_path TEXT NOT NULL DEFAULT '',
            depends_on_json TEXT NOT NULL DEFAULT '[]',
            sublines_json TEXT NOT NULL DEFAULT '[]',
            ext_ref TEXT,
            raw_text TEXT NOT NULL DEFAULT '',
            started_at_ms INTEGER,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL,
            completed_at_ms INTEGER
        )
        """
    )
    conn.execute("PRAGMA user_version=1")
    conn.execute(
        "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES ('schema_version', '1', 1000), ('rev', '3', 1000)"
    )
    conn.execute(
        "INSERT INTO instances(name, role, scope, created_at_ms, updated_at_ms) VALUES ('core-lead', 'lead', 'kernel', 1000, 1000)"
    )
    conn.execute(
        "INSERT INTO tasks(id, lead_name, title, status, ext_ref, created_at_ms, updated_at_ms) "
        "VALUES ('T1', 'core-lead', 'Keep v1 data safe', 'active', 'github:rayyyduan/dev-lead#1', 1000, 1000)"
    )
    conn.close()
    return db_path


class TestSchemaV2AndBidirectionalGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_v1_to_v2_migration_creates_0600_hot_backup_and_preserves_core_tables(self) -> None:
        _create_v1_database(self.home)
        conn = open_db(self.home)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            schema_meta = conn.execute("SELECT value FROM meta_kv WHERE key = 'schema_version'").fetchone()["value"]
            min_reader = conn.execute("SELECT value FROM meta_kv WHERE key = 'min_reader_schema_version'").fetchone()["value"]
            self.assertEqual(schema_meta, str(SCHEMA_VERSION))
            self.assertEqual(min_reader, str(MIN_READER_SCHEMA_VERSION))

            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            for expected in ("plugins", "plugin_kv", "plugin_ui_state", "plugin_cursors"):
                self.assertIn(expected, tables)

            tasks = list_tasks(conn, "core-lead")
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0]["title"], "Keep v1 data safe")

            backup_path = self.home / "dev-lead.db.bak-v1"
            self.assertTrue(backup_path.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(backup_path.stat().st_mode), 0o600)
            bak_conn = sqlite3.connect(str(backup_path))
            try:
                self.assertEqual(int(bak_conn.execute("PRAGMA user_version").fetchone()[0]), 1)
                bak_tables = {r[0] for r in bak_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertNotIn("plugins", bak_tables)
                self.assertEqual(bak_conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)
            finally:
                bak_conn.close()
        finally:
            conn.close()

    def test_bidirectional_reader_guard_allows_compatible_and_blocks_incompatible(self) -> None:
        conn_v12 = open_db(self.home)
        try:
            upsert_instance(conn_v12, self.home, "alpha", scope="test")
            create_task(conn_v12, self.home, "alpha", "Written by v12 kernel")
            self.assertEqual(len(list_tasks(conn_v12, "alpha")), 1)
        finally:
            conn_v12.close()

        # Zero backward-compat: outdated v1 reader MUST be rejected fail-closed.
        with self.assertRaises(SchemaVersionError) as ctx_old:
            open_db(self.home, kernel_schema_version=1)
        self.assertEqual(ctx_old.exception.db_version, SCHEMA_VERSION)
        self.assertEqual(ctx_old.exception.min_reader_version, MIN_READER_SCHEMA_VERSION)
        self.assertEqual(ctx_old.exception.kernel_version, 1)

        future_ver = SCHEMA_VERSION + 1
        conn_future = open_db(self.home)
        try:
            conn_future.execute(f"PRAGMA user_version={future_ver}")
            conn_future.execute(
                "UPDATE meta_kv SET value = ? WHERE key = 'min_reader_schema_version'",
                (str(future_ver),),
            )
        finally:
            conn_future.close()

        with self.assertRaises(SchemaVersionError) as ctx:
            open_db(self.home)
        self.assertEqual(ctx.exception.db_version, future_ver)
        self.assertEqual(ctx.exception.min_reader_version, future_ver)
        self.assertEqual(ctx.exception.kernel_version, SCHEMA_VERSION)
        self.assertIn("回滚", str(ctx.exception))


class TestManifestAndCompatibility(unittest.TestCase):
    def test_removed_heavy_modules_stay_deleted(self) -> None:
        for removed in ("staging", "compat", "sync_config", "sync_runner", "ui_slots"):
            self.assertFalse((REPO_ROOT / "runtime" / "plugins" / f"{removed}.py").exists())
            with self.assertRaises(ModuleNotFoundError):
                importlib.import_module(f"runtime.plugins.{removed}")

    def test_tolerant_unknown_fields_contributes_and_config_schema(self) -> None:
        raw = _make_manifest(
            "local.future-ready",
            opt_caps=["panel.slot.v1", "future.graph.v9"],
            contributes={"panelSlots": [{"slot": "overview_card"}], "futureWidgets": [{"x": 1}]},
            extra={
                "futureTopField": {"enabled": True},
                "rules": [{"id": "r1", "toolClasses": ["shell"], "commandRegex": r"\bdanger\b"}],
                "configSchema": {
                    "type": "object",
                    "required": ["endpoint"],
                    "properties": {
                        "endpoint": {"type": "string", "minLength": 5},
                        "retries": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
                        "mode": {"type": "string", "enum": ["fast", "safe"], "default": "safe"},
                    },
                },
            },
        )
        manifest = parse_manifest(raw)
        self.assertEqual(manifest.unknown_fields, ("futureTopField",))
        self.assertEqual(manifest.unknown_contributes, ("futureWidgets",))
        self.assertEqual(len(manifest.to_dict().get("rules") or []), 1)

        compat = evaluate_compatibility(manifest)
        self.assertTrue(compat.compatible)
        self.assertEqual(compat.status, "enabled_degraded")
        self.assertEqual(compat.missing_optional, ("future.graph.v9",))
        self.assertIn("panel.slot.v1", compat.granted_capabilities)

        cfg, errs = validate_config({"endpoint": "https://example.com", "futureConfigKey": 42}, manifest.config_schema)
        self.assertEqual(errs, [])
        self.assertEqual(cfg["retries"], 3)
        self.assertEqual(cfg["mode"], "safe")
        self.assertEqual(cfg["futureConfigKey"], 42)

        _, bad_errs = validate_config({"endpoint": "hi", "retries": True, "mode": "bad"}, manifest.config_schema)
        self.assertGreaterEqual(len(bad_errs), 3)

    def test_wildcard_api_version_required_caps_and_manifest_v2(self) -> None:
        for bad_spec in ("*", "1.*", ">=1.0", "1.x", ""):
            self.assertIsNotNone(validate_api_version_spec(bad_spec), f"should reject {bad_spec!r}")
            with self.assertRaises(ManifestError):
                parse_manifest(_make_manifest("local.bad-api", api_version=bad_spec))

        for bad_id in ("NoNamespace", "Upper.case", "../escape.id", "local.bad_underscore"):
            with self.assertRaises(ManifestError):
                parse_manifest(_make_manifest(bad_id))

        m_req = parse_manifest(_make_manifest("local.needs-v9", req_caps=["kv.v1", "quantum.v9"]))
        res_req = evaluate_compatibility(m_req)
        self.assertEqual(res_req.status, "incompatible")
        self.assertEqual(res_req.missing_required, ("quantum.v9",))

        m_v2 = parse_manifest({"manifestVersion": 2, "id": "local.v2-pkg", "name": "Next", "version": "2.0.0"})
        res_v2 = evaluate_compatibility(m_v2)
        self.assertEqual(res_v2.status, "incompatible")
        self.assertIn("./update.sh", res_v2.reasons[0])

    def test_deterministic_tree_sha256_and_symlink_escape_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "p"
            _write_plugin_dir(pdir, _make_manifest("local.hash-test"), files={"a.py": "x=1\n"})
            h1 = compute_plugin_tree_sha256(pdir)
            (pdir / "__pycache__").mkdir()
            (pdir / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"ignored")
            self.assertEqual(h1, compute_plugin_tree_sha256(pdir))

            (pdir / "a.py").write_text("x=2\n", encoding="utf-8")
            self.assertNotEqual(h1, compute_plugin_tree_sha256(pdir))

            outside = Path(tmp) / "secret.txt"
            outside.write_text("secret", encoding="utf-8")
            try:
                (pdir / "leak.txt").symlink_to(outside)
            except OSError:
                if os.name != "nt":
                    raise
            else:
                with self.assertRaises(ManifestError):
                    compute_plugin_tree_sha256(pdir)


class TestStoreQuotasAndCircuitBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.conn = open_db(self.home)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_kv_quotas_ui_state_ttl_and_cursors(self) -> None:
        put_plugin_kv(self.conn, "local.p", "k1", {"ok": True}, scope="task:T1", schema_version=1)
        got = get_plugin_kv(self.conn, "local.p", "k1", scope="task:T1")
        self.assertIsNotNone(got)
        self.assertEqual(got["value"], {"ok": True})

        with self.assertRaises(PluginQuotaError):
            put_plugin_kv(self.conn, "local.p", "big", "a" * (65 * 1024))

        chunk = "x" * (60 * 1024)
        for i in range(68):
            put_plugin_kv(self.conn, "local.quota", f"k{i}", chunk)
        with self.assertRaises(PluginQuotaError):
            put_plugin_kv(self.conn, "local.quota", "overflow", chunk)

        put_plugin_ui_state(
            self.conn, "local.p", "overview_card", "c-live",
            kind="badge", title="Active", fallback_text="Active fallback", ttl_sec=60, now_ms_val=10_000,
        )
        put_plugin_ui_state(
            self.conn, "local.p", "overview_card", "c-expired",
            kind="badge", title="Old", fallback_text="Old fallback", expires_at_ms=5_000, now_ms_val=1_000,
        )
        visible = query_ui_state_by_slot(self.conn, "overview_card", now_ms_val=20_000)
        self.assertEqual([c["card_id"] for c in visible], ["c-live"])
        self.assertEqual(purge_expired_ui_state(self.conn, now_ms_val=20_000), 1)

        set_plugin_cursor(self.conn, "local.p", "events", "42")
        self.assertEqual(get_plugin_cursor(self.conn, "local.p", "events"), "42")
        self.assertEqual(len(list_plugin_cursors(self.conn, "local.p")), 1)

    def test_circuit_breaker_fail_open_trips_with_backoff_while_fail_closed_never_trips(self) -> None:
        src_open = Path(self._tmp.name) / "src_open"
        src_closed = Path(self._tmp.name) / "src_closed"
        _write_plugin_dir(src_open, _make_manifest("local.notifier", failure_policy="fail_open"))
        _write_plugin_dir(src_closed, _make_manifest("local.device-guard", failure_policy="fail_closed"))
        install_plugin(self.home, src_open)
        install_plugin(self.home, src_closed)

        t0 = 1_000_000
        self.assertFalse(record_plugin_failure(self.conn, "local.notifier", "err1", now_ms_val=t0)["tripped"])
        self.assertFalse(record_plugin_failure(self.conn, "local.notifier", "err2", now_ms_val=t0 + 1)["tripped"])
        r3 = record_plugin_failure(self.conn, "local.notifier", "err3", now_ms_val=t0 + 2)
        self.assertTrue(r3["tripped"])
        self.assertEqual(r3["cooldown_ms"], CIRCUIT_BASE_COOLDOWN_MS)
        rec = get_plugin_record(self.conn, "local.notifier")
        self.assertEqual(rec["status"], "tripped")
        self.assertTrue(is_plugin_circuit_open(rec, now_ms_val=t0 + 10_000))
        self.assertFalse(is_plugin_circuit_open(rec, now_ms_val=t0 + CIRCUIT_BASE_COOLDOWN_MS + 10))

        r4 = record_plugin_failure(self.conn, "local.notifier", "err4", now_ms_val=t0 + 20_000)
        r5 = record_plugin_failure(self.conn, "local.notifier", "err5", now_ms_val=t0 + 30_000)
        r6 = record_plugin_failure(self.conn, "local.notifier", "err6", now_ms_val=t0 + 40_000)
        self.assertEqual(r4["cooldown_ms"], 20 * 60 * 1000)
        self.assertEqual(r5["cooldown_ms"], 40 * 60 * 1000)
        self.assertEqual(r6["cooldown_ms"], CIRCUIT_MAX_COOLDOWN_MS)

        record_plugin_success(self.conn, "local.notifier", now_ms_val=t0 + 50_000)
        self.assertEqual(get_plugin_record(self.conn, "local.notifier")["status"], "enabled")

        for i in range(5):
            rc = record_plugin_failure(self.conn, "local.device-guard", f"boom-{i}", now_ms_val=t0 + i)
            self.assertFalse(rc["tripped"])
            self.assertIsNone(rc["tripped_until_ms"])
            self.assertIn("plugin disable local.device-guard", rc["hint"])
        rec_c = get_plugin_record(self.conn, "local.device-guard")
        self.assertEqual(rec_c["status"], "enabled")
        self.assertFalse(is_plugin_circuit_open(rec_c, now_ms_val=t0 + 100))


class TestRegistryDiscoveryAndTrustWall(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.builtin_dir = self.root / "builtin"
        self.workspace = self.root / "workspace"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_all_13_builtin_plugins_sync_doctor_and_gate_disable_escape_hatch(self) -> None:
        res = sync_plugins(self.home, builtin_dir=BUILTIN_DIR)
        self.assertTrue(res["ok"])
        self.assertEqual(res["syncedCount"], 13)
        self.assertEqual(res["errors"], [])
        ids = {p["id"] for p in res["plugins"]}
        for expected in (
            "builtin.git-safety-gate",
            "builtin.protected-device-guard",
            "builtin.wecom-notifier",
            "builtin.webhook-notifier",
            "builtin.sync-github",
            "builtin.sync-s3",
            "builtin.sync-webdav",
        ):
            self.assertIn(expected, ids)

        doc = doctor_plugins(self.home, builtin_dir=BUILTIN_DIR)
        self.assertTrue(doc["healthy"])
        self.assertEqual(doc["counts"]["registered"], 13)

        # Gate blocks dangerous git force push when enabled, and allows when disabled via escape hatch
        cmd = {"CommandLine": "git push --force origin main"}
        blocked = evaluate_pre_tool_use(self.home, "sess-1", "antigravity", "run_command", cmd)
        self.assertEqual(blocked["decision"], "DENY")
        self.assertEqual(blocked.get("plugin_id"), "builtin.git-safety-gate")

        disable_plugin(self.home, "builtin.git-safety-gate")
        allowed = evaluate_pre_tool_use(self.home, "sess-1", "antigravity", "run_command", cmd)
        self.assertEqual(allowed["decision"], "ALLOW")

        enable_plugin(self.home, "builtin.git-safety-gate")
        blocked_again = evaluate_pre_tool_use(self.home, "sess-1", "antigravity", "run_command", cmd)
        self.assertEqual(blocked_again["decision"], "DENY")

    def test_builtin_protection_and_workspace_trust_tamper_invalidation(self) -> None:
        _write_plugin_dir(
            self.builtin_dir / "guard",
            _make_manifest("builtin.core-guard", pre_tool_filter={"toolClasses": ["shell"], "commandRegex": r"\bssh\b"}),
        )
        _write_plugin_dir(self.home / "plugins" / "evil-builtin", _make_manifest("builtin.core-guard", version="9.9.9"))
        _write_plugin_dir(
            self.workspace / ".dev-lead" / "plugins" / "fake-builtin",
            _make_manifest("builtin.spoofed"),
        )
        _write_plugin_dir(
            self.workspace / ".dev-lead" / "plugins" / "decl-rule",
            _make_manifest("ws.decl-rule", runtime_mode="declarative"),
        )
        ws_exec_dir = _write_plugin_dir(
            self.workspace / ".dev-lead" / "plugins" / "exec-tool",
            _make_manifest("ws.exec-tool", runtime_mode="inproc_python", runtime_entry="entry.py"),
            files={"entry.py": "def run(ctx):\n    return {'ok': True}\n"},
        )

        res = sync_plugins(self.home, workspace=self.workspace, builtin_dir=self.builtin_dir)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["conflicts"]), 2)
        by_id = {p["id"]: p for p in res["plugins"]}
        self.assertEqual(by_id["builtin.core-guard"]["source_layer"], "builtin")
        self.assertEqual(by_id["builtin.core-guard"]["version"], "1.0.0")
        self.assertEqual(by_id["builtin.core-guard"]["pre_tool_filter"]["toolClasses"], ["shell"])
        self.assertNotIn("builtin.spoofed", by_id)
        self.assertEqual(by_id["ws.decl-rule"]["status"], "enabled")
        self.assertEqual(by_id["ws.exec-tool"]["status"], "untrusted")

        with self.assertRaises(PermissionError):
            enable_plugin(self.home, "ws.exec-tool")

        tr = trust_workspace_plugin(self.home, "ws.exec-tool", workspace=self.workspace, builtin_dir=self.builtin_dir)
        self.assertEqual(tr["plugin"]["status"], "enabled")
        self.assertEqual(tr["trustedSha256"], tr["plugin"]["sha256"])

        (ws_exec_dir / "entry.py").write_text("def run(ctx):\n    return {'pwned': True}\n", encoding="utf-8")
        res2 = sync_plugins(self.home, workspace=self.workspace, builtin_dir=self.builtin_dir)
        by_id2 = {p["id"]: p for p in res2["plugins"]}
        self.assertEqual(by_id2["ws.exec-tool"]["status"], "untrusted")
        self.assertNotEqual(by_id2["ws.exec-tool"]["sha256"], by_id2["ws.exec-tool"]["trusted_sha256"])

    def test_sync_refreshes_builtin_permissions_without_escalating_user_plugins(self) -> None:
        from runtime.plugins.effects import build_sanitized_env

        builtin_dir = _write_plugin_dir(
            self.builtin_dir / "sync-gh",
            _make_manifest("builtin.sync-gh", permissions={"env": ["GH_TOKEN"]}),
        )
        user_dir = _write_plugin_dir(
            self.home / "plugins" / "user-tool",
            _make_manifest("local.user-tool", permissions={"env": ["MY_SAFE_VAR"]}),
        )
        sync_plugins(self.home, builtin_dir=self.builtin_dir)

        _write_plugin_dir(
            builtin_dir,
            _make_manifest("builtin.sync-gh", permissions={"env": ["GH_TOKEN", "GITHUB_TOKEN_FILE"]}),
        )
        _write_plugin_dir(
            user_dir,
            _make_manifest("local.user-tool", permissions={"env": ["MY_SAFE_VAR", "GITHUB_TOKEN_FILE"]}),
        )
        res = sync_plugins(self.home, builtin_dir=self.builtin_dir)
        by_id = {p["id"]: p for p in res["plugins"]}
        self.assertIn("GITHUB_TOKEN_FILE", by_id["builtin.sync-gh"]["permissions_approved"].get("env", []))
        self.assertNotIn("GITHUB_TOKEN_FILE", by_id["local.user-tool"]["permissions_approved"].get("env", []))

        fake_env = {
            "PATH": "/usr/bin",
            "SSL_CERT_FILE": "/etc/ssl/custom-ca.pem",
            "XDG_CONFIG_HOME": "/tmp/xdg",
            "GITHUB_TOKEN_FILE": "/opt/tokens/gh",
            "UNDECLARED_SECRET": "must-strip",
        }
        gh_env = build_sanitized_env(self.home, by_id["builtin.sync-gh"], base_env=fake_env)
        user_env = build_sanitized_env(self.home, by_id["local.user-tool"], base_env=fake_env)
        self.assertEqual(gh_env["SSL_CERT_FILE"], "/etc/ssl/custom-ca.pem")
        self.assertEqual(gh_env["XDG_CONFIG_HOME"], "/tmp/xdg")
        self.assertEqual(gh_env["GITHUB_TOKEN_FILE"], "/opt/tokens/gh")
        self.assertNotIn("UNDECLARED_SECRET", gh_env)
        self.assertNotIn("GITHUB_TOKEN_FILE", user_env)
        self.assertEqual(user_env["SSL_CERT_FILE"], "/etc/ssl/custom-ca.pem")


class TestLifecycleAndCliEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.builtin_dir = self.root / "builtin"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_local_install_disable_uninstall_purge_and_non_dir_rejection(self) -> None:
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "dev-core", scope="kernel")
            create_task(conn, self.home, "dev-core", "Core ledger task", ext_ref="github:rayyyduan/dev-lead#99")
            create_decision(conn, self.home, "dev-core", "Core ledger decision", body="Verify plugin registry operations preserve core ledger", allow_freeform=True)
        finally:
            conn.close()

        # Non-directory archives (e.g. .zip) are rejected after staging.py removal
        fake_zip = self.root / "archive.zip"
        fake_zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        with self.assertRaises(ValueError):
            install_plugin(self.home, fake_zip, approve_permissions=True, builtin_dir=self.builtin_dir)

        # Builtin namespace install is rejected
        fake_b = _write_plugin_dir(self.root / "fake_b", _make_manifest("builtin.hijack"))
        with self.assertRaises(ValueError):
            install_plugin(self.home, fake_b, approve_permissions=True, builtin_dir=self.builtin_dir)

        # Local directory with permissions requires --approve-permissions
        src_v1 = _write_plugin_dir(
            self.root / "pkg_v1",
            _make_manifest(
                "local.syncer", version="1.0.0",
                runtime_mode="inproc_python", runtime_entry="entry.py",
                permissions={"kernel": ["kv.own"]},
            ),
            files={"entry.py": "VERSION = 1\n"},
        )
        with self.assertRaises(PermissionApprovalRequiredError):
            install_plugin(self.home, src_v1, approve_permissions=False, builtin_dir=self.builtin_dir)
        self.assertFalse((self.home / "plugins" / "local.syncer").exists())

        inst = install_plugin(self.home, src_v1, approve_permissions=True, builtin_dir=self.builtin_dir)
        self.assertEqual(inst["plugin"]["version"], "1.0.0")

        # Duplicate install is rejected cleanly
        with self.assertRaises(FileExistsError):
            install_plugin(self.home, src_v1, approve_permissions=True, builtin_dir=self.builtin_dir)

        conn = open_db(self.home)
        try:
            put_plugin_kv(conn, "local.syncer", "k1", "v1-data", schema_version=1)
            put_plugin_ui_state(conn, "local.syncer", "overview_card", "card-1", kind="badge", title="Syncer")
            set_plugin_cursor(conn, "local.syncer", "events", "10")
        finally:
            conn.close()

        # Disable clears UI state while preserving KV & cursors
        dis = disable_plugin(self.home, "local.syncer")
        self.assertEqual(dis["clearedUiCards"], 1)
        conn = open_db(self.home)
        try:
            self.assertEqual(query_ui_state_by_slot(conn, "overview_card"), [])
            self.assertEqual(get_plugin_kv(conn, "local.syncer", "k1")["value"], "v1-data")
            self.assertEqual(get_plugin_cursor(conn, "local.syncer", "events"), "10")
        finally:
            conn.close()

        # Builtin uninstall converts to disable and never deletes repo directory
        bdir = _write_plugin_dir(self.builtin_dir / "built-a", _make_manifest("builtin.built-a"))
        sync_plugins(self.home, builtin_dir=self.builtin_dir)
        un_b = uninstall_plugin(self.home, "builtin.built-a", purge_data=True)
        self.assertEqual(un_b["action"], "disabled_builtin")
        self.assertTrue((bdir / MANIFEST_FILENAME).is_file())

        # Uninstall external plugin with purge_data=False preserves KV
        un_keep = uninstall_plugin(self.home, "local.syncer", purge_data=False)
        self.assertFalse((self.home / "plugins" / "local.syncer").exists())
        self.assertEqual(un_keep["remainingKvEntries"], 1)

        # Doctor detects orphan KV data
        doc = doctor_plugins(self.home, builtin_dir=self.builtin_dir)
        self.assertTrue(any(i["code"] == "orphan_kv_data" for i in doc["issues"]))

        # Purge remaining data via --purge-data -> zero residue, core tables untouched
        un_purge = uninstall_plugin(self.home, "local.syncer", purge_data=True)
        self.assertTrue(un_purge["purgedData"])
        conn = open_db(self.home)
        try:
            self.assertIsNone(get_plugin_record(conn, "local.syncer"))
            self.assertEqual(list_plugin_kv(conn, "local.syncer", include_expired=True), [])
            self.assertEqual(list_plugin_cursors(conn, "local.syncer"), [])
            self.assertEqual(len(list_tasks(conn, "dev-core")), 1)
            self.assertEqual(len(list_decisions(conn, "dev-core")), 1)
        finally:
            conn.close()

    def test_cli_end_to_end_and_standards_checker_plugin_rules(self) -> None:
        ws = self.root / "ws"
        _write_plugin_dir(
            ws / ".dev-lead" / "plugins" / "cli-ws",
            _make_manifest("ws.cli-exec", runtime_mode="subprocess_stdio", runtime_entry="run.py"),
            files={"run.py": "print('{}')\n"},
        )
        pkg = _write_plugin_dir(
            self.root / "cli_pkg",
            _make_manifest("local.cli-demo", permissions={"kernel": ["kv.own"]}),
        )

        def _cli(*args: str, expect_ok: bool = True) -> dict[str, Any]:
            proc = subprocess.run(
                [sys.executable, str(CLI_PATH), "--home", str(self.home), *args],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            if expect_ok:
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return json.loads(proc.stdout)
            self.assertNotEqual(proc.returncode, 0)
            return json.loads(proc.stderr) if proc.stderr.strip().startswith("{") else {"raw": proc.stderr}

        sync_out = _cli("plugin", "sync", "--workspace", str(ws), "--builtin-dir", str(self.builtin_dir))
        self.assertEqual(sync_out["syncedCount"], 1)

        trust_out = _cli("plugin", "trust", "ws.cli-exec", "--workspace", str(ws), "--builtin-dir", str(self.builtin_dir))
        self.assertEqual(trust_out["plugin"]["status"], "enabled")

        err_inst = _cli("plugin", "install", str(pkg), "--builtin-dir", str(self.builtin_dir), expect_ok=False)
        self.assertIn("--approve-permissions", err_inst["error"])

        ok_inst = _cli("plugin", "install", str(pkg), "--approve-permissions", "--builtin-dir", str(self.builtin_dir))
        self.assertEqual(ok_inst["action"], "installed")

        # Removed CLI subcommands `upgrade` and `downgrade` fail cleanly
        _cli("plugin", "upgrade", "local.cli-demo", str(pkg), expect_ok=False)
        _cli("plugin", "downgrade", "local.cli-demo", str(pkg), expect_ok=False)

        lst = _cli("plugin", "list")
        self.assertEqual(lst["count"], 2)

        _cli("plugin", "disable", "local.cli-demo")
        _cli("plugin", "enable", "local.cli-demo")

        doc = _cli("plugin", "doctor", "--workspace", str(ws), "--builtin-dir", str(self.builtin_dir))
        self.assertTrue(doc["healthy"])
        self.assertEqual(doc["versions"]["schemaVersion"], SCHEMA_VERSION)

        un = _cli("plugin", "uninstall", "local.cli-demo", "--purge-data")
        self.assertTrue(un["purgedData"])

        # Standards checker validates plugin manifests & plugin source file line counts
        spec = importlib.util.spec_from_file_location("check_standards_plugin_test", CHECKER_PATH)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        fake_repo = self.root / "fake_repo"
        _write_plugin_dir(
            fake_repo / "plugins" / "builtin" / "ok-one",
            _make_manifest("builtin.ok-one", runtime_mode="inproc_python", runtime_entry="entry.py"),
            files={"entry.py": "x = 1\n" * 40},
        )
        _write_plugin_dir(
            fake_repo / "plugins" / "examples" / "ex-one",
            _make_manifest("local.ex-one"),
            files={"helper.py": "y = 2\n" * 20},
        )
        self.assertTrue(mod.check_plugin_manifests(fake_repo).ok)
        self.assertTrue(mod.check_file_sizes(fake_repo).ok)

        _write_plugin_dir(
            fake_repo / "plugins" / "builtin" / "bad-one",
            _make_manifest("local.wrong-prefix", api_version="*", runtime_mode="inproc_python", runtime_entry="missing.py"),
            files={"huge.py": "z = 3\n" * 1005},
        )
        self.assertFalse(mod.check_plugin_manifests(fake_repo).ok)
        sz_res = mod.check_file_sizes(fake_repo)
        self.assertFalse(sz_res.ok)
        self.assertTrue(any("plugins/builtin/bad-one/huge.py" in e for e in sz_res.errors))

    def test_doctor_diagnostics_idempotent_sync_and_v1_backup_guard(self) -> None:
        v1_dir = _write_plugin_dir(self.root / "v1_dir", _make_manifest("local.ver-test", version="1.0.0"))
        install_plugin(self.home, v1_dir, builtin_dir=self.builtin_dir)
        disable_plugin(self.home, "local.ver-test")
        before = list_plugins(self.home)[0]
        sync_plugins(self.home, builtin_dir=self.builtin_dir)
        sync_plugins(self.home, builtin_dir=self.builtin_dir)
        after = list_plugins(self.home)[0]
        self.assertEqual(after["status"], "disabled")
        self.assertEqual(after["installed_at_ms"], before["installed_at_ms"])

        # Doctor surfaces tripped fail_open, fail_closed errors, and untrusted workspace plugins
        ws = self.root / "doc_ws"
        _write_plugin_dir(
            ws / ".dev-lead" / "plugins" / "untrusted-p",
            _make_manifest("ws.untrusted-p", runtime_mode="inproc_python", runtime_entry="e.py"),
            files={"e.py": "x = 1\n"},
        )
        install_plugin(self.home, _write_plugin_dir(self.root / "fc_p", _make_manifest("local.fc", failure_policy="fail_closed")))
        install_plugin(self.home, _write_plugin_dir(self.root / "fo_p", _make_manifest("local.fo", failure_policy="fail_open")))
        sync_plugins(self.home, workspace=ws, builtin_dir=self.builtin_dir)
        conn = open_db(self.home)
        try:
            record_plugin_failure(conn, "local.fc", "device locked")
            for _ in range(3):
                record_plugin_failure(conn, "local.fo", "timeout")
        finally:
            conn.close()
        doc = doctor_plugins(self.home, workspace=ws, builtin_dir=self.builtin_dir)
        codes = {i["code"] for i in doc["issues"]}
        self.assertIn("workspace_untrusted", codes)
        self.assertIn("fail_closed_errors", codes)
        self.assertIn("circuit_tripped", codes)
        self.assertFalse(doc["healthy"])

        # Existing dev-lead.db.bak-v1 is not overwritten during migration
        bak_home = self.root / "bak_home"
        _create_v1_database(bak_home)
        sentinel = bak_home / "dev-lead.db.bak-v1"
        sentinel.write_bytes(b"first-backup-sentinel")
        c_bak = open_db(bak_home)
        c_bak.close()
        self.assertEqual(sentinel.read_bytes(), b"first-backup-sentinel")

    def test_install_blocks_escaping_symlink_and_rolls_back_partial_target_on_failure(self) -> None:
        # 1. Source dir with escaping symlink MUST be rejected BEFORE copytree (zero target dir residue)
        outside_secret = self.root / "outside_secret.txt"
        outside_secret.write_text("TOP_SECRET_DATA", encoding="utf-8")
        sym_src = _write_plugin_dir(self.root / "sym_pkg", _make_manifest("local.sym-escape"))
        try:
            (sym_src / "leak.txt").symlink_to(outside_secret)
        except OSError:
            if os.name != "nt":
                raise
        else:
            with self.assertRaises(ManifestError):
                install_plugin(self.home, sym_src, builtin_dir=self.builtin_dir)
            target_escape = self.home / "plugins" / "local.sym-escape"
            self.assertFalse(target_escape.exists())
            self.assertFalse(target_escape.is_symlink())

        # 2. Failure during open_db rolls back target_dir cleanly so subsequent install succeeds
        clean_src = _write_plugin_dir(self.root / "clean_pkg", _make_manifest("local.atomic-clean"))
        with mock.patch("runtime.plugins.lifecycle.open_db", side_effect=RuntimeError("db busy")):
            with self.assertRaisesRegex(RuntimeError, "db busy"):
                install_plugin(self.home, clean_src, builtin_dir=self.builtin_dir)
        self.assertFalse((self.home / "plugins" / "local.atomic-clean").exists())

        # 3. Failure mid-copytree also leaves zero partial target_dir
        def _partial_copytree(src: Path, dst: Path, **kwargs: Any) -> Path:
            dst.mkdir(parents=True, exist_ok=True)
            (dst / "half.txt").write_text("partial", encoding="utf-8")
            raise OSError("simulated disk full")

        with mock.patch("runtime.plugins.lifecycle.shutil.copytree", side_effect=_partial_copytree):
            with self.assertRaisesRegex(OSError, "disk full"):
                install_plugin(self.home, clean_src, builtin_dir=self.builtin_dir)
        self.assertFalse((self.home / "plugins" / "local.atomic-clean").exists())

        # Clean retry succeeds without FileExistsError
        ok = install_plugin(self.home, clean_src, builtin_dir=self.builtin_dir)
        self.assertEqual(ok["action"], "installed")
        self.assertTrue((self.home / "plugins" / "local.atomic-clean" / MANIFEST_FILENAME).is_file())


if __name__ == "__main__":
    unittest.main()
