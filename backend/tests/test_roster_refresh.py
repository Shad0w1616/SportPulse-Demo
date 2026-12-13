import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

import pytest
from alembic import command
from app_factory import create_policy_test_app as create_app
from app_factory import create_test_app
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, inspect, select
from sqlalchemy.orm import Session

from app.models import (
    Base,
    Country,
    Person,
    RosterEntry,
    RosterRefreshState,
    RosterSnapshot,
    Sport,
    Subscription,
    Team,
    User,
)
from app.news.entity_resolution import Entity
from app.news.resolve import load_catalog, resolve_publications
from app.news.source import CollectorError
from app.news.transport import FeedResponse
from app.roster_source import collect_mobile
from app.roster_worker import refresh, refresh_news
from app.rosters import import_rosters

NOW = datetime(2026, 11, 18, 12, tzinfo=UTC)


def payload(day="2026-11-16", *, red=None, blue=None):
    return json.dumps(
        {
            "clubs": [
                {
                    "slug": "test-red",
                    "roster_observation": {
                        "observed_on": day,
                        "source_url": "https://www.khl.ru/clubs/red/team/",
                        "players": red
                        or [{"name": "Антон Вымышленов"}, {"name": "Борис Примеров"}],
                    },
                },
                {
                    "slug": "test-blue",
                    "roster_observation": {
                        "observed_on": day,
                        "source_url": "https://www.khl.ru/clubs/blue/team/",
                        "players": blue or [{"name": "Вера Образцова"}],
                    },
                },
            ]
        },
        ensure_ascii=False,
    ).encode()


def add(db, model, **values):
    return db.scalar(insert(model).values(**values).returning(model.id))


def test_roster_migration_roundtrip(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "0010")
    try:
        with engine.begin() as db:
            person = db.exec_driver_sql(
                "INSERT INTO persons(slug,name) VALUES ('fixture-preserved','Fictional preserved person') RETURNING id"
            ).scalar_one()
        command.upgrade(config, "head")
        command.check(config)
        with engine.connect() as db:
            assert (
                db.scalar(select(Person.local_only).where(Person.id == person)) is False
            )
        command.downgrade(config, "0010")
        assert "roster_snapshots" not in inspect(engine).get_table_names()
        with engine.connect() as db:
            assert (
                db.exec_driver_sql(
                    "SELECT name FROM persons WHERE id=%s", (person,)
                ).scalar_one()
                == "Fictional preserved person"
            )
        command.upgrade(config, "head")
        command.check(config)
    finally:
        command.downgrade(config, "base")


@pytest.fixture(scope="module")
def database(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "head")
    yield engine
    command.downgrade(config, "base")


@pytest.fixture
def data(database):
    with database.begin() as db:
        sport = add(db, Sport, slug="hockey", name="Fixture sport")
        country = add(db, Country, code="ZZ", name="Fixture country")
        teams = [
            add(
                db,
                Team,
                slug=f"test-{key}",
                name=f"Fixture {key}",
                sport_id=sport,
                country_id=country,
                kind="club",
            )
            for key in ("red", "blue")
        ]
    yield database, teams
    with database.begin() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(delete(table))


def test_import_repeat_private_catalog_and_no_fabricated_memberships(data, monkeypatch):
    from app.auth import current_user

    engine, teams = data
    result = import_rosters(engine, payload(), app_env="production")
    assert result == {
        "snapshots": 2,
        "created_people": 3,
        "players": 3,
        "changed": True,
    }
    assert import_rosters(engine, payload(), app_env="production")["changed"] is False
    with engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(Person)) == 3
        assert (
            db.exec_driver_sql("SELECT count(*) FROM team_memberships").scalar_one()
            == 0
        )
        person = db.scalar(select(Person.id).where(Person.name == "Антон Вымышленов"))
    with engine.begin() as db:
        owner = add(db, User, email="fixture-roster-reader@example.com")
        add(db, Subscription, user_id=owner, person_id=person)
    monkeypatch.setenv("AUTH_ORIGIN", "https://public.example")
    monkeypatch.setenv("AUTH_RATE_KEY", "fictional-public-test-key-000000000")
    with (
        TestClient(create_test_app(), base_url="http://localhost") as local,
        TestClient(create_app(), base_url="https://public.example") as public,
    ):
        for client in (local, public):
            client.app.dependency_overrides[current_user] = lambda: User(id=owner)
        assert len(local.get("/api/v1/me/subscriptions").json()["items"]) == 1
        assert public.get("/api/v1/me/subscriptions").json()["items"] == []
        rows = local.get(f"/api/v1/teams/{teams[0]}/persons").json()["items"]
        assert len(rows) == 2
        assert rows[0]["starts_on"] is None
        assert rows[0]["is_observation"] is True
        assert rows[0]["observed_on"] == "2026-11-16"
        assert (
            local.get(f"/api/v1/teams/{teams[0]}/persons?offset=100").json()["items"]
            == []
        )
        assert public.get(f"/api/v1/teams/{teams[0]}/persons").json()["items"] == []
        assert public.get(f"/api/v1/persons/{person}").status_code == 404
        assert local.get(f"/api/v1/persons/{person}").status_code == 200


