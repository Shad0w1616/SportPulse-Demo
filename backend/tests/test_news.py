import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import func, inspect, select

from app.core.config import Settings
from app.models import NewsArticle, NewsEntity, NewsItem, NewsSource, Person, Team
from app.news.dedup import classify_duplicate, story_key
from app.news.demo import MATCHER, classify_category
from app.news.importer import import_fixture
from app.news.match import Affiliation
from app.news.normalize import FixtureArticle, canonical_url, publication_time
from app.seed_demo import seed_demo

FIXTURE = Path(__file__).with_name("fixtures") / "news_examples.json"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))["fixtures"]
BY_ID = {case["fixture_id"]: case for case in CASES}


def normalized(fixture_id, **overrides):
    return FixtureArticle.model_validate(BY_ID[fixture_id] | overrides).normalize()


@pytest.mark.parametrize("case", CASES, ids=[case["fixture_id"] for case in CASES])
def test_match_labeled_fixture(case):
    article = FixtureArticle.model_validate(case).normalize()
    match = MATCHER.match(article, "hockey")
    assert (f"sport:{match.sport}" if match.sport else None) == case["sport_id"]
    assert set(match.entities) == set(case["expected_entity_ids"])
    assert bool(match.entities) == case["expected_relevant"]
    if match.entities:
        assert classify_category(article.headline) == case["expected_category"]


def test_bare_shared_club_name_and_conflicting_sports_are_ambiguous():
    for headline in (
        "«Спартак» вернулся к тренировкам",
        "Хоккейный и футбольный «Спартак»",
    ):
        article = normalized("sp01-001", headline=headline, context="")
        assert MATCHER.match(article, "hockey").reason == "ambiguous_sport"


def test_person_match_requires_team_and_respects_transfer_date():
    person = "person:demo-artem-snegov"
    headline = "Артемий Снегов рассказал о тренировке"
    no_team = normalized("sp01-006", headline=headline, context="Хоккей")
    assert person not in MATCHER.match(no_team, "hockey").entities
    surname_only = normalized(
        "sp01-006",
        headline="Снегов рассказал о тренировке",
        context="Полярные звёзды",
    )
    assert person not in MATCHER.match(surname_only, "hockey").entities
    for date, expected in (("2026-10-06", True), ("2026-10-07", False)):
        article = normalized(
            "sp01-006",
            headline=headline,
            context="Полярные звёзды",
            published_at=f"{date}T09:00:00Z",
        )
        assert (person in MATCHER.match(article, "hockey").entities) == expected


def test_shared_person_alias_without_unique_team_match_is_omitted():
    other = "person:another-demo"
    first = MATCHER.affiliations[0]
    matcher = replace(
        MATCHER,
        people=MATCHER.people | {other: ("Артемий Снегов",)},
        affiliations=(
            *MATCHER.affiliations,
            Affiliation(other, first.team, first.starts_on),
        ),
    )
    result = matcher.match(normalized("sp01-006"), "hockey")
    assert result.reason == "partial_match"
    assert set(result.entities) == {"team:polar-stars-demo"}


def test_url_and_headline_keys_are_independent():
    first = normalized("sp01-001")
    repost = normalized("sp01-002")
    assert first.canonical_url != repost.canonical_url
    assert story_key(first, 1) == story_key(repost, 1)
    assert story_key(first, 1) != story_key(repost, 2)
    assert story_key(first, 1) != story_key(
        normalized("sp01-001", published_at="2026-10-02T10:00:00Z"), 1
    )
    assert story_key(normalized("sp01-009"), 1) != story_key(normalized("sp01-010"), 1)
    assert normalized("sp01-009").canonical_url == normalized("sp01-013").canonical_url
    assert classify_duplicate(url_seen=True, story_seen=True) == "exact_url_duplicate"
    assert classify_duplicate(url_seen=False, story_seen=True) == "same_story"
    assert classify_duplicate(url_seen=False, story_seen=False) == "canonical"


def test_url_and_timestamp_normalization():
    assert canonical_url("HTTPS://FIXTURE.INVALID:443/a?edition=2#heading") == (
        "https://fixture.invalid/a?edition=2"
    )
    assert publication_time("2026-10-02T00:15:00+02:00") == datetime(
        2026,
        10,
        1,
        22,
        15,
        tzinfo=UTC,
    )


