from datetime import timedelta

from sqlalchemy import create_engine, delete, exists, func, select, tuple_
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import AuthRateLimit, EmailToken, User, UserSession


def purge_expired(db: Session) -> dict[str, int]:
    now = db.scalar(select(func.clock_timestamp()))
    valid_token = exists().where(
        EmailToken.user_id == User.id, EmailToken.expires_at > now
    )
    pending = list(
        db.scalars(
            select(User.id)
            .where(
                User.email_verified_at.is_(None),
                User.created_at <= now - timedelta(days=7),
                ~valid_token,
            )
            .with_for_update(skip_locked=True)
        )
    )
    # Recheck after locking to account for a token issued concurrently.
    users = db.execute(delete(User).where(User.id.in_(pending), ~valid_token))
    tokens = db.execute(delete(EmailToken).where(EmailToken.expires_at <= now))
    sessions = db.execute(delete(UserSession).where(UserSession.expires_at <= now))
    # A request updates the IP and email buckets together. Skip rows it already
    # holds so cleanup cannot contend with that pair in reverse order.
    counter_key = (AuthRateLimit.action, AuthRateLimit.scope, AuthRateLimit.key_hash)
    expired_counters = (
        select(*counter_key)
        .where(AuthRateLimit.expires_at <= now)
        .with_for_update(skip_locked=True)
    )
    counters = db.execute(
        delete(AuthRateLimit).where(tuple_(*counter_key).in_(expired_counters))
    )
    return {
        "pending_accounts": users.rowcount,
        "sessions": sessions.rowcount,
        "tokens": tokens.rowcount,
        "rate_limits": counters.rowcount,
    }


if __name__ == "__main__":
    engine = create_engine(Settings().database_url, hide_parameters=True)
    try:
        with Session(engine) as db, db.begin():
            counts = purge_expired(db)
        print(counts)
    finally:
        engine.dispose()
