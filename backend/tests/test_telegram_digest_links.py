from dataclasses import replace
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from alembic import command
from sqlalchemy import func, insert, select, update
from test_telegram_notifications import CHAT, CLOCK, FakeClient, enable, run_state
from test_telegram_notifications import bot as bot
from test_telegram_notifications import client as client
from test_telegram_notifications import data as data
from test_telegram_notifications import database as database

from app.core.config import Settings
from app.delivery.queue import authorize, claim_next, prepare, send_prepared
from app.delivery.schedule import enqueue_due
from app.delivery.worker import tick
from app.models import (
    DigestEntry,
    NewsPublication,
    NewsSource,
    NotificationPreference,
    User,
)
from app.telegram_bot.config import BotConfig
from app.telegram_bot.transport import Reply, TelegramAdapter

ORIGIN = "https://private.example.invalid"


def adapter(data, bot, fake):
    return TelegramAdapter(
        data.engine, replace(bot, link_origin=ORIGIN), client=fake, clock=lambda: CLOCK
    )


def test_daily_link_uses_durable_queue_without_exporting_local_news(data, client, bot):
    _, post, source = enable(data, client)
    with data.engine.begin() as db:
        db.execute(
            update(NewsSource)
            .where(NewsSource.id == source)
            .values(approval="LOCAL_ONLY", allow_delivery=False, allow_display=False)
        )
    fake = FakeClient()
    worker = adapter(data, bot, fake)
    assert tick(data.engine, worker, lambda: CLOCK) == {"created": 1, "processed": 1}
    assert tick(data.engine, worker, lambda: CLOCK) == {"created": 0, "processed": 0}
    assert len(fake.calls) == 1
    message = fake.calls[0][1]
    assert message["chat_id"] == CHAT
    assert message["link_preview_options"] == {"is_disabled": True}
    assert "news.sportspulse" not in message["text"]
    with data.engine.connect() as db:
        private_post = db.execute(
            select(NewsPublication.headline, NewsPublication.original_url).where(
                NewsPublication.id == post
            )
        ).one()
        assert private_post.headline not in message["text"]
        assert private_post.original_url not in message["text"]
    address = next(
        line for line in message["text"].splitlines() if line.startswith("https://")
    )
    url = urlsplit(address)
    assert url.netloc == "private.example.invalid" and url.fragment == "my-news"
    run = run_state(data)[0]
    assert run["status"] == "sent" and run["link_origin"] == ORIGIN
    query = parse_qs(url.query)
    assert query == {
        "since": [run["window_start"].isoformat()],
        "until": [run["window_end"].isoformat()],
    }
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(DigestEntry)) == 0
    journal = client.get("/api/v1/me/digest-runs").json()["items"]
    assert journal[0]["format"] == "link"


@pytest.mark.parametrize("change", ["disable", "delete", "origin", "payload"])
def test_link_rechecks_recipient_and_format_before_network(data, client, bot, change):
    enable(data, client)
    fake = FakeClient()
    worker = adapter(data, bot, fake)
    enqueue_due(
        data.engine,
        CLOCK,
        channels=("telegram",),
        telegram_bot_key=bot.key,
        telegram_link_origin=ORIGIN,
    )
    claim = claim_next(data.engine, CLOCK)
    prepared = prepare(data.engine, claim, CLOCK)
    if change in {"disable", "delete"}:
        with data.engine.begin() as db:
            if change == "disable":
                db.execute(
                    update(NotificationPreference)
                    .where(NotificationPreference.user_id == data.users[0])
                    .values(telegram_enabled=False)
                )
            else:
                from sqlalchemy import delete

                db.execute(delete(User).where(User.id == data.users[0]))
        send_prepared(data.engine, prepared, worker, lambda: CLOCK)
    else:
        payload = authorize(data.engine, prepared, CLOCK)
        if change == "origin":
            payload["link_origin"] = "https://attacker.example.invalid"
        else:
            payload["items"] = [{"secret": "local headline"}]
        assert worker.send(payload).outcome == "failed"
    assert not fake.calls


def test_link_unknown_is_review_and_429_retries_without_duplicate_scheduling(
    data, client, bot
):
    enable(data, client)
    fake = FakeClient(
        Reply(429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 60}}),
        Reply(0, {}),
    )
    worker = adapter(data, bot, fake)
    tick(data.engine, worker, lambda: CLOCK)
    assert run_state(data)[0]["status"] == "retry"
    tick(data.engine, worker, lambda: CLOCK + timedelta(minutes=2))
    assert run_state(data)[0]["status"] == "review"
    tick(data.engine, worker, lambda: CLOCK + timedelta(minutes=3))
    assert len(fake.calls) == 2


def test_link_configuration_requires_https_origin(monkeypatch, bot):
    monkeypatch.setenv("TELEGRAM_DIGEST_MODE", "link")
    for origin in (
        "",
        "http://localhost:8000",
        "https://u:p@example.invalid",
        "https://example.invalid/path",
    ):
        with pytest.raises(ValueError):
            BotConfig.load(Settings(auth_origin=origin))
    assert BotConfig.load(Settings(auth_origin=ORIGIN)).link_origin == ORIGIN


def test_pending_link_uses_new_trusted_origin_after_server_move(data, client, bot):
    enable(data, client)
    enqueue_due(
        data.engine,
        CLOCK,
        channels=("telegram",),
        telegram_bot_key=bot.key,
        telegram_link_origin=ORIGIN,
    )
    claim = claim_next(data.engine, CLOCK)
    prepared = prepare(data.engine, claim, CLOCK)
    fake = FakeClient()
    moved = TelegramAdapter(
        data.engine,
        replace(bot, link_origin="https://vps.example.invalid"),
        client=fake,
        clock=lambda: CLOCK,
    )
    assert send_prepared(data.engine, prepared, moved, lambda: CLOCK)
    assert run_state(data)[0]["status"] == "sent"
    text = fake.calls[0][1]["text"]
    assert "https://vps.example.invalid/?" in text
    assert ORIGIN not in text


def test_link_migration_preserves_existing_preferences(disposable_database):
    engine, config = disposable_database
    try:
        command.upgrade(config, "0015")
        with engine.begin() as db:
            owner = db.scalar(
                insert(User)
                .values(email="fictional-link-migration@example.com")
                .returning(User.id)
            )
            db.execute(
                insert(NotificationPreference).values(
                    user_id=owner, timezone="Europe/Moscow", period_hours=48
                )
            )
        with engine.connect() as db:
            before = db.scalar(select(func.count()).select_from(NotificationPreference))
        command.upgrade(config, "head")
        command.check(config)
        command.downgrade(config, "0015")
        with engine.connect() as db:
            assert (
                db.scalar(select(func.count()).select_from(NotificationPreference))
                == before
            )
            assert (
                db.scalar(
                    select(NotificationPreference.timezone).where(
                        NotificationPreference.user_id == owner
                    )
                )
                == "Europe/Moscow"
            )
        command.upgrade(config, "head")
        command.check(config)
    finally:
        command.downgrade(config, "base")
