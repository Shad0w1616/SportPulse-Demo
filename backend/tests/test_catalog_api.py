from datetime import date

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select

from app.core.config import Settings
from app.main import create_app
from app.models import Base, Country, League, LeagueParticipation, Season, Sport, Team
from app.seed_demo import seed_demo


@pytest.fixture(scope="module")
def demo_catalog(disposable_database):
    engine, config = disposable_database
    with TestClient(create_app()) as client:
        assert client.get("/health/ready").status_code == 503
        command.upgrade(config, "head")
        try:
            yield client, engine
        finally:
            command.downgrade(config, "base")


def get_json(client, path, **params):
    response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_seed_rejects_production():
    with pytest.raises(ValueError, match="APP_ENV"):
        seed_demo(Settings(app_env="production"))


@pytest.fixture(scope="module")
def seeded_catalog(demo_catalog):
    client, engine = demo_catalog
    settings = Settings(app_env="test")

    def counts():
        with engine.connect() as connection:
            return {
                table.name: connection.scalar(select(func.count()).select_from(table))
                for table in Base.metadata.sorted_tables
            }

    seed_demo(settings)
    original = counts()
    seed_demo(settings)
    assert (
        counts()
        == original
        == {
            "auth_email_tokens": 0,
            "auth_rate_limits": 0,
            "catalog_external_identities": 0,
            "catalog_import_applications": 0,
            "catalog_import_permissions": 1,
            "catalog_import_previews": 0,
            "catalog_import_reviews": 0,
            "catalog_import_snapshots": 0,
            "countries": 1,
            "league_participations": 1,
            "league_aliases": 0,
            "leagues": 1,
            "news_articles": 0,
            "news_collector_states": 0,
            "news_entities": 0,
            "news_items": 0,
            "news_pipeline_tasks": 0,
            "news_publications": 0,
            "news_publication_matches": 0,
            "news_publication_contents": 0,
            "news_publication_resolutions": 0,
            "news_sources": 0,
            "news_stories": 0,
            "news_story_decisions": 0,
            "news_story_publications": 0,
            "person_aliases": 0,
            "persons": 2,
            "roster_entries": 0,
            "publication_reads": 0,
            "favorite_publications": 0,
            "notification_preferences": 0,
            "digest_runs": 0,
            "delivery_attempts": 0,
            "digest_entries": 0,
            "telegram_bindings": 0,
            "telegram_link_challenges": 0,
            "telegram_updates": 0,
            "roster_snapshots": 0,
            "roster_refresh_states": 0,
            "seasons": 1,
            "sports": 1,
            "subscriptions": 0,
            "team_memberships": 4,
            "team_aliases": 0,
            "teams": 2,
            "user_sessions": 0,
            "users": 0,
        }
    )
    assert client.get("/health/ready").status_code == 200
    return client, engine


def test_demo_navigation_and_career(seeded_catalog):
    client, _ = seeded_catalog
    [sport] = get_json(client, "/api/v1/sports")["items"]
    assert sport["slug"] == "hockey"
    country = next(
        row
        for row in get_json(client, f"/api/v1/sports/{sport['id']}/countries")["items"]
        if row["code"] == "RU"
    )
    assert (country["slug"], country["code"]) == ("ru", "RU")
    country_path = f"/api/v1/countries/{country['id']}"
    [league] = get_json(client, f"{country_path}/leagues", sport_id=sport["id"])[
        "items"
    ]
    assert league["slug"] == "khl"
    league_path = f"/api/v1/leagues/{league['id']}"
    [season] = get_json(client, f"{league_path}/seasons")["items"]
    club = next(
        row
        for row in get_json(client, f"{league_path}/teams", season_id=season["id"])[
            "items"
        ]
        if row["slug"] == "spartak-moscow"
    )
    assert (club["name"], club["kind"]) == ("ХК «Спартак»", "club")
    [national] = get_json(
        client, f"{country_path}/national-teams", sport_id=sport["id"]
    )["items"]
    assert (national["slug"], national["kind"]) == ("russia-men-demo", "national")

    club_path = f"/api/v1/teams/{club['id']}/persons"
    members = get_json(client, club_path, as_of="2026-09-01")["items"]
    assert {member["role"] for member in members} == {"player", "coach"}
    assert all(member["person"]["name"].startswith("Демо: ") for member in members)
    [past] = get_json(client, club_path, as_of="2026-08-31")["items"]
    assert past["role"] == "assistant_coach"
    assert past["ends_on"] == "2026-09-01"
    assert get_json(client, club_path, as_of="2025-12-31")["items"] == []

    [national_player] = get_json(
        client,
        f"/api/v1/teams/{national['id']}/persons",
        as_of="2026-09-01",
    )["items"]
    player_id = national_player["person"]["id"]
    assert any(member["person"]["id"] == player_id for member in members)
    career_path = f"/api/v1/persons/{player_id}"
    career = get_json(client, career_path)["memberships"]["items"]
    assert {record["team"]["id"] for record in career} == {club["id"], national["id"]}
    for offset in range(2):
        assert get_json(client, career_path, limit=1, offset=offset)["memberships"][
            "items"
        ] == [career[offset]]


