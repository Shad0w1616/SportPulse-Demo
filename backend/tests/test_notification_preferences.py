from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from alembic import command
from app_factory import create_policy_test_app as create_app
from app_factory import create_test_app
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, inspect, select, update
from sqlalchemy.exc import IntegrityError
from test_news_navigation import NOW, add
from test_personal_feed import CSRF, event, follow
from test_personal_feed import client as client
from test_personal_feed import data as data
from test_personal_feed import database as database

from app.models import (
    NewsPublication,
    NewsSource,
    NotificationPreference,
    PublicationRead,
    User,
)

API = "/api/v1/me/notification-preferences"
VALUES = {
    "email_enabled": True,
    "telegram_enabled": False,
    "local_time": "09:15",
    "timezone": "Europe/Moscow",
    "period_hours": 24,
}


def preview(client, **values):
    return client.post(
        API + "/preview",
        json={
            **VALUES,
            "mode": "member",
            "at": (NOW + timedelta(hours=1)).isoformat(),
            **values,
        },
        headers=CSRF,
    )


def test_migration_roundtrip_preserves_users(disposable_database):
    engine, config = disposable_database
    try:
        command.upgrade(config, "0012")
        with engine.begin() as db:
            owner = add(db, User, email="fixture-preferences-migration@example.com")
        command.upgrade(config, "head")
        command.check(config)
        with engine.connect() as db:
            assert (
                db.scalar(select(func.count()).select_from(NotificationPreference)) == 0
            )
        command.downgrade(config, "0012")
        assert "notification_preferences" not in inspect(engine).get_table_names()
        with engine.connect() as db:
            assert (
                db.scalar(select(User.email).where(User.id == owner))
                == "fixture-preferences-migration@example.com"
            )
        command.upgrade(config, "head")
        command.check(config)
    finally:
        command.downgrade(config, "base")


def test_defaults_repeat_save_owner_isolation_and_csrf(data, client):
    initial = client.get(API)
    assert initial.status_code == 200
    assert initial.headers["cache-control"] == "no-store"
    assert initial.json()["configured"] is False
    assert initial.json()["timezone"] == "UTC"
    assert initial.json()["email_enabled"] is False
    assert initial.json()["telegram_confirmed"] is False
    assert initial.json()["delivery_available"] is False
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(NotificationPreference)) == 0
    assert client.put(API, json=VALUES).status_code == 403
    saved = client.put(API, json=VALUES, headers=CSRF)
    assert saved.status_code == 200, saved.text
    assert saved.json()["configured"] is True
    assert {key: saved.json()[key] for key in VALUES} == VALUES
    assert (
        client.put(API, json=VALUES, headers=CSRF).json()["updated_at"]
        == saved.json()["updated_at"]
    )
    assert (
        client.put(
            API, json={**VALUES, "user_id": data.users[1]}, headers=CSRF
        ).status_code
        == 422
    )
    client.cookies.set("sp_test_session", data.tokens[1])
    assert not client.get(API, params={"user_id": data.users[0]}).json()["configured"]
    other_values = {
        **VALUES,
        "email_enabled": False,
        "timezone": "Asia/Tokyo",
        "local_time": "00:00",
    }
    assert client.put(API, json=other_values, headers=CSRF).status_code == 200
    client.cookies.set("sp_test_session", data.tokens[0])
    assert client.get(API).json()["timezone"] == "Europe/Moscow"
    client.cookies.clear()
    assert client.get(API).status_code == 401
    assert client.put(API, json=VALUES, headers=CSRF).status_code == 401
    assert preview(client).status_code == 401


@pytest.mark.parametrize(
    "invalid",
    [
        {"timezone": "Unknown/Zone"},
        {"timezone": "localtime"},
        {"timezone": "/etc/passwd"},
        {"local_time": "24:00"},
        {"local_time": "9:15"},
        {"local_time": "09:15:00"},
        {"local_time": "09:15+03:00"},
        {"period_hours": 0},
        {"period_hours": 169},
        {"period_hours": True},
        {"period_hours": "24"},
        {"email_enabled": "true"},
    ],
)
def test_invalid_inputs_do_not_change_settings(data, client, invalid):
    assert client.put(API, json={**VALUES, **invalid}, headers=CSRF).status_code == 422
    assert preview(client, **invalid).status_code == 422
    assert not client.get(API).json()["configured"]


def test_unconfirmed_channel_and_preview_validation(data, client):
    assert (
        client.put(
            API, json={**VALUES, "telegram_enabled": True}, headers=CSRF
        ).status_code
        == 409
    )
    assert preview(client, telegram_enabled=True).status_code == 409
    assert preview(client, mode="other").status_code == 422
    assert preview(client, at="2026-11-18T00:00:00").status_code == 422
    assert preview(client, at="0001-01-01T00:00:00Z").status_code == 422
    assert preview(client, limit=101).status_code == 422
    assert (
        client.post(API + "/preview", json={**VALUES, "mode": "member"}).status_code
        == 403
    )
    with data.engine.begin() as db:
        db.execute(
            update(User)
            .where(User.id == data.users[0])
            .values(email_verified_at=None, password_hash=None)
        )
    assert client.put(API, json=VALUES, headers=CSRF).status_code == 401
    assert preview(client).status_code == 401


