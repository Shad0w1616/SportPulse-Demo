import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import Connection, create_engine, select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import Settings
from app.models import NewsArticle, NewsEntity, NewsItem, NewsSource
from app.news.dedup import classify_duplicate, story_key
from app.news.demo import MATCHER, classify_category, load_fixture_catalog
from app.news.normalize import Article, FixtureArticle
from app.seed_demo import insert_record


class FixtureBatch(BaseModel):
    schema_version: Literal[1]
    target_sport_id: Literal["sport:hockey"]
    fixtures: list[FixtureArticle]


def _save_article(
    connection: Connection,
    sport_id: int,
    entity_ids: dict[str, int],
    article: Article,
    entities: dict[str, int],
    retrieved_at: datetime,
) -> str:
    if (
        connection.scalar(
            select(NewsArticle.id).where(
                NewsArticle.canonical_url == article.canonical_url
            )
        )
        is not None
    ):
        return classify_duplicate(url_seen=True, story_seen=False)

    _, title, event_day = story_key(article, sport_id)
    with connection.begin_nested() as savepoint:
        item_id = connection.scalar(
            insert(NewsItem)
            .values(
                sport_id=sport_id,
                title_key=title,
                event_day=event_day,
                category=classify_category(article.headline),
            )
            .on_conflict_do_nothing(
                index_elements=["sport_id", "title_key", "event_day"],
            )
            .returning(NewsItem.id)
        )
        story_seen = item_id is None
        if story_seen:
            item_id = connection.execute(
                select(NewsItem.id).where(
                    NewsItem.sport_id == sport_id,
                    NewsItem.title_key == title,
                    NewsItem.event_day == event_day,
                )
            ).scalar_one()
        source = insert_record(
            connection,
            NewsSource,
            ("slug",),
            slug=article.source_id,
            name=article.source_id.removeprefix("source:"),
            license_note="Synthetic SportsPulse fixture for local demonstration and testing.",
        )
        article_id = connection.scalar(
            insert(NewsArticle)
            .values(
                item_id=item_id,
                source_id=source,
                fixture_id=article.fixture_id,
                headline=article.headline,
                original_url=article.original_url,
                canonical_url=article.canonical_url,
                published_at=article.published_at,
                retrieved_at=retrieved_at,
            )
            .on_conflict_do_nothing(index_elements=["canonical_url"])
            .returning(NewsArticle.id)
        )
        if article_id is None:
            savepoint.rollback()
            return classify_duplicate(url_seen=True, story_seen=story_seen)
        for key, confidence in sorted(entities.items()):
            kind = key.split(":")[0]
            connection.execute(
                insert(NewsEntity)
                .values(
                    item_id=item_id,
                    confidence=confidence,
                    **{f"{kind}_id": entity_ids[key]},
                )
                .on_conflict_do_nothing(index_elements=["item_id", f"{kind}_id"])
            )
        return classify_duplicate(url_seen=False, story_seen=story_seen)


def import_fixture(path: Path, settings: Settings) -> list[dict[str, str]]:
    if settings.app_env not in {"demo", "test"}:
        raise ValueError("Synthetic news import requires APP_ENV=demo or APP_ENV=test")
    batch = FixtureBatch.model_validate_json(path.read_text(encoding="utf-8"))
    articles = [row.normalize() for row in batch.fixtures]
    if len({article.fixture_id for article in articles}) != len(articles):
        raise ValueError("Fixture IDs must be unique within the input file")
    target = batch.target_sport_id.removeprefix("sport:")

    retrieved_at = datetime.now(UTC)
    reports = []
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 2})
    try:
        with engine.begin() as connection:
            sport_id, entity_ids = load_fixture_catalog(connection)
            for article in articles:
                match = MATCHER.match(article, target)
                decision = "rejected"
                if match.entities:
                    decision = _save_article(
                        connection,
                        sport_id,
                        entity_ids,
                        article,
                        match.entities,
                        retrieved_at,
                    )
                reports.append(
                    {
                        "fixture_id": article.fixture_id,
                        "decision": decision,
                        "match_reason": match.reason,
                    }
                )
    finally:
        engine.dispose()
    return reports


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import a local SportsPulse synthetic fixture"
    )
    parser.add_argument("fixture", type=Path)
    args = parser.parse_args()
    try:
        report = import_fixture(args.fixture, Settings())
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
