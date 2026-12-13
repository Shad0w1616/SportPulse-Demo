from datetime import datetime

from sqlalchemy import Engine, func, select

from app.models import (
    NewsCollectorState,
    NewsPipelineTask,
    NewsPublication,
    NewsPublicationMatch,
    NewsPublicationResolution,
    NewsSource,
    NewsStoryPublication,
    Sport,
)
from app.news.entity_resolution import RULES_VERSION

PUB = NewsPublication.__table__
RES = NewsPublicationResolution.__table__
LINK = NewsStoryPublication.__table__
TASK = NewsPipelineTask.__table__
SOURCE = NewsSource.__table__
COLLECTOR = NewsCollectorState.__table__


def _age(now: datetime, stamp: datetime | None) -> float | None:
    return max(0, (now - stamp).total_seconds()) if stamp is not None else None


def _queue(db, query, now: datetime) -> dict:
    count, oldest = db.execute(
        query.with_only_columns(
            func.count(), func.min(PUB.c.retrieved_at), maintain_column_froms=True
        )
    ).one()
    return {"count": count, "oldest_age_seconds": _age(now, oldest)}


def pipeline_status(engine: Engine, sport: str, *, app_env: str) -> dict:
    synthetic = app_env in {"demo", "test"}
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as db:
        now = db.scalar(select(func.now()))
        sport_id = db.scalar(select(Sport.id).where(Sport.slug == sport))
        if sport_id is None:
            raise ValueError("Sport is missing from the catalog")

        scope = (RES.c.sport_id == sport_id, RES.c.rules_version == RULES_VERSION)
        current = select(RES.c.id).where(RES.c.publication_id == PUB.c.id, *scope)
        assigned = select(LINK.c.publication_id).where(
            LINK.c.publication_id == PUB.c.id,
            LINK.c.sport_id == sport_id,
        )
        publications = select(PUB.c.id).where(PUB.c.is_synthetic == synthetic)
        resolved = publications.join(RES, RES.c.publication_id == PUB.c.id).where(
            *scope
        )
        queues = {
            "resolve": _queue(db, publications.where(~current.exists()), now),
            "group": _queue(
                db, resolved.where(RES.c.status == "MATCHED", ~assigned.exists()), now
            ),
            "entity_review": _queue(
                db, resolved.where(RES.c.status == "REVIEW_REQUIRED"), now
            ),
        }
        review_publications = db.scalars(
            resolved.where(RES.c.status == "REVIEW_REQUIRED")
            .order_by(PUB.c.id)
            .limit(20)
        ).all()
        statuses = dict(
            db.execute(
                resolved.with_only_columns(
                    RES.c.status, func.count(), maintain_column_froms=True
                ).group_by(RES.c.status)
            ).all()
        )
        matches = NewsPublicationMatch.__table__
        match_count, confidence = db.execute(
            resolved.join(
                matches, matches.c.resolution_id == RES.c.id
            ).with_only_columns(
                func.count(), func.avg(matches.c.confidence), maintain_column_froms=True
            )
        ).one()
        grouped, duplicates = db.execute(
            select(func.count(), func.count(LINK.c.duplicate_basis))
            .select_from(LINK.join(PUB, PUB.c.id == LINK.c.publication_id))
            .where(LINK.c.sport_id == sport_id, PUB.c.is_synthetic == synthetic)
        ).one()
        tasks = (
            db.execute(
                select(TASK)
                .where(
                    TASK.c.is_synthetic == synthetic,
                    TASK.c.task_key.like("fixture:%")
                    | TASK.c.task_key.like("source:%")
                    | TASK.c.task_key.in_((f"resolve:{sport}", f"group:{sport}")),
                )
                .order_by(TASK.c.task_key)
            )
            .mappings()
            .all()
        )
        collection = [
            task["totals"]
            for task in tasks
            if task["task_key"].startswith(("source:", "fixture:"))
        ]
        stored, repeated, rejected = (
            sum(row.get(key, 0) for row in collection)
            for key in ("stored", "duplicate", "rejected")
        )
        freshness = (
            select(
                PUB.c.source_id,
                func.max(PUB.c.published_at).label("published_at"),
                func.max(PUB.c.retrieved_at).label("retrieved_at"),
            )
            .where(PUB.c.is_synthetic == synthetic)
            .group_by(PUB.c.source_id)
            .subquery()
        )
        sources = (
            db.execute(
                select(
                    SOURCE.c.slug,
                    freshness.c.published_at,
                    freshness.c.retrieved_at,
                    COLLECTOR.c.failures,
                    COLLECTOR.c.next_poll_at,
                )
                .outerjoin(freshness, freshness.c.source_id == SOURCE.c.id)
                .outerjoin(COLLECTOR, COLLECTOR.c.source_id == SOURCE.c.id)
                .where(
                    freshness.c.source_id.is_not(None)
                    if synthetic
                    else (
                        freshness.c.source_id.is_not(None)
                        | COLLECTOR.c.source_id.is_not(None)
                    )
                )
                .order_by(SOURCE.c.slug)
            )
            .mappings()
            .all()
        )
        return {
            "sport": sport,
            "is_synthetic": synthetic,
            "queues": queues,
            "entity_review_publication_ids": list(review_publications),
            "classification": {
                "rules_version": RULES_VERSION,
                "statuses": statuses,
                "matched_entities": match_count,
                "average_match_confidence": float(confidence)
                if confidence is not None
                else None,
            },
            "collection": {
                "publications": db.scalar(
                    publications.with_only_columns(
                        func.count(), maintain_column_froms=True
                    )
                ),
                "stored": stored,
                "duplicate": repeated,
                "rejected": rejected,
                "duplicate_rate": repeated / (stored + repeated)
                if stored + repeated
                else None,
            },
            "grouping": {
                "publications": grouped,
                "exact_duplicates": duplicates,
                "duplicate_rate": duplicates / grouped if grouped else None,
            },
            "sources": [
                {**source, "freshness_seconds": _age(now, source["published_at"])}
                for source in sources
            ],
            "tasks": [dict(task) for task in tasks],
        }
