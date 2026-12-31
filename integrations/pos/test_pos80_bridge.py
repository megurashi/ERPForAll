# SPDX-License-Identifier: MIT OR Apache-2.0
import base64
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pos80_bridge as bridge


class Pos80BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = bridge.MockEscPosBackend()
        self.server = bridge.create_server(host="127.0.0.1", port=0, backend=self.backend)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], dict]:
        req_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = Request(f"{self.base_url}{path}", data=data, headers=req_headers, method=method)
        try:
            with urlopen(req, timeout=3) as resp:
                raw = resp.read()
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, parsed
        except HTTPError as exc:
            raw = exc.read()
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, parsed

    def test_refuses_non_loopback_bind(self) -> None:
        with self.assertRaises(ValueError):
            bridge.create_server(host="0.0.0.0", port=0, backend=self.backend)
        with self.assertRaises(ValueError):
            bridge.create_server(host="192.168.1.50", port=0, backend=self.backend)

    def test_cors_and_private_network_access_preflight(self) -> None:
        status, hdrs, _ = self._request(
            "OPTIONS",
            "/print",
            headers={
                "Origin": "https://erp.example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        self.assertEqual(status, 204)
        self.assertEqual(hdrs.get("access-control-allow-origin"), "https://erp.example.com")
        self.assertEqual(hdrs.get("access-control-allow-private-network"), "true")
        self.assertIn("POST", hdrs.get("access-control-allow-methods", ""))

        # Loopback origin also allowed
        status_lb, hdrs_lb, _ = self._request(
            "OPTIONS",
            "/health",
            headers={"Origin": "http://localhost:8069"},
        )
        self.assertEqual(status_lb, 204)
        self.assertEqual(hdrs_lb.get("access-control-allow-origin"), "http://localhost:8069")

        # Disallowed external origin rejected with 403 and no ACAO header
        status_bad, hdrs_bad, body_bad = self._request(
            "OPTIONS",
            "/print",
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(status_bad, 403)
        self.assertEqual(body_bad.get("error"), "origin_not_allowed")
        self.assertNotIn("access-control-allow-origin", hdrs_bad)

    def test_health_and_test_connection(self) -> None:
        status, hdrs, data = self._request("GET", "/health", headers={"Origin": "https://erp.example.com"})
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("access-control-allow-private-network"), "true")
        self.assertTrue(data["ok"])
        self.assertTrue(data["printer"]["connected"])

        st_conn, _, res_conn = self._request(
            "POST",
            "/test-connection",
            body={"printer_id": "pos80-mock"},
            headers={"Origin": "https://erp.example.com"},
        )
        self.assertEqual(st_conn, 200)
        self.assertTrue(res_conn["ok"])
        self.assertEqual(self.backend.probes, [bridge.ESC_INIT])

        self.backend.connected = False
        st_off, _, res_off = self._request("POST", "/test-connection", body={})
        self.assertEqual(st_off, 503)
        self.assertFalse(res_off["ok"])

    def test_idempotent_print_conflict_and_drawer_gating(self) -> None:
        esc_with_drawer = b"\x1b@TEST RECEIPT\n\x1bp\x00\x19\xfa\x1dV\x42\x00"
        payload_b64 = base64.b64encode(esc_with_drawer).decode("ascii")

        req_body = {
            "job_id": "pos80:receipt:101:v1:orig",
            "content_hash": "hash-abc",
            "copy_status": "original",
            "open_drawer": True,
            "width_mm": 80,
            "payload_b64": payload_b64,
        }
        st1, _, res1 = self._request("POST", "/print", body=req_body, headers={"Origin": "https://erp.example.com"})
        self.assertEqual(st1, 200)
        self.assertEqual(res1["status"], "confirmed")
        self.assertTrue(res1["open_drawer_executed"])
        self.assertEqual(len(self.backend.prints), 1)
        self.assertEqual(self.backend.prints[0], esc_with_drawer)

        # Retry identical job -> deduplicated without double printing
        st2, _, res2 = self._request("POST", "/print", body=req_body)
        self.assertEqual(st2, 200)
        self.assertTrue(res2.get("deduplicated"))
        self.assertEqual(len(self.backend.prints), 1)

        # Same job_id with different content_hash -> 409 conflict
        st3, _, res3 = self._request("POST", "/print", body={**req_body, "content_hash": "hash-other"})
        self.assertEqual(st3, 409)
        self.assertEqual(res3["error"], "print_job_conflict")

        # Duplicate copy never reports open_drawer_executed
        dup_body = {
            "job_id": "pos80:receipt:101:v1:dup",
            "content_hash": "hash-dup",
            "copy_status": "duplicate",
            "open_drawer": True,
            "payload_b64": payload_b64,
        }
        st4, _, res4 = self._request("POST", "/print", body=dup_body)
        self.assertEqual(st4, 200)
        self.assertFalse(res4["open_drawer_executed"])

    def test_backend_failures_report_honest_status(self) -> None:
        payload_b64 = base64.b64encode(b"\x1b@HELLO\n").decode("ascii")
        self.backend.paper_status = "out"
        st1, _, res1 = self._request(
            "POST",
            "/print",
            body={"job_id": "j-out", "content_hash": "h1", "payload_b64": payload_b64},
        )
        self.assertEqual(st1, 503)
        self.assertEqual(res1["status"], "failed_before_send")

        self.backend.paper_status = "ok"
        self.backend.fail_uncertain = "USB disconnected mid-transfer"
        st2, _, res2 = self._request(
            "POST",
            "/print",
            body={"job_id": "j-unc", "content_hash": "h2", "payload_b64": payload_b64},
        )
        self.assertEqual(st2, 503)
        self.assertEqual(res2["status"], "uncertain")

    def test_raw_tcp_and_device_file_backends(self) -> None:
        # DeviceFileBackend writes raw bytes to file node
        with tempfile.TemporaryDirectory() as tmp:
            dev_path = Path(tmp) / "lp0"
            dev_path.write_bytes(b"")
            dev_backend = bridge.DeviceFileBackend(str(dev_path))
            self.assertTrue(dev_backend.check_connection().connected)
            dev_backend.write(b"RECEIPT-OK\n")
            self.assertEqual(dev_path.read_bytes(), bridge.ESC_INIT + b"RECEIPT-OK\n")

        # RawTcpBackend writes raw bytes over TCP socket
        received = bytearray()
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(2)
        tcp_port = srv_sock.getsockname()[1]

        def accept_two() -> None:
            for _ in range(2):
                conn, _ = srv_sock.accept()
                with conn:
                    while True:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        received.extend(chunk)

        t = threading.Thread(target=accept_two, daemon=True)
        t.start()
        try:
            tcp_backend = bridge.RawTcpBackend("127.0.0.1", tcp_port, timeout=2.0)
            self.assertTrue(tcp_backend.check_connection().connected)
            tcp_backend.write(b"TCP-POS80\n")
        finally:
            t.join(timeout=2)
            srv_sock.close()
        self.assertEqual(bytes(received), bridge.ESC_INIT + b"TCP-POS80\n")

    def test_concurrent_tcp_connect_burst(self) -> None:
        total = 20
        barrier = threading.Barrier(total)
        results: list[tuple[int, bool]] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker() -> None:
            try:
                barrier.wait(timeout=5)
                status, _, data = self._request("GET", "/health", headers={"Origin": "https://erp.example.com"})
                with lock:
                    results.append((status, bool(data.get("ok"))))
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(total)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), total)
        self.assertTrue(all(status == 200 and ok for status, ok in results))


if __name__ == "__main__":
    unittest.main()
