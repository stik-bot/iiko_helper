"""Local administrator voucher state. Secrets and voucher plaintext aren't persisted."""
from __future__ import annotations

import base64
import binascii
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
from pathlib import Path
import re
import secrets
import sqlite3
from time import time


SESSION_SECONDS = 300
VOUCHER_SECONDS = 600
VOUCHER_PREFIX = "AV-"
MAX_SESSIONS = 64
MAX_TRIES = 3
ATTEMPT_WINDOW = 300
MAX_GLOBAL_TRIES = 12
MAX_VOUCHERS_PER_HOUR = 4
TOTP_STEP = 30
OTP = re.compile(r"[0-9]{6}")
VOUCHER = re.compile(r"AV-[0-9A-F]{32}")


def decode_secret(value: str) -> bytes | None:
    value = value.strip().upper().rstrip("=")
    if not re.fullmatch(r"[A-Z2-7]{32,128}", value):
        return None
    try:
        secret = base64.b32decode(value + "=" * (-len(value) % 8))
    except (ValueError, binascii.Error):
        return None
    return secret if len(secret) >= 20 else None


def totp_at_step(secret: bytes, step: int) -> str:
    mac = hmac.digest(secret, step.to_bytes(8, "big"), "sha1")
    offset = mac[-1] & 15
    truncated = int.from_bytes(mac[offset:offset + 4], "big") & 0x7FFFFFFF
    return f"{truncated % 1_000_000:06d}"


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class Issuance:
    status: str
    code: str = field(default="", repr=False)


class VoucherStoreUnavailable(RuntimeError):
    pass


class VoucherService:
    _secret: bytes

    def _transaction(self):
        raise NotImplementedError

    def _remember(self, conn, update_id, now):
        conn.execute("DELETE FROM admin_updates WHERE seen<=?", (now - 2 * SESSION_SECONDS,))
        return conn.execute("INSERT INTO admin_updates VALUES(?,?) ON CONFLICT(id) DO NOTHING", (update_id, now)).rowcount == 1

    def start(self, chat: int, sender: int, update_id: int) -> str:
        if chat != sender or chat <= 0 or update_id < 0:
            return "ignored"
        with self._transaction() as conn:
            now = int(self.clock())
            conn.execute("DELETE FROM admin_sessions WHERE expires<=?", (now,))
            if conn.execute("SELECT 1 FROM admin_sessions WHERE chat=? AND sender=?", (chat,sender)).fetchone():
                return "ignored"
            if conn.execute("SELECT COUNT(*) FROM admin_sessions").fetchone()[0] >= MAX_SESSIONS:
                return "ignored"
            if not self._remember(conn, update_id, now):
                return "ignored"
            conn.execute("INSERT INTO admin_sessions VALUES(?,?,?,0)", (chat,sender,now + SESSION_SECONDS))
            return "started"

    def confirm(self, chat: int, sender: int, update_id: int, otp: str) -> Issuance:
        if chat != sender or chat <= 0 or update_id < 0 or not self._secret or not OTP.fullmatch(otp):
            return Issuance("ignored")
        with self._transaction() as conn:
            now = int(self.clock())
            session = conn.execute("SELECT expires,tries FROM admin_sessions WHERE chat=? AND sender=?",
                                   (chat,sender)).fetchone()
            if not session or session[0] <= now or session[1] >= MAX_TRIES:
                if not self._remember(conn, update_id, now):
                    return Issuance("ignored")
                return Issuance("session_closed")
            conn.execute("DELETE FROM admin_attempts WHERE attempted<=?", (now - ATTEMPT_WINDOW,))
            if conn.execute("SELECT COUNT(*) FROM admin_attempts").fetchone()[0] >= MAX_GLOBAL_TRIES:
                return Issuance("ignored")
            if not self._remember(conn, update_id, now):
                return Issuance("ignored")
            conn.execute("INSERT INTO admin_attempts VALUES(?)", (now,))
            conn.execute("UPDATE admin_sessions SET tries=tries+1 WHERE chat=? AND sender=?", (chat,sender))
            step = now // TOTP_STEP
            matching = [i for i in range(max(0, step - 1), step + 2)
                        if hmac.compare_digest(totp_at_step(self._secret, i), otp)]
            high = conn.execute("SELECT high_step FROM admin_totp WHERE id=1").fetchone()
            if not matching or (high and max(matching) <= high[0]):
                return Issuance("invalid")
            conn.execute("INSERT INTO admin_totp VALUES(1,?) ON CONFLICT(id) DO UPDATE SET high_step=excluded.high_step", (max(matching),))
            result = self._mint(conn, now)
            if result.status == "issued":
                conn.execute("DELETE FROM admin_sessions WHERE chat=? AND sender=?", (chat,sender))
            return result

    def issue_for_owner(self, chat: int, sender: int, update_id: int, *, owner_id: int) -> Issuance:
        if owner_id <= 0 or not (chat == sender == owner_id) or update_id < 0:
            return Issuance("ignored")
        with self._transaction() as conn:
            now = int(self.clock())
            if not self._remember(conn, update_id, now):
                return Issuance("ignored")
            return self._mint(conn, now)

    @staticmethod
    def _mint(conn, now: int) -> Issuance:
        conn.execute("DELETE FROM admin_vouchers WHERE issued<=?", (now - 86400,))
        if conn.execute("SELECT COUNT(*) FROM admin_vouchers WHERE issued>?", (now - 3600,)).fetchone()[0] >= MAX_VOUCHERS_PER_HOUR:
            return Issuance("limited")
        code = VOUCHER_PREFIX + secrets.token_hex(16).upper()
        conn.execute("INSERT INTO admin_vouchers(digest,issued,expires) VALUES(?,?,?)",
                     (fingerprint(code), now, now + VOUCHER_SECONDS))
        return Issuance("issued", code)

    def redeem(self, code: str) -> str | None:
        if not VOUCHER.fullmatch(code):
            return None
        with self._transaction() as conn:
            now = int(self.clock())
            paid_until = (datetime.fromtimestamp(now, UTC) + timedelta(days=30)).isoformat()
            updated = conn.execute(
                """UPDATE admin_vouchers SET redeemed=?,paid_until=?
                   WHERE digest=? AND redeemed IS NULL AND expires>?""",
                (now,paid_until,fingerprint(code),now),
            )
            return paid_until if updated.rowcount == 1 else None


class ReserveIssuer(VoucherService):
    """SQLite fixture for tests and local development; not constructed by the running bot."""
    def __init__(self, path: Path, secret: bytes, clock=time) -> None:
        self.path = path
        self._secret = secret
        self.clock = clock
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS admin_sessions (
                    chat INTEGER, sender INTEGER, expires INTEGER NOT NULL, tries INTEGER NOT NULL,
                    PRIMARY KEY (chat,sender)
                );
                CREATE TABLE IF NOT EXISTS admin_updates (
                    id INTEGER PRIMARY KEY, seen INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS admin_attempts (attempted INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS admin_totp (id INTEGER PRIMARY KEY CHECK(id=1), high_step INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS admin_vouchers (
                    digest TEXT PRIMARY KEY, issued INTEGER NOT NULL, expires INTEGER NOT NULL,
                    redeemed INTEGER, paid_until TEXT
                );
            """)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
