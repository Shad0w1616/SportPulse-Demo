import hmac
import logging
import secrets
from collections.abc import Iterator
from datetime import timedelta
from typing import Annotated, Literal

from email_validator import EmailNotValidError, validate_email
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    Response,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.auth_email import EmailAdapter, EmailDeliveryError, EmailPurpose, TestEmail
from app.auth_security import (
    SESSION_TTL,
    AuthPolicy,
    check_password,
    hash_password,
    throttle,
    token_hash,
    utc_now,
)
from app.models import AuthRateLimit, EmailToken, User, UserSession

router = APIRouter(prefix="/api/v1", tags=["accounts"])
Password = Annotated[str, Field(min_length=1, max_length=1024)]
NewPassword = Annotated[str, Field(min_length=15, max_length=1024)]
TOKEN_TTL = {"verify": timedelta(hours=24), "reset": timedelta(minutes=30)}


class AuthInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmailInput(AuthInput):
    email: Annotated[str, Field(max_length=320)]

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        try:
            parsed = validate_email(
                value.strip(), check_deliverability=False, allow_smtputf8=False
            )
        except EmailNotValidError:
            raise ValueError("Invalid email address") from None
        return parsed.ascii_email.lower()


class LoginInput(EmailInput):
    password: Password


class DeleteInput(AuthInput):
    password: Password


class TokenInput(AuthInput):
    token: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$", max_length=43)]
    password: NewPassword


class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    role: Literal["user", "admin"]


def auth_database(request: Request) -> Iterator[Session]:
    with Session(request.app.state.engine) as db:
        yield db


Database = Annotated[Session, Depends(auth_database)]


def _policy(request: Request) -> AuthPolicy:
    return request.app.state.auth


def same_origin(request: Request) -> None:
    _policy(request).check_csrf(request)


csrf = Depends(same_origin)


def _session_user(request: Request, db: Session, *, lock: bool = False) -> User:
    policy = _policy(request)
    policy.require_transport(request)
    digest = token_hash(request.cookies.get(policy.cookie))
    if digest is None:
        raise HTTPException(401, "Authentication required")
    # Mutating routes lock the user first, then recheck the session. Password
    # reset/deletion take the same user lock before invalidating credentials.
    statement = (
        select(User)
        .join(UserSession, UserSession.user_id == User.id)
        .where(
            UserSession.token_hash == digest,
            UserSession.expires_at > utc_now(),
            User.email_verified_at.is_not(None),
        )
    )
    user = db.scalar(statement.with_for_update(of=User) if lock else statement)
    if user is None or (
        lock
        and db.scalar(
            select(UserSession.user_id).where(
                UserSession.token_hash == digest, UserSession.expires_at > utc_now()
            )
        )
        != user.id
    ):
        raise HTTPException(401, "Authentication required")
    return user


def current_user(request: Request, db: Database) -> User:
    return _session_user(request, db)


CurrentUser = Annotated[User, Depends(current_user)]


def current_user_for_update(request: Request, db: Database) -> User:
    return _session_user(request, db, lock=True)


CurrentUserForUpdate = Annotated[User, Depends(current_user_for_update)]


def require_admin(user: CurrentUser) -> User:
    if user.role != "admin":
        raise HTTPException(403, "Administrator role required")
    return user


def _issue_email(
    engine: Engine, mail: EmailAdapter, email: str, purpose: EmailPurpose
) -> None:
    with Session(engine) as db, db.begin():
        if purpose == "verify":
            db.execute(
                insert(User)
                .values(email=email)
                .on_conflict_do_nothing(index_elements=[User.email])
            )
        user = db.scalar(select(User).where(User.email == email).with_for_update())
        if user is None or (user.email_verified_at is None) != (purpose == "verify"):
            return
        token = secrets.token_urlsafe(32)
        expires_at = utc_now() + TOKEN_TTL[purpose]
        db.add(
            EmailToken(
                token_hash=token_hash(token),
                user_id=user.id,
                purpose=purpose,
                expires_at=expires_at,
            )
        )
        db.flush()
        try:
            mail.deliver(
                email, TestEmail(purpose=purpose, token=token, expires_at=expires_at)
            )
        except EmailDeliveryError:
            # Roll back the undelivered token. Do not log recipient, link or server reply.
            db.rollback()
            logging.getLogger(__name__).error("auth_email_delivery_failed")


def _request_email(
    request: Request, tasks: BackgroundTasks, email: str, purpose: EmailPurpose
) -> None:
    mail = _policy(request).mail
    if mail is None:
        raise HTTPException(503, "Email delivery is unavailable")
    throttle(request, "register" if purpose == "verify" else "request-reset", email)
    # Account-dependent lookup and delivery take place after the generic response.
    tasks.add_task(_issue_email, request.app.state.engine, mail, email, purpose)


@router.post("/auth/register", status_code=202, dependencies=[csrf])
def register(payload: EmailInput, request: Request, tasks: BackgroundTasks) -> None:
    _request_email(request, tasks, payload.email, "verify")


@router.post("/auth/request-password-reset", status_code=202, dependencies=[csrf])
def request_reset(
    payload: EmailInput, request: Request, tasks: BackgroundTasks
) -> None:
    _request_email(request, tasks, payload.email, "reset")


