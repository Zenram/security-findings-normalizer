"""Issue opaque service tokens and verify their current scope in a local SQLite registry."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from src.service.schemas import IssuedToken, TokenInfo, TokenRequest
from src.service.settings import Principal

TOKEN_PATTERN = re.compile(r"sfn_[A-Za-z0-9_-]{43}")
METADATA = "token_id, team, user, access, created_at, expires_at, revoked_at, issued_by, revoked_by"
ACTIVE = "revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)"


class LastAdminError(Exception):
    """Create an active replacement before revoking the last Security RW token."""


def _digest(secret: str) -> bytes:
    # Security: the verifier stores a hash of a uniformly random 256-bit secret.
    return hashlib.sha256(secret.encode("ascii")).digest()


def _generate() -> str:
    return "sfn_" + secrets.token_urlsafe(32)


class TokenStore:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = directory / "tokens.sqlite3"
        self._bootstrap = directory / "bootstrap-token"
        with self._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tokens (
                token_id TEXT PRIMARY KEY, digest BLOB NOT NULL UNIQUE,
                team TEXT NOT NULL CHECK (team IN ('security', 'data', 'dev', 'devops')),
                user TEXT NOT NULL, access TEXT NOT NULL CHECK (access IN ('ro', 'rw')),
                created_at INTEGER NOT NULL, expires_at INTEGER, revoked_at INTEGER, issued_by TEXT, revoked_by TEXT,
                CHECK (access = 'ro' OR team = 'security')
            )""")
            if not any(column["name"] == "revoked_by" for column in db.execute("PRAGMA table_info(tokens)")):
                db.execute("ALTER TABLE tokens ADD COLUMN revoked_by TEXT")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._db)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _write(self):
        # Security: serialize issuance, revocation and bootstrap claims across processes.
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _insert(db: sqlite3.Connection, request: TokenRequest, secret: str, issued_by: str | None) -> IssuedToken:
        now = int(time.time())
        expires = now + 86_400 * request.expires_in_days
        issued = IssuedToken(token_id=uuid.uuid4().hex, team=request.team, user=request.user, access=request.access,
                             created_at=now, expires_at=expires, revoked_at=None, issued_by=issued_by, token=secret)
        db.execute("""INSERT INTO tokens (token_id, digest, team, user, access, created_at, expires_at, issued_by)
                      VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                   (issued.token_id, _digest(secret), issued.team, issued.user, issued.access, now, expires, issued_by))
        return issued

    def prepare_bootstrap(self) -> None:
        with self._write() as db:
            if db.execute("SELECT 1 FROM tokens LIMIT 1").fetchone() is not None:
                return
            # Security: plaintext exists only in this owner-readable handoff file until the operator claims it.
            # A restart after the file write and before commit can register the same unclaimed secret.
            secret = self._bootstrap.read_text(encoding="ascii") if self._bootstrap.exists() else ""
            if not TOKEN_PATTERN.fullmatch(secret):
                self._bootstrap.unlink(missing_ok=True)
                secret = _generate()
                fd = os.open(self._bootstrap, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="ascii") as pending:
                    pending.write(secret)
                    pending.flush()
                    os.fsync(pending.fileno())
            self._insert(db, TokenRequest(team="security", user="bootstrap", access="rw"), secret, None)

    def claim_bootstrap(self) -> str | None:
        with self._write() as db:
            if not self._bootstrap.exists():
                return None
            secret = self._bootstrap.read_text(encoding="ascii")
            if not TOKEN_PATTERN.fullmatch(secret):
                return None
            row = db.execute(f"SELECT {ACTIVE} AS active FROM tokens WHERE digest = ? AND issued_by IS NULL",
                             (int(time.time()), _digest(secret))).fetchone()
            if row is None:
                return None
            # Security: remove the original handoff file without revealing an expired or revoked credential.
            self._bootstrap.unlink()
            return secret if row["active"] else None

    def authenticate(self, secret: str) -> Principal | None:
        if not TOKEN_PATTERN.fullmatch(secret):
            return None
        with closing(self._connect()) as db:
            row = db.execute(f"SELECT token_id, team, user, access FROM tokens WHERE digest = ? AND {ACTIVE}",
                             (_digest(secret), int(time.time()))).fetchone()
        return Principal(key_id=row["token_id"], team=row["team"], user=row["user"], access=row["access"]) if row else None

    def issue(self, request: TokenRequest, issued_by: str) -> IssuedToken:
        with self._write() as db:
            return self._insert(db, request, _generate(), issued_by)

    def list_tokens(self) -> list[TokenInfo]:
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT {METADATA} FROM tokens ORDER BY created_at, token_id")
            return [TokenInfo(**dict(row)) for row in rows]

    def revoke(self, token_id: str, revoked_by: str) -> bool:
        now = int(time.time())
        with self._write() as db:
            target = db.execute("SELECT access, expires_at, revoked_at FROM tokens WHERE token_id = ?", (token_id,)).fetchone()
            if target is None:
                return False
            if target["revoked_at"] is not None:
                return True
            if target["access"] == "rw" and (target["expires_at"] is None or target["expires_at"] > now):
                others = db.execute(f"SELECT 1 FROM tokens WHERE token_id != ? AND access = 'rw' AND {ACTIVE} LIMIT 1",
                                    (token_id, now)).fetchone()
                if others is None:
                    raise LastAdminError
            db.execute("UPDATE tokens SET revoked_at = ?, revoked_by = ? WHERE token_id = ?", (now, revoked_by, token_id))
            return True
