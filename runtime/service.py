"""Local resident Unix Domain Socket (UDS) control plane for `dev-lead` (zero LLM, zero deps).

Eliminates Python cold-start latency on hot paths (`PreToolUse`, panel RPC, policy checks,
budgeted context builds) by keeping modules pre-imported, rule/policy caches warm (mtime
invalidated), and per-thread SQLite WAL connections open inside a single local daemon.

Usage:
    python3 -m runtime.service --home <dir> [--socket <path>]
    python3 runtime/cli.py --home <dir> service serve|status|stop

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import socketserver
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from core.context_builder import DEFAULT_TOKEN_BUDGET, build_recovery_context
from core.errors import classify_error_code
from core.extensions import create_turn_tracker
from core.gate import evaluate_pre_tool_use
from .hook_dispatch import (
    format_core_pre_tool_output,
    get_registered_hook_handler,
    handle_core_hook_fallback,
    is_core_pre_tool_payload,
    is_core_security_exception,
    parse_hook_harness_arg,
    register_hook_handler,
)
from core.policy import evaluate_policy
from core.schema import open_db
from core.utils import (
    DB_FILENAME,
    DEFAULT_HARNESS,
    KERNEL_VERSION,
    SCHEMA_VERSION,
    atomic_write_text,
    chmod_private,
    configure_utf8_stdio,
    db_path_for,
    resolve_home,
)

SOCKET_FILENAME = "dev-lead.sock"
PID_FILENAME = ".service.pid"
LOCK_FILENAME = ".service.lock"
MAX_REQUEST_BYTES = 4 * 1024 * 1024


def socket_path_for(home: str | Path, socket_override: str | Path | None = None) -> Path:
    if socket_override is not None and str(socket_override).strip():
        return Path(str(socket_override).strip()).expanduser().resolve()
    env_sock = os.environ.get("DEV_LEAD_SOCKET", "").strip()
    if env_sock:
        return Path(env_sock).expanduser().resolve()
    return resolve_home(home) / SOCKET_FILENAME


def pid_path_for(home: str | Path) -> Path:
    return resolve_home(home) / PID_FILENAME


def lock_path_for(home: str | Path, socket_override: str | Path | None = None) -> Path:
    home_path = resolve_home(home)
    sock_p = socket_path_for(home_path, socket_override)
    if sock_p == home_path / SOCKET_FILENAME:
        return home_path / LOCK_FILENAME
    return Path(f"{sock_p}.lock")


def _acquire_service_lock(lock_path: Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    old_umask = os.umask(0o077)
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        chmod_private(lock_path, 0o600)
    finally:
        os.umask(old_umask)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError, OSError) as exc:
        holder_pid = ""
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            holder_pid = os.read(fd, 64).decode("utf-8", errors="ignore").strip()
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        pid_hint = f" (pid {holder_pid})" if holder_pid.isdigit() else ""
        raise RuntimeError(
            f"dev-lead-service is already running{pid_hint}; exclusive lock held at {lock_path}"
        ) from exc
    try:
        pid_bytes = f"{os.getpid()}\n".encode("utf-8")
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, pid_bytes)
        os.ftruncate(fd, len(pid_bytes))
    except OSError:
        pass
    return fd


def _release_service_lock(lock_fd: int | None) -> None:
    if lock_fd is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(lock_fd, 0, os.SEEK_SET)
            msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _is_service_lock_held(lock_path: Path) -> bool:
    if not lock_path.is_file():
        return False
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
    except OSError:
        return False
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except (BlockingIOError, PermissionError, OSError):
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class _SQLiteConnPool:
    """Thread-safe reusable SQLite WAL connection pool with automatic inode invalidation."""

    def __init__(self, max_per_home: int = 8) -> None:
        self._max_per_home = max(1, int(max_per_home))
        self._lock = threading.Lock()
        self._idle: dict[str, list[tuple[int, sqlite3.Connection]]] = {}
        self._in_use: set[sqlite3.Connection] = set()
        self._closed = False

    def _checkout(self, home: Path, *, create_if_missing: bool = False) -> tuple[int, sqlite3.Connection] | None:
        db_path = db_path_for(home)
        if not create_if_missing and not db_path.is_file():
            self._evict_home(str(home))
            return None
        try:
            cur_ino = db_path.stat().st_ino if db_path.is_file() else 0
        except OSError:
            cur_ino = 0

        key = str(home)
        with self._lock:
            if self._closed:
                return None
            bucket = self._idle.get(key)
            while bucket:
                ino, conn = bucket.pop()
                if cur_ino and ino == cur_ino:
                    self._in_use.add(conn)
                    return ino, conn
                try:
                    conn.close()
                except Exception:
                    pass

        conn = open_db(home, check_same_thread=False)
        try:
            ino = db_path.stat().st_ino
        except OSError:
            ino = 0
        with self._lock:
            if self._closed:
                conn.close()
                return None
            self._in_use.add(conn)
        return ino, conn

    def _checkin(self, home: Path, ino: int, conn: sqlite3.Connection) -> None:
        key = str(home)
        should_close = False
        with self._lock:
            self._in_use.discard(conn)
            if self._closed or conn.in_transaction:
                should_close = True
            else:
                bucket = self._idle.setdefault(key, [])
                if len(bucket) < self._max_per_home:
                    bucket.append((ino, conn))
                else:
                    should_close = True
        if should_close:
            try:
                conn.close()
            except Exception:
                pass

    def _evict_home(self, key: str) -> None:
        with self._lock:
            bucket = self._idle.pop(key, [])
        for _, conn in bucket:
            try:
                conn.close()
            except Exception:
                pass

    @contextmanager
    def acquire(self, home: Path, *, create_if_missing: bool = False) -> Iterator[sqlite3.Connection | None]:
        checked = self._checkout(home, create_if_missing=create_if_missing)
        if checked is None:
            yield None
            return
        ino, conn = checked
        try:
            yield conn
        finally:
            self._checkin(home, ino, conn)

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            conns = [c for bucket in self._idle.values() for _, c in bucket]
            conns.extend(self._in_use)
            self._idle.clear()
            self._in_use.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass


def _is_socket_alive(sock_path: Path, timeout: float = 0.3) -> bool:
    if not sock_path.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock_path))
            s.sendall(b'{"op":"health"}\n')
            data = s.recv(4096)
            return b'"ok"' in data
    except OSError:
        return False


def send_service_request(
    home: str | Path,
    payload: dict[str, Any],
    *,
    socket_path: str | Path | None = None,
    timeout: float = 2.0,
) -> dict[str, Any]:
    """Send a single NDJSON RPC request to the resident UDS service and return parsed JSON."""
    sock_p = socket_path_for(home, socket_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_p))
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        s.sendall(encoded)
        chunks: list[bytes] = []
        total = 0
        while total < MAX_REQUEST_BYTES:
            part = s.recv(65536)
            if not part:
                break
            chunks.append(part)
            total += len(part)
            if b"\n" in part:
                break
    raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
    if not raw:
        raise RuntimeError("Empty response from dev-lead-service")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("Invalid non-object response from dev-lead-service")
    return parsed


def query_service_status(home: str | Path, *, socket_path: str | Path | None = None) -> dict[str, Any]:
    """Check whether `dev-lead-service` is reachable on its UDS socket and report latency/metadata."""
    home_path = resolve_home(home)
    sock_p = socket_path_for(home_path, socket_path)
    pid_p = pid_path_for(home_path)
    recorded_pid: int | None = None
    if pid_p.is_file():
        try:
            recorded_pid = int(pid_p.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            recorded_pid = None

    if not sock_p.exists():
        return {
            "ok": True,
            "running": False,
            "socket": str(sock_p),
            "pid": recorded_pid,
            "latencyMs": None,
        }
    t0 = time.perf_counter()
    try:
        resp = send_service_request(home_path, {"op": "health"}, socket_path=sock_p, timeout=0.5)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "running": bool(resp.get("ok")),
            "socket": str(sock_p),
            "pid": resp.get("pid", recorded_pid),
            "uptimeMs": resp.get("uptimeMs"),
            "requestsServed": resp.get("requestsServed"),
            "latencyMs": latency_ms,
            "comm": resp.get("comm"),
        }
    except Exception as exc:
        return {
            "ok": True,
            "running": False,
            "socket": str(sock_p),
            "pid": recorded_pid,
            "latencyMs": None,
            "error": str(exc),
        }


def stop_service(home: str | Path, *, socket_path: str | Path | None = None, timeout: float = 2.0) -> dict[str, Any]:
    """Gracefully stop a running `dev-lead-service` via UDS `shutdown` (fallback SIGTERM)."""
    home_path = resolve_home(home)
    sock_p = socket_path_for(home_path, socket_path)
    lock_p = lock_path_for(home_path, socket_path)
    pid_p = pid_path_for(home_path)
    stopped = False
    method = "none"

    if sock_p.exists():
        try:
            resp = send_service_request(home_path, {"op": "shutdown"}, socket_path=sock_p, timeout=timeout)
            if resp.get("ok"):
                stopped = True
                method = "rpc"
        except Exception:
            pass

    if not stopped:
        for candidate in (pid_p, lock_p):
            if not candidate.is_file():
                continue
            try:
                pid = int(candidate.read_text(encoding="utf-8").strip())
                if pid > 0 and pid != os.getpid():
                    os.kill(pid, signal.SIGTERM)
                    stopped = True
                    method = "sigterm"
                    break
            except (OSError, ValueError):
                pass

    if stopped:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and (sock_p.exists() or _is_service_lock_held(lock_p)):
            time.sleep(0.02)
    return {"ok": True, "stopped": stopped, "method": method, "socket": str(sock_p)}


if hasattr(socketserver, "ThreadingUnixStreamServer"):
    _BaseUDSServer = socketserver.ThreadingUnixStreamServer
else:
    _BaseUDSServer = socketserver.ThreadingTCPServer  # type: ignore[assignment]


class DevLeadServiceServer(_BaseUDSServer):  # type: ignore[misc]
    """Resident multi-threaded UDS RPC server for hot-path hooks, policy, context, and CLI."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        home: str | Path,
        *,
        socket_path: str | Path | None = None,
        enable_comm_transports: bool | None = None,
        enable_wecom_http: bool | None = None,
        channel_deliverer: Any = None,
        hook_handler: Any = None,
        turn_tracker: Any = None,
    ) -> None:
        self.home = resolve_home(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.socket_path = socket_path_for(self.home, socket_path)
        self.lock_path = lock_path_for(self.home, socket_path)
        self._is_custom_lock = self.lock_path != self.home / LOCK_FILENAME
        self.pid_path = pid_path_for(self.home)
        self._lock_release_lock = threading.Lock()
        self._socket_bound = False
        self._pid_written = False
        self._lock_fd: int | None = _acquire_service_lock(self.lock_path)

        try:
            self.started_at = time.monotonic()
            self._req_count = 0
            self._count_lock = threading.Lock()
            self._env_lock = threading.Lock()
            self.db_pool = _SQLiteConnPool()
            self.turn_tracker = turn_tracker if turn_tracker is not None else create_turn_tracker()
            self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="dev-lead-rpc")

            if self.socket_path.exists():
                if _is_socket_alive(self.socket_path):
                    raise RuntimeError(f"dev-lead-service is already running at {self.socket_path}")
                self.socket_path.unlink(missing_ok=True)

            # Use injected Layer 2 hook handler if registered (pure dependency inversion; never imports hooks/).
            self.hook_handler = hook_handler if hook_handler is not None else get_registered_hook_handler()
            from . import cli as _cli, cli_handlers as _cli_handlers
            from .message_center.rpc import MessageCenterSupervisor
            self._cli_parser = _cli.build_parser()
            self._cli_dispatch = _cli_handlers.dispatch_cli_command
            self.comm_supervisor = MessageCenterSupervisor(
                self.home,
                socket_dir=self.socket_path.parent,
                enable_transports=enable_comm_transports,
                enable_wecom_http=enable_wecom_http,
                channel_deliverer=channel_deliverer,
            )

            self.socket_path.parent.mkdir(parents=True, exist_ok=True)
            old_umask = os.umask(0o077)
            try:
                super().__init__(str(self.socket_path), _DevLeadRPCHandler)
                chmod_private(self.socket_path, 0o600)
            finally:
                os.umask(old_umask)
            self._socket_bound = True
            self.comm_supervisor.start()
            if not self._is_custom_lock:
                atomic_write_text(self.pid_path, f"{os.getpid()}\n", mode=0o600)
                self._pid_written = True
        except Exception:
            self.cleanup()
            raise

    def _inc_requests(self) -> int:
        with self._count_lock:
            self._req_count += 1
            return self._req_count

    def process_request(self, request: Any, client_address: Any) -> None:
        self._executor.submit(self.process_request_thread, request, client_address)

    def _release_lock(self) -> None:
        with self._lock_release_lock:
            lock_fd = self._lock_fd
            self._lock_fd = None
        if lock_fd is None:
            return
        # Keep the default `.service.lock` inode stable across restarts to avoid
        # flock unlink races; custom socket locks are cleaned up after teardown.
        if self._is_custom_lock and os.name != "nt":
            self.lock_path.unlink(missing_ok=True)
        _release_service_lock(lock_fd)
        if self._is_custom_lock and os.name == "nt":
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    def cleanup(self) -> None:
        comm_sup = getattr(self, "comm_supervisor", None)
        if comm_sup is not None:
            try:
                comm_sup.stop()
            except Exception:
                pass
        executor = getattr(self, "_executor", None)
        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        db_pool = getattr(self, "db_pool", None)
        if db_pool is not None:
            db_pool.close_all()
        if getattr(self, "_socket_bound", False):
            try:
                self.server_close()
            except Exception:
                pass
            self.socket_path.unlink(missing_ok=True)
            self._socket_bound = False
        if getattr(self, "_pid_written", False):
            self.pid_path.unlink(missing_ok=True)
            self._pid_written = False
        self._release_lock()

    def _resolve_req_home(self, req: dict[str, Any]) -> Path:
        raw_h = req.get("home")
        if isinstance(raw_h, str) and raw_h.strip():
            return resolve_home(raw_h)
        env = req.get("env")
        if isinstance(env, dict):
            env_h = str(env.get("DEV_LEAD_HOME") or "").strip()
            if env_h:
                return resolve_home(env_h)
        return self.home

    def handle_rpc(self, req: dict[str, Any]) -> dict[str, Any]:
        self._inc_requests()
        op = str(req.get("op") or "").strip().lower()
        if op == "health":
            tr = self.comm_supervisor.transports
            bridge_published = bool(
                tr is not None and tr.http_bridge_path is not None and tr.http_bridge_path.is_file()
            )
            return {
                "ok": True,
                "pid": os.getpid(),
                "home": str(self.home),
                "socket": str(self.socket_path),
                "uptimeMs": int((time.monotonic() - self.started_at) * 1000),
                "kernelVersion": KERNEL_VERSION,
                "schemaVersion": SCHEMA_VERSION,
                "requestsServed": self._req_count,
                "comm": {
                    "onlineRuntimes": len(self.comm_supervisor.runtime_manager.registry.list_online()),
                    "httpBridgePublished": bridge_published,
                    "wecomBridgePublished": bridge_published,
                    "runtimeSocket": str(tr.runtime_sock_path) if tr is not None else "",
                    "channelSocket": str(tr.channel_sock_path) if tr is not None else "",
                },
            }
        if op == "shutdown":
            threading.Thread(target=self.shutdown, daemon=True).start()
            return {"ok": True, "stopping": True}
        if op == "hook":
            return self._op_hook(req)
        if op in ("gate", "pre_tool_use"):
            return self._op_gate(req)
        if op == "turn_guard_reset":
            return self._op_turn_guard_reset(req)
        if op == "turn_guard_status":
            return self._op_turn_guard_status(req)
        if op == "context_build":
            return self._op_context_build(req)
        if op == "policy_eval":
            return self._op_policy_eval(req)
        if op == "cli":
            return self._op_cli(req)
        if op.startswith("comm_"):
            from .message_center.rpc import COMM_RPC_OPS, handle_comm_rpc
            if op in COMM_RPC_OPS:
                return handle_comm_rpc(self.comm_supervisor, req)
        return {"ok": False, "errorCode": "INVALID_ARGS", "error": f"Unknown RPC op: {op!r}"}

    def _op_hook(self, req: dict[str, Any]) -> dict[str, Any]:
        req_home = self._resolve_req_home(req)
        raw_args = req.get("args")
        args_list = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
        env_map = req.get("env") if isinstance(req.get("env"), dict) else {}
        handler = self.hook_handler if self.hook_handler is not None else get_registered_hook_handler()

        payload: Any = None
        explicit: str | None = None
        try:
            explicit = handler.parse_cli_args(args_list) if handler is not None else parse_hook_harness_arg(args_list)
            if "stdin" in req and req["stdin"] is not None:
                stdin_val = req["stdin"]
                if isinstance(stdin_val, dict):
                    payload = stdin_val
                elif isinstance(stdin_val, str):
                    payload = json.loads(stdin_val) if stdin_val.strip() else None
                else:
                    payload = stdin_val
            elif "raw_stdin" in req and req["raw_stdin"]:
                raw_s = str(req["raw_stdin"])
                payload = json.loads(raw_s) if raw_s.strip() else None

            if not isinstance(payload, dict):
                return {"ok": True, "output": {}, "exitCode": 0}

            turn_guard_mode = str(req.get("turn_guard_mode") or env_map.get("DEV_LEAD_TURN_GUARD") or "").strip() or None
            is_pre_tool = handler._is_pre_tool_payload(payload) if handler is not None else is_core_pre_tool_payload(payload)
            if is_pre_tool:
                with self.db_pool.acquire(req_home, create_if_missing=False) as conn:
                    def _call_pre_tool() -> dict[str, Any]:
                        if handler is not None:
                            return handler.process_hook_payload(
                                payload, home=req_home, harness=explicit, conn=conn,
                                turn_tracker=self.turn_tracker, turn_guard_mode=turn_guard_mode,
                            )
                        return handle_core_hook_fallback(
                            payload, home=req_home, harness=explicit, conn=conn,
                            db_pool=self.db_pool, turn_tracker=self.turn_tracker,
                            is_pre_tool=True, turn_guard_mode=turn_guard_mode,
                        )
                    out = _call_pre_tool() if not env_map.get("CODEX_THREAD_ID") else self._run_with_env(env_map, _call_pre_tool)
            else:
                def _call_other() -> dict[str, Any]:
                    if handler is not None:
                        return handler.process_hook_payload(
                            payload, home=req_home, harness=explicit, conn=None, turn_tracker=self.turn_tracker,
                        )
                    return handle_core_hook_fallback(
                        payload, home=req_home, harness=explicit, conn=None,
                        db_pool=self.db_pool, turn_tracker=self.turn_tracker,
                        is_pre_tool=False, turn_guard_mode=turn_guard_mode,
                    )
                out = self._run_with_env(env_map, _call_other)
            return {"ok": True, "output": out if isinstance(out, dict) else {}, "exitCode": 0}
        except Exception as exc:
            is_pt = handler._is_pre_tool_payload(payload) if handler is not None else is_core_pre_tool_payload(payload)
            if is_pt:
                is_sec = handler._is_security_block_exception(exc) if handler is not None else is_core_security_exception(exc)
                if is_sec:
                    deny_out = (
                        handler._format_pre_tool_deny_fallback(str(exc), payload=payload, harness=explicit)
                        if handler is not None
                        else format_core_pre_tool_output(explicit or DEFAULT_HARNESS, "DENY", str(exc))
                    )
                    return {"ok": True, "output": deny_out, "exitCode": 0}
                strict = str(env_map.get("DEV_LEAD_GATE_STRICT") or os.environ.get("DEV_LEAD_GATE_STRICT") or "").strip()
                if strict == "1":
                    reason = f"PreToolUse 安全检查异常（DEV_LEAD_GATE_STRICT=1 严格模式已拦截）：{exc}"
                    deny_out = (
                        handler._format_pre_tool_deny_fallback(reason, payload=payload, harness=explicit)
                        if handler is not None
                        else format_core_pre_tool_output(explicit or DEFAULT_HARNESS, "DENY", reason)
                    )
                    return {"ok": True, "output": deny_out, "exitCode": 0}
            return {"ok": True, "output": {}, "exitCode": 0}

    def _run_with_env(self, env_map: dict[str, Any], fn: Any) -> Any:
        _ALLOWED_ENV = (
            "DEV_LEAD_STYLE", "DEV_LEAD_TOKEN_WARN", "DEV_LEAD_TOKEN_HANDOFF", "DEV_LEAD_SKILL_DIR",
            "DEV_LEAD_GATE_STRICT", "DEV_LEAD_CONTEXT_BUDGET", "DEV_LEAD_HOST_ID", "CODEX_THREAD_ID",
        )
        overlay = {str(k): str(v) for k, v in env_map.items() if k in _ALLOWED_ENV and v is not None}
        if not overlay:
            return fn()
        with self._env_lock:
            saved = {k: os.environ.get(k) for k in overlay}
            try:
                os.environ.update(overlay)
                return fn()
            finally:
                for k, old_v in saved.items():
                    if old_v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = old_v

    def _op_gate(self, req: dict[str, Any]) -> dict[str, Any]:
        req_home = self._resolve_req_home(req)
        env_map = req.get("env") if isinstance(req.get("env"), dict) else {}
        turn_key = str(req["turn_key"]) if req.get("turn_key") is not None else None
        is_review = bool(req["is_review_turn"]) if "is_review_turn" in req and req["is_review_turn"] is not None else None
        turn_guard_mode = str(req.get("turn_guard_mode") or env_map.get("DEV_LEAD_TURN_GUARD") or "").strip() or None

        with self.db_pool.acquire(req_home, create_if_missing=False) as conn:
            res = evaluate_pre_tool_use(
                req_home,
                str(req.get("session_id") or ""),
                str(req.get("harness") or DEFAULT_HARNESS),
                str(req.get("tool_name") or ""),
                req.get("tool_input"),
                conn=conn,
                cwd=str(req.get("cwd") or ""),
                turn_tracker=self.turn_tracker,
                turn_key=turn_key,
                is_review_turn=is_review,
                turn_guard_mode=turn_guard_mode,
            )
        return {"ok": True, "result": res}

    def _op_turn_guard_reset(self, req: dict[str, Any]) -> dict[str, Any]:
        lead_name = str(req.get("lead_name") or req.get("lead") or "").strip()
        session_id = str(req.get("session_id") or "").strip()
        if not session_id:
            return {"ok": False, "errorCode": "INVALID_ARGS", "error": "session_id is required"}
        if self.turn_tracker is None:
            return {"ok": True, "result": {"enabled": False, "lead_name": lead_name, "session_id": session_id}}
        turn_key = str(req.get("turn_key") or "")
        is_review_turn = bool(req.get("is_review_turn", False))
        snap = self.turn_tracker.reset_turn(lead_name, session_id, turn_key, is_review_turn=is_review_turn)
        return {"ok": True, "result": snap}

    def _op_turn_guard_status(self, req: dict[str, Any]) -> dict[str, Any]:
        lead_name = str(req.get("lead_name") or req.get("lead") or "").strip()
        session_id = str(req.get("session_id") or "").strip()
        if self.turn_tracker is None:
            return {"ok": True, "result": {"enabled": False, "trackedSessions": 0, "mode": "off"}}
        if not session_id:
            return {
                "ok": True,
                "result": {"trackedSessions": len(self.turn_tracker), "mode": self.turn_tracker._mode()},
            }
        snap = self.turn_tracker.snapshot(lead_name, session_id)
        return {"ok": True, "result": snap}

    def _op_context_build(self, req: dict[str, Any]) -> dict[str, Any]:
        req_home = self._resolve_req_home(req)
        lead_name = str(req.get("lead_name") or req.get("lead") or "").strip()
        if not lead_name:
            return {"ok": False, "errorCode": "INVALID_ARGS", "error": "lead_name is required"}
        with self.db_pool.acquire(req_home, create_if_missing=True) as conn:
            assert conn is not None
            res = build_recovery_context(
                conn,
                req_home,
                lead_name=lead_name,
                session_id=str(req.get("session_id") or ""),
                cwd=str(req.get("cwd") or ""),
                purpose=str(req.get("purpose") or "recovery"),
                token_budget=int(req.get("token_budget") or req.get("budget") or DEFAULT_TOKEN_BUDGET),
                query=str(req.get("query") or ""),
                memory_budget=int(req.get("memory_budget") or 500),
            )
        return {"ok": True, "result": res}

    def _op_policy_eval(self, req: dict[str, Any]) -> dict[str, Any]:
        req_home = self._resolve_req_home(req)
        raw_paths = req.get("target_paths") or ()
        paths = tuple(str(p) for p in raw_paths) if isinstance(raw_paths, (list, tuple)) else ()
        with self.db_pool.acquire(req_home, create_if_missing=False) as conn:
            res = evaluate_policy(
                conn,
                req_home,
                action=str(req.get("action") or ""),
                project_id=str(req.get("project_id") or ""),
                lead_name=str(req.get("lead_name") or req.get("lead") or ""),
                host_id=str(req.get("host_id") or ""),
                resource_id=str(req.get("resource_id") or ""),
                tool_name=str(req.get("tool_name") or ""),
                command=str(req.get("command") or ""),
                target_paths=paths,
                session_id=str(req.get("session_id") or ""),
                cwd=str(req.get("cwd") or ""),
            )
        return {"ok": True, "result": res}

    def _op_cli(self, req: dict[str, Any]) -> dict[str, Any]:
        req_home = self._resolve_req_home(req)
        raw_args = req.get("args")
        if not isinstance(raw_args, list) or not raw_args:
            return {"ok": False, "errorCode": "INVALID_ARGS", "error": "cli op requires non-empty args list"}
        argv = [str(a) for a in raw_args]
        try:
            parsed = self._cli_parser.parse_args(argv)
            eff_home = resolve_home(getattr(parsed, "home", None)) if getattr(parsed, "home", None) else req_home
            if parsed.subcmd == "x":
                from .cli_plugin_handlers import handle_plugin_extension_command
                result = handle_plugin_extension_command(eff_home, parsed)
            elif parsed.subcmd in ("comm", "dispatch", "handoff"):
                sup = self.comm_supervisor if eff_home == self.home else None
                caller_env = req.get("env") if isinstance(req.get("env"), dict) else {}
                if parsed.subcmd == "comm":
                    from .message_center.channel_cli_helpers import handle_comm_cli_with_context
                    result = handle_comm_cli_with_context(eff_home, parsed, supervisor=sup, env=caller_env)
                else:
                    from .message_center.task_dispatch import handle_task_dispatch_cli
                    result = handle_task_dispatch_cli(eff_home, parsed, supervisor=sup, env=caller_env)
            else:
                result = self._cli_dispatch(eff_home, parsed)
            return {"ok": True, "result": result}
        except SystemExit as exc:
            return {"ok": False, "errorCode": "INVALID_ARGS", "error": f"Invalid CLI arguments (exit {exc.code})"}
        except Exception as exc:
            err_payload: dict[str, Any] = {
                "ok": False,
                "errorCode": classify_error_code(exc),
                "error": str(exc),
            }
            details = getattr(exc, "details", None)
            if isinstance(details, dict) and details:
                err_payload["details"] = details
            return err_payload


