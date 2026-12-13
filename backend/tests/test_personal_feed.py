from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from alembic import command
from app_factory import create_policy_test_app as create_app
from app_factory import create_test_app
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, select, update
from test_news_navigation import NOW, add, publication
from test_news_navigation import data as data
from test_news_navigation import database as database

from app.models import (
    NewsPublication,
    NewsSource,
    NewsStory,
    NewsStoryPublication,
    PublicationRead,
    Subscription,
    User,
)
from app.news.stories import review_stories

FEED = "/api/v1/me/news/stories"
CSRF = {"Origin": "http://localhost", "X-SportsPulse-CSRF": "1"}


@pytest.fixture
def client(data):
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        client.cookies.set("sp_test_session", data.tokens[0])
        yield client


def event(
    data,
    *,
    day=NOW,
    person=None,
    team=None,
    headline="Вымышленный хоккеист рассказал о тренировке",
    status="MATCHED",
):
    post, source = publication(
        data,
        "fixture-feed",
        team=team or data.red,
        person=person,
        day=day,
        status=status,
    )
    with data.engine.begin() as db:
        db.execute(
            update(NewsPublication)
            .where(NewsPublication.id == post)
            .values(headline=headline)
        )
        story = add(db, NewsStory, sport_id=data.sport, is_synthetic=False)
        db.execute(
            insert(NewsStoryPublication).values(
                story_id=story, publication_id=post, sport_id=data.sport
            )
        )
    return story, post, source


def follow(data, **target):
    with data.engine.begin() as db:
        return add(db, Subscription, user_id=data.users[0], **target)


def mark(client, story, value=True):
    return client.put(f"{FEED}/{story}/read", json={"is_read": value}, headers=CSRF)


def test_migration_roundtrip(disposable_database):
    engine, config = disposable_database
    try:
        command.upgrade(config, "0011")
        with engine.begin() as db:
            owner = add(db, User, email="fixture-migration-owner@example.com")
        command.upgrade(config, "head")
        command.check(config)
        command.downgrade(config, "0011")
        with engine.connect() as db:
            assert (
                db.scalar(select(User.email).where(User.id == owner))
                == "fixture-migration-owner@example.com"
            )
        command.upgrade(config, "head")
        command.check(config)
    finally:
        command.downgrade(config, "base")


def test_intersection_filters_timezones_details_and_unread(data, client):
    story, post, source = event(data, person=data.player)
    other, _, _ = event(
        data, day=NOW - timedelta(days=1), headline="Вымышленный контракт"
    )
    follow(data, team_id=data.red)
    follow(data, person_id=data.player)
    follow(data, league_id=data.league)
    result = client.get(FEED).json()
    assert [item["id"] for item in result["items"]] == [story, other]
    item = result["items"][0]
    assert item["category"] == "interview" and not item["is_read"]
    assert {entity["kind"] for entity in item["entities"]} == {"team", "person"}
    assert item["publications"][0]["url"].startswith("https://fixture.invalid/")
    params = {
        "since": "2026-11-18T03:00:00+03:00",
        "until": "2026-11-18T01:00:00Z",
        "category": "interview",
        "source_id": source,
        "person_id": data.player,
    }
    assert [item["id"] for item in client.get(FEED, params=params).json()["items"]] == [
        story
    ]
    assert client.get(FEED, params={"team_id": data.blue}).json()["items"] == []
    assert client.get(f"{FEED}/{story}").status_code == 200
    assert mark(client, story).status_code == 200
    assert mark(client, story).status_code == 200
    assert [
        item["id"] for item in client.get(FEED, params={"unread": True}).json()["items"]
    ] == [other]
    assert client.get(FEED).json()["items"][0]["is_read"]
    assert [
        item["id"]
        for item in client.get(FEED, params={"read_state": "read"}).json()["items"]
    ] == [story]
    assert mark(client, story, False).status_code == 200
    assert not client.get(f"{FEED}/{story}").json()["is_read"]
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(PublicationRead)) == 0


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_keyset_insert_equal_times_and_new_member(data, client, order):
    follow(data, team_id=data.red)
    original = [event(data)[0] for _ in range(4)]
    expected = sorted(original, reverse=order == "desc")
    first = client.get(FEED, params={"limit": 2, "order": order}).json()
    assert [item["id"] for item in first["items"]] == expected[:2]
    inserted, post, _ = event(data, day=NOW - timedelta(days=2))
    # A newly received member must not reorder an existing story in this page session.
    with data.engine.begin() as db:
        db.execute(
            update(NewsStoryPublication)
            .where(NewsStoryPublication.publication_id == post)
            .values(story_id=expected[-1])
        )
        db.execute(
            update(NewsPublication)
            .where(NewsPublication.id == post)
            .values(published_at=NOW + timedelta(days=2))
        )
    second = client.get(
        FEED, params={"limit": 2, "order": order, "cursor": first["next_cursor"]}
    )
    assert second.status_code == 200, second.text
    assert [item["id"] for item in second.json()["items"]] == expected[2:]
    assert second.json()["next_cursor"] is None
    assert inserted not in expected


