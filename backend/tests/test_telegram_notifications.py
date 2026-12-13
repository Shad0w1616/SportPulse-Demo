import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from alembic import command
from app_factory import create_policy_test_app as create_app
from app_factory import create_test_app
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, select, update
from test_delivery import CLOCK, content
from test_news_navigation import NOW, add
from test_personal_feed import CSRF, follow
from test_personal_feed import data as data
from test_personal_feed import database as database

from app.auth_security import RATE_LIMITS, token_hash
from app.core.config import Settings
from app.delivery.queue import claim_next, prepare, send_prepared
from app.delivery.schedule import enqueue_due
from app.delivery.worker import tick
from app.models import (
    DigestRun,
    NewsPublication,
    NewsSource,
    NotificationPreference,
    TelegramBinding,
    TelegramLinkChallenge,
    TelegramUpdate,
    User,
    UserSession,
)
from app.telegram_bot.config import BotConfig
from app.telegram_bot.service import LINK_TTL
from app.telegram_bot.transport import BotClient, Reply, TelegramAdapter, units

TOKEN = "123456:fictional_bot_token_1234567890"
HOOK = "fictional-webhook-secret-0000000000000000"
CHAT = 9000001234
API = "/api/v1/me/telegram"
WEBHOOK = "/api/v1/telegram/webhook"
VALUES = {
    "email_enabled": False,
    "telegram_enabled": True,
    "local_time": "09:00",
    "timezone": "UTC",
    "period_hours": 24,
}


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "fictional_sportnews_bot")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", HOOK)
    monkeypatch.setenv("TELEGRAM_DELIVERY_ENABLED", "true")
    monkeypatch.setattr("app.telegram_bot.api.now", lambda: NOW)
    return BotConfig.load(Settings())


@pytest.fixture
def client(data, bot):
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        client.cookies.set("sp_test_session", data.tokens[0])
        yield client


def issue(client):
    response = client.post(API + "/link", json={}, headers=CSRF)
    assert response.status_code == 200, response.text
    return parse_qs(urlsplit(response.json()["start_url"]).query)["start"][0]


def event(token, *, chat=CHAT, identifier=1, **patch):
    return {
        "update_id": identifier,
        "message": {
            "chat": {"type": "private", "id": chat},
            "from": {"id": chat, "is_bot": False},
            "date": int(NOW.timestamp()),
            "text": "/start " + token,
            **patch,
        },
    }


def incoming(client, update, secret=HOOK):
    return client.post(
        WEBHOOK, json=update, headers={"X-Telegram-Bot-Api-Secret-Token": secret}
    )


def link(client):
    token = issue(client)
    assert incoming(client, event(token)).status_code == 200
    assert client.post(API + "/confirm", json={}, headers=CSRF).status_code == 200
    return token


def enable(data, client):
    link(client)
    response = client.put(
        "/api/v1/me/notification-preferences", json=VALUES, headers=CSRF
    )
    assert response.status_code == 200, response.text
    with data.engine.begin() as db:
        db.execute(
            update(NotificationPreference)
            .where(NotificationPreference.user_id == data.users[0])
            .values(updated_at=NOW - timedelta(days=1))
        )
    follow(data, team_id=data.red)
    return content(data)


class FakeClient:
    def __init__(self, *replies, after=None):
        self.replies, self.calls, self.after = list(replies), [], after

    def call(self, method, data):
        self.calls.append((method, data))
        if self.after:
            self.after(len(self.calls))
        return (
            self.replies.pop(0)
            if self.replies
            else Reply(
                200,
                {
                    "ok": True,
                    "result": {
                        "message_id": len(self.calls),
                        "chat": {"id": data["chat_id"]},
                    },
                },
            )
        )


def run_state(data):
    with data.engine.connect() as db:
        return (
            db.execute(select(DigestRun.__table__).order_by(DigestRun.id))
            .mappings()
            .all()
        )