def _set_password(
    payload: TokenInput, request: Request, db: Session, purpose: EmailPurpose
) -> None:
    throttle(request, "verify-email" if purpose == "verify" else "reset-password")
    digest = token_hash(payload.token)
    token_user = select(EmailToken.user_id).where(
        EmailToken.token_hash == digest,
        EmailToken.purpose == purpose,
        EmailToken.expires_at > utc_now(),
    )
    with db.begin():
        user = db.scalar(
            select(User)
            .where(User.id == token_user.scalar_subquery())
            .with_for_update()
        )
        invalid = HTTPException(400, "Invalid or expired email token")
        if user is None or (user.email_verified_at is None) != (purpose == "verify"):
            raise invalid
        token = db.scalar(
            select(EmailToken).where(
                EmailToken.token_hash == digest,
                EmailToken.user_id == user.id,
                EmailToken.purpose == purpose,
                EmailToken.expires_at > utc_now(),
            )
        )
        if token is None:
            raise invalid
        user.password_hash = hash_password(payload.password)
        if purpose == "verify":
            user.email_verified_at = utc_now()
        db.execute(delete(EmailToken).where(EmailToken.user_id == user.id))
        db.execute(delete(UserSession).where(UserSession.user_id == user.id))
        if mail := _policy(request).mail:
            mail.clear(user.email, purpose)


@router.post("/auth/verify-email", status_code=204, dependencies=[csrf])
def verify_email(payload: TokenInput, request: Request, db: Database) -> None:
    _set_password(payload, request, db, "verify")


@router.post("/auth/reset-password", status_code=204, dependencies=[csrf])
def reset_password(payload: TokenInput, request: Request, db: Database) -> None:
    _set_password(payload, request, db, "reset")


@router.post("/auth/login", dependencies=[csrf])
def login(
    payload: LoginInput, request: Request, response: Response, db: Database
) -> UserRead:
    throttle(request, "login", payload.email)
    policy = _policy(request)
    credentials = db.execute(
        select(User.id, User.password_hash).where(User.email == payload.email)
    ).one_or_none()
    db.rollback()
    saved_hash = credentials.password_hash if credentials else None
    if not check_password(payload.password, saved_hash) or credentials is None:
        raise HTTPException(401, "Invalid email or password")
    with db.begin():
        user = db.get(User, credentials.id, with_for_update=True)
        if user is None or user.password_hash != saved_hash:
            raise HTTPException(401, "Invalid email or password")
        if previous := token_hash(request.cookies.get(policy.cookie)):
            db.execute(delete(UserSession).where(UserSession.token_hash == previous))
        token = secrets.token_urlsafe(32)
        db.add(
            UserSession(
                token_hash=token_hash(token),
                user_id=user.id,
                expires_at=utc_now() + SESSION_TTL,
            )
        )
        result = UserRead.model_validate(user)
    policy.set_cookie(response, token)
    return result


@router.post("/auth/logout", status_code=204, dependencies=[csrf])
def logout(request: Request, response: Response, db: Database) -> None:
    policy = _policy(request)
    if digest := token_hash(request.cookies.get(policy.cookie)):
        with db.begin():
            db.execute(delete(UserSession).where(UserSession.token_hash == digest))
    policy.clear_cookie(response)


@router.post("/auth/logout-all", status_code=204, dependencies=[csrf])
def logout_all(request: Request, response: Response, db: Database) -> None:
    with db.begin():
        user = _session_user(request, db, lock=True)
        db.execute(delete(UserSession).where(UserSession.user_id == user.id))
    _policy(request).clear_cookie(response)


@router.get("/me")
def me(user: CurrentUser) -> UserRead:
    return UserRead.model_validate(user)


@router.delete("/me", status_code=204, dependencies=[csrf])
def delete_me(
    payload: DeleteInput, request: Request, response: Response, db: Database
) -> None:
    policy = _policy(request)
    with db.begin():
        user = _session_user(request, db, lock=True)
        throttle(request, "delete-account", user.email)
        if not check_password(payload.password, user.password_hash):
            raise HTTPException(401, "Invalid email or password")
        db.execute(
            delete(AuthRateLimit).where(
                AuthRateLimit.scope == "email",
                AuthRateLimit.key_hash == policy.rate_hash("email", user.email),
            )
        )
        db.delete(user)
        if policy.mail:
            policy.mail.clear(user.email)
    policy.clear_cookie(response)


@router.get("/admin/me")
def admin_me(user: Annotated[User, Depends(require_admin)]) -> UserRead:
    return UserRead.model_validate(user)


test_inbox_router = APIRouter(prefix="/api/v1/auth", tags=["local test inbox"])


@test_inbox_router.post("/test-inbox", dependencies=[csrf], include_in_schema=False)
def read_test_inbox(payload: EmailInput, request: Request) -> list[TestEmail]:
    policy = _policy(request)
    key = request.headers.get("x-sportspulse-inbox-key", "").encode()
    if (
        policy.inbox_key is None
        or policy.mail is None
        or not hmac.compare_digest(key, policy.inbox_key)
    ):
        raise HTTPException(404)
    return policy.mail.inbox(payload.email)