def test_merge_split_undo_and_cursor_restart(data, client):
    follow(data, team_id=data.red)
    first, post, _ = event(data)
    second, other_post, _ = event(data)
    cursor = client.get(FEED, params={"limit": 1}).json()["next_cursor"]
    assert mark(client, first).status_code == 200
    merged = review_stories(
        data.engine,
        "merge",
        first,
        app_env="production",
        actor="fixture",
        reason="test",
        destination=second,
    )
    assert client.get(FEED, params={"cursor": cursor}).status_code == 409
    assert not client.get(f"{FEED}/{second}").json()["is_read"]
    assert client.get(f"{FEED}/{first}").status_code == 404
    split = review_stories(
        data.engine,
        "split",
        second,
        app_env="production",
        actor="fixture",
        reason="test",
        publications=(post,),
    )
    assert client.get(f"{FEED}/{split['destination']}").json()["is_read"]
    assert not client.get(f"{FEED}/{second}").json()["is_read"]
    review_stories(
        data.engine,
        "undo",
        split["decision_id"],
        app_env="production",
        actor="fixture",
        reason="test",
    )
    review_stories(
        data.engine,
        "undo",
        merged["decision_id"],
        app_env="production",
        actor="fixture",
        reason="test",
    )
    assert client.get(f"{FEED}/{first}").json()["is_read"]
    assert not client.get(f"{FEED}/{second}").json()["is_read"]


def test_owner_csrf_validation_revocation_and_account_deletion(
    data, client, monkeypatch
):
    story, post, source = event(data)
    follow(data, team_id=data.red)
    assert client.put(f"{FEED}/{story}/read", json={"is_read": True}).status_code == 403
    for params in (
        {"cursor": "%%%"},
        {"order": "bad"},
        {"since": "2026-11-18T00:00:00"},
        {"since": NOW.isoformat(), "until": NOW.isoformat()},
        {"category": "made-up"},
        {"user_id": data.users[1]},
    ):
        assert client.get(FEED, params=params).status_code == 422
    assert (
        client.put(
            f"{FEED}/{story}/read", json={"is_read": "true"}, headers=CSRF
        ).status_code
        == 422
    )
    assert mark(client, story).status_code == 200
    client.cookies.set("sp_test_session", data.tokens[1])
    assert client.get(FEED).json()["items"] == []
    assert client.get(f"{FEED}/{story}").status_code == 404
    assert mark(client, story).status_code == 404
    with data.engine.begin() as db:
        add(db, Subscription, user_id=data.users[1], team_id=data.red)
    assert not client.get(f"{FEED}/{story}").json()["is_read"]
    client.cookies.clear()
    assert client.get(FEED).status_code == 401
    client.cookies.set("sp_test_session", data.tokens[0])
    with data.engine.begin() as db:
        db.execute(
            update(NewsSource).where(NewsSource.id == source).values(approval="HOLD")
        )
    assert client.get(FEED).json()["items"] == []
    assert client.get(f"{FEED}/{story}").status_code == 404
    assert mark(client, story, False).status_code == 404
    with data.engine.begin() as db:
        db.execute(delete(User).where(User.id == data.users[0]))
        assert db.scalar(select(func.count()).select_from(PublicationRead)) == 0


