import secrets
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from alembic import command
from app_factory import create_policy_test_app as create_app
from app_factory import create_test_app
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, delete, insert, select, update

from app.auth_security import token_hash
from app.core.config import Settings
from app.models import (
    Base,
    Country,
    League,
    LeagueParticipation,
    NewsPublication,
    NewsPublicationMatch,
    NewsPublicationResolution,
    NewsSource,
    NewsStory,
    NewsStoryPublication,
    Person,
    Season,
    Sport,
    Subscription,
    Team,
    User,
    UserSession,
)
from app.news.entity_resolution import RULES_VERSION
from app.news.telegram import Channel
from app.seed_demo import seed_demo

NOW = datetime(2026, 11, 18, tzinfo=UTC)
NEWS = "/dashboard/news"
MINE = "/api/v1/me/news"


def add(db, model, **values):
    return db.scalar(insert(model).values(**values).returning(model.id))


@pytest.fixture(scope="module")
def database(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        yield engine
    finally:
        command.downgrade(config, "base")


@pytest.fixture
def data(database, monkeypatch):
    with database.begin() as db:
        sport = add(db, Sport, slug="hockey", name="Fixture sport")
        country = add(db, Country, code="ZZ", name="Fixture country")
        league = add(
            db,
            League,
            slug="khl",
            name="Fixture league",
            sport_id=sport,
            country_id=country,
        )
        red = add(
            db,
            Team,
            slug="spartak-moscow",
            name="Fixture Red",
            sport_id=sport,
            country_id=country,
            kind="club",
        )
        blue = add(
            db,
            Team,
            slug="cska-moscow",
            name="Fixture Blue",
            sport_id=sport,
            country_id=country,
            kind="club",
        )
        season = add(
            db,
            Season,
            slug="fixture-season",
            sport_id=sport,
            league_id=league,
            starts_on=date(2026, 9, 1),
            ends_on=date(2027, 7, 1),
        )
        db.execute(
            insert(LeagueParticipation),
            [
                {"season_id": season, "team_id": team, "sport_id": sport}
                for team in (red, blue)
            ],
        )
        player = add(db, Person, slug="fixture-player", name="Fixture player")
        users = []
        tokens = []
        for key in ("one", "two"):
            user = add(
                db,
                User,
                email=f"fixture-{key}@example.com",
                password_hash="unused-test-hash",
                email_verified_at=NOW,
            )
            token = secrets.token_urlsafe(32)
            db.execute(
                insert(UserSession).values(
                    user_id=user,
                    token_hash=token_hash(token),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
            )
            users.append(user)
            tokens.append(token)
    values = SimpleNamespace(
        engine=database,
        sport=sport,
        league=league,
        red=red,
        blue=blue,
        player=player,
        users=users,
        tokens=tokens,
    )
    yield values
    with database.begin() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(delete(table))


def publication(
    data,
    slug,
    *,
    team=None,
    person=None,
    status="MATCHED",
    day=NOW,
    approval="LOCAL_ONLY",
):
    with data.engine.begin() as db:
        source = db.scalar(select(NewsSource.id).where(NewsSource.slug == slug))
        if source is None:
            source = add(
                db,
                NewsSource,
                slug=slug,
                name="Fixture publisher",
                license_note="fixture-grant",
                approval=approval,
                allow_store=True,
                allow_display=True,
                allow_delivery=True,
            )
        url = f"https://fixture.invalid/{secrets.token_hex(6)}"
        post = add(
            db,
            NewsPublication,
            source_id=source,
            canonical_url=url,
            original_url=url,
            headline="Fixture event",
            published_at=day,
            retrieved_at=NOW,
            timestamp_kind="published",
            permission_ref="fixture-grant",
            origin="https://fixture.invalid",
            is_synthetic=False,
            local_only=True,
        )
        resolution = add(
            db,
            NewsPublicationResolution,
            publication_id=post,
            sport_id=data.sport,
            rules_version=RULES_VERSION,
            status=status,
            review_evidence=[],
        )
        for kind, target in (("team", team), ("person", person)):
            if target is not None:
                add(
                    db,
                    NewsPublicationMatch,
                    resolution_id=resolution,
                    **{f"{kind}_id": target},
                    confidence=100,
                    evidence=[],
                )
    return post, source


def seed_ui_news():
    """Explicitly guarded, disposable fixture for the black-box browser check."""
    settings = Settings()
    if settings.app_env != "test" or not settings.postgres_db.endswith("_test"):
        raise ValueError("UI news fixtures require a disposable test database")
    seed_demo(settings)
    engine = create_engine(settings.database_url)
    try:
        with engine.begin() as db:
            sport = db.scalar(select(Sport.id).where(Sport.slug == "hockey"))
            red = db.scalar(select(Team.id).where(Team.slug == "spartak-moscow"))
            player = db.scalar(select(Person.id).where(Person.slug == "demo-player"))
            blue = add(
                db,
                Team,
                slug="cska-moscow",
                name="Демо: Синяя команда",
                sport_id=sport,
                country_id=db.scalar(select(Country.id).limit(1)),
                kind="club",
            )
            season = db.scalar(select(Season.id).limit(1))
            db.execute(
                insert(LeagueParticipation).values(
                    season_id=season, team_id=blue, sport_id=sport
                )
            )
        data = SimpleNamespace(engine=engine, sport=sport)
        general, _ = publication(data, "telegram-hockeybz", team=red, person=player)
        club, _ = publication(data, "telegram-hc-spartak", team=red, person=player)
        publication(data, "telegram-cska-hockey", team=red)
        publication(data, "telegram-tebevukhokriknut", team=blue)
        with engine.begin() as db:
            story = add(db, NewsStory, sport_id=sport, is_synthetic=False)
            db.execute(
                insert(NewsStoryPublication),
                [
                    {"publication_id": post, "sport_id": sport, "story_id": story}
                    for post in (general, club)
                ],
            )
            db.execute(
                update(NewsPublication).values(
                    headline="Демо: тестовое событие для проверки интерфейса"
                )
            )
    finally:
        engine.dispose()


def follow(data, **target):
    with data.engine.begin() as db:
        return add(db, Subscription, user_id=data.users[0], **target)


def post_urls(response):
    assert response.status_code == 200, response.text
    return [post["url"] for item in response.json()["items"] for post in item["posts"]]


def test_editorial_channel_scope_validation():
    for kind, teams in (
        ("club", ()),
        ("club", ("a", "b")),
        ("news", ("a",)),
        ("insider", ("a",)),
    ):
        with pytest.raises(ValidationError):
            Channel(handle="fixture", name="Fixture", kind=kind, teams=teams)


def test_general_club_scope_and_filtered_story_members(data):
    general, _ = publication(data, "telegram-hockeybz", team=data.red)
    club, _ = publication(data, "telegram-hc-spartak", team=data.blue)
    other, _ = publication(data, "telegram-cska-hockey", team=data.red)
    with data.engine.begin() as db:
        story = add(db, NewsStory, sport_id=data.sport, is_synthetic=False)
        db.execute(
            insert(NewsStoryPublication),
            [
                {"publication_id": post, "story_id": story, "sport_id": data.sport}
                for post in (general, club, other)
            ],
        )
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        league = client.get(NEWS)
        assert len(post_urls(league)) == 1
        assert [channel["slug"] for channel in league.json()["channels"]] == [
            "telegram-hockeybz"
        ]
        red = client.get(NEWS, params={"team": "spartak-moscow"})
        assert len(red.json()["items"]) == 1
        assert len(post_urls(red)) == 2
        assert {channel["slug"] for channel in red.json()["channels"]} == {
            "telegram-hockeybz",
            "telegram-hc-spartak",
        }
        blue = client.get(NEWS, params={"team": "cska-moscow"})
        assert len(post_urls(blue)) == 1
        assert [channel["slug"] for channel in blue.json()["channels"]] == [
            "telegram-cska-hockey"
        ]
        narrowed = client.get(NEWS, params={"team": "spartak-moscow", "kind": "club"})
        assert len(post_urls(narrowed)) == 1
        assert len(narrowed.json()["channels"]) == 1
        assert (
            post_urls(client.get(NEWS, params={"source": "telegram-hc-spartak"})) == []
        )


def test_channels_cover_all_filtered_pages_and_never_leak_other_sources(data):
    for index in range(22):
        publication(
            data, "telegram-hockeybz", team=data.red, day=NOW + timedelta(minutes=index)
        )
    publication(
        data, "telegram-transfers-khl", team=data.red, day=NOW - timedelta(days=1)
    )
    publication(data, "telegram-cska-hockey", team=data.red)
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        first = client.get(NEWS, params={"team": "spartak-moscow"})
        assert len(first.json()["items"]) == 20
        assert first.json()["next_offset"] == 20
        assert {channel["slug"] for channel in first.json()["channels"]} == {
            "telegram-hockeybz",
            "telegram-transfers-khl",
        }
        second = client.get(NEWS, params={"team": "spartak-moscow", "offset": 20})
        assert len(second.json()["items"]) == 3
        assert not set(post_urls(first)) & set(post_urls(second))
        only = client.get(
            NEWS, params={"team": "spartak-moscow", "source": "telegram-transfers-khl"}
        )
        assert len(post_urls(only)) == 1
        assert [channel["slug"] for channel in only.json()["channels"]] == [
            "telegram-transfers-khl"
        ]


def test_personal_news_requires_session_and_uses_only_owner_preferences(data):
    publication(data, "telegram-hockeybz", team=data.red, person=data.player)
    publication(data, "telegram-hc-spartak", team=data.blue, status="REVIEW_REQUIRED")
    publication(data, "telegram-cska-hockey", team=data.red)
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        assert client.get(MINE).status_code == 401
        client.cookies.set("sp_test_session", data.tokens[0])
        assert post_urls(client.get(MINE)) == []
        follow(data, team_id=data.red)
        mine = client.get(MINE)
        assert len(post_urls(mine)) == 2
        assert mine.headers["cache-control"] == "no-store"
        assert {channel["slug"] for channel in mine.json()["channels"]} == {
            "telegram-hockeybz",
            "telegram-hc-spartak",
        }
        follow(data, person_id=data.player)
        assert len(post_urls(client.get(MINE))) == 2
        client.cookies.set("sp_test_session", data.tokens[1])
        assert post_urls(client.get(MINE, params={"user_id": data.users[0]})) == []
        assert len(post_urls(client.get(NEWS))) == 1


def test_league_subscription_and_person_independence(data):
    publication(data, "telegram-hockeybz", person=data.player)
    publication(data, "telegram-hc-spartak")
    publication(data, "telegram-cska-hockey")
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        client.cookies.set("sp_test_session", data.tokens[0])
        follow(data, person_id=data.player)
        assert len(post_urls(client.get(MINE))) == 1
        follow(data, league_id=data.league)
        assert len(post_urls(client.get(MINE))) == 3


def test_personal_read_paths_recheck_grants_and_public_factory(data, monkeypatch):
    _, source = publication(data, "telegram-hc-spartak")
    follow(data, team_id=data.red)
    with TestClient(create_test_app(), base_url="http://localhost") as local:
        local.cookies.set("sp_test_session", data.tokens[0])
        assert len(post_urls(local.get(MINE))) == 1
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source)
                .values(approval="HOLD")
            )
        assert post_urls(local.get(MINE)) == []
        assert local.get(MINE).json()["channels"] == []
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source)
                .values(approval="LOCAL_ONLY")
            )
    monkeypatch.setenv("AUTH_ORIGIN", "https://public.example")
    monkeypatch.setenv("AUTH_RATE_KEY", "fictional-public-key-for-test-0000")
    with TestClient(create_app(), base_url="https://public.example") as public:
        public.cookies.set("__Host-sp_session", data.tokens[0])
        assert post_urls(public.get(MINE)) == []
        assert public.get(MINE).json()["channels"] == []
