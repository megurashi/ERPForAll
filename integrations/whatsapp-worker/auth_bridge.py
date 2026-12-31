# SPDX-License-Identifier: MIT OR Apache-2.0
"""WhatsApp OTP HTTP bridge for ERPForAll OIDC sign-in, Customer Portal, Wallet, and PIN/Password Reset.

Serves loopback-only HTTP behind Caddy on:
  - /wa-auth/*            (OIDC Authorization Code + PKCE S256 + EdDSA ID token for erp-server)
  - /my, /my/home         (Customer portal overview)
  - /my/wallet*           (Customer wallet balance, T&C, Manage PIN, forced PIN modal, paginated ledger)
  - /my/security          (Customer wallet PIN & password security page)
  - /web/wallet*          (Wallet OTP entry, QR code PNG, logout)
  - /web/reset_pin*       (Wallet PIN reset OTP entry, QR code PNG)
  - /web/reset_password*  (Password/PIN reset entry via WhatsApp OTP)
  - /web/login/wa_*       (JSON-RPC/JSON OTP send/verify & magic-link token endpoints)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import io
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import urllib.parse
from decimal import Decimal
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
import qrcode
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

log = logging.getLogger("wa-auth-bridge")

PUBLIC_ORIGIN = os.environ.get("WA_PUBLIC_ORIGIN", "https://erp.example.com").rstrip("/")
ISSUER = f"{PUBLIC_ORIGIN}/wa-auth"
ALLOWED_REDIRECT = f"{PUBLIC_ORIGIN}/erp/login/external/callback"
CLIENT_ID = os.environ.get("WA_OIDC_CLIENT_ID", "erpforall-wa")
KEY_ID = "sultan-wa-1"
BIND_HOST = os.environ.get("WA_AUTH_BIND_HOST", "127.0.0.1")
BIND_PORT = int(os.environ.get("WA_AUTH_BIND_PORT", "8067"))
PRIV_DIR = Path(os.environ.get("WA_PRIV_DIR", "/root/.erpforall/sultan/private"))
OIDC_SECRET_FILE = PRIV_DIR / "oidc-client-secret"
OIDC_PRIVKEY_FILE = PRIV_DIR / "oidc-private.pem"
OIDC_JWKS_FILE = PRIV_DIR / "oidc-signing-keys.json"
PORTAL_SECRET_FILE = PRIV_DIR / "wa-portal-secret"
PORTAL_COOKIE_NAME = "wa_portal_sid"

OTP_TTL_SECONDS = 300
CODE_TTL_SECONDS = 120
SESSION_TTL_SECONDS = 3600
RATE_WINDOW_SECONDS = 900
MAX_OTP_PER_PHONE = 5
MAX_OTP_PER_IP = 10
PORTAL_PAGE_SIZE = 20
MAX_TRACKED_ENTRIES = 10_000

_PIN_RE = re.compile(r"^\d{6}$")
_WALLET_PAGE_RE = re.compile(r"^/my/wallet/page/(\d+)$")
_SENSITIVE_LOG_RE = re.compile(
    r"([?&](?:token|otp|otp_code|code|pin|new_pin|confirm_pin|pin1|pin2|secret|client_secret|code_verifier)=)([^&\s\"]+)",
    re.IGNORECASE,
)
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

_lock = threading.Lock()
# phone -> {"hash": str, "salt": str, "exp": float, "attempts": int}
_otps: dict[str, dict[str, Any]] = {}
# code -> {"sub": str, "nonce": str, "challenge": str, "redirect_uri": str, "exp": float}
_codes: dict[str, dict[str, Any]] = {}
_phone_hits: dict[str, list[float]] = {}
_ip_hits: dict[str, list[float]] = {}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: str) -> bytes:
    pad = "=" * ((4 - len(raw) % 4) % 4)
    return base64.urlsafe_b64decode(raw + pad)


def _b64std_nopad(data: bytes) -> str:
    return base64.b64encode(data).rstrip(b"=").decode("ascii")


def normalize_phone(raw: str) -> str | None:
    digits = "".join(ch for ch in (raw or "") if ch.isascii() and ch.isdigit())
    if len(digits) < 7:
        return None
    if digits.startswith("62"):
        return digits
    if digits.startswith("0"):
        return "62" + digits[1:]
    return "62" + digits


def _safe_redirect(raw: str | None, default: str = "/my/wallet") -> str:
    if not isinstance(raw, str):
        return default
    candidate = raw.strip()
    if not candidate or len(candidate) > 512:
        return default
    if any(ch in candidate for ch in ("\r", "\n", "\x00", "\\")):
        return default
    if not candidate.startswith("/") or candidate.startswith("//"):
        return default
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
        return default
    return candidate


def hash_wallet_pin(raw_pin: str) -> str:
    """Hash a 6-digit numeric Wallet PIN using PBKDF2-HMAC-SHA256 matching wallet.rs."""
    pin = (raw_pin or "").strip()
    if not (pin.isascii() and _PIN_RE.match(pin)):
        raise ValueError("PIN harus berupa 6 digit angka.")
    salt = secrets.token_bytes(16)
    tag = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, 100_000, dklen=32)
    return f"$pbkdf2-sha256$100000${_b64std_nopad(salt)}${_b64std_nopad(tag)}"


def load_or_create_portal_secret(priv_dir: Path | None = None) -> bytes:
    """Load or create a persistent 32-byte HMAC-SHA256 secret (mode 0600)."""
    base_dir = priv_dir or PRIV_DIR
    secret_file = base_dir / "wa-portal-secret"
    base_dir.mkdir(parents=True, exist_ok=True)
    if not secret_file.is_file() or secret_file.stat().st_size == 0:
        old = os.umask(0o077)
        try:
            key = secrets.token_bytes(32)
            secret_file.write_bytes(key)
            os.chmod(secret_file, 0o600)
        finally:
            os.umask(old)
        return key
    raw = secret_file.read_bytes()
    if len(raw) == 32:
        return raw
    stripped = raw.strip()
    if len(stripped) == 64:
        try:
            return bytes.fromhex(stripped.decode("ascii"))
        except ValueError:
            pass
    return hashlib.sha256(raw).digest()


def sign_portal_session(
    secret_key: bytes,
    partner_id: int,
    phone: str,
    company_id: int | None = None,
    user_id: int | None = None,
    ttl_seconds: int = SESSION_TTL_SECONDS,
) -> str:
    payload = {
        "partner_id": int(partner_id),
        "phone": str(phone),
        "company_id": int(company_id) if company_id is not None else None,
        "user_id": int(user_id) if user_id is not None else None,
        "exp": int(time.time()) + int(ttl_seconds),
    }
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret_key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url(sig)}"


def verify_portal_session(secret_key: bytes, token: str) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    parts = token.split(".", 1)
    if len(parts) != 2:
        return None
    payload_b64, sig_b64 = parts
    try:
        expected_sig = hmac.new(secret_key, payload_b64.encode("ascii"), hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(actual_sig, expected_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        exp = int(payload.get("exp", 0))
        partner_id = int(payload["partner_id"])
        phone = str(payload["phone"])
    except Exception:
        return None
    if not phone or partner_id <= 0 or time.time() > exp:
        return None
    return {
        "partner_id": partner_id,
        "phone": phone,
        "company_id": int(payload["company_id"]) if payload.get("company_id") is not None else None,
        "user_id": int(payload["user_id"]) if payload.get("user_id") is not None else None,
        "exp": exp,
    }


def _portal_cookie_header(token: str, max_age: int = SESSION_TTL_SECONDS) -> str:
    return f"{PORTAL_COOKIE_NAME}={token}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age={max_age}"


def generate_csrf_token(secret_key: bytes, cookie_token: str, partner_id: int) -> str:
    msg = f"csrf:{cookie_token}:{int(partner_id)}".encode("utf-8")
    return _b64url(hmac.new(secret_key, msg, hashlib.sha256).digest())


def verify_csrf_token(secret_key: bytes, cookie_token: str, partner_id: int, submitted: str) -> bool:
    if not cookie_token or not submitted:
        return False
    expected = generate_csrf_token(secret_key, cookie_token, partner_id)
    return hmac.compare_digest(submitted.strip(), expected)


def _redact_log_text(text: str) -> str:
    return _SENSITIVE_LOG_RE.sub(r"\1[REDACTED]", text)


def load_or_create_oidc_keys(priv_dir: Path | None = None) -> tuple[Ed25519PrivateKey, str]:
    base_dir = priv_dir or PRIV_DIR
    secret_file = base_dir / "oidc-client-secret"
    privkey_file = base_dir / "oidc-private.pem"
    jwks_file = base_dir / "oidc-signing-keys.json"

    base_dir.mkdir(parents=True, exist_ok=True)
    if not secret_file.is_file() or secret_file.stat().st_size == 0:
        old = os.umask(0o077)
        try:
            secret_file.write_text(secrets.token_hex(32), encoding="utf-8")
            os.chmod(secret_file, 0o600)
        finally:
            os.umask(old)
    client_secret = secret_file.read_text(encoding="utf-8").strip()

    if privkey_file.is_file():
        priv = serialization.load_pem_private_key(privkey_file.read_bytes(), password=None)
        assert isinstance(priv, Ed25519PrivateKey)
    else:
        priv = Ed25519PrivateKey.generate()
        pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        old = os.umask(0o077)
        try:
            privkey_file.write_bytes(pem)
            os.chmod(privkey_file, 0o600)
        finally:
            os.umask(old)

    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    jwks = {
        "keys": [
            {
                "kty": "OKP",
                "crv": "Ed25519",
                "alg": "EdDSA",
                "use": "sig",
                "kid": KEY_ID,
                "x": _b64url(pub_bytes),
            }
        ]
    }
    jwks_file.write_text(json.dumps(jwks, indent=2) + "\n", encoding="utf-8")
    os.chmod(jwks_file, 0o644)
    return priv, client_secret


def sign_id_token(priv: Ed25519PrivateKey, sub: str, nonce: str) -> str:
    now = int(time.time())
    header = {"alg": "EdDSA", "typ": "JWT", "kid": KEY_ID}
    payload = {
        "iss": ISSUER,
        "sub": sub,
        "aud": CLIENT_ID,
        "nonce": nonce,
        "iat": now,
        "exp": now + 300,
    }
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        + "."
        + _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    ).encode("ascii")
    sig = priv.sign(signing_input)
    return signing_input.decode("ascii") + "." + _b64url(sig)


def render_qr_png(url: str) -> bytes:
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=12,
        border=4,
    )
    qr.add_data(url)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
    return buf.getvalue()


def _prune_hits(bucket: dict[str, list[float]], key: str, now: float) -> list[float]:
    arr = [t for t in bucket.get(key, []) if now - t < RATE_WINDOW_SECONDS]
    if arr:
        bucket[key] = arr
    else:
        bucket.pop(key, None)
    return arr


def _prune_state_locked(now: float) -> None:
    expired_otps = [k for k, v in _otps.items() if now > v["exp"] or v.get("attempts", 0) >= 5]
    for k in expired_otps:
        _otps.pop(k, None)
    if len(_otps) > MAX_TRACKED_ENTRIES:
        overflow = sorted(_otps.items(), key=lambda item: item[1]["exp"])[: len(_otps) - MAX_TRACKED_ENTRIES]
        for k, _ in overflow:
            _otps.pop(k, None)

    expired_codes = [k for k, v in _codes.items() if now > v["exp"]]
    for k in expired_codes:
        _codes.pop(k, None)
    if len(_codes) > MAX_TRACKED_ENTRIES:
        overflow_codes = sorted(_codes.items(), key=lambda item: item[1]["exp"])[: len(_codes) - MAX_TRACKED_ENTRIES]
        for k, _ in overflow_codes:
            _codes.pop(k, None)

    for bucket in (_phone_hits, _ip_hits):
        stale_keys: list[str] = []
        for k, timestamps in bucket.items():
            fresh = [t for t in timestamps if now - t < RATE_WINDOW_SECONDS]
            if fresh:
                bucket[k] = fresh
            else:
                stale_keys.append(k)
        for k in stale_keys:
            bucket.pop(k, None)
        if len(bucket) > MAX_TRACKED_ENTRIES:
            oldest = sorted(bucket.items(), key=lambda item: item[1][-1] if item[1] else 0.0)[
                : len(bucket) - MAX_TRACKED_ENTRIES
            ]
            for k, _ in oldest:
                bucket.pop(k, None)


def _check_rate_limit(phone: str, ip: str) -> str | None:
    now = time.time()
    with _lock:
        _prune_state_locked(now)
        ph = _prune_hits(_phone_hits, phone, now)
        iph = _prune_hits(_ip_hits, ip, now)
        if len(ph) >= MAX_OTP_PER_PHONE:
            return "Terlalu banyak permintaan OTP untuk nomor ini. Coba lagi dalam 15 menit."
        if len(iph) >= MAX_OTP_PER_IP:
            return "Terlalu banyak permintaan OTP dari alamat ini. Coba lagi dalam 15 menit."
        ph.append(now)
        iph.append(now)
        _phone_hits[phone] = ph
        _ip_hits[ip] = iph
    return None


def _store_otp(phone: str) -> str:
    otp = f"{secrets.randbelow(1_000_000):06d}"
    salt = secrets.token_hex(16)
    digest = hmac.new(salt.encode("ascii"), otp.encode("ascii"), hashlib.sha256).hexdigest()
    now = time.time()
    with _lock:
        _prune_state_locked(now)
        _otps[phone] = {
            "hash": digest,
            "salt": salt,
            "exp": now + OTP_TTL_SECONDS,
            "attempts": 0,
        }
    return otp


def _verify_otp(phone: str, otp: str) -> bool:
    code = (otp or "").strip()
    if not (code.isascii() and code.isdigit() and len(code) == 6):
        return False
    with _lock:
        entry = _otps.get(phone)
        if not entry:
            return False
        if time.time() > entry["exp"] or entry["attempts"] >= 5:
            _otps.pop(phone, None)
            return False
        entry["attempts"] += 1
        actual = hmac.new(entry["salt"].encode("ascii"), code.encode("ascii"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(actual, entry["hash"]):
            _otps.pop(phone, None)
            return True
    return False


def _find_partner(db_url: str, norm_phone: str) -> dict[str, Any] | None:
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, phone, company_id, wallet_balance, is_member_active
                FROM res_partner
                WHERE active IS TRUE AND phone IS NOT NULL AND btrim(phone) <> ''
                ORDER BY is_member_active DESC, id ASC
                """
            )
            for row in cur.fetchall():
                if normalize_phone(row["phone"]) == norm_phone:
                    return dict(row)
    return None


