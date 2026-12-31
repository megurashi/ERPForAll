#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Neonize sidecar worker for ERPForAll Sultan WhatsApp integration.

Polls PostgreSQL tables `sultan_whatsapp_session` and `sultan_whatsapp_log` using a
restricted database role, manages isolated SQLite Neonize sessions (QR login, reconnect,
disconnect, reset), and dispatches queued messages out-of-band from the `erp` server.
"""

from __future__ import annotations

import io
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("GODEBUG", "madvdontneed=1")
os.environ.setdefault("GOMEMLIMIT", "100MiB")

import psycopg
from psycopg.rows import dict_row
import qrcode
from neonize.client import NewClient
from neonize.events import ConnectedEv, DisconnectedEv, LoggedOutEv, PairStatusEv
from neonize.utils import build_jid

from auth_bridge import start_auth_bridge

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s wa-worker: %(message)s",
)
log = logging.getLogger("wa-worker")

DB_URL_FILE = Path(os.environ.get("WA_DATABASE_URL_FILE", "/root/.erpforall/sultan/private/wa-db-url"))
SESSION_DIR = Path(os.environ.get("WA_SESSION_DIR", "/root/.erpforall/sultan/whatsapp_sessions"))
POLL_SECONDS = float(os.environ.get("WA_POLL_SECONDS", "2.0"))
MAX_ATTEMPTS = int(os.environ.get("WA_MAX_ATTEMPTS", "3"))

_stop = threading.Event()
_lock = threading.Lock()
_sessions: dict[int, dict[str, Any]] = {}


def load_db_url() -> str:
    if not DB_URL_FILE.is_file():
        raise RuntimeError(f"Database URL file not found: {DB_URL_FILE}")
    url = DB_URL_FILE.read_text(encoding="utf-8").strip()
    if not url:
        raise RuntimeError(f"Database URL file is empty: {DB_URL_FILE}")
    return url


def normalize_phone(raw: str) -> str | None:
    digits = "".join(ch for ch in (raw or "") if ch.isascii() and ch.isdigit())
    if len(digits) < 7:
        return None
    if digits.startswith("62"):
        return digits
    if digits.startswith("0"):
        return "62" + digits[1:]
    return "62" + digits


def render_qr_png(qr_data: str) -> bytes:
    qr = qrcode.QRCode(version=1, box_size=8, border=3)
    qr.add_data(qr_data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def session_db_path(session_id: int) -> Path:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SESSION_DIR, 0o700)
    return SESSION_DIR / f"sultan_wa_session_{session_id}.sqlite3"


def configure_sqlite_wal(path: Path) -> None:
    if not path.exists():
        return
    try:
        with sqlite3.connect(str(path), timeout=10.0) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=10000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
    except Exception as exc:
        log.warning("SQLite WAL tuning skipped for %s: %s", path.name, exc)


def extract_phone_from_client(client: Any) -> str:
    try:
        jid = client.get_me()
        if not jid:
            return ""
        text = str(jid)
        match = re.search(r'User:\s*"(\d+)"', text)
        if match:
            return "+" + match.group(1)
        for attr in ("User", "user"):
            val = getattr(jid, attr, None)
            if val:
                return "+" + str(val).split("@")[0].split(":")[0]
    except Exception:
        pass
    return ""


def db_update_session(db_url: str, session_id: int, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = %s" for k in fields)
    vals = list(fields.values()) + [session_id]
    with psycopg.connect(db_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE sultan_whatsapp_session SET {cols}, write_date = NOW() WHERE id = %s",
                vals,
            )


def disconnect_session(db_url: str, session_id: int, remove_db: bool = False) -> None:
    with _lock:
        info = _sessions.pop(session_id, None)
    if info and info.get("client") is not None:
        try:
            info["client"].disconnect()
        except Exception as exc:
            log.warning("disconnect session %s error: %s", session_id, exc)
    if remove_db:
        path = session_db_path(session_id)
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(path) + suffix)
            if p.exists():
                p.unlink()
    db_update_session(
        db_url,
        session_id,
        state="disconnected",
        qr_image=None,
        **({"phone_number": None} if remove_db else {}),
    )


def start_session(db_url: str, session_id: int, force_reset: bool = False) -> None:
    with _lock:
        existing = _sessions.get(session_id)
        if existing and existing.get("thread") and existing["thread"].is_alive() and not force_reset:
            return

    if force_reset:
        disconnect_session(db_url, session_id, remove_db=True)
    else:
        disconnect_session(db_url, session_id, remove_db=False)

    db_update_session(db_url, session_id, state="connecting", last_error=None, qr_image=None)
    path = session_db_path(session_id)

    def _run() -> None:
        try:
            configure_sqlite_wal(path)
            log.info("Starting Neonize session %s (%s)", session_id, path)
            client = NewClient(str(path))
            with _lock:
                _sessions[session_id] = {
                    "client": client,
                    "connected": False,
                    "thread": threading.current_thread(),
                }

            @client.event.qr
            def on_qr(_cli: Any, qr_bytes: bytes) -> None:
                qr_str = qr_bytes.decode("utf-8") if isinstance(qr_bytes, bytes) else str(qr_bytes)
                png = render_qr_png(qr_str)
                log.info("QR generated for session %s (%d bytes)", session_id, len(png))
                db_update_session(db_url, session_id, state="qr", qr_image=png, last_error=None)

            @client.event(PairStatusEv)
            def on_pair(_cli: Any, _ev: Any) -> None:
                log.info("Pairing completed for session %s", session_id)

            @client.event(ConnectedEv)
            def on_connected(cli: Any, _ev: Any) -> None:
                configure_sqlite_wal(path)
                phone = extract_phone_from_client(cli)
                with _lock:
                    if session_id in _sessions:
                        _sessions[session_id]["connected"] = True
                log.info("Session %s connected (phone=%s)", session_id, phone or "unknown")
                db_update_session(
                    db_url,
                    session_id,
                    state="connected",
                    phone_number=phone or None,
                    qr_image=None,
                    last_error=None,
                )

            @client.event(DisconnectedEv)
            def on_disconnected(_cli: Any, _ev: Any) -> None:
                with _lock:
                    if session_id in _sessions:
                        _sessions[session_id]["connected"] = False
                log.warning("Session %s disconnected", session_id)
                db_update_session(db_url, session_id, state="disconnected")

            @client.event(LoggedOutEv)
            def on_logged_out(_cli: Any, _ev: Any) -> None:
                with _lock:
                    _sessions.pop(session_id, None)
                log.warning("Session %s logged out", session_id)
                db_update_session(
                    db_url,
                    session_id,
                    state="disconnected",
                    phone_number=None,
                    qr_image=None,
                    last_error="Session logged out from WhatsApp device. Click Reset QR to link again.",
                )

            client.connect()
        except Exception as exc:
            log.exception("Session %s failed: %s", session_id, exc)
            with _lock:
                _sessions.pop(session_id, None)
            db_update_session(db_url, session_id, state="error", last_error=str(exc)[:500])

    t = threading.Thread(target=_run, name=f"wa-session-{session_id}", daemon=True)
    with _lock:
        _sessions[session_id] = {"client": None, "connected": False, "thread": t}
    t.start()


def process_session_actions(db_url: str, boot_resume: bool = False) -> None:
    with psycopg.connect(db_url, autocommit=True, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, state, requested_action, active FROM sultan_whatsapp_session ORDER BY id ASC"
            )
            rows = cur.fetchall()

    for row in rows:
        sid = int(row["id"])
        action = row["requested_action"] or "none"
        active = bool(row["active"])
        if action != "none":
            db_update_session(db_url, sid, requested_action="none")
            if action == "connect" and active:
                start_session(db_url, sid, force_reset=False)
            elif action == "reset" and active:
                start_session(db_url, sid, force_reset=True)
            elif action == "disconnect":
                disconnect_session(db_url, sid, remove_db=False)
        elif boot_resume and active and row["state"] in ("connected", "qr", "connecting"):
            if session_db_path(sid).exists():
                log.info("Resuming existing session %s on worker boot", sid)
                start_session(db_url, sid, force_reset=False)


def pick_connected_session(
    conn: psycopg.Connection[Any],
    company_id: int,
    message_type: str,
    requested_session_id: int | None,
) -> tuple[int, Any] | None:
    with _lock:
        connected_ids = [sid for sid, st in _sessions.items() if st.get("connected") and st.get("client")]
    if not connected_ids:
        return None
    if requested_session_id is not None:
        if requested_session_id in connected_ids:
            with _lock:
                st = _sessions.get(requested_session_id)
                if st and st.get("client"):
                    return requested_session_id, st["client"]
        return None
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id FROM sultan_whatsapp_session
            WHERE active = TRUE
              AND state = 'connected'
              AND (company_id = %s OR allow_all_companies = TRUE)
              AND message_type IN ('all', %s)
              AND id = ANY(%s)
            ORDER BY
              CASE WHEN company_id = %s THEN 0 ELSE 1 END,
              CASE WHEN message_type = %s THEN 0 ELSE 1 END,
              id ASC
            LIMIT 1
            """,
            (company_id, message_type, connected_ids, company_id, message_type),
        )
        row = cur.fetchone()
    if not row:
        return None
    sid = int(row["id"])
    with _lock:
        st = _sessions.get(sid)
        if st and st.get("client"):
            return sid, st["client"]
    return None


