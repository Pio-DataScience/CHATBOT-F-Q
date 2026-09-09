from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Request

from .database import Database, utc_now


SESSION_COOKIE = "results_session"
password_hasher = PasswordHasher()


def hash_opaque_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    return password_hasher.hash(password)


def verify_password(stored_hash: str, password: str) -> bool:
    try:
        return password_hasher.verify(stored_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


@dataclass(frozen=True)
class Identity:
    kind: str
    id: str
    username: str
    role: str | None = None
    csrf_token: str | None = None
    scope: str | None = None


class LoginLimiter:
    def __init__(self, attempts: int = 5, window_seconds: int = 300):
        self.attempts = attempts
        self.window_seconds = window_seconds
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allowed(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            values = self._events[key]
            while values and values[0] <= now - self.window_seconds:
                values.popleft()
            return len(values) < self.attempts

    def failure(self, key: str) -> None:
        with self._lock:
            self._events[key].append(time.monotonic())

    def success(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)


def create_session(db: Database, user_id: int, remote_ip: str | None, duration: int) -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(seconds=duration)).isoformat(timespec="seconds")
    with db.connect() as connection:
        connection.execute(
            "INSERT INTO sessions(token_hash, user_id, csrf_token, expires_at, created_at, remote_ip) VALUES (?, ?, ?, ?, ?, ?)",
            (hash_opaque_token(token), user_id, csrf, expires, utc_now(), remote_ip),
        )
        connection.commit()
    return token, csrf


def session_identity(request: Request, db: Database) -> Identity | None:
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        return None
    now = utc_now()
    with db.connect() as connection:
        row = connection.execute(
            """SELECT s.token_hash, s.csrf_token, u.id, u.username, u.role
               FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ? AND s.expires_at > ? AND u.active = 1""",
            (hash_opaque_token(raw), now),
        ).fetchone()
        if row is None:
            connection.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_opaque_token(raw),))
            connection.commit()
            return None
    return Identity("session", str(row["id"]), row["username"], row["role"], row["csrf_token"])


def bearer_identity(request: Request, db: Database, required_scope: str) -> Identity | None:
    authorization = request.headers.get("authorization", "")
    scheme, separator, raw = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not raw:
        return None
    with db.connect() as connection:
        row = connection.execute(
            "SELECT id, name, scopes FROM api_tokens WHERE token_hash = ? AND revoked_at IS NULL",
            (hash_opaque_token(raw),),
        ).fetchone()
        if row is None or required_scope not in row["scopes"].split():
            return None
        connection.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (utc_now(), row["id"]))
        connection.commit()
    return Identity("token", str(row["id"]), row["name"], scope=required_scope)


def delete_session(db: Database, raw_token: str | None) -> None:
    if not raw_token:
        return
    with db.connect() as connection:
        connection.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_opaque_token(raw_token),))
        connection.commit()
