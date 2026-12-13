import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from alembic import command
from app_factory import create_policy_test_app as create_app
from app_factory import create_test_app
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, inspect, select, update
from sqlalchemy.exc import IntegrityError

from app.auth_security import hash_password, token_hash
from app.models import (
    Base,
    Country,
    League,
    LeagueParticipation,
    NewsPublication,
    NewsPublicationMatch,
    NewsPublicationResolution,
    NewsSource,
    Person,
    Season,
    Sport,
    Subscription,
    Team,
    TeamMembership,
    User,
    UserSession,
)
from app.news.access import NewsAudience
from app.news.entity_resolution import RULES_VERSION
from app.subscription_matching import matching_subscription_ids

API = "/api/v1/me/subscriptions"
ORIGIN = "http://localhost"
CSRF = {"Origin": ORIGIN, "X-SportsPulse-CSRF": "1"}
NOW = datetime(2026, 11, 18, tzinfo=UTC)
PASSWORD = "Fictional subscription test password"


def add(db, model, **values):
    return db.scalar(insert(model).values(**values).returning(model.id))


def test_subscription_migration_round_trip(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "0009")
    try:
        with engine.begin() as db:
            user = add(db, User, email="migration-fixture@example.com")
            person = add(db, Person, slug="fixture-person", name="Fictional person")
        command.upgrade(config, "head")
        command.check(config)
        with engine.begin() as db:
            add(db, Subscription, user_id=user, person_id=person)
        assert {
            tuple(fk["constrained_columns"])
            for fk in inspect(engine).get_foreign_keys("subscriptions")
        } == {("user_id",), ("league_id",), ("team_id",), ("person_id",)}
        command.downgrade(config, "0009")
        assert "subscriptions" not in inspect(engine).get_table_names()
        with engine.connect() as db:
            assert db.scalar(select(User.id)) == user
            assert db.scalar(select(Person.id)) == person
        command.upgrade(config, "head")
        command.check(config)
        with engine.connect() as db:
            assert db.scalar(select(func.count()).select_from(Subscription)) == 0
    finally:
        command.downgrade(config, "base")


@pytest.fixture(scope="module")
def database(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        yield engine
    finally:
        command.downgrade(config, "base")


@pytest.fixture(scope="module")
def password_hash():
    return hash_password(PASSWORD)


@pytest.fixture
def data(database, password_hash):
    values = {}
    with database.begin() as db:
        values["sport"] = add(db, Sport, slug="fixture-ice", name="Fictional ice sport")
        values["other_sport"] = add(
            db, Sport, slug="fixture-ball", name="Fictional ball sport"
        )
        home = add(db, Country, code="ZZ", name="Fictional home")
        foreign = add(db, Country, code="YY", name="Fictional foreign")
        for key, sport in (
            ("league", values["sport"]),
            ("next_league", values["sport"]),
            ("ball_league", values["other_sport"]),
        ):
            values[key] = add(
                db,
                League,
                slug=f"fixture-{key}",
                name=f"Fictional {key}",
                sport_id=sport,
                country_id=home,
            )
        for key, kind, country in (
            ("old", "club", foreign),
            ("new", "club", home),
            ("national", "national", home),
        ):
            values[key] = add(
                db,
                Team,
                slug=f"fixture-{key}",
                name=f"Fictional {key}",
                sport_id=values["sport"],
                country_id=country,
                kind=kind,
            )
        values["season"] = add(
            db,
            Season,
            league_id=values["league"],
            sport_id=values["sport"],
            slug="fixture-2026",
            starts_on=date(2026, 9, 1),
            ends_on=date(2027, 7, 1),
        )
        values["next_season"] = add(
            db,
            Season,
            league_id=values["next_league"],
            sport_id=values["sport"],
            slug="fixture-2027",
            starts_on=date(2027, 7, 1),
            ends_on=date(2028, 7, 1),
        )
        for season in (values["season"], values["next_season"]):
            db.execute(
                insert(LeagueParticipation).values(
                    season_id=season, team_id=values["old"], sport_id=values["sport"]
                )
            )
        for key in ("player", "coach"):
            values[key] = add(
                db, Person, slug=f"fixture-{key}", name=f"Fictional {key}"
            )
        values["membership"] = add(
            db,
            TeamMembership,
            person_id=values["player"],
            team_id=values["old"],
            role="player",
            starts_on=date(2025, 1, 1),
        )
        add(
            db,
            TeamMembership,
            person_id=values["coach"],
            team_id=values["new"],
            role="head_coach",
            starts_on=date(2025, 1, 1),
        )
        for key in ("user", "other_user"):
            values[key] = add(
                db,
                User,
                email=f"{key}@example.com",
                password_hash=password_hash,
                email_verified_at=NOW,
            )
            token = secrets.token_urlsafe(32)
            values[f"{key}_token"] = token
            db.execute(
                insert(UserSession).values(
                    user_id=values[key],
                    token_hash=token_hash(token),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
            )
    yield SimpleNamespace(engine=database, **values)
    with database.begin() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(delete(table))


@pytest.fixture
def app(data):
    return create_test_app()


@pytest.fixture
def client(app, data):
    with TestClient(app, base_url=ORIGIN) as client:
        client.cookies.set("sp_test_session", data.user_token)
        yield client


def subscribe(client, **target):
    result = client.post(API, json=target, headers=CSRF)
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    return result.json()


@pytest.mark.parametrize(
    "kind,key",
    [
        ("league", "league"),
        ("league", "ball_league"),
        ("team", "old"),
        ("team", "national"),
        ("person", "player"),
        ("person", "coach"),
    ],
)
def test_supported_targets_and_repeat(client, data, kind, key):
    target = {f"{kind}_id": getattr(data, key)}
    first = subscribe(client, **target)
    assert subscribe(client, **target) == first
    assert first["kind"] == kind
    assert first["target_id"] == getattr(data, key)
    page = client.get(API).json()
    assert page["items"] == [first]
    assert page["limit"] == 20 and page["offset"] == 0


def test_concurrent_requests_are_idempotent(app, data):
    def create(_):
        with TestClient(app, base_url=ORIGIN) as client:
            client.cookies.set("sp_test_session", data.user_token)
            return subscribe(client, person_id=data.player)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(create, range(8)))
    assert all(item == results[0] for item in results)
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(Subscription)) == 1