def test_transfer_preserves_person_subscription_alias_and_observed_history(data):
    engine, teams = data
    import_rosters(engine, payload(), app_env="production")
    with engine.begin() as db:
        person = db.scalar(select(Person.id).where(Person.name == "Антон Вымышленов"))
        user = add(db, User, email="fixture-owner@example.com")
        subscription = add(db, Subscription, user_id=user, person_id=person)
    later = payload(
        "2026-11-17",
        red=[{"name": "Борис Примеров"}],
        blue=[{"name": "Вера Образцова"}, {"name": "Антон Вымышленов"}],
    )
    import_rosters(engine, later, app_env="production")
    with engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(Person)) == 3
        assert (
            db.scalar(
                select(Subscription.person_id).where(Subscription.id == subscription)
            )
            == person
        )
        catalog = load_catalog(db, synthetic=False, include_local=True)
        assert any(
            period.related_id == teams[0] and period.active_on(date(2026, 11, 16))
            for period in catalog.memberships[person]
        )
        assert {
            p.related_id
            for p in catalog.memberships[person]
            if p.active_on(date(2026, 11, 18))
        } == {teams[1]}
        public_catalog = load_catalog(db, synthetic=False)
        assert Entity("person", person) not in public_catalog.sports
        result = catalog.resolve(
            "Антон Вымышленов рассказал о матче", None, "hockey", date(2026, 11, 18)
        )
        assert Entity("person", person) in result.matches
        short = catalog.resolve(
            "Вымышленов рассказал о матче",
            None,
            "hockey",
            NOW.date(),
            trusted_source=True,
            context_teams=frozenset({teams[1]}),
        )
        assert Entity("person", person) in short.matches
        former = catalog.resolve(
            "Вымышленов рассказал о матче",
            None,
            "hockey",
            NOW.date(),
            trusted_source=True,
            context_teams=frozenset({teams[0]}),
        )
        assert Entity("person", person) not in former.matches
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        assert len(client.get(f"/api/v1/teams/{teams[0]}/persons").json()["items"]) == 1
        assert len(client.get(f"/api/v1/teams/{teams[1]}/persons").json()["items"]) == 2


def test_homonyms_do_not_merge_and_provider_id_survives_name_change(data):
    engine, _ = data
    same = [{"name": "Фёдор Примеров"}]
    import_rosters(engine, payload(red=same, blue=same), app_env="production")
    with engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(Person)) == 2
    named = [{"name": "Тимофей Образцов", "external_id": "fixture-17"}]
    import_rosters(
        engine, payload("2026-11-17", red=named, blue=same), app_env="production"
    )
    with engine.connect() as db:
        person = db.scalar(
            select(RosterEntry.person_id).where(RosterEntry.external_id == "fixture-17")
        )
    import_rosters(
        engine,
        payload(
            "2026-11-18",
            red=[{"name": "Тимофей Примеров", "external_id": "fixture-17"}],
            blue=same,
        ),
        app_env="production",
    )
    with engine.connect() as db:
        assert set(
            db.scalars(
                select(RosterEntry.person_id).where(
                    RosterEntry.external_id == "fixture-17"
                )
            )
        ) == {person}
        assert (
            db.scalar(select(Person.name).where(Person.id == person))
            == "Тимофей Примеров"
        )