def test_telegram_migration_preserves_existing_data(disposable_database):
    engine, config = disposable_database
    try:
        command.upgrade(config, "0014")
        with engine.begin() as db:
            owner = add(db, User, email="fictional-telegram-migration@example.com")
            db.execute(insert(NotificationPreference).values(user_id=owner))
        command.upgrade(config, "head")
        command.check(config)
        command.downgrade(config, "0014")
        with engine.connect() as db:
            assert (
                db.scalar(
                    select(NotificationPreference.timezone).where(
                        NotificationPreference.user_id == owner
                    )
                )
                == "UTC"
            )
        command.upgrade(config, "head")
        command.check(config)
    finally:
        command.downgrade(config, "base")


def test_session_bound_link_confirm_enable_unlink(data, client, bot):
    assert client.get(API).json()["linked"] is False
    assert client.post(API + "/link", json={}).status_code == 403
    token = issue(client)
    with data.engine.connect() as db:
        row = db.execute(select(TelegramLinkChallenge.__table__)).mappings().one()
        assert token not in str(row)
        assert row["session_hash"] == token_hash(data.tokens[0])
    assert incoming(client, event(token)).status_code == 200
    assert client.get(API).json()["candidate_hint"] == "••••1234"
    assert client.get(API).json()["linked"] is False
    assert client.post(API + "/confirm", json={}, headers=CSRF).status_code == 200
    assert client.post(API + "/confirm", json={}, headers=CSRF).status_code == 409
    assert client.get(API).json()["linked"] is True
    assert (
        client.put(
            "/api/v1/me/notification-preferences", json=VALUES, headers=CSRF
        ).status_code
        == 200
    )
    assert client.delete(API, headers=CSRF).status_code == 204
    assert client.delete(API, headers=CSRF).status_code == 204
    assert client.get(API).json()["linked"] is False
    assert (
        client.get("/api/v1/me/notification-preferences").json()["telegram_enabled"]
        is False
    )


def test_other_session_and_account_cannot_confirm_or_steal_chat(data, client, bot):
    token = issue(client)
    incoming(client, event(token))
    session = secrets.token_urlsafe(32)
    with data.engine.begin() as db:
        db.execute(
            insert(UserSession).values(
                token_hash=token_hash(session),
                user_id=data.users[0],
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
    client.cookies.set("sp_test_session", session)
    assert client.get(API).json()["pending"] is False
    assert client.post(API + "/confirm", json={}, headers=CSRF).status_code == 409
    client.cookies.set("sp_test_session", data.tokens[0])
    assert client.post(API + "/confirm", json={}, headers=CSRF).status_code == 200
    client.cookies.set("sp_test_session", data.tokens[1])
    assert client.get(API).json()["linked"] is False
    other = issue(client)
    incoming(client, event(other, identifier=2))
    assert client.post(API + "/confirm", json={}, headers=CSRF).status_code == 409
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(TelegramBinding)) == 1


def test_expiry_reissue_and_logout_revoke_nonce(data, client, bot, monkeypatch):
    old, new = issue(client), issue(client)
    incoming(client, event(old))
    assert client.get(API).json()["candidate_hint"] is None
    incoming(client, event(new, identifier=2))
    monkeypatch.setattr("app.telegram_bot.api.now", lambda: NOW + LINK_TTL)
    assert client.post(API + "/confirm", json={}, headers=CSRF).status_code == 409
    assert client.get(API).json()["pending"] is False
    monkeypatch.setattr("app.telegram_bot.api.now", lambda: NOW)
    token = issue(client)
    assert client.post("/api/v1/auth/logout", headers=CSRF).status_code == 204
    incoming(client, event(token, identifier=3))
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(TelegramLinkChallenge)) == 0
        assert db.scalar(select(func.count()).select_from(TelegramBinding)) == 0


