"""Isolated single-loop asyncio transport server for Message Center.

Runs in one dedicated background thread hosting up to three isolated listeners:
  1. `dev-lead-runtime.sock` — bidirectional JSON-Lines UDS for RuntimeDriver reverse registration & invoke
  2. `dev-lead-channel.sock` — bidirectional JSON-Lines UDS for authenticated external Channel Gateways
  3. Optional `127.0.0.1:0` loopback HTTP Channel Bridge declared by channel plugin manifests
     (`contributes.channels[*].httpBridge`), atomically publishing a `0600` `<home>/<bridgeFilename>`
     descriptor and cleaning it up on exit after verifying `pid+token`.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import socket
import struct
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from core.errors import KernelError
from runtime.drivers.base import InvocationRequest, SessionRef, SessionState, SubmissionReceipt
from core.utils import atomic_write_text, chmod_private, jdumps, now_ms, resolve_home

from .center import MessageCenter
from .http_bridge import (
    HttpChannelBridgeConfig,
    discover_http_channel_bridges,
    is_safe_bridge_filename,
    resolve_default_http_bridge,
)
from .inbound_context import extract_inbound_trigger, normalize_inbound_quote, sanitize_conversation_label, sanitize_sender_name
from .models import (
    ERR_FORBIDDEN_ACTOR, ERR_INVALID_MESSAGE, ERR_PAYLOAD_TOO_LARGE, ERR_UNAUTHORIZED, MAX_FRAME_BYTES,
    ActorContext, InboundEvent, extract_is_owner_flag, normalize_chat_type, normalize_inbound_attachments,
    sanitize_inbound_id,
)
from .store import get_channel

RUNTIME_SOCK_FILENAME = "dev-lead-runtime.sock"
CHANNEL_SOCK_FILENAME = "dev-lead-channel.sock"

_LOOPBACK_ADDRS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
_MAX_CONNECTIONS = 64
_MAX_PENDING_PER_CONN = 32
_HTTP_READ_TIMEOUT_S = 10.0


def _verify_unix_peer_uid(sock: socket.socket | None) -> bool:
    """Verify UDS peer belongs to the current OS UID (macOS LOCAL_PEERCRED / Linux SO_PEERCRED)."""
    if sock is None:
        return False
    my_uid = os.getuid()
    try:
        if sys.platform == "darwin":
            # SOL_LOCAL = 0, LOCAL_PEERCRED = 0x001; struct xucred starts with (cr_version:u32, cr_uid:u32)
            raw = sock.getsockopt(0, 0x001, 76)
            if len(raw) >= 8:
                _, peer_uid = struct.unpack("II", raw[:8])
                return int(peer_uid) == my_uid
            return False
        if hasattr(socket, "SO_PEERCRED"):
            # Linux struct ucred: (pid:i32, uid:u32, gid:u32)
            raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if len(raw) >= 12:
                _, peer_uid, _ = struct.unpack("iII", raw[:12])
                return int(peer_uid) == my_uid
            return False
    except OSError:
        return False
    return True


def _redact_token(msg: str, *secrets_to_hide: str) -> str:
    out = str(msg or "")
    for sec in secrets_to_hide:
        if sec and sec in out:
            out = out.replace(sec, "[REDACTED]")
    return out


class _RuntimeConnSession:
    """Tracks one live bidirectional `dev-lead-runtime.sock` connection."""

    def __init__(self, writer: asyncio.StreamWriter, loop: asyncio.AbstractEventLoop) -> None:
        self.writer = writer
        self.loop = loop
        self.write_lock = asyncio.Lock()
        self.runtime_id: str | None = None
        self.runtime_epoch: int = 0
        self.pending: dict[str, asyncio.Future[dict[str, Any]]] = {}

    async def send_frame(self, payload: dict[str, Any]) -> None:
        raw = (jdumps(payload) + "\n").encode("utf-8")
        if len(raw) > MAX_FRAME_BYTES:
            raise ValueError("Outbound frame exceeds 1 MiB limit")
        async with self.write_lock:
            self.writer.write(raw)
            await self.writer.drain()

    async def request_response(self, frame: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        req_id = str(frame.get("requestId") or f"rreq-{uuid.uuid4().hex[:10]}")
        frame["requestId"] = req_id
        if len(self.pending) >= _MAX_PENDING_PER_CONN:
            raise RuntimeError("Too many pending requests on runtime connection")
        fut: asyncio.Future[dict[str, Any]] = self.loop.create_future()
        self.pending[req_id] = fut
        try:
            await self.send_frame(frame)
            return await asyncio.wait_for(fut, timeout=timeout_s)
        finally:
            self.pending.pop(req_id, None)

    def resolve_pending(self, req_id: str, frame: dict[str, Any]) -> bool:
        fut = self.pending.get(req_id)
        if fut is not None and not fut.done():
            fut.set_result(frame)
            return True
        return False

    def fail_all_pending(self, reason: str) -> None:
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError(reason))
        self.pending.clear()


class MessageCenterTransportServer:
    """Dedicated asyncio background server hosting Runtime UDS, Channel UDS, and optional HTTP Channel Bridge."""

    def __init__(
        self, home: str | Path, center: MessageCenter, *, runtime_sock_path: str | Path | None = None,
        channel_sock_path: str | Path | None = None, runtime_token: str = "",
        channel_tokens: dict[str, str] | None = None,
        enable_http_bridge: bool | None = None,
        http_bridge: HttpChannelBridgeConfig | None = None,
        http_bridge_channel_id: str | None = None,
        allowed_http_bridge_channel_ids: tuple[str, ...] | set[str] | None = None,
        http_bridge_path: str | Path | None = None,
        enable_wecom_http: bool | None = None,
        wecom_channel_id: str | None = None,
        allowed_wecom_channel_ids: tuple[str, ...] | set[str] | None = None,
        wecom_bridge_path: str | Path | None = None,
        max_workers: int = 4,
    ) -> None:
        self.home, self.center = resolve_home(home), center
        self.runtime_sock_path = Path(runtime_sock_path) if runtime_sock_path else (self.home / RUNTIME_SOCK_FILENAME)
        self.channel_sock_path = Path(channel_sock_path) if channel_sock_path else (self.home / CHANNEL_SOCK_FILENAME)
        self._runtime_token = str(runtime_token or "").strip()
        self._channel_tokens = {str(k).strip(): str(v).strip() for k, v in (channel_tokens or {}).items() if str(k).strip() and str(v).strip()}
        self._token_lock = threading.RLock()

        eff_enable = enable_http_bridge if enable_http_bridge is not None else bool(enable_wecom_http)
        self.http_bridge: HttpChannelBridgeConfig | None = (
            http_bridge if http_bridge is not None else resolve_default_http_bridge(self.home)
        )
        self.enable_http_bridge = bool(eff_enable and self.http_bridge is not None)
        self.enable_wecom_http = self.enable_http_bridge
        explicit_cid = http_bridge_channel_id if http_bridge_channel_id is not None else wecom_channel_id
        default_cid = self.http_bridge.default_channel_id if self.http_bridge is not None else ""
        self.http_bridge_channel_id = str(explicit_cid or default_cid).strip()
        raw_allowed = allowed_http_bridge_channel_ids if allowed_http_bridge_channel_ids is not None else allowed_wecom_channel_ids
        self._allowed_http_bridge_channels = (
            frozenset(str(c).strip() for c in raw_allowed if str(c).strip())
            if raw_allowed is not None else None
        )
        raw_bpath = http_bridge_path if http_bridge_path is not None else wecom_bridge_path
        if raw_bpath is not None:
            self.http_bridge_path: Path | None = Path(raw_bpath)
        elif self.http_bridge is not None:
            self.http_bridge_path = self.http_bridge.resolve_bridge_path(self.home)
        else:
            self.http_bridge_path = None
        self._max_workers = max(1, min(int(max_workers or 4), 32))
        self._http_bridge_token, self._http_bridge_url, self._http_bridge_port = "", "", 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._servers: list[asyncio.AbstractServer] = []
        self._active_conns: set[asyncio.StreamWriter] = set()
        self._ready_evt = threading.Event()
        self._start_error: BaseException | None = None
        self._stopped = False

    @property
    def http_bridge_url(self) -> str:
        return self._http_bridge_url

    @property
    def http_bridge_port(self) -> int:
        return self._http_bridge_port

    @property
    def wecom_url(self) -> str:
        return self._http_bridge_url

    @property
    def wecom_port(self) -> int:
        return self._http_bridge_port

    @property
    def wecom_bridge_path(self) -> Path | None:
        return self.http_bridge_path

    def issue_channel_token(self, channel_id: str, token: str | None = None) -> str:
        cid = str(channel_id or "").strip()
        tok = str(token or "").strip() or secrets.token_hex(32)
        with self._token_lock:
            self._channel_tokens[cid] = tok
        return tok

    def start(self, *, timeout_s: float = 5.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self.home.mkdir(parents=True, exist_ok=True)
        self._stopped = False
        self._ready_evt.clear()
        self._start_error = None
        self._executor = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="dev-lead-mc-io")
        self._thread = threading.Thread(target=self._run_loop_thread, name="dev-lead-mc-loop", daemon=True)
        self._thread.start()
        if not self._ready_evt.wait(timeout=timeout_s):
            self.stop()
            raise TimeoutError("MessageCenterTransportServer failed to start within timeout")
        if self._start_error is not None:
            err = self._start_error
            self.stop()
            raise RuntimeError(f"MessageCenterTransportServer failed to start: {err}") from err

    def stop(self, *, timeout_s: float = 5.0) -> None:
        if self._stopped and self._thread is None:
            return
        self._stopped = True
        loop = self._loop
        if loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._async_shutdown(), loop)
            try:
                fut.result(timeout=timeout_s)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._executor = None
        self._cleanup_http_bridge_file()
        for sock_path in (self.runtime_sock_path, self.channel_sock_path):
            try:
                if sock_path.exists():
                    sock_path.unlink()
            except OSError:
                pass

    def __enter__(self) -> "MessageCenterTransportServer":
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def _run_loop_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._async_startup())
        except BaseException as exc:
            self._start_error = exc
            self._ready_evt.set()
            loop.close()
            self._loop = None
            return
        self._ready_evt.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()
            self._loop = None

    async def _async_startup(self) -> None:
        for sock_path in (self.runtime_sock_path, self.channel_sock_path):
            sock_path.parent.mkdir(parents=True, exist_ok=True)
            if sock_path.exists():
                sock_path.unlink()

        rt_srv = await asyncio.start_unix_server(
            self._handle_runtime_client,
            path=str(self.runtime_sock_path),
            limit=MAX_FRAME_BYTES + 4096,
        )
        chmod_private(self.runtime_sock_path, 0o600)
        self._servers.append(rt_srv)

        ch_srv = await asyncio.start_unix_server(
            self._handle_channel_client,
            path=str(self.channel_sock_path),
            limit=MAX_FRAME_BYTES + 4096,
        )
        chmod_private(self.channel_sock_path, 0o600)
        self._servers.append(ch_srv)

        if self.enable_http_bridge and self.http_bridge is not None:
            http_srv = await asyncio.start_server(
                self._handle_http_bridge_client,
                host="127.0.0.1",
                port=0,
                limit=MAX_FRAME_BYTES + 8192,
            )
            self._servers.append(http_srv)
            sock_info = http_srv.sockets[0].getsockname()
            self._http_bridge_port = int(sock_info[1])
            self._http_bridge_token = secrets.token_hex(32)
            self._http_bridge_url = f"http://127.0.0.1:{self._http_bridge_port}{self.http_bridge.inbound_path}"
            self._publish_http_bridge_file()

    async def _async_shutdown(self) -> None:
        for srv in list(self._servers):
            srv.close()
            try:
                await srv.wait_closed()
            except Exception:
                pass
        self._servers.clear()
        for writer in list(self._active_conns):
            try:
                writer.close()
            except Exception:
                pass
        self._active_conns.clear()

    def _publish_http_bridge_file(self) -> None:
        if self.http_bridge_path is None:
            return
        doc = {
            "url": self._http_bridge_url,
            "token": self._http_bridge_token,
            "pid": os.getpid(),
            "updated_at_ms": now_ms(),
        }
        atomic_write_text(self.http_bridge_path, jdumps(doc) + "\n", mode=0o600)

    def _cleanup_http_bridge_file(self) -> None:
        if not self.enable_http_bridge or not self._http_bridge_token or self.http_bridge_path is None:
            return
        try:
            if not self.http_bridge_path.is_file():
                return
            raw = self.http_bridge_path.read_text(encoding="utf-8")
            doc = json.loads(raw)
            if not isinstance(doc, dict):
                return
            file_pid = int(doc.get("pid") or -1)
            file_tok = str(doc.get("token") or "")
            if file_pid == os.getpid() and hmac.compare_digest(file_tok, self._http_bridge_token):
                self.http_bridge_path.unlink(missing_ok=True)
        except Exception:
            pass

    async def _run_blocking(self, fn: Any, *args: Any) -> Any:
        assert self._loop is not None
        return await self._loop.run_in_executor(self._executor, fn, *args)

    # -----------------------------------------------------------------------
    # 1. `dev-lead-runtime.sock` Bidirectional JSON-Lines Protocol (T15-2 aligned)
    # -----------------------------------------------------------------------

    async def _read_json_line(self, reader: asyncio.StreamReader) -> tuple[dict[str, Any] | None, str]:
        try:
            raw = await reader.readline()
        except ValueError:
            return None, ERR_PAYLOAD_TOO_LARGE
        if not raw:
            return None, "EOF"
        if len(raw) > MAX_FRAME_BYTES:
            return None, ERR_PAYLOAD_TOO_LARGE
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, "INVALID_JSON"
        if not isinstance(obj, dict):
            return None, "INVALID_FRAME"
        return obj, ""

    def _make_runtime_transport_hooks(self, conn: _RuntimeConnSession):
        def _invoke(req: InvocationRequest) -> SubmissionReceipt:
            loop = self._loop
            if loop is None or not loop.is_running():
                return SubmissionReceipt(ok=False, state="queued", error_code="TRANSPORT_STOPPED")
            frame: dict[str, Any] = {
                "v": 1,
                "op": "runtime.invoke",
                "requestId": f"invreq-{uuid.uuid4().hex[:10]}",
                "invocationId": req.invocation_id,
                "sessionId": req.session_id,
                "prompt": req.prompt,
                "timeoutMs": int(req.timeout_ms),
            }
            # Omit `projectId` when unspecified so host `driver.mjs` resolves it per session instead of clearing ANTIGRAVITY_PROJECT_ID.
            if req.project_id:
                frame["projectId"] = req.project_id
            timeout_s = max(1.0, float(req.timeout_ms or 30_000) / 1000.0)
            fut = asyncio.run_coroutine_threadsafe(conn.request_response(frame, timeout_s=timeout_s), loop)
            ack = fut.result(timeout=timeout_s + 1.0)
            if ack.get("ok") and ack.get("accepted"):
                return SubmissionReceipt(
                    ok=True,
                    state="accepted",
                    runtime_id=conn.runtime_id or "",
                    runtime_epoch=conn.runtime_epoch,
                    host_turn_id=str(ack.get("hostTurnId") or ""),
                )
            return SubmissionReceipt(
                ok=False,
                state="retry_wait",
                runtime_id=conn.runtime_id or "",
                runtime_epoch=conn.runtime_epoch,
                error_code="RUNTIME_REJECTED",
                error=str(ack.get("error") or "Runtime rejected invocation"),
            )

        def _inspect(session: SessionRef) -> SessionState:
            loop = self._loop
            if loop is None or not loop.is_running():
                return SessionState(session_id=session.session_id, state="unreachable")
            frame = {
                "v": 1,
                "op": "runtime.inspect",
                "requestId": f"insp-{uuid.uuid4().hex[:10]}",
                "sessionId": session.session_id,
            }
            fut = asyncio.run_coroutine_threadsafe(conn.request_response(frame, timeout_s=5.0), loop)
            ack = fut.result(timeout=6.0)
            return SessionState(
                session_id=session.session_id,
                state=str(ack.get("state") or "unknown") if ack.get("ok") else "unreachable",
                project_id=session.project_id,
                runtime_id=conn.runtime_id or "",
            )

        return _invoke, _inspect

    async def _handle_runtime_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self._active_conns) >= _MAX_CONNECTIONS:
            writer.close()
            return
        raw_sock = writer.get_extra_info("socket")
        if not _verify_unix_peer_uid(raw_sock):
            writer.close()
            return

        assert self._loop is not None
        self._active_conns.add(writer)
        conn = _RuntimeConnSession(writer, self._loop)
        try:
            while True:
                frame, err = await self._read_json_line(reader)
                if err == "EOF":
                    break
                if err or frame is None:
                    await conn.send_frame({"v": 1, "ok": False, "errorCode": err or "INVALID_FRAME"})
                    if err == ERR_PAYLOAD_TOO_LARGE:
                        break
                    continue

                if frame.get("v") != 1:
                    await conn.send_frame({"v": 1, "ok": False, "errorCode": "UNSUPPORTED_VERSION"})
                    continue

                op = str(frame.get("op") or "").strip()
                req_id = str(frame.get("requestId") or "")

                if op in ("runtime.invoke.ack", "runtime.inspect.ack"):
                    if req_id:
                        conn.resolve_pending(req_id, frame)
                    continue

                if op == "runtime.register":
                    if self._runtime_token:
                        provided = str(frame.get("token") or "")
                        if not hmac.compare_digest(provided, self._runtime_token):
                            await conn.send_frame(
                                {"v": 1, "ok": False, "op": "runtime.register.ack", "requestId": req_id, "errorCode": ERR_UNAUTHORIZED, "error": "Unauthorized runtime token"}
                            )
                            break
                    rt_info = frame.get("runtime") if isinstance(frame.get("runtime"), dict) else {}
                    harness = str(rt_info.get("harness") or "").strip()
                    if not harness:
                        await conn.send_frame(
                            {"v": 1, "ok": False, "op": "runtime.register.ack", "requestId": req_id, "errorCode": "INVALID_ARGS", "error": "Missing runtime.harness"}
                        )
                        continue
                    try:
                        rt_pid = int(rt_info.get("pid") or 0)
                        rt_max_conc = int(rt_info.get("maxConcurrency") or 4)
                    except (TypeError, ValueError):
                        await conn.send_frame(
                            {"v": 1, "ok": False, "op": "runtime.register.ack", "requestId": req_id, "errorCode": "INVALID_FRAME", "error": "Invalid numeric runtime field"}
                        )
                        continue
                    invoke_fn, inspect_fn = self._make_runtime_transport_hooks(conn)
                    reg = await self._run_blocking(
                        lambda: self.center.runtime_manager.registry.register(
                            harness=harness, boot_id=str(rt_info.get("bootId") or ""), window_id=str(rt_info.get("windowId") or ""),
                            pid=rt_pid, project_ids=list(rt_info.get("projectIds") or ()),
                            capabilities=list(rt_info.get("capabilities") or ()), max_concurrency=rt_max_conc,
                            transport_invoke=invoke_fn, transport_inspect=inspect_fn,
                        )
                    )
                    conn.runtime_id, conn.runtime_epoch = reg.runtime_id, reg.runtime_epoch
                    await conn.send_frame({
                        "v": 1, "ok": True, "op": "runtime.register.ack", "requestId": req_id,
                        "runtimeId": reg.runtime_id, "runtimeEpoch": reg.runtime_epoch,
                        "heartbeatIntervalMs": reg.heartbeat_interval_ms, "leaseTtlMs": reg.lease_ttl_ms,
                    })
                    continue

                # All subsequent operations require an already-registered connection & exact runtimeId+epoch.
                if not conn.runtime_id:
                    await conn.send_frame({"v": 1, "ok": False, "errorCode": ERR_UNAUTHORIZED})
                    continue

                if op == "runtime.sessions":
                    rid = str(frame.get("runtimeId") or "")
                    try:
                        epoch = int(frame.get("runtimeEpoch") or 0)
                    except (TypeError, ValueError):
                        await conn.send_frame({"v": 1, "ok": False, "errorCode": "INVALID_FRAME", "error": "Invalid runtimeEpoch"})
                        continue
                    if rid != conn.runtime_id or epoch != conn.runtime_epoch:
                        await conn.send_frame({"v": 1, "ok": False, "errorCode": ERR_UNAUTHORIZED, "error": "Runtime epoch mismatch"})
                        continue
                    sessions = frame.get("sessions") if isinstance(frame.get("sessions"), list) else []
                    await self._run_blocking(
                        lambda: self.center.runtime_manager.registry.update_sessions(rid, epoch, sessions)
                    )
                    if req_id:
                        await conn.send_frame({"v": 1, "ok": True, "op": "runtime.sessions.ack", "requestId": req_id})
                    continue

                if op == "runtime.heartbeat":
                    rid = str(frame.get("runtimeId") or "")
                    try:
                        epoch = int(frame.get("runtimeEpoch") or 0)
                    except (TypeError, ValueError):
                        await conn.send_frame({"v": 1, "ok": False, "op": "runtime.heartbeat.ack", "errorCode": "INVALID_FRAME", "error": "Invalid runtimeEpoch"})
                        continue
                    if rid != conn.runtime_id or epoch != conn.runtime_epoch:
                        await conn.send_frame({"v": 1, "ok": False, "op": "runtime.heartbeat.ack", "errorCode": ERR_UNAUTHORIZED, "error": "Runtime epoch mismatch"})
                        continue
                    ok = self.center.runtime_manager.registry.heartbeat(rid, epoch)
                    await conn.send_frame({"v": 1, "ok": bool(ok), "op": "runtime.heartbeat.ack"})
                    continue

                await conn.send_frame({"v": 1, "ok": False, "requestId": req_id, "errorCode": "UNKNOWN_OP"})
        except Exception:
            pass
        finally:
            conn.fail_all_pending("Runtime UDS disconnected")
            if conn.runtime_id:
                rid, epoch = conn.runtime_id, conn.runtime_epoch
                try:
                    await self._run_blocking(lambda: self.center.runtime_manager.registry.unregister(rid, epoch))
                except Exception:
                    pass
            self._active_conns.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # 2. `dev-lead-channel.sock` Authenticated Channel Gateway UDS
    # -----------------------------------------------------------------------

    async def _handle_channel_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self._active_conns) >= _MAX_CONNECTIONS:
            writer.close()
            return
        if not _verify_unix_peer_uid(writer.get_extra_info("socket")):
            writer.close()
            return

        assert self._loop is not None
        self._active_conns.add(writer)
        conn = _RuntimeConnSession(writer, self._loop)
        authed_channel_id: str | None = None
        try:
            while True:
                frame, err = await self._read_json_line(reader)
                if err == "EOF":
                    break
                if err or frame is None:
                    await conn.send_frame({"v": 1, "ok": False, "errorCode": err or "INVALID_FRAME"})
                    if err == ERR_PAYLOAD_TOO_LARGE:
                        break
                    continue

                op = str(frame.get("op") or "").strip()
                req_id = str(frame.get("requestId") or "")

                if op == "channel.register":
                    cid = str(frame.get("channelId") or "").strip()
                    tok = str(frame.get("token") or "")
                    with self._token_lock:
                        expected = self._channel_tokens.get(cid, "")
                    if not cid or not expected or not hmac.compare_digest(tok, expected):
                        await conn.send_frame(
                            {"v": 1, "ok": False, "op": "channel.register.ack", "requestId": req_id, "errorCode": ERR_UNAUTHORIZED}
                        )
                        break
                    authed_channel_id = cid
                    await conn.send_frame({"v": 1, "ok": True, "op": "channel.register.ack", "requestId": req_id, "channelId": cid})
                    continue

                if not authed_channel_id:
                    await conn.send_frame({"v": 1, "ok": False, "requestId": req_id, "errorCode": ERR_UNAUTHORIZED})
                    break

                if op == "channel.heartbeat":
                    await conn.send_frame({"v": 1, "ok": True, "op": "channel.heartbeat.ack", "requestId": req_id})
                    continue

                if op == "channel.ingest":
                    req_cid = str(frame.get("channelId") or authed_channel_id).strip()
                    if req_cid != authed_channel_id:
                        await conn.send_frame({"v": 1, "ok": False, "requestId": req_id, "errorCode": ERR_UNAUTHORIZED})
                        continue
                    ev = frame.get("event") if isinstance(frame.get("event"), dict) else {}
                    content = ev.get("content") if isinstance(ev.get("content"), dict) else {}
                    ev_meta = dict(ev.get("metadata")) if isinstance(ev.get("metadata"), dict) else {}
                    if "op" in ev and "op" not in ev_meta:
                        ev_meta["op"] = ev.get("op")
                    try:
                        ev_sender = sanitize_inbound_id(ev.get("senderId") if "senderId" in ev else ev.get("from_userid"), field="senderId")
                        ev_conv_explicit = sanitize_inbound_id(ev.get("conversationId"), field="conversationId")
                        ev_chatid = sanitize_inbound_id(ev.get("chatId") if "chatId" in ev else ev.get("chatid"), field="chatId")
                        ev_conv_type = normalize_chat_type(ev.get("conversationType"), field="conversationType")
                        ev_chat_type = normalize_chat_type(ev.get("chatType") if "chatType" in ev else ev.get("chattype"), field="chatType")
                        if ev_conv_type and ev_chat_type and (ev_conv_type == "group") != (ev_chat_type == "group"):
                            raise KernelError(ERR_INVALID_MESSAGE, "Conflicting chatType and conversationType.")
                        meta_chat_type = normalize_chat_type(ev_meta.get("chattype") if "chattype" in ev_meta else ev_meta.get("chatType"), field="chattype")
                        eff_explicit_type = ev_chat_type or ev_conv_type
                        if meta_chat_type and eff_explicit_type and (meta_chat_type == "group") != (eff_explicit_type == "group"):
                            raise KernelError(ERR_INVALID_MESSAGE, "Conflicting metadata chattype and conversationType.")
                        eff_conv_type = ev_chat_type or ev_conv_type or ("group" if (ev_chatid and ev_chatid != ev_sender) else "direct")
                        if ev_chat_type:
                            ev_meta["chattype"] = ev_chat_type
                        if ev_chatid and "chatid" not in ev_meta:
                            ev_meta["chatid"] = ev_chatid
                        ev_is_owner = extract_is_owner_flag(ev, ev_meta)
                        raw_att = ev.get("attachments") if "attachments" in ev else (content.get("attachments") if "attachments" in content else ev_meta.get("attachments"))
                        ev_attachments = normalize_inbound_attachments(raw_att)
                        ev_meta["is_owner"] = ev_is_owner
                        ev_meta.pop("isOwner", None)
                        if ev_sender:
                            ev_meta["from_userid"] = ev_sender
                        if ev_attachments:
                            ev_meta["attachments"] = ev_attachments
                        else:
                            ev_meta.pop("attachments", None)
                        raw_quote = ev.get("quote") if "quote" in ev else (content.get("quote") if "quote" in content else ev_meta.get("quote"))
                        raw_label = ev.get("conversationLabel") if "conversationLabel" in ev else (ev.get("conversation_label") if "conversation_label" in ev else (ev_meta.get("conversationLabel") or ev_meta.get("conversation_label")))
                        raw_sender_name = ev.get("senderName") if "senderName" in ev else (ev.get("sender_name") if "sender_name" in ev else (ev_meta.get("senderName") or ev_meta.get("sender_name")))
                        ev_trigger, ev_is_mention = extract_inbound_trigger(ev, ev_meta)
                        top_q_atts = [a for a in ev_attachments if a.get("from_quote") is True]
                        inbound = InboundEvent(
                            channel_id=authed_channel_id, external_message_id=sanitize_inbound_id(ev.get("externalMessageId"), field="externalMessageId"),
                            conversation_id=ev_conv_explicit or ev_chatid or ev_sender, sender_id=ev_sender,
                            text=str(content.get("text") if "text" in content else ev.get("text") or ""),
                            sender_type=str(ev.get("senderType") or "human"), conversation_type=eff_conv_type,
                            external_thread_id=sanitize_inbound_id(ev.get("externalThreadId"), field="externalThreadId") or None,
                            reply_to_external_id=sanitize_inbound_id(ev.get("replyToExternalId"), field="replyToExternalId") or None,
                            event_type=str(ev.get("eventType") or ev.get("event_type") or "message"),
                            account_id=str(ev.get("accountId") or ev.get("account_id") or ""), timestamp_ms=ev.get("timestampMs"),
                            metadata=ev_meta, is_owner=ev_is_owner, attachments=tuple(ev_attachments),
                            quote=normalize_inbound_quote(raw_quote, fallback_attachments=top_q_atts or None),
                            conversation_label=sanitize_conversation_label(raw_label),
                            is_mention=ev_is_mention, trigger=ev_trigger, sender_name=sanitize_sender_name(raw_sender_name),
                        )
                        actor = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id=authed_channel_id)
                        receipt = await self._run_blocking(self.center.ingest, actor, inbound)
                        await conn.send_frame({"v": 1, "ok": True, "op": "channel.ingest.ack", "requestId": req_id, **receipt.to_dict()})
                    except KernelError as exc:
                        await conn.send_frame(
                            {"v": 1, "ok": False, "op": "channel.ingest.ack", "requestId": req_id, "errorCode": exc.error_code, "error": str(exc)}
                        )
                    continue

                await conn.send_frame({"v": 1, "ok": False, "requestId": req_id, "errorCode": "UNKNOWN_OP"})
        except Exception:
            pass
        finally:
            self._active_conns.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # 3. Generic Plugin-Declared Loopback HTTP Channel Bridge
    # -----------------------------------------------------------------------

    def _check_http_bridge_channel_sync(self, channel_id: str) -> bool:
        cid = str(channel_id or "").strip()
        cfg = self.http_bridge
        if not cid or cfg is None:
            return False
        if self._allowed_http_bridge_channels is not None:
            if cid not in self._allowed_http_bridge_channels:
                return False
        with self.center._connection() as conn:
            ch = get_channel(conn, cid)
        if ch is not None:
            return ch.plugin_id == cfg.plugin_id
        return cid == self.http_bridge_channel_id

    async def _send_http_json(self, writer: asyncio.StreamWriter, status: int, reason: str, body: dict[str, Any]) -> None:
        raw = jdumps(body).encode("utf-8")
        headers = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(raw)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(headers + raw)
        await writer.drain()

    async def _handle_http_bridge_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._active_conns.add(writer)
        cfg = self.http_bridge
        try:
            if cfg is None:
                await self._send_http_json(writer, 503, "Service Unavailable", {"ok": False, "errorCode": "BRIDGE_UNAVAILABLE"})
                return
            peer = writer.get_extra_info("peername")
            peer_ip = str(peer[0]) if isinstance(peer, tuple) and peer else ""
            if peer_ip not in _LOOPBACK_ADDRS:
                await self._send_http_json(writer, 403, "Forbidden", {"ok": False, "errorCode": ERR_UNAUTHORIZED})
                return

            req_line_raw = await asyncio.wait_for(reader.readline(), timeout=_HTTP_READ_TIMEOUT_S)
            if not req_line_raw:
                return
            parts = req_line_raw.decode("latin-1", errors="replace").strip().split(" ")
            if len(parts) < 2:
                await self._send_http_json(writer, 400, "Bad Request", {"ok": False, "errorCode": "INVALID_HTTP"})
                return
            method, raw_path = parts[0].upper(), parts[1].split("?", 1)[0]

            headers: dict[str, str] = {}
            header_count = 0
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=_HTTP_READ_TIMEOUT_S)
                if not line or line in (b"\r\n", b"\n"):
                    break
                header_count += 1
                if header_count > 64 or len(line) > 8192:
                    await self._send_http_json(writer, 431, "Request Header Fields Too Large", {"ok": False, "errorCode": "HEADERS_TOO_LARGE"})
                    return
                text_line = line.decode("latin-1", errors="replace").strip()
                if ":" in text_line:
                    k, v = text_line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if raw_path != cfg.inbound_path:
                await self._send_http_json(writer, 404, "Not Found", {"ok": False, "errorCode": "NOT_FOUND"})
                return
            if method != "POST":
                await self._send_http_json(writer, 405, "Method Not Allowed", {"ok": False, "errorCode": "METHOD_NOT_ALLOWED"})
                return

            auth = headers.get("authorization", "")
            if not auth.lower().startswith("bearer "):
                await self._send_http_json(writer, 401, "Unauthorized", {"ok": False, "errorCode": ERR_UNAUTHORIZED})
                return
            provided_tok = auth[7:].strip()
            if not self._http_bridge_token or not hmac.compare_digest(provided_tok, self._http_bridge_token):
                await self._send_http_json(writer, 401, "Unauthorized", {"ok": False, "errorCode": ERR_UNAUTHORIZED})
                return

            try:
                content_len = int(headers.get("content-length") or "0")
            except ValueError:
                await self._send_http_json(writer, 400, "Bad Request", {"ok": False, "errorCode": "INVALID_CONTENT_LENGTH"})
                return
            if content_len <= 0 or content_len > MAX_FRAME_BYTES:
                status = 413 if content_len > MAX_FRAME_BYTES else 400
                code = ERR_PAYLOAD_TOO_LARGE if content_len > MAX_FRAME_BYTES else "EMPTY_BODY"
                await self._send_http_json(writer, status, "Payload Error", {"ok": False, "errorCode": code})
                return

            body_raw = await asyncio.wait_for(reader.readexactly(content_len), timeout=_HTTP_READ_TIMEOUT_S)
            try:
                payload = json.loads(body_raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                await self._send_http_json(writer, 400, "Bad Request", {"ok": False, "errorCode": "INVALID_JSON"})
                return
            if not isinstance(payload, dict):
                await self._send_http_json(writer, 400, "Bad Request", {"ok": False, "errorCode": "INVALID_JSON"})
                return

            channel_id = str(payload.get("channel_id") or self.http_bridge_channel_id).strip()
            allowed_ch = await self._run_blocking(self._check_http_bridge_channel_sync, channel_id)
            if not allowed_ch:
                await self._send_http_json(writer, 403, "Forbidden", {"ok": False, "errorCode": ERR_FORBIDDEN_ACTOR, "error": "Channel is not permitted on HTTP channel bridge inbound."})
                return
            try:
                external_msg_id = sanitize_inbound_id(payload.get("msg_id"), field="msg_id")
                sender_id = sanitize_inbound_id(payload.get("from_userid"), field="from_userid")
                explicit_conv_id = sanitize_inbound_id(payload.get("conversation_id"), field="conversation_id")
                explicit_chatid = sanitize_inbound_id(payload.get("chatid"), field="chatid")
                raw_chattype = normalize_chat_type(payload.get("chattype"), field="chattype", allowed=cfg.allowed_chat_types)
                raw_conv_type = normalize_chat_type(payload.get("conversation_type"), field="conversation_type", allowed=cfg.allowed_chat_types)
                if raw_chattype and raw_conv_type and (raw_chattype == "group") != (raw_conv_type == "group"):
                    raise KernelError(ERR_INVALID_MESSAGE, "Conflicting chattype and conversation_type.")
                eff_chat_type = raw_chattype or raw_conv_type
                if not eff_chat_type and explicit_chatid and explicit_chatid != sender_id:
                    eff_chat_type = "group"
                is_owner = extract_is_owner_flag(payload)
                attachments = normalize_inbound_attachments(payload.get("attachments"))
                meta: dict[str, Any] = {"source": str(payload.get("source") or cfg.default_source).strip() or cfg.default_source, "is_owner": is_owner}
                if sender_id:
                    meta["from_userid"] = sender_id
                if eff_chat_type:
                    meta["chattype"] = "single" if eff_chat_type == "direct" else eff_chat_type
                if explicit_chatid:
                    meta["chatid"] = explicit_chatid
                if attachments:
                    meta["attachments"] = attachments
                raw_label = payload.get("conversation_label") if "conversation_label" in payload else payload.get("conversationLabel")
                raw_sender_name = payload.get("sender_name") if "sender_name" in payload else payload.get("senderName")
                ev_trigger, ev_is_mention = extract_inbound_trigger(payload)
                top_q_atts = [a for a in attachments if a.get("from_quote") is True]
                event = InboundEvent(
                    channel_id=channel_id, external_message_id=external_msg_id,
                    conversation_id=explicit_conv_id or explicit_chatid or sender_id, sender_id=sender_id,
                    text=str(payload.get("text") or ""), conversation_type=eff_chat_type or "direct",
                    external_thread_id=sanitize_inbound_id(payload.get("external_thread_id"), field="external_thread_id") or None,
                    reply_to_external_id=sanitize_inbound_id(payload.get("reply_to_external_id"), field="reply_to_external_id") or None,
                    explicit_lead=str(payload.get("lead") or "").strip(), timestamp_ms=payload.get("timestamp_ms"),
                    metadata=meta, is_owner=is_owner, attachments=tuple(attachments),
                    quote=normalize_inbound_quote(payload.get("quote"), fallback_attachments=top_q_atts or None),
                    conversation_label=sanitize_conversation_label(raw_label),
                    is_mention=ev_is_mention, trigger=ev_trigger, sender_name=sanitize_sender_name(raw_sender_name),
                )
                actor = ActorContext(actor_type="channel_gateway", authenticated=True, channel_id=channel_id)
                receipt = await self._run_blocking(self.center.ingest, actor, event)
            except KernelError as exc:
                await self._send_http_json(writer, 422, "Unprocessable Entity", {"ok": False, "errorCode": exc.error_code, "error": _redact_token(str(exc), self._http_bridge_token)})
                return
            await self._send_http_json(writer, 202, "Accepted", receipt.to_dict())
        except Exception as exc:
            try:
                await self._send_http_json(writer, 500, "Internal Server Error", {"ok": False, "errorCode": "INTERNAL_ERROR", "error": _redact_token(str(exc), self._http_bridge_token)})
            except Exception:
                pass
        finally:
            self._active_conns.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


__all__ = [
    "CHANNEL_SOCK_FILENAME",
    "HttpChannelBridgeConfig",
    "MessageCenterTransportServer",
    "RUNTIME_SOCK_FILENAME",
    "discover_http_channel_bridges",
    "resolve_default_http_bridge",
]
