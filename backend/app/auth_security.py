import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import HTTPException, Request, Response
from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.auth_email import MemoryEmailAdapter, SMTPEmailAdapter
from app.core.config import Settings
from app.models import AuthRateLimit

SESSION_TTL = timedelta(hours=24)
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
PASSWORD_HASHER = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1)
_HASH_SLOTS = BoundedSemaphore(4)
# A real hash with the same cost as a stored password, used for unknown users.
_DUMMY_HASH = PASSWORD_HASHER.hash(secrets.token_urlsafe(32))

# Per operation: (IP budget, email budget, window).
RATE_LIMITS = {
    "telegram-link": (30, 6, timedelta(minutes=10)),
    "login": (30, 8, timedelta(minutes=15)),
    "register": (30, 5, timedelta(hours=1)),
    "request-reset": (30, 5, timedelta(hours=1)),
    "verify-email": (30, 0, timedelta(minutes=15)),
    "reset-password": (30, 0, timedelta(minutes=15)),
    "delete-account": (15, 8, timedelta(minutes=15)),
}


class AuthPolicy:
    def __init__(
        self,
        settings: Settings,
        *,
        test_transport: bool = False,
        operator_codes: bool | None = None,
    ) -> None:
        if test_transport and settings.app_env != "test":
            raise ValueError("Insecure transport is allowed only in isolated tests")
        self.secure = not test_transport
        self.cookie = "__Host-sp_session" if self.secure else "sp_test_session"
        self.origin = settings.auth_origin
        if self.origin:
            url = urlsplit(self.origin)
            allowed_schemes = {"https"} if self.secure else {"http", "https"}
            if (
                url.scheme not in allowed_schemes
                or not url.hostname
                or url.username is not None
                or self.origin != f"{url.scheme}://{url.netloc}"
            ):
                raise ValueError("AUTH_ORIGIN must be an origin without a path")
        rate_key = settings.auth_rate_key
        if not rate_key and self.secure and settings.app_env != "test":
            raise ValueError("Public authentication requires AUTH_RATE_KEY")
        self.rate_key = (
            _key_bytes(rate_key.get_secret_value())
            if rate_key
            else secrets.token_bytes(32)
        )
        use_memory = settings.app_env == "test" and operator_codes is not False
        if operator_codes is True and settings.app_env != "test":
            raise ValueError("Operator inbox is allowed only in isolated tests")
        self.mail = (
            SMTPEmailAdapter(settings)
            if settings.auth_email_backend == "smtp"
            else MemoryEmailAdapter()
            if use_memory
            else None
        )
        inbox_key = settings.auth_test_inbox_key
        self.inbox_key = (
            _key_bytes(inbox_key.get_secret_value())
            if isinstance(self.mail, MemoryEmailAdapter) and inbox_key
            else None
        )

    def check_csrf(self, request: Request) -> None:
        self.require_transport(request)
        expected = self.origin or str(request.base_url).rstrip("/")
        if request.headers.getlist("origin") != [expected] or request.headers.getlist(
            "x-sportspulse-csrf"
        ) != ["1"]:
            raise HTTPException(403, "Invalid request origin")

    def require_transport(self, request: Request) -> None:
        if self.secure and request.url.scheme != "https":
            raise HTTPException(403, "HTTPS required")

    def set_cookie(self, response: Response, token: str) -> None:
        response.set_cookie(
            self.cookie,
            token,
            max_age=int(SESSION_TTL.total_seconds()),
            httponly=True,
            secure=self.secure,
            samesite="strict",
            path="/",
        )

    def clear_cookie(self, response: Response) -> None:
        response.delete_cookie(
            self.cookie, httponly=True, secure=self.secure, samesite="strict", path="/"
        )

    def rate_hash(self, scope: str, value: str) -> str:
        return hmac.new(
            self.rate_key, f"{scope}:{value}".encode(), hashlib.sha256
        ).hexdigest()


def _key_bytes(value: str) -> bytes:
    if len(value) < 32:
        raise ValueError("Auth keys must be at least 32 characters")
    return value.encode()


def token_hash(token: str | None) -> str | None:
    if token is None or TOKEN_PATTERN.fullmatch(token) is None:
        return None
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _acquire_hash_slot() -> None:
    if not _HASH_SLOTS.acquire(blocking=False):
        raise HTTPException(503, "Authentication is busy")


def hash_password(password: str) -> str:
    _acquire_hash_slot()
    try:
        return PASSWORD_HASHER.hash(password)
    finally:
        _HASH_SLOTS.release()


def check_password(password: str, password_hash: str | None) -> bool:
    _acquire_hash_slot()
    try:
        PASSWORD_HASHER.verify(password_hash or _DUMMY_HASH, password)
    except VerifyMismatchError:
        return False
    finally:
        _HASH_SLOTS.release()
    return password_hash is not None


def throttle(request: Request, action: str, email: str | None = None) -> None:
    policy: AuthPolicy = request.app.state.auth
    ip_budget, email_budget, window = RATE_LIMITS[action]
    peer = request.client.host if request.client else "unknown"
    buckets = [("ip", peer, ip_budget)]
    if email is not None:
        buckets.append(("email", email, email_budget))

    blocked = False
    with Session(request.app.state.engine) as db, db.begin():
        # Use the database clock for all workers. The upsert serializes concurrent
        # updates to a bucket and starts a new window when the previous one expires.
        now = db.scalar(select(func.clock_timestamp()))
        for scope, value, budget in buckets:
            expired = AuthRateLimit.expires_at <= now
            statement = insert(AuthRateLimit).values(
                action=action,
                scope=scope,
                key_hash=policy.rate_hash(scope, value),
                attempts=1,
                expires_at=now + window,
            )
            counted = db.scalar(
                statement.on_conflict_do_update(
                    index_elements=["action", "scope", "key_hash"],
                    set_={
                        "attempts": case(
                            (expired, 1), else_=AuthRateLimit.attempts + 1
                        ),
                        "expires_at": case(
                            (expired, now + window), else_=AuthRateLimit.expires_at
                        ),
                    },
                    where=expired | (AuthRateLimit.attempts < budget),
                ).returning(AuthRateLimit.attempts)
            )
            if counted is None:
                blocked = True
                break
    if blocked:
        raise HTTPException(
            429,
            "Too many requests",
            headers={"Retry-After": str(int(window.total_seconds()))},
        )


def utc_now() -> datetime:
    return datetime.now(UTC)