@pytest.mark.parametrize(
    "url",
    (
        "https://example.com/a",
        "file:///fixture.invalid/a",
        "https://u@fixture.invalid/a",
        "https://fixture.invalid:99999/a",
        "https://fixture.invalid/a b",
        "https://fixture.invalid/%xy",
        "https://fixture.invalid:0/a",
    ),
)
def test_reject_invalid_fixture_url(url):
    with pytest.raises(ValueError):
        canonical_url(url)


@pytest.mark.parametrize(
    "value",
    (
        "2026-10-01",
        "2026-10-01T10:00:00",
        "2026-02-30T10:00:00Z",
        "2026-10-01T10:00:00+01:99",
    ),
)
def test_reject_invalid_timestamp(value):
    with pytest.raises(ValueError):
        publication_time(value)


def test_import_is_disabled_in_production():
    with pytest.raises(ValueError, match="APP_ENV"):
        import_fixture(FIXTURE, Settings(app_env="production"))


def test_import_rejects_invalid_metadata_before_connecting(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Invalid fixture must fail before opening a database connection")

    monkeypatch.setattr("app.news.importer.create_engine", unexpected)
    invalid_path = tmp_path / "invalid.json"
    document = json.loads(FIXTURE.read_text(encoding="utf-8"))
    document["fixtures"][-1]["url"] = "https://example.com/not-a-fixture"
    invalid_path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match=".invalid host"):
        import_fixture(invalid_path, Settings(app_env="test"))


def test_postgres_import_and_news_downgrade(disposable_database):
    engine, config = disposable_database
    settings = Settings(app_env="test")
    command.upgrade(config, "0001")
    try:
        seed_demo(settings)
        command.upgrade(config, "head")
        first = import_fixture(FIXTURE, settings)
        expected_decisions = {
            "same_event_different_source": "same_story",
            "not_a_duplicate": "rejected",
            "distinct_event_same_person": "canonical",
        }
        assert {row["fixture_id"]: row["decision"] for row in first} == {
            case["fixture_id"]: expected_decisions.get(
                case["duplicate_decision"], case["duplicate_decision"]
            )
            for case in CASES
        }

        def news_counts():
            with engine.connect() as db:
                return [
                    db.scalar(select(func.count()).select_from(model))
                    for model in (NewsItem, NewsArticle, NewsSource, NewsEntity)
                ]

        with engine.connect() as db:
            rows = (
                db.execute(
                    select(NewsArticle, NewsSource.name, NewsSource.license_note)
                    .join(NewsSource, NewsSource.id == NewsArticle.source_id)
                    .order_by(NewsArticle.id)
                )
                .mappings()
                .all()
            )
            first_article, repost = rows[:2]
            assert first_article["item_id"] == repost["item_id"]
            assert first_article["name"] == "synthetic-a"
            assert repost["name"] == "synthetic-b"
            assert first_article["original_url"] == BY_ID["sp01-001"]["url"]
            assert first_article["published_at"] == publication_time(
                BY_ID["sp01-001"]["published_at"]
            )
            assert first_article["retrieved_at"].utcoffset().total_seconds() == 0
            assert "Synthetic" in first_article["license_note"]
            archived_time = first_article["retrieved_at"]
            items = db.scalars(
                select(NewsEntity.item_id)
                .join(Person, Person.id == NewsEntity.person_id)
                .where(Person.slug == "demo-lev-morozov")
            ).all()
            assert len(set(items)) == 2
        assert news_counts() == [7, 8, 2, 16]
        second = import_fixture(FIXTURE, settings)
        assert Counter(row["decision"] for row in second) == {
            "exact_url_duplicate": 9,
            "rejected": 4,
        }
        assert news_counts() == [7, 8, 2, 16]
        with engine.connect() as db:
            assert (
                db.scalar(
                    select(NewsArticle.retrieved_at).where(
                        NewsArticle.fixture_id == "sp01-001"
                    )
                )
                == archived_time
            )
        command.downgrade(config, "0001")
        assert not any(
            name.startswith("news_") for name in inspect(engine).get_table_names()
        )
        with engine.connect() as db:
            assert (
                db.scalar(select(Team.id).where(Team.slug == "spartak-moscow"))
                is not None
            )
    finally:
        command.downgrade(config, "base")
