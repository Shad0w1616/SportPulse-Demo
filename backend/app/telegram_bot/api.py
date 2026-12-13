import hmac
import json
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.auth import CurrentUser, CurrentUserForUpdate, Database, csrf
from app.auth_security import throttle, token_hash
from app.models import TelegramBinding, TelegramLinkChallenge
from app.telegram_bot.service import disable_preference, handle_update, hint, issue

router = APIRouter(prefix="/api/v1/me/telegram", tags=["Telegram notifications"])
webhook_router = APIRouter(tags=["Telegram webhook"])


def now():
    return datetime.now(UTC)


class EmptyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


def config(request):
    value = request.app.state.telegram_bot
    if value is None:
        raise HTTPException(503, "Telegram bot is not configured")
    return value


def session_key(request):
    return token_hash(request.cookies.get(request.app.state.auth.cookie))


@router.get("")
def status(request: Request, user: CurrentUser, db: Database):
    bot = request.app.state.telegram_bot
    binding = db.get(TelegramBinding, user.id)
    matching = bool(bot and binding and binding.bot_key == bot.key)
    challenge = db.scalar(
        select(TelegramLinkChallenge).where(
            TelegramLinkChallenge.user_id == user.id,
            TelegramLinkChallenge.session_hash == session_key(request),
        )
    )
    pending = bool(
        bot
        and challenge
        and challenge.bot_key == bot.key
        and challenge.expires_at > now()
    )
    return {
        "available": bot is not None,
        "linked": matching and binding.blocked_at is None,
        "blocked": matching and binding.blocked_at is not None,
        "chat_hint": hint(binding.chat_id) if matching else None,
        "pending": pending,
        "candidate_hint": hint(challenge.candidate_chat_id)
        if pending and challenge.candidate_chat_id
        else None,
        "expires_at": challenge.expires_at if pending else None,
    }


@router.post("/link", dependencies=[csrf])
def create_link(
    payload: EmptyInput, request: Request, user: CurrentUserForUpdate, db: Database
):
    bot = config(request)
    throttle(request, "telegram-link", str(user.id))
    result = issue(db, user.id, session_key(request), bot, now())
    db.commit()
    return result


@router.post("/confirm", dependencies=[csrf])
def confirm_link(
    payload: EmptyInput, request: Request, user: CurrentUserForUpdate, db: Database
):
    bot = config(request)
    challenge = db.scalar(
        select(TelegramLinkChallenge)
        .where(
            TelegramLinkChallenge.user_id == user.id,
            TelegramLinkChallenge.session_hash == session_key(request),
        )
        .with_for_update()
    )
    if (
        not challenge
        or challenge.bot_key != bot.key
        or challenge.expires_at <= now()
        or challenge.candidate_chat_id is None
    ):
        raise HTTPException(409, "Link request is unavailable")
    try:
        db.execute(
            insert(TelegramBinding)
            .values(
                user_id=user.id,
                bot_key=bot.key,
                chat_id=challenge.candidate_chat_id,
                version=str(uuid4()),
                confirmed_at=now(),
                blocked_at=None,
            )
            .on_conflict_do_update(
                index_elements=["user_id"],
                set_={
                    "bot_key": bot.key,
                    "chat_id": challenge.candidate_chat_id,
                    "version": str(uuid4()),
                    "confirmed_at": now(),
                    "blocked_at": None,
                },
            )
        )
    except IntegrityError:
        raise HTTPException(409, "Chat is already linked") from None
    disable_preference(db, user.id, now())
    db.delete(challenge)
    db.commit()
    return {"linked": True}


@router.delete("", status_code=204, dependencies=[csrf])
def unlink(request: Request, user: CurrentUserForUpdate, db: Database):
    db.execute(
        delete(TelegramLinkChallenge).where(TelegramLinkChallenge.user_id == user.id)
    )
    db.execute(delete(TelegramBinding).where(TelegramBinding.user_id == user.id))
    disable_preference(db, user.id, now())
    db.commit()


@webhook_router.post("/api/v1/telegram/webhook")
async def webhook(request: Request):
    bot = request.app.state.telegram_bot
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if bot is None or not hmac.compare_digest(
        supplied.encode(), bot.webhook_secret.get_secret_value().encode()
    ):
        raise HTTPException(403, "Invalid webhook")
    body = bytearray()
    async for part in request.stream():
        body.extend(part)
        if len(body) > 65536:
            raise HTTPException(413, "Update too large")
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, "Invalid update") from None
    await run_in_threadpool(handle_update, request.app.state.engine, data, bot, now())
    return {"ok": True}