@pytest.mark.parametrize(
    "kind",
    [
        "group",
        "actor",
        "bot",
        "forward",
        "edited",
        "old",
        "future",
        "wrong-code",
        "wrong-bot",
    ],
)
def test_forged_or_ineligible_start_does_not_bind(data, client, bot, kind):
    token = issue(client)
    update = event(token)
    if kind == "group":
        update["message"]["chat"]["type"] = "supergroup"
    elif kind == "actor":
        update["message"]["from"]["id"] = 12345
    elif kind == "bot":
        update["message"]["from"]["is_bot"] = True
    elif kind == "forward":
        update["message"]["forward_origin"] = {"type": "user"}
    elif kind == "edited":
        update["edited_message"] = update.pop("message")
    elif kind == "old":
        update["message"]["date"] -= 100
    elif kind == "future":
        update["message"]["date"] += 100
    elif kind == "wrong-code":
        update["message"]["text"] = "/start " + "A" * 43
    else:
        update["message"]["text"] = "/start@other_bot " + token
    assert incoming(client, update).status_code == 200
    assert client.get(API).json()["candidate_hint"] is None
    assert client.post(API + "/confirm", json={}, headers=CSRF).status_code == 409


def test_webhook_provenance_size_replay_and_immutable_candidate(data, client, bot):
    token = issue(client)
    assert incoming(client, event(token), secret="wrong").status_code == 403
    assert (
        client.post(
            WEBHOOK,
            content="x" * 65537,
            headers={"X-Telegram-Bot-Api-Secret-Token": HOOK},
        ).status_code
        == 413
    )
    assert (
        client.post(
            WEBHOOK, content="{", headers={"X-Telegram-Bot-Api-Secret-Token": HOOK}
        ).status_code
        == 400
    )
    assert incoming(client, event(token)).status_code == 200
    incoming(client, event(token, chat=9000009999))
    incoming(client, event(token, chat=9000009999, identifier=2))
    assert client.get(API).json()["candidate_hint"] == "••••1234"
    assert (
        client.post(
            API + "/confirm", json={"user_id": data.users[1]}, headers=CSRF
        ).status_code
        == 422
    )
    assert client.post(API + "/confirm", json={}, headers=CSRF).status_code == 200
    incoming(client, event(token, chat=9000009999, identifier=3))
    assert client.get(API).json()["chat_hint"] == "••••1234"
    assert client.get(API).headers["cache-control"] == "no-store"
    with data.engine.connect() as db:
        assert token not in str(db.execute(select(TelegramUpdate.__table__)).all())


def test_rate_limit(data, client, bot, monkeypatch):
    monkeypatch.setitem(RATE_LIMITS, "telegram-link", (100, 2, timedelta(minutes=10)))
    issue(client)
    issue(client)
    assert client.post(API + "/link", json={}, headers=CSRF).status_code == 429


def test_public_webhook_without_session_and_account_deletion(
    data, client, bot, monkeypatch
):
    token = issue(client)
    monkeypatch.setenv("AUTH_ORIGIN", "https://public.example")
    monkeypatch.setenv("AUTH_RATE_KEY", "fictional-public-test-key-000000000")
    with TestClient(create_app(), base_url="https://public.example") as public:
        assert incoming(public, event(token)).status_code == 200
        assert public.get(API).status_code == 401
    assert client.post(API + "/confirm", json={}, headers=CSRF).status_code == 200
    with data.engine.begin() as db:
        db.execute(delete(User).where(User.id == data.users[0]))
        assert db.scalar(select(func.count()).select_from(TelegramBinding)) == 0
        assert db.scalar(select(func.count()).select_from(TelegramLinkChallenge)) == 0


def test_block_update_disables_and_old_event_cannot_block_new_binding(
    data, client, bot, monkeypatch
):
    link(client)
    client.put("/api/v1/me/notification-preferences", json=VALUES, headers=CSRF)
    update = {
        "update_id": 2,
        "my_chat_member": {
            "chat": {"id": CHAT, "type": "private"},
            "from": {"id": CHAT, "is_bot": False},
            "date": int(NOW.timestamp()),
            "new_chat_member": {"status": "kicked"},
        },
    }
    incoming(client, update)
    assert client.get(API).json()["blocked"] is True
    assert not client.get("/api/v1/me/notification-preferences").json()[
        "telegram_enabled"
    ]
    monkeypatch.setattr("app.telegram_bot.api.now", lambda: NOW + timedelta(minutes=2))
    token = issue(client)
    message = event(token, identifier=3)
    message["message"]["date"] += 120
    incoming(client, message)
    client.post(API + "/confirm", json={}, headers=CSRF)
    update["update_id"] = 4
    incoming(client, update)
    assert client.get(API).json()["linked"] is True


