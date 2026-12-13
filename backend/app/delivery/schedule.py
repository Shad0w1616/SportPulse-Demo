from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import DigestRun, NotificationPreference, TelegramBinding, User

MAX_DELAY = timedelta(hours=24)


def utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("An aware clock is required")
    return value.astimezone(UTC)


def wall_slot(day: date, local_time: time, timezone: str) -> datetime:
    """First occurrence in a fold; first valid minute after a missing wall time."""
    if local_time.tzinfo is not None or local_time.second or local_time.microsecond:
        raise ValueError("A naive minute-precision wall time is required")
    zone = ZoneInfo(timezone)
    wall = datetime.combine(day, local_time)
    for _ in range(24 * 60 + 1):
        candidates = []
        for fold in (0, 1):
            candidate = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if candidate.astimezone(zone).replace(tzinfo=None) == wall:
                candidates.append(candidate)
        if candidates:
            return min(candidates)
        wall += timedelta(minutes=1)
    raise ValueError("No valid daily slot")


def latest_due(now: datetime, local_time: time, timezone: str):
    now = utc(now)
    today = now.astimezone(ZoneInfo(timezone)).date()
    candidates = [
        wall_slot(today - timedelta(days=1), local_time, timezone),
        wall_slot(today, local_time, timezone),
    ]
    return max(slot for slot in candidates if slot <= now)


def channel_ready(
    user, preference, channel, *, db=None, bot_key=None, recipient_version=None
):
    if not user or not preference or not user.email_verified_at:
        return False
    if channel == "email":
        return preference.email_enabled
    if (
        channel != "telegram"
        or not preference.telegram_enabled
        or not db
        or not bot_key
    ):
        return False
    binding = db.get(TelegramBinding, user.id)
    return bool(
        binding
        and binding.bot_key == bot_key
        and binding.blocked_at is None
        and (recipient_version is None or binding.version == recipient_version)
    )


def enqueue_due(
    engine,
    now: datetime,
    *,
    batch_size=100,
    channels=("email",),
    telegram_bot_key=None,
    telegram_link_origin=None,
) -> int:
    now = utc(now)
    if not 1 <= batch_size <= 1000:
        raise ValueError("Invalid scheduler batch size")
    if not channels or set(channels) - {"email", "telegram"}:
        raise ValueError("Invalid scheduler channels")
    created, after = 0, 0
    while True:
        with engine.connect() as db:
            ids = db.scalars(
                select(User.id)
                .join(NotificationPreference, NotificationPreference.user_id == User.id)
                .where(
                    User.id > after,
                    User.email_verified_at.is_not(None),
                    or_(
                        *(
                            getattr(NotificationPreference, f"{channel}_enabled").is_(
                                True
                            )
                            for channel in channels
                        )
                    ),
                )
                .order_by(User.id)
                .limit(batch_size)
            ).all()
        if not ids:
            return created
        for owner in ids:
            with Session(engine) as db, db.begin():
                user = db.get(User, owner, with_for_update=True)
                preference = db.get(NotificationPreference, owner)
                if not user or not preference:
                    continue
                try:
                    due = latest_due(now, preference.local_time, preference.timezone)
                except (ValueError, ZoneInfoNotFoundError):
                    continue
                if due < preference.updated_at:
                    continue  # no slot predating opt-in or the current configuration
                for channel in dict.fromkeys(channels):
                    if not channel_ready(
                        user, preference, channel, db=db, bot_key=telegram_bot_key
                    ):
                        continue
                    binding = (
                        db.get(TelegramBinding, owner)
                        if channel == "telegram"
                        else None
                    )
                    end = db.scalar(
                        select(func.max(DigestRun.window_end)).where(
                            DigestRun.user_id == owner, DigestRun.channel == channel
                        )
                    )
                    if end is not None and due <= end:
                        continue
                    start = (
                        max(due - timedelta(hours=preference.period_hours), end)
                        if end is not None
                        else due - timedelta(hours=preference.period_hours)
                    )
                    expired = now >= due + MAX_DELAY
                    result = db.scalar(
                        insert(DigestRun)
                        .values(
                            user_id=owner,
                            channel=channel,
                            bot_key=binding.bot_key if binding else None,
                            recipient_version=binding.version if binding else None,
                            link_origin=telegram_link_origin if binding else None,
                            local_date=due.astimezone(
                                ZoneInfo(preference.timezone)
                            ).date(),
                            timezone=preference.timezone,
                            local_time=preference.local_time,
                            scheduled_at=due,
                            window_start=start,
                            window_end=due,
                            next_attempt_at=due,
                            idempotency_key=str(uuid4()),
                            status="expired" if expired else "pending",
                            completed_at=now if expired else None,
                        )
                        .on_conflict_do_nothing(
                            index_elements=["user_id", "channel", "local_date"]
                        )
                        .returning(DigestRun.id)
                    )
                    created += result is not None
        after = ids[-1]
