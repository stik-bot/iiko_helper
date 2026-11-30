"""Closed reserve issuance. No public request registration or redemption."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
import secrets
import sqlite3
from time import time
from typing import Callable


REQUEST_SECONDS = 30 * 60
CODE_SECONDS = 10 * 60
ISSUE_COOLDOWN = 30
GRANT_DAYS = 30
REQUEST_ID = re.compile(r"[0-9a-f]{24}")


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Issuance:
    status: str
    code: str = field(default="", repr=False)


class ReserveIssuer:
    def __init__(self, path: Path, clock: Callable[[], float] = time) -> None:
        self.path = path
        self.clock = clock
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS reserve_requests (
                id TEXT PRIMARY KEY,
                subject_hash TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                issue_update_id INTEGER UNIQUE,
                issued_at INTEGER,
                code_hash TEXT UNIQUE,
                code_expires_at INTEGER,
                grant_days INTEGER
            )""")

    def register_verified_request(self, verified_subject_id: str) -> str:
        """Internal interface for a future authenticated request producer."""
        if not verified_subject_id or len(verified_subject_id) > 256:
            raise ValueError("Verified subject required")
        identifier = secrets.token_hex(12)
        now = int(self.clock())
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("INSERT INTO reserve_requests(id,subject_hash,expires_at) VALUES(?,?,?)",
                         (identifier, fingerprint(verified_subject_id), now + REQUEST_SECONDS))
        return identifier

    def issue(self, request_id: str, update_id: int) -> Issuance:
        if not REQUEST_ID.fullmatch(request_id) or type(update_id) is not int or update_id < 0:
            return Issuance("unavailable")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            now = int(self.clock())
            if conn.execute("SELECT 1 FROM reserve_requests WHERE issue_update_id=?", (update_id,)).fetchone():
                return Issuance("duplicate")
            row = conn.execute("SELECT expires_at,issued_at FROM reserve_requests WHERE id=?", (request_id,)).fetchone()
            if row is None or row[0] <= now or row[1] is not None:
                return Issuance("unavailable")
            if conn.execute("SELECT 1 FROM reserve_requests WHERE issued_at>? LIMIT 1",
                            (now - ISSUE_COOLDOWN,)).fetchone():
                return Issuance("cooldown")
            code = "RV-" + secrets.token_urlsafe(16)
            conn.execute("""UPDATE reserve_requests SET issue_update_id=?, issued_at=?, code_hash=?,
                            code_expires_at=?, grant_days=? WHERE id=?""",
                         (update_id, now, fingerprint(code), min(row[0], now + CODE_SECONDS), GRANT_DAYS, request_id))
        return Issuance("issued", code)
