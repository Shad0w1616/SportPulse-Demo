import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from app_factory import create_policy_test_app as create_app
from app_factory import create_test_app
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from app.models import (
    Country,
    NewsPublication,
    NewsSource,
    NewsStoryDecision,
    NewsStoryPublication,
    Person,
    PersonAlias,
    Sport,
    Team,
    TeamMembership,
)
from app.news.evaluate_stories import Corpus, evaluate
from app.news.resolve import resolve_publications
from app.news.stories import group_publications, review_stories
from app.news.story_rules import RULES_VERSION, ArticleEvidence, StoryIndex, same_event

FIXTURE = Path(__file__).with_name("fixtures") / "news_story_heldout.json"
MOMENT = datetime(2026, 11, 15, 12, tzinfo=UTC)


def _article(article_id, details):
    return ArticleEvidence(
        article_id,
        article_id,
        None,
        f"https://example.invalid/{article_id}",
        f"Никита Образцов подписал контракт. {details}",
        None,
        MOMENT,
        True,
        frozenset({("person", 1)}),
        frozenset({"Никита Образцов"}),
    )


def test_pair_similarity_does_not_bridge_distinct_events():
    first = _article(1, "alpha beta gamma")
    bridge = _article(2, "alpha beta gamma delta epsilon")
    third = _article(3, "gamma delta epsilon")
    assert same_event(bridge, third)
    index = StoryIndex()
    index.add(1, first)
    assert index.suggest(bridge).story_id == 1
    index.add(1, bridge)
    assert index.suggest(third).story_id is None


def test_khl_weekly_awards_group_without_shared_player_or_team():
    official = replace(
        _article(1, ""),
        headline="КХЛ определила лучших игроков 12-й недели сезона 2026/2027.",
        entities=frozenset({("league", 1)}),
        aliases=frozenset(),
    )
    repost = replace(
        official,
        id=2,
        source_id=2,
        url="https://example.invalid/repost",
        headline="🏒 Лучшие игроки прошедшей игровой недели в КХЛ.",
        published_at=MOMENT + timedelta(minutes=3),
    )
    index = StoryIndex()
    index.add(1, official)
    assert index.suggest(repost).story_id == 1
    assert (
        index.suggest(replace(repost, published_at=MOMENT + timedelta(days=1))).story_id
        is None
    )
    for headline in (
        "КХЛ определила лучших игроков 13-й недели сезона 2026/2027.",
        "КХЛ определила лучших игроков 12-й недели сезона 2025/2026.",
        "МХЛ определила лучших игроков 12-й недели сезона 2026/2027.",
        "КХЛ определила лучших игроков ноября.",
        "Кто лучшие игроки прошедшей недели в КХЛ?",
    ):
        assert index.suggest(replace(repost, headline=headline)).story_id is None


def test_held_out_evaluation_reports_pair_counts():
    report = evaluate(Corpus.model_validate_json(FIXTURE.read_bytes()))
    assert report["rules_version"] == RULES_VERSION
    assert report["split"] == "held-out"
    assert report["exact_pairs"]["tp"] == 3
    assert report["exact_pairs"]["fp"] == 0
    assert report["exact_pairs"]["fn"] == 0
    story = report["story_pairs"]
    assert story["tp"] > report["exact_pairs"]["tp"]
    assert story["precision"] == story["tp"] / (story["tp"] + story["fp"])
    assert story["recall"] == story["tp"] / (story["tp"] + story["fn"])


def _seed(db):
    hockey = db.scalar(
        insert(Sport).values(slug="hockey", name="Хоккей").returning(Sport.id)
    )
    football = db.scalar(
        insert(Sport).values(slug="football", name="Футбол").returning(Sport.id)
    )
    country = db.scalar(
        insert(Country).values(code="RU", name="Россия").returning(Country.id)
    )
    player = db.scalar(
        insert(Person)
        .values(slug="demo-obraztsov", name="Демо: Никита Образцов")
        .returning(Person.id)
    )
    db.execute(insert(PersonAlias).values(person_id=player, alias="Образцов"))
    for sport_id, slug, name in (
        (hockey, "demo-caps", "Демо: Ледяные Колпаки"),
        (football, "demo-football", "Демо: Футбольные Маяки"),
    ):
        team = db.scalar(
            insert(Team)
            .values(
                slug=slug, name=name, sport_id=sport_id, country_id=country, kind="club"
            )
            .returning(Team.id)
        )
        if sport_id == hockey:
            db.execute(
                insert(TeamMembership).values(
                    team_id=team,
                    person_id=player,
                    role="player",
                    starts_on=date(2026, 1, 1),
                )
            )
    sources = [
        db.scalar(
            insert(NewsSource)
            .values(slug=slug, name=name, license_note="Synthetic fixture")
            .returning(NewsSource.id)
        )
        for slug, name in [("demo-first", "First demo"), ("demo-second", "Second demo")]
    ]
    reports = [
        (0, "a", "Никита Образцов подписал контракт. Декабрьский сбор, годовой срок"),
        (1, "b", "Годовой срок, декабрьский сбор. Никита Образцов подписал договор"),
        (0, "b", "Годовой срок, декабрьский сбор. Никита Образцов подписал договор"),
        (1, "c", "Никита Образцов получил травму. Декабрьский сбор, годовой срок"),
        (1, "d", "Образцов выступил с обращением"),
        (1, "e", "Футбольные Маяки обыграли соперника 2:0"),
    ]
    return [
        db.scalar(
            insert(NewsPublication)
            .values(
                source_id=sources[source],
                provider_id=f"fixture-{index}",
                canonical_url=f"https://example.invalid/{key}",
                original_url=f"https://example.invalid/{key}",
                headline=headline,
                published_at=MOMENT,
                timestamp_kind="published",
                retrieved_at=MOMENT,
                origin="fixture:sp13",
                permission_ref="synthetic",
                is_synthetic=True,
            )
            .returning(NewsPublication.id)
        )
        for index, (source, key, headline) in enumerate(reports)
    ]