def test_account_deletion_serializes_with_subscription_creation(app, data):
    def operation(remove):
        with TestClient(app, base_url=ORIGIN) as client:
            client.cookies.set("sp_test_session", data.user_token)
            if remove:
                return client.request(
                    "DELETE", "/api/v1/me", json={"password": PASSWORD}, headers=CSRF
                ).status_code
            return client.post(
                API, json={"person_id": data.player}, headers=CSRF
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        created, deleted = list(pool.map(operation, [False, True]))
    assert created in {200, 401}
    assert deleted == 204
    with data.engine.connect() as db:
        assert db.scalar(select(User.id).where(User.id == data.user)) is None
        assert (
            db.scalar(select(Subscription.id).where(Subscription.user_id == data.user))
            is None
        )


def test_owner_isolation_pagination_and_delete(client, app, data):
    first = subscribe(client, league_id=data.league)
    second = subscribe(client, team_id=data.old)
    assert client.get(API, params={"limit": 1}).json()["items"] == [first]
    assert client.get(API, params={"limit": 1, "offset": 1}).json()["items"] == [second]
    with TestClient(app, base_url=ORIGIN) as other:
        other.cookies.set("sp_test_session", data.other_user_token)
        assert other.get(API).json()["items"] == []
        theirs = subscribe(other, team_id=data.old)
        assert theirs["id"] != second["id"]
        assert other.delete(f"{API}/{first['id']}", headers=CSRF).status_code == 204
        assert other.get(API).json()["items"] == [theirs]
    assert client.get(API).json()["items"] == [first, second]
    for _ in range(2):
        assert client.delete(f"{API}/{first['id']}", headers=CSRF).status_code == 204
        assert (
            client.request(
                "DELETE", API, json={"team_id": data.old}, headers=CSRF
            ).status_code
            == 204
        )
    assert client.get(API).json()["items"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"person_id": None},
        {"team_id": 0},
        {"team_id": -1},
        {"team_id": True},
        {"team_id": "1"},
        {"team_id": 1.2},
        {"team_id": 2147483648},
        {"team_id": 1, "person_id": 1},
        {"team_id": 1, "user_id": 2},
    ],
)
def test_invalid_targets(client, payload):
    result = client.post(API, json=payload, headers=CSRF)
    assert result.status_code == 422
    assert result.json() == {"detail": "Invalid account input"}


@pytest.mark.parametrize("kind", ["league", "team", "person"])
def test_unknown_target_and_recovery(client, data, kind):
    assert (
        client.post(API, json={f"{kind}_id": 2147483647}, headers=CSRF).status_code
        == 404
    )
    assert client.get(API).json()["items"] == []
    subscribe(client, person_id=data.player)


def test_disabled_sport_target(client, data):
    with data.engine.begin() as db:
        db.execute(update(Sport).where(Sport.id == data.sport).values(is_active=False))
    assert (
        client.post(API, json={"league_id": data.league}, headers=CSRF).status_code
        == 404
    )
    assert client.post(API, json={"team_id": data.old}, headers=CSRF).status_code == 404