def process_outbox(db_url: str) -> None:
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, phone, message, message_type, session_id, company_id, attempts
                    FROM sultan_whatsapp_log
                    WHERE status = 'queued'
                    ORDER BY id ASC
                    LIMIT 5
                    FOR UPDATE SKIP LOCKED
                    """
                )
                rows = cur.fetchall()
                for row in rows:
                    chosen = pick_connected_session(
                        conn,
                        int(row["company_id"]),
                        row["message_type"] or "document",
                        int(row["session_id"]) if row["session_id"] is not None else None,
                    )
                    if chosen is None:
                        continue
                    sid, client = chosen
                    log_id = int(row["id"])
                    attempts = int(row["attempts"] or 0) + 1
                    cur.execute(
                        "UPDATE sultan_whatsapp_log SET status = 'sending', attempts = %s, session_id = %s WHERE id = %s",
                        (attempts, sid, log_id),
                    )
                    phone = normalize_phone(row["phone"] or "")
                    if not phone:
                        cur.execute(
                            "UPDATE sultan_whatsapp_log SET status = 'failed', error_message = %s WHERE id = %s",
                            ("Invalid phone number", log_id),
                        )
                        continue
                    try:
                        jid = build_jid(phone)
                        client.send_message(jid, row["message"])
                        cur.execute(
                            "UPDATE sultan_whatsapp_log SET status = 'sent', sent_at = NOW(), error_message = NULL WHERE id = %s",
                            (log_id,),
                        )
                        log.info("Sent WA log_id=%s via session=%s to %s", log_id, sid, phone)
                    except Exception as exc:
                        err = str(exc)[:500]
                        next_status = "failed" if attempts >= MAX_ATTEMPTS else "queued"
                        cur.execute(
                            "UPDATE sultan_whatsapp_log SET status = %s, error_message = %s WHERE id = %s",
                            (next_status, err, log_id),
                        )
                        log.warning("Failed WA log_id=%s (attempt %s): %s", log_id, attempts, err)


def main() -> int:
    db_url = load_db_url()
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SESSION_DIR, 0o700)

    def _handle_sig(_sig: int, _frame: Any) -> None:
        _stop.set()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    log.info("ERPForAll Sultan WA worker started (poll=%.1fs, session_dir=%s)", POLL_SECONDS, SESSION_DIR)
    auth_server = start_auth_bridge(db_url)
    first_loop = True
    while not _stop.is_set():
        try:
            process_session_actions(db_url, boot_resume=first_loop)
            first_loop = False
            process_outbox(db_url)
        except Exception as exc:
            log.error("Worker loop error: %s", exc)
        _stop.wait(POLL_SECONDS)

    log.info("Shutting down WA sessions and auth bridge...")
    try:
        auth_server.shutdown()
    except Exception:
        pass
    with _lock:
        sids = list(_sessions.keys())
    for sid in sids:
        try:
            st = _sessions.get(sid)
            if st and st.get("client"):
                st["client"].disconnect()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
