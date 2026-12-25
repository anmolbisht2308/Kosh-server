"""Passwords, recovery codes, tokens and a small login rate limiter."""

import os
import secrets
import time
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import settings

_bearer = HTTPBearer(auto_error=False)


def hash_secret(raw: str) -> str:
    return bcrypt.hashpw(raw.encode()[:72], bcrypt.gensalt(rounds=12)).decode()


_DUMMY_HASH: str | None = None


def burn_check(raw: str) -> None:
    """Spend the same time as a real password check, so how fast a login fails doesn't say whether the email exists."""
    global _DUMMY_HASH
    _DUMMY_HASH = _DUMMY_HASH or hash_secret("kosh-no-such-user")
    check_secret(raw, _DUMMY_HASH)


def check_secret(raw: str, hashed: str | None) -> bool:
    if not hashed:
        return False
    try:
        return bcrypt.checkpw(raw.encode()[:72], hashed.encode())
    except ValueError:
        return False


def new_recovery_code() -> str:
    """12 characters in 3 groups, no look-alike letters: e.g. K7QM-2XRT-9HWD."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(12))
    return f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"


def normalize_recovery(code: str) -> str:
    c = "".join(ch for ch in code.upper() if ch.isalnum())
    return f"{c[:4]}-{c[4:8]}-{c[8:12]}"


def sign_token(user_id: str, token_version: int) -> str:
    now = datetime.now(UTC)
    return jwt.encode({"sub": user_id, "v": token_version, "iat": now, "exp": now + timedelta(days=30)}, settings.jwt_secret, algorithm="HS256")


def read_token(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> dict:
    if not creds:
        raise HTTPException(401, "Please log in")
    try:
        return jwt.decode(creds.credentials, settings.jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "Your session has ended. Please log in again.")


class RateLimiter:
    """At most `limit` attempts per key in `window` seconds (in memory; fine for one small instance)."""

    def __init__(self, limit: int, window: int):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def _live(self, key: str, create: bool = True) -> deque[float]:
        now = time.monotonic()
        q = self.hits[key] if create else self.hits.get(key, deque())
        while q and now - q[0] > self.window:
            q.popleft()
        if create and len(self.hits) > 20_000:  # spraying random keys must not grow memory forever
            for k in [k for k, v in self.hits.items() if not v or now - v[-1] > self.window]:
                del self.hits[k]
            self.hits[key] = q
        return q

    def guard(self, key: str) -> None:
        """Refuse if this key is already over the limit (doesn't count as an attempt, and stores nothing)."""
        if len(self._live(key, create=False)) >= self.limit:
            raise HTTPException(429, "Too many attempts. Please wait a few minutes and try again.")

    def hit(self, key: str) -> None:
        """Count one attempt (for logins: only failed ones, so a right password never locks anyone out)."""
        self._live(key).append(time.monotonic())

    def check(self, key: str) -> None:
        self.guard(key)
        self.hit(key)


login_limiter = RateLimiter(limit=10, window=15 * 60)  # keyed by IP + email, so one person's typos don't block others
# ...and a looser cap per email from anywhere, so guessing one account's password from many IPs is slow too
email_limiter = RateLimiter(limit=50, window=15 * 60)
# Indian mobile networks put many phones behind one shared IP, so the per-IP sign-up limit is generous.
signup_limiter = RateLimiter(limit=int(os.getenv("SIGNUP_LIMIT_PER_HOUR", "60")), window=60 * 60)
upload_limiter = RateLimiter(limit=20, window=60 * 60)


def client_ip(request: Request) -> str:
    """The caller's IP as seen by Cloud Run's front end. That proxy appends the real address to the END of
    X-Forwarded-For; anything earlier in the header was sent by the client and can be made up, so it must
    never be used as a rate-limit key."""
    fwd = [p.strip() for p in (request.headers.get("x-forwarded-for") or "").split(",") if p.strip()]
    if fwd:
        return fwd[-1]
    return request.client.host if request.client else "?"
