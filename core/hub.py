"""Private shared coordination HTTP/SSE Hub for `dev-lead` (zero external deps, zero LLM).

Runs on any private VPS / Tailscale / LAN host using Python stdlib `ThreadingHTTPServer`
and an independent SQLite WAL database (`<data_dir>/hub.db`).

Endpoints (all require `Authorization: Bearer <token>` via constant-time `hmac.compare_digest`):
  - `GET  /api/v1/health`
  - `POST /api/v1/events/push`
  - `GET  /api/v1/events/pull?since=<seq>&host_id=<h>&domain=<...>`
  - `GET  /api/v1/events/stream?since=<seq>` (SSE)
  - `GET  /api/v1/leases`
  - `POST /api/v1/leases/acquire` | `/renew` | `/release`
  - `GET  /api/v1/mobile/overview`
  - `POST /api/v1/mobile/decisions/submit` | `/undo`
  - `GET  /api/v1/notifications`

Usage:
    python3 -m core.hub --data-dir <dir> --host 127.0.0.1 --port 8765 --token <secret>
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import queue
import signal
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .errors import (
    ERROR_DECISION_CONFLICT,
    ERROR_INVALID_ARGS,
    ERROR_LEASE_EXPIRED,
    ERROR_NOT_FOUND,
    KernelError,
)
from .hub_store import (
    HUB_DB_FILENAME,
    HUB_PID_FILENAME,
    HUB_TOKEN_FILENAME,
    HubStateStore,
    ensure_hub_token,
    open_hub_db,
)
from .utils import atomic_write_text, configure_utf8_stdio, now_ms

MAX_HUB_BODY_BYTES = 4 * 1024 * 1024


class DevLeadHubServer(ThreadingHTTPServer):
    """Multi-threaded HTTP/SSE Hub server with Bearer Token authentication."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        data_dir: str | Path,
        token: str,
    ) -> None:
        self.hub_store = HubStateStore(data_dir)
        self.hub_token = ensure_hub_token(data_dir, token)
        super().__init__(server_address, _HubRequestHandler)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self.hub_store.close()