def test_concurrent_repeat_and_account_deletion(data):
    app = create_test_app()

    def save(_):
        with TestClient(app, base_url="http://localhost") as client:
            client.cookies.set("sp_test_session", data.tokens[0])
            response = client.put(API, json=VALUES, headers=CSRF)
            assert response.status_code == 200
            return response.json()["updated_at"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        stamps = list(pool.map(save, range(2)))
    assert stamps[0] == stamps[1]
    with data.engine.begin() as db:
        assert db.scalar(select(func.count()).select_from(NotificationPreference)) == 1
        db.execute(delete(User).where(User.id == data.users[0]))
        assert db.scalar(select(func.count()).select_from(NotificationPreference)) == 0


def test_preview_window_dedup_draft_and_no_side_effects(data, client):
    follow(data, team_id=data.red)
    follow(data, person_id=data.player)
    story, post, _ = event(data, person=data.player)
    event(data, day=NOW - timedelta(days=2))
    event(data, day=NOW + timedelta(hours=1))
    assert client.put(API, json=VALUES, headers=CSRF).status_code == 200
    saved = client.get(API).json()
    with data.engine.begin() as db:
        db.execute(
            insert(PublicationRead).values(user_id=data.users[0], publication_id=post)
        )
    result = preview(client, timezone="Asia/Tokyo", period_hours=12)
    assert result.status_code == 200, result.text
    body = result.json()
    assert [item["id"] for item in body["items"]] == [story]
    assert body["sent"] is False and body["mode"] == "member"
    assert body["schedule"]["timezone"] == "Asia/Tokyo"
    assert datetime.fromisoformat(body["window"]["until"]) == NOW + timedelta(hours=1)
    assert client.get(API).json() == saved
    assert preview(client, timezone="Asia/Tokyo", period_hours=12).json() == body
    event(data, day=NOW + timedelta(minutes=1))
    limited = preview(client, limit=1).json()
    assert len(limited["items"]) == 1 and limited["has_more"] is True
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(PublicationRead)) == 1
    client.cookies.set("sp_test_session", data.tokens[1])
    assert preview(client).json()["items"] == []


def test_delivery_preview_and_public_cannot_widen_admission(data, client, monkeypatch):
    follow(data, team_id=data.red)
    story, post, source = event(data)
    assert len(preview(client).json()["items"]) == 1
    assert preview(client, mode="delivery").json()["items"] == []
    with data.engine.begin() as db:
        db.execute(
            update(NewsSource)
            .where(NewsSource.id == source)
            .values(approval="APPROVED", allow_delivery=False)
        )
        db.execute(
            update(NewsPublication)
            .where(NewsPublication.id == post)
            .values(local_only=False)
        )
    assert preview(client, mode="delivery").json()["items"] == []
    with data.engine.begin() as db:
        db.execute(
            update(NewsSource)
            .where(NewsSource.id == source)
            .values(allow_delivery=True)
        )
    assert [
        item["id"] for item in preview(client, mode="delivery").json()["items"]
    ] == [story]
    monkeypatch.setenv("AUTH_ORIGIN", "https://public.example")
    monkeypatch.setenv("AUTH_RATE_KEY", "fictional-public-test-key-000000000")
    with TestClient(create_app(), base_url="https://public.example") as public:
        public.cookies.set("__Host-sp_session", data.tokens[0])
        headers = {**CSRF, "Origin": "https://public.example"}
        assert public.get(API).json()["preview_modes"] == ["delivery"]
        assert (
            public.post(
                API + "/preview", json={**VALUES, "mode": "member"}, headers=headers
            ).status_code
            == 403
        )
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source)
                .values(approval="HOLD")
            )
        assert (
            public.post(
                API + "/preview", json={**VALUES, "mode": "delivery"}, headers=headers
            ).json()["items"]
            == []
        )
        assert public.get("/api/v1/news/feed").json()["items"] == []


@pytest.mark.parametrize(
    "at,expected",
    [
        ("2026-03-29T01:30:00Z", "2026-03-29T03:30:00+02:00"),
        ("2026-10-25T01:30:00Z", "2026-10-25T02:30:00+01:00"),
    ],
)
def test_iana_dst_projection_preserves_elapsed_window(data, client, at, expected):
    body = preview(client, timezone="Europe/Berlin", at=at).json()
    assert body["window"]["local_until"] == expected
    assert datetime.fromisoformat(body["window"]["until"]) - datetime.fromisoformat(
        body["window"]["since"]
    ) == timedelta(hours=24)


def test_database_constraints(data):
    for values in (
        {"period_hours": 0},
        {"local_time": datetime(2026, 1, 1, 9, 0, 1).time()},
    ):
        with pytest.raises(IntegrityError), data.engine.begin() as db:
            db.execute(
                insert(NotificationPreference).values(user_id=data.users[0], **values)
            )