class _DevLeadRPCHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw_line = self.rfile.readline(MAX_REQUEST_BYTES + 1)
        if not raw_line:
            return
        if len(raw_line) > MAX_REQUEST_BYTES:
            resp: dict[str, Any] = {"ok": False, "errorCode": "INVALID_ARGS", "error": "Request exceeds 4 MiB limit"}
        else:
            try:
                req = json.loads(raw_line.decode("utf-8", errors="replace"))
                if not isinstance(req, dict):
                    resp = {"ok": False, "errorCode": "INVALID_ARGS", "error": "Request must be a JSON object"}
                else:
                    resp = self.server.handle_rpc(req)  # type: ignore[attr-defined]
            except Exception as exc:
                resp = {"ok": False, "errorCode": classify_error_code(exc), "error": str(exc)}
                details = getattr(exc, "details", None)
                if isinstance(details, dict) and details:
                    resp["details"] = details
        encoded = (json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self.wfile.write(encoded)
            self.wfile.flush()
        except OSError:
            pass


def serve_forever(
    home: str | Path,
    *,
    socket_path: str | Path | None = None,
    enable_comm_transports: bool | None = None,
    enable_wecom_http: bool | None = None,
) -> int:
    """Start the UDS control plane server in the foreground with graceful SIGINT/SIGTERM handling."""
    server = DevLeadServiceServer(
        home,
        socket_path=socket_path,
        enable_comm_transports=enable_comm_transports,
        enable_wecom_http=enable_wecom_http,
    )
    stopping = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _on_signal)
            except (OSError, ValueError):
                pass

    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.cleanup()
    return 0


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="python3 -m runtime.service", description="dev-lead local UDS control plane")
    parser.add_argument("--home", default=None, help="Override DEV_LEAD_HOME directory.")
    parser.add_argument("--socket", default=None, help="Override Unix domain socket path.")
    parser.add_argument("--no-wecom-http", action="store_true", help="Disable loopback WeCom HTTP inbound listener.")
    parser.add_argument("--no-comm-transports", action="store_true", help="Disable Message Center UDS/HTTP listeners.")
    args = parser.parse_args(argv)
    home = resolve_home(args.home)
    try:
        return serve_forever(
            home,
            socket_path=args.socket,
            enable_comm_transports=False if args.no_comm_transports else None,
            enable_wecom_http=False if args.no_wecom_http else None,
        )
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr, flush=True)
        return 1


__all__ = [
    "DevLeadServiceServer",
    "LOCK_FILENAME",
    "PID_FILENAME",
    "SOCKET_FILENAME",
    "get_registered_hook_handler",
    "lock_path_for",
    "pid_path_for",
    "query_service_status",
    "register_hook_handler",
    "send_service_request",
    "serve_forever",
    "socket_path_for",
    "stop_service",
]


if __name__ == "__main__":
    raise SystemExit(main())