def test_live_adapter_queued_delivery_and_safe_message(data, client, bot):
    enable(data, client)
    fake = FakeClient()
    adapter = TelegramAdapter(data.engine, bot, client=fake, clock=lambda: CLOCK)
    assert tick(data.engine, adapter, lambda: CLOCK) == {"created": 1, "processed": 1}
    assert run_state(data)[0]["status"] == "sent"
    method, payload = fake.calls[0]
    assert method == "sendMessage" and payload["chat_id"] == CHAT
    assert (
        "https://fixture.invalid/" in payload["text"]
        and "Fixture publisher" in payload["text"]
    )
    assert "parse_mode" not in payload and units(payload["text"]) <= 4096
    assert tick(data.engine, adapter, lambda: CLOCK)["processed"] == 0
    journal = client.get("/api/v1/me/digest-runs").text
    assert TOKEN not in journal and HOOK not in journal and str(CHAT) not in journal


@pytest.mark.parametrize(
    "reply,status",
    [
        (
            Reply(
                429,
                {"ok": False, "error_code": 429, "parameters": {"retry_after": 120}},
            ),
            "retry",
        ),
        (
            Reply(
                403,
                {"ok": False, "error_code": 403, "description": "fictional-sensitive"},
            ),
            "failed",
        ),
        (Reply(500, {"ok": False}), "review"),
        (Reply(0, {}), "review"),
        (Reply(200, {"ok": True, "result": {"message_id": 1, "chat": []}}), "review"),
    ],
)
def test_telegram_errors_429_block_unknown(data, client, bot, reply, status):
    enable(data, client)
    fake = FakeClient(reply)
    adapter = TelegramAdapter(data.engine, bot, client=fake, clock=lambda: CLOCK)
    tick(data.engine, adapter, lambda: CLOCK)
    run = run_state(data)[0]
    assert run["status"] == status
    assert "fictional-sensitive" not in str(run)
    if status == "retry":
        assert run["next_attempt_at"] >= CLOCK + timedelta(seconds=120)
        assert (
            tick(
                data.engine,
                TelegramAdapter(
                    data.engine,
                    bot,
                    client=FakeClient(),
                    clock=lambda: CLOCK + timedelta(seconds=120),
                ),
                lambda: CLOCK + timedelta(seconds=120),
            )["processed"]
            == 1
        )
        assert run_state(data)[0]["status"] == "sent"
    if reply.status == 403:
        assert client.get(API).json()["blocked"] is True
        assert (
            client.get("/api/v1/me/notification-preferences").json()["telegram_enabled"]
            is False
        )


def test_unlink_and_relink_after_prepare_invalidates_recipient(data, client, bot):
    enable(data, client)
    enqueue_due(data.engine, CLOCK, channels=("telegram",), telegram_bot_key=bot.key)
    prepared = prepare(data.engine, claim_next(data.engine, CLOCK), CLOCK)
    client.delete(API, headers=CSRF)
    token = issue(client)
    incoming(client, event(token, chat=9000009999, identifier=2))
    client.post(API + "/confirm", json={}, headers=CSRF)
    with data.engine.begin() as db:
        db.execute(
            update(NotificationPreference).values(
                telegram_enabled=True, updated_at=NOW - timedelta(days=1)
            )
        )
    fake = FakeClient()
    assert not send_prepared(
        data.engine,
        prepared,
        TelegramAdapter(data.engine, bot, client=fake, clock=lambda: CLOCK),
        lambda: CLOCK,
    )
    assert fake.calls == []


