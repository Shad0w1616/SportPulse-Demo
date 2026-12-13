import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta

import pytest
from alembic import command
from pydantic import ValidationError
from sqlalchemy import insert, update

from app.models import (
    Country,
    League,
    NewsPublication,
    NewsPublicationResolution,
    NewsSource,
    Person,
    Sport,
    Team,
    TeamAlias,
    TeamMembership,
)
from app.news.evaluate_quality import Corpus, Label, evaluate
from app.news.quality_metrics import classification_metrics
from app.news.resolve import resolve_publications
from app.news.stories import group_publications

NOW = datetime(2026, 11, 17, tzinfo=UTC)


@pytest.fixture(scope="module")
def engine(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        yield engine
    finally:
        command.downgrade(config, "base")


def add(db, model, **values):
    return db.scalar(insert(model).values(**values).returning(model.id))


def source(db, slug, approval="APPROVED", **overrides):
    return add(
        db,
        NewsSource,
        **{
            "slug": slug,
            "name": slug,
            "license_note": "fictional-grant",
            "approval": approval,
            "allow_store": True,
            "allow_display": True,
            "allow_delivery": True,
        }
        | overrides,
    )


def publication(db, source_id, key, **overrides):
    url = f"https://fixture.invalid/{key}"
    return add(
        db,
        NewsPublication,
        **{
            "source_id": source_id,
            "canonical_url": url,
            "original_url": url,
            "headline": key,
            "timestamp_kind": "published",
            "published_at": NOW,
            "retrieved_at": NOW + timedelta(seconds=120),
            "origin": "https://fixture.invalid/",
            "permission_ref": "fictional-grant",
            "is_synthetic": False,
            "local_only": False,
        }
        | overrides,
    )


def test_quality_on_labeled_synthetic_pipeline(engine, tmp_path):
    with engine.begin() as db:
        sport = add(db, Sport, slug="hockey", name="Хоккей")
        country = add(db, Country, code="ZZ", name="Вымышленный регион")
        first = add(
            db,
            League,
            slug="ice",
            name="Ледяная лига",
            sport_id=sport,
            country_id=country,
        )
        second = add(
            db,
            League,
            slug="snow",
            name="Снежная лига",
            sport_id=sport,
            country_id=country,
        )
        old, new = [
            add(
                db,
                Team,
                slug=slug,
                name=name,
                sport_id=sport,
                country_id=country,
                kind="club",
            )
            for slug, name in (
                ("demo-comets", "Полярные Кометы"),
                ("demo-lights", "Северные Маяки"),
            )
        ]
        db.execute(insert(TeamAlias).values(team_id=old, alias="Кометы"))
        player = add(db, Person, slug="demo-first", name="Арина Примерова")
        homonym = add(db, Person, slug="demo-second", name="Арина Примерова")
        for person, team, start, end in (
            (player, old, date(2026, 1, 1), NOW.date()),
            (player, new, NOW.date(), None),
            (homonym, old, date(2026, 1, 1), None),
        ):
            db.execute(
                insert(TeamMembership).values(
                    person_id=person,
                    team_id=team,
                    role="player",
                    starts_on=start,
                    ends_on=end,
                )
            )
        publisher = source(db, "synthetic-one", "LOCAL_ONLY")
        second_publisher = source(db, "synthetic-two", "LOCAL_ONLY")
        labels = []
        # Ground truth is independent of the generated resolver and story outputs.
        for index, (headline, event, entities, cases) in enumerate(
            [
                (
                    "Ледяная лига. Полярные Кометы представили заявку на вечерний матч",
                    1,
                    {("team", old), ("league", first)},
                    set(),
                ),
                (
                    "Ледяная лига. Полярные Кометы представили заявку на вечерний матч",
                    1,
                    {("team", old), ("league", first)},
                    set(),
                ),
                (
                    "Арина Примерова перешла в Северные Маяки",
                    2,
                    {("person", player), ("team", new)},
                    {"transfer"},
                ),
                (
                    "Арина Примерова рассказала о переходе",
                    2,
                    {("person", player)},
                    {"homonym"},
                ),
                (
                    "Ледяная лига и Снежная лига объявили совместный турнир",
                    3,
                    {("league", first), ("league", second)},
                    {"mixed_leagues"},
                ),
                ("Кометы", 4, {("team", old)}, {"short_notice"}),
                ("Футбол. Кометы объявили заявку", None, set(), {"short_notice"}),
                ("Матч перенесён", 5, {("team", new)}, {"short_notice"}),
            ],
            start=1,
        ):
            pid = publication(
                db,
                second_publisher if index == 2 else publisher,
                "fixture-1" if index == 2 else f"fixture-{index}",
                headline=headline,
                is_synthetic=True,
                local_only=True,
                timestamp_kind="retrieved" if index == 8 else "published",
                retrieved_at=NOW + timedelta(seconds=-1 if index == 7 else 120),
            )
            labels.append(
                Label(
                    publication_id=pid,
                    relevant=event is not None,
                    event=event,
                    entities=entities,
                    cases=cases,
                )
            )
    assert len(resolve_publications(engine, "hockey", app_env="test", limit=7)) == 7
    group_publications(engine, "hockey", app_env="test")
    corpus = Corpus(sport="hockey", labels=labels)
    path = tmp_path / "sp16-labels.json"
    path.write_text(corpus.model_dump_json(), encoding="utf-8")
    process = subprocess.run(
        [sys.executable, "-m", "app.news.evaluate_quality", str(path), "--synthetic"],
        env={**os.environ, "APP_ENV": "test"},
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    result = json.loads(process.stdout)
    assert result["scope"] == "synthetic"
    assert result["freshness"] == {
        "measured": 6,
        "unknown_publication_time": 1,
        "negative_lag": 1,
        "latest_published_at": NOW.isoformat(),
        "retrieval_lag_p50_seconds": 120,
        "retrieval_lag_p95_seconds": 120,
    }
    assert result["labeled_cases"] == {
        "homonym": 1,
        "transfer": 1,
        "mixed_leagues": 1,
        "short_notice": 3,
    }
    assert result["relevance"] == classification_metrics(
        {0, 1, 2, 3, 4, 5, 7}, {0, 1, 2, 4}
    )
    assert result["resolution_statuses"]["PENDING"] == 1
    assert result["entities"]["team"]["covered_targets"] == 2
    assert result["entities"]["person"]["covered_targets"] == 1
    assert result["story_pairs"] == {
        "tp": 1,
        "fp": 0,
        "fn": 1,
        "precision": 1.0,
        "recall": 0.5,
        "false_positive_pairs": [],
        "false_negative_pairs": [[labels[2].publication_id, labels[3].publication_id]],
    }
    assert result["review_queue"] == [
        {"publication_id": labels[index].publication_id, "status": "REVIEW_REQUIRED"}
        for index in (3, 5)
    ]
    with pytest.raises(ValueError, match="unavailable"):
        evaluate(engine, corpus)
    refused = subprocess.run(
        [sys.executable, "-m", "app.news.evaluate_quality", str(path), "--synthetic"],
        env={**os.environ, "APP_ENV": "production"},
        capture_output=True,
        encoding="utf-8",
    )
    assert refused.returncode == 2
    assert not refused.stdout


def test_evaluation_checks_live_grants_and_provenance(engine):
    with engine.begin() as db:
        sport = add(db, Sport, slug="fixture-sport", name="Fixture sport")
        approved = source(db, "fixture-approved")
        pending = publication(db, approved, "allowed")
        db.execute(
            insert(NewsPublicationResolution).values(
                publication_id=pending,
                sport_id=sport,
                rules_version="old-rules",
                status="MATCHED",
                review_evidence=[],
            )
        )
        excluded = [
            publication(db, approved, "local-archive", local_only=True),
            publication(db, approved, "old-grant", permission_ref="old-grant"),
            publication(db, approved, "synthetic", is_synthetic=True),
        ]
        for approval, overrides in (
            ("LOCAL_ONLY", {}),
            ("HOLD", {}),
            ("REJECTED", {}),
            ("APPROVED", {"allow_display": False}),
            ("APPROVED", {"allow_store": False}),
            ("APPROVED", {"allow_delivery": False}),
        ):
            key = f"excluded-{len(excluded)}"
            excluded.append(
                publication(db, source(db, key, approval, **overrides), key)
            )

    def label(pid):
        return Label(publication_id=pid, relevant=True, event=pid, entities=set())

    corpus = Corpus(sport="fixture-sport", labels=[label(pending)])
    approved_result = evaluate(engine, corpus)
    with pytest.raises(ValueError, match="unavailable"):
        evaluate(engine, corpus, synthetic=True)
    assert approved_result["resolution_statuses"] == {"PENDING": 1}
    assert approved_result["relevance"] == {
        "tp": 0,
        "fp": 0,
        "fn": 1,
        "precision": None,
        "recall": 0,
    }
    for pid in [*excluded, 2_147_483_647]:
        with pytest.raises(ValueError, match="unavailable"):
            evaluate(
                engine, Corpus(sport=corpus.sport, labels=[label(pending), label(pid)])
            )

    with engine.begin() as db:
        db.execute(
            update(NewsSource)
            .where(NewsSource.id == approved)
            .values(allow_delivery=False)
        )
    with pytest.raises(ValueError, match="unavailable"):
        evaluate(engine, corpus)


def test_label_validation_and_metrics():
    label = {
        "publication_id": 1,
        "relevant": True,
        "event": 1,
        "entities": [["person", 2]],
    }
    parsed = Corpus.model_validate_json(
        json.dumps({"sport": "sport", "labels": [label]})
    )
    assert parsed.labels[0].entities == {("person", 2)}
    for labels in (
        [label, label],
        [{**label, "event": None}],
        [{**label, "relevant": False, "event": None}],
        [{**label, "publication_id": True}],
    ):
        with pytest.raises(ValidationError):
            Corpus.model_validate_json(json.dumps({"sport": "sport", "labels": labels}))
    assert classification_metrics({1, 2}, {1, 3}) == {
        "tp": 1,
        "fp": 1,
        "fn": 1,
        "precision": 0.5,
        "recall": 0.5,
    }
    assert classification_metrics(set(), set())["recall"] is None
