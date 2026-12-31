# SPDX-License-Identifier: MIT OR Apache-2.0
"""Unit and HTTP integration tests for auth_bridge.py (M3 customer portal, wallet, and reset flows)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import stat
import sys
import tempfile
import time
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auth_bridge  # noqa: E402


class FakeCursor:
    def __init__(self, db: "FakeDB") -> None:
        self.db = db
        self._rows: list[dict[str, Any]] = []
        self._idx = 0
        self.rowcount = 0

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.db.queries.append((sql, params))
        norm_sql = " ".join(sql.split())

        if "FROM res_partner" in norm_sql and "WHERE active IS TRUE AND phone IS NOT NULL" in norm_sql:
            rows = [
                dict(p)
                for p in self.db.partners.values()
                if p.get("active", True) and p.get("phone") and str(p["phone"]).strip()
            ]
            rows.sort(key=lambda r: (0 if r.get("is_member_active") else 1, r["id"]))
            self._rows = rows
            self._idx = 0
            return

        if "FROM res_partner" in norm_sql and "WHERE id = %s" in norm_sql:
            pid = int(params[0])
            p = self.db.partners.get(pid)
            if p and ("active IS TRUE" not in norm_sql or p.get("active", True)):
                self._rows = [dict(p)]
            else:
                self._rows = []
            self._idx = 0
            return

        if "FROM res_users" in norm_sql and "WHERE partner_id = %s" in norm_sql:
            if not self.db.allow_res_users:
                raise auth_bridge.psycopg.errors.InsufficientPrivilege("permission denied for table res_users")
            pid = int(params[0])
            matches = [
                dict(u)
                for u in self.db.users.values()
                if u.get("partner_id") == pid and u.get("active", True)
            ]
            matches.sort(key=lambda r: r["id"])
            self._rows = matches[:1]
            self._idx = 0
            return

        if "SELECT COUNT(*) AS cnt FROM wallet_transaction WHERE customer_id = %s" in norm_sql:
            pid = int(params[0])
            cnt = sum(1 for t in self.db.transactions if t["customer_id"] == pid)
            self._rows = [{"cnt": cnt}]
            self._idx = 0
            return

        if "FROM wallet_transaction" in norm_sql and "WHERE customer_id = %s" in norm_sql:
            pid = int(params[0])
            limit = int(params[1])
            offset = int(params[2])
            txs = [dict(t) for t in self.db.transactions if t["customer_id"] == pid]
            if "ORDER BY amount DESC" in norm_sql:
                txs.sort(key=lambda t: (float(t["amount"]), t["id"]), reverse=True)
            else:
                txs.sort(key=lambda t: (str(t["create_date"]), t["id"]), reverse=True)
            self._rows = txs[offset : offset + limit]
            self._idx = 0
            return

        if norm_sql.startswith("INSERT INTO sultan_whatsapp_log"):
            phone, msg, company_id = params
            self.db.wa_logs.append(
                {
                    "id": len(self.db.wa_logs) + 1,
                    "phone": phone,
                    "message": msg,
                    "company_id": company_id,
                    "status": "queued",
                }
            )
            self._rows = []
            self._idx = 0
            return

        if norm_sql.startswith("UPDATE res_partner SET wallet_pin = %s, is_member_active = TRUE WHERE id = %s"):
            hashed, pid = params
            p = self.db.partners.get(int(pid))
            require_active = "AND active IS TRUE" in norm_sql
            if p and (not require_active or p.get("active", True)):
                p["wallet_pin"] = hashed
                p["is_member_active"] = True
                self.rowcount = 1
            else:
                self.rowcount = 0
            self._rows = []
            self._idx = 0
            return

        raise AssertionError(f"Unexpected SQL in FakeDB: {norm_sql}")

    def fetchone(self) -> dict[str, Any] | None:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self) -> list[dict[str, Any]]:
        rows = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rows


class FakeConnection:
    def __init__(self, db: "FakeDB") -> None:
        self.db = db

    def __enter__(self) -> "FakeConnection":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.db)


class FakeDB:
    def __init__(self) -> None:
        self.partners: dict[int, dict[str, Any]] = {}
        self.users: dict[int, dict[str, Any]] = {}
        self.transactions: list[dict[str, Any]] = []
        self.wa_logs: list[dict[str, Any]] = []
        self.queries: list[tuple[str, tuple[Any, ...]]] = []
        self.allow_res_users = True

    def connect(self, _db_url: str, **_kwargs: Any) -> FakeConnection:
        return FakeConnection(self)


def _extract_otp_from_wa_message(msg: str) -> str:
    m = re.search(r"\*(\d{6})\*", msg)
    assert m, f"No 6-digit OTP found in message: {msg}"
    return m.group(1)


class AuthBridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.priv_dir = Path(self.tmp.name)
        self.db = FakeDB()
        # Partner 1: inactive duplicate phone (must be ignored!)
        self.db.partners[1] = {
            "id": 1,
            "name": "Archived Customer",
            "phone": "081234567890",
            "company_id": 34,
            "wallet_balance": 999999,
            "is_member_active": True,
            "wallet_pin": None,
            "active": False,
        }
        # Partner 2: active customer with wallet, no PIN yet
        self.db.partners[2] = {
            "id": 2,
            "name": "Siti Rahma",
            "phone": "+62 812-3456-7890",
            "company_id": 34,
            "wallet_balance": 125000,
            "is_member_active": False,
            "wallet_pin": None,
            "active": True,
        }
        # Partner 3: active customer linked to ERP user, PIN already set
        self.db.partners[3] = {
            "id": 3,
            "name": "Staff Cashier",
            "phone": "081299998888",
            "company_id": 34,
            "wallet_balance": 50000,
            "is_member_active": True,
            "wallet_pin": auth_bridge.hash_wallet_pin("654321"),
            "active": True,
        }
        self.db.users[8] = {
            "id": 8,
            "login": "staff@example.com",
            "active": True,
            "partner_id": 3,
        }
        # Clear module-level OTP / rate limit state between tests
        with auth_bridge._lock:
            auth_bridge._otps.clear()
            auth_bridge._codes.clear()
            auth_bridge._phone_hits.clear()
            auth_bridge._ip_hits.clear()

        self.patcher = mock.patch.object(auth_bridge.psycopg, "connect", side_effect=self.db.connect)
        self.patcher.start()
        self.srv = auth_bridge.start_auth_bridge(
            "postgres://fake",
            host="127.0.0.1",
            port=0,
            priv_dir=self.priv_dir,
        )
        self.port = self.srv.server_address[1]

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.patcher.stop()
        self.tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, http.client.HTTPMessage, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = dict(headers or {})
            payload = body.encode("utf-8") if isinstance(body, str) else body
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, resp.headers, data
        finally:
            conn.close()

    def _extract_cookie(self, headers: http.client.HTTPMessage) -> str:
        raw = headers.get_all("Set-Cookie") or []
        for item in raw:
            if item.startswith("wa_portal_sid="):
                return item.split(";", 1)[0]
        self.fail(f"wa_portal_sid cookie not set in headers: {raw}")

    def _extract_csrf_token(self, html_text: str) -> str:
        m = re.search(r'<input[^>]+name="csrf_token"[^>]+value="([^"]+)"', html_text)
        self.assertIsNotNone(m, "Expected hidden csrf_token input in HTML form")
        assert m is not None
        return m.group(1)

    def test_hash_wallet_pin_exact_six_digits_pbkdf2(self) -> None:
        hashed = auth_bridge.hash_wallet_pin("012345")
        self.assertTrue(hashed.startswith("$pbkdf2-sha256$100000$"))
        parts = hashed.split("$")
        self.assertEqual(len(parts), 5)
        salt = base64.b64decode(parts[3] + "==")
        tag = base64.b64decode(parts[4] + "==")
        computed = hashlib.pbkdf2_hmac("sha256", b"012345", salt, 100_000, dklen=32)
        self.assertEqual(tag, computed)

        for bad in ("", "1234", "12345", "1234567", "12345a", "abcdef", "١٢٣٤٥٦"):
            with self.assertRaises(ValueError):
                auth_bridge.hash_wallet_pin(bad)

    def test_find_partner_filters_active_and_orders_member_active(self) -> None:
        found = auth_bridge._find_partner("postgres://fake", "6281234567890")
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["id"], 2)

        # Add a second active partner with same phone and is_member_active=True -> preferred
        self.db.partners[4] = {
            "id": 4,
            "name": "Siti Member Aktif",
            "phone": "081234567890",
            "company_id": 34,
            "wallet_balance": 200000,
            "is_member_active": True,
            "wallet_pin": auth_bridge.hash_wallet_pin("111222"),
            "active": True,
        }
        found2 = auth_bridge._find_partner("postgres://fake", "6281234567890")
        assert found2 is not None
        self.assertEqual(found2["id"], 4)

    def test_stateless_portal_cookie_persists_across_server_restart(self) -> None:
        secret_path = self.priv_dir / "wa-portal-secret"
        self.assertTrue(secret_path.is_file())
        self.assertEqual(stat.S_IMODE(secret_path.stat().st_mode), 0o600)

        # Login via JSON API
        status, _, _ = self._req(
            "POST",
            "/web/login/wa_send_otp",
            body=json.dumps({"phone": "081234567890"}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        otp = _extract_otp_from_wa_message(self.db.wa_logs[-1]["message"])

        status, hdrs, body = self._req(
            "POST",
            "/web/login/wa_verify_otp",
            body=json.dumps({"phone": "081234567890", "otp_code": otp}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        cookie = self._extract_cookie(hdrs)
        self.assertTrue(json.loads(body)["success"])

        # Restart auth_bridge server pointing at the exact same priv_dir
        self.srv.shutdown()
        self.srv.server_close()
        self.srv = auth_bridge.start_auth_bridge(
            "postgres://fake",
            host="127.0.0.1",
            port=0,
            priv_dir=self.priv_dir,
        )
        self.port = self.srv.server_address[1]

        status, _, html_bytes = self._req("GET", "/my", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertIn("Siti Rahma", html_bytes.decode("utf-8"))

        # Tampered cookie must fail
        tampered = cookie[:-4] + ("AAAA" if not cookie.endswith("AAAA") else "BBBB")
        status, hdrs, _ = self._req("GET", "/my", headers={"Cookie": tampered})
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/web/wallet")

    def test_qr_endpoints_return_valid_png(self) -> None:
        for path in ("/web/wallet/qr.png", "/web/reset_pin/qr.png"):
            status, hdrs, data = self._req("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(hdrs.get("Content-Type"), "image/png")
            self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_jsonrpc_and_magic_link_login_and_safe_redirect(self) -> None:
        # JSON-RPC format matching Odoo frontend
        rpc_req = {
            "jsonrpc": "2.0",
            "method": "call",
            "id": 42,
            "params": {
                "phone": "081234567890",
                "purpose": "reset_pin",
                "redirect": "/my/wallet?reset_pin=1",
            },
        }
        status, _, data = self._req(
            "POST",
            "/web/login/wa_send_otp",
            body=json.dumps(rpc_req),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        resp_obj = json.loads(data)
        self.assertEqual(resp_obj["id"], 42)
        self.assertTrue(resp_obj["result"]["success"])

        wa_msg = self.db.wa_logs[-1]["message"]
        self.assertIn("/web/login/wa_token?", wa_msg)
        link_match = re.search(r"(https?://\S+/web/login/wa_token\?\S+)", wa_msg)
        self.assertIsNotNone(link_match)
        parsed = urllib.parse.urlparse(link_match.group(1))
        qs = urllib.parse.parse_qs(parsed.query)
        token = qs["token"][0]
        phone = qs["phone"][0]

        # Open redirect attempt in wa_token must fall back to /my/wallet
        evil_query = urllib.parse.urlencode({"token": token, "phone": phone, "redirect": "//evil.example/steal"})
        status, hdrs, _ = self._req("GET", f"/web/login/wa_token?{evil_query}")
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/my/wallet")
        cookie = self._extract_cookie(hdrs)
        self.assertTrue(cookie.startswith("wa_portal_sid="))

        # Invalid token redirects safely
        status, hdrs, _ = self._req("GET", "/web/login/wa_token?token=000000&phone=081234567890")
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/web/wallet?error=invalid_token")

    def test_oidc_authorize_also_sets_portal_cookie(self) -> None:
        verifier = "test-verifier-string-1234567890"
        challenge = auth_bridge._b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        common = {
            "client_id": auth_bridge.CLIENT_ID,
            "redirect_uri": auth_bridge.ALLOWED_REDIRECT,
            "state": "st-1",
            "nonce": "nc-1",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "openid",
        }
        status, _, _ = self._req(
            "POST",
            "/wa-auth/authorize",
            body=urllib.parse.urlencode({**common, "step": "send", "phone": "081299998888"}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 200)
        otp = _extract_otp_from_wa_message(self.db.wa_logs[-1]["message"])

        status, hdrs, _ = self._req(
            "POST",
            "/wa-auth/authorize",
            body=urllib.parse.urlencode({**common, "step": "verify", "phone": "081299998888", "otp": otp}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 302)
        self.assertTrue(hdrs.get("Location", "").startswith(auth_bridge.ALLOWED_REDIRECT))
        cookie = self._extract_cookie(hdrs)

        # Cookie immediately works on /my/home
        status, _, body = self._req("GET", "/my/home", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertIn("Staff Cashier", body.decode("utf-8"))

    def test_my_wallet_wording_forced_modal_pagination_sortby_and_change_pin(self) -> None:
        # Insert 25 transactions for partner 2 to test pagination (20 per page) & sorting
        for i in range(1, 26):
            self.db.transactions.append(
                {
                    "id": i,
                    "customer_id": 2,
                    "tx_type": "Credit" if i % 2 == 0 else "Debit",
                    "amount": i * 1000,
                    "signed_amount": i * 1000 if i % 2 == 0 else -i * 1000,
                    "description": f"Tx #{i:02d}",
                    "currency": "IDR",
                    "pos_order": f"CB1/{i:04d}",
                    "create_date": f"2026-12-{(i % 28) + 1:02d} 10:00:00",
                }
            )

        # Authenticate partner 2
        self._req(
            "POST",
            "/web/login/wa_send_otp",
            body=json.dumps({"phone": "081234567890"}),
            headers={"Content-Type": "application/json"},
        )
        otp = _extract_otp_from_wa_message(self.db.wa_logs[-1]["message"])
        _, hdrs, _ = self._req(
            "POST",
            "/web/login/wa_verify_otp",
            body=json.dumps({"phone": "081234567890", "otp_code": otp}),
            headers={"Content-Type": "application/json"},
        )
        cookie = self._extract_cookie(hdrs)

        # Page 1: forced PIN modal shown because is_member_active=False
        status, _, data = self._req("GET", "/my/wallet", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        page1 = data.decode("utf-8")
        self.assertIn("Syarat &amp; Ketentuan Penggunaan Wallet", page1)
        self.assertIn("Saldo Wallet", page1)
        self.assertIn("Manage PIN", page1)
        self.assertIn("forcePinModal", page1)
        self.assertIn("/my/wallet/page/2", page1)
        csrf_token = self._extract_csrf_token(page1)

        # Page 2 with sortby=amount
        status, _, data2 = self._req("GET", "/my/wallet/page/2?sortby=amount", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        page2 = data2.decode("utf-8")
        self.assertIn("Tx #05", page2)
        self.assertNotIn("Tx #25", page2)

        # Invalid 4-digit PIN rejected
        status, hdrs, _ = self._req(
            "POST",
            "/my/wallet/change_pin",
            body=urllib.parse.urlencode(
                {"csrf_token": csrf_token, "new_pin": "1234", "confirm_pin": "1234", "from_reset_pin": "1"}
            ),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie},
        )
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/my/wallet?error=pin_invalid&reset_pin=1")

        # Mismatched 6-digit PIN rejected
        status, hdrs, _ = self._req(
            "POST",
            "/my/wallet/change_pin",
            body=urllib.parse.urlencode({"csrf_token": csrf_token, "new_pin": "123456", "confirm_pin": "654321"}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie},
        )
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/my/wallet?error=pin_mismatch")

        # Valid 6-digit PIN accepted and stored as PBKDF2-HMAC-SHA256
        status, hdrs, _ = self._req(
            "POST",
            "/my/wallet/change_pin",
            body=urllib.parse.urlencode({"csrf_token": csrf_token, "new_pin": "123456", "confirm_pin": "123456"}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie},
        )
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/my/wallet?success=pin_changed")
        self.assertTrue(self.db.partners[2]["is_member_active"])
        self.assertTrue(str(self.db.partners[2]["wallet_pin"]).startswith("$pbkdf2-sha256$100000$"))

        # Now /my/wallet no longer shows forcePinModal
        status, _, data_after = self._req("GET", "/my/wallet?success=pin_changed", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        html_after = data_after.decode("utf-8")
        self.assertNotIn("forcePinModal", html_after)
        self.assertIn("PIN updated successfully!", html_after)

        # /my/security change PIN redirects back to /my/security
        status, _, sec_html = self._req("GET", "/my/security", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        sec_text = sec_html.decode("utf-8")
        self.assertIn("/web/reset_password", sec_text)
        sec_csrf = self._extract_csrf_token(sec_text)
        status, hdrs, _ = self._req(
            "POST",
            "/my/wallet/change_pin",
            body=urllib.parse.urlencode(
                {"csrf_token": sec_csrf, "new_pin": "246810", "confirm_pin": "246810", "redirect": "/my/security"}
            ),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie},
        )
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/my/security?success=pin_changed")

    def test_web_reset_pin_set_pin_enforces_six_digits(self) -> None:
        self._req(
            "POST",
            "/web/login/wa_send_otp",
            body=json.dumps({"phone": "081234567890"}),
            headers={"Content-Type": "application/json"},
        )
        otp = _extract_otp_from_wa_message(self.db.wa_logs[-1]["message"])
        _, hdrs, _ = self._req(
            "POST",
            "/web/login/wa_verify_otp",
            body=json.dumps({"phone": "081234567890", "otp_code": otp}),
            headers={"Content-Type": "application/json"},
        )
        cookie = self._extract_cookie(hdrs)
        _, _, wallet_bytes = self._req("GET", "/my/wallet?reset_pin=1", headers={"Cookie": cookie})
        csrf_token = self._extract_csrf_token(wallet_bytes.decode("utf-8"))

        status, hdrs, _ = self._req(
            "POST",
            "/web/reset_pin",
            body=urllib.parse.urlencode({"step": "set_pin", "csrf_token": csrf_token, "pin1": "1234", "pin2": "1234"}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie},
        )
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/my/wallet?error=pin_invalid&reset_pin=1")

        status, hdrs, _ = self._req(
            "POST",
            "/web/reset_pin",
            body=urllib.parse.urlencode({"step": "set_pin", "csrf_token": csrf_token, "pin1": "987654", "pin2": "987654"}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie},
        )
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/my/wallet?success=pin_changed")

    def test_reset_password_customer_vs_erp_user(self) -> None:
        # 1. Wallet-only customer (partner 2, no res_users) -> redirects to /my/wallet?reset_pin=1
        self._req(
            "POST",
            "/web/reset_password",
            body=urllib.parse.urlencode({"step": "send", "phone": "081234567890"}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        otp_cust = _extract_otp_from_wa_message(self.db.wa_logs[-1]["message"])
        status, hdrs, _ = self._req(
            "POST",
            "/web/reset_password",
            body=urllib.parse.urlencode({"step": "verify", "phone": "081234567890", "otp": otp_cust}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/my/wallet?reset_pin=1")
        self._extract_cookie(hdrs)

        # 2. ERP user (partner 3 -> user 8) -> sets cookie and shows OIDC /erp/login CTA + Change Password guidance
        self._req(
            "POST",
            "/web/reset_password",
            body=urllib.parse.urlencode({"step": "send", "phone": "081299998888"}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        otp_user = _extract_otp_from_wa_message(self.db.wa_logs[-1]["message"])
        status, hdrs, body = self._req(
            "POST",
            "/web/reset_password",
            body=urllib.parse.urlencode({"step": "verify", "phone": "081299998888", "otp": otp_user}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 200)
        self._extract_cookie(hdrs)
        text = body.decode("utf-8")
        self.assertIn("staff@example.com", text)
        self.assertIn("Masuk ke ERP via WhatsApp OTP", text)
        self.assertIn('href="/erp/login"', text)
        self.assertIn("Change Password", text)

    def test_entry_pages_prefill_and_authenticated_redirect(self) -> None:
        status, _, data = self._req("GET", "/web/wallet?phone=0812345")
        self.assertEqual(status, 200)
        self.assertIn('value="0812345"', data.decode("utf-8"))

        status, _, data = self._req("GET", "/web/reset_pin?phone=0812345")
        self.assertEqual(status, 200)
        self.assertIn('value="0812345"', data.decode("utf-8"))

        # Unauthenticated /my redirects to /web/wallet
        status, hdrs, _ = self._req("GET", "/my")
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/web/wallet")

    def test_csrf_token_required_and_bound_to_session(self) -> None:
        self._req(
            "POST",
            "/web/login/wa_send_otp",
            body=json.dumps({"phone": "081234567890"}),
            headers={"Content-Type": "application/json"},
        )
        otp2 = _extract_otp_from_wa_message(self.db.wa_logs[-1]["message"])
        _, hdrs2, _ = self._req(
            "POST",
            "/web/login/wa_verify_otp",
            body=json.dumps({"phone": "081234567890", "otp_code": otp2}),
            headers={"Content-Type": "application/json"},
        )
        cookie2 = self._extract_cookie(hdrs2)

        # Authenticate partner 3 to obtain a foreign CSRF token
        self._req(
            "POST",
            "/web/login/wa_send_otp",
            body=json.dumps({"phone": "081299998888"}),
            headers={"Content-Type": "application/json"},
        )
        otp3 = _extract_otp_from_wa_message(self.db.wa_logs[-1]["message"])
        _, hdrs3, _ = self._req(
            "POST",
            "/web/login/wa_verify_otp",
            body=json.dumps({"phone": "081299998888", "otp_code": otp3}),
            headers={"Content-Type": "application/json"},
        )
        cookie3 = self._extract_cookie(hdrs3)
        _, _, sec3_bytes = self._req("GET", "/my/security", headers={"Cookie": cookie3})
        foreign_csrf = self._extract_csrf_token(sec3_bytes.decode("utf-8"))

        # Missing CSRF token on /my/wallet/change_pin -> 403
        status, _, _ = self._req(
            "POST",
            "/my/wallet/change_pin",
            body=urllib.parse.urlencode({"new_pin": "111111", "confirm_pin": "111111"}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie2},
        )
        self.assertEqual(status, 403)
        self.assertIsNone(self.db.partners[2]["wallet_pin"])

        # Foreign session CSRF token on /my/wallet/change_pin -> 403
        status, _, _ = self._req(
            "POST",
            "/my/wallet/change_pin",
            body=urllib.parse.urlencode({"csrf_token": foreign_csrf, "new_pin": "111111", "confirm_pin": "111111"}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie2},
        )
        self.assertEqual(status, 403)
        self.assertIsNone(self.db.partners[2]["wallet_pin"])

        # Missing CSRF token on /web/reset_pin (step=set_pin) -> 403
        status, _, _ = self._req(
            "POST",
            "/web/reset_pin",
            body=urllib.parse.urlencode({"step": "set_pin", "pin1": "111111", "pin2": "111111"}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie2},
        )
        self.assertEqual(status, 403)

    def test_post_origin_sec_fetch_site_and_json_content_type_checks(self) -> None:
        # Sec-Fetch-Site: cross-site rejected on form POST and JSON POST
        status, _, _ = self._req(
            "POST",
            "/web/wallet",
            body=urllib.parse.urlencode({"step": "send", "phone": "081234567890"}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)

        status, _, data = self._req(
            "POST",
            "/web/login/wa_send_otp",
            body=json.dumps({"phone": "081234567890"}),
            headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)
        self.assertFalse(json.loads(data)["success"])

        # Mismatched Origin / Referer / null Origin rejected with 403
        for hdr_name, hdr_val in (
            ("Origin", "https://evil.example"),
            ("Origin", "null"),
            ("Referer", "https://evil.example/phish.html"),
        ):
            status, _, _ = self._req(
                "POST",
                "/web/login/wa_send_otp",
                body=json.dumps({"phone": "081234567890"}),
                headers={"Content-Type": "application/json", hdr_name: hdr_val},
            )
            self.assertEqual(status, 403, f"Expected 403 for {hdr_name}={hdr_val}")

        # Same-origin loopback and PUBLIC_ORIGIN succeed
        status, _, _ = self._req(
            "POST",
            "/web/login/wa_send_otp",
            body=json.dumps({"phone": "081234567890"}),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Origin": f"http://127.0.0.1:{self.port}",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        self.assertEqual(status, 200)

        # Missing or non-JSON Content-Type rejected with 415 on JSON endpoints
        for endpoint in ("/web/login/wa_send_otp", "/web/login/wa_verify_otp"):
            for bad_ctype in ("text/plain", "application/x-www-form-urlencoded", ""):
                hdrs = {"Content-Type": bad_ctype} if bad_ctype else {}
                status, _, data = self._req("POST", endpoint, body="{}", headers=hdrs)
                self.assertEqual(status, 415, f"Expected 415 for {endpoint} with {bad_ctype!r}")
                self.assertFalse(json.loads(data)["success"])

        # Server-to-server /wa-auth/token remains exempt from Origin check
        basic = base64.b64encode(
            f"{auth_bridge.CLIENT_ID}:wrong-secret".encode("utf-8")
        ).decode("ascii")
        status, _, _ = self._req(
            "POST",
            "/wa-auth/token",
            body="grant_type=authorization_code",
            headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 401)

    def test_wa_token_request_logs_redact_otp_token(self) -> None:
        self._req(
            "POST",
            "/web/login/wa_send_otp",
            body=json.dumps({"phone": "081234567890"}),
            headers={"Content-Type": "application/json"},
        )
        otp = _extract_otp_from_wa_message(self.db.wa_logs[-1]["message"])

        with self.assertLogs(auth_bridge.log, level="INFO") as cm:
            status, _, _ = self._req("GET", f"/web/login/wa_token?token={otp}&phone=6281234567890")
        self.assertEqual(status, 302)
        joined = "\n".join(cm.output)
        self.assertNotIn(otp, joined)
        self.assertIn("token=[REDACTED]", joined)

    def test_archived_partner_rejected_on_pin_update(self) -> None:
        self._req(
            "POST",
            "/web/login/wa_send_otp",
            body=json.dumps({"phone": "081234567890"}),
            headers={"Content-Type": "application/json"},
        )
        otp = _extract_otp_from_wa_message(self.db.wa_logs[-1]["message"])
        _, hdrs, _ = self._req(
            "POST",
            "/web/login/wa_verify_otp",
            body=json.dumps({"phone": "081234567890", "otp_code": otp}),
            headers={"Content-Type": "application/json"},
        )
        cookie = self._extract_cookie(hdrs)
        _, _, wallet_bytes = self._req("GET", "/my/wallet", headers={"Cookie": cookie})
        csrf_token = self._extract_csrf_token(wallet_bytes.decode("utf-8"))

        # Archive partner 2 before PIN change submit
        self.db.partners[2]["active"] = False
        status, hdrs, _ = self._req(
            "POST",
            "/my/wallet/change_pin",
            body=urllib.parse.urlencode({"csrf_token": csrf_token, "new_pin": "123456", "confirm_pin": "123456"}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie},
        )
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/web/wallet")
        set_cookie = " ".join(hdrs.get_all("Set-Cookie") or [])
        self.assertIn("Max-Age=0", set_cookie)
        self.assertIsNone(self.db.partners[2]["wallet_pin"])

    def test_in_memory_expired_entries_are_pruned(self) -> None:
        past = time.time() - 3600
        with auth_bridge._lock:
            auth_bridge._otps["6281111111111"] = {"hash": "x", "salt": "y", "exp": past, "attempts": 0}
            auth_bridge._codes["expired-code"] = {
                "sub": "wa:6281111111111",
                "nonce": "n",
                "challenge": "c",
                "redirect_uri": auth_bridge.ALLOWED_REDIRECT,
                "exp": past,
            }
            auth_bridge._phone_hits["6281111111111"] = [past]
            auth_bridge._ip_hits["10.0.0.1"] = [past]

        auth_bridge._check_rate_limit("6281234567890", "127.0.0.1")
        with auth_bridge._lock:
            self.assertNotIn("6281111111111", auth_bridge._otps)
            self.assertNotIn("expired-code", auth_bridge._codes)
            self.assertNotIn("6281111111111", auth_bridge._phone_hits)
            self.assertNotIn("10.0.0.1", auth_bridge._ip_hits)

    def test_burst_20_concurrent_tcp_connections(self) -> None:
        def _hit() -> int:
            status, _, data = self._req("GET", "/wa-auth/.well-known/openid-configuration")
            self.assertEqual(status, 200)
            self.assertIn("issuer", json.loads(data))
            return status

        with ThreadPoolExecutor(max_workers=20) as pool:
            futures = [pool.submit(_hit) for _ in range(25)]
            results = [f.result(timeout=10) for f in futures]
        self.assertEqual(results, [200] * 25)


if __name__ == "__main__":
    unittest.main()