def test_session_csrf_and_validation(client, app, data):
    with TestClient(app, base_url=ORIGIN) as guest:
        assert guest.get(API).status_code == 401
        assert (
            guest.post(API, json={"person_id": data.player}, headers=CSRF).status_code
            == 401
        )
        assert guest.delete(f"{API}/1", headers=CSRF).status_code == 401
    assert client.post(API, json={"person_id": data.player}).status_code == 403
    assert (
        client.post(
            API,
            json={"person_id": data.player},
            headers={**CSRF, "Origin": "https://other.example"},
        ).status_code
        == 403
    )
    assert client.get(API, params={"limit": 101}).status_code == 422
    assert client.get(API, params={"offset": -1}).status_code == 422
    assert client.delete(f"{API}/0", headers=CSRF).status_code == 422
    with data.engine.begin() as db:
        db.execute(delete(UserSession).where(UserSession.user_id == data.user))
    assert client.get(API).status_code == 401
    assert (
        client.post(API, json={"person_id": data.player}, headers=CSRF).status_code
        == 401
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"team_id": 1, "person_id": 1},
        {"user_id": 2147483647, "person_id": 1},
        {"league_id": 2147483647},
        {"team_id": 2147483647},
        {"person_id": 2147483647},
    ],
)
def test_database_enforces_one_target_and_fks(data, overrides):
    with pytest.raises(IntegrityError), data.engine.begin() as db:
        add(db, Subscription, **({"user_id": data.user} | overrides))


@pytest.mark.parametrize(
    "kind,key", [("league", "league"), ("team", "national"), ("person", "player")]
)
def test_database_uniqueness_and_account_cascade(client, data, kind, key):
    target = {f"{kind}_id": getattr(data, key)}
    subscribe(client, **target)
    with pytest.raises(IntegrityError), data.engine.begin() as db:
        add(db, Subscription, user_id=data.user, **target)
    assert (
        client.request(
            "DELETE", "/api/v1/me", json={"password": PASSWORD}, headers=CSRF
        ).status_code
        == 204
    )
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(Subscription)) == 0


def test_unapproved_scope_cannot_activate_subscriptions(client, data, monkeypatch):
    subscribe(client, person_id=data.player)
    monkeypatch.setenv("AUTH_ORIGIN", "https://public.example")
    monkeypatch.setenv("AUTH_RATE_KEY", "fictional-public-test-key-000000000")
    with TestClient(create_app(), base_url="https://public.example") as public:
        public.cookies.set("__Host-sp_session", data.user_token)
        headers = {**CSRF, "Origin": "https://public.example"}
        result = public.post(API, json={"team_id": data.old}, headers=headers)
        assert result.status_code == 409
        assert len(public.get(API).json()["items"]) == 1
        assert public.get("/dashboard/data").status_code == 200
        assert (
            public.delete(
                API + "/" + str(public.get(API).json()["items"][0]["id"]),
                headers=headers,
            ).status_code
            == 204
        )


def publication(
    data, *, targets, published=NOW, status="MATCHED", version=RULES_VERSION
):
    with data.engine.begin() as db:
        source = add(
            db,
            NewsSource,
            slug=f"fixture-{secrets.token_hex(5)}",
            name="Fictional publisher",
            license_note="fixture-grant",
            approval="APPROVED",
            allow_store=True,
            allow_display=True,
            allow_delivery=True,
        )
        url = f"https://fixture.invalid/{secrets.token_hex(6)}"
        publication_id = add(
            db,
            NewsPublication,
            source_id=source,
            canonical_url=url,
            original_url=url,
            headline="Fictional event",
            published_at=published,
            retrieved_at=NOW,
            timestamp_kind="published",
            permission_ref="fixture-grant",
            origin="https://fixture.invalid/feed",
            is_synthetic=False,
            local_only=False,
        )
        resolution = add(
            db,
            NewsPublicationResolution,
            publication_id=publication_id,
            sport_id=data.sport,
            rules_version=version,
            status=status,
            review_evidence=[],
        )
        for kind, target in targets:
            add(
                db,
                NewsPublicationMatch,
                resolution_id=resolution,
                **{f"{kind}_id": target},
                confidence=100,
                evidence=[],
            )
    return publication_id, source


def matched(data, publication_id, audience=NewsAudience.MEMBER, user=None):
    with data.engine.connect() as db:
        return db.scalars(
            matching_subscription_ids(
                user or data.user, publication_id, audience=audience
            )
        ).all()


