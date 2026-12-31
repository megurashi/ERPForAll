#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""
Local loopback ESC/POS print bridge for POS80 thermal printers.

Provides a lightweight HTTP server on 127.0.0.1:19100 with Chrome Private Network
Access (PNA) + CORS preflight support so HTTPS POS terminals (e.g. https://erp.example.com)
can fall back to USB/serial/RFCOMM, raw TCP 9100, or CUPS raw printing when Web Bluetooth
is unavailable or unsupported.
"""
from __future__ import annotations

import argparse
import base64
import binascii
from collections import OrderedDict
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Protocol
from urllib.parse import urlparse

ESC_INIT = b"\x1b@"
ESC_DRAWER_PREFIX = b"\x1bp"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 19100
DEFAULT_ALLOWED_ORIGINS = tuple(
    o.strip()
    for o in os.environ.get("POS80_ALLOWED_ORIGINS", "https://erp.example.com").split(",")
    if o.strip()
)
MAX_REQUEST_BYTES = 512 * 1024
MAX_PAYLOAD_BYTES = 256 * 1024
MAX_JOB_HISTORY = 2000
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
SAFE_CUPS_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


class PrinterBackendError(RuntimeError):
    """Raised when the underlying printer backend fails before or during write."""

    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


@dataclass(frozen=True)
class BackendStatus:
    backend_name: str
    printer_id: str
    printer_name: str
    connected: bool
    paper_status: str
    message: str


class EscPosBackend(Protocol):
    name: str

    def status(self) -> BackendStatus: ...

    def check_connection(self) -> BackendStatus: ...

    def write(self, payload: bytes) -> None: ...


@dataclass
class MockEscPosBackend:
    """In-memory deterministic backend for automated testing."""

    printer_id: str = "pos80-mock"
    printer_name: str = "POS80 Mock Printer"
    connected: bool = True
    paper_status: str = "ok"
    fail_before_send: str | None = None
    fail_uncertain: str | None = None
    name: str = "mock"
    probes: list[bytes] = field(default_factory=list)
    prints: list[bytes] = field(default_factory=list)

    def status(self) -> BackendStatus:
        if not self.connected or self.paper_status == "offline":
            return BackendStatus(self.name, self.printer_id, self.printer_name, False, "offline", "Mock printer is offline.")
        if self.paper_status == "out":
            return BackendStatus(self.name, self.printer_id, self.printer_name, True, "out", "Mock printer paper is out.")
        return BackendStatus(self.name, self.printer_id, self.printer_name, True, self.paper_status, "Mock printer is ready.")

    def check_connection(self) -> BackendStatus:
        st = self.status()
        if not st.connected or st.paper_status != "ok":
            return st
        self.probes.append(ESC_INIT)
        return BackendStatus(self.name, self.printer_id, self.printer_name, True, "ok", "Connected to POS80 mock printer.")

    def write(self, payload: bytes) -> None:
        if not self.connected or self.paper_status == "offline":
            raise PrinterBackendError("Printer is offline.", uncertain=False)
        if self.paper_status == "out":
            raise PrinterBackendError("Printer paper is out.", uncertain=False)
        if self.fail_before_send:
            raise PrinterBackendError(self.fail_before_send, uncertain=False)
        if self.fail_uncertain:
            raise PrinterBackendError(self.fail_uncertain, uncertain=True)
        self.prints.append(payload)


class DeviceFileBackend:
    """Writes raw ESC/POS bytes to a Linux USB/serial/RFCOMM printer device node."""

    name = "device"

    def __init__(self, device_path: str) -> None:
        self.device_path = device_path

    def status(self) -> BackendStatus:
        path = Path(self.device_path)
        if not path.exists():
            return BackendStatus(self.name, self.device_path, f"POS80 ({self.device_path})", False, "offline", f"Device {self.device_path} not found.")
        if not os.access(self.device_path, os.W_OK):
            return BackendStatus(self.name, self.device_path, f"POS80 ({self.device_path})", False, "offline", f"Device {self.device_path} is not writable.")
        return BackendStatus(self.name, self.device_path, f"POS80 ({self.device_path})", True, "ok", f"Device {self.device_path} ready.")

    def check_connection(self) -> BackendStatus:
        st = self.status()
        if not st.connected:
            return st
        try:
            self.write(ESC_INIT)
            return BackendStatus(self.name, self.device_path, st.printer_name, True, "ok", f"ESC @ probe sent to {self.device_path}.")
        except PrinterBackendError as exc:
            return BackendStatus(self.name, self.device_path, st.printer_name, False, "offline", str(exc))

    def write(self, payload: bytes) -> None:
        try:
            fd = os.open(self.device_path, os.O_WRONLY | os.O_APPEND)
            try:
                view = memoryview(payload)
                offset = 0
                while offset < len(view):
                    written = os.write(fd, view[offset:])
                    if written <= 0:
                        raise OSError("Short write to printer device")
                    offset += written
            finally:
                os.close(fd)
        except OSError as exc:
            raise PrinterBackendError(f"Device write failed ({self.device_path}): {exc}", uncertain=False) from exc


class RawTcpBackend:
    """Writes raw ESC/POS bytes to a network thermal printer on TCP port 9100."""

    name = "tcp"

    def __init__(self, host: str, port: int = 9100, timeout: float = 3.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def status(self) -> BackendStatus:
        printer_id = f"{self.host}:{self.port}"
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout):
                return BackendStatus(self.name, printer_id, f"POS80 TCP ({printer_id})", True, "ok", f"TCP {printer_id} reachable.")
        except OSError as exc:
            return BackendStatus(self.name, printer_id, f"POS80 TCP ({printer_id})", False, "offline", f"TCP {printer_id} unreachable: {exc}")

    def check_connection(self) -> BackendStatus:
        printer_id = f"{self.host}:{self.port}"
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.sendall(ESC_INIT)
            return BackendStatus(self.name, printer_id, f"POS80 TCP ({printer_id})", True, "ok", f"ESC @ probe sent to {printer_id}.")
        except OSError as exc:
            return BackendStatus(self.name, printer_id, f"POS80 TCP ({printer_id})", False, "offline", f"TCP {printer_id} probe failed: {exc}")

    def write(self, payload: bytes) -> None:
        sent_any = False
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                view = memoryview(payload)
                offset = 0
                while offset < len(view):
                    n = sock.send(view[offset:])
                    if n <= 0:
                        raise OSError("Socket closed during send")
                    sent_any = True
                    offset += n
        except OSError as exc:
            raise PrinterBackendError(f"TCP print failed ({self.host}:{self.port}): {exc}", uncertain=sent_any) from exc


class CupsRawBackend:
    """Submits raw ESC/POS bytes to a CUPS printer queue via `lp -o raw`."""

    name = "cups"

    def __init__(self, printer_name: str) -> None:
        if not SAFE_CUPS_NAME_RE.match(printer_name):
            raise ValueError(f"Invalid CUPS printer name: {printer_name!r}")
        self.printer_name = printer_name

    def status(self) -> BackendStatus:
        try:
            proc = subprocess.run(
                ["lpstat", "-p", self.printer_name],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except OSError as exc:
            return BackendStatus(self.name, self.printer_name, f"CUPS ({self.printer_name})", False, "offline", f"lpstat unavailable: {exc}")
        if proc.returncode != 0:
            msg = proc.stderr.strip() or proc.stdout.strip() or f"CUPS queue {self.printer_name} unavailable."
            return BackendStatus(self.name, self.printer_name, f"CUPS ({self.printer_name})", False, "offline", msg)
        return BackendStatus(self.name, self.printer_name, f"CUPS ({self.printer_name})", True, "ok", f"CUPS queue {self.printer_name} ready.")

    def check_connection(self) -> BackendStatus:
        return self.status()

    def write(self, payload: bytes) -> None:
        try:
            proc = subprocess.run(
                ["lp", "-d", self.printer_name, "-o", "raw", "-"],
                input=payload,
                capture_output=True,
                timeout=10,
                check=False,
            )
        except OSError as exc:
            raise PrinterBackendError(f"CUPS lp failed: {exc}", uncertain=False) from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip() or f"lp exited with {proc.returncode}"
            raise PrinterBackendError(f"CUPS lp error: {err}", uncertain=False)


class AutoEscPosBackend:
    """Auto-discovers local USB/RFCOMM device nodes, TCP 9100, or CUPS raw queue."""

    name = "auto"

    def __init__(
        self,
        *,
        device_path: str | None = None,
        tcp_host: str | None = None,
        tcp_port: int = 9100,
        cups_printer: str | None = None,
        probe_paths: tuple[str, ...] = ("/dev/usb/lp0", "/dev/usb/lp1", "/dev/rfcomm0"),
    ) -> None:
        self.device_path = device_path
        self.tcp_host = tcp_host
        self.tcp_port = tcp_port
        self.cups_printer = cups_printer
        self.probe_paths = probe_paths

    def _resolve(self) -> EscPosBackend | None:
        if self.device_path:
            return DeviceFileBackend(self.device_path)
        for candidate in self.probe_paths:
            if os.path.exists(candidate):
                return DeviceFileBackend(candidate)
        if self.tcp_host:
            return RawTcpBackend(self.tcp_host, self.tcp_port)
        if self.cups_printer:
            return CupsRawBackend(self.cups_printer)
        return None

    def status(self) -> BackendStatus:
        backend = self._resolve()
        if not backend:
            return BackendStatus(
                self.name,
                "pos80-bridge",
                "POS80 Local Bridge",
                False,
                "offline",
                "No USB/Bluetooth serial, TCP 9100, or CUPS POS80 printer configured or attached.",
            )
        return backend.status()

    def check_connection(self) -> BackendStatus:
        backend = self._resolve()
        if not backend:
            return self.status()
        return backend.check_connection()

    def write(self, payload: bytes) -> None:
        backend = self._resolve()
        if not backend:
            raise PrinterBackendError(
                "No USB/Bluetooth serial, TCP 9100, or CUPS POS80 printer available.",
                uncertain=False,
            )
        backend.write(payload)


def is_allowed_origin(origin: str, extra_allowed: tuple[str, ...] = DEFAULT_ALLOWED_ORIGINS) -> bool:
    if not origin:
        return False
    if origin in extra_allowed:
        return True
    try:
        parsed = urlparse(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def validate_bind_host(host: str) -> str:
    normalized = host.strip().lower()
    if normalized not in LOOPBACK_HOSTS:
        raise ValueError(f"Refusing non-loopback bind host {host!r}; POS80 bridge must bind to loopback only.")
    return host.strip()


class Pos80BridgeState:
    """Thread-safe idempotent print job store + serialized printer backend access."""

    def __init__(
        self,
        backend: EscPosBackend,
        *,
        allowed_origins: tuple[str, ...] = DEFAULT_ALLOWED_ORIGINS,
    ) -> None:
        self.backend = backend
        self.allowed_origins = allowed_origins
        self._lock = threading.Lock()
        self._jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def handle_print(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        job_id = body.get("job_id")
        content_hash = body.get("content_hash")
        payload_b64 = body.get("payload_b64")
        copy_status = body.get("copy_status", "original")
        open_drawer = bool(body.get("open_drawer", False))

        if not isinstance(job_id, str) or not job_id.strip() or len(job_id) > 256:
            return 400, {"ok": False, "error": "invalid_job_id", "message": "job_id must be a non-empty string."}
        if not isinstance(content_hash, str) or not content_hash.strip() or len(content_hash) > 128:
            return 400, {"ok": False, "error": "invalid_content_hash", "message": "content_hash must be a non-empty string."}
        if not isinstance(payload_b64, str) or not payload_b64.strip():
            return 400, {"ok": False, "error": "invalid_payload", "message": "payload_b64 must be a non-empty base64 string."}

        try:
            payload = base64.b64decode(payload_b64, validate=True)
        except (binascii.Error, ValueError):
            return 400, {"ok": False, "error": "invalid_base64", "message": "payload_b64 is not valid base64."}

        if len(payload) == 0 or len(payload) > MAX_PAYLOAD_BYTES:
            return 400, {"ok": False, "error": "payload_size", "message": f"Decoded ESC/POS payload must be 1..{MAX_PAYLOAD_BYTES} bytes."}

        with self._lock:
            existing = self._jobs.get(job_id)
            if existing is not None:
                if existing["content_hash"] != content_hash:
                    return 409, {
                        "ok": False,
                        "error": "print_job_conflict",
                        "message": f'Print job "{job_id}" already exists with different content.',
                    }
                if existing["status"] == "confirmed":
                    self._jobs.move_to_end(job_id)
                    return 200, {**existing, "deduplicated": True}

            try:
                self.backend.write(payload)
            except PrinterBackendError as exc:
                status = "uncertain" if exc.uncertain else "failed_before_send"
                failed = {
                    "ok": False,
                    "job_id": job_id,
                    "content_hash": content_hash,
                    "status": status,
                    "open_drawer_executed": False,
                    "error": "printer_error",
                    "message": str(exc),
                    "updated_at_ms": int(time.time() * 1000),
                }
                if status == "uncertain":
                    self._store_job(job_id, failed)
                return 503, failed

            drawer_executed = (
                copy_status == "original"
                and open_drawer
                and (ESC_DRAWER_PREFIX in payload)
            )
            confirmed = {
                "ok": True,
                "job_id": job_id,
                "content_hash": content_hash,
                "status": "confirmed",
                "open_drawer_executed": drawer_executed,
                "bytes_written": len(payload),
                "updated_at_ms": int(time.time() * 1000),
            }
            self._store_job(job_id, confirmed)
            return 200, confirmed

    def _store_job(self, job_id: str, record: dict[str, Any]) -> None:
        self._jobs[job_id] = record
        self._jobs.move_to_end(job_id)
        while len(self._jobs) > MAX_JOB_HISTORY:
            self._jobs.popitem(last=False)


class Pos80BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address: tuple[str, int], state: Pos80BridgeState) -> None:
        self.bridge_state = state
        super().__init__(server_address, Pos80BridgeHandler)


class Pos80BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _origin_check(self) -> tuple[bool, str | None]:
        origin = self.headers.get("Origin")
        if origin is None:
            return True, None
        state: Pos80BridgeState = self.server.bridge_state  # type: ignore[attr-defined]
        if is_allowed_origin(origin, state.allowed_origins):
            return True, origin
        return False, origin

    def _write_cors_headers(self, origin: str | None) -> None:
        if origin is not None:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Access-Control-Request-Private-Network")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, status_code: int, payload: dict[str, Any], origin: str | None) -> None:
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status_code)
        self._write_cors_headers(origin)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(encoded)

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            return None
        if length < 0 or length > MAX_REQUEST_BYTES:
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(parsed, dict):
            return None
        return parsed

    def do_OPTIONS(self) -> None:  # noqa: N802
        allowed, origin = self._origin_check()
        if not allowed:
            self._send_json(403, {"ok": False, "error": "origin_not_allowed"}, None)
            return
        self.send_response(204)
        self._write_cors_headers(origin)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        allowed, origin = self._origin_check()
        if not allowed:
            self._send_json(403, {"ok": False, "error": "origin_not_allowed"}, None)
            return
        path = urlparse(self.path).path
        state: Pos80BridgeState = self.server.bridge_state  # type: ignore[attr-defined]
        if path == "/health":
            st = state.backend.status()
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "pos80-bridge",
                    "version": "1.0.0",
                    "backend": st.backend_name,
                    "printer": {
                        "id": st.printer_id,
                        "name": st.printer_name,
                        "width_mm": 80,
                        "connected": st.connected,
                        "paper_status": st.paper_status,
                        "message": st.message,
                    },
                },
                origin,
            )
            return
        self._send_json(404, {"ok": False, "error": "not_found"}, origin)

    def do_POST(self) -> None:  # noqa: N802
        allowed, origin = self._origin_check()
        if not allowed:
            self._send_json(403, {"ok": False, "error": "origin_not_allowed"}, None)
            return
        path = urlparse(self.path).path
        state: Pos80BridgeState = self.server.bridge_state  # type: ignore[attr-defined]
        body = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": "invalid_json", "message": "Malformed or oversized JSON body."}, origin)
            return

        if path == "/test-connection":
            st = state.backend.check_connection()
            ok = st.connected and st.paper_status == "ok"
            code = 200 if ok else 503
            self._send_json(
                code,
                {
                    "ok": ok,
                    "connected": st.connected,
                    "printer_id": st.printer_id,
                    "printer_name": st.printer_name,
                    "paper_status": st.paper_status,
                    "message": st.message,
                },
                origin,
            )
            return

        if path == "/print":
            code, payload = state.handle_print(body)
            self._send_json(code, payload, origin)
            return

        self._send_json(404, {"ok": False, "error": "not_found"}, origin)


def build_backend_from_args(args: argparse.Namespace) -> EscPosBackend:
    kind = args.backend
    if kind == "mock":
        return MockEscPosBackend()
    if kind == "device":
        if not args.device_path:
            raise ValueError("--device-path is required when --backend=device")
        return DeviceFileBackend(args.device_path)
    if kind == "tcp":
        if not args.tcp_host:
            raise ValueError("--tcp-host is required when --backend=tcp")
        return RawTcpBackend(args.tcp_host, args.tcp_port)
    if kind == "cups":
        if not args.cups_printer:
            raise ValueError("--cups-printer is required when --backend=cups")
        return CupsRawBackend(args.cups_printer)
    return AutoEscPosBackend(
        device_path=args.device_path,
        tcp_host=args.tcp_host,
        tcp_port=args.tcp_port,
        cups_printer=args.cups_printer,
    )


def create_server(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    backend: EscPosBackend | None = None,
    allowed_origins: tuple[str, ...] = DEFAULT_ALLOWED_ORIGINS,
) -> Pos80BridgeHTTPServer:
    bind_host = validate_bind_host(host)
    state = Pos80BridgeState(backend or AutoEscPosBackend(), allowed_origins=allowed_origins)
    return Pos80BridgeHTTPServer((bind_host, port), state)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="POS80 Local ESC/POS Print Bridge (Loopback HTTP)")
    parser.add_argument("--host", default=os.environ.get("POS80_BRIDGE_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("POS80_BRIDGE_PORT", str(DEFAULT_PORT))))
    parser.add_argument("--backend", choices=("auto", "device", "tcp", "cups", "mock"), default=os.environ.get("POS80_BRIDGE_BACKEND", "auto"))
    parser.add_argument("--device-path", default=os.environ.get("POS80_DEVICE_PATH"))
    parser.add_argument("--tcp-host", default=os.environ.get("POS80_TCP_HOST"))
    parser.add_argument("--tcp-port", type=int, default=int(os.environ.get("POS80_TCP_PORT", "9100")))
    parser.add_argument("--cups-printer", default=os.environ.get("POS80_CUPS_PRINTER"))
    parser.add_argument("--allowed-origins", default=os.environ.get("POS80_ALLOWED_ORIGINS", ",".join(DEFAULT_ALLOWED_ORIGINS)))
    args = parser.parse_args(argv)

    origins = tuple(o.strip() for o in args.allowed_origins.split(",") if o.strip()) or DEFAULT_ALLOWED_ORIGINS
    backend = build_backend_from_args(args)
    server = create_server(host=args.host, port=args.port, backend=backend, allowed_origins=origins)
    actual_host, actual_port = server.server_address[:2]
    print(f"pos80-bridge listening on http://{actual_host}:{actual_port} (backend={backend.name})", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