def test_names_with_initials_match_short_news_form(data):
    engine, _ = data
    import_rosters(
        engine, payload(red=[{"name": "Антон А. Вымышленов"}]), app_env="production"
    )
    with engine.connect() as db:
        person = db.scalar(
            select(Person.id).where(Person.name == "Антон А. Вымышленов")
        )
        catalog = load_catalog(db, synthetic=False, include_local=True)
        result = catalog.resolve(
            "Антон Вымышленов рассказал о хоккее", None, "hockey", NOW.date()
        )
        assert Entity("person", person) in result.matches
    import_rosters(
        engine,
        payload(
            "2026-11-17",
            red=[{"name": "Антон Вымышленов", "external_id": "test-player-id"}],
        ),
        app_env="production",
    )
    with engine.connect() as db:
        assert (
            db.scalar(
                select(RosterEntry.person_id).where(
                    RosterEntry.external_id == "test-player-id"
                )
            )
            == person
        )


@pytest.mark.parametrize("environment", ["invalid", "development"])
def test_import_denied_for_unknown_environment(data, environment):
    with pytest.raises(ValueError):
        import_rosters(data[0], payload(), app_env=environment)


def test_invalid_or_empty_snapshot_rolls_back_without_deleting_people(data):
    engine, _ = data
    import_rosters(engine, payload(), app_env="production")
    invalid = json.loads(payload())
    invalid["clubs"][1]["roster_observation"]["players"] = []
    with pytest.raises(ValueError):
        import_rosters(engine, json.dumps(invalid).encode(), app_env="production")
    with engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(Person)) == 3
        assert db.scalar(select(func.count()).select_from(RosterSnapshot)) == 2


def test_scheduler_survives_restart_and_keeps_data_on_403(data, tmp_path):
    engine, _ = data
    file = tmp_path / "roster.json"
    file.write_bytes(payload())
    import_rosters(engine, payload(), app_env="production")
    calls = []

    def denied(*args, **kwargs):
        calls.append(args[1])
        return FeedResponse(403, {})

    result = refresh(
        engine,
        file,
        app_env="production",
        network=True,
        clock=lambda: NOW,
        request=denied,
        pause=lambda _: None,
    )
    assert result == {"status": "error", "error": "robots_http_403", "changed": False}
    assert len(calls) == 1
    assert (
        refresh(
            engine,
            file,
            app_env="production",
            network=True,
            clock=lambda: NOW + timedelta(minutes=59),
            request=denied,
        )["status"]
        == "deferred"
    )
    assert len(calls) == 1
    with engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(Person)) == 3
        assert db.scalar(select(RosterRefreshState.next_check_at)) == NOW + timedelta(
            hours=1
        )
    assert (
        refresh(
            engine,
            file,
            app_env="production",
            network=True,
            clock=lambda: NOW + timedelta(hours=1),
            request=denied,
        )["status"]
        == "error"
    )
    assert len(calls) == 2


def test_concurrent_roster_workers_do_not_duplicate_import(data, tmp_path):
    engine, _ = data
    file = tmp_path / "rosters.json"
    file.write_bytes(payload())
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: refresh(
                    engine, file, app_env="production", clock=lambda: NOW
                ),
                range(2),
            )
        )
    assert sum(result["status"] == "ok" for result in results) == 1
    assert all(result["status"] in {"ok", "busy", "deferred"} for result in results)
    with engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(Person)) == 3
        assert db.scalar(select(func.count()).select_from(RosterSnapshot)) == 2


def test_daily_network_refresh_does_not_depend_on_retained_file(
    data, monkeypatch, tmp_path
):
    from app import roster_worker

    engine, _ = data
    import_rosters(engine, payload(), app_env="production")
    with engine.begin() as db:
        db.execute(
            insert(RosterRefreshState).values(
                source_key="local-roster-observations",
                status="error",
                last_error="robots_http_403",
                next_check_at=NOW + timedelta(hours=12),
            )
        )
    monkeypatch.setattr(
        roster_worker, "collect_mobile", lambda **kwargs: payload("2026-11-18")
    )
    result = refresh(
        engine,
        tmp_path / "nonexistent.json",
        app_env="production",
        network=True,
        clock=lambda: NOW,
        force=True,
        daily=True,
    )
    assert result["status"] == "ok"
    with engine.connect() as db:
        state = db.execute(select(RosterRefreshState.__table__)).mappings().one()
    assert state["next_check_at"] == datetime(2026, 11, 19, 1, tzinfo=UTC)
    assert state["last_success_at"] == NOW and state["last_error"] is None