class _HubRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length < 0 or length > MAX_HUB_BODY_BYTES:
            raise KernelError(ERROR_INVALID_ARGS, "Request body too large")
        raw = self.rfile.read(length).decode("utf-8", errors="replace").strip() if length > 0 else ""
        if not raw:
            return {}
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise KernelError(ERROR_INVALID_ARGS, "JSON body must be an object")
        return parsed

    def _check_auth(self, parsed_url: urllib.parse.ParseResult, *, allow_query_token: bool = False) -> bool:
        expected = self.server.hub_token  # type: ignore[attr-defined]
        auth = str(self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
            if provided and hmac.compare_digest(expected, provided):
                return True
        if allow_query_token:
            qs = urllib.parse.parse_qs(parsed_url.query)
            qtok = (qs.get("token") or [""])[0].strip()
            if qtok and hmac.compare_digest(expected, qtok):
                return True
        self._send_json(401, {"ok": False, "errorCode": "UNAUTHORIZED", "error": "Missing or invalid Bearer token"})
        return False

    def _handle_error(self, exc: Exception) -> None:
        if isinstance(exc, KernelError):
            code = exc.error_code
            status = 409 if code in (ERROR_LEASE_EXPIRED, ERROR_DECISION_CONFLICT) else (404 if code == ERROR_NOT_FOUND else 400)
            payload: dict[str, Any] = {"ok": False, "errorCode": code, "error": str(exc)}
            if exc.details:
                payload["details"] = exc.details
            self._send_json(status, payload)
            return
        if isinstance(exc, (json.JSONDecodeError, ValueError)):
            self._send_json(400, {"ok": False, "errorCode": ERROR_INVALID_ARGS, "error": str(exc)})
            return
        self._send_json(500, {"ok": False, "errorCode": "INTERNAL_ERROR", "error": str(exc)})

    def _serve_sse(self) -> None:
        store: HubStateStore = self.server.hub_store  # type: ignore[attr-defined]
        q = store.subscribe_sse()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            hello = json.dumps({"cursor": store.health()["cursor"], "ts": now_ms()}, ensure_ascii=False)
            self.wfile.write(f"event: ready\ndata: {hello}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    ev_name, data = q.get(timeout=15.0)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                if ev_name == "__close__":
                    break
                payload = json.dumps(data, ensure_ascii=False)
                self.wfile.write(f"event: {ev_name}\ndata: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            store.unsubscribe_sse(q)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        if not self._check_auth(parsed, allow_query_token=(path == "/api/v1/events/stream")):
            return
        store: HubStateStore = self.server.hub_store  # type: ignore[attr-defined]
        try:
            if path == "/api/v1/health":
                self._send_json(200, store.health())
                return
            if path == "/api/v1/events/stream":
                self._serve_sse()
                return
            if path == "/api/v1/events/pull":
                self._send_json(
                    200,
                    store.pull_events(
                        since=int((qs.get("since") or ["0"])[0]),
                        host_id=(qs.get("host_id") or [""])[0],
                        domain=(qs.get("domain") or [""])[0],
                        include_self=(qs.get("include_self") or ["0"])[0] in ("1", "true"),
                        limit=int((qs.get("limit") or ["200"])[0]),
                    ),
                )
                return
            if path == "/api/v1/leases":
                self._send_json(
                    200,
                    store.list_leases(
                        resource_type=(qs.get("resource_type") or [""])[0],
                        owner_lead=(qs.get("owner_lead") or [""])[0],
                        active_only=(qs.get("all") or ["0"])[0] not in ("1", "true"),
                    ),
                )
                return
            if path == "/api/v1/mobile/overview":
                self._send_json(200, store.mobile_overview())
                return
            if path == "/api/v1/notifications":
                self._send_json(
                    200,
                    store.notifications(
                        include_withdrawn=(qs.get("include_withdrawn") or ["0"])[0] in ("1", "true"),
                        fold=(qs.get("fold") or ["1"])[0] not in ("0", "false"),
                        limit=int((qs.get("limit") or ["100"])[0]),
                    ),
                )
                return
            self._send_json(404, {"ok": False, "errorCode": ERROR_NOT_FOUND, "error": f"Unknown endpoint: {path}"})
        except Exception as exc:
            self._handle_error(exc)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if not self._check_auth(parsed):
            return
        store: HubStateStore = self.server.hub_store  # type: ignore[attr-defined]
        try:
            body = self._read_json()
            if path == "/api/v1/events/push":
                self._send_json(200, store.push_events(str(body.get("hostId") or body.get("host_id") or ""), body.get("events") or []))
                return
            if path == "/api/v1/leases/acquire":
                self._send_json(200, store.acquire_lease(body))
                return
            if path == "/api/v1/leases/renew":
                self._send_json(200, store.renew_lease(body))
                return
            if path == "/api/v1/leases/release":
                self._send_json(200, store.release_lease(body))
                return
            if path == "/api/v1/mobile/decisions/submit":
                self._send_json(200, store.mobile_submit_decision(body))
                return
            if path == "/api/v1/mobile/decisions/undo":
                self._send_json(200, store.mobile_undo_decision(body))
                return
            self._send_json(404, {"ok": False, "errorCode": ERROR_NOT_FOUND, "error": f"Unknown endpoint: {path}"})
        except Exception as exc:
            self._handle_error(exc)


def serve_hub_forever(
    data_dir: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str = "",
) -> None:
    """Run the Hub HTTP/SSE server until SIGINT/SIGTERM."""
    root = Path(data_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    eff_token = ensure_hub_token(root, token)
    pid_path = root / HUB_PID_FILENAME
    server = DevLeadHubServer((host, int(port)), data_dir=root, token=eff_token)
    atomic_write_text(pid_path, f"{os.getpid()}\n", mode=0o600)

    def _stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)
    except ValueError:
        pass

    actual_port = server.server_address[1]
    print(f"[dev-lead-hub] listening on http://{host}:{actual_port} (data_dir={root})", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        try:
            if pid_path.is_file() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink(missing_ok=True)
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="python3 -m core.hub", description="dev-lead private shared coordination Hub")
    parser.add_argument("--data-dir", default=os.environ.get("DEV_LEAD_HUB_DATA_DIR", str(Path.home() / ".local" / "share" / "dev-lead-hub")))
    parser.add_argument("--host", default=os.environ.get("DEV_LEAD_HUB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("DEV_LEAD_HUB_PORT", "8765")))
    parser.add_argument("--token", default="")
    args = parser.parse_args(argv)
    serve_hub_forever(args.data_dir, host=args.host, port=args.port, token=args.token)
    return 0


__all__ = [
    "DevLeadHubServer",
    "HUB_DB_FILENAME",
    "HUB_PID_FILENAME",
    "HUB_TOKEN_FILENAME",
    "HubStateStore",
    "ensure_hub_token",
    "open_hub_db",
    "serve_hub_forever",
]


if __name__ == "__main__":
    raise SystemExit(main())
