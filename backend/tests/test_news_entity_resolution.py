import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

from alembic import command
from sqlalchemy import insert, select

from app.catalog_import.schema import ReviewInput
from app.catalog_import.service import CatalogImporter
from app.core.config import Settings
from app.models import (
    Country,
    ExternalIdentity,
    ImportSnapshot,
    League,
    LeagueAlias,
    NewsPublication,
    NewsPublicationMatch,
    NewsPublicationResolution,
    Person,
    PersonAlias,
    Sport,
    Team,
    TeamAlias,
    TeamMembership,
)
from app.news.collector import collect_fixture
from app.news.entity_resolution import RULES_VERSION, Catalog, Entity, Period
from app.news.resolve import load_catalog, resolve_publications
from app.seed_reference import seed_reference

FIXTURES = Path(__file__).with_name("fixtures")


def test_sport_context_and_token_boundaries():
    player = Entity("person", 10)
    hockey_team = Entity("team", 20)
    football_team = Entity("team", 30)
    catalog = Catalog(
        aliases={
            ("арина", "примерова"): frozenset({player}),
            ("орбита",): frozenset({hockey_team, football_team}),
            ("полярная", "орбита"): frozenset({hockey_team}),
        },
        sport_labels={
            ("хоккей",): frozenset({"hockey"}),
            ("футбол",): frozenset({"football"}),
        },
        sports={
            player: frozenset({"hockey"}),
            hockey_team: frozenset({"hockey"}),
            football_team: frozenset({"football"}),
        },
        memberships={player.id: [Period(hockey_team.id, date(2026, 9, 1), None)]},
        participations={},
    )
    day = date(2026, 11, 17)
    assert catalog.resolve("Орбита", None, "hockey", day).status == "REVIEW_REQUIRED"
    assert (
        catalog.resolve("Футбол. Орбита", None, "hockey", day).status == "OUT_OF_SCOPE"
    )
    mixed = catalog.resolve("Футбол. Полярная орбита", None, "hockey", day)
    assert mixed.status == "REVIEW_REQUIRED"
    assert mixed.matches == {}
    assert catalog.resolve("Арина", "Примерова", "hockey", day).status == "NO_MATCH"
    result = catalog.resolve("Архивы спорта", "Хоккей. Орбита сегодня", "hockey", day)
    assert set(result.matches) == {hockey_team}
    assert result.matches[hockey_team].evidence[0]["field"] == "summary"


def _apply_roster(importer, name, action):
    snapshot = importer.stage((FIXTURES / f"roster_{name}.json").read_bytes())[
        "snapshot_id"
    ]
    preview = importer.preview(snapshot)
    importer.review(
        snapshot,
        ReviewInput.model_validate(
            {
                "preview_id": preview["preview_id"],
                "actor": "offline-reviewer",
                "decisions": [
                    {
                        "conflict_id": conflict["conflict_id"],
                        "action": action,
                        "reason": "Reviewed against the synthetic fixture",
                        "evidence_refs": conflict["evidence_refs"],
                    }
                    for conflict in preview["conflicts"]
                ],
            }
        ),
    )
    ready = importer.preview(snapshot)
    return importer.apply(snapshot, ready["preview_id"])


def _extra_catalog(db, player, club_a):
    country_id = db.scalar(select(Country.id).where(Country.code == "RU"))
    hockey = db.scalar(select(Sport.id).where(Sport.slug == "hockey"))
    league = db.scalar(select(League.id).where(League.sport_id == hockey))
    db.execute(insert(LeagueAlias).values(league_id=league, alias="Ligue de Glace"))
    db.execute(insert(TeamAlias).values(team_id=club_a, alias="Полярных Комет"))
    football = db.scalar(
        insert(Sport).values(slug="football", name="Футбол").returning(Sport.id)
    )
    db.execute(
        insert(Team).values(
            sport_id=football,
            country_id=country_id,
            slug="demo-football",
            name="Демо: Футбольные Маяки",
            kind="club",
        )
    )
    another_club = db.scalar(
        insert(Team)
        .values(
            sport_id=hockey,
            country_id=country_id,
            slug="demo-third",
            name="Демо: Третья Орбита",
            kind="club",
        )
        .returning(Team.id)
    )
    homonym = db.scalar(
        insert(Person)
        .values(
            slug="demo-other-example",
            name="Демо: Арина Примерова",
        )
        .returning(Person.id)
    )
    db.execute(
        insert(TeamMembership).values(
            person_id=homonym,
            team_id=another_club,
            role="player",
            starts_on=date(2026, 9, 5),
        )
    )
    db.execute(
        insert(PersonAlias),
        [
            {"person_id": person_id, "alias": "Примерова"}
            for person_id in (player, homonym)
        ],
    )
    return homonym, league