def test_dashboard_uses_latest_db_snapshot_instead_of_old_file(data):
    from app.rosters import dashboard_rosters

    engine, _ = data
    import_rosters(engine, payload(), app_env="production")
    import_rosters(
        engine,
        payload("2026-11-18", red=[{"name": "Григорий Вымышленов"}]),
        app_env="production",
    )
    baseline = {
        "observed_on": "2026-11-16",
        "clubs": [
            {"slug": "test-red", "coach_observations": [{"name": "Демо: тренер"}]}
        ],
    }
    result = dashboard_rosters(engine, baseline)
    red = next(row for row in result["clubs"] if row["slug"] == "test-red")
    assert red["roster_observation"]["observed_on"] == "2026-11-18"
    assert [p["name"] for p in red["roster_observation"]["players"]] == [
        "Григорий Вымышленов"
    ]
    assert red["coach_observations"] == baseline["clubs"][0]["coach_observations"]
    assert red["roster_observation"]["players"][0]["person_id"] > 0


def test_forced_job_preserves_provider_retry_after(data, monkeypatch):
    from app import roster_worker

    engine, _ = data
    with engine.begin() as db:
        db.execute(
            insert(RosterRefreshState).values(
                source_key="local-roster-observations",
                status="error",
                last_error="robots_http_429",
                next_check_at=NOW + timedelta(days=1),
            )
        )

    def unexpected(**kwargs):
        raise AssertionError("Provider must not be polled before Retry-After")

    monkeypatch.setattr(roster_worker, "collect_mobile", unexpected)
    result = refresh(
        engine, network=True, app_env="production", clock=lambda: NOW, force=True
    )
    assert result["status"] == "rate_limited"


def test_reconciled_exchange_preserves_subscriptions_and_latest_membership(data):
    from datetime import date

    from test_roster_source import provider_data

    from app.roster_source import parse_mobile
    from app.roster_transfers import VerifiedTransfer, reconcile_transfers
    from app.rosters import current_roster, dashboard_rosters

    engine, team_ids = data
    teams, players = provider_data()
    mapping = {"test-red": 1, "test-blue": 2}
    before = parse_mobile(
        teams, players, mapping=mapping, observed_on=date(2026, 11, 16)
    )
    import_rosters(engine, before, app_env="production")
    with engine.begin() as db:
        person = db.scalar(
            select(RosterEntry.person_id).where(RosterEntry.external_id == "100")
        )
        owner = add(db, User, email="fixture-transfer-owner@example.com")
        add(db, Subscription, user_id=owner, person_id=person)
    moves = [
        VerifiedTransfer(
            kind="player_transfer",
            player_id=p,
            from_team_id=old,
            to_team_id=new,
            effective_on="2026-11-18",
            source_url="https://www.khl.ru/news/2026/11/18/fixture.html",
        )
        for p, old, new in [(100, 1, 2), (200, 2, 1)]
    ]
    corrected, _ = reconcile_transfers(
        teams, players, observed_on=date(2026, 11, 19), transfers=moves
    )
    after = parse_mobile(
        teams, corrected, mapping=mapping, observed_on=date(2026, 11, 19)
    )
    result = import_rosters(engine, after, app_env="production")
    assert result["created_people"] == 0
    assert import_rosters(engine, after, app_env="production")["changed"] is False
    with Session(engine) as db:
        red = current_roster(db, team_ids[0], date(2026, 11, 19), 100, 0)
        blue = current_roster(db, team_ids[1], date(2026, 11, 19), 100, 0)
        assert person not in {p["id"] for p in red}
        assert person in {p["id"] for p in blue}
        assert (
            db.scalar(
                select(Subscription.person_id).where(Subscription.user_id == owner)
            )
            == person
        )
        assert db.scalar(select(func.count()).select_from(Person)) == 20
    view = dashboard_rosters(engine)
    blue_view = next(c for c in view["clubs"] if c["slug"] == "test-blue")
    assert "100" in {
        p["external_id"] for p in blue_view["roster_observation"]["players"]
    }


