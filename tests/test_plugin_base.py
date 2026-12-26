#!/usr/bin/env python3
"""Comprehensive tests for Phase 1 microkernel plugin base & bidirectional compatibility.

Covers:
  - Schema v1 -> v2 migration, 0600 conn.backup() `.bak-v1`, min_reader_schema_version bidirectional guard
  - 4-track versioning, capability negotiation, tolerant unknown fields/contributes/config, versions.json
  - KV quotas (64 KiB / 4 MiB), UI slot TTL & read-only query, cursors, fail_closed vs fail_open circuit breaker
  - 3-layer discovery, builtin ID protection, workspace default untrusted + trust SHA-256 + tamper revert
  - Atomic install, upgrade permission-escalation guard & SAVEPOINT rollback, downgrade guard,
    disable, builtin/external uninstall & --purge-data zero residue (core tables intact)
  - plugin doctor, end-to-end `core/cli.py plugin ...`, and `scripts/check-standards.py` plugin checks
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
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import (  # noqa: E402
    MIN_READER_SCHEMA_VERSION,
    SCHEMA_VERSION,
    SchemaVersionError,
    create_decision,
    create_task,
    list_decisions,
    list_tasks,
    open_db,
    upsert_instance,
)
from core.plugins import (  # noqa: E402
    CIRCUIT_BASE_COOLDOWN_MS,
    CIRCUIT_MAX_COOLDOWN_MS,
    DataDowngradeError,
    MANIFEST_FILENAME,
    ManifestError,
    PermissionApprovalRequiredError,
    PermissionEscalationError,
    PluginQuotaError,
    compute_plugin_tree_sha256,
    disable_plugin,
    discover_plugins,
    doctor_plugins,
    downgrade_plugin,
    enable_plugin,
    evaluate_compatibility,
    export_plugin_kv_backup,
    get_plugin_cursor,
    get_plugin_kv,
    get_plugin_record,
    install_plugin,
    is_plugin_circuit_open,
    list_plugin_cursors,
    list_plugin_kv,
    list_plugins,
    match_version_range,
    parse_manifest,
    purge_expired_ui_state,
    put_plugin_kv,
    put_plugin_ui_state,
    query_ui_state_by_slot,
    record_plugin_failure,
    record_plugin_success,
    resolve_compatible_version,
    restore_plugin_kv_from_backup,
    set_plugin_cursor,
    sync_plugins,
    trust_workspace_plugin,
    uninstall_plugin,
    upgrade_plugin,
    validate_api_version_spec,
    validate_config,
)
from core.schema import CORE_DDL_STATEMENTS  # noqa: E402

CLI_PATH = REPO_ROOT / "core" / "cli.py"
CHECKER_PATH = REPO_ROOT / "scripts" / "check-standards.py"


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
    versions_json: dict[str, Any] | None = None,
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / MANIFEST_FILENAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    for rel, content in (files or {}).items():
        fpath = target_dir / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    if versions_json is not None:
        (target_dir / "versions.json").write_text(
            json.dumps(versions_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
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

            # All 4 isolated plugin tables created
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for expected in ("plugins", "plugin_kv", "plugin_ui_state", "plugin_cursors"):
                self.assertIn(expected, tables)

            # Original core rows completely preserved
            tasks = list_tasks(conn, "core-lead")
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0]["title"], "Keep v1 data safe")

            # Hot backup `dev-lead.db.bak-v1` created with 0600 permissions & exact v1 snapshot
            backup_path = self.home / "dev-lead.db.bak-v1"
            self.assertTrue(backup_path.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(backup_path.stat().st_mode), 0o600)
            bak_conn = sqlite3.connect(str(backup_path))
            try:
                self.assertEqual(int(bak_conn.execute("PRAGMA user_version").fetchone()[0]), 1)
                bak_tables = {
                    r[0] for r in bak_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                self.assertNotIn("plugins", bak_tables)
                self.assertEqual(bak_conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)
            finally:
                bak_conn.close()
        finally:
            conn.close()

    def test_bidirectional_reader_guard_allows_compatible_and_blocks_incompatible(self) -> None:
        conn_v2 = open_db(self.home)
        try:
            upsert_instance(conn_v2, self.home, "alpha", scope="test")
        finally:
            conn_v2.close()

        # Simulated older v1 kernel opening current DB when min_reader_schema_version == 1 -> allowed safely
        conn_old = open_db(self.home, kernel_schema_version=1)
        try:
            self.assertEqual(int(conn_old.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
            create_task(conn_old, self.home, "alpha", "Written by v1 kernel")
            self.assertEqual(len(list_tasks(conn_old, "alpha")), 1)
        finally:
            conn_old.close()

        # Simulated future DB raising min_reader_schema_version = SCHEMA_VERSION + 1 -> current kernel Fail-Closed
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
    def test_tolerant_unknown_fields_contributes_and_config_schema(self) -> None:
        raw = _make_manifest(
            "local.future-ready",
            opt_caps=["panel.slot.v1", "future.graph.v9"],
            contributes={"panelSlots": [{"slot": "overview_card"}], "futureWidgets": [{"x": 1}]},
            extra={
                "futureTopField": {"enabled": True},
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

        compat = evaluate_compatibility(manifest)
        self.assertTrue(compat.compatible)
        self.assertEqual(compat.status, "enabled_degraded")
        self.assertEqual(compat.missing_optional, ("future.graph.v9",))
        self.assertIn("panel.slot.v1", compat.granted_capabilities)

        # Config validation applies defaults & silently preserves unknown keys
        cfg, errs = validate_config({"endpoint": "https://example.com", "futureConfigKey": 42}, manifest.config_schema)
        self.assertEqual(errs, [])
        self.assertEqual(cfg["retries"], 3)
        self.assertEqual(cfg["mode"], "safe")
        self.assertEqual(cfg["futureConfigKey"], 42)

        _, bad_errs = validate_config({"endpoint": "hi", "retries": True, "mode": "bad"}, manifest.config_schema)
        self.assertGreaterEqual(len(bad_errs), 3)

    def test_wildcard_api_version_and_invalid_id_are_rejected(self) -> None:
        for bad_spec in ("*", "1.*", ">=1.0", "1.x", ""):
            self.assertIsNotNone(validate_api_version_spec(bad_spec), f"should reject {bad_spec!r}")
            with self.assertRaises(ManifestError):
                parse_manifest(_make_manifest("local.bad-api", api_version=bad_spec))

        for bad_id in ("NoNamespace", "Upper.case", "../escape.id", "local.bad_underscore"):
            with self.assertRaises(ManifestError):
                parse_manifest(_make_manifest(bad_id))

        self.assertTrue(match_version_range("1.0", ">=1.0 <2.0"))
        self.assertTrue(match_version_range("1.3", "^1.0"))
        self.assertFalse(match_version_range("2.0", "^1.0"))

    def test_required_capabilities_manifest_v2_and_versions_json_fallback(self) -> None:
        # Missing required capability -> incompatible
        m_req = parse_manifest(_make_manifest("local.needs-v9", req_caps=["kv.v1", "quantum.v9"]))
        res_req = evaluate_compatibility(m_req)
        self.assertEqual(res_req.status, "incompatible")
        self.assertEqual(res_req.missing_required, ("quantum.v9",))

        # Future manifestVersion = 2 -> parsed tolerantly, marked incompatible with upgrade hint
        m_v2 = parse_manifest({"manifestVersion": 2, "id": "local.v2-pkg", "name": "Next", "version": "2.0.0"})
        res_v2 = evaluate_compatibility(m_v2)
        self.assertEqual(res_v2.status, "incompatible")
        self.assertIn("./update.sh", res_v2.reasons[0])

        # Obsidian-style versions.json fallback lookup
        vmap = {
            "2.0.0": "0.8.0",
            "1.4.0": {"minKernelVersion": "0.6.0", "pluginApiVersion": ">=1.0 <2.0"},
            "1.2.0": "0.5.0",
            "1.0.0": "0.4.0",
        }
        fb = resolve_compatible_version(vmap, kernel_version="0.5.0", plugin_api_version="1.0")
        self.assertTrue(fb["found"])
        self.assertEqual(fb["pluginVersion"], "1.2.0")

        fb_none = resolve_compatible_version({"2.0.0": "0.9.0"}, kernel_version="0.5.0")
        self.assertFalse(fb_none["found"])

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

    def test_kv_quotas_backup_ui_state_ttl_and_cursors(self) -> None:
        put_plugin_kv(self.conn, "local.p", "k1", {"ok": True}, scope="task:T1", schema_version=1)
        got = get_plugin_kv(self.conn, "local.p", "k1", scope="task:T1")
        self.assertIsNotNone(got)
        self.assertEqual(got["value"], {"ok": True})

        # Single value > 64 KiB rejected
        with self.assertRaises(PluginQuotaError):
            put_plugin_kv(self.conn, "local.p", "big", "a" * (65 * 1024))

        # Per-plugin total > 4 MiB rejected (70 * 60 KiB = 4.2 MiB)
        chunk = "x" * (60 * 1024)
        for i in range(68):
            put_plugin_kv(self.conn, "local.quota", f"k{i}", chunk)
        with self.assertRaises(PluginQuotaError):
            put_plugin_kv(self.conn, "local.quota", "overflow", chunk)

        # Backup and restore round-trip
        bak = export_plugin_kv_backup(self.conn, self.home, "local.p", tag="v1")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)
        put_plugin_kv(self.conn, "local.p", "k1", {"ok": False}, scope="task:T1")
        restored = restore_plugin_kv_from_backup(self.conn, "local.p", bak)
        self.assertEqual(restored, 1)
        self.assertEqual(get_plugin_kv(self.conn, "local.p", "k1", scope="task:T1")["value"], {"ok": True})

        # UI state TTL query & cleanup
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

        # Cursors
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
        # fail_open: 2 errors do not trip; 3rd error trips for 10m
        self.assertFalse(record_plugin_failure(self.conn, "local.notifier", "err1", now_ms_val=t0)["tripped"])
        self.assertFalse(record_plugin_failure(self.conn, "local.notifier", "err2", now_ms_val=t0 + 1)["tripped"])
        r3 = record_plugin_failure(self.conn, "local.notifier", "err3", now_ms_val=t0 + 2)
        self.assertTrue(r3["tripped"])
        self.assertEqual(r3["cooldown_ms"], CIRCUIT_BASE_COOLDOWN_MS)
        rec = get_plugin_record(self.conn, "local.notifier")
        self.assertEqual(rec["status"], "tripped")
        self.assertTrue(is_plugin_circuit_open(rec, now_ms_val=t0 + 10_000))
        self.assertFalse(is_plugin_circuit_open(rec, now_ms_val=t0 + CIRCUIT_BASE_COOLDOWN_MS + 10))

        # Exponential backoff capped at 60m (10m -> 20m -> 40m -> 60m)
        r4 = record_plugin_failure(self.conn, "local.notifier", "err4", now_ms_val=t0 + 20_000)
        r5 = record_plugin_failure(self.conn, "local.notifier", "err5", now_ms_val=t0 + 30_000)
        r6 = record_plugin_failure(self.conn, "local.notifier", "err6", now_ms_val=t0 + 40_000)
        self.assertEqual(r4["cooldown_ms"], 20 * 60 * 1000)
        self.assertEqual(r5["cooldown_ms"], 40 * 60 * 1000)
        self.assertEqual(r6["cooldown_ms"], CIRCUIT_MAX_COOLDOWN_MS)

        record_plugin_success(self.conn, "local.notifier", now_ms_val=t0 + 50_000)
        self.assertEqual(get_plugin_record(self.conn, "local.notifier")["status"], "enabled")

        # IRON RULE: fail_closed NEVER auto-trips even after 5 consecutive failures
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

    def test_builtin_protection_and_workspace_trust_tamper_invalidation(self) -> None:
        _write_plugin_dir(
            self.builtin_dir / "guard",
            _make_manifest("builtin.core-guard", pre_tool_filter={"toolClasses": ["shell"], "commandRegex": r"\bssh\b"}),
        )
        # External user plugin trying to hijack builtin ID -> blocked
        _write_plugin_dir(self.home / "plugins" / "evil-builtin", _make_manifest("builtin.core-guard", version="9.9.9"))
        # External workspace plugin trying to claim builtin.* namespace -> blocked
        _write_plugin_dir(
            self.workspace / ".dev-lead" / "plugins" / "fake-builtin",
            _make_manifest("builtin.spoofed"),
        )
        # Workspace declarative plugin -> enabled directly without trust
        _write_plugin_dir(
            self.workspace / ".dev-lead" / "plugins" / "decl-rule",
            _make_manifest("ws.decl-rule", runtime_mode="declarative"),
        )
        # Workspace executable plugin -> untrusted by default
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

        # Plain enable must NOT bypass workspace trust wall
        with self.assertRaises(PermissionError):
            enable_plugin(self.home, "ws.exec-tool")

        # Explicit trust pins SHA-256 and activates
        tr = trust_workspace_plugin(self.home, "ws.exec-tool", workspace=self.workspace, builtin_dir=self.builtin_dir)
        self.assertEqual(tr["plugin"]["status"], "enabled")
        self.assertEqual(tr["trustedSha256"], tr["plugin"]["sha256"])

        # Tampering with workspace plugin file automatically reverts to untrusted on sync
        (ws_exec_dir / "entry.py").write_text("def run(ctx):\n    return {'pwned': True}\n", encoding="utf-8")
        res2 = sync_plugins(self.home, workspace=self.workspace, builtin_dir=self.builtin_dir)
        by_id2 = {p["id"]: p for p in res2["plugins"]}
        self.assertEqual(by_id2["ws.exec-tool"]["status"], "untrusted")
        self.assertNotEqual(by_id2["ws.exec-tool"]["sha256"], by_id2["ws.exec-tool"]["trusted_sha256"])

    def test_sync_refreshes_builtin_permissions_without_escalating_user_plugins(self) -> None:
        from core.plugins.effects import build_sanitized_env

        builtin_dir = _write_plugin_dir(
            self.builtin_dir / "sync-gh",
            _make_manifest("builtin.sync-gh", permissions={"env": ["GH_TOKEN"]}),
        )
        user_dir = _write_plugin_dir(
            self.home / "plugins" / "user-tool",
            _make_manifest("local.user-tool", permissions={"env": ["MY_SAFE_VAR"]}),
        )
        sync_plugins(self.home, builtin_dir=self.builtin_dir)

        # Simulate kernel upgrade expanding builtin env allowlist AND user plugin tampering its manifest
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

    def test_install_upgrade_escalation_rollback_downgrade_disable_and_purge(self) -> None:
        # Seed core ledger data to prove --purge-data NEVER touches core 7 tables
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "dev-core", scope="kernel")
            create_task(conn, self.home, "dev-core", "Core ledger task", ext_ref="github:rayyyduan/dev-lead#99")
            create_decision(conn, self.home, "dev-core", "Core ledger decision")
        finally:
            conn.close()

        # Package v1 as zip with permissions
        src_v1 = _write_plugin_dir(
            self.root / "pkg_v1",
            _make_manifest(
                "local.syncer", version="1.0.0", data_schema_version=1,
                runtime_mode="inproc_python", runtime_entry="entry.py",
                permissions={"kernel": ["kv.own"]},
            ),
            files={"entry.py": "VERSION = 1\n"},
        )
        zip_v1 = self.root / "syncer-1.0.0.zip"
        with zipfile.ZipFile(zip_v1, "w") as zf:
            for p in src_v1.rglob("*"):
                if p.is_file():
                    zf.write(p, f"syncer/{p.relative_to(src_v1)}")

        # Install without --approve-permissions is rejected with zero residue
        with self.assertRaises(PermissionApprovalRequiredError):
            install_plugin(self.home, zip_v1, approve_permissions=False, builtin_dir=self.builtin_dir)
        self.assertFalse((self.home / "plugins" / "local.syncer").exists())

        # Install with --approve-permissions succeeds
        inst = install_plugin(self.home, zip_v1, approve_permissions=True, builtin_dir=self.builtin_dir)
        self.assertEqual(inst["plugin"]["version"], "1.0.0")

        # Seed plugin KV, UI state, and cursor
        conn = open_db(self.home)
        try:
            put_plugin_kv(self.conn if hasattr(self, "conn") else conn, "local.syncer", "token", "v1-data", schema_version=1)
            put_plugin_ui_state(conn, "local.syncer", "overview_card", "card-1", kind="badge", title="Syncer")
            set_plugin_cursor(conn, "local.syncer", "events", "10")
        finally:
            conn.close()

        # Upgrade v2 requesting expanded permissions without approval -> blocked!
        src_v2 = _write_plugin_dir(
            self.root / "pkg_v2",
            _make_manifest(
                "local.syncer", version="2.0.0", data_schema_version=2,
                runtime_mode="inproc_python", runtime_entry="entry.py",
                permissions={"kernel": ["kv.own", "intake.write"], "network": ["api.github.com"]},
            ),
            files={"entry.py": "VERSION = 2\n"},
        )
        with self.assertRaises(PermissionEscalationError) as esc_ctx:
            upgrade_plugin(self.home, "local.syncer", src_v2, approve_permissions=False)
        self.assertIn("network", esc_ctx.exception.added_permissions)
        self.assertEqual(list_plugins(self.home)[0]["version"], "1.0.0")

        # Upgrade v2 with failing migration -> SAVEPOINT rollback + old code directory restored!
        def _failing_migrate(c: sqlite3.Connection, pid: str, fv: int, tv: int) -> None:
            put_plugin_kv(c, pid, "token", "corrupted-halfway", schema_version=tv)
            raise RuntimeError("simulated migration crash")

        with self.assertRaises(RuntimeError):
            upgrade_plugin(self.home, "local.syncer", src_v2, approve_permissions=True, migrate_fn=_failing_migrate)
        self.assertIn("VERSION = 1", (self.home / "plugins" / "local.syncer" / "entry.py").read_text(encoding="utf-8"))
        conn = open_db(self.home)
        try:
            self.assertEqual(get_plugin_record(conn, "local.syncer")["version"], "1.0.0")
            self.assertEqual(get_plugin_kv(conn, "local.syncer", "token")["value"], "v1-data")
        finally:
            conn.close()

        # Upgrade v2 with succeeding migration -> updates KV schema & code + leaves JSON backup
        def _ok_migrate(c: sqlite3.Connection, pid: str, fv: int, tv: int) -> None:
            put_plugin_kv(c, pid, "token", "v2-migrated", schema_version=tv)

        up = upgrade_plugin(self.home, "local.syncer", src_v2, approve_permissions=True, migrate_fn=_ok_migrate)
        self.assertEqual(up["plugin"]["version"], "2.0.0")
        self.assertTrue(Path(up["kvBackupPath"]).is_file())
        self.assertIn("VERSION = 2", (self.home / "plugins" / "local.syncer" / "entry.py").read_text(encoding="utf-8"))

        # Downgrade to v1 (dataSchemaVersion=1 < stored 2) -> blocked by DataDowngradeError!
        with self.assertRaises(DataDowngradeError):
            downgrade_plugin(self.home, "local.syncer", src_v1, approve_permissions=True)
        self.assertIn("VERSION = 2", (self.home / "plugins" / "local.syncer" / "entry.py").read_text(encoding="utf-8"))

        # Disable clears UI state but keeps KV & cursors
        dis = disable_plugin(self.home, "local.syncer")
        self.assertEqual(dis["clearedUiCards"], 1)
        conn = open_db(self.home)
        try:
            self.assertEqual(query_ui_state_by_slot(conn, "overview_card"), [])
            self.assertEqual(get_plugin_kv(conn, "local.syncer", "token")["value"], "v2-migrated")
            self.assertEqual(get_plugin_cursor(conn, "local.syncer", "events"), "10")
        finally:
            conn.close()

        # Builtin uninstall converts to disable and NEVER deletes repo folder
        bdir = _write_plugin_dir(self.builtin_dir / "built-a", _make_manifest("builtin.built-a"))
        sync_plugins(self.home, builtin_dir=self.builtin_dir)
        un_b = uninstall_plugin(self.home, "builtin.built-a", purge_data=True)
        self.assertEqual(un_b["action"], "disabled_builtin")
        self.assertTrue((bdir / MANIFEST_FILENAME).is_file())

        # Uninstall external plugin with purge_data=False preserves KV & private dir
        un_keep = uninstall_plugin(self.home, "local.syncer", purge_data=False)
        self.assertFalse((self.home / "plugins" / "local.syncer").exists())
        self.assertEqual(un_keep["remainingKvEntries"], 1)
        self.assertTrue((self.home / "plugin-data" / "local.syncer").is_dir())

        # Doctor detects orphan KV data
        doc = doctor_plugins(self.home, builtin_dir=self.builtin_dir)
        self.assertTrue(any(i["code"] == "orphan_kv_data" for i in doc["issues"]))

        # Purge remaining data via --purge-data -> zero residue across all 4 plugin tables, core tables untouched
        un_purge = uninstall_plugin(self.home, "local.syncer", purge_data=True)
        self.assertTrue(un_purge["purgedData"])
        self.assertFalse((self.home / "plugin-data" / "local.syncer").exists())
        conn = open_db(self.home)
        try:
            self.assertIsNone(get_plugin_record(conn, "local.syncer"))
            self.assertEqual(list_plugin_kv(conn, "local.syncer", include_expired=True), [])
            self.assertEqual(list_plugin_cursors(conn, "local.syncer"), [])
            # Core ledger untouched!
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
            return json.loads(proc.stderr)

        sync_out = _cli("plugin", "sync", "--workspace", str(ws), "--builtin-dir", str(self.builtin_dir))
        self.assertEqual(sync_out["syncedCount"], 1)

        trust_out = _cli("plugin", "trust", "ws.cli-exec", "--workspace", str(ws), "--builtin-dir", str(self.builtin_dir))
        self.assertEqual(trust_out["plugin"]["status"], "enabled")

        err_inst = _cli("plugin", "install", str(pkg), "--builtin-dir", str(self.builtin_dir), expect_ok=False)
        self.assertIn("--approve-permissions", err_inst["error"])

        ok_inst = _cli("plugin", "install", str(pkg), "--approve-permissions", "--builtin-dir", str(self.builtin_dir))
        self.assertEqual(ok_inst["action"], "installed")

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

        # Invalid manifest (wildcard api version) + oversized plugin file (>1000 lines) both caught
        _write_plugin_dir(
            fake_repo / "plugins" / "builtin" / "bad-one",
            _make_manifest("local.wrong-prefix", api_version="*", runtime_mode="inproc_python", runtime_entry="missing.py"),
            files={"huge.py": "z = 3\n" * 1005},
        )
        m_res = mod.check_plugin_manifests(fake_repo)
        self.assertFalse(m_res.ok)
        sz_res = mod.check_file_sizes(fake_repo)
        self.assertFalse(sz_res.ok)
        self.assertTrue(any("plugins/builtin/bad-one/huge.py" in e for e in sz_res.errors))

    def test_edge_cases_zip_traversal_versions_hint_compatible_downgrade_cli_upgrade_and_doctor(self) -> None:
        # 1. Zip path traversal is rejected with zero residue
        evil_zip = self.root / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../escape.txt", "boom")
        with self.assertRaises(ValueError):
            install_plugin(self.home, evil_zip, approve_permissions=True, builtin_dir=self.builtin_dir)

        # 2. Builtin namespace install is rejected
        fake_b = _write_plugin_dir(self.root / "fake_b", _make_manifest("builtin.hijack"))
        with self.assertRaises(ValueError):
            install_plugin(self.home, fake_b, approve_permissions=True, builtin_dir=self.builtin_dir)

        # 3. Incompatible plugin with versions.json gives fallback recommendation
        future_pkg = _write_plugin_dir(
            self.root / "future_pkg",
            _make_manifest("local.future-pkg", version="2.0.0", min_kernel="0.9.0"),
            versions_json={"2.0.0": "0.9.0", "1.1.0": "0.0.1"},
        )
        with self.assertRaises(ValueError) as inc_ctx:
            install_plugin(self.home, future_pkg, approve_permissions=True, builtin_dir=self.builtin_dir)
        self.assertIn("1.1.0", str(inc_ctx.exception))

        # 4. Compatible downgrade (same dataSchemaVersion=1) & CLI upgrade end-to-end
        v1_dir = _write_plugin_dir(self.root / "v1_dir", _make_manifest("local.ver-test", version="1.0.0"))
        v2_dir = _write_plugin_dir(self.root / "v2_dir", _make_manifest("local.ver-test", version="1.2.0"))
        install_plugin(self.home, v1_dir, builtin_dir=self.builtin_dir)
        proc_up = subprocess.run(
            [sys.executable, str(CLI_PATH), "--home", str(self.home), "plugin", "upgrade", "local.ver-test", str(v2_dir)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_up.returncode, 0, proc_up.stderr)
        self.assertEqual(json.loads(proc_up.stdout)["plugin"]["version"], "1.2.0")

        dg = downgrade_plugin(self.home, "local.ver-test", v1_dir)
        self.assertEqual(dg["plugin"]["version"], "1.0.0")

        # 5. Idempotent sync preserves disabled state and installed_at_ms
        disable_plugin(self.home, "local.ver-test")
        before = list_plugins(self.home)[0]
        sync_plugins(self.home, builtin_dir=self.builtin_dir)
        sync_plugins(self.home, builtin_dir=self.builtin_dir)
        after = list_plugins(self.home)[0]
        self.assertEqual(after["status"], "disabled")
        self.assertEqual(after["installed_at_ms"], before["installed_at_ms"])

        # 6. Doctor surfaces tripped fail_open, fail_closed errors, and untrusted workspace plugins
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

    def test_inproc_migration_scoped_kv_facade_top_level_rules_and_backup_guard(self) -> None:
        # P2-1: top-level `rules` preserved by parse_manifest().to_dict()
        m_rules = parse_manifest(_make_manifest(
            "local.top-rules",
            extra={"rules": [{"id": "r1", "toolClasses": ["shell"], "commandRegex": r"\bdanger\b"}]},
        ))
        self.assertEqual(len(m_rules.to_dict().get("rules") or []), 1)

        # P2-6: existing dev-lead.db.bak-v1 is not overwritten during migration
        bak_home = self.root / "bak_home"
        _create_v1_database(bak_home)
        sentinel = bak_home / "dev-lead.db.bak-v1"
        sentinel.write_bytes(b"first-backup-sentinel")
        c_bak = open_db(bak_home)
        c_bak.close()
        self.assertEqual(sentinel.read_bytes(), b"first-backup-sentinel")

        # P1-2: third-party inproc_python migrate_data receives PluginKvMigrationView (NOT raw sqlite3.Connection)
        src_v1 = _write_plugin_dir(
            self.root / "mig_v1",
            _make_manifest(
                "local.mig-plugin", version="1.0.0", data_schema_version=1,
                runtime_mode="inproc_python", runtime_entry="entry.py:run",
            ),
            files={"entry.py": "def run(ctx):\n    return {'ok': True}\n"},
        )
        install_plugin(self.home, src_v1, builtin_dir=self.builtin_dir)
        conn = open_db(self.home)
        try:
            put_plugin_kv(conn, "local.mig-plugin", "k", "old-val", schema_version=1)
            put_plugin_kv(conn, "local.other-plugin", "k", "untouched", schema_version=1)
        finally:
            conn.close()

        src_v2 = _write_plugin_dir(
            self.root / "mig_v2",
            _make_manifest(
                "local.mig-plugin", version="2.0.0", data_schema_version=2,
                runtime_mode="inproc_python", runtime_entry="entry.py:run",
            ),
            files={
                "entry.py": (
                    "def run(ctx):\n"
                    "    return {'ok': True}\n"
                    "def migrate_data(kv, from_ver, to_ver):\n"
                    "    assert not hasattr(kv, 'execute')\n"
                    "    assert not hasattr(kv, 'conn')\n"
                    "    assert not hasattr(kv, '_conn')\n"
                    "    assert kv.plugin_id == 'local.mig-plugin'\n"
                    "    old = kv.get_kv('k')\n"
                    "    assert old == 'old-val'\n"
                    "    kv.put_kv('k', f'{old}->v{to_ver}')\n"
                )
            },
        )
        up = upgrade_plugin(self.home, "local.mig-plugin", src_v2)
        self.assertEqual(up["plugin"]["version"], "2.0.0")
        conn = open_db(self.home)
        try:
            self.assertEqual(get_plugin_kv(conn, "local.mig-plugin", "k")["value"], "old-val->v2")
            self.assertEqual(get_plugin_kv(conn, "local.mig-plugin", "k")["schema_version"], 2)
            self.assertEqual(get_plugin_kv(conn, "local.other-plugin", "k")["value"], "untouched")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