def _find_partner_by_id(db_url: str, partner_id: int) -> dict[str, Any] | None:
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, phone, company_id, wallet_balance, is_member_active
                FROM res_partner
                WHERE id = %s AND active IS TRUE
                """,
                (int(partner_id),),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def _find_user_by_partner(db_url: str, partner_id: int) -> dict[str, Any] | None:
    try:
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, login, active, partner_id
                    FROM res_users
                    WHERE partner_id = %s AND active IS TRUE
                    ORDER BY id ASC
                    LIMIT 1
                    """,
                    (int(partner_id),),
                )
                row = cur.fetchone()
                return dict(row) if row else None
    except psycopg.Error as exc:
        log.warning("Could not query res_users for partner_id=%s: %s", partner_id, exc)
        return None


def _enqueue_otp_message(
    db_url: str,
    norm_phone: str,
    otp: str,
    purpose: str,
    company_id: int,
    redirect_target: str | None = None,
) -> None:
    default_target = "/my/wallet?reset_pin=1" if purpose == "reset_pin" else "/my/wallet"
    safe_target = _safe_redirect(redirect_target, default=default_target)
    query_params: dict[str, str] = {"token": otp, "phone": norm_phone}
    if safe_target != "/my/wallet":
        query_params["redirect"] = safe_target
    magic_link = f"{PUBLIC_ORIGIN}/web/login/wa_token?{urllib.parse.urlencode(query_params)}"

    if purpose == "reset_pin":
        msg = (
            "*Reset PIN Wallet*\n\n"
            "Masukkan kode OTP ini untuk langsung mengatur PIN baru Anda:\n"
            f"*{otp}*\n\n"
            "Atau klik tautan di bawah ini:\n"
            f"{magic_link}\n\n"
            "Berlaku 5 menit. Jangan bagikan pesan ini kepada siapapun."
        )
    elif purpose == "reset_password":
        msg = (
            "*Reset Password / PIN*\n\n"
            "Masukkan kode OTP ini untuk memverifikasi akun Anda:\n"
            f"*{otp}*\n\n"
            "Atau klik tautan di bawah ini:\n"
            f"{magic_link}\n\n"
            "Berlaku 5 menit. Jangan bagikan pesan ini kepada siapapun."
        )
    elif purpose == "login":
        msg = (
            "*Login ERPForAll*\n\n"
            f"Kode OTP Anda: *{otp}*\n\n"
            "Atau klik tautan portal:\n"
            f"{magic_link}\n\n"
            "Berlaku 5 menit. Jangan bagikan kode ini kepada siapapun."
        )
    else:
        msg = (
            "*Akses Login Customer Portal*\n\n"
            "Klik tautan di bawah ini untuk masuk ke akun Anda:\n"
            f"{magic_link}\n\n"
            "Atau masukkan kode ini jika Anda tidak bisa mengklik tautan:\n"
            f"*{otp}*\n\n"
            "Berlaku 5 menit. Jangan bagikan pesan ini kepada siapapun."
        )

    with psycopg.connect(db_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sultan_whatsapp_log
                  (phone, message, status, message_type, source_model, source_id, attempts, company_id, create_date, write_date)
                VALUES
                  (%s, %s, 'queued', 'otp', 'wa_auth_bridge', 0, 0, %s, NOW(), NOW())
                """,
                (norm_phone, msg, company_id),
            )


def _format_money(amount: Any, currency: str | None = "IDR") -> str:
    cur = (currency or "IDR").strip() or "IDR"
    try:
        dec = Decimal(str(amount or 0))
    except Exception:
        dec = Decimal("0")
    if cur == "IDR":
        if dec == dec.to_integral_value():
            return "Rp " + f"{int(dec):,}".replace(",", ".")
        formatted = f"{dec:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
        return f"Rp {formatted}"
    return f"{cur} {dec:,.2f}"


def _html_page(title: str, body: str, wide: bool = False) -> bytes:
    max_w = "920px" if wide else "460px"
    doc = f"""<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{
    --bg: #f8fafc;
    --card: #ffffff;
    --border: #e2e8f0;
    --text: #0f172a;
    --muted: #475569;
    --primary: #16a34a;
    --primary-dark: #15803d;
    --blue: #0284c7;
    --warn-bg: #fef9c3;
    --warn-border: #fde047;
    --warn-text: #854d0e;
  }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); margin: 0; padding: 20px; }}
  .container {{ max-width: {max_w}; margin: 16px auto; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 22px; box-shadow: 0 4px 16px rgba(15,23,42,.05); margin-bottom: 18px; }}
  .card-header {{ font-weight: 700; font-size: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--border); margin-bottom: 14px; }}
  .grid {{ display: grid; grid-template-columns: 1fr; gap: 18px; }}
  @media (min-width: 768px) {{ .grid-portal {{ grid-template-columns: 320px 1fr; align-items: start; }} }}
  .topbar {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 16px; }}
  .breadcrumb {{ font-size: 13px; color: var(--muted); }}
  .breadcrumb a {{ color: var(--blue); text-decoration: none; }}
  h1 {{ font-size: 21px; margin: 0 0 8px; }}
  h2 {{ font-size: 18px; margin: 0 0 10px; }}
  p.sub {{ color: var(--muted); font-size: 14px; margin: 0 0 16px; line-height: 1.45; }}
  label {{ display: block; font-size: 13px; font-weight: 600; margin: 12px 0 6px; }}
  input {{ width: 100%; padding: 10px 12px; border: 1px solid #cbd5e1; border-radius: 8px; font-size: 15px; }}
  input:focus {{ outline: none; border-color: var(--primary); box-shadow: 0 0 0 3px rgba(22,163,74,.14); }}
  .pin-input {{ text-align: center; letter-spacing: 6px; font-size: 22px; font-weight: 700; }}
  button, .btn {{ display: inline-block; width: 100%; margin-top: 14px; padding: 11px 14px; border: 0; border-radius: 8px; background: var(--primary); color: #fff; font-size: 14px; font-weight: 600; cursor: pointer; text-align: center; text-decoration: none; }}
  button:hover, .btn:hover {{ background: var(--primary-dark); }}
  button:disabled {{ opacity: 0.6; cursor: not-allowed; }}
  button.secondary, .btn.secondary {{ background: #334155; }}
  button.light, .btn.light {{ background: #f1f5f9; color: #0f172a; border: 1px solid #cbd5e1; }}
  .btn-outline {{ background: #fff; color: var(--blue); border: 1px solid var(--blue); }}
  .btn-sm {{ width: auto; padding: 7px 12px; margin-top: 0; font-size: 13px; }}
  .err {{ background: #fee2e2; color: #991b1b; padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-bottom: 12px; }}
  .ok {{ background: #dcfce7; color: #166534; padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-bottom: 12px; }}
  .info {{ background: #e0f2fe; color: #075985; padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-bottom: 12px; }}
  .warn-banner {{ background: var(--warn-bg); border: 1px solid var(--warn-border); color: var(--warn-text); border-radius: 12px; padding: 16px 18px; margin-bottom: 18px; font-size: 13px; line-height: 1.5; }}
  .warn-banner h6 {{ margin: 0 0 8px; font-size: 14px; font-weight: 700; }}
  .warn-banner ul {{ margin: 0; padding-left: 18px; }}
  .warn-banner li {{ margin-bottom: 4px; }}
  .bal {{ font-size: 28px; font-weight: 700; color: var(--primary-dark); margin: 8px 0 4px; }}
  .text-success {{ color: #15803d; font-weight: 600; }}
  .text-danger {{ color: #dc2626; font-weight: 600; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); }}
  th {{ color: var(--muted); font-weight: 600; background: #f8fafc; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
  .links {{ margin-top: 16px; font-size: 13px; text-align: center; display: flex; flex-wrap: wrap; justify-content: center; gap: 12px; }}
  .links a {{ color: var(--blue); text-decoration: none; }}
  .sortbar {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }}
  .sort-pills a {{ display: inline-block; padding: 5px 10px; border-radius: 6px; font-size: 12px; text-decoration: none; color: var(--muted); border: 1px solid var(--border); background: #fff; margin-left: 4px; }}
  .sort-pills a.active {{ background: var(--blue); color: #fff; border-color: var(--blue); }}
  .pager {{ display: flex; justify-content: center; align-items: center; gap: 6px; margin-top: 16px; flex-wrap: wrap; }}
  .pager a, .pager span {{ padding: 6px 11px; border-radius: 6px; font-size: 13px; border: 1px solid var(--border); text-decoration: none; color: var(--text); background: #fff; }}
  .pager span.current {{ background: var(--blue); color: #fff; border-color: var(--blue); font-weight: 600; }}
  .modal-backdrop {{ position: fixed; inset: 0; background: rgba(15,23,42,.55); display: flex; align-items: center; justify-content: center; padding: 16px; z-index: 50; }}
  .modal-box {{ background: #fff; border-radius: 14px; max-width: 440px; width: 100%; overflow: hidden; box-shadow: 0 20px 50px rgba(15,23,42,.25); }}
  .modal-head {{ background: #0284c7; color: #fff; padding: 14px 20px; font-weight: 700; font-size: 16px; }}
  .modal-body {{ padding: 20px; }}
  .hidden {{ display: none; }}
  .wa-box {{ background: linear-gradient(135deg, #f0fdf4 0%, #e8f5e9 100%); border: 1px solid #bbf7d0; border-radius: 12px; padding: 18px; }}
</style>
</head>
<body>
<div class="container">{body}</div>
</body>
</html>"""
    return doc.encode("utf-8")


class WaAuthHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def start_auth_bridge(
    db_url: str,
    host: str | None = None,
    port: int | None = None,
    priv_dir: Path | None = None,
) -> ThreadingHTTPServer:
    active_priv_dir = priv_dir or PRIV_DIR
    priv_key, client_secret = load_or_create_oidc_keys(active_priv_dir)
    portal_secret = load_or_create_portal_secret(active_priv_dir)
    jwks_file = active_priv_dir / "oidc-signing-keys.json"
    bind_host = host if host is not None else BIND_HOST
    bind_port = port if port is not None else BIND_PORT
    public_parsed = urllib.parse.urlparse(PUBLIC_ORIGIN)
    public_origin_pair = (public_parsed.scheme.lower(), public_parsed.netloc.lower())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            try:
                rendered = fmt % args if args else str(fmt)
            except Exception:
                rendered = str(fmt)
            log.info("http %s - %s", self.client_address[0], _redact_log_text(rendered))

        def _is_allowed_origin(self, raw_url: str) -> bool:
            if not raw_url or raw_url.lower() == "null":
                return False
            parsed_origin = urllib.parse.urlparse(raw_url)
            scheme = parsed_origin.scheme.lower()
            netloc = parsed_origin.netloc.lower()
            hostname = (parsed_origin.hostname or "").lower()
            if scheme not in ("http", "https") or not netloc:
                return False
            if (scheme, netloc) == public_origin_pair:
                return True
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            return hostname in _LOOPBACK_HOSTS and bool(host_hdr) and netloc == host_hdr

        def _check_post_origin(self, is_json_api: bool = False) -> bool:
            sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sfs == "cross-site":
                if is_json_api:
                    self._send_json(403, {"success": False, "error": "Permintaan lintas situs ditolak."})
                else:
                    self._send_html(403, "Ditolak", "<div class='card'><h1>403 Forbidden</h1><p class='sub'>Permintaan lintas situs ditolak.</p></div>")
                return False
            origin_hdr = self.headers.get("Origin")
            if origin_hdr is not None and not self._is_allowed_origin(origin_hdr.strip()):
                if is_json_api:
                    self._send_json(403, {"success": False, "error": "Origin tidak diizinkan."})
                else:
                    self._send_html(403, "Ditolak", "<div class='card'><h1>403 Forbidden</h1><p class='sub'>Origin permintaan tidak diizinkan.</p></div>")
                return False
            referer_hdr = self.headers.get("Referer")
            if referer_hdr is not None and not self._is_allowed_origin(referer_hdr.strip()):
                if is_json_api:
                    self._send_json(403, {"success": False, "error": "Referer tidak diizinkan."})
                else:
                    self._send_html(403, "Ditolak", "<div class='card'><h1>403 Forbidden</h1><p class='sub'>Referer permintaan tidak diizinkan.</p></div>")
                return False
            return True

        def _client_ip(self) -> str:
            cf = self.headers.get("CF-Connecting-IP", "").strip()
            if cf:
                return cf
            return self.client_address[0]

        def _send_bytes(
            self,
            status: int,
            content_type: str,
            data: bytes,
            cookie: str | None = None,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Robots-Tag", "noindex")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            for k, v in (extra_headers or []):
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_html(
            self,
            status: int,
            title: str,
            body: str,
            cookie: str | None = None,
            wide: bool = False,
        ) -> None:
            data = _html_page(title, body, wide=wide)
            self._send_bytes(status, "text/html; charset=utf-8", data, cookie=cookie)

        def _send_json(self, status: int, obj: dict[str, Any], cookie: str | None = None) -> None:
            data = json.dumps(obj).encode("utf-8")
            self._send_bytes(status, "application/json", data, cookie=cookie)

        def _redirect(self, location: str, cookie: str | None = None) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()

        def _read_form(self) -> dict[str, str]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 16384:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            parsed = urllib.parse.parse_qs(raw, keep_blank_values=True)
            return {k: v[0] for k, v in parsed.items()}

        def _read_json_payload(self) -> tuple[bool, Any, dict[str, Any]] | None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 16384:
                return None
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except Exception:
                return None
            if not isinstance(data, dict):
                return None
            if "jsonrpc" in data or isinstance(data.get("params"), dict):
                params = data.get("params")
                if not isinstance(params, dict):
                    return None
                return True, data.get("id"), params
            return False, None, data

        def _portal_session_with_token(self) -> tuple[dict[str, Any], str] | None:
            raw = self.headers.get("Cookie", "")
            if not raw:
                return None
            c = SimpleCookie()
            try:
                c.load(raw)
            except Exception:
                return None
            m = c.get(PORTAL_COOKIE_NAME)
            if not m:
                return None
            sess = verify_portal_session(portal_secret, m.value)
            if not sess:
                return None
            return sess, m.value

        def _portal_session(self) -> dict[str, Any] | None:
            pair = self._portal_session_with_token()
            return pair[0] if pair else None

        def _issue_portal_cookie(self, partner: dict[str, Any], norm_phone: str) -> tuple[str, dict[str, Any] | None]:
            user = _find_user_by_partner(db_url, int(partner["id"]))
            token = sign_portal_session(
                portal_secret,
                partner_id=int(partner["id"]),
                phone=norm_phone,
                company_id=int(partner["company_id"]) if partner.get("company_id") is not None else None,
                user_id=int(user["id"]) if user else None,
            )
            return _portal_cookie_header(token), user

        def _render_otp_form(
            self,
            heading: str,
            subtitle: str,
            action_url: str,
            phone: str = "",
            hidden: dict[str, str] | None = None,
            stage: str = "phone",
            err: str = "",
            info: str = "",
            wa_mode: str = "login",
        ) -> bytes:
            hidden_html = "".join(
                f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
                for k, v in (hidden or {}).items()
            )
            msg = ""
            if err:
                msg += f'<div class="err">{html.escape(err)}</div>'
            if info:
                msg += f'<div class="ok">{html.escape(info)}</div>'

            extra_links = ""
            if wa_mode == "wallet":
                extra_links = (
                    '<div class="links">'
                    '<a href="/web/reset_pin">Lupa / Reset PIN via WhatsApp</a>'
                    '<a href="/web/reset_password">Reset Password</a>'
                    '<a href="/erp/login">← Kembali ke halaman login</a>'
                    "</div>"
                )
            elif wa_mode == "reset_pin":
                extra_links = (
                    '<div class="links">'
                    '<a href="/web/wallet">Akses Wallet via WhatsApp</a>'
                    '<a href="/erp/login">← Kembali ke halaman login</a>'
                    "</div>"
                )
            elif wa_mode == "reset_password":
                extra_links = (
                    '<div class="links">'
                    '<a href="/web/reset_pin">Reset PIN Wallet</a>'
                    '<a href="/erp/login">← Kembali ke halaman login</a>'
                    "</div>"
                )

            if stage == "otp":
                body = f"""
                <div class="card">
                  <div class="wa-box" data-mode="{html.escape(wa_mode)}">
                    <h1>{html.escape(heading)}</h1>
                    <p class="sub">{html.escape(subtitle)}</p>
                    {msg}
                    <form method="post" action="{html.escape(action_url)}">
                      {hidden_html}
                      <input type="hidden" name="step" value="verify">
                      <input type="hidden" name="phone" value="{html.escape(phone)}">
                      <label for="otp_input">Kode OTP WhatsApp (6 digit)</label>
                      <input id="otp_input" class="pin-input" name="otp" inputmode="numeric" maxlength="6" pattern="[0-9]{{6}}" placeholder="••••••" required autofocus>
                      <button type="submit">Verifikasi OTP</button>
                    </form>
                    <div class="links"><a href="{html.escape(action_url)}">Kirim ulang / ganti nomor</a></div>
                  </div>
                  {extra_links}
                </div>
                """
            else:
                body = f"""
                <div class="card">
                  <div class="wa-box" data-mode="{html.escape(wa_mode)}">
                    <h1>{html.escape(heading)}</h1>
                    <p class="sub">{html.escape(subtitle)}</p>
                    {msg}
                    <form method="post" action="{html.escape(action_url)}">
                      {hidden_html}
                      <input type="hidden" name="step" value="send">
                      <label for="wa_phone">Nomor WhatsApp</label>
                      <input id="wa_phone" name="phone" type="tel" value="{html.escape(phone)}" placeholder="0812xxxxxxxx" required autofocus>
                      <button type="submit">Kirim Kode OTP</button>
                    </form>
                  </div>
                  {extra_links}
                </div>
                """
            return _html_page(heading, body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

            if path == "/wa-auth/.well-known/openid-configuration":
                return self._send_json(
                    200,
                    {
                        "issuer": ISSUER,
                        "authorization_endpoint": f"{ISSUER}/authorize",
                        "token_endpoint": f"{ISSUER}/token",
                        "jwks_uri": f"{ISSUER}/jwks.json",
                        "response_types_supported": ["code"],
                        "subject_types_supported": ["public"],
                        "id_token_signing_alg_values_supported": ["EdDSA"],
                        "code_challenge_methods_supported": ["S256"],
                    },
                )
            if path == "/wa-auth/jwks.json":
                return self._send_json(200, json.loads(jwks_file.read_text(encoding="utf-8")))
            if path == "/wa-auth/authorize":
                if (
                    qs.get("client_id") != CLIENT_ID
                    or qs.get("redirect_uri") != ALLOWED_REDIRECT
                    or qs.get("response_type") != "code"
                    or qs.get("code_challenge_method") != "S256"
                    or not qs.get("code_challenge")
                    or not qs.get("state")
                ):
                    return self._send_html(
                        400,
                        "Permintaan tidak valid",
                        "<div class='card'><h1>Permintaan login tidak valid</h1><p class='sub'>Parameter OIDC tidak lengkap atau redirect URI ditolak.</p></div>",
                    )
                hidden = {
                    k: qs.get(k, "")
                    for k in ("client_id", "redirect_uri", "state", "nonce", "code_challenge", "code_challenge_method", "scope")
                }
                data = self._render_otp_form(
                    "Login WhatsApp OTP",
                    "Masukkan nomor WhatsApp yang terdaftar untuk masuk ke ERPForAll.",
                    "/wa-auth/authorize",
                    hidden=hidden,
                    wa_mode="login",
                )
                return self._send_bytes(200, "text/html; charset=utf-8", data)

            if path in ("/web/wallet/qr.png", "/web/reset_pin/qr.png"):
                is_wallet = path.startswith("/web/wallet")
                target_path = "/web/wallet" if is_wallet else "/web/reset_pin"
                filename = "qr_wallet_sultan.png" if is_wallet else "qr_reset_pin_sultan.png"
                png = render_qr_png(f"{PUBLIC_ORIGIN}{target_path}")
                return self._send_bytes(
                    200,
                    "image/png",
                    png,
                    extra_headers=[("Content-Disposition", f'attachment; filename="{filename}"')],
                )

            if path == "/web/login/wa_token":
                return self._handle_wa_token_login(qs)

            if path == "/web/wallet":
                sess = self._portal_session()
                if sess:
                    return self._redirect("/my/wallet")
                err_msg = "Tautan login tidak valid atau sudah kedaluwarsa." if qs.get("error") == "invalid_token" else ""
                data = self._render_otp_form(
                    "Akses Wallet via WhatsApp",
                    "Masukkan nomor WhatsApp pelanggan untuk melihat saldo & mutasi wallet.",
                    "/web/wallet",
                    phone=qs.get("phone", ""),
                    err=err_msg,
                    wa_mode="wallet",
                )
                return self._send_bytes(200, "text/html; charset=utf-8", data)

            if path == "/web/reset_pin":
                sess = self._portal_session()
                if sess:
                    return self._redirect("/my/wallet?reset_pin=1")
                data = self._render_otp_form(
                    "Reset PIN via WhatsApp",
                    "Verifikasi nomor WhatsApp pelanggan untuk mengatur ulang 6 digit PIN Wallet.",
                    "/web/reset_pin",
                    phone=qs.get("phone", ""),
                    wa_mode="reset_pin",
                )
                return self._send_bytes(200, "text/html; charset=utf-8", data)

            if path == "/web/reset_password":
                sess = self._portal_session()
                if sess:
                    partner = _find_partner_by_id(db_url, int(sess["partner_id"]))
                    if not partner:
                        return self._redirect("/web/wallet/logout")
                    user = _find_user_by_partner(db_url, int(partner["id"]))
                    if not user:
                        return self._redirect("/my/wallet?reset_pin=1")
                    return self._render_reset_password_verified(partner, user)
                data = self._render_otp_form(
                    "Reset Password / PIN via WhatsApp",
                    "Verifikasi nomor WhatsApp Anda untuk memulihkan akses ERP atau mengatur ulang PIN Wallet.",
                    "/web/reset_password",
                    phone=qs.get("phone", ""),
                    wa_mode="reset_password",
                )
                return self._send_bytes(200, "text/html; charset=utf-8", data)

            if path == "/web/wallet/logout":
                return self._redirect("/web/wallet", cookie=_portal_cookie_header("", max_age=0))

            if path in ("/my", "/my/", "/my/home"):
                sess = self._portal_session()
                if not sess:
                    return self._redirect("/web/wallet")
                return self._render_my_home(sess)

            if path == "/my/wallet":
                pair = self._portal_session_with_token()
                if not pair:
                    return self._redirect("/web/wallet")
                return self._render_wallet_portal(pair[0], pair[1], page=1, qs=qs)

            m_page = _WALLET_PAGE_RE.match(path)
            if m_page:
                pair = self._portal_session_with_token()
                if not pair:
                    return self._redirect("/web/wallet")
                page = max(1, int(m_page.group(1)))
                return self._render_wallet_portal(pair[0], pair[1], page=page, qs=qs)

            if path == "/my/security":
                pair = self._portal_session_with_token()
                if not pair:
                    return self._redirect("/web/wallet")
                return self._render_my_security(pair[0], pair[1], qs=qs)

            self._send_html(404, "Tidak ditemukan", "<div class='card'><h1>404</h1><p class='sub'>Halaman tidak ditemukan.</p></div>")

        def _render_my_home(self, sess: dict[str, Any]) -> None:
            pid = int(sess["partner_id"])
            with psycopg.connect(db_url, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, name, phone, wallet_balance, is_member_active FROM res_partner WHERE id = %s AND active IS TRUE",
                        (pid,),
                    )
                    partner = cur.fetchone()
                    cur.execute("SELECT COUNT(*) AS cnt FROM wallet_transaction WHERE customer_id = %s", (pid,))
                    cnt_row = cur.fetchone()
            if not partner:
                return self._redirect("/web/wallet/logout")
            tx_count = int(cnt_row["cnt"] if cnt_row else 0)
            pin_badge = (
                '<span class="text-success">PIN Transaksi aktif</span>'
                if partner["is_member_active"]
                else '<span class="text-danger">PIN belum diatur</span>'
            )
            body = f"""
            <div class="topbar">
              <div class="breadcrumb"><strong>My Account</strong></div>
              <div>
                <a class="btn light btn-sm" href="/web/wallet/logout">Keluar</a>
              </div>
            </div>
            <div class="card">
              <h1>Portal Pelanggan</h1>
              <p class="sub">{html.escape(str(partner['name']))} &middot; {html.escape(str(partner['phone'] or ''))} &middot; {pin_badge}</p>
            </div>
            <div class="card">
              <div class="card-header">Wallet</div>
              <div class="bal">{html.escape(_format_money(partner['wallet_balance'], 'IDR'))}</div>
              <p class="sub">Manage your balances and transactions ({tx_count} transaksi)</p>
              <a class="btn" href="/my/wallet">Buka Saldo &amp; Mutasi Wallet</a>
              <div class="links">
                <a href="/my/wallet?reset_pin=1">Reset PIN Wallet</a>
                <a href="/my/security">Keamanan &amp; PIN</a>
                <a href="/web/reset_password">Reset Password</a>
              </div>
            </div>
            """
            self._send_html(200, "Portal Pelanggan", body, wide=True)

        def _render_wallet_portal(self, sess: dict[str, Any], raw_cookie: str, page: int, qs: dict[str, str]) -> None:
            pid = int(sess["partner_id"])
            csrf_token = generate_csrf_token(portal_secret, raw_cookie, pid)
            sortby = qs.get("sortby", "date")
            if sortby not in ("date", "amount"):
                sortby = "date"
            order_sql = "amount DESC NULLS LAST, id DESC" if sortby == "amount" else "create_date DESC NULLS LAST, id DESC"
            offset = (page - 1) * PORTAL_PAGE_SIZE

            with psycopg.connect(db_url, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, name, phone, wallet_balance, is_member_active FROM res_partner WHERE id = %s AND active IS TRUE",
                        (pid,),
                    )
                    partner = cur.fetchone()
                    cur.execute("SELECT COUNT(*) AS cnt FROM wallet_transaction WHERE customer_id = %s", (pid,))
                    total_count = int((cur.fetchone() or {}).get("cnt", 0))
                    cur.execute(
                        f"""
                        SELECT tx_type, amount, signed_amount, description, currency, pos_order, create_date
                        FROM wallet_transaction
                        WHERE customer_id = %s
                        ORDER BY {order_sql}
                        LIMIT %s OFFSET %s
                        """,
                        (pid, PORTAL_PAGE_SIZE, offset),
                    )
                    txs = cur.fetchall()

            if not partner:
                return self._redirect("/web/wallet/logout")

            has_pin = bool(partner["is_member_active"])
            is_reset_pin = qs.get("reset_pin") == "1"
            success = qs.get("success", "")
            error = qs.get("error", "")

            pin_alert = ""
            if success == "pin_changed":
                pin_alert = '<div class="ok">PIN updated successfully!</div>'
            elif error == "pin_mismatch":
                pin_alert = '<div class="err">PINs do not match.</div>'
            elif error == "pin_invalid":
                pin_alert = '<div class="err">PIN harus 6 digit angka.</div>'

            if has_pin:
                pin_display_html = """
                <div id="pin_display_section" style="text-align:center;">
                  <p class="text-success" style="margin:0 0 10px;">PIN Transaksi telah diatur</p>
                  <button type="button" class="btn-outline" onclick="document.getElementById('pin_form_section').style.display='block'; document.getElementById('pin_display_section').style.display='none';">
                    Perbarui PIN Transaksi
                  </button>
                </div>
                """
                form_style = "display: none;"
                cancel_btn = '<button type="button" class="light" onclick="document.getElementById(\'pin_form_section\').style.display=\'none\'; document.getElementById(\'pin_display_section\').style.display=\'block\';">Batal</button>'
            else:
                pin_display_html = ""
                form_style = "display: block;"
                cancel_btn = ""

            modal_html = ""
            if (not has_pin) or is_reset_pin:
                modal_title = "Reset PIN Transaksi Baru" if (is_reset_pin and has_pin) else "Atur PIN Transaksi Anda"
                modal_desc = (
                    "Verifikasi OTP berhasil. Silakan langsung masukkan 6 digit PIN transaksi baru Anda tanpa perlu PIN lama."
                    if (is_reset_pin and has_pin)
                    else "Untuk keamanan transaksi Wallet Anda, silakan atur 6 digit PIN transaksi Anda sebelum melanjutkan."
                )
                modal_err = ""
                if error == "pin_mismatch":
                    modal_err = '<div class="err">Konfirmasi PIN tidak cocok.</div>'
                elif error == "pin_invalid":
                    modal_err = '<div class="err">PIN harus berupa 6 digit angka.</div>'
                modal_cancel = '<a class="btn light" href="/my/wallet">Batal</a>' if has_pin else ""
                reset_hidden = '<input type="hidden" name="from_reset_pin" value="1">' if is_reset_pin else ""
                modal_html = f"""
                <div class="modal-backdrop" id="forcePinModal" role="dialog" aria-modal="true" aria-labelledby="forcePinModalLabel">
                  <div class="modal-box">
                    <div class="modal-head" id="forcePinModalLabel">{html.escape(modal_title)}</div>
                    <div class="modal-body">
                      <p class="sub">{html.escape(modal_desc)}</p>
                      {modal_err}
                      <form action="/my/wallet/change_pin" method="post">
                        <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">
                        {reset_hidden}
                        <label for="modal_new_pin">PIN Baru (6 digit angka)</label>
                        <input type="password" name="new_pin" id="modal_new_pin" class="pin-input" placeholder="••••••" required maxlength="6" pattern="[0-9]{{6}}" inputmode="numeric" autofocus>
                        <label for="modal_confirm_pin">Konfirmasi PIN Baru</label>
                        <input type="password" name="confirm_pin" id="modal_confirm_pin" class="pin-input" placeholder="••••••" required maxlength="6" pattern="[0-9]{{6}}" inputmode="numeric">
                        <button type="submit">Simpan PIN Baru</button>
                        {modal_cancel}
                      </form>
                    </div>
                  </div>
                </div>
                """

            if txs:
                rows_html = ""
                for t in txs:
                    tx_type = str(t.get("tx_type") or "")
                    sign_cls = "text-danger" if tx_type == "Debit" else "text-success"
                    sign_prefix = "-" if tx_type == "Debit" else "+"
                    desc = str(t.get("description") or t.get("pos_order") or tx_type)
                    dt_str = str(t.get("create_date") or "")[:16]
                    amt_str = _format_money(t.get("amount"), t.get("currency") or "IDR")
                    rows_html += (
                        f"<tr><td>{html.escape(dt_str)}</td>"
                        f"<td>{html.escape(desc)}</td>"
                        f"<td class='num'><span class='{sign_cls}'>{sign_prefix} {html.escape(amt_str)}</span></td></tr>"
                    )
                table_html = f"""
                <div class="card" style="padding:0; overflow:hidden;">
                  <table>
                    <thead><tr><th>Date</th><th>Description</th><th class="num">Amount</th></tr></thead>
                    <tbody>{rows_html}</tbody>
                  </table>
                </div>
                """
            else:
                table_html = '<div class="info">No transactions found.</div>'

            total_pages = max(1, math.ceil(total_count / PORTAL_PAGE_SIZE))
            pager_html = ""
            if total_pages > 1:
                parts: list[str] = []
                if page > 1:
                    parts.append(f'<a href="/my/wallet/page/{page - 1}?sortby={html.escape(sortby)}">&laquo; Prev</a>')
                for p in range(1, total_pages + 1):
                    if p == page:
                        parts.append(f'<span class="current">{p}</span>')
                    else:
                        parts.append(f'<a href="/my/wallet/page/{p}?sortby={html.escape(sortby)}">{p}</a>')
                if page < total_pages:
                    parts.append(f'<a href="/my/wallet/page/{page + 1}?sortby={html.escape(sortby)}">Next &raquo;</a>')
                pager_html = f'<div class="pager">{"".join(parts)}</div>'

            sort_date_cls = "active" if sortby == "date" else ""
            sort_amt_cls = "active" if sortby == "amount" else ""

            body = f"""
            <div class="topbar">
              <div class="breadcrumb"><a href="/my/home">My Account</a> / <strong>Wallet</strong></div>
              <div style="display:flex; gap:8px; flex-wrap:wrap;">
                <a class="btn light btn-sm" href="/my/security">Keamanan</a>
                <a class="btn light btn-sm" href="/web/wallet/logout">Keluar</a>
              </div>
            </div>

            <div class="sortbar">
              <div>
                <h1 style="margin:0;">Wallet Transactions</h1>
                <div style="font-size:13px; color:var(--muted);">{html.escape(str(partner['name']))} ({html.escape(str(partner['phone'] or ''))})</div>
              </div>
              <div class="sort-pills">
                <span style="font-size:12px; color:var(--muted);">Sort by:</span>
                <a class="{sort_date_cls}" href="/my/wallet?sortby=date">Newest</a>
                <a class="{sort_amt_cls}" href="/my/wallet?sortby=amount">Amount</a>
              </div>
            </div>

            <div class="warn-banner">
              <h6>Syarat &amp; Ketentuan Penggunaan Wallet</h6>
              <ul>
                <li>Anda wajib menjaga kerahasiaan PIN transaksi wallet Anda. PIN digunakan untuk konfirmasi setiap pembayaran menggunakan saldo wallet.</li>
                <li>Kasir/staff kami <strong>tidak pernah</strong> meminta PIN Anda untuk diketahui atau disimpan. Jika ada yang meminta PIN Anda, segera laporkan ke management.</li>
                <li>Segala kerugian atau kehilangan dana akibat penipuan, penyalahgunaan akun member, atau kelalaian pihak lain di luar tanggung jawab kami. Pastikan PIN Anda rahasia dan tidak dibagikan kepada siapapun.</li>
              </ul>
            </div>

            <div class="grid grid-portal">
              <div>
                <div class="card" style="text-align:center;">
                  <div style="font-size:14px; color:var(--muted); font-weight:600;">Saldo Wallet</div>
                  <div class="bal">{html.escape(_format_money(partner['wallet_balance'], 'IDR'))}</div>
                </div>

                <div class="card">
                  <div class="card-header">Manage PIN</div>
                  {pin_display_html}
                  <div id="pin_form_section" style="{form_style}">
                    <form action="/my/wallet/change_pin" method="post">
                      <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">
                      <label for="new_pin">New PIN</label>
                      <input type="password" name="new_pin" id="new_pin" placeholder="Enter 6-digit PIN" required maxlength="6" pattern="[0-9]{{6}}" inputmode="numeric">
                      <label for="confirm_pin">Confirm PIN</label>
                      <input type="password" name="confirm_pin" id="confirm_pin" placeholder="Confirm 6-digit PIN" required maxlength="6" pattern="[0-9]{{6}}" inputmode="numeric">
                      <button type="submit">Simpan PIN</button>
                      {cancel_btn}
                    </form>
                  </div>
                  <div style="margin-top:12px;">{pin_alert}</div>
                </div>
              </div>

              <div>
                {table_html}
                {pager_html}
              </div>
            </div>
            {modal_html}
            """
            self._send_html(200, "My Wallet", body, wide=True)

        def _render_my_security(self, sess: dict[str, Any], raw_cookie: str, qs: dict[str, str]) -> None:
            pid = int(sess["partner_id"])
            csrf_token = generate_csrf_token(portal_secret, raw_cookie, pid)
            partner = _find_partner_by_id(db_url, pid)
            if not partner:
                return self._redirect("/web/wallet/logout")
            success = qs.get("success", "")
            error = qs.get("error", "")
            alert = ""
            if success == "pin_changed":
                alert = '<div class="ok">Wallet PIN updated successfully!</div>'
            elif error == "pin_mismatch":
                alert = '<div class="err">PINs do not match.</div>'
            elif error == "pin_invalid":
                alert = '<div class="err">PIN harus 6 digit angka.</div>'
            body = f"""
            <div class="topbar">
              <div class="breadcrumb"><a href="/my/home">My Account</a> / <strong>Security</strong></div>
              <a class="btn light btn-sm" href="/web/wallet/logout">Keluar</a>
            </div>
            <div class="card">
              <h1>Change Wallet PIN</h1>
              <p class="sub">{html.escape(str(partner['name']))} ({html.escape(str(partner['phone'] or ''))})</p>
              {alert}
              <form action="/my/wallet/change_pin" method="post">
                <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">
                <input type="hidden" name="redirect" value="/my/security">
                <label for="sec_new_pin">New PIN:</label>
                <input type="password" name="new_pin" id="sec_new_pin" placeholder="Enter new 6-digit PIN" required maxlength="6" pattern="[0-9]{{6}}" inputmode="numeric">
                <label for="sec_confirm_pin">Verify New PIN:</label>
                <input type="password" name="confirm_pin" id="sec_confirm_pin" placeholder="Confirm new 6-digit PIN" required maxlength="6" pattern="[0-9]{{6}}" inputmode="numeric">
                <button type="submit">Change PIN</button>
              </form>
              <div class="links">
                <a href="/my/wallet">Lihat Saldo Wallet</a>
                <a href="/web/reset_password">Reset Password ERP</a>
              </div>
            </div>
            """
            self._send_html(200, "Account Security", body)

        def _render_reset_password_verified(
            self,
            partner: dict[str, Any],
            user: dict[str, Any],
            cookie: str | None = None,
        ) -> None:
            body = f"""
            <div class="card">
              <div class="ok">Verifikasi WhatsApp berhasil untuk <strong>{html.escape(str(partner['name']))}</strong>.</div>
              <h1>Akses Akun ERP</h1>
              <p class="sub">Akun ERP terhubung: <strong>{html.escape(str(user['login']))}</strong></p>
              <a class="btn" href="/erp/login">Masuk ke ERP via WhatsApp OTP</a>
              <div class="info" style="margin-top:14px;">
                Setelah masuk ke ERP, buka menu <strong>Preferences &rarr; Change Password</strong> untuk mengganti password, atau hubungi administrator jika Anda memerlukan reset kebijakan password.
              </div>
              <div class="links">
                <a href="/my/wallet?reset_pin=1">Reset PIN Wallet</a>
                <a href="/my/home">Portal Pelanggan</a>
                <a href="/web/wallet/logout">Keluar</a>
              </div>
            </div>
            """
            self._send_html(200, "Reset Password ERP", body, cookie=cookie)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            is_json_api = path in ("/web/login/wa_send_otp", "/web/login/wa_verify_otp")

            if path != "/wa-auth/token":
                if not self._check_post_origin(is_json_api=is_json_api):
                    return

            if is_json_api:
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    return self._send_json(415, {"success": False, "error": "Content-Type harus application/json."})
                if path == "/web/login/wa_send_otp":
                    return self._handle_json_send_otp()
                return self._handle_json_verify_otp()

            form = self._read_form()

            if path == "/wa-auth/token":
                return self._handle_token(form)
            if path == "/wa-auth/authorize":
                return self._handle_oidc_otp(form)
            if path == "/web/wallet":
                return self._handle_portal_otp(form, "wallet", "/web/wallet", "/my/wallet")
            if path == "/web/reset_pin":
                if form.get("step") == "set_pin":
                    pair = self._portal_session_with_token()
                    if not pair:
                        return self._redirect("/web/reset_pin")
                    sess, raw_cookie = pair
                    if not verify_csrf_token(portal_secret, raw_cookie, int(sess["partner_id"]), form.get("csrf_token", "")):
                        return self._send_html(
                            403,
                            "Token CSRF tidak valid",
                            "<div class='card'><h1>403 Forbidden</h1><p class='sub'>Token keamanan tidak valid atau kedaluwarsa. Muat ulang halaman dan coba lagi.</p></div>",
                        )
                    p1 = (form.get("new_pin") or form.get("pin1") or "").strip()
                    p2 = (form.get("confirm_pin") or form.get("pin2") or "").strip()
                    if not (p1.isascii() and _PIN_RE.match(p1)):
                        return self._redirect("/my/wallet?error=pin_invalid&reset_pin=1")
                    if p1 != p2:
                        return self._redirect("/my/wallet?error=pin_mismatch&reset_pin=1")
                    hashed = hash_wallet_pin(p1)
                    with psycopg.connect(db_url, autocommit=True) as conn:
                        with conn.cursor() as cur:
                            cur.execute(
                                "UPDATE res_partner SET wallet_pin = %s, is_member_active = TRUE WHERE id = %s AND active IS TRUE",
                                (hashed, int(sess["partner_id"])),
                            )
                            updated = cur.rowcount
                    if updated == 0:
                        return self._redirect("/web/wallet", cookie=_portal_cookie_header("", max_age=0))
                    return self._redirect("/my/wallet?success=pin_changed")
                return self._handle_portal_otp(form, "reset_pin", "/web/reset_pin", "/my/wallet?reset_pin=1")
            if path == "/web/reset_password":
                return self._handle_reset_password_post(form)
            if path == "/my/wallet/change_pin":
                return self._handle_change_pin(form)

            self._send_html(404, "Tidak ditemukan", "<div class='card'><h1>404</h1></div>")

        def _handle_change_pin(self, form: dict[str, str]) -> None:
            pair = self._portal_session_with_token()
            if not pair:
                return self._redirect("/web/wallet")
            sess, raw_cookie = pair
            if not verify_csrf_token(portal_secret, raw_cookie, int(sess["partner_id"]), form.get("csrf_token", "")):
                return self._send_html(
                    403,
                    "Token CSRF tidak valid",
                    "<div class='card'><h1>403 Forbidden</h1><p class='sub'>Token keamanan tidak valid atau kedaluwarsa. Muat ulang halaman dan coba lagi.</p></div>",
                )
            new_pin = (form.get("new_pin") or "").strip()
            confirm_pin = (form.get("confirm_pin") or "").strip()
            redirect_base = _safe_redirect(form.get("redirect"), default="/my/wallet").split("?")[0]
            reset_suffix = "&reset_pin=1" if form.get("from_reset_pin") == "1" else ""

            if not (new_pin.isascii() and _PIN_RE.match(new_pin)):
                return self._redirect(f"{redirect_base}?error=pin_invalid{reset_suffix}")
            if new_pin != confirm_pin:
                return self._redirect(f"{redirect_base}?error=pin_mismatch{reset_suffix}")

            hashed = hash_wallet_pin(new_pin)
            with psycopg.connect(db_url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE res_partner SET wallet_pin = %s, is_member_active = TRUE WHERE id = %s AND active IS TRUE",
                        (hashed, int(sess["partner_id"])),
                    )
                    updated = cur.rowcount
            if updated == 0:
                return self._redirect("/web/wallet", cookie=_portal_cookie_header("", max_age=0))
            return self._redirect(f"{redirect_base}?success=pin_changed")

        def _handle_json_send_otp(self) -> None:
            parsed = self._read_json_payload()
            if parsed is None:
                return self._send_json(400, {"success": False, "error": "Payload JSON tidak valid."})
            is_rpc, req_id, params = parsed

            def _reply(result: dict[str, Any], status: int = 200) -> None:
                if is_rpc:
                    self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
                else:
                    self._send_json(status, result)

            purpose = str(params.get("purpose") or "").strip()
            redirect_param = params.get("redirect")
            sess = self._portal_session()
            if sess:
                target = (
                    "/my/wallet?reset_pin=1"
                    if purpose == "reset_pin"
                    else _safe_redirect(redirect_param, default="/my/wallet")
                )
                return _reply(
                    {
                        "success": False,
                        "already_logged_in": True,
                        "redirect": target,
                        "message": "Anda sudah login. Mengarahkan langsung...",
                    }
                )

            raw_phone = str(params.get("phone") or "").strip()
            if not raw_phone:
                return _reply({"success": False, "error": "Nomor telepon harus diisi."}, status=400)
            norm = normalize_phone(raw_phone)
            if not norm:
                return _reply({"success": False, "error": "Nomor telepon tidak valid."}, status=400)

            err = _check_rate_limit(norm, self._client_ip())
            if err:
                return _reply({"success": False, "error": err}, status=429)

            partner = _find_partner(db_url, norm)
            if not partner:
                return _reply(
                    {
                        "success": True,
                        "message": "Jika nomor terdaftar, OTP akan dikirim via WhatsApp.",
                    }
                )

            otp = _store_otp(norm)
            company_id = int(partner["company_id"] or 1)
            default_target = "/my/wallet?reset_pin=1" if purpose == "reset_pin" else "/my/wallet"
            target_redirect = _safe_redirect(redirect_param, default=default_target)
            _enqueue_otp_message(
                db_url,
                norm,
                otp,
                purpose or "wallet",
                company_id,
                redirect_target=target_redirect,
            )
            return _reply(
                {
                    "success": True,
                    "message": "OTP telah dikirim ke WhatsApp Anda.",
                }
            )

        def _handle_json_verify_otp(self) -> None:
            parsed = self._read_json_payload()
            if parsed is None:
                return self._send_json(400, {"success": False, "error": "Payload JSON tidak valid."})
            is_rpc, req_id, params = parsed

            def _reply(result: dict[str, Any], status: int = 200, cookie: str | None = None) -> None:
                if is_rpc:
                    self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": result}, cookie=cookie)
                else:
                    self._send_json(status, result, cookie=cookie)

            raw_phone = str(params.get("phone") or "").strip()
            otp_code = str(params.get("otp_code") or params.get("otp") or "").strip()
            if not raw_phone or not otp_code:
                return _reply(
                    {"success": False, "error": "Nomor telepon dan kode OTP harus diisi."},
                    status=400,
                )

            norm = normalize_phone(raw_phone)
            if not norm or not _verify_otp(norm, otp_code):
                return _reply(
                    {"success": False, "error": "Kode OTP tidak valid atau sudah kedaluwarsa."},
                    status=400,
                )

            partner = _find_partner(db_url, norm)
            if not partner:
                return _reply(
                    {"success": False, "error": "Nomor tidak terdaftar atau OTP tidak valid."},
                    status=404,
                )

            cookie, _ = self._issue_portal_cookie(partner, norm)
            target = _safe_redirect(params.get("redirect"), default="/my/wallet")
            return _reply({"success": True, "redirect": target}, cookie=cookie)

        def _handle_wa_token_login(self, qs: dict[str, str]) -> None:
            token = (qs.get("token") or "").strip()
            raw_phone = (qs.get("phone") or "").strip()
            if not token or not raw_phone:
                return self._redirect("/web/wallet?error=invalid_token")
            norm = normalize_phone(raw_phone)
            if not norm or not _verify_otp(norm, token):
                return self._redirect("/web/wallet?error=invalid_token")
            partner = _find_partner(db_url, norm)
            if not partner:
                return self._redirect("/web/wallet?error=invalid_token")
            cookie, _ = self._issue_portal_cookie(partner, norm)
            target = _safe_redirect(qs.get("redirect"), default="/my/wallet")
            return self._redirect(target, cookie=cookie)

        def _handle_token(self, form: dict[str, str]) -> None:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Basic "):
                return self._send_json(401, {"error": "invalid_client"})
            try:
                decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
                cid_enc, sec_enc = decoded.split(":", 1)
                cid = urllib.parse.unquote_plus(cid_enc)
                sec = urllib.parse.unquote_plus(sec_enc)
            except Exception:
                return self._send_json(401, {"error": "invalid_client"})
            if not (hmac.compare_digest(cid, CLIENT_ID) and hmac.compare_digest(sec, client_secret)):
                return self._send_json(401, {"error": "invalid_client"})
            if form.get("grant_type") != "authorization_code":
                return self._send_json(400, {"error": "unsupported_grant_type"})
            code = form.get("code", "")
            verifier = form.get("code_verifier", "")
            redirect_uri = form.get("redirect_uri", "")
            with _lock:
                rec = _codes.pop(code, None)
            if not rec or time.time() > rec["exp"] or rec["redirect_uri"] != redirect_uri:
                return self._send_json(400, {"error": "invalid_grant"})
            computed = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
            if not hmac.compare_digest(computed, rec["challenge"]):
                return self._send_json(400, {"error": "invalid_grant"})
            id_token = sign_id_token(priv_key, rec["sub"], rec["nonce"])
            self._send_json(200, {"id_token": id_token, "token_type": "Bearer", "expires_in": 300})

        def _handle_oidc_otp(self, form: dict[str, str]) -> None:
            hidden = {
                k: form.get(k, "")
                for k in ("client_id", "redirect_uri", "state", "nonce", "code_challenge", "code_challenge_method", "scope")
            }
            if hidden["client_id"] != CLIENT_ID or hidden["redirect_uri"] != ALLOWED_REDIRECT:
                return self._send_html(400, "Error", "<div class='card'><h1>Permintaan OIDC tidak valid</h1></div>")
            norm = normalize_phone(form.get("phone", ""))
            if not norm:
                data = self._render_otp_form(
                    "Login WhatsApp OTP",
                    "Masukkan nomor WhatsApp.",
                    "/wa-auth/authorize",
                    hidden=hidden,
                    err="Nomor WhatsApp tidak valid.",
                    wa_mode="login",
                )
                return self._send_bytes(400, "text/html; charset=utf-8", data)

            if form.get("step") == "send":
                err = _check_rate_limit(norm, self._client_ip())
                if err:
                    data = self._render_otp_form(
                        "Login WhatsApp OTP",
                        "Masukkan nomor WhatsApp.",
                        "/wa-auth/authorize",
                        phone=norm,
                        hidden=hidden,
                        err=err,
                        wa_mode="login",
                    )
                    return self._send_bytes(429, "text/html; charset=utf-8", data)
                partner = _find_partner(db_url, norm)
                if partner:
                    otp = _store_otp(norm)
                    company_id = int(partner["company_id"] or 1)
                    _enqueue_otp_message(db_url, norm, otp, "login", company_id, redirect_target="/my/wallet")
                data = self._render_otp_form(
                    "Login WhatsApp OTP",
                    f"Jika nomor {norm} terdaftar, kode OTP 6 digit telah dikirim via WhatsApp.",
                    "/wa-auth/authorize",
                    phone=norm,
                    hidden=hidden,
                    stage="otp",
                    info="Silakan cek pesan WhatsApp Anda.",
                    wa_mode="login",
                )
                return self._send_bytes(200, "text/html; charset=utf-8", data)

            if not _verify_otp(norm, form.get("otp", "")):
                data = self._render_otp_form(
                    "Login WhatsApp OTP",
                    "Verifikasi kode OTP WhatsApp.",
                    "/wa-auth/authorize",
                    phone=norm,
                    hidden=hidden,
                    stage="otp",
                    err="Kode OTP salah atau sudah kedaluwarsa.",
                    wa_mode="login",
                )
                return self._send_bytes(400, "text/html; charset=utf-8", data)

            partner = _find_partner(db_url, norm)
            portal_cookie = None
            if partner:
                portal_cookie, _ = self._issue_portal_cookie(partner, norm)

            code = secrets.token_urlsafe(32)
            now = time.time()
            with _lock:
                _prune_state_locked(now)
                _codes[code] = {
                    "sub": f"wa:{norm}",
                    "nonce": hidden["nonce"],
                    "challenge": hidden["code_challenge"],
                    "redirect_uri": hidden["redirect_uri"],
                    "exp": now + CODE_TTL_SECONDS,
                }
            q = urllib.parse.urlencode({"code": code, "state": hidden["state"]})
            self._redirect(f"{hidden['redirect_uri']}?{q}", cookie=portal_cookie)

        def _handle_portal_otp(
            self,
            form: dict[str, str],
            purpose: str,
            action_url: str,
            success_redirect: str,
        ) -> None:
            title = "Akses Wallet via WhatsApp" if purpose == "wallet" else "Reset PIN via WhatsApp"
            norm = normalize_phone(form.get("phone", ""))
            if not norm:
                data = self._render_otp_form(
                    title,
                    "Masukkan nomor WhatsApp.",
                    action_url,
                    err="Nomor WhatsApp tidak valid.",
                    wa_mode=purpose,
                )
                return self._send_bytes(400, "text/html; charset=utf-8", data)

            if form.get("step") == "send":
                err = _check_rate_limit(norm, self._client_ip())
                if err:
                    data = self._render_otp_form(
                        title,
                        "Masukkan nomor WhatsApp.",
                        action_url,
                        phone=norm,
                        err=err,
                        wa_mode=purpose,
                    )
                    return self._send_bytes(429, "text/html; charset=utf-8", data)
                partner = _find_partner(db_url, norm)
                if partner:
                    otp = _store_otp(norm)
                    company_id = int(partner["company_id"] or 1)
                    _enqueue_otp_message(
                        db_url,
                        norm,
                        otp,
                        purpose,
                        company_id,
                        redirect_target=success_redirect,
                    )
                data = self._render_otp_form(
                    title,
                    f"Jika nomor {norm} terdaftar, kode OTP 6 digit telah dikirim via WhatsApp.",
                    action_url,
                    phone=norm,
                    stage="otp",
                    info="Silakan cek pesan WhatsApp Anda.",
                    wa_mode=purpose,
                )
                return self._send_bytes(200, "text/html; charset=utf-8", data)

            if not _verify_otp(norm, form.get("otp", "")):
                data = self._render_otp_form(
                    title,
                    "Verifikasi kode OTP WhatsApp.",
                    action_url,
                    phone=norm,
                    stage="otp",
                    err="Kode OTP salah atau sudah kedaluwarsa.",
                    wa_mode=purpose,
                )
                return self._send_bytes(400, "text/html; charset=utf-8", data)

            partner = _find_partner(db_url, norm)
            if not partner:
                data = self._render_otp_form(
                    title,
                    "Kontak tidak ditemukan.",
                    action_url,
                    err="Nomor tidak terdaftar sebagai pelanggan.",
                    wa_mode=purpose,
                )
                return self._send_bytes(404, "text/html; charset=utf-8", data)

            cookie, _ = self._issue_portal_cookie(partner, norm)
            self._redirect(success_redirect, cookie=cookie)

        def _handle_reset_password_post(self, form: dict[str, str]) -> None:
            title = "Reset Password / PIN via WhatsApp"
            norm = normalize_phone(form.get("phone", ""))
            if not norm:
                data = self._render_otp_form(
                    title,
                    "Masukkan nomor WhatsApp yang terdaftar.",
                    "/web/reset_password",
                    err="Nomor WhatsApp tidak valid.",
                    wa_mode="reset_password",
                )
                return self._send_bytes(400, "text/html; charset=utf-8", data)

            if form.get("step") == "send":
                err = _check_rate_limit(norm, self._client_ip())
                if err:
                    data = self._render_otp_form(
                        title,
                        "Masukkan nomor WhatsApp yang terdaftar.",
                        "/web/reset_password",
                        phone=norm,
                        err=err,
                        wa_mode="reset_password",
                    )
                    return self._send_bytes(429, "text/html; charset=utf-8", data)
                partner = _find_partner(db_url, norm)
                if partner:
                    otp = _store_otp(norm)
                    company_id = int(partner["company_id"] or 1)
                    user = _find_user_by_partner(db_url, int(partner["id"]))
                    target = "/web/reset_password" if user else "/my/wallet?reset_pin=1"
                    _enqueue_otp_message(
                        db_url,
                        norm,
                        otp,
                        "reset_password",
                        company_id,
                        redirect_target=target,
                    )
                data = self._render_otp_form(
                    title,
                    f"Jika nomor {norm} terdaftar, kode OTP 6 digit telah dikirim via WhatsApp.",
                    "/web/reset_password",
                    phone=norm,
                    stage="otp",
                    info="Silakan cek pesan WhatsApp Anda.",
                    wa_mode="reset_password",
                )
                return self._send_bytes(200, "text/html; charset=utf-8", data)

            if not _verify_otp(norm, form.get("otp", "")):
                data = self._render_otp_form(
                    title,
                    "Verifikasi kode OTP WhatsApp.",
                    "/web/reset_password",
                    phone=norm,
                    stage="otp",
                    err="Kode OTP salah atau sudah kedaluwarsa.",
                    wa_mode="reset_password",
                )
                return self._send_bytes(400, "text/html; charset=utf-8", data)

            partner = _find_partner(db_url, norm)
            if not partner:
                data = self._render_otp_form(
                    title,
                    "Kontak tidak ditemukan.",
                    "/web/reset_password",
                    err="Nomor tidak terdaftar sebagai pelanggan.",
                    wa_mode="reset_password",
                )
                return self._send_bytes(404, "text/html; charset=utf-8", data)

            cookie, user = self._issue_portal_cookie(partner, norm)
            if user:
                return self._render_reset_password_verified(partner, user, cookie=cookie)
            return self._redirect("/my/wallet?reset_pin=1", cookie=cookie)

    srv = WaAuthHTTPServer((bind_host, bind_port), Handler)
    t = threading.Thread(target=srv.serve_forever, name="wa-auth-bridge", daemon=True)
    t.start()
    log.info(
        "WA Auth & Wallet bridge listening on http://%s:%d (issuer=%s)",
        bind_host,
        srv.server_address[1],
        ISSUER,
    )
    return srv