def test_downgrade_refuses_to_publish_local_identities(data, disposable_database):
    engine, _ = data
    _, config = disposable_database
    import_rosters(engine, payload(), app_env="production")
    with pytest.raises(RuntimeError, match="local people"):
        command.downgrade(config, "0010")
    assert "roster_entries" in inspect(engine).get_table_names()
    with engine.connect() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(Person)
                .where(Person.local_only.is_(True))
            )
            == 3
        )


def test_retry_after_and_robots_are_honored(data, tmp_path):
    engine, _ = data
    file = tmp_path / "roster.json"
    file.write_bytes(payload())

    def limited(*_args, **_kwargs):
        return FeedResponse(429, {"retry-after": "86400"})

    assert (
        refresh(
            engine,
            file,
            app_env="production",
            network=True,
            clock=lambda: NOW,
            request=limited,
        )["status"]
        == "error"
    )
    with engine.connect() as db:
        assert db.scalar(select(RosterRefreshState.next_check_at)) == NOW + timedelta(
            days=1
        )
    calls = []

    def robots(*args, **kwargs):
        calls.append(args[1])
        return FeedResponse(200, {}, b"User-agent: *\nDisallow: /api/\n")

    with pytest.raises(CollectorError, match="robots_disallowed"):
        collect_mobile(request=robots, pause=lambda _: None)
    assert len(calls) == 1


def test_existing_local_news_get_person_links_without_replacing_story(data, tmp_path):
    from app.models import (
        NewsPublication,
        NewsPublicationMatch,
        NewsPublicationResolution,
        NewsSource,
        NewsStory,
        NewsStoryPublication,
    )
    from app.news.access import NewsAudience
    from app.subscription_matching import matching_subscription_ids

    engine, _ = data
    with engine.begin() as db:
        source = add(
            db,
            NewsSource,
            slug="test-roster-source",
            name="Fictional publisher",
            license_note="fixture-permission",
            approval="LOCAL_ONLY",
            allow_store=True,
        )
        post = add(
            db,
            NewsPublication,
            source_id=source,
            headline="Антон Вымышленов рассказал о хоккее",
            canonical_url="https://fixture.invalid/local-roster",
            original_url="https://fixture.invalid/local-roster",
            published_at=NOW,
            retrieved_at=NOW,
            timestamp_kind="published",
            permission_ref="fixture-permission",
            origin="fixture",
            is_synthetic=False,
            local_only=True,
        )
        story = add(
            db, NewsStory, sport_id=db.scalar(select(Sport.id)), is_synthetic=False
        )
        db.execute(
            insert(NewsStoryPublication).values(
                publication_id=post,
                story_id=story,
                sport_id=db.scalar(select(Sport.id)),
            )
        )
    resolve_publications(engine, "hockey", app_env="production")
    with engine.connect() as db:
        resolution_id = db.scalar(select(NewsPublicationResolution.id))
    file = tmp_path / "rosters.json"
    file.write_bytes(payload())
    assert refresh(engine, file, app_env="production", clock=lambda: NOW)["changed"]
    assert refresh_news(engine, "hockey", "production") == 1
    with engine.begin() as db:
        person = db.scalar(select(Person.id).where(Person.name == "Антон Вымышленов"))
        assert (
            db.scalar(
                select(NewsPublicationMatch.person_id).where(
                    NewsPublicationMatch.person_id.is_not(None)
                )
            )
            == person
        )
        assert db.scalar(select(NewsPublicationResolution.id)) == resolution_id
        assert db.scalar(select(NewsStoryPublication.story_id)) == story
        user = add(db, User, email="fixture-subscriber@example.com")
        subscription = add(db, Subscription, user_id=user, person_id=person)
    with engine.connect() as db:
        assert db.scalars(
            matching_subscription_ids(user, post, audience=NewsAudience.MEMBER)
        ).all() == [subscription]
        assert (
            db.scalars(
                matching_subscription_ids(user, post, audience=NewsAudience.PUBLIC)
            ).all()
            == []
        )
    assert refresh_news(engine, "hockey", "production") == 0