def test_transfer_preserves_person_and_uses_event_club(client, data):
    person = subscribe(client, person_id=data.player)
    old = subscribe(client, team_id=data.old)
    new = subscribe(client, team_id=data.new)
    with data.engine.begin() as db:
        db.execute(
            update(TeamMembership)
            .where(TeamMembership.id == data.membership)
            .values(ends_on=date(2026, 11, 1))
        )
        add(
            db,
            TeamMembership,
            person_id=data.player,
            team_id=data.new,
            role="player",
            starts_on=date(2026, 11, 1),
        )
        add(
            db,
            TeamMembership,
            person_id=data.player,
            team_id=data.national,
            role="player",
            starts_on=date(2026, 11, 1),
        )
    assert client.get(API).json()["items"] == [person, old, new]
    individual, _ = publication(data, targets=[("person", data.player)])
    assert matched(data, individual) == [person["id"]]
    current, _ = publication(
        data, targets=[("person", data.player), ("team", data.new)]
    )
    assert matched(data, current) == [person["id"], new["id"]]
    historical, _ = publication(
        data,
        targets=[("person", data.player), ("team", data.old)],
        published=datetime(2026, 10, 1, tzinfo=UTC),
    )
    assert matched(data, historical) == [person["id"], old["id"]]
    assert matched(data, current, user=data.other_user) == []


def test_league_season_foreign_clubs_utc_and_national_independence(client, data):
    league = subscribe(client, league_id=data.league)
    next_league = subscribe(client, league_id=data.next_league)
    national = subscribe(client, team_id=data.national)
    for timestamp, expected in [
        (datetime(2026, 8, 31, 23, 59, tzinfo=UTC), []),
        (datetime(2026, 9, 1, tzinfo=UTC), [league["id"]]),
        (datetime.fromisoformat("2027-07-01T01:00:00+03:00"), [league["id"]]),
        (datetime(2027, 7, 1, tzinfo=UTC), [next_league["id"]]),
        (datetime(2028, 7, 1, tzinfo=UTC), []),
    ]:
        event, _ = publication(data, targets=[("team", data.old)], published=timestamp)
        assert matched(data, event) == expected
    explicit, _ = publication(
        data,
        targets=[("league", data.league)],
        published=datetime(2028, 7, 1, tzinfo=UTC),
    )
    assert matched(data, explicit) == [league["id"]]
    national_event, _ = publication(data, targets=[("team", data.national)])
    assert matched(data, national_event) == [national["id"]]
    uncertain, _ = publication(data, targets=[("team", data.old)])
    with data.engine.begin() as db:
        db.execute(
            update(NewsPublication)
            .where(NewsPublication.id == uncertain)
            .values(timestamp_kind="retrieved")
        )
    assert matched(data, uncertain) == []


def test_relevance_requires_current_final_resolution(client, data):
    subscribe(client, person_id=data.player)
    for status, version in (
        ("REVIEW_REQUIRED", RULES_VERSION),
        ("NO_MATCH", RULES_VERSION),
        ("MATCHED", "obsolete-test-version"),
    ):
        event, _ = publication(
            data, targets=[("person", data.player)], status=status, version=version
        )
        assert matched(data, event) == []
    event, _ = publication(data, targets=[("person", data.player)])
    with data.engine.begin() as db:
        db.execute(update(Sport).where(Sport.id == data.sport).values(is_active=False))
    assert matched(data, event) == []


def test_matching_rechecks_all_source_grants(client, data):
    subscription = subscribe(client, person_id=data.player)
    event, source = publication(data, targets=[("person", data.player)])
    assert matched(data, event, NewsAudience.DELIVERY) == [subscription["id"]]
    for values in (
        {"approval": "LOCAL_ONLY"},
        {"approval": "HOLD"},
        {"approval": "REJECTED"},
        {"allow_store": False},
        {"allow_display": False},
        {"license_note": "revoked-grant"},
    ):
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource).where(NewsSource.id == source).values(**values)
            )
        for audience in (
            NewsAudience.PUBLIC,
            NewsAudience.EXPORT,
            NewsAudience.DELIVERY,
        ):
            assert matched(data, event, audience) == []
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source)
                .values(
                    approval="APPROVED",
                    allow_store=True,
                    allow_display=True,
                    license_note="fixture-grant",
                )
            )
    with data.engine.begin() as db:
        db.execute(
            update(NewsSource)
            .where(NewsSource.id == source)
            .values(allow_delivery=False)
        )
    assert matched(data, event, NewsAudience.PUBLIC) == [subscription["id"]]
    assert matched(data, event, NewsAudience.DELIVERY) == []
    for flag in ("local_only", "is_synthetic"):
        with data.engine.begin() as db:
            db.execute(
                update(NewsPublication)
                .where(NewsPublication.id == event)
                .values(**{flag: True})
            )
        assert matched(data, event, NewsAudience.PUBLIC) == []
        assert matched(data, event, NewsAudience.MEMBER) == [subscription["id"]]
        with data.engine.begin() as db:
            db.execute(
                update(NewsPublication)
                .where(NewsPublication.id == event)
                .values(**{flag: False})
            )
