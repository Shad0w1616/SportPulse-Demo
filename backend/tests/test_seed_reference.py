import json
import os
import subprocess
import sys
from collections import Counter
from datetime import date

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError

from app.catalog_import.service import CatalogImporter, ImportError
from app.core.config import Settings
from app.main import create_app
from app.models import (
    CatalogImportPermission,
    Country,
    ExternalIdentity,
    ImportSnapshot,
    League,
    LeagueParticipation,
    Person,
    Season,
    Sport,
    Team,
    TeamMembership,
)
from app.seed_demo import seed_demo
from app.seed_reference import load_reference, seed_reference


def test_reference_manifest():
    manifest = load_reference()
    assert (manifest.sport.slug, manifest.league.slug, manifest.season.slug) == (
        "hockey",
        "khl",
        "2026-27",
    )
    assert (manifest.season.starts_on, manifest.season.ends_on) == (
        date(2026, 9, 5),
        date(2027, 5, 23),
    )
    assert len(manifest.clubs) == 22
    assert Counter(team.country for team in manifest.clubs) == {
        "RU": 19,
        "BY": 1,
        "KZ": 1,
        "CN": 1,
    }
    foreign = {
        team.slug: team.country for team in manifest.clubs if team.country != "RU"
    }
    assert foreign == {
        "dinamo-minsk": "BY",
        "barys-astana": "KZ",
        "shanghai-dragons": "CN",
    }
    dragons = next(team for team in manifest.clubs if team.slug == "shanghai-dragons")
    assert "Куньлунь Ред Стар" in dragons.aliases
    assert manifest.national_team.country == "RU"
    assert manifest.observed_at.date() == date(2026, 11, 16)


def test_reference_seed_refuses_unknown_environment():
    with pytest.raises(ValueError, match="local demo or test"):
        seed_reference(Settings.model_construct(app_env="invalid"))


@pytest.fixture
def migrated(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        yield engine
    finally:
        command.downgrade(config, "base")


def test_cli_seed_and_catalog_navigation(migrated):
    process = subprocess.run(
        [sys.executable, "-m", "app.seed_reference"],
        env={**os.environ, "APP_ENV": "test"},
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    report = json.loads(process.stdout)
    team_query = (
        select(Team.id, Team.slug, Country.code).join(Country).order_by(Team.id)
    )
    with migrated.connect() as db:
        first_teams = db.execute(team_query).all()
    assert seed_reference(Settings(app_env="test")) == report
    assert report["club_count"] == 22

    with migrated.connect() as db:
        teams = db.execute(team_query).all()
        assert teams == first_teams
        assert Counter(code for _, _, code in teams) == {
            "RU": 20,
            "BY": 1,
            "KZ": 1,
            "CN": 1,
        }
        assert db.scalar(select(func.count()).select_from(ImportSnapshot)) == 1
        assert db.scalar(select(func.count()).select_from(ExternalIdentity)) == 23
        assert db.scalar(select(func.count()).select_from(Person)) == 0
        assert db.scalar(select(func.count()).select_from(TeamMembership)) == 0
        stored = db.execute(
            select(ImportSnapshot.manifest, ImportSnapshot.observed_at)
        ).one()
        manifest = load_reference()
        assert stored.manifest == manifest.model_dump(mode="json")
        assert stored.observed_at == manifest.observed_at
        sport_id = db.scalar(select(Sport.id))
        country_id = db.scalar(select(Country.id).where(Country.code == "RU"))
        league_id = db.scalar(select(League.id))

    with TestClient(create_app()) as client:
        urls = [
            f"/api/v1/sports/{sport_id}/countries",
            f"/api/v1/countries/{country_id}/leagues?sport_id={sport_id}",
            f"/api/v1/leagues/{league_id}/seasons",
            f"/api/v1/leagues/{league_id}/teams?season_id={report['season_id']}&limit=100",
            f"/api/v1/countries/{country_id}/national-teams?sport_id={sport_id}",
        ]
        replies = [client.get(url) for url in urls]
        assert all(reply.status_code == 200 for reply in replies)
        countries, leagues, seasons, clubs, national = [
            reply.json()["items"] for reply in replies
        ]
        assert [item["id"] for item in countries] == [country_id]
        assert [item["id"] for item in leagues] == [league_id]
        assert [item["id"] for item in seasons] == [report["season_id"]]
        expected = {slug: row_id for row_id, slug, _ in teams if slug != "russia-men"}
        assert {row["slug"]: row["id"] for row in clubs} == expected
        assert {row["id"] for row in national} == {report["national_team_id"]}
    with pytest.raises(ImportError) as error:
        CatalogImporter(migrated, "test").preview(report["snapshot_id"])
    assert error.value.code == "REFERENCE_SEED"


def test_seed_reuses_spartak_and_isolates_season_foreign_keys(migrated):
    settings = Settings(app_env="test")
    seed_demo(settings)
    with migrated.connect() as db:
        spartak = db.scalar(select(Team.id).where(Team.slug == "spartak-moscow"))
    report = seed_reference(settings)
    with migrated.begin() as db:
        assert (
            db.scalar(select(Team.id).where(Team.slug == "spartak-moscow")) == spartak
        )
        assert set(db.scalars(select(Season.slug))) == {"2026-27", "2026-27-demo"}
        other_sport = db.scalar(
            insert(Sport)
            .values(slug="fixture-other-sport", name="Fixture sport")
            .returning(Sport.id)
        )
        country = db.scalar(select(Country.id).where(Country.code == "RU"))
        other_team = db.scalar(
            insert(Team)
            .values(
                slug="fixture-other-club",
                name="Fixture Club",
                kind="club",
                sport_id=other_sport,
                country_id=country,
            )
            .returning(Team.id)
        )
    with pytest.raises(IntegrityError), migrated.begin() as db:
        db.execute(
            insert(LeagueParticipation).values(
                team_id=other_team,
                season_id=report["season_id"],
                sport_id=other_sport,
            )
        )


def test_existing_duplicate_rolls_back_reference(migrated):
    settings = Settings(app_env="test")
    seed_demo(settings)
    with migrated.begin() as db:
        country = db.scalar(
            insert(Country).values(code="CN", name="Китай").returning(Country.id)
        )
        sport = db.scalar(select(Sport.id))
        db.execute(
            insert(Team).values(
                slug="kunlun-red-star",
                name="Куньлунь Ред Стар",
                country_id=country,
                sport_id=sport,
                kind="club",
            )
        )
    with pytest.raises(ValueError, match="Review potential duplicate shanghai-dragons"):
        seed_reference(settings)
    with migrated.connect() as db:
        assert db.scalar(select(func.count()).select_from(ImportSnapshot)) == 0
        assert db.scalar(select(func.count()).select_from(ExternalIdentity)) == 0
        assert db.scalar(select(func.count()).select_from(Team)) == 3
        assert list(db.scalars(select(Season.slug))) == ["2026-27-demo"]


def test_revoked_reference_permission_stays_revoked(migrated):
    settings = Settings(app_env="test")
    seed_reference(settings)
    with migrated.begin() as db:
        db.execute(
            update(CatalogImportPermission)
            .where(CatalogImportPermission.source_id == "sportspulse-curated")
            .values(is_active=False)
        )
    with pytest.raises(
        ValueError, match="Conflicting record in catalog_import_permissions"
    ):
        seed_reference(settings)
    with migrated.connect() as db:
        assert (
            db.scalar(
                select(CatalogImportPermission.is_active).where(
                    CatalogImportPermission.source_id == "sportspulse-curated"
                )
            )
            is False
        )
