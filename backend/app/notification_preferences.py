"""SP-20 settings and read-only draft preview, with no external delivery."""

from datetime import UTC, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert

from app.auth import CurrentUser, CurrentUserForUpdate, Database, csrf
from app.models import NotificationPreference
from app.news.access import NewsAudience
from app.news.personal_feed import Filters, page
from app.telegram_bot.service import confirmed

router = APIRouter(
    prefix="/api/v1/me/notification-preferences", tags=["notification preferences"]
)
DEFAULTS = {
    "email_enabled": False,
    "telegram_enabled": False,
    "local_time": "09:00",
    "timezone": "UTC",
    "period_hours": 24,
}


class PreferenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email_enabled: bool = Field(strict=True)
    telegram_enabled: bool = Field(strict=True)
    local_time: str = Field(
        min_length=5, max_length=5, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    timezone: str = Field(min_length=1, max_length=100)
    period_hours: int = Field(strict=True, ge=1, le=168)

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value):
        try:
            if value in {"localtime", "posixrules"} or value.startswith(
                ("posix/", "right/")
            ):
                raise ValueError("Not an IANA zone")
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Unknown IANA timezone") from None
        return value


class PreviewInput(PreferenceInput):
    mode: Literal["member", "delivery"] = "delivery"
    at: AwareDatetime | None = None
    limit: int = Field(default=20, strict=True, ge=1, le=100)


def channel_check(payload, user, db, bot):
    if (
        payload.telegram_enabled
        and not confirmed(db, user.id, bot.key if bot else None)
    ) or (payload.email_enabled and user.email_verified_at is None):
        raise HTTPException(409, "Channel is not verified")


def read_settings(db, user_id):
    row = db.get(NotificationPreference, user_id)
    if row is None:
        return {**DEFAULTS, "configured": False, "updated_at": None}
    return {
        "email_enabled": row.email_enabled,
        "telegram_enabled": row.telegram_enabled,
        "local_time": row.local_time.strftime("%H:%M"),
        "timezone": row.timezone,
        "period_hours": row.period_hours,
        "configured": True,
        "updated_at": row.updated_at,
    }


def metadata(request, user, db):
    bot = request.app.state.telegram_bot
    return {
        "email_confirmed": user.email_verified_at is not None,
        "telegram_confirmed": confirmed(db, user.id, bot.key if bot else None),
        "cadence": "daily",
        "delivery_available": bool(bot and bot.delivery_enabled),
        "telegram_delivery_mode": "link" if bot and bot.link_origin else "news",
        "preview_modes": ["member", "delivery"]
        if request.app.state.member_news_audience is NewsAudience.MEMBER
        else ["delivery"],
    }


@router.get("")
def get_preferences(request: Request, user: CurrentUser, db: Database):
    return {**read_settings(db, user.id), **metadata(request, user, db)}


@router.put("", dependencies=[csrf])
def put_preferences(
    request: Request, payload: PreferenceInput, user: CurrentUserForUpdate, db: Database
):
    channel_check(payload, user, db, request.app.state.telegram_bot)
    values = {
        **payload.model_dump(),
        "local_time": time.fromisoformat(payload.local_time),
    }
    statement = insert(NotificationPreference).values(user_id=user.id, **values)
    db.execute(
        statement.on_conflict_do_update(
            index_elements=["user_id"],
            set_={**values, "updated_at": func.now()},
            where=or_(
                *(
                    getattr(NotificationPreference, key).is_distinct_from(value)
                    for key, value in values.items()
                )
            ),
        )
    )
    db.commit()
    return {**read_settings(db, user.id), **metadata(request, user, db)}


@router.post("/preview", dependencies=[csrf])
def preview_preferences(
    request: Request, payload: PreviewInput, user: CurrentUser, db: Database
):
    channel_check(payload, user, db, request.app.state.telegram_bot)
    if (
        payload.mode == "member"
        and request.app.state.member_news_audience is not NewsAudience.MEMBER
    ):
        raise HTTPException(403, "Member preview is unavailable")
    audience = (
        NewsAudience.MEMBER if payload.mode == "member" else NewsAudience.DELIVERY
    )
    try:
        end = payload.at.astimezone(UTC) if payload.at else datetime.now(UTC)
        start = end - timedelta(hours=payload.period_hours)
    except (OverflowError, ValueError):
        raise HTTPException(422, "Invalid preview period") from None
    result = page(
        request,
        Filters(since=start, until=end, limit=payload.limit),
        user.id,
        audience=audience,
    )
    zone = ZoneInfo(payload.timezone)
    return {
        "mode": payload.mode,
        "sent": False,
        "delivery_available": False,
        "window": {
            "since": start,
            "until": end,
            "local_since": start.astimezone(zone),
            "local_until": end.astimezone(zone),
        },
        "schedule": {
            "local_time": payload.local_time,
            "timezone": payload.timezone,
            "cadence": "daily",
        },
        "items": result["items"],
        "has_more": result["next_cursor"] is not None,
    }