def test_sp12_offline_pipeline_with_dated_catalog(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        seed_reference(Settings(app_env="test"))
        importer = CatalogImporter(engine, "test")
        _apply_roster(importer, "baseline", "create_new")
        with engine.begin() as db:
            ids = {
                external_id: person_id or team_id
                for external_id, person_id, team_id in db.execute(
                    select(
                        ExternalIdentity.external_id,
                        ExternalIdentity.person_id,
                        ExternalIdentity.team_id,
                    ).where(ExternalIdentity.source_id == "sportspulse-synthetic")
                )
            }
            single_sport_catalog = load_catalog(db, synthetic=True)
            assert (
                single_sport_catalog.resolve(
                    "Футбольная встреча", None, "hockey", None
                ).status
                == "OUT_OF_SCOPE"
            )
            mixed = single_sport_catalog.resolve(
                "Футбол. Arina Primerova", None, "hockey", None
            )
            assert mixed.status == "REVIEW_REQUIRED" and not mixed.matches
            homonym, league = _extra_catalog(db, ids["player"], ids["club-a"])
            dragons = db.scalar(select(Team.id).where(Team.slug == "shanghai-dragons"))
        assert (
            collect_fixture(
                engine, FIXTURES / "news_entity_examples.xml", app_env="test"
            ).stored
            == 12
        )
        [before] = resolve_publications(engine, "hockey", app_env="test", limit=1)
        assert before["status"] == "MATCHED"
        assert resolve_publications(engine, "hockey", app_env="production") == []

        _apply_roster(importer, "changes", "accept_incoming")
        process = subprocess.run(
            [sys.executable, "-m", "app.news.resolve", "--sport", "hockey"],
            env={**os.environ, "APP_ENV": "test"},
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        report = json.loads(process.stdout)
        assert report["rules_version"] == RULES_VERSION
        assert len(report["publications"]) == 11
        assert resolve_publications(engine, "hockey", app_env="test") == []
        with engine.connect() as db:
            decisions = {
                provider_id.removeprefix("sp12-"): row
                for provider_id, *row in db.execute(
                    select(
                        NewsPublication.provider_id,
                        NewsPublicationResolution.id,
                        NewsPublicationResolution.status,
                        NewsPublicationResolution.review_evidence,
                        NewsPublicationResolution.rules_version,
                    ).join(NewsPublicationResolution)
                )
            }
            matches = {}
            for key, (resolution_id, _, _, version) in decisions.items():
                assert version == RULES_VERSION
                matches[key] = {
                    Entity(kind, row[f"{kind}_id"]): row
                    for row in db.execute(
                        select(NewsPublicationMatch.__table__).where(
                            NewsPublicationMatch.resolution_id == resolution_id
                        )
                    ).mappings()
                    for kind in ("league", "team", "person")
                    if row[f"{kind}_id"] is not None
                }
            assert set(matches["before-transfer"]) == {
                Entity("team", ids["club-a"]),
                Entity("person", ids["player"]),
            }
            assert set(matches["person-only"]) == {Entity("person", ids["coach"])}
            player = Entity("person", ids["player"])
            assert (
                matches["transliteration"][player]["evidence"][0]["alias"]
                == "arina primerova"
            )
            assert (
                matches["former-team"][player]["evidence"][0]["reason"] == "former_team"
            )
            assert matches["former-team"][player]["confidence"] == 82
            assert set(matches["callup"][player]["evidence"][0]["related_ids"]) == {
                ids["national"],
                ids["club-b"],
            }
            assert matches["after-callup"].keys() == {Entity("team", ids["national"])}
            assert decisions["after-callup"][1] == "REVIEW_REQUIRED"
            assert decisions["homonym"][1] == "REVIEW_REQUIRED"
            assert {
                candidate["id"]
                for candidate in decisions["homonym"][2][0]["candidates"]
            } == {ids["player"], homonym}
            assert decisions["foreign"][1] == "OUT_OF_SCOPE"
            assert decisions["weak"][1] == "REVIEW_REQUIRED"
            assert decisions["no-mention"][1] == "NO_MATCH"
            assert set(matches["team-alias"]) == {
                Entity("team", ids["club-a"]),
                Entity("league", league),
            }
            assert set(matches["reference-alias"]) == {Entity("team", dragons)}
            assert all(
                not matches[key] for key in ("homonym", "foreign", "weak", "no-mention")
            )
            clean_catalog = load_catalog(db, synthetic=False)
            assert (
                clean_catalog.resolve("Arina Primerova", None, "hockey", None).status
                == "NO_MATCH"
            )
        command.check(config)
        command.downgrade(config, "0004")
        with engine.connect() as db:
            assert len(db.scalars(select(NewsPublication.id)).all()) == 12
        command.upgrade(config, "head")
        with engine.connect() as db:
            alias = db.scalar(
                select(TeamAlias.alias).where(
                    TeamAlias.team_id == dragons, TeamAlias.alias == "Куньлунь Ред Стар"
                )
            )
            assert alias == "Куньлунь Ред Стар"
            assert db.scalar(select(ImportSnapshot.id).limit(1)) is not None
    finally:
        command.downgrade(config, "base")