@pytest.mark.parametrize("withdraw", [False, True])
def test_partial_message_outcome_does_not_blindly_retry(data, client, bot, withdraw):
    _, post, source = enable(data, client)
    _, other, _ = content(data)
    with data.engine.begin() as db:
        for key in (post, other):
            db.execute(
                update(NewsPublication)
                .where(NewsPublication.id == key)
                .values(
                    headline="Вымышленная новость " + "x" * 250,
                    original_url="https://fixture.invalid/" + str(key) + "x" * 1800,
                )
            )

    def after(number):
        if withdraw and number == 1:
            with data.engine.begin() as db:
                db.execute(
                    update(NewsSource)
                    .where(NewsSource.id == source)
                    .values(allow_delivery=False)
                )

    first = Reply(200, {"ok": True, "result": {"message_id": 1, "chat": {"id": CHAT}}})
    fake = FakeClient(first, Reply(429, {"ok": False, "error_code": 429}), after=after)
    tick(
        data.engine,
        TelegramAdapter(data.engine, bot, client=fake, clock=lambda: CLOCK),
        lambda: CLOCK,
    )
    assert run_state(data)[0]["status"] == "review"
    assert len(fake.calls) == (1 if withdraw else 2)
    assert all(units(call[1]["text"]) <= 4096 for call in fake.calls)


def test_bot_client_sanitizes_errors_and_denies_redirects(bot):
    client = BotClient(bot)

    class Broken:
        def open(self, request, timeout):
            assert (
                urlsplit(request.full_url).hostname == "api.telegram.org"
                and timeout == 10
            )
            raise OSError("https://api.telegram.org/bot" + TOKEN + "/sendMessage")

    client.opener = Broken()
    assert client.call("sendMessage", {"chat_id": CHAT}).status == 0
    assert client.call("deleteWebhook", {}).status == 0
    assert TOKEN not in repr(bot) and HOOK not in repr(bot)


@pytest.mark.parametrize("command", ["/stop", "/stop@fictional_sportnews_bot"])
def test_stop_disables_only_own_delivery(data, client, bot, command):
    link(client)
    client.put("/api/v1/me/notification-preferences", json=VALUES, headers=CSRF)
    incoming(client, event("", identifier=2, text=command, chat=CHAT + 1))
    assert client.get("/api/v1/me/notification-preferences").json()["telegram_enabled"]
    incoming(client, event("", identifier=3, text=command))
    assert not client.get("/api/v1/me/notification-preferences").json()[
        "telegram_enabled"
    ]
    assert client.get(API).json()["linked"]


def test_rotated_bot_cannot_send_or_confirm_old_challenge(
    data, client, bot, monkeypatch
):
    enable(data, client)
    token = issue(client)
    monkeypatch.setenv(
        "TELEGRAM_BOT_TOKEN", "123456:fictional_rotated_token_1234567890"
    )
    rotated = BotConfig.load(Settings())
    with TestClient(create_test_app(), base_url="http://localhost") as other:
        other.cookies.set("sp_test_session", data.tokens[0])
        assert not other.get(API).json()["linked"]
        incoming(other, event(token, identifier=2))
        assert other.post(API + "/confirm", json={}, headers=CSRF).status_code == 409
    fake = FakeClient()
    assert (
        tick(
            data.engine,
            TelegramAdapter(data.engine, rotated, client=fake),
            lambda: CLOCK,
        )["created"]
        == 0
    )
    assert not fake.calls


def test_telegram_never_delivers_local_only_content(data, client, bot):
    _, post, _ = enable(data, client)
    with data.engine.begin() as db:
        db.execute(
            update(NewsPublication)
            .where(NewsPublication.id == post)
            .values(local_only=True)
        )
    fake = FakeClient()
    tick(data.engine, TelegramAdapter(data.engine, bot, client=fake), lambda: CLOCK)
    assert not fake.calls
    assert run_state(data)[0]["status"] == "empty"


def test_missing_bot_configuration_stays_disabled(monkeypatch):
    for key in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_BOT_USERNAME",
        "TELEGRAM_WEBHOOK_SECRET",
    ):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("TELEGRAM_DELIVERY_ENABLED", "false")
    assert BotConfig.load(Settings()) is None
    with pytest.raises(ValueError, match="not enabled"):
        TelegramAdapter(None, None)
    monkeypatch.setenv("TELEGRAM_DELIVERY_ENABLED", "true")
    with pytest.raises(ValueError, match="requires bot configuration"):
        BotConfig.load(Settings())
