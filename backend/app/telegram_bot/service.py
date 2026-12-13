import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import (
    NotificationPreference,
    TelegramBinding,
    TelegramLinkChallenge,
    TelegramUpdate,
    User,
    UserSession,
)

LINK_TTL = timedelta(minutes=10)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def hint(chat_id):
    return "••••" + str(chat_id)[-4:]


def confirmed(db, user_id, bot_key):
    if not bot_key:
        return False
    binding = db.get(TelegramBinding, user_id)
    return bool(binding and binding.bot_key == bot_key and binding.blocked_at is None)


def disable_preference(db, user_id, now):
    preference = db.get(NotificationPreference, user_id)
    if preference and preference.telegram_enabled:
        preference.telegram_enabled, preference.updated_at = False, now


def mark_blocked(engine, user_id, bot_key, chat_id, version, now):
    with Session(engine) as db, db.begin():
        user = db.get(User, user_id, with_for_update=True)
        binding = db.get(TelegramBinding, user_id)
        if (
            user
            and binding
            and (binding.bot_key, binding.chat_id, binding.version)
            == (bot_key, chat_id, version)
        ):
            binding.blocked_at = now
            disable_preference(db, user_id, now)


def issue(db, user_id, session_hash, config, now):
    db.execute(
        delete(TelegramLinkChallenge).where(TelegramLinkChallenge.user_id == user_id)
    )
    token = secrets.token_urlsafe(32)
    db.add(
        TelegramLinkChallenge(
            token_hash=digest(token),
            user_id=user_id,
            session_hash=session_hash,
            bot_key=config.key,
            created_at=now,
            expires_at=now + LINK_TTL,
        )
    )
    return {
        "start_url": f"https://t.me/{config.username}?start={token}",
        "expires_at": now + LINK_TTL,
    }


def handle_update(engine, update, config, now):
    identifier = update.get("update_id") if isinstance(update, dict) else None
    if type(identifier) is not int or not 0 <= identifier < 2**63:
        return
    with Session(engine) as db, db.begin():
        db.execute(
            delete(TelegramUpdate).where(
                TelegramUpdate.received_at < now - timedelta(days=7)
            )
        )
        db.execute(
            delete(TelegramLinkChallenge).where(TelegramLinkChallenge.expires_at <= now)
        )
        accepted = db.scalar(
            insert(TelegramUpdate)
            .values(bot_key=config.key, update_id=identifier, received_at=now)
            .on_conflict_do_nothing()
            .returning(TelegramUpdate.update_id)
        )
        if accepted is None:
            return
        message = update.get("message") or update.get("my_chat_member")
        if not isinstance(message, dict):
            return
        chat, actor = message.get("chat"), message.get("from")
        if not isinstance(chat, dict) or not isinstance(actor, dict):
            return
        chat_id = chat.get("id")
        if (
            chat.get("type") != "private"
            or type(chat_id) is not int
            or not 0 < chat_id < 2**52
            or actor.get("id") != chat_id
            or type(actor.get("id")) is not int
            or actor.get("is_bot") is not False
        ):
            return
        stamp = message.get("date")
        if type(stamp) is not int:
            return
        try:
            event_at = datetime.fromtimestamp(stamp, UTC)
        except (ValueError, OverflowError, OSError):
            return
        if event_at > now + timedelta(seconds=60):
            return
        if "my_chat_member" in update:
            member = message.get("new_chat_member", {})
            if not isinstance(member, dict) or member.get("status") != "kicked":
                return
            owner = db.scalar(
                select(TelegramBinding.user_id).where(
                    TelegramBinding.bot_key == config.key,
                    TelegramBinding.chat_id == chat_id,
                )
            )
            user = db.get(User, owner, with_for_update=True) if owner else None
            binding = (
                db.get(TelegramBinding, owner, populate_existing=True) if user else None
            )
            if (
                binding
                and binding.bot_key == config.key
                and binding.chat_id == chat_id
                and event_at >= binding.confirmed_at.replace(microsecond=0)
            ):
                binding.blocked_at = now
                disable_preference(db, owner, now)
            return
        if message.get("forward_origin") or message.get("forward_from"):
            return
        text = message.get("text")
        if not isinstance(text, str):
            return
        if text in {"/stop", "/stop@" + config.username}:
            owner = db.scalar(
                select(TelegramBinding.user_id).where(
                    TelegramBinding.bot_key == config.key,
                    TelegramBinding.chat_id == chat_id,
                )
            )
            user = db.get(User, owner, with_for_update=True) if owner else None
            binding = (
                db.get(TelegramBinding, owner, populate_existing=True) if user else None
            )
            if (
                binding
                and binding.bot_key == config.key
                and binding.chat_id == chat_id
                and event_at >= binding.confirmed_at.replace(microsecond=0)
            ):
                disable_preference(db, owner, now)
            return
        match = re.fullmatch(r"/start(?:@([A-Za-z0-9_]+))? ([A-Za-z0-9_-]{43})", text)
        if not match or (match[1] and match[1].lower() != config.username.lower()):
            return
        key = digest(match[2])
        owner = db.scalar(
            select(TelegramLinkChallenge.user_id).where(
                TelegramLinkChallenge.token_hash == key
            )
        )
        user = db.get(User, owner, with_for_update=True) if owner else None
        challenge = db.get(TelegramLinkChallenge, key, with_for_update=True)
        if (
            not user
            or not user.email_verified_at
            or not challenge
            or challenge.bot_key != config.key
            or challenge.expires_at <= now
            or event_at < challenge.created_at - timedelta(seconds=30)
        ):
            return
        session = db.get(UserSession, challenge.session_hash)
        if not session or session.user_id != user.id or session.expires_at <= now:
            return
        if challenge.candidate_chat_id is None:
            challenge.candidate_chat_id = chat_id