def test_public_gate_general_and_known_id(data, client, monkeypatch):
    story, post, source = event(data)
    follow(data, team_id=data.red)
    assert len(client.get("/api/v1/news/feed").json()["items"]) == 1
    monkeypatch.setenv("AUTH_ORIGIN", "https://public.example")
    monkeypatch.setenv("AUTH_RATE_KEY", "fictional-public-test-key-000000000")
    with TestClient(create_app(), base_url="https://public.example") as public:
        public.cookies.set("__Host-sp_session", data.tokens[0])
        assert public.get("/api/v1/news/feed").json()["items"] == []
        assert public.get(FEED).json()["items"] == []
        assert public.get(f"{FEED}/{story}").status_code == 404
        assert (
            public.put(
                f"{FEED}/{story}/read",
                json={"is_read": True},
                headers={"Origin": "https://public.example", "X-SportsPulse-CSRF": "1"},
            ).status_code
            == 404
        )
        assert public.get(f"/api/v1/news/stories/{story}").status_code == 404
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source)
                .values(approval="APPROVED")
            )
        assert public.get("/api/v1/news/feed").json()["items"] == []
        with data.engine.begin() as db:
            db.execute(
                update(NewsPublication)
                .where(NewsPublication.id == post)
                .values(local_only=False)
            )
        assert len(public.get("/api/v1/news/feed").json()["items"]) == 1
        assert len(public.get(FEED).json()["items"]) == 1
        assert public.get(f"{FEED}/{story}").status_code == 200
        with data.engine.begin() as db:
            db.execute(
                update(NewsPublication)
                .where(NewsPublication.id == post)
                .values(is_synthetic=True)
            )
        assert public.get("/api/v1/news/feed").json()["items"] == []


def test_filtered_members_do_not_expose_unmatched_and_revoked_sources(data, client):
    follow(data, team_id=data.red)
    story, post, source = event(data)
    other, other_post, hidden = event(data, team=data.blue, status="REVIEW_REQUIRED")
    with data.engine.begin() as db:
        db.execute(
            update(NewsStoryPublication)
            .where(NewsStoryPublication.publication_id == other_post)
            .values(story_id=story)
        )
    assert len(client.get(FEED).json()["items"]) == 1
    assert len(client.get(f"{FEED}/{story}").json()["publications"]) == 1
    assert client.get(f"{FEED}/{other}").status_code == 404


def test_read_new_publication_and_cursor_scope(data, client):
    follow(data, team_id=data.red)
    first, post, _ = event(data)
    second, new_post, _ = event(data)
    cursor = client.get(FEED, params={"limit": 1}).json()["next_cursor"]
    assert (
        client.get(FEED, params={"cursor": cursor, "order": "asc"}).status_code == 422
    )
    client.cookies.set("sp_test_session", data.tokens[1])
    assert client.get(FEED, params={"cursor": cursor}).status_code == 422
    client.cookies.set("sp_test_session", data.tokens[0])
    assert mark(client, first).status_code == 200
    with data.engine.begin() as db:
        db.execute(
            update(NewsStoryPublication)
            .where(NewsStoryPublication.publication_id == new_post)
            .values(story_id=first)
        )
    assert not client.get(f"{FEED}/{first}").json()["is_read"]
    assert client.get(FEED, params={"read_state": "read"}).json()["items"] == []
    assert client.get(FEED, params={"read_state": "read"}).json()["sources"] == []
    assert (
        client.get(FEED, params={"unread": True, "read_state": "read"}).status_code
        == 422
    )


def test_concurrent_read_and_source_revocation(data, client):
    follow(data, team_id=data.red)
    story, post, source = event(data)
    hidden_post, hidden_source = publication(
        data, "fixture-second-source", team=data.red
    )
    with data.engine.begin() as db:
        db.execute(
            insert(NewsStoryPublication).values(
                story_id=story, publication_id=hidden_post, sport_id=data.sport
            )
        )
        db.execute(
            update(NewsSource)
            .where(NewsSource.id == hidden_source)
            .values(approval="HOLD")
        )

    def read_once(_):
        with TestClient(create_test_app(), base_url="http://localhost") as other:
            other.cookies.set("sp_test_session", data.tokens[0])
            return mark(other, story).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(read_once, range(2))) == [200, 200]
    detail = client.get(f"{FEED}/{story}").json()
    assert [item["id"] for item in detail["publications"]] == [post]
    with data.engine.begin() as db:
        assert db.scalars(select(PublicationRead.publication_id)).all() == [post]
        db.execute(
            update(NewsSource)
            .where(NewsSource.id == hidden_source)
            .values(approval="LOCAL_ONLY")
        )
    assert not client.get(f"{FEED}/{story}").json()["is_read"]


def test_person_follow_does_not_expand_to_former_club(data, client):
    follow(data, person_id=data.player)
    transferred, _, _ = event(data, team=data.blue, person=data.player)
    unrelated, _, _ = event(data, team=data.red)
    assert [item["id"] for item in client.get(FEED).json()["items"]] == [transferred]
    with data.engine.begin() as db:
        db.execute(delete(Subscription).where(Subscription.user_id == data.users[0]))
    follow(data, team_id=data.red)
    assert [item["id"] for item in client.get(FEED).json()["items"]] == [unrelated]