def test_grouping_api_review_undo_and_migration(disposable_database, monkeypatch):
    engine, config = disposable_database
    try:
        command.upgrade(config, "0005")
        with engine.begin() as db:
            publications = _seed(db)
        command.upgrade(config, "head")
        command.check(config)
        with engine.begin() as db:
            db.execute(
                update(NewsSource).values(
                    approval="LOCAL_ONLY", allow_store=True, license_note="synthetic"
                )
            )
        results = resolve_publications(engine, "hockey", app_env="test")
        assert results[4]["status"] == "REVIEW_REQUIRED"
        resolve_publications(engine, "football", app_env="test")
        command_group = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.news.stories",
                "group",
                "--sport",
                "hockey",
                "--limit",
                "1",
            ],
            env={**os.environ, "APP_ENV": "test"},
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        [first] = json.loads(command_group.stdout)["result"]
        [paraphrase, duplicate, separate] = group_publications(
            engine, "hockey", app_env="test"
        )
        story, other = first["story_id"], separate["story_id"]
        assert paraphrase["story_id"] == duplicate["story_id"] == story != other
        assert paraphrase["reason"] == "same_event"
        assert duplicate["duplicate_of_id"] == publications[1]
        assert duplicate["duplicate_basis"] == "canonical_url"
        assert group_publications(engine, "hockey", app_env="test") == []
        assert group_publications(engine, "hockey", app_env="production") == []
        [football] = group_publications(engine, "football", app_env="test")

        path = f"/api/v1/news/stories/{story}"
        with monkeypatch.context() as deployment:
            deployment.setenv("APP_ENV", "production")
            deployment.setenv("POSTGRES_DB", "fixture_production")
            deployment.setenv("POSTGRES_USER", "fixture_api")
            deployment.setenv("POSTGRES_PASSWORD", "fictional-production-test-only-000")
            deployment.setenv("PUBLIC_HOSTS", '["testserver"]')
            # Exercise production admission against the disposable fixture DB.
            deployment.setattr("app.main.create_engine", lambda *args, **kw: engine)
            with TestClient(create_app()) as client:
                assert client.get(path).status_code == 404

        def review(action, item_id, **fields):
            return review_stories(
                engine,
                action,
                item_id,
                app_env="test",
                actor="offline reviewer",
                reason="Reviewed against the fictional source records",
                **fields,
            )

        with TestClient(create_test_app(), base_url="http://localhost") as client:
            schema = client.get("/openapi.json").json()["paths"]
            assert set(schema["/api/v1/news/stories/{story_id}"]) == {"get"}
            assert client.get(path, params={"limit": 101}).status_code == 422
            page = client.get(path, params={"limit": 1, "offset": 2}).json()
            assert {source["slug"] for source in page["sources"]} == {
                "demo-first",
                "demo-second",
            }
            assert page["publications"][0]["id"] == publications[2]
            assert page["publications"][0]["duplicate_of_id"] == publications[1]
            with pytest.raises(ValueError, match="same sport"):
                review("merge", football["story_id"], destination=story)
            with pytest.raises(ValueError, match="proper subset"):
                review("split", story, publications=(publications[3],))
            split = review("split", story, publications=(publications[2],))
            address = f"/api/v1/news/stories/{split['destination']}"
            [copy] = client.get(address).json()["publications"]
            assert copy["duplicate_of_id"] == publications[1]
            review("undo", split["decision_id"])
            assert client.get(address).status_code == 404
            with pytest.raises(ValueError, match="already undone"):
                review("undo", split["decision_id"])
            merge = review("merge", other, destination=story)
            assert len(client.get(path).json()["publications"]) == 4
            assert client.get(f"/api/v1/news/stories/{other}").status_code == 404
            later = review("split", story, publications=(publications[2],))
            with pytest.raises(ValueError, match="membership changed"):
                review("undo", merge["decision_id"])
            review("undo", later["decision_id"])
            review("undo", merge["decision_id"])
            assert [
                row["id"] for row in client.get(path).json()["publications"]
            ] == publications[:3]

        with engine.connect() as db:
            audit = (
                db.execute(
                    select(NewsStoryDecision.__table__).where(
                        NewsStoryDecision.id == merge["decision_id"]
                    )
                )
                .mappings()
                .one()
            )
            assert audit["actor"] == "offline reviewer"
            assert audit["rules_version"] == RULES_VERSION
            assert audit["evidence"]["before"][str(other)] == [publications[3]]
            assert (
                db.scalar(
                    select(NewsStoryPublication.duplicate_basis).where(
                        NewsStoryPublication.publication_id == publications[2]
                    )
                )
                == "canonical_url"
            )
        command.downgrade(config, "0005")
        with engine.connect() as db:
            assert (
                db.scalars(
                    select(NewsPublication.id).order_by(NewsPublication.id)
                ).all()
                == publications
            )
    finally:
        command.downgrade(config, "base")