def test_foreign_participants_and_pagination(seeded_catalog):
    client, engine = seeded_catalog
    with engine.begin() as db:
        hockey = db.scalar(select(Sport.id).where(Sport.slug == "hockey"))
        league = db.scalar(select(League.id).where(League.slug == "khl"))
        season = db.scalar(select(Season.id).where(Season.league_id == league))
        foreign = db.scalar(
            insert(Country).values(code="BY", name="Belarus").returning(Country.id)
        )
        club = db.scalar(
            insert(Team)
            .values(
                sport_id=hockey,
                country_id=foreign,
                kind="club",
                slug="test-comets",
                name="Test Comets",
            )
            .returning(Team.id)
        )
        db.execute(
            insert(LeagueParticipation).values(
                season_id=season, team_id=club, sport_id=hockey
            )
        )
        other_league = db.scalar(
            insert(League)
            .values(
                sport_id=hockey,
                country_id=foreign,
                name="Test league",
                slug="test-league",
            )
            .returning(League.id)
        )
        db.execute(
            insert(Sport).values(slug="inactive", name="Inactive", is_active=False)
        )
        db.execute(
            insert(Season).values(
                sport_id=hockey,
                league_id=other_league,
                slug="test-season",
                starts_on=date(2026, 9, 1),
                ends_on=date(2027, 6, 1),
            )
        )

    assert [item["slug"] for item in get_json(client, "/api/v1/sports")["items"]] == [
        "hockey"
    ]
    path = f"/api/v1/leagues/{league}/teams"
    first = get_json(client, path, limit=1, season_id=season)
    second = get_json(client, path, limit=1, offset=1, season_id=season)
    assert first["items"][0]["slug"] == "spartak-moscow"
    assert second["items"][0]["country_id"] == foreign
    assert second["items"][0]["id"] == club
    assert get_json(client, path, limit=1, offset=1, season_id=season) == second
    assert get_json(client, path, offset=2, season_id=season)["items"] == []
    assert (
        client.get(
            f"/api/v1/leagues/{other_league}/teams", params={"season_id": season}
        ).status_code
        == 404
    )
    assert (
        get_json(
            client, f"/api/v1/countries/{foreign}/national-teams", sport_id=hockey
        )["items"]
        == []
    )


@pytest.mark.parametrize(
    "path",
    [
        "/sports/99999/countries",
        "/countries/99999/leagues?sport_id=1",
        "/countries/99999/national-teams?sport_id=1",
        "/leagues/99999/seasons",
        "/leagues/99999/teams?season_id=1",
        "/teams/99999/persons",
        "/persons/99999",
    ],
)
def test_missing_ids_return_404(seeded_catalog, path):
    client, _ = seeded_catalog
    assert client.get(f"/api/v1{path}").status_code == 404


def test_request_validation_and_openapi():
    with TestClient(create_app()) as client:
        assert client.get("/api/v1/sports?limit=101").status_code == 422
        assert client.get("/api/v1/sports?offset=-1").status_code == 422
        assert client.get("/api/v1/teams/1/persons?as_of=broken").status_code == 422
        paths = client.get("/openapi.json").json()["paths"]
        catalog_paths = [
            path
            for path in paths
            if "catalog" in paths[path].get("get", {}).get("tags", [])
        ]
        assert len(catalog_paths) == 8
        assert all(set(paths[path]) == {"get"} for path in catalog_paths)
        assert set(paths["/api/v1/telegram/webhook"]) == {"post"}
        assert client.post("/api/v1/telegram/webhook", json={}).status_code == 403
