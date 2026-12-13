"""Read-only assessment of persisted predictions against independent labels."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime
from itertools import combinations
from math import ceil
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import Engine, and_, create_engine, select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.models import (
    NewsPublication,
    NewsPublicationMatch,
    NewsPublicationResolution,
    NewsStory,
    NewsStoryPublication,
    Sport,
)
from app.news.access import NewsAudience, publication_allowed
from app.news.entity_resolution import RULES_VERSION, Kind
from app.news.quality_metrics import classification_metrics

PUB = NewsPublication.__table__
RES = NewsPublicationResolution.__table__
MATCH = NewsPublicationMatch.__table__
LINK = NewsStoryPublication.__table__
STORY = NewsStory.__table__

Id = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]
Case = Literal["homonym", "transfer", "mixed_leagues", "short_notice"]
KINDS: tuple[Kind, ...] = ("league", "team", "person")


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    publication_id: Id
    relevant: bool
    # A singleton event uses a unique key, including when no other report exists.
    event: Annotated[int, Field(ge=1)] | None
    entities: set[tuple[Kind, Id]]
    cases: set[Case] = Field(default_factory=set)

    @model_validator(mode="after")
    def check_labels(self) -> Self:
        if self.relevant != (self.event is not None):
            raise ValueError("An event is required exactly for relevant publications")
        if not self.relevant and self.entities:
            raise ValueError("Irrelevant publications cannot have target labels")
        return self


class Corpus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sport: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=100)
    labels: list[Label] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def check_unique(self) -> Self:
        if len({row.publication_id for row in self.labels}) != len(self.labels):
            raise ValueError("Publication labels must be unique")
        return self


def _freshness(rows) -> dict:
    lag = []
    latest: datetime | None = None
    anomalies = 0
    unknown = 0
    for row in rows:
        if row.timestamp_kind != "published":
            unknown += 1
            continue
        seconds = (row.retrieved_at - row.published_at).total_seconds()
        if seconds < 0:
            anomalies += 1
            continue
        lag.append(seconds)
        latest = max(latest, row.published_at) if latest else row.published_at
    lag.sort()
    return {
        "measured": len(lag),
        "unknown_publication_time": unknown,
        "negative_lag": anomalies,
        "latest_published_at": latest.isoformat() if latest else None,
        "retrieval_lag_p50_seconds": lag[ceil(len(lag) * 0.50) - 1] if lag else None,
        "retrieval_lag_p95_seconds": lag[ceil(len(lag) * 0.95) - 1] if lag else None,
    }


def _pairs(groups: dict[int, list[int]]) -> set[tuple[int, int]]:
    return {pair for ids in groups.values() for pair in combinations(sorted(ids), 2)}


def evaluate(engine: Engine, corpus: Corpus, *, synthetic: bool = False) -> dict:
    labels = {label.publication_id: label for label in corpus.labels}
    audience = NewsAudience.MEMBER if synthetic else NewsAudience.DELIVERY
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as db:
        db.exec_driver_sql("SET TRANSACTION READ ONLY")
        sport = db.scalar(select(Sport.id).where(Sport.slug == corpus.sport))
        if sport is None:
            raise ValueError("Unknown sport")
        rows = db.execute(
            select(
                PUB.c.id,
                PUB.c.timestamp_kind,
                PUB.c.published_at,
                PUB.c.retrieved_at,
                RES.c.id.label("resolution"),
                RES.c.status,
                STORY.c.id.label("story"),
            )
            .select_from(
                PUB.outerjoin(
                    RES,
                    and_(
                        RES.c.publication_id == PUB.c.id,
                        RES.c.sport_id == sport,
                        RES.c.rules_version == RULES_VERSION,
                    ),
                )
                .outerjoin(
                    LINK,
                    and_(LINK.c.publication_id == PUB.c.id, LINK.c.sport_id == sport),
                )
                .outerjoin(
                    STORY,
                    and_(
                        STORY.c.id == LINK.c.story_id,
                        STORY.c.sport_id == LINK.c.sport_id,
                        STORY.c.is_synthetic == PUB.c.is_synthetic,
                    ),
                )
            )
            .where(
                PUB.c.id.in_(labels),
                PUB.c.is_synthetic.is_(synthetic),
                publication_allowed(PUB, audience),
            )
            .order_by(PUB.c.id)
        ).all()
        if len(rows) != len(labels):
            raise ValueError("Corpus contains unavailable publications")
        accepted = {row.resolution: row.id for row in rows if row.status == "MATCHED"}
        predicted_entities = {kind: set() for kind in KINDS}
        for match in db.execute(
            select(
                MATCH.c.resolution_id,
                MATCH.c.league_id,
                MATCH.c.team_id,
                MATCH.c.person_id,
            ).where(MATCH.c.resolution_id.in_(accepted))
        ):
            for kind in KINDS:
                if (entity := getattr(match, f"{kind}_id")) is not None:
                    predicted_entities[kind].add(
                        (accepted[match.resolution_id], entity)
                    )

    expected_entities = {kind: set() for kind in KINDS}
    expected_groups = defaultdict(list)
    predicted_groups = defaultdict(list)
    expected_relevant = set()
    cases = Counter()
    for row in rows:
        label = labels[row.id]
        cases.update(label.cases)
        if label.relevant:
            expected_relevant.add(row.id)
            expected_groups[label.event].append(row.id)
        for kind, entity in label.entities:
            expected_entities[kind].add((row.id, entity))
        if row.story is not None:
            predicted_groups[row.story].append(row.id)

    entities = {}
    for kind in KINDS:
        expected, predicted = expected_entities[kind], predicted_entities[kind]
        entities[kind] = {
            **classification_metrics(expected, predicted),
            "labeled_targets": len({entity for _, entity in expected}),
            "covered_targets": len({entity for _, entity in expected & predicted}),
        }
    expected_pairs = _pairs(expected_groups)
    predicted_pairs = _pairs(predicted_groups)
    return {
        "sport": corpus.sport,
        "scope": "synthetic" if synthetic else "delivery_admitted",
        "resolution_rules_version": RULES_VERSION,
        "publications": len(rows),
        "resolution_statuses": dict(
            sorted(Counter(row.status or "PENDING" for row in rows).items())
        ),
        "labeled_cases": dict(sorted(cases.items())),
        "freshness": _freshness(rows),
        "relevance": classification_metrics(expected_relevant, set(accepted.values())),
        "entities": entities,
        "story_pairs": {
            **classification_metrics(expected_pairs, predicted_pairs),
            "false_positive_pairs": sorted(predicted_pairs - expected_pairs),
            "false_negative_pairs": sorted(expected_pairs - predicted_pairs),
        },
        "review_queue": [
            {"publication_id": row.id, "status": row.status}
            for row in rows
            if row.status == "REVIEW_REQUIRED"
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", type=Path)
    parser.add_argument("--synthetic", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    if args.synthetic and settings.app_env not in {"demo", "test"}:
        parser.exit(2, "Synthetic evaluation requires APP_ENV=demo or test.\n")
    engine = create_engine(settings.database_url, hide_parameters=True)
    try:
        corpus = Corpus.model_validate_json(args.corpus.read_bytes())
        result = evaluate(engine, corpus, synthetic=args.synthetic)
    except (OSError, SQLAlchemyError, ValidationError, ValueError):
        parser.exit(
            2,
            "Could not evaluate the corpus. Check its format, scope and database access.\n",
        )
    finally:
        engine.dispose()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
